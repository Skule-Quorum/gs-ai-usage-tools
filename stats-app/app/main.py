import json
import os
import threading

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

from sources import BY_ID, SOURCES

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
app = FastAPI(title="Utilities", docs_url="/api/docs")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/sources")
def sources():
    return [{"id": s.id, "title": s.title, "description": s.description,
             "group": getattr(s, "group", "Statistics")} for s in SOURCES]


@app.get("/api/sources/{source_id}")
def source_data(source_id: str, request: Request):
    src = BY_ID.get(source_id)
    if not src:
        raise HTTPException(404, f"unknown source {source_id}")
    return src.compute(dict(request.query_params))


# User settings live in a writable volume (/data), so they survive rebuilds and apply in every browser.
SETTINGS_FILE = os.environ.get("SETTINGS_FILE", "/data/settings.json")
_settings_lock = threading.Lock()


def _read_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@app.get("/api/settings")
def get_settings():
    return _read_settings()


@app.put("/api/settings")
async def put_settings(request: Request):
    """Merge the posted sections ({"view": {...}, ...}) into the stored settings."""
    body = await request.body()
    if len(body) > 64_000:
        raise HTTPException(413, "settings too large")
    try:
        patch = json.loads(body)
    except ValueError:
        raise HTTPException(400, "body must be JSON")
    if not isinstance(patch, dict) or not all(isinstance(v, dict) for v in patch.values()):
        raise HTTPException(400, "body must be an object of sections")
    with _settings_lock:
        data = _read_settings()
        data.update(patch)
        try:
            os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
            tmp = SETTINGS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, SETTINGS_FILE)  # atomic, so a crash never leaves half a file
        except OSError as e:
            raise HTTPException(500, f"could not save settings: {e.strerror}")
    return data


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))
