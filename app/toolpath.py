"""Extrusion toolpaths of a sliced file, for the build plate preview in the print dialog.

Reads plain G-code or the plate G-code inside a sliced .gcode.3mf and returns a
compact binary the browser draws as coloured lines:

    uint32 magic "PPTP", float32 bed_x0, bed_y0, bed_x1, bed_y1, uint32 tools
    per tool: uint32 filament index, uint32 segments, int16[segments * 6]
              (x0, y0, z0, x1, y1, z1 in 1/20 mm)

Detailed previews append "LYRS", a uint32 layer count, float32 layer heights,
and a uint32 layer index per segment. "SEQS" then precedes the uint32
chronological rank of each segment. Both index lists follow the tool order
of the segment data. "TYPE" adds the byte length of a UTF-8 JSON type table,
the table itself, and one type index byte per segment. "DIMS" adds interleaved
width and height bytes in hundredths of a millimeter per segment. All
multi-byte numerical fields are little-endian.

Tool numbers are the file's filament numbers (the T commands), so the page can
colour each with the toolhead it is mapped to.
"""
from __future__ import annotations

import io
import json
import math
import re
import struct
import zipfile
from array import array
from collections import defaultdict
from pathlib import Path

VERSION = 3  # bump when parsing changes, so cached toolpaths are made again
SCALE = 20  # 1/20 mm per int16 step: +-1638 mm range
MAX_SEGMENTS = 400_000
MAX_DETAILED_SEGMENTS = 2_000_000
MAX_GCODE_LINE = 1_048_576
# Prints with more moves than MAX_DETAILED_SEGMENTS are drawn a little simpler:
# runs of short moves become one line that stays this close (mm) to every point.
SIMPLIFY = (0.0, 0.1, 0.3, 1.0)  # each is tried in turn
MIN_LEN = 0.6  # mm; shorter continuous pieces are merged into one line

_AREA = re.compile(r"^;\s*(?:printable_area|bed_shape)\s*=\s*(.+)$", re.M)
_LAYER_MARKER = re.compile(r"^(?:CHANGE_LAYER$|LAYER_CHANGE$|LAYER\s*:|LAYER NUM/TOTAL_LAYER_COUNT\s*:)", re.IGNORECASE)
_LAYER_HEIGHT = re.compile(r"^(?:Z|Z_HEIGHT)\s*:\s*(.+)$", re.IGNORECASE)
_AMS_LOAD = re.compile(r"M620\s+S(\d+)A")
_SEGMENT = struct.Struct("<6h")
_POINT = struct.Struct("<3h")
_INDEX = struct.Struct("<I")
_FEATURE = re.compile(r";\s*(?:TYPE|FEATURE)\s*:\s*(.*)")  # Orca writes TYPE, Bambu FEATURE
_DIMENSIONS = {"WIDTH": 0, "LINE_WIDTH": 0, "HEIGHT": 1, "LAYER_HEIGHT": 1}

_LINE_TYPES = {
    "perimeter": "Inner wall",
    "inner wall": "Inner wall",
    "external perimeter": "Outer wall",
    "outer wall": "Outer wall",
    "overhang perimeter": "Overhang wall",
    "overhang wall": "Overhang wall",
    "internal infill": "Sparse infill",
    "sparse infill": "Sparse infill",
    "solid infill": "Internal solid infill",
    "internal solid infill": "Internal solid infill",
    "top solid infill": "Top surface",
    "top surface": "Top surface",
    "bottom solid infill": "Bottom surface",
    "bottom surface": "Bottom surface",
    "bridge infill": "Bridge",
    "bridge": "Bridge",
    "internal bridge infill": "Internal bridge",
    "internal bridge": "Internal bridge",
    "gap fill": "Gap infill",
    "gap infill": "Gap infill",
    "skirt": "Skirt",
    "brim": "Brim",
    "skirt/brim": "Skirt/Brim",
    "support material": "Support",
    "support": "Support",
    "support material interface": "Support interface",
    "support interface": "Support interface",
    "support transition": "Support transition",
    "wipe tower": "Prime tower",
    "prime tower": "Prime tower",
    "ironing": "Ironing",
    "thin wall": "Thin wall",
    "custom": "Custom",
}
_WALL_TYPES = {"Inner wall", "Outer wall", "Overhang wall"}


def _open_text(path: Path, plate: int = 1) -> io.TextIOBase:
    if path.name.lower().endswith(".3mf"):
        with zipfile.ZipFile(path) as archive:
            names = [n for n in archive.namelist() if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)]
            if not names:
                raise ValueError("no G-code in this 3MF")
            name = f"Metadata/plate_{plate}.gcode"
            if name not in names:
                name = sorted(names)[0]
            return io.TextIOWrapper(archive.open(name), encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def _bed(text: str) -> tuple[float, float, float, float] | None:
    m = _AREA.search(text)
    if not m:
        return None
    try:
        pts = [tuple(float(v) for v in p.split("x")) for p in m.group(1).split(",")]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)
    except (ValueError, IndexError):
        return None


def _words(line: str) -> dict[str, float]:
    out = {}
    for w in line.split()[1:]:
        if len(w) > 1 and w[0] in "XYZEIJRF":
            try:
                out[w[0]] = float(w[1:])
            except ValueError:
                pass
    return out


def parse(path: Path, plate: int = 1) -> tuple[tuple[float, float, float, float] | None, dict[int, array]]:
    """Return (bed rectangle or None, {tool: [x0, y0, z0, x1, y1, z1, ...]})."""
    # Packed numbers: a big print has millions, and lists of them took a gigabyte.
    segs: dict[int, array] = defaultdict(lambda: array("f"))
    tool = 0
    x = y = z = e = 0.0
    abs_xyz, abs_e = True, False
    header: list[str] = []
    custom = False
    # current open polyline (merged short pieces): start point and tool
    sx = sy = sz = None

    def flush_to(nx, ny):
        nonlocal sx, sy, sz
        if sx is not None and (sx != nx or sy != ny):
            segs[tool].extend((sx, sy, sz, nx, ny, z))
        sx = sy = sz = None

    with _open_text(path, plate) as fh:
        for raw in fh:
            if raw[0] == ";":
                if len(header) < 4000:
                    header.append(raw)
                if m := _FEATURE.match(raw):
                    custom = m.group(1).strip() == "Custom"  # start/end G-code purge lines
                continue
            line = raw.split(";", 1)[0].strip()
            if not line:
                continue
            cmd = line.split(None, 1)[0].upper()
            if cmd in ("G0", "G1", "G2", "G3"):
                w = _words(line)
                nx = w.get("X", None if abs_xyz else 0.0)
                ny = w.get("Y", None if abs_xyz else 0.0)
                nx = (nx if abs_xyz else x + nx) if nx is not None else x
                ny = (ny if abs_xyz else y + ny) if ny is not None else y
                nz = w.get("Z")
                if nz is not None:
                    nz = nz if abs_xyz else z + nz
                de = 0.0
                if "E" in w:
                    de = w["E"] if not abs_e else w["E"] - e
                    e = w["E"] if abs_e else e + w["E"]
                if nz is not None and nz != z:
                    if sx is not None:
                        flush_to(x, y)
                    z = nz
                if de > 0 and not custom and (nx != x or ny != y):
                    pts = [(nx, ny)]
                    if cmd in ("G2", "G3") and ("I" in w or "J" in w):
                        pts = _arc(x, y, nx, ny, w.get("I", 0.0), w.get("J", 0.0), cmd == "G2")
                    for px, py in pts:
                        if sx is None:
                            sx, sy, sz = x, y, z
                        # keep merging while the piece is short and roughly straight
                        if math.hypot(px - sx, py - sy) >= MIN_LEN:
                            segs[tool].extend((sx, sy, z, px, py, z))
                            sx, sy, sz = px, py, z
                        x, y = px, py
                else:
                    if sx is not None:
                        flush_to(x, y)
                x, y = nx, ny
            elif cmd == "G90":
                abs_xyz = True
            elif cmd == "G91":
                abs_xyz = False
            elif cmd == "M82":
                abs_e = True
            elif cmd == "M83":
                abs_e = False
            elif cmd == "G92":
                w = _words(line)
                if "E" in w:
                    e = w["E"]
            elif cmd == "M620" and (m := _AMS_LOAD.match(line)) and int(m.group(1)) < 255:
                # Bambu: "M620 S<n>A" loads filament n from the AMS; the T
                # that follows can be the T1000 macro instead of T<n>.
                if sx is not None:
                    flush_to(x, y)
                tool = int(m.group(1))
            elif cmd[0] == "T" and cmd[1:].isdigit() and int(cmd[1:]) < 255:  # T255 unload, T1000 macro
                if sx is not None:
                    flush_to(x, y)
                tool = int(cmd[1:])
        if sx is not None:
            flush_to(x, y)
    bed = _bed("".join(header))  # Orca/Bambu: may instead be in the settings block at the end
    return bed, segs


def _arc(x0, y0, x1, y1, i, j, cw):
    cx, cy, r, a0, sweep = _arc_geometry(x0, y0, x1, y1, i, j, cw)
    n = max(1, min(32, int(abs(sweep) * r / 1.0)))
    return [(cx + r * math.cos(a0 + sweep * k / n), cy + r * math.sin(a0 + sweep * k / n)) for k in range(1, n)] + [(x1, y1)]


def _arc_geometry(x0, y0, x1, y1, i, j, cw):
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if cw:
        if a1 >= a0:
            a1 -= 2 * math.pi
    elif a1 <= a0:
        a1 += 2 * math.pi
    return cx, cy, r, a0, a1 - a0


def _radius_arc_offset(x, y, nx, ny, radius, clockwise):
    dx, dy = nx - x, ny - y
    chord = math.hypot(dx, dy)
    if not chord or chord > 2 * abs(radius) + 0.0001:
        return 0.0, 0.0
    half_chord = chord / 2
    height = math.sqrt(max(0, (abs(radius) - half_chord) * (abs(radius) + half_chord)))
    if clockwise == (radius > 0):
        height = -height
    return dx / 2 - dy / chord * height, dy / 2 + dx / chord * height


def _detailed_move(x, y, z, nx, ny, nz, words, cmd, remaining):
    if cmd in ("G2", "G3"):
        clockwise = cmd == "G2"
        if "I" in words or "J" in words:
            i, j = words.get("I", 0), words.get("J", 0)
        else:
            i, j = _radius_arc_offset(x, y, nx, ny, words.get("R", 0), clockwise)
        if i or j:
            cx, cy, radius, start, sweep = _arc_geometry(x, y, nx, ny, i, j, clockwise)
            # Small chords keep the curvature of concentric and perimeter arcs.
            divisions = max(abs(sweep) * radius / 0.4, abs(sweep) / (math.pi / 12))
            if not math.isfinite(divisions) or divisions > remaining:
                raise TooManySegments()
            count = math.ceil(divisions)
            for k in range(1, count):
                fraction = k / count
                angle = start + sweep * fraction
                yield (cx + radius * math.cos(angle), cy + radius * math.sin(angle),
                       z + (nz - z) * fraction), 1 / count
            yield (nx, ny, nz), 1 / count
            return
    if (x, y, z) != (nx, ny, nz):
        yield (nx, ny, nz), 1


def _quantize(value):
    return round(max(-32768 / SCALE, min(32767 / SCALE, value)) * SCALE)


class TooManySegments(ValueError):
    def __init__(self):
        super().__init__("too many segments for a detailed preview")


class _DetailedPreview:
    def __init__(self, tolerance=0.0):
        self.tolerance = tolerance
        self.run = None  # the last line, while it can still grow (see _joins)
        self.tools = defaultdict(lambda: (bytearray(), bytearray(), bytearray(), bytearray(), bytearray()))
        self.heights = bytearray()
        self.layer_index = -1
        self.total = 0
        self.bed = None
        self.bounds = None
        self.type_ids = {}
        self.types = []

    def start_layer(self, z):
        self.layer_index += 1
        self.heights.extend(struct.pack("<f", z))

    def add(self, tool, start, end, name, dimensions, seconds=0.0, filament=0.0, printing=False):
        if name not in self.type_ids:
            if len(self.type_ids) >= 255:
                name = "Other"
            if name not in self.type_ids:
                self.type_ids[name] = len(self.types)
                self.types.append({"name": name, "seconds": 0.0, "filament": 0.0})
        type_id = self.type_ids[name]
        self.types[type_id]["seconds"] += seconds
        self.types[type_id]["filament"] += filament

        coords, layers, sequence, type_indices, sizes = self.tools[tool]
        if self.tolerance and self._joins((tool, self.layer_index, type_id, *dimensions), start, end):
            coords[-_POINT.size:] = _POINT.pack(*map(_quantize, end))
            self._grow_bounds(start, end, printing)
            return
        if self.total >= MAX_DETAILED_SEGMENTS:
            raise TooManySegments()
        coords.extend(_SEGMENT.pack(*map(_quantize, start + end)))
        layers.extend(_INDEX.pack(self.layer_index))
        sequence.extend(_INDEX.pack(self.total))
        type_indices.append(type_id)
        sizes.extend(dimensions)
        self.total += 1
        self._grow_bounds(start, end, printing)

    def _joins(self, key, start, end):
        """Whether this move can lengthen the last line instead of adding one.

        The run keeps the range of directions, seen from its first point, whose
        line passes within the tolerance of every point so far."""
        run = self.run
        if start == end:
            self.run = None
            return False
        if run and run[0] == key and run[2] == start and abs(end[2] - run[1][2]) <= self.tolerance:
            _, first, _, reach, heading, low, high = run
            dx, dy = end[0] - first[0], end[1] - first[1]
            distance = math.hypot(dx, dy)
            turn = (math.atan2(dy, dx) - heading + math.pi) % math.tau - math.pi
            if distance >= reach and low <= turn <= high:
                spread = math.asin(min(1.0, self.tolerance / distance)) if distance else math.pi
                self.run = (key, first, end, distance, heading, max(low, turn - spread), min(high, turn + spread))
                return True
        dx, dy = end[0] - start[0], end[1] - start[1]
        distance = math.hypot(dx, dy)
        spread = math.asin(min(1.0, self.tolerance / distance)) if distance else math.pi
        self.run = (key, start, end, distance, math.atan2(dy, dx), -spread, spread)
        return False

    def _grow_bounds(self, start, end, printing):
        if printing and self.bed is None:
            x, y, _ = start
            nx, ny, _ = end
            xmin, ymin, xmax, ymax = self.bounds or (x, y, x, y)
            self.bounds = (min(xmin, x, nx), min(ymin, y, ny), max(xmax, x, nx), max(ymax, y, ny))

    def encode(self):
        out = io.BytesIO()
        tool_ids = sorted(self.tools)
        ordered = [self.tools[tool] for tool in tool_ids]
        out.write(b"PPTP")
        out.write(struct.pack("<4fI", *(self.bed or self.bounds or (0, 0, 200, 200)), len(ordered)))
        for tool, (coords, _, _, _, _) in zip(tool_ids, ordered):
            out.write(struct.pack("<II", tool, len(coords) // _SEGMENT.size))
            out.write(coords)
        out.write(b"LYRS")
        out.write(_INDEX.pack(self.layer_index + 1))
        out.write(self.heights)
        for _, layers, _, _, _ in ordered:
            out.write(layers)
        out.write(b"SEQS")
        for _, _, sequence, _, _ in ordered:
            out.write(sequence)
        out.write(b"TYPE")
        type_table = json.dumps(self.types, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        out.write(_INDEX.pack(len(type_table)))
        out.write(type_table)
        for _, _, _, type_indices, _ in ordered:
            out.write(type_indices)
        out.write(b"DIMS")
        for _, _, _, _, sizes in ordered:
            out.write(sizes)
        return out.getvalue()


def _moves(path: Path, plate: int) -> int:
    """How many move commands the G-code has (a quick count, to skip hopeless tries)."""
    with _open_text(path, plate) as fh:
        return sum(1 for raw in iter(lambda: fh.readline(MAX_GCODE_LINE + 1), "") if raw[:2] in ("G0", "G1", "G2", "G3"))


def detailed(path: Path, plate: int = 1) -> bytes:
    """Pack printable moves and display annotations in their original print order.

    A print with too many moves to draw one by one is simplified, just enough to fit."""
    crowding = _moves(path, plate) / MAX_DETAILED_SEGMENTS
    levels = SIMPLIFY[0 if crowding <= 1 else 1 if crowding <= 2 else 2:]
    for tolerance in levels:
        try:
            return _detailed(path, plate, tolerance)
        except TooManySegments:
            if tolerance == levels[-1]:
                raise


def _detailed(path: Path, plate: int, tolerance: float) -> bytes:
    preview = _DetailedPreview(tolerance)
    layer_z = marked_z = None
    layer_pending = has_markers = wiping = False
    feature = "Extrusion"
    sizes = [42, 20]
    tool = 0
    x = y = z = e = 0.0
    feed = 0.0
    abs_xyz, abs_e = True, False
    retract_debt = defaultdict(float)
    active_wall = None

    with _open_text(path, plate) as fh:
        for raw in iter(lambda: fh.readline(MAX_GCODE_LINE + 1), ""):
            if len(raw) > MAX_GCODE_LINE:
                raise ValueError("G-code line is too long for a detailed preview")
            command, separator, comment = raw.partition(";")
            line = command.strip().upper()
            if not line:
                if not separator:
                    continue
                comment = comment.strip()
                key, _, value = comment.partition(":")
                key, value = key.strip().upper(), value.strip()
                if key in ("TYPE", "FEATURE") and value:
                    feature = _LINE_TYPES.get(value.casefold(), value[:120])
                elif key in ("WIPE_START", "WIPE_END"):
                    wiping = key == "WIPE_START"
                elif _LAYER_MARKER.match(comment):
                    layer_pending = has_markers = True
                elif layer_pending and (marker := _LAYER_HEIGHT.fullmatch(comment)):
                    try:
                        height = float(marker.group(1))
                    except ValueError:
                        continue
                    if math.isfinite(height):
                        marked_z = height
                elif key in _DIMENSIONS:
                    try:
                        dimension = float(value)
                    except ValueError:
                        continue
                    if math.isfinite(dimension) and dimension > 0:
                        sizes[_DIMENSIONS[key]] = max(1, round(min(2.55, dimension) * 100))
                elif preview.bed is None and comment.startswith(("printable_area", "bed_shape")):
                    preview.bed = _bed(";" + comment)
                continue

            cmd = line.split(None, 1)[0]
            if cmd in ("G0", "G1", "G2", "G3", "G92"):
                words = _words(line)
                if not math.isfinite(sum(words.values())):
                    raise ValueError("non-finite G-code coordinate")
                if cmd == "G92":
                    x, y, z = words.get("X", x), words.get("Y", y), words.get("Z", z)
                    e = words.get("E", e)
                    active_wall = None
                    continue
                if words.get("F", 0) > 0:
                    feed = words["F"] / 60.0

                if abs_xyz:
                    nx, ny, nz = words.get("X", x), words.get("Y", y), words.get("Z", z)
                else:
                    nx, ny, nz = x + words.get("X", 0), y + words.get("Y", 0), z + words.get("Z", 0)
                ne = words.get("E", e) if abs_e else e + words.get("E", 0)
                de = ne - e if abs_e else words.get("E", 0)
                restored = min(max(0.0, de), retract_debt[tool])
                retract_debt[tool] += max(0.0, -de) - restored
                filament = max(0.0, de - restored)

                start, destination = (x, y, z), (nx, ny, nz)
                planar = start[:2] != destination[:2] or (
                    cmd in ("G2", "G3") and (words.get("I", 0) or words.get("J", 0))
                )
                moving = planar or z != nz
                printing = filament > 1e-9 and planar and feature != "Custom" and not wiping
                if printing and (preview.layer_index < 0 or layer_pending or (not has_markers and layer_z != nz)):
                    preview.start_layer(marked_z if marked_z is not None else nz)
                    layer_z, marked_z, layer_pending = nz, None, False
                if printing and feature in _WALL_TYPES:
                    wall = (tool, preview.layer_index, feature)
                    if active_wall != wall:
                        active_wall = wall
                        wall_start = tuple(map(_quantize, start))
                        wall_distance = 0.0
                        wall_segments = 0
                elif moving or de:
                    active_wall = None

                # Optional movement can only annotate an existing model layer.
                if preview.layer_index >= 0 and (moving or de):
                    if de < 0:
                        seconds = -de / feed if feed and not moving else 0.0
                        preview.add(tool, start, start, "Retract", sizes, seconds=seconds)
                    elif restored or (de > 0 and not moving):
                        seconds = de / feed if feed and not moving else 0.0
                        preview.add(tool, start, start, "Unretract", sizes, seconds=seconds)
                    if moving:
                        kind = "Wipe" if wiping else feature if (printing or feature == "Custom") else "Travel"
                        printed = filament if printing or kind == "Custom" else 0.0
                        points = _detailed_move(x, y, z, nx, ny, nz, words, cmd,
                                                MAX_DETAILED_SEGMENTS - preview.total)
                        for end, share in points:
                            distance = math.dist(start, end)
                            preview.add(tool, start, end, kind, sizes,
                                        seconds=distance / feed if feed else 0.0,
                                        filament=printed * share, printing=printing)
                            if active_wall is not None:
                                wall_distance += distance
                                wall_segments += 1
                            start = end
                        if (active_wall is not None and wall_segments >= 3 and wall_distance >= 0.75
                                and tuple(map(_quantize, destination)) == wall_start):
                            preview.add(tool, destination, destination, "Seams", sizes)
                            active_wall = None
                x, y, z, e = nx, ny, nz, ne
            elif cmd in ("G90", "G91"):
                abs_xyz = cmd == "G90"
            elif cmd in ("M82", "M83"):
                abs_e = cmd == "M82"
            elif cmd == "M620" and (load := _AMS_LOAD.match(line)) and int(load.group(1)) < 255:
                tool = int(load.group(1))
                active_wall = None
            elif cmd[0] == "T" and cmd[1:].isdigit() and int(cmd[1:]) < 255:
                tool = int(cmd[1:])
                active_wall = None
            elif line in ("G10", "G11") and preview.layer_index >= 0:
                point = (x, y, z)
                preview.add(tool, point, point, "Retract" if line == "G10" else "Unretract", sizes)
                active_wall = None

    return preview.encode()


def _tail_bed(path: Path) -> tuple[float, float, float, float] | None:
    try:
        if path.name.lower().endswith(".3mf"):
            return None
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 400_000))
            return _bed(fh.read().decode("utf-8", "replace"))
    except OSError:
        return None


def encode(path: Path, plate: int = 1) -> bytes:
    bed, segs = parse(path, plate)
    bed = bed or _tail_bed(path)
    total = sum(len(v) // 6 for v in segs.values())
    step = max(1, math.ceil(total / MAX_SEGMENTS))
    if bed is None:
        xs, ys = ([s[axis::3] for s in segs.values()] for axis in (0, 1))
        bed = (min(map(min, xs), default=0), min(map(min, ys), default=0),
               max(map(max, xs), default=200), max(map(max, ys), default=200))
    out = io.BytesIO()
    out.write(b"PPTP")
    out.write(struct.pack("<4fI", *bed, len(segs)))
    for t in sorted(segs):
        vals = segs[t]
        if step > 1:  # too much to draw: keep every n-th line
            vals = array("f", (v for k in range(0, len(vals), 6 * step) for v in vals[k:k + 6]))
        n = len(vals) // 6
        out.write(struct.pack("<II", t, n))
        clamp = lambda v: max(-32768, min(32767, round(v * SCALE)))  # noqa: E731
        for k in range(0, len(vals), 6000):
            part = vals[k:k + 6000]
            out.write(struct.pack(f"<{len(part)}h", *map(clamp, part)))
    return out.getvalue()
