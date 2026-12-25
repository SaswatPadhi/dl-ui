"""The download folder, looked through: its files, opened, their pictures and clips, and those
sent to the trash."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StringConstraints

from dlui.api.common import MOST_AT_ONCE, Route, Svc, kept, shown
from dlui.disk import browse
from dlui.errors import UserError
from dlui.media import previews
from dlui.media.previews import MOST_CLIPS

router = APIRouter(route_class=Route)


class PathsIn(BaseModel):
    paths: list[Annotated[str, StringConstraints(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )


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
