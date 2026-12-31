"""megatools: files and folders shared on MEGA (they come encrypted; megatools decrypts them as
it downloads, and checks them). What megatools doesn't do, dl-ui asks MEGA's API itself
(``mega``): its files' keys and the pictures MEGA keeps of them, and their parts, for clips,
before they're downloaded."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import shlex
import sys
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dlui import safefs
from dlui.downloaders import ids, mega
from dlui.downloaders.base import (
    Downloader,
    Folders,
    Item,
    JobState,
    Media,
    RunContext,
    find_binary,
    mended,
    shared_names,
    size_in,
)
from dlui.downloaders.configs import ConfigFile, at_line, line_with
from dlui.downloaders.megatools_run import (
    AGAIN,
    OVER,
    OVER_QUOTA,
    link_kind,
    on_mega,
    size_of,
)
from dlui.errors import UserError
from dlui.jail.sandbox import Secret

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
_DAMAGED = "MAC mismatch"  # (its bytes aren't those that its link's checksum is of)
# What MEGA's answers mean, said along with them
_MEANS = {
    "ENOENT": "not on MEGA: removed, or the link is wrong",
    "EBLOCKED": "taken down by MEGA",
    "EOVERQUOTA": "MEGA transfer quota exceeded",
    "ETEMPUNAVAIL": "MEGA cannot send it right now",
    "EKEY": "the link's key is wrong",
}
_DEFAULTS = """\
# Default settings from dl-ui

# MEGA account (uncomment to sign in)
#[Login]
#Username = name@example.com
#Password = password
"""
# The settings that a config file may have, by their groups (megarc(5)): of others, it says nothing
_SETTINGS = {
    "Login": "Username Password TwoFactorSecret".split(),
    "Cache": ["Timeout"],
    "Network": "SpeedLimit UploadSpeedLimit DownloadSpeedLimit ParallelTransfers Proxy".split(),
    "Upload": ["CreatePreviews"],
    "UI": ["Colors"],
}
# A line of a config file (GLib's key file) that starts a group: its name
_GROUP = re.compile(r"[ \t\n\v\f\r]*\[([^\]]*)\][ \t]*\r?")
_SPACE = " \t\n\v\f\r"  # (GLib's)


def megarc(users: Iterable[Path], proxy: str | None) -> str:
    """megatools' config file for a job: the user's (if any; one after another, as what a later
    line says goes), with the profile's proxy in place of any they name (none for Direct: then
    the environment's, which has none). It reads one alone, which ``--proxy`` beats, but a
    command line is anyone's to read."""
    lines: list[str] = []
    for user in users:
        group = None
        for line in user.read_bytes().decode("utf-8-sig", "replace").split("\n"):  # (as GLib)
            if head := _GROUP.fullmatch(line):
                group = head[1]
            elif (
                group == "Network"
                and "=" in line
                and line.lstrip(_SPACE).split("=", 1)[0].rstrip(_SPACE) == "Proxy"
            ):
                continue  # (the profile's instead)
            lines.append(line)
    if proxy:
        value = proxy.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        heads = [(i, head[1]) for i, line in enumerate(lines) if (head := _GROUP.fullmatch(line))]
        network = next((i for i, name in heads if name == "Network"), None)
        if network is None:
            lines += ["[Network]", f"Proxy={value}"]
        else:
            lines.insert(network + 1, f"Proxy={value}")
    return "\n".join(lines) + "\n"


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

    config = ConfigFile("megatools", "megarc", "ini", _DEFAULTS)

    def release_notes(self, version: str) -> str | None:
        return "https://xff.cz/megatools/builds/NEWS"

    # --- its config file --------------------------------------------------------------------------

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        argv = [self.binary, "dl", "--config", Secret("megarc", text)]
        said = (await self.asked(argv, read))[1]
        if bad := re.search(r"Invalid ([\w.]+) in the config file", said):
            name = bad[1].rpartition(".")[2]
            return at_line(f"invalid {name}", line_with(text, name))
        if bad := re.search(r"([\w.]+) = \S+ in the config file is out of range \((.+)\)", said):
            name, (least, most) = bad[1].rpartition(".")[2], bad[2].split(" - ")
            return at_line(f"{name} must be {least} to {most}", line_with(text, name))
        if bad := re.search(r"Failed to open config file: \S+: (.*)", said):
            about = re.search("“(.*)”", bad[1])
            return at_line(bad[1], line_with(text, about[1]) if about else None)
        return None  # (then it asks for a link)

    def beaten(self, text: str, limit: int | None = None) -> list[int]:
        """Its proxy, which is the profile's, and its speeds."""
        ours = {"Proxy", *(name for name in _SETTINGS["Network"] if limit and "Speed" in name)}
        lines = enumerate(text.split("\n"), 1)
        return [n for n, line in lines if line.split("=")[0].strip(_SPACE) in ours]

    def unknown(self, text: str, config_dir: Path) -> list[int]:
        found, group = [], ""
        for n, line in enumerate(text.split("\n"), 1):
            if head := _GROUP.fullmatch(line):
                group = head[1]
                known = group in _SETTINGS
            else:
                name, is_one, _ = line.partition("=")
                known = not is_one or name.strip(_SPACE) in _SETTINGS.get(group, ())
            if not (known or line.lstrip(_SPACE).startswith("#")):
                found.append(n)
        return found

    # --- the links it's for -----------------------------------------------------------------------

    def score(self, url: str) -> int:
        # Every MEGA link, of those it can't take too (which it says, as they're added): yt-dlp,
        # which claims any site it has a name for, has no way to MEGA's files
        return 100 if link_kind(url) or on_mega(url) else 0

    def refuses(self, url: str) -> str | None:
        if link_kind(url):
            return None
        return "megatools only supports links to MEGA files, folders and collections"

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
        theirs = megarc(ctx.configs(self.config), ctx.proxy and ctx.proxy.url)
        argv += ["--config", Secret("megarc", theirs)]
        # Its input is the files' numbers: it never asks for a password (a login in the
        # config file without one goes without).
        argv.append("--no-ask-password")
        if ctx.limit:
            argv += ["--limit-speed", str(max(1, round(ctx.limit / 1024)))]  # KiB/s
        return argv

    def _run(self, options: dict[str, Any], ctx: RunContext, spec: dict[str, Any]) -> list[str]:
        """megatools_run, to do what ``spec`` says (written to the job's folder)."""
        path = ctx.job_dir / f"megatools-{spec['mode']}.json"
        safefs.write(path, ctx.job_dir, json.dumps(spec | {"ids": ctx.ids}))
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
            folder = ctx.download_dir / FOLDER
            return await asyncio.to_thread(_album_items, album, link, folder, ctx.its_id)
        spec = {"mode": "list", "link": url, "path": str(ctx.job_dir)}
        files = []
        for line in (await run(self._run(options, ctx, spec))).splitlines():
            try:
                info = mended(json.loads(line))
            except ValueError:
                continue
            if isinstance(info, dict) and info.get("key") and info.get("path"):
                files.append(info)
        items = await asyncio.to_thread(_items, files, ctx.download_dir / FOLDER, ctx.its_id)
        await _known(url, ctx, run, items)
        return items

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        path = (items[0].data or {}).get("path") if items else None
        return ids.without(path.split("/", 1)[0], ctx.its_id) if path else None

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
        names = shared_names(list(there.values()))
        items = []
        for key, path in there.items():
            if (size := _size_on_disk(path, folder)) is not None:
                data = {"path": path, "local": True}
                name = ids.without(names[path], ctx.its_id)
                items.append(Item(key, name, size=size, done=True, data=data))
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
        """Where MEGA has the video (``file_source``)."""
        return await self.file_source(item, options, ctx, run) if self.previews(item) else None

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """Where MEGA has the file, for a while: its parts come encrypted, and are decrypted
        as they come (its key known)."""
        link, key = mega.link(ctx.url), _key(item)
        if not (link and key):
            return None
        try:
            reply = mega.answer(await run(mega.argv(ctx, link, mega.download(link, item.key))))
        except mega.Gone:
            return None  # (no clips, for good)
        return mega.media(reply, key)

    async def quota_source(
        self, item: Item, ctx: RunContext, run: Callable[[list[str]], Awaitable[str]]
    ) -> Media | None:
        """Where MEGA has a listed file, to see whether its transfer quota lets it come, through
        the job's profile (None: it's empty). Raises OverQuota if MEGA says it doesn't (how long
        to wait, where it says), OSError if it couldn't tell."""
        link = mega.link(ctx.url)
        key = _key(item) or (link.key if link and link.kind == "file" else None)
        if not (link and key):
            raise OSError("not a MEGA file")
        reply = mega.answer(await run(mega.argv(ctx, link, mega.download(link, item.key))))
        return mega.media(reply, key)

    def comes(self, state: JobState) -> bool:
        return state.notes.get("saved", 0) > 0 or state.notes.get("got", 0) > 0

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith(_NOTE):
            try:
                note = mended(json.loads(line[len(_NOTE) :]))
            except ValueError:
                return None
            return self._note(note, state, ctx) if isinstance(note, dict) else None
        if match := _PROGRESS.match(line):
            self._progress(match, state, ctx)
            return True
        if match := AGAIN.match(line):  # it tries again by itself, a while later
            why = match["why"]
            over = "509" in why or bool(OVER.search(why))
            what = "Over quota" if over else "Connection lost"
            state.step(f"{what}; retrying", int(match["s"]))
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
            shown = ids.without(path, ctx.its_id) if path else None
            name = os.path.basename(shown) if shown else _name_of(key, ctx)
            state.notes |= {"had": note.get("had") or 0, "got": -1}
            state.update(downloading=[key], current=name, file_bytes=note.get("had") or 0)
            state.update(file_size=_size_of(key, ctx), stage="downloading")
            if state.title is None:
                state.set_title(shown.split("/", 1)[0] if shown else name)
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
            state.update(wait_until=mega.quota_until(wait))
            state.step("Over quota")
            seconds = mega.QUOTA_WAIT if wait is None else wait + mega.QUOTA_MARGIN
            when = f"in {seconds} s" + (" (MEGA gave no time)" if wait is None else "")
            return f"[megatools] MEGA transfer quota exceeded: retrying the files {when}"
        if "failed" in note:  # (megatools' error follows)
            state.failed += 1
            why = note.get("why") or ""
            answer = _ANSWER.search(why)
            if answer and answer[1] in _GONE:
                self.note_gone(state, ctx, note["failed"], _GONE[answer[1]])
            elif why == _DAMAGED == self.failed_keys(ctx).get(note["failed"], (0, ""))[1]:
                # Again: it was uploaded so, and each try takes all of it, of MEGA's quota too
                self.note_gone(state, ctx, note["failed"], "Damaged")
            elif why == OVER_QUOTA:  # (its site's, not the file's: not a try of its)
                self.note_failed(state, ctx, note["failed"], why, tried=False)
            else:  # this time: tried again
                self.note_failed(state, ctx, note["failed"], _explained(why))
            state.update(downloading=[], file_bytes=None, file_size=None)
            state.notes |= {"had": 0, "got": -1}
            self._how_far(state)
            return True
        key = note.get("done") or note.get("present")
        if not key or not isinstance(note.get("path"), str):
            return True
        path = os.path.normpath(folder / note["path"])
        if not path.startswith(os.path.join(os.path.normpath(folder), "")):
            return True  # (a file in its folder, or none)
        state.add_file(path)
        if state.title is None:  # (a file link's, which no line named before)
            state.set_title(ids.without(note["path"].split("/", 1)[0], ctx.its_id))
        if "present" in note:
            state.update(files_skipped=state.stats.get("files_skipped", 0) + 1)
            text = f"[megatools] {note['path']} already exists"
        else:
            size = size_in(path, ctx.download_dir) or 0
            state.notes["saved"] = state.notes.get("saved", 0) + size
            state.update(files_done=state.stats.get("files_done", 0) + 1)
            text = f"[megatools] saved {path}"
        state.update(downloading=[], file_bytes=None, file_size=None)
        state.notes |= {"had": 0, "got": -1}
        self._how_far(state)
        return text

    def _progress(self, match: re.Match[str], state: JobState, ctx: RunContext) -> None:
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
            state.update(current=(name := ids.without(match["name"], ctx.its_id)))
            if state.title is None:
                state.set_title(name)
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
        log.warning("No thumbnails for the files of %s yet: %s", link.handle, exc)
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
        raise UserError(f"MEGA collection: {exc}") from None
    except OSError as exc:  # (MEGA didn't answer, or turned it down just now)
        raise UserError(f"Could not read the MEGA collection: {exc}") from None


def _album_items(
    album: mega.Album, link: mega.Link, folder: Path, its_id: str | None
) -> list[Item]:
    """A collection's files, in a folder named after it (and its ID), each named as MEGA has it (as
    megatools names them: "/" as "_"; one named as another before it, numbered: "a (1).jpg"); those
    there already, as such."""
    top = _local(album.name or "") or f"MEGA collection {link.handle}"
    if its_id:
        top = ids.named(top, its_id, folder=True)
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


def _items(files: list[dict[str, Any]], folder: Path, its_id: str | None) -> list[Item]:
    """The listed files (those already in the downloads folder, as such), named from the
    folder they all share, without the link's ID. (Where a single archive goes isn't known: by its
    name there may be another, unless its ID is ``beside`` it.)"""
    names = shared_names([info["path"] for info in files])
    there = Folders((str(folder / info["path"]) for info in files if info.get("local")), folder)
    items = []
    for info in files:
        path, local = info["path"], bool(info.get("local"))
        if its_id and "/" not in path and ids.archive(path):
            local = local and there.is_file(str(folder / ids.beside(path, its_id)))
        there_now = local and there.is_file(str(folder / path))
        on_disk = _size_on_disk(path, folder) if there_now else None
        size = info.get("size") if on_disk is None else on_disk  # (as big as it is, if there)
        data = {"path": path, "local": local}
        name = ids.without(names[path], its_id)
        items.append(Item(info["key"], name, size=size, done=on_disk is not None, data=data))
    return items


def _size_on_disk(path: str, folder: Path) -> int | None:
    """The size of the file at ``path`` in ``folder``; None if it isn't there (deleted meanwhile,
    say), or isn't in it (a record's word for where it is, a tool's)."""
    return size_in(path, folder)


def _record(ctx: RunContext) -> dict[str, str]:
    """The job's record of its files saved (or there already): where each is, from the
    downloads' "mega" folder, by key; in the order they came."""
    return dict(ctx.record(_DONE, _saved))


def _saved(line: bytes) -> tuple[str, str] | None:
    """A line of it: a file's key, and where it is."""
    try:
        entry = mended(json.loads(line.decode("utf-8", "surrogateescape")))
        return entry["key"], entry["path"]
    except (ValueError, KeyError, TypeError):
        return None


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
