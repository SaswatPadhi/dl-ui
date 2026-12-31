"""What the API's parts share: a route whose JSON is Unicode text, the services, links as they're
given, and files as they're sent."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Callable, Coroutine
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.routing import APIRoute

from dlui import safefs
from dlui.disk import browse
from dlui.disk.archives import Inside
from dlui.media.unpack import Source, Unreadable
from dlui.queue.ends import Coming
from dlui.services import Services

log = logging.getLogger(__name__)


def _unicode(value: Any) -> bool:
    """Whether every text in a JSON value (its keys too) is Unicode: Python's json reads a
    lone surrogate (``"\\ud800"``), which nothing can write (the database, a log, a page)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode()
            except UnicodeEncodeError:
                return False
        elif isinstance(item, dict):
            stack += [*item, *item.values()]
        elif isinstance(item, list):
            stack += item
    return True


class _Unicode(Request):
    """A request whose JSON body must be Unicode text (else it's turned down, 422, as JSON that
    doesn't parse is), rather than fail wherever it's written (a 500)."""

    async def json(self) -> Any:
        if not hasattr(self, "_json"):
            body = await self.body()
            value = json.loads(body)
            if not _unicode(value):
                text = body.decode(errors="replace")
                raise json.JSONDecodeError("a lone surrogate, which isn't Unicode", text, 0)
            self._json = value
        return self._json


class Route(APIRoute):
    """A route of the API's: a request's JSON is Unicode text (``_Unicode``). Each part's router
    names it: one that's included in another keeps its own."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            return await handler(_Unicode(request.scope, request.receive))

        return route


def services(request: Request) -> Services:
    return request.app.state.services


Svc = Annotated[Services, Depends(services)]

MAX_URLS = 500  # links in one request
MOST_AT_ONCE = 100_000  # files, folders or trash entries in one request

# A link without its scheme, as the page takes one too (links.js): a host and a path
# ("example.com/page", "192.168.1.5:8080/files/"), or a host beginning with www.
_HOST = (
    r"(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z](?:[a-z0-9-]*[a-z0-9])?"
    r"|(?:\d{1,3}\.){3}\d{1,3}|localhost)(?::\d{1,5})?"
)
_BARE = re.compile(rf"{_HOST}/\S*|www\.{_HOST}(?:[/?#]\S*)?", re.IGNORECASE)
_LOCAL = re.compile(r"(?:(?:\d{1,3}\.){3}\d{1,3}|localhost)(?:[:/?#]|$)", re.IGNORECASE)


def with_scheme(text: str) -> str:
    """A link without its scheme with one: https://, but http:// for an IP address or localhost (a
    server at home, most likely); anything else as it is. One with spaces (a file's name) goes by
    what's before them."""
    if _BARE.fullmatch(text.split(" ", 1)[0]):
        return ("http://" if _LOCAL.match(text) else "https://") + text
    return text


def is_link(url: str) -> bool:
    """Whether ``url`` is a link dl-ui takes: a web (http, https) or an FTP (ftp, ftps) one."""
    try:
        parts = urlsplit(url)
        return parts.scheme.lower() in ("http", "https", "ftp", "ftps") and bool(parts.hostname)
    except ValueError:  # e.g. "https://[x": not one
        return False


def list_cookies(svc: Services) -> list[str]:
    try:
        files = svc.settings.cookies_dir.iterdir()
        return sorted(p.name for p in files if p.suffix == ".txt" and not p.name.startswith("."))
    except OSError:
        return []


class Opened(FileResponse):
    """A file dl-ui opened already, sent from its descriptor, whatever its path is by then
    (the tools write the downloads: a folder on its way could be a link by now); closed once
    it's sent, or not. A MiB at a time: Starlette's 64 KiB took dl-ui 3.2 s of CPU per GiB
    sent, this 0.55 s (a video played, say; a read of its own each, in a thread)."""

    chunk_size = 1 << 20

    def __init__(self, fd: int, info: os.stat_result, **kwargs: Any) -> None:
        self.fd: int | None = fd
        super().__init__(f"/proc/self/fd/{fd}", stat_result=info, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        asked = any(name == b"range" for name, _ in scope["headers"])
        try:
            if self.stat_result is not None and not self.stat_result.st_size:  # (all of it: none,
                headers = [(k, v) for k, v in scope["headers"] if k != b"range"]  # not a 416)
                scope = {**scope, "headers": headers}
            elif not asked:  # (as far as it went as it was opened: it may be growing)
                scope = {**scope, "headers": [*scope["headers"], (b"range", b"bytes=0-")]}
                send = self._as_a_whole(send)
            await super().__call__(scope, receive, send)
        finally:
            self.close()

    @staticmethod
    def _as_a_whole(send: Any) -> Any:
        """What answers a request for a part, from its start to its end, as one for all of it."""

        async def whole(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start" and message["status"] == 206:
                headers = [(k, v) for k, v in message["headers"] if k != b"content-range"]
                message = {**message, "status": 200, "headers": headers}
            await send(message)

        return whole

    def close(self) -> None:
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)

    def __del__(self) -> None:
        self.close()


async def kept(path: Path, svc: Services, media_type: str) -> Opened:
    """One of dl-ui's own files in the downloads (``.dl-ui``: a picture, a clip), opened never
    through a link (a tool could have put one there), and sent as it is."""
    try:
        fd, info, _ = await asyncio.to_thread(
            safefs.served, path, svc.settings.download_dir, safefs.STRICT
        )
    except FileNotFoundError:
        raise HTTPException(404, "File no longer exists") from None
    return Opened(
        fd, info, media_type=media_type, headers={"Cache-Control": "private, max-age=604800"}
    )


class AsItComes(Opened):
    """A file still being downloaded whose end is there already (``tail``: from where in it, and
    what that's kept in, opened), sent as the whole it's to be (``info``'s size): what has come of
    it, then more as it comes; cut short if its download stops meanwhile. A part from further on
    than it has come is a 409: a player that jumped there is told so at once."""

    def __init__(
        self,
        fd: int,
        info: os.stat_result,
        tail: tuple[int, int],
        coming: Coming,
        request: Request,
        **kwargs: Any,
    ) -> None:
        self.start, self.tail = tail
        self.coming, self.total = coming, info.st_size
        super().__init__(fd, info, **kwargs)
        try:
            self.part = wanted(request, self.total, self.headers["etag"])
            if self.part and os.fstat(fd).st_size < self.part[0] < self.start:
                raise HTTPException(409, "Not downloaded yet")
        except HTTPException:
            self.close()
            raise

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        begin, stop = self.part or (0, self.total)
        headers = {**self.headers, "content-length": str(stop - begin)}
        if self.part:
            headers["content-range"] = f"bytes {begin}-{stop - 1}/{self.total}"
        status = 206 if self.part else 200
        try:
            if scope["method"] == "HEAD":
                await Response(None, status, headers)(scope, receive, send)
            else:
                await Unpacked(self._pieces(begin, stop), status, headers)(scope, receive, send)
        finally:
            self.close()

    async def _pieces(self, begin: int, stop: int) -> AsyncGenerator[bytes]:
        while begin < stop:
            more = self.coming.more()  # (before it's read: what comes after that sets it)
            fd, at = (self.fd, begin) if begin < self.start else (self.tail, begin - self.start)
            piece = await asyncio.to_thread(os.pread, fd, min(self.chunk_size, stop - begin), at)
            if piece:
                yield piece
                begin += len(piece)
            elif more:
                await more.wait()
            else:
                break

    def close(self) -> None:
        super().close()
        if self.tail is not None:
            tail, self.tail = self.tail, None
            os.close(tail)


# How big a file still being written was as it was opened, or is to be (``shown``)
Size = Annotated[int | None, Query(ge=1)]


async def shown(
    fd: int,
    info: os.stat_result,
    name: str,
    cache: str,
    request: Request,
    size: int | None = None,
    coming: Coming | None = None,
) -> Opened:
    """A file opened already (``fd``, which this closes, sent or not), as the browser is to show
    it (see browse.media_type: an SVG as a picture only where it's one), or 415. Opened by
    itself (its address in a tab), it's a page of no site's (see browse.policy). With a ``size``,
    as it was with so many bytes, however many it has by now: a player asks for a part at a time,
    and gives up on a file that's another size from one to the next (409 if it isn't that big).
    A video or music still being downloaded (``coming``) that has its end already says how big
    it's to be (``X-Whole``, to a ``HEAD``; ``X-End: needed``: it doesn't play without that end):
    with that ``size``, it's sent as it comes."""
    dest = request.headers.get("sec-fetch-dest")
    more, tail = {}, None
    try:
        if not (kind := await asyncio.to_thread(browse.media_type, name, fd, dest)):
            raise HTTPException(415, "This file cannot be previewed here")
        if size is not None:
            if size > info.st_size:
                tail = coming and await asyncio.to_thread(coming.tail, size)
                if not tail and size > os.fstat(fd).st_size:  # (it may be whole by now)
                    raise HTTPException(409, "This file has changed")
            info = os.stat_result((*info[:6], size, 0, 0, 0))  # (its tag, by its time: the same)
        elif coming and request.method == "HEAD" and kind.startswith(("video/", "audio/")):
            if end := await coming.opened(fd):
                more = {"X-Whole": str(end.total), **({"X-End": "needed"} if end.needed else {})}
            info = os.fstat(fd)  # (more of it may have come meanwhile)
    except BaseException:
        os.close(fd)
        raise
    about: dict[str, Any] = {
        "media_type": kind,
        "filename": name,
        "content_disposition_type": "inline",
        "headers": {**_shown_as(name, kind), "Cache-Control": cache, **more},
    }
    if coming and tail:
        return AsItComes(fd, info, tail, coming, request, **about)
    return Opened(fd, info, **about)


def _shown_as(name: str, kind: str) -> dict[str, str]:
    """What's said of a file a browser shows, called ``name``, as ``kind``."""
    return {
        "Content-Type": kind,  # (as it is: no charset of Starlette's added)
        "Content-Security-Policy": browse.policy(kind),
        "X-Content-Type-Options": "nosniff",
        "Vary": "Sec-Fetch-Dest",  # (an SVG: a picture only as one)
        # A page, sent as its text: the viewer shows it as it looks (viewer.js: page())
        **({"X-Page": "1"} if browse.kind(name) == "page" else {}),
    }


class Cut(Exception):
    """A file in an archive that ended before it should have."""


class Unpacked(StreamingResponse):
    """A file sent as it is read (a file in an archive, or a video streamed from its site). The
    body is closed when the response ends, so that whatever produces it stops."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async with contextlib.aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


async def _said(
    source: Source, start: bytes, begin: int, stop: int, name: str
) -> AsyncGenerator[bytes]:
    """A part of a file in an archive, its ``start`` read already: as many bytes as it's said to
    have, or a Cut."""
    if piece := start[begin:stop]:
        yield piece
        begin += len(piece)
    try:
        async with contextlib.aclosing(source.read(begin, stop)) as pieces:
            async for piece in pieces:
                yield piece
                begin += len(piece)
    except (OSError, Unreadable) as exc:
        log.warning("%s was cut short: %s", name, exc)
        raise Cut from None
    if begin < stop:
        log.warning("%s was cut short: the archive is damaged or incomplete", name)
        raise Cut


_WANTED = re.compile(r"bytes=(\d*)-(\d*)", re.I)


def wanted(request: Request, size: int, tag: str) -> tuple[int, int] | None:
    """The part of a file asked for (``Range``: from, up to), None if it's all of it; of another
    file by now (``If-Range``), all of it. A 416 if there's nothing there."""
    found = _WANTED.fullmatch(request.headers.get("range", "").strip())
    if not found or not any(found.groups()) or not size:
        return None
    if (of := request.headers.get("if-range")) and of != tag:
        return None
    if not found[1]:
        start, stop = max(0, size - int(found[2])), size
    else:
        start, stop = int(found[1]), min(size, int(found[2]) + 1 if found[2] else size)
    if start >= stop:
        raise HTTPException(
            416, "Requested range is empty", headers={"Content-Range": f"bytes */{size}"}
        )
    return start, stop


async def inside(one: Inside, request: Request) -> Response:
    """A file in an archive, as ``shown`` answers one of the disk's: all of it, or the part asked
    for; nothing (a 304) where the browser has it as it is."""
    headers = {"ETag": one.tag, "Cache-Control": "private, no-cache"}
    if names_tag(request.headers.get("if-none-match"), one.tag):
        return Response(status_code=304, headers=headers)
    dest = request.headers.get("sec-fetch-dest")
    source, start = await one.source(), b""
    if browse.needs_start(one.name, dest):
        try:
            async for piece in _said(source, b"", 0, min(source.size, browse.TEXT_HEAD), one.rel):
                start += piece
        except Cut as exc:
            raise HTTPException(422, "This archive is damaged") from exc
    if not (kind := browse.media_type(one.name, lambda: start, dest)):
        raise HTTPException(415, "This file cannot be previewed here")
    part = wanted(request, source.size, one.tag)
    begin, stop = part or (0, source.size)
    headers |= {
        **_shown_as(one.name, kind),
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(one.name, safe='')}",
        "Content-Length": str(stop - begin),
        "Accept-Ranges": "bytes",
        **({"Content-Range": f"bytes {begin}-{stop - 1}/{source.size}"} if part else {}),
    }
    if request.method == "HEAD":
        return Response(headers=headers)
    pieces = _said(source, start, begin, stop, one.rel)
    return Unpacked(pieces, 206 if part else 200, headers)


def names_tag(header: str | None, tag: str) -> bool:
    """Whether an If-None-Match names ``tag``: compared weakly, as a reverse proxy that compresses
    the answer makes it weak (``W/"..."``); "*", any."""
    return any(
        named.strip() == "*" or named.strip().removeprefix("W/") == tag
        for named in (header or "").split(",")
    )


class Tagged:
    """An answer as JSON, with its tag (``ETag``): asked again with that tag, 304 while it's the
    same (what a window asks for every second or so)."""

    def __init__(self, answer: Any) -> None:
        # (as FastAPI would, but at once: its encoder goes through each value, of thousands)
        said = json.dumps(answer, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        self.body = said.encode()
        self.tag = f'"{hashlib.blake2b(self.body, digest_size=12).hexdigest()}"'

    def to(self, request: Request) -> Response:
        headers = {"ETag": self.tag, "Cache-Control": "no-store"}
        if names_tag(request.headers.get("if-none-match"), self.tag):
            return Response(status_code=304, headers=headers)
        return Response(self.body, media_type="application/json", headers=headers)
