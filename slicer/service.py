"""Print Pantry slicer service: a small HTTP API around the OrcaSlicer CLI.

Runs in its own container next to the main app (see slicer/Dockerfile) and is
only reachable on the compose network. Standard library only.

    GET  /health                       slicer version, preset counts
    GET  /options?printer=u1&path=..   presets to choose from, sensible defaults
    POST /objects {"paths": [..]}      the objects/bodies to give filaments to (see objects.py)
    POST /objects/mesh {"paths": [..]} their triangles for the preview (binary)
    POST /ready {"path": ..}           the file as a 3MF that carries its print settings
    POST /jobs                         queue a slice; returns {"id": ...}
    GET  /jobs                         recent jobs
    GET  /jobs/<id>                    one job: state, message, outputs, log tail
    GET  /calibration/flow             flow ratio tests on offer
    POST /calibration/flow             queue a flow ratio test print (see calibration.py)

One job runs at a time (the NAS has little free memory). Output files are
written into the library next to the source, in a "sliced" folder, named
<source>_U1.gcode or <source>_P1S.gcode.3mf, so the library scanner files them
under the same model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from xml.etree import ElementTree as ET
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import calibration as C
import filament_tests as FT
import layout as L
import objects as O
import orient as OR
import pauses as PZ
import presets as P
import project
import render as R
import skin as S

log = logging.getLogger("slicer")

BIN = os.environ.get("SLICER_BIN", "/opt/orca/AppRun")
PROFILES = Path(os.environ.get("SLICER_PROFILES", "/opt/orca/resources/profiles"))
VERSION = os.environ.get("SLICER_VERSION", "")
LIBRARY = Path(os.environ.get("PP_LIBRARY", "/library"))
CONFIG = Path(os.environ.get("PP_CONFIG", "/config"))
WORK = Path(os.environ.get("SLICER_WORK", tempfile.gettempdir())) / "pp-slicer"
ORIENTED = WORK / "oriented"  # rotated STL copies (see orient.py)
TIMEOUT = int(os.environ.get("SLICER_TIMEOUT", "1200"))
PORT = int(os.environ.get("PP_SLICER_PORT", "8485"))
OUT_DIR = "sliced"
TYPE_DIRS = {"stl", "stls", "3mf", "3mfs", "gcode", "gcodes", "sliced", "prints", "print files",
             "files", "models", "model", "project", "projects", "source", "sources"}


@dataclass(frozen=True)
class Printer:
    id: str
    name: str
    vendor: str  # profile vendor folder
    model: str  # printer_model in the profiles
    output: str  # "gcode" or "gcode.3mf"
    tag: str  # file name suffix
    max_filaments: int
    default_machine: str


PRINTERS = {
    "u1": Printer("u1", "Snapmaker U1", "Snapmaker", "Snapmaker U1", "gcode", "U1", 4,
                  "Snapmaker U1 (0.4 nozzle)"),
    "p1s": Printer("p1s", "Bambu P1S", "BBL", "Bambu Lab P1S", "gcode.3mf", "P1S", 16,
                   "Bambu Lab P1S 0.4 nozzle"),
}

# Bed type name in the slicer -> filament key holding its temperature, label.
BED_TYPES = [
    ("Textured PEI Plate", "textured_plate_temp", "Textured PEI"),
    ("High Temp Plate", "hot_plate_temp", "Smooth PEI / High Temp"),
    ("Cool Plate", "cool_plate_temp", "Cool Plate"),
    ("Engineering Plate", "eng_plate_temp", "Engineering Plate"),
    ("Textured Cool Plate", "textured_cool_plate_temp", "Textured Cool Plate"),
    ("Supertack Plate", "supertack_plate_temp", "Supertack Plate"),
]
BED_KEYS = {b[0]: b[1] for b in BED_TYPES}


# ---------------------------------------------------------------- presets

class PresetCache:
    """Loads presets once, and again when the config folder changes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.lib: P.PresetLibrary | None = None
        self.stamp = None
        self.options_cache: dict = {}

    def _stamp(self):
        if not CONFIG.is_dir():
            return None
        return tuple(sorted((str(p), p.stat().st_mtime, p.stat().st_size) for p in CONFIG.rglob("*") if p.is_file()))

    def get(self) -> P.PresetLibrary:
        with self.lock:
            stamp = self._stamp()
            if self.lib is None or stamp != self.stamp:
                vendors = tuple(dict.fromkeys(p.vendor for p in PRINTERS.values()))
                self.lib = P.PresetLibrary(PROFILES, CONFIG, vendors=vendors).load()
                self.stamp = stamp
                self.options_cache = {}
                log.info("loaded %d system and %d user presets", len(self.lib.system), len(self.lib.user))
            return self.lib


PRESETS = PresetCache()


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _temp(fil: dict, key: str) -> int:
    try:
        return int(float(_first(fil.get(key, 0)) or 0))
    except (TypeError, ValueError):
        return 0


# Fallbacks when a filament preset has no temperature for a plate. Snapmaker's
# built-in filaments only set the smooth (High Temp) plate, but the U1's own
# plate is textured PEI. Textured PEI runs the same temperature as smooth PEI.
PLATE_FALLBACK = {
    "textured_plate_temp": ("hot_plate_temp", "eng_plate_temp"),
    "hot_plate_temp": ("textured_plate_temp", "eng_plate_temp"),
    "eng_plate_temp": ("hot_plate_temp", "textured_plate_temp"),
}
MATERIAL_BED = {"PLA": 60, "PETG": 70, "TPU": 45, "ABS": 100, "ASA": 100, "PC": 110, "PA": 100, "PVA": 60}


def fill_plate_temps(fil: dict) -> list[str]:
    """Give PEI/engineering plates a temperature when the preset leaves it at 0,
    taken from a similar plate or the material's usual bed temperature.
    Edits ``fil`` in place; returns the keys filled in."""
    filled = []
    kind = str(_first(fil.get("filament_type", "")) or "").upper()
    for key, sources in PLATE_FALLBACK.items():
        for suffix in ("", "_initial_layer"):
            k = key + suffix
            if _temp(fil, k) > 0:
                continue
            value = next((_temp(fil, s + suffix) for s in sources if _temp(fil, s + suffix) > 0), 0)
            if not value:
                value = next((v for m, v in MATERIAL_BED.items() if kind.startswith(m)), 0)
            if value:
                fil[k] = [str(value)]
                filled.append(k)
    return filled


def _float(v, default: float = 0.0) -> float:
    try:
        return float(_first(v))
    except (TypeError, ValueError):
        return default


def printer_options(printer: Printer) -> dict:
    """Everything the dialog needs for one printer (cached per preset load)."""
    lib = PRESETS.get()
    cached = PRESETS.options_cache.get(printer.id)
    if cached:
        return cached
    machines = lib.machines_for(printer.model, printer.vendor)
    machines.sort(key=lambda m: (m.source != "user", m.name != printer.default_machine, m.name))
    out = {"machines": [], "processes": {}, "filaments": {}}
    for m in machines:
        out["machines"].append({"name": m.name, "user": m.source == "user"})
        procs = lib.compatible("process", m.name, printer.vendor)
        procs.sort(key=lambda p: (p.source != "user", p.name))
        out["processes"][m.name] = {
            "names": [p.name for p in procs],
            "user": [p.name for p in procs if p.source == "user"],
            "default": next((p.name for p in procs if p.source == "user"), "") or P.PresetLibrary.pick_process(procs),
        }
        fils = []
        for f in lib.compatible("filament", m.name, printer.vendor):
            try:
                flat = lib.flatten("filament", f.name, printer.vendor)
            except P.PresetError:
                continue
            fill_plate_temps(flat)
            fils.append({
                "name": f.name,
                "type": str(_first(flat.get("filament_type", "")) or ""),
                "flow": _float(flat.get("filament_flow_ratio"), 1.0),
                "user": f.source == "user",
                "beds": {b: _temp(flat, k) for b, k, _ in BED_TYPES},
                "beds_first": {b: _temp(flat, k + "_initial_layer") or _temp(flat, k) for b, k, _ in BED_TYPES},
                "nozzle": _temp(flat, "nozzle_temperature"),
                "nozzle_first": _temp(flat, "nozzle_temperature_initial_layer") or _temp(flat, "nozzle_temperature"),
            })
        fils.sort(key=lambda f: (not f["user"], f["name"].lower()))
        out["filaments"][m.name] = fils
    PRESETS.options_cache[printer.id] = out
    return out


def default_filament(lib: P.PresetLibrary, printer: Printer, machine: str, wanted_type: str, wanted_name: str = "") -> str:
    choices = lib.compatible("filament", machine, printer.vendor)
    names = {c.name for c in choices}
    if wanted_name in names:
        return wanted_name
    return lib.pick_filament(wanted_type, choices, printer.vendor)


def default_bed(machine_flat: dict, filaments: list[dict]) -> str:
    """The machine's default plate, unless the filament has no temperature for it."""
    order = [b[0] for b in BED_TYPES]
    preferred = str(machine_flat.get("default_bed_type") or "Textured PEI Plate")
    if preferred in order:
        order.remove(preferred)
        order.insert(0, preferred)
    for bed in order:
        if all(_temp(f, BED_KEYS[bed]) > 0 for f in filaments):
            return bed
    return preferred


def options(printer_id: str, relpath: str) -> dict:
    printer = PRINTERS.get(printer_id)
    if not printer:
        raise BadRequest(f"Unknown printer {printer_id!r}")
    lib = PRESETS.get()
    opts = printer_options(printer)
    src = library_path(relpath) if relpath else None
    info = project.inspect(src) if src else project.ProjectInfo(kind="stl")
    matches = bool(info.kind == "3mf" and info.printer_model and info.printer_model.lower() == printer.model.lower())
    names = [m["name"] for m in opts["machines"]]
    machine = info.printer_preset if (matches and info.printer_preset in names) else (names[0] if names else "")
    fil_defaults = []
    flats = []
    wanted = info.filaments or [{"type": "PLA", "colour": "", "preset": ""}]
    for f in wanted:
        name = default_filament(lib, printer, machine, f.get("type", ""), f.get("preset", "") if matches else "")
        fil_defaults.append(name)
        try:
            flats.append(lib.flatten("filament", name, printer.vendor))
            fill_plate_temps(flats[-1])
        except P.PresetError:
            pass
    try:
        machine_flat = lib.flatten("machine", machine, printer.vendor) if machine else {}
    except P.PresetError:
        machine_flat = {}
    proc = opts["processes"].get(machine, {})
    process_default = proc.get("default", "")
    if matches and info.process_preset in proc.get("names", []):
        process_default = info.process_preset
    return {
        "printer": {"id": printer.id, "name": printer.name, "max_filaments": printer.max_filaments,
                    "output": printer.output},
        "project": info.to_json(),
        "project_matches": matches,
        "bed_types": [{"name": b, "label": label} for b, _, label in BED_TYPES],
        # bed size and toolhead clearance, for the dialog's copies layout and Max
        "bed": bed_info(machine_flat),
        **opts,
        "defaults": {
            "mode": "project" if matches else "presets",
            "machine": machine,
            "process": process_default,
            "filaments": fil_defaults,
            "bed_type": (info.bed_type if matches and info.bed_type in BED_KEYS else default_bed(machine_flat, flats)),
            "plate": 0,
        },
        "problems": lib.problems,
    }


def bed_info(machine: dict) -> dict:
    x0, y0, x1, y1 = L.bed_of(machine)
    return {"size": [round(x1 - x0, 1), round(y1 - y0, 1)], "clearance": L.clearance(machine)}


# ---------------------------------------------------------------- paths

class BadRequest(Exception):
    pass


def library_path(relpath: str, exts: tuple = (".3mf", ".stl")) -> Path:
    rel = Path(relpath)
    if rel.is_absolute() or ".." in rel.parts:
        raise BadRequest("Bad path")
    path = (LIBRARY / rel).resolve()
    if LIBRARY.resolve() not in path.parents:
        raise BadRequest("Bad path")
    if not path.is_file():
        raise BadRequest(f"{relpath} not found")
    if not path.name.lower().endswith(exts):
        raise BadRequest("Only project 3MF and STL files can be sliced")
    if path.name.lower().endswith(".gcode.3mf"):
        try:
            with zipfile.ZipFile(path) as package:
                if "3D/3dmodel.model" not in package.namelist() or project.SETTINGS not in package.namelist():
                    raise BadRequest("No editable model in this print file. Slice the original STL or project instead.")
        except zipfile.BadZipFile as exc:
            raise BadRequest("Invalid print file") from exc
    return path


def output_dir(src: Path) -> Path:
    parent = src.parent
    if parent.name.lower() in TYPE_DIRS and parent != LIBRARY:
        parent = parent.parent
    return parent / OUT_DIR


PRINTER_TAG = re.compile(r"([ _.\-]+(p1s|u1|snapmaker[ _]?u1|bambu[ _]?p1s))+$", re.I)


def scale_tag(scale) -> str:
    """" 150%" (uniform) or " 150x100x80%" for a scaled slice's file name."""
    if O.is_unscaled(scale):
        return ""
    pct = ["%g" % round(v * 100, 1) for v in scale]
    return f" {pct[0]}%" if len(set(pct)) == 1 else f" {'x'.join(pct)}%"


def output_name(src: Path, printer: Printer, plate: int | None, copies: int = 1, scale=None, skin_id: str = "") -> str:
    stem = src.name[: -len(".3mf")] if src.name.lower().endswith(".3mf") else src.stem
    stem = PRINTER_TAG.sub("", stem) or stem
    stem += scale_tag(scale)
    if copies > 1:
        stem += f" x{copies}"
    if skin_id:
        stem += f" Custom Skin {skin_id}"
    if printer.output == "gcode.3mf":
        return f"{stem}_{printer.tag}.gcode.3mf"
    if plate:
        return f"{stem}_{printer.tag}_plate_{plate}.gcode"
    return f"{stem}_{printer.tag}.gcode"


# ---------------------------------------------------------------- jobs

@dataclass
class Job:
    id: str
    path: str
    printer: str
    mode: str  # "project" (use the 3MF's own settings) or "presets"
    machine: str = ""
    process: str = ""
    filaments: list[str] = field(default_factory=list)
    bed_type: str = ""
    plate: int = 0
    flow_ratios: dict = field(default_factory=dict)  # filament preset -> calibrated filament_flow_ratio
    extra_paths: list[str] = field(default_factory=list)  # more STLs sliced together with path
    assign: dict = field(default_factory=dict)  # item key (objects.py) -> filament slot, 1-based
    colours: list[str] = field(default_factory=list)  # per filament slot, e.g. the toolhead's loaded colour
    keep_positions: bool = True  # STLs together: as parts of one object (colours of one model)
    copies: int = 1  # the whole plate this many times, laid out by the slicer (--arrange)
    overrides: dict = field(default_factory=dict)  # process setting -> value, over the preset / project
    object_settings: dict = field(default_factory=dict)  # file relpath -> its own print settings
    orient: dict = field(default_factory=dict)  # STL relpath -> saved rotation (9 numbers, see orient.py)
    auto_orient: bool = False  # turn STLs without a saved rotation to the least overhang
    scale: tuple | None = None  # (x, y, z) factors on the bed's axes, after orienting; None = as is
    temps: list = field(default_factory=list)  # per filament slot: {nozzle, nozzle_first, bed, bed_first} (°C)
    pause_layers: list = field(default_factory=list)  # pause before these layers (1-based, see pauses.py)
    pauses: list = field(default_factory=list)  # pauses added: [{layer, z}]
    custom_skin: S.Skin | None = field(default=None, repr=False)
    skin_id: str = ""
    preview_only: bool = False
    save_copy: bool = False
    replace_path: str = ""  # the old print file this one takes the place of
    calib: dict = field(default_factory=dict)  # set for calibration prints (kind, test, toolhead, base, blocks)
    render: dict = field(default_factory=dict)  # set for parametric renders (see render.py)
    state: str = "queued"  # queued | running | done | failed
    message: str = "Waiting for the slicer"
    outputs: list[str] = field(default_factory=list)
    usage: list[float] = field(default_factory=list)  # grams per filament slot, from the G-code
    warnings: list[str] = field(default_factory=list)
    log: str = ""
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None

    @property
    def by_object(self) -> bool:
        """Print each object whole, one after the other (OrcaSlicer's "by object")."""
        return self.overrides.get("print_sequence") == "by object"

    def to_json(self) -> dict:
        d = dict(self.__dict__)
        d.pop("custom_skin", None)
        d["log"] = self.log[-4000:]
        return d


JOBS: dict[str, Job] = {}
QUEUE: "queue.Queue[str]" = queue.Queue()
JOBS_LOCK = threading.Lock()


MAX_COPIES = 200
# Settings that run programs, name files or hold G-code are never taken from a
# request (the app only sends the ones its settings panel shows).
NO_OVERRIDE = re.compile(r"(post_process|filename_format|_gcode|gcode_|^notes$|^inherits$|^name$|^from$|"
                         r"compatible_|^print_settings_id$|^nozzle_diameter$|^curr_bed_type$)")


def clean_overrides(value) -> dict:
    if not value:
        return {}
    if not isinstance(value, dict) or len(value) > 500:
        raise BadRequest("overrides must map process settings to values")
    out = {}
    for key, v in value.items():
        key = str(key)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", key) or NO_OVERRIDE.search(key):
            raise BadRequest(f"{key!r} can't be changed here")
        items = v if isinstance(v, list) else [v]
        if not items or len(items) > 16 or not all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in items):
            raise BadRequest(f"Bad value for {key}")
        items = [str(x) for x in items]
        if any(len(x) > 200 or "\n" in x or "\r" in x for x in items):
            raise BadRequest(f"Bad value for {key}")
        out[key] = items if isinstance(v, list) else items[0]
    return out


def clean_object_settings(value) -> dict:
    """{file relpath: {"object": {setting: value}, "part": {..}}} from a request:
    settings only that file's pieces get, over the process preset."""
    if not value:
        return {}
    if not isinstance(value, dict) or len(value) > 32:
        raise BadRequest("object_settings must map files to settings")
    out = {}
    for rel, s in value.items():
        library_path(str(rel))
        if not isinstance(s, dict) or set(s) - {"object", "part"}:
            raise BadRequest("object_settings must hold object and part settings")
        out[str(rel)] = {k: {a: b[0] if isinstance(b, list) else b for a, b in clean_overrides(v).items()}
                         for k, v in s.items()}
    return out


def ready_3mf(body: dict) -> bytes:
    """An STL (turned to its saved print orientation, otherwise as the file
    lies) or a 3MF, as a 3MF that carries its print settings."""
    rel = str(body.get("path", ""))
    src = library_path(rel)
    settings = clean_object_settings({rel: body.get("settings") or {}})[rel]
    WORK.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="ready-", dir=WORK))
    try:
        dst = work / "ready.3mf"
        if src.suffix.lower() == ".stl":
            O.ready_3mf(oriented([src], clean_orient(body.get("orient")), False)[0], dst, src.stem, settings)
        else:
            O.settings_3mf(src, dst, settings)
        return dst.read_bytes()
    except (O.ObjectsError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise BadRequest(str(exc)) from exc
    finally:
        shutil.rmtree(work, ignore_errors=True)


# The Slice dialog's Temperatures: field -> (filament key, lowest, highest).
# The bed keys are the picked plate's (see BED_KEYS), "_initial_layer" for first.
TEMP_FIELDS = {"nozzle": ("nozzle_temperature", 150, 350),
               "nozzle_first": ("nozzle_temperature_initial_layer", 150, 350),
               "bed": ("", 0, 130), "bed_first": ("_initial_layer", 0, 130)}


def clean_temps(value) -> list[dict]:
    """[{field: °C}] per filament slot from a request, checked."""
    if not value:
        return []
    if not isinstance(value, list) or len(value) > 16:
        raise BadRequest("temps must be a list per filament")
    out = []
    for i, t in enumerate(value):
        t = t or {}
        if not isinstance(t, dict):
            raise BadRequest("temps must be a list per filament")
        row = {}
        for k, v in t.items():
            if k not in TEMP_FIELDS:
                raise BadRequest(f"Unknown temperature {k!r}")
            if v in (None, ""):
                continue
            try:
                n = int(round(float(v)))
            except (TypeError, ValueError):
                raise BadRequest(f"Bad temperature for filament {i + 1}") from None
            _, lo, hi = TEMP_FIELDS[k]
            if not lo <= n <= hi:
                what = "nozzle" if k.startswith("nozzle") else "bed"
                raise BadRequest(f"Filament {i + 1}: {what} temperature must be {lo} to {hi} °C")
            row[k] = n
        out.append(row)
    return out


def temp_keys(bed_type: str) -> dict:
    """Temperatures field -> filament setting, for this plate."""
    bed = BED_KEYS.get(bed_type, "")
    return {"nozzle": "nozzle_temperature", "nozzle_first": "nozzle_temperature_initial_layer",
            **({"bed": bed, "bed_first": bed + "_initial_layer"} if bed else {})}


def apply_temps(fil: dict, temps: dict, bed_type: str) -> list[str]:
    """Put one filament's chosen temperatures into its flat preset. Returns "key=value" changed."""
    changed = []
    for k, key in temp_keys(bed_type).items():
        if k in (temps or {}):
            fil[key] = [str(temps[k])]
            changed.append(f"{key}={temps[k]}")
    return changed


def clean_orient(value) -> dict:
    """{STL relpath: rotation} from a request, checked."""
    if not value:
        return {}
    if not isinstance(value, dict) or len(value) > 32:
        raise BadRequest("orient must map STLs to rotations")
    out = {}
    for rel, m in value.items():
        library_path(str(rel), (".stl",))
        try:
            m = OR.clean_matrix(m)
        except OR.OrientError as exc:
            raise BadRequest(str(exc)) from exc
        # The identity stays: "as the file lies", so auto-orient leaves it alone.
        out[str(rel)] = list(m) if m else list(OR.IDENTITY3)
    return out


def oriented(paths: list[Path], orient: dict, auto: bool) -> list[Path]:
    """STLs turned to their saved rotation, or auto-oriented (orient.py)."""
    saved = {library_path(rel, (".stl",)): tuple(m) for rel, m in (orient or {}).items()}
    try:
        return OR.oriented_paths(paths, saved, auto, ORIENTED)
    except O.ObjectsError as exc:
        raise BadRequest(str(exc)) from exc


def submit(body: dict, *, preview_only: bool = False) -> Job:
    printer = PRINTERS.get(str(body.get("printer", "")))
    if not printer:
        raise BadRequest("Unknown printer")
    path = str(body.get("path", ""))
    src = library_path(path)
    mode = body.get("mode") or "presets"
    if mode not in ("project", "presets"):
        raise BadRequest("mode must be project or presets")
    if src.suffix.lower() == ".stl":
        mode = "presets"
    filaments = [str(f) for f in body.get("filaments") or []]
    if mode == "presets":
        if not body.get("machine") or not body.get("process"):
            raise BadRequest("Pick a printer preset and a process preset")
        if not filaments:
            raise BadRequest("Pick at least one filament")
        if len(filaments) > printer.max_filaments:
            raise BadRequest(f"{printer.name} takes at most {printer.max_filaments} filaments; this needs {len(filaments)}")
    plate = int(body.get("plate") or 0)
    # The same STL more than once (also the main one) = that many pieces on the plate.
    extra = [str(x) for x in body.get("extra_paths") or []]
    for x in extra:  # STLs added to the plate (to an STL or a project 3MF)
        library_path(x, (".stl",))
    assign = body.get("assign") or {}
    if not isinstance(assign, dict):
        raise BadRequest("assign must map objects to filaments")
    # filament slot per piece, 1-based; 0 = leave it off the plate
    assign = {str(k): int(v) for k, v in assign.items() if str(v).isdigit()}
    used = [v for v in assign.values() if v >= 1]
    slots = len(filaments) if mode == "presets" else printer.max_filaments
    if used and max(used) > max(slots, 1):
        raise BadRequest(f"An object is set to filament {max(used)}, but only {slots} are picked")
    # Whether anything is left on the plate is checked when the plate is built:
    # pieces missing from assign keep printing.
    try:
        copies = int(body.get("copies", 1))
    except (TypeError, ValueError):
        raise BadRequest("copies must be a number") from None
    if not 1 <= copies <= MAX_COPIES:
        raise BadRequest(f"copies must be 1 to {MAX_COPIES}")
    if mode == "project" and src.suffix.lower() == ".3mf" and (extra or 0 in assign.values() or copies > 1):
        raise BadRequest("To add, copy or leave out pieces, pick presets instead of the project's own settings")
    colours = [c if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(c or "")) else "" for c in body.get("colours") or []]
    try:
        scale = O.clean_scale(body.get("scale"))
    except O.ScaleError as exc:
        raise BadRequest(str(exc)) from None
    try:
        pause_layers = PZ.clean_layers(body.get("pause_layers"))
    except PZ.PauseError as exc:
        raise BadRequest(str(exc)) from None
    try:
        skin = S.parse(body.get("custom_skin"))
    except S.SkinError as exc:
        raise BadRequest(f"Custom Skin: {exc}") from None
    skin_id = ""
    if skin is not None:
        if src.suffix.lower() != ".stl" or extra:
            raise BadRequest("Custom Skin requires a single STL file")
        descriptor = f"{skin.width}x{skin.height}:{skin.depth:.6f}:".encode("ascii")
        skin_id = hashlib.blake2s(descriptor + skin.pixels, digest_size=4).hexdigest()
    replace_path = str(body.get("replace_path") or "")
    if replace_path:
        library_path(replace_path, (".gcode", ".gcode.3mf"))
    job = Job(
        id=uuid.uuid4().hex[:12], path=path, printer=printer.id, mode=mode,
        machine=str(body.get("machine", "")), process=str(body.get("process", "")),
        filaments=filaments, bed_type=str(body.get("bed_type", "")), plate=max(0, plate),
        flow_ratios=flow_ratios(body.get("flow_ratios")),
        extra_paths=extra, assign=assign, colours=[str(c).upper() for c in colours],
        keep_positions=bool(body.get("keep_positions", True)), copies=copies,
        overrides=clean_overrides(body.get("overrides")),
        object_settings=clean_object_settings(body.get("object_settings")),
        orient=clean_orient(body.get("orient")), auto_orient=bool(body.get("auto_orient")),
        temps=clean_temps(body.get("temps")), scale=scale,
        pause_layers=pause_layers,
        custom_skin=skin, skin_id=skin_id, preview_only=preview_only,
        save_copy=bool(body.get("save_copy")) or src.name.lower().endswith(".gcode.3mf"),
        replace_path=replace_path,
    )
    if job.by_object:
        job.keep_positions = False  # each STL its own object, printed whole one after another
    return queue_job(job)


def process_values(printer_id: str, name: str, relpath: str = "", mode: str = "presets") -> dict:
    """The settings a slice starts from: the flattened process preset, or the
    project 3MF's own settings (mode "project")."""
    printer = PRINTERS.get(printer_id)
    if not printer:
        raise BadRequest(f"Unknown printer {printer_id!r}")
    if mode == "project":
        src = library_path(relpath, (".3mf",))
        values = project.read_settings(src)
        source = "project"
    else:
        if not name:
            raise BadRequest("Pick a process preset")
        values = PRESETS.get().flatten("process", name, printer.vendor)
        source = name
    return {"source": source, "values": {k: v for k, v in values.items()
                                         if isinstance(v, (str, list)) and not NO_OVERRIDE.search(k)}}


def object_paths(body: dict) -> list[Path]:
    paths = [str(p) for p in body.get("paths") or [] if p]
    if not paths:
        raise BadRequest("No file")
    if len(paths) > 16:
        raise BadRequest("Too many files")
    return [library_path(p) for p in dict.fromkeys(paths)]


def body_paths(body: dict, paths: list[Path] | None = None) -> list[Path]:
    """object_paths, with STLs turned the way they'll be sliced."""
    return oriented(paths or object_paths(body), clean_orient(body.get("orient")), bool(body.get("auto_orient")))


def list_objects(body: dict) -> dict:
    original = object_paths(body)
    paths = body_paths(body, original)
    try:
        items = O.items_for(paths)
    except (O.ObjectsError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise BadRequest(str(exc)) from exc
    # The dialog asks for the preview next: get it ready meanwhile.
    threading.Thread(target=O.mesh_blob, args=(items,), daemon=True).start()
    # Whether STLs fit together is judged as they were made (turned one by
    # one, separate pieces could end up overlapping).
    stls = [p for p in original if p.suffix.lower() == ".stl"]
    return {"items": [i.to_json() for i in items],
            "overlapping": O.overlapping(stls) if len(stls) > 1 else False}


def flow_ratios(value) -> dict:
    """{preset name: ratio} from the app, keeping only sane numbers."""
    out = {}
    for name, ratio in (value or {}).items() if isinstance(value, dict) else ():
        r = _float(ratio)
        if 0.5 <= r <= 1.5:
            out[str(name)] = round(r, 4)
    return out


def submit_flow(body: dict) -> Job:
    """Queue a flow ratio test print for one filament on one toolhead."""
    printer = PRINTERS.get(str(body.get("printer", "")))
    if not printer:
        raise BadRequest("Unknown printer")
    test = (C.FLOW_TESTS | PATTERNS).get(str(body.get("test") or "yolo"))
    if not test:
        raise BadRequest("Unknown flow test")
    try:
        toolhead = int(body.get("toolhead") or 1)
    except (TypeError, ValueError):
        raise BadRequest("Bad toolhead") from None
    if not 1 <= toolhead <= printer.max_filaments:
        raise BadRequest(f"{printer.name} has no toolhead T{toolhead}")
    filament = str(body.get("filament") or "")
    if not body.get("machine") or not body.get("process") or not filament:
        raise BadRequest("Pick a printer preset, a process preset and a filament")
    base = body.get("flow_ratio")
    if base is not None:
        base = _float(base)
        if not 0.5 <= base <= 1.5:
            raise BadRequest("The starting flow ratio must be between 0.5 and 1.5")
    if test.id in PATTERNS and printer.id != "p1s":
        raise BadRequest("Temperature and pressure tests currently support the P1S")
    if test.id not in PATTERNS and not flow_test_file(test).is_file():
        raise BadRequest(f"The slicer has no {test.file} test model")
    bed_temp = body.get("bed_temp")
    temps = []
    label = test.label
    if bed_temp is not None:
        if type(bed_temp) is not int or not 1 <= bed_temp <= 100:
            raise BadRequest("Test bed temperature must be 1 to 100 °C")
        temps = clean_temps([{"bed": bed_temp, "bed_first": bed_temp}] * printer.max_filaments)
        label += f" · Bed {bed_temp} °C"
    job = Job(
        id=uuid.uuid4().hex[:12], path=f"calibration/flow/{test.id}", printer=printer.id, mode="presets",
        machine=str(body["machine"]), process=str(body["process"]), filaments=[filament],
        bed_type=str(body.get("bed_type", "")),
        temps=temps,
        calib={"kind": "flow", "test": test.id, "label": label, "linear": test.linear, "toolhead": toolhead,
               "filament": filament, "type": "", "base": base, "blocks": [],
               "temp_start": body.get("temp_start"), "nozzle_temp": body.get("nozzle_temp"),
               "pressure_k": body.get("pressure_k")},
    )
    return queue_job(job)


def submit_render(body: dict) -> Job:
    """Queue an OpenSCAD / FreeCAD render; the app has checked the values."""
    path = str(body.get("path", ""))
    src = library_path(path, (".scad", ".fcstd"))
    kind = str(body.get("kind", ""))
    if kind not in ("scad", "fcstd") or src.suffix.lower() != "." + kind:
        raise BadRequest("Only .scad and .FCStd files can be rendered")
    values = body.get("values") or {}
    if not isinstance(values, dict):
        raise BadRequest("values must be an object")
    render = {"kind": kind, "variant": str(body.get("variant") or "custom"), "values": values,
              "parts": [str(p) for p in body.get("parts") or []], "labels": body.get("labels") or {},
              "cells": body.get("cells") or {}, "combine": [str(p) for p in body.get("combine") or []],
              "replace": bool(body.get("replace", True))}
    if kind == "fcstd" and not (render["parts"] or render["combine"]):
        raise BadRequest("Pick at least one part")
    job = Job(id=uuid.uuid4().hex[:12], path=path, printer="", mode="render", render=render,
              message="Waiting for the renderer")
    return queue_job(job)


def queue_job(job: Job) -> Job:
    with JOBS_LOCK:
        JOBS[job.id] = job
        # Keep the last 50 jobs.
        for old in sorted(JOBS.values(), key=lambda j: j.created)[:-50]:
            if old.state in ("done", "failed"):
                JOBS.pop(old.id, None)
    QUEUE.put(job.id)
    return job


def worker():
    while True:
        job = JOBS.get(QUEUE.get())
        if not job:
            continue
        job.state, job.started = "running", time.time()
        job.message = "Rendering..." if job.render else "Slicing..."
        try:
            run_job(job)
            job.state = "done"
        except Exception as exc:  # noqa: BLE001 - report every failure to the user
            log.exception("job %s failed", job.id)
            job.state = "failed"
            job.message = str(exc) or exc.__class__.__name__
        job.custom_skin = None
        job.finished = time.time()


def gcode_usage(path: Path) -> list[float]:
    """Grams per filament from OrcaSlicer's G-code footer (empty for .gcode.3mf)."""
    if path.suffix.lower() != ".gcode":
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, path.stat().st_size - 1_000_000))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    m = re.search(r"^; filament used \[g\] = (.+)$", tail, re.M)
    if not m:
        return []
    try:
        return [round(float(v), 2) for v in m.group(1).split(",")]
    except ValueError:
        return []


def distinct_colours(fils: list[dict]) -> None:
    """Give every filament its own colour (see project.distinct_hex)."""
    cols = project.distinct_hex([str(_first(f.get("filament_colour")) or "") for f in fils])
    for f, c in zip(fils, cols):
        if str(_first(f.get("filament_colour")) or "").upper() != c:
            f["filament_colour"] = [c]


def write_json(path: Path, data: dict) -> str:
    path.write_text(json.dumps(data, indent=1))
    return path.name


def common_filament_keys(fils: list[dict]) -> list[str]:
    """Drop settings that only some of the loaded filaments have.

    OrcaSlicer joins the filaments' lists into one per setting and aborts with
    "set_with_restore_2(): invalid size found" when a setting is missing from
    some (e.g. a Bambu Studio export with filament_cooling_before_tower next
    to a built-in Generic PETG). Without it, OrcaSlicer's default applies."""
    if len(fils) < 2:
        return []
    keep = set.intersection(*(set(f) for f in fils))
    dropped = sorted(set().union(*(set(f) for f in fils)) - keep)
    for f in fils:
        for key in dropped:
            f.pop(key, None)
    return dropped


def _on(value) -> bool:
    v = value[0] if isinstance(value, list) and value else value
    return str(v).strip().lower() in ("1", "true")


def drop_toolchanger_only(job: Job, machine: dict, process: dict) -> None:
    """Settings that only work on a toolchanger (U1), carried over from a
    project made for one, make a single-nozzle AMS printer (P1S) refuse to
    slice (-51). Turn them off there."""
    if _on(machine.get("single_extruder_multi_material")) and _on(process.get("ooze_prevention")):
        process["ooze_prevention"] = "0"
        job.warnings.append("Turned off ooze prevention: it only works on printers with a nozzle per filament")


def build_settings(job: Job, printer: Printer, work: Path, info: project.ProjectInfo) -> list[str]:
    """Flat preset files for the CLI; returns the extra arguments."""
    lib = PRESETS.get()
    try:
        machine = lib.flatten("machine", job.machine, printer.vendor)
        process = lib.flatten("process", job.process, printer.vendor)
        fils = [lib.flatten("filament", n, printer.vendor) for n in job.filaments]
    except P.PresetError as exc:
        raise RuntimeError(str(exc)) from exc
    if job.overrides:
        project.apply_overrides(process, job.overrides)
    drop_toolchanger_only(job, machine, process)
    for f in fils:
        fill_plate_temps(f)
    common_filament_keys(fils)
    calibrated = []
    for f in fils:
        ratio = job.flow_ratios.get(f["name"])
        if ratio:
            f["filament_flow_ratio"] = [f"{ratio:g}"]
            calibrated.append(f'{f["name"]} flow ratio {ratio:g} (calibrated)')
    if str(machine.get("printer_model", "")).lower() != printer.model.lower():
        raise RuntimeError(f'"{job.machine}" is not a {printer.name} preset')
    # The process file must carry the nozzle sizes, or the slicer crashes while
    # normalising it, and the plate type (a project setting, not a preset one).
    project.pad_per_extruder(machine)
    process["nozzle_diameter"] = machine.get("nozzle_diameter", ["0.4"])
    # When the project was made for another printer, the CLI only switches if
    # the process lists the new printer's built-in name as compatible.
    machine_system = machine["name"] if machine.get("from") == "system" else machine.get("inherits", "")
    compat = process.get("compatible_printers")
    compat = [c for c in compat.split(";") if c] if isinstance(compat, str) else list(compat or [])
    for name in (machine_system, machine["name"]):
        if name and name not in compat:
            compat.append(name)
    process["compatible_printers"] = compat
    # Shown in the job log, since the CLI says little when it rejects presets.
    job.log = (f'machine "{machine["name"]}" ({machine.get("from")}, built-in "{machine_system}"); '
               f'process "{process["name"]}" ({process.get("from")}, built-in "{process.get("inherits", "")}", '
               f'compatible {compat})\n')
    if calibrated:
        job.log += "; ".join(dict.fromkeys(calibrated)) + "\n"
    if job.overrides:
        job.log += "process settings changed: " + ", ".join(f"{k}={v}" for k, v in job.overrides.items()) + "\n"
    bed = job.bed_type if job.bed_type in BED_KEYS else default_bed(machine, fils)
    process["curr_bed_type"] = bed
    job.bed_type = bed
    temps = []
    for i, f in enumerate(fils):
        changed = apply_temps(f, job.temps[i] if i < len(job.temps) else {}, bed)
        if changed:
            temps.append(f"{i + 1}: " + ", ".join(changed))
    if temps:
        job.log += "temperatures changed: " + "; ".join(temps) + "\n"
    for i, f in enumerate(fils):
        if i < len(job.colours) and job.colours[i]:
            f["filament_colour"] = [job.colours[i]]
        elif i < len(info.filaments) and info.filaments[i].get("colour"):
            f["filament_colour"] = [info.filaments[i]["colour"]]
    if len(fils) > 1:
        # Also without per-object choices: a 2-colour 3MF whose filaments both
        # got the same preset would otherwise print in one colour.
        distinct_colours(fils)
        job.colours = [str(_first(f.get("filament_colour")) or "") for f in fils]
    for f in fils:
        if _temp(f, BED_KEYS[bed]) <= 0:
            job.warnings.append(f'{f["name"]} has no bed temperature for {bed}; the bed will not heat')
    names = [write_json(work / "machine.json", machine), write_json(work / "process.json", process)]
    fil_names = [write_json(work / f"filament_{i + 1}.json", f) for i, f in enumerate(fils)]
    return ["--load-settings", ";".join(names), "--load-filaments", ";".join(fil_names)]


def copies_bed(job: Job, work: Path) -> dict | None:
    """Where copies go (see objects.plate_3mf): the machine preset's bed, the
    brim around each copy and, by object, the toolhead's clearance radius as
    the gap between them."""
    machine_file = work / "machine.json"
    if not machine_file.exists():
        return None
    machine = json.loads(machine_file.read_text())
    proc_file = work / "process.json"
    process = json.loads(proc_file.read_text()) if proc_file.exists() else {}
    gap = L.GAP
    if job.by_object:
        gap = max(gap, L.clearance(machine, process)["radius"] + 1)
    # A part's own brim can be wider than the plate's.
    brims = [L.brim({**process, **s.get("object", {})}) for s in job.object_settings.values()]
    return {"area": L.bed_of(machine), "gap": gap, "margin": max([L.brim(process), *brims])}


def run_job(job: Job) -> None:
    if job.render:
        return R.run(job, LIBRARY, WORK)
    if job.calib.get("kind") == "flow":
        return run_flow_job(job)
    printer = PRINTERS[job.printer]
    src = library_path(job.path)
    info = project.inspect(src)
    if info.kind == "3mf" and job.mode == "presets" and info.filaments and len(job.filaments) != len(info.filaments) \
            and not (job.assign and len(job.filaments) >= max(job.assign.values())):
        raise RuntimeError(f"This project uses {len(info.filaments)} filaments; pick one for each")
    # A project 3MF is rebuilt as a plain 3MF (see objects.plate_3mf) when
    # what's on the plate changes: STLs added, pieces left off, copies, objects
    # moved to more toolheads than it has filaments, or fewer filaments than
    # it lists (a Bambu project often lists every AMS slot but uses one).
    rebuild = info.kind == "3mf" and job.mode == "presets" and (
        bool(job.extra_paths) or 0 in job.assign.values() or job.copies > 1
        or (bool(job.assign) and len(job.filaments) != max(1, len(info.filaments))))
    if len(info.filaments) > printer.max_filaments and not rebuild:
        raise RuntimeError(f"This project uses {len(info.filaments)} filaments; {printer.name} has {printer.max_filaments}")
    if job.mode == "project" and info.printer_model.lower() != printer.model.lower():
        raise RuntimeError(f"This project is set up for {info.printer_model or 'another printer'}; pick presets instead")

    WORK.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{job.id}-", dir=WORK))
    try:
        out = work / "out"
        out.mkdir()
        args = [BIN, "--allow-newer-file", "--debug", "2", "--slice", str(job.plate or 0), "--outputdir", str(out)]
        if job.mode == "presets":
            args += build_settings(job, printer, work, info)
        # Several STLs, or one with several bodies, become a 3MF with a filament per piece.
        combine = info.kind == "stl" and (
            bool(job.extra_paths or job.assign or job.custom_skin or job.object_settings) or job.copies > 1)
        if rebuild:
            args[args.index("--slice") + 1] = "0"  # only the chosen plate is in the rebuilt file
        if printer.output == "gcode.3mf":
            args += ["--export-3mf", "result.gcode.3mf"]  # relative to --outputdir
        # Presets passed on the command line override the project's own
        # settings. (Removing the project settings from the 3MF instead makes
        # the slicer crash.)
        inp = work / ("input" + src.suffix.lower())
        own = [job.object_settings.get(p, {}) for p in [job.path, *job.extra_paths]]
        for rel, s in job.object_settings.items():
            job.log += f"print settings of {Path(rel).name}: " + ", ".join(
                f"{k}={v}" for g in s.values() for k, v in g.items()) + "\n"
        # STLs turned to their saved print orientation, or auto-oriented
        # (the same rotated copies the slice dialog's preview showed).
        stl_paths = [src] + [library_path(x, (".stl",)) for x in job.extra_paths]
        if info.kind == "stl" or job.extra_paths:
            stl_paths = oriented(stl_paths, job.orient, job.auto_orient)
        # Copies are spread over the whole bed here (the slicer's arrange packs
        # them in the middle); by object, with the toolhead's clearance between.
        # Separate STLs (not kept where they were saved) are spread the same
        # way, as the slice dialog's preview shows them, so none overlap.
        apart = bool(job.extra_paths) and not job.keep_positions
        bed = copies_bed(job, work) if job.copies > 1 or apart else None
        placed = False
        if rebuild:
            try:
                paths = stl_paths
                placed = O.plate_3mf(paths, job.assign, inp, job.keep_positions, job.plate, job.copies, bed, job.scale,
                                     settings=own)
            except O.ObjectsError as exc:
                raise RuntimeError(str(exc)) from exc
            if info.printer_model:
                job.warnings.append("Sliced with the chosen presets only (the project's own per-object "
                                    "settings and modifiers were left out to change what's on the plate)")
        elif info.kind == "3mf":
            # With presets, write the process into the project too: the CLI
            # keeps some project values over the loaded process, and a Bambu
            # Studio project can hold values OrcaSlicer rejects (e.g. -1).
            proc_file = work / "process.json"
            overrides = json.loads(proc_file.read_text()) if job.mode == "presets" and proc_file.exists() else None
            # Objects moved onto a toolhead the project didn't use need its
            # per-filament settings to cover the extra filaments.
            fil_keys: set = set()
            for f in work.glob("filament_*.json"):
                fil_keys |= set(json.loads(f.read_text()))
            count = len(job.filaments) if job.mode == "presets" else 0
            source = src
            if job.assign:
                source = work / "assigned.3mf"
                O.assign_3mf(src, source, job.assign)
            if own[0]:
                O.settings_3mf(source, work / "settings.3mf", own[0])
                source = work / "settings.3mf"
            machine_file = work / "machine.json"
            nozzles = len(json.loads(machine_file.read_text()).get("nozzle_diameter") or [1]) if machine_file.exists() else 1
            # Presets mode: process.json already has the changed settings.
            # The chosen temperatures go into the project's filament lists too
            # (with its own settings that is where they are read from).
            own_bed = job.bed_type if job.mode == "presets" else info.bed_type
            temps = [{temp_keys(own_bed)[k]: v for k, v in t.items() if k in temp_keys(own_bed)} for t in job.temps]
            project.copy_for_slicing(source, inp, overrides, count, fil_keys - project.META_KEYS, nozzles,
                                     job.colours or None,
                                     job.overrides if job.mode == "project" else None,
                                     temps if any(temps) else None)
            if other_bed(info, printer) and place_tower_for_bed(job, work, inp):
                placed = True
            if job.scale:
                # Each object scaled where it stands (settings, modifiers and
                # painted colours stay as the project has them).
                O.scale_3mf(inp, job.scale)
            if job.mode == "project" and any(temps):
                job.log += "temperatures changed: " + "; ".join(
                    f"{i + 1}: " + ", ".join(f"{k}={v}" for k, v in t.items()) for i, t in enumerate(temps) if t) + "\n"
        elif combine:
            inp = work / "input.3mf"
            skin = job.custom_skin

            def texture_mesh(mesh):
                return S.apply(mesh, skin, max_triangles=S.MAX_OUTPUT_TRIANGLES // job.copies)

            try:
                placed = O.plate_3mf(stl_paths, job.assign, inp, job.keep_positions, copies=job.copies, bed=bed,
                                     scale=job.scale, mesh_transform=texture_mesh if skin else None, settings=own)
            except O.ObjectsError as exc:
                raise RuntimeError(str(exc)) from exc
            except S.SkinError as exc:
                raise RuntimeError(f"Custom Skin: {exc}") from exc
            if skin:
                job.log += f"Custom Skin {job.skin_id}: {skin.width} × {skin.height} pixels, {skin.depth:g} mm relief\n"
        elif job.scale:
            OR.write_stl(O.scaled(O.read_stl(stl_paths[0]), job.scale), inp)
        else:
            shutil.copyfile(stl_paths[0], inp)
        if bed and not placed and job.copies > 1:
            if job.by_object:
                raise RuntimeError(f"{job.copies} copies don't fit on the bed one at a time: printing each copy whole "
                                   f"needs {bed['gap']:g} mm around it for the toolhead. Try fewer copies, or print by layer.")
            job.warnings.append("The copies didn't fit spread out, so the slicer packed them")
        # One object at a time needs room around each for the toolhead, so the
        # slicer lays the plate out again with that clearance.
        if placed:
            args += ["--arrange", "0", "--orient", "0"]
        elif info.kind == "stl" or rebuild or (info.kind == "3mf" and not info.printer_model) or job.by_object \
                or other_bed(info, printer):
            # plain meshes, or a project laid out on another printer's bed: place them on this bed
            args += ["--arrange", "1", "--orient", "0"]
        args.append(str(inp))
        log.info("job %s: %s", job.id, " ".join(args))
        for _ in range(INVALID_TRIES):
            proc, result, crashed = run_with_retries(job, args, work, out)
            bad = invalid_keys(proc.stderr or "") if result.get("return_code") == CLI_INVALID_VALUES else []
            # A Bambu Studio project can hold values OrcaSlicer rejects, such
            # as -1 for "auto". Drop them so OrcaSlicer's defaults apply.
            if not bad or inp.suffix != ".3mf" or not project.drop_keys(inp, bad):
                break
            job.warnings.append("Used OrcaSlicer defaults for " + ", ".join(bad))
            job.log = (job.log + (proc.stderr or ""))[-LOG_KEEP:]
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir()
        if result.get("return_code") == CLI_PLATE_EMPTY and "--arrange" not in args and inp.suffix == ".3mf":
            # The project's objects sit off this printer's bed (laid out for
            # another bed, or a plate in the wrong place): arrange them here.
            job.warnings.append("The project's objects weren't on this printer's bed, so the slicer placed them")
            job.log = (job.log + (proc.stdout or "") + (proc.stderr or ""))[-LOG_KEEP:]
            args[-1:-1] = ["--arrange", "1", "--orient", "0"]
            proc, result, crashed = run_with_retries(job, args, work, out)
        job.log += (proc.stdout or "") + (proc.stderr or "")
        job.log = job.log[-LOG_KEEP:]  # --debug 2 is chatty; jobs stay in memory
        code = result.get("return_code", proc.returncode)
        if code == CLI_PLATE_EMPTY:
            raise RuntimeError(f"It doesn't fit on the {printer.name} bed: nothing on the plate is fully inside it, "
                               "even after arranging. The model is probably bigger than the bed; pick a smaller "
                               "size or scale it down.")
        if ran_out_of_memory(proc):
            raise RuntimeError(OUT_OF_MEMORY)
        if code != 0 or proc.returncode != 0:
            msg = result.get("error_string") or ""
            if crashed:
                msg = "the slicer crashed"
            if job.by_object and re.search(r"too close|collid|too tall|arrange", msg + (proc.stderr or "")[-3000:], re.I):
                raise RuntimeError("These objects don't fit on the bed one at a time: printing each object whole "
                                   "needs room around it for the toolhead (and objects lower than the gantry). "
                                   "Try fewer copies or pieces, or print by layer. "
                                   f"(Slicer: {msg or code})")
            raise RuntimeError(f"Slicer failed ({code}): {msg or 'see log'}")
        for plate in result.get("sliced_plates", []) or []:
            if plate.get("warning_message"):
                job.warnings.append(f"Plate {plate.get('id')}: {plate['warning_message']}")
        if job.pause_layers:
            add_pauses(job, printer, out)
        if job.preview_only:
            build_preview(job, printer, out)
            return
        job.outputs = publish(job, printer, src, out)
        if not job.outputs:
            raise RuntimeError("The slicer finished but wrote no files")
        job.usage = gcode_usage(LIBRARY / job.outputs[0])
        job.message = "Sliced: " + ", ".join(Path(o).name for o in job.outputs)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- calibration

CALIB_DIR = ".calibration"  # in the library; the app's scanner skips dot folders
CALIB_KEEP = 12  # test prints kept per printer
ARRANGE = ["--arrange", "0", "--orient", "0"]  # keep OrcaSlicer's layout (centred by build_flow_project)


PATTERNS = {
    "temperature": C.FlowTest("temperature", "Temperature tower", "", False,
                              "Five sections, hottest at the bottom. Compare bridges and stringing."),
    "pressure": C.FlowTest("pressure", "Pressure advance", "", False,
                           "Eleven lines, front to back. Look for even width as speed changes."),
}


def flow_test_file(test: C.FlowTest) -> Path:
    return PROFILES.parent / "calib" / "filament_flow" / test.file


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def run_flow_job(job: Job) -> None:
    """Slice one of OrcaSlicer's flow test plates with the chosen presets.

    One block per flow ratio; see calibration.py. On the U1 the blocks are put
    on the chosen toolhead. That takes two runs of the slicer: one exports a
    project with the presets for every toolhead up to that one, the second
    slices it after the objects are moved to the toolhead.
    """
    printer = PRINTERS[job.printer]
    test = (C.FLOW_TESTS | PATTERNS)[job.calib["test"]]
    pattern = test.id in PATTERNS
    toolhead = int(job.calib.get("toolhead") or 1)
    slot = toolhead if printer.output == "gcode" else 1  # the P1S maps AMS slots when printing
    filament = job.filaments[0]
    WORK.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{job.id}-", dir=WORK))
    try:
        # The U1's machine preset has four of everything (flush volumes etc.);
        # give it four filaments, or the slicer rejects the project.
        job.filaments = [filament] * (printer.max_filaments if slot > 1 else 1)
        settings = build_settings(job, printer, work, project.ProjectInfo(kind="3mf"))
        machine = _load(work / "machine.json")
        process = _load(work / "process.json")
        fil = _load(work / "filament_1.json")
        if pattern:
            if _float(machine.get("nozzle_diameter")) != .4 or printer.id != "p1s":
                raise ValueError("Select a P1S 0.4 mm preset for this test")
            mesh = FT.model(test.id, work, R.OPENSCAD, R.tool_env())
            if not O.plate_3mf([mesh], {}, work / "input.3mf", bed={"area": (0, 0, 256, 256)}):
                raise ValueError("Unable to center test")
        else:
            blocks = C.build_flow_project(flow_test_file(test), work / "input.3mf", test, 1,
                                          center=C.bed_center(machine))
        nozzle = _float(machine.get("nozzle_diameter"), 0.4) or 0.4
        base = job.calib.get("base") or _float(fil.get("filament_flow_ratio"), 1.0) or 1.0
        job.calib["base"] = round(base, 4)
        job.calib["type"] = str(_first(fil.get("filament_type", "")) or "")
        temp = job.calib.get("nozzle_temp")
        if test.id == "temperature":
            temp = job.calib.get("temp_start") or (255 if job.calib["type"].upper() == "PETG" else 230)
        if temp is not None:
            low = max(190, _temp(fil, "nozzle_temperature_range_low"))
            high = min(260, _temp(fil, "nozzle_temperature_range_high") or 260)
            floor = low + (20 if test.id == "temperature" else 0)
            if type(temp) is not int or not floor <= temp <= high:
                raise ValueError(f"Choose a nozzle setting from {floor} to {high} °C for this filament and test")
        job.calib["nozzle_temp"] = temp or _temp(fil, "nozzle_temperature")
        if pattern:
            job.calib["blocks"] = FT.levels(test.id, temp)
            process.update(layer_height="0.2", initial_layer_print_height="0.2", brim_type="no_brim",
                           skirt_loops="0", enable_support="0", print_sequence="by layer", wall_loops="2",
                           wall_generator="arachne", initial_layer_line_width="0.45", elephant_foot_compensation="0",
                           spiral_mode="0", ironing_type="no ironing", enable_prime_tower="0")
        else:
            job.calib["blocks"] = [{**b, "flow": round(base * b["ratio"], 4)} for b in blocks]
            process.update(C.process_overrides(process, nozzle))
            process.update(C.speeds(nozzle, _float(process["layer_height"]), _float(fil.get("filament_max_volumetric_speed")),
                                    process, coarse=not test.linear))
        write_json(work / "process.json", process)
        for i in range(len(job.filaments)):
            f = _load(work / f"filament_{i + 1}.json")
            f["filament_flow_ratio"] = [f"{base:g}"]
            if temp is not None:
                f["nozzle_temperature"] = [str(temp)]
                f["nozzle_temperature_initial_layer"] = [str(temp)]
            k = job.calib.get("pressure_k")
            if k is not None and not pattern and printer.id == "p1s":
                if not isinstance(k, (int, float)) or not 0 <= k <= .05:
                    raise ValueError("Invalid pressure calibration")
                f["enable_pressure_advance"] = ["1"]
                f["pressure_advance"] = [f"{k:g}"]
            write_json(work / f"filament_{i + 1}.json", f)
        job.log += f"flow test {test.file}, T{toolhead}, {filament} starting from flow ratio {base:g}\n"

        common = [BIN, "--allow-newer-file", "--debug", "2"]
        out = work / "out"
        out.mkdir()
        if slot > 1:
            exported = work / "export"
            exported.mkdir()
            args = common + ["--outputdir", str(exported), *ARRANGE, *settings,
                             "--export-3mf", "project.3mf", str(work / "input.3mf")]
            proc, result, _ = run_with_retries(job, args, work, exported)
            job.log = (job.log + (proc.stderr or "")[-3000:])[-LOG_KEEP:]
            if not (exported / "project.3mf").is_file():
                raise RuntimeError(f"Slicer failed preparing the test ({result.get('return_code', proc.returncode)}): "
                                   f"{result.get('error_string') or 'see log'}")
            C.retarget(exported / "project.3mf", work / "slice.3mf", slot, fil.keys())
            args = common + ["--slice", "0", "--outputdir", str(out), str(work / "slice.3mf")]
        else:
            args = common + ["--slice", "0", "--outputdir", str(out), *ARRANGE, *settings, str(work / "input.3mf")]
        if printer.output == "gcode.3mf":
            args[-1:-1] = ["--export-3mf", "result.gcode.3mf"]
        log.info("job %s: %s", job.id, " ".join(args))
        proc, result, crashed = run_with_retries(job, args, work, out)
        job.log = (job.log + (proc.stdout or "")[-2000:] + (proc.stderr or ""))[-LOG_KEEP:]
        code = result.get("return_code", proc.returncode)
        if code != 0 or proc.returncode != 0:
            if ran_out_of_memory(proc):
                raise RuntimeError(OUT_OF_MEMORY)
            msg = "the slicer crashed" if crashed else (result.get("error_string") or "see log")
            raise RuntimeError(f"Slicer failed ({code}): {msg}")
        produced = out / ("result.gcode.3mf" if printer.output == "gcode.3mf" else "plate_1.gcode")
        if not produced.is_file():
            raise RuntimeError("The slicer finished but wrote no file")
        if pattern:
            FT.finish(produced, test.id, job.calib["blocks"], _float(fil.get("filament_max_volumetric_speed")),
                      _float(fil.get("pressure_advance"), .02))
        safe = re.sub(r"[^A-Za-z0-9]+", "-", filament).strip("-")[:40] or "filament"
        name = f"flow-{test.id}-T{toolhead}-{safe}-{job.id}_{printer.tag}.{printer.output}"
        job.outputs = [publish_calibration(printer, produced, name)]
        job.message = f"Test print ready: {name}"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def publish_calibration(printer: Printer, produced: Path, name: str) -> str:
    dest = LIBRARY / CALIB_DIR / printer.id
    dest.mkdir(parents=True, exist_ok=True)
    tmp = dest / f".{name}.part"
    shutil.copyfile(produced, tmp)
    os.chmod(tmp, 0o664)
    os.replace(tmp, dest / name)
    old = sorted((p for p in dest.iterdir() if p.is_file() and not p.name.startswith(".")),
                 key=lambda p: p.stat().st_mtime, reverse=True)[CALIB_KEEP:]
    for p in old:
        p.unlink(missing_ok=True)
    return (dest / name).relative_to(LIBRARY).as_posix()


CRASH_TRIES = 3
OUT_OF_MEMORY = ("This print is too big for the slicer: it ran out of memory. Try fewer pieces or copies at once, "
                 "or an infill with fewer moves, such as Grid instead of Gyroid.")
LOG_KEEP = 20000  # characters of slicer output kept per job
INVALID_TRIES = 4
CLI_INVALID_VALUES = -18
CLI_PLATE_EMPTY = -50  # "One of the plate is empty or has no object fully inside it"


def invalid_keys(stderr: str) -> list[str]:
    """Settings the CLI rejected ("key: value not in range [...]")."""
    return re.findall(r"^(\w+): .* not in range", stderr, re.M)


def place_tower_for_bed(job: Job, work: Path, inp: Path) -> bool:
    """A project laid out for another printer keeps that bed's prime tower
    spot, which on a smaller bed (U1 to P1S) lands on the objects (-101,
    G-code conflicts). Slide the objects, layout kept, to the bed's right
    edge and put the tower in the strip left over. True when the objects
    were placed that way (the slicer then mustn't re-arrange them)."""
    machine_file, proc_file = work / "machine.json", work / "process.json"
    if not machine_file.exists():
        return False
    proc = json.loads(proc_file.read_text()) if proc_file.exists() else {}
    if not _on(proc.get("enable_prime_tower", "1")):
        return False
    bed = L.bed_of(json.loads(machine_file.read_text()))
    try:
        width = float(str(proc.get("prime_tower_width") or 35).split(",")[0])
        brim = float(str(proc.get("prime_tower_brim_width") or 3).split(",")[0])
    except ValueError:
        width, brim = 35.0, 3.0
    spot_xy = O.make_room_for_tower(inp, bed, width, brim if brim >= 0 else 5.0)
    if not spot_xy:
        return False
    spot = {"wipe_tower_x": [f"{spot_xy[0]:.1f}"], "wipe_tower_y": [f"{spot_xy[1]:.1f}"]}
    project.set_settings(inp, spot)
    if proc_file.exists():
        proc = json.loads(proc_file.read_text())
        project.apply_overrides(proc, spot)
        proc_file.write_text(json.dumps(proc, indent=4))
    job.log += f"objects moved right, prime tower at x={spot['wipe_tower_x'][0]}, y={spot['wipe_tower_y'][0]} for this bed\n"
    return True


def other_bed(info, printer: Printer) -> bool:
    """A project 3MF saved for another printer: its object positions are for that bed."""
    return bool(info.kind == "3mf" and info.printer_model and info.printer_model.lower() != printer.model.lower())


def run_with_retries(job: Job, args: list[str], work: Path, out: Path):
    # In case OrcaSlicer's command line still crashes now and then on a
    # file that slices fine the next time, a crash gets two more tries.
    for attempt in range(1, CRASH_TRIES + 1):
        proc, result = run_slicer(args, work, out)
        crashed = proc.returncode < 0 or proc.returncode == 139
        if not crashed or attempt == CRASH_TRIES or ran_out_of_memory(proc):
            break
        log.warning("job %s: slicer crashed (%s), retrying", job.id, proc.returncode)
        job.message = f"Slicing... (retry {attempt})"
    return proc, result, crashed


def ran_out_of_memory(proc) -> bool:
    """Killed from outside. Only the memory limit does that (a time-out is reported
    in run_slicer), and trying again would end the same way."""
    return proc.returncode in (-9, 137)


# If the whole NAS runs short of memory, this makes it stop the slice, not another app.
GIVE_WAY = ["/bin/sh", "-c", 'echo 1000 2>/dev/null >/proc/self/oom_score_adj; exec "$@"', "sh"] if os.name == "posix" else []


def run_slicer(args: list[str], work: Path, out: Path) -> tuple[subprocess.CompletedProcess, dict]:
    for old in out.iterdir():
        old.unlink()
    try:
        proc = subprocess.run([*GIVE_WAY, *args], cwd=work, capture_output=True, text=True, timeout=TIMEOUT,
                              env={**os.environ, "HOME": str(work)})
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Slicing took longer than {TIMEOUT // 60} minutes and was stopped") from exc
    result = {}
    if (out / "result.json").is_file():
        try:
            result = json.loads((out / "result.json").read_text())
        except ValueError:
            result = {}
    return proc, result


def add_pauses(job: Job, printer: Printer, out: Path) -> None:
    """Put the printer's pause command before the chosen layers (pauses.py)."""
    files = [out / "result.gcode.3mf"] if printer.output == "gcode.3mf" else sorted(out.glob("plate_*.gcode"))
    added: dict[int, dict] = {}
    missing: set[int] | None = None
    try:
        for f in files:
            if f.is_file():
                a, m = PZ.pause_output(f, job.pause_layers)
                for p in a:
                    added.setdefault(p["layer"], p)
                missing = set(m) if missing is None else missing & set(m)
    except PZ.PauseError as exc:
        job.warnings.append(f"No pauses added: {exc}")
        return
    job.pauses = [added[k] for k in sorted(added)]
    if missing:
        job.warnings.append("No pause at layer " + ", ".join(map(str, sorted(missing)))
                            + ": this print doesn't have that many layers")
    if job.pauses:
        job.log += "pauses before layers: " + ", ".join(str(p["layer"]) for p in job.pauses) + "\n"


def build_preview(job: Job, printer: Printer, out: Path) -> None:
    """Keep only the prepared scene in temporary storage. Never publish preview slices."""
    from app.toolpath import detailed

    files = [out / "result.gcode.3mf"] if printer.output == "gcode.3mf" else list(out.glob("plate_*.gcode"))
    if len(files) != 1 or not files[0].is_file():
        raise RuntimeError("Select one plate to preview its layers.")
    job.message = "Preparing layer preview..."
    data = detailed(files[0], job.plate or 1)
    previews = WORK / "previews"
    previews.mkdir(parents=True, exist_ok=True)
    # The slicer has a single job worker. Bound scratch space even if the dialog is closed.
    for old in sorted(previews.glob("*.bin"), key=lambda p: p.stat().st_mtime, reverse=True)[3:]:
        old.unlink(missing_ok=True)
    (previews / f"{job.id}.bin").write_bytes(data)
    job.message = "Preview ready"


def publish(job: Job, printer: Printer, src: Path, out: Path) -> list[str]:
    dest_dir = output_dir(src)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Keep the printer tag at the end so the scanner still recognizes each revision.
    if job.save_copy or src.name.lower().endswith(".gcode.3mf"):
        stem = re.sub(r"(?i)(?:[ _-](?:U1|P1S))?\.gcode$", "", src.stem)
        stem = re.sub(r" - edit \d+$", "", stem)
        existing = {p.name.casefold() for p in dest_dir.iterdir()}
        # Replacing: take the plain name back, unless another print file has it.
        revision = 0 if job.replace_path else 1
        existing.discard(Path(job.replace_path).name.casefold())
        while True:
            candidate = src.with_name(f"{stem} - edit {revision}{src.suffix}" if revision else f"{stem}{src.suffix}")
            prefix = output_name(candidate, printer, None, job.copies, job.scale, job.skin_id).removesuffix("." + printer.output)
            if not any(n.startswith(prefix.casefold() + suffix) for n in existing for suffix in (".", "_plate_")):
                src = candidate
                break
            revision += 1
    produced: list[tuple[Path, str]] = []
    if printer.output == "gcode.3mf":
        f = out / "result.gcode.3mf"
        if f.is_file():
            produced.append((f, output_name(src, printer, None, job.copies, job.scale, job.skin_id)))
    else:
        plates = sorted(out.glob("plate_*.gcode"), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
        for f in plates:
            n = int(re.sub(r"\D", "", f.stem) or 1)
            plate = n if len(plates) > 1 or job.plate else None
            produced.append((f, output_name(src, printer, plate, job.copies, job.scale, job.skin_id)))
    written = []
    if produced and printer.output == "gcode" and not job.plate and not job.save_copy:
        # A full re-slice replaces every earlier output for this source, so a
        # model that went from 3 plates to 2 doesn't keep a stale plate 3 (and
        # a single-plate result doesn't sit next to old per-plate files).
        single = output_name(src, printer, None, job.copies, job.scale, job.skin_id)
        stem = single[: -len(".gcode")]
        fresh = {name for _, name in produced}
        for old in dest_dir.iterdir():
            n = old.name
            if n in fresh or not old.is_file():
                continue
            if n == single or re.fullmatch(re.escape(stem) + r"_plate_\d+\.gcode", n):
                old.unlink(missing_ok=True)
                log.info("job %s: removed outdated %s", job.id, n)
    for f, name in produced:
        target = dest_dir / name
        tmp = dest_dir / f".{name}.part"
        shutil.copyfile(f, tmp)
        os.chmod(tmp, 0o664)
        os.replace(tmp, target)
        written.append(target.relative_to(LIBRARY).as_posix())
    if written and job.replace_path and job.replace_path not in written:
        library_path(job.replace_path, (".gcode", ".gcode.3mf")).unlink(missing_ok=True)
        log.info("job %s: replaced %s", job.id, job.replace_path)
    return written


# ---------------------------------------------------------------- HTTP

def slicer_version() -> str:
    return VERSION


class Handler(BaseHTTPRequestHandler):
    server_version = "PrintPantrySlicer/1"

    def log_message(self, fmt, *args):  # quieter access log
        log.debug("%s " + fmt, self.address_string(), *args)

    def _send(self, code: int, data) -> None:
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self, method: str):
        url = urlparse(self.path)
        qs = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if method == "GET" and url.path == "/health":
                lib = PRESETS.get()
                return self._send(200, {
                    "ok": True, "slicer": "OrcaSlicer", "version": slicer_version(),
                    "printers": [{"id": p.id, "name": p.name} for p in PRINTERS.values()],
                    "system_presets": len(lib.system), "user_presets": len(lib.user),
                    "problems": lib.problems, "busy": any(j.state == "running" for j in JOBS.values()),
                })
            if method == "GET" and url.path == "/options":
                return self._send(200, options(qs.get("printer", "u1"), qs.get("path", "")))
            if method == "GET" and url.path == "/process":
                return self._send(200, process_values(qs.get("printer", "u1"), qs.get("name", ""),
                                                      qs.get("path", ""), qs.get("mode", "presets")))
            if method == "GET" and url.path == "/jobs":
                jobs = sorted(JOBS.values(), key=lambda j: j.created, reverse=True)[:20]
                return self._send(200, {"jobs": [j.to_json() for j in jobs]})
            m = re.fullmatch(r"/jobs/([0-9a-f]+)", url.path)
            if method == "GET" and m:
                job = JOBS.get(m.group(1))
                return self._send(200, job.to_json()) if job else self._send(404, {"detail": "No such job"})
            if method == "GET" and url.path == "/calibration/flow":
                return self._send(200, {"tests": [
                    {"id": t.id, "label": t.label, "hint": t.hint, "available": t.id in PATTERNS or flow_test_file(t).is_file()}
                    for t in (C.FLOW_TESTS | PATTERNS).values()]})
            if method == "POST" and url.path == "/objects":
                return self._send(200, list_objects(self._body()))
            if method == "POST" and url.path == "/objects/mesh":
                paths = body_paths(self._body())
                try:
                    blob = O.mesh_blob(O.items_for(paths))
                except (O.ObjectsError, ET.ParseError, zipfile.BadZipFile) as exc:
                    raise BadRequest(str(exc)) from exc
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return None
            if method == "POST" and url.path == "/ready":
                blob = ready_3mf(self._body())
                self.send_response(200)
                self.send_header("Content-Type", "model/3mf")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return None
            if method == "POST" and url.path == "/orient":
                src = library_path(str(self._body().get("path", "")), (".stl",))
                try:
                    return self._send(200, {"matrix": list(OR.auto_for([src]))})
                except O.ObjectsError as exc:
                    raise BadRequest(str(exc)) from exc
            if method == "GET" and url.path == "/render/tools":
                return self._send(200, R.tools())
            if method == "POST" and url.path == "/render":
                return self._send(202, submit_render(self._body()).to_json())
            if method == "POST" and url.path == "/calibration/flow":
                return self._send(202, submit_flow(self._body()).to_json())
            m = re.fullmatch(r"/previews/([0-9a-f]{12})", url.path)
            if method == "GET" and m:
                job = JOBS.get(m.group(1))
                path = WORK / "previews" / (m.group(1) + ".bin")
                if not job or not job.preview_only or job.state != "done" or not path.is_file():
                    return self._send(404, {"detail": "Preview expired. Run Preview layers again."})
                with path.open("rb") as fh:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(os.fstat(fh.fileno()).st_size))
                    self.end_headers()
                    shutil.copyfileobj(fh, self.wfile)
                return None
            if method == "POST" and url.path in ("/jobs", "/previews"):
                body = self._body(max_bytes=192 * 1024)  # a 256² grayscale image encodes to about 86 KiB
                return self._send(202, submit(body, preview_only=url.path == "/previews").to_json())
            return self._send(404, {"detail": "Not found"})
        except BadRequest as exc:
            return self._send(400, {"detail": str(exc)})
        except (ValueError, OSError, P.PresetError) as exc:
            log.exception("request failed")
            return self._send(400, {"detail": str(exc)})

    def _body(self, max_bytes=64 * 1024) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= max_bytes:
            raise BadRequest("Request too large")
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise BadRequest("Expected a JSON object")
        return body

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")


def sweep_work() -> None:
    """Remove job folders left behind if the container stopped mid-slice."""
    if WORK.is_dir():
        for d in WORK.iterdir():
            shutil.rmtree(d, ignore_errors=True)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sweep_work()
    threading.Thread(target=worker, name="slicer-worker", daemon=True).start()
    threading.Thread(target=PRESETS.get, daemon=True).start()  # warm the preset cache
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("slicer service on :%d (OrcaSlicer %s)", PORT, VERSION)
    server.serve_forever()


if __name__ == "__main__":
    main()
