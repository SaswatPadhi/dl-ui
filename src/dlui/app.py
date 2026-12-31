"""FastAPI application factory: lifespan, request guard and the web UI."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import html
import ipaddress
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from dlui import __version__
from dlui.api import dupes, router
from dlui.api.auth import set_session_cookie
from dlui.api.system import look_at_configs, publish_tools
from dlui.auth import SESSION_COOKIE, Authenticator
from dlui.config import ConfigError, Settings, get_settings
from dlui.db import Database
from dlui.disk.archives import Archives
from dlui.disk.browse import Totals
from dlui.disk.peeks import Peeks
from dlui.disk.temporaries import Temporaries
from dlui.disk.trash import Trash
from dlui.disk.watch import Watcher
from dlui.downloaders import Registry, default_registry
from dlui.downloaders.matchers import warm_up
from dlui.downloaders.upstream import Upstream
from dlui.errors import UserError
from dlui.events import EventBus
from dlui.jail import sandbox
from dlui.proxies import cache_key, remote_dns
from dlui.queue import JobManager
from dlui.serverlog import ServerLog
from dlui.services import Services
from dlui.store import Store

log = logging.getLogger("dlui")

WEB_DIR = Path(__file__).parent / "web"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
WARNED = 100  # blocked requests' reasons logged (once each): anyone can make up new ones
# Reachable without signing in. Everything else under /api, and the API docs,
# need a session cookie or an API token.
PUBLIC_API = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
PROTECTED_PREFIXES = ("/api/", "/docs", "/openapi.json")
# Pages load only what dl-ui serves (and what they make themselves: pictures, and clips
# fetched first): no other site is asked for anything, whatever a script might try. Styles
# inline, for set widths.
CSP = (
    "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:;"
    " style-src 'self' 'unsafe-inline'"
)


def host_allowed(host_header: str, allowed: list[str]) -> bool:
    """DNS-rebinding guard for deployments without authentication.

    Accepts IPs, ``localhost``, single-label names (``nas``) and
    .lan/.local/.home.arpa/.internal names, plus DLUI_ALLOWED_HOSTS entries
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
    if sandbox.local_name(host):
        return True
    return any(
        host == entry or (entry.startswith("*.") and host.endswith(entry[1:])) for entry in allowed
    )


class BasePath:
    """Serve the app under a URL prefix, whether or not the reverse proxy strips it.

    A proxy forwards ``/dl-ui/api/...`` when it keeps the prefix and ``/api/...``
    when it strips it. Both are normalized to the ASGI form, in which ``path``
    includes the prefix and ``root_path`` names it. Routing, the static files,
    cookie paths and the API docs all work from that.
    """

    def __init__(self, app: ASGIApp, prefix: str) -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if scope["path"] == self.prefix:
                await RedirectResponse(f"{self.prefix}/", 308)(scope, receive, send)
                return
            scope = {**scope, "root_path": self.prefix}
            if not scope["path"].startswith(self.prefix + "/"):
                scope["path"] = self.prefix + scope["path"]
                scope["raw_path"] = self.prefix.encode() + scope.get("raw_path", b"")
        await self.app(scope, receive, send)


# What's sent as it is, never compressed: the downloads' files (as the viewer shows them, or a tab
# does), and their pictures and clips. Most are compressed already (gzip spends some 20 s of CPU on
# a GiB of a PDF, say), and viewing is to take as little as can be from downloading. And a
# browser's screen, JPEGs as it changes (gzip would hold them back), and videos streamed from
# their sites (gzip would drop their length).
AS_IS = re.compile(
    r"/api/(?:files/|thumbs/|clips/"
    r"|jobs/[^/]+/(?:screen$|items/\d+/(?:file|thumb|preview/|stream$)))"
)


class GZipSome(GZipMiddleware):
    """Starlette's gzip, but for what's sent as it is (``AS_IS``, under ``base_path``)."""

    def __init__(self, app: ASGIApp, base_path: str = "", **kwargs: Any) -> None:
        super().__init__(app, **kwargs)
        self.base_path = base_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and AS_IS.match(scope["path"].removeprefix(self.base_path)):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


_PORT = re.compile(r":\d+$")  # a host's port, if it says one


def same_origin(request: Request) -> bool:
    """True unless a browser sent an Origin from another site (CSRF guard).

    Behind a reverse proxy the Host header may name the upstream, so the
    original host in X-Forwarded-Host is accepted as well, and a proxy that passes the
    host without its port (nginx's ``$host``) may say the port in X-Forwarded-Port. A page
    sent over plain HTTP isn't the same site as one over HTTPS (its default port, the host
    alike): its requests to dl-ui over HTTPS (as a proxy says, X-Forwarded-Proto) are blocked.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return True  # not a browser cross-origin request
    parts = urlsplit(origin)
    scheme = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if parts.scheme == "http" and (scheme or request.url.scheme) == "https":
        return False  # a page sent in the clear (anyone on its way could have written it)
    origin_host = parts.netloc.lower()
    hosts = {request.headers.get("host", "").lower()}
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        hosts.add(forwarded.split(",")[0].strip().lower())
    if port := request.headers.get("x-forwarded-port", "").split(",")[0].strip():
        hosts |= {_PORT.sub("", host) + f":{port}" for host in hosts if host}
    return origin_host in hosts


def origin_mismatch(request: Request) -> str:
    """What a blocked request's Origin and Host were, and how to set a reverse proxy right."""
    origin = request.headers.get("origin", "")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return (
        f"Cross-origin request blocked: the page is at {origin}, but the request names "
        f"{host or 'no host'}. Behind a reverse proxy, pass on the Host header with its port "
        "(nginx: proxy_set_header Host $http_host)."
    )


def _json(value: object) -> bool:
    """Whether JSON can say ``value`` (no Infinity or NaN in it, say)."""
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def create_app(settings: Settings | None = None, registry: Registry | None = None) -> FastAPI:
    settings = settings or get_settings()
    registry = registry or default_registry()
    background: set[asyncio.Task] = set()
    pages = {name: (WEB_DIR / f"{name}.html").read_text("utf-8") for name in ("index", "docs")}
    warned: set[str] = set()  # blocked cross-origin requests, as logged

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        server_log.attach()  # (what starting up and stopping log too)
        try:
            async with running(app):
                yield
        finally:
            server_log.detach()

    @asynccontextmanager
    async def running(app: FastAPI) -> AsyncIterator[None]:
        settings.ensure_dirs()
        with contextlib.suppress(OSError):
            settings.config_dir.chmod(0o700)
        await sandbox.check()  # the tools' jail: dl-ui runs nothing outside it
        # One dl-ui per config folder: a second one (say, a container left running)
        # would take over the first one's jobs and download them twice at once.
        lock = (settings.config_dir / "dlui.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise ConfigError(f"Another dl-ui is using {settings.config_dir}") from None
        except OSError as exc:  # a file system without locks: go on without one
            log.warning("Could not lock %s: %s", lock.name, exc)
        db = Database(settings.db_path)
        await db.connect()
        store = Store(db)
        bus = EventBus()
        manager = JobManager(settings, store, registry, bus)
        auth.db = db
        if ended := await auth.sign_out_if_changed():
            log.warning("Username or password changed: signed out %d session(s)", ended)
        for profile in await store.list_proxies():
            now = replace(profile, url=remote_dns(profile.url))
            if now != profile:
                await store.update_proxy(now)
                log.warning(
                    "Proxy profile %r changed to socks5h://: socks5:// resolved host names "
                    "locally, bypassing the proxy",
                    profile.name,
                )
            await store.name_via(now.id, cache_key(now))  # (of files listed before 3.8)
        trash = Trash(manager)
        upstream = Upstream(registry, store, settings.config_dir)
        base = settings.download_dir.resolve()
        totals = Totals(base, settings.cache_dir)
        peeks = Peeks(base, settings.download_dir, settings.cache_dir, manager.pictures.viewing)
        manager.copies.folder.compare(peeks)
        manager.pictures.peeks = peeks
        archives = Archives(base, settings.download_dir, manager.files.growing)
        manager.insides.unpacking = archives.unpacking  # (all that unpacks: so much memory)
        watcher = Watcher(manager)
        temporaries = Temporaries(settings, store)
        svc = app.state.services = Services(
            settings,
            store,
            registry,
            bus,
            manager,
            auth,
            server_log,
            trash,
            upstream,
            totals,
            peeks,
            archives,
            watcher,
            temporaries,
        )
        upstream.changed = functools.partial(publish_tools, svc)

        async def configs_changed() -> None:
            await manager.start_rejected()
            await publish_tools(svc)

        manager.configs.changed = configs_changed
        await manager.start()
        await trash.start()
        await upstream.start()
        await archives.start()
        await watcher.start()
        ready = asyncio.create_task(dupes.keep_ready(svc))

        async def versions() -> None:
            await registry.detect_versions()
            await publish_tools(svc)  # (some take seconds to say theirs)
            await look_at_configs(svc)

        for coro in (versions(), asyncio.to_thread(warm_up)):
            task = asyncio.create_task(coro)
            background.add(task)
            task.add_done_callback(background.discard)
        if not settings.auth_enabled:
            log.warning("Authentication is off (DLUI_AUTH=none): keep dl-ui on a private network")
        try:
            yield
        finally:
            ready.cancel()
            await temporaries.stop()
            await watcher.stop()
            await peeks.stop()
            await archives.stop()
            await totals.stop()
            await upstream.stop()
            await trash.stop()
            await manager.stop()
            await db.close()
            lock.close()

    # The API docs are docs.html, which uses dl-ui's own copy of Swagger UI.
    app = FastAPI(
        title="dl-ui", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.state.settings = settings
    # Created here so a missing password stops startup before anything runs.
    auth = Authenticator(settings)
    server_log = ServerLog()  # for the server log window
    allowed_hosts = settings.allowed_host_list()

    @app.exception_handler(UserError)
    async def user_error(_: Request, exc: UserError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        """422, as FastAPI answers it, but quoting what was sent only where JSON can: Python
        reads Infinity and NaN, which it can't write (the answer would fail: a 500)."""
        errors = jsonable_encoder(exc.errors())
        for error in errors:
            if not _json(error.get("input")):
                error.pop("input")
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(_: Request, exc: sqlite3.OperationalError) -> JSONResponse:
        # e.g. "database or disk is full": the request may work again later
        log.error("Database error: %s", exc)
        detail = f"Cannot use the database in {settings.config_dir}: {exc}"
        return JSONResponse({"detail": detail}, status_code=503)

    # Lists of files (a channel's thousands), logs and the page's scripts, smaller: not the
    # downloads' files, their pictures and clips (AS_IS), or the live updates (Starlette leaves
    # those as they are). Inside the guard, which streams what it passes on: it sees how long
    # an answer is.
    app.add_middleware(GZipSome, base_path=settings.base_path, minimum_size=1024, compresslevel=5)

    @app.middleware("http")
    async def guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        if not settings.auth_enabled and not host_allowed(
            request.headers.get("host", ""), allowed_hosts
        ):
            return JSONResponse(
                {"detail": "Host not allowed. Add it to DLUI_ALLOWED_HOSTS."}, status_code=421
            )
        if request.method not in SAFE_METHODS and not same_origin(request):
            why = origin_mismatch(request)
            if why not in warned and len(warned) < WARNED:  # (once each: a page sends it again)
                warned.add(why)
                log.warning("%s", why)
            return JSONResponse({"detail": why}, status_code=403)

        path = request.scope["path"].removeprefix(settings.base_path)
        principal = None
        if settings.auth_enabled and path.startswith(PROTECTED_PREFIXES) and path not in PUBLIC_API:
            services: Services = request.app.state.services
            principal = await services.auth.authenticate(request.headers, request.cookies)
            if principal is None:
                return JSONResponse({"detail": "Not signed in"}, status_code=401)
            request.state.principal = principal

        response: Response = await call_next(request)
        if principal and principal.renewed:
            session_id = request.cookies[SESSION_COOKIE]
            set_session_cookie(response, request, session_id, settings.session_days)
        # Links to other sites (a job's page, say) don't tell them where dl-ui is.
        # Not "no-referrer": browsers would then send "Origin: null" here.
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not path.startswith("/api/"):
            # Revalidate UI files on every load, so upgrades take effect at once.
            response.headers.setdefault("Cache-Control", "no-cache")
            response.headers.setdefault("Content-Security-Policy", CSP)
        return response

    app.include_router(router)

    def page(name: str, request: Request) -> HTMLResponse:
        # A <base href> makes every relative URL in a page (scripts, API calls, the
        # event stream) resolve under the base path behind a reverse proxy.
        base = html.escape(request.scope.get("root_path", "").rstrip("/") + "/", quote=True)
        return HTMLResponse(pages[name].replace('<base href="/">', f'<base href="{base}">', 1))

    @app.get("/", include_in_schema=False)
    @app.get("/index.html", include_in_schema=False)
    async def index(request: Request) -> HTMLResponse:
        return page("index", request)

    @app.get("/docs", include_in_schema=False)
    async def docs(request: Request) -> HTMLResponse:
        return page("docs", request)

    app.mount("/", StaticFiles(directory=WEB_DIR), name="web")
    if settings.base_path:
        # Added last, so it runs first: the guard sees the normalized path.
        app.add_middleware(BasePath, prefix=settings.base_path)
    return app
