"""Node builder: hardware descriptions + layout checks (sglab.hardware), the nbe_cfg blob, firmware
packages (sglab.firmware.PackageStore) and the builder's API."""
import hashlib
import io
import json
import shutil
import struct
import zipfile
from pathlib import Path

import pytest

from sglab import hardware as H
from sglab.firmware import APP_DESC_MAGIC, FirmwareError, PackageStore

REPO = Path(__file__).resolve().parents[1]
SENSE = "xiao_esp32s3_sense"


@pytest.fixture(scope="module")
def hw():
    h = H.load(REPO)
    assert not h.problems, h.problems
    return h


def pkg(drivers=("max30102", "ov2640", "status_led", "button")):
    return {"profile": "s3-generic", "version": "0.10.0", "drivers": {d: {"max": 1} for d in drivers},
            "limits": {"i2c_buses": 1}}


def msgs(r, kind="errors"):
    return " | ".join(m["msg"] for m in r[kind])


# ---------------------------------------------------------------- descriptions + checks
def test_descriptions_load_and_presets_pass(hw):
    assert {"max30102", "ov2640", "status_led", "button", "mlx90614"} <= set(hw.parts)
    assert len([p for p in hw.parts["ov2640"]["pin"]]) == 15  # 14 camera lines + IR LED: 15 GPIO fields
    for b in hw.boards.values():
        for preset in b["preset"]:
            r = H.check(H.preset_layout(hw, b["id"], preset), hw, pkg())
            assert r["ok"] and not r["warnings"], (b["id"], preset["name"], msgs(r), msgs(r, "warnings"))


def test_new_part_file_is_picked_up(tmp_path, hw):
    shutil.copytree(REPO / "config", tmp_path / "config")
    (tmp_path / "config" / "hardware" / "parts" / "ads1115.toml").write_text('''
id = "ads1115"
name = "ADS1115 ADC"
sensor = "glucose"
bus = "i2c"
i2c_address = 0x48
[[pin]]
role = "sda"
label = "SDA"
kind = "i2c_sda"
[[pin]]
role = "scl"
label = "SCL"
kind = "i2c_scl"
[[pin]]
role = "alert"
label = "ALERT"
kind = "input"
optional = true
''')
    (tmp_path / "config" / "hardware" / "parts" / "broken.toml").write_text('id = "broken"\nbus = "spi"\n')
    h = H.load(tmp_path)
    assert [p["role"] for p in h.parts["ads1115"]["pin"]] == ["sda", "scl", "alert"]
    assert "broken" not in h.parts and any("broken.toml" in p for p in h.problems)
    lay = {"board": SENSE, "parts": [H.new_part(h, SENSE, "ads1115")]}
    assert "isn't connected" in msgs(H.check(lay, h))  # no board default for it: SDA/SCL must be chosen
    lay["parts"][0]["pins"].update(sda=5, scl=6)
    assert H.check(lay, h)["ok"]
    assert "no driver" in msgs(H.check(lay, h, pkg()))  # until the firmware has one


def test_pin_rules(hw):
    lay = H.preset_layout(hw, SENSE, {"parts": ["ov2640", "max30102", "status_led", "button"]})
    cam, ppg, led, btn = lay["parts"]
    ppg["pins"]["int"] = 13                      # the camera's PCLK
    btn["pins"]["button"] = 30                   # flash
    led["pins"]["led"] = 0                       # strapping pin
    r = H.check(lay, hw, pkg())
    e, w = msgs(r), msgs(r, "warnings")
    assert "GPIO13 is used twice" in e and "GPIO30 can't be used" in e
    assert "GPIO0" in w and "strapping" in w
    assert "camera connector" not in w.split("INT")[0]  # the camera on its own connector: no warning


def test_i2c_buses_and_addresses(hw):
    lay = H.preset_layout(hw, SENSE, {"parts": ["max30102", "mlx90614"]})
    assert H.check(lay, hw)["ok"]  # shared SDA/SCL = one bus, different addresses
    lay["parts"][1]["pins"].update(sda=7, scl=8)
    assert H.check(lay, hw)["ok"]  # two buses: the chip has two controllers ...
    assert "this firmware supports 1" in msgs(H.check(lay, hw, pkg(("max30102", "mlx90614"))))
    lay["parts"].insert(0, H.new_part(hw, SENSE, "ov2640"))
    assert "the camera's SCCB takes one" in msgs(H.check(lay, hw))  # ... unless the camera takes one
    lay = H.preset_layout(hw, SENSE, {"parts": ["max30102"]})
    lay["parts"][0]["pins"]["scl"] = 7
    lay["parts"].append(H.new_part(hw, SENSE, "mlx90614"))
    assert "two different I2C buses" in msgs(H.check(lay, hw))


def test_settings_and_counts(hw):
    lay = H.preset_layout(hw, SENSE, {"parts": ["max30102", "max30102"]})
    lay["parts"][0]["settings"].update(sample_rate="123", red_ma_x10=511, pullups="on")
    r = H.check(lay, hw, pkg())
    e = msgs(r)
    assert "Sample rate '123' isn't one of the choices" in e and "outside 0–510" in e and "at most 1 per node" in e
    assert r["layout"]["parts"][0]["settings"]["pullups"] is True  # form value coerced


# ---------------------------------------------------------------- blob
def test_blob_round_trip(hw):
    node = {"node_id": "GLS09", "site": "glasses"}
    lay = H.check(H.preset_layout(hw, SENSE, hw.boards[SENSE]["preset"][0]), hw)["layout"]
    bundle = {"broker_uri": "mqtts://b:8883", "topic_prefix": "nbe", "broker_ca_mode": "bundle", "broker_ca_pem": None,
              "ota_url": "", "client_cert": "-----BEGIN CERTIFICATE-----\nAA\n", "client_key": "k\\ey=\r\n"}
    lines = H.config_lines(node, lay, hw, bundle) + H.wifi_lines(
        [{"ssid": "UCSD-PROTECTED", "password": "p=w\\d\n", "eap_user": "me"}, {"ssid": " "}, {"ssid": "hotspot"}])
    blob = H.encode_blob(lines)
    assert len(blob) == H.BLOB_SIZE and blob[:4] == b"NBEC"
    back = dict(H.decode_blob(blob))
    assert back["cert.key"] == "k\\ey=\r\n" and back["wifi.1.pass"] == "p=w\\d\n" and back["wifi.2.ssid"] == "hotspot"
    assert back["part.0.type"] == "ov2640" and back["part.0.pin.xclk"] == "10" and back["part.0.set.vflip"] == "1"
    usb_only = dict(H.config_lines(node, {**lay, "wifi": False}, hw, None))
    assert usb_only["link.wifi"] == "0" and "cert.key" not in usb_only  # its certificate is in the gateway
    with pytest.raises(H.HardwareError):
        H.decode_blob(blob[:20] + b"X" + blob[21:])


# ---------------------------------------------------------------- packages
def fake_app(project=b"ppg_stream") -> bytes:
    img = bytearray(4096)
    img[0] = 0xE9
    struct.pack_into("<I", img, 0x20, APP_DESC_MAGIC)
    img[0x20 + 16:0x20 + 16 + 10] = b"0.10.0-idf"
    img[0x20 + 48:0x20 + 48 + len(project)] = project
    return bytes(img)


def fake_package(app=None, version="0.10.0-idf", tamper=False) -> bytes:
    images = {"bootloader.bin": (0, b"\xe9boot" * 10), "partition-table.bin": (0x8000, b"\xaa\x50" * 16),
              "ppg_stream.bin": (0x20000, app or fake_app())}
    roles = {"bootloader.bin": "bootloader", "partition-table.bin": "partition_table", "ppg_stream.bin": "app"}
    m = {"v": 1, "profile": "s3-generic", "chip": "esp32s3", "version": version, "commit": "abc1234",
         "flash": {"size": "8MB", "mode": "dio", "freq": "80m"}, "config_partition": {"offset": 0x11000, "size": 0x4000},
         "drivers": {"max30102": {"max": 1}, "ov2640": {"max": 1}, "status_led": {"max": 1}, "button": {"max": 1}},
         "limits": {"i2c_buses": 1},
         "files": [{"name": n, "offset": o, "size": len(b), "sha256": hashlib.sha256(b).hexdigest(), "role": roles[n]}
                   for n, (o, b) in images.items()]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps(m))
        for n, (_o, b) in images.items():
            z.writestr(n, b + (b"x" if tamper and n == "ppg_stream.bin" else b""))
    return buf.getvalue()


def test_package_store(tmp_path):
    st = PackageStore(tmp_path)
    m = st.put(fake_package(), "ada")
    assert st.latest("s3-generic")["version"] == "0.10.0-idf" and st.file("s3-generic", "0.10.0-idf", "ppg_stream.bin")
    assert st.file("s3-generic", "0.10.0-idf", "../../x.bin") is None and m["uploaded_by"] == "ada"
    for bad, why in ((fake_package(tamper=True), "checksum"), (fake_package(app=fake_app(b"other")), "not ppg_stream"),
                     (fake_package(app=fake_app() + b"-----BEGIN PRIVATE KEY-----\n" + b"A" * 64), "private key"),
                     (fake_package(version="../x"), "bad package name"), (b"nope", "not a firmware package")):
        with pytest.raises(FirmwareError, match=why):
            st.put(bad)


# ---------------------------------------------------------------- API
@pytest.fixture
def ada(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from sglab.auth import AuthStore
    from sglab.pki import PKI
    from sglab.settings import load_settings
    from sglab.web.app import create_app

    shutil.copytree(REPO / "config", tmp_path / "config")
    (tmp_path / "config" / "server.toml").write_text(f'''
[auth]
enabled = true
[pki]
dir = "{tmp_path / 'pki'}"
[provisioning]
broker_uri = "mqtts://mqtt.example.org:8883"
''')
    s = load_settings(tmp_path)
    s.data_root.mkdir(parents=True, exist_ok=True)
    PKI(s.pki_dir).init_ca()
    AuthStore(s.db_path).add_user("ada", "correct horse battery", "admin")
    c = TestClient(create_app(s))
    o = {"Origin": "http://testserver"}
    c.post("/login", data={"username": "ada", "password": "correct horse battery", "next": "/"}, headers=o)
    c.headers.update(o)
    return c


def test_builder_api_flow(ada):
    hwj = ada.get("/api/hardware").json()
    assert SENSE in hwj["boards"] and "ov2640" in hwj["parts"] and hwj["packages"] == []
    lay = {"board": SENSE, "wifi": True, "parts": [hwj["defaults"][SENSE][p] for p in ("ov2640", "max30102")]}
    r = ada.post("/api/hardware/check", json={"layout": lay}).json()
    assert r["ok"] and "no firmware package" in msgs(r, "warnings")
    assert ada.put("/api/firmware/packages", content=fake_package()).json()["version"] == "0.10.0-idf"
    r = ada.post("/api/hardware/check", json={"layout": {**lay, "parts": lay["parts"] + [hwj["defaults"][SENSE]["mlx90614"]]}}).json()
    assert not r["ok"] and "no driver" in msgs(r) and r["package"]["version"] == "0.10.0-idf"
    bad = {**lay, "parts": [dict(lay["parts"][1], pins={"sda": 30, "scl": 6})]}
    assert ada.post("/api/nodes", json={"node_id": "GLS09", "site": "glasses", "layout": bad}).status_code == 400
    n = ada.post("/api/nodes", json={"node_id": "gls09", "site": "glasses", "layout": lay}).json()
    assert n["layout"]["parts"][0]["part"] == "ov2640"
    cfg = ada.post("/api/nodes/GLS09/config", json={}).json()
    lines = dict(cfg["lines"])
    assert lines["node.id"] == "GLS09" and "PRIVATE KEY" in lines["cert.key"] and cfg["package"]["config_partition"]["size"] == 0x4000
    assert H.decode_blob(H.encode_blob([tuple(x) for x in cfg["lines"]]))[0] == ("node.id", "GLS09")
    f = cfg["package"]["files"][-1]
    data = ada.get(f"/api/firmware/packages/s3-generic/0.10.0-idf/{f['name']}").content
    assert hashlib.sha256(data).hexdigest() == f["sha256"]
    # change the wiring later: USB only -> no key in the config
    assert ada.put("/api/nodes/GLS09/layout", json={"layout": {**lay, "wifi": False}}).status_code == 200
    assert "cert.key" not in dict(ada.post("/api/nodes/GLS09/config").json()["lines"])
    # a node registered the old way has no layout
    ada.post("/api/nodes", json={"node_id": "FNG09", "site": "finger"})
    assert ada.post("/api/nodes/FNG09/config").status_code == 409
    page = ada.get("/admin/nodes").text
    assert "Node builder" in page and "GLS09" in page
