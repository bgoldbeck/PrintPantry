"""Spool inventory and cost per print.

Print Pantry can't weigh a spool, so this is bookkeeping:

* A spool is added once with how much filament is on it (1000 g for a new
  1 kg roll) and what it cost. A used roll can be weighed on a kitchen scale;
  the empty spool's own weight is subtracted.
* When a print ends, the grams the slicer worked out for each filament are
  taken off the spool in the toolhead that printed it. Cancelled and failed
  prints are charged by how far they got. Print history calls
  :meth:`Spools.on_print_finished` for every finished job.
* Spools follow the printer: each toolhead's material, colour and brand (the
  U1 reads them from the spool's RFID tag) are compared with the spools on
  the shelf. A toolhead with no spool gets the matching one; when the printer
  reports something different for a toolhead (spool swapped), its spool goes
  back on the shelf. A spool can also be put on a toolhead by hand.

Cost = grams x the spool's price per gram, plus optional electricity
(printer watts x hours x price per kWh).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

log = logging.getLogger("printpantry.spools")

SCHEMA = """
CREATE TABLE IF NOT EXISTS spools (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL DEFAULT '',
    vendor      TEXT NOT NULL DEFAULT '',
    material    TEXT NOT NULL DEFAULT '',
    color       TEXT NOT NULL DEFAULT '',
    total_g     REAL NOT NULL,          -- filament on a full spool
    remaining_g REAL NOT NULL,
    empty_g     REAL NOT NULL DEFAULT 200,  -- the empty spool's own weight, for weigh-ins
    price       REAL,                   -- what the whole spool cost
    printer     TEXT,                   -- where it is loaded now, NULL = on the shelf
    toolhead    INTEGER,                -- 0-based
    seen        TEXT,                   -- what the printer reported when it was put there
    auto        INTEGER NOT NULL DEFAULT 1,  -- may be put on a toolhead automatically
    archived    INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    created     REAL NOT NULL,
    updated     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS spool_charges (
    job_key TEXT PRIMARY KEY,
    printer TEXT NOT NULL,
    at      REAL NOT NULL,
    result  TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "currency": "$",
    "price_per_kg": 20.0,  # used for spools without a price and for estimates with no matching spool
    "kwh_price": 0.0,  # 0 = leave electricity out
    "watts": {"u1": 150.0, "p1s": 110.0},  # average draw while printing
    "low_grams": 100.0,  # spools below this show as running low
}


def _material(value: str) -> str:
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


def same_material(a: str, b: str) -> bool:
    x, y = _material(a), _material(b)
    if not x or not y:
        return True
    return x.startswith(y) or y.startswith(x)


BASE_TYPES = ("PETG", "PLA", "ABS", "ASA", "TPU", "PVA", "HIPS", "PET", "PA", "PC")
PUSH_GRACE = 90.0  # seconds a pushed toolhead may change its report without shelving the spool
SWAP_CONFIRM = 20.0  # a toolhead must report a different spool this long before ours goes back on the shelf
SWAP_COLOR = 45.0  # colour distance that counts as a different spool (small drift doesn't)
MATCH_COLOR = 80.0  # a job with no tray info is put on the loaded spool of the same material this close in colour
BUSY = ("printing", "starting")


def base_type(material: str) -> str:
    """The plain material a printer understands: "PLA Matte" -> "PLA"."""
    m = _material(material)
    for b in BASE_TYPES:
        if m.startswith(b):
            return b
    word = (material or "").strip().split()
    return "".join(ch for ch in (word[0] if word else "").upper() if ch.isalnum() or ch in "+-")[:16]


def _rgb(c: str) -> tuple[int, int, int] | None:
    c = (c or "").strip().lstrip("#")
    if len(c) < 6:
        return None
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except ValueError:
        return None


def color_distance(a: str, b: str) -> float | None:
    x, y = _rgb(a), _rgb(b)
    if not x or not y:
        return None
    return sum((p - q) ** 2 for p, q in zip(x, y)) ** 0.5


def _sig(t) -> str:
    return f"{t.type}|{t.color}|{t.vendor}|{t.loaded}"


def _same_spool(seen: str, t) -> bool:
    """Is the toolhead still showing the spool it showed when ``seen`` was
    recorded? Only a real change counts: the tray going empty, a different
    material, or a clearly different colour. Brand text, a hand-set colour on
    the Printers page and small colour drift don't."""
    parts = (seen or "").split("|")
    if len(parts) != 4:
        return seen == _sig(t)
    kind, color, _vendor, loaded = parts
    was_empty = not kind or loaded == "False"
    now_empty = not t.type or t.loaded is False
    if was_empty or now_empty:
        return was_empty and now_empty
    if not same_material(kind, t.type):
        return False
    if getattr(t, "custom_color", False):
        return True
    dist = color_distance(color, t.color)
    return dist is None or dist <= SWAP_COLOR


class SpoolIn(BaseModel):
    name: str | None = None
    vendor: str | None = None
    material: str | None = None
    color: str | None = None
    total_g: float | None = None
    remaining_g: float | None = None
    empty_g: float | None = None
    price: float | None = None
    auto: bool | None = None
    archived: bool | None = None
    note: str | None = None


class WeighIn(BaseModel):
    gross_g: float | None = None  # spool on the scale, empty spool included
    remaining_g: float | None = None  # or the filament left, if known


class AssignIn(BaseModel):
    printer: str | None = None  # None = take it off the printer
    toolhead: int | None = None


class SettingsIn(BaseModel):
    currency: str | None = None
    price_per_kg: float | None = None
    kwh_price: float | None = None
    watts: dict[str, float] | None = None
    low_grams: float | None = None


class Spools:
    def __init__(self, db_path: Path, store, hub=None):
        self.store = store
        self.hub = hub
        self._lock = threading.RLock()
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.commit()
        self._pushed: dict[tuple[str, int], float] = {}  # (printer, toolhead) -> grace deadline
        self._pending: dict[tuple[str, int], int] = {}  # waiting for a print to end: -> spool id
        self._suspect: dict[tuple[str, int], float] = {}  # head showing another spool: -> since when

    # ------------------------------------------------------------ settings
    def settings(self) -> dict:
        saved = self.store.get("spool_settings", {}) or {}
        out = {**DEFAULT_SETTINGS, **saved}
        out["watts"] = {**DEFAULT_SETTINGS["watts"], **(saved.get("watts") or {})}
        return out

    def update_settings(self, patch: SettingsIn) -> dict:
        s = self.settings()
        for k, v in patch.model_dump(exclude_none=True).items():
            if k == "watts":
                for pid, w in v.items():
                    if w < 0 or w > 5000:
                        raise ValueError("Watts must be between 0 and 5000")
                    s["watts"][pid] = float(w)
            elif k == "currency":
                s[k] = v.strip()[:4]
            else:
                if v < 0:
                    raise ValueError(f"{k} can't be negative")
                s[k] = float(v)
        self.store.set("spool_settings", s)
        return s

    # ------------------------------------------------------------ spools
    def _row(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        d["auto"] = bool(d["auto"])
        d["archived"] = bool(d["archived"])
        d.pop("seen", None)
        s = self.settings()
        d["price_per_kg"] = self._per_kg(r, s)
        d["low"] = d["remaining_g"] < s["low_grams"]
        d["label"] = self._label(d)
        return d

    @staticmethod
    def _label(d) -> str:
        return d.get("name") or " ".join(x for x in (d.get("vendor"), d.get("material")) if x) or f"Spool {d['id']}"

    @staticmethod
    def _per_kg(r, s) -> float:
        if r["price"] is not None and r["total_g"]:
            return r["price"] / r["total_g"] * 1000
        return s["price_per_kg"]

    def list(self, include_archived: bool = False) -> list[dict]:
        self.sync()
        q = "SELECT * FROM spools" + ("" if include_archived else " WHERE archived = 0") + " ORDER BY archived, printer IS NULL, printer, toolhead, id"
        with self._lock:
            return [self._row(r) for r in self._db.execute(q)]

    def get(self, sid: int) -> dict:
        with self._lock:
            r = self._db.execute("SELECT * FROM spools WHERE id = ?", (sid,)).fetchone()
        if not r:
            raise KeyError(sid)
        return self._row(r)

    def create(self, data: SpoolIn) -> dict:
        d = data.model_dump(exclude_none=True)
        total = float(d.get("total_g") or 1000)
        if total <= 0:
            raise ValueError("Filament on a full spool must be more than 0 g")
        remaining = float(d.get("remaining_g", total))
        now = time.time()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO spools (name, vendor, material, color, total_g, remaining_g, empty_g, price, auto, note, created, updated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (d.get("name", "").strip(), d.get("vendor", "").strip(), d.get("material", "").strip().upper(),
                 _norm_color(d.get("color", "")), total, max(0.0, remaining), float(d.get("empty_g", 200)),
                 d.get("price"), int(d.get("auto", True)), d.get("note", ""), now, now),
            )
            self._db.commit()
            sid = cur.lastrowid
        self.sync()
        return self.get(sid)

    def update(self, sid: int, data: SpoolIn) -> dict:
        self.get(sid)
        d = data.model_dump(exclude_unset=True)
        sets, vals = [], []
        for k, v in d.items():
            if k in ("auto", "archived"):
                v = int(bool(v))
            elif k == "material":
                v = (v or "").strip().upper()
            elif k == "color":
                v = _norm_color(v or "")
            elif k in ("name", "vendor", "note"):
                v = (v or "").strip()
            elif k in ("total_g", "remaining_g", "empty_g"):
                if v is None or v < 0:
                    raise ValueError(f"{k} must be 0 or more")
            elif k == "price" and v is not None and v < 0:
                raise ValueError("Price can't be negative")
            sets.append(f"{k} = ?")
            vals.append(v)
        if d.get("archived"):
            sets += ["printer = NULL", "toolhead = NULL", "seen = NULL"]
        if sets:
            with self._lock:
                self._db.execute(f"UPDATE spools SET {', '.join(sets)}, updated = ? WHERE id = ?", (*vals, time.time(), sid))
                self._db.commit()
        return self.get(sid)

    def delete(self, sid: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM spools WHERE id = ?", (sid,))
            self._db.commit()

    def weigh(self, sid: int, w: WeighIn) -> dict:
        sp = self.get(sid)
        if w.remaining_g is not None:
            left = w.remaining_g
        elif w.gross_g is not None:
            left = w.gross_g - sp["empty_g"]
        else:
            raise ValueError("Give the scale reading or the grams left")
        left = max(0.0, round(left, 1))
        with self._lock:
            self._db.execute("UPDATE spools SET remaining_g = ?, updated = ? WHERE id = ?", (left, time.time(), sid))
            self._db.commit()
        log.info("spool %s weighed: %.1f g left (was %.1f)", sid, left, sp["remaining_g"])
        return self.get(sid)

    # ------------------------------------------------------------ toolheads
    def _heads(self, printer_id: str) -> dict:
        p = self.hub.get(printer_id) if self.hub else None
        if not p or not p.status.online:
            return {}
        return {t.index: t for t in p.status.toolheads}

    def assign(self, sid: int, a: AssignIn) -> dict:
        self.get(sid)
        with self._lock:
            if a.printer is None:
                # Off the printer by hand: remember where from, so the next sync
                # doesn't put it straight back on the same toolhead.
                cur = self._db.execute("SELECT printer, toolhead, seen FROM spools WHERE id = ?", (sid,)).fetchone()
                mark = f"off|{cur['printer']}|{cur['toolhead']}|{cur['seen']}" if cur["printer"] else None
                self._db.execute("UPDATE spools SET printer = NULL, toolhead = NULL, seen = ?, updated = ? WHERE id = ?",
                                 (mark, time.time(), sid))
                self._db.commit()
                return self.get(sid)
            if a.toolhead is None or a.toolhead < 0:
                raise ValueError("Pick a toolhead")
            if self.hub and not self.hub.get(a.printer):
                raise ValueError("No such printer")
            head = self._heads(a.printer).get(a.toolhead)
            seen = _sig(head) if head else None
            self._db.execute("UPDATE spools SET printer = NULL, toolhead = NULL, seen = NULL WHERE printer = ? AND toolhead = ?",
                             (a.printer, a.toolhead))
            self._db.execute("UPDATE spools SET printer = ?, toolhead = ?, seen = ?, archived = 0, updated = ? WHERE id = ?",
                             (a.printer, a.toolhead, seen, time.time(), sid))
            self._db.commit()
        out = self.get(sid)
        out["printer_note"] = self.push(a.printer, a.toolhead, out)
        return out

    # ------------------------------------------------------------ tell the printer
    def push(self, printer_id: str, toolhead: int, spool: dict) -> str:
        """Set the toolhead's filament type and colour on the printer to this
        spool's, so the printer (and its Resume checks) know what's loaded.
        Leaves alone a head whose RFID tag was read, and one that already
        reports the same thing. Waits for a running print to end. Returns a
        short note for the person ("" when nothing needed doing)."""
        p = self.hub.get(printer_id) if self.hub else None
        if not p or not spool.get("material"):
            return ""
        key = (printer_id, toolhead)
        self._pending.pop(key, None)
        if not p.status.online:
            return ""
        head = {t.index: t for t in p.status.toolheads}.get(toolhead)
        kind = base_type(spool["material"])
        try:
            color = _norm_color(spool.get("color") or "")
        except ValueError:
            color = ""
        if head is not None:
            if head.tagged and head.type:
                return f"Kept the printer's RFID reading ({head.type}) for {head.label or f'T{toolhead + 1}'}."
            same = head.type and same_material(head.type, kind) and \
                (not color or (color_distance(color, head.color) or 999) <= 30)
            if same:
                return ""
        if p.status.state in BUSY:
            self._pending[key] = spool["id"]
            return "The printer is busy; it'll be told about this spool when the print ends."
        name = head.label if head and head.label else f"T{toolhead + 1}"
        self._pushed[key] = time.monotonic() + PUSH_GRACE
        try:
            p.set_filament(toolhead, kind, spool.get("vendor") or "", color)
        except Exception as exc:  # noqa: BLE001 - the spool is placed either way
            self._pushed.pop(key, None)
            log.info("couldn't set %s %s to spool %s: %s", printer_id, name, spool["id"], exc)
            msg = str(exc)
            if "rfid" in msg.lower() or "official" in msg.lower():
                return f"The printer kept its RFID reading for {name}."
            return f"Couldn't set {name} on the printer: {msg}"
        log.info("%s %s set to %s %s from spool %s", printer_id, name, kind, color, spool["id"])
        return f"Set {name} on the printer to {kind}{' ' + color if color else ''}."

    def _retry_pending(self, pid: str) -> None:
        p = self.hub.get(pid) if self.hub else None
        if not p or p.status.state in BUSY or not p.status.online:
            return
        for (ppid, idx), sid in list(self._pending.items()):
            if ppid != pid:
                continue
            self._pending.pop((ppid, idx), None)
            try:
                s = self.get(sid)
            except Exception:  # noqa: BLE001 - deleted meanwhile
                continue
            if s.get("printer") == pid and s.get("toolhead") == idx:
                self.push(pid, idx, s)

    def sync(self) -> None:
        """Follow spool swaps on every online printer."""
        if not self.hub:
            return
        for pid in list(self.hub.printers):
            self.sync_printer(pid)

    def sync_printer(self, pid: str) -> None:
        """Follow spool swaps on one printer (also run after each of its polls)."""
        try:
            self._sync_printer(pid)
        except Exception as exc:  # noqa: BLE001 - never break a page or a poll over this
            log.warning("spool sync for %s failed: %s", pid, exc)

    def _sync_printer(self, pid: str) -> None:
        heads = self._heads(pid)
        if not heads:
            return
        p = self.hub.get(pid)
        if not getattr(p.status, "heads_settled", True):
            return  # half a report (Bambu AMS): trays may look empty for a moment
        now = time.monotonic()
        with self._lock:
            changed = False
            rows = {r["toolhead"]: r for r in self._db.execute("SELECT * FROM spools WHERE printer = ?", (pid,))}
            for idx, r in rows.items():
                t = heads.get(idx)
                if t is None:
                    continue
                key = (pid, idx)
                sig = _sig(t)
                if r["seen"] is None or (r["seen"] != sig and self._pushed.get(key, 0) > now):
                    # Newly placed, or we just told the printer about this spool
                    # (its new report is ours).
                    self._suspect.pop(key, None)
                    self._db.execute("UPDATE spools SET seen = ? WHERE id = ?", (sig, r["id"]))
                    changed = True
                elif r["seen"].split("|")[0] == "" and t.type and t.loaded is not False and not r["seen"].startswith("off|"):
                    # Placed by hand on an empty slot, then the filament went in.
                    self._suspect.pop(key, None)
                    self._db.execute("UPDATE spools SET seen = ? WHERE id = ?", (sig, r["id"]))
                    changed = True
                elif _same_spool(r["seen"], t):
                    self._suspect.pop(key, None)
                elif now - self._suspect.setdefault(key, now) >= SWAP_CONFIRM:
                    # A different spool (or none) for a while now, not just one odd report.
                    self._suspect.pop(key, None)
                    log.info("%s T%d changed (%s -> %s); spool %s back on the shelf", pid, idx + 1, r["seen"], sig, r["id"])
                    self._db.execute("UPDATE spools SET printer = NULL, toolhead = NULL, seen = NULL, updated = ? WHERE id = ?",
                                     (time.time(), r["id"]))
                    rows[idx] = None
                    changed = True
                else:
                    rows[idx] = r  # still ours until the change holds
            free = [dict(r) for r in self._db.execute(
                "SELECT * FROM spools WHERE printer IS NULL AND archived = 0 AND auto = 1 AND remaining_g > 0")]
            for idx, t in sorted(heads.items()):
                if rows.get(idx) is not None or t.loaded is False or not t.type:
                    continue
                skip = f"off|{pid}|{idx}|{_sig(t)}"
                best = self._best_match(t, [s for s in free if s["seen"] != skip])
                if best is None:
                    continue
                free.remove(best)
                log.info("%s T%d: matched spool %s (%s)", pid, idx + 1, best["id"], self._label(best))
                self._db.execute("UPDATE spools SET printer = ?, toolhead = ?, seen = ?, updated = ? WHERE id = ?",
                                 (pid, idx, _sig(t), time.time(), best["id"]))
                changed = True
            if changed:
                self._db.commit()
        if self._pending:
            self._retry_pending(pid)

    @staticmethod
    def _best_match(t, free: list[dict]) -> dict | None:
        """Same material, colour within a small distance, brand if both say one.
        Among equals, the most used spool goes first (it is the one most likely
        to have been loaded already)."""
        scored = []
        for s in free:
            if not s["material"] or not same_material(s["material"], t.type):
                continue
            if s["vendor"] and t.vendor and _material(s["vendor"]) not in _material(t.vendor) \
                    and _material(t.vendor) not in _material(s["vendor"]):
                continue
            dist = color_distance(s["color"], t.color)
            if dist is None:
                if s["color"] and t.color:
                    continue
                dist = 60.0  # one side has no colour: a weak match
            if dist > 80:
                continue
            scored.append((dist, s["remaining_g"], s["id"], s))
        if not scored:
            return None
        scored.sort(key=lambda x: x[:3])
        return scored[0][3]

    def fill_heads(self, printer_id: str, heads: list) -> None:
        """Show the spool on a toolhead as what's loaded there: its material and
        brand, and its colour unless one was set by hand on the Printers page.
        (For a spool without a tag the printer doesn't know what it is.)"""
        with self._lock:
            rows = {r["toolhead"]: dict(r) for r in self._db.execute(
                "SELECT * FROM spools WHERE printer = ? AND archived = 0", (printer_id,))}
        for t in heads:
            s = rows.get(t.index)
            if not s:
                continue
            t.spool = self._label(s)
            if s["material"]:
                t.type = s["material"]
                t.vendor = s["vendor"] or ""
                t.loaded = True
            try:
                col = _norm_color(s["color"] or "")
            except ValueError:
                col = ""
            if col and not t.custom_color:
                t.color = col

    def on_head(self, printer_id: str, toolhead: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM spools WHERE printer = ? AND toolhead = ?", (printer_id, toolhead)).fetchone()
        return self._row(r) if r else None

    # ------------------------------------------------------------ cost
    def power_cost(self, printer_id: str, seconds: float | None) -> float:
        s = self.settings()
        if not seconds or not s["kwh_price"]:
            return 0.0
        watts = s["watts"].get(printer_id, 120.0)
        return watts * seconds / 3600 / 1000 * s["kwh_price"]

    def per_kg_for(self, material: str) -> float:
        """Average price of the spools of this material, else the default."""
        s = self.settings()
        with self._lock:
            rows = self._db.execute("SELECT * FROM spools WHERE price IS NOT NULL AND total_g > 0").fetchall()
        prices = [self._per_kg(r, s) for r in rows if same_material(r["material"], material) and r["material"]]
        return sum(prices) / len(prices) if prices else s["price_per_kg"]

    def pricing(self) -> dict:
        """What the browser needs to estimate a file's cost by itself."""
        s = self.settings()
        mats: dict[str, list[float]] = {}
        with self._lock:
            rows = self._db.execute("SELECT * FROM spools WHERE price IS NOT NULL AND total_g > 0").fetchall()
        for r in rows:
            if r["material"]:
                mats.setdefault(_material(r["material"]), []).append(self._per_kg(r, s))
        return {**s, "materials": {k: sum(v) / len(v) for k, v in mats.items()}}

    def charge_job(self, job_key: str, printer_id: str, usage: list[dict], seconds: float | None = None,
                   deduct: bool = True) -> dict:
        """Take a finished job's filament off its spools, once per ``job_key``.

        ``usage`` is [{"toolhead": 0-based, "grams": float, "type": optional material}],
        already scaled to how much was printed. Returns grams and cost.
        """
        with self._lock:
            old = self._db.execute("SELECT result FROM spool_charges WHERE job_key = ?", (job_key,)).fetchone()
            if old:
                return json.loads(old[0])
            if deduct and self.hub:
                self._sync_printer(printer_id)
            s = self.settings()
            by_tool = []
            for u in usage:
                g = max(0.0, float(u.get("grams") or 0))
                idx = int(u.get("toolhead", 0))
                r = self._db.execute("SELECT * FROM spools WHERE printer = ? AND toolhead = ?", (printer_id, idx)).fetchone()
                if r:
                    per_kg = self._per_kg(r, s)
                    if deduct and g:
                        self._db.execute("UPDATE spools SET remaining_g = MAX(0, remaining_g - ?), updated = ? WHERE id = ?",
                                         (g, time.time(), r["id"]))
                    spool = {"spool_id": r["id"], "spool_name": self._label(dict(r))}
                else:
                    per_kg = self.per_kg_for(u.get("type", ""))
                    spool = {"spool_id": None, "spool_name": None}
                by_tool.append({"toolhead": idx, "grams": round(g, 2), **spool, "cost": round(g / 1000 * per_kg, 4)})
            fil = sum(b["cost"] for b in by_tool)
            power = self.power_cost(printer_id, seconds)
            result = {
                "grams": round(sum(b["grams"] for b in by_tool), 2),
                "filament_cost": round(fil, 2),
                "power_cost": round(power, 2),
                "cost": round(fil + power, 2),
                "currency": s["currency"],
                "by_tool": by_tool,
                "deducted": deduct,
            }
            self._db.execute("INSERT INTO spool_charges VALUES (?, ?, ?, ?)",
                             (job_key, printer_id, time.time(), json.dumps(result)))
            self._db.commit()
        if deduct:
            log.info("charged %s: %.1f g, %s%.2f", job_key, result["grams"], s["currency"], result["cost"])
        return result

    def on_print_finished(self, rec: dict, history=None) -> dict:
        """Print history calls this once per ended job (see app.history)."""
        # Success = the whole file. Cancelled/failed = as far as it got; when
        # that isn't known, charge it all (better to warn about a spool early).
        frac = used_fraction(rec)
        printer_id = rec.get("printer", "")

        def head(f):
            t = f.get("toolhead")
            if t is None and "toolhead" in f:  # printer didn't say which tray: find the spool by look
                return self.head_for(printer_id, f.get("type", ""), f.get("color", ""))
            return int(t if t is not None else (f.get("slot") or 0))

        usage = [
            {"toolhead": head(f), "grams": (f.get("grams") or 0) * frac,
             "type": f.get("type", "")}
            for f in rec.get("filament") or []
        ]
        key = rec.get("job_key") or f"{rec.get('printer')}:{rec.get('job_id') or rec.get('id')}"
        res = self.charge_job(key, rec.get("printer", ""), usage, seconds=rec.get("duration"),
                              deduct=not rec.get("backfill"))
        if history is not None and rec.get("id") is not None:
            fil = []
            src = {head(f): f for f in rec.get("filament") or []}
            for b in res["by_tool"]:
                fil.append({**src.get(b["toolhead"], {}), **b})
            history.set_usage(rec["id"], grams=res["grams"], cost=res["cost"], filament=fil)
        return res

    def head_for(self, printer_id: str, material: str, color: str) -> int:
        """Toolhead of the loaded spool that looks like this filament
        (same material, nearest colour), or -1 when none is close."""
        with self._lock:
            rows = self._db.execute(
                "SELECT toolhead, material, color FROM spools WHERE printer = ? AND archived = 0", (printer_id,)
            ).fetchall()
        best, best_d = -1, MATCH_COLOR
        for r in rows:
            if material and not same_material(material, r["material"]):
                continue
            d = color_distance(color, r["color"])
            if d is not None and d <= best_d:
                best, best_d = int(r["toolhead"]), d
        return best

    # ------------------------------------------------------------ print dialog
    def check_tools(self, printer_id: str, rows: list[dict]) -> list[str]:
        """Add the spool on each toolhead to the print dialog's rows and warn
        when it hasn't enough filament left. Rows come from printers.api.preflight."""
        self.sync()
        need: dict[int, float] = {}
        for row in rows:
            need[row["index"]] = need.get(row["index"], 0.0) + float((row.get("file") or {}).get("grams") or 0)
        warnings = []
        for row in rows:
            sp = self.on_head(printer_id, row["index"])
            if not sp:
                row["spool"] = None
                continue
            row["spool"] = {"id": sp["id"], "label": sp["label"], "remaining_g": round(sp["remaining_g"], 1)}
            n = need.pop(row["index"], None)
            if n and n > sp["remaining_g"]:
                row["ok"] = False
                warnings.append(
                    f"T{row['index'] + 1}: {sp['label']} has about {sp['remaining_g']:.0f} g left, "
                    f"but this print needs {n:.0f} g"
                )
        return warnings


def used_fraction(rec: dict) -> float:
    """How much of a finished job's filament was used. Success = all of it;
    cancelled/failed = as far as it got. When that isn't known, all of it if
    it printed for a while (better to warn about a spool early), none if it
    never printed at all."""
    if rec.get("status") == "success":
        return 1.0
    progress = rec.get("progress")
    if progress is not None:
        return max(0.0, min(1.0, float(progress)))
    return 1.0 if (rec.get("duration") or 0) > 60 else 0.0


def _norm_color(c: str) -> str:
    c = (c or "").strip().upper()
    if not c:
        return ""
    if not c.startswith("#"):
        c = "#" + c
    if len(c) >= 7 and all(ch in "0123456789ABCDEF" for ch in c[1:7]):
        return c[:7]
    raise ValueError("Colour must look like #RRGGBB")


def make_router(spools: Spools) -> APIRouter:
    router = APIRouter(prefix="/api/spools")

    def guard(fn, *a):
        try:
            return fn(*a)
        except KeyError:
            raise HTTPException(404, "No such spool") from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("")
    def list_spools(archived: bool = False):
        return {"spools": spools.list(archived), "settings": spools.settings()}

    @router.post("")
    def create(body: SpoolIn):
        return guard(spools.create, body)

    @router.get("/pricing")
    def pricing():
        return spools.pricing()

    @router.put("/settings")
    def put_settings(body: SettingsIn):
        return guard(spools.update_settings, body)

    @router.get("/{sid}")
    def one(sid: int):
        return guard(spools.get, sid)

    @router.put("/{sid}")
    def update(sid: int, body: SpoolIn):
        return guard(spools.update, sid, body)

    @router.delete("/{sid}")
    def delete(sid: int):
        guard(spools.get, sid)
        spools.delete(sid)
        return {"ok": True}

    @router.post("/{sid}/weigh")
    def weigh(sid: int, body: WeighIn):
        return guard(spools.weigh, sid, body)

    @router.post("/{sid}/assign")
    def assign(sid: int, body: AssignIn):
        return guard(spools.assign, sid, body)

    return router
