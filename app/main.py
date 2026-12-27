"""Print Pantry web app: JSON API plus the static single-page UI."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import filecmp
import shutil
import secrets
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, formats, toolpath
from .auth import COOKIE, MAX_AGE, Auth, LoginLimiter, client_ip, is_https, is_private
from .calibration import CalibrationStore
from .calibration import make_router as calibration_router
from .config import Settings
from .guides import Guides
from .guides import make_router as guides_router
from .history import History
from .history import make_router as history_router
from .importer import SOURCE_FILE, Importer, ImportError_, safe_name, suggest_category
from .parametric import make_router as parametric_router
from .previews import CARD, Previews, snap
from .printers import PrinterHub
from .printers.api import make_router as printers_router
from .scanner import UNCATEGORIZED, Scanner, make_id
from .sections import Sections
from .spools import Spools
from .spools import make_router as spools_router
from .usage import make_router as usage_router
from .slicing import SlicerClient, client_from_env
from .slicing import make_router as slicer_router
from .store import Store
from .wiki import make_router as wiki_router
from .tags import Tags, clean_tag
from .orientation import Orientations
from .orientation import clean as clean_orientation
from .part_settings import PartSettings, split_scopes

log = logging.getLogger("printpantry")
STATIC = Path(__file__).parent / "static"
MAX_RENDER_BYTES = 2 * 1024 * 1024
MAX_REPLACE_BYTES = 1024 * 1024 * 1024


def looks_like_stl(head: bytes, size: int) -> bool:
    """Binary STL: 80-byte header, triangle count, 50 bytes per triangle.
    ASCII STL starts with "solid"."""
    if size >= 84 and len(head) >= 84:
        count = int.from_bytes(head[80:84], "little")
        if count and 84 + 50 * count == size:
            return True
    return head.lstrip().lower().startswith(b"solid")
# Files whose picture the browser renders and stores: STLs, sliced files
# without their own thumbnail (drawn from the toolpath), and project 3MFs
# without a plate picture (drawn from their meshes).
RENDERED = ("stl", "gcode", "sliced3mf", "project3mf")


def unchanged(request: Request, response: Response) -> Response:
    """Answer "304 not modified" when the browser already holds this version, so
    a revisit doesn't send the file again."""
    etag = response.headers.get("etag")
    sent = request.headers.get("if-none-match", "")
    # The front door's compression marks tags as weak (W/"...").
    if etag and etag in [t.strip().removeprefix("W/") for t in sent.split(",")]:
        keep = {k: v for k, v in response.headers.items() if k in ("etag", "cache-control", "last-modified")}
        return Response(status_code=304, headers=keep)
    return response


BUILD_ID = f"{time.time():.0f}"

SLICERS = ("snapmaker", "bambu")
READY = "ready-"  # a signed link to a part's 3MF with print settings, not the file itself


class Prefs(BaseModel):
    slicer: str | None = None


class TagsBody(BaseModel):
    tags: list[str]


class OrientationBody(BaseModel):
    matrix: list[float] | None = None


class PrintSettingsBody(BaseModel):
    """What a part should be printed with. ``clear`` forgets it (a part then
    follows the model's settings, if it has them)."""
    overrides: dict = {}
    filament: str = ""
    note: str = ""
    clear: bool = False


class RenameBody(BaseModel):
    name: str


class SectionsBody(BaseModel):
    """move: file_ids into section ('' = out of any section); rename: section -> new_name;
    remove: delete section (files become unsorted); reorder: order."""
    action: str = "move"
    file_ids: list[str] = []
    section: str = ""
    new_name: str = ""
    order: list[str] = []


class CategoryChangeBody(BaseModel):
    category: str


class ImportBody(BaseModel):
    url: str
    category: str = ""
    name: str = ""
    tags: list[str] = []


class ImportSettings(BaseModel):
    makerworld_token: str | None = None
    thingiverse_token: str | None = None


class SignIn(BaseModel):
    email: str = ""
    password: str = ""
    code: str = ""
    tfa_key: str = ""
    tfa_code: str = ""


class CategoryPatch(BaseModel):
    icon: str | None = None
    color: str | None = None


def prune_thumbs(folder: Path, files) -> int:
    """Delete stored previews (STL renders, and sliced-file toolpath pictures,
    which end in -p<plate>) whose file was removed or changed."""
    keep = {f"{f.id}-{int(f.mtime)}-{f.size}" for f in files}
    removed = 0
    for png in folder.glob("*.png"):
        if re.sub(r"-p\d+$", "", png.stem) not in keep:
            png.unlink(missing_ok=True)
            removed += 1
    if removed:
        log.info("removed %d stale STL previews", removed)
    return removed


def create_app(
    settings: Settings | None = None,
    background_scan: bool = True,
    printers: PrinterHub | None = None,
    slicer: SlicerClient | None = None,
    importer: Importer | None = None,
) -> FastAPI:
    settings = settings or Settings()
    settings.ensure_dirs()
    store = Store(settings.data / "printpantry.db")
    scanner = Scanner(settings, store)
    auth = Auth(settings.password, settings.data)
    tags = Tags(store)
    orientations = Orientations(store)
    part_settings = PartSettings(store)
    sections = Sections(store, settings.library)
    hub = printers or PrinterHub(settings.printers, data=settings.data)
    history = History(settings.data / "printpantry.db", settings.data / "history", hub,
                      lambda: scanner.library, store)
    icon_names = set()
    try:
        icon_names = set(json.loads((STATIC / "icons.json").read_text()))
    except (OSError, ValueError):
        pass
    stop = threading.Event()
    previews = Previews(settings.data / "previews")

    def warm_previews():
        """Make the small copies ahead of time, so the first visit is quick too."""
        files = scanner.library.files
        previews.prune(files)
        for f in list(files.values()):
            if stop.is_set():
                return
            if f.kind != "image":
                continue
            try:
                previews.get(f.id, settings.library / f.relpath, CARD)
            except OSError:
                continue  # removed since the scan

    def scan_and_tidy():
        lib = scanner.scan()
        if not lib.error:
            prune_thumbs(settings.data / "thumbs", [f for f in lib.files.values() if f.kind in RENDERED])

    def loop():
        scan_and_tidy()
        warm_previews()
        while settings.scan_interval > 0 and not stop.wait(settings.scan_interval):
            scan_and_tidy()
            warm_previews()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background_scan:
            threading.Thread(target=loop, name="scanner", daemon=True).start()
            hub.start()
            history.start()
        else:
            scan_and_tidy()
        yield
        stop.set()
        hub.stop()
        history.stop()

    app = FastAPI(title="Print Pantry", version=__version__, lifespan=lifespan)
    app.state.scanner = scanner
    app.state.store = store
    app.state.settings = settings
    app.state.printers = hub
    app.state.history = history
    app.state.tags = tags

    # ------------------------------------------------------------ caching
    @app.middleware("http")
    async def revalidate_ui(request: Request, call_next):
        """Make browsers re-check our own JS/CSS on each load (a cheap 304 when
        unchanged), so a deploy shows up without a hard refresh. Vendored
        libraries keep normal caching."""
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static/") and not path.startswith("/static/vendor/"):
            response.headers["Cache-Control"] = "no-cache"
        elif path.startswith("/static/vendor/"):
            response.headers["Cache-Control"] = "public, max-age=604800"
        return response

    # ------------------------------------------------------------ auth
    limiter = LoginLimiter()
    app.state.login_limiter = limiter
    # Exact paths that work without a login, plus prefixes that check their own token.
    open_exact = {"/api/import-helper", "/login", "/healthz", "/static/style.css", "/static/favicon.svg"}
    open_prefixes = ("/api/dl/",)  # slicers fetch these with a signed link, no cookie
    unsafe = {"POST", "PUT", "PATCH", "DELETE"}

    def peer(request: Request) -> str | None:
        return request.client.host if request.client else None

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        # Refuse cross-site writes (CSRF): a browser always sends Origin on these,
        # and it must name this same host. Requests without Origin aren't from
        # another site's page.
        origin = request.headers.get("origin")
        if request.method in unsafe and origin:
            host = request.headers.get("host", "")
            if urlsplit(origin).netloc.lower() != host.lower():
                return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        is_open = path in open_exact or path.startswith(open_prefixes)
        bearer = request.headers.get("authorization")
        if bearer and path.startswith("/api/"):
            # API token (scripts, Claude): home network only, never through the
            # internet proxy, and a wrong token is refused outright.
            ip = client_ip(peer(request), request.headers)
            if not (is_private(ip) and auth.check_api_token(bearer, settings.api_token)):
                log.warning("API token refused for %s %s", ip, path)
                return JSONResponse({"detail": "invalid API token"}, status_code=401)
            return await call_next(request)
        if auth.enabled and not is_open and not auth.valid(request.cookies.get(COOKIE)):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "login required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(error: str = ""):
        html = (STATIC / "login.html").read_text()
        msg = {
            "1": '<p class="login-error">Wrong password.</p>',
            "wait": '<p class="login-error">Too many wrong passwords. Try again in a few minutes.</p>',
        }.get(error, "")
        return html.replace("<!--ERROR-->", msg)

    @app.post("/login")
    async def login(request: Request):
        form = await request.body()
        from urllib.parse import parse_qs

        attempt = parse_qs(form.decode(errors="replace")).get("password", [""])[0]
        if not auth.enabled:
            return RedirectResponse("/", status_code=303)
        ip = client_ip(peer(request), request.headers)
        wait = limiter.retry_after(ip)
        if wait:
            log.warning("login locked out for %s (%ss left)", ip, wait)
            return RedirectResponse("/login?error=wait", status_code=303, headers={"Retry-After": str(wait)})
        if not auth.check_password(attempt):
            limiter.failed(ip)
            log.warning("wrong password from %s", ip)
            await asyncio.sleep(1)  # slow down guessing without stalling other requests
            return RedirectResponse("/login?error=1", status_code=303)
        limiter.succeeded(ip)
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(
            COOKIE,
            auth.make_cookie(),
            max_age=MAX_AGE,
            expires=MAX_AGE,
            httponly=True,
            samesite="lax",
            secure=is_https(request.url.scheme, peer(request), request.headers),
        )
        return resp

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login" if auth.enabled else "/", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    @app.get("/healthz")
    def healthz():
        # build changes on every restart (each deploy), so open pages can
        # notice they run old code and reload themselves.
        return {"ok": True, "version": __version__, "build": BUILD_ID}

    # ------------------------------------------------------------ library
    def lib():
        return scanner.library

    @app.get("/api/library")
    def library():
        L = lib()
        cats = sorted(L.categories.values(), key=lambda c: (c.name == "Uncategorized", c.name.lower()))
        return {
            "version": __version__,
            "categories": [c.summary() for c in cats],
            "model_count": len(L.models),
            "file_count": len(L.files),
            "scanned_at": L.scanned_at,
            "scan_seconds": L.scan_seconds,
            "scanning": scanner.scanning,
            "error": L.error,
            "auth": auth.enabled,
            "printers": [
                {"id": p.id, "name": p.name, "color": p.color, "file_types": list(p.file_types)}
                for p in settings.printers
            ],
        }

    def summary(m) -> dict:
        return {**m.summary(), "tags": tags.get(m.id)}

    @app.get("/api/categories/{name}")
    def category(name: str):
        cat = lib().categories.get(name)
        if not cat:
            raise HTTPException(404, "No such category")
        return {**cat.summary(), "models": [summary(m) for m in cat.models]}

    @app.put("/api/categories/{name}")
    def update_category(name: str, patch: CategoryPatch):
        cat = lib().categories.get(name)
        if not cat:
            raise HTTPException(404, "No such category")
        overrides = store.get("category_overrides", {}) or {}
        ov = overrides.setdefault(name, {})
        if patch.icon is not None:
            if patch.icon not in icon_names:
                raise HTTPException(400, "Unknown icon")
            ov["icon"] = cat.icon = patch.icon
        if patch.color is not None:
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", patch.color):
                raise HTTPException(400, "Colour must look like #RRGGBB")
            ov["color"] = cat.color = patch.color
        store.set("category_overrides", overrides)
        return cat.summary()

    @app.get("/api/models")
    def models(q: str = "", printer: str = "", tag: str = "", category: str = "", sort: str = "", limit: int = 200):
        """Search the whole library.

        ``q`` matches model names, categories, tags, file names and the object
        names inside 3MFs; every word must match somewhere. ``tag:kitchen``
        inside ``q`` (or the ``tag`` parameter) keeps only models with that tag,
        ``cat:tools`` only that category. Best matches (name hits) come first.
        """
        all_tags = tags.all()
        items = list(lib().models.values())
        words, want_tags, want_cats = [], [clean_tag(tag)] if tag else [], [category.lower()] if category else []
        for w in q.lower().split():
            if w.startswith("tag:") and len(w) > 4:
                want_tags.append(clean_tag(w[4:].replace("_", " ")))
            elif w.startswith(("cat:", "category:")) and w.split(":", 1)[1]:
                want_cats.append(w.split(":", 1)[1])
            else:
                words.append(w)
        if want_tags:
            items = [m for m in items if all(t in all_tags.get(m.id, []) for t in want_tags)]
        if want_cats:
            items = [m for m in items if all(c in m.category.lower() for c in want_cats)]
        if printer:
            items = [m for m in items if any(f.printer == printer for f in m.files)]
        scores: dict[str, int] = {}
        if words:
            kept = []
            for m in items:
                name, cat = m.name.lower(), m.category.lower()
                mtags = " ".join(all_tags.get(m.id, []))
                files = " ".join(f.name.lower() for f in m.files)
                objects = " ".join(o.lower() for f in m.files if f.info for o in f.info.objects)
                score = 0
                for w in words:
                    if w in name:
                        score += 10 if name.startswith(w) or f" {w}" in name else 6
                    elif w in mtags:
                        score += 5
                    elif w in cat:
                        score += 3
                    elif w in files or w in objects:
                        score += 1
                    else:
                        break
                else:
                    kept.append(m)
                    scores[m.id] = score
            items = kept
        if sort == "recent":
            items.sort(key=lambda m: m.mtime, reverse=True)
        elif sort == "name" or not words:
            items.sort(key=lambda m: m.name.lower())
        else:
            items.sort(key=lambda m: (-scores.get(m.id, 0), m.name.lower()))
        return {"total": len(items), "models": [summary(m) for m in items[: max(1, min(limit, 1000))]]}

    @app.get("/api/models/{model_id}")
    def model(model_id: str):
        m = lib().models.get(model_id)
        if not m:
            raise HTTPException(404, "No such model")
        data = {**m.detail(), "tags": tags.get(m.id), "sections": sections.view(m)}
        saved = orientations.all()
        data["orientation"] = {f.id: saved[f.id] for f in m.files if f.id in saved}
        data["print_settings"] = part_settings.view(m)
        source = read_source(m)
        if source:
            data["source"] = source
        assembly = read_assembly(m)
        if assembly:
            data["assembly"] = assembly
        extras = model_extras(m)
        if extras:
            data["extras"] = list(extras)
        return data

    def model_extras(m) -> dict[str, Path]:
        if "#" in m.relpath:
            return {}
        folder = model_dir(m) / "pantry-extras"
        if folder.is_symlink() or not folder.is_dir():
            return {}
        files = {}
        for name in ("simulator.html", "kit.zip", "trials.csv"):
            path = folder / name
            if not path.is_symlink() and path.is_file():
                files[path.stem] = path
        return files

    @app.get("/api/models/{model_id}/extras/{key}")
    def model_extra(model_id: str, key: str):
        m = lib().models.get(model_id)
        path = model_extras(m).get(key) if m else None
        if not path:
            raise HTTPException(404, "No such model extra")
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Referrer-Policy": "no-referrer"}
        if key == "simulator":
            # Treat library HTML as untrusted. Only local inline code and blob modules
            # run in the opaque sandbox, without access to Pantry cookies or APIs.
            headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' blob:; "
                "style-src 'unsafe-inline'; img-src data: blob:; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            )
            return FileResponse(path, media_type="text/html", headers=headers)
        return FileResponse(path, filename=f"{m.name} - {path.name}", headers=headers)

    def read_assembly(m) -> list | None:
        """How the parts go together, for the "All parts" 3D view: assembly.json
        in the model folder, a list of {file, position [x,y,z] mm, rotation
        [x,y,z] degrees (OpenSCAD's rotate order), color, opacity}. Anything
        malformed is left out rather than breaking the page."""
        if "#" in m.relpath:
            return None
        try:
            raw = json.loads((settings.library / m.relpath / "assembly.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None
        items = raw.get("parts") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return None

        def vec(v):
            if not isinstance(v, list) or len(v) != 3:
                return [0.0, 0.0, 0.0]
            try:
                return [float(x) for x in v]
            except (TypeError, ValueError):
                return [0.0, 0.0, 0.0]

        out = []
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("file"), str):
                continue
            part = {"file": it["file"], "position": vec(it.get("position")), "rotation": vec(it.get("rotation"))}
            if isinstance(it.get("color"), str):
                part["color"] = it["color"][:32]
            if isinstance(it.get("opacity"), (int, float)):
                part["opacity"] = max(0.05, min(1.0, float(it["opacity"])))
            out.append(part)
        return out or None

    def read_source(m) -> dict | None:
        """Where an imported model came from (written by the importer)."""
        if "#" in m.relpath:
            return None
        meta = settings.library / m.relpath / SOURCE_FILE
        try:
            raw = json.loads(meta.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        keep = ("site", "url", "title", "author", "license", "summary", "description", "imported_at")
        return {k: raw[k] for k in keep if raw.get(k)}

    @app.put("/api/models/{model_id}/tags")
    def put_tags(model_id: str, body: TagsBody):
        if model_id not in lib().models:
            raise HTTPException(404, "No such model")
        return {"tags": tags.set(model_id, body.tags)}

    @app.put("/api/models/{model_id}/sections")
    def put_sections(model_id: str, body: SectionsBody):
        """Sort a model's parts into sections by hand. Only pantry-sections.json
        (or the database, for loose files) changes; no model file is moved."""
        m = lib().models.get(model_id)
        if not m:
            raise HTTPException(404, "No such model")
        try:
            if body.action == "move":
                sections.move(m, body.file_ids, body.section)
            elif body.action == "rename":
                sections.rename(m, body.section, body.new_name)
            elif body.action == "remove":
                sections.remove(m, body.section)
            elif body.action == "reorder":
                sections.reorder(m, body.order)
            else:
                raise HTTPException(400, "Unknown action")
        except KeyError:
            raise HTTPException(404, "No such section")
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except PermissionError:
            raise HTTPException(403, "Print Pantry isn't allowed to write in this model's folder on the NAS. "
                                     "Run the deploy again to fix the folder permissions.")
        return {"sections": sections.view(m)}

    def move_model(model_id: str, new_dir: Path) -> str:
        """Move a model's files into new_dir and carry its tags, history and
        STL previews over to the new ids. Loose files (sitting directly in a
        category folder) get their own model folder this way."""
        m = lib().models[model_id]
        root = settings.library.resolve()
        file_map: dict[str, str] = {}
        dups: list[tuple[Path, Path, str]] = []
        if "#" in m.relpath:
            cat_dir = root if m.category == UNCATEGORIZED else (root / m.category).resolve()
            # keep type subfolders (e.g. "stls/") the files sat in
            moves = [((root / f.relpath).resolve(), f.relpath) for f in m.files]
            moves = [(src, new_dir / src.relative_to(cat_dir), rel) for src, rel in moves]
            # Merging into a model folder that already exists (e.g. the loose
            # files came back from a library sync): a file that is already
            # there byte for byte is dropped instead of making "X (2)".
            merged = []
            for src, dst, rel in moves:
                if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
                    dups.append((src, dst, rel))
                    continue
                base, n = dst, 2
                while dst.exists():
                    dst, n = base.with_name(f"{base.stem} ({n}){base.suffix}"), n + 1
                merged.append((src, dst, rel))
            moves = merged
        else:
            old_dir = (root / m.relpath).resolve()
            moves = [(old_dir, new_dir, m.relpath)]
        # Check first, so a folder the app can't write to fails cleanly instead
        # of leaving half-copied files behind.
        for src, _, _ in moves + dups:
            if not os.access(src.parent, os.W_OK | os.X_OK):
                where = src.parent.relative_to(root).as_posix() or "the library folder"
                raise HTTPException(403, f"Print Pantry isn't allowed to move files out of '{where}' on the NAS. "
                                         "Run the deploy again to fix the folder permissions.")
        created = {d for _, dst, _ in moves for d in dst.parents
                   if root in d.parents and not d.exists()}
        done: list[tuple[Path, Path]] = []
        try:
            for src, dst, rel in moves:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, dst)  # same library volume: an atomic rename
                done.append((src, dst))
        except OSError as exc:
            for src, dst in reversed(done):
                try:
                    os.rename(dst, src)
                except OSError:
                    log.exception("could not move %s back to %s", dst, src)
            for d in sorted(created, key=lambda d: len(d.parts), reverse=True):
                try:
                    d.rmdir()  # only if empty
                except OSError:
                    pass
            log.exception("moving model %s to %s failed", m.relpath, new_dir)
            raise HTTPException(500, f"Couldn't move the files: {exc.strerror or exc}. Nothing was changed.") from exc
        if "#" in m.relpath:
            for src, dst, rel in moves + dups:
                file_map[rel] = dst.relative_to(root).as_posix()
            for src, _, _ in dups:
                try:
                    src.unlink()
                except OSError:
                    log.exception("could not remove duplicate %s", src)
        else:
            new_rel = new_dir.relative_to(root).as_posix()
            for f in m.files:
                file_map[f.relpath] = new_rel + f.relpath[len(m.relpath):]
        new_id = make_id(new_dir.relative_to(root).as_posix())
        if new_id in tags.all():
            tags.add(new_id, tags.get(model_id))
            tags.set(model_id, [])
        else:
            tags.migrate_id(model_id, new_id)
        ids = {make_id(old): make_id(new) for old, new in file_map.items()}
        history.migrate_ids({model_id: new_id}, ids)
        orientations.migrate(ids)
        part_settings.migrate({**ids, model_id: new_id})
        thumbs = settings.data / "thumbs"
        for old, new in ids.items():
            for t in thumbs.glob(f"{old}-*.png"):
                t.rename(t.with_name(new + t.name[len(old):]))
        scanner.scan()
        return new_id

    def folder_name(name: str) -> str:
        # Printables names files "Model-Part"; "Pot Ladle Clip-Pot Ladle Clip" -> "Pot Ladle Clip"
        head, sep, tail = name.partition("-")
        if sep and head.strip().lower() == tail.strip().lower():
            name = head
        return safe_name(name)

    def model_dir(m) -> Path:
        root = settings.library.resolve()
        path = (root / m.relpath).resolve()
        if root not in path.parents or not path.is_dir():
            raise HTTPException(404, "Model folder not found")
        return path

    def category_dir(name: str) -> Path:
        root = settings.library.resolve()
        if name.lower() == UNCATEGORIZED.lower():
            # a folder straight in the library would turn into a category
            raise HTTPException(400, "Pick a category for this model first")
        path = (root / name).resolve()
        if root not in path.parents:
            raise HTTPException(400, "Invalid category name")
        return path

    @app.put("/api/models/{model_id}/rename")
    def rename_model(model_id: str, body: RenameBody):
        m = lib().models.get(model_id)
        if not m:
            raise HTTPException(404, "No such model")
        new_name = safe_name(body.name, "")
        if not new_name:
            raise HTTPException(400, "Invalid model name")
        if "#" in m.relpath:
            # loose files: give them a model folder with the new name
            new_dir = category_dir(m.category) / new_name  # merges into an existing folder
        else:
            old_dir = model_dir(m)
            if new_name == old_dir.name:
                return {"ok": True, "id": model_id, "name": m.name}
            new_dir = old_dir.parent / new_name
            if new_dir.exists() and new_name.lower() != old_dir.name.lower():
                raise HTTPException(409, f"A model named '{new_name}' already exists in '{m.category}'")
        return {"ok": True, "id": move_model(model_id, new_dir), "name": new_dir.name}

    @app.put("/api/models/{model_id}/category")
    def change_model_category(model_id: str, body: CategoryChangeBody):
        m = lib().models.get(model_id)
        if not m:
            raise HTTPException(404, "No such model")
        new_category = safe_name(body.category, "")
        if not new_category:
            raise HTTPException(400, "Invalid category name")
        if new_category == m.category:
            return {"ok": True, "id": model_id, "category": m.category}
        target = category_dir(new_category)
        if "#" in m.relpath:
            new_dir = target / folder_name(m.name)  # merges into an existing folder
        else:
            old_dir = model_dir(m)
            new_dir = target / old_dir.name
            if new_dir.exists():
                raise HTTPException(409, f"A model named '{old_dir.name}' already exists in '{new_category}'")
        return {"ok": True, "id": move_model(model_id, new_dir), "category": new_category}

    @app.put("/api/files/{file_id}/rename")
    def rename_file(file_id: str, body: RenameBody):
        hit = resolve(file_id)
        f, old_path = hit
        new_name = safe_name(body.name)
        if not new_name:
            raise HTTPException(400, "Invalid file name")
        if not Path(new_name).suffix and old_path.suffix:
            new_name = new_name + old_path.suffix
        new_path = old_path.parent / new_name
        if new_path != old_path:
            if new_path.exists():
                raise HTTPException(409, f"A file named '{new_name}' already exists in this folder")
            old_path.rename(new_path)
            scanner.scan()
            root = settings.library.resolve()
            new_rel = new_path.relative_to(root).as_posix()
            new_f_id = make_id(new_rel)
            orientations.migrate({file_id: new_f_id})
            part_settings.migrate({file_id: new_f_id})
            owner = next((mm for mm in lib().models.values() if any(x.id == new_f_id for x in mm.files)), None)
            if owner:
                old_key = sections._key(owner, f)
                sections.migrate_paths(owner, {old_key: old_key.rsplit("/", 1)[0] + "/" + new_name if "/" in old_key else new_name})
            return {"ok": True, "id": new_f_id, "name": new_name}
        return {"ok": True, "id": file_id, "name": f.name}

    def check_writable(folder: Path) -> None:
        if not os.access(folder, os.W_OK | os.X_OK):
            where = folder.relative_to(settings.library.resolve()).as_posix() or "the library folder"
            raise HTTPException(403, f"Print Pantry isn't allowed to delete files in '{where}' on the NAS. "
                                     "Run the deploy again to fix the folder permissions.")

    @app.delete("/api/files/{file_id}")
    def delete_file(file_id: str):
        """Delete one file (STL, project 3MF, G-code...). Print history keeps
        its rows (they hold their own copies of the name, time and usage)."""
        f, path = resolve(file_id)
        check_writable(path.parent)
        path.unlink()
        orientations.set(file_id, None)
        part_settings.forget(file_id)
        scanner.scan()
        return {"ok": True}

    @app.get("/api/files/{file_id}/orientation")
    def get_orientation(file_id: str):
        resolve(file_id)
        return {"matrix": orientations.get(file_id)}

    @app.put("/api/files/{file_id}/orientation")
    def put_orientation(file_id: str, body: OrientationBody):
        """Save how an STL lies on the bed for printing (the file stays as it
        is; slicing turns a copy). The identity = print it as the file lies;
        null = not set, so auto-orient (if on) decides when slicing."""
        f, _ = resolve(file_id)
        if f.kind != "stl":
            raise HTTPException(400, "Only STLs can be turned for printing")
        try:
            return {"matrix": orientations.set(file_id, body.matrix)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    def own_settings(file_id: str) -> dict | None:
        """A file's print settings: its own, else its model's."""
        owner = next((m for m in lib().models.values() if any(f.id == file_id for f in m.files)), None)
        return part_settings.of(file_id, owner.id if owner else "")

    @app.get("/api/print-settings")
    def get_print_settings(ids: str):
        """{file id: its print settings} for the slice dialog (only those that have any)."""
        found = {i: own_settings(i) for i in ids.split(",")[:64] if i}
        return {i: s for i, s in found.items() if s}

    @app.put("/api/files/{file_id}/print-settings")
    def put_file_settings(file_id: str, body: PrintSettingsBody):
        f, _ = resolve(file_id)
        if f.kind not in ("stl", "project3mf"):
            raise HTTPException(400, "Only STLs and project 3MFs have print settings")
        part_settings.set(file_id, None if body.clear else body.model_dump(exclude={"clear"}))
        return {"settings": own_settings(file_id)}

    @app.put("/api/models/{model_id}/print-settings")
    def put_model_settings(model_id: str, body: PrintSettingsBody):
        """For every part of the model without settings of its own, also ones made later."""
        if model_id not in lib().models:
            raise HTTPException(404, "No such model")
        return {"settings": part_settings.set(model_id, None if body.clear else body.model_dump(exclude={"clear"}))}

    def ready_3mf(file_id: str) -> tuple[bytes, str]:
        """The part as a 3MF for a desktop slicer, its print settings and way up in it."""
        f, _ = resolve(file_id)
        if f.kind not in ("stl", "project3mf"):
            raise HTTPException(400, "Only STLs and project 3MFs can be downloaded with print settings")
        turn = orientations.get(file_id) if f.kind == "stl" else None
        data = slicer.raw("POST", "/ready", timeout=120, json={
            "path": f.relpath, "orient": {f.relpath: turn} if turn else {},
            "settings": split_scopes((own_settings(file_id) or {}).get("overrides"))})
        return data, Path(f.name).stem + ".3mf"

    @app.get("/api/files/{file_id}/ready")
    def download_ready(file_id: str):
        data, name = ready_3mf(file_id)
        return Response(data, media_type="model/3mf", headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.put("/api/files/{file_id}/content")
    async def replace_file(file_id: str, request: Request):
        """Swap an STL for a new one under the same name. Its id, its matched
        project 3MFs, the model's tags and print history all stay; preview
        caches are keyed by size and time, so they refresh on their own."""
        f, path = resolve(file_id)
        if f.kind != "stl":
            raise HTTPException(400, "Only STL files can be replaced here")
        check_writable(path.parent)
        tmp = path.with_name(f".{path.name}.replace-{os.getpid()}.tmp")
        try:
            await receive_stl(request, tmp)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        scanner.scan()
        st = path.stat()
        return {"ok": True, "id": file_id, "size": st.st_size, "mtime": st.st_mtime}

    async def receive_stl(request: Request, tmp: Path) -> None:
        """Stream the request body into tmp and check it is an STL."""
        size = 0
        head = b""
        with open(tmp, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_REPLACE_BYTES:
                    raise HTTPException(413, "That file is too big (over 1 GB)")
                if len(head) < 84:
                    head += chunk[: 84 - len(head)]
                out.write(chunk)
        if not looks_like_stl(head, size):
            raise HTTPException(400, "That doesn't look like an STL file")

    @app.post("/api/models/{model_id}/stl")
    async def add_stl(model_id: str, request: Request, name: str):
        """Upload another STL into a model (raw body, file name in ?name=).
        Loose files get a model folder first, like Rename does."""
        m = lib().models.get(model_id)
        if not m:
            raise HTTPException(404, "No such model")
        new_name = safe_name(name, "")
        if not new_name:
            raise HTTPException(400, "Invalid file name")
        if Path(new_name).suffix.lower() != ".stl":
            new_name += ".stl"
        root = settings.library.resolve()
        if "#" in m.relpath:
            folder = category_dir(m.category) / folder_name(m.name)
            staging = folder.parent
        else:
            folder = model_dir(m)
            staging = folder
        if (folder / new_name).exists():
            raise HTTPException(409, f"A file named '{new_name}' is already in this model. "
                                     "Use Replace STL to swap it, or rename the file first")
        check_writable(staging)
        # Hidden dot-file: the scanner never sees a half-uploaded STL.
        tmp = staging / f".{new_name}.add-{os.getpid()}.tmp"
        try:
            await receive_stl(request, tmp)
            if "#" in m.relpath:
                model_id = move_model(model_id, folder)
            dest = folder / new_name
            if dest.exists():
                raise HTTPException(409, f"A file named '{new_name}' is already in this model")
            os.rename(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        scanner.scan()
        st = dest.stat()
        return {"ok": True, "model_id": model_id, "id": make_id(dest.relative_to(root).as_posix()),
                "name": new_name, "size": st.st_size, "mtime": st.st_mtime}

    @app.delete("/api/models/{model_id}")
    def delete_model(model_id: str):
        """Delete a whole model: its folder, or its loose files. Print history
        keeps its rows."""
        m = lib().models.get(model_id)
        if not m:
            raise HTTPException(404, "No such model")
        root = settings.library.resolve()
        if "#" in m.relpath:
            paths = [(root / f.relpath).resolve() for f in m.files]
            for p in paths:
                if root not in p.parents:
                    raise HTTPException(400, "File outside the library")
                check_writable(p.parent)
            for p in paths:
                p.unlink(missing_ok=True)
        else:
            path = model_dir(m)
            if len(path.relative_to(root).parts) < 2:
                raise HTTPException(400, "That is a category folder, not a model")
            check_writable(path.parent)
            shutil.rmtree(path)
        tags.set(model_id, [])
        part_settings.forget(model_id, *(f.id for f in m.files))
        scanner.scan()
        return {"ok": True}

    @app.get("/api/tags")
    def all_tags():
        return {"tags": tags.counts(set(lib().models))}

    @app.post("/api/rescan")
    def rescan():
        if scanner.scanning:
            return {"started": False, "scanning": True}
        threading.Thread(target=scanner.scan, daemon=True).start()
        return {"started": True}

    # ------------------------------------------------------------ files
    def resolve(file_id: str):
        hit = scanner.resolve(file_id)
        if not hit or not hit[1].is_file():
            raise HTTPException(404, "File not found; try a rescan")
        return hit

    @app.get("/api/files/{file_id}/raw")
    def raw(request: Request, file_id: str, download: bool = False):
        f, path = resolve(file_id)
        media = {
            "stl": "model/stl",
            "project3mf": "model/3mf",
            "sliced3mf": "model/3mf",
            "gcode": "text/x-gcode",
            "scad": "text/plain; charset=utf-8",
        }.get(f.kind)
        return unchanged(request, FileResponse(
            path,
            media_type=media,
            headers={"Cache-Control": "private, no-cache"},
            filename=f.name,
            content_disposition_type="attachment" if download else "inline",
            stat_result=path.stat(),
        ))

    @app.post("/api/files/{file_id}/link")
    def make_link(file_id: str, ready: bool = False):
        """A short-lived download URL a desktop slicer can fetch without logging in.

        The URL ends in a plain file name with no query string, because Snapmaker
        Orca names the downloaded file after the last part of the URL.
        ``ready``: the 3MF with the part's print settings instead of the file.
        """
        f, _ = resolve(file_id)
        if ready:
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(f.name).stem).strip("_") or "model"
            return {"path": f"/api/dl/{auth.link_token(READY + f.id)}/{safe}.3mf", "name": f.name}
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f.name).strip("_") or "model.stl"
        return {"path": f"/api/dl/{auth.link_token(f.id)}/{safe}", "name": f.name}

    @app.get("/api/dl/{token}/{filename}")
    def signed_download(token: str, filename: str):
        file_id = auth.check_link(token)
        if not file_id:
            raise HTTPException(403, "This link has expired. Press the button again.")
        if file_id.startswith(READY):
            data, _ = ready_3mf(file_id.removeprefix(READY))
            return Response(data, media_type="application/octet-stream")
        f, path = resolve(file_id)
        return FileResponse(path, media_type="application/octet-stream", filename=filename)

    # ------------------------------------------------------------ import from Printables / MakerWorld / Thingiverse
    imp = importer or Importer(settings.library, store, scanner.scan, tags.add, make_id)
    imp.rescan, imp.add_tags, imp.make_model_id = scanner.scan, tags.add, make_id
    app.state.importer = imp

    def category_names() -> list[str]:
        return sorted((c for c in lib().categories if c != "Uncategorized"), key=str.lower)

    @app.get("/api/import/settings")
    def import_settings():
        return imp.makerworld_status()

    @app.put("/api/import/settings")
    def put_import_settings(body: ImportSettings):
        if body.makerworld_token is not None:
            imp.set_makerworld_token(body.makerworld_token)
        if body.thingiverse_token is not None:
            imp.set_thingiverse_token(body.thingiverse_token)
        return import_settings()

    @app.post("/api/import/makerworld-login")
    def makerworld_login(body: SignIn):
        try:
            return imp.makerworld_sign_in(body.email, body.password, body.code, body.tfa_key, body.tfa_code)
        except ImportError_ as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/import/preview")
    def import_preview(body: ImportBody):
        try:
            plan = imp.plan(body.url)
        except ImportError_ as exc:
            raise HTTPException(400, str(exc)) from None
        return {**plan.preview(), "suggested_category": suggest_category(plan.categories, category_names()),
                "categories": category_names(), "site_categories": plan.categories}

    @app.post("/api/import")
    def import_start(body: ImportBody):
        try:
            job = imp.start(body.url, body.category, body.name, body.tags)
        except ImportError_ as exc:
            raise HTTPException(400, str(exc)) from None
        return job.to_json()

    # One temporary capability per failed import. Never send a browser session,
    # API token, or arbitrary URL to the Windows helper.
    tickets: dict[str, tuple[str, float]] = {}

    @app.post("/api/import/{job_id}/helper")
    async def start_helper(job_id: str, request: Request):
        if not is_private(client_ip(peer(request), request.headers)):
            raise HTTPException(403, "Import helper is available on the home network only.")
        failed = imp.jobs.get(job_id)
        if not failed or failed.state != "error" or not failed.archive_url or failed.next_id:
            raise HTTPException(400, "No pending Printables download.")
        for old, (_, expiry) in list(tickets.items()):
            if expiry <= time.monotonic() or old not in imp.jobs:
                tickets.pop(old, None)
        secret = secrets.token_hex(24)
        tickets[job_id] = (secret, time.monotonic() + 600)
        failed.helper_status = "waiting"
        return {"ticket": job_id + "." + secret}

    @app.get("/api/import-helper")
    @app.post("/api/import-helper")
    async def helper(request: Request):
        if not is_private(client_ip(peer(request), request.headers)):
            raise HTTPException(403, "Import helper is available on the home network only.")
        key = request.headers.get("X-Pantry-Import", "")
        if not re.fullmatch(r"[a-f0-9]{12}\.[a-f0-9]{48}", key):
            raise HTTPException(403, "Invalid import ticket.")
        job_id, secret = key.split(".")
        failed = imp.jobs.get(job_id)
        expected, expiry = tickets.get(job_id, ("", 0))
        if (not failed or failed.next_id or time.monotonic() >= expiry
                or not secrets.compare_digest(expected, secret)):
            raise HTTPException(403, "Expired import ticket.")
        if request.method == "GET":
            if failed.helper_status != "waiting":
                raise HTTPException(409, "Already opened.")
            failed.helper_status = "browser"
            return {"url": failed.archive_url}
        if failed.helper_status != "browser":
            raise HTTPException(409, "No open browser session.")
        if request.headers.get("X-Pantry-Result") == "failed":
            tickets.pop(job_id, None)
            failed.helper_status = "failed"
        else:
            failed.helper_status = "uploading"
            try:
                await import_archive(job_id, request, ticket=secret)
            except BaseException:
                if tickets.get(job_id, (None,))[0] == secret:
                    failed.helper_status = "failed"
                raise
        return {"ok": True}

    @app.post("/api/import/{job_id}/archive")
    async def manual_archive(job_id: str, request: Request):
        return await import_archive(job_id, request)

    async def import_archive(job_id: str, request: Request, *, ticket=None):
        failed = imp.jobs.get(job_id)
        if not failed or failed.state != "error" or not failed.archive_url:
            raise HTTPException(400, "Start a Printables link import first.")
        if failed.next_id:
            raise HTTPException(409, "This import already continued.")
        archive = tempfile.TemporaryFile()
        try:
            async for chunk in request.stream():
                if archive.tell() + len(chunk) > 256 * 1024 * 1024:
                    raise HTTPException(413, "Choose a ZIP up to 256 MB.")
                archive.write(chunk)
            archive.seek(0)
            if failed.next_id or (ticket and tickets.get(job_id, (None,))[0] != ticket):
                raise HTTPException(409, "Another import has taken over.")
            job = imp.start(failed.url, *failed.retry_settings, archive=archive)
            failed.next_id = job.id
            tickets.pop(job_id, None)
        except BaseException:
            archive.close()
            raise
        return job.to_json()

    @app.get("/api/import")
    def import_jobs():
        return {"jobs": imp.recent()}

    @app.get("/api/import/{job_id}")
    def import_status(job_id: str):
        job = imp.jobs.get(job_id)
        if not job:
            raise HTTPException(404, "No such import")
        return job.to_json()

    # ------------------------------------------------------------ preferences
    @app.get("/api/prefs")
    def get_prefs():
        prefs = store.get("prefs", {}) or {}
        return {"slicer": prefs.get("slicer", "snapmaker"), "slicers": list(SLICERS)}

    @app.put("/api/prefs")
    def put_prefs(patch: Prefs):
        prefs = store.get("prefs", {}) or {}
        if patch.slicer is not None:
            if patch.slicer not in SLICERS:
                raise HTTPException(400, "Unknown slicer")
            prefs["slicer"] = patch.slicer
        store.set("prefs", prefs)
        return get_prefs()

    @app.get("/api/files/{file_id}/toolpath")
    def toolpath_bin(request: Request, file_id: str, plate: int = 1, detail: bool = False):
        """Extrusion lines of a sliced file, for the print dialog's plate preview."""
        f, path = resolve(file_id)
        if f.kind not in ("gcode", "sliced3mf"):
            raise HTTPException(400, "Only sliced files have toolpaths")
        if detail:
            try:
                return Response(toolpath.detailed(path, plate), media_type="application/octet-stream",
                                headers={"Cache-Control": "private, no-store"})
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                raise HTTPException(422, f"Can't read the toolpath: {exc}") from None
        cache = settings.data / "toolpaths" / f"{f.id}-{plate}-{int(f.mtime)}-{f.size}-v{toolpath.VERSION}.bin"
        if not cache.is_file():
            try:
                data = toolpath.encode(path, plate)
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                raise HTTPException(422, f"Can't read the toolpath: {exc}") from None
            cache.parent.mkdir(parents=True, exist_ok=True)
            for old in cache.parent.glob(f"{f.id}-{plate}-*.bin"):
                old.unlink(missing_ok=True)
            cache.write_bytes(data)
        # Re-slicing replaces the file under the same id, so the browser must
        # check back (it gets a quick 304 when nothing changed).
        # Its own media type, so the front door knows it compresses well.
        return unchanged(request, FileResponse(cache, media_type="application/x-toolpath",
                                               headers={"Cache-Control": "private, no-cache"},
                                               stat_result=cache.stat()))

    @app.get("/api/files/{file_id}/thumb")
    def thumb(request: Request, file_id: str, plate: int = 1, w: int = 0, v: str = ""):
        """A file's picture. ``w`` asks for a small copy about that many pixels
        across; ``v`` (the file's version) lets the browser keep it for good."""
        f, path = resolve(file_id)
        st = path.stat()  # from disk: the index may not have seen a replaced file yet
        current = v == f"{int(st.st_mtime)}-{st.st_size}"
        headers = {"Cache-Control": "private, max-age=31536000, immutable" if current else "private, max-age=86400"}
        recheck = {"Cache-Control": "private, no-cache"}

        def small(source: Path, headers: dict, load=None):
            copy = previews.get(f.id, source, snap(w), plate, load) if w > 0 else None
            return copy and unchanged(request, FileResponse(
                copy, media_type="image/webp", headers=headers, stat_result=copy.stat()))

        if f.kind in ("sliced3mf", "project3mf"):
            hit = small(path, headers, lambda: formats.read_3mf_thumbnail(path, plate))
            if hit:
                return hit
            data = formats.read_3mf_thumbnail(path, plate)
            if data:
                return Response(data, media_type="image/png", headers=headers)
        elif f.kind == "gcode":
            hit = small(path, headers, lambda: (formats.read_gcode_thumbnail(path) or (b"",))[0])
            if hit:
                return hit
            embedded = formats.read_gcode_thumbnail(path)
            if embedded:
                return Response(embedded[0], media_type=embedded[1], headers=headers)
        elif f.kind == "image":
            return small(path, headers) or unchanged(
                request, FileResponse(path, headers=headers, stat_result=path.stat()))
        if f.kind in RENDERED:
            cached = render_path(f, plate)
            if cached.is_file():
                # Revalidate: the picture can be redrawn under the same id.
                return unchanged(request, FileResponse(cached, media_type="image/png", headers=recheck,
                                                       stat_result=cached.stat()))
        raise HTTPException(404, "No thumbnail")

    def render_path(f, plate: int = 1) -> Path:
        if f.kind == "stl":
            return settings.data / "thumbs" / f"{f.id}-{int(f.mtime)}-{f.size}.png"
        return settings.data / "thumbs" / f"{f.id}-{int(f.mtime)}-{f.size}-p{int(plate)}.png"

    @app.put("/api/files/{file_id}/thumb")
    async def put_render(file_id: str, request: Request, plate: int = 1):
        """The browser renders STL previews (and pictures of sliced toolpaths) once and stores them here."""
        f, _ = resolve(file_id)
        if f.kind not in RENDERED:
            raise HTTPException(400, "Only STL, project and sliced-file previews can be stored")
        body = await request.body()
        if len(body) > MAX_RENDER_BYTES or not body.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(400, "Expected a PNG under 2 MB")
        target = render_path(f, plate)
        target.parent.mkdir(parents=True, exist_ok=True)
        pattern = f"{f.id}-*.png" if f.kind == "stl" else f"{f.id}-*-p{int(plate)}.png"
        for old in (settings.data / "thumbs").glob(pattern):
            old.unlink(missing_ok=True)
        target.write_bytes(body)
        return {"ok": True}

    # ------------------------------------------------------------ printers
    app.include_router(printers_router(hub, resolve, on_start=history.record_start))
    app.include_router(history_router(history, previews))

    # ------------------------------------------------------------ spools and cost
    from .printers import api as printers_api

    spools = Spools(settings.data / "printpantry.db", store, hub)
    app.state.spools = spools
    printers_api.EXTRA_CHECKS[:] = [spools.check_tools]
    from .printers import base as printers_base
    printers_base.HEAD_FILLERS[:] = [spools.fill_heads]
    printers_base.STATUS_HOOKS[:] = [spools.sync_printer]
    app.include_router(spools_router(spools))
    history.on_finish(lambda rec: spools.on_print_finished(rec, history))
    app.include_router(usage_router(history, spools))

    # ------------------------------------------------------------ slicing and calibration
    slicer = slicer or client_from_env()
    calib = CalibrationStore(settings.data / "calibration.json")
    from .process_settings import ProcessPresets

    app.include_router(slicer_router(slicer, resolve, scanner.scan, calib.flow_ratios,
                                     ProcessPresets(settings.data / "process-presets.json"),
                                     hub=hub, on_start=history.record_start, orientation=orientations.get,
                                     part_settings=own_settings))
    from .temps import TempStore, make_router as temps_router
    app.include_router(temps_router(TempStore(settings.data / "temps.json"), slicer))
    app.include_router(calibration_router(calib, slicer, hub, settings.library, hub.starting, history=history))
    # OpenSCAD / FreeCAD models are rendered by the slicer container too.
    app.include_router(parametric_router(slicer, resolve, scanner.scan, make_id, orientations, store))
    guides = Guides(settings.library, settings.data, store)
    app.state.guides = guides
    app.include_router(wiki_router(settings.data / "printpantry.db"))
    app.include_router(guides_router(guides, lambda mid: lib().models.get(mid)))

    # ------------------------------------------------------------ UI
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", response_class=HTMLResponse)
    @app.get("/{rest:path}", response_class=HTMLResponse, include_in_schema=False)
    def index(rest: str = ""):
        if rest.startswith("api/"):
            raise HTTPException(404)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def run() -> None:
    import os

    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(
        "app.main:create_app",
        factory=True,
        host=os.environ.get("PP_HOST", "0.0.0.0"),
        port=int(os.environ.get("PP_PORT", "8484")),
        proxy_headers=True,
    )


if __name__ == "__main__":
    run()
