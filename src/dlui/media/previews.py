"""Previews of listed videos: short clips from across each, which the file picker plays
one after another while the pointer rests on the video's picture.

FFmpeg cuts them, small, from the video as the job's tool finds it, or from the file itself
once it's downloaded. FFmpeg goes through ``http://`` proxies only, so it fetches nothing
itself: it reads the video from a relay on 127.0.0.1, which fetches each part FFmpeg asks
for with curl, through the job's proxy profile (MEGA's, encrypted, decrypted as they come).
What a clip needs is fetched before FFmpeg works on it (``Relay.fetched``).
FFmpeg may only speak HTTP (to the relay), or read the downloaded file, and only plain video
files, not playlists or anything else that points elsewhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import heapq
import json
import logging
import math
import os
import random
import re
import secrets
import shutil
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
from dataclasses import asdict, dataclass, field, replace
from http import HTTPStatus
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from Cryptodome.Cipher import AES

from dlui import alike, safefs
from dlui.downloaders import Item, Media, RunContext
from dlui.downloaders.base import fetch_args, find_binary, header_args, side_args
from dlui.errors import OverQuota
from dlui.jail import sandbox
from dlui.media.ends import Part
from dlui.media.unpack import Source
from dlui.proxies import curl_quoted, redact, scrubbed_env

log = logging.getLogger(__name__)

SHORT = 12  # seconds: a shorter video (or one of unknown length) has one clip, from its start
HEIGHT = 480  # pixels, at most: sharp in the file picker's big pictures
MOST_CLIPS = 8  # a video's clips, at most (Settings' choices; 10 before 3.4)
_TIMEOUT = 90  # seconds for a clip (of a video fetched through the relay: its site may stall)
# Of a downloaded file's: nothing to wait for but the CPU, which FFmpeg has at the lowest priority
# (what downloads leave): more, so that it's seldom started again for want of it, all of what it
# did lost
_TIMEOUT_HERE = 600
# One thread each (decoding, filtering, encoding): no faster for all of them, and far less memory
# (a 4K video's frame: 141 MB rather than 203, on 2 cores; more cores, more threads, more frames)
_ONE_THREAD = ["-threads", "1"]
# MEGA's parts are fetched a piece at a time, so as to fetch little more than FFmpeg reads (it
# asks for the rest of a file from where it seeks, and reads a little of it): what MEGA sends
# counts against its transfer quota. Each piece is twice the last, up to _PIECES: a long read
# (a clip of a big video) takes a few requests, not dozens.
_PIECE, _PIECES = 1 << 20, 16 << 20
# FFmpeg speaks only HTTP (to the relay), or reads a downloaded file (file:…), and reads only
# plain video files: nothing that points elsewhere, such as a playlist.
_FORMATS = ["-format_whitelist", "mov,matroska,webm,avi,flv,mpegts,asf,ogg"]
_ONLY = ["-protocol_whitelist", "http,tcp", *_FORMATS]
_ONLY += ["-reconnect", "1", "-reconnect_delay_max", "0"]  # (the relay's part ends: asks on, once)
_HERE = ["-protocol_whitelist", "file", *_FORMATS]
_RANGE = re.compile(r"^range:\s*bytes=(\d+)-(\d*)\s*$", re.I | re.M)
_TOTAL = re.compile(r"^content-range:\s*bytes\s+\d+-\d+/(\d+)", re.I | re.M)
_FTP_SIZE = re.compile(r"^content-length:\s*(\d+)", re.I | re.M)  # (curl's, of an FTP file's SIZE)
_TYPE = re.compile(r"^content-type:\s*([^;\s]+)", re.I | re.M)
_PART = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)", re.I)  # a part's Content-Range
_TOO_BIG = 63  # (curl's: more than --max-filesize, as its server said)
# What a server answers for a video it doesn't send just now (an error's page, a check's): not a
# video sent whole (Unseekable), which it is for good
_PAGES = ("text/", "application/json", "application/xml", "application/xhtml")
# What a server answers for now alone, whatever link it's asked for: too many requests, a
# timeout, its own trouble (5XX). Other refusals may be its link's, expired (Refused.stale).
_FOR_NOW = (408, 425, 429)
_REFUSED = re.compile(r"returned error: (\d{3})")  # curl's, with --fail
# MEGA's answer over the transfer quota (509) says how long to wait, in seconds: curl says so too,
# on a line of its own after its error (--write-out)
_TIME_LEFT = "x-mega-time-left: "
_SAYS_TIME_LEFT = ["-w", f"%{{stderr}}\n{_TIME_LEFT}%header{{x-mega-time-left}}\n"]
_LEFT = re.compile(rf"^{_TIME_LEFT}(\d*)\s*$", re.M)
_WHOLE = "the video server does not support partial requests, so FFmpeg cannot seek"
_NO_REST = "the video's FTP server does not support REST, so FFmpeg cannot seek"
# A video whose clips are given up on, for good (its tool finds no video in it, or its server
# sends all of it): ``<preview_id>.noclips``, kept with them. An older dl-ui's (``.none``) is
# asked again, as it may have been for a failure for now.
NO_CLIPS = ".noclips"


class Unseekable(OSError):
    """The video's server sends all of it when asked for a part: it has no clips, for good
    (FFmpeg couldn't seek in it, and it isn't downloaded to find out)."""


class Refused(OSError):
    """What the video's server answered when it didn't send (a part of) it: ``status``, or a
    page (200: an error's, a check's). ``stale``: its link may have expired (found again, it
    may lead to the video), unless the answer is one for now alone."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status
        self.stale = stale(status)


def stale(status: int) -> bool:
    """Whether a server's refusal (its ``status``; 200: a page) may be its link's, expired: not
    one for now alone, whatever link it's asked for (too many requests, a timeout, its own
    trouble)."""
    return status < 500 and status not in _FOR_NOW


def spread(count: int) -> tuple[float, ...]:
    """``count`` places across a video, evenly: 5, at 10, 30, 50, 70 and 90% of it."""
    return tuple(round((n + 0.5) / count, 3) for n in range(count))


@dataclass(frozen=True)
class Choice:
    """How previews are fetched, as Settings has it. The first ``prefetch`` files of each of the
    file picker's orders get their pictures before it's opened (none: 0), the others theirs while
    their proxy profile's idle (``queue.idle``), and with
    ``prefetch_clips`` their videos' first clips (of a site that counts what it sends against a
    quota, MEGA's, only with ``prefetch_quota`` too). Each download fetches ``pictures_at_once``
    pictures and cuts ``clips_at_once`` clips at once, as the picker asks for them (first) and
    prefetched, each a while after the last (up to ``sleep`` seconds, at random: ``rest``), so
    that no site is hammered, by prefetching or by scrolling. A video has a clip of
    ``clip_seconds`` from each of ``clip_places``, fractions of it, in order: of a file not
    downloaded from a site with a quota, none at all without ``clips_quota`` (``spared``), nor
    is a frame of it grabbed for a picture, nor anything of it prefetched. An image that its site
    has no smaller picture of has none, unless ``full_images`` has it fetched in full. A file
    still downloading has its end fetched beside it, so that it opens as it downloads
    (``queue.ends``): one of the kinds chosen (``ends_videos``, ``ends_audio``,
    ``ends_archives``), as much as its format needs, ``ends_most`` MB at most; of a site with a
    quota, only with ``ends_quota`` too."""

    prefetch: int = 24
    pictures_at_once: int = 4
    full_images: bool = False
    prefetch_clips: bool = True
    prefetch_quota: bool = False  # (MEGA's: what it sends counts against its transfer quota)
    clips_at_once: int = 2
    clips_quota: bool = True  # (MEGA's too, of files not downloaded)
    clip_seconds: int = 2
    clip_places: tuple[float, ...] = field(default_factory=lambda: spread(5))
    sleep: float = 0.5
    ends_most: int = 5
    ends_videos: bool = True
    ends_audio: bool = True
    ends_archives: bool = True
    ends_quota: bool = False  # (MEGA's, as its clips: apart from them)

    def __post_init__(self) -> None:
        """Raises ValueError if it isn't one Settings offers."""
        if not 0 <= self.prefetch <= 500:
            raise ValueError("Prefetch must be 0 to 500 files per sort order")
        if not (1 <= self.pictures_at_once <= 16 and 1 <= self.clips_at_once <= 8):
            raise ValueError("Load at once: 1 to 16 images and 1 to 8 videos")
        if not 1 <= self.clip_seconds <= 10:
            raise ValueError("Clip length must be 1 to 10 seconds")
        places = self.clip_places
        if not 1 <= len(places) <= MOST_CLIPS:
            raise ValueError(f"Number of clips must be 1 to {MOST_CLIPS}")
        if not all(math.isfinite(at) and 0 <= at < 1 for at in places):
            raise ValueError("Clip positions must be from 0 to under 1")
        if list(places) != sorted(set(places)):
            raise ValueError("Clip positions must be in ascending order, without repeats")
        if not (math.isfinite(self.sleep) and 0 <= self.sleep <= 10):
            raise ValueError("Request delay must be 0 to 10 seconds")
        if not 1 <= self.ends_most <= 50:
            raise ValueError("File ends must be 1 to 50 MB")

    @property
    def clips_ahead(self) -> bool:
        """Whether clips are cut before they're asked for."""
        return self.prefetch > 0 and self.prefetch_clips

    def public(self) -> dict[str, Any]:
        return asdict(self) | {"clip_places": list(self.clip_places)}

    def changed(self, changes: dict[str, Any]) -> Choice:
        """This, as ``changes`` say (as the API's settings name them): a ``clip_count`` alone
        spreads that many clips evenly. Raises ValueError if that isn't one Settings offers."""
        changes = dict(changes)
        count = changes.pop("clip_count", None)
        if count is not None and "clip_places" not in changes:
            if not 1 <= count <= MOST_CLIPS:
                raise ValueError(f"Number of clips must be 1 to {MOST_CLIPS}")
            changes["clip_places"] = spread(count)
        elif count is not None and count != len(changes["clip_places"]):
            raise ValueError("The number of clips must match the number of positions")
        if "clip_places" in changes:  # (to the tenth of a percent)
            changes["clip_places"] = tuple(round(float(at), 3) for at in changes["clip_places"])
        return replace(self, **changes)

    @classmethod
    def loaded(cls, text: str | None) -> Choice:
        """As saved (``public``, JSON); what's missing or no longer offered, as by default."""
        choice = cls()
        try:
            saved = json.loads(text) if text else {}
        except ValueError:
            return choice
        for name, value in saved.items() if isinstance(saved, dict) else ():
            if name == "clip_places" and isinstance(value, list) and len(value) > MOST_CLIPS:
                value = spread(
                    MOST_CLIPS
                )  # (more, as there could be before 3.4: as many as can be)
            try:
                choice = choice.changed({name: value})
            except (TypeError, ValueError):  # (an older dl-ui's, or not one)
                log.warning("Previews settings: invalid saved value %r for %s", value, name)
        return choice


chosen = Choice()  # (JobManager sets it, as Settings has it)


def choose(choice: Choice) -> None:
    global chosen
    chosen = choice


def spared(quota: bool, done: bool) -> bool:
    """Whether a video's clips, and a frame of it, aren't to be fetched, as Settings has it: of
    a site that counts what it sends against a quota (``quota``: MEGA's), of a file not
    downloaded (``done``: they're cut from it then), without Settings' clips "MEGA too"."""
    return quota and not done and not chosen.clips_quota


async def rest() -> None:
    """A while before asking a site for a picture or a clip (in its turn), at random, up to
    Settings' sleep: none is hammered, by prefetching or by the file picker."""
    if most := chosen.sleep:
        await asyncio.sleep(random.uniform(0, most))


def clips_id(name: str) -> str:
    """The name the clips of a file (``name``: what it is, as it is now) are kept under; it
    changes with it, and with the size, the places clips are cut at and how long they are, as
    Settings has them (those cut otherwise are cut again)."""
    longer = f" {chosen.clip_seconds}s" if chosen.clip_seconds != 2 else ""  # (2: as before 3.0)
    what = f"{HEIGHT} {chosen.clip_places}{longer} {name}"
    return hashlib.sha256(what.encode()).hexdigest()[:16]


def preview_id(item: Item) -> str:
    """The name a listed file's clips are kept under (``clips_id``, of its key)."""
    return clips_id(item.key)


def starts(duration: float | None) -> list[float]:
    """Where a video's clips start: across it, or at its start if it's short."""
    if not duration or duration < SHORT:
        return [0.0]
    return [round(duration * at, 2) for at in chosen.clip_places]


def _natural(name: str) -> list[tuple[bool, Any]]:
    """A name's sort key, its numbers by value ("2" before "10")."""
    parts = re.split(r"(\d+)", name)  # (decimal digits: not "²", nor "①")
    return [(p.isdecimal(), int(p) if p.isdecimal() else p.casefold()) for p in parts]


def firsts(items: list[Item], count: int | None = None) -> list[Item]:
    """The files that the file picker shows first (``count``, else as many as Settings
    prefetches) in any of its orders (as listed, or by name, size, date or length, either way
    round; with downloaded and unavailable files or without), so that their pictures and clips
    are there when it opens."""
    count = chosen.prefetch if count is None else count
    keys = {
        "idx": lambda i: i.idx,
        "name": lambda i: _natural(i.name),
        "size": lambda i: i.size,
        "date": lambda i: i.date,
        "duration": lambda i: i.duration,
    }
    found: dict[int, Item] = {}
    for shown in (items, [i for i in items if not (i.done or i.gone)]):
        for by, key in keys.items():
            known = [i for i in shown if getattr(i, by) is not None]
            unknown = [i for i in shown if getattr(i, by) is None]  # last, either way round
            for pick in (heapq.nsmallest, heapq.nlargest):  # as sorted, either way round
                for item in (pick(count, known, key=key) + unknown)[:count]:
                    found.setdefault(item.idx, item)
    return list(found.values())


class _Part:
    """A part of a video as it was fetched: from where in it (``start``) up to where (``stop``),
    kept in a file with no name (a few MB; tens of them, a 4K video's), gone once this is."""

    def __init__(self, start: int, folder: Path) -> None:
        self.start = self.stop = start
        self._folder = folder
        self._file: IO[bytes] | None = None
        self._full = False

    def add(self, chunk: bytes) -> None:
        """More of it, as it comes, as long as there's room for it."""
        if self._full:
            return
        try:
            self._file = self._file or tempfile.TemporaryFile(dir=self._folder)  # noqa: SIM115
            self._file.write(chunk)
            self._file.flush()
            self.stop += len(chunk)
        except OSError:  # (what's there is right all the same)
            self._full = True

    def read(self, at: int, most: int) -> bytes:
        """What's there from ``at`` (somewhere in it) on, up to ``most`` bytes."""
        assert self._file
        return os.pread(self._file.fileno(), min(most, self.stop - at), at - self.start)

    def __del__(self) -> None:
        if self._file:
            with contextlib.suppress(OSError):
                self._file.close()


@dataclass
class _Served:
    """A video FFmpeg reads from the relay, and the parts of it that are kept."""

    media: Media
    ctx: RunContext
    parts: list[_Part]
    cut_short: int | None = None  # where a part that didn't come (all of it) stopped


class Relay:
    """Serves FFmpeg remote files on 127.0.0.1: each part as FFmpeg asks for it, fetched
    with curl through the job's proxy profile, while ``serving`` them; and kept meanwhile, so
    that what's read again isn't fetched again."""

    def __init__(self) -> None:
        self._files: dict[str, _Served] = {}
        # What's read of a video first (its index, say), whichever clip it's for: kept for its
        # next clip, the last video's alone
        self._opening: tuple[Media, list[_Part]] | None = None
        self._given: dict[str, Source] = {}
        self._failed: dict[str, OSError] = {}  # why a part FFmpeg asked for didn't come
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
        than what FFmpeg made of the relay's answer): Refused, OverQuota (over MEGA's transfer
        quota), or OSError, as ``_why`` has it."""
        if media.size is None:
            media.size = await size_of(media, ctx)
        token = secrets.token_urlsafe(16)
        opening = self._opening[1] if self._opening and self._opening[0] is media else []
        self._files[token] = _Served(media, ctx, [*opening])
        try:
            yield f"http://127.0.0.1:{self.port}/{token}"
        except OSError as exc:
            if (why := self._failed.get(token)) is None or why is exc:  # (check()'s: as it is)
                raise
            raise why from exc
        finally:
            self._files.pop(token, None)
            self._failed.pop(token, None)

    async def fetched(self, url: str, start: float, root: Path) -> None:
        """What a clip of the video at ``url`` (``serving``'s) from ``start`` seconds needs,
        fetched and kept: FFmpeg reads it as fast as it comes, doing nothing with it. As it works
        on a clip, it reads on all the while, on a fast line several times what it needs. Raises
        why, if a part of it didn't come (``check``)."""
        if not (served := self._files.get(url.rsplit("/", 1)[-1])):
            return
        had = len(served.parts)
        args = ["-hide_banner", "-loglevel", "error", "-nostdin", *_only(url), *_ONE_THREAD]
        # (a second more: a clip's last pictures may take some of what's after them)
        args += ["-ss", f"{start:.2f}", "-i", url, "-t", str(chosen.clip_seconds + 1)]
        args += ["-map", "0:v:0", "-an", "-sn", "-c", "copy", "-f", "null", "-"]
        await _run("ffmpeg", *args, url=url, root=root)
        self.check(url)
        if len(served.parts) > had:  # (all but what it read last: the clip's own)
            self._opening = served.media, served.parts[: max(1, len(served.parts) - 1)]

    def forget(self) -> None:
        """Nothing's kept of a video for its next clip."""
        self._opening = None

    @contextlib.asynccontextmanager
    async def giving(self, source: Source) -> AsyncIterator[str]:
        """A local URL of a file that's read some other way (one in an archive, as it's unpacked),
        for FFmpeg, while in the block."""
        token = secrets.token_urlsafe(16)
        self._given[token] = source
        try:
            yield f"http://127.0.0.1:{self.port}/{token}"
        finally:
            del self._given[token]

    def check(self, url: str) -> None:
        """Raise why a part FFmpeg asked for at ``url`` (``serving``'s) didn't come, if one
        didn't (as ``serving`` does): FFmpeg can make nothing of a part cut short and say
        nothing of it, as if the video ended there."""
        if why := self._failed.get(url.rsplit("/", 1)[-1]):
            raise why

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)).decode("latin-1")
            method, target = [*head.split(" ", 2), ""][:2]
            token = target.lstrip("/")
            served, given = self._files.get(token), self._given.get(token)
            if method not in ("GET", "HEAD") or not (served or given):
                return _reply(writer, "404 Not Found")
            size = served.media.size or 0 if served else given.size
            wanted = _RANGE.search(head)
            start = int(wanted[1]) if wanted else 0
            end = min(int(wanted[2]), size - 1) if wanted and wanted[2] else size - 1
            if start > end:
                return _reply(writer, "416 Range Not Satisfiable", f"Content-Range: bytes */{size}")
            if served and start == served.cut_short:  # (FFmpeg asks once more: its site isn't)
                return _reply(writer, "502 Bad Gateway")
            part = f"Content-Range: bytes {start}-{end}/{size}\r\nContent-Length: {end - start + 1}"
            _reply(writer, "206 Partial Content", part)
            if method == "HEAD":
                return
            if not served:
                return await _until_gone(reader, _give(writer, given.read(start, end + 1)))
            media, ctx = served.media, served.ctx
            here = [kept for kept in served.parts if kept.start <= start < kept.stop]
            if here:  # fetched already: as far as that goes (FFmpeg asks on, if it needs more)
                kept = max(here, key=lambda one: one.stop)
                while chunk := kept.read(start, min(1 << 20, end + 1 - start)):
                    writer.write(chunk)
                    await writer.drain()
                    start += len(chunk)
                return
            served.parts.append(coming := _Part(start, ctx.job_dir))
            fetching = pieces(media, ctx, start, end)
            try:
                while True:
                    try:
                        chunk = await anext(fetching)
                    except StopAsyncIteration:
                        break
                    except Unsent as failed:
                        if token in self._files:
                            self._failed[token] = failed.why
                            served.cut_short = start
                        break
                    coming.add(chunk)
                    writer.write(chunk)
                    await writer.drain()
                    start += len(chunk)
            finally:
                await fetching.aclose()
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass  # FFmpeg has what it wanted, or went away (or never said what it wanted)
        finally:
            writer.close()


class Unsent(Exception):
    """Raised by ``pieces`` when the video's server stops sending; ``why`` is the reason, as
    ``_why`` gives it."""

    def __init__(self, why: OSError) -> None:
        super().__init__(str(why))
        self.why = why


class Fetches:
    """The curl process of a ``pieces`` run (``proc``), so that its owner can stop it at once
    (``kill``), whether or not the run is being read. No process is started after that."""

    def __init__(self) -> None:
        self.killed = False
        self.proc: asyncio.subprocess.Process | None = None

    def started(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        if self.killed:  # (killed as it started)
            _kill(proc)

    def kill(self) -> None:
        self.killed = True
        if self.proc:
            _kill(self.proc)


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):  # (it ended meanwhile)
            proc.kill()


async def pieces(
    media: Media,
    ctx: RunContext,
    start: int,
    end: int,
    patient: bool = False,
    fetches: Fetches | None = None,
) -> AsyncGenerator[bytes]:
    """Yield bytes ``start`` to ``end`` (inclusive) of a remote video as they arrive, never an
    empty chunk. They are fetched with curl through the job's proxy profile (``_curl``); MEGA
    files in pieces, which are decrypted. Each fetch may take at most 30 s; with ``patient``, it
    continues for as long as data keeps arriving. ``fetches`` keeps the curl process, for the
    caller to kill; once it has, the generator ends. Raises Unsent if the server stops sending.
    Closing the generator stops curl."""
    wait = _PATIENT if patient else ()
    proc = None
    plain = _Decrypted(media.ctr, start) if media.ctr else None
    at, piece = (plain.first if plain else start), _PIECE
    try:
        while at <= end:
            if fetches and fetches.killed:
                return
            if plain:  # MEGA's: a piece at a time, by its place in the URL, decrypted
                last, piece = min(at + piece - 1, end), min(2 * piece, _PIECES)
                url = f"{media.url}/{at}-{last}"
                proc = await _curl(media, ctx, *wait, *_SAYS_TIME_LEFT, url=url)
            else:  # as a page's video is played from there: on and on, till that's enough
                last = end
                proc = await _curl(media, ctx, *wait, "-r", f"{at}-", kind="video")
            if fetches:
                fetches.started(proc)
            assert proc.stdout and proc.stderr
            came, wants = 0, last - at + 1
            while came < wants and (chunk := await proc.stdout.read(1 << 16)):
                chunk = chunk[: wants - came]
                came += len(chunk)
                if data := (plain(chunk) if plain else chunk):  # (none before MEGA's ``start``)
                    yield data
            code = await proc.wait() if plain or came < wants else 0
            if code:
                raise Unsent(_why(code, await proc.stderr.read()))
            if not (plain and came):  # (a site's part comes at once)
                break
            at += came  # (MEGA's next piece: from where this one ended, cut short or not)
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()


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


async def _give(writer: asyncio.StreamWriter, pieces: AsyncGenerator[bytes]) -> None:
    async with contextlib.aclosing(pieces):
        async for piece in pieces:
            writer.write(piece)
            await writer.drain()


async def _until_gone(reader: asyncio.StreamReader, giving: Coroutine[Any, Any, None]) -> None:
    """What's given to FFmpeg, no longer once it goes away: it may be a while in coming."""
    gone, given = asyncio.ensure_future(reader.read(1)), asyncio.ensure_future(giving)
    try:
        await asyncio.wait({gone, given}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        gone.cancel()
        given.cancel()
        await asyncio.gather(gone, given, return_exceptions=True)


def _reply(writer: asyncio.StreamWriter, status: str, headers: str = "") -> None:
    extra = f"{headers}\r\nAccept-Ranges: bytes\r\n" if headers else ""
    writer.write(f"HTTP/1.1 {status}\r\n{extra}Connection: close\r\n\r\n".encode())


async def _curl(
    media: Media, ctx: RunContext, *args: str, url: str | None = None, kind: str = "script"
) -> asyncio.subprocess.Process:
    """curl, fetching (part of) ``media`` (at ``url``, if given: a part's own) as the job
    fetches its files: through its proxy, with its cookies, and the headers that the video
    needs; for what (``kind``) its page would (``look.headers``)."""
    if media.ctr is None:
        argv = fetch_args(ctx, url or media.url, kind=kind, own=media.headers, part=True)
    else:  # MEGA's storage: as megatools asks, with nothing of the job's
        ctx = replace(ctx, cookies=None)
        argv = [find_binary("curl"), "-q", *header_args(media.headers), *side_args(ctx)]
    argv += [*media.args, "--fail", *args]
    if media.form is not None:
        argv += ["-K", sandbox.Secret("form.curlrc", f"data-raw = {curl_quoted(media.form)}\n")]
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


# curl's options to wait as long as anything comes, and give up after 30 s of nothing
_PATIENT = "--max-time 0 --connect-timeout 30 --speed-limit 1 --speed-time 30".split()


async def fetch_part(
    media: Media, ctx: RunContext, part: Part, most: int, kind: str = "video", patient: bool = False
) -> tuple[bytes, int, int]:
    """A part of a remote file (``media``'s), fetched as the relay fetches a video's (``kind``: as
    its page would ask for it): its bytes, where they begin in the file, and how big the file is,
    as its server says (MEGA's: as it said when asked where the file is). At most ``most`` bytes,
    in 30 s (``patient``: however long they take, while they come). Raises OSError saying why if
    it didn't come whole (Refused, OverQuota: as ``_why`` has it), or Unseekable if its server
    sends all of the file, not a part."""
    wait = _PATIENT if patient else ()
    if media.ctr is not None:  # MEGA's: by its place in the URL, encrypted
        total = media.size or 0
        at = max(0, total - part.last) if part.start is None and part.last else part.start or 0
        end = (part.stop or total) - 1
        if not 0 <= at <= end < total or end - at + 1 > most:
            raise OSError(f"the MEGA file has no such part (max. {most} bytes)")
        plain = _Decrypted(media.ctr, at)
        url = f"{media.url}/{plain.first}-{end}"
        proc = await _curl(media, ctx, *wait, *_SAYS_TIME_LEFT, url=url)
        data, err = await _all(proc, end - plain.first + 1)
        if proc.returncode:
            raise _why(proc.returncode, err)
        data = plain(data)
        if len(data) != end - at + 1:
            raise OSError("MEGA sent an incomplete part of the file")
        return data, at, total
    if part.start is None:
        wanted = f"-{part.last}"
    else:
        wanted = f"{part.start}-{'' if part.stop is None else part.stop - 1}"
    said = f"[dlui-part {ctx.token}] "  # (of the run's own: no header can pose as it)
    told = [*wait, "-w", f"%{{stderr}}\n{said}%{{http_code}} %header{{content-range}}\n"]
    # (with a form, curl says -r to no server)
    its = ("-r", wanted) if media.form is None else ("-H", f"Range: bytes={wanted}")
    proc = await _curl(media, ctx, *its, "--max-filesize", str(most), *told, kind=kind)
    data, err = await _all(proc, most)
    lines = [line for line in err.decode("latin-1").splitlines() if line.startswith(said)]
    status, _, told = lines[-1][len(said) :].strip().partition(" ") if lines else ("", "", "")
    if proc.returncode == _TOO_BIG and status == "200":  # (all of it, more than was asked for)
        raise Unseekable("the server does not support partial requests")
    if proc.returncode:
        raise _why(proc.returncode, err)
    answer = _PART.fullmatch(told.strip()) if status == "206" else None
    if not answer:  # (all of it: 200)
        raise Unseekable("the server does not support partial requests")
    first, last, total = (int(n) for n in answer.groups())
    asked = first == part.start if part.start is not None else last == total - 1
    if not asked or last - first + 1 != len(data) or last >= total:
        raise OSError(
            f"the server sent bytes {first}-{last}/{total} instead of the requested range"
        )
    return data, first, total


async def _all(proc: asyncio.subprocess.Process, most: int) -> tuple[bytes, bytes]:
    """What a fetch sent (at most ``most`` bytes: it's stopped past that), and what it said."""
    assert proc.stdout and proc.stderr
    stdout = proc.stdout

    async def sent() -> bytes:
        data = bytearray()
        while chunk := await stdout.read(1 << 16):
            data += chunk
            if len(data) > most:
                raise OSError(f"the server sent more than {most} bytes")
        return bytes(data)

    try:
        data, err = await asyncio.gather(sent(), proc.stderr.read())
        await proc.wait()
        return data, err
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def probe(media: Media, ctx: RunContext) -> None:
    """Whether the first bytes of a MEGA file come (16): raises OverQuota if MEGA's transfer quota
    is used up where they're asked from (how long to wait, where it says), OSError if they don't
    come otherwise."""
    proc = await _curl(media, ctx, *_SAYS_TIME_LEFT, url=f"{media.url}/0-15")
    try:
        _, err = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise _why(proc.returncode, err)


async def size_of(media: Media, ctx: RunContext) -> int:
    """How big the video is, as its server says when asked for a part (an FTP server, for its
    size: whether it sends a part is told as one's asked for, ``_why``): its answer's headers
    alone are read, so that a server that sends all of it instead isn't downloaded. Raises
    OSError saying what it answered if it turned that down (as ``_why`` has it) or answered a
    page (Refused, 200), or Unseekable if it sends all of it (FFmpeg couldn't seek in it)."""
    proc = await _curl(media, ctx, "-r", "0-0", "-I", "-X", "GET")  # (-I: no body)
    try:
        out, err = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise _why(proc.returncode, err)
    last = re.split(r"\r?\n\r?\n", out.decode("latin-1").strip())[-1]  # after redirects
    if total := _TOTAL.search(last):
        return int(total[1])
    if media.url.startswith(("ftp://", "ftps://")) and (size := _FTP_SIZE.search(last)):
        return int(size[1])
    if (kind := _TYPE.search(last)) and kind[1].lower().startswith(_PAGES):
        raise Refused(f"the video server returned a page ({kind[1]}) instead of the video", 200)
    raise Unseekable(_WHOLE)


def _why(code: int, err: bytes) -> OSError:
    """Why curl didn't fetch (a part of) a video: Refused, saying what its server answered, if
    it did (OverQuota over MEGA's transfer quota, 509: how long it says to wait); else OSError,
    saying what curl said."""
    said = redact(err.decode(errors="replace"))
    if code == 31:  # (an FTP server's REST turned down)
        return Unseekable(_NO_REST)
    left = _LEFT.search(said)
    error = _LEFT.sub("", said).strip().removeprefix("curl: ")
    if refused := _REFUSED.search(error):
        status = int(refused[1])
        if status == 509 and left:  # (MEGA's: said only where it asked how long)
            return OverQuota(
                f"the video server returned {status}: MEGA transfer quota exceeded",
                int(left[1]) if left[1] else None,
            )
        answer = f"the video server returned {status}"
        with contextlib.suppress(ValueError):  # (one of its own: no name)
            answer = f"{answer} {HTTPStatus(status).phrase}"
        return Refused(answer, status)
    return OSError(f"could not fetch the video: {error or f'curl failed ({code})'}")


async def _run(
    name: str, *args: str, url: str, root: Path, output: sandbox.Beneath | None = None
) -> tuple[int | None, str, str]:
    """FFmpeg or ffprobe, on the relay's URL (which its jail lets it reach alone) or a
    downloaded file (its jail reaches nothing): its exit code, what it printed, and its
    errors; TimeoutError if it took too long (as downloads run, it has what CPU and disk they
    leave: maybe next time). It writes in ``output`` alone, a folder of dl-ui's own. Its jail's
    rules are on what dl-ui opens, never through a link (a downloaded file's, through one that
    stays in the downloads: ``root``)."""
    if url.startswith("file:"):
        file = sandbox.Beneath(root, Path(url.removeprefix("file:")), links=True)
        reach, read = frozenset[sandbox.Address](), (file,)
    else:
        where = urlsplit(url)
        reach, read = frozenset({sandbox.address(where.hostname or "", where.port or 0)}), ()
    write = (output,) if output else ()
    jail = sandbox.Jail(to=reach, read=read, write=write, what=f"{name}, for a preview", idle=True)
    proc = await sandbox.spawn(
        [shutil.which(name) or name, *args],
        jail,
        env=scrubbed_env(dict(os.environ)),  # no proxy: it only reaches the relay
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    timeout = _TIMEOUT_HERE if url.startswith("file:") else _TIMEOUT
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        raise TimeoutError(f"{name} took more than {timeout} s") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return (
        proc.returncode,
        out.decode(errors="replace").strip(),
        redact(err.decode(errors="replace")).strip(),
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
    raise OSError(f"FFmpeg could not read the video: {err}")


async def dimensions(url: str, root: Path) -> dict[str, int]:
    """How big the picture of the video at ``url`` (the relay's, or a downloaded file's, in the
    downloads: ``root``) is, as it's shown (turned as it says): ``width`` and ``height``; nothing
    if it doesn't say. Raises OSError if ffprobe couldn't read it."""
    shown = "stream=width,height:stream_side_data=rotation:stream_tags=rotate"
    args = ["-v", "error", *_only(url), "-select_streams", "v:0", "-show_entries", shown]
    code, out, err = await _run("ffprobe", *args, "-of", "json", url, url=url, root=root)
    if code:
        raise OSError(f"FFmpeg could not read the video: {err}")
    with contextlib.suppress(ValueError, TypeError, KeyError, IndexError, AttributeError):
        stream = json.loads(out)["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
        turns = [side.get("rotation") for side in stream.get("side_data_list", [])]
        turns.append(stream.get("tags", {}).get("rotate"))
        turn = next((int(float(t)) for t in turns if t is not None), 0)
        if width > 0 and height > 0:
            width, height = (height, width) if turn % 180 else (width, height)
            return {"width": width, "height": height}
    return {}


async def frame(url: str, at: float, path: sandbox.Beneath | int, size: int, root: Path) -> bool:
    """Write a picture from ``at`` seconds into the video at ``url`` (a downloaded file's, in the
    downloads: ``root``) to ``path`` (dl-ui's; or a file in memory: its descriptor), as PNG, its
    sides at most ``size``; False if there's none (not a video, or nothing there)."""
    fit = f"scale=min({size}\\,iw):min({size}\\,ih):force_original_aspect_ratio=decrease"
    args = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y", *_only(url), *_ONE_THREAD]
    args += ["-ss", f"{at:.2f}", "-i", url, "-map", "0:v:0", "-frames:v", "1", "-an", "-sn"]
    args += ["-vf", fit, *_ONE_THREAD, "-filter_threads", "1"]
    args += ["-f", "image2", "-c:v", "png", "-progress", "pipe:1", "-nostats"]
    if isinstance(path, int):
        args.append(sandbox.Held(path))
        output = None
    else:
        args.append(str(path.path))
        output = sandbox.Beneath(path.root, path.path.parent)
    code, out, _ = await _run("ffmpeg", *args, url=url, root=root, output=output)
    return code == 0 and max(map(int, re.findall(r"^frame=(\d+)", out, re.M)), default=0) > 0


# A clip's frames that are fingerprinted, so many a second (any moment of it, an eighth of a second
# from one, at most), as they're fingerprinted: alike.FRAME pixels a side, in gray, a byte each
FRAME_RATE = 4
_TINY = f"fps={FRAME_RATE},scale={alike.FRAME}:{alike.FRAME}:flags=area,format=gray"
_PIXELS = alike.FRAME * alike.FRAME  # (a frame's bytes)
_MOST_FRAMES = FRAME_RATE * 10  # (of a clip: 10 seconds, at most)
_LOOKS = re.compile(r"[0-9a-f]{16}")  # (a frame's fingerprint, as it's kept)


async def cut(url: str, start: float, path: Path, root: Path, cache: Path) -> bool:
    """Cut a clip of the video at ``url`` (the relay's, or a downloaded file's, in the downloads:
    ``root``) from ``start`` seconds into ``path`` (in dl-ui's ``cache``): its picture only, at most
    HEIGHT high, in H.264, which every browser plays. Its frames, FRAME_RATE a second, are left
    beside it as FFmpeg's raw gray pixels, to be fingerprinted once it's shown (``keep_frames``:
    the CPU's, not the disk's nor the network's, as the clip itself is read once). False if
    there's none (from past its end). Raises OSError if FFmpeg couldn't (its site refused, say),
    which may be for now only."""
    part = path.with_name(f"{path.stem}-{(token := secrets.token_hex(4))}.part")
    gray = path.with_name(f"{path.stem}-{token}.gray")
    args = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y", *_only(url), *_ONE_THREAD]
    args += ["-progress", "pipe:1", "-nostats"]  # how many pictures it wrote: past its end, none
    seconds = str(chosen.clip_seconds)
    args += ["-ss", f"{start:.2f}", "-i", url, "-t", seconds, "-map", "0:v:0", "-an", "-sn"]
    args += ["-vf", f"scale=-2:min({HEIGHT}\\,ih)", *_ONE_THREAD, "-filter_threads", "1"]
    args += ["-c:v", "libx264", "-preset", "veryfast"]
    args += ["-crf", "30", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4", str(part)]
    args += ["-map", "0:v:0", "-an", "-sn", "-vf", _TINY, "-t", seconds, "-f", "rawvideo"]
    output = sandbox.Beneath(cache, path.parent)
    try:  # (what FFmpeg had begun, gone as it's stopped too: it took too long, or isn't asked for)
        code, out, err = await _run("ffmpeg", *args, str(gray), url=url, root=root, output=output)
        if code == 0 and max(map(int, re.findall(r"^frame=(\d+)", out, re.M)), default=0):
            safefs.rename(part, path, cache)
            with contextlib.suppress(OSError):  # (its frames aren't, for now: it is)
                safefs.rename(gray, path.with_suffix(".gray"), cache)
            return True
        if code == 0 and not err:  # no pictures, and nothing went wrong: from past its end
            return False
    finally:
        safefs.unlink(part, cache)
        safefs.unlink(gray, cache)
    raise OSError(f"FFmpeg could not cut a clip at {start} s: {err}")


async def grays(clip: Path, root: Path) -> bool:
    """Leave a clip's frames beside it (``<clip>.gray``: FRAME_RATE a second, as ``cut`` leaves
    them as it cuts it) as FFmpeg reads them from the clip itself, a small file of dl-ui's (in
    ``root``): of one cut by an older dl-ui, or whose fingerprinting was stopped. False if it has
    none. Raises OSError if FFmpeg couldn't read it; TimeoutError if it took too long
    (as downloads run, it has what CPU they leave: maybe next time)."""
    gray = clip.with_name(f"{clip.stem}-{secrets.token_hex(4)}.gray")
    url = f"file:{clip}"
    args = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y", *_only(url), *_ONE_THREAD]
    args += ["-progress", "pipe:1", "-nostats", "-i", url, "-map", "0:v:0", "-an", "-sn"]
    args += ["-vf", _TINY, *_ONE_THREAD, "-filter_threads", "1", "-f", "rawvideo"]
    output = sandbox.Beneath(root, clip.parent)
    try:  # (what FFmpeg had begun, gone as it's stopped too)
        code, out, err = await _run("ffmpeg", *args, str(gray), url=url, root=root, output=output)
        if code == 0 and max(map(int, re.findall(r"^frame=(\d+)", out, re.M)), default=0):
            safefs.rename(gray, clip.with_suffix(".gray"), root)
            return True
        if code == 0 and not err:
            return False
    finally:
        safefs.unlink(gray, root)
    raise OSError(f"FFmpeg could not read the frames of {clip.name}: {err}")


def keep_frames(clip: Path, root: Path, start: float) -> bool:
    """Fingerprint a clip's frames, as ``cut`` left them beside it (``<clip>.gray``), from their
    raw gray pixels (``alike.looks_of``: nothing parsed here), and keep the fingerprints there
    instead (``<clip>.phash``: ``frames_of`` reads them), each once, those with nothing in them
    (a black screen) left out; with "start" after them, for a clip from the video's start
    (``start``: 0, to the hundredth of a second, as FFmpeg was told). False if there were none
    to fingerprint (or they couldn't be kept: a full disk, say). In a thread: a few ms of CPU."""
    gray = clip.with_suffix(".gray")
    try:
        if (pixels := safefs.read(gray, root, limit=_MOST_FRAMES * _PIXELS)) is None:
            return False
        frames = (alike.looks_of(pixels[n : n + _PIXELS]) for n in range(0, len(pixels), _PIXELS))
        looks = [f"{f:016x}" for f in dict.fromkeys(frames) if f is not None]
        if looks and round(start, 2) == 0:
            looks.append("start")
        safefs.write(clip.with_suffix(".phash"), root, " ".join(looks))
        return True
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            safefs.unlink(gray, root)


# A clip's frames, as they're kept: whether it's from its video's start, and their fingerprints
Frames = tuple[bool, tuple[int, ...]]


def frames_of(kept: Path, root: Path) -> Frames | None:
    """A clip's frames' fingerprints, as ``keep_frames`` kept them (``kept``: ``<clip>.phash``):
    whether the clip is from the video's start (a short video's, or one of unknown length's: its
    only one), and what they look like. None for one with nothing in them, or that can't be
    read."""
    with contextlib.suppress(OSError, ValueError):
        if (said := safefs.read(kept, root, limit=_MOST_FRAMES * 17 + 6)) is not None:
            words = said.decode().split()
            at_start = words[-1:] == ["start"]
            looks = words[: len(words) - at_start]
            if looks and all(_LOOKS.fullmatch(f) for f in looks):
                return at_start, tuple(int(f, 16) for f in looks)
    return None
