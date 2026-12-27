import json
import struct
from itertools import chain
import zipfile

import pytest

from app import toolpath

GCODE = """; printable_area = 0x0,270x0,270x270,0x270
G90
M83
T0
G1 Z0.2
G1 X10 Y10
G1 X20 Y10 E1
G1 X20 Y20 E1
T1
G1 X30 Y30
G3 X40 Y30 I5 J0 E1
G1 X50 Y50
"""


def test_toolpath_splits_by_tool(tmp_path):
    p = tmp_path / "a.gcode"
    p.write_text(GCODE)
    bed, segs = toolpath.parse(p)
    assert bed == (0, 0, 270, 270)
    assert list(segs[0]) == pytest.approx([10, 10, 0.2, 20, 10, 0.2, 20, 10, 0.2, 20, 20, 0.2])
    assert len(segs[1]) // 6 > 3  # arc is broken into pieces
    data = toolpath.encode(p)
    assert data[:4] == b"PPTP"
    assert struct.unpack_from("<4fI", data, 4) == (0, 0, 270, 270, 2)


def test_bambu_ams_loads_and_macros(tmp_path):
    p = tmp_path / "b.gcode"
    p.write_text("G90\nM83\nM620 S2A\nT2\nM621 S2A\nT1000\nG1 Z0.2\nG1 X10 Y10\nG1 X20 Y10 E1\n"
                 "M620 S3A\nT3\nM621 S3A\nG1 X30 Y30 E1\nM620 S255\nT255\n")
    _, segs = toolpath.parse(p)
    assert set(segs) == {2, 3}


def unpack_detailed(data):
    assert data.startswith(b"PPTP")
    *bed, tool_count = struct.unpack_from("<4fI", data, 4)
    offset = 24
    tools = {}
    for _ in range(tool_count):
        tool, count = struct.unpack_from("<II", data, offset)
        offset += 8
        size = count * 12
        tools[tool] = list(struct.iter_unpack("<6h", data[offset:offset + size]))
        offset += size
    assert data[offset:offset + 4] == b"LYRS"
    layer_count, = struct.unpack_from("<I", data, offset + 4)
    offset += 8
    heights = struct.unpack_from(f"<{layer_count}f", data, offset)
    offset += layer_count * 4
    segment_count = sum(len(segments) for segments in tools.values())
    layers = struct.unpack_from(f"<{segment_count}I", data, offset)
    offset += segment_count * 4
    assert data[offset:offset + 4] == b"SEQS"
    sequence = struct.unpack_from(f"<{segment_count}I", data, offset + 4)
    offset += 4 + segment_count * 4
    assert data[offset:offset + 4] == b"TYPE"
    type_size, = struct.unpack_from("<I", data, offset + 4)
    offset += 8
    entries = json.loads(data[offset:offset + type_size])
    offset += type_size
    names = [entries[index]["name"] for index in data[offset:offset + segment_count]]
    offset += segment_count
    assert data[offset:offset + 4] == b"DIMS"
    sizes = list(struct.iter_unpack("<BB", data[offset + 4:]))
    assert len(sizes) == segment_count
    return bed, tools, heights, layers, sequence, names, sizes, entries


def test_detailed_keeps_fuzzy_skin_turns_and_interleaved_filaments(tmp_path):
    p = tmp_path / "fuzzy.gcode"
    p.write_text(
        "; FEATURE: Custom\n"
        "G1 X4 Y4 E1\n"
        "; CHANGE_LAYER\n"
        "; Z_HEIGHT: 0.22\n"
        "; layer num/total_layer_count: 1/2\n"
        "; FEATURE: Outer wall\n"
        "M620 S2A\n"
        "T1000\n"
        "G1 X10 Y10 Z0.22\n"
        "G1 X10.1 Y10.2 E0.01\n"
        "G1 X10.2 Y9.8 E0.01\n"
        "T0\n"
        "G1 X11 Y10 E0.01\n"
        "G1 Z0.42\n"
        "G1 Z0.22\n"
        "G1 X12 Y10 E0.01\n"
        ";LAYER_CHANGE\n"
        ";Z:0.48\n"
        ";TYPE:Custom\n"
        "G1 X15 Y15 E1\n"
        ";TYPE:External perimeter\n"
        "T2\n"
        "G1 X10 Y10 Z0.48\n"
        "G1 X11 Y10 E0.01\n"
        "; bed_shape = 0x0,220x0,220x230,0x230\n"
    )

    bed, tools, heights, layers, sequence, names, _, _ = unpack_detailed(toolpath.detailed(p))
    assert bed == [0, 0, 220, 230]
    assert list(tools) == [0, 2]
    assert [segment for segment, kind in zip(tools[2], names[len(tools[0]):]) if kind == "Outer wall"] == [
        (200, 200, 4, 202, 204, 4),
        (202, 204, 4, 204, 196, 4),
        (200, 200, 10, 220, 200, 10),
    ]
    assert names[:len(tools[0])].count("Outer wall") == 2
    assert heights == pytest.approx((0.22, 0.48))
    assert layers == (0, 0, 0, 0, 0, 0, 0, 0, 1)
    assert sequence == (2, 3, 4, 5, 6, 0, 1, 7, 8)


def test_detailed_concentric_arcs_and_markerless_layers_on_selected_plate(tmp_path):
    p = tmp_path / "plates.gcode.3mf"
    with zipfile.ZipFile(p, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "")
        archive.writestr(
            "Metadata/plate_2.gcode",
            "G90\nM82\nG1 X15 Y10 Z0.25\nG2 I-5 J0 E1\n"
            "G1 X20 Y10 Z0.65\nG1 Z0.45\nG3 X30 Y10 R5 E2\n"
            "G1 X35 Y10 E2\nG1 X40 Y10 E1.8\n"
        )

    bed, tools, heights, layers, sequence, names, _, _ = unpack_detailed(toolpath.detailed(p, plate=2))
    paths = [(line, layer) for line, layer, kind in zip(tools[0], layers, names) if kind == "Extrusion"]
    assert bed == pytest.approx([5, 5, 30, 15], abs=0.01)
    assert heights == pytest.approx((0.25, 0.45))
    assert [layer for _, layer in paths] == [0] * 79 + [1] * 40
    assert sequence == tuple(range(len(tools[0])))
    assert paths[0][0][:3] == paths[78][0][3:] == (300, 200, 5)
    assert paths[0][0][4] < 200
    assert paths[79][0][:3] == (400, 200, 9)
    assert paths[-1][0][3:] == (600, 200, 9)


def wavy_gcode(n=60):
    """A gentle curve of short infill moves, a travel, then a square corner."""
    import math
    curve = [f"G1 X{10 + i * 0.5:.3f} Y{20 + 2 * math.sin(i / 8):.3f} E0.01" for i in range(1, n)]
    return "\n".join(["M83", "G1 X10 Y20 Z0.2 F600", ";TYPE:Sparse infill", *curve,
                      "G1 X100 Y100", ";TYPE:Outer wall", "G1 X110 Y100 E1", "G1 X110 Y110 E1"]) + "\n"


def test_detailed_simplifies_only_when_there_are_too_many_moves(tmp_path, monkeypatch):
    import math
    p = tmp_path / "wavy.gcode"
    p.write_text(wavy_gcode())
    exact = unpack_detailed(toolpath.detailed(p))[1][0]
    assert len(exact) == 62
    monkeypatch.setattr(toolpath, "MAX_DETAILED_SEGMENTS", 40)
    data = toolpath.detailed(p)
    fewer = unpack_detailed(data)[1][0]
    assert len(fewer) <= 40
    # Unbroken, ends in the same place, keeps the corner, and stays near every point.
    assert all(a[3:] == b[:3] for a, b in zip(fewer, fewer[1:]))
    assert fewer[0][:3] == exact[0][:3] and fewer[-2:] == exact[-2:]

    def gap(point, line):
        (px, py), (ax, ay), (bx, by) = point[:2], line[:2], line[3:5]
        t = max(0, min(1, ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)))
        return math.hypot(px - ax - t * (bx - ax), py - ay - t * (by - ay))

    assert max(min(gap(e[3:], f) for f in fewer) for e in exact) <= 0.1 * toolpath.SCALE + 1.5  # + rounding


def test_detailed_rejects_prints_too_big_even_when_simplified(tmp_path, monkeypatch):
    p = tmp_path / "limit.gcode"
    p.write_text("G1 X10 Y10 Z0.2\nG1 X10 Y20 E0.01\nG1 X20 Y20 E0.01\nG1 X20 Y10 E0.01\n")
    monkeypatch.setattr(toolpath, "MAX_DETAILED_SEGMENTS", 2)
    with pytest.raises(ValueError, match="too many segments"):
        toolpath.detailed(p)
    assert toolpath.encode(p).startswith(b"PPTP")


def test_detailed_types_dimensions_and_nominal_statistics(tmp_path):
    p = tmp_path / "types.gcode"
    p.write_text(
        "M83\n"
        "; FEATURE: Custom\n"
        "G0 X250 Y250 Z30\n"
        "G1 X200 E5 F600\n"
        "; CHANGE_LAYER\n"
        "; Z_HEIGHT: 0.3\n"
        ";TYPE:External perimeter\n"
        "; LINE_WIDTH: 0.48\n"
        "; LAYER_HEIGHT: 0.3\n"
        "G0 X10 Y10 Z0.3\n"
        "G1 X20 E1 F600\n"
        "G1 Y20 E1\n"
        "G1 X10 E1\n"
        "G1 Y10 E1\n"
        ";WIPE_START\n"
        "G1 X11 E-0.4\n"
        ";WIPE_END\n"
        "G1 E-0.6\n"
        "G0 X21 F1200\n"
        "G1 E0.5 F600\n"
        ";TYPE:Internal infill\n"
        ";WIDTH:0.67\n"
        ";HEIGHT:0.22\n"
        "G1 X31 E1.5\n"
        ";TYPE:Experimental pattern\n"
        "G1 X33 E0.1\n"
        "; FEATURE: Custom\n"
        "G0 X210 Y210 Z25\n"
    )

    bed, tools, heights, layers, sequence, names, sizes, entries = unpack_detailed(toolpath.detailed(p))
    stats = {item["name"]: (item["seconds"], item["filament"]) for item in entries}
    assert bed == [10, 10, 33, 20]
    assert heights == pytest.approx((0.3,))
    assert set(layers) == {0}
    assert sequence == tuple(range(len(names)))
    assert stats["Outer wall"] == pytest.approx((4, 4))
    assert stats["Retract"] == pytest.approx((0.06, 0))
    assert stats["Wipe"] == pytest.approx((0.1, 0))
    assert stats["Travel"] == pytest.approx((0.5, 0))
    assert stats["Unretract"] == pytest.approx((0.05, 0))
    assert stats["Sparse infill"] == pytest.approx((1, 1))
    assert stats["Experimental pattern"] == pytest.approx((0.2, 0.1))
    assert stats["Custom"][1] == 0
    for coords, kind, dimensions in zip(chain.from_iterable(tools.values()), names, sizes):
        if kind in {"Retract", "Unretract", "Seams"}:
            assert coords[:3] == coords[3:]
        if kind == "Outer wall":
            assert dimensions == (48, 30)
        if kind == "Sparse infill":
            assert dimensions == (67, 22)
    assert names.count("Seams") == 1


@pytest.mark.parametrize("tag", [";TYPE:", "; FEATURE: "])
def test_purge_line_is_left_out(tmp_path, tag):
    p = tmp_path / "c.gcode"
    p.write_text(f"G90\nM83\nT0\n{tag}Custom\nG1 Z0.2\nG1 X0 Y0\nG1 X200 Y0 E9\n"
                 f"{tag}Outer wall\nG1 X50 Y50\nG1 X60 Y50 E1\n")
    _, segs = toolpath.parse(p)
    assert list(segs) == [0] and list(segs[0]) == pytest.approx([50, 50, 0.2, 60, 50, 0.2])
