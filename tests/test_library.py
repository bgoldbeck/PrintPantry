import zipfile
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import formats
from app.config import Settings
from app.main import create_app
from app.scanner import group_key

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("demo", ROOT / "scripts" / "make_demo_library.py")
demo = importlib.util.module_from_spec(spec)
sys.modules["demo"] = demo
spec.loader.exec_module(demo)


@pytest.fixture()
def library(tmp_path):
    return demo.make_demo(tmp_path / "library")


@pytest.fixture()
def client(tmp_path, library):
    settings = Settings(library=library, data=tmp_path / "data", password="", scan_interval=0)
    app = create_app(settings, background_scan=False)
    with TestClient(app) as c:
        yield c


def by_name(client, name):
    res = client.get("/api/models", params={"q": name}).json()
    return next(m for m in res["models"] if m["name"] == name)


# ---------------------------------------------------------------- formats


def test_sliced_3mf_plates(library):
    info = formats.read_info(library / "Tools/Wrench Holder/wrench_holder_P1S_PLA.gcode.3mf")
    assert info.kind == "sliced3mf"
    assert info.printer_model == "Bambu Lab P1S"
    assert [p.index for p in info.plates] == [1, 2]
    p2 = info.plates[1]
    assert p2.seconds == 2700
    assert p2.grams == pytest.approx(20.3)
    assert [f.color for f in p2.filaments] == ["#282828", "#F0F0F0"]
    assert all(p.has_thumbnail for p in info.plates)
    assert "wrench_holder.stl" in info.objects


def test_project_3mf(library):
    info = formats.read_info(library / "Tools/Wrench Holder/wrench_holder.3mf")
    assert info.kind == "project3mf"
    assert info.plates[0].has_thumbnail
    assert "wrench_holder.stl" in info.objects


def test_u1_gcode(library):
    path = library / "Organizers/Gridfinity Bin 2x1/bin_2x1_U1_4color.gcode"
    info = formats.read_info(path)
    assert info.kind == "gcode"
    assert info.printer_model == "Snapmaker U1"
    plate = info.plates[0]
    assert plate.seconds == 2 * 3600 + 13 * 60
    assert len(plate.filaments) == 4
    assert plate.grams == pytest.approx(56.5)
    data, mime = formats.read_gcode_thumbnail(path)
    assert mime == "image/png" and data.startswith(b"\x89PNG")


def test_gcode_skips_unused_toolheads(tmp_path):
    path = tmp_path / "x.gcode"
    demo.write_u1_gcode(path, ["x.stl"], 600, [("PETG", (1, 2, 3), 5.0)])
    info = formats.read_info(path)
    assert len(info.plates[0].filaments) == 1
    assert info.plates[0].filaments[0].type == "PETG"


def test_broken_3mf_does_not_crash(tmp_path):
    bad = tmp_path / "broken.3mf"
    bad.write_bytes(b"not a zip")
    info = formats.read_info(bad)
    assert info.error


def test_group_key_strips_printer_suffixes():
    assert group_key("planter_P1S.gcode.3mf") == "planter"
    assert group_key("planter_U1.gcode") == "planter"
    assert group_key("Planter_plate_2_PETG.3mf") == "planter"
    assert group_key("planter.stl") == "planter"


# ---------------------------------------------------------------- API


def test_categories_and_icons(client):
    lib = client.get("/api/library").json()
    names = [c["name"] for c in lib["categories"]]
    assert names[-1] == "Uncategorized"
    assert {"Tools", "Organizers", "Garden", "Toys & Games", "Printer Upgrades"} <= set(names)
    tools = next(c for c in lib["categories"] if c["name"] == "Tools")
    assert tools["icon"] == "wrench"
    assert tools["model_count"] == 2


def test_model_groups_files(client):
    m = client.get(f"/api/models/{by_name(client, 'Wrench Holder')['id']}").json()
    kinds = sorted(f["kind"] for f in m["files"])
    assert kinds == ["gcode", "project3mf", "sliced3mf", "stl"]
    printers = {f["name"]: f["printer"] for f in m["files"] if f["printer"]}
    assert printers == {"wrench_holder_P1S_PLA.gcode.3mf": "p1s", "wrench_holder_U1.gcode": "u1"}
    # files in sub-folders of a model folder belong to it
    hook = client.get(f"/api/models/{by_name(client, 'Wall Hook')['id']}").json()
    assert {f["name"] for f in hook["files"]} == {"hook.stl", "hook_x4.gcode.3mf"}


def test_loose_files_grouped_by_name(client):
    planter = by_name(client, "planter")
    assert planter["counts"] == {"stl": 1, "project": 0, "sliced": 2, "parametric": 0}
    assert planter["printers"] == ["p1s", "u1"]
    label = by_name(client, "plant label")
    assert label["counts"]["sliced"] == 0


def test_thumbnails_and_raw(client):
    m = client.get(f"/api/models/{by_name(client, 'Wrench Holder')['id']}").json()
    sliced = next(f for f in m["files"] if f["kind"] == "sliced3mf")
    r = client.get(f"/api/files/{sliced['id']}/thumb", params={"plate": 2})
    assert r.status_code == 200 and r.content.startswith(b"\x89PNG")
    stl = next(f for f in m["files"] if f["kind"] == "stl")
    r = client.get(f"/api/files/{stl['id']}/raw")
    assert r.status_code == 200 and len(r.content) == stl["size"]
    r = client.get(f"/api/files/{stl['id']}/raw", params={"download": 1})
    assert "attachment" in r.headers["content-disposition"]


def test_stl_preview_upload(client):
    m = by_name(client, "Dice Tower")
    file_id = m["cover"]["file"]
    assert client.get(f"/api/files/{file_id}/thumb").status_code == 404
    png = demo.png(8, 8, (1, 2, 3))
    assert client.put(f"/api/files/{file_id}/thumb", content=png).status_code == 200
    assert client.get(f"/api/files/{file_id}/thumb").content == png
    assert client.put(f"/api/files/{file_id}/thumb", content=b"nope").status_code == 400


def test_sliced_toolpath_picture_upload(client, library):
    """Sliced files without their own thumbnail get a stored picture per plate."""
    (library / "Tools" / "Wrench Holder" / "headless_U1.gcode").write_text(
        "; generated by OrcaSlicer 2.4.2\n; printer_model = Snapmaker U1\nG28\nG1 X10 Y10 E1\n")
    (library / "Tools" / "Wrench Holder" / "photo.png").write_bytes(demo.png(4, 4, (9, 9, 9)))
    client.post("/api/rescan")
    gcode = None
    for _ in range(100):
        files = [f for mm in client.get("/api/models").json()["models"]
                 for f in client.get(f"/api/models/{mm['id']}").json()["files"]]
        gcode = next((f for f in files if f["name"] == "headless_U1.gcode"), None)
        if gcode and any(f["name"] == "photo.png" for f in files):
            break
        time.sleep(0.05)
    assert not f_has_thumb(gcode)
    url = f"/api/files/{gcode['id']}/thumb"
    assert client.get(url).status_code == 404
    one, two = demo.png(8, 8, (1, 2, 3)), demo.png(8, 8, (4, 5, 6))
    assert client.put(url, params={"plate": 1}, content=one).status_code == 200
    assert client.put(url, params={"plate": 2}, content=two).status_code == 200
    assert client.get(url).content == one
    assert client.get(url, params={"plate": 2}).content == two
    picture = next(f for f in files if f["kind"] == "image")
    assert client.put(f"/api/files/{picture['id']}/thumb", content=one).status_code == 400


def test_project_without_picture_gets_stored_render(client, library):
    """A project 3MF saved without a plate picture shows one drawn from its meshes."""
    files = [f for mm in client.get("/api/models").json()["models"]
             for f in client.get(f"/api/models/{mm['id']}").json()["files"]]
    name = next(f["name"] for f in files if f["kind"] == "project3mf")
    src = next(library.rglob(name))
    bare = src.parent / "bare project.3mf"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(bare, "w") as zout:
        for item in zin.infolist():
            if not item.filename.lower().endswith(".png"):
                zout.writestr(item, zin.read(item))
    client.post("/api/rescan")
    project = None
    for _ in range(100):
        files = [f for mm in client.get("/api/models").json()["models"]
                 for f in client.get(f"/api/models/{mm['id']}").json()["files"]]
        project = next((f for f in files if f["name"] == "bare project.3mf"), None)
        if project:
            break
        time.sleep(0.05)
    assert project and project["kind"] == "project3mf" and not f_has_thumb(project)
    url = f"/api/files/{project['id']}/thumb"
    assert client.get(url).status_code == 404
    pic = demo.png(8, 8, (7, 8, 9))
    assert client.put(url, params={"plate": 1}, content=pic).status_code == 200
    assert client.get(url).content == pic


def f_has_thumb(f):
    return any(p["has_thumbnail"] for p in f.get("plates") or [])


def test_prune_keeps_plate_pictures(tmp_path):
    from types import SimpleNamespace

    from app.main import prune_thumbs

    for name in ("g-100-5-p1.png", "g-100-5-p2.png", "g-90-5-p1.png"):
        (tmp_path / name).write_bytes(b"x")
    assert prune_thumbs(tmp_path, [SimpleNamespace(id="g", mtime=100.2, size=5)]) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["g-100-5-p1.png", "g-100-5-p2.png"]


def test_unknown_file_404(client):
    assert client.get("/api/files/doesnotexist/raw").status_code == 404


def test_category_override(client):
    r = client.put("/api/categories/Garden", json={"icon": "flower", "color": "#123456"})
    assert r.status_code == 200
    client.post("/api/rescan")
    garden = client.get("/api/categories/Garden").json()
    assert garden["icon"] == "flower" and garden["color"] == "#123456"
    assert client.put("/api/categories/Garden", json={"icon": "<script>"}).status_code == 400


def test_category_json_file(tmp_path, library):
    (library / "Tools" / "_category.json").write_text(json.dumps({"icon": "hammer"}))
    settings = Settings(library=library, data=tmp_path / "d2", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        tools = c.get("/api/categories/Tools").json()
        assert tools["icon"] == "hammer"


def test_search(client):
    res = client.get("/api/models", params={"q": "gridfinity"}).json()
    assert [m["name"] for m in res["models"]] == ["Gridfinity Bin 2x1"]
    res = client.get("/api/models", params={"printer": "u1"}).json()
    assert {m["name"] for m in res["models"]} == {"Wrench Holder", "Gridfinity Bin 2x1", "planter"}


def test_missing_library(tmp_path):
    settings = Settings(library=tmp_path / "nope", data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        assert "not found" in c.get("/api/library").json()["error"]


def test_password_login(tmp_path, library):
    settings = Settings(library=library, data=tmp_path / "d3", password="hunter2", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        assert c.get("/api/library").status_code == 401
        assert c.get("/healthz").status_code == 200
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        c.post("/login", data={"password": "wrong"}, follow_redirects=False)
        assert c.get("/api/library").status_code == 401
        c.post("/login", data={"password": "hunter2"}, follow_redirects=False)
        assert c.get("/api/library").status_code == 200


def test_spa_fallback(client):
    r = client.get("/")
    assert r.status_code == 200 and "Print Pantry" in r.text
    assert client.get("/api/nope").status_code == 404


def test_type_folders_are_merged(tmp_path):
    """library/stls/x.stl + library/3mf/x.3mf (Brandon's layout) -> one model."""
    lib = tmp_path / "lib"
    demo.write_stl(lib / "stls" / "Pot Ladle Clip-Pot Ladle Clip.stl", demo.SHAPES["cube"]())
    demo.write_project_3mf(lib / "3mf" / "Pot Ladle Clip-Pot Ladle Clip.3mf", ["Pot Ladle Clip-Pot Ladle Clip.stl"], (1, 2, 3))
    demo.write_stl(lib / "Kitchen" / "Spoon Rest" / "stl" / "rest.stl", demo.SHAPES["cube"]())
    demo.write_u1_gcode(lib / "Kitchen" / "Spoon Rest" / "gcode" / "rest_U1.gcode", ["rest.stl"], 60, [("PLA", (1, 2, 3), 1.0)])
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        cats = [x["name"] for x in c.get("/api/library").json()["categories"]]
        assert cats == ["Kitchen", "Uncategorized"]
        unc = c.get("/api/categories/Uncategorized").json()["models"]
        assert len(unc) == 1 and unc[0]["counts"]["stl"] == 1 and unc[0]["counts"]["project"] == 1
        kitchen = c.get("/api/categories/Kitchen").json()["models"]
        assert [m["name"] for m in kitchen] == ["Spoon Rest"] and kitchen[0]["counts"]["sliced"] == 1


# ---------------------------------------------------------------- STLs and their 3MFs


def test_stl_without_3mf_is_a_viewable_model(client):
    for name in ("plant label", "Dice Tower", "loose part"):
        m = client.get(f"/api/models/{by_name(client, name)['id']}").json()
        stls = [f for f in m["files"] if f["kind"] == "stl"]
        assert len(stls) == 1
        assert m["stl_links"] == {stls[0]["id"]: {"projects": [], "sliced": []}}
        assert client.get(f"/api/files/{stls[0]['id']}/raw").status_code == 200


def test_stl_with_several_3mfs(tmp_path):
    lib = tmp_path / "lib"
    obj = "Pot Ladle Clip-Pot Ladle Clip.stl"
    demo.write_stl(lib / "stls" / obj, demo.SHAPES["cube"]())
    demo.write_project_3mf(lib / "3mf" / "Pot Ladle Clip-Pot Ladle Clip.3mf", [obj], (1, 2, 3))
    demo.write_project_3mf(lib / "3mf" / "Pot Ladle Clip-Pot Ladle Clip x4.3mf", [obj], (1, 2, 3))
    # named differently, but the object inside is the STL
    demo.write_project_3mf(lib / "3mf" / "ladle clips for mum.3mf", [obj], (1, 2, 3))
    demo.write_stl(lib / "stls" / "lonely.stl", demo.SHAPES["cube"]())
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        models = c.get("/api/categories/Uncategorized").json()["models"]
        assert sorted((m["name"], m["counts"]["stl"], m["counts"]["project"]) for m in models) == [
            ("Pot Ladle Clip-Pot Ladle Clip", 1, 3),
            ("lonely", 1, 0),
        ]
        clip = c.get(f"/api/models/{next(m['id'] for m in models if m['counts']['project'])}").json()
        [links] = clip["stl_links"].values()
        assert len(links["projects"]) == 3


def test_stl_links_with_several_stls(tmp_path):
    lib = tmp_path / "lib"
    folder = lib / "Organizers" / "Bin"
    demo.write_stl(folder / "bin.stl", demo.SHAPES["cube"]())
    demo.write_stl(folder / "lid.stl", demo.SHAPES["cube"]())
    demo.write_project_3mf(folder / "bin.3mf", ["bin.stl"], (1, 2, 3))
    demo.write_project_3mf(folder / "bin and lid.3mf", ["bin.stl", "lid.stl"], (1, 2, 3))
    demo.write_project_3mf(folder / "lid_tall.3mf", ["something else"], (1, 2, 3))
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        mid = c.get("/api/categories/Organizers").json()["models"][0]["id"]
        m = c.get(f"/api/models/{mid}").json()
        name = {f["id"]: f["name"] for f in m["files"]}
        got = {name[s]: sorted(name[p] for p in l["projects"]) for s, l in m["stl_links"].items()}
        assert got == {"bin.stl": ["bin and lid.3mf", "bin.3mf"], "lid.stl": ["bin and lid.3mf", "lid_tall.3mf"]}


def test_slicer_download_link_works_without_login(tmp_path, library):
    settings = Settings(library=library, data=tmp_path / "d4", password="hunter2", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        c.post("/login", data={"password": "hunter2"}, follow_redirects=False)
        mid = c.get("/api/models", params={"q": "Wrench"}).json()["models"][0]["id"]
        stl = next(f for f in c.get(f"/api/models/{mid}").json()["files"] if f["kind"] == "stl")
        link = c.post(f"/api/files/{stl['id']}/link").json()["path"]
        assert link.startswith("/api/dl/") and link.endswith("/wrench_holder.stl") and "?" not in link
        c.cookies.clear()
        assert c.post(f"/api/files/{stl['id']}/link").status_code == 401  # making links needs login
        r = c.get(link)
        assert r.status_code == 200 and r.content[:5] != b"<!doc"
        token = link.split("/")[3]
        fid, exp, sig = token.split(".")
        assert c.get(f"/api/dl/{fid}.{exp}.{'0' * len(sig)}/x.stl").status_code == 403
        assert c.get(f"/api/dl/{fid}.1.{sig}/x.stl").status_code == 403


def test_slicer_preference(client):
    assert client.get("/api/prefs").json()["slicer"] == "snapmaker"
    assert client.put("/api/prefs", json={"slicer": "bambu"}).json()["slicer"] == "bambu"
    assert client.get("/api/prefs").json()["slicer"] == "bambu"
    assert client.put("/api/prefs", json={"slicer": "cura"}).status_code == 400


def test_prune_thumbs(tmp_path):
    from types import SimpleNamespace

    from app.main import prune_thumbs

    (tmp_path / "abc-100-5.png").write_bytes(b"x")
    (tmp_path / "abc-90-5.png").write_bytes(b"x")
    (tmp_path / "gone-1-1.png").write_bytes(b"x")
    stl = SimpleNamespace(id="abc", mtime=100.7, size=5)
    assert prune_thumbs(tmp_path, [stl]) == 2
    assert [p.name for p in tmp_path.iterdir()] == ["abc-100-5.png"]


def test_gcode_object_names_keep_spaces(tmp_path):
    g = tmp_path / "clip_U1.gcode"
    g.write_text("; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n"
                 "EXCLUDE_OBJECT_DEFINE NAME=Pot_Ladle_Clip.stl_id_0_copy_0 CENTER=1,2\n"
                 "; printing object Pot Ladle Clip.stl id:0 copy 0\nG1 X1\n")
    assert formats.read_info(g).plates[0].objects == ["Pot Ladle Clip.stl"]


# ---------------------------------------------------------------- moving models


def test_recategorize_loose_files_makes_model_folder(tmp_path):
    """Loose files (Brandon's type-folder layout) get their own folder when moved."""
    lib = tmp_path / "lib"
    stl = "Pot Ladle Clip-Pot Ladle Clip.stl"
    demo.write_stl(lib / "stls" / stl, demo.SHAPES["cube"]())
    demo.write_project_3mf(lib / "3mf" / "Pot Ladle Clip-Pot Ladle Clip.3mf", [stl], (1, 2, 3))
    demo.write_stl(lib / "stls" / "other thing.stl", demo.SHAPES["cube"]())
    (lib / "Kitchen").mkdir()
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        m = next(x for x in c.get("/api/models").json()["models"] if "Ladle" in x["name"])
        files = c.get(f"/api/models/{m['id']}").json()["files"]
        stl_id = next(f["id"] for f in files if f["kind"] == "stl")
        c.put(f"/api/models/{m['id']}/tags", json={"tags": ["kitchen"]})
        hist = c.app.state.history
        with hist._lock:
            hist._db.execute(
                "INSERT INTO prints (printer, file, file_id, model_id, status, created) VALUES ('u1', 'x', ?, ?, 'success', 0)",
                (stl_id, m["id"]))
            hist._db.commit()
        thumbs = settings.data / "thumbs"
        thumbs.mkdir(parents=True, exist_ok=True)
        (thumbs / f"{stl_id}-1-2.png").write_bytes(b"png")

        r = c.put(f"/api/models/{m['id']}/category", json={"category": "Kitchen"})
        assert r.status_code == 200, r.text
        new_id = r.json()["id"]
        folder = lib / "Kitchen" / "Pot Ladle Clip"
        assert (folder / "stls" / stl).is_file() and (folder / "3mf" / "Pot Ladle Clip-Pot Ladle Clip.3mf").is_file()
        assert not (lib / "stls" / stl).exists() and (lib / "stls" / "other thing.stl").exists()

        moved = c.get(f"/api/models/{new_id}").json()
        assert moved["category"] == "Kitchen" and moved["name"] == "Pot Ladle Clip"
        assert moved["tags"] == ["kitchen"]
        new_stl = next(f["id"] for f in moved["files"] if f["kind"] == "stl")
        row = hist._db.execute("SELECT file_id, model_id FROM prints").fetchone()
        assert tuple(row) == (new_stl, new_id)
        assert (thumbs / f"{new_stl}-1-2.png").exists()

        # moving again (now a folder model) and renaming both work
        r = c.put(f"/api/models/{new_id}/category", json={"category": "Tools"})
        assert r.status_code == 200 and (lib / "Tools" / "Pot Ladle Clip" / "stls" / stl).is_file()
        r = c.put(f"/api/models/{r.json()['id']}/rename", json={"name": "Ladle Clip"})
        assert r.status_code == 200 and (lib / "Tools" / "Ladle Clip" / "stls" / stl).is_file()
        # a model can't be dropped into the library root
        r = c.put(f"/api/models/{r.json()['id']}/category", json={"category": "Uncategorized"})
        assert r.status_code == 400


def test_rename_loose_file_in_category(client, library):
    label = by_name(client, "plant label")
    r = client.put(f"/api/models/{label['id']}/rename", json={"name": "Plant Label"})
    assert r.status_code == 200, r.text
    m = client.get(f"/api/models/{r.json()['id']}").json()
    assert m["name"] == "Plant Label" and m["path"] == f"{m['category']}/Plant Label"


def test_failed_move_puts_files_back(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    stl = "Pot Ladle Clip-Pot Ladle Clip.stl"
    demo.write_stl(lib / "stls" / stl, demo.SHAPES["cube"]())
    demo.write_project_3mf(lib / "3mf" / "Pot Ladle Clip-Pot Ladle Clip.3mf", [stl], (1, 2, 3))
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False), raise_server_exceptions=False) as c:
        m = c.get("/api/models").json()["models"][0]
        import os as _os
        real, calls = _os.rename, []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) == 2:
                raise PermissionError(13, "Permission denied")
            return real(src, dst)

        monkeypatch.setattr("app.main.os.rename", flaky)
        r = c.put(f"/api/models/{m['id']}/category", json={"category": "Kitchen"})
        monkeypatch.setattr("app.main.os.rename", real)
        assert r.status_code == 500 and "Nothing was changed" in r.json()["detail"]
        assert (lib / "stls" / stl).is_file() and (lib / "3mf" / "Pot Ladle Clip-Pot Ladle Clip.3mf").is_file()
        assert not (lib / "Kitchen" / "Pot Ladle Clip").exists()


def test_recategorize_loose_copy_merges_instead_of_duplicate(tmp_path):
    """A library sync can bring back loose copies of files already moved into a
    model folder; moving them again must not make "Pot Ladle Clip (2)"."""
    lib = tmp_path / "lib"
    stl = "Pot Ladle Clip-Pot Ladle Clip.stl"
    demo.write_stl(lib / "stls" / stl, demo.SHAPES["cube"]())
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        m = c.get("/api/models").json()["models"][0]
        first = c.put(f"/api/models/{m['id']}/category", json={"category": "Kitchen"}).json()["id"]
        demo.write_stl(lib / "stls" / stl, demo.SHAPES["cube"]())  # the sync puts it back
        c.post("/api/rescan")
        c.app.state.scanner.scan()
        m = next(x for x in c.get("/api/models").json()["models"] if x["id"] != first)
        r = c.put(f"/api/models/{m['id']}/category", json={"category": "Kitchen"})
        assert r.status_code == 200, r.text
        assert r.json()["id"] == first
        assert not (lib / "Kitchen" / "Pot Ladle Clip (2)").exists()
        assert not (lib / "stls" / stl).exists()
        assert [x["path"] for x in c.get("/api/models").json()["models"]] == ["Kitchen/Pot Ladle Clip"]


def test_delete_model_and_source_file(client, library):
    label = by_name(client, "plant label")  # loose files
    r = client.delete(f"/api/models/{label['id']}")
    assert r.status_code == 200, r.text
    assert client.get(f"/api/models/{label['id']}").status_code == 404
    full = [client.get(f"/api/models/{m['id']}").json() for m in client.get("/api/models").json()["models"]]
    m = next(m for m in full if "#" not in m["path"] and len(m["files"]) > 1)
    f = m["files"][0]
    assert client.delete(f"/api/files/{f['id']}").status_code == 200
    left = client.get(f"/api/models/{m['id']}").json()
    assert f["id"] not in [x["id"] for x in left["files"]]
    assert client.delete(f"/api/models/{m['id']}").status_code == 200
    assert not (library / m["path"]).exists()
    assert client.delete("/api/models/nope").status_code == 404


def test_new_model_from_an_stl(tmp_path):
    lib = tmp_path / "lib"
    demo.write_stl(lib / "Kitchen" / "Rest" / "rest.stl", demo.SHAPES["cube"]())
    stl = (lib / "Kitchen" / "Rest" / "rest.stl").read_bytes()
    settings = Settings(library=lib, data=tmp_path / "d", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        def new(category, model, name, body=stl):
            return c.post("/api/models/new", params={"category": category, "model": model, "name": name}, content=body)

        r = new("kitchen", "Hook", "hook")
        assert r.status_code == 200, r.text
        assert r.json()["category"] == "Kitchen"
        m = c.get(f"/api/models/{r.json()['model_id']}").json()
        assert m["name"] == "Hook" and [f["name"] for f in m["files"]] == ["hook.stl"]
        assert new("Kitchen", "Hook", "other.stl").status_code == 409
        assert new("Uncategorized", "X", "x.stl").status_code == 400
        assert new("Garden", "Bad", "bad.stl", b"nope").status_code == 400
        assert not (lib / "Garden").exists()
        r = new("Garden", "../../Peg", "../peg.stl")
        assert r.status_code == 400 or (lib / "Garden").is_dir()
        assert not (tmp_path / "Peg").exists()
        assert "/api/models/new" in c.get("/api/openapi.json").json()["paths"]
