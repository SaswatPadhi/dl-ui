"""megatools for dl-ui: list a MEGA link's files, or download those chosen, and tell which
is which.

megatools chooses a folder's files by their numbers in a tree it prints, read from its
standard input (``dl --choose-files``); dl-ui knows them by their handles, which
``dl --list`` prints, in the same order. This runs both, checks that they agree (the
folder didn't change in between), answers the tree with the numbers of the files asked
for, and follows megatools' output: it handles one chosen file after another, in a known
order, so each line it prints about one is about the next. On lines of its own
(``[dlui] {...}``) it says which file starts, is saved, was there already, failed or is
gone from the folder, and it keeps a record of those saved (or there) in the job's folder.

Run by dl-ui as ``python -I megatools_run.py SPEC MEGATOOLS dl [OPTION...]``, SPEC being a
JSON file: the link, and what to do (``mode``): "list" its files (a JSON line each, with
their sizes, about, as the tree has them), or "get" those asked for (``keys``; null: all)
into a folder (``path``), with a record (``done``); the link's folder, or its file, named with its
ID (``ids``), if this megatools can (dl-ui's change to it). A collection's files (which megatools
can't read: dl-ui lists them) are each named to it (``files``: each one's key, link and path
in the folder), and downloaded one at a time. With the standard library only (``-I``);
dl-ui's plugin imports the readers of megatools' output from here too.
"""

from __future__ import annotations

import collections
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import IO, Any
from urllib.parse import unquote

# The links megatools takes (as its dl does: tools/dl.c), after it undoes %-escapes, drops a
# query before "#" and turns the crawler form (/?_escaped_fragment_=...) into "/#...".
_HOST = r"^https?://(?:www\.)?mega(?:\.co\.nz|\.nz|\.app)"
_H, _FOLDER_KEY = r"([a-z0-9_-]{8})", r"([a-z0-9_-]{22})"
_FILES = tuple(
    re.compile(_HOST + form, re.I)
    for form in (
        rf"/#!{_H}!([a-z0-9_=-]{{43}}={{0,2}})$",  # (its key may have "=" anywhere)
        rf"/file/{_H}#([a-z0-9_-]{{43}}={{0,2}})$",
    )
)
_FOLDERS = tuple(
    re.compile(_HOST + form, re.I)
    for form in (
        rf"/#F!{_H}!{_FOLDER_KEY}(?:[!?]{_H})?$",
        rf"/folder/{_H}#{_FOLDER_KEY}/(?:file|folder)/{_H}$",
        rf"/folder/{_H}#{_FOLDER_KEY}$",
    )
)
# A collection (MEGA's shared album, a public Set), which megatools can't read: dl-ui lists it,
# and megatools (with dl-ui's change to it) downloads each of its files, as "<link's start>/file/
# <its handle>#<its key>" (collection_file)
_COLLECTIONS = (re.compile(_HOST + rf"/collection/{_H}#{_FOLDER_KEY}$", re.I),)
_CRAWLER = "/?_escaped_fragment_="

# "dl --list": "<link> <path>" a line, a folder's path ending with "/".
_LISTED = re.compile(r"^(https://mega\.nz/(?:file|folder)/\S+) (.+)$")
_NODE = re.compile(r"#[^/\s]*/(?:file|folder)/([A-Za-z0-9_-]+)$")  # a folder's file or folder
_FILE_LINK = re.compile(r"^https://mega\.nz/file/([A-Za-z0-9_-]+)#")  # a file link's own file
# The tree "dl --choose-files" prints: "1. top/", then "|--2. name/" and "   |--3. name (8.0 MiB)"
# (three spaces a level, though not always the right ones), folders ending with "/"; then a
# line that asks for the numbers.
_TOP = re.compile(r"^1\. (.+)$")
_BRANCH = re.compile(r"^(?: {3})*\|--(\d+)\. (.+)$")
_SIZED = re.compile(r"^(.+) \(([^()]+)\)$")
PROMPT = "Enter numbers of files or folders to download"
# GLib's sizes: "512 bytes", "1 byte", "8.0 MiB" (with a no-break space, in newer GLib)
_SIZE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*(bytes?|[KMGTPE]iB|[kMGTPE]B)$")
_SPAN = 4999  # numbers in a range: megatools skips a range of more than 5000

# What megatools prints of a chosen file (its local path, absolute: --path is): "F <path>"
# as it starts; with --print-names, the path once it's saved; else an error.
_STARTS = re.compile(r"^F (/.*)$")
_THERE = re.compile(r"^ERROR: File already exists at (/.*)$")
_NO_FOLDER = re.compile(r"^ERROR: Can't create local directory ")
_FAILED = re.compile(r"^ERROR: Download failed for (.*?): (.*)$")
# Of a file link: "Downloaded <name>", or "ERROR: Download failed for '<link>': Local file
# already exists: <folder>/<name>".
_SAVED = re.compile(r"^Downloaded (.+)$")
_LOCAL_THERE = re.compile(r"^Local file already exists: (/.*)$")
_FILE_THERE = re.compile(r"^File already exists: (/.*)$")  # (a file of a collection's: its own)
# A megatools without dl-ui's change to it, given a collection's file
_UNKNOWN = re.compile(r"^ERROR: Skipping invalid Mega download link: ")
NO_COLLECTIONS = (
    "ERROR: This megatools cannot download MEGA collections: build it with dl-ui's patches "
    "(scripts/megatools/build.sh)"
)
_PROGRESS = re.compile(r": \d{1,3}\.\d\d% - ")  # "<name>: 12.34% - ..."
# It tries a part of a file again by itself, sooner or later (for hours, over the quota)
AGAIN = re.compile(r"^WARNING: chunk download failed \((?P<why>.*)\), re-trying after (?P<s>\d+)")
# MEGA's transfer quota used up: megatools' error, saying how long to wait where MEGA said so
# (dl-ui's change to it: "... 509 (over quota: wait 1234 s)", "Over quota: wait 1234 s"), or its
# API's answer (EOVERQUOTA); or, without that change, its warning as it tries again (AGAIN)
OVER = re.compile(r"\bover quota\b|\bEOVERQUOTA\b", re.I)
_WAIT = re.compile(r"\bwait (\d+) s\b")
OVER_QUOTA = "MEGA transfer quota exceeded"
ATTEMPTS = 3  # reads of a folder that changes as it's read


@dataclass
class Entry:
    """A file or folder of a MEGA link, as megatools lists it."""

    path: str  # "top/folder/name", from the link's top (a folder's without "/")
    folder: bool
    handle: str | None = None  # the node's; None: the folder link's own top
    size: int | None = None  # bytes, about (as the tree has it); None: not known


def on_mega(url: str) -> bool:
    """Whether ``url`` is MEGA's, whatever it's a link to."""
    return re.match(_HOST + r"(?:[/?#]|$)", url.strip(), re.I) is not None


def link_kind(url: str) -> tuple[str, str] | None:
    """Whether ``url`` is a link to a "file", a "folder" (of which it may name one file or
    folder) or a "collection" (dl-ui's to list, megatools' to download, file by file), with its
    handle; None if it's none of them."""
    parsed = _parse(url)
    return parsed[:2] if parsed else None


def link_key(url: str) -> tuple[str, str, str] | None:
    """A MEGA link: whether it's to a "file", a "folder" or a "collection", its handle, and its key
    (after the "#", as written: base64)."""
    parsed = _parse(url)
    return (parsed[0], parsed[1], parsed[3]) if parsed else None


def link_id(url: str) -> str | None:
    """What a link megatools takes is of, however it's written (its host, form, escapes or
    key): "file <handle>", "folder <handle>", or one file or folder of a folder, "folder
    <handle> <its handle>"."""
    parsed = _parse(url)
    return " ".join(part for part in parsed[:3] if part) if parsed else None


def _parse(url: str) -> tuple[str, str, str | None, str] | None:
    """A link's kind, handle, the handle of the one file or folder of a folder it names (if
    any) and its key."""
    url = unquote(url)
    if _CRAWLER in url:
        base, _, fragment = url.partition(_CRAWLER)
        prefixed = fragment.startswith("!") or fragment.startswith("F!")
        url = f"{base}/#{'' if prefixed else '!'}{fragment}"
    url = url.strip()
    query, hash_ = url.find("?"), url.find("#")
    if 0 <= query < hash_:
        url = url[:query] + url[hash_:]
    for kind, patterns in (("file", _FILES), ("folder", _FOLDERS), ("collection", _COLLECTIONS)):
        for pattern in patterns:
            if match := pattern.match(url):
                named = match[3] if kind == "folder" and pattern.groups > 2 else None
                return kind, match[1], named, match[2]
    return None


def size_of(text: str) -> int | None:
    """Bytes in a size as GLib writes it: "512 bytes", "8.0 MiB" (one decimal: about)."""
    match = _SIZE.match(text.strip())
    if not match:
        return None
    unit = match[2]
    if unit.startswith("byte"):
        factor = 1
    else:
        power = " KMGTPE".index(unit[0].upper())
        factor = (1024 if unit.endswith("iB") else 1000) ** power
    return round(float(match[1].replace(",", ".")) * factor)


def parse_list(text: str) -> list[Entry]:
    """The files and folders ``dl --list`` printed, in its order."""
    entries = []
    for line in text.splitlines():
        if not (match := _LISTED.match(line)):
            continue
        link, path = match[1], match[2]
        folder = path.endswith("/")
        node = _NODE.search(link) or _FILE_LINK.match(link)
        entries.append(Entry(path[:-1] if folder else path, folder, node[1] if node else None))
    return entries


def parse_tree(lines: Iterable[str]) -> list[Entry]:
    """The files and folders of the tree ``dl --choose-files`` printed (its lines up to the
    one that asks for numbers), in its order (number n is the (n-1)th), each by its name
    alone (the tree's levels can be wrong, with two folders of the same name); files with
    their sizes, about."""
    entries: list[Entry] = []
    for line in lines:
        if line.startswith(PROMPT):
            break
        if not entries and (top := _TOP.match(line)):
            rest = top[1]
        elif entries and (branch := _BRANCH.match(line)) and int(branch[1]) == len(entries) + 1:
            rest = branch[2]
        else:
            continue
        if rest.endswith("/"):
            entries.append(Entry(rest[:-1], True))
        elif sized := _SIZED.match(rest):
            entries.append(Entry(sized[1], False, size=size_of(sized[2])))
        else:
            entries.append(Entry(rest, False))
    return entries


def agree(listed: list[Entry], tree: list[Entry]) -> bool:
    """Whether a listing and a tree are of the same files and folders, in the same order:
    then the tree's numbers are the listing's."""
    return len(listed) == len(tree) and all(
        (a.path.rsplit("/", 1)[-1], a.folder) == (b.path, b.folder)
        for a, b in zip(listed, tree, strict=True)
    )


def numbers(chosen: list[int]) -> str:
    """Ascending numbers as megatools reads them: "1-4 7 9-12"."""
    parts: list[str] = []
    first = last = 0
    for n in chosen:
        if parts and n == last + 1 and n - first < _SPAN:
            last = n
            parts[-1] = f"{first}-{last}"
            continue
        first = last = n
        parts.append(str(n))
    return " ".join(parts)


def certain(listed: list[Entry]) -> list[bool]:
    """Whether each file is saved where its path says: unless it or a folder above it has
    the name of another in the same folder, as megatools then numbers it ("name (1).jpg")
    by age, which isn't listed."""
    count = collections.Counter(entry.path for entry in listed)
    return [
        all(count["/".join(parts[:end])] == 1 for end in range(1, len(parts) + 1))
        for parts in (entry.path.split("/") for entry in listed)
    ]


def handling_order(listed: list[Entry], chosen: list[int]) -> list[int]:
    """The chosen numbers (ascending) in the order megatools handles them: as the tree has
    them, but those with the same path (files of the same name in one folder, or in two
    folders of the same name) the other way round, as it sorts them after it gathered them
    last first."""
    first: dict[str, int] = {}
    for n in chosen:
        first.setdefault(listed[n - 1].path, n)
    return sorted(chosen, key=lambda n: (first[listed[n - 1].path], -n))


# --- running it -------------------------------------------------------------------------


class Run:
    """One run: what it says as it goes (on standard output), and its record."""

    def __init__(self, spec: dict[str, Any], megatools: list[str]) -> None:
        self.link: str = spec["link"]
        self.path: str = spec["path"]
        self.keys: set[str] | None = None if spec.get("keys") is None else set(spec["keys"])
        self.record: str | None = spec.get("done")
        self.megatools = megatools
        # Files dl-ui gave it in memory (its config file), as /proc/self/fd/N: megatools
        # opens them too.
        self.fds = tuple(
            int(m[1]) for a in megatools if (m := re.fullmatch(r"/proc/self/fd/(\d+)", a))
        )
        if spec.get("ids") and self.takes("--ids"):
            self.megatools = [*megatools, "--ids"]
        self.named: list[dict[str, str]] = spec.get("files") or []  # (a collection's)
        self.listing = spec["mode"] == "list"  # (its output: the files, alone)
        self.troubles = 0  # files that failed, or are gone
        self.over = False  # over MEGA's transfer quota: the files after failed with it

    def takes(self, option: str) -> bool:
        """Whether this megatools knows an option (one of dl-ui's: a distro's doesn't)."""
        argv = [*self.megatools, option, "--version"]
        asked = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, pass_fds=self.fds
        )
        return asked.returncode == 0

    def say(self, **what: Any) -> None:
        if not self.listing:
            print("[dlui]", json.dumps(what), flush=True)

    def tell(self, line: str) -> None:
        """A line of megatools' (a listing's: its errors, which dl-ui reports); never one of its
        own notes: none of it (a file's name, as MEGA has it) starts a line as a note does, after a
        CR (a line's end, to dl-ui)."""
        line = "\r".join(f" {p}" if p.startswith("[dlui]") else p for p in line.split("\r"))
        print(line, file=sys.stderr if self.listing else sys.stdout, flush=True)

    def command(self, *extra: str, link: str | None = None) -> list[str]:
        argv = [*self.megatools, *extra, link or self.link]
        self.say(run=argv)
        return argv

    def saved(self, key: str, path: str, there: bool = False) -> None:
        """A file that is saved (or was there already): in the record, and said so."""
        relative = os.path.relpath(path, self.path)
        if self.record:
            with open(self.record, "a", encoding="utf-8") as record:
                record.write(json.dumps({"key": key, "path": relative}) + "\n")
        self.say(**{"present" if there else "done": key, "path": relative})

    def over_quota(self, line: str, key: str | None) -> bool:
        """Whether megatools' line says MEGA's transfer quota is used up, for the file it's on
        (``key``): if so, it failed with it, and it's said once (``quota``: how long MEGA says
        to wait, in seconds, if it says), for dl-ui to try them again then."""
        again = AGAIN.match(line)
        failed = _FAILED.match(line)
        if not (again and OVER.search(again["why"])) and not (failed and OVER.search(failed[2])):
            return False
        if not self.over:
            self.over = True
            wait = _WAIT.search(line)
            self.say(quota=int(wait[1]) if wait else None)
        if key is not None:
            self.quota_failed(key)
        return True

    def quota_failed(self, key: str) -> None:
        """A file that failed over the quota, or wasn't asked for after it was used up."""
        self.troubles += 1
        self.say(failed=key, why=OVER_QUOTA)

    def had(self, folder: str, handle: str) -> int:
        """What a run before left of a file, which megatools carries on: its bytes."""
        try:
            return os.path.getsize(os.path.join(folder, f".megatmp.{handle}"))
        except OSError:
            return 0

    def read(self) -> tuple[list[Entry], list[Entry]] | int:
        """The folder's listing, and its tree (to choose from: megatools waits for the numbers
        in ``self.chooser``); or megatools' exit code, if it couldn't read the folder."""
        argv = self.command("--list")
        listing = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, pass_fds=self.fds
        )
        if listing.returncode:
            for line in (_text(listing.stderr) or _text(listing.stdout)).splitlines():
                self.tell(line)
            return listing.returncode
        argv = self.command("--choose-files", "--print-names", "--path", self.path)
        self.chooser = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            pass_fds=self.fds,
        )
        assert self.chooser.stdout is not None
        self.lines = _lines(self.chooser.stdout)
        tree: list[str] = []
        for line in self.lines:
            tree.append(line)
            if line.startswith(PROMPT):
                return parse_list(_text(listing.stdout)), parse_tree(tree)
        for line in tree:  # it ended before asking: it couldn't read the folder
            self.tell(line)
        return self.chooser.wait() or 1

    def answer(self, chosen: list[int]) -> None:
        assert self.chooser.stdin is not None
        self.chooser.stdin.write(f"{numbers(chosen)}\n".encode())
        self.chooser.stdin.close()

    def files(self) -> int:
        """The link's files, a JSON line each: key, path, size (about; None: not known, as
        of a file link, or of a folder that changed each time it was read) and whether it's
        saved where its path says (``local``)."""
        kind = link_kind(self.link)
        if kind and kind[0] == "file":
            argv = self.command("--list")
            listing = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True, pass_fds=self.fds
            )
            for line in _text(listing.stderr).splitlines():
                self.tell(line)
            for entry in parse_list(_text(listing.stdout)):
                _print({"key": entry.handle, "path": entry.path, "size": None, "local": True})
            return listing.returncode
        for attempt in range(1, ATTEMPTS + 1):
            read = self.read()
            if isinstance(read, int):
                return read
            listed, tree = read
            self.answer([])  # nothing: it ends ("Nothing was selected")
            for _ in self.lines:
                pass
            self.chooser.wait()
            sized = agree(listed, tree)
            if sized or attempt == ATTEMPTS:
                sizes = [branch.size for branch in tree] if sized else [None] * len(listed)
                for entry, size, local in zip(listed, sizes, certain(listed), strict=True):
                    if not entry.folder:
                        info = {"key": entry.handle, "path": entry.path, "size": size}
                        _print(info | {"local": local})
                break
        return 0

    def file(self) -> int:
        """A file link's file, into the folder."""
        key = _handle(self.link)
        if self.keys is not None and key not in self.keys:
            return 0
        self.say(files=1)
        return self.one(key, self.link, self.path)

    def collection(self) -> int:
        """A collection's files, as dl-ui named them (it read the collection: megatools can't),
        one at a time, each at its path in the folder."""
        self.say(files=len(self.named))
        for named in self.named:
            if self.over:  # (the rest: not asked for, over the quota)
                self.quota_failed(named["key"])
                continue
            path = os.path.join(self.path, named["path"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if self.one(named["key"], named["link"], path) == _CANT:
                print(NO_COLLECTIONS, flush=True)
                return 1
        return 1 if self.troubles else 0

    def one(self, key: str, link: str, path: str) -> int:
        """One file: a file link's, into the folder (``path``); a collection's, at ``path``.
        megatools' exit code, 0 once it's saved (or there already); _CANT if this megatools
        can't take a collection's file."""
        folder = path if link == self.link else os.path.dirname(path)
        argv = self.command("--path", path, link=link)
        self.say(
            file=key,
            path=None if link == self.link else os.path.relpath(path, self.path),
            had=self.had(folder, key),
        )
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            pass_fds=self.fds,
        ) as proc:
            assert proc.stdout is not None
            ended = False
            unknown = False
            for line in _lines(proc.stdout):
                if ended or _PROGRESS.search(line):
                    self.tell(line)
                elif self.over_quota(line, key):
                    ended = True
                    proc.terminate()  # (one that tries again by itself: for hours)
                    self.tell(line)
                elif saved := _SAVED.match(line):
                    ended = True
                    self.tell(line)
                    self.saved(key, path if folder != path else os.path.join(path, saved[1]))
                elif (failed := _FAILED.match(line)) and (
                    there := _LOCAL_THERE.match(failed[2]) or _FILE_THERE.match(failed[2])
                ):
                    ended = True
                    self.saved(key, there[1], there=True)
                elif failed:
                    ended = True
                    self.troubles += 1
                    self.say(failed=key, why=failed[2])
                    self.tell(line)
                else:
                    unknown = unknown or (link != self.link and bool(_UNKNOWN.match(line)))
                    self.tell(line)
        if unknown:
            return _CANT
        if self.over:
            return 1
        return 0 if ended and not self.troubles else proc.returncode or 1

    def folder(self) -> int:
        """A folder link's chosen files (all: ``keys`` None), into the folder, each in the
        folders it is in, from the link's top."""
        for _ in range(ATTEMPTS):
            read = self.read()
            if isinstance(read, int):
                return read
            listed, tree = read
            if not agree(listed, tree):  # it changed: once more
                self.answer([])
                for _ in self.lines:
                    pass
                self.chooser.wait()
                continue
            files = {e.handle: n for n, e in enumerate(listed, 1) if not e.folder and e.handle}
            if self.keys is None:
                wanted = sorted(files.values())
            else:
                wanted = sorted(files[key] for key in self.keys if key in files)
                for key in sorted(self.keys - files.keys()):
                    self.troubles += 1
                    self.say(gone=key)
            self.say(files=len(wanted))
            self.answer(wanted)
            self.follow([listed[n - 1].handle for n in handling_order(listed, wanted)])
            return 0 if not self.troubles else 1 if self.over else self.chooser.wait() or 1
        self.tell("ERROR: The folder changed each time it was read: try again later")
        return 1

    def follow(self, queue: list[str | None]) -> None:
        """megatools' output as it downloads the chosen files (``queue``: their keys, in its
        order). A file it never got to (it stopped) is one that failed."""
        current: str | None = None
        first = True
        for line in self.lines:
            if first:  # after the prompt, "> " (what was typed isn't shown)
                line, first = line.removeprefix("> "), False
                if not line:
                    continue
            if self.over:  # (stopping: what it says as it ends)
                pass
            elif current is not None and self.over_quota(line, current):
                self.chooser.terminate()  # (one that tries again by itself: for hours)
                for key in queue:  # the others chosen: not asked for
                    if key:
                        self.quota_failed(key)
                queue, current = [], None
            elif (start := _STARTS.match(line)) and queue:
                current = queue.pop(0)
                folder = os.path.dirname(start[1])
                path = os.path.relpath(start[1], self.path)
                self.say(file=current, path=path, had=self.had(folder, current or ""))
            elif current is not None and line.startswith("/"):  # (--print-names)
                self.saved(current, line)
                current = None
                continue  # (its "F" line said where)
            elif (there := _THERE.match(line)) and queue:
                if key := queue.pop(0):
                    self.saved(key, there[1], there=True)
                continue
            elif _NO_FOLDER.match(line) and queue:
                if key := queue.pop(0):
                    self.troubles += 1
                    self.say(failed=key, why=line.removeprefix("ERROR: "))
            elif (failed := _FAILED.match(line)) and current is not None:
                self.troubles += 1
                self.say(failed=current, why=failed[2])
                current = None
            self.tell(line)
        self.chooser.wait()
        self.troubles += len(queue) + (current is not None)


_CANT = -1  # (one's code: this megatools can't take a collection's file)


def _handle(link: str) -> str:
    kind = link_kind(link)
    return kind[1] if kind else link


def _print(entry: dict[str, Any]) -> None:
    print(json.dumps(entry), flush=True)


def _lines(stream: IO[bytes]) -> Iterator[str]:
    """A stream's lines, without their ends; bytes that aren't UTF-8 kept as they are (a
    file's local name is its remote one, whatever it is)."""
    for raw in stream:
        yield _text(raw).rstrip("\r\n")


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: megatools_run.py SPEC MEGATOOLS dl [OPTION...]", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8", errors="surrogateescape", line_buffering=True)
    with open(argv[1], encoding="utf-8") as file:
        spec = json.load(file)
    run = Run(spec, argv[2:])
    kind = (link_kind(run.link) or ("", ""))[0]
    if kind == "collection":  # (dl-ui lists one: megatools can't)
        return 2 if run.listing else run.collection()
    if run.listing:
        return run.files()
    return run.file() if kind == "file" else run.folder()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
