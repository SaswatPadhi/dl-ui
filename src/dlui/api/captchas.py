"""File hosts' captchas: solved by the user, on a picture of each; a browser's screen, as it
changes (Inspect), and the user's hand on it as they take one over (its plugin is stuck, or there's
none); and the page a browser gave up on."""

from __future__ import annotations

import asyncio
import contextlib
import io
import zipfile
from collections.abc import AsyncGenerator
from contextlib import AbstractContextManager
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator
from starlette.types import Send

from dlui import safefs
from dlui.api.common import Route, Svc
from dlui.filehosts.browser import Session
from dlui.filehosts.screen import QUALITY
from dlui.queue.solving import MOST_POINTS, PAGE

router = APIRouter(route_class=Route)

At = Annotated[float, Field(ge=0, le=10_000)]
Point = tuple[At, At, bool, Annotated[float, Field(ge=0, le=60_000)]]


class JobsToSolve(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=1000)


class Touch(BaseModel):
    """The user's finger on a captcha's picture, or what they typed."""

    # Its way, a point after another: where it is on the picture, whether it's down, and the
    # milliseconds since the point before
    points: list[Point] = Field(default_factory=list, max_length=MOST_POINTS)
    # Into the field it tapped, in place of what's in it (ASCII's letters, as a keyboard has them)
    text: Annotated[str, StringConstraints(max_length=400, pattern=r"^[ -~]*$")] = ""


Clicks = Annotated[int, Field(ge=-20, le=20)]
KeyName = Annotated[str, StringConstraints(min_length=1, max_length=10, pattern=r"^[ -~]+$")]
Typed = Annotated[str, StringConstraints(min_length=1, max_length=400, pattern=r"^[ -~\n]*$")]


class Doing(BaseModel):
    """One thing the user does on a stuck browser's screen: one of these."""

    mouse: Point | None = None  # where it went, whether its button's down, ms since the last
    wheel: tuple[At, At, Clicks, Clicks] | None = None  # where, clicks down (up) and right (left)
    key: KeyName | None = None  # as a page names it (KeyboardEvent.key), with these held down
    ctrl: bool = False
    shift: bool = False
    text: Typed | None = None  # typed where the page's cursor is (ASCII's letters, and Enter)

    @model_validator(mode="after")
    def _one(self) -> Doing:
        if sum(what is not None for what in (self.mouse, self.wheel, self.key, self.text)) != 1:
            raise ValueError("one of mouse, wheel, key and text")
        return self

    def done(self) -> tuple[Any, ...]:
        if self.mouse is not None:
            return ("mouse", *self.mouse)
        if self.wheel is not None:
            return ("wheel", *self.wheel)
        if self.key is not None:
            return ("key", self.key, self.ctrl, self.shift)
        return ("text", self.text)


class Popup(BaseModel):
    site: str = Field(min_length=1, max_length=253)  # its domain


class Place(BaseModel):
    """A place on the browser's screen."""

    x: At
    y: At


class Mark(BaseModel):
    """What the element selected on a page is; or (``found``) the one that dl-ui found."""

    kind: Literal["count", "captcha", "limit", "gone", "refused"] = Field(alias="as")
    found: bool = False


class Hand(BaseModel):
    """The user's hand on a stuck browser's screen as they take it over: what they did, in order."""

    did: list[Doing] = Field(min_length=1, max_length=MOST_POINTS)


@router.post("/jobs/solve")
async def solve(body: JobsToSolve, svc: Svc) -> dict[str, Any]:
    """Open a browser for each of these downloads whose captcha it's time for (``solve.state``:
    ``ready``), as many at once as there's room for; each goes on to download by itself."""
    return {"solving": await svc.manager.solving.solve(body.ids)}


@router.post("/jobs/solve/leave", status_code=204)
async def leave(body: JobsToSolve, svc: Svc) -> None:
    """Nobody's at these downloads' captchas now: a browser that's open stays so for 3 minutes, and
    one that isn't yet waits to be solved again."""
    await svc.manager.solving.leave(body.ids)


@router.get("/jobs/{job_id}/captcha")
async def picture(job_id: str, svc: Svc) -> Response:
    """A download's captcha, as it looks now: a PNG (``solve.picture`` counts its changes)."""
    captcha = svc.manager.solving.picture(job_id)
    return Response(captcha.picture, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/captcha", status_code=204)
async def touch(job_id: str, body: Touch, svc: Svc) -> None:
    """The user's finger on it, or what they typed."""
    if body.points:
        await svc.manager.solving.touch(job_id, body.points)
    if body.text:
        await svc.manager.solving.write(job_id, body.text)


@router.get("/jobs/{job_id}/screen")
async def screen(
    job_id: str,
    svc: Svc,
    quality: Annotated[int, Query(ge=1, le=95)] = QUALITY,
    fields: bool = False,
) -> StreamingResponse:
    """A download's browser's screen, as it changes (Inspect), while it's open (``solve.watch``):
    ``S`` and its width and height; ``F`` for each frame, the mouse and the parts that changed, as
    JPEGs of that ``quality``; ``E`` once the browser's closed. With ``fields``: ``T``, where its
    page's text fields are, while it's stuck (docs/API.md has the bytes)."""
    await svc.manager.get_job(job_id)
    solving = svc.manager.solving
    taken = solving.taken(job_id) if fields else None  # (it doesn't close meanwhile)
    return streamed(solving.screen(job_id), quality, fields, taken)


class _Closing(StreamingResponse):
    """A streamed response that closes its body (an async generator) as soon as the response
    ends, however it ends. When the client goes away while a chunk is being sent, Starlette
    cancels the response and leaves the generator suspended, so its cleanup would wait for the
    garbage collector."""

    def __init__(self, body: AsyncGenerator[bytes], **kwargs: Any) -> None:
        super().__init__(body, **kwargs)
        self._body = body

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            await self._body.aclose()


def streamed(
    session: Session, quality: int, fields: bool, taken: AbstractContextManager[None] | None = None
) -> StreamingResponse:
    """A browser's screen, as it changes, for as long as the page reads it (``screen``; ``taken``:
    what holds meanwhile). When the page stops reading, dl-ui stops watching at once, and the
    browser stops sending."""

    async def said() -> AsyncGenerator[bytes]:
        with taken or contextlib.nullcontext():
            async with session.watched(quality, fields) as watcher:
                async for message in watcher.said():
                    yield message

    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    return _Closing(said(), media_type="application/octet-stream", headers=headers)


@router.post("/jobs/{job_id}/screen", status_code=204)
async def hand(job_id: str, body: Hand, svc: Svc) -> None:
    """The user's hand on a stuck browser's screen, as they take it over (``solve.phase``:
    ``stuck``): its wait for them starts over."""
    await svc.manager.solving.hand(job_id, [one.done() for one in body.did])


@router.post("/jobs/{job_id}/screen/popup", status_code=204)
async def popup(job_id: str, body: Popup, svc: Svc) -> None:
    """Open the last pop-up of a site's that was closed in a browser that's taken over
    (``solve.popups``). The site's others are let through from then on."""
    svc.manager.solving.popup(job_id, body.site)


@router.post("/jobs/{job_id}/screen/select")
async def select(job_id: str, body: Place, svc: Svc) -> dict[str, Any]:
    """Select the element at that place on the page of a browser that's taken over: where it is on
    the screen (``box``), what it says there (``text``) and how long that says to wait
    (``seconds``). 422 if there's none."""
    return (await svc.manager.solving.select(job_id, body.x, body.y)).shown()


@router.post("/jobs/{job_id}/screen/mark", status_code=204)
async def mark(job_id: str, body: Mark, svc: Svc) -> None:
    """Say what the element selected is, for the host's plugin: the page's countdown (``count``) or
    its ``captcha``; or that there's no file, for now (``limit``: for as long as it says) or for
    good (``gone``; ``refused``: for those who pay alone), which the download goes by at once.
    ``found``: of what the browser took for one, not of what's selected."""
    svc.manager.solving.mark(job_id, body.kind, body.found)


@router.get("/jobs/{job_id}/page")
async def page(job_id: str, svc: Svc) -> Response:
    """The page a download's browser gave up on, as a ZIP: its source, its picture, and what was
    done till then. A plugin is mended by it."""
    await svc.manager.get_job(job_id)
    folder = svc.settings.jobs_dir / job_id

    def packed() -> bytes | None:
        found = {name: safefs.read(folder / name, folder) for name in PAGE.values()}
        if not found[PAGE["said"]]:
            return None
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as pack:
            for name, data in found.items():
                if data:
                    pack.writestr(name, data)
        return out.getvalue()

    if (data := await asyncio.to_thread(packed)) is None:
        raise HTTPException(404, "No saved page for this download")
    named = f'attachment; filename="dl-ui-page-{job_id}.zip"'
    return Response(data, media_type="application/zip", headers={"Content-Disposition": named})
