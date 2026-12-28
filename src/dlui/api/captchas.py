"""File hosts' captchas: solved by the user, on a picture of each; a browser's screen, as it
changes (Inspect); and the page a browser gave up on."""

from __future__ import annotations

import asyncio
import io
import zipfile
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from dlui import safefs
from dlui.api.common import Route, Svc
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


@router.post("/jobs/solve")
async def solve(body: JobsToSolve, svc: Svc) -> dict[str, Any]:
    """Open a browser for each of these downloads whose captcha it's time for (``solve.state``:
    ``ready``), as many at once as there's room for; each goes on to download by itself."""
    return {"solving": await svc.manager.solving.solve(body.ids)}


@router.post("/jobs/solve/stop", status_code=204)
async def stop_solving(body: JobsToSolve, svc: Svc) -> None:
    """Close these downloads' browsers, before anything's sent: they wait to be solved again."""
    await svc.manager.solving.close(body.ids)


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
    job_id: str, svc: Svc, quality: Annotated[int, Query(ge=1, le=95)] = QUALITY
) -> StreamingResponse:
    """A download's browser's screen, as it changes (Inspect), while it's open (``solve.watch``):
    ``S`` and its width and height; ``F`` for each frame, the mouse and the parts that changed, as
    JPEGs of that ``quality``; ``E`` once the browser's closed (docs/API.md has the bytes)."""
    await svc.manager.get_job(job_id)
    session = svc.manager.solving.screen(job_id)

    async def said() -> AsyncIterator[bytes]:
        async with session.watched(quality) as watcher:
            async for message in watcher.said():
                yield message

    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    return StreamingResponse(said(), media_type="application/octet-stream", headers=headers)


@router.get("/jobs/{job_id}/page")
async def page(job_id: str, svc: Svc) -> Response:
    """The page a download's browser gave up on, as a ZIP: its source, its picture, and what was
    done till then. A recipe is mended by it."""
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
        raise HTTPException(404, "No page of its was kept")
    named = f'attachment; filename="dl-ui-page-{job_id}.zip"'
    return Response(data, media_type="application/zip", headers={"Content-Disposition": named})
