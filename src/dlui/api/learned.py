"""Plugins learned from downloads that the user did by hand (``queue.learned``): looked through,
then merged into the file hosts' plugins, or ignored; the recording that each is from; and the
recordings saved of each host, for its plugin to be tried on."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from dlui.api import plugins
from dlui.api.common import Route, Svc
from dlui.api.system import publish_tools
from dlui.downloaders.filehost import FileHost
from dlui.filehosts.hosts import KNOWN, NotOne

router = APIRouter(route_class=Route)


def _invalid(exc: NotOne) -> str:
    text = str(exc)
    return text if text.startswith("Invalid JSON:") else f"Invalid plugin: {text}"


class Plugin(BaseModel):
    text: str


class Tagged(BaseModel):
    part: int  # its ``id``
    tag: str


@router.get("/jobs/{job_id}/plugin")
async def review(job_id: str, svc: Svc) -> dict[str, Any]:
    """The plugin learned from a download (``learned`` is true), as its host's would be: its file's
    name (``plugin``) and ``text``; whether it's ``new``, or else which of its lines are
    (``added``, from 1); and ``notes`` on where lines are from (``line``, ``about``, ``text``).

    ``parts``: what was done, and what happened, in the recording that it's from, in order. Each has
    its ``id``, its ``page``'s address, its ``kind`` (``press``, ``count``, ``captcha`` or
    ``file``), what it ``says``, and what it's taken for (``tag``: a press can be a ``step``, a
    ``captcha``'s button, one that only ``close``s something, or ``out`` of the plugin; a countdown
    ``count`` or ``out``); why, if the user hasn't said so (``note``); and whether that's ``fixed``.
    ``check``: how the plugin does on that recording: ``why`` it doesn't get to the file (null: it
    does), and what it stops at (``stop``: a part's id; ``where``: that in words), or that it can't
    be told (``unsure``). ``saved``: the same for each of the host's saved recordings (``host``,
    ``name``, and when it was made, ``at``)."""
    return await svc.manager.learned.review(job_id)


@router.put("/jobs/{job_id}/plugin")
async def tag(job_id: str, body: Tagged, svc: Svc) -> dict[str, Any]:
    """Say what a part of its recording is. Returns the plugin made anew, as above. 422 if it has no
    such part, or that can't be one."""
    return await svc.manager.learned.review(job_id, (body.part, body.tag))


@router.post("/jobs/{job_id}/plugin", status_code=204)
async def merge(job_id: str, body: Plugin, svc: Svc) -> None:
    """Save it as its host's plugin, which is used from then on. 409 if it's no longer what was
    looked through (its plugin was edited meanwhile, say)."""
    now = await svc.manager.learned.review(job_id)
    if body.text != now["text"]:
        raise HTTPException(409, "The plugin has changed: review it again")
    try:
        await asyncio.to_thread(
            KNOWN.edited, Path(now["plugin"]).stem, body.text, svc.settings.config_dir
        )
    except NotOne as exc:
        raise HTTPException(422, _invalid(exc)) from None
    folder = svc.settings.config_dir.joinpath(*FileHost.plugin_folder)
    await asyncio.to_thread(plugins.write, folder, now["plugin"], body.text)
    await publish_tools(svc)
    await svc.manager.learned.settled(job_id, merged=True)


@router.delete("/jobs/{job_id}/plugin", status_code=204)
async def settle(job_id: str, svc: Svc, merged: bool = False) -> None:
    """Forget it, with its recording; or, if it's ``merged`` already (saved as edited), that is
    saved as one of its host's."""
    await svc.manager.learned.settled(job_id, merged=merged)


@router.get("/jobs/{job_id}/recording")
async def recording(job_id: str, svc: Svc) -> Response:
    """What happened in the browser while the user had it: a HAR, without the cookies' values, the
    exit's address and what they typed."""
    data = await svc.manager.learned.recording(job_id)
    named = f'attachment; filename="{svc.manager.learned.sites.get(job_id, "recording")}.har"'
    return Response(data, media_type="application/json", headers={"Content-Disposition": named})


@router.post("/plugins/{plugin}/check")
async def check(plugin: str, body: Plugin, svc: Svc) -> list[dict[str, Any]]:
    """How a file host's plugin would do on its host's saved recordings if it had that text: each
    with its ``host``, ``name``, when it was made (``at``) and the result, as ``saved`` has them
    (above). 422 if the text isn't a plugin."""
    try:
        return await svc.manager.learned.tried(plugin, body.text)
    except NotOne as exc:
        raise HTTPException(422, _invalid(exc)) from None


@router.delete("/plugins/{host}/recordings/{name}", status_code=204)
async def forget(host: str, name: str, svc: Svc) -> None:
    """Delete one of a host's saved recordings."""
    await svc.manager.learned.forget(host, name)
