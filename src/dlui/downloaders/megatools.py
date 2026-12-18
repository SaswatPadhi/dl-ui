"""megatools: files and folders shared on MEGA (they come encrypted; megatools decrypts them
as it downloads, and checks them). What megatools doesn't do, dl-ui asks MEGA's API itself
(``dlui.mega``): its files' keys and the pictures MEGA keeps of them, and their parts, for
clips, before they're downloaded."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import shlex
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dlui import mega, safefs
from dlui.downloaders.base import (
    Downloader,
    Folders,
    Item,
    JobState,
    Media,
    RunContext,
    find_binary,
    size_in,
)
from dlui.downloaders.megatools_run import (
    AGAIN,
    OVER,
    OVER_QUOTA,
    link_kind,
    on_mega,
    parse_list,
    size_of,
)
from dlui.errors import UserError
from dlui.options import OptionSpec
from dlui.rates import kept_rate
from dlui.sandbox import Secret

log = logging.getLogger(__name__)

# Runs megatools for dl-ui (see there), with the standard library only: isolated (-I).
_RUN = Path(__file__).with_name("megatools_run.py")
FOLDER = "mega"  # in the downloads folder: a folder link's top folder, or a file link's file
_DONE = "done.jsonl"  # in the job's folder: the files saved (or there already), a JSON line each
_NOTE = "[dlui] "  # its own lines
# "name: 12.34% - 1.0 MiB (1048576 bytes) of 8.0 MiB (512.0 KiB/s)", first "name: 0.00% -
# 0 bytes of 8.0 MiB", last "name: 100.00% - done 8.0 MiB (avg. 512.0 KiB/s)": of what the run
# gets of the file (of a file carried on: the rest of it). Sizes in GLib's format, about.
_PROGRESS = re.compile(
    r"^(?P<name>.+?): \d{1,3}\.\d\d% - (?:done (?P<all>.+?) \(avg\. .+\)"
    r"|(?P<got>.+?) of (?P<total>.+?)(?: \((?P<rate>[^()]+)/s\))?)$"
)
_EXACT = re.compile(r"(?:^|\()(\d+) bytes?\)?$")  # "512 bytes", "1.0 MiB (1048576 bytes)"
# MEGA's answers that a file (or folder) is no longer there: why, as the listing says
_GONE = {"ENOENT": "Removed", "EBLOCKED": "Taken down"}
_ANSWER = re.compile(r"Server returned error (E[A-Z]+)\b")
# What MEGA's answers mean, said along with them
_MEANS = {
    "ENOENT": "not on MEGA: removed, or the link is wrong",
    "EBLOCKED": "taken down by MEGA",
    "EOVERQUOTA": "over MEGA's transfer quota",
    "ETEMPUNAVAIL": "MEGA can't send it just now",
    "EKEY": "the link's key is wrong",
}
# A line of a config file (GLib's key file) that starts a group: its name
_GROUP = re.compile(r"[ \t\n\v\f\r]*\[([^\]]*)\][ \t]*\r?")
_SPACE = " \t\n\v\f\r"  # (GLib's)


def megarc(user: Path, proxy: str | None, agent: str | None = None) -> str:
    """megatools' config file for a job: the user's (if any), with the profile's proxy in
    place of any it names (none for Direct: then the environment's, which has none), and the
    User-Agent its requests send (``agent``; dl-ui's megatools reads that from it too). It
    reads one alone, which ``--proxy`` beats, but a command line is anyone's to read."""
    ours = {"Proxy": proxy, "UserAgent": agent}
    lines: list[str] = []
    if user.is_file():
        group = None
        for line in user.read_bytes().decode("utf-8", "replace").split("\n"):  # (as GLib)
            if head := _GROUP.fullmatch(line):
                group = head[1]
            elif (
                group == "Network"
                and "=" in line
                and line.lstrip(_SPACE).split("=", 1)[0].rstrip(_SPACE) in ours
            ):
                continue  # (the job's instead)
            lines.append(line)
    if given := [f"{key}={_escaped(value)}" for key, value in ours.items() if value]:
        heads = [(i, head[1]) for i, line in enumerate(lines) if (head := _GROUP.fullmatch(line))]
        network = next((i for i, name in heads if name == "Network"), None)
        if network is None:
            lines += ["[Network]", *given]
        else:
            lines[network + 1 : network + 1] = given
    return "\n".join(lines) + "\n"


def _escaped(value: str) -> str:
    """A value as GLib's key files write it."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")


_VIDEOS = frozenset("mp4 m4v mov webm mkv ogv flv avi wmv".split())  # (gallery-dl's)


class Megatools(Downloader):
    id = "megatools"
    name = "megatools"
    binary = "megatools"
    homepage = "https://xff.cz/megatools/"
    description = "Files and folders shared on MEGA."
    can_list = True
    quota = True  # (MEGA's transfer quota: clips only as asked for)
    folders = True  # (a folder's files, by their paths in it)
    version_args = ("dl", "--version")
    # Gone (ENOENT, EBLOCKED), or a link that's wrong: no retry fixes those.
    permanent_errors = re.compile(
        r"\b(?:ENOENT|EBLOCKED|EKEY|EACCESS|EARGS|EEXPIRED)\b|invalid Mega download link"
        r"|wrong key in the link|Node not found|: Invalid key$"
    )
    options = (
        OptionSpec(
            "rate_limit",
            "Max speed",
            "text",
            "",
            advanced=True,
            placeholder="e.g. 5M",
            pattern=r"\d+(\.\d+)?[KMGkmg]?",
        ),
    )

    def score(self, url: str) -> int:
        # Every MEGA link, of those it can't take too (which it says, as they're added): yt-dlp,
        # which claims any site it has a name for, has no way to MEGA's files
        return 100 if link_kind(url) or on_mega(url) else 0

    def refuses(self, url: str) -> str | None:
        if link_kind(url):
            return None
        return "megatools takes links to MEGA's files, folders and collections: not this one"

    def lists_first(self, url: str) -> bool:
        """A collection's: megatools can't read one, so dl-ui lists it, and names each of its
        files to megatools by its handle and key."""
        return (link_kind(url) or ("", ""))[0] == "collection"

    def parse_version(self, first_line: str) -> str:
        parts = first_line.split()  # "megatools 1.12.3 - command line tools for Mega.nz"
        return parts[1] if len(parts) > 1 else first_line

    def _megatools(self, options: dict[str, Any], ctx: RunContext) -> list[str]:
        """megatools dl, with the options it always has."""
        argv = [find_binary(self.binary), "dl"]
        user_config = ctx.config_dir / "megatools" / "megarc"
        config = megarc(user_config, ctx.proxy and ctx.proxy.url, mega.agent(ctx))
        argv += ["--config", Secret("megarc", config)]
        # Its input is the files' numbers: it never asks for a password (a login in the
        # config file without one goes without).
        argv.append("--no-ask-password")
        if limit := kept_rate(options.get("rate_limit") or None):
            argv += ["--limit-speed", str(max(1, round(limit / 1024)))]  # KiB/s
        return argv

    def _run(self, options: dict[str, Any], ctx: RunContext, spec: dict[str, Any]) -> list[str]:
        """megatools_run, to do what ``spec`` says (written to the job's folder)."""
        path = ctx.job_dir / f"megatools-{spec['mode']}.json"
        safefs.write(path, ctx.job_dir, json.dumps(spec))
        python = sys.executable or "python3"
        return [python, "-I", str(_RUN), str(path), *self._megatools(options, ctx)]

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        folder = ctx.download_dir / FOLDER
        folder.mkdir(exist_ok=True)  # (not the downloads folder: a volume, maybe not mounted)
        keys = None if ctx.selection is None else [item.key for item in ctx.selection]
        done = str(ctx.job_dir / _DONE)
        spec = {"mode": "get", "link": url, "path": str(folder), "keys": keys, "done": done}
        if (link := mega.link(url)) and link.kind == "collection":  # each file named to it
            spec["files"] = [
                {"key": item.key, "link": _file_of(link, item), "path": data["path"]}
                for item in ctx.selection or ()
                if (data := item.data or {}).get("key") and data.get("path")
            ]
        return self._run(options, ctx, spec)

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item]:
        """The link's files, at once: a folder's with their sizes, about (as MEGA's own apps
        show them), a file link's without; a collection's as MEGA's API has them (megatools
        can't read one)."""
        if (link := mega.link(url)) and link.kind == "collection":
            album = await _album(link, ctx, run)
            return await asyncio.to_thread(_album_items, album, link, ctx.download_dir / FOLDER)
        spec = {"mode": "list", "link": url, "path": str(ctx.job_dir)}
        files = []
        for line in (await run(self._run(options, ctx, spec))).splitlines():
            try:
                info = json.loads(line)
            except ValueError:
                continue
            if isinstance(info, dict) and info.get("key") and info.get("path"):
                files.append(info)
        items = await asyncio.to_thread(_items, files, ctx.download_dir / FOLDER)
        await _known(url, ctx, run, items)
        return items

    async def find_title(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> str | None:
        """The folder's name, the file's, or the collection's."""
        if (link := mega.link(url)) and link.kind == "collection":
            return (await _album(link, ctx, run)).name
        for entry in parse_list(await run([*self._megatools(options, ctx), "--list", url])):
            return entry.path.split("/", 1)[0]
        return None

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        path = (items[0].data or {}).get("path") if items else None
        return path.split("/", 1)[0] if path else None

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        paths = [p for item in items if (p := (item.data or {}).get("path"))]
        if not paths:
            prefix = f"{FOLDER}/"
            paths = [p[len(prefix) :] for p in saved if p.startswith(prefix)]
        if not paths:
            return super().folder(ctx, items, saved)
        tops = {
            p.split("/", 1)[0] if "/" in p else ""
            for p in paths
            if p and not os.path.isabs(p) and p != ".." and not p.startswith("../")
        }
        if len(tops) == 1 and (top := next(iter(tops))) and top not in (".", ".."):
            return f"{FOLDER}/{top}"
        return FOLDER

    def done_keys(self, ctx: RunContext) -> set[str]:
        return set(_record(ctx))

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        """Those its record has, still there, as big as they are, named as a listing has them."""
        record, folder = _record(ctx), ctx.download_dir / FOLDER
        folders = Folders((str(folder / path) for path in record.values()), ctx.download_dir)
        there = {key: path for key, path in record.items() if folders.is_file(str(folder / path))}
        if not there:
            return None
        names = _names(list(there.values()))
        items = []
        for key, path in there.items():
            if (size := _size_on_disk(path, folder)) is not None:
                data = {"path": path, "local": True}
                items.append(Item(key, names[path], size=size, done=True, data=data))
        return items or None

    def paths(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        """Where its record says (a file of the same name as another is numbered as megatools
        numbered it), else where the listing says it would be, if it can say."""
        record, folder = _record(ctx), ctx.download_dir / FOLDER
        wanted = {}
        for item in items:
            data = item.data or {}
            path = record.get(item.key) or (data.get("path") if data.get("local") else None)
            if path:
                wanted[item.key] = str(folder / path)
        folders = Folders(wanted.values(), ctx.download_dir)
        return {key: path for key, path in wanted.items() if folders.is_file(path)}

    def partial(self, ctx: RunContext, item: Item, state: JobState) -> str | None:
        """``.megatmp.<handle>``, in the folder the file goes in (as megatools writes it)."""
        if not (path := (item.data or {}).get("path")):
            return None
        part = ctx.download_dir / FOLDER / os.path.dirname(path) / f".megatmp.{item.key}"
        return str(part) if safefs.is_file(part, ctx.download_dir) else None

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """``.megatmp.<handle>`` (``partial``) of the files listed."""
        parts = {
            item.key: str(
                ctx.download_dir / FOLDER / os.path.dirname(path) / f".megatmp.{item.key}"
            )
            for item in items
            if (path := (item.data or {}).get("path"))
        }
        folders = Folders(parts.values(), ctx.download_dir)
        return {key: [part] for key, part in parts.items() if folders.is_file(part)}

    def own_picture(self, item: Item) -> bool:
        """MEGA's picture of it (encrypted), if it keeps one and its key is known."""
        return bool(item.thumb and item.thumb.startswith(mega.PICTURE) and _key(item))

    async def fetch_picture(self, item: Item, ctx: RunContext) -> bytes | None:
        link, key = mega.link(ctx.url), _key(item)
        if not (link and key and item.thumb and item.thumb.startswith(mega.PICTURE)):
            return None
        try:
            return await mega.fetch_picture(ctx, link, key, item.thumb.removeprefix(mega.PICTURE))
        except (mega.Gone, ValueError):  # (no longer on MEGA, or not a picture of it)
            return None

    def previews(self, item: Item) -> bool:
        """Of a video: cut from the file once it's downloaded, else from its parts, decrypted
        as MEGA sends them (its key known)."""
        video = os.path.splitext(item.name)[1][1:].lower() in _VIDEOS
        return video and (item.done or _key(item) is not None)

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """Where MEGA has the video, for a while: its parts come encrypted, and are decrypted
        as they come (its key known)."""
        link, key = mega.link(ctx.url), _key(item)
        if not (link and key and self.previews(item)):
            return None
        try:
            reply = mega.answer(await run(mega.argv(ctx, link, mega.download(link, item.key))))
        except mega.Gone:
            return None  # (no clips, for good)
        return mega.media(reply, key, ctx)

    async def quota_probe(
        self, item: Item, ctx: RunContext, run: Callable[[list[str]], Awaitable[str]]
    ) -> None:
        """Whether MEGA's transfer quota lets a listed file come, through the job's profile: its
        download answer, then its first bytes. Raises OverQuota if not (how long to wait, where
        MEGA says), OSError if it couldn't tell."""
        link = mega.link(ctx.url)
        key = _key(item) or (link.key if link and link.kind == "file" else None)
        if not (link and key):
            raise OSError("not a file MEGA could be asked about")
        reply = mega.answer(await run(mega.argv(ctx, link, mega.download(link, item.key))))
        if media := mega.media(reply, key, ctx):  # (an empty file: nothing to tell)
            from dlui import previews  # (here: it imports the plugins)

            await previews.probe(media, ctx)

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith(_NOTE):
            try:
                note = json.loads(line[len(_NOTE) :])
            except ValueError:
                return None
            return self._note(note, state, ctx) if isinstance(note, dict) else None
        if match := _PROGRESS.match(line):
            self._progress(match, state)
            return True
        if match := AGAIN.match(line):  # it tries again by itself, a while later
            why = match["why"]
            over = "509" in why or bool(OVER.search(why))
            what = "over MEGA's transfer quota" if over else "the download broke off"
            state.update(stage=f"{what}: trying again in {match['s']} s")
            return None
        if line.startswith("ERROR: "):
            state.add_error(_explained(line.removeprefix("ERROR: ")))
            return None
        if line.startswith("WARNING: Nothing was selected"):
            return True  # (all chosen files are gone)
        return None

    def _note(self, note: dict[str, Any], state: JobState, ctx: RunContext) -> bool | str:
        """One of megatools_run's own lines."""
        folder = ctx.download_dir / FOLDER
        if "run" in note:
            return f"$ {shlex.join(note['run'])}"
        if "files" in note:
            state.notes["files"] = note["files"]
            return True
        if "file" in note:  # it starts on a file
            key, path = note["file"], note.get("path")
            name = os.path.basename(path) if path else _name_of(key, ctx)
            state.notes |= {"had": note.get("had") or 0, "got": -1}
            state.update(downloading=[key], current=name, file_bytes=note.get("had") or 0)
            state.update(file_size=_size_of(key, ctx), stage="downloading")
            if state.title is None:
                state.set_title(path.split("/", 1)[0] if path else name)
            self._how_far(state)
            return True
        if "gone" in note:  # chosen, but no longer in the folder
            key = note["gone"]
            state.failed += 1
            self.note_gone(state, ctx, key, "Removed")
            self._how_far(state)
            return f"[megatools] {_name_of(key, ctx) or key}: no longer in the folder"
        if "quota" in note:  # MEGA's transfer quota used up: its files are tried again then
            wait = note["quota"] if isinstance(note["quota"], int) and note["quota"] >= 0 else None
            state.update(wait_until=mega.quota_until(wait), stage=mega.OVER_QUOTA)
            seconds = mega.QUOTA_WAIT if wait is None else wait + mega.QUOTA_MARGIN
            when = f"in {seconds} s" + (" (MEGA didn't say when)" if wait is None else "")
            return f"[megatools] over MEGA's transfer quota: its files are tried again {when}"
        if "failed" in note:  # (megatools' error follows)
            state.failed += 1
            why = note.get("why") or ""
            answer = _ANSWER.search(why)
            if answer and answer[1] in _GONE:
                self.note_gone(state, ctx, note["failed"], _GONE[answer[1]])
            elif why == OVER_QUOTA:  # (its site's, not the file's: not a try of its)
                self.note_failed(state, ctx, note["failed"], why, tried=False)
            else:  # this time: tried again
                self.note_failed(state, ctx, note["failed"], _explained(why))
            state.update(downloading=[], file_bytes=None, file_size=None)
            state.notes |= {"had": 0, "got": -1}
            self._how_far(state)
            return True
        key = note.get("done") or note.get("present")
        if not key or not note.get("path"):
            return True
        path = str(folder / note["path"])
        state.add_file(path)
        if state.title is None:  # (a file link's, which no line named before)
            state.set_title(note["path"].split("/", 1)[0])
        if "present" in note:
            state.update(files_skipped=state.stats.get("files_skipped", 0) + 1)
            text = f"[megatools] {note['path']} is there already"
        else:
            size = size_in(path, ctx.download_dir) or 0
            state.notes["saved"] = state.notes.get("saved", 0) + size
            state.update(files_done=state.stats.get("files_done", 0) + 1)
            text = f"[megatools] saved {path}"
        state.update(downloading=[], file_bytes=None, file_size=None)
        state.notes |= {"had": 0, "got": -1}
        self._how_far(state)
        return text

    def _progress(self, match: re.Match[str], state: JobState) -> None:
        """How far it is with the file it's on (of all of it: what a run before got, too)."""
        had = state.notes.get("had", 0)
        if match["all"] is not None:  # done
            total = size_of(match["all"])
            got = total
        else:
            exact = _EXACT.search(match["got"])
            got = int(exact[1]) if exact else size_of(match["got"])
            total = size_of(match["total"])
        if got is None:
            return
        if state.stats.get("current") is None:  # a file link's file: named as it comes
            state.update(current=match["name"])
            if state.title is None:
                state.set_title(match["name"])
        if total is not None:
            state.update(file_size=had + total)
        state.update(file_bytes=had + got)
        if got > state.notes.get("got", -1):  # (not each time it tries again)
            state.update(stage="downloading")
        state.notes["got"] = got
        if match["rate"] is not None and (speed := size_of(match["rate"])) is not None:
            state.update(speed=speed)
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
        speed = stats.get("speed")
        if files == 1 and size and got is not None and speed:  # (a listed job's: the queue's)
            state.update(eta=round(max(size - got, 0) / speed))


async def _known(
    url: str, ctx: RunContext, run: Callable[..., Awaitable[str]], items: list[Item]
) -> None:
    """Each listed file's key, and the biggest picture MEGA keeps of it, as MEGA's API has them
    (megatools tells of neither): for pictures and clips before it's downloaded. Without them
    (MEGA didn't answer just now), a file has neither until it's downloaded, or listed again."""
    if not items or not (link := mega.link(url)) or link.kind == "collection":  # (listed so)
        return
    command = mega.argv(ctx, link, mega.listing(link), mega.LISTING_TIMEOUT)
    try:
        nodes = mega.nodes(link, mega.answer(await run(command)))
    except (UserError, OSError) as exc:
        log.warning("no pictures of %s's files for now: %s", link.handle, exc)
        return
    for item in items:
        if node := nodes.get(item.key):
            item.data = {**(item.data or {}), "key": mega.b64encode(node.key)}
            handle = mega.picture(node.pictures)
            item.thumb = f"{mega.PICTURE}{handle}" if handle else None


async def _album(
    link: mega.Link, ctx: RunContext, run: Callable[..., Awaitable[str]]
) -> mega.Album:
    """A collection, as MEGA's API has it. Raises UserError if MEGA doesn't have it (anymore), or
    OSError if it didn't answer just now."""
    command = mega.argv(ctx, link, mega.listing(link), mega.LISTING_TIMEOUT)
    try:
        return mega.album(link, mega.answer(await run(command)))
    except mega.Gone as exc:
        raise UserError(f"MEGA's collection: {exc}") from None
    except OSError as exc:  # (MEGA didn't answer, or turned it down just now)
        raise UserError(f"MEGA's collection couldn't be read just now: {exc}") from None


def _album_items(album: mega.Album, link: mega.Link, folder: Path) -> list[Item]:
    """A collection's files, in a folder named after it, each named as MEGA has it (as megatools
    names them: "/" as "_"; one named as another before it, numbered: "a (1).jpg"); those there
    already, as such."""
    top = _local(album.name or "") or f"MEGA collection {link.handle}"
    taken: set[str] = set()
    items = []
    for element in album.files:
        name = _local(element.name) or element.handle
        stem, ext = os.path.splitext(name)
        for n in itertools.count(1):
            if name not in taken:
                break
            name = f"{stem} ({n}){ext}"
        taken.add(name)
        path = f"{top}/{name}"
        on_disk = _size_on_disk(path, folder)
        picture = mega.picture(element.pictures)
        when = element.stamp and datetime.fromtimestamp(element.stamp, UTC)
        items.append(
            Item(
                element.handle,
                name,
                size=element.size if on_disk is None else on_disk,
                date=when.isoformat(timespec="seconds") if when else None,
                thumb=f"{mega.PICTURE}{picture}" if picture else None,
                done=on_disk is not None,
                data={"path": path, "local": True, "key": mega.b64encode(element.key)},
            )
        )
    return items


def _local(name: str) -> str:
    """A name as a file's (or a folder's), as megatools makes one: "/" as "_"; "" for one that
    can't be ("", ".", "..")."""
    name = name.replace("/", "_").replace("\0", "_")
    return "" if name in ("", ".", "..") else name


def _file_of(link: mega.Link, item: Item) -> str:
    """A collection's file, as megatools takes it (with dl-ui's change to it): its handle, and
    its key, which dl-ui read from the collection."""
    return f"https://mega.nz/collection/{link.handle}/file/{item.key}#{(item.data or {})['key']}"


def _key(item: Item) -> bytes | None:
    """A listed file's key, as MEGA's API had it."""
    try:
        key = mega.b64decode((item.data or {}).get("key") or "")
    except ValueError:
        return None
    return key if len(key) == 32 else None


def _items(files: list[dict[str, Any]], folder: Path) -> list[Item]:
    """The listed files (those already in the downloads folder, as such), named from the
    folder they all share."""
    names = _names([info["path"] for info in files])
    there = Folders((str(folder / info["path"]) for info in files if info.get("local")), folder)
    items = []
    for info in files:
        path, local = info["path"], bool(info.get("local"))
        there_now = local and there.is_file(str(folder / path))
        on_disk = _size_on_disk(path, folder) if there_now else None
        size = info.get("size") if on_disk is None else on_disk  # (as big as it is, if there)
        data = {"path": path, "local": local}
        items.append(Item(info["key"], names[path], size=size, done=on_disk is not None, data=data))
    return items


def _size_on_disk(path: str, folder: Path) -> int | None:
    """The size of the file at ``path`` in ``folder``; None if it isn't there (deleted meanwhile,
    say), or isn't in it (a record's word for where it is, a tool's)."""
    return size_in(path, folder)


def _names(paths: list[str]) -> dict[str, str]:
    """The files' names, from the folder they all share: "photos/1.jpg" of "Trip/photos/1.jpg",
    "1.jpg" of all of them in "Trip/photos"."""
    folders = [os.path.dirname(path) for path in paths]
    common = os.path.commonpath(folders) if folders and all(folders) else ""
    start = len(common) + 1 if common else 0
    return {path: path[start:] or path for path in paths}


def _record(ctx: RunContext) -> dict[str, str]:
    """The job's record of its files saved (or there already): where each is, from the
    downloads' "mega" folder, by key; in the order they came."""
    found: dict[str, str] = {}
    record = safefs.read(ctx.job_dir / _DONE, ctx.job_dir) or b""
    lines = record.decode("utf-8", "surrogateescape").splitlines()
    for line in lines:
        try:
            entry = json.loads(line)
            found[entry["key"]] = entry["path"]
        except (ValueError, KeyError, TypeError):
            continue
    return found


def _name_of(key: str, ctx: RunContext) -> str | None:
    """A chosen file's name, as listed."""
    return next((item.name for item in ctx.selection or () if item.key == key), None)


def _size_of(key: str, ctx: RunContext) -> int | None:
    return next((item.size for item in ctx.selection or () if item.key == key), None)


def _explained(message: str) -> str:
    """megatools' error, with what MEGA's answer in it means."""
    answer = _ANSWER.search(message)
    if answer and answer[1] in _MEANS:
        return f"{message} ({_MEANS[answer[1]]})"
    if "509" in message:  # (its storage servers')
        return f"{message} ({_MEANS['EOVERQUOTA']})"
    return message
