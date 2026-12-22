"""Bambu Lab printers (the P1S) in LAN-only / Developer Mode.

Status: MQTT over TLS on port 8883, user ``bblp``, password = the printer's
LAN access code. The printer publishes ``device/<serial>/report``; we ask for a
full report (``pushall``) on connect and every few minutes, and merge the
partial updates it sends in between.
Camera: the P1 series streams JPEG frames over a TLS socket on port 6000 after
an 80-byte login packet. We connect, read one frame, and hang up.
Printing: upload the sliced ``.gcode.3mf`` to the SD card over implicit FTPS
(port 990), then the MQTT ``project_file`` command with an AMS mapping (file
filament -> AMS tray, 254 = the external spool).
Toolheads: the P1S has one nozzle, so the "toolheads" Print Pantry shows are
AMS trays (index = ams_id * 4 + slot, labelled A1..A4, B1..) plus the external
spool (index 254, "Ext"). The print dialog's toolhead picker becomes the AMS
slot picker.
History: the P1S keeps no job list on LAN, so jobs are tracked here from the
state changes in the reports and kept in a small JSON file.
"""

from __future__ import annotations

import ftplib
import hashlib
import json
import logging
import socket
import ssl
import struct
import threading
import time
import zipfile
from pathlib import Path

from . import errors
from .base import IDLE_STATES, Calibration, Printer, PrinterError, Send, SendCancelled, Setting, Status, Temp, Toolhead

log = logging.getLogger("printpantry.bambu")

EXTERNAL = 254  # Bambu's tray id for the spool on the back of the printer
STATE_MAP = {
    "IDLE": "idle",
    "PREPARE": "starting",
    "SLICING": "starting",
    "RUNNING": "printing",
    "PAUSE": "paused",
    "FINISH": "complete",
    "FAILED": "failed",
}
CANCEL_CODES = {0, 50348044}  # print_error after "stop" (0300-400C = task cancelled)
PUSHALL_EVERY = 300.0  # the P1 series asks to be sparing with full reports
# Link watchdog. The P1S sends a report every few seconds even when idle.
RELINK_DOWN = 45.0  # down this long (paho didn't get back): start a fresh connection
NEVER = float("-inf")  # time.monotonic() starts near 0 after a reboot
AMS_PUSH_GAP = 10.0  # after a partial AMS/spool update, ask for a full report (at most this often)
AMS_SETTLE = 8.0  # after asking for that full report, trays count as unsettled this long
QUIET_PROBE = 60.0  # connected but silent this long: ask for a full report
QUIET_RELINK = 120.0  # still silent: the connection is dead, start a fresh one
SNAPSHOT_CACHE = 2.0
CAMERA_PORT = 6000
MAX_FRAME = 4 * 1024 * 1024
KEEP_JOBS = 200

# Calibrations the printer runs itself, through the same "calibration" command
# Bambu Studio sends (option is a bit mask).
P1S_CALIBRATIONS = (
    Calibration(
        "bed_level", "Bed leveling",
        "Homes and probes the bed to build a new bed mesh.",
        "The bed is empty and the build plate is on.", 8,
    ),
    Calibration(
        "vibration", "Vibration compensation",
        "Shakes the toolhead and bed to measure resonance and tunes the motion to cancel it. "
        "It is loud for a few minutes.",
        "Nothing is on the bed and nothing loose is sitting on the printer.", 8,
    ),
    Calibration(
        "motor_noise", "Motor noise cancellation",
        "Measures the motors to reduce their noise while printing.",
        "Nothing is on the bed and the printer can move freely.", 10,
    ),
)
CALIBRATION_OPTION = {"bed_level": 1 << 1, "vibration": 1 << 2, "motor_noise": 1 << 3}
CALIBRATION_START_WAIT = 120.0

# Settings, checked against Bambu Studio's own commands and tried on Brandon's
# P1S (firmware 01.10, LAN mode) in Nov 2026. home_flag bits come from the same.
FLAG_STEP_LOSS = 1 << 4
FLAG_AMS_REMAIN = 1 << 7
FLAG_AMS_REFILL = 1 << 10
SPEED_LEVELS = [{"value": 1, "label": "Silent (50%)"}, {"value": 2, "label": "Standard (100%)"},
                {"value": 3, "label": "Sport (124%)"}, {"value": 4, "label": "Ludicrous (166%)"}]
AI_SENSITIVITY = [{"value": v, "label": v.title()} for v in ("low", "medium", "high")]
XCAM_ACK_WAIT = 6.0
CALIBRATION_TIMEOUT = 3600.0


def _merge(dst: dict, src: dict) -> None:
    """Deep-merge a partial report into the full one (lists are replaced)."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


def _spools_of(report: dict) -> str:
    return json.dumps([report.get("ams"), report.get("vt_tray")], sort_keys=True, default=str)


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _color(value) -> str:
    v = str(value or "").strip().lstrip("#")
    if len(v) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in v):
        if len(v) == 8 and v[6:] == "00":
            return ""  # fully transparent = no colour reported
        return "#" + v[:6].upper()
    return ""


# Bambu's generic filament presets (tray_info_idx) and nozzle range, by material.
GENERIC_FILAMENT = {
    "PLA": ("GFL99", 190, 240),
    "PETG": ("GFG99", 220, 260),
    "ABS": ("GFB99", 240, 270),
    "ASA": ("GFB98", 240, 280),
    "TPU": ("GFU99", 200, 250),
    "PA": ("GFN99", 260, 290),
    "PC": ("GFC99", 260, 280),
    "PVA": ("GFS99", 190, 210),
}


def _tagged(tray: dict) -> bool:
    """A Bambu spool whose RFID tag was read has a non-zero tray_uuid / tag_uid."""
    for key in ("tray_uuid", "tag_uid"):
        v = str(tray.get(key) or "").strip("0 ")
        if v:
            return True
    return False


def error_text(code: int) -> str:
    """Bambu shows print errors as e.g. 0300-400C."""
    h = f"{code:08X}"
    return f"{h[:4]}-{h[4:]}"


def tray_label(index: int, ams_units: int) -> str:
    if index == EXTERNAL:
        return "Ext"
    return f"{'ABCD'[index // 4]}{index % 4 + 1}" if index < 16 else f"#{index}"


def ams_mapping(tool_map: dict[int, int]) -> tuple[list[int], bool]:
    """Bambu's ams_mapping: position = file filament (0-based), value = tray id,
    -1 for filaments the file doesn't use. use_ams is off when everything goes
    to the external spool."""
    if not tool_map:
        return [], False
    n = max(tool_map) + 1
    out = [-1] * n
    for f, h in tool_map.items():
        out[f] = int(h)
    use_ams = any(0 <= h < 16 for h in out)
    if not use_ams:
        return [], False
    return out, True


def plate_gcode(path: Path) -> str:
    """The plate inside a sliced .gcode.3mf, e.g. Metadata/plate_1.gcode."""
    try:
        with zipfile.ZipFile(path) as z:
            names = sorted(n for n in z.namelist() if n.startswith("Metadata/plate_") and n.endswith(".gcode"))
    except (OSError, zipfile.BadZipFile) as exc:
        raise PrinterError(f"{path.name} isn't a sliced Bambu file: {exc}") from None
    if not names:
        raise PrinterError(f"{path.name} has no sliced plate; slice it for the P1S first")
    return names[0]


# ---------------------------------------------------------------- transports
class MqttLink:
    """paho-mqtt connection to the printer. paho reconnects by itself; the driver
    also watches it (``down_for`` / ``silent_for`` / ``alive``) and replaces the
    link when paho gets stuck, because a P1S sometimes drops the socket and
    paho's loop never gets back (the Printers page then says Offline for good)."""

    _seq = 0

    def __init__(self, host: str, serial: str, access_code: str, on_report, on_state=None):
        import paho.mqtt.client as mqtt

        self.serial = serial
        self._on_report = on_report
        self._on_state = on_state or (lambda up: None)
        self.connected = False
        self.error = ""
        now = time.monotonic()
        self.down_at: float | None = now  # when the link last went down (None while up)
        self.last_msg = now
        MqttLink._seq += 1
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id=f"printpantry-{int(time.time())}-{MqttLink._seq}",
                        protocol=mqtt.MQTTv311)
        c.suppress_exceptions = True  # a bad report must never kill paho's network thread
        c.username_pw_set("bblp", access_code)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # the printer's certificate is self-signed
        c.tls_set_context(ctx)
        c.reconnect_delay_set(2, 20)
        c.on_connect = self._connected
        c.on_disconnect = self._disconnected
        c.on_message = self._message
        self.client = c
        self.host = host

    def start(self) -> None:
        self.client.connect_async(self.host, 8883, keepalive=30)
        self.client.loop_start()

    def stop(self) -> None:
        # Don't let a stuck network thread block the caller.
        def _stop():
            try:
                self.client.disconnect()
                self.client.loop_stop()
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_stop, name="mqtt-stop", daemon=True).start()

    @property
    def alive(self) -> bool:
        """False once paho's network thread has died."""
        t = getattr(self.client, "_thread", None)
        return t is not None and t.is_alive()

    def down_for(self) -> float:
        return 0.0 if self.down_at is None else time.monotonic() - self.down_at

    def silent_for(self) -> float:
        return time.monotonic() - self.last_msg

    def _connected(self, client, userdata, flags, reason, properties=None):
        if getattr(reason, "is_failure", False):
            self.error = f"Printer refused the connection ({reason}); check the access code"
            self.connected = False
            log.warning("P1S refused the MQTT connection: %s", reason)
            return
        self.error = ""
        self.connected = True
        self.down_at = None
        self.last_msg = time.monotonic()
        client.subscribe(f"device/{self.serial}/report")
        log.info("P1S MQTT connected")
        self._on_state(True)

    def _disconnected(self, client, userdata, flags, reason, properties=None):
        self.connected = False
        if self.down_at is None:
            self.down_at = time.monotonic()
        if getattr(reason, "is_failure", False):
            self.error = f"Lost connection ({reason}); reconnecting"
        log.warning("P1S MQTT disconnected: %s", reason)
        self._on_state(False)

    def _message(self, client, userdata, msg):
        self.last_msg = time.monotonic()
        try:
            data = json.loads(msg.payload)
            if isinstance(data, dict):
                self._on_report(data)
        except Exception:  # noqa: BLE001 - one odd report must not stop the link
            log.exception("Bad report from the P1S")

    def publish(self, payload: dict) -> None:
        if not self.connected:
            raise PrinterError("Not connected to the printer")
        info = self.client.publish(f"device/{self.serial}/request", json.dumps(payload))
        if info.rc != 0:
            raise PrinterError(f"Couldn't send to the printer (MQTT error {info.rc})")


class ImplicitFTPS(ftplib.FTP_TLS):
    """FTPS with TLS from the first byte (port 990), as Bambu printers use.
    The data connection must reuse the control connection's TLS session."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def store(self, name: str, fh, blocksize: int = 65536) -> None:
        # storbinary's TLS unwrap hangs on the printer; close the data socket instead.
        self.voidcmd("TYPE I")
        conn = self.transfercmd(f"STOR {name}")
        try:
            while chunk := fh.read(blocksize):
                conn.sendall(chunk)
        finally:
            conn.close()
        self.voidresp()


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def default_ftp(host: str, access_code: str):
    ftp = ImplicitFTPS(context=_tls_context(), timeout=30)
    ftp.connect(host, 990)
    ftp.login("bblp", access_code)
    ftp.prot_p()
    return ftp


def _recv_exact(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise PrinterError("The camera closed the connection")
        buf += chunk
    return bytes(buf)


def default_camera(host: str, access_code: str, timeout: float = 8.0) -> bytes:
    auth = (struct.pack("<IIII", 0x40, 0x3000, 0, 0)
            + b"bblp".ljust(32, b"\0") + access_code.encode().ljust(32, b"\0"))
    with socket.create_connection((host, CAMERA_PORT), timeout=timeout) as raw:
        with _tls_context().wrap_socket(raw, server_hostname=host) as s:
            s.sendall(auth)
            size = struct.unpack("<I", _recv_exact(s, 16)[:4])[0]
            if not 0 < size < MAX_FRAME:
                raise PrinterError("The camera sent a bad frame")
            data = _recv_exact(s, size)
    if not data.startswith(b"\xff\xd8"):
        raise PrinterError("The camera sent something that isn't a picture")
    return data


# ---------------------------------------------------------------- driver
class BambuPrinter(Printer):
    can_print = True
    can_camera = True
    ams_mapping = True  # file filaments are mapped to AMS trays at print time
    calibrations = P1S_CALIBRATIONS
    settings_wait = 12.0

    def __init__(self, profile, host: str = "", serial: str = "", access_code: str = "",
                 link_factory=None, ftp_factory=None, camera=None, ledger: Path | None = None,
                 jobs_file: Path | None = None, keep_files: int = 5):
        super().__init__(profile)
        self.host, self.serial, self.access_code = host.strip(), serial.strip(), access_code.strip()
        self.ledger, self.jobs_file, self.keep_files = ledger, jobs_file, keep_files
        self._link_factory = link_factory or (lambda on_report, on_state: MqttLink(
            self.host, self.serial, self.access_code, on_report, on_state))
        self._ftp = ftp_factory or (lambda: default_ftp(self.host, self.access_code))
        self._camera = camera or (lambda: default_camera(self.host, self.access_code))
        self.link = None
        self._link_lock = threading.RLock()
        self._report: dict = {}
        self._report_lock = threading.Lock()
        self._got_report = threading.Event()
        self._pushed_at = NEVER
        self._probe_at = NEVER
        self._ams_dirty = False
        self._ams_push_at = NEVER
        self._abort_at = NEVER
        self._jog_at = NEVER
        self._feed_at = NEVER
        self._feed_target = None
        self._status_at = NEVER
        self._snap: tuple[bytes, float] | None = None
        self._snap_at = 0.0
        self._cam_lock = threading.Lock()
        self._jobs: list[dict] = self._load_jobs()
        self._last_gstate = ""
        self._xcam_ack: dict = {}
        self._xcam_event = threading.Event()
        self._settings_push_at = 0.0
        missing = [n for n, v in (("PP_P1S_HOST", self.host), ("PP_P1S_SERIAL", self.serial),
                                  ("PP_P1S_ACCESS_CODE", self.access_code)) if not v]
        if missing:
            self.configured = False
            self.setup_hint = (
                "Not connected yet: " + ", ".join(missing) + " missing. Put the P1S's IP, serial and LAN "
                "access code (Settings > WLAN on the printer) in src/.pp_p1s on the NAS and redeploy."
            )
            self.status = Status(online=False, state="not_set_up", message=self.setup_hint)

    # ------------------------------------------------------------ connection
    def _ensure_link(self):
        with self._link_lock:
            if self.link is None:
                def report(data):
                    if self.link is link:
                        self.on_report(data)

                def state(up):
                    if self.link is link:
                        self._link_state(up)

                link = self._link_factory(report, state)
                self.link = link
                link.start()
            return self.link

    def reconnect(self):
        with self._link_lock:
            self._relink("manual retry")
            self._ensure_link()
        self._got_report.wait(3)
        return self.refresh()

    def _link_state(self, up: bool) -> None:
        if up:
            self._pushed_at = NEVER  # ask for a full report right away
        else:
            self._invalidate_report()

    def _invalidate_report(self):
        with self._report_lock:
            self._report.clear()
            self._got_report.clear()
            self._status_at = NEVER

    def stop(self) -> None:
        super().stop()
        if self.link is not None:
            try:
                self.link.stop()
            except Exception:  # noqa: BLE001
                pass

    def _send(self, payload: dict) -> None:
        self._ensure_link().publish(payload)

    def _print_cmd(self, command: str, **extra) -> None:
        self._send({"print": {"sequence_id": "0", "command": command, **extra}})

    def on_report(self, data: dict) -> None:
        x = data.get("xcam")
        if isinstance(x, dict) and x.get("command") == "xcam_control_set":
            self._xcam_ack = x
            self._xcam_event.set()
        p = data.get("print")
        if not isinstance(p, dict):
            return
        spools = "ams" in p or "vt_tray" in p
        with self._report_lock:
            before = _spools_of(self._report) if spools else None
            _merge(self._report, p)
            if p.get("command") == "push_status":
                self._status_at = time.monotonic()
            # (The first report filling them in isn't a change.)
            changed = spools and before != _spools_of({}) and _spools_of(self._report) != before
        # A spool loaded, swapped or read: the update may name only some trays or
        # fields, so follow it with a full report to get every tray right. (A
        # full report that changes nothing doesn't ask again.)
        if changed:
            self._ams_dirty = True
        if "gcode_state" in p:
            self._got_report.set()

    # ------------------------------------------------------------ status
    def _relink(self, why: str) -> None:
        log.warning("P1S link: %s; starting a fresh MQTT connection", why)
        old, self.link = self.link, None
        self._invalidate_report()
        if old is not None:
            try:
                old.stop()
            except Exception:  # noqa: BLE001
                pass
        self._pushed_at = NEVER
        self._probe_at = NEVER

    def _watch_link(self) -> None:
        """Replace the MQTT link when it is dead, stuck reconnecting, or silent."""
        link = self.link
        if link is None or not hasattr(link, "down_for"):
            return
        if not link.alive:
            self._relink("network thread stopped")
        elif not link.connected and link.down_for() > RELINK_DOWN:
            self._relink(f"down for {link.down_for():.0f}s ({link.error or 'no answer'})")
        elif link.connected and link.silent_for() > QUIET_RELINK:
            self._relink(f"no report for {link.silent_for():.0f}s")
        elif link.connected and link.silent_for() > QUIET_PROBE and time.monotonic() - self._probe_at > QUIET_PROBE:
            self._probe_at = time.monotonic()
            try:
                link.publish({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
            except PrinterError:
                pass

    def poll(self) -> Status:
        with self._link_lock:
            return self._poll_link()

    def _poll_link(self) -> Status:
        self._watch_link()
        link = self._ensure_link()
        if not link.connected:
            raise PrinterError(link.error or "Connecting to the printer over MQTT")
        now = time.monotonic()
        if self._ams_dirty and now - self._ams_push_at > AMS_PUSH_GAP:
            self._ams_dirty = False
            self._ams_push_at = now
            link.publish({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
        if now - self._pushed_at > PUSHALL_EVERY:
            self._pushed_at = now
            link.publish({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
            if not self._got_report.is_set():
                self._got_report.wait(5.0)
        if not self._got_report.is_set():
            raise PrinterError("Connected, waiting for the printer's first report")
        with self._report_lock:
            report = json.loads(json.dumps(self._report))
        st = self.parse(report)
        # A partial AMS update replaces the tray list with just the trays (and
        # fields) it names, so until the full report is back a loaded tray can
        # look empty. Say so, so nothing acts on it.
        st.heads_settled = not self._ams_dirty and time.monotonic() - self._ams_push_at > AMS_SETTLE
        self._track_job(report, st)
        return st

    def parse(self, r: dict) -> Status:
        st = Status(online=True)
        gstate = str(r.get("gcode_state") or "IDLE").upper()
        st.state = STATE_MAP.get(gstate, "idle")
        err = int(_num(r.get("print_error"), 0) or 0)
        if gstate == "FAILED":
            if err in CANCEL_CODES:
                st.state = "cancelled"
            else:
                st.message = f"Print failed (error {error_text(err)})"
        elif err and st.state in ("printing", "paused"):
            st.message = f"Printer error {error_text(err)}"
        hms = [e for e in (r.get("hms") or []) if isinstance(e, dict)]
        if err and err not in CANCEL_CODES and st.state in ("printing", "paused", "failed"):
            st.problem, others = errors.bambu_error(err, hms, st.state)
            st.message = ("Print failed: " if st.state == "failed" else "") + f"{st.problem['title']} ({error_text(err)})"
            st.blockers.extend(others)
        elif hms and st.state in ("printing", "paused"):
            st.blockers.extend(p for p in (errors.bambu_hms(e) for e in hms) if p)
            if not st.message:
                st.message = st.blockers[0]["title"] if st.blockers else f"{len(hms)} printer warning(s) on the screen"

        st.file = str(r.get("subtask_name") or r.get("gcode_file") or "")
        if st.state in ("printing", "paused") or (st.file and st.state in ("complete", "cancelled", "failed")):
            pct = _num(r.get("mc_percent"))
            st.progress = pct / 100 if pct is not None else None
            st.layer = int(_num(r.get("layer_num"), 0) or 0) or None
            st.total_layers = int(_num(r.get("total_layer_num"), 0) or 0) or None
            if st.state in ("printing", "paused"):
                left = _num(r.get("mc_remaining_time"))
                st.eta_seconds = left * 60 if left is not None else None
                started = _num(r.get("gcode_start_time"))
                if started and started > 1e9:
                    st.print_seconds = max(0.0, time.time() - started)

        st.temps.append(Temp("Nozzle", _num(r.get("nozzle_temper")), _num(r.get("nozzle_target_temper"))))
        st.temps.append(Temp("Bed", _num(r.get("bed_temper")), _num(r.get("bed_target_temper"))))

        for light in r.get("lights_report") or []:
            if light.get("node") == "chamber_light":
                st.light = light.get("mode") in ("on", "flashing")

        st.toolheads = self._trays(r)
        if (r.get("ams") or {}).get("ams"):
            st.ams_feed = self._feed_state(r, st.toolheads)
        return st

    def _feed_state(self, r, heads):
        ams = r["ams"]
        current = str(ams.get("tray_now", ""))
        target = str(ams.get("tray_tar", ""))
        sensor = r.get("hw_switch_state")
        now = time.monotonic()
        state = r.get("ams_status")
        busy = state not in (0, 768)
        try:
            bits = int(ams.get("tray_exist_bits", ""), 16)
        except (ValueError, TypeError):
            bits = 0
        slots = [h.index for h in heads if 0 <= h.index < 16 and h.loaded and bits & (1 << h.index)]
        names = {str(h.index): h.label for h in heads}
        names.update({"254": "External spool", "255": "None"})
        changing = isinstance(state, int) and state >> 8 == 1
        can_abort = (changing and now - self._status_at <= 15 and now - self._abort_at >= 10
                     and r.get("gcode_state") in ("IDLE", "FINISH", "FAILED") and not self.calibration_running)
        reason = ""
        pending = now - self._feed_at < 15 and str(self._feed_target) != current
        if now - self._status_at > 15:
            reason = "Waiting for fresh printer data."
        elif changing and now - self._abort_at < 10:
            reason = "Cancel requested. Waiting for the P1S to finish."
        elif changing and now - self._abort_at < 60:
            reason = "Cancellation not confirmed. Check the P1S display before retrying."
        elif target == "254" and (busy or r.get("print_error")):
            reason = "External spool requested. Cancel the filament change here or clear the prompt on the P1S."
        elif r.get("gcode_state") not in ("IDLE", "FINISH", "FAILED") or self.calibration_running:
            reason = "Wait for the printer to finish."
        elif r.get("print_error") not in CANCEL_CODES or r.get("hms"):
            reason = "Check the warning on the P1S and resolve it before feeding filament."
        elif busy:
            reason = ("Changing filament to " + names[target] + "." if target in names and target != "255"
                      else "AMS busy. Check the printer for progress.")
        elif now - self._jog_at < 4:
            reason = "Wait for the extruder move to finish."
        elif pending:
            reason = "Request sent. Waiting for the printer to confirm."
        elif self._ams_dirty or now - self._ams_push_at <= AMS_SETTLE:
            reason = "Refreshing tray information."
        elif current == "254":
            reason = "Unload the external spool on the P1S first."
        elif current not in names or sensor not in (0, 1):
            reason = "Waiting for tray and toolhead readings."
        elif (current == "255") != (sensor == 0):
            reason = "Tray and toolhead sensor disagree. Check for a broken strand or jam."
        elif current != "255" and int(current) not in slots:
            reason = "Check the active tray on the P1S."
        return dict(source=names.get(current, "Unknown"), sensor=sensor, reason=reason, can_abort=can_abort,
                    busy=(state is not None and busy) or pending or now - self._jog_at < 4,
                    slots=slots if not reason and current == "255" else [],
                    unload=int(current) if not reason and current != "255" else None)

    def maintenance(self, tool: str, value: int):
        # Accept only bounded, pre-defined actions. Never forward client G-code.
        if not self.configured or not self.link or not self.link.connected:
            raise PrinterError("P1S offline")
        with self._report_lock:
            r = json.loads(json.dumps(self._report))
        now = time.monotonic()
        if now - self._status_at > 15:
            raise PrinterError("Waiting for fresh printer data.")
        if r.get("gcode_state") not in ("IDLE", "FINISH", "FAILED") or self.calibration_running:
            raise PrinterError("Wait for the printer to finish.")
        feed = self.parse(r).ams_feed
        if tool == "abort" and value == 0:
            if not feed or not feed["can_abort"]:
                raise PrinterError("No manual filament change available to cancel. Check the P1S display.")
            self._print_cmd("ams_control", param="abort")
            self._abort_at = now
            self._feed_at = NEVER
            self._pushed_at = NEVER
            self.refresh()
            return
        if (feed and feed["busy"]) or r.get("ams_status") not in (0, 768):
            raise PrinterError("Finish or cancel the current AMS operation first.")
        if tool == "cool" and value == 0:
            command = "M104 S0\nM140 S0"
        elif r.get("print_error") not in CANCEL_CODES or r.get("hms"):
            raise PrinterError("Resolve the printer warning first.")
        elif tool == "bed" and 0 <= value <= 100:
            command = f"M140 S{value}"
        elif tool == "nozzle" and 0 <= value <= 260:
            command = f"M104 S{value}"
        elif tool in ("extrude", "retract") and value == 5:
            if now - self._jog_at < 4 or (feed and feed["reason"] and feed["source"] != "External spool"):
                raise PrinterError("Wait for the filament path to settle and check the sensor.")
            if r.get("hw_switch_state") != 1:
                raise PrinterError("No filament detected at the toolhead.")
            target = _num(r.get("nozzle_target_temper"), 0)
            actual = _num(r.get("nozzle_temper"), 0)
            if not (190 <= target <= 260 and 190 <= actual <= 265 and abs(actual - target) <= 5):
                raise PrinterError("Heat the nozzle to the spool temperature and wait until it is within 5 °C.")
            distance = 5 if tool == "extrude" else -5
            command = f"M83\nG1 E{distance} F120"
            self._jog_at = now
        else:
            raise PrinterError("Unsupported maintenance action or temperature")
        self._print_cmd("gcode_line", param=command + "\n")
        self._pushed_at = NEVER
        self.refresh()

    def feed_ams(self, index: int, unload: bool):
        if not self.configured or not self.link or not self.link.connected:
            raise PrinterError("P1S offline")
        with self._report_lock:
            r = json.loads(json.dumps(self._report))
        feed = self.parse(r).ams_feed
        if not feed or feed["reason"]:
            raise PrinterError(feed["reason"] if feed else "No AMS detected")
        if (unload and feed["unload"] != index) or (not unload and index not in feed["slots"]):
            raise PrinterError("Tray unavailable. Check the active spool and toolhead sensor.")
        target = 255 if unload else index
        temp = 210 if unload else -1
        self._print_cmd("ams_change_filament", ams_id=index // 4, slot_id=255 if unload else index % 4,
                        target=target, curr_temp=temp, tar_temp=temp, soft_temp=0)
        self._feed_target = target
        self._feed_at = time.monotonic()
        self._pushed_at = NEVER
        self.refresh()

    def _trays(self, r: dict) -> list[Toolhead]:
        ams = r.get("ams") or {}
        units = ams.get("ams") or []
        now = str(ams.get("tray_now", "255"))
        heads: list[Toolhead] = []
        for unit in units:
            try:
                aid = int(unit.get("id", 0))
            except (TypeError, ValueError):
                continue
            for tray in unit.get("tray") or []:
                try:
                    idx = aid * 4 + int(tray.get("id", 0))
                except (TypeError, ValueError):
                    continue
                heads.append(self._tray(idx, tray, len(units), now))
        vt = r.get("vt_tray")
        if isinstance(vt, dict) or not units:
            heads.append(self._tray(EXTERNAL, vt or {}, len(units), now))
        return sorted(heads, key=lambda t: t.index)

    @staticmethod
    def _tray(idx: int, tray: dict, units: int, now: str) -> Toolhead:
        kind = str(tray.get("tray_type") or "")
        loaded = bool(kind) if idx != EXTERNAL else (True if kind else None)
        return Toolhead(
            index=idx,
            type=kind,
            color=_color(tray.get("tray_color")) if kind else "",
            vendor=str(tray.get("tray_sub_brands") or ""),
            loaded=loaded,
            active=(now == str(idx)),
            label=tray_label(idx, units),
            tagged=bool(kind) and _tagged(tray),
        )

    # ------------------------------------------------------------ filament
    def set_filament(self, index: int, kind: str, vendor: str = "", color: str = "") -> None:
        """Tell the P1S what's in an AMS tray (or the external spool), like
        Bambu Studio's tray edit does (ams_filament_setting)."""
        kind = kind.strip().upper()
        base = next((k for k in sorted(GENERIC_FILAMENT, key=len, reverse=True) if kind.startswith(k)), None)
        if base is None:
            raise PrinterError(f"The P1S has no generic preset for {kind or 'that filament'}")
        code, lo, hi = GENERIC_FILAMENT[base]
        if index == EXTERNAL:
            ams_id, tray_id = 255, EXTERNAL
        elif 0 <= index < 16:
            ams_id, tray_id = index // 4, index % 4
        else:
            raise PrinterError("No such AMS tray")
        rgb = color.lstrip("#").upper() or "FFFFFF"
        if len(rgb) != 6 or any(c not in "0123456789ABCDEF" for c in rgb):
            raise PrinterError("Colour must look like #RRGGBB")
        self._print_cmd("ams_filament_setting", ams_id=ams_id, tray_id=tray_id, tray_info_idx=code,
                        tray_color=rgb + "FF", nozzle_temp_min=lo, nozzle_temp_max=hi,
                        tray_type=base, setting_id="")
        self._ams_dirty = True  # ask for a full report so the change shows up

    # ------------------------------------------------------------ job tracking (history)
    def _load_jobs(self) -> list[dict]:
        try:
            jobs = json.loads(self.jobs_file.read_text())
            return [j for j in jobs if isinstance(j, dict) and j.get("job_id")]
        except (OSError, ValueError, AttributeError):
            return []

    def _save_jobs(self) -> None:
        if not self.jobs_file:
            return
        self._jobs = self._jobs[-KEEP_JOBS:]
        tmp = self.jobs_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._jobs))
        tmp.replace(self.jobs_file)

    def _track_job(self, r: dict, st: Status) -> None:
        gstate = str(r.get("gcode_state") or "IDLE").upper()
        cur = self._jobs[-1] if self._jobs else None
        pct = _num(r.get("mc_percent"))
        if cur and cur.get("status") == "in_progress" and pct is not None and gstate in ("RUNNING", "PAUSE"):
            cur["progress"] = max(0.0, min(1.0, pct / 100))  # how far it got, for cancelled jobs
        if gstate == self._last_gstate:
            return
        self._last_gstate = gstate
        name = st.file
        started = _num(r.get("gcode_start_time"))
        if not started or started < 1e9:
            started = None
        cur = self._jobs[-1] if self._jobs else None
        if gstate in ("PREPARE", "RUNNING", "PAUSE") and name:
            start = started or time.time()
            # Same file still running: the P1S often sends no start time, so after an
            # app restart "now" is not a new job.
            if cur and cur.get("status") == "in_progress" and cur.get("filename") == name \
                    and (started is None or abs((cur.get("start_time") or 0) - start) < 600):
                return
            if cur and cur.get("status") == "in_progress":
                cur.update(status="interrupted", end_time=time.time())
            self._jobs.append({"job_id": str(int(start)), "filename": name, "start_time": start,
                               "end_time": None, "status": "in_progress", "metadata": {}})
            self._save_jobs()
        elif gstate in ("FINISH", "FAILED") and cur and cur.get("status") == "in_progress":
            end = time.time()
            err = int(_num(r.get("print_error"), 0) or 0)
            status = "completed" if gstate == "FINISH" else ("cancelled" if err in CANCEL_CODES else "error")
            dur = end - (cur.get("start_time") or end)
            cur.update(status=status, end_time=end, print_duration=dur, total_duration=dur)
            self._save_jobs()

    def job_history(self, limit: int = 50) -> list[dict]:
        """Jobs seen by Print Pantry, newest first, shaped like Moonraker's."""
        return [dict(j) for j in reversed(self._jobs[-limit:])]

    # ------------------------------------------------------------ camera
    def snapshot(self) -> tuple[bytes, float | None]:
        with self._cam_lock:
            now = time.monotonic()
            if self._snap and now - self._snap_at < SNAPSHOT_CACHE:
                return self._snap
            try:
                data = self._camera()
            except PrinterError:
                raise
            except OSError as exc:
                raise PrinterError(f"Camera unavailable: {exc}") from exc
            self._snap = (data, time.time())
            self._snap_at = now
            return self._snap

    # ------------------------------------------------------------ printing
    def start_print(self, path: Path, name: str, tool_map: dict[int, int] | None = None,
                    send: Send | None = None) -> str:
        send = send or Send()
        if not name.lower().endswith(".gcode.3mf"):
            raise PrinterError("The P1S prints sliced .gcode.3mf files; slice it for the P1S first")
        st = self.refresh()
        if not st.online:
            raise PrinterError(f"{self.profile.name} is offline: {st.message or 'no answer'}")
        if st.state not in IDLE_STATES:
            raise PrinterError(f"{self.profile.name} is {st.state}, not ready for a new print")
        plate = plate_gcode(path)
        md5 = hashlib.md5(path.read_bytes()).hexdigest()
        remote = name
        send.check()
        try:
            self._upload(path, remote, send)
            st = self.refresh()
            if st.state not in IDLE_STATES:
                raise PrinterError(f"File uploaded, but {self.profile.name} is now {st.state}, so it wasn't started")
        except SendCancelled:
            self._drop_upload(remote, send)
            raise
        mapping, use_ams = ams_mapping(tool_map or {})
        cmd = {
            "param": plate,
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": remote,
            "file": remote,
            "url": f"file:///sdcard/{remote}",
            "md5": md5,
            "timelapse": False,
            "bed_type": "auto",
            "bed_levelling": True,
            "flow_cali": False,
            "vibration_cali": True,
            "layer_inspect": False,
            "use_ams": use_ams,
        }
        if use_ams:
            cmd["ams_mapping"] = mapping
        try:
            send.commit()
        except SendCancelled:
            self._drop_upload(remote, send)
            raise
        log.info("%s: project_file %s plate %s ams %s", self.profile.name, remote, plate, mapping or "off")
        self._print_cmd("project_file", **cmd)
        self._wait_started()
        send.started()
        try:
            self.forget_old_uploads(remote)
        except Exception as exc:  # noqa: BLE001 - the print started; cleanup can wait
            log.warning("couldn't clean up old uploads on %s: %s", self.profile.name, exc)
        return remote

    def _upload(self, path: Path, remote: str, send: Send) -> None:
        ftp = self._ftp()
        try:
            with path.open("rb") as fh:
                ftp.store(remote, send.reader(fh))
        except ftplib.all_errors as exc:
            send.check()  # cancelled while the connection was failing: that's a cancel
            raise PrinterError(f"Couldn't copy the file to the printer's SD card: {exc}") from exc
        finally:
            try:
                ftp.quit()
            except Exception:  # noqa: BLE001
                pass

    def _drop_upload(self, remote: str, send: Send) -> None:
        """Take a cancelled upload off the SD card: the printer keeps whatever part
        arrived, and it would show up there as a broken file."""
        try:
            ftp = self._ftp()
            try:
                ftp.delete(remote)
            finally:
                try:
                    ftp.quit()
                except Exception:  # noqa: BLE001
                    pass
        except ftplib.all_errors as exc:
            if str(exc).startswith("550"):  # nothing there
                return
            send.leftover = remote
            log.warning("couldn't delete cancelled %s from %s: %s", remote, self.profile.name, exc)

    def _wait_started(self, timeout: float = 20.0) -> None:
        """Wait for the printer to leave idle, or report why it refused."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(1.0)
            st = self.refresh()
            if st.state in ("starting", "printing", "paused"):
                return
            if st.state == "failed":
                raise PrinterError(f"{self.profile.name} refused the print: {st.message}")
        log.warning("%s didn't report starting within %.0fs", self.profile.name, timeout)

    # ------------------------------------------------------------ SD card cleanup
    def _read_ledger(self) -> list[str]:
        try:
            names = json.loads(self.ledger.read_text())
            return [n for n in names if isinstance(n, str)]
        except (OSError, ValueError, AttributeError):
            return []

    def forget_old_uploads(self, latest: str) -> list[str]:
        """Record ``latest``; delete our uploads beyond the newest ``keep_files`` from the SD card."""
        if self.ledger is None:
            return []
        names = [n for n in self._read_ledger() if n != latest] + [latest]
        removed: list[str] = []
        if self.keep_files > 0 and len(names) > self.keep_files:
            old, names = names[: -self.keep_files], names[-self.keep_files:]
            ftp = self._ftp()
            try:
                for name in old:
                    try:
                        ftp.delete(name)
                        removed.append(name)
                    except ftplib.error_perm as exc:
                        if str(exc).startswith("550"):  # already gone
                            removed.append(name)
                        else:
                            names.insert(0, name)
                    except ftplib.all_errors:
                        names.insert(0, name)
            finally:
                try:
                    ftp.quit()
                except Exception:  # noqa: BLE001
                    pass
        tmp = self.ledger.with_suffix(".tmp")
        tmp.write_text(json.dumps(names))
        tmp.replace(self.ledger)
        if removed:
            log.info("removed %d old uploads from %s: %s", len(removed), self.profile.name, ", ".join(removed))
        return removed

    # ------------------------------------------------------------ actions
    def action(self, name: str) -> None:
        if name in ("light_on", "light_off"):
            mode = "on" if name == "light_on" else "off"
            self._send({"system": {"sequence_id": "0", "command": "ledctrl", "led_node": "chamber_light",
                                   "led_mode": mode, "led_on_time": 500, "led_off_time": 500,
                                   "loop_times": 0, "interval_time": 0}})
            with self._report_lock:  # the printer confirms a moment later; show it now
                self._report["lights_report"] = [{"node": "chamber_light", "mode": mode}]
            self._snap_at = 0.0
            self.refresh()
            return
        if name in ("pause", "resume"):
            self._print_cmd(name)
        elif name in ("cancel", "estop"):
            # No emergency stop over LAN; stopping the print is the closest.
            self._print_cmd("stop")
            if self.calibrating and self.calibrating.get("state") == "running":
                self.calibrating.update(state="failed", message="Stopped", finished=time.time())
        else:
            raise PrinterError(f"Unknown action '{name}'")
        time.sleep(1.0)
        self.refresh()

    # ------------------------------------------------------------ settings
    def settings(self) -> list[Setting]:
        st = self.refresh()
        if not st.online:
            raise PrinterError(f"{self.profile.name} is offline: {st.message or 'no answer'}")
        with self._report_lock:
            r = json.loads(json.dumps(self._report))
        flag = int(_num(r.get("home_flag"), 0) or 0) & 0xFFFFFFFF
        ams = r.get("ams") or {}
        xcam = r.get("xcam") if isinstance(r.get("xcam"), dict) else {}
        saved = self.saved_settings
        if "printing_monitor" in xcam:  # newer firmware reports it; 01.10 on the P1S doesn't
            ai, sens, note = bool(xcam["printing_monitor"]), xcam.get("halt_print_sensitivity"), ""
        else:
            ai, sens = saved.get("printing_monitor"), saved.get("halt_print_sensitivity")
            note = ("The P1S doesn't report this setting, so this is what it last confirmed to Print Pantry."
                    if ai is not None else "The P1S doesn't report this setting. Set it here once to see it.")
        out = [
            Setting("ai_monitor", "AI camera detection", "Spaghetti detection", "toggle", ai,
                    "The camera watches each print and pauses it when it sees spaghetti (loose strands of filament).",
                    note=note),
            Setting("ai_sensitivity", "AI camera detection", "Spaghetti sensitivity", "choice", sens,
                    "High catches problems sooner but pauses for false alarms more often.", options=AI_SENSITIVITY,
                    disabled="" if ai else "Turn on spaghetti detection first"),
            Setting("step_loss", "Printer", "Recover from step loss", "toggle", bool(flag & FLAG_STEP_LOSS),
                    "If the toolhead gets knocked and loses its place, re-home and carry on instead of "
                    "printing shifted layers."),
            Setting("camera_record", "Printer", "Camera recording", "toggle",
                    (r.get("ipcam") or {}).get("ipcam_record") == "enable",
                    "Lets the printer's camera record to its SD card. Print Pantry's camera view works either way."),
        ]
        if ams.get("ams"):
            out += [
                Setting("ams_refill", "AMS", "Auto refill", "toggle", bool(flag & FLAG_AMS_REFILL),
                        "When a spool runs out, carry on with another AMS slot that has the same filament."),
                Setting("ams_read_insert", "AMS", "Read RFID when a spool is inserted", "toggle",
                        bool(ams.get("insert_flag")), "Reads the Bambu spool's tag to fill in the material and colour."),
                Setting("ams_read_startup", "AMS", "Read RFID at power on", "toggle",
                        bool(ams.get("power_on_flag")), "Reads every spool's tag when the printer starts."),
                Setting("ams_remain", "AMS", "Estimate remaining filament", "toggle", bool(flag & FLAG_AMS_REMAIN),
                        "Works out how much is left on Bambu spools."),
            ]
        printing = st.state in ("printing", "paused")
        out.append(Setting("speed", "While printing", "Speed", "choice", int(_num(r.get("spd_lvl"), 2) or 2),
                           options=SPEED_LEVELS, note="Applies to the current print.",
                           disabled="" if printing else "Only while printing"))
        return out

    def write_setting(self, s: Setting, value) -> None:
        with self._report_lock:
            r = self._report
            ams = r.get("ams") or {}
            flag = int(_num(r.get("home_flag"), 0) or 0)
        seq = str(int(time.time()) % 100000)
        if s.id in ("ai_monitor", "ai_sensitivity"):
            on = value if s.id == "ai_monitor" else True
            sens = value if s.id == "ai_sensitivity" else (self.saved_settings.get("halt_print_sensitivity") or "medium")
            self._xcam_event.clear()
            self._send({"xcam": {"command": "xcam_control_set", "sequence_id": seq, "module_name": "printing_monitor",
                                 "control": on, "enable": on, "print_halt": True, "halt_print_sensitivity": sens}})
            if not self._xcam_event.wait(XCAM_ACK_WAIT):
                raise PrinterError(f"{self.profile.name} didn't answer the {s.label} change")
            ack = self._xcam_ack
            if str(ack.get("result", "")).upper() != "SUCCESS":
                raise PrinterError(f"{self.profile.name} refused {s.label}: {ack.get('reason') or ack.get('result')}")
            self.save_settings(printing_monitor=bool(ack.get("control", on)),
                               halt_print_sensitivity=ack.get("halt_print_sensitivity", sens))
            return
        if s.id == "step_loss":
            cmd = {"print": {"command": "print_option", "option": int(value), "auto_recovery": value}}
        elif s.id == "ams_refill":
            cmd = {"print": {"command": "print_option", "auto_switch_filament": value}}
        elif s.id.startswith("ams_"):
            opts = {"startup_read_option": bool(ams.get("power_on_flag")),
                    "tray_read_option": bool(ams.get("insert_flag")),
                    "calibrate_remain_flag": bool(flag & FLAG_AMS_REMAIN)}
            key = {"ams_read_insert": "tray_read_option", "ams_read_startup": "startup_read_option",
                   "ams_remain": "calibrate_remain_flag"}[s.id]
            opts[key] = value
            cmd = {"print": {"command": "ams_user_setting", "ams_id": -1, **opts}}
        elif s.id == "camera_record":
            cmd = {"camera": {"command": "ipcam_record_set", "control": "enable" if value else "disable"}}
        elif s.id == "speed":
            cmd = {"print": {"command": "print_speed", "param": str(value)}}
        else:
            raise PrinterError(f"{s.label} can't be changed")
        for body in cmd.values():
            body["sequence_id"] = seq
        self._settings_push_at = time.monotonic() + 3.0
        self._send(cmd)

    def _settings_wait(self) -> None:
        # The printer usually sends the change by itself; if not, ask once for a full report.
        time.sleep(0.5)
        if self._settings_push_at and time.monotonic() > self._settings_push_at:
            self._settings_push_at = 0.0
            self._send({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})

    # ------------------------------------------------------------ calibration
    def calibration_script(self, cal: Calibration, values: dict) -> str:
        return str(CALIBRATION_OPTION[cal.id])

    def run_script(self, script: str) -> None:
        self._print_cmd("calibration", option=int(script))
        start = time.monotonic()
        busy = False
        while time.monotonic() - start < CALIBRATION_TIMEOUT:
            time.sleep(3.0)
            st = self.refresh()
            with self._report_lock:
                stage = int(_num(self._report.get("stg_cur"), 0) or 0)
            working = st.state not in IDLE_STATES or stage not in (0, 255, -1)
            if working:
                busy = True
            elif busy:
                return
            elif time.monotonic() - start > CALIBRATION_START_WAIT:
                raise PrinterError("The printer didn't start the calibration")
        raise PrinterError("The calibration didn't finish within an hour")
