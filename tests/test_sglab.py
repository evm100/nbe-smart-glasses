"""Acquisition protocol, recorder, catalog, processing and web API."""
import json
import shutil
import time
from pathlib import Path

import pytest

from sglab.catalog import Catalog
from sglab.commands import CommandError, parse_command
from sglab.protocol import Event, Header, ProtocolError, Sample, encode, parse_line
from sglab.recorder import Recording
from sglab.settings import load_settings

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- protocol
def test_protocol_roundtrip():
    h = parse_line(encode("H,proto=1,dev=FNG01,fw=0.1,fs=400,ch=ir|red,led_ma=6.4|6.4"))
    assert isinstance(h, Header) and h.fs == 400 and h.channels == ["ir", "red"] and h.extra["led_ma"] == "6.4|6.4"
    d = parse_line(encode("D,7,123456,1000,2000"))
    assert isinstance(d, Sample) and d.seq == 7 and d.values == [1000, 2000]
    e = parse_line(encode("E,99,BTN,"))
    assert isinstance(e, Event) and e.code == "BTN"
    assert parse_line("hello from debug print") is None


def test_protocol_rejects_corruption():
    line = encode("D,7,123456,1000,2000")
    with pytest.raises(ProtocolError) as ei:
        parse_line(line.replace("1000", "1001"))
    assert ei.value.kind == "checksum"
    with pytest.raises(ProtocolError):
        parse_line("$D,7,123456,1000,2000")  # no checksum


def test_doc_examples_have_valid_checksums():
    text = (REPO / "firmware" / "PROTOCOL.md").read_text()
    lines = [l.strip() for l in text.splitlines() if l.strip().startswith("$") and "*" in l and "<" not in l]
    assert len(lines) >= 4
    for l in lines:
        parse_line(l)  # raises if a doc example is wrong


# ---------------------------------------------------------------- commands
@pytest.mark.parametrize("text,kind,vals", [
    ("bp 120/80", "bp", {"sys_mmhg": 120, "dia_mmhg": 80}),
    ("bp 118 76 70", "bp", {"sys_mmhg": 118, "dia_mmhg": 76, "hr_bpm": 70}),
    ("ox 97 64", "spo2", {"spo2_pct": 97, "hr_bpm": 64}),
    ("m start cold pressor", "marker", {"label": "start cold pressor"}),
    ("c", "cuff_start", {}),
])
def test_commands(text, kind, vals):
    action, p = parse_command(text)
    assert action == "event" and p["kind"] == kind
    for k, v in vals.items():
        assert p[k] == v


@pytest.mark.parametrize("text", ["bp 80/120", "bp 400/80", "ox 120", "m", "xyz"])
def test_commands_reject(text):
    with pytest.raises(CommandError):
        parse_command(text)


# ---------------------------------------------------------------- recorder + catalog
@pytest.fixture()
def lab(tmp_path):
    shutil.copytree(REPO / "config", tmp_path / "config")
    (tmp_path / "config" / "server.toml").unlink(missing_ok=True)  # a developer's own deployment config
    s = load_settings(tmp_path)
    return s, Catalog(s.db_path, s.data_root)


def _record(s, devices, seconds, sim=None, events=()):
    rec = Recording(s, [s.device(d) for d in devices], sim_kw=sim or {})
    warnings = rec.start({"subject_id": "S001", "title": "rest"})
    assert not warnings
    t0 = time.monotonic()
    for t, kind, kw in events:
        time.sleep(max(0, t - (time.monotonic() - t0)))
        rec.add_event(kind, **kw)
    time.sleep(max(0, seconds - (time.monotonic() - t0)))
    rec.stop()
    return rec


def test_record_two_devices_and_catalog(lab):
    s, cat = lab
    rec = _record(s, ["sim", "sim_glasses"], 4.0, events=[(1.0, "bp", {"sys_mmhg": 120, "dia_mmhg": 80})])
    dest, doc = rec.finalize({"subject_id": "S001", "title": "rest", "trial": 1, "quality": "good", "keep": True})
    assert dest.name.endswith("_S001_T01_rest") and dest.parent == s.raw_dir
    assert not any(s.incoming_dir.iterdir())
    files = {p.name for p in dest.iterdir()}
    assert {"session.json", "events.csv", "finger_SIMF01.csv", "glasses_SIMG01.csv",
            "finger_SIMF01.rawlog", "glasses_SIMG01.rawlog"} <= files
    for st in doc["streams"]:
        assert st["stats"]["n_samples"] > 250            # ~100 Hz for ~3 s
        assert st["stats"]["n_dropped_seq"] == 0
        assert abs(st["clock_fit"]["b"] - 1) < 0.01      # device and PC clocks agree
    sid = cat.upsert_session(dest)
    x = cat.session(sid)
    assert len(x["streams"]) == 2
    assert [e["kind"] for e in x["events"] if e["kind"] == "bp"] == ["bp"]
    assert cat.next_trial("S001") == 2
    # reindex from files alone gives the same catalog
    s.db_path.unlink()
    cat2 = Catalog(s.db_path, s.data_root)
    assert cat2.reindex() == 1 and cat2.session(sid)["streams"][1]["n_samples"] > 250


def test_session_id_is_date_subject_trial_title():
    from datetime import datetime, timezone

    from sglab.recorder import make_session_id
    t = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)
    day = t.astimezone().strftime("%Y%m%d")
    assert make_session_id(t, {"subject_id": "S004", "trial": 3, "title": "Walk + stairs"}) == f"{day}_S004_T03_Walk-stairs"
    assert make_session_id(t, {"subject_id": "S004", "trial": 3}) == f"{day}_S004_T03"
    long = make_session_id(t, {"subject_id": "S004", "trial": 1, "title": "x" * 31 + " yz" + "q" * 20})
    assert long == f"{day}_S004_T01_" + "x" * 31  # capped, no dangling separator


def test_catalog_titles_and_old_schema(lab, tmp_path):
    import sqlite3
    s, cat = lab
    for i, (meta) in enumerate([{"subject_id": "S001", "title": "Walk and stairs", "trial": 1},
                                {"subject_id": "S001", "protocol": "rest", "trial": 4}]):
        f = s.raw_dir / f"sess{i}"
        f.mkdir(parents=True)
        (f / "session.json").write_text(json.dumps({"session_id": f.name, "metadata": meta, "started_at": f"2026-12-0{i + 1}"}))
        cat.upsert_session(f)
    assert cat.next_trial("S001") == 5  # per subject, whatever the title/protocol
    assert [r["session_id"] for r in cat.sessions(title="stairs")] == ["sess0"]
    assert [r["session_id"] for r in cat.sessions(title="res")] == ["sess1"]  # old sessions: their protocol
    assert cat.sessions(title="%") == []
    # a catalog from before titles gets the column
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, subject_id TEXT, protocol TEXT, trial INTEGER, "
                "started_at TEXT, duration_s REAL, status TEXT, quality TEXT, operator TEXT, notes TEXT, path TEXT, "
                "extra TEXT, indexed_at TEXT)")
    con.commit(); con.close()
    old = Catalog(db, s.data_root)
    old.upsert_session(s.raw_dir / "sess0")
    assert old.sessions()[0]["title"] == "Walk and stairs"


def test_trial_form_title_rules(lab):
    from fastapi.testclient import TestClient
    from sglab.web.app import create_app

    s, cat = lab
    cat.upsert_subject({"subject_id": "S001"})
    c = TestClient(create_app(s))
    page = c.get("/trial/new").text
    assert 'name="title"' in page and 'maxlength="32"' in page and "<textarea" in page
    assert 'name="protocol"' not in page and 'name="posture"' not in page and 'name="room_temp_c"' not in page
    assert 'name="operator"' not in page  # the operator is the account that starts the trial
    base = {"devices": ["sim"], "subject_id": "S001", "trial": "1", "operator": "EV"}
    r = c.post("/trial/start", data=base)
    assert r.status_code == 400 and "Title is required" in r.text
    r = c.post("/trial/start", data={**base, "title": "x" * 33})
    assert r.status_code == 400 and "at most 32 characters" in r.text
    assert c.get("/api/trials").json() == []


def test_rename_malformed_subject(lab):
    s, cat = lab
    folder = s.raw_dir / "20261013_221650_S002---Victor_rest_T01"
    folder.mkdir(parents=True)
    (folder / "session.json").write_text(json.dumps({
        "session_id": folder.name, "metadata": {"subject_id": "S002 - Victor", "title": "rest", "trial": 1},
        "subject": {"subject_id": "S002 - Victor", "sex": "M"}, "streams": []}))
    sid = cat.upsert_session(folder)
    cat.upsert_subject({"subject_id": "S002 sam"})
    assert cat.next_subject_id() == "S003"           # malformed ids still reserve their number
    with pytest.raises(ValueError):
        cat.rename_subject("S002 - Victor", "Victor")
    assert cat.rename_subject("S002 - Victor", "S002", dry_run=True) == [sid]
    assert cat.subject("S002") is None
    assert cat.rename_subject("S002 - Victor", "S002") == [sid]
    assert cat.subject("S002 - Victor") is None and cat.subject("S002")["sex"] == "M"
    assert cat.session(sid)["subject_id"] == "S002"
    with pytest.raises(ValueError):
        cat.rename_subject("S002 sam", "S002")        # taken
    # the new id is in the files, so a reindex keeps it
    s.db_path.unlink()
    cat2 = Catalog(s.db_path, s.data_root)
    cat2.reindex()
    assert cat2.session(sid)["subject_id"] == "S002" and cat2.subject("S002")["sex"] == "M"


def test_delete_subject_with_discarded_sessions(lab):
    s, cat = lab
    def session(name, subj, status):
        folder = s.raw_dir / name
        folder.mkdir(parents=True)
        (folder / "session.json").write_text(json.dumps({
            "session_id": name, "status": status, "streams": [],
            "metadata": {"subject_id": subj, "title": "rest", "trial": 1}, "subject": {"subject_id": subj}}))
        return cat.upsert_session(folder)
    gone = session("20261016_230237_S002-sam_rest_T01", "S002 sam", "discard")
    (s.data_root / "processed" / gone / "finger").mkdir(parents=True)
    session("20261013_221650_S001_rest_T01", "S001", "ok")
    with pytest.raises(ValueError):
        cat.delete_subject("S001")                     # has a kept session
    assert cat.delete_subject("S002 sam", dry_run=True) == [gone] and cat.subject("S002 sam")
    assert cat.delete_subject("S002 sam") == [gone]
    assert cat.subject("S002 sam") is None and cat.session(gone) is None
    assert (s.raw_dir / "_deleted" / gone / "session.json").exists()
    assert not (s.data_root / "processed" / gone).exists()
    # and it stays gone after a reindex
    assert cat.reindex() == 1 and cat.subject("S002 sam") is None


def test_live_rate_ignores_burst_delivery(tmp_path):
    """MQTT bursts: 1 s of samples arrives at once; the live rate must still read ~400, and
    real loss must still show."""
    from sglab.recorder import StreamWorker

    class Src:
        port = "mqtt://N1"

        def write(self, cmd):
            pass

    w = StreamWorker(Src(), "finger", tmp_path, time.monotonic_ns())
    w._open_csv = lambda hdr: setattr(w, "_writer", type("W", (), {"writerow": lambda self, r: None})())
    w._handle(encode("H,proto=1,dev=N1,fw=x,fs=400,ch=ir"), 0.0)
    assert w._device_rate() is None
    q = 0
    for burst in range(8):                       # 8 bursts of 1 s, all lines of a burst at one PC time
        for _ in range(400):
            if not (burst == 6 and q % 4 == 0):  # burst 6 loses a quarter of its samples
                w._handle(encode(f"D,{q},{1_000_000 + q * 2500},{q}"), burst + 1.3)
            q += 1
        if burst == 5:
            assert w._device_rate() == pytest.approx(400)
    assert w._device_rate() == pytest.approx((4 * 400 + 300) / 5)


def test_link_faults_are_counted(lab):
    s, cat = lab
    rec = _record(s, ["sim"], 3.0, sim={"drop_prob": 0.05, "corrupt_prob": 0.05, "seed": 3})
    st = rec.workers[0].summary()["stats"]
    assert st["n_checksum_err"] > 0
    assert st["n_dropped_seq"] > 0  # dropped lines and corrupted lines both leave seq gaps


def test_process_and_web_api(lab):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from sglab.processing import process_session
    from sglab.web.app import create_app

    s, cat = lab
    rec = _record(s, ["sim"], 35.0, events=[(4, "cuff_start", {"label": "cuff inflation started"}),
                                            (20, "bp", {"sys_mmhg": 121, "dia_mmhg": 79, "hr_bpm": 72})])
    dest, _ = rec.finalize({"subject_id": "S001", "title": "rest", "trial": 1, "keep": True})
    sid = cat.upsert_session(dest)
    res = process_session(s, cat, sid, log=lambda *_: None)
    assert res[0]["status"] == "ok"
    assert abs(res[0]["layer2"]["median_hr_bpm"] - 72) < 3
    assert process_session(s, cat, sid, log=lambda *_: None) == []  # up to date -> skipped

    c = TestClient(create_app(s))
    assert c.get("/").status_code == 200 and sid in c.get("/").text
    assert c.get(f"/sessions/{sid}").status_code == 200
    assert c.get("/subjects").status_code == 200
    stream = cat.session(sid)["streams"][0]["stream"]
    sig = c.get(f"/api/sessions/{sid}/signal", params={"stream": stream}).json()
    assert len(sig["t"]) > 1000 and sig["unit"] == "AC/DC (%)"
    # processed time is mapped onto the session clock (recording starts ~1 s in)
    assert 0 < sig["t"][0] < 5
    raw = c.get(f"/api/sessions/{sid}/signal", params={"stream": stream, "source": "raw", "max_points": 500}).json()
    assert len(raw["t"]) <= 500
    hr = c.get(f"/api/sessions/{sid}/hr").json()
    assert hr and len(hr[0]["beats_t"]) > 20
    ep = c.get(f"/api/sessions/{sid}/epochs", params={"stream": stream}).json()
    assert "dia_rel" in ep["features"]
    assert c.get("/files/../config/lab.toml").status_code == 404

    # Layer 3: the reading's window [cuff_start - 15 s, result] summarised from the processed beats
    from sglab import dataset

    m = dataset.build(s, cat, "bp", log=lambda *_: None)
    assert m["summary"]["kinds"]["bp"]["roles"]["finger"] == {"rows": 1, "valid": 1, "subjects": 1, "sessions": 1}
    import pandas as pd
    rows = pd.read_csv(s.data_root / "datasets" / "bp" / "rows.csv")
    r = rows.iloc[0]
    assert r["sys_mmhg"] == 121 and r["cuff_found"] and r["subject"] == "S001" and r["clock"] == "pc"
    assert abs(r["t_cuff_start"] - 4) < 1 and abs(r["t_ref"] - 20) < 1
    assert abs(r["hr_mean_bpm"] - 72) < 3 and r["n_good"] >= 10 and "dia_rel_med" in rows
    assert dataset.list_datasets(s)[0]["sessions"][0]["runs"][0]["stream"] == r["stream"]


def test_startup_glitch_rows():
    import numpy as np

    from sglab.processing import startup_glitch_rows

    # fw <= 0.6.0 START with FIFO_OVF (as FNG01 in T12): one read of 32 slots stamped back from the read
    # time, then the next read (7 samples) repeats the newest slots, stamped earlier than seq 31
    bad = [1000 + 2500 * (k - 31) for k in range(32)] + [1000 - 6500 + 2500 * k for k in range(7)]
    bad += [bad[-1] + 2500 * (k + 1) for k in range(20)]
    good = [500_000 + 2500 * k for k in range(60)]  # a clean START (as HED01)
    seq = np.array(list(range(59)) + list(range(60)) + list(range(59)))
    t = np.array(bad + good + [2_000_000 + v for v in bad])  # second bad epoch after an auto-restart
    drop = startup_glitch_rows(seq, t)
    assert drop.sum() == 64
    assert drop[:32].all() and not drop[32:59 + 60].any() and drop[119:151].all() and not drop[151:].any()
    assert (np.diff(t[~drop][:59 - 32]) > 0).all()  # what is left runs forward in time


# ---------------------------------------------------------------- web-controlled trial
def test_web_trial_lifecycle(lab):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from sglab.web.app import create_app

    s, cat = lab
    c = TestClient(create_app(s))
    assert c.get("/trial/new").status_code == 200
    assert c.get("/api/trials").json() == []
    devs = {d["key"]: d for d in c.get("/api/devices").json()["devices"]}
    assert devs["sim"]["available"] and devs["sim"]["kind"] == "sim"

    # validation errors re-render the form instead of starting
    r = c.post("/trial/start", data={"devices": ["sim"], "subject_id": "S404", "title": "rest",
                                     "trial": "1", "operator": "EV"})
    assert r.status_code == 400 and "unknown subject" in r.text and c.get("/api/trials").json() == []

    r = c.post("/trial/start", data={"devices": ["sim", "sim_glasses"], "subject_id": "__new__",
                                     "new_subject_id": "S077", "subj_sex": "F", "subj_age_years": "30",
                                     "title": "cold pressor", "trial": "1",
                                     "operator": "EV"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/trials/")
    tid = r.headers["location"].rsplit("/", 1)[1]
    api = f"/api/trials/{tid}"
    assert cat.subject("S077")["age_years"] == 30
    # the devices are now busy: a second trial can't take them, but the form still loads
    busy = {d["key"]: d for d in c.get("/api/devices").json()["devices"]}
    assert busy["sim"]["busy"]["trial"] == tid and not busy["sim"]["available"]
    r2 = c.post("/trial/start", data={"devices": ["sim"], "subject_id": "S077", "title": "rest", "trial": "2", "operator": "EV"})
    assert r2.status_code == 400 and "already in use" in r2.text
    assert "Recording" in c.get("/").text  # banner on every page

    time.sleep(2.0)
    st = c.get(api).json()
    assert st["state"] == "recording" and len(st["streams"]) == 2
    assert abs(st["t0_unix"] + st["elapsed_s"] - time.time()) < 2  # the page's real times: t0 + t_s
    assert all(x["samples"] > 50 for x in st["streams"])
    live = c.get(api + "/live").json()
    assert len(live) == 2 and len(live[0]["t"]) > 50
    # incremental: only points after the cursors, none twice
    time.sleep(0.3)
    more = c.get(api + "/live", params={"after": ",".join(str(x["next"]) for x in live)}).json()
    assert all(m["next"] >= x["next"] for m, x in zip(more, live)) and len(more[0]["t"]) > 0
    assert more[0]["t"][0] > live[0]["t"][-1] - 0.05 and more[0]["now"] >= live[0]["now"]
    assert c.get(api + "/live", params={"after": "x"}).status_code == 400
    page = c.get(f"/trials/{tid}").text
    assert "Stop" in page and "Single marker" in page and "const CAM_EXP_MAX = 120, CAM_GAIN_MAX = 10;" in page

    assert c.post(api + "/event", json={"kind": "bp", "sys_mmhg": 120, "dia_mmhg": 80}).status_code == 200
    bad = c.post(api + "/event", json={"kind": "bp", "sys_mmhg": 70, "dia_mmhg": 90})
    assert bad.status_code == 400 and "diastolic" in bad.json()["error"]
    assert c.post(api + "/event", json={"kind": "marker", "label": "x"}).status_code == 200

    assert c.post(api + "/stop").json()["state"] == "stopped"
    assert c.get("/api/devices").json()["devices"][0]["busy"] is None  # released at stop
    assert "Save session" in c.get(f"/trials/{tid}").text
    r = c.post(f"/trials/{tid}/finish", data={"quality": "good", "notes": "api test", "keep": "on"},
               follow_redirects=False)
    assert r.status_code == 303
    sid = r.headers["location"].rsplit("/", 1)[1]
    x = cat.session(sid)
    assert x["subject_id"] == "S077" and x["notes"] == "api test" and x["status"] == "ok"
    assert len(x["streams"]) == 2
    assert [e["kind"] for e in x["events"] if e["source"] == "operator"] == ["bp", "marker"]
    assert c.get("/api/trials").json() == []
    assert c.get(f"/trials/{tid}", follow_redirects=False).headers["location"] == f"/sessions/{sid}"
    assert c.get(api).status_code == 410


def test_two_trials_at_once(lab):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from sglab.web.app import create_app

    s, cat = lab
    cat.upsert_subject({"subject_id": "S001"})
    cat.upsert_subject({"subject_id": "S002"})
    c = TestClient(create_app(s))
    base = {"title": "rest", "trial": "1", "operator": "EV"}
    tids = []
    for dev, subj in (("sim", "S001"), ("sim_glasses", "S002")):
        r = c.post("/trial/start", data={**base, "devices": [dev], "subject_id": subj}, follow_redirects=False)
        assert r.status_code == 303, r.text
        tids.append(r.headers["location"].rsplit("/", 1)[1])
    assert len(c.get("/api/trials").json()) == 2
    time.sleep(1.5)
    sids = []
    for tid in tids:
        assert c.post(f"/api/trials/{tid}/stop").status_code == 200
        r = c.post(f"/trials/{tid}/finish", data={"quality": "good", "keep": "on"}, follow_redirects=False)
        sids.append(r.headers["location"].rsplit("/", 1)[1])
    assert {cat.session(x)["subject_id"] for x in sids} == {"S001", "S002"}


def test_token_gate(lab):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from sglab.web.app import create_app

    s, _ = lab
    c = TestClient(create_app(s, token="secret123"))
    assert c.get("/").status_code == 401
    assert c.get("/api/trials").status_code == 401
    r = c.get("/?token=secret123", follow_redirects=False)
    assert r.status_code == 303 and "sglab_token" in r.headers["set-cookie"]
    c.cookies.set("sglab_token", "secret123")
    assert c.get("/").status_code == 200
    assert TestClient(create_app(s, token="secret123")).get(
        "/api/trials", headers={"x-sglab-token": "secret123"}).status_code == 200


def test_lost_header_is_requested_again(tmp_path):
    """The H line got lost (node buffer overflowed): samples arrive without it, so keep asking."""
    from sglab import recorder
    from sglab.recorder import StreamWorker

    class Src:
        port = "mqtt://N1"
        sent = []

        def write(self, cmd):
            self.sent.append(cmd)

    w = StreamWorker(Src(), "finger", tmp_path, time.monotonic_ns())
    for q in range(3):
        w._handle(encode(f"D,{q},{q * 2500},{q}"), 0.0)
    assert Src.sent == ["INFO"]
    w._last_info_mono -= recorder.INFO_EVERY_S
    w._handle(encode("D,3,7500,3"), 0.0)
    assert Src.sent == ["INFO", "INFO"] and w.stats["n_pre_header"] == 4
