"""The trash: what's in it, put back or purged."""

from __future__ import annotations

import asyncio
import os
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, StringConstraints

from dlui.api.common import MOST_AT_ONCE, Route, Svc, kept, shown
from dlui.disk import browse
from dlui.disk.peeks import SHOWN
from dlui.errors import UserError
from dlui.media import about

router = APIRouter(route_class=Route)

TrashId = Annotated[str, PathParam(pattern=r"^[0-9a-f]{12}$")]


class TrashIdsIn(BaseModel):
    ids: list[Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )


class TrashPathsIn(BaseModel):
    paths: list[Annotated[str, StringConstraints(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )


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
    video's picture (``thumb``, for ``GET /trash/{id}/thumb?path=&v=``); hidden ones (as
    ``GET /files`` has them) left out, and nothing through a link. ``path``, where it was in the
    download folder (``was``), when its entry was deleted, and when it's purged (``expires_at``).
    404 for no such folder."""
    was, entries, deleted_at, expires_at = await svc.trash.held_in(trash_id, path)
    await svc.peeks.known()
    for entry in entries:
        if not entry["folder"]:
            entry["thumb"] = svc.peeks.about(f"{was}/{entry['name']}", entry).get("thumb")
    return {
        "path": path,
        "was": was,
        "deleted_at": deleted_at,
        "expires_at": expires_at,
        "entries": entries,
    }


@router.get("/trash/{trash_id}/thumb")
async def get_trash_thumb(trash_id: TrashId, svc: Svc, path: str = "") -> FileResponse:
    """A small picture of a file in the trash (``path`` in the entry ``trash_id``: "" for that
    itself), as ``GET /thumbs/{path}`` makes one of a downloaded file: the one it had where it
    was, if that was made; 404 for a file that has none. Clients add ``?v=<thumb>``."""
    found = await svc.trash.held_file(trash_id, path)
    if not found or not (made := await svc.peeks.picture_of(*found)):
        raise HTTPException(404, "No thumbnail for this file")
    return await kept(made, svc, "image/webp")


@router.head("/trash/{trash_id}/file", include_in_schema=False)
@router.get("/trash/{trash_id}/file")
async def get_trash_file(trash_id: TrashId, request: Request, svc: Svc, path: str = "") -> Response:
    """A file in the trash (``path`` in the entry ``trash_id``: "" for that itself), as the
    browser is to show it (as ``/files/{path}`` serves a downloaded one: 415 for a file browsers
    don't show; 404 for none)."""
    if not (found := await svc.trash.open_file(trash_id, path)):
        raise HTTPException(404, "File not found")
    return await shown(*found, "private, no-cache", request)


@router.get("/trash/{trash_id}/about")
async def get_trash_about(trash_id: TrashId, svc: Svc, path: str = "") -> dict[str, Any]:
    """What's known of a picture in the trash (``path`` in the entry ``trash_id``: "" for that
    itself), as ``GET /about/{path}`` says. Empty where nothing is known; 404 for none."""
    if not (found := await svc.trash.open_file(trash_id, path)):
        raise HTTPException(404, "File not found")
    fd, info, _ = found
    try:
        return await asyncio.to_thread(about.look_fd, fd, info.st_size)
    finally:
        os.close(fd)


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
