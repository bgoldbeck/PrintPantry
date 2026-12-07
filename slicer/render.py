"""Render parametric models (OpenSCAD, FreeCAD) to STL for the library.

Jobs run on the slicer service's single worker, so a render never runs next
to a slice (the NAS has little free memory). Output goes next to the source:
into <model folder>/generated/ when the source sits in a model folder, else
beside it. Names: "<source> - <variant>.stl", and for files with several
parts "<source> - <variant> - <part>.stl" (plus "<source> - <variant>.3mf"
holding every part in one multi-colour object, when asked). FreeCAD parts are
its visible solids; an OpenSCAD file lists its parts in a
"// PrintPantry parts: A, B" comment and draws the one named in `part`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

import fonts

log = logging.getLogger("slicer.render")

OPENSCAD = os.environ.get("OPENSCAD_BIN", "/opt/openscad/AppRun")
FREECAD = os.environ.get("FREECAD_BIN", "/opt/freecad/usr/bin/freecadcmd")
TIMEOUT = int(os.environ.get("RENDER_TIMEOUT", "1200"))
HERE = Path(__file__).resolve().parent
OUT_DIR = "generated"
TYPE_DIRS = {"stl", "stls", "3mf", "3mfs", "gcode", "gcodes", "sliced", "prints", "print files",
             "files", "models", "model", "project", "projects", "source", "sources"}
LOG_KEEP = 20000

_versions: dict[str, str] = {}
_vlock = threading.Lock()


def _version(kind: str) -> str:
    """Tool version, or "" when it isn't installed. Asked once."""
    with _vlock:
        if kind in _versions:
            return _versions[kind]
        v = ""
        try:
            if kind == "openscad" and os.path.exists(OPENSCAD):
                p = subprocess.run([OPENSCAD, "--version"], capture_output=True, text=True, timeout=60, env=tool_env())
                v = (p.stdout + p.stderr).strip().splitlines()[-1].replace("OpenSCAD version", "").strip()
            elif kind == "freecad" and os.path.exists(FREECAD):
                p = subprocess.run([FREECAD, "-c", "import FreeCAD;print('V='+'.'.join(FreeCAD.Version()[:3]))"],
                                   capture_output=True, text=True, timeout=120, env=tool_env())
                m = re.search(r"V=(\S+)", p.stdout)
                v = m.group(1) if m else ""
        except (OSError, subprocess.SubprocessError, IndexError) as exc:
            log.warning("%s check failed: %s", kind, exc)
            v = ""
        if v:
            _versions[kind] = v  # a failed check is retried next time
        else:
            log.warning("%s is not usable here (%s)", kind, OPENSCAD if kind == "openscad" else FREECAD)
        return v


def tools() -> dict:
    return {"openscad": _version("openscad"), "freecad": _version("freecad"), "fonts": fonts.names()}


def tool_env() -> dict:
    env = dict(os.environ)
    env.setdefault("HOME", tempfile.gettempdir())
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PP_SLICER_DIR"] = str(HERE)
    conf = HERE / "fonts.conf"
    if conf.is_file():
        env["FONTCONFIG_FILE"] = str(conf)
    lib = Path(os.environ.get("PP_CONFIG", "/config")) / "openscad"
    env["OPENSCADPATH"] = str(lib)
    return env


def scad_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(scad_literal(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def out_folder(library: Path, relpath: str) -> Path:
    src = library / relpath
    parts = [p for p in Path(relpath).parts[:-1] if p.lower() not in TYPE_DIRS]
    return src.parent / OUT_DIR if len(parts) >= 2 else src.parent


def clean_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip(" .") or "part"


def _stem(name: str) -> str:
    return re.sub(r"\.(scad|fcstd)$", "", name, flags=re.IGNORECASE)


def run(job, library: Path, work_root: Path) -> None:
    """Fill job.outputs (library-relative paths), job.warnings, job.message."""
    r = job.render
    src = (library / job.path).resolve()
    if not src.is_file():
        raise RuntimeError(f"{job.path} is gone; rescan the library")
    if r["kind"] == "scad" and not _version("openscad"):
        raise RuntimeError("OpenSCAD isn't installed in the slicer container; rebuild it")
    if r["kind"] == "fcstd" and not _version("freecad"):
        raise RuntimeError("FreeCAD isn't installed in the slicer container; rebuild it")
    stem = _stem(src.name)
    variant = clean_name(r.get("variant") or "custom")
    work_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{job.id}-", dir=work_root))
    try:
        out = work / "out"
        out.mkdir()
        if r["kind"] == "scad" and (r.get("parts") or r.get("combine")):
            files = _run_scad_parts(job, src, work, out, stem, variant)
        elif r["kind"] == "scad":
            files = _run_scad(job, src, out, f"{stem} - {variant}.stl")
        else:
            files = _run_freecad(job, src, work, out, stem, variant)
        job.outputs = publish(library, job.path, files)
        job.message = "Made " + ", ".join(Path(o).name for o in job.outputs)
        if r.get("replace", True):
            gone = remove_earlier(library, job.path, stem, job.outputs)
            if gone:
                job.message += f"; removed {len(gone)} earlier file{'s' if len(gone) != 1 else ''}"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _stream(job, args, cwd: Path, env: dict, on_line) -> int:
    """Run a tool, feeding each output line to on_line; enforce the timeout."""
    proc = subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", bufsize=1)
    killed = threading.Event()

    def kill():
        killed.set()
        proc.kill()

    timer = threading.Timer(TIMEOUT, kill)
    timer.start()
    try:
        for line in proc.stdout:
            job.log = (job.log + line)[-LOG_KEEP:]
            on_line(line.rstrip("\n"))
        code = proc.wait()
    finally:
        timer.cancel()
    if killed.is_set():
        raise RuntimeError(f"Gave up after {TIMEOUT // 60} minutes")
    if code < 0:
        raise RuntimeError(f"The renderer crashed (signal {-code}; out of memory?)")
    return code


SCAD_STEPS = (("Parsing", "Reading the design"), ("Compiling", "Building the design"),
              ("Rendering", "Rendering the solid"), ("Manifold", "Rendering the solid"),
              ("CGAL", "Rendering the solid"), ("Simple:", "Checking the result"))


def _run_scad(job, src: Path, out: Path, name: str, part: str | None = None) -> list[Path]:
    target = out / "model.stl"
    args = [OPENSCAD, "-o", str(target), "--export-format", "binstl"]
    year = re.match(r"(\d{4})", _version("openscad"))
    if year and int(year.group(1)) >= 2024:
        args += ["--backend", "manifold"]  # much faster than the old CGAL renderer
    for k, v in job.render.get("values", {}).items():
        args += ["-D", f"{k}={scad_literal(v)}"]
    if part is not None:
        args += ["-D", f"part={scad_literal(part)}"]
    args.append(str(src))
    job.message = "Starting OpenSCAD"
    errors: list[str] = []

    def line(text: str):
        for key, msg in SCAD_STEPS:
            if key in text:
                job.message = msg
        if text.startswith(("ERROR", "WARNING")):
            (errors if text.startswith("ERROR") else job.warnings).append(text[:300])

    code = _stream(job, args, src.parent, tool_env(), line)
    if code != 0 or not target.is_file() or target.stat().st_size < 100:
        msg = errors[0] if errors else "see the log"
        if "Current top level object is empty" in job.log:
            msg = "the design came out empty with these values"
        raise RuntimeError(f"OpenSCAD failed: {msg}" + (f" (part {part})" if part else ""))
    final = out / name
    target.rename(final)
    return [final]


def part_names(r: dict, stem: str, variant: str) -> tuple[dict, bool]:
    """STL name of each part saved on its own; whether there is a combined object."""
    parts = list(r.get("parts") or [])
    together = len(r.get("combine") or []) > 1
    names = {}
    for p in parts:
        label = clean_name(str(r.get("labels", {}).get(p, p)))
        # "<stem> - <variant>.stl" belongs to the combined object when there is one
        names[p] = f"{stem} - {variant}.stl" if len(parts) == 1 and not together else f"{stem} - {variant} - {label}.stl"
    return names, together


def _run_scad_parts(job, src: Path, work: Path, out: Path, stem: str, variant: str) -> list[Path]:
    """One OpenSCAD run per part (-D part="<name>"), then the same outputs as
    a FreeCAD file: an STL per part asked for, and the combined parts as one
    STL plus a same-named multi-colour 3MF (part N on filament N)."""
    r = job.render
    parts = list(r.get("parts") or [])
    combine = list(r.get("combine") or [])
    names, together = part_names(r, stem, variant)
    scratch = work / "parts"
    scratch.mkdir()
    made: dict[str, Path] = {}
    for i, p in enumerate(dict.fromkeys(parts + combine)):
        job.message = f"Rendering {p}"
        made[p] = _run_scad(job, src, scratch, f"part{i}.stl", part=p)[0]
    files = []
    if together:
        label = {p: str(r.get("labels", {}).get(p, p)) for p in combine}
        meshes = [(label[p], read_stl_tris(made[p])) for p in combine]
        stl = out / f"{stem} - {variant}.stl"
        write_stl(stl, [t for _, t in meshes])
        write_3mf(out / f"{stem} - {variant}.3mf", f"{stem} - {variant}", meshes)
        files += [stl, out / f"{stem} - {variant}.3mf"]
    for p in parts:
        dst = out / names[p]
        shutil.copyfile(made[p], dst)
        files.append(dst)
    return files


# ---------------------------------------------------------------- meshes

def read_stl_tris(path: Path) -> list[tuple]:
    """Triangles of a binary STL (OpenSCAD's binstl) as 9-float tuples."""
    data = path.read_bytes()
    n = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else 0
    if 84 + n * 50 != len(data):
        raise RuntimeError(f"{path.name} is not a binary STL")
    return [struct.unpack_from("<9f", data, 84 + i * 50 + 12) for i in range(n)]


def write_stl(path: Path, meshes: list[list[tuple]]) -> None:
    tris = [t for m in meshes for t in m]
    with open(path, "wb") as fh:
        fh.write(b"Print Pantry".ljust(80, b" "))
        fh.write(struct.pack("<I", len(tris)))
        for t in tris:
            fh.write(struct.pack("<3f", 0, 0, 0) + struct.pack("<9f", *t) + b"\0\0")


def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def write_3mf(path: Path, title: str, meshes: list[tuple[str, list[tuple]]]) -> None:
    """One object made of parts; part i prints with filament i (1-based), the
    same layout fc_export.py writes for FreeCAD. Centred, lowest point on the plate."""
    pts = [t[k:k + 3] for _, m in meshes for t in m for k in (0, 3, 6)]
    lo = [min(p[i] for p in pts) for i in range(3)]
    hi = [max(p[i] for p in pts) for i in range(3)]
    shift = (-(lo[0] + hi[0]) / 2, -(lo[1] + hi[1]) / 2, -lo[2])
    resources, comps, cfg = [], [], []
    for i, (label, tris) in enumerate(meshes, start=1):
        index: dict = {}
        verts, faces = [], []
        for t in tris:
            ids = []
            for k in (0, 3, 6):
                key = (round(t[k] + shift[0], 4), round(t[k + 1] + shift[1], 4), round(t[k + 2] + shift[2], 4))
                if key not in index:
                    index[key] = len(verts)
                    verts.append(key)
                ids.append(index[key])
            if len(set(ids)) == 3:
                faces.append(ids)
        body = "".join('    <vertex x="%.4f" y="%.4f" z="%.4f"/>\n' % v for v in verts)
        tri = "".join('    <triangle v1="%d" v2="%d" v3="%d"/>\n' % tuple(f) for f in faces)
        resources.append(' <object id="%d" name="%s" type="model">\n  <mesh>\n   <vertices>\n%s   </vertices>\n'
                         '   <triangles>\n%s   </triangles>\n  </mesh>\n </object>\n' % (i, _esc(label), body, tri))
        comps.append('   <component objectid="%d"/>\n' % i)
        cfg.append('  <part id="%d" subtype="normal_part">\n   <metadata key="name" value="%s"/>\n'
                   '   <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
                   '   <metadata key="extruder" value="%d"/>\n  </part>\n' % (i, _esc(label), i))
    oid = len(meshes) + 1
    resources.append(' <object id="%d" name="%s" type="model">\n  <components>\n%s  </components>\n </object>\n'
                     % (oid, _esc(title), "".join(comps)))
    model = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
             ' <metadata name="Title">%s</metadata>\n<resources>\n%s</resources>\n<build>\n'
             '  <item objectid="%d" transform="1 0 0 0 1 0 0 0 1 128 128 0" printable="1"/>\n</build>\n</model>\n'
             % (_esc(title), "".join(resources), oid))
    config = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>\n <object id="%d">\n'
              '  <metadata key="name" value="%s"/>\n  <metadata key="extruder" value="1"/>\n%s </object>\n</config>\n'
              % (oid, _esc(title), "".join(cfg)))
    types = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
             ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
             ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
             ' <Default Extension="config" ContentType="text/xml"/>\n</Types>\n')
    rels = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>\n')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config", config)


def _run_freecad(job, src: Path, work: Path, out: Path, stem: str, variant: str) -> list[Path]:
    r = job.render
    parts = list(r.get("parts") or [])  # each saved as an STL
    combine = list(r.get("combine") or [])  # together as one object, part N on filament N
    names, together = part_names(r, stem, variant)
    # The combined object comes out as an STL (all parts, for the 3D view) plus a
    # same-named 3MF that keeps the parts apart, so the 3MF is that STL's
    # editable source and slicing it offers a colour per part.
    spec = {"src": str(src), "out_dir": str(out), "values": r.get("values", {}), "cells": r.get("cells", {}),
            "parts": parts, "names": names, "tolerance": 0.02, "combine": combine,
            "combine_name": f"{stem} - {variant}.3mf" if together else "",
            "combine_stl": f"{stem} - {variant}.stl" if together else ""}
    spec_file = work / "job.json"
    spec_file.write_text(json.dumps(spec), "utf-8")
    env = tool_env()
    env["PP_RENDER_JOB"] = str(spec_file)
    result: dict = {}
    error = ""
    job.message = "Starting FreeCAD"

    def line(text: str):
        nonlocal result, error
        if not text.startswith("PP:"):
            return
        kind, _, rest = text[3:].partition(" ")
        if kind == "STEP":
            job.message = rest
        elif kind == "RESULT":
            result = json.loads(rest)
        elif kind == "ERROR":
            error = rest

    # A copy, so FreeCAD never writes into the library's own file.
    local = work / src.name
    shutil.copyfile(src, local)
    spec["src"] = str(local)
    spec_file.write_text(json.dumps(spec), "utf-8")
    _stream(job, [FREECAD, str(HERE / "fc_export.py")], work, env, line)
    if error or not result:
        raise RuntimeError(f"FreeCAD failed: {error or 'see the log'}")
    job.warnings += list(dict.fromkeys(result.get("warnings", [])))
    return [Path(p) for p in result.get("outputs", [])]


def remove_earlier(library: Path, relpath: str, stem: str, keep: list[str]) -> list[str]:
    """Delete what earlier renders of this source made (other variants, parts
    no longer exported) and what was sliced from them, so a new render
    replaces the old one instead of piling up. Only files named
    "<source> - ..." in the output folder and its sliced/ folder."""
    dest = out_folder(library, relpath)
    keep_names = {Path(k).name for k in keep}
    prefix = f"{stem} - ".lower()
    gone = []
    for folder, exts in ((dest, (".stl", ".3mf")), (dest / "sliced", (".gcode", ".3mf"))):
        if not folder.is_dir():
            continue
        for f in folder.iterdir():
            n = f.name.lower()
            if f.is_file() and n.startswith(prefix) and n.endswith(exts) and f.name not in keep_names:
                # Sliced files of the new outputs are outdated too: their geometry changed.
                try:
                    f.unlink()
                    gone.append(f.relative_to(library).as_posix())
                except OSError as exc:
                    log.warning("couldn't remove %s: %s", f, exc)
    return gone


def publish(library: Path, relpath: str, files: list[Path]) -> list[str]:
    dest = out_folder(library, relpath)
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files:
        target = dest / f.name
        tmp = target.with_name(".pp-" + target.name)
        shutil.copyfile(f, tmp)
        tmp.replace(target)
        out.append(target.relative_to(library).as_posix())
    return out
