"""Part sections: sort a model's files (STLs, FreeCAD/OpenSCAD sources) into
named groups such as "Single gang" / "Double gang", by hand.

A model with its own folder keeps them in ``pantry-sections.json`` in that
folder, next to its files, so they travel with the files (a sync or a backup
of the library keeps them). Models made of loose files in a category folder
have no folder of their own; theirs go in the app's database.

The file holds the section order and which section each file is in, keyed by
the file's path inside the model folder::

    {"order": ["Single gang", "Double gang"],
     "files": {"SingleGang_Outlet.FCStd": "Single gang"}}

An STL made from a FreeCAD/OpenSCAD source (``generated/<source> - <name>.stl``
or ``<source>.stl``) that hasn't been put in a section itself shows in its
source's section, so sorting the sources sorts what Customize makes.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .store import Store

FILE_NAME = "pantry-sections.json"
DB_KEY = "part_sections"
MAX_SECTIONS = 50
MAX_LEN = 60


def clean_section(name) -> str:
    name = re.sub(r"[\x00-\x1f/\\]+", " ", str(name or ""))
    return re.sub(r"\s+", " ", name).strip()[:MAX_LEN].strip()


def _clean(data) -> dict:
    data = data if isinstance(data, dict) else {}
    order: list[str] = []
    for s in data.get("order") or []:
        c = clean_section(s)
        if c and c.lower() not in (o.lower() for o in order):
            order.append(c)
    files: dict[str, str] = {}
    raw = data.get("files") or {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            c = clean_section(v)
            if not (k and c):
                continue
            same = next((o for o in order if o.lower() == c.lower()), None)
            if not same:
                order.append(c)
                same = c
            files[str(k)] = same
    return {"order": order[:MAX_SECTIONS], "files": files}


def _stem(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


class Sections:
    def __init__(self, store: Store, library: Path):
        self.store = store
        self.library = library

    # -- where a model's sections live
    def _folder(self, m) -> Path | None:
        return None if "#" in m.relpath else self.library / m.relpath

    def _key(self, m, f) -> str:
        """A file's key: its path inside the model folder (library path for loose files)."""
        if "#" in m.relpath:
            return f.relpath
        prefix = m.relpath.rstrip("/") + "/"
        return f.relpath[len(prefix):] if f.relpath.startswith(prefix) else f.relpath

    def load(self, m) -> dict:
        folder = self._folder(m)
        if folder is None:
            return _clean((self.store.get(DB_KEY, {}) or {}).get(m.id))
        try:
            return _clean(json.loads((folder / FILE_NAME).read_text("utf-8")))
        except (OSError, ValueError):
            return _clean(None)

    def save(self, m, data: dict) -> dict:
        data = _clean(data)
        folder = self._folder(m)
        if folder is None:
            all_ = self.store.get(DB_KEY, {}) or {}
            if data["order"]:
                all_[m.id] = data
            else:
                all_.pop(m.id, None)
            self.store.set(DB_KEY, all_)
            return data
        path = folder / FILE_NAME
        if not data["order"]:
            path.unlink(missing_ok=True)
            return data
        if not os.access(folder, os.W_OK | os.X_OK):
            raise PermissionError(folder)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")
        os.replace(tmp, path)
        return data

    # -- what the model page gets
    def view(self, m) -> dict:
        """{"order": [...], "files": {file_id: {"section", "inherited"}}} for the model's live files."""
        data = self.load(m)
        out: dict[str, dict] = {}
        sources = []  # (stem lower, section) of parametric sources with a section
        for f in m.files:
            sec = data["files"].get(self._key(m, f))
            if sec:
                out[f.id] = {"section": sec, "inherited": False}
                if f.kind in ("fcstd", "scad"):
                    sources.append((_stem(f.name).lower(), sec))
        sources.sort(key=lambda s: -len(s[0]))  # longest name wins
        for f in m.files:
            if f.id in out or f.kind != "stl":
                continue
            stem = _stem(f.name).lower()
            for src, sec in sources:
                if stem == src or stem.startswith(src + " - "):
                    out[f.id] = {"section": sec, "inherited": True}
                    break
        return {"order": data["order"], "files": out}

    # -- changes
    def move(self, m, file_ids: list[str], section: str) -> dict:
        """Put the files in ``section`` (made if new); '' takes them out of any section."""
        data = self.load(m)
        sec = clean_section(section)
        if sec:
            same = next((o for o in data["order"] if o.lower() == sec.lower()), None)
            if same:
                sec = same
            elif len(data["order"]) >= MAX_SECTIONS:
                raise ValueError("Too many sections")
            else:
                data["order"].append(sec)
        by_id = {f.id: f for f in m.files}
        for fid in file_ids:
            f = by_id.get(fid)
            if not f:
                continue
            key = self._key(m, f)
            if sec:
                data["files"][key] = sec
            else:
                data["files"].pop(key, None)
        return self.save(m, data)

    def rename(self, m, old: str, new: str) -> dict:
        data = self.load(m)
        old_c, new_c = clean_section(old), clean_section(new)
        if not new_c:
            raise ValueError("Section name can't be empty")
        hit = next((o for o in data["order"] if o.lower() == old_c.lower()), None)
        if not hit:
            raise KeyError(old)
        target = next((o for o in data["order"] if o.lower() == new_c.lower() and o != hit), None)
        if target:  # renaming onto another section merges the two
            data["order"].remove(hit)
        else:
            target = new_c
            data["order"][data["order"].index(hit)] = new_c
        data["files"] = {k: (target if v == hit else v) for k, v in data["files"].items()}
        return self.save(m, data)

    def remove(self, m, name: str) -> dict:
        """Delete a section; its files go back to unsorted (no file is touched)."""
        data = self.load(m)
        hit = next((o for o in data["order"] if o.lower() == clean_section(name).lower()), None)
        if hit:
            data["order"].remove(hit)
            data["files"] = {k: v for k, v in data["files"].items() if v != hit}
        return self.save(m, data)

    def reorder(self, m, order: list[str]) -> dict:
        data = self.load(m)
        want = [clean_section(o).lower() for o in order]
        data["order"].sort(key=lambda o: want.index(o.lower()) if o.lower() in want else len(want))
        return self.save(m, data)

    def migrate_paths(self, m, renames: dict[str, str]) -> None:
        """Keep a file's section when it's renamed in place (old key -> new key)."""
        data = self.load(m)
        changed = False
        for old, new in renames.items():
            if old in data["files"]:
                data["files"][new] = data["files"].pop(old)
                changed = True
        if changed:
            self.save(m, data)
