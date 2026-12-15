"""Check synthetic patterns without a printer or slicer executable."""

import hashlib
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "slicer"))
import filament_tests as ft


def test_temperature_sections_and_checksum(tmp_path):
    plate = tmp_path / "tower.3mf"
    member = "Metadata/plate_1.gcode"
    text = "".join(f"; Z_HEIGHT: {i / 5:g}\nG1 X0\n" for i in range(1, 256))
    with zipfile.ZipFile(plate, "w") as z:
        z.writestr(member, text)
        z.writestr(member + ".md5", "old")
        z.writestr("thumbnail", "original")
    blocks = ft.levels("temperature", 255)
    ft.finish(plate, "temperature", blocks, 15, 0.02)
    with zipfile.ZipFile(plate) as z:
        payload = z.read(member)
        assert (
            z.read(member + ".md5").decode() == hashlib.md5(payload).hexdigest().upper()
        )
        assert z.read("thumbnail") == b"original"
        assert payload.count(b"M104") == 5
        for i in range(5):
            assert (
                f"; Z_HEIGHT: {1.2 + 10 * i:g}\nM104 S{255 - i * 5} ".encode()
                in payload
            )
    with pytest.raises(ValueError):
        ft.patch_tower(text[:200], blocks)
    with pytest.raises(ValueError):
        ft.levels("temperature", 280)


def test_pressure_front_to_back_and_extrusion_preserved():
    text = "; use_relative_e_distances = 1\n; CHANGE_LAYER\n"
    for i in reversed(range(11)):
        text += f"G1 X73 Y{100 + i * 5} F3000\nG1 X183 E3.6\n"
    blocks = ft.levels("pressure", None)
    result = ft.patch_lines(text, blocks, 15, 0.02)
    assert result.index("K0.050") < result.index("K0.000")
    assert result.count("G1 X100.5000") == 11
    assert result.count("E0.9000000 F1200") == 22
    assert result.count("E1.8000000 F6000") == 11
    assert result.endswith("M900 K0.02 L1000 M10 ; preset pressure\n")
    for broken in (text.replace(" = 1", " = 0"), text[:-12], text + "; CHANGE_LAYER\n"):
        with pytest.raises(ValueError):
            ft.patch_lines(broken, blocks, 15, 0.02)
