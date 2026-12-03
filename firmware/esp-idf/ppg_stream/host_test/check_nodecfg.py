"""Node builder end to end on the PC: a layout -> sglab.hardware's config blob -> the firmware's nbe_cfg
parser (sim_nodecfg = the generic hybrid image) -> what the board sends.

    check_nodecfg.py make  <case> <blob.bin>                     write the nbe_cfg blob for a case
    check_nodecfg.py check <case> <usb_out.bin> <stderr.txt>     check the board's output

cases
    camera   USB-only camera glasses (link.wifi=0): GLS09, camera on other settings + IR LED on GPIO4,
             MAX30102 in SpO2 mode at 400/4. Nothing may touch Wi-Fi.
    ppg      PPG only: no camera part, so no camera stream although the image has the driver.
    damaged  a blob with a bad CRC: CONFIG_ERR, and the board runs on its menuconfig values (FNG01).
"""
import struct
import sys
from pathlib import Path

from nbe_gateway.wire import EnvelopeDecoder, VideoFrame, split_records
from sglab import hardware as H
from sglab.framing import FrameReceiver, record_items
from sglab.protocol import Event, Header, Sample, parse_line

ROOT = Path(__file__).resolve().parents[4]
hw = H.load(ROOT)
BUNDLE = {"broker_uri": "mqtts://mqtt.example.org:8883", "topic_prefix": "nbe", "broker_ca_mode": "bundle",
          "broker_ca_pem": None, "ota_url": "https://nbe.example.org/ota", "client_cert": "-----BEGIN CERTIFICATE-----\nX\n",
          "client_key": "-----BEGIN PRIVATE KEY-----\nY\n"}


def layout(case: str) -> dict:
    lay = H.preset_layout(hw, "xiao_esp32s3_sense", {"wifi": False, "parts": ["ov2640", "max30102"]})
    cam, ppg = lay["parts"]
    # the simulated driver gives 240x240 frames: no zoom window (it must be >= the frame size)
    cam["settings"].update(window=0, exposure=200, gain=6, ir_duty=50, fps=15, aec=False)
    cam["pins"]["ir_led"] = 4
    ppg["settings"].update(mode="spo2", sample_rate="400", avg="4", red_ma_x10=120, ir_ma_x10=80)
    if case == "ppg":
        lay["parts"] = [ppg]
    r = H.check(lay, hw)
    assert r["ok"], r["errors"]
    return r["layout"]


def make(case: str, out: str) -> None:
    node = {"node_id": "GLS09", "site": "glasses"}
    blob = bytearray(H.encode_blob(H.config_lines(node, layout(case), hw, BUNDLE) + H.wifi_lines([])))
    if case == "damaged":
        blob[40] ^= 0x01  # one bit in the body: CRC mismatch
    else:
        assert H.decode_blob(bytes(blob))[0] == ("node.id", "GLS09")
    Path(out).write_bytes(blob)


def board_output(usb_path: str) -> tuple[list, list]:
    items = []
    p = Path("frames_mqtt.bin")  # whatever went over Wi-Fi (damaged case: the menuconfig node is hybrid)
    if p.exists():
        rx, raw, i = FrameReceiver(), p.read_bytes(), 0
        while i < len(raw):
            n, = struct.unpack_from("<I", raw, i)
            got, _ = rx.feed_items(raw[i + 4:i + 4 + n], now=i)
            items += got
            i += 4 + n
    dec = EnvelopeDecoder()
    for kind, item in dec.feed(Path(usb_path).read_bytes()):
        assert kind == "records", f"text outside envelopes: {item!r}"
        for _off, k, body in split_records(item):
            items += record_items(k, body)
    assert dec.stats["bad_crc"] == 0, dec.stats
    msgs = [parse_line(x) for x in items if isinstance(x, str)]
    return msgs, [x for x in items if isinstance(x, VideoFrame)]


def check(case: str, usb_path: str, log_path: str) -> None:
    msgs, frames = board_output(usb_path)
    log = Path(log_path).read_text()
    heads = [m for m in msgs if isinstance(m, Header)]
    ppg = [h for h in heads if "sid" not in h.extra]
    cam = [h for h in heads if h.extra.get("stream") == "cam"]
    events = [m for m in msgs if isinstance(m, Event)]
    samples = [m for m in msgs if isinstance(m, Sample)]
    assert ppg and samples, "PPG header and samples"
    if case == "damaged":
        assert any(e.code == "CONFIG_ERR" and "CRC" in e.text for e in events), [e.code for e in events]
        assert {h.dev for h in heads} == {"FNG01"} and "cfg" not in ppg[-1].extra, "menuconfig identity"
        assert "from_blob 0" in log
        print(f"nodecfg damaged: CONFIG_ERR, ran as FNG01 on menuconfig values, {len(samples)} samples")
        return
    raw = Path(f"nodecfg_{case}.bin").read_bytes()
    blob = H.decode_blob(raw)
    want_crc = f"{struct.unpack_from('<I', raw, 12)[0]:08x}"  # the header's CRC of the body
    h = ppg[-1]
    assert {x.dev for x in heads} == {"GLS09"}, {x.dev for x in heads}
    assert h.extra["site"] == "glasses" and h.extra["board"] == "XIAO-ESP32S3-Sense", h.extra
    assert h.extra["cfg"] == want_crc and h.extra["layout"] == dict(blob)["node.layout"], h.extra
    assert h.channels == ["ir", "red"] and h.extra["sr"] == "400" and h.extra["avg"] == "4", (h.channels, h.extra)
    assert h.fs == 100 and h.extra["led_ma"] == "8.0|12.0", (h.fs, h.extra)
    assert "wifi 0" in log and not any(e.code == "LINK" and e.text == "wifi" for e in events)
    seqs = sorted({s.seq for s in samples})
    assert seqs == list(range(0, seqs[-1] + 1)), "PPG samples complete over USB"
    if case == "camera":
        c = cam[-1].extra
        assert (c["exposure"], c["gain"], c["ir"], c["aec"], c["site"]) == ("200", "6", "50", "0", "glasses"), c
        assert "IR LED gpio 4 duty" in log, log
        fseq = sorted({f.seq for f in frames})
        assert frames and fseq == list(range(0, fseq[-1] + 1)), "camera frames complete"
        print(f"nodecfg camera: GLS09 USB only, cfg {want_crc}, {len(seqs)} samples, {len(fseq)} frames, IR LED on GPIO4")
    else:
        assert not cam and not frames, "no camera part: no camera stream"
        print(f"nodecfg ppg: GLS09, no camera stream, {len(seqs)} samples")


if __name__ == "__main__":
    if sys.argv[1] == "make":
        make(sys.argv[2], sys.argv[3])
    else:
        check(sys.argv[2], sys.argv[3], sys.argv[4])
