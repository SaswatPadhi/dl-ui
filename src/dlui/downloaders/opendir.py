"""Open directories: a folder's files, as its web server lists them ("Index of /…": Apache's,
nginx's, lighttpd's, Caddy's, miniserve's, Python's and the like), as an S3 bucket lists them, or
as an FTP server does, each saved as ``<host>/<its path on the server>`` in the downloads. dl-ui's
own runner (``opendir_run``) lists them, in the job's jail, and downloads those chosen with curl,
one at a time."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import astuple, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from dlui import look, safefs
from dlui.downloaders.base import (
    NO_ANSWER,
    RATE_LIMIT,
    SERVER_BUSY,
    Details,
    Downloader,
    Folders,
    Item,
    JobState,
    LeftOut,
    Media,
    RunContext,
    Unsuited,
    common_folder,
    fetch_args,
    find_binary,
    host_folder,
    limit_rate,
    shared_names,
    size_in,
)
from dlui.downloaders.curl import (
    _RETRYING,
    FTP_TLS,
    SSL_WARNING,
    Curl,
    _meter,
    _seconds,
    _size,
    as_itself,
    credentials,
    ftp,
    protocols,
    user_config,
)
from dlui.downloaders.matchers import same_key
from dlui.downloaders.opendir_run import (
    NOTE,
    below,
    canonical,
    folder_of,
    local,
    origin,
    safe_path,
)
from dlui.downloaders.options import OptionSpec
from dlui.errors import UserError
from dlui.look import bare_url
from dlui.proxies import curl_proxy_args, curl_quoted

# Runs the listing and the downloads for dl-ui (see there)
_RUN = Path(__file__).with_name("opendir_run.py")
_DONE = "done.jsonl"  # in the job's folder: the files saved (or there already), a JSON line each
# In the job's folder: where its last listing stopped, if it did, and what it couldn't list
_SHORT = "listing.json"
_LIMITS = ("depth", "files", "folders")  # (its options': a listing stops at them)
_VIDEOS = frozenset("mp4 m4v mov webm mkv ogv flv avi wmv".split())  # (gallery-dl's)
# Pictures a browser shows (and dl-ui's jail decodes): fetched whole, they're downloads.
_PICTURES = frozenset("jpg jpeg png gif webp avif bmp".split())
_BUSY = frozenset({"000", "408", "429", "500", "502", "503", "504"})  # (gallery-dl's lookups')
# Seconds a file may come to nothing yet (curl's meter, anew at each file: "0 0 0 …") before its
# download's speed is taken for none: a file starting, its last file's speed, as most do at once
_QUIET = 5.0


def _choices(*values: int) -> tuple[tuple[str, str], ...]:
    return tuple((str(value), f"{value:,}") for value in values)


class OpenDirectory(Downloader):
    id = "opendir"
    name = "open-dir"
    binary = "curl"
    # Its own version, not curl's or dl-ui's. Each release of dl-ui that changes what it does
    # raises the second number, once; the first is for what people rely on, such as where files
    # are saved.
    VERSION = "1.2"  # (a folder that doesn't open fails the download)
    homepage = "https://github.com/SaswatPadhi/dl-ui#open-directories"
    description = (
        "A folder's files, as its web server lists them (Index of /…), an S3 bucket's or an FTP "
        "server's."
    )
    can_list = True
    folders = True  # (by their paths in the folder)
    tentative = True  # (Auto's, for a web link to a folder: yt-dlp's if it isn't a listing)
    # Not a listing, or not there, or web pages in its files' place: no retry changes that. (A 403
    # may: a server's rate limit.)
    permanent_errors = re.compile(r"Not an open directory|Not a bucket's listing|A web page came")
    options = (
        replace(RATE_LIMIT, follows=Curl.id),
        OptionSpec(
            "depth",
            "Depth",
            "select",
            "20",
            choices=_choices(5, 10, 20, 50),
            advanced=True,
            help="Folders below the link's that are listed, at most",
        ),
        OptionSpec(
            "files",
            "Files",
            "select",
            "100000",
            choices=_choices(10_000, 100_000, 250_000, 500_000),
            advanced=True,
            help="Files listed, at most",
        ),
        OptionSpec(
            "folders",
            "Folders",
            "select",
            "5000",
            choices=_choices(1000, 5000, 20_000, 50_000),
            advanced=True,
            help="Folders listed, at most: a page each",
        ),
        FTP_TLS,
    )
    lists_by = lists_alone = frozenset(_LIMITS)  # (how far its listing goes)

    def score(self, url: str) -> int:
        """A link to a folder (its path ends with "/", or it has none) that no site's tool
        claims: tried as an open directory before yt-dlp's generic extractor (10), which
        takes it over if it isn't one (``Unsuited``); an FTP server's, surely one. Another FTP
        link: 2, under curl's (15), whose server says whether it's a file or a folder."""
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return 0
        if not canonical(url):
            return 0
        if (parts.path or "/").endswith("/"):
            return 20
        return 2 if ftp(url) else 0

    def on_a_hunch(self, url: str) -> bool:
        return not ftp(url)

    def refuses(self, url: str) -> str | None:
        return None if canonical(url) else "An open directory is at an http(s) or ftp(s) link"

    def lists_first(self, url: str) -> bool:
        """Always: it downloads the files listed, by their links."""
        return True

    async def version(self) -> str | None:
        """Its own, while curl is there to download its files (else it isn't installed)."""
        return self.VERSION if await super().version() else None

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        """The folder's name ("movies" of ".../pub/movies/"), or its host's at the top."""
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return None
        prefix = dict(parse_qsl(parts.query)).get("prefix", "")  # (an S3 bucket's folder)
        for path in (prefix, unquote(parts.path)):
            if name := next((p for p in reversed(path.split("/")) if p), ""):
                return name
        return parts.hostname

    # --- curl, as the job runs it --------------------------------------------------------

    def _curl(self, options: dict[str, Any], ctx: RunContext) -> list[str]:
        """curl, with the options of all its runs for the job: the user's config file, its
        proxy (last: over anything else), its cookies, and the link's credentials, if it has any
        (in a file of its own: a command line is anyone's to read). As Firefox, but for its
        headers, which are each request's (``opendir_run.Curl``)."""
        argv = [find_binary(self.binary), "-q"]  # (-q first: no ~/.curlrc)
        if not as_itself(ctx):
            argv = [look.CURL or argv[0], "-q", "--user-agent", look.AGENT]
        argv += [*user_config(ctx), "--location", "--max-redirs", "10", "--connect-timeout", "30"]
        argv += [*protocols(ctx.url, options), *limit_rate(options.get("rate_limit") or "")]
        if ctx.cookies:
            argv += ["--cookie", str(ctx.cookies)]
        argv += credentials(ctx.url)
        return argv + curl_proxy_args(ctx.proxy and ctx.proxy.url)

    def _run(self, options: dict[str, Any], ctx: RunContext, spec: dict[str, Any]) -> list[str]:
        """opendir_run, to do what ``spec`` says (written to the job's folder)."""
        path = ctx.job_dir / f"opendir-{spec['mode']}.json"
        spec |= {"link": bare_url(ctx.url), "itself": as_itself(ctx)}  # (for its curl)
        safefs.write(path, ctx.job_dir, json.dumps(spec, ensure_ascii=False))
        python = sys.executable or "python3"
        return [python, "-I", str(_RUN), str(path), *self._curl(options, ctx)]

    # --- listing --------------------------------------------------------------------------

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item]:
        """The folder's files, as its listings have them, a level of folders at a time: shown as
        they're found. Raises ``Unsuited`` if the link isn't a listing (a web page, a file), and
        UserError if it couldn't be read."""
        spec = {
            "mode": "list",
            "url": bare_url(url),  # (its credentials: curl's apart)
            "dir": str(ctx.job_dir),
            "depth": int(options.get("depth") or 20),
            "files": int(options.get("files") or 100_000),
            "folders": int(options.get("folders") or 5000),
            "at_once": ctx.lookups,
        }
        listing = _Listing()
        items: list[Item] = []
        argv = self._run(options, ctx, spec)
        if found:

            async def each(line: str) -> None:
                if item := listing.read(line):
                    items.append(item)
                    await found([item])

            await run(argv, lines=each)
        else:
            for line in (await run(argv)).splitlines():
                if item := listing.read(line):
                    items.append(item)
        if listing.unsuited:
            raise Unsuited(f"Not an open directory: {listing.unsuited}")
        if listing.error:
            raise UserError(f"Couldn't list the files: {listing.error}")
        short = {"cut": listing.cut, "left": [astuple(part) for part in listing.left_out]}
        safefs.write(ctx.job_dir / _SHORT, ctx.job_dir, json.dumps(short))
        return items

    def cut_short(self, ctx: RunContext) -> dict[str, int]:
        """Where its last listing stopped, by its limits: {"files": 100000}, say."""
        cut = _short(ctx).get("cut")
        if not isinstance(cut, dict):
            return {}
        return {k: v for k, v in cut.items() if k in _LIMITS and isinstance(v, int)}

    def left_out(self, ctx: RunContext, said: list[str]) -> list[LeftOut]:
        """The folders its server didn't list (all but links back to those above), and files whose
        names can't be saved."""
        return [LeftOut(*part) for part in _short(ctx).get("left", ())]

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """HEAD requests for the sizes a listing lacked (Python's): one at a time, at most two a
        second, over a connection kept alive (as gallery-dl's lookups). (An FTP server's say
        them all.)"""
        files = [item for item in items if canonical(item.url or "") and not ftp(item.url or "")]
        if not files:
            return None
        urls = "".join(f'url = {curl_quoted(f.url)}\noutput = "/dev/null"\n' for f in files)  # type: ignore[arg-type]
        config = ctx.job_dir / f"sizes-{files[0].idx}.curlrc"  # (a part's: others run too)
        safefs.write(config, ctx.job_dir, urls)
        argv = [*fetch_args(ctx, *(f.url for f in files)), *credentials(ctx.url)]  # type: ignore[misc]
        argv += ["--head", "--rate", "2/s", "--connect-timeout", "10"]
        argv += ["--write-out", "%{urlnum}\t%{http_code}\t%header{content-length}\n"]

        def read(line: str) -> tuple[Item, dict[str, Any] | None] | None:
            num, status, length = [*line.split("\t"), "", ""][:3]
            if not num.isdigit() or int(num) >= len(files):
                return None
            if status in _BUSY:  # (000: no answer)
                return files[int(num)], None
            if status[:1] == "2" and length.isdigit():
                return files[int(num)], {"size": int(length)}
            return None

        return [*argv, "-K", str(config)], read

    # --- downloading ----------------------------------------------------------------------

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        files = [
            {
                "key": item.key,
                "url": item.url,
                "path": (item.data or {}).get("path"),
                "size": item.size,
                "exact": bool((item.data or {}).get("exact")),
            }
            for item in ctx.selection or ()
        ]
        spec = {
            "mode": "get",
            "dir": str(ctx.job_dir),
            "root": str(ctx.download_dir),
            "tag": _tag(ctx.url),
            "done": str(ctx.job_dir / _DONE),
            "files": files,
        }
        return self._run(options, ctx, spec)

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith(NOTE):
            try:
                note = json.loads(line[len(NOTE) :])
            except ValueError:
                return None
            return self._note(note, state, ctx) if isinstance(note, dict) else None
        if match := _meter(line):
            done, total = _size(match["recv"]), _size(match["total"])
            had = state.notes.get("had", 0)
            if state.stats.get("downloading"):
                state.update(file_bytes=had + done, stage="downloading")
                if total:
                    state.update(file_size=had + total)
                now = time.monotonic()
                if done:  # (its speed now; one too quick for curl to say one: its average)
                    state.notes["flowed"] = now
                    speed = _size(match["speed"]) or _size(match["avg"])
                    state.update(speed=speed, eta=_seconds(match["t_left"]))
                elif now - state.notes.get("flowed", now - _QUIET) >= _QUIET:  # (a stall)
                    state.update(speed=0, eta=None)
                self._how_far(state)
            return True
        if "% Total" in line or line.lstrip().startswith("Dload") or line.startswith("** "):
            return True  # (the meter's heads; "** Resuming transfer from byte position")
        if line.startswith(SSL_WARNING):
            return True  # (FTP's TLS, as asked)
        if match := _RETRYING.search(line):  # its server is busy, say: curl tries again
            state.step(SERVER_BUSY if "HTTP error" in line else NO_ANSWER, int(match[1]))
        return None

    def _note(self, note: dict[str, Any], state: JobState, ctx: RunContext) -> bool | str:
        """One of opendir_run's own lines."""
        if "run" in note:
            return f"$ {shlex.join(str(a) for a in note['run'])}"
        if "files" in note:
            state.notes["files"] = note["files"]
            return True
        if "file" in note:  # it starts on a file
            had = note.get("had") or 0
            state.notes |= {"had": had, "writing": note.get("path")}
            name = os.path.basename(note.get("path") or "") or note["file"]
            state.update(downloading=[note["file"]], current=name, file_bytes=had)
            state.update(file_size=_listed_size(note["file"], ctx), stage="downloading")
            self._how_far(state)
            return True
        if "gone" in note:
            state.failed += 1
            why = str(note.get("why") or "gone")
            # (an FTP server says the same of a file that it doesn't let one read)
            what = "Removed, or not allowed" if why.startswith("FTP") else "Removed"
            self.note_gone(state, ctx, note["gone"], f"{what} ({why})")
            self._end_file(state)
            return f"[opendir] {_name_of(note['gone'], ctx)}: {what.lower()} ({why})"
        if "failed" in note:
            state.failed += 1
            self.note_failed(state, ctx, note["failed"], note.get("why") or "Failed")
            self._end_file(state)
            return f"[opendir] {_name_of(note['failed'], ctx)}: {note.get('why')}"
        key = note.get("done") or note.get("present")
        if not key or not isinstance(note.get("path"), str) or not safe_path(note["path"]):
            return True  # (a file in the downloads, or none)
        path = str(ctx.download_dir / note["path"])
        state.add_file(path)
        if "present" in note:
            state.update(files_skipped=state.stats.get("files_skipped", 0) + 1)
            text = f"[opendir] {note['path']} is there already"
        else:
            state.notes["saved"] = state.notes.get("saved", 0) + (
                size_in(path, ctx.download_dir) or 0
            )
            state.update(files_done=state.stats.get("files_done", 0) + 1)
            text = f"[opendir] saved {path}"
        self._end_file(state)
        return text

    def _end_file(self, state: JobState) -> None:
        state.update(downloading=[], file_bytes=None, file_size=None)
        state.notes |= {"had": 0, "writing": None}
        self._how_far(state)

    @staticmethod
    def _how_far(state: JobState) -> None:
        """How far the run is with its files, and its bytes so far (a listed job's: the queue
        says, by its listing)."""
        stats = state.stats
        on = bool(stats.get("downloading"))  # a file, not saved yet
        size, got = stats.get("file_size"), stats.get("file_bytes") if on else None
        state.update(bytes_done=state.notes.get("saved", 0) + (got or 0))
        if not (files := state.notes.get("files")):
            return
        handled = stats.get("files_done", 0) + stats.get("files_skipped", 0) + state.failed
        part = min(got / size, 1) if size and got is not None else 0
        state.set_progress(100 * min(handled + part, files) / files)

    # --- the files, on disk ---------------------------------------------------------------

    def done_keys(self, ctx: RunContext) -> set[str]:
        return set(_record(ctx))

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        """Those its record has, still there, as big as they are, named from the folder they
        share."""
        record = _record(ctx)
        folders = Folders((str(ctx.download_dir / p) for p in record.values()), ctx.download_dir)
        there = {k: p for k, p in record.items() if folders.is_file(str(ctx.download_dir / p))}
        if not there:
            return None
        names = shared_names(list(there.values()))
        items = []
        for key, path in there.items():
            if (size := size_in(path, ctx.download_dir)) is not None:
                data = {"path": path}
                items.append(Item(key, names[path], size=size, url=key, done=True, data=data))
        return items or None

    def paths(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        """Where its record says (a name that was taken numbered, as the runner numbered it)."""
        record = _record(ctx)
        wanted = {i.key: str(ctx.download_dir / record[i.key]) for i in items if i.key in record}
        folders = Folders(wanted.values(), ctx.download_dir)
        return {key: path for key, path in wanted.items() if folders.is_file(path)}

    def partial(self, ctx: RunContext, item: Item, state: JobState) -> str | None:
        """``<file>.<tag>.part`` (``_tag``), where the run is writing it (its name numbered, if
        it was taken), else where the listing would put it."""
        writing = (
            state.notes.get("writing") if item.key in state.stats.get("downloading", ()) else None
        )
        path = writing or (item.data or {}).get("path")
        if not path or not safe_path(path):
            return None
        part = ctx.download_dir / f"{path}.{_tag(ctx.url)}.part"
        return str(part) if safefs.is_file(part, ctx.download_dir) else None

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """The job's partial files (``partial``) of the files listed."""
        tag = _tag(ctx.url)
        parts = {
            item.key: str(ctx.download_dir / f"{path}.{tag}.part")
            for item in items
            if (path := (item.data or {}).get("path")) and safe_path(path)
        }
        folders = Folders(parts.values(), ctx.download_dir)
        return {key: [part] for key, part in parts.items() if folders.is_file(part)}

    # --- pictures and clips ---------------------------------------------------------------

    def whole(self, item: Item) -> bool:
        """A picture's picture is the file itself: fetching it is downloading it."""
        return item.thumb is not None and item.thumb == item.url

    def destination(self, ctx: RunContext, item: Item) -> Path | None:
        path = (item.data or {}).get("path")
        return ctx.download_dir / path if path and safe_path(path) else None

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        all_paths = [
            p for item in items if (p := (item.data or {}).get("path")) and safe_path(p)
        ] or saved
        root = canonical(ctx.url)
        if root:
            prefix = dict(parse_qsl(urlsplit(ctx.url.strip()).query)).get("prefix", "")
            if prefix:
                sub = quote(prefix[: prefix.rfind("/") + 1], safe="/")
                root = canonical(folder_of(root) + sub) or root
            base = local_path(root) or host_folder(root)
            if all_paths and base and all(p == base or p.startswith(f"{base}/") for p in all_paths):
                return base
        bases = {
            p[: -len(item.name) - 1]
            for item in items
            if (p := (item.data or {}).get("path"))
            and safe_path(p)
            and item.name
            and p.endswith(f"/{item.name}")
        }
        if len(bases) == 1 and (found := next(iter(bases))) and safe_path(found):
            return found
        return common_folder(all_paths)

    def note_done(self, ctx: RunContext, keys: list[str]) -> None:
        lines = "".join(
            json.dumps({"key": key, "path": path}, ensure_ascii=False) + "\n"
            for key in keys
            if (path := local_path(key))
        )
        safefs.append(ctx.job_dir / _DONE, ctx.job_dir, lines)

    def previews(self, item: Item) -> bool:
        video = os.path.splitext(item.name)[1][1:].lower() in _VIDEOS
        return video and (bool(canonical(item.url or "")) or item.done)

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """The file itself, at its link, part by part (a web server's, or an FTP server's: its
        protocols and TLS as the job's), with the job's link's credentials."""
        if not (self.previews(item) and (url := canonical(item.url or ""))):
            return None
        own = (*(protocols(url, options) if ftp(url) else ()), *credentials(ctx.url))
        return Media(url, args=own)


# --- helpers ----------------------------------------------------------------------------------


def _short(ctx: RunContext) -> dict[str, Any]:
    """What a job's last listing fell short by (``_SHORT``)."""
    try:
        short = json.loads(safefs.text(ctx.job_dir / _SHORT, ctx.job_dir) or "{}")
    except ValueError:
        return {}
    return short if isinstance(short, dict) else {}


class _Listing:
    """The runner's listing, read a line at a time."""

    def __init__(self) -> None:
        self.base: str | None = None  # names are paths from here (the link's folder)
        self.unsuited: str | None = None
        self.error: str | None = None
        self.cut: dict[str, int] = {}
        self.left_out: list[LeftOut] = []
        self.refused = 0  # files whose names can't be saved

    def read(self, line: str) -> Item | None:
        try:
            said = json.loads(line)
        except ValueError:
            return None
        if not isinstance(said, dict):
            return None
        if "root" in said:
            root = canonical(said["root"] or "")
            prefix = said.get("prefix") or ""
            folder = quote(prefix[: prefix.rfind("/") + 1], safe="/")  # (a bucket's prefix's)
            self.base = canonical(folder_of(root) + folder) if root else None
        elif "not_listing" in said:
            self.unsuited = str(said["not_listing"])
        elif "error" in said:
            self.error = str(said["error"])
        elif "cut" in said and isinstance(said["cut"], dict):
            self.cut = {str(k): int(v) for k, v in said["cut"].items()}
        elif "left" in said:
            some = said.get("some") is True
            self.left_out.append(LeftOut(str(said["left"]), str(said.get("why")), some))
        elif "file" in said and self.base:
            return self.item(said)
        return None

    def item(self, said: dict[str, Any]) -> Item | None:
        url = canonical(said["file"] or "")
        path = local_path(url) if url else None
        segments = below(folder_of(self.base or ""), url) if url and path else None
        names = [local(s) for s in segments or ()]
        if not url or not path or not segments or None in names:
            self.refused += 1
            return None
        name = "/".join(names)  # type: ignore[arg-type]
        size = said.get("size") if isinstance(said.get("size"), int) else None
        # (a picture's, fetched whole from a web server: an FTP server's, once it's downloaded)
        picture = os.path.splitext(name)[1][1:].lower() in _PICTURES and not ftp(url)
        return Item(
            key=url,
            name=name,
            size=size,
            date=said.get("date") if isinstance(said.get("date"), str) else None,
            url=url,
            thumb=url if picture else None,
            data={"path": path, "exact": bool(said.get("exact")) and size is not None},
        )


def local_path(url: str) -> str | None:
    """Where a file at ``url`` (canonical) is saved, from the downloads: ``<host>/<its path>``,
    each part of its path a name (``local``); None if one can't be."""
    names = [local(s) for s in below(folder_of(origin(url)), url) or ()]
    if not names or None in names:
        return None
    return "/".join([host_folder(url), *names])  # type: ignore[list-item]


def _tag(url: str) -> str:
    """What a job's partial files are named by (``<file>.<tag>.part``): its link's, however it's
    written (``same_key``), so that a download of the same link carries on from them (a removed
    one's, held: ``Partials``), but never another's."""
    return hashlib.sha256(same_key(url).encode()).hexdigest()[:10]


def _record(ctx: RunContext) -> dict[str, str]:
    """The job's record of its files saved (or there already): where each is, from the
    downloads, by key; in the order they came."""
    return dict(ctx.record(_DONE, _saved))


def _saved(line: bytes) -> tuple[str, str] | None:
    """A line of it: a file's key, and where it is."""
    try:
        entry = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return None
    path = entry.get("path") if isinstance(entry, dict) else None
    return (str(entry.get("key")), path) if isinstance(path, str) and safe_path(path) else None


def _name_of(key: str, ctx: RunContext) -> str:
    """A chosen file's name, as listed."""
    return next((item.name for item in ctx.selection or () if item.key == key), key)


def _listed_size(key: str, ctx: RunContext) -> int | None:
    return next((item.size for item in ctx.selection or () if item.key == key), None)
