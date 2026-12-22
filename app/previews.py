"""Small WebP copies of the library's pictures, for cards and lists.

Photos in the library are often several MB each, far more than a card needs and
slow to load away from home. The originals are never touched: a small copy is
made the first time it is asked for (or by the background scan) and kept in
data/previews. The copy's name carries the original's size and time, so a
replaced picture gets a new one.
"""

from __future__ import annotations

import io
import logging
import os
import threading
from pathlib import Path

from PIL import Image, ImageOps

log = logging.getLogger("printpantry")

VERSION = 1  # bump to remake every preview
CARD = 480  # shorter side in pixels: sharp on a card, also on high-density screens
LARGE = 1280
SIZES = (CARD, LARGE)
QUALITY = 78
MAX_ASPECT = 3  # a very long picture is limited to this many times the shorter side


def snap(width: int) -> int:
    """The stored size to use for a requested width."""
    return next((s for s in SIZES if width <= s), SIZES[-1])


def shrink(source: Path | bytes, size: int) -> bytes:
    with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as im:
        w, h = im.size
        scale = min(1, size / min(w, h), size * MAX_ASPECT / max(w, h))
        box = (max(1, round(w * scale)), max(1, round(h * scale)))
        sideways = im.getexif().get(0x0112, 1) >= 5  # phone photos stored on their side
        im.draft("RGB", box)  # JPEG only: decode at reduced size, much less memory
        im = ImageOps.exif_transpose(im)
        if sideways:
            box = box[::-1]
        im = im.convert("RGBA" if im.has_transparency_data else "RGB")
        im = im.resize(box, Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, "WEBP", quality=QUALITY, method=4)
        return out.getvalue()


class Previews:
    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        # One at a time: a large photo takes a lot of memory to decode.
        self._lock = threading.Lock()

    def path(self, file_id: str, size: int, plate: int, stat: os.stat_result) -> Path:
        return self.folder / f"{file_id}-{size}-{plate}-{stat.st_mtime_ns}-{stat.st_size}-v{VERSION}.webp"

    def get(self, file_id: str, source: Path, size: int, plate: int = 1, load=None) -> Path | None:
        """The small copy of ``source``, made now if needed. ``load`` returns the
        picture's bytes when it sits inside the file (a 3MF or G-code). None when
        there is no picture, or it can't be read or made smaller."""
        target = self.path(file_id, size, plate, source.stat())
        if not target.is_file():
            with self._lock:
                if not target.is_file():
                    self._make(file_id, source, size, plate, load, target)
        return target if target.stat().st_size else None

    def _make(self, file_id, source, size, plate, load, target) -> None:
        data = b""  # an empty file remembers "use the original"
        try:
            original = load() if load else source
            if original:
                small = shrink(original, size)
                if small and len(small) < (len(original) if load else source.stat().st_size):
                    data = small
        except Exception as exc:  # a damaged or odd picture must not break the page
            log.warning("no small preview for %s: %s", source.name, exc)
        for old in self.folder.glob(f"{file_id}-{size}-{plate}-*.webp"):
            old.unlink(missing_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)

    def prune(self, file_ids) -> None:
        """Drop copies of files that left the library (print photos, "h...", stay)."""
        for p in self.folder.glob("*.webp"):
            if not p.name.startswith("h") and p.name.split("-", 1)[0] not in file_ids:
                p.unlink(missing_ok=True)
