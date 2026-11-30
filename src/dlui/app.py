"""FastAPI application factory."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from dlui import __version__
from dlui.config import Settings, get_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="dl-ui", version=__version__)
    app.state.settings = settings

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return "<!doctype html><title>dl-ui</title><p>dl-ui is starting up.</p>"

    return app
