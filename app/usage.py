"""Filament use by colour and material, month by month (#/usage).

Nothing is typed in: every finished print in the history already says which
filaments it used and how many grams (from the printer, or from the sliced
file in the library), and the spool code wrote back which spool each came off.
This adds those up per colour + material per month, puts the spools still on
hand next to them, and says when a colour is down to about one spool.

Grams per print:
* charged to a spool (``usage.filament``): what was taken off that spool,
  already scaled for cancelled and failed prints;
* otherwise the file's grams x how much of it printed (see ``used_fraction``).

Colour and material come from the spool when the print was charged to one,
otherwise from the slicer. Colours are grouped by plain name (Black, White,
Light blue...) so slightly different hex codes for the same roll land together.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter

from .spools import base_type, used_fraction

REORDER_MONTHS = 2.0  # say "Reorder" when what's on hand lasts less than this at the recent rate
LOW_G = 150.0  # ... or when less than this is left

# Plain colour names and a typical shade for each. Nearest wins.
COLOURS = [
    ("Black", "#000000"), ("Dark grey", "#404040"), ("Grey", "#808080"), ("Light grey", "#C8C8C8"),
    ("White", "#FFFFFF"), ("Beige", "#D8C49A"), ("Brown", "#7B4A26"), ("Red", "#D22020"),
    ("Dark red", "#7A1010"), ("Orange", "#FF7A00"), ("Yellow", "#FFE000"), ("Gold", "#C9A227"),
    ("Lime", "#90E020"), ("Green", "#138A2C"), ("Dark green", "#0A3D14"), ("Teal", "#008080"),
    ("Light blue", "#7EC8F0"), ("Blue", "#1E50D0"), ("Navy", "#14205A"), ("Purple", "#7A2EA8"),
    ("Pink", "#F8B0CC"), ("Magenta", "#E020C0"),
]


def _rgb(c: str):
    c = (c or "").strip().lstrip("#")
    if len(c) < 6:
        return None
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except ValueError:
        return None


def _dist(a, b) -> float:
    # "redmean" distance: closer to what the eye sees than plain RGB
    rm = (a[0] + b[0]) / 2
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return ((2 + rm / 256) * dr * dr + 4 * dg * dg + (2 + (255 - rm) / 256) * db * db) ** 0.5


def colour_name(hex_color: str) -> str:
    rgb = _rgb(hex_color)
    if not rgb:
        return ""
    return min(COLOURS, key=lambda c: _dist(rgb, _rgb(c[1])))[0]


def _material(m: str) -> str:
    m = " ".join((m or "").split())
    return m.upper() if len(m) <= 5 else m  # PLA, PETG, PLA+ in capitals; "PLA Matte" as written


def _month(ts: float, offset: timedelta) -> str:
    return (datetime.fromtimestamp(ts, timezone.utc) + offset).strftime("%Y-%m")


def _months_back(now: float, n: int, offset: timedelta) -> list[str]:
    d = (datetime.fromtimestamp(now, timezone.utc) + offset).replace(day=1)
    out = []
    for _ in range(n):
        out.append(d.strftime("%Y-%m"))
        d = (d - timedelta(days=1)).replace(day=1)
    return out[::-1]


def print_filament(rec: dict, spool_by_id: dict) -> list[dict]:
    """[{material, color, grams}] actually used by one finished print."""
    charged = (rec.get("usage") or {}).get("filament")
    out = []
    if charged:
        for f in charged:
            sp = spool_by_id.get(f.get("spool_id")) if f.get("spool_id") else None
            out.append({
                "material": (sp or {}).get("material") or f.get("type") or "",
                "color": (sp or {}).get("color") or f.get("color") or "",
                "grams": float(f.get("grams") or 0),
            })
        return out
    frac = used_fraction(rec)
    for f in rec.get("filament") or []:
        out.append({"material": f.get("type") or "", "color": f.get("color") or "",
                    "grams": float(f.get("grams") or 0) * frac})
    return out


def usage_report(history, spools, months: int = 6, tz_offset_min: int = 0, now: float | None = None) -> dict:
    """Grams per colour + material per month for the last ``months`` months,
    with spools on hand. ``tz_offset_min`` is the browser's getTimezoneOffset()."""
    now = now or time.time()
    months = max(1, min(int(months), 24))
    offset = timedelta(minutes=-int(tz_offset_min))
    cols = _months_back(now, months, offset)
    since = (datetime.strptime(cols[0], "%Y-%m").replace(tzinfo=timezone.utc) - offset).timestamp()
    recent_from = now - 90 * 86400

    all_spools = spools.list(include_archived=True)
    spool_by_id = {s["id"]: s for s in all_spools}
    rows: dict[tuple, dict] = {}

    def row(material: str, color: str) -> dict:
        key = (_material(material), colour_name(color))
        if key not in rows:
            rows[key] = {"material": key[0], "color_name": key[1] or "Unknown colour", "color": color or "",
                         "months": {}, "total": 0.0, "recent": 0.0, "prints": 0,
                         "spools": 0, "left_g": 0.0, "spool_g": 0.0}
        return rows[key]

    counted = 0
    for rec in history.finished(since):
        ts = rec.get("started") or rec.get("created") or 0
        m = _month(ts, offset)
        used = [f for f in print_filament(rec, spool_by_id) if f["grams"] > 0.05]
        if used:
            counted += 1
        for f in used:
            r = row(f["material"], f["color"])
            r["months"][m] = r["months"].get(m, 0.0) + f["grams"]
            r["total"] += f["grams"]
            r["prints"] += 1
            if ts >= recent_from:
                r["recent"] += f["grams"]

    for s in all_spools:
        if s["archived"] or s["remaining_g"] <= 0:
            continue
        r = row(s["material"], s["color"])
        r["spools"] += 1
        r["left_g"] += s["remaining_g"]
        r["spool_g"] = max(r["spool_g"], s["total_g"] or 0)
        if s["color"]:
            r["color"] = s["color"]  # show the real spool's shade

    # A print the slicer called "PLA" with no spool on record goes with the one
    # spool group of the same colour and plain material (e.g. PLA+), if there is just one.
    for key in list(rows):
        mat, name = key
        if rows[key]["spools"] or mat != base_type(mat):
            continue
        twins = [k for k in rows if k != key and k[1] == name and base_type(k[0]) == mat and rows[k]["spools"]]
        if len(twins) == 1:
            src, dst = rows.pop(key), rows[twins[0]]
            for m, g in src["months"].items():
                dst["months"][m] = dst["months"].get(m, 0.0) + g
            for k in ("total", "recent", "prints"):
                dst[k] += src[k]

    out = []
    for r in rows.values():
        per_month = r["recent"] / 3
        spool_g = r["spool_g"] or 1000.0
        if per_month < 1:
            status = "idle" if r["spools"] else "none"
        elif r["left_g"] <= 0:
            status = "out"
        elif r["left_g"] / per_month < REORDER_MONTHS or r["left_g"] < LOW_G:
            status = "reorder"  # runs out within a couple of months
        elif r["left_g"] <= spool_g * 1.05:
            status = "last"  # down to about one spool, but it lasts a while
        else:
            status = "ok"
        out.append({
            "material": r["material"],
            "color_name": r["color_name"],
            "color": r["color"],
            "months": {m: round(r["months"].get(m, 0.0)) for m in cols},
            "total": round(r["total"]),
            "per_month": round(per_month),
            "prints": r["prints"],
            "spools": r["spools"],
            "left_g": round(r["left_g"]),
            "lasts_months": round(r["left_g"] / per_month, 1) if per_month >= 1 and r["left_g"] > 0 else None,
            "status": status,
        })
    out = [r for r in out if r["total"] or r["spools"]]
    out.sort(key=lambda r: (-r["total"], -r["left_g"], r["material"], r["color_name"]))
    totals = {m: sum(r["months"][m] for r in out) for m in cols}
    return {"months": cols, "rows": out, "totals": totals, "total": sum(totals.values()), "prints": counted}


def make_router(history, spools) -> APIRouter:
    router = APIRouter(prefix="/api/usage")

    @router.get("")
    def usage(months: int = 6, tz_offset: int = 0):
        return usage_report(history, spools, months, tz_offset)

    return router
