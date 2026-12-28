"""Printer control against a fake Moonraker (no real printer needed)."""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import DEFAULT_PRINTERS, Settings
from app.main import create_app
from app.printers import PrinterHub
from app.printers.api import same_material
from app.printers.moonraker import MoonrakerPrinter

from test_library import by_name  # noqa: F401  (also loads the demo library helpers)
from test_library import library  # noqa: F401  pytest fixture

U1 = next(p for p in DEFAULT_PRINTERS if p.id == "u1")
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


class FakeMoonraker:
    def __init__(self):
        self.state = "standby"
        self.types = ["PLA", "PETG", "PLA", "TPU"]
        self.exist = [True, True, True, False]
        self.calls: list[str] = []
        self.uploaded: list[tuple[str, int]] = []
        self.started: list[str] = []
        self.deleted: list[str] = []
        self.wakes = 0
        self.rpc_calls = []
        self.light = 0.0
        self.gcode: list[str] = []

    def status(self):
        return {
            "webhooks": {"state": "ready", "state_message": "Printer is ready"},
            "print_stats": {
                "state": self.state,
                "filename": "bin.gcode" if self.state != "standby" else "",
                "print_duration": 600.0,
                "message": "",
                "info": {"current_layer": 12, "total_layer": 80},
            },
            "virtual_sdcard": {"progress": 0.25},
            "display_status": {"progress": 0.25},
            "heater_bed": {"temperature": 60.2, "target": 60.0},
            "led cavity_led": {"color_data": [[0.0, 0.0, 0.0, self.light]]},
            "toolhead": {"extruder": "extruder1"},
            "extruder": {"temperature": 219.6, "target": 220.0},
            "extruder1": {"temperature": 30.0, "target": 0.0},
            "extruder2": {"temperature": 29.0, "target": 0.0},
            "extruder3": {"temperature": 28.0, "target": 0.0},
            "print_task_config": {
                "filament_type": self.types,
                "filament_vendor": ["Snapmaker", "Generic", "Polymaker", ""],
                "filament_color_rgba": ["FF0000FF", "00FF00FF", "0000FFFF", "FFFFFFFF"],
                "filament_exist": self.exist,
            },
        }

    rpc_calls: list = []
    old_firmware = False

    def rpc(self, method, params, timeout=5.0):
        from app.printers.moonraker import RpcError

        self.rpc_calls.append((method, params))
        if method == "server.files.start_local_print":
            if self.old_firmware:
                raise RpcError("Method not found", -32601)
            self.started.append(params["path"])
            self.state = "printing"
            return {"state": "success"}
        return None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if path == "/printer/objects/query":
            return httpx.Response(200, json={"result": {"status": self.status()}})
        if path == "/server/files/metadata":
            return httpx.Response(200, json={"result": {"estimated_time": 4000}})
        if path == "/server/files/camera/monitor.jpg":
            return httpx.Response(200, content=JPEG, headers={"Last-Modified": "Thu, 12 Nov 2026 21:00:00 GMT"})
        if path == "/server/files/upload":
            body = request.read()
            assert b'name="print"\r\n\r\nfalse' in body
            self.uploaded.append(("bin.gcode", len(body)))
            return httpx.Response(201, json={"result": {"item": {"path": "bin_2x1_U1_4color.gcode", "root": "gcodes"}}})
        if request.method == "DELETE" and path.startswith("/server/files/gcodes/"):
            self.deleted.append(path.split("/server/files/gcodes/", 1)[1])
            return httpx.Response(200, json={"result": {"item": {}}})
        if path == "/printer/gcode/script":
            script = request.url.params["script"]
            self.gcode.append(script)
            if script.startswith("SET_LED"):
                self.light = 1.0 if "WHITE=1" in script else 0.0
            return httpx.Response(200, json={"result": "ok"})
        if path == "/printer/print/start":
            self.started.append(request.url.params["filename"])
            self.state = "printing"
            return httpx.Response(200, json={"result": "ok"})
        if path == "/printer/print/resume" and getattr(self, "resume_error", ""):
            return httpx.Response(400, json={"error": {"code": 400, "message": self.resume_error}})
        if path in ("/printer/print/pause", "/printer/print/cancel", "/printer/print/resume"):
            self.state = {"pause": "paused", "cancel": "cancelled", "resume": "printing"}[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"result": "ok"})
        return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})


@pytest.fixture()
def fake():
    return FakeMoonraker()


@pytest.fixture()
def u1(fake):
    def wake():
        fake.wakes += 1

    return MoonrakerPrinter(U1, "http://u1.test:7125", transport=httpx.MockTransport(fake.handler), wake_camera=wake,
                            rpc=fake.rpc)


@pytest.fixture()
def pclient(tmp_path, library, u1):  # noqa: F811
    settings = Settings(library=library, data=tmp_path / "data", password="", scan_interval=0)
    hub = PrinterHub(settings.printers, env={}, drivers={"u1": u1})
    app = create_app(settings, background_scan=False, printers=hub)
    with TestClient(app) as c:
        yield c


def u1_file(client, model="Gridfinity Bin 2x1"):
    m = client.get(f"/api/models/{by_name(client, model)['id']}").json()
    return next(f for f in m["files"] if f["printer"] == "u1")


# ---------------------------------------------------------------- driver


def test_status_parsing(u1, fake):
    fake.state = "printing"
    st = u1.refresh()
    assert st.online and st.state == "printing"
    assert st.progress == 0.25 and st.layer == 12 and st.total_layers == 80
    assert st.eta_seconds == pytest.approx(3000)
    assert [t.name for t in st.temps] == ["T1", "T2", "T3", "T4", "Bed"]
    assert st.temps[0].target == 220.0
    heads = st.toolheads
    assert [h.type for h in heads] == ["PLA", "PETG", "PLA", "TPU"]
    assert heads[0].color == "#FF0000"
    assert heads[1].active and not heads[0].active
    assert heads[3].loaded is False


def test_offline_when_unreachable():
    def boom(request):
        raise httpx.ConnectError("no route to host")

    p = MoonrakerPrinter(U1, "http://u1.test:7125", transport=httpx.MockTransport(boom), wake_camera=lambda: None)
    st = p.refresh()
    assert not st.online and st.state == "offline" and "no route" in st.message


def test_klippy_error_reported(u1, fake):
    orig = fake.status

    def broken():
        s = orig()
        s["webhooks"] = {"state": "shutdown", "state_message": "MCU 'mcu' shutdown: Timer too close"}
        return s

    fake.status = broken
    st = u1.refresh()
    assert st.state == "error" and "Timer too close" in st.message


def test_snapshot_wakes_camera_once(u1, fake):
    data, taken = u1.snapshot()
    assert data == JPEG and taken and taken > 1.7e9
    u1._snap_at = 0  # expire the short cache
    u1.snapshot()
    assert fake.wakes == 1  # second call within WAKE_EVERY doesn't re-wake


def test_same_material():
    assert same_material("PLA", "PLA+")
    assert same_material("PLA", "PLA SnapSpeed")
    assert same_material("PETG", "")
    assert not same_material("PLA", "PETG")


# ---------------------------------------------------------------- API


def test_list_printers(pclient):
    data = pclient.get("/api/printers").json()["printers"]
    ids = {p["id"]: p for p in data}
    assert ids["u1"]["can_print"] and ids["u1"]["can_camera"]
    assert not ids["p1s"]["configured"] and ids["p1s"]["status"]["state"] == "not_set_up"


def test_snapshot_endpoint(pclient):
    r = pclient.get("/api/printers/u1/snapshot")
    assert r.status_code == 200 and r.content == JPEG
    assert r.headers["content-type"] == "image/jpeg"
    assert "x-frame-time" in r.headers
    assert pclient.get("/api/printers/p1s/snapshot").status_code == 404


def test_check_flags_toolhead_mismatch(pclient):
    f = u1_file(pclient)
    chk = pclient.get("/api/printers/u1/check", params={"file_id": f["id"]}).json()
    assert chk["ok"]
    assert len(chk["tools"]) == len(f["plates"][0]["filaments"])
    # The demo 4-colour file vs. the fake's loaded filaments: T4 (4th head) is empty.
    assert any("T4" in w for w in chk["warnings"])


def test_print_needs_bed_clear_and_ack(pclient, fake):
    f = u1_file(pclient)
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"]})
    assert r.status_code == 400
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True})
    assert r.status_code == 409 and "toolhead" in r.json()["detail"]
    assert not fake.uploaded


def test_print_uploads_then_starts(pclient, fake):
    fake.types = ["PLA", "PLA", "PLA", "PLA"]
    fake.exist = [True, True, True, True]
    f = u1_file(pclient, "Wrench Holder")
    chk = pclient.get("/api/printers/u1/check", params={"file_id": f["id"]}).json()
    body = {"file_id": f["id"], "bed_clear": True, "accept_warnings": bool(chk["warnings"])}
    r = pclient.post("/api/printers/u1/print", json=body)
    assert r.status_code == 200, r.text
    assert fake.uploaded and fake.started == ["bin_2x1_U1_4color.gcode"]
    order = [c for c in fake.calls if "upload" in c or "start" in c or "script" in c]
    assert order == ["POST /server/files/upload", "POST /printer/gcode/script"]
    assert fake.gcode[-1].startswith("SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=0 MAP_EXTRUDER=0")
    assert "SET_PRINT_USED_EXTRUDERS EXTRUDERS=" in fake.gcode[-1]
    method, params = fake.rpc_calls[-1]
    assert method == "server.files.start_local_print"
    assert params["options"]["map_table"][0] == [0, 0]
    assert r.json()["printer"]["status"]["state"] == "printing"


def test_single_filament_goes_to_matching_head(pclient, fake):
    """A PLA file sliced for T1, with PETG in T1 and PLA in T2: suggest T2."""
    fake.types = ["PETG", "PLA", "", ""]
    fake.exist = [True, True, False, False]
    lib = pclient.get("/api/models", params={"printer": "u1"}).json()["models"]
    single = None
    for mm in lib:
        for f in pclient.get(f"/api/models/{mm['id']}").json()["files"]:
            fils = (f.get("plates") or [{}])[0].get("filaments", [])
            if f["printer"] == "u1" and len(fils) == 1 and fils[0]["slot"] == 1 and fils[0]["type"].upper().startswith("PLA"):
                single = f
    assert single, "demo library needs a 1-filament PLA U1 file"
    chk = pclient.get("/api/printers/u1/check", params={"file_id": single["id"]}).json()
    assert chk["tool_map"] == {"0": 1} and not chk["warnings"]
    # The user can still force T1, and then gets the material warning.
    chk = pclient.get("/api/printers/u1/check", params={"file_id": single["id"], "map": "0:0"}).json()
    assert chk["tool_map"] == {"0": 0} and "PETG" in chk["warnings"][0]
    r = pclient.post("/api/printers/u1/print", json={"file_id": single["id"], "bed_clear": True, "tool_map": {"0": 1}})
    assert r.status_code == 200, r.text
    assert "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=0 MAP_EXTRUDER=1" in fake.gcode[-1]
    assert fake.gcode[-1].endswith("SET_PRINT_USED_EXTRUDERS EXTRUDERS=1")


def test_old_firmware_falls_back_to_plain_start(pclient, fake):
    fake.types = ["PLA", "PLA", "PLA", "PLA"]
    fake.exist = [True, True, True, True]
    fake.old_firmware = True
    f = u1_file(pclient, "Wrench Holder")
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True, "accept_warnings": True})
    assert r.status_code == 200, r.text
    assert "POST /printer/print/start" in fake.calls


def test_print_refused_while_busy(pclient, fake):
    fake.state = "printing"
    f = u1_file(pclient)
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True, "accept_warnings": True})
    assert r.status_code == 409 and "printing" in r.json()["detail"]
    assert not fake.uploaded


def test_wrong_printer_file_blocked(pclient):
    m = pclient.get(f"/api/models/{by_name(pclient, 'Wrench Holder')['id']}").json()
    p1s_file = next(f for f in m["files"] if f["printer"] == "p1s")
    chk = pclient.get("/api/printers/u1/check", params={"file_id": p1s_file["id"]}).json()
    assert not chk["ok"]


def test_pause_and_cancel(pclient, fake):
    fake.state = "printing"
    assert pclient.post("/api/printers/u1/pause").json()["status"]["state"] == "paused"
    assert pclient.post("/api/printers/u1/cancel").json()["status"]["state"] == "cancelled"
    assert pclient.post("/api/printers/u1/explode").status_code == 404


def test_unconfigured_u1_from_env():
    hub = PrinterHub(DEFAULT_PRINTERS, env={})
    u = hub.get("u1")
    assert not u.configured and "PP_U1_URL" in u.setup_hint
    hub = PrinterHub(DEFAULT_PRINTERS, env={"PP_U1_URL": "http://192.168.1.52:7125"})
    assert isinstance(hub.get("u1"), MoonrakerPrinter)


def test_json_roundtrip(u1):
    u1.refresh()
    json.dumps(u1.to_json())


def test_old_uploads_are_removed(fake, tmp_path):
    ledger = tmp_path / "uploads-u1.json"
    ledger.write_text(json.dumps(["a.gcode", "b c.gcode", "bin_2x1_U1_4color.gcode"]))
    p = MoonrakerPrinter(U1, "http://u1.test:7125", transport=httpx.MockTransport(fake.handler),
                         wake_camera=lambda: None, ledger=ledger, keep_files=2)
    src = tmp_path / "x.gcode"
    src.write_text("G28")
    p.start_print(src, "bin.gcode")
    # Re-uploading a name moves it to the newest end; only our two newest stay.
    assert fake.deleted == ["a.gcode"]
    assert json.loads(ledger.read_text()) == ["b c.gcode", "bin_2x1_U1_4color.gcode"]
    p.forget_old_uploads("new.gcode")
    assert fake.deleted == ["a.gcode", "b c.gcode"]


def test_keep_all_uploads_when_zero(fake, tmp_path):
    ledger = tmp_path / "uploads-u1.json"
    p = MoonrakerPrinter(U1, "http://u1.test:7125", transport=httpx.MockTransport(fake.handler),
                         wake_camera=lambda: None, ledger=ledger, keep_files=0)
    for n in range(4):
        p.forget_old_uploads(f"{n}.gcode")
    assert fake.deleted == [] and len(json.loads(ledger.read_text())) == 4


def test_light_toggle(pclient, fake, u1):
    u1.refresh()
    assert pclient.get("/api/printers/u1").json()["status"]["light"] is False
    r = pclient.post("/api/printers/u1/light_on")
    assert r.status_code == 200 and r.json()["status"]["light"] is True
    assert fake.gcode == ["SET_LED LED=cavity_led WHITE=1"]
    assert pclient.post("/api/printers/u1/light_off").json()["status"]["light"] is False


def test_hand_set_colour_sticks_until_spool_changes(tmp_path, fake, u1):
    u1.load_colors(tmp_path / "colors-u1.json")
    u1.refresh()
    u1.set_color(1, "#ffd400")
    t1 = u1.status.toolheads[1]
    assert t1.color == "#FFD400" and t1.custom_color
    # survives a restart
    again = MoonrakerPrinter(U1, "http://u1.test:7125", transport=httpx.MockTransport(fake.handler), wake_camera=lambda: None)
    again.load_colors(tmp_path / "colors-u1.json")
    assert again.refresh().toolheads[1].color == "#FFD400"
    # a different spool on the printer drops the override
    fake.types = ["PLA", "PETG", "PLA", "TPU"]
    fake.types[1] = "PETG-CF"
    assert not u1.refresh().toolheads[1].custom_color
    assert u1.status.toolheads[1].color == "#00FF00"


def test_colour_api(pclient, u1):
    u1.refresh()
    r = pclient.put("/api/printers/u1/toolheads/0/color", json={"color": "#123456"})
    assert r.status_code == 200 and r.json()["status"]["toolheads"][0]["color"] == "#123456"
    assert pclient.put("/api/printers/u1/toolheads/0/color", json={"color": "yellow"}).status_code == 400
    r = pclient.put("/api/printers/u1/toolheads/0/color", json={"color": None})
    assert r.json()["status"]["toolheads"][0]["custom_color"] is False


def test_ui_files_revalidate(pclient):
    assert pclient.get("/static/printers.js").headers["cache-control"] == "no-cache"
    assert "no-cache" not in pclient.get("/static/vendor/three/LICENSE").headers.get("cache-control", "")


def test_unset_filament_reads_as_unknown(u1, fake):
    """The U1 says NONE (and white) for a toolhead whose filament was never set."""
    fake.types = ["PLA", "NONE", "PLA", "TPU"]
    st = u1.refresh()
    t2 = st.toolheads[1]
    assert (t2.type, t2.color, t2.vendor) == ("", "", "")
    assert st.toolheads[0].type == "PLA"


# ---------------------------------------------------------------- errors and resume

def test_paused_tangle_explained_with_unset_heads(u1, fake):
    fake.state = "paused"
    fake.types = ["PLA", "PLA", "NONE", "NONE"]
    base = fake.status

    def status():
        s = base()
        s["print_stats"]["exception"] = {"id": 523, "index": 2, "code": 38, "message": "detect filament tangled!", "level": 2}
        s["print_task_config"]["extruders_used"] = [False, False, True, True]
        return s

    fake.status = status
    st = u1.poll()
    assert st.problem["title"] == "T3 filament looks tangled"
    assert st.problem["head"] == 2 and st.problem["code"] == "523-38"
    assert st.blockers and st.blockers[0]["heads"] == [2, 3]
    assert st.blockers[0]["action"] == "set_filament"
    assert "T3, T4" in st.blockers[0]["title"]


@pytest.mark.parametrize("coded", [True, False])
def test_u1_spaghetti_pause(u1, fake, coded):
    data = fake.status()
    job = data["print_stats"]
    job.update(state="paused", message="detected noodle")
    if coded:
        job["exception"] = dict(id=532, index=0, code=2, message="detected noodle", level=2)
        job["message"] = ""
    st = u1.parse(data)
    issue = st.problem
    assert issue["code"] == "532-2" and issue["head"] is None
    assert "spaghetti" in issue["title"].lower() and "false alarm" in issue["detail"]
    assert issue["raw"] == "detected noodle" and issue["action"] == ""
    assert "Cancel" in issue["fix"][1] and "Resume" in issue["fix"][2]
    assert not fake.gcode
    job.update(state="printing")
    assert u1.parse(data).problem is None


def test_no_problem_while_printing(u1, fake):
    fake.state = "printing"
    st = u1.poll()
    assert st.problem is None and st.blockers == []


def test_refused_resume_is_explained(pclient, fake):
    fake.state = "paused"
    fake.resume_error = "e2 not edit filament"
    r = pclient.post("/api/printers/u1/resume")
    assert r.status_code == 502
    assert "T3 has no filament type set" in r.json()["detail"]


def test_set_filament_sends_u1_command(pclient, fake):
    r = pclient.put("/api/printers/u1/toolheads/2/filament", json={"type": "pla", "vendor": "Generic", "color": "#112233"})
    assert r.status_code == 200
    assert fake.gcode[-1] == ("SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER=2 VENDOR=Generic FILAMENT_TYPE=PLA "
                              "FILAMENT_SUBTYPE=generic FILAMENT_COLOR_RGBA=112233FF")
    r = pclient.put("/api/printers/u1/toolheads/0/filament", json={"type": "PLA", "vendor": "Snapmaker"})
    assert "VENDOR=Snapmaker FILAMENT_TYPE=PLA FILAMENT_SUBTYPE=Basic" in fake.gcode[-1]
    assert pclient.put("/api/printers/u1/toolheads/1/filament", json={"type": "PLA; G28"}).status_code == 400
    assert pclient.put("/api/printers/u1/toolheads/9/filament", json={"type": "PLA"}).status_code == 400


def test_cancel_feedback(pclient, fake, u1):
    fake.state = "printing"
    u1.refresh()
    body = pclient.post("/api/printers/u1/cancel").json()
    assert body["status"]["state"] == "cancelled"
    assert body["cancel"]["state"] == "done"


def test_cancel_info_states(u1, fake, monkeypatch):
    from app.printers import base

    fake.state = "printing"
    u1.refresh()
    assert u1.to_json()["cancel"] is None
    u1.cancel_sent = time.time()
    assert u1.to_json()["cancel"]["state"] == "stopping"
    u1.cancel_sent = time.time() - base.CANCEL_TIMEOUT - 1
    assert u1.to_json()["cancel"]["state"] == "stuck"
    fake.state = "cancelled"
    u1.refresh()
    assert u1.to_json()["cancel"]["state"] == "done"
    fake.state = "printing"  # a new print later on is not "cancelling"
    u1.refresh()
    assert u1.to_json()["cancel"] is None


def test_cancel_failure_clears_flag(pclient, fake, u1):
    fake.state = "printing"
    u1.refresh()

    def boom(*a, **k):
        from app.printers import PrinterError
        raise PrinterError("Printer didn't answer")

    u1.action = boom
    r = pclient.post("/api/printers/u1/cancel")
    assert r.status_code == 502
    assert u1.cancel_sent is None


def test_u1_cancel_timeout_counts_as_sent(pclient, fake, u1):
    fake.state = "printing"
    u1.refresh()
    real = fake.handler

    def slow(request):  # CANCEL_PRINT still parking/cooling when the HTTP wait runs out
        if request.url.path == "/printer/print/cancel":
            raise httpx.ReadTimeout("timed out", request=request)
        return real(request)

    u1.http._transport = httpx.MockTransport(slow)
    r = pclient.post("/api/printers/u1/cancel")
    assert r.status_code == 200
    assert r.json()["cancel"]["state"] == "stopping"


# ---------------------------------------------------------------- background sending


def _wait_sending(client, states=("sent", "failed"), timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        s = client.get("/api/printers/u1").json()["sending"]
        if s and s["state"] in states:
            return s
        time.sleep(0.05)
    raise AssertionError(f"still {s}")


def test_background_send_returns_at_once_and_reports(pclient, fake):
    fake.types = ["PLA", "PLA", "PLA", "PLA"]
    fake.exist = [True, True, True, True]
    f = u1_file(pclient, "Wrench Holder")
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True,
                                                     "accept_warnings": True, "background": True})
    assert r.status_code == 200 and r.json()["queued"]
    s = _wait_sending(pclient)
    assert s["state"] == "sent" and s["file"] == f["name"]
    assert fake.started == ["bin_2x1_U1_4color.gcode"]


def test_background_send_failure_shows_on_printer(pclient, fake, u1):
    fake.types = ["PLA", "PLA", "PLA", "PLA"]
    fake.exist = [True, True, True, True]
    from app.printers import PrinterError

    def no_upload(*a, **kw):
        raise PrinterError("Upload failed: disk full")

    u1.start_print = no_upload
    f = u1_file(pclient, "Wrench Holder")
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True,
                                                     "accept_warnings": True, "background": True})
    assert r.status_code == 200
    s = _wait_sending(pclient)
    assert s["state"] == "failed" and "disk full" in s["message"]


def test_background_send_still_checks_first(pclient, fake):
    f = u1_file(pclient)
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True, "background": True})
    assert r.status_code == 409 and "toolhead" in r.json()["detail"]
    assert pclient.get("/api/printers/u1").json()["sending"] is None
    # the lock was released: a confirmed send goes through
    fake.types = ["PLA", "PLA", "PLA", "PLA"]
    fake.exist = [True, True, True, True]
    r = pclient.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True,
                                                     "accept_warnings": True, "background": True})
    assert r.status_code == 200
    assert _wait_sending(pclient)["state"] == "sent"


def test_print_when_sliced(tmp_path, library, u1, fake):  # noqa: F811
    from test_slicer import FakeSlicer

    fake.types = ["PLA", "PLA", "PLA", "PLA"]
    fake.exist = [True, True, True, True]
    slicer = FakeSlicer()
    settings = Settings(library=library, data=tmp_path / "data", password="", scan_interval=0)
    hub = PrinterHub(settings.printers, env={}, drivers={"u1": u1})
    with TestClient(create_app(settings, background_scan=False, printers=hub, slicer=slicer)) as c:
        gcode = u1_file(c, "Wrench Holder")
        proj = next(f for m in c.get("/api/models").json()["models"]
                    for f in c.get(f"/api/models/{m['id']}").json()["files"] if f["kind"] in ("project3mf", "stl"))
        done = {"id": "abc123", "state": "done", "outputs": [gcode["path"]]}
        orig = slicer.call
        slicer.call = lambda method, path, **kw: done if path.startswith("/jobs/") else orig(method, path, **kw)
        # Its toolhead holds another material: say so, never print in another spool's colour.
        fake.types = ["PETG", "PLA", "PLA", "PLA"]
        assert c.post("/api/slicer/jobs", json={"file_id": proj["id"], "printer": "u1", "print_after": True}).status_code == 200
        s = _wait_sending(c)
        assert s["state"] == "failed" and "T1 has PETG" in s["message"], s
        assert not fake.started
        fake.types = ["PLA", "PLA", "PLA", "PLA"]
        r = c.post("/api/slicer/jobs", json={"file_id": proj["id"], "printer": "u1", "print_after": True})
        assert r.status_code == 200, r.text
        assert "print_after" not in slicer.calls[-1][2]["json"]
        s = _wait_sending(c)
        assert s["state"] == "sent", s
        assert fake.uploaded and fake.started and s["file"] == gcode["name"]


def test_u1_unload_guards_and_target(pclient, fake):
    state = fake.status()
    fake.status = lambda: state
    state["print_task_config"]["filament_soft"] = [False] * 4
    state["filament_feed right"] = {"extruder2": dict(channel_state="load_finish", channel_error="ok",
        module_exist=True, filament_detected=True, disable_auto=False)}
    state["filament_motion_sensor e2_filament"] = dict(enabled=True, filament_detected=True)
    path = "/api/printers/u1/maintenance/unload"
    body = dict(head=2, confirmed=True, value=0)
    for change in [dict(confirmed=False), dict(head=None), dict(head=True), dict(head=4), dict(head=0)]:
        assert pclient.post(path, json={**body, **change}).status_code >= 400
    for obj, key, bad in [(state["print_stats"], "state", "printing"),
                          (state["filament_motion_sensor e2_filament"], "enabled", False),
                          (state["print_task_config"], "filament_soft", [True] * 4)]:
        old, obj[key] = obj[key], bad
        assert pclient.post(path, json=body).status_code == 409
        obj[key] = old
    assert not fake.gcode
    assert pclient.post(path, json=body).status_code == 200
    assert fake.gcode == ["AUTO_FEEDING EXTRUDER=2 UNLOAD=1 STAGE=prepare\nAUTO_FEEDING EXTRUDER=2 UNLOAD=1 STAGE=doing"]


def test_u1_maintenance(pclient, fake):
    state = fake.status()
    fake.status = lambda: state
    def command(key, value):
        return pclient.post("/api/printers/u1/maintenance/" + key, json=dict(head=1, confirmed=True, value=value))
    assert command("nozzle", 261).status_code == 409
    assert command("nozzle", 220).status_code == 200
    assert "HEATER=extruder1 TARGET=220" in fake.gcode[-1]
    assert command("bed", 55).status_code == 200
    assert command("extrude", 5).status_code == 409
    state["filament_motion_sensor e1_filament"] = dict(enabled=True, filament_detected=True)
    state["extruder1"].update(temperature=220, target=220, can_extrude=True, real_extruder_stats=["extruder1", 1])
    assert command("retract", 5).status_code == 409
    state["extruder1"]["real_extruder_stats"][1] = 0
    assert command("retract", 5).status_code == 200
    assert "G1 E-5 F120" in fake.gcode[-1]
    assert command("cool", 0).status_code == 200
    assert fake.gcode[-1] == "TURN_OFF_HEATERS"


def test_printer_network_check(pclient, fake, monkeypatch):
    def offline(address, timeout):
        assert address == ("u1.test", 7125)
        raise TimeoutError
    monkeypatch.setattr("app.printers.api.socket.create_connection", offline)
    path = "/api/printers/u1/connection/"
    assert pclient.post(path + "check").json()["reachable"] is False
    assert pclient.post(path + "retry").json()["printer"]["address"] == "u1.test"
    assert not fake.gcode
