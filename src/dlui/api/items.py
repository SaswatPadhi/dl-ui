"""A job's files, as its tool listed them: which to download, their pictures and clips, opened once
they're on disk, and sent to the trash."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from dlui import safefs
from dlui.api.common import MOST_AT_ONCE, Route, Size, Svc, Unpacked, kept, shown, wanted
from dlui.disk import browse
from dlui.downloaders import Downloader, Item
from dlui.errors import JobError
from dlui.media import previews, unpack
from dlui.media.previews import MOST_CLIPS, preview_id
from dlui.media.thumbs import thumb_id
from dlui.queue.dupes.prints import key_of
from dlui.queue.pictures import pictured
from dlui.queue.streams import streamed
from dlui.services import Services

router = APIRouter(route_class=Route)

# A listed file's index: as SQLite can hold it (a bigger one would fail there: a 500)
Index = Annotated[int, Field(ge=0, lt=2**31)]
IndexParam = Annotated[int, PathParam(ge=0, lt=2**31)]


class ItemsIn(BaseModel):
    items: list[Index] = Field(min_length=1, max_length=MOST_AT_ONCE)  # listed files' indexes


class SelectionIn(BaseModel):
    selected: list[Index] = Field(max_length=1_000_000)  # indexes of the items to download
    # How many files the choice was made from: those after them (found meanwhile, while the
    # files are being listed) are chosen if all of those are.
    seen: int | None = Field(default=None, ge=0)


@router.get("/jobs/{job_id}/folder")
async def get_job_folder(job_id: str, svc: Svc) -> dict[str, str]:
    """The download folder holding a job's downloaded files ("" for the top)."""
    folder = await svc.manager.files.folder(job_id)
    if folder is None:
        raise HTTPException(404, "No downloaded files yet")
    return {"path": folder}


@router.get("/jobs/{job_id}/items")
async def get_items(job_id: str, svc: Svc, check: bool = False) -> list[dict[str, Any]]:
    """The job's listed files, to choose which to download. ``thumb`` names the
    file's picture, if it has one (one fetched before, else a downloaded picture's or video's
    own, made from the file, else its site's), and ``pictured`` says whether it's there already;
    ``preview`` names its clips, if it may be a video (see below), and ``clips`` which
    of them are cut already. ``thumb`` and ``preview`` are null once dl-ui has found
    there's none (a picture it gave up on, a file its tool finds no video in); ``thumb`` is
    null too for a file not downloaded whose site has no smaller picture of it (tools'
    ``whole``), unless Settings has full images fetched. A running
    job's ``stats.downloading`` holds the ``key`` of the file it is on. ``check``: first,
    files marked downloaded that are no longer on disk aren't (nor chosen), as dl-ui finds them
    by itself as they're deleted (``deleted``: its file was deleted, other than to the trash,
    or purged from it; not downloaded, nor chosen: chosen again, it's downloaded again).
    ``trashed``: its file is in the trash (not downloaded, nor chosen: chosen again, it's put
    back). ``dupes``: how many copies of it there are, itself among them, and how many of those
    are downloaded (``queue.dupes``); null if it has none. ``archive``: true, of one that opens
    (``GET /files``)."""
    if check:
        await svc.manager.files.check(job_id)
    seen = await seen_of(svc, job_id)
    return [shown_item(job_id, item, seen, svc) for item in await svc.manager.items(job_id)]


@dataclass(frozen=True)
class Seen:
    """What there is of a job's files' pictures and clips, as their window shows them."""

    tool: Downloader | None
    pictures: set[str]  # kept: their names
    clips: set[str]
    trashed: set[int]
    count: int  # each video's clips, as Settings has them
    options: Mapping[str, Any]  # the job's, its own over its config files' (``JobManager.options``)


async def seen_of(svc: Services, job_id: str) -> Seen:
    """What there is of a job's files' pictures and clips (404 for a job that isn't there)."""
    job = await svc.manager.get_job(job_id)
    tool = svc.registry.find(job.tool)
    return Seen(
        tool,
        await asyncio.to_thread(svc.manager.pictures.kept, job_id, "thumbs"),
        await asyncio.to_thread(svc.manager.pictures.kept, job_id, "previews"),
        await svc.trash.trashed(job_id),
        len(previews.chosen.clip_places),
        svc.manager.options(job) if tool else {},
    )


_UNSAID = ("url", "data", "path", "via", "width", "height", "ext")  # (width, height: only if
# known; ext: as ``listed_as`` says, below)


def shown_item(job_id: str, item: Item, seen: Seen, svc: Services) -> dict[str, Any]:
    """A job's file, as its window shows it (``GET /jobs/{id}/items``)."""
    tool, pictures, clips = seen.tool, seen.pictures, seen.clips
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
    elif tool and not previews.chosen.full_images and tool.whole(item):
        thumb = None
    elif remote:
        thumb = remote if f"{remote}.none" not in pictures else None
    else:
        thumb = video if video and not spared and f"{video}.none" not in pictures else None
    preview = preview_id(item) if tool and tool.previews(item) and not spared else None
    if f"{preview}{previews.NO_CLIPS}" in clips and not item.done:  # (else from its file)
        preview = None
    cut = [n for n in range(seen.count) if f"{preview}-{n}.mp4" in clips] if preview else []
    listed = tool.listed_as(item, seen.options) if tool else None  # (a title, not a file's name)
    # Not for a video whose clips found no video track, or no support for partial requests
    stream = tool and streamed(tool, item) and f"{preview_id(item)}{previews.NO_CLIPS}" not in clips
    return (
        {k: v for k, v in asdict(item).items() if k not in _UNSAID}
        | {"thumb": thumb, "pictured": bool(thumb) and f"{thumb}.webp" in pictures}
        | {"preview": preview, "clips": cut, "trashed": item.idx in seen.trashed}
        | {"dupes": svc.manager.copies.counts(key_of(job_id, item))}
        | ({"archive": True} if unpack.is_archive(item.name) and not video else {})
        | ({"width": item.width, "height": item.height} if item.width and not item.done else {})
        | ({"kind": listed[0], "ext": listed[1]} if listed else {})
        | ({"stream": True} if stream else {})
    )


@router.put("/jobs/{job_id}/items")
async def select_items(job_id: str, body: SelectionIn, svc: Svc) -> dict[str, Any]:
    """Choose which listed files to download. Those in the trash that are chosen are put back
    (downloaded again, as they were); those no longer there, downloaded again."""
    await svc.manager.get_job(job_id)  # (404 first)
    await svc.trash.bring_back(job_id, set(body.selected))
    return svc.manager.job_api(
        await svc.manager.choosing.select(job_id, set(body.selected), body.seen)
    )


@router.post("/jobs/{job_id}/items/choose")
async def choose_again(job_id: str, body: ItemsIn, svc: Svc) -> dict[str, Any]:
    """Choose a job's files again (``items``: a folder's that were, put back from the trash),
    the job as it is: a finished one isn't re-opened, as ``PUT /jobs/{id}/items`` re-opens it;
    a running one gets them once it's done with those it's on."""
    return svc.manager.job_api(await svc.manager.choosing.rechoose(job_id, body.items))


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


@router.get("/jobs/{job_id}/items/{idx}/thumb")
async def get_thumb(job_id: str, idx: IndexParam, svc: Svc) -> FileResponse:
    """A listed file's picture. Clients add ``?v=<thumb>``: it changes with the picture."""
    return await kept(await svc.manager.pictures.thumbnail(job_id, idx), svc, "image/webp")


@router.get("/jobs/{job_id}/items/{idx}/about")
async def get_about(job_id: str, idx: IndexParam, svc: Svc) -> dict[str, Any]:
    """What's known of a listed file past its listing, for its window. Of a picture: ``width``
    and ``height`` (as it's shown, turned as it says), and from its EXIF ``taken`` (as its
    camera's clock said: "2026-07-01T10:29:00"), ``camera``, ``lens``, ``aperture`` (its
    f-number), ``shutter`` (in seconds), ``iso`` and ``place`` ([latitude, longitude]), those it
    says: looked at as its picture is fetched from its site (its first 64 KB, and a part further
    on where those say), else now, before anything else of its job's pictures and clips. Of a
    video: its ``width`` and ``height``, as its site says of the version that's downloaded (which
    its clips may not be cut from: yt-dlp's), else found as its clips are cut, or now. If its link
    has expired, once its job's files are listed again. Empty where nothing is known, or can be
    (its server sends nothing but all of a file, say)."""
    return await svc.manager.pictures.known(job_id, idx)


@router.get("/jobs/{job_id}/items/{idx}/inside")
async def get_inside(
    job_id: str, idx: IndexParam, svc: Svc, path: str = "", search: str = ""
) -> dict[str, Any]:
    """What's in a listed archive that isn't downloaded (any of its volumes: the same archive), as
    ``GET /files`` lists one in the download folder: a folder of it (``path``; "", its top), or
    what's found in it and below (``search``): ``path``, ``entries``, ``more``, and ``archive``,
    what the page is told of it: its ``name`` (its first volume's), whether its list is ``cut``
    (some of its files aren't listed: a RAR 5's whose quick open block copies its big files'
    alone), its ``more`` (more files than are listed), and which volume after its last is
    ``missing``. Its list comes from its site the first time (its start and end, then what those
    say it's in, as Settings' File ends fetches a file's end, up to its Max; MEGA's only with its
    switch), and is kept; if its link has expired, once its job's files are listed again. 422 if
    it can't be opened (``detail``: why: "a tar has no list of its files"), 404 if there's no such
    folder in it."""
    return await svc.manager.insides.listing(job_id, idx, path, search)


@router.get("/jobs/{job_id}/items/{idx}/preview/{n}")
async def get_preview(
    job_id: str, idx: IndexParam, n: Annotated[int, PathParam(ge=0, lt=MOST_CLIPS)], svc: Svc
) -> FileResponse:
    """A short clip of a listed video, the ``n``th from across it (as many as Settings has a
    video's clips), cut as it's first asked for (through the job's proxy): played one after
    another, they preview the video. A short video has one; 404 for none. Clients add
    ``?v=<preview>``: it changes with the file, and with Settings' clips."""
    if n >= (count := len(previews.chosen.clip_places)):
        raise HTTPException(422, f"Clip number out of range: a video has {count} clips")
    return await kept(await svc.manager.pictures.preview(job_id, idx, n), svc, "video/mp4")


@router.post("/jobs/{job_id}/items/{idx}/stream")
async def find_stream(job_id: str, idx: IndexParam, svc: Svc) -> dict[str, str]:
    """Look up a listed video that is not downloaded, to stream it from its site (``GET``,
    below). The video is found through the job's proxy (yt-dlp extracts it) and its server is
    asked for its size; the result is cached. Returns its file extension (``ext``, "" if
    unknown) and the Content-Type it is sent with (``type``). 409 with the reason if it cannot
    be streamed ("Cannot stream: the site serves video and audio separately"); 404 if the file
    is not a video that can be streamed (downloaded, or a file host's)."""
    stream = (await svc.manager.streams.found(job_id, idx)).stream
    return {"ext": stream.ext, "type": stream.type}


@router.get("/jobs/{job_id}/items/{idx}/stream")
async def get_stream(job_id: str, idx: IndexParam, request: Request, svc: Svc) -> Response:
    """Stream a listed video that is not downloaded from its site, in the byte ranges a player
    requests (``Range``, to seek), through the job's proxy, as for clips (MEGA files are
    decrypted). The video is looked up first if needed, as by ``POST`` (409 and 404 as there).
    502 with the reason if its server does not send it."""
    asked, part, body = await svc.manager.streams.opened(
        job_id, idx, lambda size: wanted(request, size, "")
    )
    size = asked.stream.media.size or 0
    begin, stop = part or (0, size)
    headers = {
        "Content-Type": asked.stream.type,
        "Content-Length": str(stop - begin),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        # As for a downloaded file: the site's bytes never run as a page on dl-ui's origin
        "Content-Security-Policy": browse.policy(asked.stream.type),
        "X-Content-Type-Options": "nosniff",
        **({"Content-Range": f"bytes {begin}-{stop - 1}/{size}"} if part else {}),
    }
    return Unpacked(body, 206 if part else 200, headers)


@router.head("/jobs/{job_id}/items/{idx}/file", include_in_schema=False)  # (its type alone)
@router.get("/jobs/{job_id}/items/{idx}/file")
async def get_file(
    job_id: str, idx: IndexParam, request: Request, svc: Svc, size: Size = None
) -> FileResponse:
    """A downloaded file, to play or view as the browser shows it: a picture, a video or music,
    a PDF, or text (a page's, as its text), as it is (in parts as they're asked for: seeking a
    video), each browser showing what it can; 415 for other files. Its ``Content-Type`` says
    which it is (a ``HEAD`` asks that alone). The file a running job is on now, as far as it
    has it (its tool's partial file, where it can say: gallery-dl's, yt-dlp's, megatools'), as
    what it's to be, never kept (``no-store``: it grows). With a ``size``, a file as it was with
    so many bytes, to play one that grows (``shown``)."""
    try:
        path = await svc.manager.files.downloaded(job_id, idx)
        name, cache, coming = path.name, "private, max-age=600", None
    except JobError:
        if not (partial := await svc.manager.files.downloading(job_id, idx)):
            raise
        (path, name, coming), cache = partial, "no-store"
    try:  # (in the downloads alone, whatever a link on its way points to by now)
        fd, info, _ = await asyncio.to_thread(safefs.served, path, svc.settings.download_dir)
    except FileNotFoundError:
        raise HTTPException(404, "This file no longer exists") from None
    return await shown(fd, info, name, cache, request, size, coming)


@router.get("/jobs/{job_id}/items/{idx}/path")
async def get_file_path(job_id: str, idx: IndexParam, svc: Svc) -> dict[str, str]:
    """Where a downloaded file is in the download folder, or one being downloaded is to be: an
    archive's looked into there (``GET /files?path=``)."""
    return {"path": await svc.manager.files.place(job_id, idx)}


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
