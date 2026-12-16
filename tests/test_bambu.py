"""Bambu P1S driver against a fake MQTT link, FTPS and camera (no printer needed)."""

import ftplib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from app.config import DEFAULT_PRINTERS
from app.printers import PrinterHub, PrinterError
from app.printers import bambu
from app.printers.api import default_tool_map, preflight
from app.printers.bambu import BambuPrinter, ams_mapping

P1S = next(p for p in DEFAULT_PRINTERS if p.id == "p1s")
JPEG = b"\xff\xd8\xff\xe0p1sframe"


def report(**over):
    r = {
        "command": "push_status",
        "gcode_state": "IDLE",
        "print_error": 0,
        "mc_percent": 0,
        "mc_remaining_time": 0,
        "nozzle_temper": 24.5, "nozzle_target_temper": 0,
        "bed_temper": 23.0, "bed_target_temper": 0,
        "subtask_name": "", "gcode_file": "",
        "lights_report": [{"node": "chamber_light", "mode": "off"}],
        "ams": {"ams": [{"id": "0", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "tray_sub_brands": "PLA Basic"},
            {"id": "1", "tray_type": "PETG", "tray_color": "FF0000FF", "tray_sub_brands": "PETG HF"},
            {"id": "2", "tray_type": "PLA", "tray_color": "00AE42FF"},
            {"id": "3"},
        ]}], "tray_now": "255"},
        "vt_tray": {"id": "254", "tray_type": "", "tray_color": "00000000"},
    }
    r.update(over)
    return {"print": r}


class FakeLink:
    def __init__(self, drv):
        self.drv = drv
        self.connected = False
        self.error = ""
        self.sent: list[dict] = []
        self.on_publish = None

    def start(self):
        self.connected = True

    def stop(self):
        self.connected = False

    def publish(self, payload):
        self.sent.append(payload)
        if "pushing" in payload:
            self.drv.on_report(self.state)
        if self.on_publish:
            self.on_publish(payload)


class FakeFTP:
    def __init__(self, store):
        self.files = store

    def store(self, name, fh):
        self.files[name] = fh.read()

    def delete(self, name):
        if name not in self.files:
            raise ftplib.error_perm("550 not found")
        del self.files[name]

    def quit(self):
        pass


def sliced(tmp_path, name="cube_P1S.gcode.3mf"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/plate_1.gcode", "G28\n")
        z.writestr("Metadata/plate_1.json", "{}")
    return path


@pytest.fixture
def p1s(tmp_path, monkeypatch):
    monkeypatch.setattr(bambu.time, "sleep", lambda s: None)
    files: dict[str, bytes] = {}
    holder = {}

    def factory(on_report, on_state):
        link = FakeLink(drv)
        link.state = report()
        holder["link"] = link
        return link

    drv = BambuPrinter(P1S, "192.168.1.51", "01P00TEST", "12345678", link_factory=factory,
                       ftp_factory=lambda: FakeFTP(files), camera=lambda: JPEG,
                       ledger=tmp_path / "uploads-p1s.json", jobs_file=tmp_path / "jobs-p1s.json", keep_files=2)
    drv.files = files
    drv._ensure_link()
    drv.fake = holder["link"]
    return drv


def test_not_configured_without_secrets():
    drv = BambuPrinter(P1S, "192.168.1.51", "", "")
    assert not drv.configured
    assert drv.status.state == "not_set_up"
    assert "PP_P1S_SERIAL" in drv.setup_hint


def test_hub_builds_bambu_from_env(tmp_path):
    hub = PrinterHub(DEFAULT_PRINTERS, env={"PP_P1S_HOST": "h", "PP_P1S_SERIAL": "s", "PP_P1S_ACCESS_CODE": "c"},
                     data=tmp_path)
    drv = hub.get("p1s")
    assert isinstance(drv, BambuPrinter) and drv.configured
    assert drv.ledger == tmp_path / "uploads-p1s.json"


def test_status_from_report(p1s):
    st = p1s.refresh()
    assert st.online and st.state == "idle" and st.heads_settled
    assert [t.name for t in st.temps] == ["Nozzle", "Bed"]
    assert st.light is False
    labels = [(t.index, t.label, t.type, t.loaded) for t in st.toolheads]
    assert labels == [(0, "A1", "PLA", True), (1, "A2", "PETG", True), (2, "A3", "PLA", True),
                      (3, "A4", "", False), (254, "Ext", "", None)]
    assert st.toolheads[1].color == "#FF0000"
    assert {"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}} in p1s.fake.sent


def test_partial_updates_merge(p1s):
    p1s.refresh()
    p1s.on_report({"print": {"gcode_state": "RUNNING", "mc_percent": 42, "mc_remaining_time": 30,
                             "subtask_name": "cube_P1S.gcode.3mf", "layer_num": 10, "total_layer_num": 100}})
    st = p1s.refresh()
    assert st.state == "printing" and st.progress == 0.42 and st.eta_seconds == 1800
    assert st.layer == 10 and st.file == "cube_P1S.gcode.3mf"
    assert len(st.toolheads) == 5  # AMS info kept from the full report


def test_spool_change_asks_for_a_full_report(p1s):
    p1s.refresh()
    pushall = {"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}
    before = p1s.fake.sent.count(pushall)
    # A partial update: tray A4 now has PETG loaded.
    new = report()["print"]
    new["ams"]["ams"][0]["tray"][3] = {"id": "3", "tray_type": "PETG", "tray_color": "0000FFFF"}
    p1s.fake.state = {"print": new}
    p1s.on_report({"print": {"ams": {"ams": [{"id": "0", "tray": [{"id": "3", "tray_type": "PETG"}]}]}}})
    st = p1s.refresh()
    assert not st.heads_settled  # full report asked for; trays may be half-filled until it lands
    assert p1s.fake.sent.count(pushall) == before + 1
    a4 = next(t for t in st.toolheads if t.label == "A4")
    assert (a4.type, a4.color, a4.loaded) == ("PETG", "#0000FF", True)
    assert len(st.toolheads) == 5
    # The full report changed nothing more, so no further full reports are asked for.
    p1s.refresh()
    assert p1s.fake.sent.count(pushall) == before + 1


def test_failed_and_cancelled(p1s):
    p1s.refresh()
    p1s.on_report(report(gcode_state="FAILED", print_error=50348044, subtask_name="a.gcode.3mf"))
    assert p1s.refresh().state == "cancelled"
    p1s.on_report(report(gcode_state="FAILED", print_error=0x07008011, subtask_name="a.gcode.3mf"))
    st = p1s.refresh()
    assert st.state == "failed" and "0700-8011" in st.message


def test_error_explained_in_plain_words(p1s):
    p1s.refresh()
    # AMS run-out while printing: the P1S pauses with 0700-8011 and an HMS entry naming the slot.
    p1s.on_report(report(gcode_state="PAUSE", print_error=0x07008011, subtask_name="a.gcode.3mf",
                         hms=[{"attr": 0x07002000, "code": 0x00020001}]))
    st = p1s.refresh()
    p = st.problem
    assert p["title"] == "Filament ran out" and p["code"] == "0700-8011"
    assert "Slot 1" in p["detail"]
    assert p["link"].endswith("/hmscode/0700_2000_0002_0001")
    assert any("Resume" in f for f in p["fix"])
    assert st.blockers == []  # the matching HMS entry is folded in, not shown twice
    assert st.message.startswith("Filament ran out")


def test_unknown_curated_code_uses_bambu_text(p1s):
    p1s.refresh()
    p1s.on_report(report(gcode_state="PAUSE", print_error=0x0300800F, subtask_name="a.gcode.3mf"))
    p = p1s.refresh().problem
    assert "door" in p["title"].lower() and "e.bambulab.com" in p["link"]
    p1s.on_report(report(gcode_state="PAUSE", print_error=0x0ABC1234, subtask_name="a.gcode.3mf"))
    p = p1s.refresh().problem
    assert p["title"] == "Printer error 0ABC-1234" and p["fix"]


def test_hms_warnings_while_printing(p1s):
    p1s.refresh()
    p1s.on_report(report(gcode_state="RUNNING", subtask_name="a.gcode.3mf",
                         hms=[{"attr": 0x07002000, "code": 0x00020001}, {"attr": 1, "code": 2}]))
    st = p1s.refresh()
    assert st.problem is None and len(st.blockers) == 1
    assert st.blockers[0]["code"] == "0700_2000_0002_0001" and "run out" in st.blockers[0]["title"]


def test_offline_when_not_connected(p1s):
    p1s.fake.connected = False
    p1s.fake.error = "refused"
    st = p1s.refresh()
    assert not st.online and st.message == "refused"


def test_light_and_actions(p1s):
    p1s.refresh()
    p1s.action("light_on")
    assert p1s.fake.sent[-1]["system"]["led_mode"] == "on"
    assert p1s.status.light is True
    p1s.action("pause")
    assert p1s.fake.sent[-1] == {"print": {"sequence_id": "0", "command": "pause"}}
    p1s.action("cancel")
    assert p1s.fake.sent[-1]["print"]["command"] == "stop"
    with pytest.raises(PrinterError):
        p1s.action("dance")


def test_snapshot_cached(p1s):
    data, taken = p1s.snapshot()
    assert data == JPEG and taken


def test_ams_mapping():
    assert ams_mapping({0: 2, 2: 0}) == ([2, -1, 0], True)
    assert ams_mapping({0: 254}) == ([], False)
    assert ams_mapping({}) == ([], False)


def test_start_print_uploads_and_maps(p1s, tmp_path):
    p1s.refresh()

    def started(payload):
        if payload.get("print", {}).get("command") == "project_file":
            p1s.on_report({"print": {"gcode_state": "PREPARE", "subtask_name": payload["print"]["subtask_name"],
                                     "gcode_start_time": "1763000000"}})
    p1s.fake.on_publish = started
    path = sliced(tmp_path)
    remote = p1s.start_print(path, path.name, tool_map={0: 2})
    assert remote == path.name and path.name in p1s.files
    cmd = next(m["print"] for m in p1s.fake.sent if m.get("print", {}).get("command") == "project_file")
    assert cmd["param"] == "Metadata/plate_1.gcode"
    assert cmd["url"] == f"file:///sdcard/{path.name}"
    assert cmd["ams_mapping"] == [2] and cmd["use_ams"] is True
    assert p1s.status.state == "starting"
    jobs = p1s.job_history()
    assert jobs[0]["filename"] == path.name and jobs[0]["status"] == "in_progress"
    assert jobs[0]["start_time"] == 1763000000

    p1s.on_report({"print": {"gcode_state": "FINISH", "mc_percent": 100}})
    p1s.refresh()
    assert p1s.job_history()[0]["status"] == "completed"
    assert json.loads((tmp_path / "jobs-p1s.json").read_text())[0]["status"] == "completed"


def test_start_print_rejects_plain_gcode(p1s, tmp_path):
    p = tmp_path / "x.gcode"
    p.write_text("G28")
    with pytest.raises(PrinterError):
        p1s.start_print(p, p.name)


def test_old_uploads_removed(p1s):
    for n in ("a.gcode.3mf", "b.gcode.3mf", "c.gcode.3mf"):
        p1s.files[n] = b"x"
        p1s.forget_old_uploads(n)
    assert "a.gcode.3mf" not in p1s.files and set(p1s.files) == {"b.gcode.3mf", "c.gcode.3mf"}


def test_preflight_uses_tray_labels(p1s):
    p1s.refresh()
    fl = SimpleNamespace(slot=1, type="PETG", color="#FF0000", grams=5)
    f = SimpleNamespace(kind="sliced3mf", printer="p1s", name="cube.gcode.3mf",
                        info=SimpleNamespace(plates=[SimpleNamespace(filaments=[fl])]))
    pre = preflight(p1s, f)
    assert pre["tool_map"] == {0: 1}  # PETG is in A2
    assert pre["tools"][0]["label"] == "A2" and pre["ok"] and not pre["warnings"]
    pre = preflight(p1s, f, tool_map={0: 0})
    assert "A1 has PLA" in pre["warnings"][0]


def test_single_head_fallback():
    heads = {254: SimpleNamespace(index=254, type="", loaded=None)}
    fl = SimpleNamespace(slot=1, type="PLA")
    assert default_tool_map([fl], heads) == {0: 254}


def test_calibration_waits_for_finish(p1s, monkeypatch):
    p1s.refresh()
    states = iter(["RUNNING", "RUNNING", "IDLE"])

    def step(payload):
        if payload.get("print", {}).get("command") == "calibration":
            assert payload["print"]["option"] == 2
    p1s.fake.on_publish = step
    orig = p1s.refresh

    def refresh():
        try:
            p1s.on_report({"print": {"gcode_state": next(states)}})
        except StopIteration:
            pass
        return orig()
    monkeypatch.setattr(p1s, "refresh", refresh)
    p1s.run_script(p1s.calibration_script(p1s.calibration("bed_level"), {}))


class WatchedLink(FakeLink):
    """A FakeLink with the watchdog hooks the real MqttLink has."""

    def __init__(self, drv):
        super().__init__(drv)
        self.alive = True
        self.down = 0.0
        self.silent = 0.0
        self.stopped = False

    def down_for(self):
        return self.down

    def silent_for(self):
        return self.silent

    def stop(self):
        self.stopped = True
        super().stop()


@pytest.fixture
def watched(tmp_path, monkeypatch):
    monkeypatch.setattr(bambu.time, "sleep", lambda s: None)
    links = []

    def factory(on_report, on_state):
        link = WatchedLink(drv)
        link.state = report()
        links.append(link)
        return link

    drv = BambuPrinter(P1S, "192.168.1.51", "01P00TEST", "12345678", link_factory=factory,
                       ftp_factory=lambda: FakeFTP({}), camera=lambda: JPEG,
                       ledger=tmp_path / "u.json", jobs_file=tmp_path / "j.json")
    drv.links = links
    return drv


def test_stuck_reconnect_gets_a_fresh_link(watched):
    assert watched.refresh().online
    first = watched.links[0]
    first.connected, first.error, first.down = False, "Lost connection (Unspecified error); reconnecting", 10
    st = watched.refresh()
    assert not st.online and "reconnecting" in st.message
    assert len(watched.links) == 1  # a short drop is left to paho
    first.down = bambu.RELINK_DOWN + 1
    st = watched.refresh()
    assert st.online and first.stopped and len(watched.links) == 2


def test_dead_network_thread_gets_a_fresh_link(watched):
    watched.refresh()
    watched.links[0].alive = False
    assert watched.refresh().online
    assert len(watched.links) == 2


def test_silent_link_is_probed_then_replaced(watched):
    watched.refresh()
    link = watched.links[0]
    link.sent.clear()
    link.silent = bambu.QUIET_PROBE + 1
    watched.refresh()
    assert any("pushing" in m for m in link.sent) and len(watched.links) == 1
    link.silent = bambu.QUIET_RELINK + 1
    watched.refresh()
    assert link.stopped and len(watched.links) == 2


def test_mqtt_link_survives_a_bad_report():
    seen = []
    link = bambu.MqttLink("127.0.0.1", "S", "c", seen.append)
    assert link.client.suppress_exceptions

    class Msg:
        payload = b"[1, 2]"

    link._message(None, None, Msg())  # not a dict: ignored
    Msg.payload = b'{"print": {}}'

    def boom(data):
        raise KeyError("x")

    link._on_report = boom
    link._message(None, None, Msg())  # must not raise
    link._on_report = seen.append
    link._message(None, None, Msg())
    assert seen == [{"print": {}}]
    assert not link.alive and link.down_for() >= 0


def test_set_filament_sends_ams_filament_setting(p1s):
    p1s.set_filament(5, "PLA Matte", "", "#112233")
    cmd = p1s.fake.sent[-1]["print"]
    assert cmd["command"] == "ams_filament_setting"
    assert (cmd["ams_id"], cmd["tray_id"], cmd["tray_type"]) == (1, 1, "PLA")
    assert cmd["tray_info_idx"] == "GFL99" and cmd["tray_color"] == "112233FF"
    p1s.set_filament(bambu.EXTERNAL, "PETG", "", "")
    cmd = p1s.fake.sent[-1]["print"]
    assert (cmd["ams_id"], cmd["tray_id"], cmd["tray_info_idx"]) == (255, 254, "GFG99")
    with pytest.raises(PrinterError):
        p1s.set_filament(0, "WOOD", "", "")


def test_rfid_tray_is_tagged():
    t = BambuPrinter._tray(0, {"tray_type": "PLA", "tray_color": "FF0000FF",
                               "tray_uuid": "A1B2C3", "tag_uid": "0000000000000000"}, 1, "255")
    assert t.tagged
    t = BambuPrinter._tray(1, {"tray_type": "PLA", "tray_uuid": "00000000000000000000000000000000"}, 1, "255")
    assert not t.tagged


def test_unknown_filament_head_keeps_its_slot():
    # U1 head whose filament was never set: the file was sliced for it, stay there.
    heads = {0: SimpleNamespace(index=0, type="PLA", loaded=True), 1: SimpleNamespace(index=1, type="", loaded=True),
             2: SimpleNamespace(index=2, type="PLA", loaded=True)}
    fls = [SimpleNamespace(slot=1, type="PLA"), SimpleNamespace(slot=2, type="PLA")]
    assert default_tool_map(fls, heads) == {0: 0, 1: 1}


def test_feed_route_checks_sensor_and_targets_ams(p1s):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.printers.api import make_router

    app = FastAPI()
    hub = PrinterHub([P1S], drivers={"p1s": p1s})
    app.include_router(make_router(hub, None))
    c = TestClient(app)
    r = p1s.fake.state["print"]
    r.update(hw_switch_state=0, ams_status=0)
    r["ams"].update(tray_exist_bits="7", tray_tar="255")
    p1s.refresh()
    url = "/api/printers/p1s/ams/"
    req = dict(confirmed=True, unload=False)
    assert c.post(url + "2", json=dict(req, confirmed=False)).status_code == 400
    assert c.post(url + "254", json=req).status_code == 400
    assert c.post(url + "3", json=req).status_code == 409
    with hub.starting["p1s"]:
        assert c.post(url + "2", json=req).status_code == 409
    res = c.post(url + "2", json=req)
    assert res.json()["status"]["ams_feed"]["busy"]
    assert c.post(url + "2", json=req).status_code == 409
    r.update(hw_switch_state=1, ams_status=768)
    r["ams"].update(tray_now="2")
    p1s.on_report(p1s.fake.state)
    p1s._ams_dirty = False
    assert c.post(url + "2", json=req).status_code == 409
    assert c.post(url + "2", json=dict(req, unload=True)).status_code == 200
    cmds = [v["print"] for v in p1s.fake.sent if "print" in v]
    assert [(x["command"], x["target"], x["slot_id"]) for x in cmds] == [
        ("ams_change_filament", 2, 2), ("ams_change_filament", 255, 255)]


@pytest.mark.parametrize("changes", [
    {"ams_status": 261, "print_error": 134184966}, {"gcode_state": "RUNNING"},
    {"hw_switch_state": 1}, {"hms": [{"code": 131074}]}, {"ams_status": 512},
])
def test_feed_rejects_unsafe_states(p1s, changes):
    r = p1s.fake.state["print"]
    r.update(hw_switch_state=0, ams_status=0)
    r["ams"].update(tray_exist_bits="f", tray_tar="254")
    r.update(changes)
    p1s.refresh()
    if r["ams_status"] == 261:
        assert "External spool" in p1s.status.ams_feed["reason"]
    with pytest.raises(PrinterError):
        p1s.feed_ams(2, False)
    assert not any("print" in cmd for cmd in p1s.fake.sent)


def test_maintenance_endpoints(p1s):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.printers.api import make_router

    app = FastAPI()
    hub = PrinterHub([P1S], drivers={"p1s": p1s})
    app.include_router(make_router(hub, None))
    c = TestClient(app)
    r = p1s.fake.state["print"]
    r.update(hw_switch_state=1, ams_status=768)
    r["ams"].update(tray_exist_bits="7", tray_now="2")
    p1s.refresh()

    def post(tool, value, confirm=True):
        return c.post("/api/printers/p1s/maintenance/" + tool,
                      json=dict(confirmed=confirm, value=value)).status_code

    assert post("nozzle", 240, False) == 400
    assert post("nozzle", 261) == post("bed", 101) == post("gcode", 0) == 409
    assert post("bed", 70) == post("nozzle", 240) == 200
    assert post("extrude", 5) == 409
    r.update(nozzle_temper=240, nozzle_target_temper=240)
    p1s.on_report(p1s.fake.state)
    assert post("extrude", 50) == 409
    assert post("extrude", 5) == 200
    assert post("retract", 5) == 409
    p1s._jog_at -= 5
    assert post("retract", 5) == 200
    p1s._jog_at -= 5
    assert post("cool", 0) == 200
    assert [x["print"]["param"] for x in p1s.fake.sent if "print" in x] == [
        "M140 S70\n", "M104 S240\n", "M83\nG1 E5 F120\n", "M83\nG1 E-5 F120\n", "M104 S0\nM140 S0\n"]
    for changes in [dict(ams_status=261), dict(ams_status=0, gcode_state="PAUSE"),
                    dict(gcode_state="RUNNING"), dict(gcode_state="IDLE", print_error=1)]:
        p1s.on_report({"print": changes})
        assert post("bed", 70) == 409
    p1s._status_at -= 60
    assert post("cool", 0) == 409


def test_cancel_manual_load_only(p1s):
    r = p1s.fake.state["print"]
    r.update(hw_switch_state=0, ams_status=261, print_error=134184966)
    r["ams"].update(tray_exist_bits="f", tray_tar="254")
    p1s.refresh()
    for state, status in [("RUNNING", 261), ("PAUSE", 261), ("IDLE", 0), ("IDLE", 512)]:
        p1s.on_report({"print": {"gcode_state": state, "ams_status": status}})
        with pytest.raises(PrinterError):
            p1s.maintenance("abort", 0)
    p1s.on_report(p1s.fake.state)
    assert p1s.refresh().ams_feed["can_abort"]
    p1s.maintenance("abort", 0)
    assert "Waiting" in p1s.status.ams_feed["reason"]
    with pytest.raises(PrinterError):
        p1s.maintenance("abort", 0)
    assert [cmd["print"] for cmd in p1s.fake.sent if "print" in cmd] == [
        {"command": "ams_control", "param": "abort", "sequence_id": "0"}]
    p1s.on_report({"print": {"ams_status": 0, "print_error": 0}})
    assert not p1s.refresh().ams_feed["can_abort"]


def test_restart_mid_print_keeps_the_same_job(p1s, tmp_path, monkeypatch):
    p1s.refresh()
    p1s.on_report(report(gcode_state="RUNNING", subtask_name="a.gcode.3mf"))
    p1s.refresh()
    assert [j["status"] for j in p1s.job_history()] == ["in_progress"]
    # Print Pantry restarts 20 minutes later; the P1S sends no start time.
    later = bambu.time.time() + 1200
    monkeypatch.setattr(bambu.time, "time", lambda: later)
    p1s._last_gstate = None
    p1s.on_report(report(gcode_state="RUNNING", subtask_name="a.gcode.3mf"))
    p1s.refresh()
    assert [j["status"] for j in p1s.job_history()] == ["in_progress"]


def test_manual_reconnect(watched):
    assert watched.refresh().online
    first = watched.links[0]
    watched._link_state(False)
    assert not watched._report and not watched._got_report.is_set()
    assert watched.reconnect().online
    assert first.stopped and len(watched.links) == 2
