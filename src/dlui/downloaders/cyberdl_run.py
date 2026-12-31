"""cyberdrop-dl for dl-ui: list the files behind a link with it, and download those chosen with
curl, as an open directory's are (``opendir_run``'s ``Get``).

    python -I cyberdl_run.py SPEC SOCKET PROXY LINK FOLDER CURL [OPTION...]

Listing (``mode`` "list"): cyberdrop-dl goes through the link as it would to download it, but skips
every file (``--skip-and-mark-completed``), and writes what it knows of each (``--dump-json``): its
name and folders, its link, and what to ask for that with. Each is a JSON line here, as it's found;
why some, or all, couldn't be listed comes after them. What it has for this run alone (its history,
its log) is in FOLDER, which goes once this has ended (dl-ui sees to it); its settings (the user's)
go as soon as it has read them: the job's next tool, or profile, isn't to see them.

Downloading (``mode`` "get"): their links may be dead by their turn (many are signed for an hour or
so, or for one use), so one turned down has the files listed again, once, and is tried by its new
one. A file is told from the others by its site's own id for it, not by its link.

cyberdrop-dl takes HTTP proxies alone: it goes through one served here (``httpproxy``), at SOCKET
(a descriptor of dl-ui's), which goes on through the job's PROXY (a file with its URL); "-" for
both, for none. LINK is a file with the link as cyberdrop-dl takes it (a share's password in it). It
runs in its own Python (``cyberdl_start``).
"""

from __future__ import annotations

import contextlib
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dlui.downloaders import httpproxy, ids
from dlui.downloaders.cyberdl_start import MARK
from dlui.downloaders.opendir_run import (
    A_PAGE,
    Curl,
    Get,
    _File,
    _size,
    fit,
    local,
    log,
    numbered,
    say,
)

_START = Path(__file__).with_name("cyberdl_start.py")
# In the job's folder: where each file goes, by its key, once it's listed; and the cookies
# cyberdrop-dl had by the end of its last run (and a download's, as it began)
PATHS = "cyberdl-paths.json"
JAR = "cyberdl-cookies.txt"
_MINE = "cyberdl-get-cookies.txt"
# In a run's own: its settings, dl-ui's over them, and its log, which is there once it has those
_SETTINGS = ("config.yaml", "config.override.yaml")
_LOG = "downloader.log"
UNKNOWN = "cyberdrop-dl does not support this link"
# Files behind a link, and folders deep, at most: with more, it's going round in circles (a crawler
# that takes a folder's for its share's, say)
MOST, DEEP = 100_000, 50
ENDLESS = f"too many files (over {MOST:,}) or folders nested over {DEEP} deep"
_POLL = 0.2  # seconds between looks at what it has found
# HTTP statuses by which a dead link is turned down (a page that comes instead: another way)
_EXPIRED = frozenset({400, 401, 403, 404, 410})
# Seconds since its files were listed, or listed again, in which one turned down isn't by its age
_FRESH = 300.0
# Links it has no crawler for, or that its crawler makes nothing of
_UNKNOWN = frozenset({"Unknown URL path", "Unsupported"})
_SEE_LOG = "See logs for details"  # (its word for an error of its own)
# Whom it says it is: a Firefox on Linux, of its author's day, or itself by name
_ITS_OWN = re.compile(
    r"cyberdrop-dl/|Mozilla/5\.0 \(X11; Linux x86_64; rv:[\d.]+\) Gecko/\d+ Firefox/[\d.]+$"
)
PASSWORD = re.compile(r"([?&])password=([^&#\s]*)(&?)")  # as it takes a share's: in its link


def unlocked(text: str) -> str:
    """A link (or what has one) without its password."""
    return PASSWORD.sub(lambda m: m[1] if m[3] else "", text)


@dataclass
class Listed:
    """What a listing came to."""

    links: dict[str, dict[str, Any]] = field(default_factory=dict)  # by key: url, headers
    errors: list[str] = field(default_factory=list)  # why some of it, or all, couldn't be
    left: Counter[str] = field(default_factory=Counter)  # why files were left out: how many
    unknown: bool = False  # the link isn't one it knows
    endless: bool = False  # it was stopped: ENDLESS


class Lister:
    """cyberdrop-dl, as the job runs it."""

    def __init__(self, spec: dict[str, Any], proxy: str | None) -> None:
        self.spec = spec
        self.proxy = proxy
        self.job = os.path.realpath(spec["dir"])  # (as it writes files' folders)
        self.jar = os.path.join(self.job, JAR)
        self.folder = self.out = ""  # this run's; where it'd save files, if it did
        self.named = False  # whether the user's settings say what browser it is

    def settings(self) -> dict[str, Any]:
        """Its settings, over the user's: all it does is list, for this job, saying so in files;
        names are as they are."""
        ours: dict[str, Any] = {
            "download_folder": self.out,
            "dump_json": True,
            "downloads": {
                "skip_and_mark_completed": True,
                "delay": 0,
                "jitter": 0,
                "back_pressure": False,
            },
            "ignore_history": True,
            "filters": {"allow_files_with_no_extension": True},
            "subfolders": {
                "create": True,
                "group_loose_files": False,
                "include": {"domain": False, "album_id": False, "thread_id": False},
            },
            "max_file_name_length": 200,
            "max_folder_name_length": 200,
            "restrict_path": ["unix"],
            "logs": {
                "folder": self.folder,
                "level": "WARNING",  # (below that, it says the link, with its password)
                "console_level": "WARNING",
                "http_traffic": False,
                "rotate": False,
                "files": {
                    "main": _LOG,
                    "scrape_errors": "scrape_errors.csv",
                    "unsupported": "unsupported.csv",
                },
            },
            "ui": {"mode": "disabled", "show_stats": False},
            "min_free_space": "512MiB",  # (the least it takes)
            "preallocate": False,
            "update_check": False,
            "jdownloader": {"enabled": False},
            "sort": {"enabled": False},
            "notifications": {"webhook": None, "apprise": []},
            "network": {"proxy": self.proxy, "flaresolverr": None},
        }
        if self.spec.get("cookies"):
            ours["cookies"] = self.spec["cookies"]
        return ours

    def prepare(self) -> list[str]:
        """Its folder, and its command. The cookies of its last listing go first: they aren't for
        this one's links, nor for another profile's site."""
        Path(self.jar).unlink(missing_ok=True)
        own = os.path.realpath(self.spec["folder"])
        os.makedirs(own, mode=0o700, exist_ok=True)
        self.folder = tempfile.mkdtemp(dir=own)  # (as it lists them again: another)
        self.out = os.path.join(self.folder, "out")
        config, over = (Path(self.folder, name) for name in _SETTINGS)
        theirs = [Path(path).read_bytes() for path in self.spec["configs"]]
        config.write_bytes(theirs[0] if theirs else b"")
        named = re.compile(rb"(?m)^\s*[\"']?user_agent[\"']?\s*:")
        self.named = any(map(named.search, theirs))
        # (it lays this one over that; JSON is YAML)
        over.write_text(json.dumps(self.settings()), "utf-8")
        # (else it asks PeerTube's list of servers at each start; yt-dlp has them)
        args = ["download", self.spec["url"], "--config-file", str(config)]
        args += ["--crawlers.disabled", "+", "peertube"]
        spec = Path(self.folder, "start.json")
        started = {"plugins": self.spec["plugins"], "args": args, "jar": self.jar}
        started["config"], started["over"] = str(config), self.spec["configs"][1:]
        spec.write_text(json.dumps(started | {"given": self.spec["cookies"]}), "utf-8")
        return [self.spec["python"], "-I", str(_START), str(spec)]

    def run(self, found: Callable[[dict[str, Any]], None] = lambda file: None) -> Listed:
        """List the link's files, each given to ``found`` as it comes."""
        listed = Listed()
        argv = self.prepare()
        # (not the profile's proxy, nor its password: it has its own)
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")} | {
            "CDL_APPDATA_FOLDER": os.path.join(self.folder, "app"),
            "HOME": self.folder,
            "COLUMNS": "1000",  # (its log's lines whole)
        }
        output = Path(self.folder, "output.txt")
        lines = _Lines(os.path.join(self.folder, "downloader.results.jsonl"))
        first: dict[str, Any] | None = None  # the link's own file, till it's known to be the only

        def take(said: dict[str, Any], alone: bool = False) -> None:
            if alone:
                said["key"] = self.spec["link"]
            else:
                while said["key"] in listed.links:  # (one file, in two folders)
                    said["key"] += f" in {os.path.dirname(said['path'])}"
            listed.links[said["key"]] = {"url": said["url"], "headers": said["headers"]}
            if len(listed.links) > MOST or said["path"].count("/") > DEEP:
                listed.endless = True
            found(said)

        with (
            output.open("wb") as log_file,
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                cwd=self.folder,
                env=env,
            ) as proc,
        ):
            while True:
                over = proc.poll() is not None
                if over or os.path.exists(os.path.join(self.folder, _LOG)):
                    for name in _SETTINGS:
                        Path(self.folder, name).unlink(missing_ok=True)
                for line in lines.new():
                    if why := (line.get("extra_info") or {}).get(MARK):
                        listed.left[why] += 1
                    elif said := self.said(line):
                        if first is None and not listed.links and not line.get("parents"):
                            first = said
                            continue
                        if first is not None:
                            take(first)
                            first = None
                        take(said)
                    if listed.endless:
                        proc.kill()
                        over = True
                        break
                if over:
                    break
                time.sleep(_POLL)
        if first is not None:
            take(first, alone=True)
        said = _said(output)
        said += [f"{n} skipped: {why}" for why, n in listed.left.items()]
        for line in said:
            log(line)
        self.errors(listed, said, proc.returncode)
        shutil.rmtree(self.folder, ignore_errors=True)
        return listed

    def said(self, line: dict[str, Any]) -> dict[str, Any] | None:
        """A file, of what it writes of one: None if it isn't one that a link gets."""
        url = str(line.get("debrid_url") or line.get("url") or "")
        name = str(line.get("filename") or "")
        if not re.match(r"https?://[^/]", url) or not name:
            return None  # (what it writes of a post, say)
        folder = os.path.relpath(str(line.get("download_folder") or self.out), self.out)
        parts = [part for part in folder.split(os.sep) if part != "."]
        names = [local(fit(part.replace("/", "-")).encode()) for part in [*parts, name]]
        if None in names:
            say(left="file", why="file name cannot be saved")
            log(f"skipped a file whose name cannot be saved: {'/'.join([*parts, name])!r}")
            return None
        site, its_id = [*map(str, line.get("id") or ()), "", ""][:2]
        own = str(line.get("original_filename") or name)
        key = f"{site} {its_id}" + ("" if its_id.endswith(own) else f" {own}")
        when = line.get("uploaded_at")
        size = line.get("size")
        # Its page's link without its password; and not whom cyberdrop-dl says it is itself, as it's
        # curl that asks for the file (but whom the user's settings say, or that its site wants)
        headers = {str(k): unlocked(str(v)) for k, v in (line.get("headers") or {}).items()}
        for name in [name for name in headers if name.lower() == "user-agent" and not self.named]:
            if _ITS_OWN.match(headers[name]):
                del headers[name]
        return {
            "key": " ".join(key.split()),
            "path": "/".join(names),  # type: ignore[arg-type]
            "url": url,
            "headers": headers,
            "size": size if isinstance(size, int) and size > 0 else None,
            "date": _iso(when) if isinstance(when, int) else None,
            "thumb": line.get("thumbnail") or None,
        }

    def errors(self, listed: Listed, said: list[str], code: int) -> None:
        """Why some of it, or all of it, couldn't be listed."""
        if listed.endless:
            return listed.errors.append(ENDLESS)
        failed = [line.partition("Scrape Failed: ")[2] for line in said if "Scrape Failed" in line]
        for row in _rows(os.path.join(self.folder, "scrape_errors.csv")):
            url, why = unlocked(row.get("url") or ""), row.get("error") or "failed"
            if why == _SEE_LOG:
                its = next((line for line in failed if line.startswith(url)), "")
                why = its[len(url) :].strip().removeprefix("(").removesuffix(")") or why
            if status := re.match(r"(\d{3}) (.+)", why):
                why = f"HTTP Error {status[1]}: {status[2]}"
            if why in _UNKNOWN and not row.get("parent"):
                listed.unknown = True
            listed.errors.append(why)
        if any(not row.get("origin") for row in _rows(f"{self.folder}/unsupported.csv")):
            listed.unknown = True
        if code and not listed.errors:
            listed.errors.append(f"cyberdrop-dl stopped: {[f'exit code {code}', *said][-1]}")


class _Lines:
    """The lines of a JSONL file that another process writes, as they come."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.at = 0

    def new(self) -> Iterator[dict[str, Any]]:
        try:
            with open(self.path, "rb") as file:
                file.seek(self.at)
                come = file.read()
        except FileNotFoundError:
            return
        whole = come[: come.rfind(b"\n") + 1]  # (one it's writing: next time)
        self.at += len(whole)
        for line in whole.splitlines():
            try:
                said = json.loads(line)
            except ValueError:
                continue
            if isinstance(said, dict):
                yield said


def _said(output: Path) -> list[str]:
    """What it said, but for what's no news here, nor a link's password."""
    text = unlocked(output.read_text("utf-8", "replace"))
    lines = [line.strip(" ─│╭╮╰╯") for line in text.splitlines()]  # (its errors come in boxes)
    quiet = re.compile(r"$|INFO |WARNING +(?:This process should NOT be run|Unsupported URL)")
    return [line for line in lines if not quiet.match(line)]


def _rows(path: str) -> list[dict[str, str]]:
    try:
        with open(path, encoding="utf-8", newline="") as file:
            return list(csv.DictReader(file))
    except FileNotFoundError:
        return []


def _iso(when: int) -> str | None:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(when))
    except (ValueError, OverflowError, OSError):
        return None


# --- listing ------------------------------------------------------------------------------------


def listing(spec: dict[str, Any], lister: Lister) -> int:
    """The files, each with its place: one name for each, the same as it was if they were listed
    before (two files in a folder may have one name)."""
    record = Path(spec["dir"], PATHS)
    try:
        paths = json.loads(record.read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        paths = {}
    taken = set(paths.values())

    def found(said: dict[str, Any]) -> None:
        path = paths.get(said["key"])
        if path is None:
            n = 0
            while (path := numbered(said["path"], n) if n else said["path"]) in taken:
                n += 1
            taken.add(path)
            paths[said["key"]] = path
        say(file={**said, "path": path})

    listed = lister.run(found)
    if not listed.endless:
        record.write_text(json.dumps(paths, ensure_ascii=False), "utf-8")
        if listed.links:  # (some of it: a folder or a file it couldn't read, say)
            for why in listed.errors:
                say(left="item", why=why)
            for why in listed.left.elements():
                say(left="file", why=why)
            return 0
    if listed.unknown:
        say(not_listing=UNKNOWN)
        return 3
    left = "".join(f": {why}" for why in list(listed.left)[:1])
    say(error=listed.errors[0] if listed.errors else f"No files found{left}")
    return 4


# --- downloading --------------------------------------------------------------------------------


class Fetch(Get):
    """A download of the files asked for, each by its link as it is by then."""

    def __init__(self, spec: dict[str, Any], curl: Curl, lister: Lister) -> None:
        super().__init__(spec, curl)
        self.lister = lister
        self.curl.cookies = self.cookies()
        self.listed: Listed | None = None  # the files as it listed them again itself, and when
        self.listed_at = 0.0
        self.down: tuple[str, int, bool] | None = None  # how the last file was turned down
        self.whose: dict[str, str] = {}  # the files that the job has, by where they are: their keys
        for had in _Lines(self.record).new():
            self.whose[os.path.join(self.root, str(had.get("path"))).casefold()] = str(had["key"])
        self.apart = {asked["key"]: asked["id"] for asked in self.asked if asked.get("apart")}

    def run(self) -> int:
        self.note(files=len(self.asked))
        for asked in self.asked:
            if file := self.prepare(asked):
                self.one(file)
        return 1 if self.troubles else 0

    def one(self, file: _File) -> None:
        self.download(file)
        if self.down and (self.down[0] == A_PAGE or self.down[1] in _EXPIRED) and self.again(file):
            self.download(file)
        if self.down:
            super().refused(file, *self.down)

    def download(self, file: _File) -> None:
        self.down = None
        if self.batch([file], resume=file.had > 0):  # (its server can't carry it on, say)
            self.batch([file], plain=True)

    def refused(self, file: _File, why: str, status: int = 0, gone: bool = False) -> None:
        self.down = why, status, gone

    def again(self, file: _File) -> bool:
        """A file turned down: whether it has a new link to try, its link's files listed again. Not
        if they just were, as the file's own link was from then."""
        anew = not self.listed or time.monotonic() - self.listed_at > _FRESH
        if anew:
            self.note(stage="Fetching new links")  # (they may have expired)
            log("a link was refused: listing the files again for new links")
            self.listed = self.lister.run()
            self.listed_at = time.monotonic()
            self.curl.cookies = self.cookies()
            for asked in self.asked:
                asked.update(self.listed.links.get(asked["key"], {}))
        assert self.listed
        link = self.listed.links.get(file.key)
        if link and anew:
            file.url, file.headers = link["url"], link["headers"]
            file.had = _size(file.part) or 0
            return True
        if not link and self.listed.links and not self.listed.errors:
            self.down = "no longer available at the link", 404, True
        return False

    def there(self, asked: dict[str, Any], path: str, size: int) -> bool:
        """Whether the file at its place, of ``size`` bytes, is it: by its link's ID, in its path
        or ``beside`` it (``apart``), where no other link has that (``sure``), and it isn't another
        file of the share (names that differ in their case alone may be one there); else as big,
        as its listing said or its server does. (Its path isn't its address: another folder shared
        may have the same name, and files of the same names in it.)"""
        its = asked.get("id")
        has = _ids_beside(path) if asked.get("apart") else {its} if f"[{its}]" in path else set()
        if has and its not in has:
            return False  # (another archive of its name)
        if has and asked.get("sure") and self.whose.get(path.casefold()) in (None, asked["key"]):
            return True
        if asked.get("size") is None:
            asked["size"] = self.curl.size(asked["url"], asked.get("headers") or {})
        return asked["size"] == size

    def saved(self, key: str, path: str, there: bool = False) -> None:
        self.whose[path.casefold()] = key
        if its := self.apart.get(key):
            with contextlib.suppress(OSError), open(ids.beside(path, its), "ab"):
                pass  # (where that name isn't too long)
        super().saved(key, path, there)

    def cookies(self) -> str | None:
        """Those that the files were listed with, in a file of its own: as they're listed again
        meanwhile (their file picker's opened, say), those go."""
        mine = os.path.join(self.lister.job, _MINE)
        try:
            shutil.copyfile(self.lister.jar, mine)
        except FileNotFoundError:
            return None
        return mine


def _ids_beside(path: str) -> set[str]:
    """The IDs ``beside`` an archive: whose it is, where there's one."""
    folder, name = os.path.split(path)
    starts = f"{name}_"
    names = (n for n in os.listdir(folder) if n.startswith(starts) and n.endswith(".id"))
    return {n[len(starts) : -len(".id")] for n in names}


def main(argv: list[str]) -> int:
    if len(argv) < 7:
        said = "usage: cyberdl_run.py SPEC SOCKET PROXY LINK FOLDER CURL [OPTION...]"
        print(said, file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # type: ignore[union-attr]
    spec = json.loads(Path(argv[1]).read_text("utf-8"))
    proxy = None
    if argv[2] != "-":
        proxy = httpproxy.serve(int(argv[2]), Path(argv[3]).read_text("utf-8"))
    own = {"url": Path(argv[4]).read_text("utf-8"), "folder": argv[5]}
    lister = Lister(spec["list"] | own, proxy)
    if spec["mode"] == "list":
        return listing(spec["list"], lister)
    return Fetch(spec, Curl(argv[6:], spec), lister).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
