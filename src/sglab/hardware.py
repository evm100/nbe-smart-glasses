"""Hardware descriptions for the node builder (config/hardware/, see its README.md), node layouts,
and the config blob a builder-flashed node reads at boot.

    boards/<id>.toml   chip, pin names, pins to avoid, firmware profile, default wiring, presets
    parts/<id>.toml    a sensor or peripheral: its pins ([[pin]] -> GPIO fields) and settings

A *layout* is what the builder produces for one node (stored in the node registry):

    {"v": 1, "board": "xiao_esp32s3_sense", "wifi": true,
     "parts": [{"part": "max30102", "pins": {"sda": 5, "scl": 6, "int": -1}, "settings": {"mode": "hr"}}, ...]}

check() is the one place the wiring rules live; the builder calls it on every change
(POST /api/hardware/check) instead of keeping a copy of the rules in JavaScript.

The *config blob* goes into the node's `nbe_cfg` flash partition (firmware main/nodecfg.c):

    "NBEC" | format u16 = 1 | flags u16 | length u32 | crc32 u32 (of the body) | body | 0xFF padding

body = UTF-8 lines `key=value` (values escaped: \\ \n \r). config_lines() makes everything except the
Wi-Fi networks; those are added by the browser while flashing (wifi_lines() is the same thing in
Python, for tests and tools), so Wi-Fi passwords never reach the server.
"""
from __future__ import annotations

import json
import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from . import sensors as sensor_registry

ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
PIN_KINDS = {"i2c_sda", "i2c_scl", "input", "output", "any"}
SETTING_TYPES = {"choice", "int", "bool"}
BUSES = {"i2c", "camera", "gpio"}
NC = -1  # "not connected"

BLOB_MAGIC = b"NBEC"
BLOB_FORMAT = 1
BLOB_HEADER = struct.Struct("<4sHHII")  # magic, format, flags, body length, crc32(body)
BLOB_SIZE = 0x4000  # the nbe_cfg partition (firmware/esp-idf/ppg_stream/partitions.csv)
KEY_RE = re.compile(r"^[a-z0-9_.]{1,48}$")
MAX_WIFI = 3


class HardwareError(ValueError):
    pass


@dataclass
class Hardware:
    boards: dict[str, dict] = field(default_factory=dict)
    parts: dict[str, dict] = field(default_factory=dict)
    sensors: list[dict] = field(default_factory=list)  # config/sensors.toml [[sensor]]
    problems: list[str] = field(default_factory=list)  # files that could not be used (shown on the page)

    def public(self) -> dict:
        """What the builder page needs (JSON)."""
        return {"boards": self.boards, "parts": self.parts,
                "sensors": [{k: s.get(k) for k in ("id", "name", "family", "status")} for s in self.sensors],
                "problems": self.problems}


# ------------------------------------------------------------------ loading
def _check_part(p: dict, fname: str) -> None:
    if not ID_RE.match(str(p.get("id", ""))):
        raise HardwareError("id: lower case letters, digits, _")
    if p["id"] != Path(fname).stem:
        raise HardwareError(f"id {p['id']!r} doesn't match the file name")
    if p.get("bus", "gpio") not in BUSES:
        raise HardwareError(f"bus must be one of {sorted(BUSES)}")
    roles = set()
    for pin in p.get("pin", []):
        if not ID_RE.match(str(pin.get("role", ""))) or pin["role"] in roles:
            raise HardwareError(f"pin role {pin.get('role')!r} missing, badly named or repeated")
        roles.add(pin["role"])
        if pin.get("kind", "any") not in PIN_KINDS:
            raise HardwareError(f"pin {pin['role']}: kind must be one of {sorted(PIN_KINDS)}")
    if p.get("bus") == "i2c" and not {"i2c_sda", "i2c_scl"} <= {x.get("kind") for x in p.get("pin", [])}:
        raise HardwareError("an i2c part needs an i2c_sda and an i2c_scl pin")
    keys = set()
    for s in p.get("setting", []):
        if not ID_RE.match(str(s.get("key", ""))) or s["key"] in keys:
            raise HardwareError(f"setting key {s.get('key')!r} missing, badly named or repeated")
        keys.add(s["key"])
        if s.get("type") not in SETTING_TYPES:
            raise HardwareError(f"setting {s['key']}: type must be one of {sorted(SETTING_TYPES)}")
        if s["type"] == "choice" and not s.get("choices"):
            raise HardwareError(f"setting {s['key']}: a choice needs choices")
        if "default" not in s:
            raise HardwareError(f"setting {s['key']}: needs a default")
        err = _setting_error(s, s["default"])
        if err:
            raise HardwareError(f"setting {s['key']}: default {err}")


def _check_board(b: dict, fname: str) -> None:
    if not ID_RE.match(str(b.get("id", ""))) or b["id"] != Path(fname).stem:
        raise HardwareError("id must be lower case and match the file name")
    for k in ("chip", "firmware", "gpio_max"):
        if k not in b:
            raise HardwareError(f"missing {k}")


def load(root: Path) -> Hardware:
    """Read config/hardware/. A bad file is skipped and reported in .problems, never fatal."""
    hw = Hardware(sensors=sensor_registry.load(Path(root))["sensors"])
    base = Path(root) / "config" / "hardware"
    for kind, check, dest in (("parts", _check_part, hw.parts), ("boards", _check_board, hw.boards)):
        for f in sorted((base / kind).glob("*.toml")):
            try:
                d = tomllib.loads(f.read_text())
                check(d, f.name)
            except (tomllib.TOMLDecodeError, HardwareError, KeyError, TypeError, ValueError) as e:
                hw.problems.append(f"{kind}/{f.name}: {e}")
                continue
            if kind == "parts":
                d.setdefault("pin", [])
                d.setdefault("setting", [])
                d.setdefault("bus", "gpio")
                d.setdefault("max_per_node", 8)
                d.setdefault("sensor", "peripheral")
            else:
                for t in ("labels", "unusable", "caution", "defaults"):
                    d.setdefault(t, {})
                d.setdefault("preset", [])
                d.setdefault("i2c_ports", 2)
                d.setdefault("name", d["id"])
            dest[d["id"]] = d
    return hw


# ------------------------------------------------------------------ settings
def _setting_error(s: dict, v) -> str | None:
    t = s["type"]
    if t == "bool":
        return None if isinstance(v, bool) else "must be true or false"
    if t == "choice":
        return None if str(v) in {str(c[0]) for c in s["choices"]} else f"{v!r} isn't one of the choices"
    if isinstance(v, bool) or not isinstance(v, int):
        return "must be a whole number"
    if "min" in s and v < s["min"] or "max" in s and v > s["max"]:
        return f"{v} is outside {s.get('min', '…')}–{s.get('max', '…')}"
    if s.get("step") and (v - s.get("min", 0)) % s["step"]:
        return f"{v} isn't a multiple of {s['step']}"
    return None


def _coerce(s: dict, v):
    """Form values arrive as strings / numbers; make them the setting's type (or leave them to fail)."""
    t = s["type"]
    if t == "bool":
        return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "on", "yes")
    if t == "choice":
        return str(v)
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


def new_part(hw: Hardware, board_id: str, part_id: str) -> dict:
    """A part as the builder adds it: the board's default wiring, else not connected; default settings."""
    p, b = hw.parts[part_id], hw.boards.get(board_id, {})
    d = b.get("defaults", {}).get(part_id, {})
    pins = {pin["role"]: int(d.get("pins", {}).get(pin["role"], NC)) for pin in p["pin"]}
    sets = {s["key"]: d.get("settings", {}).get(s["key"], s["default"]) for s in p["setting"]}
    return {"part": part_id, "pins": pins, "settings": sets}


def preset_layout(hw: Hardware, board_id: str, preset: dict | None = None) -> dict:
    preset = preset or {}
    parts = [new_part(hw, board_id, pid) for pid in preset.get("parts", []) if pid in hw.parts]
    return {"v": 1, "board": board_id, "wifi": bool(preset.get("wifi", True)), "parts": parts}


# ------------------------------------------------------------------ checking
def _msg(text: str, part: int | None = None, field: str | None = None) -> dict:
    return {"msg": text, "part": part, "field": field}


def check(layout: dict, hw: Hardware, package: dict | None = None) -> dict:
    """{"ok", "errors", "warnings", "layout"}: messages are {"msg", "part" (index or None), "field"}.
    `layout` comes back normalised (types fixed, unknown keys dropped, missing settings defaulted).
    With `package` (a firmware package manifest) also checks that the image has every driver."""
    errors: list[dict] = []
    warnings: list[dict] = []
    if not isinstance(layout, dict):
        return {"ok": False, "errors": [_msg("layout must be an object")], "warnings": [], "layout": None}
    board = hw.boards.get(str(layout.get("board", "")))
    if not board:
        return {"ok": False, "errors": [_msg(f"unknown board {layout.get('board')!r}", field="board")],
                "warnings": [], "layout": None}
    out = {"v": 1, "board": board["id"], "wifi": bool(layout.get("wifi", True)), "parts": []}
    drivers = (package or {}).get("drivers")
    limits = (package or {}).get("limits", {})

    claims: dict[int, list[tuple[int, dict, dict]]] = {}  # gpio -> [(part index, part def, pin def)]
    counts: dict[str, int] = {}
    buses: dict[tuple[int, int], list[tuple[int, str]]] = {}  # (sda, scl) -> [(part index, part id)]
    sccb_ports = 0
    for i, lp in enumerate(layout.get("parts") or []):
        pid = str((lp or {}).get("part", ""))
        p = hw.parts.get(pid)
        if not p:
            errors.append(_msg(f"part {i + 1}: unknown part {pid!r}", i))
            continue
        counts[pid] = counts.get(pid, 0) + 1
        clean = {"part": pid, "pins": {}, "settings": {}}
        # ---- pins
        for pin in p["pin"]:
            raw = (lp.get("pins") or {}).get(pin["role"], NC)
            try:
                g = int(raw)
            except (TypeError, ValueError):
                errors.append(_msg(f"{p['name']}: {pin['label']} must be a GPIO number", i, "pin." + pin["role"]))
                continue
            clean["pins"][pin["role"]] = g
            if g < 0:
                if not pin.get("optional"):
                    errors.append(_msg(f"{p['name']}: {pin['label']} isn't connected", i, "pin." + pin["role"]))
                continue
            if g > board["gpio_max"]:
                errors.append(_msg(f"{p['name']}: GPIO{g} doesn't exist on the {board['name']}", i, "pin." + pin["role"]))
                continue
            if str(g) in board["unusable"]:
                errors.append(_msg(f"{p['name']}: GPIO{g} can't be used ({board['unusable'][str(g)]})", i,
                                   "pin." + pin["role"]))
                continue
            dflt = board["defaults"].get(pid, {}).get("pins", {}).get(pin["role"])
            if str(g) in board["caution"] and dflt != g:
                warnings.append(_msg(f"{p['name']} {pin['label']} on GPIO{g}: {board['caution'][str(g)]}", i,
                                     "pin." + pin["role"]))
            claims.setdefault(g, []).append((i, p, pin))
        # ---- settings
        given = lp.get("settings") or {}
        for s in p["setting"]:
            v = _coerce(s, given.get(s["key"], s["default"]))
            err = _setting_error(s, v)
            if err:
                errors.append(_msg(f"{p['name']}: {s['label']} {err}", i, "set." + s["key"]))
                v = s["default"]
            clean["settings"][s["key"]] = v
        if p["bus"] == "i2c":
            sda = next((clean["pins"].get(x["role"], NC) for x in p["pin"] if x["kind"] == "i2c_sda"), NC)
            scl = next((clean["pins"].get(x["role"], NC) for x in p["pin"] if x["kind"] == "i2c_scl"), NC)
            if sda >= 0 and scl >= 0:
                buses.setdefault((sda, scl), []).append((i, pid))
        if p.get("uses_i2c_port"):
            sccb_ports += 1
        # ---- the firmware image
        if drivers is not None and p.get("driver") not in drivers:
            errors.append(_msg(f"{p['name']}: the firmware image ({package.get('profile')} {package.get('version')}) "
                               "has no driver for it", i))
        out["parts"].append(clean)

    for pid, n in counts.items():
        p = hw.parts[pid]
        cap = p["max_per_node"]
        if drivers is not None and p.get("driver") in drivers:
            cap = min(cap, int(drivers[p["driver"]].get("max", cap)))
        if n > cap:
            errors.append(_msg(f"{n} x {p['name']}: at most {cap} per node"))

    # ---- pins used twice (I2C parts may share SDA/SCL: that is one bus)
    for g, cl in sorted(claims.items()):
        if len(cl) < 2:
            continue
        kinds = {pin["kind"] for _i, _p, pin in cl}
        if len(kinds) == 1 and kinds <= {"i2c_sda", "i2c_scl"}:
            continue
        who = ", ".join(f"{p['name']} {pin['label']}" for _i, p, pin in cl)
        errors.append(_msg(f"GPIO{g} is used twice: {who}", cl[-1][0], "pin." + cl[-1][2]["role"]))

    # ---- I2C buses: consistent pairs, controllers, addresses
    pins_in_buses: dict[int, set] = {}
    for (sda, scl), idx in buses.items():
        for g in (sda, scl):
            pins_in_buses.setdefault(g, set()).add((sda, scl))
    for g, pairs in sorted(pins_in_buses.items()):
        if len(pairs) > 1:
            errors.append(_msg(f"GPIO{g} is part of two different I2C buses "
                               f"({', '.join(f'SDA {a}/SCL {b}' for a, b in sorted(pairs))}): wire the parts to the same two pins"))
    ports = board["i2c_ports"] - sccb_ports
    if len(buses) > ports:
        errors.append(_msg(f"{len(buses)} I2C buses, but the {board['name']} has {ports} I2C controller(s) left"
                           + (" (the camera's SCCB takes one)" if sccb_ports else "")))
    elif "i2c_buses" in limits and len(buses) > int(limits["i2c_buses"]):
        errors.append(_msg(f"{len(buses)} I2C buses: this firmware supports {limits['i2c_buses']}; "
                           "put all I2C parts on the same SDA/SCL pins"))
    for (sda, scl), idx in buses.items():
        seen: dict[int, int] = {}
        for i, pid in idx:
            a = hw.parts[pid].get("i2c_address")
            if a is None:
                continue
            if a in seen:
                errors.append(_msg(f"two parts with I2C address 0x{a:02x} on the bus SDA {sda}/SCL {scl}", i))
            seen[a] = i

    if not out["parts"]:
        warnings.append(_msg("no parts yet: the node will boot and connect, but measure nothing"))
    elif not any(hw.parts[p["part"]]["sensor"] != "peripheral" for p in out["parts"]):
        warnings.append(_msg("only peripherals: add a sensor"))
    return {"ok": not errors, "errors": errors, "warnings": warnings, "layout": out}


def layout_crc(layout: dict) -> str:
    return f"{zlib.crc32(json.dumps(layout, sort_keys=True, separators=(',', ':')).encode()):08x}"


# ------------------------------------------------------------------ config blob
def config_lines(node: dict, layout: dict, hw: Hardware, bundle: dict | None) -> list[tuple[str, str]]:
    """Everything the node reads from nbe_cfg except Wi-Fi. `bundle` = provision.bundle() (broker,
    certificates); needed when layout["wifi"] (a USB-only node's certificate is in its gateway)."""
    board = hw.boards[layout["board"]]
    lines = [("node.id", node["node_id"]), ("node.site", node.get("site") or "finger"),
             ("node.board", board.get("board_name") or board["id"]), ("node.layout", layout_crc(layout)),
             ("link.wifi", "1" if layout.get("wifi") else "0")]
    if layout.get("wifi"):
        if not bundle:
            raise HardwareError("a Wi-Fi node needs its credentials")
        lines += [("mqtt.uri", bundle["broker_uri"]), ("mqtt.prefix", bundle["topic_prefix"]),
                  ("mqtt.ca", bundle["broker_ca_mode"])]
        if bundle["broker_ca_mode"] == "pem":
            lines.append(("mqtt.ca_pem", bundle["broker_ca_pem"]))
        if bundle.get("ota_url"):
            lines.append(("ota.url", bundle["ota_url"]))
        lines += [("cert.crt", bundle["client_cert"]), ("cert.key", bundle["client_key"])]
    for i, lp in enumerate(layout["parts"]):
        p = hw.parts[lp["part"]]
        lines.append((f"part.{i}.type", p.get("driver") or p["id"]))
        for role, g in lp["pins"].items():
            lines.append((f"part.{i}.pin.{role}", str(int(g))))
        for k, v in lp["settings"].items():
            lines.append((f"part.{i}.set.{k}", ("1" if v else "0") if isinstance(v, bool) else str(v)))
    return lines


def wifi_lines(networks: list[dict]) -> list[tuple[str, str]]:
    """[{ssid, password, dns, eap_user, eap_identity, eap_domain}] -> wifi.N.* (N = 1..3)."""
    out = []
    for n, w in enumerate([w for w in networks if (w.get("ssid") or "").strip()][:MAX_WIFI], 1):
        out.append((f"wifi.{n}.ssid", w["ssid"].strip()))
        for src, key in (("password", "pass"), ("dns", "dns"), ("eap_user", "eap_user"),
                         ("eap_identity", "eap_id"), ("eap_domain", "eap_domain")):
            if w.get(src):
                out.append((f"wifi.{n}.{key}", str(w[src])))
    return out


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")


def _unesc(v: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "r": "\r"}.get(m.group(1), m.group(1)), v)


def encode_blob(lines: list[tuple[str, str]], size: int = BLOB_SIZE) -> bytes:
    for k, _v in lines:
        if not KEY_RE.match(k):
            raise HardwareError(f"bad config key {k!r}")
    body = "".join(f"{k}={_esc(str(v))}\n" for k, v in lines).encode("utf-8")
    if BLOB_HEADER.size + len(body) > size:
        raise HardwareError(f"config is {len(body)} bytes, the partition holds {size - BLOB_HEADER.size}")
    blob = BLOB_HEADER.pack(BLOB_MAGIC, BLOB_FORMAT, 0, len(body), zlib.crc32(body)) + body
    return blob + b"\xff" * (size - len(blob))


def decode_blob(blob: bytes) -> list[tuple[str, str]]:
    magic, fmt, _flags, n, crc = BLOB_HEADER.unpack_from(blob)
    if magic != BLOB_MAGIC:
        raise HardwareError("no node config (bad magic)")
    if fmt != BLOB_FORMAT:
        raise HardwareError(f"unsupported config format {fmt}")
    body = blob[BLOB_HEADER.size:BLOB_HEADER.size + n]
    if len(body) != n or zlib.crc32(body) != crc:
        raise HardwareError("config CRC mismatch")
    out = []
    for line in body.decode("utf-8").splitlines():
        k, _, v = line.partition("=")
        out.append((k, _unesc(v)))
    return out
