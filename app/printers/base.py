"""Common shape every printer driver returns, so the UI doesn't care which brand it talks to."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from urllib.parse import urlsplit
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

# States the UI understands. Drivers map their own words onto these.
# "failed" is a Bambu print that stopped with an error; the printer is free again.
IDLE_STATES = {"idle", "complete", "cancelled", "failed"}
BUSY_STATES = {"printing", "paused", "starting"}
CANCEL_TIMEOUT = 120.0  # seconds after "Cancel print" before we say the printer didn't stop
CANCEL_DONE_SHOWN = 30.0  # how long "Print cancelled" stays up
SENT_SHOWN = 45.0  # how long "Sent to the printer" stays up after a background send
BUSY_STATES = {"printing", "paused", "starting"}
COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}")
log = logging.getLogger("printpantry.printers")


class PrinterError(Exception):
    """A printer refused or couldn't be reached. The message is shown to the user."""


class SendCancelled(PrinterError):
    """The user cancelled while the file was being sent; the print was never started."""


class _Reader:
    """The file being uploaded; reading stops as soon as the send is cancelled."""

    def __init__(self, fh, send: "Send"):
        self._fh, self._send = fh, send

    def read(self, *args):
        self._send.check()
        return self._fh.read(*args)

    def __getattr__(self, name):
        return getattr(self._fh, name)


class Send:
    """One print being sent, and the switch that cancels it. ``commit`` is called
    right before the start command: either the cancel came first and the print
    never starts, or the start did and the print is stopped once it is running.

    stage: sending -> starting -> started -> done, or cancelling (the upload is
    being dropped) / stopping (already started; ``on_stop`` stops the print)."""

    def __init__(self, on_stop=None):
        self._lock = threading.Lock()
        self._on_stop = on_stop  # returns True once the running print was told to stop
        self.stage = "sending"
        self.leftover = ""  # a cancelled file that couldn't be removed from the printer
        self.stop_tried = False
        self.stop_sure = False
        self.stop_error = ""

    def cancel(self) -> str | None:
        """Ask for a cancel; returns the new stage, or None when the send is over."""
        with self._lock:
            if self.stage == "done":
                return None
            if self.stage == "sending":
                self.stage = "cancelling"
            elif self.stage in ("starting", "started"):
                self.stage = "stopping"
            return self.stage

    def check(self) -> None:
        if self.stage == "cancelling":
            raise SendCancelled("Cancelled")

    def reader(self, fh) -> _Reader:
        return _Reader(fh, self)

    def commit(self) -> None:
        """Last chance to cancel: past this the start command goes out."""
        with self._lock:
            self.check()
            self.stage = "starting"

    def started(self) -> None:
        """The start command was taken. Stops the print now if that was asked for."""
        with self._lock:
            if self.stage == "starting":
                self.stage = "started"
        self._stop_if_asked()

    def finish(self) -> None:
        """The send is over; a cancel from here on is refused."""
        with self._lock:
            if self.stage != "stopping":
                self.stage = "done"
        self._stop_if_asked()
        self.stage = "done"

    def _stop_if_asked(self) -> None:
        if self.stage != "stopping" or self.stop_tried:
            return
        self.stop_tried = True
        try:
            self.stop_sure = bool(self._on_stop and self._on_stop())
        except Exception as exc:  # noqa: BLE001 - shown on the printer card
            self.stop_error = str(exc) or type(exc).__name__


@dataclass
class Temp:
    name: str
    current: float | None = None
    target: float | None = None


@dataclass
class Toolhead:
    index: int  # 0-based; shown to people as T1..T4 like the U1 screen
    type: str = ""  # material loaded, e.g. "PLA"
    color: str = ""  # #RRGGBB
    vendor: str = ""
    loaded: bool | None = None  # None = printer doesn't say
    active: bool = False
    custom_color: bool = False  # colour set by hand in Print Pantry, not by the printer
    label: str = ""  # shown name when not "T<index+1>", e.g. "A1" or "Ext" for Bambu AMS trays
    spool: str = ""  # the Print Pantry spool on this toolhead, if any
    tagged: bool = False  # the printer read the spool's RFID tag (don't overwrite it)


@dataclass
class Status:
    online: bool = False
    state: str = "offline"  # offline|idle|printing|paused|complete|cancelled|failed|error|starting|not_set_up
    message: str = ""  # printer's own error or status text
    file: str = ""
    progress: float | None = None  # 0..1
    print_seconds: float | None = None
    eta_seconds: float | None = None
    layer: int | None = None
    total_layers: int | None = None
    temps: list[Temp] = field(default_factory=list)
    toolheads: list[Toolhead] = field(default_factory=list)
    light: bool | None = None  # chamber light on/off; None = printer has none we can see
    problem: dict | None = None  # why it stopped, explained (see errors.py)
    blockers: list[dict] = field(default_factory=list)  # what will stop Resume working, and other live printer warnings
    updated_at: float = 0.0
    # False while the printer has sent only part of its spool/AMS report and the
    # rest is still on its way: toolheads may then show stale or blank trays.
    heads_settled: bool = True
    ams_feed: dict | None = None
    feeders: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class Calibration:
    """A calibration the printer runs by itself (no test print needed)."""

    id: str
    name: str
    about: str  # what it does, shown before starting
    check: str  # what to make sure of first, ticked by the user
    minutes: int  # rough duration
    params: list[dict] = field(default_factory=list)  # {id, label, unit, default, min, max}
    toolhead: bool = False  # asks which toolhead (T1..)


@dataclass
class Setting:
    """One printer setting shown in the Settings dialog, with the value read back from the printer."""

    id: str
    group: str
    label: str
    kind: str  # "toggle" | "choice" | "number"
    value: object = None  # None = the printer doesn't report it (yet)
    about: str = ""
    options: list = field(default_factory=list)  # choice: [{"value": ..., "label": ...}]
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    note: str = ""  # shown under the control, e.g. "Resets when the next print starts"
    disabled: str = ""  # why it can't be changed right now ("" = it can)


def check_value(s: Setting, value):
    """Coerce a value from the browser to the setting's type, or raise PrinterError."""
    if s.disabled:
        raise PrinterError(s.disabled)
    if s.kind == "toggle":
        if not isinstance(value, bool):
            raise PrinterError(f"{s.label} must be on or off")
        return value
    if s.kind == "choice":
        allowed = [o["value"] for o in s.options]
        if value not in allowed:
            raise PrinterError(f"{s.label} must be one of: " + ", ".join(str(a) for a in allowed))
        return value
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise PrinterError(f"{s.label} must be a number") from None
    if (s.min is not None and v < s.min) or (s.max is not None and v > s.max):
        raise PrinterError(f"{s.label} must be between {s.min:g} and {s.max:g}")
    return int(v) if v.is_integer() else v


def same_value(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 0.6
    return a == b


# Fill in a printer's toolheads with what Print Pantry knows about them (a spool
# put on a toolhead in the Spools page): fn(printer_id, toolheads) edits copies.
# Applied to what the pages and the print check see, never to the printer's own
# report (spool sync compares against that).
HEAD_FILLERS: list = []
# Called with (printer_id) after every poll, on the printer's own thread (spool
# sync follows swaps here, so it sees each report and not just page loads).
STATUS_HOOKS: list = []


def shown_heads(printer: "Printer") -> list[Toolhead]:
    heads = [replace(t) for t in printer.status.toolheads]
    if heads and printer.status.online:
        for fn in HEAD_FILLERS:
            try:
                fn(printer.profile.id, heads)
            except Exception as exc:  # noqa: BLE001 - never break status over this
                log.warning("toolhead filler failed: %s", exc)
    return heads


class Printer:
    """Base driver. Subclasses fill in ``poll`` and the actions they support."""

    can_print = False
    can_camera = False
    ams_mapping = False  # True: file filaments are mapped to trays at print time (Bambu AMS)
    calibrations: tuple[Calibration, ...] = ()
    poll_seconds = 3.0
    settings_wait = 8.0  # seconds to wait for a changed setting to show up
    offline_poll_seconds = 10.0

    def __init__(self, profile):
        self.profile = profile
        self.status = Status()
        self.last_online = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.configured = True
        self.setup_hint = ""
        # Hand-set toolhead colours: {"1": {"color": "#FFD400", "seen": "<what the printer said then>"}}.
        # An override is dropped as soon as the printer reports something different
        # for that toolhead (spool swapped, edited on the screen, new RFID read).
        self.color_file: Path | None = None
        self._colors: dict[str, dict] = {}
        self._raw: dict[int, str] = {}
        # The calibration running now or last run: {id, name, state, started, finished, message}.
        self.calibrating: dict | None = None
        self._calib_lock = threading.Lock()
        self.light_auto = False
        self.light_auto_file: Path | None = None
        # Settings the printer accepts but doesn't report back, as last confirmed by the printer.
        self.settings_file: Path | None = None
        self.saved_settings: dict = {}
        self._settings_lock = threading.Lock()
        # When "Cancel print" was last sent (time.time()), so every page can show
        # "Cancelling..." until the printer actually reports it has stopped.
        self.cancel_sent: float | None = None
        self.cancel_stopped = False
        # The print being sent (or last sent) in the background:
        # {state: sending|sent|failed|cancelled|stopped|not_stopped, file, file_id,
        # started, finished, message}. ``send`` is the switch that cancels it.
        self.sending: dict | None = None
        self.send: Send | None = None
        self.cancel_done_at = 0.0

    # -- lifecycle
    def start(self) -> None:
        if not self.configured or self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name=f"printer-{self.profile.id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            wait = self.poll_seconds if self.status.online else self.offline_poll_seconds
            self._stop.wait(wait)

    def refresh(self) -> Status:
        try:
            st = self.poll()
        except Exception as exc:  # noqa: BLE001 - any failure means "can't reach it"
            st = Status(online=False, state="offline", message=_short(exc))
        self._apply_colors(st)
        if getattr(self, "light_auto", False) and st.online and st.light is not None:
            if st.state in ("printing", "starting") and not st.light:
                try:
                    self.action("light_on")
                    st.light = True
                except Exception:
                    pass
            elif st.state in ("idle", "complete", "cancelled", "failed") and st.light:
                try:
                    self.action("light_off")
                    st.light = False
                except Exception:
                    pass
        st.updated_at = time.time()
        self.status = st
        if st.online:
            self.last_online = st.updated_at
            for fn in STATUS_HOOKS:
                try:
                    fn(self.profile.id)
                except Exception as exc:  # noqa: BLE001 - never break polling over this
                    log.warning("status hook failed: %s", exc)
        self.cancel_info()  # notice the stop even while nobody has the page open
        return st

    # -- hand-set toolhead colours
    def load_light_auto(self, path: Path) -> None:
        self.light_auto_file = path
        try:
            data = json.loads(path.read_text())
            self.light_auto = bool(data.get("auto", False))
        except (OSError, ValueError):
            self.light_auto = False

    def set_light_auto(self, val: bool) -> None:
        self.light_auto = bool(val)
        if self.light_auto_file:
            try:
                tmp = self.light_auto_file.with_suffix(".tmp")
                tmp.write_text(json.dumps({"auto": self.light_auto}))
                tmp.replace(self.light_auto_file)
            except OSError:
                pass

    def load_saved_settings(self, path: Path) -> None:
        self.settings_file = path
        try:
            data = json.loads(path.read_text())
            self.saved_settings = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.saved_settings = {}

    def save_settings(self, **values) -> None:
        self.saved_settings.update(values, saved_at=time.time())
        if self.settings_file:
            try:
                tmp = self.settings_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.saved_settings))
                tmp.replace(self.settings_file)
            except OSError as exc:
                log.warning("couldn't save %s: %s", self.settings_file, exc)

    def load_colors(self, path: Path) -> None:
        self.color_file = path
        try:
            data = json.loads(path.read_text())
            self._colors = {k: v for k, v in data.items() if isinstance(v, dict) and COLOR_RE.fullmatch(v.get("color", ""))}
        except (OSError, ValueError):
            self._colors = {}

    def _save_colors(self) -> None:
        if not self.color_file:
            return
        tmp = self.color_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._colors))
        tmp.replace(self.color_file)

    @staticmethod
    def _sig(t: "Toolhead") -> str:
        return f"{t.type}|{t.color}|{t.vendor}|{t.loaded}"

    def _apply_colors(self, st: Status) -> None:
        if not st.online:
            return
        changed = False
        self._raw = {}
        for t in st.toolheads:
            sig = self._sig(t)
            self._raw[t.index] = sig
            ov = self._colors.get(str(t.index))
            if not ov:
                continue
            if ov.get("seen") != sig:
                if not st.heads_settled:
                    continue  # half a report: wait for the rest before deciding
                log.info("%s T%d changed on the printer; dropping hand-set colour", self.profile.name, t.index + 1)
                del self._colors[str(t.index)]
                changed = True
                continue
            t.color = ov["color"].upper()
            t.custom_color = True
        if changed:
            self._save_colors()

    def set_color(self, index: int, color: str | None) -> None:
        """Set (or with None, clear) the colour shown for a toolhead."""
        if color is None:
            self._colors.pop(str(index), None)
        else:
            if not COLOR_RE.fullmatch(color):
                raise PrinterError("Colour must look like #RRGGBB")
            if index not in self._raw:
                raise PrinterError("The printer hasn't reported that toolhead yet")
            self._colors[str(index)] = {"color": color.upper(), "seen": self._raw[index]}
        self._save_colors()
        self.refresh()

    # -- to override
    def poll(self) -> Status:
        raise NotImplementedError

    def snapshot(self) -> tuple[bytes, float | None]:
        """Latest camera JPEG and the time it was taken (None if unknown)."""
        raise PrinterError("This printer has no camera support yet")

    def start_print(self, path: Path, name: str, tool_map: dict[int, int] | None = None,
                    send: Send | None = None) -> str | None:
        """Send and start a file; returns the name it got on the printer.
        Raises SendCancelled when ``send`` was cancelled before the start."""
        raise PrinterError("Starting prints isn't supported on this printer yet")

    def action(self, name: str) -> None:
        raise PrinterError(f"'{name}' isn't supported on this printer yet")

    def set_filament(self, index: int, kind: str, vendor: str = "", color: str = "") -> None:
        raise PrinterError("Set the filament on the printer itself")

    # -- printer settings
    def settings(self) -> list[Setting]:
        """The settings this printer has, each read back from the printer now."""
        return []

    def write_setting(self, s: Setting, value) -> None:
        raise PrinterError(f"{s.label} can't be changed on this printer")

    def set_setting(self, sid: str, value, wait: float | None = None) -> list[Setting]:
        """Change one setting, then read it back until the printer shows the new value."""
        if not self.configured:
            raise PrinterError(self.setup_hint or f"{self.profile.name} isn't set up")
        with self._settings_lock:
            current = {s.id: s for s in self.settings()}
            s = current.get(sid)
            if s is None:
                raise PrinterError(f"{self.profile.name} has no setting '{sid}'")
            value = check_value(s, value)
            log.info("%s: setting %s = %r", self.profile.name, sid, value)
            self.write_setting(s, value)
            deadline = time.monotonic() + (wait if wait is not None else self.settings_wait)
            while True:
                now = {x.id: x for x in self.settings()}
                got = now[sid].value if sid in now else None
                if same_value(got, value):
                    return list(now.values())
                if time.monotonic() > deadline:
                    raise PrinterError(f"{self.profile.name} didn't confirm {s.label} (it still reports {got!r})")
                self._settings_wait()

    def _settings_wait(self) -> None:
        time.sleep(0.5)

    # -- built-in calibrations
    @property
    def calibration_running(self) -> bool:
        return bool(self.calibrating and self.calibrating.get("state") == "running")

    def calibration(self, cid: str) -> Calibration:
        for c in self.calibrations:
            if c.id == cid:
                return c
        raise PrinterError(f"{self.profile.name} has no '{cid}' calibration")

    def start_calibration(self, cid: str, params: dict) -> dict:
        """Check the printer is free, then run the calibration in the background."""
        cal = self.calibration(cid)
        values = {}
        for p in cal.params:
            raw = params.get(p["id"], p["default"])
            try:
                v = float(raw)
            except (TypeError, ValueError):
                raise PrinterError(f"{p['label']} must be a number") from None
            if not p["min"] <= v <= p["max"]:
                raise PrinterError(f"{p['label']} must be between {p['min']} and {p['max']}")
            values[p["id"]] = int(v) if float(v).is_integer() else v
        if cal.toolhead:
            try:
                values["toolhead"] = int(params.get("toolhead") or 1)
            except (TypeError, ValueError):
                raise PrinterError("Pick a toolhead") from None
        with self._calib_lock:
            if self.calibration_running:
                raise PrinterError(f"{self.calibrating['name']} is still running")
            st = self.refresh()
            if not st.online:
                raise PrinterError(f"{self.profile.name} is offline")
            if st.state not in IDLE_STATES:
                raise PrinterError(f"{self.profile.name} is {st.state}, not ready for a calibration")
            script = self.calibration_script(cal, values)
            self.calibrating = {"id": cal.id, "name": cal.name, "state": "running", "started": time.time(),
                                "finished": None, "message": "", "minutes": cal.minutes}
        log.info("%s: starting calibration %s %s", self.profile.name, cal.id, values)
        threading.Thread(target=self._run_calibration, args=(script,), name=f"calib-{self.profile.id}",
                         daemon=True).start()
        return self.calibrating

    def _run_calibration(self, script: str) -> None:
        state = self.calibrating
        try:
            self.run_script(script)
            state.update(state="done", message="Finished")
        except Exception as exc:  # noqa: BLE001 - shown on the Printers page
            log.warning("%s: calibration %s failed: %s", self.profile.name, state["id"], exc)
            state.update(state="failed", message=_short(exc))
        state["finished"] = time.time()

    def calibration_script(self, cal: Calibration, values: dict) -> str:
        raise PrinterError(f"{cal.name} isn't supported on this printer yet")

    def run_script(self, script: str) -> None:
        raise PrinterError("Running commands isn't supported on this printer yet")

    def cancel_info(self) -> dict | None:
        """Progress of the last "Cancel print": stopping, stuck (still printing
        long after) or done (stopped; shown for a little while), else None."""
        if self.cancel_sent is None:
            return None
        age = time.time() - self.cancel_sent
        st = self.status
        if st.online and st.state in BUSY_STATES:
            if self.cancel_stopped:  # stopped, and now a new print has started
                self.cancel_sent = None
                return None
            return {"state": "stopping" if age < CANCEL_TIMEOUT else "stuck", "age": round(age)}
        if not st.online:
            if age > CANCEL_TIMEOUT:
                self.cancel_sent = None
                return None
            return {"state": "stopping", "age": round(age)}
        if not self.cancel_stopped:
            self.cancel_stopped = True
            self.cancel_done_at = time.time()
        if time.time() - self.cancel_done_at > CANCEL_DONE_SHOWN:
            self.cancel_sent = None
            return None
        return {"state": "done", "age": round(age)}

    def sending_info(self) -> dict | None:
        """The background send, while it runs and for a little while after
        (a failure stays until the next send or 30 min)."""
        s = self.sending
        if not s:
            return None
        now = time.time()
        good = s["state"] in ("sent", "cancelled", "stopped") and not s.get("message")
        if s["state"] not in ("slicing", "sending") and now - s.get("finished", now) > (SENT_SHOWN if good else 1800):
            return None
        info = {**s, "age": round(now - s["started"])}
        if s["state"] == "sending" and self.send:
            info["stage"] = self.send.stage
        return info

    def to_json(self) -> dict:
        p = self.profile
        return {
            "cancel": self.cancel_info(),
            "sending": self.sending_info(),
            "id": p.id,
            "name": p.name,
            "color": p.color,
            "file_types": list(p.file_types),
            "configured": self.configured,
            "last_online": self.last_online,
            "address": getattr(self, "host", "") or urlsplit(getattr(self, "base_url", "")).hostname,
            "setup_hint": self.setup_hint,
            "can_print": self.can_print and self.configured,
            "can_camera": self.can_camera and self.configured,
            "ams_mapping": self.ams_mapping,
            "calibrations": [asdict(c) for c in self.calibrations] if self.configured else [],
            "calibrating": self.calibrating,
            "status": {**self.status.to_json(), "toolheads": [asdict(t) for t in shown_heads(self)]},
            "light_auto": getattr(self, "light_auto", False),
            "has_settings": self.configured and type(self).settings is not Printer.settings,
        }


def _short(exc: Exception) -> str:
    text = str(exc) or exc.__class__.__name__
    return text if len(text) < 200 else text[:197] + "..."
