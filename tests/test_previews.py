import io
import os

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import previews
from app.config import Settings
from app.main import create_app


def photo(w, h, fmt="JPEG", **kw):
    im = Image.effect_noise((w, h), 60).convert("RGB")
    out = io.BytesIO()
    im.save(out, fmt, **kw)
    return out.getvalue()


@pytest.fixture()
def site(tmp_path):
    folder = tmp_path / "library" / "Tools" / "Hook"
    folder.mkdir(parents=True)
    (folder / "photo.jpg").write_bytes(photo(2400, 1600, quality=95))
    (folder / "hook.stl").write_bytes(b"solid x\nendsolid x\n")
    settings = Settings(library=tmp_path / "library", data=tmp_path / "data", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        yield c, folder


def cover(c):
    return c.get("/api/models").json()["models"][0]["cover"]


def test_card_gets_a_small_copy_and_original_stays(site):
    c, folder = site
    original = (folder / "photo.jpg").read_bytes()
    pic = cover(c)
    r = c.get(f"/api/files/{pic['file']}/thumb", params={"w": 480, "v": pic["v"]})
    assert r.headers["content-type"] == "image/webp"
    assert Image.open(io.BytesIO(r.content)).size == (720, 480)
    assert len(r.content) < len(original) / 5
    assert "immutable" in r.headers["cache-control"]
    assert (folder / "photo.jpg").read_bytes() == original
    assert c.get(f"/api/files/{pic['file']}/thumb").content == original
    assert c.get(f"/api/files/{pic['file']}/raw").content == original


def test_replaced_photo_gets_a_new_copy(site):
    c, folder = site
    pic = cover(c)
    url = f"/api/files/{pic['file']}/thumb"
    first = c.get(url, params={"w": 480}).content
    (folder / "photo.jpg").write_bytes(photo(1000, 1500))
    os.utime(folder / "photo.jpg", (2_000_000_000, 2_000_000_000))
    c.post("/api/rescan")
    again = c.get(url, params={"w": 480, "v": pic["v"]})
    assert again.content != first
    assert "immutable" not in again.headers["cache-control"]  # old version in the address
    assert Image.open(io.BytesIO(again.content)).size == (480, 720)


def test_odd_pictures_fall_back_to_the_original(site):
    c, folder = site
    pic = cover(c)
    (folder / "photo.jpg").write_bytes(b"not a picture")
    r = c.get(f"/api/files/{pic['file']}/thumb", params={"w": 480})
    assert r.status_code == 200 and r.content == b"not a picture"


def test_sideways_phone_photo_is_upright():
    exif = Image.Exif()
    exif[0x0112] = 6
    small = previews.shrink(photo(2000, 1000, exif=exif), 480)
    assert Image.open(io.BytesIO(small)).size == (480, 960)


def test_unchanged_file_is_not_sent_again(site):
    c, folder = site
    stl = next(f for f in c.get("/api/models/" + c.get("/api/models").json()["models"][0]["id"]).json()["files"]
               if f["kind"] == "stl")
    url = f"/api/files/{stl['id']}/raw"
    tag = c.get(url).headers["etag"]
    for sent in (tag, f"W/{tag}"):
        r = c.get(url, headers={"If-None-Match": sent})
        assert r.status_code == 304 and r.content == b""
    assert c.get(url, headers={"If-None-Match": '"other"'}).status_code == 200


def test_prune_drops_removed_files(tmp_path):
    p = previews.Previews(tmp_path / "p")
    src = tmp_path / "a.png"
    src.write_bytes(photo(900, 900, "PNG"))
    kept, gone, print_photo = (p.get(i, src, 480) for i in ("aa", "bb", "h7"))
    p.prune({"aa"})
    assert kept.exists() and print_photo.exists() and not gone.exists()
