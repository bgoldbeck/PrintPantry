import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.sections import FILE_NAME, clean_section
from test_library import demo


@pytest.fixture()
def plates(tmp_path):
    lib = tmp_path / "library"
    folder = lib / "Household" / "Outlet Covers"
    (folder / "generated").mkdir(parents=True)
    for name in ("SingleGang_Outlet.FCStd", "DoubleGang_Outlet.FCStd", "SingleGang_Blank.FCStd"):
        (folder / name).write_bytes(b"PK\x05\x06" + b"\0" * 18)  # empty zip
    box = demo._box(0, 0, 0, 10, 10, 2)
    demo.write_stl(folder / "SingleGang_Outlet.stl", box)
    demo.write_stl(folder / "generated" / "DoubleGang_Outlet - white.stl", box)
    demo.write_stl(folder / "Spacer.stl", box)
    demo.write_stl(lib / "Household" / "loose_hook.stl", box)
    return lib


@pytest.fixture()
def client(tmp_path, plates):
    settings = Settings(library=plates, data=tmp_path / "data", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False)) as c:
        yield c


def model(client, name):
    m = next(x for x in client.get("/api/models").json()["models"] if x["name"] == name or x["path"].endswith("#" + name))
    return client.get(f"/api/models/{m['id']}").json()


def fid(m, name):
    return next(f["id"] for f in m["files"] if f["name"] == name)


def put(client, m, **body):
    r = client.put(f"/api/models/{m['id']}/sections", json=body)
    assert r.status_code == 200, r.text
    return r.json()["sections"]


def test_clean_section():
    assert clean_section("  Single   gang/ ") == "Single gang"
    assert clean_section("\n") == ""


def test_move_inherit_rename_remove(client, plates):
    m = model(client, "Outlet Covers")
    assert m["sections"] == {"order": [], "files": {}}

    s = put(client, m, file_ids=[fid(m, "SingleGang_Outlet.FCStd"), fid(m, "SingleGang_Blank.FCStd")], section="Single gang")
    s = put(client, m, file_ids=[fid(m, "DoubleGang_Outlet.FCStd")], section="Double gang")
    assert s["order"] == ["Single gang", "Double gang"]
    # STLs made from a source follow it until moved themselves
    assert s["files"][fid(m, "SingleGang_Outlet.stl")] == {"section": "Single gang", "inherited": True}
    assert s["files"][fid(m, "DoubleGang_Outlet - white.stl")] == {"section": "Double gang", "inherited": True}
    assert fid(m, "Spacer.stl") not in s["files"]

    saved = json.loads((plates / "Household/Outlet Covers" / FILE_NAME).read_text())
    assert saved["files"]["SingleGang_Outlet.FCStd"] == "Single gang"
    # json sidecar is not a model file
    assert FILE_NAME not in [f["name"] for f in model(client, "Outlet Covers")["files"]]

    # case-insensitive reuse, explicit move beats inherited
    s = put(client, m, file_ids=[fid(m, "SingleGang_Outlet.stl")], section="double GANG")
    assert s["files"][fid(m, "SingleGang_Outlet.stl")] == {"section": "Double gang", "inherited": False}
    # take out of a section
    s = put(client, m, file_ids=[fid(m, "SingleGang_Outlet.stl")], section="")
    assert s["files"][fid(m, "SingleGang_Outlet.stl")]["inherited"] is True

    s = put(client, m, action="rename", section="Double gang", new_name="2 gang")
    assert s["order"] == ["Single gang", "2 gang"]
    s = put(client, m, action="reorder", order=["2 gang", "Single gang"])
    assert s["order"] == ["2 gang", "Single gang"]
    s = put(client, m, action="remove", section="2 gang")
    assert s["order"] == ["Single gang"]
    assert fid(m, "DoubleGang_Outlet.FCStd") not in s["files"]
    # no file in the model was touched
    assert {f["name"] for f in model(client, "Outlet Covers")["files"]} == {f["name"] for f in m["files"]}

    s = put(client, m, action="remove", section="Single gang")
    assert not (plates / "Household/Outlet Covers" / FILE_NAME).exists()


def test_rename_file_keeps_section(client):
    m = model(client, "Outlet Covers")
    put(client, m, file_ids=[fid(m, "Spacer.stl")], section="Extras")
    r = client.put(f"/api/files/{fid(m, 'Spacer.stl')}/rename", json={"name": "Spacer 2mm"})
    assert r.status_code == 200
    m = model(client, "Outlet Covers")
    assert m["sections"]["files"][fid(m, "Spacer 2mm.stl")]["section"] == "Extras"


def test_loose_model_uses_database(client, plates):
    m = model(client, "loose hook")
    s = put(client, m, file_ids=[fid(m, "loose_hook.stl")], section="Hooks")
    assert s["order"] == ["Hooks"]
    assert not list(plates.rglob(FILE_NAME))
    assert model(client, "loose hook")["sections"]["order"] == ["Hooks"]


def test_errors(client):
    m = model(client, "Outlet Covers")
    assert client.put("/api/models/nope/sections", json={}).status_code == 404
    assert client.put(f"/api/models/{m['id']}/sections", json={"action": "rename", "section": "x", "new_name": "y"}).status_code == 404
    assert client.put(f"/api/models/{m['id']}/sections", json={"action": "zap"}).status_code == 400
