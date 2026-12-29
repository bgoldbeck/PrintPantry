from array import array
import re
"""Per-object filaments: listing a 3MF's objects / an STL's bodies, writing the
chosen toolheads into the 3MF the slicer reads, and the routes around it."""

import struct
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "slicer"))

import objects as O  # noqa: E402
import service  # noqa: E402


def cube(x=0.0, y=0.0, z=0.0, s=10.0):
    """12 triangles of a cube at (x, y, z)."""
    v = [(x + dx * s, y + dy * s, z + dz * s) for dx in (0, 1) for dy in (0, 1) for dz in (0, 1)]
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    return [[v[a], v[b], v[c]] for a, b, c in faces]


def write_stl(path: Path, tris) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(80) + struct.pack("<I", len(tris))
    for t in tris:
        data += struct.pack("<3f", 0, 0, 0)
        for p in t:
            data += struct.pack("<3f", *p)
        data += b"\0\0"
    path.write_bytes(bytes(data))
    return path


def bambu_3mf(path: Path, parts_per_object=(1, 2), painted=False) -> Path:
    """Bambu-style project: objects in a sub-model file, config with parts and plates."""
    path.parent.mkdir(parents=True, exist_ok=True)
    sub, top, cfg, items = [], [], [], []
    pid = 1
    oid = 100
    for o, nparts in enumerate(parts_per_object):
        comps, parts = [], []
        for k in range(nparts):
            tris = cube(x=o * 30 + k * 12)
            verts = [p for t in tris for p in t]
            paint = ' paint_color="4"' if painted and o == 0 else ""
            sub.append(f'<object id="{pid}" type="model"><mesh><vertices>'
                       + "".join(f'<vertex x="{a}" y="{b}" z="{c}"/>' for a, b, c in verts)
                       + "</vertices><triangles>"
                       + "".join(f'<triangle v1="{i*3}" v2="{i*3+1}" v3="{i*3+2}"{paint}/>' for i in range(len(tris)))
                       + "</triangles></mesh></object>")
            comps.append(f'<component p:path="/3D/Objects/object_1.model" objectid="{pid}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>')
            parts.append(f'<part id="{pid}" subtype="normal_part"><metadata key="name" value="P{pid}"/>'
                         f'<metadata key="extruder" value="{k + 1}"/></part>')
            pid += 1
        top.append(f'<object id="{oid}" type="model"><components>{"".join(comps)}</components></object>')
        cfg.append(f'<object id="{oid}"><metadata key="name" value="Obj{o}"/><metadata key="extruder" value="1"/>{"".join(parts)}</object>')
        items.append(f'<item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 100 100 0" printable="1"/>')
        oid += 1
    ns = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
          'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"')
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", f'<model {ns}><resources>{"".join(top)}</resources><build>{"".join(items)}</build></model>')
        zf.writestr("3D/Objects/object_1.model", f'<model {ns}><resources>{"".join(sub)}</resources></model>')
        zf.writestr("Metadata/model_settings.config",
                    f'<config>{"".join(cfg)}<plate><metadata key="plater_id" value="1"/>'
                    '<model_instance><metadata key="object_id" value="101"/></model_instance></plate></config>')
    return path


def test_3mf_objects_and_parts(tmp_path):
    items = O.threemf_items(bambu_3mf(tmp_path / "a.3mf"), with_mesh=True)
    assert [i.key for i in items] == ["o100", "o101:2", "o101:3"]
    assert [i.extruder for i in items] == [1, 1, 2]
    assert items[0].name == "Obj0" and items[1].name == "Obj1 · P2"
    assert items[0].triangles == 12 and items[0].size == pytest.approx([10, 10, 10])
    assert items[1].plate == 1
    lo, _ = O.bbox(items[0].tris)
    assert lo == pytest.approx([100, 100, 0])  # build item transform applied


def test_painted_objects_are_flagged(tmp_path):
    items = O.threemf_items(bambu_3mf(tmp_path / "a.3mf", painted=True))
    assert all(i.painted for i in items)  # same sub-model file


def config_of(path: Path) -> ET.Element:
    with zipfile.ZipFile(path) as zf:
        return ET.fromstring(zf.read(O.MODEL_SETTINGS))


def extruders(root):
    out = {}
    for o in root.findall("object"):
        out[o.get("id")] = O._meta(o, "extruder")
        for p in o.findall("part"):
            out[o.get("id") + ":" + p.get("id")] = O._meta(p, "extruder")
    return out


def test_assign_writes_object_and_part_extruders(tmp_path):
    src = bambu_3mf(tmp_path / "a.3mf")
    dst = tmp_path / "b.3mf"
    O.assign_3mf(src, dst, {"o100": 3, "o101:3": 4})
    ex = extruders(config_of(dst))
    assert ex["100"] == "3" and ex["100:1"] == "3"  # the part follows its object
    assert ex["101:2"] == "1" and ex["101:3"] == "4"
    assert [i.extruder for i in O.threemf_items(dst)] == [3, 1, 4]
    with zipfile.ZipFile(dst) as zf:  # everything else is kept
        assert "3D/Objects/object_1.model" in zf.namelist()


def test_assign_on_a_plain_3mf_creates_settings(tmp_path):
    src = tmp_path / "plain.3mf"
    tris = cube()
    with zipfile.ZipFile(src, "w") as zf:
        verts = [p for t in tris for p in t]
        zf.writestr("3D/3dmodel.model",
                    '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
                    '<object id="1" type="model"><mesh><vertices>'
                    + "".join(f'<vertex x="{a}" y="{b}" z="{c}"/>' for a, b, c in verts)
                    + "</vertices><triangles>"
                    + "".join(f'<triangle v1="{i*3}" v2="{i*3+1}" v3="{i*3+2}"/>' for i in range(12))
                    + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>')
    assert [i.key for i in O.threemf_items(src)] == ["o1"]
    O.assign_3mf(src, tmp_path / "out.3mf", {"o1": 2})
    assert extruders(config_of(tmp_path / "out.3mf")) == {"1": "2"}


def test_stl_bodies_are_split(tmp_path):
    p = write_stl(tmp_path / "two.stl", cube() + cube(x=20, s=5))
    items = O.stl_items([p])
    assert [i.key for i in items] == ["f0b0", "f0b1"]
    assert [i.name for i in items] == ["Body 1", "Body 2"]
    assert [i.extruder for i in items] == [1, 2]
    assert items[1].size == pytest.approx([5, 5, 5])


def test_ascii_stl(tmp_path):
    p = tmp_path / "a.stl"
    lines = ["solid a"]
    for t in cube():
        lines += ["facet normal 0 0 0", "outer loop"] + [f"vertex {a} {b} {c}" for a, b, c in t] + ["endloop", "endfacet"]
    p.write_text("\n".join(lines + ["endsolid a"]))
    assert len(O.read_stl(p)) == 12 * 9


def test_stls_to_3mf_keeps_positions_and_filaments(tmp_path):
    a = write_stl(tmp_path / "base.stl", cube(s=20))
    b = write_stl(tmp_path / "letters.stl", cube(x=5, y=5, z=20, s=2) + cube(x=12, y=5, z=20, s=2))
    # A piece inside another: separate pieces saved on the same spot, not one model.
    assert not O.overlapping([a, write_stl(tmp_path / "in.stl", cube(x=5, y=5, z=5, s=2))])
    assert O.overlapping([a, b])  # letters sit on the base
    assert not O.overlapping([a, write_stl(tmp_path / "far.stl", cube(x=50))])
    out = tmp_path / "out.3mf"
    O.stls_to_3mf([a, b], {"f0": 1, "f1b0": 2, "f1b1": 3}, out, keep_positions=True)
    items = O.threemf_items(out, with_mesh=True)
    assert len(items) == 3 and {i.extruder for i in items} == {1, 2, 3}
    # One object: relative positions kept (letters sit on top of the base).
    assert len({i.key.split(":")[0] for i in items}) == 1
    zs = sorted(O.bbox(i.tris)[0][2] for i in items)
    assert zs == pytest.approx([0, 20, 20])
    O.stls_to_3mf([a, b], {"f0": 1, "f1b0": 2, "f1b1": 2}, out, keep_positions=False)
    keys = [i.key for i in O.threemf_items(out)]
    assert len({k.split(":")[0] for k in keys}) == 2


def test_separate_pieces_centred_on_one_spot_are_not_one_model(tmp_path):
    # A tall box and a flat lid, each saved centred on the origin (like parts
    # split off one 3MF's plates): their boxes overlap, but they're two pieces.
    body = write_stl(tmp_path / "body.stl", cube(x=-20, y=-20, s=40))
    lid = write_stl(tmp_path / "lid.stl", [[(x, y, z * 0.1) for x, y, z in t] for t in cube(x=-15, y=-15, s=30)])
    assert not O.overlapping([body, lid])
    # A stripe set into a slot of its base only touches it: one model.
    base = write_stl(tmp_path / "base.stl", cube(s=10) + cube(x=10, s=10))
    stripe = write_stl(tmp_path / "stripe.stl", cube(x=0, y=10, s=10))
    assert O.overlapping([base, stripe])


def box(x0, y0, z0, x1, y1, z1):
    """12 triangles of a box from (x0, y0, z0) to (x1, y1, z1)."""
    return [[(x0 + px / 10 * (x1 - x0), y0 + py / 10 * (y1 - y0), z0 + pz / 10 * (z1 - z0)) for px, py, pz in t]
            for t in cube()]


def test_thin_plates_saved_across_each_other_are_separate_pieces(tmp_path):
    # Two jig blocks (a 4 mm plate with a tall wedge), each saved at the origin
    # so their plates cross: only a few percent of each is inside the other,
    # and the plates are too thin for a coarse height sample to see.
    a = write_stl(tmp_path / "a.stl", box(-60, -20, 0, 100, 20, 4) + box(-20, -20, 4, 0, 0, 80))
    b = write_stl(tmp_path / "b.stl", box(-20, -60, 0, 20, 90, 4) + box(0, 30, 4, 20, 50, 80))
    assert not O.overlapping([a, b])


def test_mesh_blob_layout(tmp_path):
    p = write_stl(tmp_path / "two.stl", cube() + cube(x=20))
    blob = O.mesh_blob(O.items_for([p]))
    count = struct.unpack_from("<I", blob)[0]
    assert count == 2
    n0 = struct.unpack_from("<I", blob, 4)[0]
    assert n0 == 12
    assert len(blob) == 4 + 2 * (4 + 12 * 36)


# ---------------------------------------------------------------- service

@pytest.fixture()
def lib(monkeypatch, tmp_path):
    library = tmp_path / "library"
    monkeypatch.setattr(service, "LIBRARY", library)
    return library


def test_list_objects_route(lib):
    write_stl(lib / "M" / "a.stl", cube(s=20))
    write_stl(lib / "M" / "b.stl", cube(x=5, y=5, z=20, s=2))  # sits on top
    res = service.list_objects({"paths": ["M/a.stl", "M/b.stl"]})
    assert [i["key"] for i in res["items"]] == ["f0", "f1"]
    assert res["overlapping"] is True
    with pytest.raises(service.BadRequest):
        service.list_objects({"paths": ["../x.stl"]})


def test_submit_takes_assignment(lib, monkeypatch):
    write_stl(lib / "M" / "a.stl", cube())
    write_stl(lib / "M" / "b.stl", cube(x=20))
    monkeypatch.setattr(service, "queue_job", lambda job: job)
    base = {"printer": "u1", "path": "M/a.stl", "machine": "m", "process": "p", "filaments": ["A", "B"]}
    job = service.submit({**base, "extra_paths": ["M/b.stl"], "assign": {"f0": 1, "f1": 2},
                          "colours": ["#ff0000", "nope"], "keep_positions": False})
    assert job.extra_paths == ["M/b.stl"] and job.assign == {"f0": 1, "f1": 2}
    assert job.colours == ["#FF0000", ""] and job.keep_positions is False
    with pytest.raises(service.BadRequest):  # T3 without a third filament
        service.submit({**base, "assign": {"f0": 3}})


def test_project_filaments_grow_for_new_toolheads():
    import project
    cfg = {"filament_colour": ["#FF0000"], "filament_type": ["PLA"], "nozzle_temperature": ["220"],
           "filament_map": ["1"], "flush_volumes_matrix": ["0"], "compatible_printers": ["X"],
           "wall_loops": "2", "printer_extruder_id": ["1"]}
    assert project.pad_filaments(cfg, 3, {"nozzle_temperature", "compatible_printers"}, nozzles=4)
    assert cfg["filament_colour"] == ["#FF0000"] * 3 and cfg["filament_type"] == ["PLA"] * 3
    assert cfg["nozzle_temperature"] == ["220"] * 3
    assert cfg["filament_map"] == ["1", "2", "3"]
    assert cfg["flush_volumes_matrix"] == ["0", "280", "280", "280", "0", "280", "280", "280", "0"]
    assert cfg["compatible_printers"] == ["X"] and cfg["printer_extruder_id"] == ["1"]
    assert not project.pad_filaments(cfg, 2, set())  # already enough


def test_filaments_get_distinct_colours():
    fils = [{"filament_colour": ["#FFFFFF"]}, {"filament_colour": ["#ffffff"]}, {}, {"filament_colour": ["#D02020"]}]
    service.distinct_colours(fils)
    cols = [f["filament_colour"][0] for f in fils]
    assert cols[0] == "#FFFFFF" and cols[1] == "#FEFEFE" and len(set(c.upper() for c in cols)) == 4


def test_rebuild_project_for_more_toolheads(tmp_path):
    src = bambu_3mf(tmp_path / "a.3mf")
    out = tmp_path / "r.3mf"
    O.rebuild_3mf(src, {"o100": 3, "o101:3": 2}, out)
    items = O.threemf_items(out)
    assert len(items) == 3
    assert sorted(i.extruder for i in items) == [1, 2, 3]
    assert {i.name.split(" · ")[0] for i in items} == {"Obj0", "Obj1"}
    with pytest.raises(O.ObjectsError):
        O.rebuild_3mf(bambu_3mf(tmp_path / "p.3mf", painted=True), {"o100": 3}, out)


def test_plate_with_project_extra_stl_and_skips(tmp_path):
    src = bambu_3mf(tmp_path / "a.3mf")
    clip = write_stl(tmp_path / "clip.stl", cube(s=5))
    items = O.items_for([src, clip])
    assert [i.key for i in items] == ["o100", "o101:2", "o101:3", "f1"]
    out = tmp_path / "plate.3mf"
    O.plate_3mf([src, clip], {"o100": 0, "o101:3": 2, "f1": 3}, out)
    got = O.threemf_items(out)
    assert len(got) == 3 and sorted(i.extruder for i in got) == [1, 2, 3]
    with pytest.raises(O.ObjectsError):
        O.plate_3mf([src], {"o100": 0, "o101:2": 0, "o101:3": 0}, out)


def test_submit_skips_and_extras_on_a_project(lib, monkeypatch):
    write_stl(lib / "M" / "clip.stl", cube())
    bambu_3mf(lib / "M" / "a.3mf")
    monkeypatch.setattr(service, "queue_job", lambda job: job)
    base = {"printer": "u1", "path": "M/a.3mf", "machine": "m", "process": "p", "filaments": ["A", "B"]}
    job = service.submit({**base, "extra_paths": ["M/clip.stl"], "assign": {"o100": 0, "f1": 2}})
    assert job.assign == {"o100": 0, "f1": 2} and job.extra_paths == ["M/clip.stl"]
    with pytest.raises(service.BadRequest):
        service.submit({**base, "assign": {"o100": 0}, "mode": "project"})
    # Only zeros in assign: the pieces not named still print, so it's accepted;
    # an empty plate is caught when the plate is built (plate_3mf).
    job = service.submit({**base, "assign": {"o100": 0}})
    assert job.assign == {"o100": 0}


def test_copies_repeat_every_object(tmp_path):
    src = bambu_3mf(tmp_path / "a.3mf")
    out = tmp_path / "c.3mf"
    O.plate_3mf([src], {"o100": 2, "o101:2": 3, "o101:3": 1}, out, copies=3)
    got = O.threemf_items(out)
    # Each copy is its own object with the same filaments (OrcaSlicer drops
    # the settings of extra instances, so the first copy came out different).
    assert len(got) == 9
    assert sorted(i.extruder for i in got) == [1, 1, 1, 2, 2, 2, 3, 3, 3]
    model = lambda: zipfile.ZipFile(out).read("3D/3dmodel.model").decode()
    assert model().count("<item ") == 6
    ids = re.findall(r'<item objectid="(\d+)"', model())
    assert len(set(ids)) == 6  # no shared instances
    stl = write_stl(tmp_path / "s.stl", cube(s=20))
    O.plate_3mf([stl], {"f0": 2}, out, copies=4)
    assert model().count("<item ") == 4
    got = O.threemf_items(out)
    assert len(got) == 4 and {i.extruder for i in got} == {2}


def test_item_box_is_the_footprint(tmp_path):
    write = write_stl(tmp_path / "s.stl", cube(x=5, y=7, s=20))
    item = O.items_for([write])[0].to_json()
    assert item["box"] == [5.0, 7.0, 25.0, 27.0]


def test_submit_copies(lib, monkeypatch):
    write_stl(lib / "M" / "a.stl", cube())
    bambu_3mf(lib / "M" / "p.3mf")
    monkeypatch.setattr(service, "queue_job", lambda job: job)
    base = {"printer": "u1", "path": "M/a.stl", "machine": "m", "process": "p", "filaments": ["A"]}
    assert service.submit({**base, "copies": 6}).copies == 6
    assert service.submit(base).copies == 1
    for bad in (0, 999, "x"):
        with pytest.raises(service.BadRequest):
            service.submit({**base, "copies": bad})
    with pytest.raises(service.BadRequest):  # copies rebuild the project, so presets only
        service.submit({**base, "path": "M/p.3mf", "mode": "project", "copies": 2})
    u1 = service.PRINTERS["u1"]
    assert service.output_name(Path("Clip.stl"), u1, None, 4) == f"Clip x4_{u1.tag}.gcode"


def _sphere(n=200, r=20.0):
    import math
    from array import array
    pts = [[(r * math.sin(math.pi * i / n) * math.cos(2 * math.pi * j / n),
             r * math.sin(math.pi * i / n) * math.sin(2 * math.pi * j / n),
             r * math.cos(math.pi * i / n)) for j in range(n)] for i in range(n + 1)]
    t = array("f")
    for i in range(n):
        for j in range(n):
            a, b, c, d = pts[i][j], pts[i + 1][j], pts[i + 1][(j + 1) % n], pts[i][(j + 1) % n]
            t.extend(a + b + c + a + c + d)
    return t


def test_simplify_keeps_the_shape_within_budget():
    tris = _sphere()
    out = O.simplify(tris, 10_000)
    assert 2_000 < len(out) // 9 <= 10_000
    lo, hi = O.bbox(out)
    assert all(abs(h - 20) < 1.5 for h in hi) and all(abs(v + 20) < 1.5 for v in lo)
    # A closed surface: every edge is shared by two triangles (no see-through slivers).
    edges = {}
    pts = [tuple(out[i:i + 3]) for i in range(0, len(out), 3)]
    for k in range(0, len(pts), 3):
        for a, b in ((pts[k], pts[k + 1]), (pts[k + 1], pts[k + 2]), (pts[k + 2], pts[k])):
            e = (min(a, b), max(a, b))
            edges[e] = edges.get(e, 0) + 1
    assert sum(1 for c in edges.values() if c != 2) < len(edges) * 0.02


def test_simplify_leaves_small_meshes_alone():
    tris = _sphere(20)
    assert O.simplify(tris, 10_000) is tris


def test_mesh_reader_handles_other_attribute_orders():
    raw = (b'<vertices><vertex z="0" y="0" x="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>'
           b'<triangles><triangle v1="0" v2="1" v3="2" paint_color="4"/></triangles>')
    assert list(O._mesh_tris(raw)) == [0, 0, 0, 1, 0, 0, 0, 1, 0]
    fast = raw.replace(b'z="0" y="0" x="0"', b'x="0" y="0" z="0"').replace(b' paint_color="4"', b"")
    assert list(O._mesh_tris(fast, (1, 0, 0, 0, 1, 0, 0, 0, 1, 10, 0, 0))) == [10, 0, 0, 11, 0, 0, 10, 1, 0]


def test_same_stl_twice_is_two_pieces(lib, monkeypatch, tmp_path):
    """Build sets: a part needed twice (e.g. 2 pins) is sent twice, the main file too."""
    pin = write_stl(lib / "M" / "pin.stl", cube(s=4))
    frame = write_stl(lib / "M" / "frame.stl", cube(s=20))
    monkeypatch.setattr(service, "queue_job", lambda job: job)
    base = {"printer": "u1", "path": "M/pin.stl", "machine": "m", "process": "p", "filaments": ["A"]}
    job = service.submit({**base, "extra_paths": ["M/pin.stl", "M/frame.stl"], "keep_positions": False})
    assert job.extra_paths == ["M/pin.stl", "M/frame.stl"]
    out = tmp_path / "set.3mf"
    O.plate_3mf([pin, pin, frame], {}, out, keep_positions=False)
    assert len({i.key.split(":")[0] for i in O.threemf_items(out)}) == 3


def test_text_bits_group_into_details(tmp_path):
    # A stand with embossed letters and tick marks (one pad, same heights):
    # one "Details" piece, not a body per letter, and nothing cycles colours.
    stand = [[(x * 16, y * 60, z * 5.9) for x, y, z in t] for t in [[(p[0] / 10, p[1] / 10, p[2] / 10) for p in t] for t in cube()]]
    bits = []
    for n in range(12):
        bits += [[(x, y, z) for x, y, z in t] for t in
                 [[(p[0] / 10 + 2, p[1] / 5 + 4 * n + 1, p[2] * 0.04 + 5.9) for p in t] for t in cube()]]
    p = write_stl(tmp_path / "label.stl", stand + bits)
    items = O.stl_items([p])
    assert [i.name for i in items] == ["Body 1", "Details (12 bits)"]
    assert [i.extruder for i in items] == [1, 2]
    assert items[1].triangles == 12 * 12
    # The sliced plate gets every bit.
    out = tmp_path / "out.3mf"
    O.stls_to_3mf([p], {"f0b0": 1, "f0b1": 2}, out, keep_positions=True)
    assert sum(i.triangles for i in O.threemf_items(out)) == 13 * 12


def test_separate_parts_stay_bodies(tmp_path):
    # Three similar-size parts are not details.
    p = write_stl(tmp_path / "set.stl", cube() + cube(x=20) + cube(x=40, s=8))
    assert [i.name for i in O.stl_items([p])] == ["Body 1", "Body 2", "Body 3"]


def test_many_bodies_start_on_one_toolhead(tmp_path):
    p = write_stl(tmp_path / "six.stl", sum((cube(x=20 * n) for n in range(6)), []))
    assert {i.extruder for i in O.stl_items([p])} == {1}


def test_clean_scale():
    assert O.clean_scale(None) is None
    assert O.clean_scale([1, 1, 1]) is None
    assert O.clean_scale([1.5, "1.5", 0.5]) == (1.5, 1.5, 0.5)
    for bad in ([1, 1], ["x", 1, 1], [0, 1, 1], [11, 1, 1], "abc"):
        with pytest.raises(O.ScaleError):
            O.clean_scale(bad)


def test_plate_scales_every_piece(tmp_path):
    stl = write_stl(tmp_path / "s.stl", cube(s=20))
    out = tmp_path / "c.3mf"
    O.plate_3mf([stl], {}, out, scale=(1.5, 1.0, 0.5))
    assert O.threemf_items(out)[0].size == pytest.approx([30, 20, 10])
    src = bambu_3mf(tmp_path / "a.3mf")
    O.plate_3mf([src], {"o100": 1}, out, scale=(2, 2, 2))
    assert [i.size for i in O.threemf_items(out)][0] == pytest.approx([20, 20, 20])


def test_scale_3mf_scales_objects_where_they_stand(tmp_path):
    src = bambu_3mf(tmp_path / "a.3mf")
    before = {i.key: i for i in O.threemf_items(src, with_mesh=True)}
    assert O.scale_3mf(src, (2.0, 1.0, 3.0)) == 2
    after = {i.key: i for i in O.threemf_items(src, with_mesh=True)}
    assert after["o100"].size == pytest.approx([20, 10, 30])
    for key in after:
        (lo0, hi0), (lo1, hi1) = O.bbox(before[key].tris), O.bbox(after[key].tris)
        if key == "o100":  # centre of its footprint stays, bottom stays on the bed
            assert (lo1[0] + hi1[0]) / 2 == pytest.approx((lo0[0] + hi0[0]) / 2)
            assert (lo1[1] + hi1[1]) / 2 == pytest.approx((lo0[1] + hi0[1]) / 2)
            assert lo1[2] == pytest.approx(lo0[2])
    # the rest of the project is untouched
    with zipfile.ZipFile(src) as zf:
        assert "Metadata/model_settings.config" in zf.namelist()
        assert zf.read("3D/3dmodel.model").count(b"<item ") == 2


def test_submit_scale(lib, monkeypatch):
    write_stl(lib / "M" / "a.stl", cube())
    monkeypatch.setattr(service, "queue_job", lambda job: job)
    base = {"printer": "u1", "path": "M/a.stl", "machine": "m", "process": "p", "filaments": ["A"]}
    assert service.submit({**base, "scale": [1.5, 1.5, 1.5]}).scale == (1.5, 1.5, 1.5)
    assert service.submit({**base, "scale": [1, 1, 1]}).scale is None
    with pytest.raises(service.BadRequest):
        service.submit({**base, "scale": [0, 1, 1]})
    u1 = service.PRINTERS["u1"]
    assert service.output_name(Path("Clip.stl"), u1, None, 1, (1.5, 1.5, 1.5)) == f"Clip 150%_{u1.tag}.gcode"
    assert service.output_name(Path("Clip.stl"), u1, None, 2, (2, 1, 1)) == f"Clip 200x100x100% x2_{u1.tag}.gcode"


def test_customize_stl_is_one_piece(tmp_path):
    # Letters of a sign made by Customize: one piece, not a body per letter.
    gen = tmp_path / "generated"
    gen.mkdir()
    letters = sum((cube(x=20 * n) for n in range(6)), [])
    p = write_stl(gen / "ShelfSign - custom - SignWhite.stl", letters)
    items = O.stl_items([p])
    assert [i.name for i in items] == ["ShelfSign - custom - SignWhite"]
    assert items[0].triangles == 6 * 12
    # Beside its source file counts too; an unrelated STL still splits.
    (tmp_path / "ShelfSign.FCStd").write_bytes(b"")
    beside = write_stl(tmp_path / "ShelfSign - big - SignWhite.stl", letters)
    assert len(O.stl_items([beside])) == 1
    other = write_stl(tmp_path / "set.stl", letters)
    assert len(O.stl_items([other])) == 6


def test_part_name_drops_repeated_object_name(tmp_path):
    p = bambu_3mf(tmp_path / "a.3mf")
    # Rename parts "P2"/"P3" to repeat the object name, as generated coaster files do.
    with zipfile.ZipFile(p) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    cfg = files["Metadata/model_settings.config"].decode()
    files["Metadata/model_settings.config"] = cfg.replace('value="P2"', 'value="Obj1 - White"').replace('value="P3"', 'value="Obj1"').encode()
    with zipfile.ZipFile(p, "w") as zf:
        for n, b in files.items():
            zf.writestr(n, b)
    names = [i.name for i in O.threemf_items(p)]
    assert names[1:] == ["Obj1 · White", "Obj1 · Obj1"]


def test_clash_share_measures_how_much_is_shared():
    big = array("f", [v for t in cube() for p in t for v in p])
    half = array("f", [v for t in cube(x=5) for p in t for v in p])
    assert abs(O.clash_share(big, half) - 0.5) < 0.05
    assert O.clash_share(big, big) > 0.95
