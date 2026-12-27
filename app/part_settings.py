"""Print settings that belong to a part: what it should be printed with, such
as 6 walls and 40% infill in PETG.

A part (STL or project 3MF) can have its own; the model can have some for
every part without, also ones Customize makes later. Slicing here puts them on
the part's object (not the whole plate), so parts with different settings can
share a plate, and "Download with settings" writes the same into a 3MF for a
desktop slicer. The printer, process and filament presets stay the picked ones.

So only settings an object or part can have of its own are offered: those with
a "scope" in process_catalog.json. The filament is a reminder: the slice
dialog says so when something else is loaded.

Kept in the app's database by file id / model id, like the print orientation:
a rename or move carries them over.
"""

from __future__ import annotations

import re

from fastapi import HTTPException

from . import process_settings as PS
from .store import Store

KEY = "part_print_settings"
MAX_FILAMENT = 40
MAX_NOTE = 300


def _text(value, limit: int) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f]+", " ", str(value or ""))).strip()[:limit]


def clean(value: dict) -> dict:
    overrides = PS.normalise(value.get("overrides"))
    for key in overrides:
        if not PS.catalog()[key].get("scope"):
            raise HTTPException(400, f"{PS.catalog()[key]['label']} counts for the whole plate, not for one part. "
                                     "Set it in the slice window")
    return {"overrides": {k: v[0] if isinstance(v, list) else v for k, v in overrides.items()},
            "filament": _text(value.get("filament"), MAX_FILAMENT), "note": _text(value.get("note"), MAX_NOTE)}


def split_scopes(overrides: dict | None) -> dict:
    """{"object": {..}, "part": {..}} as the slicer wants them ({} for none)."""
    out: dict[str, dict] = {}
    for key, value in (overrides or {}).items():
        scope = PS.catalog().get(key, {}).get("scope")
        if scope:
            out.setdefault(scope, {})[key] = value
    return out


class PartSettings:
    def __init__(self, store: Store):
        self.store = store

    def all(self) -> dict[str, dict]:
        return self.store.get(KEY, {}) or {}

    def of(self, file_id: str, model_id: str = "") -> dict | None:
        """The part's own settings, else its model's; None when there are none."""
        data = self.all()
        if file_id in data:
            return {**data[file_id], "source": "part"}
        return {**data[model_id], "source": "model"} if model_id in data else None

    def view(self, m) -> dict:
        """{"model": .., "parts": {file id: ..}} for the model page: only what was saved."""
        data = self.all()
        return {"model": data.get(m.id), "parts": {f.id: data[f.id] for f in m.files if f.id in data}}

    def set(self, key: str, value: dict | None) -> dict | None:
        """``None`` forgets them. An empty one is kept: "nothing special for
        this part", also when its model has settings."""
        entry = clean(value) if value is not None else None
        data = self.all()
        if entry is None:
            data.pop(key, None)
        else:
            data[key] = entry
        self.store.set(KEY, data)
        return entry

    def forget(self, *keys: str) -> None:
        data = self.all()
        if any([data.pop(k, None) is not None for k in keys]):
            self.store.set(KEY, data)

    def migrate(self, ids: dict[str, str]) -> None:
        """Files or models renamed or moved: old id -> new id."""
        data = self.all()
        moved = {new: data.pop(old) for old, new in ids.items() if old in data and old != new}
        if moved:
            data.update(moved)
            self.store.set(KEY, data)
