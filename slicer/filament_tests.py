"""P1S calibration geometry and bounded edits to Orca's single-plate output."""

import hashlib
import itertools
import math
import re
import subprocess
import zipfile


def levels(kind, start):
    if kind == "temperature":
        if type(start) is not int or not 210 <= start <= 260:
            raise ValueError("Choose a starting temperature between 210 and 260 °C")
        values = [start - 5 * i for i in range(5)]
    else:
        values = [i / 200 for i in range(11)]
    return [
        {
            "name": f"{kind}_{i}",
            "flow": v,
            "ratio": 1,
            "label": f"{v} °C" if kind == "temperature" else f"K {v:.3f}",
        }
        for i, v in enumerate(values)
    ]


def model(kind, work, executable, env):
    # The first millimetre anchors a tower of five 10 mm bridge and stringing tests.
    tower = """
    translate([-24,-7,0]) cube([48,14,1]);
    for(i=[0:4]) translate([0,0,1+10*i]) {
        translate([-22,-5,-0.1]) cube([9,10,10.1]);
        translate([6,-5,-0.1]) cube([7,10,10.1]);
        translate([-21,-5,8.4]) cube([33,10,1.6]);
        translate([19,0,-0.1]) cylinder(h=10.1, r=1.6, $fn=24);
        translate([-13,-4,0]) rotate([90,0,0])
            linear_extrude(height=1) polygon([[0,0],[4,8.5],[-0.2,8.5],[-0.2,0]]);
    }
    """
    lines = """
    for(i=[0:10]) translate([-55,i*5-25.225,0]) cube([110,0.45,0.2]);
    """
    src = work / "pattern.scad"
    src.write_text(tower if kind == "temperature" else lines)
    dst = work / "pattern.stl"
    subprocess.run(
        [executable, "-o", str(dst), "--export-format", "binstl", str(src)],
        check=True,
        capture_output=True,
        timeout=60,
        env=env,
    )
    return dst


def patch_tower(text, blocks):
    found = set()

    def step(match):
        z = float(match[1])
        for i in range(5):
            if abs(z - (1.2 + 10 * i)) < 0.001:
                if i in found:
                    raise ValueError("Repeated tower section")
                found.add(i)
                return match[0] + f"M104 S{blocks[i]['flow']} ; tower section {i + 1}\n"
        return match[0]

    result = re.sub(
        r"^;\s?(?:Z_HEIGHT|Z):\s*([\d.]+)[ \t]*\r?\n", step, text, flags=re.MULTILINE
    )
    if len(found) != 5:
        raise ValueError("Missing tower layer markers. Use a standard 0.20 mm process.")
    return result


def patch_lines(text, blocks, cap, reset):
    # Only split the slicer's own 110 mm straight extrusions. Keep the exact
    # filament total, travels, retractions, startup, bed checks and shutdown.
    if not re.search(r"^; use_relative_e_distances = 1\s*$", text, re.MULTILINE):
        raise ValueError("Pressure lines require relative extrusion")
    lines = text.splitlines(keepends=True)
    rows = []
    x = y = speed = None
    layers = 0
    for n, line in enumerate(lines):
        if re.match(r"^;\s?(CHANGE_LAYER|LAYER_CHANGE)\s*$", line):
            layers += 1
        if not layers or not re.match(r"^G[01] ", line):
            continue
        args = {
            k: float(v)
            for k, v in re.findall(r"([XYEF])(-?[\d.]+)", line.split(";")[0])
        }
        nx, ny = args.get("X", x), args.get("Y", y)
        speed = args.get("F", speed)
        if (
            x is not None
            and y is not None
            and abs(nx - x) > 105
            and abs(nx - x) < 111
            and abs(ny - y) < 0.01
            and 2 < args.get("E", 0) < 6
            and speed
        ):
            rows.append((y, n, x, nx, args["E"], speed))
        x, y = nx, ny
    rows.sort()
    if (
        layers != 1
        or len(rows) != 11
        or any(abs(b[0] - a[0] - 5) > 0.1 for a, b in itertools.pairwise(rows))
    ):
        raise ValueError(
            f"Expected 11 single pressure lines, found {len(rows)}. Use a standard 0.20 mm process."
        )
    if not 0 <= reset <= 0.2 or not math.isfinite(cap) or cap < 4:
        raise ValueError(
            "Check the preset's pressure advance and volumetric speed limits"
        )
    for (y, n, x, nx, e, speed), block in zip(rows, blocks):
        fast = min(100, int(cap * 0.95 * abs(nx - x) / (math.pi * 0.875**2 * e)))
        if fast < 35:
            raise ValueError("Volumetric limit too low for the line test")
        k = block["flow"]
        lines[n] = (
            f"M400\nM900 K{k:.3f} L1000 M10 ; pressure line\n"
            f"G1 X{x + (nx - x) * 0.25:.4f} Y{y:g} E{e * 0.25:.7f} F1200\n"
            f"G1 X{x + (nx - x) * 0.75:.4f} E{e * 0.5:.7f} F{fast * 60}\n"
            f"G1 X{nx:g} E{e * 0.25:.7f} F1200\nG1 F{speed:g}\n"
        )
    lines[max(row[1] for row in rows)] += (
        f"M400\nM900 K{reset:g} L1000 M10 ; preset pressure\n"
    )
    return "".join(lines)


def finish(path, kind, blocks, cap, reset):
    member = "Metadata/plate_1.gcode"
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(tmp, "w") as out:
        text = src.read(member).decode("utf-8")
        patched = (
            patch_tower(text, blocks)
            if kind == "temperature"
            else patch_lines(text, blocks, cap, reset)
        )
        payload = patched.encode("utf-8")
        changes = {
            member: payload,
            member + ".md5": hashlib.md5(payload).hexdigest().upper().encode(),
        }
        for item in src.infolist():
            out.writestr(
                item,
                changes[item.filename] if item.filename in changes else src.read(item),
            )
        if member + ".md5" not in src.namelist():
            out.writestr(member + ".md5", changes[member + ".md5"])
    tmp.replace(path)
