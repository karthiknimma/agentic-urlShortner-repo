"""HTTP routes for the legacy shortener."""
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from .codes import new_code
from .store import LinkStore


class ShortenIn(BaseModel):
    url: str
    expires_at: datetime | None = None


def utcnow():
    return datetime.now(timezone.utc)


def build_app(db_path: str = ":memory:", clock=utcnow) -> FastAPI:
    store = LinkStore(db_path)
    app = FastAPI(title="legacy-shortener", version="0.9.0")
    app.state.store = store
    app.state.clock = clock

    @app.post("/api/links", status_code=201)
    def shorten(body: ShortenIn):
        if not body.url.startswith(("http://", "https://")):
            raise HTTPException(400, "bad url")
        code = new_code()
        store.add(code, body.url, body.expires_at)
        return {"code": code, "url": body.url}

    @app.get("/api/links/{code}")
    def info(code: str):
        row = store.get_active(code, app.state.clock())
        if not row:
            raise HTTPException(404, "not found")
        return row

    @app.get("/{code}")
    def go(code: str):
        row = store.get(code)
        if not row:
            raise HTTPException(404, "not found")
        store.hit(code)
        return RedirectResponse(row["url"], status_code=302)

    return app
