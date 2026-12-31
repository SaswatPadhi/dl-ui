"""The download folder, looked through from the page: its folders, and each file shown as the
browser shows it (each browser what it can).

Nothing outside the download folder is reached this way, nor dl-ui's own folders in it
(``OURS``: its pictures and clips, its trash): not by "..", nor by a link that points out of it
or into one of those. The tools write the download folder, and could swap a folder in it for a
link at any moment: so a path is opened once (``safefs``: links that stay in the folder alone),
and what's opened is checked, then used, by its file descriptor; never the path again. Hidden
names (that start with ".") and what the tools are still writing are listed when asked for.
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
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from dlui import safefs
from dlui.downloaders import ids, ytdlp
from dlui.media import unpack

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
    """A file's extension, as what it is: a partial file's (``.part``, or ``.<tag>.part``: see
    ``partials``), the one before that."""
    stem, ext = os.path.splitext(name)
    return (os.path.splitext(_TAGGED.sub("", stem))[1] if ext.lower() == ".part" else ext).lower()


def kind(name: str) -> str | None:
    """What a file is, by its name alone: "image", "video", "audio", "pdf", "page" (shown as
    its text), "text" or "archive" (opened as a folder: ``archives``); None for others (some of
    them text all the same: see media_type)."""
    ext = _ext(name)
    if ext in TEXT:
        return "text"
    if ext in PAGES:
        return "page"
    if ext == SVG:
        return "image"
    if not (shown := SHOWN.get(ext)):
        return "archive" if unpack.is_archive(name) else None
    return "pdf" if shown == "application/pdf" else shown.split("/")[0]


def media_type(name: str, start: int | Callable[[], bytes], dest: str | None = None) -> str | None:
    """What a file is shown as (its ``Content-Type``), or None if it isn't: a picture, a video,
    music or a PDF by its extension (its ``name``'s), an SVG picture where it's one alone
    (``dest``: the request's ``Sec-Fetch-Dest``, PICTURES); else text, by its extension (a
    page's too) or if its start reads as text (no NULs, hardly a control character): UTF-8 if
    it reads as that, else as the web reads old text (Windows-1252). Its start is read from
    ``start``, its descriptor, or what gives it."""
    ext = _ext(name)
    if ext == SVG and dest in PICTURES:
        return "image/svg+xml"
    if shown := SHOWN.get(ext):
        return shown
    charset = _charset(start)
    if charset is None and not (ext in TEXT or ext in PAGES or ext == SVG):
        return None
    return f"text/plain; charset={charset or 'windows-1252'}"


def needs_start(name: str, dest: str | None = None) -> bool:
    """Whether ``media_type`` reads a file's start, called ``name``."""
    ext = _ext(name)
    return ext not in SHOWN and not (ext == SVG and dest in PICTURES)


def _charset(start: int | Callable[[], bytes]) -> str | None:
    """A file's charset if it reads as text, else None."""
    try:
        head = os.pread(start, TEXT_HEAD, 0) if isinstance(start, int) else start()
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


def downloads_path(path: str, root: Path) -> str | None:
    """A tool's word for where a file is, as the downloads name it ("a/b.jpg"), if it's in them
    (as it's written; the downloads as they're named, or as they really are); else None."""
    for top in (os.path.normpath(root), os.path.realpath(root)):
        full = os.path.normpath(os.path.join(top, path))
        if full.startswith(os.path.join(top, "")):
            return os.path.relpath(full, top)
    return None


def within(path: str, folder: str) -> bool:
    """Whether ``path`` is ``folder`` or in it (both as the downloads name them: "a/b")."""
    return path == folder or path.startswith(f"{folder}/")


# dl-ui's own folders at the downloads' top, never listed nor reached: its trash (trash_fs.TRASH),
# and its pictures and clips from before 4.0, till they're moved (JobManager._move_kept)
OURS = frozenset({".dl-ui", ".trash"})


def walled(path: Path, base: Path) -> bool:
    """Whether ``path`` (a real one: no links on its way) is out of ``base``, or in dl-ui's own
    folders there (``OURS``)."""
    if path == base:
        return False
    return not path.is_relative_to(base) or path.relative_to(base).parts[0] in OURS


@contextlib.contextmanager
def _opened(base: Path, rel: str, flags: int) -> Iterator[tuple[int, Path] | None]:
    """``rel`` ("a/b/c.mp4", as the page names it) in ``base`` (a real path), opened once: its
    descriptor and where it really is (closed after); None if it isn't there, or is out of
    ``base`` or in dl-ui's own folders there (or a link on its way points there)."""
    parts = PurePosixPath(rel).parts
    if "\0" in rel or rel.startswith("/") or ".." in parts or (parts and parts[0] in OURS):
        yield None
        return
    try:
        fd = safefs.opened(base.joinpath(*parts), base, flags, resolve=safefs.LINKS)
    except (OSError, ValueError):  # (not there; links in a loop, or out of it)
        yield None
        return
    try:
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
        yield None if walled(real, base) else (fd, real)
    finally:
        os.close(fd)


def resolve(base: Path, rel: str) -> Path | None:
    """Where ``rel`` ("a/b/c.mp4", as the page names it) in ``base`` (a real path) really is,
    if it's there: None if it isn't, or is out of it or in dl-ui's own folders there (or a link
    on its way points there)."""
    with _opened(base, rel, os.O_PATH) as found:
        return found and found[1]


# What the tools are still writing, or working on, hidden from listings and not counted. By
# their names alone (whatever their case):
#   <file>.part, <file>.part-Frag<N>, <file>.part-Frag<N>.part   being written: yt-dlp's (its
#       fragments too), gallery-dl's ("<name>.part" if its extension isn't known yet), an open
#       directory's ("<file>.<tag>.part")
#   <file>.ytdl          yt-dlp's progress through a file's fragments
#   <file>.partial.<YYYYMMDD-HHMMSS>   curl's, set aside as it starts over
#   .megatmp.<handle>    megatools'; and ".dl-ui-held-<token>", dl-ui's, a removed download's
#                        (hidden anyway: they keep a folder holding nothing else from listing)
# And yt-dlp's work on a video, "<S>.<ext>", which a finished file may be named like (say,
# "Album [Live].flac.cue"): by its name alone where <S> is as dl-ui names yt-dlp's files
# ("<title> [<id>]"), else only beside more of the same work, as yt-dlp leaves it (the first
# that fits):
#   <S>.temp.<ext>, <S>.keyframes.temp.<ext>   FFmpeg's, a video's or its subtitles': beside
#                        <S>.<ext>, <S>'s download, its streams or <S>.uncut/.orig
#   <S>.temp, <S>.info.json.temp   FFmpeg's on a file without an extension, the info to embed:
#                        beside anything of <S>'s
#   <S>.uncut.<ext>, <S>.orig.<ext>   set aside, before SponsorBlock's cuts and before audio is
#                        converted: beside FFmpeg's <S>.temp.<ext>
#   <S>.meta             chapters, for FFmpeg to embed: beside FFmpeg's <S>.temp.<ext>
#   <S>.f<format>.<ext>  a stream to be merged, its format an id as sites' are (a number first,
#                        or "hls-", "dash-", "http_", ...; else a finished file): beside another
#                        of <S>'s, <S>'s download or FFmpeg's <S>.temp.<ext> (as dl-ui names it:
#                        alone too, as a merge that failed leaves it)
# And what goes with a video that yt-dlp has begun and not finished (as dl-ui's note of it says:
# ``ytdlp.undone``), whatever's beside it: its picture and subtitles, which come first, to be
# embedded (<S>.webp, <S>.en.vtt), but no video or sound.
# (yt-dlp: utils.prepend_extension, downloader/common.py and fragment.py, postprocessor/; a
# format id has no spaces, ",", "/", "+", brackets or parentheses: YoutubeDL._sanitize_format)
_TAGGED = re.compile(r"\.[0-9a-f]{10}$")  # (dl-ui's own mark of whose a partial file is)
_OWN = re.compile(r"(?:\.part(?:-Frag\d+(?:\.part)?)?|\.ytdl|\.partial\.\d{8}-\d{6})$", re.I)
_OWN_TAIL = 32  # (its longest name: the end of a name, at most)
_OWN_HIDDEN = (".dl-ui-held-", ".megatmp.")
_MEDIA = frozenset(
    [ext for ext, shown in SHOWN.items() if shown.startswith(("video/", "audio/"))]
    + ".flv .f4v .3gp .ts .m2ts .avi .wmv .wma .mka .mpg .mpeg .alac .ac3 .mp2".split()
)
_SUBTITLES = frozenset(".vtt .srt .ass .ssa .lrc .ttml .dfxp .sbv .srv1 .srv2 .srv3 .json3".split())
_WORK = (  # (what; in its name; its name; its extension, one of: the first that fits)
    ("temp", ".temp.", r"(?P<stem>.+?)(?:\.keyframes)?\.temp(?P<ext>\.\w+)", _MEDIA | _SUBTITLES),
    ("info", ".temp", r"(?P<stem>.+?)(?:\.info\.json)?\.temp", {".temp"}),
    ("aside", ".uncut.", r"(?P<stem>.+)\.uncut(?P<ext>\.\w+)", _MEDIA | _SUBTITLES),
    ("aside", ".orig.", r"(?P<stem>.+)\.orig(?P<ext>\.\w+)", _MEDIA | _SUBTITLES),
    ("meta", ".meta", r"(?P<stem>.+)\.meta", {".meta"}),
    ("stream", ".f", r"(?P<stem>.+)\.f(?P<form>[^\s,/\\+\[\]()]+)(?P<ext>\.\w+)", _MEDIA),
)
_BY_EXT: dict[str, list[tuple[str, str, re.Pattern[str]]]] = {}  # (those a last extension allows)
for what_, mark_, named_, exts_ in _WORK:
    for ext_ in exts_:
        _BY_EXT.setdefault(ext_, []).append((what_, mark_, re.compile(named_, re.A)))
# By a name's last extension: whether it may be one of _OWN's, and what of yt-dlp's work it may be
_LASTS = {  # (and one pattern for all the marks of what it may be)
    last: (
        last in (".part", ".ytdl"),
        re.compile("|".join(sorted({re.escape(m) for _, m, _ in _BY_EXT.get(last, [])})) or "$^"),
        _BY_EXT.get(last, []),
    )
    for last in {*_BY_EXT, ".part", ".ytdl"}
}
del what_, mark_, named_, exts_, ext_
_NAMED = re.compile(r" \[[^\]]+\]$")  # (as dl-ui names yt-dlp's files: "<title> [<id>]")
_FORMAT = re.compile(  # (a site's format id, as most are: a number first, or a protocol's)
    r"\d|(?:hls|dash|https?|mp4|webm|m4a|m3u8|rtmp|video|audio|h26[45]|hevc|vp9|av1)[-_]", re.I
)


class _Work(NamedTuple):
    what: str
    stem: str  # (the video's name, without its extension)
    ext: str  # (".mp4"; "" for none)
    form: str  # (a stream's format)


def _matched(name: str, work: list[tuple[str, str, re.Pattern[str]]]) -> _Work | None:
    for what, mark, pattern in work:
        if mark in name and (found := pattern.fullmatch(name)):
            parts = found.groupdict()
            return _Work(what, parts["stem"], parts.get("ext") or "", parts.get("form") or "")
    return None


def _work(name: str) -> _Work | None:
    """What of yt-dlp's work on a video a name may be (``_WORK``); None if it's none."""
    return _matched(name, _BY_EXT.get(name[name.rfind(".") :].lower(), []))


OWN, SURE = 0, 1  # (a name by itself: one of the tools' own partial files'; a finished file's)


def _by_itself(name: str, undone: Collection[str] = ()) -> int | _Work:
    """What a name is by itself: the tools' work, whatever's beside it (``OWN``: their own
    partial files, yt-dlp's streams and FFmpeg's as dl-ui names them, and what goes with a video
    ``undone``), a finished file's whatever's beside it (``SURE``), or what of yt-dlp's work on a
    video it may be."""
    if name[0] == "." and name.startswith(_OWN_HIDDEN):
        return OWN
    last = name[name.rfind(".") :].lower()
    if undone and last not in _MEDIA:
        stem = name.rpartition(".")[0]
        if stem in undone or stem.rpartition(".")[0] in undone:
            return OWN
    if (known := _LASTS.get(last)) is None:  # (but _OWN's .part-FragN, and curl's time)
        if (last[9:10] == "-" or last.startswith(".part-frag")) and _OWN.search(
            name, max(0, len(name) - _OWN_TAIL)
        ):
            return OWN
        return SURE
    own, marks, kinds = known
    if own and _OWN.search(name, max(0, len(name) - _OWN_TAIL)):
        return OWN
    if not marks.search(name) or (work := _matched(name, kinds)) is None:
        return SURE
    if work.what == "stream" and not _FORMAT.match(work.form):
        return SURE  # (no site's format)
    if work.what in ("stream", "temp") and _NAMED.search(work.stem):
        return OWN
    return work


def finished(name: str, undone: Collection[str] = ()) -> bool:
    """Whether a file's name says by itself that it's finished, whatever's beside it (else it
    takes the names there: ``partials``)."""
    return _by_itself(name, undone) == SURE


def partials(names: Iterable[str], undone: Collection[str] = ()) -> set[str]:
    """Those of a folder's ``names`` (its files, hidden ones too) that the tools are still
    writing, or working on, as the comment above says (``undone``: yt-dlp's videos): all at once,
    as some are told by what's beside them."""
    own: list[str] = []
    others: list[str] = []
    seen: list[tuple[str, _Work]] = []
    for name in names:
        if (sort := _by_itself(name, undone)) == OWN:
            own.append(name)
        else:
            others.append(name)
            if sort != SURE:
                seen.append((name, sort))
    return _judged(own, others, seen)


def _judged(own: list[str], others: list[str], seen: list[tuple[str, _Work]]) -> set[str]:
    """``partials``, of a folder's files sorted out by themselves (``_by_itself``): the tools'
    ``own``, the ``others``, and of those, what may be yt-dlp's work, as ``seen``."""
    found = set(own)
    if not seen:  # (the tools' own, and finished files: nothing to tell by what's beside it)
        return found
    if not own and all(work.what in ("aside", "meta") for _, work in seen):
        return found  # (beside no FFmpeg's work: finished files)
    there = set(others)
    busy: set[str] = set()  # videos (named without their extensions) being written
    for name in own:
        if name.startswith(_OWN_HIDDEN):
            continue
        whole = _OWN.sub("", name)  # (the file it's being written as; or yt-dlp's, by its name)
        work = _work(whole)
        busy.add(work.stem if work else whole.rpartition(".")[0] or whole)
        if work:
            seen.append((whole, work))  # (more of a video's work: another stream, FFmpeg's)
    streams: dict[str, set[str]] = collections.defaultdict(set)  # each video's, by format
    doing: dict[str, set[str]] = collections.defaultdict(set)  # what's done to each one
    for _, work in seen:
        doing[work.stem].add(work.what)
        if work.what == "stream" and _FORMAT.match(work.form):
            streams[work.stem].add(work.form)
    temps = {(work.stem, work.ext) for _, work in seen if work.what == "temp"}
    for name, work in seen:
        if name not in there:
            continue
        stem, ext = work.stem, work.ext
        if work.what == "temp":
            ours = (
                f"{stem}{ext}" in there or stem in busy or bool(doing[stem] & {"stream", "aside"})
            )
        elif work.what == "info":
            ours = (
                stem in busy
                or bool(doing[stem] - {"info"})
                or any(
                    other == stem or (other != name and other.startswith(f"{stem}."))
                    for other in there
                )
            )
        elif work.what in ("aside", "meta"):
            ours = (stem, ext) in temps if work.what == "aside" else "temp" in doing[stem]
        else:  # (a stream: its format an id, as sites' are)
            ours = len(streams[stem]) > 1 or stem in busy or "temp" in doing[stem]
        if ours:
            found.add(name)
    return found


BUSY = 60.0  # s: a partial file changed so lately, or another of the same file's, is being written


def _stem(name: str) -> str:
    """What a partial file (``partials``) is a part of: the file it's being written as ("x.mp4"'s
    "x"), or yt-dlp's video ("T [id]"); megatools' own, or a removed download's held, itself."""
    if name.startswith(_OWN_HIDDEN):
        return name
    whole = _OWN.sub("", name)
    if work := _work(whole):
        return work.stem
    stem, _, ext = whole.rpartition(".")
    if f".{ext.lower()}" in _SUBTITLES:  # ("T [id].en.vtt")
        stem = stem.rpartition(".")[0] or stem
    return stem or whole


def busy(partial: dict[str, float], writing: Collection[str], now: float) -> set[str]:
    """Of a folder's partial files (``partial``: their names, and when each last changed), those
    still being written or worked on: those its downloads are writing now (``writing``: names in
    the folder), and every one of the same file's (``_stem``) as one of those, or as one that
    changed in the last BUSY s (yt-dlp's streams as they're merged, say). The others are left
    over: a download's that stopped, or failed, or was removed."""
    stems = {_stem(name) for name in writing}
    stems.update(_stem(name) for name, when in partial.items() if now - when < BUSY)
    return {name for name in partial if name in writing or _stem(name) in stems}


def hides(name: str) -> bool:
    """Whether a file is a hidden one, by its name: a dot first, or it's there for the ID of the
    archive beside it (``ids.beside``), which goes where that goes (``trash_fs``)."""
    return name[0] == "." or ids.whose(name) is not None


def _partial_only(
    base: Path, path: Path, hidden: bool = False, undone: Collection[str] = ()
) -> bool:
    """Whether ``path`` (a real folder in ``base``) holds only what the tools are still writing
    (``partials``), in it and in its folders all the way down: something, and no finished file
    (looked for no further than the first that's surely one); a hidden file is one only where
    ``hidden`` ones are shown. A truly empty one is listed (made or emptied by hand), as is one
    with a link in it."""
    saw = False
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            fd = safefs.opened(cur, base, _LISTED)
        except (OSError, ValueError):
            return False
        own: list[str] = []
        others: list[str] = []
        seen: list[tuple[str, _Work]] = []
        anything = False
        try:
            with os.scandir(fd) as listed:
                for entry in listed:
                    name = entry.name
                    if not _named(name) or (cur == base and name in OURS):
                        continue
                    if hides(name) and not hidden:
                        if name.startswith(_OWN_HIDDEN):
                            saw = anything = True
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            anything = True
                            stack.append(cur / name)
                        elif entry.is_file(follow_symlinks=False):
                            anything = True
                            if (sort := _by_itself(name, undone)) == SURE:
                                return False
                            if sort == OWN:
                                own.append(name)
                            else:
                                others.append(name)
                                seen.append((name, sort))
                        elif entry.is_symlink():
                            return False
                    except OSError:  # (gone meanwhile)
                        continue
        except OSError:
            return False
        finally:
            os.close(fd)
        if not anything and cur != path:
            return False
        if seen and len(_judged(own, others, seen)) < len(own) + len(others):
            return False  # (finished, by what's beside it)
        saw = saw or bool(own or others)
    return saw


def _unfinished(
    base: Path,
    path: Path,
    rel: str,
    finished: dict[str, str] | None,
    hidden: bool = False,
    undone: Collection[str] = (),
) -> bool:
    """Whether a folder holds only what the tools are still writing (``_partial_only``, as it's
    shown: ``hidden`` ones too, or not): not looked in where a finished file the downloads' last
    walk found in it (``finished``: by the folders' paths in ``base``, ``rel`` this one's) is
    still there."""
    if finished and (file := finished.get(rel)):
        with contextlib.suppress(OSError, ValueError):
            if safefs.exists(base / file, base):
                return False
    return _partial_only(base, path, hidden, undone)


HIDDEN, PARTIAL = 1, 2  # what's listed when asked for: hidden names, what the tools still write


class Listed(list[dict[str, Any]]):
    """What a folder holds (``folder``), or a search finds (``search``), as it's shown; and how
    many there are (``counts``: ``all``, and of those, ``hidden`` ones and ``partial`` ones, the
    tools' work), shown or not."""

    counts: dict[str, int]


def _marked(entry: dict[str, Any], what: int, written: set[str]) -> dict[str, Any]:
    """An entry shown that says what it is: "hidden", "partial" (``what``), and a file still
    being ``written``, "writing"."""
    if what & HIDDEN:
        entry["hidden"] = True
    if what & PARTIAL:
        entry["partial"] = True
    if not entry.get("folder") and entry["name"] in written:
        entry["writing"] = True
    return entry


def listed_as(found: list[tuple[dict[str, Any], int]], shows: int, written: set[str]) -> Listed:
    """Of what's ``found`` (each entry, and what it is: ``HIDDEN``, ``PARTIAL``), those that
    ``shows`` lets through, each saying what it is (``_marked``), and how many there were."""
    listed = Listed()
    listed.counts = {"all": len(found), "hidden": 0, "partial": 0}
    for entry, what in found:
        listed.counts["hidden"] += bool(what & HIDDEN)
        listed.counts["partial"] += bool(what & PARTIAL)
        if not what & ~shows:
            listed.append(_marked(entry, what, written))
    return listed


def _writing_in(writing: Collection[str], walked: str) -> set[str]:
    """Of the files downloads are writing (``writing``: as the downloads name them), the names of
    those in the folder at ``walked`` (as walks name it: "" for the top)."""
    return {path.rpartition("/")[2] for path in writing if path.rpartition("/")[0] == walked}


def folder(
    base: Path,
    rel: str,
    finished: dict[str, str] | None = None,
    hidden: bool = False,
    partial: bool = False,
    writing: Collection[str] = (),
    cache: Path | None = None,
) -> Listed | None:
    """What the folder at ``rel`` in ``base`` (a real path) holds: its folders, then its files,
    by name; None if there's no such folder. Not what's hidden (``hides``), unless ``hidden``, nor
    what the tools are still writing (``partials``; a folder of only that too: one where
    ``finished``, from the downloads' last walk, ``Walked``, has a finished file still there isn't
    looked through), unless ``partial``: each of those says what it is (``listed_as``), and so does
    a file still being written: one of those downloads are writing now (``writing``: as the
    downloads name them; curl's by its finished file's name), and of the tools' partial files where
    they're shown, one of the same file's (``busy``). Never dl-ui's own folders (``OURS``).
    ``cache``: where yt-dlp's notes are (``ytdlp.undone``)."""
    with _opened(base, rel, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK) as found:
        if found is None:
            return None
        fd, real = found
        undone = ytdlp.undone(cache)
        everything: list[tuple[dict[str, Any], int]] = []  # (each, and what it is: listed_as)
        own: list[str] = []
        others: list[str] = []
        seen: list[tuple[str, _Work]] = []
        maybe: list[tuple[str, os.stat_result]] = []
        stamps: dict[str, float] = {}  # (the tools' work: when each last changed)
        walked = "" if real == base else real.relative_to(base).as_posix()  # (as walks name it)
        with os.scandir(fd) as listed:
            for entry in listed:
                name = entry.name
                if not _named(name) or (real == base and name in OURS):
                    continue
                dot = HIDDEN if hides(name) else 0
                try:
                    info = _entry(base, real, name) if entry.is_symlink() else entry.stat()
                except OSError:  # (a link to nothing, in a loop, out or walled; gone meanwhile)
                    continue
                if info is None:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    linked = entry.is_symlink()
                    target = (
                        resolve(base, f"{rel}/{name}" if rel else name) if linked else real / name
                    )
                    known = None if linked else finished  # (the walk goes through no link)
                    inner = f"{walked}/{name}" if walked else name
                    unfinished = target is not None and _unfinished(
                        base, target, inner, known, hidden, undone
                    )
                    everything.append((described(name, info), dot | PARTIAL * unfinished))
                elif stat.S_ISREG(info.st_mode):  # (no pipes, sockets or devices)
                    if (sort := _by_itself(name, undone)) == OWN:
                        own.append(name)
                        stamps[name] = info.st_mtime
                        everything.append((described(name, info), dot | PARTIAL))
                        continue
                    others.append(name)
                    if sort == SURE:
                        everything.append((described(name, info), dot))
                    else:
                        seen.append((name, sort))
                        maybe.append((name, info))
    if maybe:  # (finished, or not, by what's beside them)
        work = _judged(own, others, seen)
        for name, info in maybe:
            if name in work:
                stamps[name] = info.st_mtime
            dot = HIDDEN if name.startswith(".") else 0
            everything.append((described(name, info), dot | PARTIAL * (name in work)))
    near = _writing_in(writing, walked)
    if partial and stamps:
        near |= busy(stamps, near, time.time())
    entries = listed_as(everything, HIDDEN * hidden | PARTIAL * partial, near)
    entries.sort(key=lambda entry: (not entry.get("folder"), entry["name"].casefold()))
    return entries


def stamp(info: os.stat_result) -> str:
    """When a file last changed, as listings say: "2026-12-16T10:00:00+00:00"."""
    return datetime.fromtimestamp(info.st_mtime, UTC).isoformat(timespec="seconds")


def stamp_ns(ns: int) -> str:
    """``stamp``, of when a file last changed in nanoseconds (``st_mtime_ns``): to the bit as the
    same file's (its ``st_mtime`` is had so)."""
    seconds, ns = divmod(ns, 10**9)
    return datetime.fromtimestamp(seconds + ns * 1e-9, UTC).isoformat(timespec="seconds")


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


def about(base: Path, paths: Iterable[str]) -> dict[str, tuple[int, str]]:
    """How big files of ``base`` (a real path) are, and when they last changed, by their paths
    there: those there, as ``totals`` finds them (``files``: none hidden, nor in a hidden folder,
    nor through a link)."""
    found = {}
    for path in paths:
        if not any(part.startswith(".") for part in path.split("/")):
            with contextlib.suppress(OSError, ValueError):
                info = safefs.lstat(base / path, base)
                if info and stat.S_ISREG(info.st_mode):
                    found[path] = (info.st_size, stamp(info))
    return found


class FolderTotal(NamedTuple):
    """A folder's recursive byte size, file count, and latest file completion timestamp."""

    size: int
    files: int
    saved: float | None = None


def _count(counted: list[Any], info: os.stat_result) -> None:
    """A file counted in its folder's ``[size, files, saved]``."""
    counted[0] += info.st_size
    counted[1] += 1
    if counted[2] is None or info.st_ctime > counted[2]:
        counted[2] = info.st_ctime


def _is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:  # (gone meanwhile)
        return False


class Walked(dict[str, FolderTotal]):
    """``totals``, and with them, for each folder with a file in it (or in its folders) that's
    finished whatever's beside it, that file's path in the folder walked (``finished``); the
    files counted that were looked for (``files``: by path, their size and when they last
    changed, as listings say), the hidden ones looked for (``hidden``, as ``files``) and the links
    to files looked for (``linked``: as what they're to is); and for each folder with hidden files
    in it, or the tools' work, its totals with those counted (``more``: with hidden ones, with the
    tools', with both)."""

    finished: dict[str, str]
    files: dict[str, tuple[int, str]]
    hidden: dict[str, tuple[int, str]]
    linked: dict[str, tuple[int, str]]
    more: dict[str, tuple[FolderTotal, FolderTotal, FolderTotal]]
    unread: set[str]  # (folders that couldn't be read, or all of them: not those gone meanwhile)


def _merge(into: list[Any], counted: list[Any]) -> None:
    """A folder's ``[size, files, saved]`` counted in another's."""
    into[0] += counted[0]
    into[1] += counted[1]
    if counted[2] is not None and (into[2] is None or counted[2] > into[2]):
        into[2] = counted[2]


def _kind(more: dict[str, list[list[Any]]], rel: str, what: int) -> list[Any]:
    """A folder's ``[size, files, saved]`` of one kind of file beside its own (``what``:
    ``HIDDEN``, ``PARTIAL``, or both), made as it's first needed."""
    if (kinds := more.get(rel)) is None:
        kinds = more[rel] = [[0, 0, None], [0, 0, None], [0, 0, None]]
    return kinds[what - 1]


def totals(
    base: Path, keep: Callable[[str], bool] | None = None, cache: Path | None = None
) -> Walked:
    """How big each folder of ``base`` (a real path) is, how many files it has, and the latest
    completion timestamp (``st_ctime``) across all its subfolders and files: by its path there
    ("a/b"; "" for ``base`` itself). Hidden files aren't counted (nor what's in a hidden
    folder), nor what the tools are still writing (``partials``), but in ``Walked.more``; nor
    anything through a link (a link's own folder is counted where it is), nor what's in a folder
    that can't be read, nor dl-ui's own folders. The files counted whose names ``keep`` says yes
    to are found too (``Walked.files``), and the hidden ones (``Walked.hidden``), but what the
    tools are writing; and links of such names to files in ``base`` (``Walked.linked``).
    ``cache``, as for ``folder``."""
    own: dict[str, list[Any]] = {}
    more: dict[str, list[list[Any]]] = {}  # (each folder's of each kind: _kind)
    noted: dict[str, str] = {}  # (a finished file in each folder: Walked.finished)
    files: dict[str, tuple[int, str]] = {}  # (those looked for: Walked.files)
    hidden: dict[str, tuple[int, str]] = {}  # (and those hidden: Walked.hidden)
    linked: dict[str, tuple[int, str]] = {}  # (and links to such: Walked.linked)
    unread: set[str] = set()  # (Walked.unread)
    order: list[str] = []  # each folder before those in it
    hid: set[str] = set()  # (the folders in a hidden one, or hidden themselves)
    undone = ytdlp.undone(cache)
    stack = [""]
    while stack:
        rel = stack.pop()
        order.append(rel)
        own[rel] = counted = [0, 0, None]
        shown = rel not in hid
        try:
            fd = safefs.opened(base / rel if rel else base, base, _LISTED)
        except (OSError, ValueError) as exc:  # (gone meanwhile, or not to be read)
            if getattr(exc, "errno", None) not in safefs.UNREACHABLE:
                unread.add(rel)
            continue
        maybe: list[os.DirEntry[str]] = []
        sure = None
        try:
            with os.scandir(fd) as listed:
                for entry in listed:
                    name = entry.name
                    if not _named(name) or (not rel and name in OURS):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(inner := f"{rel}/{name}" if rel else name)
                            if name[0] == "." or not shown:
                                hid.add(inner)
                        elif entry.is_file(follow_symlinks=False):
                            if (sort := _by_itself(name, undone)) == SURE:
                                info = entry.stat(follow_symlinks=False)
                                if keep and keep(name):
                                    path = f"{rel}/{name}" if rel else name
                                    seen = shown and not hides(name)
                                    (files if seen else hidden)[path] = (info.st_size, stamp(info))
                                if hides(name):
                                    _count(_kind(more, rel, HIDDEN), info)
                                    continue
                                counted[0] += info.st_size
                                counted[1] += 1
                                if counted[2] is None or info.st_ctime > counted[2]:
                                    counted[2] = info.st_ctime
                                sure = name
                            elif sort == OWN:
                                what = PARTIAL | HIDDEN * (name[0] == ".")
                                _count(_kind(more, rel, what), entry.stat(follow_symlinks=False))
                            else:
                                maybe.append(entry)
                        elif keep and entry.is_symlink() and keep(name):
                            path = f"{rel}/{name}" if rel else name
                            to = os.stat(real) if (real := resolve(base, path)) else None
                            if to and stat.S_ISREG(to.st_mode):
                                linked[path] = (to.st_size, stamp(to))
                    except OSError:  # (gone meanwhile)
                        continue
            if maybe:  # (finished, or not, by what's beside them: the folder's files, again)
                with os.scandir(fd) as listed:
                    names = [e.name for e in listed if _is_file(e)]
                work = partials((name for name in names if _named(name)), undone)
                for entry in maybe:
                    with contextlib.suppress(OSError):  # (gone meanwhile)
                        info = entry.stat(follow_symlinks=False)
                        what = PARTIAL * (entry.name in work) | HIDDEN * (entry.name[0] == ".")
                        if not what & PARTIAL and keep and keep(entry.name):
                            path = f"{rel}/{entry.name}" if rel else entry.name
                            seen = shown and not what
                            (files if seen else hidden)[path] = (info.st_size, stamp(info))
                        if what:
                            _count(_kind(more, rel, what), info)
                            continue
                        _count(counted, info)
            if sure is not None:
                noted[rel] = f"{rel}/{sure}" if rel else sure
        except OSError:
            unread.add(rel)
        finally:
            os.close(fd)
    for rel in reversed(order):  # (a folder's after those in it: theirs are its own by then)
        if rel:
            up, _, name = rel.rpartition("/")
            kinds = more.get(rel)
            if name[0] == ".":  # (all of it hidden, from the folder it's in)
                _merge(_kind(more, up, HIDDEN), own[rel])
                if kinds:
                    _merge(_kind(more, up, HIDDEN), kinds[0])
                    _merge(_kind(more, up, HIDDEN | PARTIAL), kinds[1])
                    _merge(_kind(more, up, HIDDEN | PARTIAL), kinds[2])
                continue  # (nor is a finished file in it one of that folder's)
            _merge(own[up], own[rel])
            if kinds:
                for what in (HIDDEN, PARTIAL, HIDDEN | PARTIAL):
                    _merge(_kind(more, up, what), kinds[what - 1])
            if rel in noted:
                noted.setdefault(up, noted[rel])
    found = Walked({rel: FolderTotal(*counted) for rel, counted in own.items()})
    found.finished = noted
    found.files = files
    found.hidden = hidden
    found.linked = linked
    found.unread = unread
    found.more = {}
    for rel, (hidden, partial, both) in more.items():
        ways = []
        for kinds in ((hidden,), (partial,), (hidden, partial, both)):
            way = list(own[rel])
            for each in kinds:
                _merge(way, each)
            ways.append(FolderTotal(*way))
        if any(way != found[rel] for way in ways):
            found.more[rel] = (ways[0], ways[1], ways[2])
    return found


def total(
    found: dict[str, FolderTotal], rel: str, hidden: bool = False, partial: bool = False
) -> FolderTotal | None:
    """A folder's totals (``totals``) as it's shown: its hidden files counted too (``hidden``),
    and what the tools are still writing (``partial``); None until it's counted."""
    if (hidden or partial) and (ways := getattr(found, "more", {}).get(rel)):
        return ways[HIDDEN * hidden + PARTIAL * partial - 1]
    return found.get(rel)


SEARCHED = 1000  # names found at most
SEARCH_TIME = 3.0  # s spent looking at most


def search(
    base: Path,
    rel: str,
    needle: str,
    finished: dict[str, str] | None = None,
    hidden: bool = False,
    partial: bool = False,
    writing: Collection[str] = (),
    cache: Path | None = None,
) -> tuple[Listed, bool] | None:
    """The names that hold ``needle`` (whatever its case) in the folder at ``rel`` in ``base``
    (a real path) and in its folders, all the way down, the nearest first: up to SEARCHED
    of them, each as ``folder()`` lists it, with ``path``, the folder it's in from ``rel``
    ("" for that one); and whether there were more (or looking took too long). None if there's
    no such folder. What's hidden, or the tools' work (or a folder of only that: ``finished``
    as for ``folder``), as ``folder`` lists it: so is what's in such a folder, which isn't looked
    through unless it's shown. Never anything through a link, nor dl-ui's own folders. ``cache``,
    as for ``folder``."""
    limit = SEARCHED
    with _opened(base, rel, _LISTED) as found:
        if found is None:
            return None
        top = found[1]
    walked = "" if top == base else top.relative_to(base).as_posix()  # (as walks name it)
    undone = ytdlp.undone(cache)
    needle = needle.casefold()
    shows = HIDDEN * hidden | PARTIAL * partial
    hits = Listed()
    hits.counts = counts = {"all": 0, "hidden": 0, "partial": 0}
    until = time.monotonic() + SEARCH_TIME
    # (each folder to look through, and what it is, by those on its way: HIDDEN, PARTIAL)
    queue: collections.deque[tuple[str, int]] = collections.deque([("", 0)])
    while queue:
        sub, within = queue.popleft()
        cur = top / sub if sub else top
        try:  # (no link on its way from the download folder: ``top`` is where it really is)
            fd = safefs.opened(cur, base, _LISTED)
        except (OSError, ValueError):
            continue
        try:
            with os.scandir(fd) as listed:  # (each stat'ed only if it's found: d_type tells)
                here = sorted(
                    (e for e in listed if _named(e.name) and not (cur == base and e.name in OURS)),
                    key=lambda e: e.name.casefold(),
                )
            work: set[str] | None = None  # (the tools' work, if any's named so: partials)
            written: set[str] | None = None  # (of that, what's still being written: busy)
            for entry in here:
                name = entry.name
                what = within | (HIDDEN if hides(name) else 0)
                found_it = needle in name.casefold()
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if what & HIDDEN & ~shows and not found_it:
                            continue  # (not looked through, nor found)
                        inner = f"{sub}/{name}" if sub else name
                        whole = f"{walked}/{inner}" if walked else inner
                        if _unfinished(base, cur / name, whole, finished, hidden, undone):
                            what |= PARTIAL
                        if not what & ~shows:
                            queue.append((inner, what))
                    elif not entry.is_file(follow_symlinks=False):
                        continue
                    elif (sort := _by_itself(name, undone)) == OWN:
                        what |= PARTIAL
                    elif sort != SURE:  # (yt-dlp's work, or a finished file?)
                        if work is None:
                            work = partials((e.name for e in here if _is_file(e)), undone)
                        if name in work:
                            what |= PARTIAL
                    if not found_it:
                        continue
                    counts["all"] += 1
                    counts["hidden"] += bool(what & HIDDEN)
                    counts["partial"] += bool(what & PARTIAL)
                    if what & ~shows:
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:  # (gone meanwhile)
                    continue
                if len(hits) == limit:
                    return hits, True
                entry_found = {**described(name, info), "path": sub}
                if not entry_found.get("folder") and written is None:
                    written = _writing_in(writing, "/".join(part for part in (walked, sub) if part))
                    if partial:  # (and of the tools' partial files, those of the same file's)
                        if work is None:
                            work = partials((e.name for e in here if _is_file(e)), undone)
                        written |= _busy_among(here, work, written)
                hits.append(_marked(entry_found, what, written or set()))
        except OSError:
            pass
        finally:
            os.close(fd)
        if time.monotonic() > until:
            return hits, bool(queue)
    return hits, False


def _busy_among(here: list[os.DirEntry[str]], work: set[str], writing: set[str]) -> set[str]:
    """Of a folder's files (``here``), those of the tools' ``work`` still being written
    (``busy``; ``writing``: the names of those its downloads are writing now)."""
    stamps: dict[str, float] = {}
    for entry in here:
        if entry.name in work:
            with contextlib.suppress(OSError):  # (gone meanwhile)
                stamps[entry.name] = entry.stat(follow_symlinks=False).st_mtime
    return busy(stamps, writing, time.time())


TOTALS_FRESH = 10.0  # s a walk's totals are kept at least (or five times as long as it took)


class Totals:
    """Each folder's size and number of files (``totals``), from one walk of the download
    folder in a thread, kept a while and walked again in the background once they're asked for
    after that, or after ``changed``. Asked for, they're the last walk's, at once: none at
    first, until the first walk is done."""

    def __init__(self, base: Path, cache: Path) -> None:
        self.base, self.cache = base, cache  # (a real path; as for ``totals``)
        self._found: dict[str, FolderTotal] = {}
        self._next = 0.0  # when they're to be walked again (monotonic)
        self._walk: asyncio.Task[None] | None = None

    def get(self) -> dict[str, FolderTotal]:
        if self._walk is None and time.monotonic() >= self._next:
            self._walk = asyncio.create_task(self._walked())
        return self._found

    def finished(self) -> dict[str, str]:
        """A finished file in each folder that has one, as the last walk found it (``Walked``):
        none at first. (Asking for these walks nothing again.)"""
        return getattr(self._found, "finished", {})

    def changed(self) -> None:
        """Something in the download folder was moved or deleted: walk it again, next time."""
        self._next = 0.0

    async def _walked(self) -> None:
        began = time.monotonic()
        try:
            self._found = await asyncio.to_thread(totals, self.base, None, self.cache)
        except Exception:  # (a bug: logged; the last ones meanwhile)
            log.exception("Failed to count the contents of Downloads' folders")
        finally:
            self._next = time.monotonic() + max(TOTALS_FRESH, 5 * (time.monotonic() - began))
            self._walk = None

    async def stop(self) -> None:
        if self._walk:
            self._walk.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._walk


def _entry(base: Path, real: Path, name: str) -> os.stat_result | None:
    """What a link in the folder (really at ``real``) is of, if that's in ``base`` and not in
    dl-ui's own folders there; None if it isn't."""
    fd = safefs.opened(real / name, base, os.O_PATH, resolve=safefs.LINKS)
    try:
        if walled(Path(os.readlink(f"/proc/self/fd/{fd}")), base):
            return None
        return os.fstat(fd)
    finally:
        os.close(fd)


def opened(base: Path, rel: str) -> tuple[int, os.stat_result] | None:
    """The regular file at ``rel`` in ``base`` (a real path), opened to be shown: its
    descriptor (the caller's to close) and what it is; None if there's none there (or out of
    ``base``, in dl-ui's own folders there, or a pipe or a device)."""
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
