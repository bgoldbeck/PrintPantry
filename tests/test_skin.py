"""Raised image relief on closed, consistently wound STL triangle arrays."""

import base64
import sys
from array import array
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "slicer"))
import skin


def payload(pixels=b"\xff" * 4, **kw):
    return dict(
        width=2, height=2, pixels=base64.b64encode(pixels).decode(), depth=0.4, **kw
    )


def cube():
    v = [(x, y, z) for x in (0, 4) for y in (0, 4) for z in (0, 2)]
    fs = [
        (0, 1, 3),
        (0, 3, 2),
        (4, 6, 7),
        (4, 7, 5),
        (0, 4, 5),
        (0, 5, 1),
        (2, 3, 7),
        (2, 7, 6),
        (0, 2, 6),
        (0, 6, 4),
        (1, 5, 7),
        (1, 7, 3),
    ]
    return array("f", (c for f in fs for i in f for c in v[i]))


def edges(mesh):
    counts = Counter()
    for i in range(0, len(mesh), 9):
        a, b, c = (tuple(mesh[j : j + 3]) for j in range(i, i + 9, 3))
        for u, v in ((a, b), (b, c), (c, a)):
            counts[tuple(sorted((u, v)))] += 1
    return counts


def test_white_raises_top_and_preserves_closed_boundary_and_source():
    original = cube()
    out = skin.apply(original, skin.parse(payload()))
    assert original == cube()
    assert max(out[2::3]) == pytest.approx(2.4)
    assert min(out[2::3]) == 0
    assert set(edges(out).values()) == {2}
    for i in range(0, len(out), 3):
        x, y, z = out[i : i + 3]
        if x in (0, 4) or y in (0, 4):
            assert z <= 2  # side and top border never move


def test_black_is_an_independent_unchanged_mesh():
    source = cube()
    out = skin.apply(source, skin.parse(payload(b"\0" * 4)))
    assert out == source and out is not source


def test_image_top_row_maps_to_positive_y_and_is_fit_once():
    out = skin.apply(cube(), skin.parse(payload(bytes([255, 255, 0, 0]))))
    low, high = [], []
    for i in range(0, len(out), 3):
        x, y, z = out[i : i + 3]
        if 1 < x < 3 and 1 < y < 3 and z >= 2:
            (low if y < 2 else high).append(z)
    assert sum(high) / len(high) > sum(low) / len(low)
    assert set(edges(out).values()) == {2}


@pytest.mark.parametrize(
    "change",
    [
        {"width": True},
        {"height": 1},
        {"width": 257},
        {"pixels": "!!!"},
        {"pixels": base64.b64encode(b"123").decode()},
        {"depth": float("nan")},
        {"depth": 0.09},
        {"depth": 0.61},
        {"depth": True},
        {"depth": "0.4"},
    ],
)
def test_invalid_payload(change):
    value = payload()
    value.update(change)
    with pytest.raises(skin.SkinError):
        skin.parse(value)


def test_absence_and_nonobject():
    assert skin.parse(None) is None
    for value in ({}, [], False, "bad"):
        with pytest.raises(skin.SkinError):
            skin.parse(value)


def test_open_inconsistent_and_degenerate_mesh_rejected():
    for mesh in (cube()[:-9], array("f", [0] * 9)):
        with pytest.raises(skin.SkinError):
            skin.apply(mesh, skin.parse(payload()))
    mesh = cube()
    mesh[:9] = array("f", list(mesh[6:9]) + list(mesh[3:6]) + list(mesh[:3]))
    with pytest.raises(skin.SkinError):
        skin.apply(mesh, skin.parse(payload()))


def test_tiny_top_still_gets_relief():
    mesh = array("f", (v * 0.05 for v in cube()))
    out = skin.apply(mesh, skin.parse(payload()))
    assert max(out[2::3]) > max(mesh[2::3])
    assert set(edges(out).values()) == {2}


def test_inward_winding_rejected():
    source = cube()
    inward = array("f")
    for i in range(0, len(source), 9):
        inward.extend(source[i + 6 : i + 9])
        inward.extend(source[i + 3 : i + 6])
        inward.extend(source[i : i + 3])
    with pytest.raises(skin.SkinError):
        skin.apply(inward, skin.parse(payload()))


def test_no_upward_surface_and_complexity_limits(monkeypatch):
    vertices = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]
    faces = [
        (0, 2, 4),
        (2, 1, 4),
        (1, 3, 4),
        (3, 0, 4),
        (2, 0, 5),
        (1, 2, 5),
        (3, 1, 5),
        (0, 3, 5),
    ]
    octa = array("f", (c for f in faces for v in f for c in vertices[v]))
    with pytest.raises(skin.SkinError, match="upward"):
        skin.apply(octa, skin.parse(payload()))
    monkeypatch.setattr(skin, "MAX_OUTPUT_TRIANGLES", 20)
    with pytest.raises(skin.SkinError, match="triangle limit"):
        skin.apply(cube(), skin.parse(payload()))


def test_nonascii_pixels_and_huge_depth_are_skin_errors():
    for change in ({"pixels": "\u00e9"}, {"depth": 10**1000}):
        value = payload()
        value.update(change)
        with pytest.raises(skin.SkinError):
            skin.parse(value)


def test_touching_vertex_shells_are_nonmanifold():
    mesh = cube()
    mesh.extend(
        array("f", (v + (4 if i % 3 != 2 else 2) for i, v in enumerate(cube())))
    )
    with pytest.raises(skin.SkinError, match="vertex"):
        skin.apply(mesh, skin.parse(payload()))


def test_normal_sized_plate_stays_within_complexity_budget():
    mesh = array("f", (v * 10 for v in cube()))
    out = skin.apply(mesh, skin.parse(payload()))
    assert len(out) // 9 < 50_000
    assert max(out[2::3]) == pytest.approx(20.4)
    assert set(edges(out).values()) == {2}
