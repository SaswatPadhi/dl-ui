"""Previews of listed videos: short clips from across each, which the file picker plays
one after another while the pointer rests on the video's picture.

FFmpeg cuts them, small, from the video as the job's tool finds it, or from the file itself
once it's downloaded. FFmpeg goes through ``http://`` proxies only, so it fetches nothing
itself: it reads the video from a relay on 127.0.0.1, which fetches each part FFmpeg asks
for with curl, through the job's proxy profile (MEGA's, encrypted, decrypted as they come).
FFmpeg may only speak HTTP (to the relay), or read the downloaded file, and only plain video
files, not playlists or anything else that points elsewhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import heapq
import logging
import os
import re
import secrets
import shutil
from collections.abc import AsyncIterator
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from Cryptodome.Cipher import AES

from dlui import safefs, sandbox
from dlui.downloaders import Item, Media, RunContext
from dlui.downloaders.base import fetch_args
from dlui.proxies import scrubbed_env

log = logging.getLogger(__name__)

CLIP = 2  # seconds of each clip
AT = (0.1, 0.3, 0.5, 0.7, 0.9)  # where the clips start, through the video
SHORT = 12  # seconds: a shorter video (or one of unknown length) has one clip, from its start
HEIGHT = 480  # pixels, at most: sharp in the file picker's big pictures
FIRST = 24  # the files shown first in each order get their pictures and first clips early
_TIMEOUT = 90  # seconds for a clip
# MEGA's parts are fetched a piece at a time, so as to fetch little more than FFmpeg reads (it
# asks for the rest of a file from where it seeks, and reads a little of it): what MEGA sends
# counts against its transfer quota. Each piece is twice the last, up to _PIECES: a long read
# (a clip of a big video) takes a few requests, not dozens.
_PIECE, _PIECES = 1 << 20, 16 << 20
# FFmpeg speaks only HTTP (to the relay), or reads a downloaded file (file:…), and reads only
# plain video files: nothing that points elsewhere, such as a playlist.
_FORMATS = ["-format_whitelist", "mov,matroska,webm,avi,flv,mpegts,asf,ogg"]
_ONLY = ["-protocol_whitelist", "http,tcp", *_FORMATS]
_HERE = ["-protocol_whitelist", "file", *_FORMATS]
_RANGE = re.compile(r"^range:\s*bytes=(\d+)-(\d*)\s*$", re.I | re.M)
_TOTAL = re.compile(r"^content-range:\s*bytes\s+\d+-\d+/(\d+)", re.I | re.M)
_REFUSED = re.compile(r"returned error: (\d{3})")  # curl's, with --fail
_WHOLE = "the video's server sends all of it, not a part: FFmpeg couldn't seek in it"


class Unseekable(OSError):
    """The video's server sends all of it when asked for a part: it has no clips, for good
    (FFmpeg couldn't seek in it, and it isn't downloaded to find out)."""


def preview_id(item: Item) -> str:
    """The name a file's clips are kept under; it changes with the file, and with the size
    and the places clips are cut at (those cut smaller, or fewer, are cut again)."""
    return hashlib.sha256(f"{HEIGHT} {AT} {item.key}".encode()).hexdigest()[:16]


def starts(duration: float | None) -> list[float]:
    """Where a video's clips start: across it, or at its start if it's short."""
    if not duration or duration < SHORT:
        return [0.0]
    return [round(duration * at, 2) for at in AT]


def _natural(name: str) -> list[tuple[bool, Any]]:
    """A name's sort key, its numbers by value ("2" before "10")."""
    parts = re.split(r"(\d+)", name)
    return [(p.isdigit(), int(p) if p.isdigit() else p.casefold()) for p in parts]


def firsts(items: list[Item], count: int | None = None) -> list[Item]:
    """The files that the file picker shows first (``count``, else FIRST) in any of its
    orders (as listed, or by name, size, date or length, either way round; with downloaded
    and unavailable files or without), so that their pictures and clips are there when it
    opens."""
    count = FIRST if count is None else count
    keys = {
        "idx": lambda i: i.idx,
        "name": lambda i: _natural(i.name),
        "size": lambda i: i.size,
        "date": lambda i: i.date,
        "duration": lambda i: i.duration,
    }
    found: dict[int, Item] = {}
    for shown in (items, [i for i in items if not (i.done or i.gone)]):
        for field, key in keys.items():
            known = [i for i in shown if getattr(i, field) is not None]
            unknown = [i for i in shown if getattr(i, field) is None]  # last, either way round
            for pick in (heapq.nsmallest, heapq.nlargest):  # as sorted, either way round
                for item in (pick(count, known, key=key) + unknown)[:count]:
                    found.setdefault(item.idx, item)
    return list(found.values())


class Relay:
    """Serves FFmpeg remote files on 127.0.0.1: each part as FFmpeg asks for it, fetched
    with curl through the job's proxy profile, while ``serving`` them."""

    def __init__(self) -> None:
        self._files: dict[str, tuple[Media, RunContext]] = {}
        self._failed: dict[str, str] = {}  # why a part FFmpeg asked for didn't come, by token
        self._server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    def stop(self) -> None:
        if self._server:
            self._server.close()

    @contextlib.asynccontextmanager
    async def serving(self, media: Media, ctx: RunContext) -> AsyncIterator[str]:
        """A local URL of ``media`` for FFmpeg, while in the block; its server is asked how
        big it is first (once: ``media.size``). Raises OSError saying what that server
        answered if it turned the relay down, asked that or for a part FFmpeg needed (rather
        than what FFmpeg made of the relay's answer)."""
        if media.size is None:
            media.size = await _size(media, ctx)
        token = secrets.token_urlsafe(16)
        self._files[token] = media, ctx
        try:
            yield f"http://127.0.0.1:{self.port}/{token}"
        except OSError as exc:
            if why := self._failed.get(token):
                raise OSError(why) from exc
            raise
        finally:
            self._files.pop(token, None)
            self._failed.pop(token, None)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        proc = None
        try:
            head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)).decode("latin-1")
            method, target = [*head.split(" ", 2), ""][:2]
            token = target.lstrip("/")
            if method not in ("GET", "HEAD") or token not in self._files:
                return _reply(writer, "404 Not Found")
            media, ctx = self._files[token]
            size = media.size or 0
            wanted = _RANGE.search(head)
            start = int(wanted[1]) if wanted else 0
            end = min(int(wanted[2]), size - 1) if wanted and wanted[2] else size - 1
            if start > end:
                return _reply(writer, "416 Range Not Satisfiable", f"Content-Range: bytes */{size}")
            part = f"Content-Range: bytes {start}-{end}/{size}\r\nContent-Length: {end - start + 1}"
            _reply(writer, "206 Partial Content", part)
            plain = _Decrypted(media.ctr, start) if media.ctr else None
            at, piece = (plain.first if plain else start), _PIECE
            while method == "GET" and at <= end:
                if plain:  # MEGA's: a piece at a time, by its place in the URL, decrypted
                    last, piece = min(at + piece - 1, end), min(2 * piece, _PIECES)
                    proc = await _curl(media, ctx, url=f"{media.url}/{at}-{last}")
                else:
                    proc = await _curl(media, ctx, "-r", f"{at}-{end}")
                came = 0
                while proc.stdout and (chunk := await proc.stdout.read(1 << 16)):
                    came += len(chunk)
                    writer.write(plain(chunk) if plain else chunk)
                    await writer.drain()
                if (code := await proc.wait()) and proc.stderr and token in self._files:
                    self._failed[token] = _why(code, await proc.stderr.read())  # cut short
                    break
                if not (plain and came):  # (a site's part comes at once)
                    break
                at += came  # (MEGA's next piece: from where this one ended, cut short or not)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass  # FFmpeg has what it wanted, or went away (or never said what it wanted)
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            writer.close()


class _Decrypted:
    """A part of a file encrypted with AES-128-CTR (MEGA's: ``key`` and ``nonce``) that FFmpeg
    wants from ``start``, decrypted as it comes: fetched from the start of its block
    (``first``), whose counter is its place, the bytes before ``start`` dropped."""

    def __init__(self, ctr: tuple[bytes, bytes], start: int) -> None:
        key, nonce = ctr
        self.first, self._skip = start - start % 16, start % 16
        self._cipher = AES.new(key, AES.MODE_CTR, nonce=nonce, initial_value=self.first // 16)

    def __call__(self, chunk: bytes) -> bytes:
        plain = self._cipher.decrypt(chunk)
        if self._skip:
            plain, self._skip = plain[self._skip :], max(0, self._skip - len(plain))
        return plain


def _reply(writer: asyncio.StreamWriter, status: str, headers: str = "") -> None:
    extra = f"{headers}\r\nAccept-Ranges: bytes\r\n" if headers else ""
    writer.write(f"HTTP/1.1 {status}\r\n{extra}Connection: close\r\n\r\n".encode())


async def _curl(
    media: Media, ctx: RunContext, *args: str, url: str | None = None
) -> asyncio.subprocess.Process:
    """curl, fetching (part of) ``media`` (at ``url``, if given: a part's own) as the job
    fetches its files: through its proxy, with its cookies, and the headers that the video
    needs."""
    argv = [*fetch_args(ctx), "--fail", *args]
    for name, value in media.headers.items():
        if "\r" not in name + value and "\n" not in name + value:
            argv += ["-H", f"{name}: {value}"]
    cookies = ctx.cookies and ctx.cache_dir and sandbox.Beneath(ctx.cache_dir, ctx.cookies)
    jail = sandbox.Jail(to=ctx.reach, read=(cookies,) if cookies else (), what="a video's fetch")
    return await sandbox.spawn(
        [*argv, "--", url or media.url],
        jail,
        env=scrubbed_env(dict(os.environ)),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )


async def _size(media: Media, ctx: RunContext) -> int:
    """How big the video is, as its server says when asked for a part: its answer's headers
    alone are read, so that a server that sends all of it instead isn't downloaded. Raises
    OSError saying what it answered if it turned that down, or Unseekable if it sends all
    of it (FFmpeg couldn't seek in it)."""
    proc = await _curl(media, ctx, "-r", "0-0", "-I", "-X", "GET")  # (-I: no body)
    out, err = await proc.communicate()
    if proc.returncode:
        raise OSError(_why(proc.returncode, err))
    last = re.split(r"\r?\n\r?\n", out.decode("latin-1").strip())[-1]  # after redirects
    if total := _TOTAL.search(last):
        return int(total[1])
    raise Unseekable(_WHOLE)


def _why(code: int, err: bytes) -> str:
    """Why curl didn't fetch (a part of) a video: what its server answered, if it did."""
    error = err.decode(errors="replace").strip().removeprefix("curl: ")
    if refused := _REFUSED.search(error):
        status = int(refused[1])
        with contextlib.suppress(ValueError):  # (one of its own: no name)
            return f"the video's server answered {status} {HTTPStatus(status).phrase}"
        return f"the video's server answered {status}"
    return f"couldn't fetch the video: {error or f'curl failed ({code})'}"


async def _run(
    name: str, *args: str, url: str, root: Path, output: Path | None = None
) -> tuple[int | None, str, str]:
    """FFmpeg or ffprobe, on the relay's URL (which its jail lets it reach alone) or a
    downloaded file (its jail reaches nothing): its exit code (None: it timed out), what it
    printed, and its errors. It writes ``output`` alone, in dl-ui's own folder in the
    downloads (``root``): its jail's rules are on what dl-ui opens of them, never through a
    link (a downloaded file's, through one that stays in the downloads)."""
    if url.startswith("file:"):
        file = sandbox.Beneath(root, Path(url.removeprefix("file:")), links=True)
        reach, read = frozenset[sandbox.Address](), (file,)
    else:
        where = urlsplit(url)
        reach, read = frozenset({sandbox.address(where.hostname or "", where.port or 0)}), ()
    write = (sandbox.Beneath(root, output.parent),) if output else ()
    jail = sandbox.Jail(to=reach, read=read, write=write, what=f"{name}, for a preview")
    proc = await sandbox.spawn(
        [shutil.which(name) or name, *args],
        jail,
        env=scrubbed_env(dict(os.environ)),  # no proxy: it only reaches the relay
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), _TIMEOUT)
    except TimeoutError:
        return None, "", "timed out"
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return (
        proc.returncode,
        out.decode(errors="replace").strip(),
        err.decode(errors="replace").strip(),
    )


def _only(url: str) -> list[str]:
    """What FFmpeg may read: a downloaded file (``file:…``), or else the relay."""
    return _HERE if url.startswith("file:") else _ONLY


async def length(url: str, root: Path) -> float | None:
    """How long the video at ``url`` (the relay's, or a downloaded file's, in the downloads:
    ``root``) is; None if it doesn't say (a webm streamed out, say). Raises OSError if ffprobe
    couldn't read it (its site refused, say), which may be for now only."""
    args = ["-v", "error", *_only(url), "-show_entries", "format=duration", "-of", "csv=p=0", url]
    code, out, err = await _run("ffprobe", *args, url=url, root=root)
    if code == 0:
        with contextlib.suppress(ValueError):
            return float(out)
        if not err:  # "N/A", and nothing went wrong
            return None
    raise OSError(f"ffprobe couldn't read the video: {err}")


async def frame(url: str, at: float, path: Path, size: int, root: Path) -> bool:
    """Write a picture from ``at`` seconds into the video at ``url`` (a downloaded file's) to
    ``path`` (dl-ui's, in the downloads: ``root``), as PNG, its sides at most ``size``; False
    if there's none (not a video, or nothing there)."""
    fit = f"scale=min({size}\\,iw):min({size}\\,ih):force_original_aspect_ratio=decrease"
    args = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y", *_only(url)]
    args += ["-ss", f"{at:.2f}", "-i", url, "-map", "0:v:0", "-frames:v", "1", "-an", "-sn"]
    args += ["-vf", fit, "-f", "image2", "-c:v", "png", "-progress", "pipe:1", "-nostats"]
    code, out, _ = await _run("ffmpeg", *args, str(path), url=url, root=root, output=path)
    return code == 0 and max(map(int, re.findall(r"^frame=(\d+)", out, re.M)), default=0) > 0


async def cut(url: str, start: float, path: Path, root: Path) -> bool:
    """Cut a clip of the video at ``url`` (the relay's, or a downloaded file's) from ``start``
    seconds into ``path`` (dl-ui's, in the downloads: ``root``): its picture only, at most
    HEIGHT high, in H.264, which every browser plays. False if there's none (from past its
    end). Raises OSError if FFmpeg couldn't (its site refused, say), which may be for now
    only."""
    part = path.with_name(f"{path.stem}-{secrets.token_hex(4)}.part")
    args = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y", *_only(url)]
    args += ["-ss", f"{start:.2f}", "-i", url, "-t", str(CLIP), "-map", "0:v:0", "-an", "-sn"]
    args += ["-vf", f"scale=-2:min({HEIGHT}\\,ih)", "-c:v", "libx264", "-preset", "veryfast"]
    args += ["-crf", "30", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4"]
    args += [
        "-progress",
        "pipe:1",
        "-nostats",
    ]  # how many pictures it wrote: from past its end, none
    code, out, err = await _run("ffmpeg", *args, str(part), url=url, root=root, output=part)
    try:
        if code == 0 and max(map(int, re.findall(r"^frame=(\d+)", out, re.M)), default=0):
            safefs.rename(part, path, root)
            return True
        if code == 0 and not err:  # no pictures, and nothing went wrong: from past its end
            return False
    finally:
        safefs.unlink(part, root)
    raise OSError(f"FFmpeg couldn't cut a clip from {start}s: {err}")
