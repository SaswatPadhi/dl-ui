"""REST API and the Server-Sent Events stream."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
from collections.abc import AsyncIterable, Callable, Coroutine
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.routing import APIRoute
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from dlui import __version__, safefs
from dlui.agents import AGENTS
from dlui.auth import SESSION_COOKIE
from dlui.disk import browse
from dlui.disk.peeks import SHOWN
from dlui.downloaders import AUTO, Downloader
from dlui.downloaders.rates import parse_rate
from dlui.downloaders.registry import BOTH, MAX_EXCEPTIONS, Preference
from dlui.errors import JobError, UserError
from dlui.events import CLOSED
from dlui.media import previews
from dlui.media.previews import MOST_CLIPS, preview_id
from dlui.media.thumbs import thumb_id
from dlui.proxies import (
    COLORS,
    DIRECT,
    DIRECT_ID,
    ICONS,
    ROUND_ROBIN,
    ProxyProfile,
    check_proxy,
    submitted_url,
)
from dlui.queue.pictures import pictured
from dlui.serverlog import SIZE
from dlui.services import Services
from dlui.store import MAX_REFRESH_HOURS


def _unicode(value: Any) -> bool:
    """Whether every text in a JSON value (its keys too) is Unicode: Python's json reads a
    lone surrogate (``"\\ud800"``), which nothing can write (the database, a log, a page)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode()
            except UnicodeEncodeError:
                return False
        elif isinstance(item, dict):
            stack += [*item, *item.values()]
        elif isinstance(item, list):
            stack += item
    return True


class _Unicode(Request):
    """A request whose JSON body must be Unicode text (else it's turned down, 422, as JSON that
    doesn't parse is), rather than fail wherever it's written (a 500)."""

    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            body = await self.body()
            value = json.loads(body)
            if not _unicode(value):
                text = body.decode(errors="replace")
                raise json.JSONDecodeError("a lone surrogate, which isn't Unicode", text, 0)
            self._json = value
        return self._json


class _Route(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            return await handler(_Unicode(request.scope, request.receive))

        return route


router = APIRouter(prefix="/api", route_class=_Route)

MAX_URLS = 500
RANDOM = "random"  # the browser choice that picks one for each link
MAX_URL_LENGTH = 4000
AtOnce = Annotated[int, Field(ge=1, le=32)]  # downloads at once (and lookups)
LookupVideos = Annotated[int, Field(ge=1, le=100)]  # videos a yt-dlp lookup extracts in a run
# A listed file's index: as SQLite can hold it (a bigger one would fail there: a 500)
Index = Annotated[int, Field(ge=0, lt=2**31)]
IndexParam = Annotated[int, PathParam(ge=0, lt=2**31)]


def services(request: Request) -> Services:
    return request.app.state.services


Svc = Annotated[Services, Depends(services)]


# --- request models ------------------------------------------------------------


class LinkOwn(BaseModel):
    """A link's own tool and options, over the request's (the add form's, from its sheet)."""

    tool: str | None = None  # None: the request's
    # Keyed by tool id, each over the request's, option by option; with a tool given, its own
    # alone are accepted too.
    options: dict[str, Any] = Field(default_factory=dict)


class JobCreate(BaseModel):
    urls: list[str] = Field(default_factory=list, max_length=MAX_URLS)
    url: str | None = None  # convenience for scripts and shortcuts
    tool: str = AUTO
    # Keyed by tool id: {"ytdlp": {"quality": "720"}}. With an explicit tool,
    # a flat dict of that tool's options is accepted too.
    options: dict[str, Any] = Field(default_factory=dict)
    # A profile id or "direct"; None: the default profile. "round-robin" spreads the links
    # over every profile in turn, "round-robin-proxied" over every one but Direct.
    proxy: str | None = None
    cookies: str | None = None
    # A browser to present as (GET /state lists them); "random": any, for each link; "": the
    # tool's own user agent.
    agent: str = ""
    paused: bool = False  # add without starting; the job's files are listed to choose from
    # Its files listed again every so many hours, for new ones; 0: never
    refresh_hours: float = Field(default=0, ge=0, le=MAX_REFRESH_HOURS)
    own: dict[str, LinkOwn] = Field(default_factory=dict, max_length=MAX_URLS)  # by link


class JobUpdate(BaseModel):
    # Its files listed again every so many hours, for new ones; 0: never
    refresh_hours: float | None = Field(default=None, ge=0, le=MAX_REFRESH_HOURS)
    hidden: bool | None = None  # from the queue (it goes on as it was)
    options: dict[str, Any] | None = None  # its tool's, all of them (as its add had them)


class JobsChosen(BaseModel):
    ids: list[str] | None = Field(default=None, max_length=10_000)  # (none: all the queue shows)


class ResolveRequest(BaseModel):
    urls: list[str] = Field(default_factory=list, max_length=MAX_URLS)


class SortWithin(BaseModel):
    by: Literal["status", "added", "saved", "finished", "name", "size"]
    order: Literal["desc", "asc"] | None = None


class SortRequest(BaseModel):
    # ("finished": "saved", as it was called before 3.4)
    by: Literal["status", "added", "saved", "finished", "name", "size", "tool", "profile"] = (
        "status"
    )
    # "desc": downloading first (by status), the newest (by when added or saved) or the largest
    # first; "asc": the other way round; none: the way that one is first done (by name, by tool
    # and by profile, A to Z: "asc"; the others "desc")
    order: Literal["desc", "asc"] | None = None
    # By tool or by profile: the sort within each (else the one chosen before, else by name)
    then: SortWithin | None = None

    @model_validator(mode="after")
    def _within_groups(self) -> SortRequest:
        if self.then is not None and self.by not in ("tool", "profile"):
            raise ValueError("then: only a sort by tool or by profile has one")
        return self


class RetryRequest(BaseModel):
    tool: str | None = None
    proxy: str | None = None
    options: dict[str, Any] | None = None


class ProxyIn(BaseModel):
    # (spaces alone are no name: one shown as an empty badge; and a short one, that its chip fits
    # beside the rest on a download's card, on a phone too)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8)]
    url: str = Field(min_length=1, max_length=500)
    color: Literal[COLORS] | None = None  # None: the first color not in use
    icon: Literal[ICONS] = ICONS[0]
    make_default: bool = False


MOST_AT_ONCE = 100_000  # files, folders or trash entries in one request


class PathsIn(BaseModel):
    paths: list[Annotated[str, StringConstraints(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )


class TrashIdsIn(BaseModel):
    ids: list[Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )


class TrashPathsIn(BaseModel):
    paths: list[Annotated[str, StringConstraints(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )


class ItemsIn(BaseModel):
    items: list[Index] = Field(min_length=1, max_length=MOST_AT_ONCE)  # listed files' indexes


class SelectionIn(BaseModel):
    selected: list[Index] = Field(max_length=1_000_000)  # indexes of the items to download
    # How many files the choice was made from: those after them (found meanwhile, while the
    # files are being listed) are chosen if all of those are.
    seen: int | None = Field(default=None, ge=0)


class ProxyTestRequest(BaseModel):
    id: str | None = None  # test a saved profile (or "direct")
    url: str | None = None  # or an unsaved URL from the editor


class TasksStop(BaseModel):
    profile: str | None = None  # all of its jobs' (or:)
    job: str | None = None
    kind: Literal["download", "files", "sizes", "pictures", "clips", "title"] | None = None  # all
    task: str | None = None  # one of them


class AutoIn(BaseModel):
    """Where yt-dlp and gallery-dl both know a link's site: the one Auto picks, but the other
    on the sites ``except`` names (domains, each with its subdomains). Either one alone
    changes; null: its default."""

    model_config = ConfigDict(populate_by_name=True)
    prefer: Literal[BOTH] | None = None
    exceptions: list[Annotated[str, StringConstraints(max_length=300)]] | None = Field(
        default=None, alias="except", max_length=MAX_EXCEPTIONS
    )


class PreviewsIn(BaseModel):
    """How the file picker's pictures and clips are fetched (``previews.Choice``): what's
    given changes, the rest stays. A ``clip_count`` alone spreads that many clips evenly."""

    prefetch: int | None = None  # the first files of each order, prefetched; 0: none
    pictures_at_once: int | None = None  # each download's
    prefetch_clips: bool | None = None  # their videos' first clips too
    prefetch_quota: bool | None = None  # and of sites with a transfer quota (MEGA's)
    clips_at_once: int | None = None  # each download's
    clips_quota: bool | None = None  # of sites with a transfer quota (MEGA's) too, not downloaded
    clip_seconds: int | None = None
    clip_count: int | None = None
    clip_places: list[float] | None = None  # fractions of a video, in order
    sleep: float | None = None  # seconds before each request to a site, at random, at most


class SettingsIn(BaseModel):
    default_proxy: str | None = None
    # Each download's, unless it has a limit of its own: "5M"; "" or null: none. Moved from
    # one speed to another, it moves the downloads' own limits in proportion.
    speed_limit: str | int | None = None
    max_active: AtOnce | None = None  # downloads at once
    # And per proxy profile, e.g. {"direct": 1}; null: as many as overall.
    profile_max_active: dict[str, AtOnce | None] | None = None
    # Per proxy profile: lookups at once (of sizes, and pictures and clips ahead of time), and
    # the videos a yt-dlp lookup extracts in a run, e.g. {"direct": 8}; null: as by default (4, 10)
    profile_lookups: dict[str, AtOnce | None] | None = None
    profile_lookup_videos: dict[str, LookupVideos | None] | None = None
    auto: AutoIn | None = None
    previews: PreviewsIn | None = None


class LoginRequest(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=1000)


class TokenCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


# --- helpers ---------------------------------------------------------------------


def speed(value: str | int | None) -> int | None:
    """A speed limit in bytes/s, from "5M", "500K" or a number."""
    try:
        return parse_rate(value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


# A link without its scheme, as the page takes one too (links.js): a host and a path
# ("example.com/page", "192.168.1.5:8080/files/"), or a host beginning with www.
_HOST = (
    r"(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z](?:[a-z0-9-]*[a-z0-9])?"
    r"|(?:\d{1,3}\.){3}\d{1,3}|localhost)(?::\d{1,5})?"
)
_BARE = re.compile(rf"{_HOST}/\S*|www\.{_HOST}(?:[/?#]\S*)?", re.IGNORECASE)
_LOCAL = re.compile(r"(?:(?:\d{1,3}\.){3}\d{1,3}|localhost)(?:[:/?#]|$)", re.IGNORECASE)


def with_scheme(text: str) -> str:
    """A link without its scheme with one: https://, but http:// for an IP address or localhost (a
    server at home, most likely); anything else as it is. One with spaces (a file's name) goes by
    what's before them."""
    if _BARE.fullmatch(text.split(" ", 1)[0]):
        return ("http://" if _LOCAL.match(text) else "https://") + text
    return text


def is_link(url: str) -> bool:
    """Whether ``url`` is a link dl-ui takes: a web (http, https) or an FTP (ftp, ftps) one."""
    try:
        parts = urlsplit(url)
        return parts.scheme.lower() in ("http", "https", "ftp", "ftps") and bool(parts.hostname)
    except ValueError:  # e.g. "https://[x": not one
        return False


def clean_urls(values: list[str]) -> list[str]:
    """Split, trim, check and de-duplicate submitted URLs: one a line, or several on a line
    with spaces between them (as text shared from a chat has them), each with its scheme
    (``with_scheme``). A line that's one URL with spaces has them as %20, as browsers send them
    (a file's name: "My Video.mp4")."""
    found: list[str] = []
    for line in (line.strip() for value in values for line in value.splitlines()):
        words = [with_scheme(word) for word in line.split()]
        if len(words) > 1 and all(map(is_link, words)):
            found += words
        elif is_link(line := with_scheme(line)):
            found.append(re.sub(r"\s", lambda space: quote(space[0], safe=""), line))
        else:
            found.append(line)  # (turned down, as it was given)
    urls = dict.fromkeys(found)
    urls.pop("", None)
    for url in urls:
        if len(url) > MAX_URL_LENGTH or not is_link(url):
            raise HTTPException(422, f"Not an http(s) or ftp(s) URL: {url[:120]}")
    if not urls:
        raise HTTPException(422, "No URLs given")
    if len(urls) > MAX_URLS:
        raise HTTPException(422, f"At most {MAX_URLS} URLs at a time")
    return list(urls)


async def default_proxy_id(svc: Services) -> str:
    return await svc.store.get_setting("default_proxy") or DIRECT_ID


async def resolve_proxy_id(svc: Services, proxy: str | None) -> str:
    """A profile that exists, or Direct; None: the default profile, which is never Direct
    in its place if it's gone (downloads would leave without a proxy)."""
    if proxy is None:
        proxy = await default_proxy_id(svc)
        if proxy != DIRECT_ID and not await svc.store.get_proxy(proxy):
            raise HTTPException(409, "The default proxy profile is gone: choose another")
        return proxy
    if proxy == DIRECT_ID or await svc.store.get_proxy(proxy):
        return proxy
    raise HTTPException(422, f"Unknown proxy profile {proxy!r}")


async def saved_proxy(svc: Services, proxy_id: str) -> ProxyProfile:
    if profile := await svc.store.get_proxy(proxy_id):
        return profile
    raise HTTPException(404, "No such proxy profile")


def list_cookies(svc: Services) -> list[str]:
    try:
        files = svc.settings.cookies_dir.iterdir()
        return sorted(p.name for p in files if p.suffix == ".txt" and not p.name.startswith("."))
    except OSError:
        return []


def check_cookies(svc: Services, name: str | None) -> str | None:
    if name and name not in list_cookies(svc):
        raise HTTPException(422, f"Cookies file {name!r} not found in /config/cookies")
    return name or None


def limits(svc: Services, profile_id: str) -> dict[str, Any]:
    """A profile's limits: downloads at once (where limited), lookups at once (of sizes, and
    pictures and clips ahead of time), and the videos a yt-dlp lookup extracts in a run."""
    manager = svc.manager
    return {
        "max_active": manager.dispatcher.profile_max_active.get(profile_id),
        "lookups": manager.lookup_turns.at_once(profile_id),
        "lookup_videos": manager.lookup_turns.videos_of(profile_id),
    }


async def proxies_payload(svc: Services) -> dict[str, Any]:
    profiles = [
        {**profile, **limits(svc, profile["id"])}
        for profile in [DIRECT, *(p.public() for p in await svc.store.list_proxies())]
    ]
    default = await default_proxy_id(svc)
    return {"default": default, "profiles": profiles, "colors": COLORS, "icons": ICONS}


async def publish_proxies(svc: Services) -> None:
    svc.bus.publish("proxies", await proxies_payload(svc))


def tools_payload(svc: Services) -> list[dict[str, Any]]:
    """The tools, each with its version, and the user's plugins it loads, as they are now (a
    look in /config: in a thread): of those that name the bugs upstream that they work around,
    those bugs (``issues``), and the version that has them all fixed, if that's installed (the
    plugin isn't loaded: ``fixed_in``)."""
    versions, config = svc.registry.versions, svc.settings.config_dir
    notes = svc.upstream.notes(svc.upstream.plugins())
    return [
        {**d.describe(), "version": versions.get(d.id), "checked": d.id in versions}
        | {"plugins": d.plugins(config), "plugin_notes": notes.get(d.id, {})}
        for d in svc.registry.all()
    ]


async def publish_tools(svc: Services) -> None:
    svc.bus.publish("tools", await asyncio.to_thread(tools_payload, svc))


async def state_payload(svc: Services) -> dict[str, Any]:
    return {
        "version": __version__,
        "jobs": [svc.manager.job_api(j) for j in await svc.manager.list_jobs()],
        "queue": svc.manager.queue_state(),
        "proxies": await proxies_payload(svc),
        "tools": await asyncio.to_thread(tools_payload, svc),
        "cookies": list_cookies(svc),
        "agents": [{"id": key, "name": name} for key, (name, _) in AGENTS.items()],
        "auto": svc.registry.preference.public(),
        "auto_defaults": Preference().public(),
        "trash": await svc.trash.summary(),
        "tasks": await svc.manager.tasks.count(),  # (the navbar's; then as it changes: "tasks")
    }


# --- state, tools, events ------------------------------------------------------------


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "version": __version__}


@router.get("/state")
async def get_state(svc: Svc) -> dict[str, Any]:
    return await state_payload(svc)


@router.get("/tools")
async def get_tools(svc: Svc) -> list[dict[str, Any]]:
    """The tools (``tools_payload``). Plugins' bugs that weren't looked at yet are, now (as
    Settings opens: a plugin just added, say), and the tools are sent again if that changes them
    (an event)."""
    tools = await asyncio.to_thread(tools_payload, svc)
    unasked = [
        issue["url"]
        for tool in tools
        for note in tool["plugin_notes"].values()
        for issue in note["issues"]
        if issue["url"] not in svc.upstream.issues
    ]
    if unasked:
        svc.upstream.look()
    return tools


@router.get("/cookies")
async def get_cookies(svc: Svc) -> list[str]:
    """The cookie files to choose from (``/config/cookies/*.txt``), as they are now: the page
    looks again as it's shown, so that files added since are there without a reload."""
    return await asyncio.to_thread(list_cookies, svc)


@router.post("/resolve")
async def resolve(body: ResolveRequest, svc: Svc) -> list[dict[str, Any]]:
    """The tool that automatic selection picks for each URL (offline, no network); where it
    picks it on a hunch, the one that takes the link over if it's a web page (``fallback``)."""

    def pick(given: str) -> dict[str, Any]:
        url = with_scheme(given)  # (as it was given, in the answer)
        if not is_link(url):
            return {"url": given, "tool": None}
        tool = svc.registry.resolve(url)
        found: dict[str, Any] = {"url": given, "tool": tool.id}
        if fallback := svc.registry.fallback(url, tool):
            found["fallback"] = fallback["tool"]
        return found

    return await asyncio.to_thread(lambda: [pick(url.strip()) for url in body.urls])


@router.get("/events", response_class=EventSourceResponse)
async def events(svc: Svc) -> AsyncIterable[ServerSentEvent]:
    """Live updates. The first event is a full snapshot ("state")."""
    queue = svc.bus.subscribe()
    try:
        if svc.bus.closed:  # shutting down
            return
        yield ServerSentEvent(event="state", data=await state_payload(svc), retry=3000)
        while True:
            name, data = await queue.get()
            if name == CLOSED or svc.bus.closed:
                return
            if name == "resync":  # this client fell behind
                name, data = "state", await state_payload(svc)
            yield ServerSentEvent(event=name, data=data)
    finally:
        svc.bus.unsubscribe(queue)


# --- jobs ------------------------------------------------------------------------------


@router.get("/jobs")
async def list_jobs(svc: Svc) -> list[dict[str, Any]]:
    return [svc.manager.job_api(j) for j in await svc.manager.list_jobs()]


@router.post("/jobs", status_code=201)
async def create_jobs(body: JobCreate, svc: Svc) -> list[dict[str, Any]]:
    urls = clean_urls([*body.urls, body.url or ""])
    tools = {d.id for d in svc.registry.all()}

    def tool_of(tool: str) -> str:
        if tool != AUTO and tool not in svc.registry:
            raise HTTPException(422, f"Unknown tool {tool!r}")
        return tool

    def keyed(tool: str, options: dict[str, Any]) -> dict[str, Any]:
        """Options by tool id: flat ones, for an explicit tool, its own."""
        if tool != AUTO and options and not set(options) & tools:
            return {tool: options}  # flat options for an explicit tool
        return options

    def over(theirs: Any, mine: Any) -> Any:
        """A tool's options of a link's own, over the request's, option by option."""
        return {**theirs, **mine} if isinstance(theirs, dict) and isinstance(mine, dict) else mine

    options = keyed(tool_of(body.tool), body.options)
    own: dict[str, tuple[str, dict[str, Any]]] = {}  # by link: its tool, its options by tool id
    for given, link in body.own.items():
        tool = tool_of(link.tool or body.tool)
        mine = keyed(tool, link.options)
        mine = options | {t: over(options.get(t, {}), opts) for t, opts in mine.items()}
        own |= dict.fromkeys(clean_urls([given]), (tool, mine))  # (as urls are cleaned)
    if body.proxy in ROUND_ROBIN:
        turns = [p.id for p in await svc.store.list_proxies()]
        if body.proxy == "round-robin":
            turns.insert(0, DIRECT_ID)
        if not turns:
            raise HTTPException(422, "There are no proxy profiles to take turns")
        proxy_ids = svc.manager.take_turns(turns, len(urls))
    else:
        proxy_ids = [await resolve_proxy_id(svc, body.proxy)] * len(urls)
    cookies = check_cookies(svc, body.cookies)
    if body.agent and body.agent not in (*AGENTS, RANDOM):
        raise HTTPException(422, f"Unknown browser {body.agent!r}")
    agents = [random.choice(list(AGENTS)) if body.agent == RANDOM else body.agent for _ in urls]

    def pick(url: str) -> tuple[str, str, Downloader, dict[str, Any], dict[str, Any] | None]:
        """A link's tool as asked for, its tool, and its options by tool id; and where Auto
        picked it on a hunch, the one it would pick next."""
        asked, given = own.get(url, (body.tool, options))
        if asked != AUTO:
            return url, asked, svc.registry.get(asked), given, None
        tool = svc.registry.resolve(url)
        return url, asked, tool, given, svc.registry.fallback(url, tool, given)

    picked = await asyncio.to_thread(lambda: [pick(url) for url in urls])
    for url, _, downloader, _, _ in picked:
        if why := downloader.refuses(url):
            raise HTTPException(422, f"{url}: {why}")
    jobs = []
    for (url, asked, downloader, given, fallback), proxy_id, agent in zip(
        picked, proxy_ids, agents, strict=True
    ):
        raw = given.get(downloader.id)
        if raw is not None and not isinstance(raw, dict):
            raise HTTPException(422, f"options.{downloader.id} must be an object")
        jobs.append(
            svc.manager.make_job(
                url,
                asked,
                downloader,
                raw,
                proxy_id,
                cookies,
                body.paused,
                agent,
                body.refresh_hours,
                fallback,
            )
        )
    names = [name for j in jobs if (name := j.options.get("filename"))]
    if len(set(names)) < len(names):  # (one for several links: each its own, or none)
        raise HTTPException(422, "A file name can only be used with a single link")
    return [svc.manager.job_api(j) for j in await svc.manager.add_jobs(jobs)]


@router.post("/jobs/clear")
async def clear_jobs(svc: Svc) -> dict[str, Any]:
    """Remove completed and cancelled jobs (failed ones stay)."""
    return {"removed": await svc.manager.clear()}


@router.post("/jobs/pause")
async def pause_jobs(svc: Svc, body: JobsChosen | None = None) -> dict[str, Any]:
    """Pause the downloads waiting or running (all but hidden ones, or ``ids``): the queue's
    Pause. One getting files asked for now goes on."""
    return {"paused": await svc.manager.pause_jobs((body or JobsChosen()).ids)}


@router.post("/jobs/resume")
async def resume_jobs(svc: Svc, body: JobsChosen | None = None) -> dict[str, Any]:
    """Resume the paused downloads (all but hidden ones, or ``ids``), and the queue if it was
    held: the queue's Resume."""
    return {"resumed": await svc.manager.resume_jobs((body or JobsChosen()).ids)}


@router.post("/jobs/sort")
async def sort_jobs(svc: Svc, body: SortRequest | None = None) -> dict[str, Any]:
    """Order the queue (``Order.sort``): by status, by when jobs were added or saved, by
    name, by size, by tool or by proxy profile, either way round. Otherwise jobs keep their
    place, and new ones go on top. The sort is the queue's now (``sort``: ``queue.sort`` in the
    state)."""
    body = body or SortRequest()
    then = body.then.model_dump() if body.then else None
    positions = await svc.manager.order.sort(body.by, body.order, then)
    return {"positions": positions, "sort": svc.manager.order.sorted_by}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, svc: Svc) -> dict[str, Any]:
    return svc.manager.job_api(await svc.manager.get_job(job_id), max_files=None)


@router.patch("/jobs/{job_id}")
async def update_job(job_id: str, body: JobUpdate, svc: Svc) -> dict[str, Any]:
    """Change a job's own settings: those given."""
    job = await svc.manager.get_job(job_id)
    if body.options is not None:  # (first: checked, before anything changes)
        job = await svc.manager.set_options(job_id, body.options)
    if body.refresh_hours is not None:
        job = await svc.manager.set_refresh(job_id, body.refresh_hours)
    if body.hidden is not None:
        job = await svc.manager.set_hidden(job_id, body.hidden)
    return svc.manager.job_api(job, max_files=None)


def _tail(path: os.PathLike[str], count: int) -> tuple[str, bool]:
    """A file's last ``count`` lines, and whether there are more before them: read from its
    end, a block at a time, so that a long log isn't read whole each time it's shown."""
    with open(path, "rb") as f:
        start = f.seek(0, os.SEEK_END)
        data = b""
        while start > 0 and data.count(b"\n") <= count:
            step = min(1 << 16, start)
            start -= step
            f.seek(start)
            data = f.read(step) + data
    lines = data.decode("utf-8", "replace").splitlines()
    return "\n".join(lines[-count:]), start > 0 or len(lines) > count


@router.get("/jobs/{job_id}/log", response_class=PlainTextResponse)
async def get_log(job_id: str, svc: Svc, tail: int = 500, whole: bool = False) -> Response:
    """The last ``tail`` lines (``X-Log-Cut: 1`` when there are more), or with ``whole``,
    all of it, as a file to save."""
    await svc.manager.get_job(job_id)
    path = svc.settings.logs_dir / f"{job_id}.log"
    if not path.is_file():
        return PlainTextResponse("")
    if whole:
        return FileResponse(
            path, media_type="text/plain; charset=utf-8", filename=f"dl-ui-job-{job_id}.log"
        )
    text, cut = await asyncio.to_thread(_tail, path, max(1, min(tail, 20000)))
    return PlainTextResponse(text + "\n", headers={"X-Log-Cut": "1"} if cut else None)


@router.get("/jobs/{job_id}/folder")
async def get_job_folder(job_id: str, svc: Svc) -> dict[str, str]:
    """The download folder holding a job's downloaded files ("" for the top)."""
    folder = await svc.manager.files.folder(job_id)
    if folder is None:
        raise HTTPException(404, "No downloaded files yet")
    return {"path": folder}


@router.get("/logs")
async def get_logs(
    svc: Svc,
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO",
    limit: Annotated[int, Query(ge=1, le=SIZE)] = 500,
    after: int = 0,
    text: str = "",
) -> dict[str, Any]:
    """dl-ui's own log (the server's, but its line for each request): the last ``limit`` lines at
    ``level`` or above, after line ``after``, with ``text`` in them (or naming a job whose title
    has it); how many lines of each level are kept; and the level dl-ui logs from
    (``DLUI_LOG_LEVEL``)."""
    logged = logging.getLevelName(logging.getLogger("dlui").getEffectiveLevel())
    titled = await svc.store.titled(text) if text else []  # (shown after their ids)
    return svc.log.lines(level, limit, after, text, titled) | {"logged": logged}


@router.get("/tasks")
async def get_tasks(svc: Svc) -> list[dict[str, Any]]:
    """Jobs' downloads and background work (the running tasks window): by the proxy profile it
    goes through, by job, then by kind (``download``, under way or in line; ``files``,
    ``sizes``, ``pictures``, ``clips``, ``title``), each task (when it began; null while it
    waits its turn), and how many more wait to start."""
    return await svc.manager.tasks.shown()


@router.post("/tasks/stop")
async def stop_tasks(body: TasksStop, svc: Svc) -> list[dict[str, Any]]:
    """Stop downloads (they pause, keeping what they have) and background work: all that goes
    through a ``profile``; or a ``job``'s, all of it, all of a ``kind``, or one ``task``. It's
    done again when it's needed (a job's files, when its file picker asks for them, say)."""
    if body.job:
        await svc.manager.tasks.stop_job(body.job, body.kind, body.task)
    elif body.profile:
        await svc.manager.tasks.stop_profile(body.profile)
    else:
        raise HTTPException(422, "Say what to stop: a job, or a proxy profile")
    return await svc.manager.tasks.shown()


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, svc: Svc) -> dict[str, Any]:
    return svc.manager.job_api(await svc.manager.cancel(job_id))


@router.post("/jobs/{job_id}/pause")
async def pause_job(job_id: str, svc: Svc) -> dict[str, Any]:
    return svc.manager.job_api(await svc.manager.pause_job(job_id))


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: str, svc: Svc) -> dict[str, Any]:
    return svc.manager.job_api(await svc.manager.resume_job(job_id))


@router.post("/jobs/{job_id}/next")
async def start_next(job_id: str, svc: Svc) -> dict[str, Any]:
    """A waiting job goes first in line; one waiting to be retried, now."""
    return svc.manager.job_api(await svc.manager.start_next(job_id))


@router.post("/jobs/{job_id}/list")
async def list_files(job_id: str, svc: Svc) -> dict[str, Any]:
    """List the files of a queued, paused or running job, to choose which to download."""
    return svc.manager.job_api(await svc.manager.listings.ask(job_id))


@router.post("/jobs/{job_id}/refresh")
async def refresh_files(job_id: str, svc: Svc) -> dict[str, Any]:
    """List a job's files again, first in line, adding new ones (its link may have more by
    now), and look up their sizes."""
    return svc.manager.job_api(await svc.manager.listings.refresh(job_id))


@router.get("/jobs/{job_id}/items")
async def get_items(job_id: str, svc: Svc, check: bool = False) -> list[dict[str, Any]]:
    """The job's listed files, to choose which to download. ``thumb`` names the
    file's picture, if it has one (one fetched before, else a downloaded picture's or video's
    own, made from the file, else its site's), and ``pictured`` says whether it's there already;
    ``preview`` names its clips, if it may be a video (see below), and ``clips`` which
    of them are cut already. ``thumb`` and ``preview`` are null once dl-ui has found
    there's none (a picture it gave up on, a file its tool finds no video in); ``thumb`` is
    null too for a file not chosen whose picture is the file itself (fetched, it would be
    downloaded: tools' ``whole``). A running
    job's ``stats.downloading`` holds the ``key`` of the file it is on. ``check``: first,
    files marked downloaded that are no longer on disk aren't (nor chosen), as dl-ui finds them
    by itself as they're deleted (``deleted``: its file was deleted, other than to the trash,
    or purged from it; not downloaded, nor chosen: chosen again, it's downloaded again).
    ``trashed``: its file is in the trash (not downloaded, nor chosen: chosen again, it's put
    back)."""
    if check:
        await svc.manager.files.check(job_id)
    job = await svc.manager.get_job(job_id)
    tool = svc.registry.find(job.tool)
    pictures = await asyncio.to_thread(svc.manager.pictures.kept, job_id, "thumbs")
    clips = await asyncio.to_thread(svc.manager.pictures.kept, job_id, "previews")
    trashed = await svc.trash.trashed(job_id)
    count = len(previews.chosen.clip_places)  # (each video's clips, as Settings has them)
    items = []
    for item in await svc.manager.items(job_id):
        remote = item.thumb and thumb_id(item.thumb)
        local = thumb_id(f"file:{item.key}")  # made from the file itself, downloaded
        own = item.done and tool is not None and pictured(tool, item)  # (else none's made)
        video = thumb_id(f"video:{item.key}") if tool and tool.previews(item) else None
        spared = bool(tool and previews.spared(tool.quota, item.done))  # (but those made)
        if remote and f"{remote}.webp" in pictures:  # fetched before: as it is
            thumb = remote
        elif video and f"{video}.webp" in pictures:  # grabbed from remote video before: as it is
            thumb = video
        elif f"{local}.webp" in pictures or (own and f"{local}.none" not in pictures):
            thumb = local  # (or made before, of a file not downloaded now: in the trash, say)
        elif tool and not item.selected and tool.whole(item):  # fetched, it'd be downloaded
            thumb = None
        elif remote:
            thumb = remote if f"{remote}.none" not in pictures else None
        else:
            thumb = video if video and not spared and f"{video}.none" not in pictures else None
        preview = preview_id(item) if tool and tool.previews(item) and not spared else None
        preview = None if f"{preview}{previews.NO_CLIPS}" in clips else preview
        cut = [n for n in range(count) if f"{preview}-{n}.mp4" in clips] if preview else []
        items.append(
            {k: v for k, v in asdict(item).items() if k not in ("url", "data", "path")}
            | {"thumb": thumb, "pictured": bool(thumb) and f"{thumb}.webp" in pictures}
            | {"preview": preview, "clips": cut, "trashed": item.idx in trashed}
        )
    return items


async def _now(svc: Services, job_id: str, asked: set[int]) -> dict[str, Any]:
    """Files asked for now: those in the trash put back, as when they're chosen again (nothing
    fetched); the others downloaded now (``Choosing.download_now``)."""
    await svc.manager.get_job(job_id)  # (404 first)
    if left := asked - await svc.trash.bring_back(job_id, asked):
        return svc.manager.job_api(await svc.manager.choosing.download_now(job_id, left))
    await svc.manager.files.changed(job_id)
    return svc.manager.job_api(await svc.manager.get_job(job_id))


@router.post("/jobs/{job_id}/items/{idx}/now")
async def download_now(job_id: str, idx: IndexParam, svc: Svc) -> dict[str, Any]:
    """Download a listed file now: a running job's next, then the others as before; a paused
    job's alone, ahead of the jobs waiting, then it's paused again (``POST /jobs/{id}/now``).
    One in the trash is put back, as it was."""
    return await _now(svc, job_id, {idx})


@router.post("/jobs/{job_id}/now")
async def download_many_now(job_id: str, body: ItemsIn, svc: Svc) -> dict[str, Any]:
    """Download listed files now (``items``: a folder's, say), as ``POST
    /jobs/{id}/items/{idx}/now`` does one: a running job's next, at once, then the others as
    before; a paused job's alone, ahead of the jobs waiting, then it's paused again, its other
    files chosen as they were. Those downloaded already, or that the site no longer has, aren't
    asked for (409 if none is left); those in the trash are put back, as they were."""
    return await _now(svc, job_id, set(body.items))


class Opened(FileResponse):
    """A file dl-ui opened already, sent from its descriptor, whatever its path is by then
    (the tools write the downloads: a folder on its way could be a link by now); closed once
    it's sent, or not. A MiB at a time: Starlette's 64 KiB took dl-ui 3.2 s of CPU per GiB
    sent, this 0.55 s (a video played, say; a read of its own each, in a thread)."""

    chunk_size = 1 << 20

    def __init__(self, fd: int, info: os.stat_result, **kwargs: Any) -> None:
        self.fd: int | None = fd
        super().__init__(f"/proc/self/fd/{fd}", stat_result=info, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            if self.stat_result is not None and not self.stat_result.st_size:  # (all of it: none,
                headers = [(k, v) for k, v in scope["headers"] if k != b"range"]  # not a 416)
                scope = {**scope, "headers": headers}
            await super().__call__(scope, receive, send)
        finally:
            self.close()

    def close(self) -> None:
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)

    def __del__(self) -> None:
        self.close()


async def kept(path: Path, svc: Services, media_type: str) -> Opened:
    """One of dl-ui's own files in the downloads (``.dl-ui``: a picture, a clip), opened never
    through a link (a tool could have put one there), and sent as it is."""
    try:
        fd, info, _ = await asyncio.to_thread(
            safefs.served, path, svc.settings.download_dir, safefs.STRICT
        )
    except FileNotFoundError:
        raise HTTPException(404, "Not there anymore") from None
    return Opened(
        fd, info, media_type=media_type, headers={"Cache-Control": "private, max-age=604800"}
    )


@router.get("/jobs/{job_id}/items/{idx}/thumb")
async def get_thumb(job_id: str, idx: IndexParam, svc: Svc) -> FileResponse:
    """A listed file's picture. Clients add ``?v=<thumb>``: it changes with the picture."""
    return await kept(await svc.manager.pictures.thumbnail(job_id, idx), svc, "image/webp")


@router.get("/jobs/{job_id}/items/{idx}/preview/{n}")
async def get_preview(
    job_id: str, idx: IndexParam, n: Annotated[int, PathParam(ge=0, lt=MOST_CLIPS)], svc: Svc
) -> FileResponse:
    """A short clip of a listed video, the ``n``th from across it (as many as Settings has a
    video's clips), cut as it's first asked for (through the job's proxy): played one after
    another, they preview the video. A short video has one; 404 for none. Clients add
    ``?v=<preview>``: it changes with the file, and with Settings' clips."""
    if n >= (count := len(previews.chosen.clip_places)):
        raise HTTPException(422, f"A video has {count} clips")
    return await kept(await svc.manager.pictures.preview(job_id, idx, n), svc, "video/mp4")


@router.head("/jobs/{job_id}/items/{idx}/file", include_in_schema=False)  # (its type alone)
@router.get("/jobs/{job_id}/items/{idx}/file")
async def get_file(job_id: str, idx: IndexParam, request: Request, svc: Svc) -> FileResponse:
    """A downloaded file, to play or view as the browser shows it: a picture, a video or music,
    a PDF, or text (a page's, as its text), as it is (in parts as they're asked for: seeking a
    video), each browser showing what it can; 415 for other files. Its ``Content-Type`` says
    which it is (a ``HEAD`` asks that alone). The file a running job is on now, as far as it
    has it (its tool's partial file, where it can say: gallery-dl's, yt-dlp's, megatools'), as
    what it's to be, never kept (it grows)."""
    try:
        path = await svc.manager.files.downloaded(job_id, idx)
        name, cache = path.name, "private, max-age=600"
    except JobError:
        if not (partial := await svc.manager.files.downloading(job_id, idx)):
            raise
        (path, name), cache = partial, "no-store"
    try:  # (in the downloads alone, whatever a link on its way points to by now)
        fd, info, _ = await asyncio.to_thread(safefs.served, path, svc.settings.download_dir)
    except FileNotFoundError:
        raise HTTPException(404, "This file isn't there anymore") from None
    return await shown(fd, info, name, cache, request)


async def shown(
    fd: int, info: os.stat_result, name: str, cache: str, request: Request
) -> FileResponse:
    """A file opened already (``fd``, which this closes, sent or not), as the browser is to show
    it (see browse.media_type: an SVG as a picture only where it's one), or 415. Opened by
    itself (its address in a tab), it's a page of no site's (see browse.policy)."""
    dest = request.headers.get("sec-fetch-dest")
    try:
        kind = await asyncio.to_thread(browse.media_type, name, fd, dest)
    except BaseException:
        os.close(fd)
        raise
    if not kind:
        os.close(fd)
        raise HTTPException(415, "This file can't be shown here")
    return Opened(
        fd,
        info,
        media_type=kind,
        filename=name,
        content_disposition_type="inline",
        headers={
            "Content-Type": kind,  # (as it is: no charset of Starlette's added)
            "Cache-Control": cache,
            "Content-Security-Policy": browse.policy(kind),
            "X-Content-Type-Options": "nosniff",
            "Vary": "Sec-Fetch-Dest",  # (an SVG: a picture only as one)
            # A page, sent as its text: the viewer shows it as it looks (viewer.js: page())
            **({"X-Page": "1"} if browse.kind(name) == "page" else {}),
        },
    )


# --- the download folder, looked through -----------------------------------------------


@router.get("/files")
async def list_folder(
    request: Request,
    svc: Svc,
    path: str = "",
    search: Annotated[str, Query(max_length=200)] = "",
) -> Response:
    """A folder of the download folder (``path`` in it, e.g. "site/gallery"; its top by
    default): its folders, then its files, by name. Each file with its size, when it last
    changed, and what it is by its name ("image", "video", "audio", "pdf", "page", "text";
    null: something else, maybe text); a picture or a video with its picture's name
    (``thumb``, for ``GET /thumbs/{path}?v=``: null once it's found to have none), a video
    with its clips' (``preview``, for ``GET /clips/{n}/{path}?v=``), those cut (``clips``)
    and its length (``duration``) once they're known. Each folder with its ``size`` and the
    number of ``files`` in it, all the way down (null until they're counted, which they are
    again every few seconds). Hidden ones (a name starting with "."), dl-ui's own folder
    among them, aren't listed, nor reached; nor is anything out of the download folder (a
    link that points out of it). Nor are the files the tools are still writing or working on
    ("x.mp4.part"; yt-dlp's streams, till they're merged: ``browse.partials``), nor a folder
    holding only those.

    With ``search``, the names that hold it (whatever its case) in the folder and in its
    folders, all the way down, the nearest first, each with ``path``, the folder it's in
    from ``path`` ("" for that one): at most a thousand, and ``more`` says whether there were
    others (or looking took too long).

    It's tagged (``ETag``): asked again with that tag (``If-None-Match``), it answers 304, with
    nothing more, while it's the same (the window lists its folder every second or so)."""
    base = svc.settings.download_dir.resolve()
    needle = search.strip()
    finished = svc.totals.finished()  # (a finished file in each folder, as last walked)
    if needle:
        found = await asyncio.to_thread(browse.search, base, path, needle, finished)
        if found is None:
            raise HTTPException(404, "No such folder")
        entries, more = found
    elif (entries := await asyncio.to_thread(browse.folder, base, path, finished)) is None:
        raise HTTPException(404, "No such folder")
    svc.trash.warm()  # (ahead of a deletion)
    rel = "/".join(Path(path).parts)
    sizes = svc.totals.get()
    await svc.peeks.known()
    for entry in entries:
        here = "/".join(part for part in (rel, entry.get("path"), entry["name"]) if part)
        if entry.get("folder"):
            if (counted := sizes.get(here)) is not None:
                entry["size"], entry["files"] = counted.size, counted.files
                entry["saved"] = (
                    browse.stamp_at(counted.saved) if counted.saved is not None else None
                )
            else:
                entry["size"] = entry["files"] = entry["saved"] = None
        else:
            entry |= svc.peeks.about(here, entry)
    answer: dict[str, Any] = {"path": rel, "entries": entries}
    if needle:
        answer |= {"search": needle, "more": more}
    # (as FastAPI would, but at once: its encoder goes through each value, a gallery's thousands)
    body = json.dumps(answer, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    tag = f'"{hashlib.blake2b(body, digest_size=12).hexdigest()}"'
    headers = {"ETag": tag, "Cache-Control": "no-store"}  # (the page asks if it's the same)
    if _names_tag(request.headers.get("if-none-match"), tag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


def _names_tag(header: str | None, tag: str) -> bool:
    """Whether an If-None-Match names ``tag``: compared weakly, as a reverse proxy that compresses
    the answer makes it weak (``W/"..."``); "*", any."""
    return any(
        named.strip() == "*" or named.strip().removeprefix("W/") == tag
        for named in (header or "").split(",")
    )


@router.get("/thumbs/{path:path}")
async def get_download_thumb(path: str, svc: Svc) -> FileResponse:
    """A small picture of a downloaded file (``path`` in the download folder, e.g.
    "site/gallery/1.jpg"): a picture's, or a frame of a video's, made from the file as it's
    first asked for (nothing fetched); 404 for a file that has none. Clients add ``?v=<thumb>``
    (as ``GET /files`` names it: it changes with the file)."""
    if not (made := await svc.peeks.picture(path)):
        raise HTTPException(404, "No picture of this file")
    return await kept(made, svc, "image/webp")


@router.get("/clips/{n}/{path:path}")
async def get_download_clip(
    n: Annotated[int, PathParam(ge=0, lt=MOST_CLIPS)], path: str, svc: Svc
) -> FileResponse:
    """A short clip of a downloaded video (``path`` in the download folder), the ``n``th from
    across it, as a job's listed videos have (``GET /jobs/{id}/items/{idx}/preview/{n}``), cut
    from the file as it's first asked for; 404 for none, 503 if it couldn't be cut in time (no
    CPU to spare, as downloads run): asked for again. Clients add ``?v=<preview>``."""
    if n >= (count := len(previews.chosen.clip_places)):
        raise HTTPException(422, f"A video has {count} clips")
    try:
        made = await svc.peeks.clip(path, n)
    except TimeoutError:
        raise HTTPException(503, "Couldn't cut this clip just now") from None
    if not made:
        raise HTTPException(404, "No such clip")
    return await kept(made, svc, "video/mp4")


@router.head("/files/{path:path}", include_in_schema=False)  # (its type alone)
@router.get("/files/{path:path}")
async def get_download(path: str, request: Request, svc: Svc) -> FileResponse:
    """A file of the download folder (``path`` in it, e.g. "site/gallery/1.jpg"), as the
    browser is to show it: as ``/jobs/{id}/items/{idx}/file`` serves a job's (415 for a file
    browsers don't show), but never kept (a file that changes is seen as it is now)."""
    base = svc.settings.download_dir.resolve()
    if (found := await asyncio.to_thread(browse.opened, base, path)) is None:
        raise HTTPException(404, "No such file")
    return await shown(*found, PurePosixPath(path).name, "private, no-cache", request)


@router.delete("/files/{path:path}")
async def delete_download(path: str, svc: Svc) -> dict[str, Any]:
    """Move a file or folder of the download folder (``path`` in it, e.g. "site/gallery") to the
    trash: an entry of its own there (as ``GET /trash`` lists them), for 30 days, until it's
    put back (``POST /trash/{id}/restore``) or purged. A link is moved itself, never
    what it points to. What's downloaded alone: a job's downloaded files in it are no longer
    downloaded, nor chosen (``trashed``); what the tools are still writing, or working on (their
    partial files, which the folder's listing hides, and a file a running download is writing),
    stays where it is, with the folders on its way, and their downloads go on, nothing of them
    unchosen (409 if that's all there is of it). 409 for what's on another drive than the trash
    (a folder mounted in the downloads), or holds one."""
    entry = await svc.trash.delete(path, whole=False)
    svc.totals.changed()
    return entry


@router.post("/files/delete")
async def delete_downloads(body: PathsIn, svc: Svc) -> dict[str, Any]:
    """Move files and folders of the download folder to the trash, each as
    ``DELETE /files/{path}`` moves one: ``moved``, their entries there (as it answers), and
    ``failed``, those that weren't (``path``, ``status``, ``error``: why)."""
    moved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for path in dict.fromkeys(body.paths):
        try:
            moved.append(await svc.trash.delete(path, whole=False))
        except UserError as exc:
            failed.append({"path": path, "status": exc.status, "error": str(exc)})
    if moved:
        svc.totals.changed()
    return {"moved": moved, "failed": failed}


@router.delete("/jobs/{job_id}/items/{idx}/file")
async def delete_file(job_id: str, idx: IndexParam, svc: Svc) -> dict[str, Any]:
    """Move a job's downloaded file to the trash, as ``DELETE /files/{path}`` does; or the one
    it's downloading, as far as it has it: no longer chosen, its tool running again without it,
    once that tool has stopped (409 if it didn't in time)."""
    return await svc.trash.delete_item(job_id, idx)


@router.delete("/jobs/{job_id}/folders/{folder:path}")
async def delete_job_folder(job_id: str, folder: str, svc: Svc) -> dict[str, Any]:
    """Move a job's folder (``folder``, as its listing names it: "Album/Disc 1") to the trash,
    all of it: the folder its downloaded files are in, an entry of its own, partial files too
    (``DELETE /files/{path}`` leaves those); none of its files are chosen anymore. Where its
    tool doesn't keep its listing's folders, each of its downloaded files instead, as
    ``DELETE /jobs/{id}/items/{idx}/file`` moves one. It answers the trash's
    ``entries`` (as ``GET /trash`` lists them), ``failed`` (those that weren't moved: ``path``,
    ``status``, ``error``), and ``unchosen``: those of its files that were chosen (and weren't
    downloaded), to choose again as it's put back (``POST /jobs/{id}/items/choose``). 404 for a
    folder it doesn't have, or with nothing of it downloaded; nothing moved, its files are
    chosen again, and it says why, as ``DELETE /files/{path}`` would."""
    answer = await svc.trash.delete_folder(job_id, folder.strip("/"))
    svc.totals.changed()
    return answer


@router.post("/jobs/{job_id}/items/choose")
async def choose_again(job_id: str, body: ItemsIn, svc: Svc) -> dict[str, Any]:
    """Choose a job's files again (``items``: a folder's that were, put back from the trash),
    the job as it is: a finished one isn't re-opened, as ``PUT /jobs/{id}/items`` re-opens it;
    a running one gets them once it's done with those it's on."""
    return svc.manager.job_api(await svc.manager.choosing.rechoose(job_id, body.items))


TrashId = Annotated[str, PathParam(pattern=r"^[0-9a-f]{12}$")]


@router.get("/trash")
async def list_trash(svc: Svc) -> dict[str, Any]:
    """What's in the trash, the last deleted first: each entry's ``name``, where it was
    (``path``), whether it's a ``folder`` (else its ``kind``, as ``GET /files`` says), its
    ``size`` and ``files`` (null until they're counted), when it was deleted, and when it's
    purged (``expires_at``); a picture's or a video's picture (``thumb``, for ``GET
    /trash/{id}/thumb?v=``: null for none). And how many entries there are, and their size
    (theirs: counted as they're listed)."""
    entries = await svc.trash.entries()
    await svc.peeks.known()
    held = await svc.trash.files_of([e for e in entries if e["kind"] in SHOWN])
    for entry in entries:
        entry["thumb"] = None
        if info := held.get(entry["id"]):
            about = {"kind": entry["kind"], "size": info.st_size, "modified": browse.stamp(info)}
            entry["thumb"] = svc.peeks.about(entry["path"], about).get("thumb")
    return {"entries": entries, "count": len(entries), "size": sum(e["size"] or 0 for e in entries)}


@router.get("/trash/{trash_id}/files")
async def list_trash_folder(trash_id: TrashId, svc: Svc, path: str = "") -> dict[str, Any]:
    """What's in a folder in the trash (``path`` in the entry ``trash_id``, a folder: "" for that
    itself), as ``GET /files`` lists one of the download folder's: its folders, each with its
    ``size`` and the number of ``files`` in it, then its files, each with its ``size``, when it
    last changed (``modified``), what it is by its name (``kind``) and a picture's or a
    video's picture (``thumb``, for ``GET /trash/{id}/thumb?path=&v=``); hidden ones (a name
    starting with ".") left out, and nothing through a link. ``path``, and where it was in the
    download folder (``was``). 404 for no such folder."""
    was, entries = await svc.trash.held_in(trash_id, path)
    await svc.peeks.known()
    for entry in entries:
        if not entry["folder"]:
            entry["thumb"] = svc.peeks.about(f"{was}/{entry['name']}", entry).get("thumb")
    return {"path": path, "was": was, "entries": entries}


@router.get("/trash/{trash_id}/thumb")
async def get_trash_thumb(trash_id: TrashId, svc: Svc, path: str = "") -> FileResponse:
    """A small picture of a file in the trash (``path`` in the entry ``trash_id``: "" for that
    itself), as ``GET /thumbs/{path}`` makes one of a downloaded file: the one it had where it
    was, if that was made; 404 for a file that has none. Clients add ``?v=<thumb>``."""
    found = await svc.trash.held_file(trash_id, path)
    if not found or not (made := await svc.peeks.picture_of(*found)):
        raise HTTPException(404, "No picture of this file")
    return await kept(made, svc, "image/webp")


@router.post("/trash/{trash_id}/restore")
async def restore_from_trash(trash_id: TrashId, svc: Svc) -> dict[str, Any]:
    """Put an entry back where it was: the folders on its way made again, and into a folder
    of the same name that's there now; beside anything else there, named anew ("a (2).jpg").
    ``path``: where it went. A job's files in it are downloaded again, and chosen."""
    restored = await svc.trash.restore(trash_id)
    svc.totals.changed()
    return restored


@router.post("/trash/restore")
async def restore_many(body: TrashIdsIn, svc: Svc) -> dict[str, Any]:
    """Put entries back, each as ``POST /trash/{id}/restore`` does one: ``restored``, as it
    answers each, and ``failed``, those that weren't (``id``, ``status``, ``error``: why)."""
    restored: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for trash_id in dict.fromkeys(body.ids):
        try:
            restored.append(await svc.trash.restore(trash_id))
        except UserError as exc:
            failed.append({"id": trash_id, "status": exc.status, "error": str(exc)})
    if restored:
        svc.totals.changed()
    return {"restored": restored, "failed": failed}


@router.post("/trash/{trash_id}/parts/restore")
async def restore_parts(trash_id: TrashId, body: TrashPathsIn, svc: Svc) -> dict[str, Any]:
    """Put files or folders in an entry (``paths`` in it, as ``GET /trash/{id}/files`` names
    them: "sub/a.jpg") back where they were, each as ``POST /trash/{id}/restore`` puts an entry
    back: the folders on its way made again, into a folder of the same name that's there now,
    beside anything else there, named anew; the rest of it stays. A job's files in them are
    downloaded again, and chosen. The entry goes once nothing's left of it. ``restored``
    (where each went: ``path``), and ``failed``, those that weren't (``path``, ``status``,
    ``error``: why)."""
    answer = await svc.trash.restore_parts(trash_id, body.paths)
    if answer["restored"]:
        svc.totals.changed()
    return answer


@router.post("/trash/{trash_id}/parts/purge")
async def purge_parts(trash_id: TrashId, body: TrashPathsIn, svc: Svc) -> dict[str, Any]:
    """Purge files or folders in an entry (``paths`` in it), the rest of it staying: a job's
    files in them are deleted. The entry goes once nothing's left of it. How many were
    (``purged``), and ``failed`` (``path``, ``status``, ``error``)."""
    return await svc.trash.purge_parts(trash_id, body.paths)


@router.post("/trash/purge")
async def purge(body: TrashIdsIn, svc: Svc) -> dict[str, Any]:
    """Purge entries of the trash, each as ``DELETE /trash/{id}`` does one: how many
    were (``purged``), and ``failed``, those that weren't (``id``, ``status``, ``error``)."""
    purged = 0
    failed: list[dict[str, Any]] = []
    for trash_id in dict.fromkeys(body.ids):
        try:
            await svc.trash.remove(trash_id)
            purged += 1
        except UserError as exc:
            failed.append({"id": trash_id, "status": exc.status, "error": str(exc)})
    return {"purged": purged, "failed": failed}


@router.delete("/trash/{trash_id}", status_code=204)
async def delete_forever(trash_id: TrashId, svc: Svc) -> None:
    """Purge an entry of the trash."""
    await svc.trash.remove(trash_id)


@router.delete("/trash", status_code=204)
async def empty_trash(svc: Svc) -> None:
    """Purge everything in the trash (empty it)."""
    await svc.trash.empty()


@router.put("/jobs/{job_id}/items")
async def select_items(job_id: str, body: SelectionIn, svc: Svc) -> dict[str, Any]:
    """Choose which listed files to download. Those in the trash that are chosen are put back
    (downloaded again, as they were); those no longer there, downloaded again."""
    await svc.manager.get_job(job_id)  # (404 first)
    await svc.trash.bring_back(job_id, set(body.selected))
    return svc.manager.job_api(
        await svc.manager.choosing.select(job_id, set(body.selected), body.seen)
    )


@router.post("/jobs/{job_id}/retry")
async def retry_job(job_id: str, svc: Svc, body: RetryRequest | None = None) -> dict[str, Any]:
    body = body or RetryRequest()
    if body.tool and body.tool != AUTO and body.tool not in svc.registry:
        raise HTTPException(422, f"Unknown tool {body.tool!r}")
    proxy_id = await resolve_proxy_id(svc, body.proxy) if body.proxy else None
    job = await svc.manager.retry(job_id, body.tool, proxy_id, body.options)
    return svc.manager.job_api(job)


@router.delete("/jobs/{job_id}", status_code=204)
async def delete_job(job_id: str, svc: Svc) -> None:
    await svc.manager.remove(job_id)


# --- queue -------------------------------------------------------------------------------


@router.post("/queue/pause")
async def pause_queue(svc: Svc) -> dict[str, Any]:
    """Hold the queue: nothing new starts, and running downloads wait to carry on."""
    await svc.manager.dispatcher.hold()
    return svc.manager.queue_state()


@router.post("/queue/resume")
async def resume_queue(svc: Svc) -> dict[str, Any]:
    await svc.manager.dispatcher.resume()
    return svc.manager.queue_state()


# --- proxy profiles -------------------------------------------------------------------------


async def save_proxy(svc: Services, body: ProxyIn, saved: ProxyProfile | None = None) -> dict:
    name = body.name.strip()
    if await svc.store.proxy_name_taken(name, except_id=saved and saved.id):
        raise HTTPException(409, f"A profile named {name!r} already exists")
    url = submitted_url(body.url, saved and saved.url)
    used = {p.color for p in await svc.store.list_proxies()}
    color = body.color or next((c for c in COLORS if c not in used), COLORS[0])
    profile = ProxyProfile(saved.id if saved else "", name, url, color, body.icon)
    if saved:
        await svc.store.update_proxy(profile)
        if url != saved.url:  # it goes somewhere else now
            await svc.manager.proxy_moved(saved)
    else:
        profile = await svc.store.add_proxy(profile)
    if body.make_default:
        await svc.store.set_setting("default_proxy", profile.id)
    await publish_proxies(svc)
    return {**profile.public(), **limits(svc, profile.id)}


@router.get("/proxies")
async def get_proxies(svc: Svc) -> dict[str, Any]:
    return await proxies_payload(svc)


@router.post("/proxies", status_code=201)
async def add_proxy(body: ProxyIn, svc: Svc) -> dict[str, Any]:
    return await save_proxy(svc, body)


@router.put("/proxies/{proxy_id}")
async def update_proxy(proxy_id: str, body: ProxyIn, svc: Svc) -> dict[str, Any]:
    return await save_proxy(svc, body, await saved_proxy(svc, proxy_id))


@router.delete("/proxies/{proxy_id}", status_code=204)
async def delete_proxy(proxy_id: str, svc: Svc) -> None:
    profile = await saved_proxy(svc, proxy_id)
    if await default_proxy_id(svc) == proxy_id:  # new downloads would go Direct instead
        raise HTTPException(409, "It's the default profile: make another one the default first")
    if in_use := await svc.store.jobs_using_proxy(proxy_id):
        jobs = "1 unfinished job uses" if in_use == 1 else f"{in_use} unfinished jobs use"
        them = "it" if in_use == 1 else "them"
        raise HTTPException(409, f"{jobs} this profile: cancel or remove {them} first")
    await svc.store.delete_proxy(proxy_id)
    await svc.manager.dispatcher.set_profile_max_active({proxy_id: None})
    await svc.manager.lookup_turns.set({proxy_id: None}, {proxy_id: None})
    await svc.manager.quotas.clear(proxy_id)
    svc.manager.forget_cache(profile)
    await publish_proxies(svc)


@router.post("/proxies/{proxy_id}/mega-quota/check")
async def check_mega_quota(proxy_id: str, svc: Svc) -> dict[str, Any]:
    """Ask MEGA again, through a profile, whether its transfer quota is used up there (its
    address changed, say): until when, if so; else none, and its MEGA downloads and clips that
    waited go on now."""
    return {"until": await svc.manager.quotas.check(proxy_id)}


@router.post("/proxies/test")
async def test_proxy(body: ProxyTestRequest, svc: Svc) -> dict[str, Any]:
    """Reachability, exit IP and location through a saved or unsaved profile."""
    saved = await saved_proxy(svc, body.id) if body.id and body.id != DIRECT_ID else None
    if body.url and body.url.strip():
        url = submitted_url(body.url, saved and saved.url)
    else:
        url = saved and saved.url  # None: Direct
    return await check_proxy(url, svc.settings.proxy_test_url, dict(os.environ))


@router.put("/settings")
async def update_settings(body: SettingsIn, svc: Svc) -> dict[str, Any]:
    """Change the settings given: the default profile, the speed limit of each download,
    how many downloads run at once (overall and per profile), Auto's, and how previews are
    fetched. ``restarting``: how many running downloads start over (where they stopped) to
    take a new speed limit."""
    manager = svc.manager
    restarting = 0
    if body.previews is not None:  # (first: none of the others changes if it's refused)
        try:
            choice = previews.chosen.changed(body.previews.model_dump(exclude_unset=True))
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None
        await manager.set_previews(choice)
    if body.default_proxy is not None:
        proxy_id = await resolve_proxy_id(svc, body.default_proxy)
        await svc.store.set_setting("default_proxy", proxy_id)
    if "speed_limit" in body.model_fields_set:
        await manager.set_speed_limit(speed(body.speed_limit))
        restarting = manager.taking_new_limit()
    if body.max_active is not None:
        await manager.dispatcher.set_max_active(body.max_active)
    if body.profile_max_active:
        for proxy_id in body.profile_max_active:
            await resolve_proxy_id(svc, proxy_id)  # an unknown profile: 422
        await manager.dispatcher.set_profile_max_active(body.profile_max_active)
    lookups, videos = body.profile_lookups or {}, body.profile_lookup_videos or {}
    if lookups or videos:
        for proxy_id in {*lookups, *videos}:
            await resolve_proxy_id(svc, proxy_id)
        await manager.lookup_turns.set(lookups, videos)
    if body.default_proxy is not None or body.profile_max_active or lookups or videos:
        await publish_proxies(svc)
    if body.auto is not None:
        await set_auto(svc, body.auto)
    return {
        "default_proxy": await default_proxy_id(svc),
        "speed_limit": manager.speed_limit,
        "max_active": manager.dispatcher.max_active,
        "profile_max_active": manager.dispatcher.profile_max_active,
        "profile_lookups": manager.lookup_turns.lookups,  # (where set)
        "profile_lookup_videos": manager.lookup_turns.videos,
        "auto": svc.registry.preference.public(),
        "previews": previews.chosen.public(),
        "restarting": restarting,  # running downloads starting over to take the new limit
    }


async def set_auto(svc: Services, body: AutoIn) -> None:
    """Auto's preference changed as ``body`` says (what it leaves out, as it was), saved, and
    told to every page."""
    now = svc.registry.preference
    given = body.model_fields_set
    try:
        preference = Preference.made(
            body.prefer if "prefer" in given else now.tool,
            body.exceptions if "exceptions" in given else list(now.exceptions),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    svc.registry.preference = preference
    await svc.store.set_setting("auto_prefer", preference.tool)
    await svc.store.set_setting("auto_except", json.dumps(preference.exceptions))
    svc.bus.publish("auto", preference.public())


# --- authentication -----------------------------------------------------------------------


def cookie_path(request: Request) -> str:
    return request.scope.get("root_path", "").rstrip("/") + "/"


def set_session_cookie(response: Response, request: Request, session_id: str, days: int) -> None:
    """A session's cookie, as signing in sets it, and as the session is renewed (else the
    browser drops it at its first Max-Age, however much it's used)."""
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=days * 86400,
        path=cookie_path(request),
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="lax",
    )


@router.get("/auth/status")
async def auth_status(request: Request, response: Response, svc: Svc) -> dict[str, Any]:
    principal = await svc.auth.authenticate(request.headers, request.cookies)
    if principal and principal.renewed:
        days = svc.settings.session_days
        set_session_cookie(response, request, request.cookies[SESSION_COOKIE], days)
    return {
        "enabled": svc.auth.enabled,
        "authenticated": principal is not None,
        "user": principal and principal.name,
        "via": principal and principal.kind,
    }


@router.post("/auth/login")
async def login(
    body: LoginRequest, request: Request, response: Response, svc: Svc
) -> dict[str, Any]:
    if not svc.auth.enabled:
        return {"authenticated": True, "user": None}
    client = request.client.host if request.client else "unknown"
    if wait := svc.auth.throttle.retry_after(client):
        minutes = math.ceil(wait / 60)
        raise HTTPException(
            429,
            f"Too many failed sign-in attempts. "
            f"Try again in {minutes} minute{'' if minutes == 1 else 's'}.",
        )
    if not svc.auth.check_credentials(body.username, body.password):
        svc.auth.throttle.failed(client)
        await asyncio.sleep(0.5)  # slow down guessing
        raise HTTPException(401, "Incorrect username or password")
    svc.auth.throttle.succeeded(client)
    session_id = await svc.auth.create_session(request.headers.get("user-agent"))
    set_session_cookie(response, request, session_id, svc.settings.session_days)
    return {"authenticated": True, "user": svc.auth.username}


@router.post("/auth/logout", status_code=204)
async def logout(request: Request, response: Response, svc: Svc) -> None:
    if session_id := request.cookies.get(SESSION_COOKIE):
        await svc.auth.delete_session(session_id)
    response.delete_cookie(SESSION_COOKIE, path=cookie_path(request))


def require_session(request: Request, svc: Svc) -> None:
    """API tokens can't manage tokens or sign-ins: a leaked token must not mint new ones,
    nor sign its owner out."""
    principal = getattr(request.state, "principal", None)
    if svc.auth.enabled and (principal is None or principal.kind != "session"):
        raise HTTPException(403, "Sign in to the web UI to manage API tokens and sign-ins")


SessionOnly = Depends(require_session)


@router.get("/auth/tokens", dependencies=[SessionOnly])
async def list_tokens(svc: Svc) -> list[dict[str, Any]]:
    return await svc.auth.list_tokens()


@router.post("/auth/tokens", status_code=201, dependencies=[SessionOnly])
async def create_token(body: TokenCreate, svc: Svc) -> dict[str, Any]:
    if not svc.auth.enabled:
        raise HTTPException(409, "Authentication is off (DLUI_AUTH=none); tokens aren't needed")
    record, token = await svc.auth.create_token(body.name.strip())
    return {**record, "token": token}


@router.delete("/auth/tokens/{token_id}", status_code=204, dependencies=[SessionOnly])
async def revoke_token(token_id: str, svc: Svc) -> None:
    if not await svc.auth.revoke_token(token_id):
        raise HTTPException(404, "No such token")


@router.get("/auth/sessions", dependencies=[SessionOnly])
async def list_sessions(request: Request, svc: Svc) -> list[dict[str, Any]]:
    """Where dl-ui is signed in, last used first; ``current`` is this browser."""
    if not svc.auth.enabled:
        return []
    return await svc.auth.list_sessions(request.cookies.get(SESSION_COOKIE))


@router.delete("/auth/sessions/{session_id}", status_code=204, dependencies=[SessionOnly])
async def end_session(session_id: str, svc: Svc) -> None:
    """Sign a browser out (this one too, if it's this one's id)."""
    if not await svc.auth.end_sessions(session_id):
        raise HTTPException(404, "No such sign-in")


@router.delete("/auth/sessions", dependencies=[SessionOnly])
async def end_other_sessions(request: Request, svc: Svc) -> dict[str, int]:
    """Sign out everywhere but here; how many sign-ins ended."""
    if not svc.auth.enabled:
        return {"ended": 0}
    return {"ended": await svc.auth.end_sessions(but=request.cookies.get(SESSION_COOKIE))}
