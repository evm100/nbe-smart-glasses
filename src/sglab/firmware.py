"""Firmware images for over-the-air (OTA) node updates.

    <pki_dir>/firmware/<ID>.bin    the node's app image (build/ppg_stream.bin, not the merged flash image)
    <pki_dir>/firmware/<ID>.json   what is in it: version, build (ELF SHA-256 prefix), size, uploader

Images are per node: each one embeds that node's client key and the Wi-Fi password, so they are
stored next to the node keys (0600) and only ever handed out to the node itself.

Firmware packages (node builder, PackageStore below): one generic image for every node of a board
type, no secrets in it, flashed from the browser together with the node's config blob
(sglab.hardware). A node flashed that way is updated over the air from its package's app image.

    <pki_dir>/firmware/packages/<profile>/<version>/manifest.json + the images it lists

Update flow (admin presses "Update" or runs `nbe_node.py ota <ID>`):

    server -> nbe/dev/<ID>/cmd   "OTA <token>"          token: random, single node, valid OTA_TOKEN_S
    node   -> GET /ota/<token>   HTTPS through nginx    no login: the token is the credential, and it
                                                        only travels over the node's mTLS MQTT link
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import struct
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

IMAGE_MAGIC = 0xE9
APP_DESC_MAGIC = 0xABCD5432
APP_DESC_OFFSET = 0x20  # esp_image_header_t (24) + first segment header (8)
MAX_IMAGE = 0x3E0000  # app slot size in firmware/esp-idf/ppg_stream/partitions.csv
PROJECT = "ppg_stream"
OTA_TOKEN_S = 600


class FirmwareError(ValueError):
    pass


def _cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("ascii", "replace")


def parse_image(data: bytes) -> dict:
    """Read esp_app_desc_t from an ESP-IDF app image."""
    o = APP_DESC_OFFSET
    if len(data) < o + 256 or data[0] != IMAGE_MAGIC or struct.unpack_from("<I", data, o)[0] != APP_DESC_MAGIC:
        raise FirmwareError("not an ESP-IDF app image - upload build/ppg_stream.bin (the merged flash image "
                            "is for USB flashing only)")
    return {"version": _cstr(data[o + 16:o + 48]), "project": _cstr(data[o + 48:o + 80]),
            "built": f"{_cstr(data[o + 96:o + 112])} {_cstr(data[o + 80:o + 96])}".strip(),
            "idf": _cstr(data[o + 112:o + 144]), "build": data[o + 144:o + 148].hex(),
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


class FirmwareStore:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.lock = threading.Lock()
        self._tokens: dict[str, tuple[str, float]] = {}  # token -> (node_id, expires)

    def _paths(self, node_id: str) -> tuple[Path, Path]:
        return self.dir / f"{node_id}.bin", self.dir / f"{node_id}.json"

    def put(self, node_id: str, data: bytes, client_cert_pem: str, by: str = "") -> dict:
        """Store a node's image after checking it really is that node's build."""
        meta = parse_image(data)
        if meta["project"] != PROJECT:
            raise FirmwareError(f"image is {meta['project']!r}, not {PROJECT}")
        if len(data) > MAX_IMAGE:
            raise FirmwareError(f"image is {len(data)} bytes, the app slot holds {MAX_IMAGE}")
        # the node certificate is embedded verbatim (EMBED_TXTFILES): catches another node's image,
        # and one built before the certificate was rotated (it could no longer reach the broker)
        if client_cert_pem.strip().encode() not in data:
            raise FirmwareError(f"this image doesn't contain {node_id}'s current certificate - it was built for "
                                "another node, or before the certificate was rotated")
        meta.update(node_id=node_id, uploaded_by=by,
                    uploaded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.dir.mkdir(parents=True, exist_ok=True)
        bin_p, meta_p = self._paths(node_id)
        for p, payload in ((bin_p, data), (meta_p, json.dumps(meta, indent=2).encode())):
            tmp = p.with_suffix(p.suffix + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
            os.replace(tmp, p)
        return meta

    def info(self, node_id: str) -> dict | None:
        bin_p, meta_p = self._paths(node_id)
        if not bin_p.exists():
            return None
        try:
            return json.loads(meta_p.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def issue_token(self, node_id: str, image: Path | None = None) -> str:
        """`image` = another app image to hand out (a package's), else the node's own upload."""
        tok = secrets.token_hex(16).upper()  # hex: the node's command parser upper-cases everything
        now = time.time()
        with self.lock:
            self._tokens = {t: v for t, v in self._tokens.items() if v[1] > now}
            self._tokens[tok] = (node_id, now + OTA_TOKEN_S, image)
        return tok

    def resolve(self, token: str) -> tuple[str, Path] | None:
        """(node_id, image) for a valid token. It stays valid until it expires so the node can retry."""
        with self.lock:
            hit = self._tokens.get(token.strip().upper())
        if not hit or hit[1] < time.time():
            return None
        p = hit[2] or self._paths(hit[0])[0]
        return (hit[0], p) if p.exists() else None


# ------------------------------------------------------------------ node-builder packages
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")
FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}\.bin$")
PEM_KEY_RE = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----\r?\n[A-Za-z0-9+/=]{32}")
MAX_PACKAGE = 16 * 1024 * 1024
NEEDED_ROLES = {"bootloader", "partition_table", "app"}


class PackageStore:
    """Generic firmware packages (firmware/tools/package.py). Nothing secret in them, but they are
    what boards get flashed with, so an upload is checked thoroughly before it replaces anything."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.lock = threading.Lock()

    def _dir(self, profile: str, version: str) -> Path:
        if not NAME_RE.match(profile) or not VERSION_RE.match(version):
            raise FirmwareError("bad package name")
        return self.dir / profile / version

    def put(self, data: bytes, by: str = "") -> dict:
        if len(data) > MAX_PACKAGE:
            raise FirmwareError("package too large")
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            m = json.loads(z.read("manifest.json"))
        except (zipfile.BadZipFile, KeyError, ValueError):
            raise FirmwareError("not a firmware package (a .zip with manifest.json, from firmware/tools/package.py)") from None
        if m.get("v") != 1:
            raise FirmwareError("unsupported manifest version")
        d = self._dir(str(m.get("profile", "")), str(m.get("version", "")))
        files = m.get("files") or []
        if {f.get("role") for f in files} < NEEDED_ROLES:
            raise FirmwareError(f"the package needs {sorted(NEEDED_ROLES)} images")
        cp = m.get("config_partition") or {}
        if not isinstance(cp.get("offset"), int) or not isinstance(cp.get("size"), int) or cp["size"] < 4096:
            raise FirmwareError("the manifest has no config_partition (nbe_cfg)")
        if not isinstance(m.get("drivers"), dict):
            raise FirmwareError("the manifest has no drivers")
        blobs = {}
        for f in files:
            name = str(f.get("name", ""))
            if not FILE_RE.match(name) or not isinstance(f.get("offset"), int):
                raise FirmwareError(f"bad file entry {name!r}")
            try:
                b = z.read(name)
            except KeyError:
                raise FirmwareError(f"{name} is listed but missing") from None
            if len(b) != f.get("size") or hashlib.sha256(b).hexdigest() != f.get("sha256"):
                raise FirmwareError(f"{name} doesn't match its checksum")
            if PEM_KEY_RE.search(b):
                raise FirmwareError(f"{name} contains a private key: a package must be generic")
            blobs[name] = b
        app = next(f for f in files if f["role"] == "app")
        info = parse_image(blobs[app["name"]])
        if info["project"] != PROJECT:
            raise FirmwareError(f"app image is {info['project']!r}, not {PROJECT}")
        if len(blobs[app["name"]]) > MAX_IMAGE:
            raise FirmwareError("app image larger than the app slot")
        m["app"] = app["name"]
        m["app_build"] = info["build"]
        m.update(uploaded_by=by, uploaded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        with self.lock:
            tmp = d.with_name(d.name + ".tmp")
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            for name, b in blobs.items():
                (tmp / name).write_bytes(b)
            (tmp / "manifest.json").write_text(json.dumps(m, indent=2))
            shutil.rmtree(d, ignore_errors=True)
            os.replace(tmp, d)
        return m

    def list(self) -> list[dict]:
        out = []
        for mf in self.dir.glob("*/*/manifest.json"):
            try:
                out.append(json.loads(mf.read_text()))
            except ValueError:
                continue
        return sorted(out, key=lambda m: m.get("uploaded_at", ""), reverse=True)

    def get(self, profile: str, version: str) -> dict | None:
        try:
            return json.loads((self._dir(profile, version) / "manifest.json").read_text())
        except (FirmwareError, FileNotFoundError, ValueError):
            return None

    def latest(self, profile: str) -> dict | None:
        """The most recently uploaded package of a profile."""
        return next((m for m in self.list() if m.get("profile") == profile), None)

    def file(self, profile: str, version: str, name: str) -> Path | None:
        m = self.get(profile, version)
        if not m or name not in {f["name"] for f in m["files"]}:
            return None
        p = self._dir(profile, version) / name
        return p if p.exists() else None
