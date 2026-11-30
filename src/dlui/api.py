"""REST API and the Server-Sent Events stream."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncIterable
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field

from dlui import __version__
from dlui.auth import SESSION_COOKIE, Principal
from dlui.downloaders import AUTO
from dlui.options import OptionError
from dlui.proxies import (
    DIRECT_ID,
    MASK,
    ProxyError,
    check_proxy,
    direct_profile_public,
    merge_masked,
    normalize_proxy_url,
)
from dlui.queue import JobError
from dlui.services import Services
from dlui.store import CANCELLED, COMPLETED, FAILED

router = APIRouter(prefix="/api")

MAX_URLS = 500
MAX_URL_LENGTH = 4000


def services(request: Request) -> Services:
    return request.app.state.services


Svc = Annotated[Services, Depends(services)]


# --- request models ------------------------------------------------------------


class JobCreate(BaseModel):
    urls: list[str] = Field(default_factory=list, max_length=MAX_URLS)
    url: str | None = None  # convenience for scripts and shortcuts
    tool: str = AUTO
    # Keyed by tool id: {"ytdlp": {"quality": "720"}}. With an explicit tool,
    # a flat dict of that tool's options is accepted too.
    options: dict[str, Any] = Field(default_factory=dict)
    proxy: str | None = None  # profile id or "direct"; None = the default profile
    cookies: str | None = None


class ResolveRequest(BaseModel):
    urls: list[str] = Field(default_factory=list, max_length=MAX_URLS)


class RetryRequest(BaseModel):
    tool: str | None = None
    proxy: str | None = None
    options: dict[str, Any] | None = None


class ClearRequest(BaseModel):
    include_failed: bool = False


class ProxyIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    url: str = Field(min_length=1, max_length=500)
    make_default: bool = False


class ProxyTestRequest(BaseModel):
    id: str | None = None  # test a saved profile (or "direct")
    url: str | None = None  # or an unsaved URL from the editor


class SettingsIn(BaseModel):
    default_proxy: str | None = None


# --- helpers ---------------------------------------------------------------------


def clean_urls(values: list[str]) -> list[str]:
    urls: list[str] = []
    for value in values:
        for line in str(value).splitlines():
            url = line.strip()
            if not url:
                continue
            if len(url) > MAX_URL_LENGTH:
                raise HTTPException(422, "URL is too long")
            parts = urlsplit(url)
            if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
                raise HTTPException(422, f"Not an http(s) URL: {url[:120]}")
            if url not in urls:
                urls.append(url)
    if not urls:
        raise HTTPException(422, "No URLs given")
    if len(urls) > MAX_URLS:
        raise HTTPException(422, f"At most {MAX_URLS} URLs at a time")
    return urls


async def resolve_proxy_id(svc: Services, proxy: str | None) -> str:
    if proxy is None:
        return await default_proxy_id(svc)
    if proxy == DIRECT_ID or await svc.store.get_proxy(proxy):
        return proxy
    raise HTTPException(422, f"Unknown proxy profile {proxy!r}")


async def default_proxy_id(svc: Services) -> str:
    value = await svc.store.get_setting("default_proxy", DIRECT_ID) or DIRECT_ID
    if value != DIRECT_ID and await svc.store.get_proxy(value) is None:
        return DIRECT_ID
    return value


def check_cookies(svc: Services, name: str | None) -> str | None:
    if not name:
        return None
    if os.path.basename(name) != name or name.startswith("."):
        raise HTTPException(422, "Invalid cookies file name")
    if not (svc.settings.cookies_dir / name).is_file():
        raise HTTPException(422, f"Cookies file {name!r} not found in /config/cookies")
    return name


def list_cookies(svc: Services) -> list[str]:
    try:
        return sorted(
            p.name
            for p in svc.settings.cookies_dir.iterdir()
            if p.is_file() and p.suffix == ".txt" and not p.name.startswith(".")
        )
    except OSError:
        return []


async def proxies_payload(svc: Services) -> dict[str, Any]:
    profiles = [direct_profile_public()] + [p.public() for p in await svc.store.list_proxies()]
    return {"default": await default_proxy_id(svc), "profiles": profiles}


def tools_payload(svc: Services) -> list[dict[str, Any]]:
    versions = svc.registry.versions
    return [
        {**d.describe(), "version": versions.get(d.id), "checked": d.id in versions}
        for d in svc.registry.all()
    ]


async def state_payload(svc: Services) -> dict[str, Any]:
    jobs = await svc.manager.list_jobs()
    return {
        "version": __version__,
        "jobs": [svc.manager.job_api(j) for j in jobs],
        "queue": svc.manager.queue_state(),
        "proxies": await proxies_payload(svc),
        "tools": tools_payload(svc),
        "cookies": list_cookies(svc),
    }


def job_error(exc: JobError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


# --- state, tools, events ------------------------------------------------------------


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "version": __version__}


@router.get("/state")
async def get_state(svc: Svc) -> dict[str, Any]:
    return await state_payload(svc)


@router.get("/tools")
async def get_tools(svc: Svc) -> list[dict[str, Any]]:
    return tools_payload(svc)


@router.post("/resolve")
async def resolve(body: ResolveRequest, svc: Svc) -> list[dict[str, Any]]:
    """Which tool Auto would pick for each URL (offline, no network)."""
    results = []
    for url in body.urls[:MAX_URLS]:
        url = url.strip()
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            results.append({"url": url, "tool": None})
            continue
        downloader, _ = await asyncio.to_thread(svc.registry.resolve, url)
        results.append({"url": url, "tool": downloader.id})
    return results


@router.get("/events", response_class=EventSourceResponse)
async def events(svc: Svc) -> AsyncIterable[ServerSentEvent]:
    """Live updates. The first event is a full snapshot ("state")."""
    queue = svc.bus.subscribe()
    try:
        yield ServerSentEvent(event="state", data=await state_payload(svc), retry=3000)
        while True:
            name, data = await queue.get()
            if name == "resync":
                data = await state_payload(svc)
                name = "state"
            yield ServerSentEvent(event=name, data=data)
    finally:
        svc.bus.unsubscribe(queue)


# --- jobs ------------------------------------------------------------------------------


@router.get("/jobs")
async def list_jobs(svc: Svc) -> list[dict[str, Any]]:
    return [svc.manager.job_api(j) for j in await svc.manager.list_jobs()]


@router.post("/jobs", status_code=201)
async def create_jobs(body: JobCreate, svc: Svc) -> list[dict[str, Any]]:
    urls = clean_urls([*body.urls, *([body.url] if body.url else [])])
    tool = body.tool
    if tool != AUTO and tool not in svc.registry:
        raise HTTPException(422, f"Unknown tool {tool!r}")
    options = body.options or {}
    tool_ids = {d.id for d in svc.registry.all()}
    if tool != AUTO and options and not set(options) & tool_ids:
        options = {tool: options}  # flat options for an explicit tool
    proxy_id = await resolve_proxy_id(svc, body.proxy)
    cookies = check_cookies(svc, body.cookies)

    jobs = []
    for url in urls:
        if tool == AUTO:
            downloader, _ = await asyncio.to_thread(svc.registry.resolve, url)
        else:
            downloader = svc.registry.get(tool)
        raw = options.get(downloader.id)
        if raw is not None and not isinstance(raw, dict):
            raise HTTPException(422, f"options.{downloader.id} must be an object")
        try:
            jobs.append(svc.manager.make_job(url, tool, downloader, raw, proxy_id, cookies))
        except OptionError as exc:
            raise HTTPException(422, f"{downloader.name}: {exc}") from None
    named = [j for j in jobs if j.tool == "curl" and j.options.get("filename")]
    if len(named) > 1:
        raise HTTPException(422, "A curl filename can only be used with a single link")
    await svc.manager.add_jobs(jobs)
    return [svc.manager.job_api(j) for j in jobs]


@router.post("/jobs/clear")
async def clear_jobs(svc: Svc, body: ClearRequest | None = None) -> dict[str, Any]:
    statuses = (COMPLETED, CANCELLED, FAILED) if body and body.include_failed else None
    removed = await (svc.manager.clear(statuses) if statuses else svc.manager.clear())
    return {"removed": removed}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, svc: Svc) -> dict[str, Any]:
    try:
        job = await svc.manager.get_job(job_id)
    except JobError as exc:
        raise job_error(exc) from None
    return svc.manager.job_api(job, max_files=None)


@router.get("/jobs/{job_id}/log", response_class=PlainTextResponse)
async def get_log(job_id: str, svc: Svc, tail: int = 500) -> str:
    try:
        await svc.manager.get_job(job_id)
    except JobError as exc:
        raise job_error(exc) from None
    path = svc.settings.logs_dir / f"{job_id}.log"
    if not path.is_file():
        return ""
    lines = (await asyncio.to_thread(path.read_text, "utf-8", "replace")).splitlines()
    return "\n".join(lines[-max(1, min(tail, 20000)) :]) + "\n"


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, svc: Svc) -> dict[str, Any]:
    try:
        job = await svc.manager.cancel(job_id)
    except JobError as exc:
        raise job_error(exc) from None
    return svc.manager.job_api(job)


@router.post("/jobs/{job_id}/retry")
async def retry_job(job_id: str, svc: Svc, body: RetryRequest | None = None) -> dict[str, Any]:
    body = body or RetryRequest()
    if body.tool and body.tool != AUTO and body.tool not in svc.registry:
        raise HTTPException(422, f"Unknown tool {body.tool!r}")
    proxy_id = await resolve_proxy_id(svc, body.proxy) if body.proxy else None
    try:
        job = await svc.manager.retry(job_id, body.tool, proxy_id, body.options)
    except JobError as exc:
        raise job_error(exc) from None
    except OptionError as exc:
        raise HTTPException(422, str(exc)) from None
    return svc.manager.job_api(job)


@router.delete("/jobs/{job_id}", status_code=204)
async def delete_job(job_id: str, svc: Svc) -> None:
    try:
        await svc.manager.remove(job_id)
    except JobError as exc:
        raise job_error(exc) from None


# --- queue -------------------------------------------------------------------------------


@router.post("/queue/pause")
async def pause_queue(svc: Svc) -> dict[str, Any]:
    await svc.manager.pause()
    return svc.manager.queue_state()


@router.post("/queue/resume")
async def resume_queue(svc: Svc) -> dict[str, Any]:
    await svc.manager.resume()
    return svc.manager.queue_state()


# --- proxy profiles -------------------------------------------------------------------------


async def _publish_proxies(svc: Services) -> dict[str, Any]:
    payload = await proxies_payload(svc)
    svc.bus.publish("proxies", payload)
    return payload


def _normalize(url: str) -> str:
    try:
        return normalize_proxy_url(url)
    except ProxyError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/proxies")
async def get_proxies(svc: Svc) -> dict[str, Any]:
    return await proxies_payload(svc)


@router.post("/proxies", status_code=201)
async def add_proxy(body: ProxyIn, svc: Svc) -> dict[str, Any]:
    name = body.name.strip()
    if MASK in body.url:
        raise HTTPException(422, "Enter the full proxy URL, including any password")
    url = _normalize(body.url)
    if await svc.store.proxy_name_taken(name):
        raise HTTPException(409, f"A profile named {name!r} already exists")
    profile = await svc.store.add_proxy(name, url)
    if body.make_default:
        await svc.store.set_setting("default_proxy", profile.id)
    await _publish_proxies(svc)
    return profile.public()


@router.put("/proxies/{proxy_id}")
async def update_proxy(proxy_id: str, body: ProxyIn, svc: Svc) -> dict[str, Any]:
    existing = await svc.store.get_proxy(proxy_id)
    if existing is None:
        raise HTTPException(404, "No such proxy profile")
    name = body.name.strip()
    if await svc.store.proxy_name_taken(name, except_id=proxy_id):
        raise HTTPException(409, f"A profile named {name!r} already exists")
    url = _normalize(merge_masked(body.url.strip(), existing.url))
    await svc.store.update_proxy(proxy_id, name, url)
    if body.make_default:
        await svc.store.set_setting("default_proxy", proxy_id)
    await _publish_proxies(svc)
    profile = await svc.store.get_proxy(proxy_id)
    assert profile is not None
    return profile.public()


@router.delete("/proxies/{proxy_id}", status_code=204)
async def delete_proxy(proxy_id: str, svc: Svc) -> None:
    if await svc.store.get_proxy(proxy_id) is None:
        raise HTTPException(404, "No such proxy profile")
    in_use = await svc.store.count_active_jobs_using(proxy_id)
    if in_use:
        raise HTTPException(409, f"{in_use} queued or running job(s) use this profile")
    await svc.store.delete_proxy(proxy_id)
    if await svc.store.get_setting("default_proxy") == proxy_id:
        await svc.store.set_setting("default_proxy", DIRECT_ID)
    await _publish_proxies(svc)


@router.post("/proxies/test")
async def run_proxy_test(body: ProxyTestRequest, svc: Svc) -> dict[str, Any]:
    url: str | None
    if body.url and body.url.strip():
        url = body.url.strip()
        if MASK in url:
            saved = await svc.store.get_proxy(body.id) if body.id else None
            if saved is None:
                raise HTTPException(422, "Enter the full proxy URL, including any password")
            url = merge_masked(url, saved.url)
        url = _normalize(url)
    elif body.id and body.id != DIRECT_ID:
        saved = await svc.store.get_proxy(body.id)
        if saved is None:
            raise HTTPException(404, "No such proxy profile")
        url = saved.url
    else:
        url = None  # Direct
    return await check_proxy(url, svc.settings.proxy_test_url, dict(os.environ))


# --- settings and cookies ------------------------------------------------------------------------


@router.put("/settings")
async def update_settings(body: SettingsIn, svc: Svc) -> dict[str, Any]:
    if body.default_proxy is not None:
        await resolve_proxy_id(svc, body.default_proxy)
        await svc.store.set_setting("default_proxy", body.default_proxy)
        await _publish_proxies(svc)
    return {"default_proxy": await default_proxy_id(svc)}


@router.get("/cookies")
async def get_cookies(svc: Svc) -> list[str]:
    return list_cookies(svc)


# --- authentication -----------------------------------------------------------------------


class LoginRequest(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=1000)


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)


def _principal(request: Request) -> Principal | None:
    return getattr(request.state, "principal", None)


def _set_session_cookie(response: Response, request: Request, svc: Svc, value: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        value,
        max_age=svc.settings.session_days * 86400,
        path=request.scope.get("root_path", "").rstrip("/") + "/",
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="lax",
    )


@router.get("/auth/status")
async def auth_status(request: Request, svc: Svc) -> dict[str, Any]:
    principal = await svc.auth.authenticate(request.headers, request.cookies)
    return {
        "enabled": svc.auth.enabled,
        "authenticated": principal is not None,
        "user": principal.name if principal else None,
        "via": principal.kind if principal else None,
    }


@router.post("/auth/login")
async def login(
    body: LoginRequest, request: Request, response: Response, svc: Svc
) -> dict[str, Any]:
    if not svc.auth.enabled:
        return {"authenticated": True, "user": None}
    client = request.client.host if request.client else "unknown"
    wait = svc.auth.throttle.retry_after(client)
    if wait:
        minutes = math.ceil(wait / 60)
        raise HTTPException(
            429,
            f"Too many failed sign-in attempts. Try again in {minutes} minute"
            f"{'' if minutes == 1 else 's'}.",
        )
    if not svc.auth.check_credentials(body.username, body.password):
        svc.auth.throttle.failed(client)
        await asyncio.sleep(0.5)  # slow down guessing
        raise HTTPException(401, "Incorrect username or password")
    svc.auth.throttle.succeeded(client)
    session_id = await svc.auth.create_session(request.headers.get("user-agent"))
    _set_session_cookie(response, request, svc, session_id)
    return {"authenticated": True, "user": svc.auth.username}


@router.post("/auth/logout", status_code=204)
async def logout(request: Request, response: Response, svc: Svc) -> None:
    session_id = request.cookies.get(SESSION_COOKIE)
    if session_id:
        await svc.auth.delete_session(session_id)
    response.delete_cookie(
        SESSION_COOKIE, path=request.scope.get("root_path", "").rstrip("/") + "/"
    )


def _require_session(request: Request, svc: Svc) -> None:
    """API tokens can't manage tokens: a leaked token must not mint new ones."""
    principal = _principal(request)
    if svc.auth.enabled and (principal is None or principal.kind != "session"):
        raise HTTPException(403, "Sign in to the web UI to manage API tokens")


@router.get("/auth/tokens")
async def list_tokens(request: Request, svc: Svc) -> list[dict[str, Any]]:
    _require_session(request, svc)
    return await svc.auth.list_tokens()


@router.post("/auth/tokens", status_code=201)
async def create_token(body: TokenCreate, request: Request, svc: Svc) -> dict[str, Any]:
    _require_session(request, svc)
    if not svc.auth.enabled:
        raise HTTPException(409, "Authentication is off (DLUI_AUTH=none); tokens aren't needed")
    record, token = await svc.auth.create_token(body.name.strip())
    return {**record, "token": token}


@router.delete("/auth/tokens/{token_id}", status_code=204)
async def revoke_token(token_id: str, request: Request, svc: Svc) -> None:
    _require_session(request, svc)
    if not await svc.auth.revoke_token(token_id):
        raise HTTPException(404, "No such token")
