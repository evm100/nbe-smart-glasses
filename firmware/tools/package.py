#!/usr/bin/env python3
"""Package a generic firmware build for the node builder (Nodes page -> Flash over USB).

    python firmware/tools/package.py                    build_generic/ -> build_generic/packages/s3-generic-<ver>.zip
    python firmware/tools/package.py --build            build the generic image first (ESP-IDF in the shell / EIM)
    python firmware/tools/package.py --upload           ... and upload it to the server (nbe_node.py login first)

The zip holds manifest.json plus the images it lists (bootloader, partition table, otadata, app).
The manifest says where each goes, their SHA-256, where the node config goes (nbe_cfg), which
part drivers the image has (the builder greys out parts without one) and the camera's fixed
frame size. The image must not contain a node key: packages are for every node (refused otherwise).
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

FW = Path(__file__).resolve().parent.parent
PROJ = FW / "esp-idf" / "ppg_stream"
ROOT = FW.parent
PROFILE = "s3-generic"
DEFAULTS = "sdkconfig.defaults;sdkconfig.camera;sdkconfig.hybrid;sdkconfig.generic"
ROLES = {"bootloader": "bootloader.bin", "partition-table": "partition-table.bin", "otadata": "ota_data_initial.bin",
         "app": "ppg_stream.bin"}
CAM_SIZES = {"96": (96, 96), "128": (128, 128), "QQVGA": (160, 120), "240": (240, 240), "QVGA": (320, 240),
             "VGA": (640, 480)}


def partitions(table: bytes):
    """(label, type, subtype, offset, size) from a binary partition table."""
    for i in range(0, len(table), 32):
        e = table[i:i + 32]
        if len(e) < 32 or e[:2] != b"\xaa\x50":
            break
        _m, ptype, sub, off, size, label, _f = struct.unpack("<2sBBII16sI", e)
        yield label.rstrip(b"\0").decode(), ptype, sub, off, size


def sdkconfig(path: Path) -> dict:
    out = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^CONFIG_([A-Z0-9_]+)=(.*)$", line)
        if m:
            v = m.group(2)
            out[m.group(1)] = v[1:-1] if v.startswith('"') else (True if v == "y" else v)
    return out


def git_commit() -> str:
    try:
        rev = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--short=7", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(["git", "-C", str(ROOT), "status", "--porcelain", "--", "firmware"], text=True)
        return rev + ("-dirty" if dirty.strip() else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def drivers(cfg: dict) -> tuple[dict, dict]:
    """Part drivers in this image (config/hardware/parts/*.toml `driver`) and firmware limits."""
    d = {"max30102": {"max": 1}, "status_led": {"max": 1}, "button": {"max": 1}}
    if cfg.get("PPG_CAMERA"):
        size = next((k for k in CAM_SIZES if cfg.get(f"PPG_CAM_SIZE_{k}")), "240")
        w, h = CAM_SIZES[size]
        crop = int(cfg.get("PPG_CAM_CROP", 0) or 0)
        d["ov2640"] = {"max": 1, "frame": {"w": w, "h": h, "sent": crop or w, "fmt": "jpeg" if cfg.get("PPG_CAM_JPEG") else "gray8"}}
    links = ["usb"] + (["wifi"] if cfg.get("PPG_LINK_HYBRID") or cfg.get("PPG_LINK_MQTT") else [])
    return d, {"i2c_buses": 1, "links": links}


def manifest(build: Path) -> tuple[dict, dict[str, Path]]:
    flasher = json.loads((build / "flasher_args.json").read_text())
    desc = json.loads((build / "project_description.json").read_text())
    # -D SDKCONFIG=<build>/sdkconfig (the generic build), else the project's own next to build/
    cfg = sdkconfig(build / "sdkconfig" if (build / "sdkconfig").exists() else build.parent / "sdkconfig")
    if not cfg.get("PPG_NODECFG"):
        sys.exit("this build doesn't read the nbe_cfg partition (CONFIG_PPG_NODECFG): build the generic image")
    if cfg.get("PPG_EMBED_CERTS"):
        sys.exit("this build has a node certificate built in (CONFIG_PPG_EMBED_CERTS): not a generic image")
    files, src = [], {}
    for key, name in ROLES.items():
        e = flasher[key]
        p = build / e["file"]
        data = p.read_bytes()
        # a real PEM key (marker + base64), not mbedTLS's own "-----BEGIN ... PRIVATE KEY-----" strings
        if re.search(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----\r?\n[A-Za-z0-9+/=]{32}", data):
            sys.exit(f"{p} contains a private key: refusing to package it")
        files.append({"name": name, "offset": int(e["offset"], 16), "size": len(data),
                      "sha256": hashlib.sha256(data).hexdigest(), "role": key.replace("-", "_")})
        src[name] = p
    table = (build / flasher["partition-table"]["file"]).read_bytes()
    part = next(((off, size) for label, _t, _s, off, size in partitions(table) if label == "nbe_cfg"), None)
    if not part:
        sys.exit("the partition table has no nbe_cfg partition")
    drv, limits = drivers(cfg)
    fs = flasher["flash_settings"]
    m = {"v": 1, "profile": PROFILE, "chip": desc["target"], "version": desc["project_version"],
         "idf": desc.get("git_revision", ""), "commit": git_commit(),
         "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "flash": {"size": fs["flash_size"], "mode": fs["flash_mode"], "freq": fs["flash_freq"]},
         "files": sorted(files, key=lambda f: f["offset"]), "app": ROLES["app"],
         "config_partition": {"offset": part[0], "size": part[1]}, "drivers": drv, "limits": limits}
    return m, src


def build_image(build: Path) -> None:
    idf = os.environ.get("IDF_PATH")
    if not idf:
        sys.exit("--build needs ESP-IDF in this shell (EIM: . ~/.espressif/tools/activate_idf_v6.1.sh)")
    cmd = [sys.executable, f"{idf}/tools/idf.py", "-C", str(PROJ), "-B", str(build), "-D", f"SDKCONFIG={build}/sdkconfig",
           "-D", f"SDKCONFIG_DEFAULTS={DEFAULTS}", "build"]
    print(" ".join(cmd))
    subprocess.run(cmd, check=True)


def upload(data: bytes) -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    import nbe_node  # stored login (nbe_node.py login <server>)

    res = nbe_node.api("PUT", "/api/firmware/packages", data)
    print(f"uploaded: {res['profile']} {res['version']} ({res['commit']})")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build-dir", type=Path, default=PROJ / "build_generic")
    ap.add_argument("--build", action="store_true", help="build the generic image first")
    ap.add_argument("--upload", action="store_true", help="upload the package to the server")
    ap.add_argument("-o", "--output", type=Path)
    a = ap.parse_args()
    if a.build:
        build_image(a.build_dir)
    if not (a.build_dir / "flasher_args.json").exists():
        sys.exit(f"{a.build_dir} has no build: run with --build (or see sdkconfig.generic)")
    m, src = manifest(a.build_dir)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(m, indent=2) + "\n")
        for name, p in src.items():
            z.write(p, name)
    out = a.output or a.build_dir / "packages" / f"{m['profile']}-{m['version']}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(buf.getvalue())
    print(f"{out}  ({m['chip']} {m['version']} {m['commit']}, drivers {', '.join(m['drivers'])})")
    if a.upload:
        upload(buf.getvalue())


if __name__ == "__main__":
    main()
