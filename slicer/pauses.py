"""Pause the print before chosen layers (colour swaps, magnets, nuts...).

The slicer's G-code is post-processed: at the start of each chosen layer the
printer's own pause command is added, the same one OrcaSlicer uses for a
pause added in its preview (``machine_pause_gcode``: "M400 U1" on the Bambu
P1S, "M600" on the Snapmaker U1). Layer numbers count from 1 like the slicer's
preview and the printer's screen; "pause at layer 5" stops after layer 4 is
done, before layer 5 prints.

Layer starts are OrcaSlicer's markers: ";LAYER_CHANGE" (plain G-code) or
"; CHANGE_LAYER" (Bambu G-code). The pause goes after the layer change's Z
move (the nozzle is already retracted and lifted there), or just before the
layer's first extrusion when there is no Z move first.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import zipfile
from pathlib import Path

MAX_PAUSES = 50
MAX_LAYER = 100_000
FALLBACK = {"gcode.3mf": "M400 U1", "gcode": "M600"}

_MARK = re.compile(r"^;\s?(?:LAYER_CHANGE|CHANGE_LAYER)\s*$")
_Z_TAG = re.compile(r"^;\s?(?:Z|Z_HEIGHT):\s*([-\d.]+)")
_PAUSE_CFG = re.compile(r"^;\s*machine_pause_gcode\s*=\s*(.*)$", re.M)
_BY_OBJECT = re.compile(r"^;\s*print_sequence\s*=\s*by object\s*$", re.M)
_MOVE = re.compile(r"^G[0-3](?:\s|$)")


class PauseError(ValueError):
    pass


def clean_layers(value) -> list[int]:
    """Sorted unique layer numbers from a request: a list, or text like "5, 12 20"."""
    if value in (None, "", []):
        return []
    items = re.split(r"[\s,;]+", value.strip()) if isinstance(value, str) else value
    if not isinstance(items, list):
        raise PauseError("pause_layers must be a list of layer numbers")
    out = set()
    for x in items:
        if x in ("", None):
            continue
        if isinstance(x, bool):
            raise PauseError("Pause layers must be whole numbers")
        try:
            f = float(x)
        except (TypeError, ValueError):
            raise PauseError(f"Pause layer {x!r} isn't a number") from None
        if not f.is_integer() or not 2 <= f <= MAX_LAYER:
            raise PauseError(f"Pause layers must be whole numbers from 2 up (got {x})")
        out.add(int(f))
    if len(out) > MAX_PAUSES:
        raise PauseError(f"At most {MAX_PAUSES} pauses")
    return sorted(out)


def pause_command(text: str, output: str) -> str:
    """The printer's pause G-code, from the sliced file's own settings footer."""
    found = _PAUSE_CFG.findall(text)
    cmd = found[-1].replace("\\n", "\n").strip() if found else ""
    return cmd or FALLBACK.get(output, "M600")


def _extrudes(line: str) -> bool:
    if not _MOVE.match(line):
        return False
    m = re.search(r"\sE(-?[\d.]+)", line)
    return bool(m) and float(m.group(1) or 0) > 0 and bool(re.search(r"\s[XYIJ]-?[\d.]", line))


def _moves_z(line: str) -> bool:
    return bool(_MOVE.match(line)) and bool(re.search(r"\sZ-?[\d.]", line))


def add_pauses(text: str, layers: list[int], command: str) -> tuple[str, list[dict], list[int]]:
    """Insert ``command`` at the start of each layer in ``layers``.

    Returns (new text, [{layer, z}] of the pauses added, layers that don't exist)."""
    if not layers:
        return text, [], []
    lines = text.split("\n")
    wanted = set(layers)
    inserts: list[tuple[int, int, float | None]] = []  # (insert before line index, layer, z)
    layer = 0
    i, n = 0, len(lines)
    while i < n:
        if not _MARK.match(lines[i].strip()):
            i += 1
            continue
        layer += 1
        if layer not in wanted:
            i += 1
            continue
        z = None
        at = None
        j = i + 1
        while j < n:
            s = lines[j].strip()
            if _MARK.match(s):
                break
            if z is None and (m := _Z_TAG.match(s)):
                z = float(m.group(1))
            if _extrudes(s):
                at = j  # before the first extrusion
                break
            if _moves_z(s):
                at = j + 1  # after the lift / move to the new layer
                break
            j += 1
        inserts.append((at if at is not None else j, layer, z))
        i += 1
    for at, lay, z in reversed(inserts):
        block = [f";PAUSE_PRINT (Print Pantry: pause before layer {lay})", *command.split("\n"), ";PAUSE_PRINT_END"]
        lines[at:at] = block
    missing = sorted(wanted - {lay for _, lay, _ in inserts})
    return "\n".join(lines), [{"layer": lay, "z": z} for _, lay, z in inserts], missing


def by_object(text: str) -> bool:
    return bool(_BY_OBJECT.search(text))


def _apply(text: str, layers: list[int], output: str) -> tuple[str, list[dict], list[int]]:
    if by_object(text):
        raise PauseError("Pauses can't be added when printing one object at a time (each object has its own layers)")
    return add_pauses(text, layers, pause_command(text, output))


def pause_gcode_file(path: Path, layers: list[int]) -> tuple[list[dict], list[int]]:
    text = path.read_text(encoding="utf-8", errors="surrogateescape")
    new, added, missing = _apply(text, layers, "gcode")
    if added:
        path.write_text(new, encoding="utf-8", errors="surrogateescape")
    return added, missing


def pause_3mf_file(path: Path, layers: list[int]) -> tuple[list[dict], list[int]]:
    """Bambu .gcode.3mf: every plate's G-code, with its .md5 (the printer checks it)."""
    tmp = path.with_name(path.name + ".tmp")
    added_all: list[dict] = []
    missing_all: set[int] | None = None
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w") as zout:
        names = zin.namelist()
        changed: dict[str, bytes] = {}
        for name in names:
            if re.fullmatch(r"Metadata/plate_\d+\.gcode", name):
                text = zin.read(name).decode("utf-8", errors="surrogateescape")
                new, added, missing = _apply(text, layers, "gcode.3mf")
                added_all += added
                missing_all = set(missing) if missing_all is None else missing_all & set(missing)
                if added:
                    data = new.encode("utf-8", errors="surrogateescape")
                    changed[name] = data
                    changed[name + ".md5"] = hashlib.md5(data).hexdigest().upper().encode()
        for info in zin.infolist():
            data = changed.get(info.filename)
            zout.writestr(info, data if data is not None else zin.read(info.filename))
    if changed:
        shutil.move(tmp, path)
    else:
        tmp.unlink(missing_ok=True)
    return added_all, sorted(missing_all or [])


def pause_output(path: Path, layers: list[int]) -> tuple[list[dict], list[int]]:
    if path.name.lower().endswith(".gcode.3mf"):
        return pause_3mf_file(path, layers)
    return pause_gcode_file(path, layers)
