"""dl-ui itself: its state and live events, the tools, its log, the running tasks, and the queue
held."""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import AsyncIterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field

from dlui import __version__
from dlui.api.common import MAX_URLS, Route, Svc, is_link, list_cookies, with_scheme
from dlui.api.dupes import sets_count
from dlui.api.proxies import proxies_payload
from dlui.downloaders.auto import Preference
from dlui.events import CLOSED
from dlui.machine import FIRST
from dlui.proxies import DIRECT_ID
from dlui.serverlog import SIZE
from dlui.services import Services

router = APIRouter(route_class=Route)


class ResolveRequest(BaseModel):
    urls: list[str] = Field(default_factory=list, max_length=MAX_URLS)


_Kind = Literal["download", "files", "sizes", "pictures", "clips", "hashing", "comparing", "title"]


class TasksStop(BaseModel):
    profile: str | None = None  # all of its jobs' (or:)
    site: str | None = None  # (of those, this site's alone)
    job: str | None = None
    kind: _Kind | None = None  # all
    task: str | None = None  # one of them


async def tools_now(
    svc: Services, found: dict[str, dict[str, list[str]]] | None = None
) -> list[dict[str, Any]]:
    profiles = [DIRECT_ID, *(profile.id for profile in await svc.store.list_proxies())]
    return await asyncio.to_thread(_tools, svc, profiles, found)


def _tools(
    svc: Services, profiles: list[str], found: dict[str, dict[str, list[str]]] | None
) -> list[dict[str, Any]]:
    """The tools, each with its version, and the user's plugins, as they are now (a look in
    /config: in a thread): all of them, and those it loads (``loaded_plugins``): not those with
    the bugs upstream they work around fixed in the release installed, nor those it can't load
    (Python that doesn't compile, a file host's plugin that isn't one). ``found``: the issues
    they name, if they're read already (``Upstream.plugins``). And its options as its config files
    have them (``defaults``: ``Configs.defaults``), with those that it doesn't take, and why."""
    configs = svc.manager.configs
    versions, config = svc.registry.versions, svc.settings.config_dir
    skipped = svc.upstream.skipped(svc.upstream.plugins() if found is None else found)
    tools = []
    for d in svc.registry.all():
        plugins = d.plugins(config)
        unloaded = {*skipped.get(d.id, ()), *d.plugin_problems(config)}
        version = versions.get(d.id)
        tools.append(
            {**d.describe(), "version": version, "checked": d.id in versions}
            | {"version_url": version and d.release_notes(version)}
            | {"plugins": plugins, "loaded_plugins": [p for p in plugins if p not in unloaded]}
            | {"status": d.status(), "defaults": configs.defaults(d, profiles)}
            | {"config_problems": configs.problems.get(d.id, {})}
        )
    return tools


async def publish_tools(svc: Services) -> None:
    svc.bus.publish("tools", await tools_now(svc))


async def state_payload(svc: Services) -> dict[str, Any]:
    return {
        "version": __version__,
        "now": datetime.now(UTC).isoformat(timespec="milliseconds"),  # (a page's may be off)
        "jobs": [svc.manager.job_api(j) for j in await svc.manager.list_jobs()],
        "queue": svc.manager.queue_state(),
        "proxies": await proxies_payload(svc),
        "tools": await tools_now(svc),
        "cookies": list_cookies(svc),
        "auto": svc.registry.preference.public(),
        "auto_defaults": Preference().public(),
        "trash": await svc.trash.summary(),
        "tasks": await svc.manager.tasks.count(),  # (the navbar's; then as it changes: "tasks")
        "sets": sets_count(svc),  # (the navbar's too; then "sets")
    }


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "version": __version__}


@router.get("/state")
async def get_state(svc: Svc) -> dict[str, Any]:
    return await state_payload(svc)


@router.get("/tools")
async def get_tools(svc: Svc) -> list[dict[str, Any]]:
    """The tools (``_tools``). Plugins' bugs that weren't looked at yet are, now (as Settings
    opens: a plugin just added, say), and so are config files edited on disk; the tools are sent
    again if that changes them (an event)."""
    found = await asyncio.to_thread(svc.upstream.plugins)
    tools = await tools_now(svc, found)
    named = {issue for plugins in found.values() for issues in plugins.values() for issue in issues}
    if named - svc.upstream.issues.keys():
        svc.upstream.look()
    await look_at_configs(svc)
    return tools


async def look_at_configs(svc: Services) -> None:
    """Have the tools check their config files, those new to dl-ui (``Configs.look``)."""
    profiles = [DIRECT_ID, *(profile.id for profile in await svc.store.list_proxies())]
    svc.manager.configs.look(profiles)


@router.get("/cookies")
async def get_cookies(svc: Svc) -> list[str]:
    """The cookie files to choose from (``/config/cookies/*.txt``), as they are now: the page
    looks again as it's shown, so that files added since are there without a reload."""
    return await asyncio.to_thread(list_cookies, svc)


@router.post("/resolve")
async def resolve(body: ResolveRequest, svc: Svc) -> list[dict[str, Any]]:
    """The tool that automatic selection picks for each URL (offline, no network); the one that
    takes the link over if there's nothing for that one there, if any (``fallback``); and what
    tells whether it's there twice (``QueueManager.same_links``: ``key``, ``jobs``)."""

    def pick(given: str) -> dict[str, Any]:
        url = with_scheme(given)  # (as it was given, in the answer)
        if not is_link(url):
            return {"url": given, "tool": None}
        tool = svc.registry.resolve(url)
        found: dict[str, Any] = {"url": given, "tool": tool.id}
        if fallback := svc.registry.fallback(url, tool):
            found["fallback"] = fallback["tool"]
        return found

    urls = [url.strip() for url in body.urls]
    found = await asyncio.to_thread(lambda: [pick(url) for url in urls])
    links = [one for one in found if one["tool"]]
    same = await svc.manager.same_links([with_scheme(one["url"]) for one in links])
    for one, its in zip(links, same, strict=True):
        one |= its
    return found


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
    ``sizes``, ``pictures``, ``clips``, ``hashing``, ``title``), each task (when it began; null
    while it waits its turn), and how many more wait to start. And dl-ui's own, as if it went
    through a profile (``:server``): the download folder's (``downloads``), and all files compared
    with each other (``duplicates``: ``comparing``), which can't be stopped (``stops``: false)."""
    return await svc.manager.tasks.shown()


def room(folder: Path) -> dict[str, Any] | None:
    """How many bytes are ``free`` on the disk that a folder's on, and how ``full`` it is (in
    percent, as ``df`` says it: what's kept for root counts as neither); None if it isn't there."""
    try:
        disk = shutil.disk_usage(folder)
    except OSError:
        return None
    return {"free": disk.free, "full": round(100 * disk.used / max(disk.used + disk.free, 1), 1)}


@router.get("/machine")
async def get_machine(svc: Svc) -> dict[str, Any]:
    """The machine, for the top of the Tasks window. ``cpu``: percent busy (``used``) and the
    number of ``cores``; ``memory``: bytes in use (``used``) of the ``total``; each with dl-ui's
    share (``dlui``: its own container and its browser's together; null while unknown);
    ``disk``: percent of the time that programs waited for a disk (``used``, null where the kernel
    doesn't say) and dl-ui's share of it, the bytes read and written a second (``speed``), and
    those written that aren't on a disk yet (``pending``); ``load``: the load averages over 1, 5
    and 15 minutes. All four are null where the machine can't be read. ``browsers``: how many of
    dl-ui's browsers are open (``used``) and how many its browser's container has room for
    (``room``: 0 if it isn't running). ``storage``: the bytes that dl-ui's own files take beside
    the downloads (``used``, null until they're measured), and how many are ``free`` where the
    downloads are, and how ``full`` that disk is, in percent (null if it isn't there)."""
    browser = svc.manager.solving.browser
    pair, counts = browser.usage_pair(), not browser.problem
    browser.ask_usage()  # (for the next look)
    if counts and pair is None:  # (and another a moment later, so that the next look has two)
        asyncio.get_running_loop().call_later(FIRST, browser.ask_usage)
    figures = await asyncio.to_thread(svc.machine.figures, pair, counts)
    disk = await asyncio.to_thread(room, svc.settings.download_dir)
    return figures | {
        "browsers": {"used": len(browser.sessions), "room": browser.room},
        "storage": disk and {"used": svc.temporaries.get(), **disk},
    }


@router.post("/tasks/stop")
async def stop_tasks(body: TasksStop, svc: Svc) -> list[dict[str, Any]]:
    """Stop downloads (they pause, keeping what they have) and background work: what goes
    through a ``profile`` (``:server``: dl-ui's own), or one ``site``'s of that, or a ``job``'s
    (``downloads``: the download folder's); all of it, all of a ``kind``, or one ``task`` of a
    job's. It's done again when it's needed (a job's files, when its file picker asks for them,
    say)."""
    if body.job:
        await svc.manager.tasks.stop_job(body.job, body.kind, body.task)
    elif body.profile:
        await svc.manager.tasks.stop_profile(body.profile, body.kind, body.site)
    else:
        raise HTTPException(422, "Specify a job or a proxy profile to stop")
    return await svc.manager.tasks.shown()


@router.post("/queue/pause")
async def pause_queue(svc: Svc) -> dict[str, Any]:
    """Hold the queue: nothing new starts, and running downloads wait to carry on."""
    await svc.manager.dispatcher.hold()
    return svc.manager.queue_state()


@router.post("/queue/resume")
async def resume_queue(svc: Svc) -> dict[str, Any]:
    await svc.manager.dispatcher.resume()
    return svc.manager.queue_state()
