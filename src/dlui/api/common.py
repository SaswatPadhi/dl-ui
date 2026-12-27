"""What the API's parts share: a route whose JSON is Unicode text, the services, links as they're
given, and files as they're sent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute

from dlui import safefs
from dlui.disk import browse
from dlui.services import Services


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
        raise HTTPException(404, "Not there anymore") from None
    return Opened(
        fd, info, media_type=media_type, headers={"Cache-Control": "private, max-age=604800"}
    )


# How big a file still being written was as it was opened (``shown``)
Size = Annotated[int | None, Query(ge=1)]


async def shown(
    fd: int, info: os.stat_result, name: str, cache: str, request: Request, size: int | None = None
) -> FileResponse:
    """A file opened already (``fd``, which this closes, sent or not), as the browser is to show
    it (see browse.media_type: an SVG as a picture only where it's one), or 415. Opened by
    itself (its address in a tab), it's a page of no site's (see browse.policy). With a ``size``,
    as it was with so many bytes, however many it has by now: a player asks for a part at a time,
    and gives up on a file that's another size from one to the next (409 if it isn't that big)."""
    if size is not None:
        if size > info.st_size:
            os.close(fd)
            raise HTTPException(409, "This file isn't what it was")
        info = os.stat_result((*info[:6], size, 0, 0, 0))  # (its tag, by its time, the same too)
    dest = request.headers.get("sec-fetch-dest")
    try:
        kind = await asyncio.to_thread(browse.media_type, name, fd, dest)
    except BaseException:
        os.close(fd)
        raise
    if not kind:
        os.close(fd)
        raise HTTPException(415, "This file can't be shown here")
    return Opened(
        fd,
        info,
        media_type=kind,
        filename=name,
        content_disposition_type="inline",
        headers={
            "Content-Type": kind,  # (as it is: no charset of Starlette's added)
            "Cache-Control": cache,
            "Content-Security-Policy": browse.policy(kind),
            "X-Content-Type-Options": "nosniff",
            "Vary": "Sec-Fetch-Dest",  # (an SVG: a picture only as one)
            # A page, sent as its text: the viewer shows it as it looks (viewer.js: page())
            **({"X-Page": "1"} if browse.kind(name) == "page" else {}),
        },
    )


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
