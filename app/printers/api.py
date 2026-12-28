"""HTTP routes for printers. Mounted under /api/printers by app.main."""

from __future__ import annotations

import logging
import socket
from urllib.parse import urlsplit
import threading
import time
from dataclasses import asdict

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, StrictBool, StrictInt

from . import IDLE_STATES, PrinterError, PrinterHub
from .base import BUSY_STATES, Send, SendCancelled, shown_heads

log = logging.getLogger("printpantry.printers")

# Extra print-dialog checks, e.g. "is there enough filament on the spool".
# Each is fn(printer_id, tools_rows) -> list of warnings; it may add keys to rows.
EXTRA_CHECKS: list = []

# Cancelled right after the start command: how long to wait for the print to show
# up before sending the stop anyway (a stop before that can be ignored).
STOP_WAIT = 20.0


class MaintenanceRequest(BaseModel):
    head: StrictInt | None = None
    confirmed: StrictBool
    value: StrictInt


class FeedRequest(BaseModel):
    confirmed: bool
    unload: bool


class FilamentRequest(BaseModel):
    type: str
    vendor: str = ""
    color: str = ""  # #RRGGBB, optional


class ColorRequest(BaseModel):
    color: str | None = None  # "#RRGGBB", or null to go back to the printer's colour


class CalibrationRequest(BaseModel):
    confirmed: bool = False  # the user ticked the "bed is clear" style check
    params: dict = {}


class SettingRequest(BaseModel):
    value: bool | int | float | str


class PrintRequest(BaseModel):
    file_id: str
    bed_clear: bool = False
    accept_warnings: bool = False
    # file filament (0-based) -> toolhead (0-based); missing = Print Pantry's default pick
    tool_map: dict[int, int] | None = None
    # Send in the background: answer as soon as the checks pass, then upload and
    # start on a thread. Progress shows as the printer's "sending" state.
    background: bool = False


def _material(value: str) -> str:
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


def same_material(a: str, b: str) -> bool:
    """PLA matches PLA, PLA+ and "PLA SnapSpeed"; PLA doesn't match PETG."""
    x, y = _material(a), _material(b)
    if not x or not y:
        return True  # nothing to compare
    return x.startswith(y) or y.startswith(x)


def default_tool_map(file_fils, heads: dict) -> dict[int, int]:
    """Pick a toolhead for each of the file's filaments. Its own slot when that
    holds the right material (or doesn't say what it holds); otherwise a loaded head with that material that no
    other filament of this file is using (so colours of a multi-colour print
    stay apart); otherwise its own slot, and the check warns."""
    def fits(fl, h):
        return h is not None and h.loaded is not False and bool(h.type) and same_material(fl.type, h.type)

    def unknown(h):
        # Loaded, but the printer doesn't say with what (U1 "NONE"): the file
        # was most likely sliced for this head, so don't move it elsewhere.
        return h is not None and h.loaded is not False and not h.type

    out: dict[int, int] = {}
    for fl in file_fils:
        h = heads.get(fl.slot - 1)
        if fits(fl, h) or unknown(h):
            out[fl.slot - 1] = fl.slot - 1
    taken = set(out.values()) | {fl.slot - 1 for fl in file_fils}
    for fl in file_fils:
        i = fl.slot - 1
        if i in out:
            continue
        spare = next((h.index for h in sorted(heads.values(), key=lambda h: h.index)
                      if h.index not in taken and fits(fl, h)), None)
        if spare is None and i not in heads and len(heads) == 1:
            spare = next(iter(heads))  # one place to print from (a P1S without an AMS)
        out[i] = spare if spare is not None else i
        if spare is not None:
            taken.add(spare)
    return out


def preflight(printer, f, filaments=None, tool_map: dict[int, int] | None = None) -> dict:
    """Everything that should be true before a print starts. Blockers stop it,
    warnings need a tick from the user."""
    blockers: list[str] = []
    warnings: list[str] = []
    tools: list[dict] = []
    st = printer.status
    name = printer.profile.name
    if not printer.configured:
        blockers.append(printer.setup_hint or f"{name} isn't set up")
    elif not printer.can_print:
        blockers.append(f"Starting prints on {name} isn't supported yet")
    elif not st.online:
        blockers.append(f"{name} is offline" + (f": {st.message}" if st.message else ""))
    elif st.state not in IDLE_STATES:
        blockers.append(f"{name} is {st.state}" + (f" ({st.message})" if st.message else ""))
    elif st.ams_feed and st.ams_feed["busy"]:
        blockers.append("Finish the AMS operation before printing.")
    elif printer.calibration_running:
        blockers.append(f"{name} is running {printer.calibrating['name']}")
    if f is None:
        pass
    elif f.kind not in printer.profile.file_types:
        blockers.append(f"{f.name} isn't a file {name} can print")
    elif f.printer and f.printer != printer.profile.id:
        blockers.append(f"{f.name} was sliced for a different printer")
    elif not f.printer:
        warnings.append(f"Couldn't tell which printer {f.name} was sliced for")

    if f is None:
        file_fils = filaments or []
    else:
        plates = f.info.plates if f.info else []
        file_fils = plates[0].filaments if plates else []
    heads = {t.index: t for t in shown_heads(printer)}

    def label(i: int) -> str:
        h = heads.get(i)
        return (h.label if h and h.label else "") or f"T{i + 1}"
    # Library files get a suggested toolhead per filament; calibration prints
    # (f is None) are sliced for one specific toolhead and stay on it.
    chosen = default_tool_map(file_fils, heads) if f is not None else {fl.slot - 1: fl.slot - 1 for fl in file_fils}
    if tool_map:
        chosen.update({int(k): int(v) for k, v in tool_map.items() if int(k) in chosen})
    for fl in file_fils:
        file_idx = fl.slot - 1
        idx = chosen.get(file_idx, file_idx)
        t = heads.get(idx)
        row = {
            "index": idx,
            "label": label(idx),
            "file_index": file_idx,
            "file": {"type": fl.type, "color": fl.color, "grams": fl.grams, "meters": getattr(fl, "meters", None)},
            "loaded": None,
            "ok": True,
        }
        if st.online and printer.configured:
            if t is None:
                if heads:
                    blockers.append(f"The file uses {label(idx)}, which this printer doesn't have")
                    row["ok"] = False
            else:
                row["loaded"] = {"type": t.type, "color": t.color, "vendor": t.vendor, "loaded": t.loaded}
                if t.loaded is False:
                    warnings.append(f"{label(idx)} looks empty, but the file needs {fl.type or 'filament'} there")
                    row["ok"] = False
                elif not t.type:
                    warnings.append(f"{label(idx)} doesn't say what's loaded; set the filament on the "
                                    f"printer's screen (the file needs {fl.type or 'filament'})")
                    row["ok"] = False
                elif not same_material(fl.type, t.type):
                    warnings.append(f"{label(idx)} has {t.type}, but the file was sliced for {fl.type}")
                    row["ok"] = False
        tools.append(row)
    if st.online and printer.configured:
        for fn in EXTRA_CHECKS:
            try:
                warnings += fn(printer.profile.id, tools)
            except Exception as exc:  # noqa: BLE001 - a broken extra check mustn't block printing
                log.warning("extra print check failed: %s", exc)
    return {"ok": not blockers, "blockers": blockers, "warnings": warnings, "tools": tools, "tool_map": chosen}


class SendRefused(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def stop_started(p) -> bool:
    """Stop a print whose start command had already gone out when the user
    cancelled. True when the printer was seen running it, so the stop counts."""
    end = time.monotonic() + STOP_WAIT
    while p.refresh().state not in BUSY_STATES and time.monotonic() < end:
        time.sleep(1.0)
    running = p.status.state in BUSY_STATES
    if running:  # the card follows this until the printer reports it has stopped
        p.cancel_sent, p.cancel_stopped = time.time(), False
    try:
        p.action("cancel")
    except Exception:
        p.cancel_sent = None
        raise
    return running


def send_print(hub: PrinterHub, p, f, path, tool_map=None, accept_warnings=False, on_start=None,
               background=False, own_heads=False) -> dict:
    """Check a print, then upload and start it. With ``background`` the upload
    runs on a thread and this returns at once; ``p.sending`` tells every page
    how it went. Raises SendRefused when the checks fail. ``own_heads``: keep
    every filament on the toolhead it was sliced for (no suggested swaps)."""
    lock = hub.starting[p.profile.id]
    if not lock.acquire(blocking=False):
        raise SendRefused(409, "A print is already being sent to this printer")
    try:
        if p.configured:
            p.refresh()
        if own_heads:
            plates = f.info.plates if f.info else []
            heads = {t.index for t in p.status.toolheads}
            tool_map = {fl.slot - 1: fl.slot - 1 for fl in (plates[0].filaments if plates else []) if fl.slot - 1 in heads}
        pre = preflight(p, f, tool_map=tool_map)
        if pre["blockers"]:
            raise SendRefused(409, "; ".join(pre["blockers"]))
        if pre["warnings"] and not accept_warnings:
            raise SendRefused(409, "Confirm the toolhead warnings first: " + "; ".join(pre["warnings"]))
    except BaseException:
        lock.release()
        raise
    send = p.send = Send(on_stop=lambda: stop_started(p))
    p.sending = {"state": "sending", "file": f.name, "file_id": f.id, "started": time.time(), "message": ""}

    def ended(state: str, message: str = "") -> None:
        p.sending = {**p.sending, "state": state, "finished": time.time(), "message": message}

    def stop_result() -> None:
        name = p.profile.name
        log.info("cancelled %s on %s after its start: %s", f.relpath, p.profile.id,
                 send.stop_error or ("stop sent" if send.stop_sure else "stop sent, never seen running"))
        if send.stop_error:
            ended("not_stopped", f"{name} had already been told to start, and the stop didn't go through: {send.stop_error}")
        elif not send.stop_sure:
            ended("not_stopped", f"{name} had already been told to start. A stop was sent, but {name} "
                                 "never said it was printing. Check the printer.")
        else:
            ended("stopped")

    def run():
        try:
            log.info("starting %s on %s", f.relpath, p.profile.id)
            p.cancel_sent = None  # a new print: forget any earlier "Cancelling..."
            remote = p.start_print(path, f.name, tool_map=pre["tool_map"], send=send)
            send.finish()
            if send.stop_tried:
                stop_result()
            else:
                ended("sent")
            if on_start:
                try:
                    on_start(p.profile.id, f, remote, pre["tool_map"])
                except Exception:  # noqa: BLE001 - the print is running; history is secondary
                    log.exception("couldn't record the print start")
        except Exception as exc:  # noqa: BLE001 - shown on the printer card
            if isinstance(exc, SendCancelled) or send.stage == "cancelling":
                log.info("cancelled sending %s to %s", f.relpath, p.profile.id)
                ended("cancelled", f"{send.leftover} is still in the printer's storage; delete it there."
                      if send.leftover else "")
                return
            if not isinstance(exc, PrinterError):
                log.exception("sending %s to %s failed", f.relpath, p.profile.id)
            # The start failed, but the user also asked to stop: make sure it isn't running after all.
            if send.stage == "stopping" and (send.stop_tried or p.refresh().state in BUSY_STATES):
                send.finish()
                stop_result()
                return
            ended("failed", str(exc) or type(exc).__name__)
            if not background:
                raise
        finally:
            lock.release()

    if background:
        threading.Thread(target=run, name=f"send-{p.profile.id}", daemon=True).start()
        return {"ok": True, "queued": True, "printer": p.to_json()}
    try:
        run()
    except PrinterError as exc:
        raise SendRefused(502, str(exc)) from exc
    return {"ok": p.sending["state"] == "sent", "printer": p.to_json()}


def make_router(hub: PrinterHub, resolve, on_start=None) -> APIRouter:
    """``resolve(file_id)`` returns (LibFile, Path) or raises 404.
    ``on_start(printer_id, file, remote_name, tool_map)`` is told about each print started."""
    router = APIRouter(prefix="/api/printers")
    starting = hub.starting

    def get(printer_id: str):
        p = hub.get(printer_id)
        if not p:
            raise HTTPException(404, "No such printer")
        return p

    @router.get("")
    def list_printers():
        return {"printers": [p.to_json() for p in hub.printers.values()]}

    @router.get("/{printer_id}")
    def one(printer_id: str):
        return get(printer_id).to_json()

    @router.get("/{printer_id}/snapshot")
    def snapshot(printer_id: str):
        p = get(printer_id)
        if not (p.can_camera and p.configured):
            raise HTTPException(404, "No camera for this printer")
        try:
            data, taken = p.snapshot()
        except PrinterError as exc:
            raise HTTPException(503, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, f"Camera unavailable: {exc}") from exc
        headers = {"Cache-Control": "no-store"}
        if taken:
            headers["X-Frame-Time"] = f"{taken:.0f}"
        return Response(data, media_type="image/jpeg", headers=headers)

    @router.get("/{printer_id}/check")
    def check(printer_id: str, file_id: str, map: str = ""):
        """``map`` is optional "0:1,1:2" (file filament:toolhead, 0-based)."""
        p = get(printer_id)
        f, _ = resolve(file_id)
        if p.configured:
            p.refresh()
        try:
            tool_map = {int(a): int(b) for a, b in (pair.split(":") for pair in map.split(",") if pair)}
        except ValueError as exc:
            raise HTTPException(400, "map must look like 0:1,1:2") from exc
        return {**preflight(p, f, tool_map=tool_map), "printer": p.to_json(), "file": f.to_json()}

    @router.post("/{printer_id}/print")
    def start_print(printer_id: str, req: PrintRequest):
        p = get(printer_id)
        f, path = resolve(req.file_id)
        if not req.bed_clear:
            raise HTTPException(400, "Confirm the bed is clear first")
        try:
            return send_print(hub, p, f, path, req.tool_map, req.accept_warnings, on_start, req.background)
        except SendRefused as exc:
            raise HTTPException(exc.code, str(exc)) from None

    @router.post("/{printer_id}/send/cancel")
    def cancel_send(printer_id: str):
        """Cancel the print being sent. The answer's ``sending.stage`` says whether
        the upload is being dropped (cancelling) or the start had already gone out
        and the print will be stopped (stopping)."""
        p = get(printer_id)
        s, send = p.sending, p.send
        if s and s["state"] == "sending" and send and send.cancel():
            return p.to_json()
        if s and p.status.state in BUSY_STATES:
            raise HTTPException(409, f"Too late to cancel the send: {s['file']} has already started. "
                                     "Use Cancel print to stop it.")
        raise HTTPException(409, f"Nothing is being sent to {p.profile.name} now")

    @router.put("/{printer_id}/toolheads/{index}/color")
    def set_color(printer_id: str, index: int, req: ColorRequest):
        p = get(printer_id)
        try:
            p.set_color(index, req.color)
        except PrinterError as exc:
            raise HTTPException(400, str(exc)) from exc
        return p.to_json()

    @router.put("/{printer_id}/toolheads/{index}/filament")
    def set_filament(printer_id: str, index: int, req: FilamentRequest):
        p = get(printer_id)
        try:
            p.set_filament(index, req.type, req.vendor, req.color)
        except PrinterError as exc:
            raise HTTPException(400, str(exc)) from exc
        return p.to_json()

    @router.post("/{printer_id}/connection/{operation}")
    def connection(printer_id: str, operation: str):
        p = get(printer_id)
        if operation not in ("check", "retry") or not p.configured:
            raise HTTPException(400, "Choose a configured printer and connection action")
        lock = starting[printer_id]
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Wait for the current printer command to finish.")
        try:
            if operation == "retry":
                if p.calibration_running:
                    raise HTTPException(409, "Wait for calibration to finish.")
                if hasattr(p, "reconnect") and not p.status.online:
                    p.reconnect()
                else:
                    p.refresh()
                return {"printer": p.to_json(), "reachable": p.status.online}
            # Probe only the configured control service. No credentials or print commands.
            if printer_id == "p1s":
                address = (p.host, 8883)
            else:
                url = urlsplit(p.base_url)
                address = (url.hostname, url.port or (443 if url.scheme == "https" else 80))
            try:
                with socket.create_connection(address, timeout=3):
                    reachable = True
            except OSError:
                reachable = False
            return {"printer": p.to_json(), "reachable": reachable}
        finally:
            lock.release()

    @router.post("/{printer_id}/maintenance/{tool}")
    def maintenance(printer_id: str, tool: str, req: MaintenanceRequest):
        p = get(printer_id)
        if not req.confirmed or not hasattr(p, "maintenance"):
            raise HTTPException(400, "Confirm a supported maintenance action first")
        lock = starting[printer_id]
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Printer busy")
        try:
            if printer_id == "u1":
                if req.head is None:
                    raise HTTPException(400, "Choose a toolhead")
                p.maintenance(tool, req.value, head=req.head)
            else:
                p.maintenance(tool, req.value)
            return p.to_json()
        except PrinterError as exc:
            raise HTTPException(409, str(exc)) from exc
        finally:
            lock.release()

    @router.post("/{printer_id}/ams/{index}")
    def feed(printer_id: str, index: int, req: FeedRequest):
        p = get(printer_id)
        if not hasattr(p, "feed_ams") or not 0 <= index < 16 or not req.confirmed:
            raise HTTPException(400, "Confirm a valid AMS tray first")
        lock = starting[printer_id]
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Printer busy")
        try:
            p.feed_ams(index, req.unload)
            return p.to_json()
        except PrinterError as exc:
            raise HTTPException(409, str(exc)) from exc
        finally:
            lock.release()

    @router.get("/{printer_id}/settings")
    def get_settings(printer_id: str):
        p = get(printer_id)
        if not p.configured:
            raise HTTPException(409, p.setup_hint or f"{p.profile.name} isn't set up")
        try:
            items = p.settings()
        except PrinterError as exc:
            raise HTTPException(502, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Couldn't read the settings: {exc}") from exc
        return {"settings": [asdict(s) for s in items]}

    @router.put("/{printer_id}/settings/{sid}")
    def put_setting(printer_id: str, sid: str, req: SettingRequest):
        p = get(printer_id)
        try:
            items = p.set_setting(sid, req.value)
        except PrinterError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"settings": [asdict(s) for s in items]}

    @router.post("/{printer_id}/calibrations/{cid}")
    def calibrate(printer_id: str, cid: str, req: CalibrationRequest):
        p = get(printer_id)
        if not p.configured:
            raise HTTPException(409, p.setup_hint or f"{p.profile.name} isn't set up")
        if not req.confirmed:
            raise HTTPException(400, "Confirm the printer is ready first")
        lock = starting[printer_id]
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "A print is being sent to this printer")
        try:
            if p.status.ams_feed and p.status.ams_feed["busy"]:
                raise PrinterError("Finish the AMS operation first.")
            p.start_calibration(cid, req.params)
        except PrinterError as exc:
            raise HTTPException(409, str(exc)) from exc
        finally:
            lock.release()
        return p.to_json()

    @router.post("/{printer_id}/{action}")
    def action(printer_id: str, action: str):
        p = get(printer_id)
        if action in ("light_auto_on", "light_auto_off", "light_auto_toggle"):
            if action == "light_auto_on":
                p.set_light_auto(True)
            elif action == "light_auto_off":
                p.set_light_auto(False)
            else:
                p.set_light_auto(not getattr(p, "light_auto", False))
            p.refresh()
            return p.to_json()
        if action not in ("pause", "resume", "cancel", "light_on", "light_off", "estop"):
            raise HTTPException(404, "Unknown action")
        if action == "cancel":
            before = p.cancel_sent
            p.cancel_sent, p.cancel_stopped = time.time(), False
        try:
            p.action(action)
        except PrinterError as exc:
            if action == "cancel":
                p.cancel_sent = before
            raise HTTPException(502, str(exc)) from exc
        return p.to_json()

    return router
