"""Stdlib-only, raised grayscale relief for a closed STL in build orientation.

The image stretches once across the whole model's XY bounds: left is -X,
image top is +Y. Bilinear samples displace Z only. Upward faces within 10
degrees of horizontal are eligible. Conforming edge refinement targets 0.6 mm;
shared vertices are welded at 1e-6 mm and the relief fades over 0.6 mm along
surface edges to zero at every eligible/noneligible boundary. Walls and base
keep their geometry (their triangulation may change to match split edges).
Input must be a closed, outward-wound two-manifold mesh. Separate inward
cavity shells and self-intersection repair are unsupported. Complexity
limits deliberately reject oversized jobs rather than silently simplifying.
"""

from __future__ import annotations

import base64
import binascii
import heapq
import math
from array import array
from dataclasses import dataclass

MAX_SOURCE_TRIANGLES = 100_000
MAX_OUTPUT_TRIANGLES = 250_000
SPACING = 0.6


class SkinError(ValueError):
    pass


@dataclass(frozen=True)
class Skin:
    width: int
    height: int
    pixels: bytes
    depth: float

    def __post_init__(self):
        if (
            type(self.width) is not int
            or type(self.height) is not int
            or not 2 <= self.width <= 256
            or not 2 <= self.height <= 256
        ):
            raise SkinError(
                "Skin image width and height must be integers from 2 to 256"
            )
        if (
            not isinstance(self.pixels, bytes)
            or len(self.pixels) != self.width * self.height
        ):
            raise SkinError(
                "Skin image must contain exactly one grayscale byte per pixel"
            )
        if (
            type(self.depth) not in (float, int)
            or not 0.1 <= self.depth <= 0.6
            or not math.isfinite(self.depth)
        ):
            raise SkinError(
                "Skin relief depth must be a finite number from 0.1 to 0.6 mm"
            )


def parse(value) -> Skin | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise SkinError("Skin must be an image object")
    try:
        encoded = value["pixels"]
        if (
            not isinstance(encoded, str)
            or not encoded.isascii()
            or len(encoded) > 90_000
        ):
            raise SkinError("Skin pixels must be a base64 grayscale image")
        pixels = base64.b64decode(encoded, validate=True)
        return Skin(value["width"], value["height"], pixels, value["depth"])
    except (KeyError, binascii.Error, UnicodeEncodeError) as exc:
        raise SkinError("Skin requires width, height, base64 pixels and depth") from exc


def _edges(faces):
    edges = {}
    for fi, (a, b, c, top) in enumerate(faces):
        for u, v in ((a, b), (b, c), (c, a)):
            edges.setdefault(tuple(sorted((u, v))), []).append((fi, u < v))
    return edges


def _distance(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def apply(tris: array, skin: Skin, *, max_triangles: int | None = None) -> array:
    """Return an independent triangle array; reject invalid/unusable geometry."""
    if not isinstance(skin, Skin):
        raise SkinError("A validated skin image is required")
    if (
        not isinstance(tris, array)
        or tris.typecode not in ("f", "d")
        or not tris
        or len(tris) % 9
    ):
        raise SkinError("Skin requires an XYZ triangle array")
    if len(tris) // 9 > MAX_SOURCE_TRIANGLES:
        raise SkinError("Skin source exceeds 100000 triangles")
    limit = (
        MAX_OUTPUT_TRIANGLES
        if max_triangles is None
        else min(max_triangles, MAX_OUTPUT_TRIANGLES)
    )
    too_many_triangles = (
        "Skin exceeds the triangle limit; use fewer copies or a smaller model"
    )
    if len(tris) // 9 > limit:
        raise SkinError(too_many_triangles)
    vertices, lookup, faces = [], {}, []
    for i in range(0, len(tris), 9):
        ids = []
        for j in range(i, i + 9, 3):
            p = tuple(tris[j : j + 3])
            if not all(math.isfinite(c) and abs(c) <= 1_000_000 for c in p):
                raise SkinError(
                    "Skin mesh coordinates must be finite and within supported bounds"
                )
            key = tuple(round(c, 6) for c in p)
            if key not in lookup:
                lookup[key] = len(vertices)
                vertices.append(p)
            ids.append(lookup[key])
        a, b, c = (vertices[k] for k in ids)
        u, v = [b[k] - a[k] for k in range(3)], [c[k] - a[k] for k in range(3)]
        n = (
            u[1] * v[2] - u[2] * v[1],
            u[2] * v[0] - u[0] * v[2],
            u[0] * v[1] - u[1] * v[0],
        )
        norm = math.sqrt(sum(x * x for x in n))
        if len(set(ids)) < 3 or norm < 1e-10:
            raise SkinError("Skin mesh contains degenerate triangles")
        faces.append((*ids, n[2] / norm >= math.cos(math.radians(10))))
    source_edges = _edges(faces)
    neighbors = [[] for _ in faces]
    initial_boundary = set()
    for (u, v), incident in source_edges.items():
        if len(incident) != 2 or incident[0][1] == incident[1][1]:
            raise SkinError(
                "Skin requires a closed manifold mesh with consistent winding"
            )
        f, g = incident[0][0], incident[1][0]
        neighbors[f].append(g)
        neighbors[g].append(f)
        if faces[f][3] != faces[g][3]:
            initial_boundary.update((u, v))
    # Edge incidence alone misses shells touching at one vertex. Each vertex's
    # incident faces must form one connected fan, and each shell face outward.
    links = {}
    for a, b, c, _ in faces:
        for center, u, v in ((a, b, c), (b, c, a), (c, a, b)):
            graph = links.setdefault(center, {})
            graph.setdefault(u, set()).add(v)
            graph.setdefault(v, set()).add(u)
    for graph in links.values():
        pending = [next(iter(graph))]
        seen = set()
        while pending:
            u = pending.pop()
            if u not in seen:
                seen.add(u)
                pending.extend(graph[u] - seen)
        if len(seen) != len(graph) or any(len(adj) != 2 for adj in graph.values()):
            raise SkinError("Skin requires manifold vertex neighborhoods")
    remaining = set(range(len(faces)))
    for first in range(len(faces)):
        if first not in remaining:
            continue
        origin = vertices[faces[first][0]]
        pending = [first]
        volume = 0.0
        while pending:
            fi = pending.pop()
            if fi not in remaining:
                continue
            remaining.remove(fi)
            pending.extend(neighbors[fi])
            a, b, c = (
                tuple(vertices[k][axis] - origin[axis] for axis in range(3))
                for k in faces[fi][:3]
            )
            volume += (
                a[0] * (b[1] * c[2] - b[2] * c[1])
                + a[1] * (b[2] * c[0] - b[0] * c[2])
                + a[2] * (b[0] * c[1] - b[1] * c[0])
            )
        if volume <= 1e-12:
            raise SkinError(
                "Skin requires outward-wound solid shells with positive volume"
            )
    if not any(f[3] for f in faces):
        raise SkinError(
            "Skin requires an upward near-horizontal surface in build orientation"
        )
    if not any(skin.pixels):
        return array(tris.typecode, tris)
    xmin, xmax = min(p[0] for p in vertices), max(p[0] for p in vertices)
    ymin, ymax = min(p[1] for p in vertices), max(p[1] for p in vertices)
    if xmax - xmin < 1e-6 or ymax - ymin < 1e-6:
        raise SkinError("Skin requires nonzero model XY bounds")
    # Every marked edge is split on BOTH incident faces. Red/green refinement
    # templates preserve winding without centroid fans' excessive growth.
    for iteration in range(32):
        marked = set()
        for a, b, c, top in faces:
            if top:
                for u, v in ((a, b), (b, c), (c, a)):
                    if _distance(vertices[u], vertices[v]) > SPACING * (1 + 1e-9) or (
                        iteration == 0 and all(k in initial_boundary for k in (a, b, c))
                    ):
                        marked.add(tuple(sorted((u, v))))
        if not marked:
            break
        if len(faces) + 2 * len(marked) > limit:
            raise SkinError(too_many_triangles)
        midpoints = {}
        for u, v in sorted(marked):
            midpoints[(u, v)] = len(vertices)
            vertices.append(
                tuple((x + y) / 2 for x, y in zip(vertices[u], vertices[v]))
            )
        refined = []
        for a, b, c, top in faces:
            mids = [
                midpoints.get(tuple(sorted(edge))) for edge in ((a, b), (b, c), (c, a))
            ]
            count = sum(m is not None for m in mids)
            if count == 0:
                refined.append((a, b, c, top))
                continue
            if count == 3:
                m, n, p = mids
                children = ((a, m, p), (m, b, n), (p, n, c), (m, n, p))
            else:
                # Rotate so one split is AB, or two splits are AB and BC.
                shift = next(
                    i
                    for i in range(3)
                    if mids[i] is not None
                    and (count == 1 or mids[(i + 1) % 3] is not None)
                )
                a, b, c = ((a, b, c)[(shift + i) % 3] for i in range(3))
                m, n = mids[shift], mids[(shift + 1) % 3]
                children = (
                    ((a, m, c), (m, b, c))
                    if count == 1
                    else ((b, n, m), (a, m, c), (m, n, c))
                )
            refined.extend((*child, top) for child in children)
        faces = refined
    else:
        raise SkinError("Skin could not refine this mesh within supported limits")
    edges = _edges(faces)
    graph, boundary = {}, set()
    for (u, v), incident in edges.items():
        tops = [faces[fi][3] for fi, _ in incident]
        if any(tops):
            length = _distance(vertices[u], vertices[v])
            graph.setdefault(u, []).append((v, length))
            graph.setdefault(v, []).append((u, length))
            if not all(tops):
                boundary.update((u, v))
    if not boundary:
        raise SkinError("Skin surface has no supported boundary")
    distances = {v: 0.0 for v in boundary}
    queue = [(0.0, v) for v in boundary]
    heapq.heapify(queue)
    while queue:
        distance, u = heapq.heappop(queue)
        if distance != distances[u] or distance >= SPACING:
            continue
        for v, length in graph.get(u, ()):
            candidate = distance + length
            if candidate < distances.get(v, math.inf):
                distances[v] = candidate
                heapq.heappush(queue, (candidate, v))
    moved = list(vertices)
    for vi in graph:
        x, y, z = vertices[vi]
        fade = min(1.0, distances.get(vi, math.inf) / SPACING)
        ix = (x - xmin) / (xmax - xmin) * (skin.width - 1)
        iy = (ymax - y) / (ymax - ymin) * (skin.height - 1)
        ix, iy = (
            max(0.0, min(skin.width - 1.0, ix)),
            max(0.0, min(skin.height - 1.0, iy)),
        )
        x0, y0 = int(ix), int(iy)
        x1, y1 = min(x0 + 1, skin.width - 1), min(y0 + 1, skin.height - 1)
        tx, ty = ix - x0, iy - y0
        p = skin.pixels
        sample = (p[y0 * skin.width + x0] * (1 - tx) + p[y0 * skin.width + x1] * tx) * (
            1 - ty
        ) + (p[y1 * skin.width + x0] * (1 - tx) + p[y1 * skin.width + x1] * tx) * ty
        moved[vi] = (x, y, z + skin.depth * (sample / 255) * fade)
    return array(
        tris.typecode,
        (coord for a, b, c, _ in faces for vi in (a, b, c) for coord in moved[vi]),
    )
