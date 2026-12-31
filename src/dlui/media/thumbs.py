"""Small pictures of listed files, to choose them from a grid.

Each picture is fetched once, the way the job fetches its files (through its
proxy), or made from a downloaded file itself (a picture, or a frame of a video),
shrunk, and kept in dl-ui's cache folder (``Settings.cache_dir``). A file is
given up on only when it's too big, or when the server calls it a picture that
Pillow can't read (such as HEIC); anything else (the network, the server, the disk,
or an error page in place of the picture) is tried again next time. Only pictures
that Pillow decodes are served, re-encoded, so a fetched file never reaches the
browser as is. They're decoded in a jail of their own (``shrink.py``), never in dl-ui,
which also says what each looks like: its fingerprint, kept beside it (``.phash``).

The tools write the downloads: what dl-ui does there never goes through a link out of them
(``safefs``), nor does a jail's rule for it (``sandbox.Beneath``).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import logging
import os
import re
import secrets
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from dlui import safefs
from dlui.downloaders import RunContext
from dlui.downloaders.base import fetch_args
from dlui.jail import sandbox
from dlui.media import previews
from dlui.media.previews import frame
from dlui.proxies import redact, scrubbed_env

log = logging.getLogger(__name__)

_SHRINK = Path(__file__).with_name("shrink.py")
SIZE = 720  # pixels, the longer side: sharp in the file picker's big pictures
MAX_PIXELS = 50_000_000  # bigger pictures aren't decoded
MAX_DOWNLOAD = "25M"
# A picture's fingerprint (shrink.phash's, as printed), then its own width and height
_FINGERPRINT = re.compile(r"([0-9a-f]{16})(?: ([1-9][0-9]{0,5}) ([1-9][0-9]{0,5}))?")


@dataclass(frozen=True)
class Fingerprint:
    """What a picture looks like (``shrink.phash``: 64 bits, alike for pictures alike), and its
    own size, as it was decoded (None for one made from the picture kept: its size isn't)."""

    looks: int
    width: int | None = None
    height: int | None = None


@dataclass
class Fetch:
    """A picture being fetched (each once, however often it's asked for)."""

    task: asyncio.Task[bool]
    name: str  # of the file it's a picture of
    began: float | None = None  # when it began (time.time()); None while it waits its turn
    whole: bool = False  # the file itself: its download too
    later: bool = False  # its video's frame left to an ask that may grab it (``frame_later``)


@dataclass
class Framing:
    """A clip's frames being fingerprinted (``frames_later``), as the running tasks show it."""

    task: asyncio.Task[None]
    what: str  # the file it's a clip of, and which clip
    began: float  # time.time()


_fetching: dict[Path, Fetch] = {}  # by where it's kept
_told: list[Callable[[Path], None]] = []  # as a fingerprint is kept (queue.dupes)
_framing: dict[Path, Framing] = {}  # by the clip


def listen(told: Callable[[Path], None]) -> None:
    """Have ``told`` told of each picture whose fingerprint is kept from now on, or clip whose
    frames' are (``tell``): where it is."""
    _told.append(told)


def unlisten(told: Callable[[Path], None]) -> None:
    """``told`` told no more (``listen``)."""
    with contextlib.suppress(ValueError):
        _told.remove(told)


def thumb_id(url: str) -> str:
    """The name a picture is kept under; it changes with the picture's URL, and with the
    size pictures are kept at (those kept smaller are fetched again)."""
    return hashlib.sha256(f"{SIZE} {url}".encode()).hexdigest()[:16]


def makedirs(folder: Path, root: Path, own: bool = True) -> None:
    """Make ``folder`` and the folders above it, up to ``root``, which isn't made: the
    download folder, which may be a volume that isn't mounted (the queue waits for that).
    Never through a link: in dl-ui's own folders (``own``), a link on the way is
    taken away (never what it points to), and made a folder; in the downloads, one that
    stays in them is gone through (a folder of the user's)."""
    if not root.is_dir():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(root))
    if own:
        safefs.makedirs(folder, root, own=True)
    else:
        safefs.makedirs(folder, root, safefs.LINKS)


async def frame_later(_path: Path) -> bool:
    """The fallback of an ask that may not grab a video's frame itself (ahead of time, over a
    quota: Settings' Prefetch has MEGA's off): none for now, none kept (it may be had later).
    An ask that may, answered meanwhile by the fetch this began, asks again (``thumbnail``)."""
    raise OSError("video frame deferred by quota setting")


async def thumbnail(
    url: str,
    ctx: RunContext,
    folder: Path,
    slots: asyncio.Semaphore | None = None,
    name: str = "",
    file: Path | None = None,
    duration: float | None = None,
    whole: Path | None = None,
    rate: int | None = None,
    get: Callable[[], Awaitable[bytes | None]] | None = None,
    fallback: Callable[[Path], Awaitable[bool]] | None = None,
    refused: Callable[[], Awaitable[None]] | None = None,
) -> Path | None:
    """The picture of ``url`` (of the file ``name``) kept in ``folder``, fetched first if need be
    (holding one of ``slots`` meanwhile), or made from ``file``, the file itself, downloaded
    (``url``: ``file:<key>``; a video's ``duration`` says where its frame is), or got by ``get``,
    its tool's own way (MEGA's, decrypted; ``url`` names it), or extracted by ``fallback`` (a
    single frame of a remote video when no thumbnail exists or its fetch fails permanently); None
    if there is none. A picture that's the file itself is kept at ``whole`` too, as its download,
    at most ``rate`` bytes a second. ``refused`` is told when its server turns ``url`` down as if
    it had expired (previews.stale: a 403, a 410), as a listing's links may (sites sign theirs)."""
    path = folder / f"{thumb_id(url)}.webp"
    failed = path.with_suffix(".none")  # tried before: no picture
    root = ctx.kept_dir
    if safefs.exists(path, root) or safefs.exists(failed, root):
        return path if safefs.exists(path, root) else None
    video_only = url.startswith("video:") and fallback is not None
    if not (file or get or video_only) and not url.startswith(("http://", "https://")):
        return None
    if not (fetch := _fetching.get(path)):
        work = _keep(url, ctx, path, slots, file, duration, whole, rate, get, fallback, refused)
        task, later = asyncio.create_task(work), fallback is frame_later
        fetch = _fetching[path] = Fetch(task, name, whole=whole is not None, later=later)
        fetch.task.add_done_callback(lambda _: _fetching.pop(path, None))
    try:
        if await asyncio.shield(fetch.task):  # (kept on, if this goes)
            return path
    except asyncio.CancelledError:
        if (me := asyncio.current_task()) and me.cancelling():
            raise
        return None  # stopped: its job is gone, say, or goes another way now
    if fetch.later and fallback is not None and fallback is not frame_later:
        # (answered by a fetch that left its video's frame to an ask that may grab it: this one,
        # which asks again, none under way now)
        args = (file, duration, whole, rate, get, fallback, refused)
        return await thumbnail(url, ctx, folder, slots, name, *args)
    return None


def fetching() -> dict[Path, Fetch]:
    """The pictures being fetched (or waiting their turn), by where each is to be kept."""
    return dict(_fetching)


def stop_fetching(folder: Path | None, path: Path | None = None, wholes: bool = False) -> None:
    """Stop fetching the pictures to be kept in ``folder`` (None: anywhere), or the one at
    ``path`` alone: those under way, and those waiting their turn (fetched ahead of time, there
    may be hundreds); ``wholes``: only those that are files themselves (their downloads)."""
    for kept, fetch in list(_fetching.items()):
        if folder in (None, kept.parent) and path in (None, kept) and (fetch.whole or not wholes):
            fetch.task.cancel()


async def _keep(
    url: str,
    ctx: RunContext,
    path: Path,
    slots: asyncio.Semaphore | None,
    file: Path | None = None,
    duration: float | None = None,
    whole: Path | None = None,
    rate: int | None = None,
    get: Callable[[], Awaitable[bytes | None]] | None = None,
    fallback: Callable[[Path], Awaitable[bool]] | None = None,
    refused: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    try:
        root = ctx.kept_dir
        makedirs(path.parent, root)
        async with slots or contextlib.nullcontext():
            if fetch := _fetching.get(path):
                fetch.began = time.time()
            if file:
                made = await _make(file, path, duration, ctx.download_dir, root)
            elif url.startswith("video:") and fallback:
                made = await fallback(path)
            else:  # (asking its site: a while after the last, as Settings has it)
                await previews.rest()
                if get:
                    made = await _got(get, path, root)
                else:
                    made = await _fetch(url, ctx, path, whole, rate, refused)
                if not made and fallback:
                    made = await fallback(path)
            if made:
                return True
        safefs.create(path.with_suffix(".none"), root)
    except OSError as exc:  # the network, the server or the disk: maybe next time
        name = fetch.name if (fetch := _fetching.get(path)) else path.name
        log.warning("Job %s: no thumbnail for %s yet: %s", path.parent.parent.name, name, exc)
    return False


async def from_file(
    file: Path, path: Path, duration: float | None, root: Path, cache: Path
) -> bool:
    """Keep a small picture of a downloaded file (in the downloads: ``root``) in ``path`` (in
    dl-ui's ``cache``), its folder made first: as ``_make`` does for a job's."""
    makedirs(path.parent, cache)
    return await _make(file, path, duration, root, cache)


async def from_memory(fd: int, path: Path, cache: Path) -> bool:
    """Keep a small copy of the picture in ``fd`` (a file in memory) in ``path`` (in dl-ui's
    ``cache``); False if it isn't one."""
    return await _shrink(fd, path, cache)


async def shrunk(fd: int) -> bytes | None:
    """A small copy of the picture in ``fd`` (a file in memory), kept nowhere; None if it isn't
    one."""
    jail = sandbox.Jail(to=frozenset(), what="a picture's decoder", idle=True)
    argv = [sys.executable, "-I", str(_SHRINK), "-", "-", str(SIZE), str(MAX_PIXELS)]
    code, out, _ = await _decoded(argv, jail, fd)
    return out if code == 0 else None


def _places(duration: float | None) -> list[float]:
    """Where a video's picture is from: the first clip place (default 10% into it), else its
    start."""
    return [previews.chosen.clip_places[0] * duration, 0.0] if duration else [0.0]


async def from_url(url: str, path: Path, duration: float | None, root: Path, cache: Path) -> bool:
    """Keep a small picture from a video at ``url`` (a local ``file:``, in ``root``, or the relay's
    HTTP URL) in ``path`` (in dl-ui's ``cache``); False if none could be extracted."""
    shot = sandbox.Beneath(cache, path.with_name(f"{path.stem}-{secrets.token_hex(4)}.png"))
    try:
        for at in _places(duration):
            if await frame(url, at, shot, SIZE, root):
                return await _shrink(shot, path, cache)
        return False
    finally:
        safefs.unlink(shot.path, cache)


async def shrunk_from(url: str, duration: float | None, root: Path) -> bytes | None:
    """As ``from_url``, kept nowhere."""
    shot = os.memfd_create("dl-ui-picture", os.MFD_CLOEXEC)
    try:
        for at in _places(duration):
            if await frame(url, at, shot, SIZE, root):
                return await shrunk(shot)
        return None
    finally:
        os.close(shot)


async def _make(file: Path, path: Path, duration: float | None, root: Path, cache: Path) -> bool:
    """Keep a small copy of a downloaded file's picture in ``path``: the file itself, if it's a
    picture, or a frame a tenth of the way into it (its first clip's), else from its start, if
    it's a video; False if it's neither. Nothing is fetched."""
    if await _shrink(sandbox.Beneath(root, file, links=True), path, cache):
        return True
    return await from_url(f"file:{file}", path, duration, root, cache)


async def _got(get: Callable[[], Awaitable[bytes | None]], path: Path, cache: Path) -> bool:
    """Keep a small copy of the picture ``get`` fetches its own way in ``path``; False if there
    is none, or it isn't one."""
    if (data := await get()) is None:
        return False
    got = path.with_name(f"{path.stem}-{secrets.token_hex(4)}.part")
    try:
        await asyncio.to_thread(safefs.write, got, cache, data)
        return await _shrink(sandbox.Beneath(cache, got), path, cache)
    finally:
        safefs.unlink(got, cache)


async def _fetch(
    url: str,
    ctx: RunContext,
    path: Path,
    whole: Path | None = None,
    rate: int | None = None,
    refused: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Keep a small copy of the picture at ``url`` in ``path``; False if it isn't one (or the
    server says 404/410: gone). A picture that's the file itself is its download: kept at
    ``whole`` too (unless a file is there already, which stays), fetched as a download is
    (``rate``: its speed limit; the file's time, the server's). ``refused`` is told first if the
    server turned it down as if its link had expired."""
    root = ctx.download_dir if whole else ctx.kept_dir
    if whole:
        makedirs(whole.parent, root, own=False)
        download = whole.with_name(f".dlui-{secrets.token_hex(4)}.part")  # (any name: short)
    else:
        download = path.with_name(f"{path.stem}-{secrets.token_hex(4)}.part")
    links = whole is not None  # (those in the downloads)
    jail = sandbox.Jail(
        to=ctx.reach,
        write=(sandbox.Beneath(root, download.parent, links),),
        read=(sandbox.Beneath(ctx.cache_dir, ctx.cookies),)
        if ctx.cookies and ctx.cache_dir
        else (),
        what=f"a picture's fetch for {redact(ctx.url)}",
    )
    downloading = ["--remote-time", "--max-time", "900"] if whole else []  # (the last time wins)
    if whole and rate:
        downloading += ["--limit-rate", str(rate)]
    proc = await sandbox.spawn(
        [
            *fetch_args(ctx, url, kind="image"),
            *downloading,
            *("--fail", "--max-filesize", MAX_DOWNLOAD, "--output", str(download)),
            *("--write-out", "%{http_code}\t%{content_type}", "--", url),
        ],
        jail,
        env=scrubbed_env(dict(os.environ)),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await proc.communicate()
        status, _, kind = out.decode(errors="replace").partition("\t")
        if proc.returncode == 63:  # bigger than MAX_DOWNLOAD
            return False
        if proc.returncode:
            code = int(status) if status.strip().isdigit() else 0  # (0: no answer)
            if refused and code >= 400 and previews.stale(code):  # (its link may have expired)
                await refused()
            if code in (404, 410):  # missing thumbnail: permanent (allow fallback)
                return False
            raise OSError(
                redact(err.decode(errors="replace")).strip() or f"curl: {proc.returncode}"
            )
        got = sandbox.Beneath(root, download, links)
        if await _shrink(got, path, ctx.kept_dir, idle=whole is None):
            if whole:  # where its download goes, unless a file is there already (which stays)
                await asyncio.to_thread(safefs.link, download, whole, root, safefs.LINKS)
            return True
        kind = kind.strip()
        if not kind.startswith("image/"):  # e.g. an error page: maybe next time
            raise OSError(f"got {kind or 'something'} instead of a picture")
        return False
    finally:
        if proc.returncode is None:  # stopped
            proc.kill()
            await proc.wait()
        safefs.unlink(download, root, safefs.LINKS if whole else safefs.STRICT)


async def _shrink(
    source: sandbox.Beneath | int, dest: Path, cache: Path, idle: bool = True
) -> bool:
    """Save a small copy of the picture in ``source`` (a downloaded file, or one fetched for it; or
    a file in memory: its descriptor), in ``dest`` (in dl-ui's ``cache``); False if it isn't one (or
    its decoder died of it). Decoded in a jail that reaches nothing (``shrink.py``), and reads that
    file alone; at the lowest priorities (``idle``), but where the picture is a download too
    (whole: it's kept as the download once it's found to be a picture here)."""
    here = isinstance(source, sandbox.Beneath)
    jail = sandbox.Jail(
        to=frozenset(),
        read=(source,) if here else (),
        write=(sandbox.Beneath(cache, dest.parent),),
        what="a picture's decoder",
        idle=idle,  # (viewing's: what downloads leave of the CPU and the disk; but a download's)
    )
    argv = [sys.executable, "-I", str(_SHRINK), str(source.path) if here else "-", str(dest)]
    argv += [str(SIZE), str(MAX_PIXELS)]
    given = asyncio.subprocess.DEVNULL if here else source
    code, out, err = await _decoded(argv, jail, given)
    if code == 2:  # (the disk: maybe next time)
        raise OSError(err.decode(errors="replace").strip() or "couldn't save a picture")
    if code:
        return False
    await _keep_fingerprint(out, dest, cache)
    return True


async def _decoded(
    argv: list[str], jail: sandbox.Jail, stdin: int
) -> tuple[int | None, bytes, bytes]:
    """The picture's decoder, run: its exit code, and what it printed."""
    proc = await sandbox.spawn(
        argv,
        jail,
        env=scrubbed_env(dict(os.environ)),
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await proc.communicate()
    finally:
        if proc.returncode is None:  # stopped
            proc.kill()
            await proc.wait()
    return proc.returncode, out, err


async def _keep_fingerprint(said: bytes, picture: Path, root: Path) -> None:
    """Keep the fingerprint the decoder ``said`` beside the ``picture`` it's of (without one, it's
    made again from the picture: ``refingerprint``)."""
    if not _FINGERPRINT.fullmatch(hashed := said.decode(errors="replace").strip()):
        return
    try:
        await asyncio.to_thread(safefs.write, picture.with_suffix(".phash"), root, hashed)
    except OSError:  # (a full disk, say)
        return
    tell(picture)


def tell(kept: Path) -> None:
    """A fingerprint was kept beside ``kept``: a picture's, or a clip's frames' (``frames_later``).
    Those who listen are told."""
    for told in list(_told):
        told(kept)


def frames_later(clip: Path, root: Path, start: float, what: str) -> None:
    """Fingerprint the frames a clip was cut with (``previews.keep_frames``: it was cut from
    ``start`` seconds into its video), in a thread, once it's shown: nothing waits for it, not a
    window's preview, nor the next clip's turn to be cut. Those who listen are told then. Shown
    among the running tasks as ``what`` (``framing``)."""
    task = asyncio.create_task(_frames(clip, root, start))
    _framing[clip] = Framing(task, what, time.time())

    def done(_: asyncio.Task[None]) -> None:  # (its own run alone: the clip may be cut again)
        if (under_way := _framing.get(clip)) is not None and under_way.task is task:
            del _framing[clip]

    task.add_done_callback(done)


def framing() -> dict[Path, Framing]:
    """The clips whose frames are being fingerprinted, by where each is."""
    return dict(_framing)


def stop_framing(folder: Path, clip: Path | None = None) -> None:
    """Stop fingerprinting the frames of the clips in ``folder`` (or of the one at ``clip``
    alone), as the running tasks ask: nobody's told of them (a thread can't be stopped: what it
    keeps is found as the clip's video is compared again)."""
    for kept, under_way in list(_framing.items()):
        if kept.parent == folder and clip in (None, kept):
            under_way.task.cancel()


async def frames_from(clip: Path, root: Path, start: float) -> bool:
    """Fingerprint a clip's frames from the clip itself (``previews.grays``: one cut by an older
    dl-ui, or whose fingerprinting was stopped; it was cut from ``start`` seconds into its video),
    in a thread; those who listen are told. False if it has none (kept so: not looked at again).
    Raises OSError if FFmpeg couldn't read it; TimeoutError if it took too long."""
    if not await previews.grays(clip, root):
        await asyncio.to_thread(safefs.write, clip.with_suffix(".phash"), root, "")
        return False
    if not await asyncio.to_thread(previews.keep_frames, clip, root, start):
        return False
    tell(clip)
    return True


async def _frames(clip: Path, root: Path, start: float) -> None:
    try:
        if await asyncio.to_thread(previews.keep_frames, clip, root, start):
            tell(clip)
    except Exception:  # (a bug: its frames aren't known, for now)
        log.exception("Could not fingerprint the frames of %s", clip.name)


def fingerprint(picture: Path, root: Path) -> Fingerprint | None:
    """The fingerprint of the picture kept at ``picture``; None if it has none yet."""
    with contextlib.suppress(OSError):
        said = safefs.read(picture.with_suffix(".phash"), root, limit=64)
        if said and (kept := _FINGERPRINT.fullmatch(said.decode(errors="replace").strip())):
            width, height = (int(n) if n else None for n in kept.group(2, 3))
            return Fingerprint(int(kept[1], 16), width, height)
    return None


async def refingerprint(picture: Path, root: Path) -> Fingerprint | None:
    """The fingerprint of a picture kept before pictures had them, made from it by the decoder,
    in its jail (that reads the picture alone, and writes nothing), and kept beside it; None if
    it isn't there, or isn't a picture."""
    jail = sandbox.Jail(
        to=frozenset(),
        read=(sandbox.Beneath(root, picture),),
        write=(),
        what="a picture's decoder",
        idle=True,
    )
    argv = [sys.executable, "-I", str(_SHRINK), "--hash", str(picture), str(MAX_PIXELS)]
    try:
        proc = await sandbox.spawn(
            argv,
            jail,
            env=scrubbed_env(dict(os.environ)),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:  # (gone: its job removed, say)
        return None
    try:
        out, _ = await proc.communicate()
    finally:
        if proc.returncode is None:  # stopped
            proc.kill()
            await proc.wait()
    if proc.returncode:
        return None
    await _keep_fingerprint(out, picture, root)
    return fingerprint(picture, root)


async def measure(file: Path, picture: Path, root: Path, cache: Path) -> Fingerprint | None:
    """The fingerprint of a downloaded picture (``file``, in the downloads: ``root``), kept where
    its small copy's would be (beside ``picture``, in dl-ui's ``cache``), as making that copy keeps
    it, without making it: in the decoder's jail, which reads the file alone (its links in the
    downloads too) and writes nothing, at the lowest priorities. None if it isn't a picture
    (or isn't there)."""
    jail = sandbox.Jail(
        to=frozenset(),
        read=(sandbox.Beneath(root, file, True),),
        write=(),
        what="a picture's decoder",
        idle=True,
    )
    argv = [sys.executable, "-I", str(_SHRINK), "--measure", str(file), str(SIZE)]
    try:
        proc = await sandbox.spawn(
            [*argv, str(MAX_PIXELS)],
            jail,
            env=scrubbed_env(dict(os.environ)),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:  # (gone meanwhile)
        return None
    try:
        out, _ = await proc.communicate()
    finally:
        if proc.returncode is None:  # stopped
            proc.kill()
            await proc.wait()
    if proc.returncode:
        return None
    makedirs(picture.parent, cache)
    await _keep_fingerprint(out, picture, cache)
    return fingerprint(picture, cache)
