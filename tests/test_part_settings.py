"""Print settings per part: saving them, slicing with them, and the 3MF download."""
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "slicer"))

import objects as O  # noqa: E402
import service  # noqa: E402

from app import process_settings as PS  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.part_settings import split_scopes  # noqa: E402
from app.slicing import SlicerClient  # noqa: E402
from test_library import demo  # noqa: E402

STRONG = {"overrides": {"wall_loops": 6, "sparse_infill_density": "40"}, "filament": " PETG ", "note": "Opening up"}


class FakeSlicer(SlicerClient):
    def __init__(self):
        super().__init__("http://slicer")
        self.jobs = []
        self.ready = []

    def call(self, method, path, timeout=None, **kw):
        if path == "/jobs":
            self.jobs.append(kw["json"])
            return {"id": "abc", "state": "queued"}
        return {}

    def raw(self, method, path, timeout=None, **kw):
        assert path == "/ready"
        self.ready.append(kw["json"])
        return b"PK-ready"


@pytest.fixture()
def lib(tmp_path):
    folder = tmp_path / "library" / "Brackets" / "Pipe clamp"
    folder.mkdir(parents=True)
    demo.write_stl(folder / "saddle.stl", demo._box(0, 0, 0, 10, 20, 30))
    demo.write_stl(folder / "clip.stl", demo._box(0, 0, 0, 10, 10, 2))
    return tmp_path / "library"


@pytest.fixture()
def slicer():
    return FakeSlicer()


@pytest.fixture()
def client(tmp_path, lib, slicer):
    settings = Settings(library=lib, data=tmp_path / "data", password="", scan_interval=0)
    with TestClient(create_app(settings, background_scan=False, slicer=slicer)) as c:
        yield c


def model(client):
    m = client.get("/api/models").json()["models"][0]
    m = client.get(f"/api/models/{m['id']}").json()
    return m, {f["name"]: f["id"] for f in m["files"]}


def test_catalog_says_what_a_part_can_have():
    cat = PS.catalog()
    assert cat["wall_loops"]["scope"] == "part" and cat["brim_type"]["scope"] == "object"
    assert "scope" not in cat["skirt_loops"] and "scope" not in cat["support_filament"]
    assert split_scopes({"wall_loops": "6", "layer_height": "0.2", "skirt_loops": "1"}) == {
        "part": {"wall_loops": "6"}, "object": {"layer_height": "0.2"}}


def test_own_settings_win_over_the_models(client):
    m, ids = model(client)
    assert m["print_settings"] == {"model": None, "parts": {}}
    r = client.put(f"/api/models/{m['id']}/print-settings", json=STRONG)
    assert r.json()["settings"] == {"overrides": {"wall_loops": "6", "sparse_infill_density": "40%"},
                                    "filament": "PETG", "note": "Opening up"}
    client.put(f"/api/files/{ids['clip.stl']}/print-settings", json={"overrides": {"wall_loops": "3"}})
    got = client.get("/api/print-settings", params={"ids": ",".join(ids.values())}).json()
    assert got[ids["saddle.stl"]]["source"] == "model" and got[ids["saddle.stl"]]["filament"] == "PETG"
    assert got[ids["clip.stl"]]["overrides"] == {"wall_loops": "3"} and got[ids["clip.stl"]]["filament"] == ""
    r = client.put(f"/api/files/{ids['clip.stl']}/print-settings", json={"clear": True})
    assert r.json()["settings"]["source"] == "model"


def test_only_checked_settings_a_part_can_have(client):
    _, ids = model(client)
    url = f"/api/files/{ids['clip.stl']}/print-settings"
    assert "whole plate" in client.put(url, json={"overrides": {"skirt_loops": 2}}).json()["detail"]
    for bad in ({"wall_loops": "many"}, {"machine_start_gcode": "G28"}):
        assert client.put(url, json={"overrides": bad}).status_code == 400
    assert client.get("/api/print-settings", params={"ids": ids["clip.stl"]}).json() == {}


def test_rename_and_move_keep_them(client):
    m, ids = model(client)
    client.put(f"/api/files/{ids['clip.stl']}/print-settings", json={"overrides": {"wall_loops": "3"}})
    client.put(f"/api/models/{m['id']}/print-settings", json=STRONG)
    client.put(f"/api/files/{ids['clip.stl']}/rename", json={"name": "tool clip.stl"})
    client.put(f"/api/models/{m['id']}/rename", json={"name": "Strong clamp"})
    m, ids = model(client)
    assert m["name"] == "Strong clamp" and m["print_settings"]["model"]["filament"] == "PETG"
    assert m["print_settings"]["parts"][ids["tool clip.stl"]]["overrides"] == {"wall_loops": "3"}
    client.delete(f"/api/files/{ids['tool clip.stl']}")
    assert model(client)[0]["print_settings"]["parts"] == {}


def test_slicing_sends_each_parts_settings(client, slicer):
    _, ids = model(client)
    client.put(f"/api/files/{ids['saddle.stl']}/print-settings", json=STRONG)
    body = {"file_id": ids["clip.stl"], "extra_files": [ids["saddle.stl"]], "machine": "M", "process": "P", "filaments": ["F"]}
    assert client.post("/api/slicer/jobs", json=body).status_code == 200
    assert slicer.jobs[-1]["object_settings"] == {
        "Brackets/Pipe clamp/saddle.stl": {"part": {"wall_loops": "6", "sparse_infill_density": "40%"}}}
    assert "part_settings" not in slicer.jobs[-1]
    client.post("/api/slicer/jobs", json={**body, "part_settings": False})
    assert "object_settings" not in slicer.jobs[-1]


def test_download_and_slicer_link(client, slicer):
    _, ids = model(client)
    fid = ids["saddle.stl"]
    client.put(f"/api/files/{fid}/print-settings", json=STRONG)
    turned = [1, 0, 0, 0, 0, -1, 0, 1, 0]
    client.put(f"/api/files/{fid}/orientation", json={"matrix": turned})
    r = client.get(f"/api/files/{fid}/ready")
    assert r.content == b"PK-ready" and "saddle.3mf" in r.headers["content-disposition"]
    assert slicer.ready[-1]["orient"] == {"Brackets/Pipe clamp/saddle.stl": turned}
    assert slicer.ready[-1]["settings"]["part"]["wall_loops"] == "6"
    path = client.post(f"/api/files/{fid}/link", params={"ready": 1}).json()["path"]
    assert path.endswith("/saddle.3mf") and client.get(path).content == b"PK-ready"
    assert client.get(path.replace("ready-", "")).status_code == 403  # the signature covers it


# ---------------------------------------------------------------- the slicer's side

OWN = {"object": {"brim_type": "outer_only"}, "part": {"wall_loops": "6"}}


def config(path):
    with zipfile.ZipFile(path) as z:
        return ET.fromstring(z.read(O.MODEL_SETTINGS))


def meta(el):
    return {m.get("key"): m.get("value") for m in el.findall("metadata")}


@pytest.fixture()
def svc(monkeypatch, tmp_path, lib):
    monkeypatch.setattr(service, "LIBRARY", lib)
    monkeypatch.setattr(service, "WORK", tmp_path / "work")
    monkeypatch.setattr(service, "ORIENTED", tmp_path / "work" / "oriented")
    return service


def test_ready_3mf_of_an_stl(svc, tmp_path):
    rel = "Brackets/Pipe clamp/saddle.stl"
    out = tmp_path / "out.3mf"
    out.write_bytes(svc.ready_3mf({"path": rel, "settings": OWN}))
    obj, = config(out).findall("object")
    assert meta(obj)["wall_loops"] == "6" and meta(obj)["brim_type"] == "outer_only"
    with zipfile.ZipFile(out) as z:
        assert "Metadata/project_settings.config" not in z.namelist()  # no printer profile to replace the user's
    # As the file lies, not auto-oriented (30 mm tall is not the least overhang) ...
    assert [round(v) for v in O.threemf_items(out, True)[0].size] == [10, 20, 30]
    # ... unless a print orientation was saved.
    out.write_bytes(svc.ready_3mf({"path": rel, "orient": {rel: [1, 0, 0, 0, 0, -1, 0, 1, 0]}}))
    assert [round(v) for v in O.threemf_items(out, True)[0].size] == [10, 30, 20]


def test_settings_go_into_a_project(tmp_path, lib):
    src, dst = tmp_path / "in.3mf", tmp_path / "out.3mf"
    O.plate_3mf([lib / "Brackets/Pipe clamp/saddle.stl"], {}, src)
    with zipfile.ZipFile(src) as z:
        files = {n: z.read(n) for n in z.namelist()}
    files[O.MODEL_SETTINGS] = files[O.MODEL_SETTINGS].replace(
        b'  <part ', b'  <metadata key="wall_loops" value="2"/><part ', 1).replace(
        b"</part>", b'<metadata key="wall_loops" value="3"/></part>'
                    b'<part id="99" subtype="modifier_part"><metadata key="wall_loops" value="9"/></part>', 1)
    with zipfile.ZipFile(src, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    O.settings_3mf(src, dst, OWN)
    obj = config(dst).find("object")
    assert [m.get("value") for m in obj.findall("metadata") if m.get("key") == "wall_loops"] == ["6"]
    part, modifier = obj.findall("part")
    assert "wall_loops" not in meta(part) and meta(modifier)["wall_loops"] == "9"
    # A 3MF without any slicer settings gets them too.
    with zipfile.ZipFile(src, "w") as z:
        for n, d in files.items():
            if n != O.MODEL_SETTINGS:
                z.writestr(n, d)
    O.settings_3mf(src, dst, OWN)
    assert meta(config(dst).find("object"))["wall_loops"] == "6"


def test_parts_on_one_plate_keep_their_own(tmp_path, lib):
    folder = lib / "Brackets/Pipe clamp"
    paths, out = [folder / "saddle.stl", folder / "clip.stl"], tmp_path / "out.3mf"
    O.plate_3mf(paths, {}, out, keep_positions=False, settings=[OWN, {}])
    a, b = config(out).findall("object")
    assert meta(a)["wall_loops"] == "6" and "wall_loops" not in meta(b)
    # Kept together as one object: walls go on the part.
    O.plate_3mf(paths, {}, out, keep_positions=True, settings=[OWN, {}])
    obj, = config(out).findall("object")
    assert [meta(p).get("wall_loops") for p in obj.findall("part")] == ["6", None]
    assert "wall_loops" not in meta(obj) and meta(obj)["brim_type"] == "outer_only"


def test_object_settings_are_checked(svc):
    rel = "Brackets/Pipe clamp/saddle.stl"
    assert svc.clean_object_settings({rel: {"part": {"wall_loops": ["6"]}}}) == {rel: {"part": {"wall_loops": "6"}}}
    for bad in ({"../x.stl": {}}, {rel: {"plate": {}}}, {rel: {"part": {"post_process": "rm"}}}):
        with pytest.raises(svc.BadRequest):
            svc.clean_object_settings(bad)
