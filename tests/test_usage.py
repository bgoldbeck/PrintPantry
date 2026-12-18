"""Filament use per colour and material per month."""

from datetime import datetime, timezone
from types import SimpleNamespace

from app.spools import AssignIn, SpoolIn, Spools, used_fraction
from app.store import Store
from app.usage import colour_name, usage_report

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc).timestamp()
DAY = 86400.0


def rec(days_ago, status="success", filament=(), usage=None, progress=None, duration=600):
    return {"started": NOW - days_ago * DAY, "status": status, "progress": progress, "duration": duration,
            "filament": list(filament), "usage": usage}


class FakeHistory:
    def __init__(self, rows):
        self.rows = rows

    def finished(self, since=0):
        return [r for r in self.rows if r["started"] >= since]


def spools(tmp_path):
    return Spools(tmp_path / "db.sqlite", Store(tmp_path / "db.sqlite"), None)


def test_colour_names():
    assert colour_name("#000000") == "Black"
    assert colour_name("#FFFFFF") == "White"
    assert colour_name("#F7F7F5") == "White"
    assert colour_name("#008000") == "Green"
    assert colour_name("#FFFF00") == "Yellow"
    assert colour_name("") == ""


def test_used_fraction():
    assert used_fraction({"status": "success"}) == 1.0
    assert used_fraction({"status": "cancelled", "progress": 0.25}) == 0.25
    assert used_fraction({"status": "failed", "progress": None, "duration": None}) == 0.0  # never printed
    assert used_fraction({"status": "failed", "progress": None, "duration": 900}) == 1.0


def test_report_groups_by_colour_and_month_and_flags_reorder(tmp_path):
    sp = spools(tmp_path)
    black = sp.create(SpoolIn(material="PLA+", color="#000000", total_g=1000, remaining_g=700))
    sp.create(SpoolIn(material="PETG", color="#FFFFFF", total_g=1000, remaining_g=1000))
    sp.create(SpoolIn(material="PETG", color="#FFFFFF", total_g=1000, remaining_g=900))
    rows = [
        # charged to the black PLA+ spool: spool's material and colour win over the slicer's
        rec(5, filament=[{"type": "PLA", "color": "#111111", "grams": 999}],
            usage={"filament": [{"type": "PLA", "color": "#111111", "grams": 120, "spool_id": black["id"]}]}),
        # not charged, slicer says PLA black: joins the PLA+ black row
        rec(40, filament=[{"type": "PLA", "color": "#000000", "grams": 80}]),
        # half-printed cancel
        rec(10, status="cancelled", progress=0.5, filament=[{"type": "PETG", "color": "#FAFAFA", "grams": 200}]),
        # failed before printing: nothing used
        rec(10, status="failed", duration=None, filament=[{"type": "PETG", "color": "#FFFFFF", "grams": 500}]),
        # too old for 6 months
        rec(300, filament=[{"type": "PLA", "color": "#FF0000", "grams": 50}]),
    ]
    d = usage_report(FakeHistory(rows), sp, months=6, now=NOW)
    assert d["months"] == ["2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]
    by = {(r["color_name"], r["material"]): r for r in d["rows"]}
    assert set(by) == {("Black", "PLA+"), ("White", "PETG")}
    b = by[("Black", "PLA+")]
    assert b["months"]["2026-12"] == 120 and b["months"]["2026-11"] == 80 and b["total"] == 200
    assert b["spools"] == 1 and b["left_g"] == 700 and b["status"] == "last"  # one spool, lasts ~10 months
    assert b["per_month"] == round(200 / 3) and b["lasts_months"] == round(700 / (200 / 3), 1)
    w = by[("White", "PETG")]
    assert w["total"] == 100 and w["spools"] == 2 and w["status"] == "ok"
    assert d["total"] == 300 and d["prints"] == 3
    assert d["totals"]["2026-12"] == 220
    # heavy use: the same spool runs out in under 2 months
    rows.append(rec(2, filament=[{"type": "PLA", "color": "#000000", "grams": 1000}]))
    d = usage_report(FakeHistory(rows), sp, months=6, now=NOW)
    assert next(r for r in d["rows"] if r["color_name"] == "Black")["status"] == "reorder"


def test_report_endpoint(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.usage import make_router

    app = FastAPI()
    app.include_router(make_router(FakeHistory([rec(1, filament=[{"type": "PLA", "color": "#00FF00", "grams": 10}])]),
                                   spools(tmp_path)))
    res = TestClient(app).get("/api/usage", params={"months": 12, "tz_offset": 480}).json()
    assert len(res["months"]) == 12 and res["rows"][0]["color_name"] in ("Green", "Lime")


def test_untracked_tray_is_charged_to_matching_spool(tmp_path):
    sp = spools(tmp_path)
    s = sp.create(SpoolIn(material="PETG", color="#000000", total_g=1000))
    sp.assign(s["id"], AssignIn(printer="p1s", toolhead=3))
    assert sp.head_for("p1s", "PETG", "#101010") == 3
    assert sp.head_for("p1s", "PLA", "#101010") == -1
    assert sp.head_for("p1s", "PETG", "#FFFFFF") == -1
    written = {}
    history = SimpleNamespace(set_usage=lambda pid, **kw: written.update({pid: kw}))
    r = {"id": 1, "printer": "p1s", "job_key": "p1s:1", "status": "success", "duration": 600,
         "filament": [{"slot": 0, "toolhead": None, "type": "PETG", "color": "#000000", "grams": 50}]}
    sp.on_print_finished(r, history)
    assert sp.get(s["id"])["remaining_g"] == 950
    assert written[1]["filament"][0]["spool_id"] == s["id"]
