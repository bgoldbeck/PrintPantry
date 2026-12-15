from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.wiki import make_router


def client(db):
    app = FastAPI()
    app.include_router(make_router(db))
    return TestClient(app)


def test_wiki_keeps_edits_and_stable_links(tmp_path):
    db = tmp_path / "wiki.db"
    c = client(db)
    article, = c.get("/api/wiki").json()
    assert article["id"] == "p1s-extruder-jam"
    assert "external spool" in article["markdown"]
    assert "remove_the_extruder_screws.jpeg" in article["markdown"]
    path = "/api/wiki/" + article["id"]
    article["markdown"] += "\n\nWorkshop notes"
    assert c.put(path, json=article).status_code == 200
    assert c.put(path, json=article).status_code == 409
    assert c.put("/api/wiki/missing", json=article).status_code == 404
    extra = dict(title="A different guide", topic="Printing", markdown="## Overview")
    created = c.post("/api/wiki", json=extra)
    assert created.status_code == 201
    assert c.post("/api/wiki", json={**extra, "title": "  "}).status_code == 422
    saved = client(db).get("/api/wiki").json()
    assert len(saved) == 2
    assert saved[0]["id"] == created.json()["id"]
    assert saved[1]["markdown"] == article["markdown"]
    assert saved[1]["revision"] == 2
