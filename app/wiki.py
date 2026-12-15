"""Shared workshop notes. Stable links and revision checks protect concurrent edits."""
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class Article(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=140)
    topic: str = Field(min_length=1, max_length=60)
    markdown: str = Field(min_length=1, max_length=60000)


class Edit(Article):
    revision: int = Field(ge=1)


def make_router(db: Path) -> APIRouter:
    router = APIRouter(prefix="/api/wiki")

    def connect():
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        return closing(conn)

    with connect() as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS wiki_articles (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, topic TEXT NOT NULL,
            markdown TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1)""")
        conn.execute("INSERT OR IGNORE INTO wiki_articles(id,title,topic,markdown) VALUES(?,?,?,?)",
                     ("p1s-extruder-jam", "P1S filament jam and stuck cutter", "Printer repair",
                      Path(__file__).with_name("p1s-extruder-jam.md").read_text(encoding="utf-8").strip()))

    @router.get("")
    def articles():
        with connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM wiki_articles ORDER BY title COLLATE NOCASE")]

    @router.post("", status_code=201)
    def create(data: Article):
        key = uuid4().hex
        with connect() as conn, conn:
            conn.execute("INSERT INTO wiki_articles(id,title,topic,markdown) VALUES(?,?,?,?)",
                         (key, data.title, data.topic, data.markdown))
        return {"id": key}

    @router.put("/{key}")
    def update(key: str, data: Edit):
        with connect() as conn, conn:
            result = conn.execute("""UPDATE wiki_articles SET title=?,topic=?,markdown=?,revision=revision+1
                                     WHERE id=? AND revision=?""",
                                  (data.title, data.topic, data.markdown, key, data.revision))
            if not result.rowcount:
                if not conn.execute("SELECT 1 FROM wiki_articles WHERE id=?", (key,)).fetchone():
                    raise HTTPException(404, "Article not found")
                raise HTTPException(409, "Another edit was saved. Copy your changes before reloading.")
        return {"id": key}

    return router
