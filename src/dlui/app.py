"""FastAPI application factory: lifespan, request guards and static UI."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import ipaddress
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from dlui import __version__
from dlui.api import router
from dlui.config import Settings, get_settings
from dlui.db import Database
from dlui.downloaders import Registry, default_registry
from dlui.downloaders.matchers import warm_up
from dlui.events import EventBus
from dlui.queue import JobManager
from dlui.services import Services
from dlui.store import Store

log = logging.getLogger("dlui")

WEB_DIR = Path(__file__).parent / "web"
LOCAL_SUFFIXES = (".lan", ".local", ".home.arpa", ".internal", ".localhost")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def host_allowed(host_header: str, allowed: list[str]) -> bool:
    """Guard against DNS rebinding: only accept LAN-style host names.

    IPs, localhost, single-label names (``nas``) and .lan/.local/.home.arpa/
    .internal names pass. Anything else must be listed in DLUI_ALLOWED_HOSTS
    (``*`` disables the check, ``*.example.com`` matches subdomains).
    """
    if "*" in allowed:
        return True
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8080
        host = host[1 : host.find("]")] if "]" in host else ""
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    host = host.rstrip(".")
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost" or "." not in host or host.endswith(LOCAL_SUFFIXES):
        return True
    for entry in allowed:
        if host == entry or (entry.startswith("*.") and host.endswith(entry[1:])):
            return True
    return False


def password_ok(header: str | None, password: str) -> bool:
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    _, _, given = decoded.partition(":")
    return secrets.compare_digest(given.encode(), password.encode())


def create_app(settings: Settings | None = None, registry: Registry | None = None) -> FastAPI:
    settings = settings or get_settings()
    registry = registry or default_registry()
    background: set[asyncio.Task] = set()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.ensure_dirs()
        with contextlib.suppress(OSError):
            settings.config_dir.chmod(0o700)
        db = Database(settings.db_path)
        await db.connect()
        store = Store(db)
        bus = EventBus()
        manager = JobManager(settings, store, registry, bus)
        app.state.services = Services(settings, db, store, registry, bus, manager)
        await manager.start()
        for coro in (registry.detect_versions(), asyncio.to_thread(warm_up)):
            task = asyncio.create_task(coro)
            background.add(task)
            task.add_done_callback(background.discard)
        if settings.password is None:
            log.info(
                "dl-ui %s: no password set (DLUI_PASSWORD); keep it on a private network",
                __version__,
            )
        try:
            yield
        finally:
            await manager.stop()
            await db.close()

    app = FastAPI(title="dl-ui", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    allowed = settings.allowed_host_list()

    @app.middleware("http")
    async def guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        if not host_allowed(request.headers.get("host", ""), allowed):
            return JSONResponse(
                {"detail": "Host not allowed. Add it to DLUI_ALLOWED_HOSTS."}, status_code=421
            )
        if settings.password is not None and request.url.path != "/api/health":
            secret = settings.password.get_secret_value()
            if not password_ok(request.headers.get("authorization"), secret):
                return Response(
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="dl-ui", charset="UTF-8"'},
                )
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None:
                origin_host = urlsplit(origin).netloc.lower()
                if origin_host != request.headers.get("host", "").lower():
                    return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)
        return await call_next(request)

    app.include_router(router)
    if WEB_DIR.is_dir():
        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
