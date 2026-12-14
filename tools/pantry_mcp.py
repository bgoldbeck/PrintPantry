"""Print Pantry MCP server: lets Claude (or any MCP client) search and edit the
library through the app's own API, so renames keep print history linked.

Standard library only. Speaks MCP over stdio (newline-delimited JSON-RPC).

    PP_URL         app address (default http://192.168.1.140:8484)
    PP_TOKEN_FILE  file holding the API token (default ~/.print-pantry-token,
                   written by scripts\\get-api-token.cmd)

The token works only from the home network. It is sent as
``Authorization: Bearer <token>`` and never printed.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

URL = os.environ.get("PP_URL", "http://192.168.1.140:8484").rstrip("/")
TOKEN_FILE = Path(os.environ.get("PP_TOKEN_FILE", Path.home() / ".print-pantry-token"))
PROTOCOL = "2025-06-18"


class ApiError(Exception):
    pass


def token() -> str:
    try:
        t = TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        t = ""
    if not t:
        raise ApiError(f"No API token in {TOKEN_FILE}. Run scripts\\get-api-token.cmd in the Print Pantry repo.")
    return t


def api(method: str, path: str, body=None, query: dict | None = None):
    if not path.startswith("/api/"):
        raise ApiError("path must start with /api/")
    url = URL + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v not in (None, "")})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            ctype = r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        raise ApiError(f"HTTP {e.code} from {method} {path}: {detail}") from None
    except urllib.error.URLError as e:
        raise ApiError(f"Can't reach Print Pantry at {URL}: {e.reason}") from None
    if "json" in ctype:
        return json.loads(raw)
    return {"content_type": ctype, "bytes": len(raw)}


def q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


# -- tools --------------------------------------------------------------------

def _str(desc):
    return {"type": "string", "description": desc}


TOOLS = [
    {
        "name": "list_categories",
        "description": "List library categories with model counts, plus library stats.",
        "inputSchema": {"type": "object", "properties": {}},
        "run": lambda a: api("GET", "/api/library"),
    },
    {
        "name": "search_models",
        "description": "Search models by name, category, tags, file names. Every word must match. "
                       "Returns model ids for the other tools.",
        "inputSchema": {"type": "object", "properties": {
            "q": _str("search words; 'tag:x' and 'cat:x' filter"),
            "category": _str("only this category"),
            "tag": _str("only models with this tag"),
            "limit": {"type": "integer", "description": "max results (default 50)"},
        }},
        "run": lambda a: api("GET", "/api/models", query={
            "q": a.get("q", ""), "category": a.get("category", ""), "tag": a.get("tag", ""),
            "limit": a.get("limit", 50)}),
    },
    {
        "name": "get_model",
        "description": "Full detail of one model: files, tags, sections, source.",
        "inputSchema": {"type": "object", "required": ["model_id"], "properties": {"model_id": _str("model id")}},
        "run": lambda a: api("GET", f"/api/models/{q(a['model_id'])}"),
    },
    {
        "name": "rename_model",
        "description": "Rename a model (its folder). Print history stays linked. Returns the model's new id.",
        "inputSchema": {"type": "object", "required": ["model_id", "name"], "properties": {
            "model_id": _str("model id"), "name": _str("new model name")}},
        "run": lambda a: api("PUT", f"/api/models/{q(a['model_id'])}/rename", {"name": a["name"]}),
    },
    {
        "name": "move_model",
        "description": "Move a model to another category. Returns the model's new id.",
        "inputSchema": {"type": "object", "required": ["model_id", "category"], "properties": {
            "model_id": _str("model id"), "category": _str("target category name")}},
        "run": lambda a: api("PUT", f"/api/models/{q(a['model_id'])}/category", {"category": a["category"]}),
    },
    {
        "name": "set_tags",
        "description": "Replace a model's tags with this list.",
        "inputSchema": {"type": "object", "required": ["model_id", "tags"], "properties": {
            "model_id": _str("model id"), "tags": {"type": "array", "items": {"type": "string"}}}},
        "run": lambda a: api("PUT", f"/api/models/{q(a['model_id'])}/tags", {"tags": a["tags"]}),
    },
    {
        "name": "rename_file",
        "description": "Rename one file of a model (keep its extension).",
        "inputSchema": {"type": "object", "required": ["file_id", "name"], "properties": {
            "file_id": _str("file id from get_model"), "name": _str("new file name")}},
        "run": lambda a: api("PUT", f"/api/files/{q(a['file_id'])}/rename", {"name": a["name"]}),
    },
    {
        "name": "get_notes",
        "description": "Read a model's \"Print guide notes\" (Markdown, saved as pantry-guide.md in the "
                       "model folder). Empty markdown means the model has no notes yet.",
        "inputSchema": {"type": "object", "required": ["model_id"], "properties": {"model_id": _str("model id")}},
        "run": lambda a: api("GET", f"/api/models/{q(a['model_id'])}/guide"),
    },
    {
        "name": "set_notes",
        "description": "Replace a model's \"Print guide notes\" with this Markdown. Read them with get_notes "
                       "first and send the whole edited text: this overwrites. Empty text deletes the notes. "
                       "Build sets go in a ```builds block: [{\"group\", \"name\", \"note\", \"parts\": [[\"file.stl\", 2]]}].",
        "inputSchema": {"type": "object", "required": ["model_id", "markdown"], "properties": {
            "model_id": _str("model id"), "markdown": _str("the full notes, Markdown")}},
        "run": lambda a: api("PUT", f"/api/models/{q(a['model_id'])}/guide", {"markdown": a["markdown"]}),
    },
    {
        "name": "api_request",
        "description": "Call any other Print Pantry /api/ endpoint (GET, PUT or POST; no DELETE). "
                       "See /openapi.json-style routes, e.g. GET /api/history, PUT /api/models/{id}/sections.",
        "inputSchema": {"type": "object", "required": ["method", "path"], "properties": {
            "method": {"type": "string", "enum": ["GET", "PUT", "POST"]},
            "path": _str("path starting with /api/, query string allowed"),
            "body": {"type": "object", "description": "JSON body for PUT/POST"}}},
        "run": lambda a: _generic(a),
    },
]


def _generic(a):
    method = a["method"].upper()
    if method not in ("GET", "PUT", "POST"):
        raise ApiError("only GET, PUT and POST are allowed")
    return api(method, a["path"], a.get("body"))


BY_NAME = {t["name"]: t for t in TOOLS}


# -- MCP plumbing -------------------------------------------------------------

def handle(msg: dict):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        return {"protocolVersion": ver, "capabilities": {"tools": {}},
                "serverInfo": {"name": "print-pantry", "version": "1.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{k: v for k, v in t.items() if k != "run"} for t in TOOLS]}
    if method == "tools/call":
        p = msg.get("params") or {}
        tool = BY_NAME.get(p.get("name"))
        if not tool:
            raise KeyError(f"unknown tool {p.get('name')}")
        try:
            result = tool["run"](p.get("arguments") or {})
            return {"content": [{"type": "text", "text": json.dumps(result, indent=1)[:200_000]}]}
        except (ApiError, KeyError) as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    if mid is None:
        return None  # notification
    raise LookupError(f"method not found: {method}")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid = msg.get("id")
        try:
            result = handle(msg)
            if mid is None:
                continue
            out = {"jsonrpc": "2.0", "id": mid, "result": result}
        except LookupError as e:
            out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": str(e)}}
        except Exception as e:  # noqa: BLE001
            out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
        if mid is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
