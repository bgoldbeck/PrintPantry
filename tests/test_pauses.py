"""Pause at layer: the printer's pause command goes in at the start of the chosen layers."""

import hashlib
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "slicer"))

import pauses as PZ  # noqa: E402
import service  # noqa: E402


def u1_layer(n: int, z: float) -> str:
    # Shape of OrcaSlicer's Snapmaker U1 output.
    return f""";LAYER_CHANGE
;Z:{z}
;HEIGHT:0.2
;BEFORE_LAYER_CHANGE
;{z}
G92 E0
G1 E-1.5 F3600
;AFTER_LAYER_CHANGE
;{z}
SET_PRINT_STATS_INFO TOTAL_LAYER=4 CURRENT_LAYER={n}
G1 X10 Y10 F30000
G1 Z{z} F600
G1 E1.5 F3600
G1 X20 Y10 E.5
"""


def p1s_layer(n: int, z: float) -> str:
    # Shape of OrcaSlicer's Bambu P1S output.
    return f"""; CHANGE_LAYER
; Z_HEIGHT: {z}
; LAYER_HEIGHT: 0.2
G1 E-.22857 F1800
; WIPE_START
G1 X67.84 Y173.653 E-.35854
; WIPE_END
; layer num/total_layer_count: {n}/4
M73 L{n}
M991 S0 P{n - 1} ;notify layer change
G3 Z{z + 0.4:.1f} I1.217 J0 P1  F30000
; SKIPPABLE_START
G1 X1 Y1
; SKIPPABLE_END
G1 X30 Y30 E.8
"""


def gcode(layer, footer: str) -> str:
    return "; HEADER\nG28\n" + "".join(layer(i + 1, round(0.2 * (i + 1), 2)) for i in range(4)) + footer


U1 = gcode(u1_layer, "; CONFIG_BLOCK_START\n; machine_pause_gcode = M600\n; print_sequence = by layer\n")
P1S = gcode(p1s_layer, "; CONFIG_BLOCK_START\n; machine_pause_gcode = M400 U1\n")


def test_clean_layers():
    assert PZ.clean_layers("12, 5 12;30") == [5, 12, 30]
    assert PZ.clean_layers([3, "4", 4.0]) == [3, 4]
    assert PZ.clean_layers(None) == [] and PZ.clean_layers("") == []
    for bad in ("1", "2.5", "x", [True]):
        with pytest.raises(PZ.PauseError):
            PZ.clean_layers(bad)


def test_u1_pause_after_z_move_before_extrusion():
    out, added, missing = PZ.add_pauses(U1, [3], PZ.pause_command(U1, "gcode"))
    assert added == [{"layer": 3, "z": 0.6}] and missing == []
    lines = out.split("\n")
    i = lines.index("M600")
    assert lines[i - 2] == "G1 Z0.6 F600"  # after the move to the layer
    assert lines[i - 1].startswith(";PAUSE_PRINT") and lines[i + 1] == ";PAUSE_PRINT_END"
    # it's in layer 3: two layer changes before it, before any extrusion of that layer
    assert out[:out.index("M600")].count(";LAYER_CHANGE") == 3
    assert out.count("M600") == 1 + U1.count("M600")


def test_p1s_pause_after_lift():
    out, added, missing = PZ.add_pauses(P1S, [2, 4, 9], PZ.pause_command(P1S, "gcode.3mf"))
    assert [a["layer"] for a in added] == [2, 4] and missing == [9]
    lines = out.split("\n")
    idx = [i for i, l in enumerate(lines) if l == "M400 U1"]
    assert len(idx) == 2
    assert lines[idx[0] - 2].startswith("G3 Z0.8")
    assert out[:out.index("M400 U1")].count("; CHANGE_LAYER") == 2


def test_fallback_command_and_by_object(tmp_path):
    assert PZ.pause_command("G28\n", "gcode.3mf") == "M400 U1"
    f = tmp_path / "plate_1.gcode"
    f.write_text(U1.replace("by layer", "by object"))
    with pytest.raises(PZ.PauseError, match="one object at a time"):
        PZ.pause_gcode_file(f, [2])


def test_gcode_3mf_rewritten_with_md5(tmp_path):
    f = tmp_path / "result.gcode.3mf"
    with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Metadata/plate_1.gcode", P1S)
        z.writestr("Metadata/plate_1.gcode.md5", hashlib.md5(P1S.encode()).hexdigest().upper())
        z.writestr("Metadata/plate_1.json", "{}")
    added, missing = PZ.pause_output(f, [3])
    assert added == [{"layer": 3, "z": 0.6}]
    with zipfile.ZipFile(f) as z:
        g = z.read("Metadata/plate_1.gcode")
        assert b"M400 U1\n;PAUSE_PRINT_END" in g
        assert z.read("Metadata/plate_1.gcode.md5").decode() == hashlib.md5(g).hexdigest().upper()
        assert z.read("Metadata/plate_1.json") == b"{}"
        assert z.getinfo("Metadata/plate_1.gcode").compress_type == zipfile.ZIP_DEFLATED


def test_service_add_pauses(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "plate_1.gcode").write_text(U1)
    job = service.Job(id="j", path="x", printer="u1", mode="presets", pause_layers=[2, 50])
    service.add_pauses(job, service.PRINTERS["u1"], out)
    assert job.pauses == [{"layer": 2, "z": 0.4}]
    assert any("layer 50" in w for w in job.warnings)
    assert "M600\n;PAUSE_PRINT_END" in (out / "plate_1.gcode").read_text()
