"""Tools that list a link's files, each with a link of its own and its place in the downloads
(``<host>/<its path>``), for curl to download those chosen: one at a time, in the job's jail, by a
runner of dl-ui's (``opendir_run``'s ``Get``)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import time
from dataclasses import astuple
from pathlib import Path
from typing import Any

from dlui import look, safefs
from dlui.downloaders.base import (
    NO_ANSWER,
    SERVER_BUSY,
    Details,
    Downloader,
    Folders,
    Item,
    JobState,
    LeftOut,
    RunContext,
    fetch_args,
    find_binary,
    limit_rate,
    shared_names,
    size_in,
)
from dlui.downloaders.curl import (
    _RETRYING,
    SSL_WARNING,
    _meter,
    _seconds,
    _size,
    as_itself,
    credentials,
    credentials_on,
    protocols,
    user_config,
)
from dlui.downloaders.matchers import same_key
from dlui.downloaders.opendir_run import NOTE, canonical, page_instead, safe_path
from dlui.proxies import curl_proxy_args, curl_quoted

DONE = "done.jsonl"  # in the job's folder: the files saved (or there already), a JSON line each
_SHORT = "listing.json"  # and what its last listing fell short by (``fell_short``)
# Pictures a browser shows (and dl-ui's jail decodes): fetched whole, they're downloads.
PICTURES = frozenset("jpg jpeg png gif webp avif bmp".split())
_VIDEOS = frozenset("mp4 m4v mov webm mkv ogv flv avi wmv".split())  # (gallery-dl's)
_BUSY = frozenset({"000", "408", "429", "500", "502", "503", "504"})  # (gallery-dl's lookups')
# Seconds a file may come to nothing yet (curl's meter, anew at each file: "0 0 0 …") before its
# download's speed is taken for none: a file starting, its last file's speed, as most do at once
_QUIET = 5.0


class ListedFiles(Downloader):
    """What such tools share: curl as their runs have it, the runner's lines, and their files on
    disk. Each lists a link's files its own way (``list_items``), giving each its ``url`` and, in
    its ``data``, its ``path`` in the downloads, and whether its size is ``exact``."""

    can_list = True
    folders = True  # (by their paths in the folder)
    runner: Path  # runs the listing and the downloads for dl-ui
    # Whether its files are on its link's server (an open directory's), whose credentials
    # (``user:password@``) are theirs too; else no other server gets them
    own_server = True

    def lists_first(self, url: str) -> bool:
        """Always: it downloads the files listed, by their links."""
        return True

    # --- curl, as the job runs it --------------------------------------------------------

    def _curl(self, options: dict[str, Any], ctx: RunContext) -> list[str]:
        """curl, with the options of all its runs for the job: the user's config file, its
        proxy (last: over anything else), its cookies, and the link's credentials, if it has any
        and its files are on its server (``own_server``; in a file of its own: a command line is
        anyone's to read). As Firefox, but for its headers, which are each request's
        (``opendir_run.Curl``)."""
        argv = [find_binary("curl"), "-q"]  # (-q first: no ~/.curlrc)
        if not as_itself(ctx):
            argv = [look.CURL or argv[0], "-q", "--user-agent", look.AGENT]
        argv += [*user_config(ctx), "--location", "--max-redirs", "10", "--connect-timeout", "30"]
        argv += [*protocols(ctx.url, options), *limit_rate(options.get("rate_limit") or "")]
        if ctx.cookies:
            argv += ["--cookie", str(ctx.cookies)]
        argv += self._credentials(ctx)
        return argv + curl_proxy_args(ctx.proxy and ctx.proxy.url)

    def _credentials(self, ctx: RunContext) -> list[str]:
        """curl's options for the link's credentials, where its files are on its server."""
        return credentials(ctx.url) if self.own_server else []

    def asks_with(
        self, item: Item, url: str, ctx: RunContext
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """The link's credentials, for a picture on its server, where its files are."""
        return (credentials_on(url, ctx.url) if self.own_server else ()), {}

    def _run(self, options: dict[str, Any], ctx: RunContext, spec: dict[str, Any]) -> list[str]:
        """Its runner, to do what ``spec`` says (written to the job's folder)."""
        path = ctx.job_dir / f"{self.id}-{spec['mode']}.json"
        spec |= {"link": look.bare_url(ctx.url), "itself": as_itself(ctx)}  # (for its curl)
        safefs.write(path, ctx.job_dir, json.dumps(spec, ensure_ascii=False))
        python = sys.executable or "python3"
        return [python, "-I", str(self.runner), str(path), *self._curl(options, ctx)]

    # --- what a listing fell short by ---------------------------------------------------

    def fell_short(self, ctx: RunContext, left_out: list[LeftOut], **more: Any) -> None:
        """What a listing couldn't tell of (and what ``more`` there's to say of it), noted for
        what asks once it's done."""
        note = {"left": [astuple(part) for part in left_out], **more}
        safefs.write(ctx.job_dir / _SHORT, ctx.job_dir, json.dumps(note))

    def left_out(self, ctx: RunContext, said: list[str]) -> list[LeftOut]:
        """What its server didn't list (its folders, say), and files whose names can't be saved."""
        return [LeftOut(*part) for part in short(ctx).get("left", ())]

    # --- the sizes a listing lacked -----------------------------------------------------

    def _sizes(self, files: list[Item], ctx: RunContext, *own: str) -> Details:
        """HEAD requests for ``files``' sizes: one at a time, at most two a second, over a
        connection kept alive (as gallery-dl's lookups); with curl's options that are the tool's
        ``own`` for them."""
        if not files:
            return None
        urls = "".join(f'url = {curl_quoted(f.url)}\noutput = "/dev/null"\n' for f in files)  # type: ignore[arg-type]
        config = ctx.job_dir / f"sizes-{files[0].idx}.curlrc"  # (a part's: others run too)
        safefs.write(config, ctx.job_dir, urls)
        argv = [*fetch_args(ctx, *(f.url for f in files)), *own, *self._credentials(ctx)]  # type: ignore[misc]
        argv += ["--head", "--rate", "2/s", "--connect-timeout", "10"]
        said = "%{urlnum}\t%{http_code}\t%header{content-length}\t%{content_type}\n"
        argv += ["--write-out", said]

        def read(line: str) -> tuple[Item, dict[str, Any] | None] | None:
            num, status, length, kind = [*line.split("\t"), "", "", ""][:4]
            if not num.isdigit() or int(num) >= len(files):
                return None
            if status in _BUSY:  # (000: no answer)
                return files[int(num)], None
            item = files[int(num)]
            if status[:1] == "2" and length.isdigit() and not page_instead(item.name, kind):
                return item, {"size": int(length)}
            return None

        return [*argv, "-K", str(config)], read

    # --- downloading ----------------------------------------------------------------------

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        spec = {
            "mode": "get",
            "dir": str(ctx.job_dir),
            "root": str(ctx.download_dir),
            "tag": tag(ctx.url),
            "done": str(ctx.job_dir / DONE),
            "files": [self._asked(item, ctx) for item in ctx.selection or ()],
        }
        return self._run(options, ctx, spec)

    def _asked(self, item: Item, ctx: RunContext) -> dict[str, Any]:
        """A file to download, as the runner has it."""
        data = item.data or {}
        asked = {"key": item.key, "url": item.url, "path": data.get("path"), "size": item.size}
        return asked | {"exact": bool(data.get("exact"))}

    def _tag(self, item: Item, ctx: RunContext) -> str:
        """What a file's partial one is named by: the job's link's tag (``tag``), where each has a
        place of its own there."""
        return tag(ctx.url)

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
        """One of the runner's own lines."""
        if "run" in note:
            return f"$ {shlex.join(str(a) for a in note['run'])}"
        if "files" in note:
            state.notes["files"] = note["files"]
            return True
        if "stage" in note:
            state.step(note["stage"])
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
            what = "Removed or not accessible" if why.startswith("FTP") else "Removed"
            self.note_gone(state, ctx, note["gone"], f"{what} ({why})")
            self._end_file(state)
            return f"[{self.id}] {_name_of(note['gone'], ctx)}: {what.lower()} ({why})"
        if "failed" in note:
            state.failed += 1
            self.note_failed(state, ctx, note["failed"], note.get("why") or "Failed")
            self._end_file(state)
            return f"[{self.id}] {_name_of(note['failed'], ctx)}: {note.get('why')}"
        key = note.get("done") or note.get("present")
        if not key or not isinstance(note.get("path"), str) or not safe_path(note["path"]):
            return True  # (a file in the downloads, or none)
        path = str(ctx.download_dir / note["path"])
        state.add_file(path)
        if "present" in note:
            state.update(files_skipped=state.stats.get("files_skipped", 0) + 1)
            text = f"[{self.id}] {note['path']} already exists"
        else:
            state.notes["saved"] = state.notes.get("saved", 0) + (
                size_in(path, ctx.download_dir) or 0
            )
            state.update(files_done=state.stats.get("files_done", 0) + 1)
            text = f"[{self.id}] saved {path}"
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
        return set(record(ctx))

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        """Those its record has, still there, as big as they are, named from the folder they
        share."""
        saved = record(ctx)
        folders = Folders((str(ctx.download_dir / p) for p in saved.values()), ctx.download_dir)
        there = {k: p for k, p in saved.items() if folders.is_file(str(ctx.download_dir / p))}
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
        saved = record(ctx)
        wanted = {i.key: str(ctx.download_dir / saved[i.key]) for i in items if i.key in saved}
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
        part = ctx.download_dir / f"{path}.{self._tag(item, ctx)}.part"
        return str(part) if safefs.is_file(part, ctx.download_dir) else None

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """The job's partial files (``partial``) of the files listed."""
        parts = {
            item.key: str(ctx.download_dir / f"{path}.{self._tag(item, ctx)}.part")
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

    def previews(self, item: Item) -> bool:
        video = os.path.splitext(item.name)[1][1:].lower() in _VIDEOS
        return video and (bool(canonical(item.url or "")) or item.done)


# --- helpers ----------------------------------------------------------------------------------


def short(ctx: RunContext) -> dict[str, Any]:
    """What a job's last listing fell short by (``ListedFiles.fell_short``)."""
    try:
        note = json.loads(safefs.text(ctx.job_dir / _SHORT, ctx.job_dir) or "{}")
    except ValueError:
        return {}
    return note if isinstance(note, dict) else {}


def part(said: dict[str, Any]) -> LeftOut:
    """What a runner's line tells of that it left out (``left``)."""
    return LeftOut(str(said["left"]), str(said.get("why")), said.get("some") is True)


def tag(url: str) -> str:
    """What a job's partial files are named by (``<file>.<tag>.part``): its link's, however it's
    written (``same_key``), so that a download of the same link carries on from them (a removed
    one's, held: ``Partials``), but never another's."""
    return hashlib.sha256(same_key(url).encode()).hexdigest()[:10]


def record(ctx: RunContext) -> dict[str, str]:
    """The job's record of its files saved (or there already): where each is, from the
    downloads, by key; in the order they came."""
    return dict(ctx.record(DONE, _saved))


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
