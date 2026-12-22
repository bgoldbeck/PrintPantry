"""Cancel while a print is being sent: the upload stops and the print never
starts, or, when the start command had already gone out, the print is stopped."""

import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from app.printers import PrinterError
from app.printers.base import Send, SendCancelled

from test_bambu import p1s, sliced  # noqa: F401  pytest fixture
from test_library import library  # noqa: F401  pytest fixture
from test_printers import fake, pclient, u1, u1_file  # noqa: F401  pytest fixtures

REMOTE = "bin_2x1_U1_4color.gcode"
DONE = ("sent", "failed", "cancelled", "stopped", "not_stopped")


def wait_done(client, timeout=5.0):
    end = time.time() + timeout
    s = None
    while time.time() < end:
        s = client.get("/api/printers/u1").json()["sending"]
        if s and s["state"] in DONE:
            return s
        time.sleep(0.02)
    raise AssertionError(f"still {s}")


def send(client, fake):  # noqa: F811
    fake.types, fake.exist = ["PLA"] * 4, [True] * 4
    f = u1_file(client, "Wrench Holder")
    r = client.post("/api/printers/u1/print", json={"file_id": f["id"], "bed_clear": True,
                                                    "accept_warnings": True, "background": True})
    assert r.status_code == 200, r.text


def hook_upload(u1, fake, before=None, after=None):  # noqa: F811
    def handler(request):
        upload = request.url.path == "/server/files/upload"
        if upload and before:
            before()
        res = fake.handler(request)
        if upload and after:
            after()
        return res
    u1.http._transport = httpx.MockTransport(handler)


# ---------------------------------------------------------------- the switch itself


def test_cancel_and_start_cannot_both_win():
    s = Send()
    assert s.cancel() == "cancelling"
    with pytest.raises(SendCancelled):
        s.commit()
    s = Send()
    s.commit()
    assert s.cancel() == "stopping"


# ---------------------------------------------------------------- U1


def test_u1_cancel_during_upload(u1, fake, tmp_path):  # noqa: F811
    """Over a real socket: the transfer breaks off, the printer never gets the whole file."""
    size, got, s = 32 * 1024 * 1024, [], Send()

    class Moonraker(BaseHTTPRequestHandler):
        def do_POST(self):
            want, n = int(self.headers["Content-Length"]), 0
            while n < want and (chunk := self.rfile.read1(65536)):
                if not n:
                    s.cancel()
                n += len(chunk)
            got.append((n, want))

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Moonraker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = httpx.HTTPTransport()

    def route(request):
        if request.url.path == "/server/files/upload":
            return real.handle_request(request)
        return fake.handler(request)

    class Transport(httpx.BaseTransport):  # MockTransport would read the whole body first
        handle_request = staticmethod(route)

    u1.http = httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", transport=Transport(), timeout=5.0)
    path = tmp_path / "big.gcode"
    path.write_bytes(b"G1 X1 Y1\n" * (size // 9))
    try:
        with pytest.raises(SendCancelled):
            u1.start_print(path, path.name, send=s)
        end = time.time() + 5
        while not got and time.time() < end:
            time.sleep(0.02)
    finally:
        server.shutdown()
        server.server_close()
    assert got and got[0][0] < got[0][1]
    assert fake.started == [] and fake.gcode == [] and fake.deleted == []


def test_u1_cancel_shows_on_the_card(pclient, fake, u1):  # noqa: F811
    answers = []
    hook_upload(u1, fake, before=lambda: answers.append(pclient.post("/api/printers/u1/send/cancel")))
    send(pclient, fake)
    s = wait_done(pclient)
    assert s["state"] == "cancelled" and s["message"] == ""
    assert answers[0].status_code == 200 and answers[0].json()["sending"]["stage"] == "cancelling"
    assert fake.started == [] and fake.gcode == []


def test_u1_cancel_as_upload_finishes(pclient, fake, u1):  # noqa: F811
    hook_upload(u1, fake, after=lambda: pclient.post("/api/printers/u1/send/cancel"))
    send(pclient, fake)
    assert wait_done(pclient)["state"] == "cancelled"
    assert fake.uploaded and fake.started == [] and fake.gcode == []
    assert fake.deleted == [REMOTE]


def test_u1_cancel_after_start_command_stops_the_print(pclient, fake, u1):  # noqa: F811
    stages = []
    real = u1._rpc

    def rpc(method, params, timeout=5.0):
        if method == "server.files.start_local_print":
            stages.append(pclient.get("/api/printers/u1").json()["sending"]["stage"])
            stages.append(pclient.post("/api/printers/u1/send/cancel").json()["sending"]["stage"])
        return real(method, params, timeout)

    u1._rpc = rpc
    send(pclient, fake)
    assert wait_done(pclient)["state"] == "stopped"
    assert stages == ["starting", "stopping"]
    assert fake.started and "POST /printer/print/cancel" in fake.calls and fake.state == "cancelled"
    assert pclient.get("/api/printers/u1").json()["cancel"]["state"] == "done"


def test_u1_stop_that_fails_is_not_called_stopped(pclient, fake, u1):  # noqa: F811
    real = u1._rpc

    def rpc(method, params, timeout=5.0):
        if method == "server.files.start_local_print":
            pclient.post("/api/printers/u1/send/cancel")
        return real(method, params, timeout)

    def action(name):
        raise PrinterError("no answer")

    u1._rpc, u1.action = rpc, action
    send(pclient, fake)
    s = wait_done(pclient)
    assert s["state"] == "not_stopped" and "no answer" in s["message"]
    assert pclient.get("/api/printers/u1").json()["cancel"] is None


def test_start_error_after_cancel_still_stops_a_print_that_began(pclient, fake, u1):  # noqa: F811
    real = u1._rpc

    def rpc(method, params, timeout=5.0):
        res = real(method, params, timeout)
        if method == "server.files.start_local_print":
            pclient.post("/api/printers/u1/send/cancel")
            raise PrinterError("No answer from the printer")  # it did start, the reply got lost
        return res

    u1._rpc = rpc
    send(pclient, fake)
    assert wait_done(pclient)["state"] == "stopped"
    assert fake.state == "cancelled"


def test_cancel_with_nothing_sending(pclient, fake):  # noqa: F811
    r = pclient.post("/api/printers/u1/send/cancel")
    assert r.status_code == 409 and "Nothing is being sent" in r.json()["detail"]
    send(pclient, fake)
    assert wait_done(pclient)["state"] == "sent"
    r = pclient.post("/api/printers/u1/send/cancel")
    assert r.status_code == 409 and "Cancel print" in r.json()["detail"]
    assert fake.state == "printing"


def test_can_send_again_after_cancel(pclient, fake, u1):  # noqa: F811
    hook_upload(u1, fake, before=lambda: pclient.post("/api/printers/u1/send/cancel"))
    send(pclient, fake)
    assert wait_done(pclient)["state"] == "cancelled"
    hook_upload(u1, fake)
    send(pclient, fake)
    assert wait_done(pclient)["state"] == "sent" and fake.started == [REMOTE]


def test_cancel_after_slicing_is_not_a_failure(tmp_path, library, u1, fake):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    from app.printers import PrinterHub
    from test_slicer import FakeSlicer

    fake.types, fake.exist = ["PLA"] * 4, [True] * 4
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
        hook_upload(u1, fake, before=lambda: c.post("/api/printers/u1/send/cancel"))
        assert c.post("/api/slicer/jobs", json={"file_id": proj["id"], "printer": "u1", "print_after": True}).status_code == 200
        assert wait_done(c)["state"] == "cancelled"
        time.sleep(0.2)  # the slicing thread gets the result now; it mustn't call it a failure
        assert wait_done(c)["state"] == "cancelled" and fake.started == []


# ---------------------------------------------------------------- P1S


def commands(p1s):  # noqa: F811
    return [m["print"]["command"] for m in p1s.fake.sent if "print" in m]


def test_p1s_cancel_during_upload_removes_the_partial_file(p1s, tmp_path):  # noqa: F811
    s = Send()
    real = p1s._ftp

    class Slow:
        def __init__(self):
            self.ftp = real()

        def store(self, name, fh):
            p1s.files[name] = fh.read(10)  # part of it is on the card
            s.cancel()
            p1s.files[name] += fh.read(10)

        def __getattr__(self, k):
            return getattr(self.ftp, k)

    p1s._ftp = Slow
    path = sliced(tmp_path)
    with pytest.raises(SendCancelled):
        p1s.start_print(path, path.name, send=s)
    assert p1s.files == {} and "project_file" not in commands(p1s) and s.leftover == ""


def test_p1s_cancel_as_upload_finishes(p1s, tmp_path):  # noqa: F811
    s = Send()
    real = p1s._ftp

    def factory():
        ftp = real()
        store = ftp.store
        ftp.store = lambda name, fh: (store(name, fh), s.cancel())
        return ftp

    p1s._ftp = factory
    path = sliced(tmp_path)
    with pytest.raises(SendCancelled):
        p1s.start_print(path, path.name, send=s)
    assert p1s.files == {} and "project_file" not in commands(p1s)


def test_p1s_cancel_before_upload_leaves_the_card_alone(p1s, tmp_path):  # noqa: F811
    path = sliced(tmp_path)
    p1s.files[path.name] = b"an earlier good copy"
    s = Send()
    s.cancel()
    with pytest.raises(SendCancelled):
        p1s.start_print(path, path.name, send=s)
    assert p1s.files == {path.name: b"an earlier good copy"}


def test_p1s_says_when_the_partial_file_stays(p1s, tmp_path):  # noqa: F811
    s = Send()
    real = p1s._ftp

    def factory():
        ftp = real()
        store = ftp.store
        ftp.store = lambda name, fh: (store(name, fh), s.cancel())

        def refuse(name):
            raise OSError("connection lost")
        ftp.delete = refuse
        return ftp

    p1s._ftp = factory
    path = sliced(tmp_path)
    with pytest.raises(SendCancelled):
        p1s.start_print(path, path.name, send=s)
    assert s.leftover == path.name and "project_file" not in commands(p1s)


def test_p1s_cancel_after_start_command_stops_once_it_started(p1s, tmp_path):  # noqa: F811
    seen = []
    s = Send(on_stop=lambda: seen.append(p1s.status.state) or True)

    def started(payload):
        if payload.get("print", {}).get("command") == "project_file":
            assert s.cancel() == "stopping"
            p1s.on_report({"print": {"gcode_state": "PREPARE", "subtask_name": "cube_P1S.gcode.3mf"}})
    p1s.fake.on_publish = started
    path = sliced(tmp_path)
    p1s.start_print(path, path.name, send=s)
    assert seen == ["starting"]
    s.finish()
    assert seen == ["starting"]  # only one stop


def test_cancel_during_the_cleanup_after_the_start():
    seen = []
    s = Send(on_stop=lambda: seen.append(1) or True)
    s.commit()
    s.started()
    assert s.cancel() == "stopping" and seen == []
    s.finish()
    assert seen == [1]
    assert s.cancel() is None


def test_unconfirmed_stop_says_so(pclient, fake, u1, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.printers.api.STOP_WAIT", 0.0)

    def rpc(method, params, timeout=5.0):
        if method == "server.files.start_local_print":  # taken, but never shows as printing
            pclient.post("/api/printers/u1/send/cancel")
        return {"state": "success"}

    u1._rpc = rpc
    send(pclient, fake)
    s = wait_done(pclient)
    assert s["state"] == "not_stopped" and "Check the printer" in s["message"]
    assert "POST /printer/print/cancel" in fake.calls
