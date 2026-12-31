"""Plugins learned from downloads that the user did by hand (``queue.learned``): looked through,
then merged into the file hosts' plugins, or ignored; and the recording that each is from."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from dlui.api import plugins
from dlui.api.common import Route, Svc
from dlui.api.system import publish_tools
from dlui.downloaders.filehost import FileHost
from dlui.filehosts.hosts import Host, NotOne

router = APIRouter(route_class=Route)


class Reviewed(BaseModel):
    text: str  # the plugin's, as it was looked through


@router.get("/jobs/{job_id}/plugin")
async def review(job_id: str, svc: Svc) -> dict[str, Any]:
    """The plugin learned from a download (``learned`` is true), as its host's
    would be: its file's name (``plugin``);
    its ``text``; whether it's ``new``, or else which of its lines are (``added``, from 1);
    ``notes`` on where lines are from (``line``, ``about``, ``text``); and how many presses were
    left out of it: those that only opened ``ads``, and those that led ``nowhere``."""
    return await svc.manager.learned.review(job_id)


@router.post("/jobs/{job_id}/plugin", status_code=204)
async def merge(job_id: str, body: Reviewed, svc: Svc) -> None:
    """Save it as its host's plugin, which is used from then on. 409 if it's no longer what was
    looked through (its plugin was edited meanwhile, say)."""
    now = await svc.manager.learned.review(job_id)
    if body.text != now["text"]:
        raise HTTPException(409, "The plugin has changed: review it again")
    try:
        Host.made(now["plugin"], json.loads(body.text))
    except NotOne as exc:
        raise HTTPException(422, f"Invalid plugin: {exc}") from None
    folder = svc.settings.config_dir.joinpath(*FileHost.plugin_folder)
    await asyncio.to_thread(plugins.write, folder, now["plugin"], body.text)
    await publish_tools(svc)
    await svc.manager.learned.settled(job_id)


@router.delete("/jobs/{job_id}/plugin", status_code=204)
async def ignore(job_id: str, svc: Svc) -> None:
    """Forget it, with its recording (or it's saved already, as edited)."""
    await svc.manager.learned.settled(job_id)


@router.get("/jobs/{job_id}/recording")
async def recording(job_id: str, svc: Svc) -> Response:
    """What happened in the browser while the user had it: a HAR, without the cookies' values, the
    exit's address and what they typed."""
    data = await svc.manager.learned.recording(job_id)
    named = f'attachment; filename="{svc.manager.learned.sites.get(job_id, "recording")}.har"'
    return Response(data, media_type="application/json", headers={"Content-Disposition": named})
