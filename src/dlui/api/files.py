"""The download folder, looked through: its files, opened, their pictures and clips, and those
sent to the trash."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StringConstraints

from dlui.api.common import MOST_AT_ONCE, Route, Size, Svc, Tagged, inside, kept, shown
from dlui.disk import browse
from dlui.disk.archives import Inside
from dlui.disk.peeks import SHOWN, key_of
from dlui.downloaders import ids
from dlui.errors import UserError
from dlui.media import about, previews
from dlui.media.previews import MOST_CLIPS

router = APIRouter(route_class=Route)


class UnlockIn(BaseModel):
    path: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=1024)]


class PathsIn(BaseModel):
    paths: list[Annotated[str, StringConstraints(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MOST_AT_ONCE
    )
    partial: bool = False  # (the tools' partial files are shown: see DELETE /files/{path})


@router.get("/files")
async def list_folder(
    request: Request,
    svc: Svc,
    path: str = "",
    search: Annotated[str, Query(max_length=200)] = "",
    hidden: bool = False,
    partial: bool = False,
) -> Response:
    """A folder of the download folder (``path`` in it, e.g. "site/gallery"; its top by
    default): its folders, then its files, by name. Each file with its size, when it last
    changed, and what it is by its name ("image", "video", "audio", "pdf", "page", "text";
    null: something else, maybe text); a picture or a video with its picture's name
    (``thumb``, for ``GET /thumbs/{path}?v=``: null once it's found to have none; of one that a
    download is writing, its site's, for ``GET /jobs/{id}/items/{idx}/thumb?v=`` of its
    ``download``, null till that's here), a video
    with its clips' (``preview``, for ``GET /clips/{n}/{path}?v=``), those cut (``clips``)
    and its length (``duration``) once they're known; one with copies (``GET /dupes``), with
    how many it has, itself counted, and how many of those are downloaded (``dupes``: [3, 2],
    say). Each folder with its ``size`` and the number of ``files`` in it, all the way down
    (null until they're counted, which they are again every few seconds), as they're listed:
    those hidden, or the tools', counted where they're shown. dl-ui's own folders aren't
    listed, nor reached (its trash); nor is anything out of the download folder (a link that
    points out of it).

    Hidden ones (a name starting with ".", and "film.rar_<ID>.id", there for the ID of the
    archive beside it, which goes where that goes) are listed with ``hidden``, each saying so
    (``"hidden": true``), and the files the tools are still writing or working on with
    ``partial`` ("x.mp4.part"; yt-dlp's streams, till they're merged, and a video's picture and
    subtitles, till it's done: ``browse.partials``), and a folder holding only those, each saying
    so (``"partial": true``). A file a download is writing now says so (``"writing": true``:
    Delete leaves it; curl's has its finished name),
    and where the tools' partial files are shown, so does one of the same file's as that, or as
    one that's changed in the last minute (``browse.busy``). ``counts``, how many there are,
    shown or not: ``all``, and of those, ``hidden`` ones and ``partial`` ones.

    With ``search``, the names that hold it (whatever its case) in the folder and in its
    folders, all the way down, the nearest first, each with ``path``, the folder it's in
    from ``path`` ("" for that one): at most a thousand, and ``more`` says whether there were
    others (or looking took too long). What's in a hidden folder, or one of the tools', is as
    that folder is (and looked through only where it's shown).

    It's tagged (``ETag``): asked again with that tag (``If-None-Match``), it answers 304, with
    nothing more, while it's the same (the window lists its folder every second or so)."""
    base = svc.settings.download_dir.resolve()
    needle = search.strip()
    if opened := await svc.archives.listing(path, needle, hidden):
        return await _in_an_archive(request, svc, path, needle, opened)
    finished = svc.totals.finished()  # (a finished file in each folder, as last walked)
    writing = await svc.manager.files.writing_now()
    shown = (hidden, partial, writing, svc.settings.cache_dir)
    if needle:
        found = await asyncio.to_thread(browse.search, base, path, needle, finished, *shown)
        if found is None:
            raise HTTPException(404, "Folder not found")
        entries, more = found
    elif (entries := await asyncio.to_thread(browse.folder, base, path, finished, *shown)) is None:
        raise HTTPException(404, "Folder not found")
    svc.trash.warm()  # (ahead of a deletion)
    rel = "/".join(Path(path).parts)
    sizes = svc.totals.get()
    await svc.peeks.known()
    for entry in entries:
        here = "/".join(part for part in (rel, entry.get("path"), entry["name"]) if part)
        if entry.get("folder"):
            if (counted := browse.total(sizes, here, hidden, partial)) is not None:
                entry["size"], entry["files"] = counted.size, counted.files
                entry["saved"] = (
                    browse.stamp_at(counted.saved) if counted.saved is not None else None
                )
            else:
                entry["size"] = entry["files"] = entry["saved"] = None
        else:
            entry |= svc.peeks.about(here, entry)
            if "thumb" in entry and (of := writing.get(here)):
                entry |= await svc.manager.pictures.meanwhile(*of)
            if counted := svc.manager.copies.counts(f"p:{here}"):
                entry["dupes"] = counted
    answer: dict[str, Any] = {"path": rel, "entries": entries, "counts": entries.counts}
    if needle:
        answer |= {"search": needle, "more": more}
    return Tagged(answer).to(request)


async def _in_an_archive(
    request: Request, svc: Svc, path: str, needle: str, opened: dict[str, Any]
) -> Response:
    """What's in an archive's folder, or found in it, as a folder of the disk's is answered."""
    rel, entries = "/".join(Path(path).parts), opened["entries"]
    await svc.peeks.known()
    for entry in entries:
        if entry.get("folder"):
            continue
        here = "/".join(part for part in (rel, entry.get("path"), entry["name"]) if part)
        about = svc.peeks.about(here, entry | {"modified": entry["modified"] or ""})
        if entry.get("later"):  # (nothing to make them from yet)
            about = {name: None for name in about}
        entry |= about
    answer = {"path": rel, "entries": entries, "counts": entries.counts}
    answer["archive"] = opened["archive"]
    if needle:
        answer |= {"search": needle, "more": opened["more"]}
    return Tagged(answer).to(request)


@router.post("/files/unlock", status_code=204)
async def unlock(body: UnlockIn, svc: Svc) -> None:
    """Give an archive's password (``path``: the archive's, in the download folder; any of its
    volumes), for it to be opened: 403 if it isn't the right one. It's kept in memory alone, till
    dl-ui stops."""
    if not await svc.archives.unlock(body.path, body.password):
        raise HTTPException(403, "Wrong password")


@router.get("/thumbs/{path:path}")
async def get_download_thumb(path: str, svc: Svc) -> Response:
    """A small picture of a downloaded file (``path`` in the download folder, e.g.
    "site/gallery/1.jpg"): a picture's, or a frame of a video's, made from the file as it's
    first asked for (nothing fetched); 404 for a file that has none. Clients add ``?v=<thumb>``
    (as ``GET /files`` names it: it changes with the file)."""
    if one := await svc.archives.file(path):
        if one.kind not in SHOWN:
            raise HTTPException(404, "No thumbnail for this file")
        if one.private:  # (its archive has a password: nothing of it is left on the disk)
            if not (picture := await svc.peeks.shrunk(one, _key(path, one))):
                raise HTTPException(404, "No thumbnail for this file")
            return Response(picture, media_type="image/webp", headers=_ONCE)
        made = await svc.peeks.pictured(one, _key(path, one))
    else:
        made = await svc.peeks.picture(path)
    if not made:
        raise HTTPException(404, "No thumbnail for this file")
    return await kept(made, svc, "image/webp")


_ONCE = {"Cache-Control": "private, max-age=3600"}


def _key(path: str, one: Inside) -> str:
    """What a file in an archive (at ``path``) is known by, as listings say it (``about``)."""
    rel = "/".join(PurePosixPath(path).parts)
    return key_of(rel, one.one.size, one.one.modified or "")


@router.get("/clips/{n}/{path:path}")
async def get_download_clip(
    n: Annotated[int, PathParam(ge=0, lt=MOST_CLIPS)], path: str, svc: Svc
) -> FileResponse:
    """A short clip of a downloaded video (``path`` in the download folder), the ``n``th from
    across it, as a job's listed videos have (``GET /jobs/{id}/items/{idx}/preview/{n}``), cut
    from the file as it's first asked for; 404 for none, 503 if it couldn't be cut in time (no
    CPU to spare, as downloads run): asked for again. Clients add ``?v=<preview>``."""
    if n >= (count := len(previews.chosen.clip_places)):
        raise HTTPException(422, f"Clip number out of range: a video has {count} clips")
    try:
        if one := await svc.archives.file(path):
            made = await svc.peeks.clip_of(one, _key(path, one), n)
        else:
            made = await svc.peeks.clip(path, n)
    except TimeoutError:
        raise HTTPException(503, "Could not cut this clip: try again later") from None
    if not made:
        raise HTTPException(404, "Clip not found")
    return await kept(made, svc, "video/mp4")


@router.head("/files/{path:path}", include_in_schema=False)  # (its type alone)
@router.get("/files/{path:path}")
async def get_download(path: str, request: Request, svc: Svc, size: Size = None) -> Response:
    """A file of the download folder (``path`` in it, e.g. "site/gallery/1.jpg"), as the
    browser is to show it: as ``/jobs/{id}/items/{idx}/file`` serves a job's (415 for a file
    browsers don't show; its ``size``), but never kept (a file that changes is seen as it is
    now; one a download is writing: ``no-store``). A partial file that's whole by now ("x.mp4",
    no longer "x.mp4.part") is found by its old name too: it may be playing."""
    base = svc.settings.download_dir.resolve()
    for at in dict.fromkeys((path, path.removesuffix(".part"))):
        coming = await svc.manager.files.coming(at)  # (before it's opened: if not, it's whole)
        if found := await asyncio.to_thread(browse.opened, base, at):
            cache = "no-store" if coming else "private, no-cache"
            return await shown(*found, PurePosixPath(at).name, cache, request, size, coming)
        if one := await svc.archives.file(at):
            return await inside(one, request)
    raise HTTPException(404, "File not found")


@router.get("/about/{path:path}")
async def get_download_about(path: str, svc: Svc) -> dict[str, Any]:
    """What's known of a downloaded picture (``path`` in the download folder), as ``GET
    /jobs/{id}/items/{idx}/about`` says: its ``width`` and ``height``, and from its EXIF
    ``taken``, ``camera``, ``lens``, ``aperture``, ``shutter``, ``iso`` and ``place``. Empty
    where nothing is known; 404 if the file isn't there."""
    base = svc.settings.download_dir.resolve()
    if found := await asyncio.to_thread(browse.opened, base, path):
        fd, info = found
        try:
            return await asyncio.to_thread(about.look_fd, fd, info.st_size)
        finally:
            os.close(fd)
    if one := await svc.archives.file(path):
        if one.kind != "image":
            return {}
        fd = None
        with contextlib.suppress(OSError, TimeoutError):
            fd = await one.whole()
        if fd is None:
            return {}
        try:
            return await asyncio.to_thread(about.look_fd, fd, one.one.size)
        finally:
            os.close(fd)
    raise HTTPException(404, "File not found")


@router.delete("/files/{path:path}")
async def delete_download(path: str, svc: Svc, partial: bool = False) -> dict[str, Any]:
    """Move a file or folder of the download folder (``path`` in it, e.g. "site/gallery") to the
    trash: an entry of its own there (as ``GET /trash`` lists them), till it's put back
    (``POST /trash/{id}/restore``) or purged. A link is moved itself, never
    what it points to. What's downloaded alone: a job's downloaded files in it are no longer
    downloaded, nor chosen (``trashed``); what the tools are still writing, or working on (their
    partial files, which the folder's listing hides, and a file a running download is writing),
    stays where it is, with the folders on its way, and their downloads go on, nothing of them
    unchosen (409 if that's all there is of it). Where their partial files are shown
    (``partial``), and for one of those deleted by itself, only those still being written stay
    (``"writing"``, as ``GET /files`` says): the others are left over, and go. 409 for what's
    on another drive than the trash (a folder mounted in the downloads), or holds one."""
    entry = await svc.trash.delete(path, whole=False, partial=partial)
    svc.totals.changed()
    return entry


@router.post("/files/delete")
async def delete_downloads(body: PathsIn, svc: Svc) -> dict[str, Any]:
    """Move files and folders of the download folder to the trash, each as
    ``DELETE /files/{path}`` moves one (``partial`` as it takes it): ``moved``, their entries
    there (as it answers), and ``failed``, those that weren't (``path``, ``status``, ``error``:
    why)."""
    moved: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    paths = dict.fromkeys(body.paths)
    for path in paths:
        if ids.whose(path) in paths:
            continue  # (an archive's ID: it goes with it)
        try:
            moved.append(await svc.trash.delete(path, whole=False, partial=body.partial))
        except UserError as exc:
            failed.append({"path": path, "status": exc.status, "error": str(exc)})
    if moved:
        svc.totals.changed()
    return {"moved": moved, "failed": failed}
