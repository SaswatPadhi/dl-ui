"""Jobs: added, listed, changed, sorted, stopped, tried again and removed; and their logs."""

from __future__ import annotations

import asyncio
import os
import random
import re
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, model_validator

from dlui.agents import AGENTS
from dlui.api.common import MAX_URLS, Route, Svc, is_link, list_cookies, with_scheme
from dlui.api.proxies import resolve_proxy_id
from dlui.downloaders import AUTO, Downloader
from dlui.proxies import DIRECT_ID, ROUND_ROBIN
from dlui.services import Services
from dlui.store import MAX_REFRESH_HOURS

router = APIRouter(route_class=Route)

RANDOM = "random"  # the browser choice that picks one for each link
MAX_URL_LENGTH = 4000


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


def check_cookies(svc: Services, name: str | None) -> str | None:
    if name and name not in list_cookies(svc):
        raise HTTPException(422, f"Cookies file {name!r} not found in /config/cookies")
    return name or None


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
