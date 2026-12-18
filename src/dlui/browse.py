"""The download folder, looked through from the page: its folders, and each file shown as the
browser shows it (each browser what it can).

Nothing outside the download folder is reached this way, nor anything hidden in it (a name that
starts with "."), dl-ui's own folder (.dl-ui: its logs, pictures and partial files) among them:
not by "..", nor by a link that points out of it or into a hidden one. The tools write the
download folder, and could swap a folder in it for a link at any moment: so a path is opened
once (``safefs``: links that stay in the folder alone), and what's opened is checked, then used,
by its file descriptor; never the path again.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import re
import stat
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from dlui import safefs

log = logging.getLogger(__name__)

# What a file is shown as, by its extension: pictures, videos, music, PDFs and pages, which
# browsers show as they are. Other files that read as text are shown as text.
SHOWN = {
    **dict.fromkeys((".mp4", ".m4v"), "video/mp4"),
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    **dict.fromkeys((".opus", ".ogg", ".oga"), "audio/ogg"),
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    **dict.fromkeys((".jpg", ".jpeg", ".jpe"), "image/jpeg"),
    ".png": "image/png",
    ".apng": "image/apng",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".jxl": "image/jxl",
    **dict.fromkeys((".heic", ".heif"), "image/heic"),
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
}
# Text by its extension, whatever's in it (a script: as text, never run).
TEXT = frozenset(
    ".txt .text .log .md .markdown .rst .json .jsonl .ndjson .csv .tsv .xml .yaml .yml .toml"
    " .ini .cfg .conf .nfo .srt .vtt .ass .ssa .lrc .description .m3u .m3u8 .cue .url .css .js"
    " .mjs .sh .py .diff .patch .sfv .md5 .sha1 .sha256".split()
)
# Pages, and SVG pictures opened as pages (in a tab), are shown as their text, never as pages:
# Chrome fetches what a page's links name to prerender, whatever its policy says, sandboxed
# or not (as Chrome 158 was seen to do: from an SVG's too), from the browser's own address,
# around every proxy. An SVG is a picture where it's one alone (an <img>'s: Sec-Fetch-Dest).
PAGES = frozenset({".html", ".htm"})
SVG = ".svg"
PICTURES = frozenset({"image", "empty"})  # (empty: fetch(), the viewer's HEAD asking its type)
TEXT_HEAD = 8192  # read of a file of another extension, to tell whether it's text
# Control characters in text: none but these (a log's colors, say), and those only now and then.
CONTROLS = bytes(sorted(set(range(32)) - set(b"\t\n\v\f\r\x1b")))

# A file opened by itself (its address in a tab) is a page of no site's: whatever it holds (a
# page, a script) can't run as dl-ui, nor fetch anything but from dl-ui (its pictures, say).
INERT = "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'self' 'unsafe-inline'"
SANDBOX = f"sandbox; {INERT}"


def policy(media_type: str) -> str:
    """A shown file's ``Content-Security-Policy``: SANDBOX, but for a PDF, which Safari doesn't
    show sandboxed. A PDF doesn't run as a page (its type is fixed: nosniff), and its scripts
    run in the PDF viewer's own sandbox, with no way to the network as it opens (as Chrome 158
    was seen to do: scripts that ask for one, as a PDF opens, get none)."""
    return INERT if media_type == "application/pdf" else SANDBOX


def _ext(name: str) -> str:
    """A file's extension, as what it is: a partial file's (``.part``, as yt-dlp and gallery-dl
    write one as they download it), the one before that."""
    stem, ext = os.path.splitext(name)
    return (os.path.splitext(stem)[1] if ext.lower() == ".part" else ext).lower()


def kind(name: str) -> str | None:
    """What a file is, by its name alone: "image", "video", "audio", "pdf", "page" (shown as
    its text) or "text"; None for others (some of them text all the same: see media_type)."""
    ext = _ext(name)
    if ext in TEXT:
        return "text"
    if ext in PAGES:
        return "page"
    if ext == SVG:
        return "image"
    if not (shown := SHOWN.get(ext)):
        return None
    return "pdf" if shown == "application/pdf" else shown.split("/")[0]


def media_type(name: str, fd: int, dest: str | None = None) -> str | None:
    """What a file is shown as (its ``Content-Type``), or None if it isn't: a picture, a video,
    music or a PDF by its extension (its ``name``'s), an SVG picture where it's one alone
    (``dest``: the request's ``Sec-Fetch-Dest``, PICTURES); else text, by its extension (a
    page's too) or if its start reads as text (no NULs, hardly a control character): UTF-8 if
    it reads as that, else as the web reads old text (Windows-1252). Its start is read from
    ``fd``."""
    ext = _ext(name)
    if ext == SVG and dest in PICTURES:
        return "image/svg+xml"
    if shown := SHOWN.get(ext):
        return shown
    charset = _charset(fd)
    if charset is None and not (ext in TEXT or ext in PAGES or ext == SVG):
        return None
    return f"text/plain; charset={charset or 'windows-1252'}"


def _charset(fd: int) -> str | None:
    """A file's charset if it reads as text, else None."""
    try:
        head = os.pread(fd, TEXT_HEAD, 0)
    except OSError:
        return None
    if b"\0" in head or 100 * (len(head) - len(head.translate(None, CONTROLS))) > len(head):
        return None
    try:
        head.decode()
    except UnicodeDecodeError as e:
        if len(head) < TEXT_HEAD or e.start < len(head) - 3:  # (not a character cut short)
            return "windows-1252"
    return "utf-8"


def hidden(path: Path, base: Path) -> bool:
    """Whether ``path`` (a real one: no links on its way) is out of ``base``, or hidden in it."""
    if path == base:
        return False
    return not path.is_relative_to(base) or any(
        part.startswith(".") for part in path.relative_to(base).parts
    )


@contextlib.contextmanager
def _opened(base: Path, rel: str, flags: int) -> Iterator[tuple[int, Path] | None]:
    """``rel`` ("a/b/c.mp4", as the page names it) in ``base`` (a real path), opened once: its
    descriptor and where it really is (closed after); None if it isn't there, or is out of
    ``base`` or hidden in it (or a link on its way points there)."""
    parts = PurePosixPath(rel).parts
    if "\0" in rel or rel.startswith("/") or any(part.startswith(".") for part in parts):
        yield None
        return
    try:
        fd = safefs.opened(base.joinpath(*parts), base, flags, resolve=safefs.LINKS)
    except (OSError, ValueError):  # (not there; links in a loop, or out of it)
        yield None
        return
    try:
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
        yield None if hidden(real, base) else (fd, real)
    finally:
        os.close(fd)


def resolve(base: Path, rel: str) -> Path | None:
    """Where ``rel`` ("a/b/c.mp4", as the page names it) in ``base`` (a real path) really is,
    if it's there: None if it isn't, or is out of it or hidden in it (or a link on its way
    points there)."""
    with _opened(base, rel, os.O_PATH) as found:
        return found and found[1]


# In-progress and temporary files written by the tools while downloading or paused:
#   - .part, .part-Frag<N>, .part-Frag<N>.part (yt-dlp, gallery-dl, opendir)
#   - .ytdl (yt-dlp fragment resume state)
#   - " [<id>].f<fmt>.<ext>" and " [<id>].temp.<ext>" (yt-dlp unmerged streams / FFmpeg remux)
#   - .partial.<YYYYMMDD-HHMMSS> (curl -J retry backup)
_PARTIAL = re.compile(
    r"(?:\.part(?:-Frag\d+(?:\.part)?)?|\.ytdl|\.partial\.\d{8}-\d{6}"
    r"| \[[^\]]+\]\.(?:f[\w+=-]+|temp)\.[A-Za-z0-9]+)$",
    re.I,
)
_HIDDEN_PARTIAL = (".dl-ui-held-", ".megatmp.")


def is_partial(name: str) -> bool:
    """Whether ``name`` is an in-progress or temporary file left by a download tool."""
    return bool(_PARTIAL.search(name))


def _partial_only(base: Path, path: Path) -> bool:
    """Whether ``path`` (a real folder in ``base``) holds only partial/temp files (or folders
    that themselves hold only partial/temp files) and no completed files. A truly empty folder
    returns False so user-created or emptied folders remain visible."""
    saw_partial = False
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            fd = safefs.opened(cur, base, _LISTED)
        except (OSError, ValueError):
            return False
        has_any = False
        try:
            with os.scandir(fd) as listed:
                for entry in listed:
                    name = entry.name
                    if not _named(name):
                        continue
                    if name.startswith("."):
                        if name.startswith(_HIDDEN_PARTIAL):
                            saw_partial = has_any = True
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        has_any = True
                        stack.append(cur / name)
                    elif stat.S_ISREG(info.st_mode):
                        has_any = True
                        if is_partial(name):
                            saw_partial = True
                        else:
                            return False
                    elif stat.S_ISLNK(info.st_mode):
                        return False
        except OSError:
            return False
        finally:
            os.close(fd)
        if not has_any and cur != path:
            return False
    return saw_partial


def folder(base: Path, rel: str) -> list[dict[str, Any]] | None:
    """What the folder at ``rel`` in ``base`` (a real path) holds, but what's hidden or partial:
    its folders, then its files, by name; None if there's no such folder."""
    with _opened(base, rel, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK) as found:
        if found is None:
            return None
        fd, real = found
        entries = []
        with os.scandir(fd) as listed:
            for entry in listed:
                name = entry.name
                if name.startswith(".") or not _named(name):
                    continue
                try:
                    info = _entry(base, real, name) if entry.is_symlink() else entry.stat()
                except OSError:  # (a link to nothing, in a loop, out or hidden; gone meanwhile)
                    continue
                if info is None:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    target = (
                        resolve(base, f"{rel}/{name}" if rel else name)
                        if entry.is_symlink()
                        else real / name
                    )
                    if target is not None and _partial_only(base, target):
                        continue
                    entries.append(described(name, info))
                elif stat.S_ISREG(info.st_mode) and not is_partial(name):
                    entries.append(described(name, info))  # (no pipes, sockets or devices)
    entries.sort(key=lambda entry: (not entry.get("folder"), entry["name"].casefold()))
    return entries


def stamp(info: os.stat_result) -> str:
    """When a file last changed, as listings say: "2026-12-16T10:00:00+00:00"."""
    return datetime.fromtimestamp(info.st_mtime, UTC).isoformat(timespec="seconds")


def stamp_at(ts: float) -> str:
    """A POSIX timestamp in UTC with microsecond precision (for download completion ordering)."""
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="microseconds")


def described(name: str, info: os.stat_result) -> dict[str, Any]:
    """A folder or a file (``info``: what it is) as listings give it."""
    if stat.S_ISDIR(info.st_mode):
        return {"name": name, "folder": True, "modified": stamp(info)}
    return {
        "name": name,
        "size": info.st_size,
        "modified": stamp(info),
        "saved": stamp_at(info.st_ctime),
        "kind": kind(name),
    }


_LISTED = os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK


class FolderTotal(NamedTuple):
    """A folder's recursive byte size, file count, and latest file completion timestamp."""

    size: int
    files: int
    saved: float | None = None


def totals(base: Path) -> dict[str, FolderTotal]:
    """How big each folder of ``base`` (a real path) is, how many files it has, and the latest
    completion timestamp (``st_ctime``) across all its subfolders and files: by its path there
    ("a/b"; "" for ``base`` itself). Hidden and partial files aren't counted, nor anything
    through a link (a link's own folder is counted where it is), nor what's in a folder that
    can't be read."""
    own: dict[str, list[Any]] = {}
    order: list[str] = []  # each folder before those in it
    stack = [""]
    while stack:
        rel = stack.pop()
        order.append(rel)
        own[rel] = counted = [0, 0, None]
        try:
            fd = safefs.opened(base / rel if rel else base, base, _LISTED)
        except (OSError, ValueError):  # (gone meanwhile, or not to be read)
            continue
        try:
            with os.scandir(fd) as listed:
                for entry in listed:
                    name = entry.name
                    if name.startswith(".") or not _named(name):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(f"{rel}/{name}" if rel else name)
                        elif entry.is_file(follow_symlinks=False) and not is_partial(name):
                            info = entry.stat(follow_symlinks=False)
                            counted[0] += info.st_size
                            counted[1] += 1
                            if counted[2] is None or info.st_ctime > counted[2]:
                                counted[2] = info.st_ctime
                    except OSError:  # (gone meanwhile)
                        continue
        except OSError:
            pass
        finally:
            os.close(fd)
    for rel in reversed(order):  # (a folder's after those in it: theirs are its own by then)
        if rel:
            up = own[rel.rpartition("/")[0]]
            up[0] += own[rel][0]
            up[1] += own[rel][1]
            if (child_saved := own[rel][2]) is not None and (up[2] is None or child_saved > up[2]):
                up[2] = child_saved
    return {rel: FolderTotal(size, files, saved) for rel, (size, files, saved) in own.items()}


SEARCHED = 1000  # names found at most
SEARCH_TIME = 3.0  # s spent looking at most


def search(base: Path, rel: str, needle: str) -> tuple[list[dict[str, Any]], bool] | None:
    """The names that hold ``needle`` (whatever its case) in the folder at ``rel`` in ``base``
    (a real path) and in its folders, all the way down, the nearest first: up to SEARCHED
    of them, each as ``folder()`` lists it, with ``path``, the folder it's in from ``rel``
    ("" for that one); and whether there were more (or looking took too long). None if there's
    no such folder. Hidden and partial files (and partial-only folders) aren't listed, nor
    anything through a link."""
    limit = SEARCHED
    with _opened(base, rel, _LISTED) as found:
        if found is None:
            return None
        top = found[1]
    needle = needle.casefold()
    hits: list[dict[str, Any]] = []
    until = time.monotonic() + SEARCH_TIME
    queue: collections.deque[str] = collections.deque([""])
    while queue:
        sub = queue.popleft()
        cur = top / sub if sub else top
        try:  # (no link on its way from the download folder: ``top`` is where it really is)
            fd = safefs.opened(cur, base, _LISTED)
        except (OSError, ValueError):
            continue
        try:
            with os.scandir(fd) as listed:
                for entry in sorted(listed, key=lambda e: e.name.casefold()):
                    name = entry.name
                    if name.startswith(".") or not _named(name):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if _partial_only(base, cur / name):
                            continue
                        queue.append(f"{sub}/{name}" if sub else name)
                    elif not stat.S_ISREG(info.st_mode) or is_partial(name):
                        continue
                    if needle in name.casefold():
                        if len(hits) == limit:
                            return hits, True
                        hits.append({**described(name, info), "path": sub})
        except OSError:
            pass
        finally:
            os.close(fd)
        if time.monotonic() > until:
            return hits, bool(queue)
    return hits, False


TOTALS_FRESH = 10.0  # s a walk's totals are kept at least (or five times as long as it took)


class Totals:
    """Each folder's size and number of files (``totals``), from one walk of the download
    folder in a thread, kept a while and walked again in the background once they're asked for
    after that, or after ``changed``. Asked for, they're the last walk's, at once: none at
    first, until the first walk is done."""

    def __init__(self, base: Path) -> None:
        self.base = base  # (a real path)
        self._found: dict[str, FolderTotal] = {}
        self._next = 0.0  # when they're to be walked again (monotonic)
        self._walk: asyncio.Task[None] | None = None

    def get(self) -> dict[str, FolderTotal]:
        if self._walk is None and time.monotonic() >= self._next:
            self._walk = asyncio.create_task(self._walked())
        return self._found

    def changed(self) -> None:
        """Something in the download folder was moved or deleted: walk it again, next time."""
        self._next = 0.0

    async def _walked(self) -> None:
        began = time.monotonic()
        try:
            self._found = await asyncio.to_thread(totals, self.base)
        except Exception:  # (a bug: logged; the last ones meanwhile)
            log.exception("couldn't count what the download folder's folders hold")
        finally:
            self._next = time.monotonic() + max(TOTALS_FRESH, 5 * (time.monotonic() - began))
            self._walk = None

    async def stop(self) -> None:
        if self._walk:
            self._walk.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._walk


def _entry(base: Path, real: Path, name: str) -> os.stat_result | None:
    """What a link in the folder (really at ``real``) is of, if that's in ``base`` and not
    hidden there; None if it isn't."""
    fd = safefs.opened(real / name, base, os.O_PATH, resolve=safefs.LINKS)
    try:
        if hidden(Path(os.readlink(f"/proc/self/fd/{fd}")), base):
            return None
        return os.fstat(fd)
    finally:
        os.close(fd)


def opened(base: Path, rel: str) -> tuple[int, os.stat_result] | None:
    """The regular file at ``rel`` in ``base`` (a real path), opened to be shown: its
    descriptor (the caller's to close) and what it is; None if there's none there (or out of
    ``base``, hidden, or a pipe or a device)."""
    with _opened(base, rel, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY) as found:
        if found is None:
            return None
        info = os.fstat(found[0])
        return (os.dup(found[0]), info) if stat.S_ISREG(info.st_mode) else None


def _named(name: str) -> bool:
    """Whether a name is text (UTF-8, as the page names it): not bytes that aren't."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return True
