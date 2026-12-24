"""The job manager: queue, worker pool and per-job lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Coroutine, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dlui import browse, mega, peeks, previews, safefs, sandbox
from dlui.agents import user_agent
from dlui.config import Settings
from dlui.downloaders import AUTO, Downloader, Item, JobState, Media, Outcome, Registry, RunContext
from dlui.downloaders.base import (
    Folders,
    Unsuited,
    common_folder,
    forget_failed,
    forget_gone,
    size_in,
)
from dlui.downloaders.matchers import same_key, site_label
from dlui.downloaders.registry import Preference
from dlui.errors import NoSourceNow, OverQuota, UserError
from dlui.events import EventBus
from dlui.ffmpeg import folder
from dlui.options import masked, unmasked
from dlui.previews import (
    NO_CLIPS,
    Choice,
    Refused,
    Relay,
    Unseekable,
    cut,
    firsts,
    length,
    preview_id,
    starts,
)
from dlui.proxies import DIRECT, DIRECT_ID, MASK, ProxyProfile, cache_key, redact, scrubbed_env
from dlui.rates import MOST, format_rate, kept_rate
from dlui.runner import run_process
from dlui.sorting import GROUPS, SORTS, sort_jobs
from dlui.store import (
    CANCELLED,
    COMPLETED,
    FAILED,
    MAX_REFRESH_HOURS,
    PAUSED,
    QUEUED,
    RUNNING,
    Job,
    Store,
    arrived,
    new_job_id,
    now,
)
from dlui.thumbs import fetching, from_url, makedirs, stop_fetching, thumb_id, thumbnail

log = logging.getLogger(__name__)

EMIT_INTERVAL = 0.5  # seconds between live updates per job
STOP_WAIT = 15.0  # s: for a tool to stop writing a file that's being deleted (its grace is 10 s)
NOTE_AGAIN = 3.0  # s: where a running tool writes, asked again so often while it says nowhere
SAVE_INTERVAL = 5.0  # seconds between progress writes to SQLite
# A failure that isn't permanent (see Downloader.is_permanent) is retried after
# these delays, so a job runs at most len(RETRY_DELAYS) + 1 times by itself.
RETRY_DELAYS = (60, 300, 1800)
# In the stats of a job whose files failed (it ended well but for them: failed, till they're in):
# they're tried again by themselves, as it runs next
RETRY_FILES = "retry_files"
# In a paused job's stats: its listed files asked for now (Download now), by index: it runs for
# those alone, ahead of the jobs waiting, and is paused again once they're done (or failed)
GRAB = "grab"
# Such a job resumed as it waits for them: those first as it runs (still ahead of the jobs
# waiting), then the others
FIRST = "first"
# A run's stat: until when its site said to wait (MEGA's transfer quota, used up): the job, or its
# files that failed, are tried again then, not after RETRY_DELAYS, and as often as it comes (the
# run isn't a failed try)
WAIT_UNTIL = "wait_until"
MAX_LISTINGS = 4  # file listings that run at the same time
SETTLING = 10  # seconds what's asked of a job waits for its run's end to be saved (_settled)
# Through each proxy profile, unless Settings says otherwise: lookups that run at the same time
# (every download's sizes, as they take turns, and its pictures and clips ahead of time: _Shared),
# and the videos a yt-dlp lookup extracts in a run
LOOKUPS, LOOKUP_VIDEOS = 4, 10
AHEAD = -1  # pictures' and clips' ahead of time place among lookups waiting: first (_Shared)
REFRESHES = 2  # jobs whose files are listed again in the background at the same time
REFRESH_CHECK = 60.0  # seconds between looks for jobs whose files are due to be listed again
LOOKUP_SAVE_INTERVAL = 2.0  # seconds between saves of the sizes found
LISTING_SHOW_INTERVAL = 2.0  # seconds between showings of the files a listing has found so far
# A listing that found its link isn't its tool's kind, which another tool took over (_fall_back)
_FELL_BACK: dict[str, Any] = {"state": "fell back"}
# Files found while a listing goes on have their sizes looked up meanwhile, in parts of those
# found within this many seconds of each other (or details_chunk of them): a site that has a
# page fetched for each file doesn't get a lookup run, and a connection, for each.
LOOKUP_GATHER = 5.0
LINE_LIMIT = 1 << 24  # bytes in a line of a listing's output, at most
# A server that doesn't answer a lookup (or says it's busy): a run stops once this many files
# in a row go unanswered; those files go back in line, after the rest, to be asked about again
# LOOKUP_PAUSE[0] later at the earliest, LOOKUP_TRIES times in all (then they're left without
# sizes); and while it doesn't answer most of a part, the job's whole lookup pauses, without
# holding a turn: LOOKUP_PAUSE[0] at first, twice as long each time, up to LOOKUP_PAUSE[1].
LOOKUP_STREAK = 10
LOOKUP_TRIES = 3
LOOKUP_PAUSE = (30.0, 300.0)
# Seconds a video's source is used for its clips (sites' links expire: one its server turns down
# as if it had, Refused.stale, is found again at once)
SOURCE_TTL = 3600.0
# Seconds since a job's files were listed (or that was tried) after which their links, as its
# listing found them, may have expired (sites sign theirs): one turned down as if it had (a
# video's, a picture's: previews.stale) has them listed again, first in line, as does a run that
# downloads from them (yt-dlp's, of a playlist listed with its formats) before its tool runs. Not
# sooner: so fresh, they hadn't (a file gone from its site is turned down so too)
RELIST_AFTER = 3600.0
# Seconds a video whose tool finds no source of one file for it just now (NoSourceNow: streamed in
# parts, as its site has it for now) goes without clips, till it's asked again
NO_SOURCE_TTL = 600.0
FINISHED = (COMPLETED, FAILED, CANCELLED)
MIN_CONFIG_FREE = 50 * 1024**2  # bytes free in /config (database, logs) to start jobs
MAX_ACTIVE = 2  # downloads at once, unless set otherwise
# Where Docker (or Podman) keeps an anonymous volume: one it made for the image's VOLUME, as
# nothing was mounted there. The name is 64 hex digits; a named volume's is its name.
ANONYMOUS_VOLUME = re.compile(r"/volumes/[0-9a-f]{64}/_data$")
MOUNTINFO = Path("/proc/self/mountinfo")
STORAGE_CHECK_INTERVAL = 30.0  # seconds between checks of a queue paused for storage
# What a run finds out that the next ones need: whether the server sends parts of the file (a
# curl download that can't resume starts over at once), the file -J left unfinished, and the
# name curl claimed for the job's own file; how many of its files failed, to try again (shown
# as it runs again); and where a run its site failed stopped (gallery-dl's cursor), for the
# next run alone.
KEPT_STATS = ("ranges", "partial", "output", "files_failed", "cursor")
# A removed download's partial files are held, hidden beside where they were (named HELD and a
# token), for HOLD seconds: a download of the same link with the same tool carries on from them.
# What's been held that long is deleted every HOLD_INTERVAL seconds.
HELD = ".dl-ui-held-"
HOLD = 30 * 86400
HOLD_INTERVAL = 3600.0
SPACE_INTERVAL = 5.0  # seconds between checks of the free space shown
SHOWN_LINES = 20  # of a lookup's output that goes to the log (a title's), at most
ETA_PACE = 10.0  # seconds: a running download's ETA is of its speed over about this long
SPEED_HOLD = 5.0  # seconds a download's speed and ETA are shown as they were, its tool saying none
# A file a run has had for TRICKLE_TIME seconds at under TRICKLE_RATE bytes/s is too slow: skipped
# for now, tried again once the rest are in; too slow again, it failed (tried again by itself).
TRICKLE_RATE, TRICKLE_TIME = 10_000, 60.0
TOO_SLOW = "Too slow: under 10 KB/s for a minute"
# A listed file chosen that a completed job's tool passed by, saying nothing of it: failed too
NOT_DOWNLOADED = "Not downloaded"
# A job's download, and its background work, by kind, as the running tasks window shows them
DOWNLOAD = "download"
FILES, SIZES, PICTURES, CLIPS, TITLE = "files", "sizes", "pictures", "clips", "title"
# A run's stage as it waits for its files to be listed (_listed_first): in the running tasks, its
# file list alone (FILES) shows, not a download, which hasn't begun
LISTING_FIRST = "listing its files"


class JobError(UserError):
    """A request that doesn't fit the job's current state."""

    status = 409


class _Turns:
    """At most ``limit`` at once, the others waiting their turn: as one is done, the next is the
    waiting one ranked first at that moment (``rank()``, lowest first), else the first to wait.
    So a running job's listing or lookup goes before a paused one's, also one that started
    running while it waited. Its limit can change (``resize``)."""

    def __init__(self, n: int) -> None:
        self.limit = n
        self._busy = 0
        self._waiting: list[tuple[Callable[[], int], int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    @contextlib.asynccontextmanager
    async def __call__(self, rank: Callable[[], int]) -> AsyncIterator[None]:
        if self._busy < self.limit and not self._waiting:
            self._busy += 1
        else:
            turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            waiting = (rank, next(self._order), turn)
            self._waiting.append(waiting)
            try:
                await turn
            except asyncio.CancelledError:
                if waiting in self._waiting:
                    self._waiting.remove(waiting)
                elif turn.done() and not turn.cancelled():  # its turn came as it was stopped
                    self._done()
                raise
        try:
            yield
        finally:
            self._done()

    def resize(self, n: int) -> None:
        """At most ``n`` at once from now on: those waiting go now, if that's more (if it's
        fewer, those under way end as they would)."""
        self.limit = n
        self._hand()

    def _done(self) -> None:
        """A turn is over: the next one waiting gets it, else it's free."""
        self._busy -= 1
        self._hand()

    def _hand(self) -> None:
        while self._waiting and self._busy < self.limit:
            waiting = min(self._waiting, key=lambda w: (w[0](), w[1]))
            self._waiting.remove(waiting)
            if not waiting[2].done():  # (not one stopped as it waited)
                self._busy += 1
                waiting[2].set_result(None)


class _Shared(_Turns):
    """A profile's turns for its lookups of sizes, which its pictures and clips fetched ahead of
    time take too (``ahead``): before lookups waiting (among themselves, by ``order``: the jobs
    whose came first), but no more of them at once than ``ahead_limit``: one while files or sizes
    are being found through the profile (``find``; none if it has a single turn), the lookups
    keeping the rest, else as many as there are. Those under way when that changes end as they
    would."""

    def __init__(self, n: int) -> None:
        super().__init__(n)
        self._waiting: list[tuple[Callable[[], int], int, asyncio.Future[None], bool]] = []
        self.finding = False
        self._ahead = 0  # turns that pictures and clips ahead of time have

    @property
    def ahead_limit(self) -> int:
        return min(1, self.limit - 1) if self.finding else self.limit

    def find(self, finding: bool) -> None:
        """Files or sizes are being found through the profile (or wait their turn), or not."""
        self.finding = finding
        self._hand()

    @contextlib.asynccontextmanager
    async def __call__(
        self, rank: Callable[[], int], ahead: bool = False, order: int | None = None
    ) -> AsyncIterator[None]:
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiting = (rank, next(self._order) if order is None else order, turn, ahead)
        self._waiting.append(waiting)
        self._hand()  # (its turn at once, if there's one for it)
        try:
            await turn
        except asyncio.CancelledError:
            if waiting in self._waiting:
                self._waiting.remove(waiting)
            elif turn.done() and not turn.cancelled():  # its turn came as it was stopped
                self._release(ahead)
            raise
        try:
            yield
        finally:
            self._release(ahead)

    def _release(self, ahead: bool) -> None:
        self._ahead -= ahead
        self._done()

    def _hand(self) -> None:
        while self._busy < self.limit:
            more = self._ahead < self.ahead_limit  # (pictures and clips ahead of time)
            ready = [w for w in self._waiting if more or not w[3]]
            if not ready:
                return
            waiting = min(ready, key=lambda w: (w[0](), w[1]))
            self._waiting.remove(waiting)
            if not waiting[2].done():  # (not one stopped as it waited)
                self._busy += 1
                self._ahead += waiting[3]
                waiting[2].set_result(None)


@dataclass
class Task:
    """A piece of a job's background work, as the running tasks window shows it: what it's
    on, and when it began (None while it waits its turn). ``stop`` stops it: it's done again
    when it's needed (a job's files, when they're asked for, say)."""

    id: str
    job_id: str
    kind: str  # FILES, SIZES, PICTURES, CLIPS or TITLE (DOWNLOAD: running_tasks() adds those)
    what: str
    stop: Callable[[], object]
    began: float | None = None  # time.time()


class ClipLater(Exception):
    """A clip couldn't be cut just now (its site didn't answer, say): it's tried again when
    it's next asked for; not before ``until``, where that's known (MEGA's quota, used up)."""

    def __init__(self, message: str, until: str | None = None) -> None:
        super().__init__(message)
        self.until = until


class _Feed:
    """The files a listing finds, for their sizes to be looked up meanwhile (``add``), and the
    rest once it's done (``end``). ``start`` starts the lookup, as the first are found."""

    def __init__(self, start: Callable[[], Coroutine[Any, Any, None]]) -> None:
        self.start = start
        self.task: asyncio.Task | None = None
        self.files: list[Item] = []  # found, not in a part yet
        self.since = 0.0  # when the first of them was found (time.monotonic())
        self.given: set[int] = set()  # (idx) all of those
        self.ended = False
        self.more = asyncio.Event()

    def add(self, files: list[Item], end: bool = False) -> None:
        files = [item for item in files if item.idx not in self.given]
        self.given.update(item.idx for item in files)
        if files and not self.files:
            self.since = time.monotonic()
        self.files += files
        self.ended = end
        self.more.set()
        if self.task is None and (files or end):
            self.task = asyncio.create_task(self.start())

    async def wait(self) -> None:
        """Until more are found, or the listing is done, or those found have waited enough."""
        self.more.clear()
        left = self.since + LOOKUP_GATHER - time.monotonic() if self.files else None
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.more.wait(), left)


@dataclass
class _Active:
    job: Job
    state: JobState
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    user_cancelled: bool = False
    paused: bool = False  # stopped by a pause, not a cancel
    quiet: bool = False  # paused from the running tasks: nothing set off through its profile
    held: bool = False  # stopped as the queue is held: back in line, to carry on with it
    restart: bool = False  # stopped to carry on with a new choice of files
    began: float = field(default_factory=time.time)  # this run's start
    batch: set[int] | None = None  # the listed files the tool is getting; None: all
    first: set[int] = field(default_factory=set)  # listed files to download before the others
    limit: int | None = None  # the speed limit the tool's current run keeps, bytes/s
    done: set[str] = field(default_factory=set)  # keys of the listed files downloaded
    recorded: set[str] = field(default_factory=set)  # those its tool said so before this run
    pace: tuple[float, float] | None = None  # its speed, steadied (_steady_eta), and when
    said: tuple[float, float | None, float] | None = None  # its tool's last speed, ETA, and when
    # Of the chosen files it has been on and isn't done with, by their keys: how much it has,
    # of how much (the one it is on, and one it left for a file asked for first: there, to go
    # on with)
    partly: dict[tuple[str, ...], tuple[int, int | None]] = field(default_factory=dict)
    retrying: bool = False  # a run for its files that failed, alone (RETRY_FILES)
    grab: set[int] | None = None  # a paused job's run for its files asked for now (GRAB)
    grabbed: set[int] = field(default_factory=set)  # of those, the ones its tool was given
    # Too slow (_trickling): the file a run is on, since when and with how much then; files
    # skipped for now (by their keys), those given their last try (a tool that skips), and
    # those too slow again (failed)
    watch: tuple[tuple[str, ...], float, int] | None = None
    slow: set[tuple[str, ...]] = field(default_factory=set)
    slow_tried: set[tuple[str, ...]] = field(default_factory=set)
    slow_out: set[tuple[str, ...]] = field(default_factory=set)
    can_skip: bool = False  # its run leaves a file out, run again: listed files, or a tool's
    # Its run over, how it ended being saved (it stays among those running till it is): what's
    # asked of it meanwhile waits for that (``_settled``)
    finishing: bool = False
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    tool_running: bool = False  # its tool's process is (a run of it)
    runs: int = 0  # runs of its tool that have ended (its processes gone)
    # What its tool writes, as noted while it's there (``_deleted_under``): each file's real path,
    # with its item (None: a job not listed), and the keys of the files it was on then
    writing: dict[str, int | None] = field(default_factory=dict)
    writing_keys: tuple[str, ...] = ()
    noted: float = 0.0  # when (monotonic): asked again every NOTE_AGAIN s while there's none


# A side command's lines for the job's log, as _job_log keeps them: what it is, when it began,
# its command, and what it said
_Logged = tuple[str, str, list[str], list[str]]


def _keys(files: set[tuple[str, ...]]) -> set[str]:
    """The keys of files known by several (yt-dlp's: an id, and a link), all of them."""
    return {key for keys in files for key in keys}


def _command(argv: list[str]) -> str:
    """A command as a job's log shows it: one line (a script's, a template's line breaks
    written as \\n), its secrets hidden."""
    return redact(shlex.join(arg.replace("\n", "\\n") for arg in argv))


def _unescaped(field: str) -> str:
    """A path from /proc/self/mountinfo, whose spaces and such are octal escapes (``\\040``)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def mount_points() -> list[Path]:
    """Where file systems are mounted, as /proc/self/mountinfo says; none where it can't be read
    (not Linux, say)."""
    try:
        lines = MOUNTINFO.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return [Path(_unescaped(fields[4])) for line in lines if len(fields := line.split()) >= 5]


def anonymous_volume(path: Path) -> tuple[str, str] | None:
    """Where ``path``'s mount is, and its source, if it's an anonymous volume (Docker's or
    Podman's); else None, also where that can't be told (not Linux, say)."""
    try:
        lines = MOUNTINFO.read_text(errors="replace").splitlines()
        target = path.resolve()
    except (OSError, RuntimeError):
        return None
    found = None  # the deepest mount that holds it; of those at one place, the last (on top)
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        point = Path(_unescaped(fields[4]))
        if (point == target or point in target.parents) and (
            found is None or len(point.parts) >= len(found[0].parts)
        ):
            found = point, _unescaped(fields[3])
    if found and ANONYMOUS_VOLUME.search(found[1]):
        return str(found[0]), found[1]
    return None


def _empty(folder: Path) -> bool:
    """Whether a folder has nothing in it, or isn't there."""
    try:
        with os.scandir(folder) as entries:
            return next(entries, None) is None
    except OSError:
        return True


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


def _files_there(root: Path, paths: list[str]) -> set[str]:
    """Which of ``paths`` (as the downloads name them) are files there (``Folders``: a folder of
    many listed once)."""
    folders = Folders([str(root / path) for path in paths], root)
    return {path for path in paths if folders.is_file(str(root / path))}


def _logged(log_path: Path, line: str) -> None:
    """A line added to a job's log (as its run writes its own)."""
    with contextlib.suppress(OSError), open(log_path, "a", encoding="utf-8") as logged:
        logged.write(line)


def _vanished(writing: dict[str, int | None]) -> dict[str, int | None]:
    """Those of the files a tool was writing that aren't there anymore."""
    return {path: idx for path, idx in writing.items() if not os.path.lexists(path)}


def _really(writing: dict[str, int | None]) -> dict[str, int | None]:
    """The files a tool writes that are there, by where they really are (as /proc names them)."""
    return {os.path.realpath(p): idx for p, idx in writing.items() if os.path.lexists(p)}


def _open_deleted(group: int) -> set[str]:
    """The files that the processes of a process group (a tool's) have open, deleted since:
    where each was, as /proc says (really)."""
    found = set()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as stat_file:
                said = stat_file.read()
            # pid (comm) state ppid pgrp ...: its name may have spaces and parentheses
            if int(said[said.rfind(b")") + 2 :].split()[2]) != group:
                continue
            fds = os.listdir(f"/proc/{name}/fd")
        except (OSError, ValueError, IndexError):  # (gone meanwhile)
            continue
        for fd in fds:
            with contextlib.suppress(OSError):
                if (target := os.readlink(f"/proc/{name}/fd/{fd}")).endswith(" (deleted)"):
                    found.add(target.removesuffix(" (deleted)"))
    return found


def lists(downloader: Downloader) -> bool:
    """Whether a plugin lists a job's files before it downloads them (not a single file's)."""
    return downloader.can_list and not downloader.one_file


def _in(path: str, folder: Path) -> bool:
    """Whether ``path`` (a tool's word for where a file is) is in ``folder``, as it's written."""
    return os.path.normpath(os.path.join(folder, path)).startswith(
        os.path.join(os.path.normpath(folder), "")
    )


def _inside(path: Path, root: Path) -> bool:
    """Whether ``path`` is in ``root``, its links followed (a file a tool would save)."""
    return path.resolve().is_relative_to(root.resolve())


def _finds_files(downloader: Downloader) -> bool:
    """Whether a plugin says where its downloaded files are (``paths``)."""
    return type(downloader).paths is not Downloader.paths


def _sort(sort: Any) -> dict[str, Any]:
    """A sort of the queue's ({"by", "order"}, by tool or profile with its "then") as kept: its
    order the way it's first done where none is given; "finished" as "saved" (3.3's).
    ValueError for none (or one by tool or profile within a sort by either)."""
    if not isinstance(sort, dict):
        raise ValueError("no sort")
    by = "saved" if sort.get("by") == "finished" else sort.get("by")
    if by not in SORTS:
        raise ValueError(f"no sort by {by!r}")
    order = sort.get("order") if sort.get("order") in ("desc", "asc") else SORTS[by]
    kept: dict[str, Any] = {"by": by, "order": order}
    if by in GROUPS:
        within = _sort(sort.get("then") or {"by": "name"})
        if within["by"] in GROUPS:
            raise ValueError(f"a sort by {within['by']} within one by {by}")
        kept["then"] = within
    return kept


def _kept(stats: dict[str, Any]) -> dict[str, Any]:
    return {key: stats[key] for key in KEPT_STATS if key in stats}


def _hide(path: str, root: Path, hidden: str | None = None) -> str | None:
    """A partial file (a regular file in the downloads, ``root``: not a link, nor anything out of
    them) renamed beside itself, hidden: ``hidden``'s name if that's free, else a new one
    (``.dl-ui-held-<token>``). Where it is now; None if it isn't there, or can't be renamed."""
    file = Path(path)
    name = Path(hidden).name if hidden else f"{HELD}{secrets.token_hex(6)}"
    try:
        with safefs.folder(file.parent, root, safefs.LINKS) as at:
            if not stat.S_ISREG(os.stat(file.name, dir_fd=at, follow_symlinks=False).st_mode):
                return None
            try:
                safefs.rename_new(at, file.name, at, name)
            except FileExistsError:  # (the name it had before: taken meanwhile)
                name = f"{HELD}{secrets.token_hex(6)}"
                safefs.rename_new(at, file.name, at, name)
    except (OSError, ValueError):  # (gone, or out of the downloads, say)
        log.debug("couldn't hold %s", path, exc_info=True)
        return None
    return str(file.parent / name)


def _unhide(hidden: str, path: str, root: Path) -> tuple[int, int] | bool:
    """A held file (``_hide``) put back where it was, never over anything there: its size and
    time (in nanoseconds) then; False if it stays hidden (something is there now, or it can't be
    renamed), True if it isn't held anymore (gone)."""
    file = Path(path)
    try:
        with safefs.folder(file.parent, root, safefs.LINKS) as at:
            safefs.rename_new(at, Path(hidden).name, at, file.name)
            info = os.stat(file.name, dir_fd=at, follow_symlinks=False)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return True
        log.warning("couldn't put %s back: %s", path, exc)
        return False
    except ValueError:  # (out of the downloads: never held there)
        return True
    return info.st_size, info.st_mtime_ns


def _as_it_was(path: str, size: int, mtime: int, root: Path) -> bool:
    """Whether a regular file at ``path`` has that size and time (in nanoseconds) still."""
    try:
        info = safefs.lstat(Path(path), root, safefs.LINKS)
    except (OSError, ValueError):
        return False
    return (
        info is not None
        and stat.S_ISREG(info.st_mode)
        and (info.st_size, info.st_mtime_ns) == (size, mtime)
    )


def _drop_held(hidden: str, root: Path) -> None:
    """A held file purged: a regular file alone (never through a link)."""
    try:
        info = safefs.lstat(Path(hidden), root, safefs.LINKS)
        if info is not None and stat.S_ISREG(info.st_mode):
            safefs.unlink(Path(hidden), root, safefs.LINKS)
    except (OSError, ValueError):
        log.debug("couldn't delete %s", hidden, exc_info=True)


def _retry_after(until: str | None) -> dict[str, str] | None:
    """When to ask again (Retry-After, in seconds from now), where it's known."""
    if not until:
        return None
    wait = (datetime.fromisoformat(until) - datetime.now(UTC)).total_seconds()
    return {"Retry-After": str(max(1, math.ceil(wait)))}


def _due(job: Job) -> bool:
    """Whether a finished job's files that failed are to be tried again by themselves (when its
    ``retry_at`` comes): as good as waiting (paused by Pause All, its link with its tool not
    added again, its profile kept)."""
    return job.status in (COMPLETED, FAILED) and bool(job.retry_at)


def _failed_files(job: Job) -> bool:
    """Whether a job failed for its files alone: its run ended well (no error of its own), but
    files of it failed (not for good). It's failed till they're in, tried again by themselves."""
    return job.status == FAILED and job.error is None


def _waiting(job: Job) -> str | None:
    """Until when its last run's site said to wait (MEGA's transfer quota), if that's to come."""
    until = job.stats.get(WAIT_UNTIL)
    return until if isinstance(until, str) and until > now() else None


def _overall(
    job: Job, done: set[str], partly: dict[tuple[str, ...], tuple[int, int | None]]
) -> None:
    """How far a listed job is with all of its chosen files, over all of its runs: those
    downloaded, and as far as it got with each one it has been on and isn't done with
    (``partly``, by the file's keys: its bytes and size, kept up here): the one it is on, and
    one it left for a file asked for first, whose partial file waits for it. By their sizes
    when all are known (a job of one file listed without its size: as big as its tool says it
    is), else by their number."""
    listing, stats = job.listing, job.stats
    if not listing.get("selected"):
        return
    if keys := tuple(stats.get("downloading") or ()):
        partly[keys] = stats.get("file_bytes") or 0, stats.get("file_size")
    begun = [got for of, got in partly.items() if not done.intersection(of)]
    have = listing.get("done_size", 0) + sum(size for size, _ in begun)
    total = listing.get("size", 0)
    if listing["selected"] == listing.get("unsized") == len(begun) == 1 and begun[0][1]:
        total = begun[0][1]  # (as its tool says)
    elif listing.get("unsized") != 0:
        total = 0
    if total:
        job.progress = round(min(100 * have / total, 100), 1)
        speed = stats.get("speed")
        eta = round((total - have) / speed) if speed and total > have else None
        stats.update(bytes_done=have, bytes_total=total, eta=eta)
    else:
        part = sum(min(got / size, 1) for got, size in begun if size)
        done_part = listing.get("done", 0) + part
        job.progress = round(min(100 * done_part / listing["selected"], 100), 1)
        stats.update(bytes_done=have or None, bytes_total=None, eta=None)


def _held_speed(stats: dict[str, Any], active: _Active, now: float | None = None) -> None:
    """A running download's speed and ETA as its tool last said them, where it says none for a
    moment, for SPEED_HOLD s at most: a file of several starting (curl's meter, anew, at
    nothing: an open directory's, every second or so) left its card without either, now and
    again. Once that's past, none (a stall)."""
    now = time.monotonic() if now is None else now
    if speed := stats.get("speed"):
        active.said = speed, stats.get("eta"), now
    elif active.said is not None and now - active.said[2] < SPEED_HOLD:
        speed, eta, then = active.said
        stats["speed"] = speed
        if stats.get("eta") is None and eta is not None:
            stats["eta"] = max(round(eta - (now - then)), 0)


def _steady_eta(stats: dict[str, Any], active: _Active) -> None:
    """A running download's ETA by its speed over the last ETA_PACE seconds or so (an average
    that weighs the latest most), not the moment's: a stall or a slow patch takes that to
    nothing for a moment, and the ETA to years ("435633:08:37"). The tools' ETAs (and dl-ui's, a
    listed job's: what's left, over the speed) are of the moment's speed: scaled to the
    steadier one."""
    speed, eta = stats.get("speed"), stats.get("eta")
    if not speed:
        return
    now = time.monotonic()
    steady = speed
    if active.pace is not None:
        before, then = active.pace
        steady = before + (speed - before) * (1 - math.exp(-max(now - then, 0) / ETA_PACE))
    active.pace = steady, now
    if eta is not None and steady > 0:
        stats["eta"] = round(eta * speed / steady)


def _saved(job: Job, downloads: Path) -> int:
    """How much a job's files take on disk: its chosen files', if listed, over all of its runs."""
    if job.listing and job.listing["state"] == "ready":
        return job.listing.get("done_size", 0)
    return sum(size_in(path, downloads) or 0 for path in job.files)


def pictured(tool: Downloader, item: Item) -> bool:
    """Whether a downloaded file's picture is made from the file itself: a picture's or a
    video's, by its name (as the download folder's files' are), or a video's as its tool has it
    (yt-dlp's, named by their titles). No other file's (an archive's, say): there's nothing in
    it to make one of, and trying reads it."""
    return browse.kind(item.name) in peeks.SHOWN or tool.previews(item)


def _downloaded(tool: Downloader, ctx: RunContext, item: Item) -> Path | None:
    """Where a downloaded file is, if it's still there, in the download folder."""
    found = tool.paths(ctx, [item]).get(item.key)
    path = Path(found).resolve() if found else None
    inside = path and path.is_relative_to(ctx.download_dir.resolve())
    return path if inside and path.is_file() else None


def _in_line(retry_at: str | None) -> str:
    """What a download that waits says, for the running tasks: that it's in line."""
    return "Retrying later" if retry_at else "In line"


def _downloading(job: Job) -> str:
    """What a download is on, for the running tasks: its step before files come (yt-dlp's), and
    how far the download is; else the file it's on, as its tool names it (a video in a playlist,
    by its title; a download of one file, by its title, where its tool doesn't name it), and how
    far that file is; or, in line, that it is."""
    if job.status == QUEUED:
        return _in_line(job.retry_at)
    stats = job.stats or {}
    stage = stats.get("stage")
    if stage not in (None, "downloading", "downloaded"):
        return f"{stage} · {int(job.progress)}%" if job.progress is not None else stage
    what = stats.get("current") or job.title or "Downloading"
    # A download of several files: how far the one it's on is, where that's known (the job's
    # own, beside a file's name, would read as the file's); of one, the download's
    several = (job.listing or {}).get("total", 0) > 1 or (stats.get("items") or 0) > 1
    got, size = stats.get("file_bytes"), stats.get("file_size")
    if not several:
        done = job.progress
    elif got is not None and size:
        done = min(100 * got / size, 100)
    else:
        done = None
    return f"{what} · {int(done)}%" if done is not None else what


async def _read(
    proc: asyncio.subprocess.Process, lines: Callable[[str], Awaitable[None]]
) -> tuple[bytes, bytes]:
    """A process's output and errors, once it ends, each line of its output given to ``lines``
    as it comes."""
    assert proc.stdout and proc.stderr
    errors = asyncio.create_task(proc.stderr.read())
    try:
        out = bytearray()
        async for line in proc.stdout:
            out += line
            await lines(line.decode("utf-8", "replace").rstrip("\r\n"))
        err = await errors
        await proc.wait()
        return bytes(out), err
    except BaseException:
        errors.cancel()
        raise


def _done_by(doing: dict[str, object], job_id: str, me: object) -> None:
    """Mark ``job_id``'s work in ``doing`` done, if it's ``me``'s: one stopped, ending after its
    replacement began, leaves the replacement's mark."""
    if doing.get(job_id) is me:
        del doing[job_id]


def _track(tasks: dict[str, asyncio.Task], job_id: str, work: Coroutine[Any, Any, None]) -> None:
    """Run ``work`` in the background as ``tasks[job_id]``, until it ends."""
    task = tasks[job_id] = asyncio.create_task(work)
    task.add_done_callback(lambda done: tasks.pop(job_id) if tasks.get(job_id) is done else None)


class JobManager:
    def __init__(self, settings: Settings, store: Store, registry: Registry, bus: EventBus) -> None:
        self.settings = settings
        self.store = store
        self.registry = registry
        self.bus = bus
        self.active: dict[str, _Active] = {}
        self.paused = False
        self.pause_reason: str | None = None
        # Told of a job whose files may be elsewhere now (downloaded, or the job removed): by the
        # watcher (``watch``), to look again where they are
        self.on_files: Callable[[str], None] = lambda job_id: None
        self.anonymous_volumes: list[str] = []  # where Docker made them: /downloads, say
        self.max_active = MAX_ACTIVE  # downloads at once
        self.profile_max_active: dict[str, int] = {}  # and per proxy profile, where set
        self.profile_lookups: dict[str, int] = {}  # lookups at once per profile, where set
        self.profile_lookup_videos: dict[str, int] = {}  # a yt-dlp lookup's videos, where set
        self.speed_limit: int | None = None  # bytes/s for downloads without a limit of their own
        # The queue's sort, as last chosen ({"by", "order"}, by tool with its "then"): None until
        # one is (its Sort menu marks it); kept across restarts
        self.sorted_by: dict[str, Any] | None = None
        # By profile (Direct too): until when MEGA's transfer quota is used up where its requests
        # come from (its address): its MEGA downloads and clips wait (listings and pictures don't
        # count against it, nor wait)
        self.mega_quota: dict[str, str] = {}
        self._wakeup = asyncio.Event()
        self._resumed = asyncio.Event()
        self._dispatcher: asyncio.Task | None = None  # starts queued jobs
        self._running: set[asyncio.Task] = set()  # one per running job
        self._space: asyncio.Task | None = None  # reports the free space
        self._turn = 0  # where round-robin proxies carry on
        self.positions: dict[str, int] = {}  # where each job is in the queue, top first
        self._listings: dict[str, asyncio.Task] = {}  # by job: listing, then lookup
        self._looking_up: dict[str, object] = {}  # jobs whose sizes are being looked up: by whom
        self._refreshing: set[str] = set()  # jobs whose files are being listed again
        # By job: when its files were last listed again, or that was tried (saved after: _listing)
        self._refreshed: dict[str, float] = {}
        self._asked: set[str] = set()  # jobs whose file picker waits for their files or sizes
        self._refresher: asyncio.Task | None = None  # lists jobs' files again, now and then
        # Removed downloads' partial files, held (_hold): hidden, put back for a run, hidden again
        # and deleted one at a time
        self._holding = asyncio.Lock()
        # A job claimed, or another tool taking one over (_fall_back): one at a time, so that a
        # job claimed as its link is taken over is taken over as its run has it (_claim)
        self._claiming = asyncio.Lock()
        self._purger: asyncio.Task | None = None  # deletes what's been held long enough
        self._naming: dict[str, asyncio.Task] = {}  # by job: finding its title
        # Titles found as many at once as files are listed: a title never waits behind lists
        self._naming_slots = asyncio.Semaphore(MAX_LISTINGS)
        # What the file picker waits for and running jobs' first, then the others', then
        # files listed again in the background (_rank).
        self._listing_slots = _Turns(MAX_LISTINGS)
        self._lookup_slots: dict[str, _Shared] = {}  # each profile's (lookups_of)
        # Each download's pictures and clips, as many at once as Settings says (previews.chosen):
        # those the file picker asks for first (the clips of the file it asked for last first),
        # then those prefetched (by job id and kind: PICTURES, CLIPS).
        self._turns: dict[tuple[str, str], _Turns] = {}
        # Jobs whose first pictures and clips are fetched ahead of time: by whom
        self._prefetching: dict[str, object] = {}
        # A job's files, then its sizes, a few jobs' of each at a time (as in 1.2). Pictures and
        # clips ahead of time take turns with their job's profile's lookups: one at a time while
        # files or sizes are being found through it, or wait their turn (but those listed again
        # in the background), else as many as it has (_Shared), the jobs whose came first first;
        # none while a clip the file picker asked for is being cut, or a picture or clip the
        # download folder's window asked for is made (viewing); what the file picker asks for
        # goes first (the job's turns).
        self._in_line: set[str] = set()  # jobs whose files wait their turn to be listed
        self._listing_files: set[str] = set()  # jobs whose files are being listed (a run waits)
        self._finding_now: dict[str, int] = {}  # by profile: files or sizes being found
        self._viewing_now = 0  # pictures and clips a window asked for, being made (viewing)
        self._not_viewing = asyncio.Event()  # set while there are none
        self._not_viewing.set()
        self._ahead_order = itertools.count()  # jobs' pictures and clips ahead of time: in turn
        self.relay = Relay()  # FFmpeg reads the videos it cuts clips of from here
        # The file the picker asked for clips of last (hovered, or swiped across last): its go
        # first, then others' asked for before, then those prefetched.
        self._shown: tuple[str, int] | None = None  # (job id, idx) of that file
        self._clips: dict[tuple[str, str, int], asyncio.Task] = {}  # being cut
        # Videos, as found (or that none of one file was, just now)
        self._sources: dict[tuple[str, str], tuple[float, Media | NoSourceNow | None]] = {}
        self._profile_gen: dict[str, int] = {}  # bumped when a profile's proxy changes
        self._stopping = False
        # The running tasks window: a job's background work under way (or waiting its turn; but
        # pictures, which thumbs keeps), its stages that can stop alone (the stages after them
        # going on), and how much of each stage waits to start.
        self.tasks: dict[str, Task] = {}
        self._task_ids = itertools.count(1)
        self._stages: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._backlog: dict[tuple[str, str], Callable[[], int]] = {}

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        self.positions = {job.id: job.position for job in await self.store.list_jobs()}
        await self._remove_orphans()
        await asyncio.to_thread(self._move_kept)
        # Held files a run had put back as dl-ui stopped: hidden again, if they're as they were
        await self._held_again(
            [
                (r["path"], r["size"], r["mtime"])
                for r in await self.store.held()
                if r["size"] is not None
            ]
        )
        if requeued := await self.store.requeue_interrupted():
            log.info("re-queued %d interrupted job(s)", requeued)
        for job in await self.store.list_jobs():
            if job.site is None:  # (added before sites were kept)
                await self.store.set_site(job.id, await asyncio.to_thread(site_label, job.url))
            if job.listing and "total" in job.listing and "size_all" not in job.listing:
                # (counted before 3.1, without the size of all of its files)
                await self.store.patch_listing(job.id, await self.store.item_counts(job.id))
            await self._upgrade(job)
        self.paused = await self.store.get_setting("paused") == "1"
        if not self.paused:
            self._resumed.set()
        with contextlib.suppress(ValueError, TypeError):  # (none chosen yet; or not one now)
            self.sorted_by = _sort(json.loads(await self.store.get_setting("sort") or "null"))
        self.max_active = int(await self.store.get_setting("max_active") or MAX_ACTIVE)
        self.profile_max_active = json.loads(
            await self.store.get_setting("profile_max_active") or "{}"
        )
        self.profile_lookups = json.loads(await self.store.get_setting("profile_lookups") or "{}")
        self.profile_lookup_videos = json.loads(
            await self.store.get_setting("profile_lookup_videos") or "{}"
        )
        self.speed_limit = kept_rate(await self.store.get_setting("speed_limit"))
        with contextlib.suppress(ValueError, TypeError):
            kept = json.loads(await self.store.get_setting("mega_quota") or "{}")
            self.mega_quota = {p: u for p, u in kept.items() if isinstance(u, str) and u > now()}
        if saved := await self.store.get_setting("previews"):  # (else as it is: by default)
            previews.choose(Choice.loaded(saved))
        self.registry.preference = Preference.loaded(
            await self.store.get_setting("auto_prefer"), await self.store.get_setting("auto_except")
        )
        self.anonymous_volumes = await asyncio.to_thread(self._anonymous_volumes)
        await self.relay.start()
        self._dispatcher = asyncio.create_task(self._dispatch(), name="dlui-dispatcher")
        self._space = asyncio.create_task(self._report_space())
        self._refresher = asyncio.create_task(self._refresh_due())
        self._purger = asyncio.create_task(self._purge_held_hourly())
        for job in await self.store.list_jobs():  # what a restart cut short
            if job.status in (QUEUED, PAUSED):
                self._name(job)  # (unless it has its title)
            if job.status in (QUEUED, PAUSED) and job.listing and job.listing["state"] != "error":
                self._list(job)

    async def _upgrade(self, job: Job) -> None:
        """A job's options (and its next tool's, Auto's) as its tool has them now: those it no
        longer has, as those it has (``Downloader.upgrade``), and new ones as by default."""
        if (options := self._upgraded(job, job.tool, job.options)) is not None:
            await self.store.set_options(job.id, options)
        if (
            job.fallback
            and (options := self._upgraded(job, job.fallback["tool"], job.fallback["options"]))
            is not None
        ):
            await self.store.set_fallback(job.id, {**job.fallback, "options": options})

    def _upgraded(self, job: Job, tool: str, options: dict[str, Any]) -> dict[str, Any] | None:
        """``options`` as ``tool`` has them now, unless they're so already; a value it doesn't
        take now (a speed an older dl-ui took) as it was, its runs taking it as they did."""
        if tool not in self.registry:  # (a tool there's no more)
            return None
        downloader = self.registry.get(tool)
        try:
            new = downloader.validate(options)
        except UserError as exc:
            log.warning(
                "job %s: its %s options as they were, as far as now's (%s)", job.id, tool, exc
            )
            new = downloader.validate({}) | downloader.upgrade(options)
        return new if new != options else None

    async def stop(self) -> None:
        """Start nothing more; running jobs are interrupted and stay queued."""
        self._stopping = True
        for active in self.active.values():
            active.cancel.set()
        self._resumed.set()
        self._wakeup.set()
        side = [*self._listings.values(), *self._naming.values(), *self._clips.values()]
        side += filter(None, [self._space, self._refresher, self._purger])
        for task in side:
            task.cancel()
        for fetch in fetching().values():  # pictures, of any job
            fetch.task.cancel()
        await asyncio.gather(*side, return_exceptions=True)
        self.relay.stop()
        if tasks := [*self._running, *filter(None, [self._dispatcher])]:
            _, pending = await asyncio.wait(tasks, timeout=20)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- queue state -----------------------------------------------------------

    def queue_state(self) -> dict[str, Any]:
        try:
            disk = shutil.disk_usage(self.settings.download_dir)
            free, total = disk.free, disk.total
        except OSError:  # e.g. its volume isn't mounted
            free = total = None
        return {
            "paused": self.paused,
            "reason": self.pause_reason,
            "running": len(self.active),
            "max_active": self.max_active,  # downloads at once
            "free": free,  # bytes free in /downloads
            "total": total,
            "speed_limit": self.speed_limit,  # bytes/s, each download without a limit of its own
            "sort": self.sorted_by,  # the sort last chosen: None till one is
            "previews": previews.chosen.public(),  # how they're fetched (Settings)
            "mega_quota": self._held_profiles(),  # by profile: until when MEGA's quota is used up
            "anonymous_volumes": self.anonymous_volumes,  # e.g. ["/downloads"]: nothing mounted
        }

    async def _report_space(self) -> None:
        """Publish the queue's state when the free space changes, as downloads fill it; and
        pause the queue, downloads under way too, as soon as there's too little."""
        free = None
        while True:
            if (state := self.queue_state())["free"] != free:
                free = state["free"]
                self.bus.publish("queue", state)
            if not self.paused and (problem := await asyncio.to_thread(self._storage_problem)):
                await self._hold_for_storage(problem)
            await asyncio.sleep(SPACE_INTERVAL)

    async def _hold_for_storage(self, problem: str) -> None:
        """Pause the queue for a storage problem: downloads under way go back in line with
        what they have, as when it's held by hand, to carry on once it's solved (the queue
        then resumes by itself)."""
        if self.active:
            log.warning("paused %d download(s): %s", len(self.active), problem)
        await self.pause_queue(problem)
        for active in self.active.values():
            active.held = True
            active.cancel.set()

    async def set_speed_limit(self, rate: int | None) -> None:
        """Set the speed limit of each download without a limit of its own. Moved from one
        speed to another, it moves each download's own limit in proportion. Running
        downloads take theirs as they start over (see _execute), if they can resume."""
        old, self.speed_limit = self.speed_limit, rate
        await self.store.set_setting("speed_limit", str(rate or ""))
        if old and rate and rate != old:
            for job in await self.list_jobs():  # running ones: their live copies
                if own := kept_rate(job.options.get("rate_limit")):
                    scaled = format_rate(min(max(round(own * rate / old), 1024), MOST))
                    job.options = {**job.options, "rate_limit": scaled}
                    await self.store.set_options(job.id, job.options)
                    self.bus.publish("job", self.job_api(job))
        self.bus.publish("queue", self.queue_state())

    def taking_new_limit(self) -> int:
        """How many running downloads start over to take their new speed limit (those that
        can resume: the others keep the old one until they next start)."""
        count = 0
        for active in self.active.values():
            job, tool = active.job, self.registry.get(active.job.tool)
            if self._limit(job) != active.limit and tool.resumable(
                job.url, job.options, active.state.stats
            ):
                count += 1
        return count

    async def set_max_active(self, count: int) -> None:
        """Set how many downloads run at once. Running ones carry on either way."""
        self.max_active = count
        await self.store.set_setting("max_active", str(count))
        self._wakeup.set()
        self.bus.publish("queue", self.queue_state())

    async def set_previews(self, choice: Choice) -> None:
        """Fetch previews as Settings' ``choice`` says from now on (saved): each download's
        pictures and clips as many at once as it says (those waiting go now, if that's more);
        and if it prefetches more than before (more files, or clips, or MEGA's), listed jobs'
        files are prefetched again, for the rest of them."""
        was = previews.chosen
        previews.choose(choice)
        await self.store.set_setting("previews", json.dumps(choice.public()))
        for (_, kind), turns in self._turns.items():
            turns.resize(choice.pictures_at_once if kind == PICTURES else choice.clips_at_once)
        self.bus.publish("queue", self.queue_state())
        clips = choice.prefetch_clips and (
            not was.prefetch_clips
            or choice.clip_places != was.clip_places
            or choice.clip_seconds != was.clip_seconds
        )
        megas = choice.prefetch_quota and choice.clips_quota  # (MEGA's prefetched: both)
        if (
            choice.prefetch > was.prefetch
            or clips
            or (megas and not (was.prefetch_quota and was.clips_quota))
        ):
            for job in await self.list_jobs():
                self._prefetch_again(job)

    def _prefetch_again(self, job: Job) -> None:
        """Prefetch a listed job's files' pictures and clips again (those there stay), unless
        it's running or has other background work under way."""
        tool = self.registry.find(job.tool)
        listed = job.listing and job.listing.get("state") == "ready"
        if tool and listed and job.id not in self.active and job.id not in self._listings:
            _track(self._listings, job.id, self._ahead(job.id, tool))

    def _turns_of(self, job_id: str, kind: str) -> _Turns:
        """A job's turns for its pictures (``kind`` PICTURES) or clips (CLIPS)."""
        if not (turns := self._turns.get((job_id, kind))):
            chosen = previews.chosen
            n = chosen.pictures_at_once if kind == PICTURES else chosen.clips_at_once
            turns = self._turns[job_id, kind] = _Turns(n)
        return turns

    async def set_profile_max_active(self, counts: dict[str, int | None]) -> None:
        """Set how many downloads run at once through proxy profiles; None: as many as
        overall."""
        merged = {**self.profile_max_active, **counts}
        self.profile_max_active = {key: count for key, count in merged.items() if count}
        await self.store.set_setting("profile_max_active", json.dumps(self.profile_max_active))
        self._wakeup.set()

    def lookups_of(self, profile_id: str) -> int:
        """How many lookups run at once through a profile: of sizes, and pictures and clips
        fetched ahead of time (_Shared)."""
        return self.profile_lookups.get(profile_id, LOOKUPS)

    def lookup_videos_of(self, profile_id: str) -> int:
        """How many videos a yt-dlp lookup through a profile extracts in a run."""
        return self.profile_lookup_videos.get(profile_id, LOOKUP_VIDEOS)

    def _lookup_turns(self, profile_id: str) -> _Shared:
        """A profile's turns for lookups of sizes, and pictures and clips ahead of time: as many
        at once as it has."""
        if not (turns := self._lookup_slots.get(profile_id)):
            turns = self._lookup_slots[profile_id] = _Shared(self.lookups_of(profile_id))
        return turns

    async def set_profile_lookups(
        self, lookups: dict[str, int | None], videos: dict[str, int | None]
    ) -> None:
        """Set how many lookups run at once through proxy profiles (of sizes, and pictures and
        clips ahead of time), and how many videos a yt-dlp lookup through them extracts in a
        run; None: as by default. Those waiting go now, if that's more (those under way end as
        they would); a lookup's parts not split yet are as many videos."""
        for name, kept, given in (
            ("profile_lookups", self.profile_lookups, lookups),
            ("profile_lookup_videos", self.profile_lookup_videos, videos),
        ):
            if not given:
                continue
            merged = {**kept, **given}
            kept.clear()
            kept.update({key: count for key, count in merged.items() if count})
            await self.store.set_setting(name, json.dumps(kept))
        for profile_id in lookups:
            if turns := self._lookup_slots.get(profile_id):
                turns.resize(self.lookups_of(profile_id))

    def _limit(self, job: Job) -> int | None:
        """The speed limit a job's tool keeps: the job's own, else the overall one."""
        return kept_rate(job.options.get("rate_limit")) or self.speed_limit

    async def pause_queue(self, reason: str | None = None) -> None:
        """Pause by hand, or for a storage problem (``reason``). Only the former is
        kept across restarts: storage is checked again on start (and the disk may be full)."""
        self.paused, self.pause_reason = True, reason
        self._resumed.clear()
        stop_fetching(None, wholes=True)  # pictures that are files themselves: their downloads
        if not reason:
            await self.store.set_setting("paused", "1")
        self.bus.publish("queue", self.queue_state())

    async def hold_queue(self) -> None:
        """Hold the queue by hand (the API's), and put running jobs back in line: they carry
        on where they left off once the queue resumes."""
        await self.pause_queue()
        for active in self.active.values():
            active.held = True
            active.cancel.set()

    async def resume_queue(self) -> None:
        self.paused, self.pause_reason = False, None
        await self.store.set_setting("paused", "0")
        self._resumed.set()
        self._wakeup.set()
        self.bus.publish("queue", self.queue_state())

    async def _in_view(self, ids: Collection[str] | None) -> list[Job]:
        """The jobs ``ids`` names (all those the queue shows: none hidden), in its order."""
        jobs = await self.list_jobs()
        jobs = (
            [j for j in jobs if j.id in ids]
            if ids is not None
            else [j for j in jobs if not j.hidden]
        )
        return sorted(jobs, key=lambda j: self.positions.get(j.id, j.position))

    async def pause_jobs(self, ids: Collection[str] | None = None) -> list[str]:
        """Pause downloads waiting or running (the queue's Pause: all it shows, or ``ids``), each
        as its own pause does; those waiting first, so that none starts as the others stop. One
        getting files asked for now (counted as paused) goes on."""
        jobs = [
            j
            for j in await self._in_view(ids)
            if (j.status in (QUEUED, RUNNING) or _due(j)) and GRAB not in j.stats
        ]
        paused = []
        for job in sorted(jobs, key=lambda j: j.status == RUNNING):
            with contextlib.suppress(JobError):  # (one finished, or removed, meanwhile)
                await self.pause_job(job.id)
                paused.append(job.id)
        return paused

    async def resume_jobs(self, ids: Collection[str] | None = None) -> list[str]:
        """Resume paused downloads (the queue's Resume: all it shows, or ``ids``), those getting
        files asked for now too (the rest with them), each as its own resume does; and the
        queue, if it was held."""
        jobs = [j for j in await self._in_view(ids) if j.status == PAUSED or GRAB in j.stats]
        resumed = []
        for job in jobs:
            with contextlib.suppress(JobError):  # (one resumed, or removed, meanwhile)
                await self.resume_job(job.id)
                resumed.append(job.id)
        if self.paused:
            await self.resume_queue()
        return resumed

    # --- jobs API --------------------------------------------------------------

    def job_api(self, job: Job, max_files: int | None = 20) -> dict[str, Any]:
        data = job.to_api(self.settings.download_dir, max_files=max_files)
        data["position"] = self.positions.get(job.id, job.position)  # copies may be older
        # What its listing is doing (a copy of the job may have none yet: one whose listing
        # is just starting, before that's saved, or that was added and listed at once)
        if job.id in self._listing_files and (data["listing"] or {}).get("state") in (
            None,
            "error",
        ):
            data["listing"] = {"state": "listing"}
        if data["listing"] is not None:
            if job.id in self._looking_up:
                data["listing"] = {**data["listing"], "looking_up": True}
            if job.id in self._in_line:
                data["listing"] = {**data["listing"], "in_line": True}
            if job.id in self._refreshing:
                data["listing"] = {**data["listing"], "refreshing": True}
        if job.tool in self.registry:  # whether pausing it starts it over
            tool = self.registry.get(job.tool)
            data["options"] = masked(tool.options, job.options)  # (its secrets: never shown)
            data["resumable"] = tool.resumable(job.url, job.options, job.stats)
            # Held by its profile's MEGA quota: tried when it lets it (but a paused one)
            waits = job.status == QUEUED or (job.status in (COMPLETED, FAILED) and job.retry_at)
            if tool.quota and waits and (until := self.quota_until(job.proxy_id)):
                data["retry_at"] = max(job.retry_at or "", until)
        else:  # (its tool gone: which of them are secret isn't known, so none is shown)
            data["options"] = {key: MASK if value else value for key, value in job.options.items()}
        return data

    def quota_until(self, profile_id: str) -> str | None:
        """Until when MEGA's transfer quota is used up on a profile, if that's to come."""
        until = self.mega_quota.get(profile_id)
        return until if until and until > now() else None

    def _held_profiles(self) -> dict[str, str]:
        """The profiles whose MEGA quota is used up, and until when."""
        return {p: until for p in self.mega_quota if (until := self.quota_until(p))}

    def _held(self) -> tuple[list[str], list[str]]:
        """The jobs that wait for a profile's MEGA quota: those of the tools it counts against
        (MEGA's), on those profiles (as the store's claim_next takes them)."""
        tools = [tool.id for tool in self.registry.all() if tool.quota]
        return tools, list(self._held_profiles())

    async def note_quota(self, profile_id: str, until: str) -> None:
        """MEGA's transfer quota is used up on a profile, until then (as MEGA said): its MEGA
        downloads and clips wait (their cards say when); kept across restarts, and shown in
        Settings."""
        if self.mega_quota.get(profile_id) == until:
            return
        self.mega_quota = self._held_profiles() | {profile_id: until}
        await self.store.set_setting("mega_quota", json.dumps(self.mega_quota))
        log.info("MEGA's transfer quota is used up on profile %s until %s", profile_id, until)
        await self._republish(profile_id)

    async def check_quota(self, profile_id: str) -> str | None:
        """Ask MEGA again whether its transfer quota is used up on a profile, through it: about a
        file of one of its MEGA jobs (its download answer, then its first bytes). Until when, if
        so (as MEGA says now); else none, and what waited for it goes on now (with none of its
        files to ask about, nothing waits)."""
        tools = self._held()[0]
        for job in await self.list_jobs():
            if job.proxy_id != profile_id or job.tool not in tools:
                continue
            files = [item for item in await self.store.list_items(job.id) if not item.gone]
            if not files:
                continue
            tool, (_, ctx) = self.registry.get(job.tool), await self._context(job)
            try:
                await tool.quota_probe(
                    files[0],
                    ctx,
                    lambda argv, job=job, ctx=ctx: self._capture(
                        job.id, argv, ctx, "asking MEGA about its quota", quiet=True
                    ),
                )
            except OverQuota as exc:
                await self.note_quota(profile_id, until := mega.quota_until(exc.wait))
                return until
            except (OSError, UserError) as exc:  # (it couldn't tell: as it was)
                raise JobError(f"Couldn't ask MEGA: {exc}", 502) from exc
            break
        await self.clear_quota(profile_id)
        return None

    async def clear_quota(self, profile_id: str) -> None:
        """Forget that MEGA's transfer quota is used up on a profile (its address changed, say):
        what waited for it goes on now, as a retry by hand would."""
        if self.mega_quota.pop(profile_id, None) is None:
            return
        await self.store.set_setting("mega_quota", json.dumps(self._held_profiles()))
        waited = [
            job.id
            for job in await self.store.list_jobs()
            if job.proxy_id == profile_id and job.retry_at and job.stats.get(WAIT_UNTIL)
        ]
        await self.store.release(waited)
        await self._republish(profile_id)
        self._wakeup.set()

    async def _republish(self, profile_id: str) -> None:
        """The queue's state, and the cards of a profile's MEGA jobs, as its quota changed."""
        self.bus.publish("queue", self.queue_state())
        tools = self._held()[0]
        for job in await self.list_jobs():
            if job.proxy_id == profile_id and job.tool in tools:
                self.bus.publish("job", self.job_api(job))

    async def _save(self, job: Job) -> None:
        await self.store.save_job(job)
        self.bus.publish("job", self.job_api(job))

    async def _set_title(self, job_id: str, title: str, publish: bool = False) -> None:
        """Save a job's title, keeping any running copy and its state in sync."""
        title = title[:300]
        await self.store.set_title(job_id, title)
        if active := self.active.get(job_id):
            active.job.title = title
            active.state.set_title(title)
        if publish:
            with contextlib.suppress(JobError):
                self.bus.publish("job", self.job_api(await self.get_job(job_id)))

    async def list_jobs(self) -> list[Job]:
        # Running jobs: their live state may not be saved yet.
        return [
            self.active[j.id].job if j.id in self.active else j
            for j in await self.store.list_jobs()
        ]

    async def _settled(self, job_id: str) -> None:
        """Wait for a job whose run is ending to be saved as it ended: what's asked of it
        meanwhile (a cancel, a pause, its removal) is done as it would be just after, never
        as if it were in between (a removed job's card came back; a cancel was turned down,
        as it wasn't running anymore, nor saved as anything else). A 409 if that takes long
        (a full disk, say)."""
        active = self.active.get(job_id)
        if active and active.finishing:
            try:
                await asyncio.wait_for(active.settled.wait(), SETTLING)
            except TimeoutError:
                raise JobError("This download is ending: try again in a moment") from None

    async def get_job(self, job_id: str) -> Job:
        if job_id in self.active:
            return self.active[job_id].job
        if job := await self.store.get_job(job_id):
            return job
        raise JobError("No such job", 404)

    def make_job(
        self,
        url: str,
        requested_tool: str,
        downloader: Downloader,
        raw_options: dict[str, Any] | None,
        proxy_id: str,
        cookies: str | None,
        paused: bool = False,
        agent: str = "",
        refresh_hours: float = 0,
        fallback: dict[str, Any] | None = None,
    ) -> Job:
        options = downloader.validate(raw_options)
        return Job(
            id=new_job_id(),
            url=url,
            requested_tool=requested_tool,
            tool=downloader.id,
            options=options,
            proxy_id=proxy_id,
            cookies=cookies,
            agent=agent,
            title=downloader.initial_title(url, options),
            status=PAUSED if paused else QUEUED,
            # Listed at once, whether it waits or not (but a single file, once it's saved)
            listing={"state": "listing"} if lists(downloader) else None,
            refresh_hours=refresh_hours,
            fallback=fallback,
        )

    def take_turns(self, choices: list[str], count: int) -> list[str]:
        """Spread ``count`` downloads over ``choices`` in turn, carrying on from where the
        last spread ended (so that one link at a time takes turns as well)."""
        picks = [choices[(self._turn + n) % len(choices)] for n in range(count)]
        self._turn += count
        return picks

    async def add_jobs(self, jobs: list[Job]) -> list[Job]:
        """Add jobs, leaving out links already in the queue with the same tool, also written
        another way (``youtu.be/ID`` for ``youtube.com/watch?v=ID``), and repeats: on top, in the
        order given, added at once (sorted by when added, they stay in that order)."""
        unfinished = await self._unfinished_jobs()

        def look() -> tuple[list[str], list[str], set[tuple[str, str]]]:
            sites = [site_label(job.url) for job in jobs]
            keys = [same_key(job.url) for job in jobs]
            return sites, keys, {(same_key(j.url), j.tool) for j in unfinished}

        sites, keys, busy = await asyncio.to_thread(look)
        kept = []
        for job, site, key in zip(jobs, sites, keys, strict=True):
            job.site = site
            if (key, job.tool) not in busy:
                busy.add((key, job.tool))
                kept.append(job)
        jobs = kept
        if not jobs:
            raise JobError("Already in the queue")
        top = min(self.positions.values(), default=1)
        added = min(job.created_at for job in jobs)  # (all at once: by when added, they tie)
        for n, job in enumerate(jobs):  # on top, in the order given
            job.position = self.positions[job.id] = top - len(jobs) + n
            job.added_at = added
            await self.store.add_job(job)
            self._name(job)  # its title first (or what its site says it is), paused or not;
            self._list(job)  # its files at once, waiting or not (a run waits for them)
            self.bus.publish("job", self.job_api(job))
        self._wakeup.set()
        return jobs

    async def _unfinished_jobs(self, but: str = "") -> list[Job]:
        """The jobs that aren't finished: no two jobs may get the same link with the same
        tool at once, since they would write the same files."""
        return [
            j
            for j in await self.list_jobs()
            if j.id != but and (j.status not in FINISHED or _due(j))
        ]

    async def _check_unfinished(self, job: Job) -> None:
        others = await self._unfinished_jobs(but=job.id)
        key = await asyncio.to_thread(same_key, job.url)
        clash = await asyncio.to_thread(
            lambda: any(j.tool == job.tool and same_key(j.url) == key for j in others)
        )
        if clash:
            raise JobError("This link is in the queue already, with the same tool")

    @contextlib.asynccontextmanager
    async def _as_it_is(self, job_id: str) -> AsyncIterator[_Active | None]:
        """A job as it is, for what's asked of it: its run (None, if it has none; one ending,
        once it's saved as it ended), and no claim of it (_claim) till that's done, so that a
        job that waited isn't saved over its run, begun meanwhile, nor its run begun without
        what's done (or its effect, then, lost)."""
        while True:
            await self._settled(job_id)
            async with self._claiming:
                if (active := self.active.get(job_id)) and active.finishing:
                    continue  # (it ended just now: as it's saved)
                yield active
                return

    async def pause_job(self, job_id: str, quiet: bool = False) -> Job:
        """Hold a job until it is resumed, listing its files (``quiet``, from the running tasks:
        not, so that nothing more goes through its profile): a running job stops (keeping
        partial files), and a finished one re-opens, to download more of its files."""
        async with self._as_it_is(job_id) as active:
            if active:
                active.paused, active.quiet = True, quiet
                active.cancel.set()  # _run() marks the job paused once the tool has stopped
                return active.job
            job = await self.get_job(job_id)
            if job.status in FINISHED:
                await self._check_unfinished(job)
            job.status, job.progress, job.retry_at, job.finished_at = PAUSED, None, None, None
            job.stats.pop(GRAB, None)  # (files asked for now, not yet: no longer)
            job.stats.pop(FIRST, None)
            if not quiet:
                self._list(job)
            await self._save(job)
            return job

    async def resume_job(self, job_id: str) -> Job:
        """Resume a paused job: all of its chosen files. One getting files asked for now
        (``GRAB``, a paused job's) goes on with the others once they're in: as it runs, at once
        (nothing stops, nothing's paused after them); as it waits, with them first as it runs,
        ahead of the jobs waiting still (``FIRST``)."""
        async with self._as_it_is(job_id) as active:
            if active and active.grab is not None:
                active.first |= active.grab - active.grabbed  # (its tool not given them yet: first)
                active.grab = None
                active.state.stats.pop(GRAB, None)
                active.state.dirty = True  # (shown as running: at its next update)
                self._apply_state(active.job, active)
                self.bus.publish("job", self.job_api(active.job))
                return active.job
            job = await self.get_job(job_id)
            if job.status == QUEUED and (grab := job.stats.pop(GRAB, None)):
                job.stats[FIRST] = grab
                await self._save(job)
                self._wakeup.set()
                return job
            if job.status != PAUSED:
                raise JobError("Only paused jobs can be resumed")
            if job.listing and job.listing["state"] == "error":
                job.listing = None  # listed first again (else it downloads everything)
            job.status, job.error, job.attempts = QUEUED, None, 0
            job.stats.pop(GRAB, None)  # (all of its chosen files, then)
            await self._save(job)
        self._name(job)
        self._wakeup.set()
        return job

    async def check_downloaded(self, job_id: str) -> None:
        """A job's files as they are, before they're shown (its file picker's ``check``): those
        listed without their titles that weren't named by their files as they were downloaded
        (by dl-ui 2.0 or older) are now; and those downloaded are as on disk (``reconcile``)."""
        job = await self.get_job(job_id)
        listed = job.listing and job.listing["state"] == "ready"
        downloader = self.registry.find(job.tool)
        if listed and downloader:
            done = [item for item in await self.store.list_items(job_id) if item.done]
            if names := await asyncio.to_thread(downloader.names, self._on_disk(job), done):
                await self.store.update_items(
                    job_id, {i.idx: {"name": names[i.key]} for i in done if i.key in names}
                )
        await self.reconcile(job_id)

    async def reconcile(self, job_id: str, check: bool = True) -> set[str] | None:
        """A job's files as they are on disk (but with ``check`` false: where those downloaded
        since are, alone): those marked downloaded that aren't there anymore (deleted, or moved
        away, by anything: dl-ui's trash marks its own first) are deleted, not downloaded nor
        chosen, so that they can be chosen again; those deleted that are back where they were
        (as big as they were, where that's known), downloaded again. A running job's too: its
        tool is done with those it has downloaded (those its own post-processing moved away
        aside, never looked for), and the one it's on isn't one. Not while the download folder
        looks away (missing or empty: a share that isn't mounted, whose files would all seem
        gone). Where its files are, and those deleted were (as the downloads name them), to be
        watched (``watch``); None if there's nothing to say: not listed, or by a tool that
        doesn't say where its files are, or gone."""
        try:
            job = await self.get_job(job_id)
        except JobError:
            return None
        tool = self.registry.find(job.tool)
        if not (job.listing and job.listing["state"] == "ready" and tool and _finds_files(tool)):
            return None
        root, ctx = self.settings.download_dir, self._on_disk(job)
        done = await self.store.done_on_disk(job_id)  # (not those moved away)
        await self._located(job_id, tool, ctx, [item for item in done if not item.path])
        deleted = await self.store.deleted_items(job_id)
        if check and not await asyncio.to_thread(_empty, root):
            paths = [item.path for item in (*done, *deleted) if item.path]
            there = await asyncio.to_thread(_files_there, root, paths)
            gone = [item for item in done if item.path not in there]
            # Not where they were found: where their tool finds them now, if it does (moved by
            # it since); else deleted
            elsewhere = await self._located(job_id, tool, ctx, [i for i in gone if i.path])
            gone = [item for item in gone if item.idx not in elsewhere]
            back = [item for item in deleted if item.path in there]
            if back:
                sizes = await asyncio.to_thread(
                    lambda: {i.idx: size_in(str(root / i.path), root) for i in back}
                )
                back = [item for item in back if item.size in (None, sizes[item.idx])]
            if gone:
                log.info("job %s: %d downloaded file(s) deleted", job_id, len(gone))
                await self.store.mark_deleted(job_id, [item.idx for item in gone])
            if back:
                log.info("job %s: %d deleted file(s) back", job_id, len(back))
                await self.store.mark_back(job_id, [item.idx for item in back])
            if gone or back:
                with contextlib.suppress(JobError):  # (removed meanwhile)
                    await self._counted(job_id)  # (its listing alone: it may have changed)
        return {item.path for item in (*done, *deleted) if item.path}

    async def _located(
        self, job_id: str, tool: Downloader, ctx: RunContext, items: list[Item]
    ) -> dict[int, str]:
        """Where downloaded ``items`` are, as their tool finds them, by idx (as the downloads
        name them): set on them, and noted where it's new."""
        if not items:
            return {}
        paths = await asyncio.to_thread(tool.paths, ctx, items)
        found, new = {}, {}
        for item in items:
            if (path := paths.get(item.key)) and (
                at := downloads_path(path, ctx.download_dir)
            ) is not None:
                found[item.idx] = at
                if at != item.path:
                    new[item.idx] = item.path = at
        if new:
            await self.store.found_at(job_id, new)
        return found

    async def stop_writing(self, rel: str) -> None:
        """Running downloads whose tools are writing a file in ``rel`` (a file or folder of the
        downloads, as the page names it), as it's about to be deleted: no longer (``_drop``),
        once their tools have stopped, so that none writes into what's deleted. A UserError
        (409) if one didn't stop in time."""
        root = self.settings.download_dir
        for active in list(self.active.values()):
            if active.finishing or not active.tool_running:
                continue
            writing = await self._writing(active)
            hit = {
                idx
                for path, idx in writing.items()
                if (at := downloads_path(path, root)) is not None and within(at, rel)
            }
            if hit:
                ran = active.runs
                await self._drop(active, hit, f"{rel}: deleted from the downloads")
                await self._stopped(active, ran)

    async def writing_in(self, rel: str) -> set[str]:
        """The files running downloads' tools are writing now in ``rel`` (a file or folder of
        the downloads, as the page names it), as the downloads name them: left as they are as
        the download folder's Delete takes what's downloaded there (``Trash.delete``)."""
        root, found = self.settings.download_dir, set()
        for active in list(self.active.values()):
            if active.finishing or not active.tool_running:
                continue
            for path in await self._writing(active):
                if (at := downloads_path(path, root)) is not None and within(at, rel):
                    found.add(at)
        return found

    async def _writing(self, active: _Active) -> dict[str, int | None]:
        """The files a running job's tool is writing now (as it writes them: their partial
        files), each with its item; None for a job not listed (its one file's, as its tool
        notes it), or a file not listed yet."""
        state, job = active.state, active.job
        tool = self.registry.find(job.tool)
        if not tool:
            return {}
        ctx = self._on_disk(job)
        keys = [key for key in state.stats.get("downloading") or () if isinstance(key, str)]
        found: dict[str, int | None] = {}
        if not keys:
            if isinstance(partial := state.stats.get("partial"), str):
                found[partial] = None  # (curl's)
            return found
        items = await self.store.undone(job.id, set(keys))
        for item in items or [Item(key=keys[0], name="")]:  # (a file not listed yet: by its key)
            if path := await asyncio.to_thread(tool.partial, ctx, item, state):
                found[path] = item.idx if items else None
        return found

    async def _drop(self, active: _Active, idxs: set[int | None], why: str) -> None:
        """Files a running job's tool is writing, deleted (or about to be): no longer chosen,
        and its tool runs again without them; a job not listed (or whose file isn't listed
        yet), cancelled. As its log says."""
        job_id = active.job.id
        line = f"[dl-ui] {redact(why)}: no longer chosen\n"
        await asyncio.to_thread(_logged, self.settings.logs_dir / f"{job_id}.log", line)
        log.info("job %s: %s", job_id, why)
        if None in idxs:
            with contextlib.suppress(JobError):
                await self.cancel(job_id)
            return
        items = await self.store.list_items(job_id)
        chosen = {item.idx for item in items if item.selected and not item.done}
        await self.store.select_items(job_id, chosen - idxs)
        self._restart(active)
        with contextlib.suppress(JobError):
            await self._counted(job_id)

    async def _stopped(self, active: _Active, ran: int) -> None:
        """Wait for a running job's tool, told to stop (to run again, or cancelled), to have:
        its run after ``ran`` ended (its processes gone), or the job. UserError (409) if it
        didn't within STOP_WAIT."""
        deadline = time.monotonic() + STOP_WAIT
        while active.tool_running and active.runs == ran:
            if time.monotonic() > deadline:
                raise UserError("Its download didn't stop writing it: try again in a moment", 409)
            await asyncio.sleep(0.05)

    async def _deleted_under(self, active: _Active) -> None:
        """A running job's files deleted as its tool writes them (by anything: a shell, a file
        manager): no longer chosen (``_drop``). Where it writes is noted while it's there; once
        it isn't, whether the tool has it open still, deleted (/proc says), tells deleted from
        done (renamed as it's whole), or left (a format merged, say)."""
        keys = tuple(k for k in active.state.stats.get("downloading") or () if isinstance(k, str))
        vanished = await asyncio.to_thread(_vanished, active.writing)
        if (
            keys == active.writing_keys
            and not vanished
            and (active.writing or time.monotonic() - active.noted < NOTE_AGAIN)
        ):
            return
        lost = set()
        if vanished and (pid := getattr(active.state, "pid", None)):
            deleted = await asyncio.to_thread(_open_deleted, pid)
            lost = {idx for path, idx in vanished.items() if path in deleted}
        if lost and not active.cancel.is_set():
            gone = ", ".join(sorted(os.path.basename(p) for p in vanished))
            await self._drop(active, lost, f"{gone}: deleted as it was being downloaded")
            active.writing, active.writing_keys = {}, ()
            return
        active.writing = await asyncio.to_thread(_really, await self._writing(active))
        active.writing_keys, active.noted = keys, time.monotonic()

    async def start_next(self, job_id: str) -> Job:
        """A waiting job goes first in line (one waiting to be retried, now): the next to
        start once a download ends, or at once if one may start."""
        async with self._as_it_is(job_id) as active:
            job = await self.get_job(job_id)
            if job.status != QUEUED or active:
                raise JobError("Only waiting jobs can start next")
            jobs = await self.list_jobs()
            others = [j.created_at for j in jobs if j.status == QUEUED and j.id != job_id]
            first = min(others, default="")
            if first and first <= job.created_at:  # in line by when they came: one goes before it
                before = datetime.fromisoformat(first) - timedelta(seconds=1)
                job.created_at = before.isoformat(timespec="seconds")
            job.retry_at = None
            await self._save(job)
        self._wakeup.set()
        return job

    async def items(self, job_id: str) -> list[Item]:
        await self.get_job(job_id)
        return await self.store.list_items(job_id)

    def kept(self, job_id: str, kind: str) -> set[str]:
        """The names of what's kept of a job's files' pictures or clips (``kind``: thumbs,
        previews): ``<thumb_id>.webp``, ``<preview_id>-<n>.mp4``, and markers of those there
        are none of: ``<thumb_id>.none``, a picture given up on, and ``<preview_id>.noclips``,
        a video whose clips are (previews.NO_CLIPS)."""
        with contextlib.suppress(OSError):  # none yet (or no download folder)
            return safefs.names(self._previews_dir(job_id) / kind, self.settings.download_dir)
        return set()

    async def downloaded_file(self, job_id: str, idx: int) -> Path:
        """Where a listed file the job downloaded is, to play or view: in the download folder."""
        job = await self.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not (item and item.done and tool):
            raise JobError("This file isn't downloaded", 404)
        if not (path := await asyncio.to_thread(_downloaded, tool, self._on_disk(job), item)):
            raise JobError("This file isn't there anymore", 404)
        return path

    async def downloading_file(self, job_id: str, idx: int) -> tuple[Path, str] | None:
        """The listed file a running job is downloading now, as far as it has it (its tool's
        partial file, where it can say), and the name it's to have (which says what it is); None
        if the job isn't on this file, or nothing of it is there yet (or it's out of the
        download folder, as its tool writes it)."""
        active = self.active.get(job_id)
        item = await self.store.get_item(job_id, idx)
        if not (active and item and not item.done):
            return None
        if item.key not in (active.state.stats.get("downloading") or ()):
            return None
        tool, ctx = self.registry.get(active.job.tool), self._on_disk(active.job)
        found = await asyncio.to_thread(tool.partial, ctx, item, active.state)
        return (Path(found), item.name) if found and _in(found, ctx.download_dir) else None

    async def where(self, job: Job) -> dict[str, list[int]]:
        """Where a job's files are in the downloads, as its tool writes them: its downloaded
        files', each with the items it is (those its tool's post-processing moved away aside),
        and those its last run saved (with none: a job not listed)."""
        found: dict[str, list[int]] = {path: [] for path in job.files}
        tool = self.registry.find(job.tool)
        if not (tool and job.listing):
            return found
        ctx = self._on_disk(job)
        if job.listing["state"] == "ready" and _finds_files(tool):
            done = await self.store.done_on_disk(job.id)
            paths = await asyncio.to_thread(tool.paths, ctx, done) if done else {}
            for item in done:
                if path := paths.get(item.key):
                    found.setdefault(path, []).append(item.idx)
        return found

    async def job_folder(self, job_id: str) -> str | None:
        """The download's own folder in the downloads ("" for the top), or None if no files
        have finished downloading yet."""
        job = await self.get_job(job_id)
        root = self.settings.download_dir
        saved = [at for path in job.files if (at := downloads_path(path, root)) is not None]
        tool = self.registry.find(job.tool)
        items: list[Item] = []
        if job.listing and job.listing["state"] in ("ready", "listing"):
            items = await self.store.list_items(job_id)
            done = await self.store.done_on_disk(job_id)
            saved += [item.path for item in done if item.path]
            missing = [item for item in done if not item.path]
            if missing and tool and _finds_files(tool):
                found = await self._located(job_id, tool, self._on_disk(job), missing)
                saved += list(found.values())
        if not saved:
            return None
        if tool:
            ctx = self._on_disk(job)
            if (folder := await asyncio.to_thread(tool.folder, ctx, items, saved)) is not None:
                return folder
        return common_folder(saved)

    async def thumbnail(self, job_id: str, idx: int) -> Path:
        """A small picture of a listed file (see _picture), fetched or made once."""
        job = await self.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not item or not (item.thumb or item.done or (tool and tool.previews(item))):
            raise JobError("No picture of this file", 404)
        while True:
            gen = self._profile_gen.get(job.proxy_id, 0)
            _, ctx = await self._context(job)
            if self._profile_gen.get(job.proxy_id, 0) == gen:
                break
            job = await self.get_job(job_id)
        turn = self._turns_of(job_id, PICTURES)(lambda: 0)  # (before those prefetched)
        if not (path := await self._picture(job, tool, ctx, item, turn)):
            raise JobError("Couldn't get a picture of this file", 404)
        return path

    async def _picture(
        self,
        job: Job,
        tool: Downloader | None,
        ctx: RunContext,
        item: Item,
        slots: asyncio.Semaphore | None = None,
        allow_frame: bool = True,
        idle: bool = False,
    ) -> Path | None:
        """A small picture of a listed file, kept with the downloads: one fetched before, as it
        is; else a downloaded file's, made from the file itself, with nothing fetched; else
        fetched from its site, through the job's proxy; else (when a video has no thumbnail or
        its fetch fails permanently) a single frame grabbed from the video via the relay. None if
        it has none."""
        folder, root = self._previews_dir(job.id) / "thumbs", ctx.download_dir
        if item.thumb and safefs.exists(kept := folder / f"{thumb_id(item.thumb)}.webp", root):
            return kept
        if not item.thumb and safefs.exists(
            grabbed := folder / f"{thumb_id(f'video:{item.key}')}.webp", root
        ):
            return grabbed
        made = folder / f"{thumb_id(f'file:{item.key}')}.webp"  # (from the file, downloaded)
        if safefs.exists(made, root):  # (made before: of a file in the trash now, say)
            return made
        if (
            item.done
            and tool
            and pictured(tool, item)  # (else none's made of it)
            and (here := await asyncio.to_thread(_downloaded, tool, ctx, item))
        ):
            mine = f"file:{item.key}"  # (the items' thumb names it so too)
            if path := await thumbnail(mine, ctx, folder, slots, item.name, here, item.duration):
                return path

        async def _defer_quota(_path: Path) -> bool:
            raise OSError("video frame deferred by quota setting")

        can_frame = bool(tool and not item.done and tool.previews(item))
        if tool and previews.spared(tool.quota, item.done):
            allow_frame = False  # (not even on demand)
        fallback = (
            functools.partial(self._video_frame, job, tool, ctx, item, idle=idle)
            if can_frame and allow_frame
            else _defer_quota
            if can_frame
            else None
        )
        if not item.thumb:
            if not (can_frame and allow_frame):
                return None
            return await thumbnail(
                f"video:{item.key}", ctx, folder, slots, item.name, fallback=fallback
            )
        if tool and tool.own_picture(item):  # (MEGA's: encrypted)
            get = functools.partial(tool.fetch_picture, item, ctx)
            return await thumbnail(
                item.thumb, ctx, folder, slots, item.name, get=get, fallback=fallback
            )

        async def refused() -> None:  # (its link as its listing found it: listed again)
            if tool and tool.listed_source(item):
                await self._relist(job.id)

        if not (tool and not item.done and tool.whole(item)):
            return await thumbnail(
                item.thumb, ctx, folder, slots, item.name, fallback=fallback, refused=refused
            )
        # The picture is the file itself: fetching it is downloading it, so it's kept as the
        # download (never fetched again), only a chosen file's, and not while the queue holds
        # downloads (held by hand, or for disk space).
        whole = tool.destination(ctx, item)
        if not (item.selected and whole and not self.paused and _inside(whole, ctx.download_dir)):
            return None
        rate = self._limit(job)
        path = await thumbnail(
            item.thumb, ctx, folder, slots, item.name, whole=whole, rate=rate, refused=refused
        )
        if path and await asyncio.to_thread(safefs.exists, whole, root, safefs.LINKS):
            await self._kept_whole(job.id, tool, ctx, item, whole)
        return path

    async def _video_frame(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        item: Item,
        path: Path,
        idle: bool = False,
    ) -> bool:
        """Grab a single frame from a remote video (at ``clip_places[0]`` into it, else 0.0s)
        into ``path``. Reuses clip 0 locally if already cut. Returns False when no frame can be
        extracted permanently; raises OSError on transient failures so it can be tried again.
        ``idle``: its tool finds the video at the lowest priorities (ahead of time)."""
        root = ctx.download_dir
        clip0 = self._previews_dir(job.id) / "previews" / f"{preview_id(item)}-0.mp4"
        if await asyncio.to_thread(safefs.exists, clip0, root) and await from_url(
            f"file:{clip0}", path, None, root
        ):
            return True
        if tool.quota and (until := self.quota_until(job.proxy_id)):
            raise OSError(f"{mega.OVER_QUOTA} (until {until})")
        await previews.rest()
        try:
            video = await self._source(job, tool, ctx, item, idle)
            if video is None:
                return False
            async with self.relay.serving(video, ctx) as url:
                duration = item.duration or video.duration
                if duration is None:
                    video.duration = duration = await length(url, root) or 0.0
                if await from_url(url, path, duration or None, root):
                    return True
                self.relay.check(url)  # (a part that didn't come: not none, for now)
                return False
        except Unseekable:
            return False
        except OverQuota as exc:
            await self.note_quota(job.proxy_id, mega.quota_until(exc.wait))
            raise OSError(str(exc)) from exc
        except OSError as exc:
            if isinstance(exc, Refused) and exc.stale:  # (its link may have expired: found again)
                self._sources.pop((job.id, preview_id(item)), None)
                if tool.listed_source(item):  # (as its listing found it: listed again)
                    await self._relist(job.id)
            raise
        except Exception as exc:
            raise OSError(str(exc)) from exc

    async def _kept_whole(
        self, job_id: str, tool: Downloader, ctx: RunContext, item: Item, whole: Path
    ) -> None:
        """A whole picture kept as its file's download: downloaded, as its tool would record
        it, and as big as it is."""
        if await self.store.mark_done(job_id, {item.key}):
            info = await asyncio.to_thread(safefs.lstat, whole, ctx.download_dir, safefs.LINKS)
            if info is not None:
                await self.store.update_items(job_id, {item.idx: {"size": info.st_size}})
            try:
                await asyncio.to_thread(tool.note_done, ctx, [item.key])
            except OSError as exc:  # (a link where its record goes: its tool finds the file)
                log.warning("job %s's %s: not in its tool's record: %s", job_id, item.name, exc)
            with contextlib.suppress(JobError):  # (removed meanwhile)
                await self._counted(job_id)

    async def preview(self, job_id: str, idx: int, n: int) -> Path:
        """Clip ``n`` of a listed video, from across it (cut first if need be, through the
        job's proxy); there are a few, or one of a short video. The file asked for last goes
        first: its clips before others' asked for before, while pictures and clips ahead of
        time wait."""
        job = await self.get_job(job_id)
        item = await self.store.get_item(job_id, idx)
        tool = self.registry.find(job.tool)
        if not (item and tool and tool.previews(item)) or previews.spared(tool.quota, item.done):
            raise JobError("No preview of this file", 404)
        self._shown = job_id, idx
        while True:
            gen = self._profile_gen.get(job.proxy_id, 0)
            _, ctx = await self._context(job)
            if self._profile_gen.get(job.proxy_id, 0) == gen:
                break
            job = await self.get_job(job_id)
        try:
            with self.viewing():  # (ahead of time: after it)
                path = await self._clip(job, tool, ctx, item, n, shown=True)
        except ClipLater as exc:  # not none: the file picker plays the others meanwhile
            later = _retry_after(exc.until)  # (not asked for before then)
            raise JobError("Couldn't cut this preview just now", 503, later) from exc
        if not path:
            raise JobError("No preview of this file", 404)
        return path

    async def _clip(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        item: Item,
        n: int,
        shown: bool = False,
    ) -> Path | None:
        """A video's clip ``n``, kept with the downloads; None if there is none (no video, or no
        such clip). One the file picker asked for (``shown``) is cut in its turn; one ahead of
        time, at once (they go one at a time). Raises ClipLater if it couldn't be cut just now
        (its site didn't answer, say), or its cut was stopped (its job's route changed, say)."""
        folder = self._previews_dir(job.id) / "previews"
        path, none = (
            folder / f"{preview_id(item)}-{n}.mp4",
            folder / f"{preview_id(item)}{NO_CLIPS}",
        )
        root = self.settings.download_dir
        if safefs.exists(path, root) or safefs.exists(none, root):
            return path if safefs.exists(path, root) else None
        key = (job.id, preview_id(item), n)
        if not (task := self._clips.get(key)):  # one cut at a time, however often it's asked
            task = self._clips[key] = asyncio.create_task(self._cut(job, tool, ctx, item, n, shown))
            task.add_done_callback(lambda _: self._clips.pop(key, None))
        try:
            return await asyncio.shield(task)  # cut on, for later, if this request goes away
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise
            raise ClipLater("stopped") from None  # (its job's route changed, say: not none)

    async def _cut(
        self,
        job: Job,
        tool: Downloader,
        ctx: RunContext,
        item: Item,
        n: int,
        shown: bool,
    ) -> Path | None:
        folder = self._previews_dir(job.id) / "previews"
        path = folder / f"{preview_id(item)}-{n}.mp4"
        root = ctx.download_dir

        def first() -> int:  # (the file the picker asked for last)
            return 0 if self._shown == (job.id, item.idx) else 1

        me = asyncio.current_task()  # (a task of its own: _clip)
        what = f"{item.name} · clip {n + 1}"
        with self._doing(job.id, CLIPS, what, me.cancel if me else lambda: None) as task:
            async with self._turns_of(job.id, CLIPS)(first if shown else lambda: 2):
                task.began = time.time()
                try:
                    if here := item.done and await asyncio.to_thread(_downloaded, tool, ctx, item):
                        makedirs(folder, root)  # downloaded: cut from it, not fetched
                        file = f"file:{here}"
                        at = starts(item.duration or await length(file, root) or 0.0)
                        cutting = n < len(at) and await cut(file, at[n], path, root)
                        return path if cutting else None
                    if previews.spared(tool.quota, done=False):  # (Settings: not MEGA's)
                        return None
                    if tool.quota and (until := self.quota_until(job.proxy_id)):
                        raise ClipLater(mega.OVER_QUOTA, until)  # (none asked of MEGA till then)
                    await previews.rest()  # (asking its site: a while after the last)
                    video = await self._source(job, tool, ctx, item, idle=not shown)
                    makedirs(folder, root)
                    if video is None:  # not one, for good
                        log.info("no clips of job %s's %s: no video in it", job.id, item.name)
                        safefs.create(folder / f"{preview_id(item)}{NO_CLIPS}", root)
                        return None
                    try:
                        async with self.relay.serving(video, ctx) as url:
                            if video.duration is None:  # (0: it doesn't say: from its start)
                                video.duration = await length(url, root) or 0.0
                            at = starts(video.duration)
                            if n < len(at) and await cut(url, at[n], path, root):
                                return path
                            self.relay.check(url)  # (a part that didn't come: not none, for now)
                            return None  # (none from past its end)
                    except Refused as exc:  # (its link may have expired: found again next time)
                        if exc.stale:
                            self._sources.pop((job.id, preview_id(item)), None)
                            if tool.listed_source(item):  # (as its listing found it: listed again)
                                await self._relist(job.id)
                        raise
                except Unseekable as exc:  # none, for good: not asked for again and again
                    log.info("no clips of job %s's %s: %s", job.id, item.name, exc)
                    safefs.create(folder / f"{preview_id(item)}{NO_CLIPS}", root)
                    return None
                except OverQuota as exc:  # its profile's: its MEGA clips and downloads wait
                    until = mega.quota_until(exc.wait)
                    await self.note_quota(job.proxy_id, until)
                    raise ClipLater(str(exc), until) from exc
                except ClipLater:
                    raise
                except Exception as exc:  # the site refused, no download folder, no FFmpeg
                    log.warning(
                        "no clip %s of job %s's %s for now: %s", n + 1, job.id, item.name, exc
                    )
                    raise ClipLater(str(exc)) from exc

    async def _source(
        self, job: Job, tool: Downloader, ctx: RunContext, item: Item, idle: bool = False
    ) -> Media | None:
        """Where a listed video is, as its tool finds it (kept a while for its other clips;
        ``idle``: at the lowest priorities, ahead of time, as FFmpeg cuts clips). Raises ClipLater
        if it found none of one file just now (NoSourceNow), till it's asked again (after
        NO_SOURCE_TTL)."""
        key = (job.id, preview_id(item))
        if found := self._sources.get(key):
            at, video = found
            age = time.monotonic() - at
            if isinstance(video, NoSourceNow):
                if age < NO_SOURCE_TTL:
                    raise ClipLater(str(video), now(NO_SOURCE_TTL - age))  # (asked again then)
            elif age < SOURCE_TTL:
                return video
        try:
            video = await tool.preview_source(
                item,
                job.options,
                ctx,
                lambda argv: self._capture(
                    job.id, argv, ctx, "finding a preview", quiet=True, idle=idle
                ),
            )
        except NoSourceNow as exc:  # none of one file just now: its clips, asked again later
            self._sources[key] = time.monotonic(), exc
            raise ClipLater(str(exc), now(NO_SOURCE_TTL)) from exc
        self._sources[key] = time.monotonic(), video
        return video

    async def _relist(self, job_id: str) -> None:
        """List a job's files again, first in line, for their links as they are now (sites'
        expire): one of its files' links, as its listing found it, was turned down as if it had.
        Not unless they may have (_links_old)."""
        with contextlib.suppress(JobError):  # (removed meanwhile)
            job = await self.get_job(job_id)
            if self._links_old(job):
                log.info("job %s: a file's link was turned down: its files listed again", job_id)
                self._stop_listing(job_id, clips=False)  # (its sizes not found yet: after it)
                self._refresh(job)

    def _links_old(self, job: Job) -> bool:
        """Whether a job's listed files' links may have expired: listed RELIST_AFTER s ago or more,
        and not listed again since (or tried, in vain), nor being listed again now."""
        return (
            bool(job.listing)
            and job.listing["state"] == "ready"
            and job.id not in self._refreshing
            and job.listing.get("listed_at", "") <= now(-RELIST_AFTER)
            and self._refreshed.get(job.id, 0) <= time.time() - RELIST_AFTER
        )

    async def _pictured(self, job_id: str) -> dict[str, str]:
        """The links of a job's files' pictures that are kept (fetched), by file key."""
        kept = await asyncio.to_thread(self.kept, job_id, "thumbs")
        if not any(name.endswith(".webp") for name in kept):
            return {}
        thumbs = await self.store.thumbs(job_id)
        return {key: url for key, url in thumbs.items() if f"{thumb_id(url)}.webp" in kept}

    async def _carry_pictures(
        self, job_id: str, pictured: dict[str, str], items: list[Item]
    ) -> None:
        """The pictures kept of a job's files (``pictured``, by key: their links) listed again with
        other links to them (sites sign theirs anew, as they expire): kept as those of their new
        links, the files the same, not fetched again. Not one whose link several files' new ones
        replace (which is whose?), nor one whose link a file still has (it's that one's)."""
        new = {item.key: item.thumb for item in items if item.thumb}  # (none: it keeps its own)
        after = {key: new.get(key, link) for key, link in pictured.items()}
        used = {thumb_id(link) for link in (*after.values(), *new.values())}
        moves: dict[str, set[str]] = {}
        for key, link in pictured.items():
            if after[key] != link:
                moves.setdefault(thumb_id(link), set()).add(thumb_id(after[key]))
        moves = {was: to for was, to in moves.items() if len(to) == 1 and was not in used}
        if not moves:
            return
        folder, root = self._previews_dir(job_id) / "thumbs", self.settings.download_dir

        def carry() -> None:
            for was, to in moves.items():
                with contextlib.suppress(OSError):  # (gone meanwhile, say: fetched again)
                    safefs.link(folder / f"{was}.webp", folder / f"{to.pop()}.webp", root)

        await asyncio.to_thread(carry)

    async def list_files(self, job_id: str) -> Job:
        """List a job's files without holding it; a finished job stays finished. Its file
        picker waits: its files, or its sizes, go first."""
        job = await self.get_job(job_id)
        self._asked.add(job_id)
        was = job.listing
        self._list(job)
        if job_id not in self._listings:  # (nothing to wait for)
            self._asked.discard(job_id)
        if job.listing is was:  # (as it was: listed, or under way, and that says so itself)
            self.bus.publish("job", self.job_api(job))
            return job
        return await self._set_listing(job_id, job.listing)

    async def set_refresh(self, job_id: str, hours: float) -> Job:
        """Have a job's files listed again every ``hours``, after everything else, for new
        ones; 0: never, as at first."""
        async with self._claiming:  # (its run's copy too, if it's claimed: _as_it_is)
            job = await self.get_job(job_id)
            if hours and self._one_file(job):
                raise JobError("Its one file has nothing new to look for", 409)
            await self.store.set_refresh(job_id, hours)
            job.refresh_hours = hours  # if it's running, the live copy too
        self.bus.publish("job", self.job_api(job))
        return job

    async def set_options(self, job_id: str, raw: dict[str, Any]) -> Job:
        """A job's own options (its tool's, as its file picker has them), checked by its tool:
        its runs' from now on. A running job's tool runs again with them, keeping what it has
        (but for those of its listing alone). Its files are listed again if its listing goes by
        them (an open directory's limits), and their sizes looked up again if those do
        (yt-dlp's quality)."""
        async with self._as_it_is(job_id) as active:  # (a run ending: as it ends, then these)
            job = await self.get_job(job_id)
            if job.tool not in self.registry:
                raise JobError("Its tool isn't there anymore", 409)
            downloader = self.registry.get(job.tool)
            options = downloader.validate(unmasked(downloader.options, raw, job.options))
            changed = {key for key, value in options.items() if job.options.get(key) != value}
            if not changed:
                return job
            job.options = options  # (if it's running, the live copy too)
            await self.store.set_options(job_id, options)
            if active and changed - downloader.lists_alone:
                self._restart(active)
        listing = job.listing and job.listing["state"]
        sized = listing in ("listing", "ready") and changed & downloader.sized_by
        if listing == "ready" and changed & downloader.lists_by:
            self._stop_listing(job_id, clips=False)  # (one listing again by the old: by these)
            if sized:
                await self._sized_again(job)
            return await self.refresh(job_id)
        if listing and (changed & downloader.lists_by or sized):
            self._stop_listing(job_id, clips=False)  # (by the old ones: again, by these)
            if sized:  # (those found so far, as they're listed again, keep the sizes they have)
                if listing == "ready":  # (its sizes alone)
                    job = await self._sized_again(job)
                else:
                    await self.store.forget_sizes(job_id)
                self._stop_listing(job_id, clips=False)  # (one begun meanwhile: by these too)
            was = job.listing
            self._list(job)
            if job.listing is not was:  # (listed again from the first)
                return await self._set_listing(job_id, job.listing)
        self.bus.publish("job", self.job_api(job))
        return job

    async def _sized_again(self, job: Job) -> Job:
        """Forget the sizes of a listed job's files not downloaded yet: looked up again."""
        await self.store.forget_sizes(job.id)
        counts = await self.store.item_counts(job.id)
        return await self._set_listing(job.id, (job.listing or {}) | counts | {"looked_up": False})

    async def set_hidden(self, job_id: str, hidden: bool) -> Job:
        """Hide a job from the queue (it goes on as it was), or show it there again."""
        async with self._claiming:  # (its run's copy too, if it's claimed: _as_it_is)
            job = await self.get_job(job_id)
            await self.store.set_hidden(job_id, hidden)
            job.hidden = hidden  # (if it's running, the live copy too)
        self.bus.publish("job", self.job_api(job))
        return job

    async def refresh(self, job_id: str) -> Job:
        """List a job's files again now, first in line, then look up the sizes of the new ones:
        its link may have more by now (a channel's, a gallery's). Sizes still being looked up,
        and pictures and clips fetched ahead of time, come after it."""
        job = await self.get_job(job_id)
        if self._one_file(job):
            raise JobError("Its one file has nothing new to look for", 409)
        if job.listing and job.listing["state"] == "ready" and job_id not in self._refreshing:
            self._stop_listing(job_id, clips=False)  # (the sizes not found yet: after it)
            self._refresh(job)
        return await self.list_files(job_id)  # first in line; not listed yet: that, first

    async def select(self, job_id: str, selected: set[int], seen: int | None = None) -> Job:
        """Choose which listed items to download (downloaded ones can't change); while they're
        being listed, of those found so far. Those after the first ``seen`` (the files the
        choice was made from, if given: others came meanwhile) are chosen if all of those are,
        as those found later will be. A running job carries on with the new choice, and a
        finished one re-opens, paused, if the choice has files it hasn't downloaded."""
        async with self._as_it_is(job_id) as active:
            job = await self.get_job(job_id)
            items = await self.store.list_items(job_id)
            if not (items and job.listing and job.listing["state"] in ("ready", "listing")):
                raise JobError("The job's files aren't listed")
            undone = {item.idx for item in items if not (item.done or item.gone)}
            if seen is not None and {i for i in undone if i < seen} <= selected:
                selected |= {i for i in undone if i >= seen}
            reopen = job.status in FINISHED and bool(undone & selected)
            if reopen:
                await self._check_unfinished(job)
            if active:  # (files chosen before where it stopped: from the start)
                active.state.stats.pop("cursor", None)
            elif job.stats.pop("cursor", None):
                await self._save(job)
            await self.store.select_items(job_id, selected)
            await self.store.clear_new(job_id)  # seen, and chosen or not
            thumbs = self._previews_dir(job_id) / "thumbs"
            for item in items:  # a picture that's the file itself, fetched as it's chosen: no more
                if item.thumb and item.selected and item.idx not in selected:
                    stop_fetching(thumbs, thumbs / f"{thumb_id(item.thumb)}.webp", wholes=True)
            if reopen:
                job = await self.get_job(job_id)  # (its listing may have come on meanwhile)
                job.status, job.progress, job.retry_at, job.finished_at = PAUSED, None, None, None
                job.stats.pop(RETRY_FILES, None)
                forget_failed(self.settings.jobs_dir / job_id)  # chosen again: from the first
                await self.store.mark_failed(job_id, {})
                await self._save(job)
            elif _failed_files(job):
                await self._failed_no_more(job_id)
            active = self.active.get(job_id)  # (one that ended meanwhile: as it is)
            if active and (undone if active.batch is None else active.batch & undone) - selected:
                self._restart(active)  # the tool would get files no longer chosen
        return await self._counted(job_id)

    async def _failed_no_more(self, job_id: str) -> None:
        """A job failed for its files alone, none of which is chosen now: completed, with the
        rest (unless it's running them meanwhile). Held as it is (_as_it_is), by the caller."""
        if (await self.store.item_counts(job_id))["failed"]:
            return
        job = await self.get_job(job_id)
        if _failed_files(job) and job_id not in self.active:
            job.status, job.progress, job.retry_at = COMPLETED, 100.0, None
            job.stats.pop(RETRY_FILES, None)
            job.stats["files_failed"] = 0
            await self._save(job)

    async def unchoose(self, job_id: str, idxs: Collection[int]) -> list[int]:
        """Files of a job no longer chosen (a folder of it put in the trash), the job as it is
        (a finished one isn't re-opened, as ``select`` re-opens it): those of them that were
        (downloaded ones are as they are). A running job's tool runs again without them, if it
        was to get them; a picture that's one of them, fetched as it's chosen, no longer is."""
        async with self._as_it_is(job_id) as active:
            items = await self.store.get_items(job_id, set(idxs))
            was = [item for item in items if item.selected and not item.done]
            if not was:
                return []
            dropped = {item.idx for item in was}
            await self.store.unselect_items(job_id, dropped)
            thumbs = self._previews_dir(job_id) / "thumbs"
            for item in was:
                if item.thumb:
                    stop_fetching(thumbs, thumbs / f"{thumb_id(item.thumb)}.webp", wholes=True)
            if active and (active.batch is None or active.batch & dropped):
                self._restart(active)  # the tool would get files no longer chosen
            await self._failed_no_more(job_id)
        await self._counted(job_id)
        return sorted(dropped)

    async def rechoose(self, job_id: str, idxs: Collection[int]) -> Job:
        """Files of a job chosen again (a folder of it put back from the trash: Undo), the job as
        it is (a finished one isn't re-opened, as ``select`` re-opens it): a running one gets
        them once it's done with those it's on. Downloaded ones are as they are."""
        async with self._as_it_is(job_id) as active:
            await self.store.select_items(job_id, set(idxs), add=True)
            if active:  # (files chosen before where it stopped: from the start)
                active.state.stats.pop("cursor", None)
            else:
                job = await self.get_job(job_id)
                if job.stats.pop("cursor", None):
                    await self._save(job)
        return await self._counted(job_id)

    async def download_now(self, job_id: str, idxs: Collection[int]) -> Job:
        """Download listed files now (a folder's, say): a running job's next, at once, then the
        others as before; a paused job's (and one waiting for files asked for so) alone, once a
        download may start, ahead of the jobs waiting, the job paused again once they're done
        (``GRAB``), its other files chosen as they were; a completed job's (those it has, not
        chosen till now), chosen, as it runs again for them, ahead of the jobs waiting
        (``FIRST``: it has no others), completed again once they're in. Those downloaded
        already, or that the site no longer has, aren't asked for (JobError: if none is left,
        or one alone was)."""
        asked = set(idxs)
        async with self._as_it_is(job_id) as active:
            found = await self.store.get_items(job_id, asked)
            if not asked or len(found) < len(asked):
                raise JobError("No such file", 404)
            items = [item for item in found if not (item.done or item.gone)]
            if len(found) == 1 and not items:
                raise JobError(
                    "That file is downloaded already"
                    if found[0].done
                    else "The site no longer has that file"
                )
            if not items:
                raise JobError("Those files are downloaded already, or the site no longer has them")
            now = {item.idx for item in items}
            if active:
                await self.store.select_items(job_id, now, add=True)
                active.state.stats.pop("cursor", None)  # (files before where it stopped: first)
                if active.grab is not None:  # (more of a paused job's: done before the rest)
                    active.grab |= now
                    active.state.update(**{GRAB: sorted(active.grab)})
                writing = active.state.stats.get("downloading") or ()
                if any(item.key not in writing for item in items):  # (the one it's on: goes on)
                    active.first |= now
                    self._restart(active)
                return await self._counted(job_id)
            job = await self.get_job(job_id)
            job.stats.pop("cursor", None)  # (files before where it last stopped: from the start)
            if job.status == QUEUED and (first := job.stats.get(FIRST)):  # (these first too)
                await self.store.select_items(job_id, now, add=True)
                job.stats[FIRST] = sorted({*first, *now})
                await self._save(job)
                return await self._counted(job_id)
            if job.status == COMPLETED:  # it runs again (as a new choice re-opens it: select)
                await self._check_unfinished(job)
                await self.store.select_items(job_id, now, add=True)
                job.status, job.progress, job.error, job.attempts = QUEUED, None, None, 0
                job.retry_at = job.finished_at = None
                job.stats[FIRST] = sorted(now)
            else:
                grab = job.stats.get(GRAB)
                if not (job.status == PAUSED or (job.status == QUEUED and grab)):
                    raise JobError(
                        "Only a running, paused or completed download can download a file now"
                    )
                await self.store.select_items(job_id, now, add=True)
                job.stats[GRAB] = sorted({*(grab or ()), *now})
                job.status, job.error = QUEUED, None
            await self._save(job)
        self._wakeup.set()
        return await self._counted(job_id)

    async def counted(self, job_id: str) -> None:
        """Show a job with its listing's counts as they are now (its files put in the trash, or
        back, say), unless it's gone; and where its files are, found again (``on_files``)."""
        self.on_files(job_id)
        with contextlib.suppress(JobError):
            await self._counted(job_id)

    async def _counted(self, job_id: str) -> Job:
        """Show a job with its listing's counts as they are now (a listing under way: as it is,
        rather than as it was before the counts were found)."""
        counts = await self.store.item_counts(job_id)
        job = await self.get_job(job_id)
        if job.listing and job.listing["state"] == "ready":
            return await self._set_listing(job_id, job.listing | counts)
        self.bus.publish("job", self.job_api(job))
        return job

    @staticmethod
    def _restart(active: _Active) -> None:
        """Stop the tool (keeping partial files) to run it again with the new choice."""
        active.restart = True
        active.cancel.set()

    async def cancel(self, job_id: str) -> Job:
        async with self._as_it_is(job_id) as active:
            if active:
                active.user_cancelled = True
                active.cancel.set()
                return active.job
            job = await self.get_job(job_id)
            if job.status not in (QUEUED, PAUSED):
                raise JobError("Only queued, paused or running jobs can be cancelled")
            self._stop_listing(job_id, clips=False)  # (its pictures and clips under way: kept)
            job.status, job.retry_at, job.finished_at = CANCELLED, None, now()
            job.stats.pop(GRAB, None)
            job.stats.pop(FIRST, None)
            await self._save(job)
            return job

    async def retry(
        self,
        job_id: str,
        tool: str | None = None,
        proxy_id: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> Job:
        async with self._as_it_is(job_id):
            job = await self.get_job(job_id)
            waiting = job.status == QUEUED and job.retry_at  # for an automatic retry: now instead
            if job.status not in FINISHED and not waiting:
                raise JobError("Only finished jobs, and ones waiting to be retried, can be retried")
            fallback = job.fallback  # (Auto's next pick, if it picked on a hunch: kept)
            if tool == AUTO:
                picked = await asyncio.to_thread(self.registry.resolve, job.url)
                tool, kept = (
                    picked.id,
                    job.fallback and {job.fallback["tool"]: job.fallback["options"]},
                )
                fallback = await asyncio.to_thread(self.registry.fallback, job.url, picked, kept)
            elif tool:
                fallback = None  # (picked by hand)
            # What it's to be, checked before anything changes (its files, listed, would be gone):
            # its tool's options, and that no other download has its link with that tool.
            other = tool if tool and tool != job.tool else None
            chosen = None
            if other or options is not None:
                if (other or job.tool) not in self.registry:
                    raise JobError("Its tool isn't there anymore", 409)
                target = self.registry.get(other or job.tool)
                if options is not None and not other:  # (as shown: its secrets, those it has)
                    options = unmasked(target.options, options, job.options)
                chosen = target.validate(options)
            if job.status in FINISHED or other:
                await self._check_unfinished(replace(job, tool=other or job.tool))
            # Nothing more for it through its old profile, or with its old tool; its pictures and
            # clips under way finish, unless they go through a profile it no longer has.
            self._stop_listing(job.id, clips=bool(proxy_id) and proxy_id != job.proxy_id)
            self._stop_naming(job.id)
            if job.listing and job.listing["state"] != "ready":
                job.listing = None  # listed again when it's paused, or its files are asked for
            if other:
                job.tool, job.options = other, chosen
                job.listing = None  # listings are specific to the tool
                await self.store.save_items(job.id, [])
            elif chosen is not None:
                job.options = chosen
            if job.listing and self._one_file(job):  # its file as saved: listed once saved anew
                job.listing = None
                await self.store.save_items(job.id, [])
            job.proxy_id = proxy_id or job.proxy_id
            job.fallback = fallback
            forget_gone(self.settings.jobs_dir / job.id)  # tried again, by hand
            forget_failed(self.settings.jobs_dir / job.id)  # (each, from its first try on)
            await self.store.clear_gone(job.id)
            await self.store.mark_failed(job.id, {})
            if job.listing and job.listing["state"] == "ready":
                counts = await self.store.item_counts(job.id)
                job.listing |= counts  # (counted first: a listing changed meanwhile is kept)
            job.status, job.progress, job.error, job.exit_code = QUEUED, None, None, None
            job.stats = _kept(job.stats)
            job.attempts, job.retry_at, job.started_at, job.finished_at = 0, None, None, None
            job.created_at = arrived()  # retried jobs go to the back of the queue
            await self._save(job)
        self._name(job)
        self._wakeup.set()
        return job

    async def proxy_moved(self, old: ProxyProfile) -> None:
        """A profile goes to another proxy now: what goes through it starts over that way
        (downloads resume), so that nothing more goes the old way, and its old cache goes."""
        self._profile_gen[old.id] = self._profile_gen.get(old.id, 0) + 1
        for active in self.active.values():
            if active.job.proxy_id == old.id:
                self._restart(active)
        pictures = {path.parent.parent.name for path in fetching()}  # e.g. for the file picker
        for job_id in {
            *self._listings,
            *self._naming,
            *(key[0] for key in self._clips),
            *(key[0] for key in self._sources),
            *pictures,
        }:
            job = await self.store.get_job(job_id)
            if job and job.proxy_id == old.id:
                listing, naming = job_id in self._listings, job_id in self._naming
                self._stop_listing(job_id)
                self._stop_naming(job_id)
                if listing:
                    self._list(job)
                if naming:
                    self._name(job)
        self.forget_cache(old)

    def forget_cache(self, proxy: ProxyProfile) -> None:
        """Delete what the tools kept for a profile at its address."""
        shutil.rmtree(self.settings.config_dir / "cache" / "profiles" / cache_key(proxy), True)

    async def remove(self, job_id: str) -> None:
        async with self._as_it_is(job_id) as active:
            if active:
                raise JobError("Cancel the job before removing it")
            job = await self.get_job(job_id)
            self._stop_listing(job_id)
            undone = await self._undone(job_id)
            if not await self.store.delete_job(job_id):
                raise JobError("No such job", 404)
        await self._tidy([(job, undone)])
        await self._forget(job_id)

    async def clear(self) -> list[str]:
        jobs = {job.id: job for job in await self.list_jobs()}
        cleared = [
            j.id for j in jobs.values() if j.status in (COMPLETED, CANCELLED) and not j.hidden
        ]
        undone = {job_id: await self._undone(job_id) for job_id in cleared}
        removed = await self.store.delete_finished()
        await self._tidy([(jobs[j], undone.get(j, [])) for j in removed if j in jobs])
        for job_id in removed:
            await self._forget(job_id)
        return removed

    async def _undone(self, job_id: str) -> list[Item]:
        """A job's listed files that aren't downloaded (chosen or not): those it may have left
        partial files of."""
        return [item for item in await self.store.list_items(job_id) if not item.done]

    async def _tidy(self, removed: list[tuple[Job, list[Item]]]) -> None:
        """After jobs are removed (each with its files not downloaded): what only their tools
        kept for them and holds nothing (curl's empty file) deleted, and the partial files they
        left (``Downloader.leftovers``) held, for a download of the same link to carry on from
        (``_hold``); but not those that another download may use yet: one of the same link with
        the same tool (it resumes them), or one with that file listed and not downloaded, or
        downloading it now."""
        others = await self.list_jobs()  # (those left)
        links = await asyncio.to_thread(lambda: {(j.tool, same_key(j.url)) for j in others})
        doomed: list[tuple[str, str, str]] = []  # (path, tool, link)
        for job, undone in removed:
            try:
                tool = self.registry.get(job.tool)
                await asyncio.to_thread(
                    tool.removed, job.url, job.stats, self.settings.download_dir
                )
                link = await asyncio.to_thread(same_key, job.url)
                if (job.tool, link) in links:
                    continue
                left = await asyncio.to_thread(
                    tool.leftovers, self._on_disk(job), undone, job.stats
                )
            except Exception:  # a tool that's gone, a disk that isn't there: nothing to tidy
                log.debug("tidying up after job %s failed", job.id, exc_info=True)
                continue
            if not left:
                continue
            busy = await self.store.undone_keys(job.tool, list(left))
            for active in self.active.values():
                if active.job.tool == job.tool:
                    busy.update(active.state.stats.get("downloading") or ())
            if kept := [key for key in left if key in busy]:
                log.info(
                    "job %s: partial files of %d kept: another job has them", job.id, len(kept)
                )
            doomed += [
                (path, job.tool, link)
                for key, paths in left.items()
                if key not in busy
                for path in paths
            ]
        if doomed:
            await self._hold(doomed)

    async def _hold(self, doomed: list[tuple[str, str, str]]) -> None:
        """Partial files of removed downloads, ``(path, tool, link)``, held for HOLD: each hidden
        beside where it was, for a download of the same link with the same tool to carry on from
        (``_held_back``). One held before at the same path gives way to it (deleted)."""
        root = self.settings.download_dir

        def hide() -> list[tuple[str, str, str, str]]:
            return [
                (path, hidden, tool, link)
                for path, tool, link in dict.fromkeys(doomed)
                if (hidden := _hide(path, root))
            ]

        async with self._holding:
            held = await asyncio.to_thread(hide)
            before = await self.store.held(path for path, *_ in held)
            await asyncio.to_thread(lambda: [_drop_held(row["hidden"], root) for row in before])
            await self.store.hold(held)
        if held:
            log.info("removed downloads: %d partial file(s) held", len(held))

    async def _held_back(
        self, job: Job, downloader: Downloader, active: _Active
    ) -> list[tuple[str, int, int]]:
        """The partial files held of removed downloads of the job's link with its tool (``_hold``),
        put back where they were for its run, to carry on from (what its tool needs to know of
        them: ``Downloader.adopt``); those with something else there now stay hidden. Each with
        its size and time (in nanoseconds) as it went back."""
        root = self.settings.download_dir
        link = await asyncio.to_thread(same_key, job.url)
        async with self._holding:
            rows = await self.store.held_for(job.tool, link)
            if not rows:
                return []
            went = await asyncio.to_thread(
                lambda: [(row["path"], _unhide(row["hidden"], row["path"], root)) for row in rows]
            )
            back = [(path, *put) for path, put in went if isinstance(put, tuple)]
            for path, size, mtime in back:
                await self.store.held_out(path, size, mtime)
            await self.store.unhold(path for path, put in went if put is True)  # (gone)
        if back:
            paths = [path for path, *_ in back]
            known = downloader.adopt(job.url, job.options, paths, dict(active.state.stats))
            if known:
                active.state.update(**known)
            log.info("job %s: %d partial file(s) of a removed download put back", job.id, len(back))
        return back

    async def _held_again(self, back: list[tuple[str, int, int]]) -> None:
        """Of the held files put back for a run (``_held_back``), each it left as it was: hidden
        again, held as long as it was; the others are the job's own now (carried on from, or
        finished: gone)."""
        if not back:
            return
        root = self.settings.download_dir
        async with self._holding:
            rows = {row["path"]: row for row in await self.store.held(p for p, *_ in back)}

            def hide() -> list[tuple[str, str | None]]:
                return [
                    (path, _hide(path, root, rows[path]["hidden"]))
                    if _as_it_was(path, size, mtime, root)
                    else (path, None)
                    for path, size, mtime in back
                    if path in rows
                ]

            for path, hidden in await asyncio.to_thread(hide):
                if hidden:
                    await self.store.held_in(path, hidden)
                else:
                    await self.store.unhold([path])

    async def purge_held(self) -> None:
        """The partial files held for HOLD, purged. Not while the downloads aren't there
        (their drive isn't mounted, say: they'd seem gone)."""
        root, long_ago = self.settings.download_dir, now(-HOLD)
        if await asyncio.to_thread(_empty, root):
            return
        async with self._holding:
            old = [
                r for r in await self.store.held() if r["size"] is None and r["held_at"] <= long_ago
            ]
            if not old:
                return
            await asyncio.to_thread(lambda: [_drop_held(row["hidden"], root) for row in old])
            await self.store.unhold(row["path"] for row in old)
        log.info("%d partial file(s) held for %d days deleted", len(old), HOLD // 86400)

    async def _purge_held_hourly(self) -> None:
        while True:
            try:
                await self.purge_held()
            except Exception:  # a disk that's gone, say: next time
                log.exception("couldn't delete the partial files held long enough")
            await asyncio.sleep(HOLD_INTERVAL)

    async def sort(
        self, by: str = "status", order: str | None = None, then: dict[str, Any] | None = None
    ) -> dict[str, int]:
        """Order the queue by ``by`` (a SORTS key; "finished": "saved", as it was called before
        3.4), ``order`` "desc" or "asc" (None: the way that one is first done), as
        ``sorting.sort_jobs`` does, those that tie as they were. By tool or by profile, within
        each by ``then`` ({"by", "order"}), else by the sort chosen before (as it was within each
        group, if that was by tool or profile too), else by name. It's the queue's sort now
        (``sorted_by``), which its Sort menu marks; nothing else moves a job: new ones go on
        top."""
        chosen = _sort({"by": by, "order": order})
        if chosen["by"] in GROUPS:
            was = self.sorted_by
            within = then or (was and (was["then"] if was["by"] in GROUPS else was))
            chosen["then"] = _sort(within or {"by": "name"})
        names = {
            DIRECT_ID: DIRECT["name"],
            **{p.id: p.name for p in await self.store.list_proxies()},
        }
        jobs = sort_jobs(
            await self.list_jobs(),
            chosen,
            self._tool_name,
            self._one_file,
            lambda job: names.get(job.proxy_id, job.proxy_id),  # (as its card's badge has it)
        )
        order_of = {job.id: n for n, job in enumerate(jobs, start=1)}
        await self.store.set_positions(order_of)
        self.positions.update(order_of)
        self.sorted_by = chosen
        await self.store.set_setting("sort", json.dumps(chosen))
        self.bus.publish("order", {"positions": order_of})
        self.bus.publish("queue", self.queue_state())
        return order_of

    def _tool_name(self, job: Job) -> str:
        """A job's tool's name, as its card's badge shows it (its id, of a tool not here now)."""
        return tool.name if (tool := self.registry.find(job.tool)) else job.tool

    def _one_file(self, job: Job) -> bool:
        """Whether a job's tool's listing is its one file (curl's), of which its card says
        nothing."""
        return bool((tool := self.registry.find(job.tool)) and tool.one_file)

    async def _remove_orphans(self) -> None:
        """Delete logs, scratch dirs, pictures and clips left behind by jobs that no longer
        exist."""
        known = {job.id for job in await self.store.list_jobs()}
        found = {f.stem for f in self.settings.logs_dir.glob("*.log")}
        found |= {d.name for d in self.settings.jobs_dir.iterdir() if d.is_dir()}
        # (never through a link: a tool could make .dl-ui one, to the user's files, say)
        with contextlib.suppress(OSError):  # none kept yet, or no download folder
            found |= safefs.names(self.settings.previews_dir, self.settings.download_dir)
        found.discard(peeks.FILES)  # (no job's: the Downloads window's, by path)
        for job_id in found - known:
            await self._forget(job_id)

    def _move_kept(self) -> None:
        """Move the pictures and clips that an older dl-ui (before 1.4) kept in /config to the
        downloads, where they're kept now, rather than fetch them again; if it can't, it tries
        next time. Both are folders the tools write: never through a link."""
        jobs, root = self.settings.jobs_dir, self.settings.download_dir
        for old in (*jobs.glob("*/thumbs"), *jobs.glob("*/previews")):
            info = safefs.lstat(old, jobs)
            if info is None or not stat.S_ISDIR(info.st_mode):
                continue
            new = self._previews_dir(old.parent.name) / old.name
            try:
                makedirs(new, root)
                for name in safefs.names(old, jobs):
                    keep = Path(name).suffix in (".webp", ".mp4", ".none")
                    there = keep and safefs.lstat(new / name, root) is not None
                    if keep and not there and (data := safefs.read(old / name, jobs)) is not None:
                        safefs.write(new / name, root, data)
                with safefs.folder(old.parent, jobs) as job:
                    shutil.rmtree(old.name, dir_fd=job)  # and what's left of any cut short
            except OSError as exc:  # e.g. the download folder is missing
                log.warning("couldn't move %s to %s: %s", old, new, exc)

    async def _forget(self, job_id: str) -> None:
        """Stop what a removed job had under way, and delete its log, scratch directory, and
        its files' pictures and clips (never its files)."""
        self._stop_listing(job_id)  # its listing, lookup, pictures and clips
        self._stop_naming(job_id)
        self.positions.pop(job_id, None)
        self._refreshed.pop(job_id, None)
        for kind in (PICTURES, CLIPS):
            self._turns.pop((job_id, kind), None)
        self.on_files(job_id)  # (no longer watched)
        self.bus.publish("job_removed", {"id": job_id})
        await asyncio.to_thread(self._delete, job_id)  # (thousands of pictures, on a NAS)

    def _delete(self, job_id: str) -> None:
        with contextlib.suppress(OSError):
            (self.settings.logs_dir / f"{job_id}.log").unlink()
        shutil.rmtree(self.settings.jobs_dir / job_id, ignore_errors=True)
        root = self.settings.download_dir
        with contextlib.suppress(OSError), safefs.folder(self.settings.previews_dir, root) as kept:
            shutil.rmtree(job_id, dir_fd=kept)  # (never through a link: .dl-ui is the tools' too)
        with contextlib.suppress(OSError):  # the last job's: no trace of them in the downloads
            self.settings.previews_dir.rmdir()

    # --- workers ---------------------------------------------------------------

    def _anonymous_volumes(self) -> list[str]:
        """The folders of dl-ui's (/config, /downloads) that are on anonymous volumes, by
        where they're mounted: Docker made them as nothing was mounted there, so they're
        hard to find and easy to lose (``docker volume prune`` deletes them once the
        container is gone, and ``docker run`` gives a new container new ones)."""
        found = {}
        for path in (self.settings.config_dir, self.settings.download_dir):
            if (mount := anonymous_volume(path)) and mount[0] not in found:
                found[mount[0]] = mount[1]
                log.warning(
                    "%s is on an anonymous volume (%s), as nothing is mounted there: mount "
                    "a folder of yours (or a named volume) there to keep what's in it",
                    mount[0],
                    mount[1],
                )
        return sorted(found)

    def _storage_problem(self) -> str | None:
        """Why downloads can't start right now (or None if they can). The queue
        pauses for it, and resumes by itself once it's solved."""
        target, min_free = self.settings.download_dir, self.settings.min_free_gb
        if not target.is_dir():
            return f"{target} doesn't exist. Is its volume mounted?"
        if not os.access(target, os.W_OK | os.X_OK):
            return (
                f"Can't write to {target}. Check the folder's owner and permissions "
                "(or DOCKER_UID/DOCKER_GID)."
            )
        with contextlib.suppress(OSError):
            if min_free > 0 and shutil.disk_usage(target).free < min_free * 1024**3:
                return f"Less than {min_free:g} GB free in {target}. Free up some space."
            config = self.settings.config_dir
            if shutil.disk_usage(config).free < MIN_CONFIG_FREE:
                return f"Less than 50 MB free in {config} (the database and logs)."
        return None

    async def _dispatch(self) -> None:
        """Start queued jobs as they may: as slots free up, overall and per profile."""
        failures = 0  # in a row: wait longer each time, e.g. while a disk is full
        while not self._stopping:
            try:
                if self.paused and self.pause_reason:  # paused for storage: until it's solved
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._resumed.wait(), STORAGE_CHECK_INTERVAL)
                    if self.paused and self.pause_reason and not self._storage_problem():
                        await self.resume_queue()
                elif self.paused:
                    await self._resumed.wait()
                elif problem := self._storage_problem():
                    await self._hold_for_storage(problem)
                elif job := await self._next_job():
                    if self._stopping:  # shutdown began while claiming: put it back
                        job.status, job.started_at = QUEUED, None
                        await self.store.save_job(job)
                        break
                    self._start(job)
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("dispatcher error")
                failures += 1
                await asyncio.sleep(min(2**failures, 60))

    def _start(self, job: Job) -> None:
        """Run a claimed job in the background: from how far it was, until its tool says."""
        stats = _kept(job.stats)
        if grab := job.stats.get(GRAB):  # (kept till they're done: through a restart, say)
            stats[GRAB] = grab
        state = JobState(title=job.title, progress=job.progress, stats=stats)
        self.active[job.id] = _Active(
            job,
            state,
            retrying=bool(job.stats.get(RETRY_FILES)),
            grab=set(grab) if grab else None,
            first=set(job.stats.get(FIRST) or ()),  # (resumed as it waited for them: first)
        )
        task = asyncio.create_task(self._run(job), name=f"dlui-job-{job.id}")
        self._running.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task) -> None:
        self._running.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            log.error("running a job failed", exc_info=exc)

    def _full(self) -> list[str]:
        """The proxy profiles that run as many downloads as they may."""
        running = Counter(active.job.proxy_id for active in self.active.values())
        limits = self.profile_max_active
        return [p for p, n in running.items() if p in limits and n >= limits[p]]

    async def _claim(self) -> Job | None:
        """Claim the next job that is due, if a slot is free for it: overall and on its
        profile (and that its profile's MEGA quota lets go); not one whose run isn't over. The
        dispatcher starts it before anything else goes on (nothing it awaits comes between):
        another tool taking its link over meanwhile (_fall_back) finds it running, as it is."""
        if not self._free():
            return None
        async with self._claiming:
            return await self.store.claim_next(self._full(), self._held(), tuple(self.active))

    def _free(self) -> bool:
        return len(self.active) < self.max_active

    async def _next_job(self) -> Job | None:
        """Claim the next job that may start, or wait until one may."""
        if job := await self._claim():
            return job
        self._wakeup.clear()
        # Check again after clearing: a job (or stop()) may have arrived meanwhile.
        if (job := await self._claim()) or self._stopping:
            return job
        timeout = None
        if self._free():  # (when a retry is due, or a profile's MEGA quota ends)
            due = await self.store.next_retry(self._full(), self._held())
            if dues := [d for d in (due, *self._held_profiles().values()) if d]:
                timeout = (datetime.fromisoformat(min(dues)) - datetime.now(UTC)).total_seconds()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wakeup.wait(), timeout and max(timeout, 1))
        return None

    async def _profile(
        self, job: Job
    ) -> tuple[ProxyProfile | None, Path, frozenset[tuple[str, int]] | sandbox.Direct]:
        """The job's proxy profile (None: Direct), never another, at its proxy's address; the
        tools' cache for it; and where its tools may connect (``sandbox.pinned``: Direct, its
        link's host too, if it's a local one)."""
        proxy = None
        if job.proxy_id != DIRECT_ID and not (proxy := await self.store.get_proxy(job.proxy_id)):
            raise JobError(f"Proxy profile {job.proxy_id!r} no longer exists")
        cache = self.settings.config_dir / "cache" / "profiles" / cache_key(proxy)
        cache.mkdir(parents=True, exist_ok=True)
        proxy, reach = await sandbox.pinned(proxy, job.url)
        return proxy, cache, reach

    def _cookies(self, job: Job, cache: Path) -> Path | None:
        """The job's cookies file, as its profile's own copy: the tools add the cookies a
        site sets to it, which must not reach the site through another profile. A new
        version of the file starts the copies over."""
        if not job.cookies:
            return None
        source = self.settings.cookies_dir / job.cookies
        if not source.is_file():
            raise JobError(f"Cookies file {job.cookies!r} not found")
        copy, seen = cache / "cookies" / job.cookies, cache / "cookies" / f"{job.cookies}.from"
        version = f"{source.stat().st_mtime_ns} {source.stat().st_size}"
        # The cache is the tools' to write: never through a link they could have made there
        try:
            copied = safefs.read(seen, cache, 100)
        except OSError:  # (not the version it was copied from: as if there were none)
            copied = None
        if not (safefs.exists(copy, cache) and copied == version.encode()):
            safefs.makedirs(copy.parent, cache, own=True)
            safefs.write(copy, cache, source.read_bytes())
            safefs.write(seen, cache, version)
        return copy

    def _previews_dir(self, job_id: str) -> Path:
        """Where a job's files' pictures (``thumbs``) and clips (``previews``) are kept."""
        return self.settings.previews_dir / job_id

    async def _context(self, job: Job) -> tuple[Downloader, RunContext]:
        if job.tool not in self.registry:
            raise JobError(f"Unknown tool {job.tool!r}")
        proxy, cache, reach = await self._profile(job)
        cookies = self._cookies(job, cache)
        job_dir = self.settings.jobs_dir / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        ctx = RunContext(
            url=job.url,
            download_dir=self.settings.download_dir,
            config_dir=self.settings.config_dir,
            job_dir=job_dir,
            proxy=proxy,
            cookies=cookies,
            user_agent=user_agent(job.agent),
            cache_dir=cache,
            ffmpeg=folder(),
            files=list(job.files),
            reach=reach,
            tool=job.tool,
            lookups=self.lookups_of(job.proxy_id),
        )
        return self.registry.get(job.tool), ctx

    def _on_disk(self, job: Job) -> RunContext:
        """A context to find a job's downloaded files with, on disk: nothing is fetched (no
        proxy, which may be gone)."""
        return RunContext(
            url=job.url,
            download_dir=self.settings.download_dir,
            config_dir=self.settings.config_dir,
            job_dir=self.settings.jobs_dir / job.id,
            proxy=None,
            files=list(job.files),
        )

    def _env(self, ctx: RunContext) -> dict[str, str]:
        """The tools' environment: their proxy in every proxy variable, for whatever falls
        back to them (none for Direct), dl-ui's FFmpeg first, and what the tool's own runs
        get (``Downloader.environment``)."""
        proxied = ctx.proxy and ctx.proxy.id != DIRECT_ID
        env = scrubbed_env(dict(os.environ), ctx.proxy.url if proxied else None)
        if ctx.ffmpeg:
            env["PATH"] = f"{ctx.ffmpeg}{os.pathsep}{env.get('PATH', '')}"
        (tmp := ctx.job_dir / "tmp").mkdir(exist_ok=True)
        env["TMPDIR"] = str(tmp)  # its own: the only one its jail writes to
        # Deno's (yt-dlp's, for YouTube) and XDG caches, the profile's: what one job leaves
        # there never reaches a job of another profile
        cache = ctx.cache_dir or ctx.job_dir
        env["XDG_CACHE_HOME"] = str(cache)
        env["DENO_DIR"] = str(cache / "deno")
        if ctx.tool in self.registry:
            env.update(self.registry.get(ctx.tool).environment(ctx))
        return env

    async def _run(self, job: Job) -> None:
        active = self.active[job.id]
        self._stop_ahead(job.id)  # pictures and clips ahead of time: not while it downloads
        if self._probes(job):  # (its run asks its link's site itself: _download)
            self._stop_naming(job.id)
        if job.listing and job.listing["state"] == "ready" and not job.listing.get("looked_up"):
            self._list(job)  # its sizes, before paused jobs' (unless they're being found)
        self._apply_state(job, active)  # how far it is already, e.g. with its chosen files
        self.bus.publish("job", self.job_api(job))
        self.bus.publish("queue", self.queue_state())
        returncode, downloader, ctx = None, None, None
        try:
            try:
                downloader, ctx = await self._context(job)
                if (outcome := await self._saved_before(job, active, downloader)) is None:
                    back = await self._held_back(job, downloader, active)
                    try:
                        outcome, returncode = await self._download(job, active, downloader, ctx)
                    finally:
                        await self._held_again(back)  # (those it didn't carry on from)
            except UserError as exc:  # e.g. the tool isn't installed
                outcome = Outcome(ok=False, error=str(exc), permanent=True)
            except sqlite3.OperationalError as exc:  # e.g. a full disk: try again later
                outcome = Outcome(ok=False, error=f"Couldn't save to the database: {exc}")
            except Exception as exc:
                log.exception("job %s crashed", job.id)
                outcome = Outcome(ok=False, error=f"Internal error: {exc}", permanent=True)
            # Its run is over: till how it ended is saved, it's still running, as far as anything
            # asked of it goes (a cancel, a pause, its removal: they wait for it, _settled).
            active.finishing = True
            self._apply_state(job, active)
            job.exit_code, job.error = returncode, None
            if active.paused:
                job.status = PAUSED
                job.stats.pop(GRAB, None)
                if not active.quiet:
                    self._list(job)
            elif active.user_cancelled or active.held or self._stopping:
                # Jobs held with the queue (by hand, or for storage) run again once it resumes, and
                # jobs interrupted by a shutdown on the next start (those for files asked for now,
                # for those).
                job.status = CANCELLED if active.user_cancelled else QUEUED
                if job.status == QUEUED:
                    job.attempts = max(job.attempts - 1, 0)  # not a failed try
                else:
                    job.stats.pop(GRAB, None)
            elif outcome.again:  # another tool took its link over: with that, at once
                job.status, job.attempts = QUEUED, max(job.attempts - 1, 0)
            elif active.grab is not None and (late := await self._late(job, active)):
                job.status, job.stats[GRAB] = QUEUED, sorted(late)  # (asked for as it ended)
                job.attempts = max(job.attempts - 1, 0)  # not a failed try
            elif active.grab is not None:  # its files asked for now, got (or failed): paused again
                job.status, job.error = PAUSED, None if outcome.ok else outcome.error
                job.stats.pop(GRAB, None)
                self._list(job)
            elif outcome.ok or (
                active.retrying
                and downloader
                and ctx
                and await self._failed_again(job, active, downloader, ctx, outcome.error)
            ):
                job.stats.pop("cursor", None)  # (its files that failed: tried from the start)
                job.stats["saved"] = await asyncio.to_thread(
                    _saved, job, self.settings.download_dir
                )
                if downloader and ctx:
                    await self._retry_failed(job, downloader, ctx)
                if downloader and downloader.remembers_saved:
                    await self._note_saved(job)
                # Completed once its files that failed are counted and their retry set: never,
                # as it's asked about meanwhile, without them. Any of them failed (not for
                # good): failed, till they're in (_failed_files).
                if job.stats.get("files_failed"):
                    job.status = FAILED
                else:
                    job.status, job.progress = COMPLETED, 100.0
            elif not outcome.permanent and (until := _waiting(job)):  # (its site said when)
                job.status, job.error, job.retry_at = QUEUED, outcome.error, until
                job.attempts = max(job.attempts - 1, 0)  # not a failed try
            elif not outcome.permanent and job.attempts <= len(RETRY_DELAYS):
                job.status, job.error = QUEUED, outcome.error
                job.retry_at = now(RETRY_DELAYS[job.attempts - 1])
            else:
                job.status, job.error = FAILED, outcome.error or "Failed"  # (its own: why)
            if returncode is None and job.error:  # (no run of its tool ended saying why: its
                await asyncio.to_thread(self._log_ended, job.id, job.error)  # log does)
            if downloader and downloader.quota and (until := job.stats.get(WAIT_UNTIL)):
                await self.note_quota(job.proxy_id, until)  # (its profile's other MEGA jobs wait)
            job.finished_at = None if job.status in (QUEUED, PAUSED) else now()
            if job.status in FINISHED and job.id in self._looking_up:  # the rest: when shown
                self._stop_listing(job.id, clips=False)
            await self._save_firmly(job)
        finally:
            del self.active[job.id]
            active.settled.set()
        self.bus.publish("queue", self.queue_state())
        self._wakeup.set()  # a slot is free, and a retry may be due sooner

    async def _saved_before(
        self, job: Job, active: _Active, downloader: Downloader
    ) -> Outcome | None:
        """A job (none of its runs saved a file, nor has one under way) whose tool knows no
        file it saved before (``Downloader.remembers_saved``: curl), of a link it saved a file
        of, still there as it was: done, with that file, nothing fetched. None otherwise (and the
        note forgotten, if the file has gone or changed)."""
        own = job.files or job.stats.get("output") or job.stats.get("partial")
        if not downloader.remembers_saved or own:
            return None
        link = await asyncio.to_thread(same_key, job.url)
        if not (saved := await self.store.saved(job.tool, link)):
            return None
        path, root = saved["path"], self.settings.download_dir
        if not await asyncio.to_thread(_as_it_was, path, saved["size"], saved["mtime"], root):
            await self.store.forget_saved(job.tool, link)
            return None
        active.state.add_file(path)
        active.state.set_title(os.path.basename(path))
        active.state.update(**downloader.saved_stats(path))
        note = f"{path}: saved from this link before, as it is now: nothing fetched"
        await asyncio.to_thread(self._log_line, job.id, note)
        return Outcome(ok=True)

    async def _note_saved(self, job: Job) -> None:
        """The file a completed job saved (its last), noted for its link, as it is now: a download
        of the link has it already while it's still so (``_saved_before``)."""
        if not job.files:
            return
        path, root = job.files[-1], self.settings.download_dir
        try:
            info = await asyncio.to_thread(safefs.lstat, Path(path), root, safefs.LINKS)
        except (OSError, ValueError):  # (gone meanwhile, or out of the downloads)
            return
        if info is not None and stat.S_ISREG(info.st_mode):
            link = await asyncio.to_thread(same_key, job.url)
            await self.store.note_saved(job.tool, link, path, info.st_size, info.st_mtime_ns)

    async def _download(
        self, job: Job, active: _Active, downloader: Downloader, ctx: RunContext
    ) -> tuple[Outcome, int | None]:
        """Run the tool for the chosen files: again with a new choice, a file asked for
        first, or files chosen while it ran."""
        tried: set[int] = set()  # files of runs that ended by themselves
        returncode = None
        if self._probes(job) and (outcome := await self._ask_first(job, active, downloader)):
            return outcome, returncode
        if outcome := await self._listed_first(job, active, downloader):
            return outcome, returncode
        self._stop_naming(job.id)  # (the tool reports the title from now on)
        while True:
            ctx.proxy, ctx.cache_dir, ctx.reach = await self._profile(job)  # as it is now
            ctx.cookies = self._cookies(job, ctx.cache_dir)
            ctx.selection = await self._batch(job, active, tried)
            if ctx.selection is None:  # (a selection is without them already)
                ctx.skip = frozenset(_keys(active.slow_out | (active.slow - active.slow_tried)))
            else:
                ctx.skip = frozenset()
            ctx.last = _kept(active.state.stats)  # what the last run found out
            active.state.stats.pop("cursor", None)  # (this run's alone: then where it stops)
            if ctx.selection == []:  # all chosen files are downloaded (or too slow again)
                return self._slow_outcome(active, downloader, ctx, Outcome(ok=True)), returncode
            active.batch = None if ctx.selection is None else {i.idx for i in ctx.selection}
            active.grabbed |= active.batch or set()
            active.can_skip = ctx.selection is not None or downloader.skips
            try:
                outcome, returncode = await self._execute(job, active, downloader, ctx)
            finally:
                await asyncio.to_thread(downloader.prune_failed, ctx)  # (downloaded now)
                active.done = await self._mark(job, downloader, ctx, active.recorded)
                if gone := downloader.gone_keys(ctx):
                    active.state.update(files_gone=len(gone))
                failed = downloader.failed_keys(ctx)
                if failed or "files_failed" in active.state.stats:
                    active.state.update(files_failed=len(failed))
            stopped = active.paused or active.held or active.user_cancelled or self._stopping
            if active.restart and not stopped:
                active.restart = False
                active.cancel.clear()
            elif outcome.ok and active.batch is not None and not active.cancel.is_set():
                tried |= active.batch
            elif outcome.ok and not active.cancel.is_set() and active.slow - active.slow_tried:
                active.slow_tried |= active.slow  # the rest are in: those too slow, once more
            else:
                return self._slow_outcome(active, downloader, ctx, outcome), returncode

    async def _ask_first(self, job: Job, active: _Active, downloader: Downloader) -> Outcome | None:
        """A run's link, Auto's pick on a hunch, its site not asked yet what it is: asked now
        (``_ask_site``). None once it has been (or it didn't say: downloaded as it is); else how
        the run ends: another tool took it over (it runs again, with that), none can, or it was
        stopped meanwhile (paused, say), its question with it. Its run to go on another way (its
        profile goes to another proxy, say), it's asked again, so."""
        active.state.update(stage="asking its site what it is")
        self._show(job, active)
        try:
            while True:
                asking = asyncio.create_task(self._ask_site(job, downloader))
                stop = asyncio.create_task(active.cancel.wait())
                try:
                    await asyncio.wait((asking, stop), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in (asking, stop):
                        task.cancel()  # (the question's curl with it)
                    await asyncio.gather(asking, stop, return_exceptions=True)
                if not asking.cancelled():
                    break
                if self._stops(active):
                    return Outcome(ok=False)  # (before its tool ran: how it ends is _run's to say)
        finally:
            active.state.update(stage=None)
            self._show(job, active)
        try:
            other = asking.result()
        except Unsuited as exc:  # (and none can take it over)
            return Outcome(ok=False, error=str(exc), permanent=True)
        except Exception:  # (unasked, it's downloaded as it is)
            log.warning("asking the site of job %s's link failed", job.id, exc_info=True)
            return None
        return Outcome(ok=False, again=True) if other else None

    async def _listed_first(
        self, job: Job, active: _Active, downloader: Downloader
    ) -> Outcome | None:
        """A job's files listed before its tool runs, now if they weren't (its title with them,
        and its picker's list), their sizes looked up meanwhile, as it runs. None once they are
        (or there's nothing to list: curl's one file); or if they couldn't be, where its tool
        downloads all of a link's files anyway (gallery-dl, yt-dlp): it does so. Else how its
        run ends: stopped meanwhile; or its tool downloads only the files it's named (a MEGA
        collection's, an open directory's), and they couldn't be listed: tried again later,
        unless that won't help; or another tool took its link over: it runs again, with that."""
        if not downloader.can_list or downloader.one_file:  # (curl's: its file, once saved)
            return None
        if not (job.listing and job.listing["state"] == "ready"):
            self._list(job)  # (unless under way: since it was added, say)
        again = self._links_old(job) and any(  # (the links it downloads from: as they're now)
            map(downloader.downloads_listed, await self.store.list_items(job.id, pending=True))
        )
        if again:
            log.info("job %s: its files listed again before it runs, for their links", job.id)
            self._stop_listing(job.id, clips=False)
            self._refresh(job)

        def listing() -> bool:
            return job.id in self._listing_files or (again and job.id in self._refreshing)

        if listing():
            active.state.update(stage=LISTING_FIRST)
            self._show(job, active)
            try:  # (as its listing goes, or it's stopped: either one, now and then)
                while listing() and not self._stops(active):  # noqa: ASYNC110
                    await asyncio.sleep(0.2)
            finally:
                active.state.update(stage=None)
                self._show(job, active)
        if (saved := await self.store.get_job(job.id)) and saved.listing != job.listing:
            job.listing = saved.listing  # (listed as the run was claimed: its copy's older)
        if self._stops(active):  # (before its tool ran: how it ends is _run's to say)
            return Outcome(ok=False)
        if job.tool != downloader.id:  # (Auto's next pick, its link not this tool's kind)
            return Outcome(ok=False, again=True)
        if job.listing and job.listing["state"] == "ready":
            return None
        if not downloader.lists_first(job.url):
            return None  # (all of its link's files, as they come: unlisted)
        why = (job.listing or {}).get("error") or "Its files weren't listed"
        return Outcome(ok=False, error=why, permanent=downloader.is_permanent(why))

    def _show(self, job: Job, active: _Active) -> None:
        """A run's state, shown as it is now: before its tool runs, nothing else shows it."""
        self._apply_state(job, active)
        self.bus.publish("job", self.job_api(job))

    def _stops(self, active: _Active) -> bool:
        """Whether a run whose tool hasn't started yet is to end (paused, cancelled, held, or
        dl-ui stopping). Not for a new choice of files alone: its tool gets that as it starts."""
        stopped = active.paused or active.held or active.user_cancelled or self._stopping
        if active.cancel.is_set() and active.restart and not stopped:
            active.restart = False
            active.cancel.clear()
        return active.cancel.is_set()

    async def _late(self, job: Job, active: _Active) -> set[int]:
        """Of a paused job's files asked for now, those asked for as its run ended, too late for
        its tool: still to be downloaded."""
        late = (active.grab or set()) - active.grabbed
        return {i.idx for i in await self.store.list_items(job.id, pending=True) if i.idx in late}

    async def _batch(self, job: Job, active: _Active, tried: set[int]) -> list[Item] | None:
        """The files for the tool's next run, in order; None: everything (no listing; or one
        under way, or cut short, with all of the files found so far chosen: the rest are too)."""
        listed = job.listing and job.listing["state"] == "ready"
        if active.grab is None and not listed and await self.store.all_chosen(job.id):
            return None
        pending = await self.store.list_items(job.id, pending=True)
        if active.grab is not None:  # (a paused job's files asked for now: those alone)
            pending = [i for i in pending if i.idx in active.grab]
        keys = {item.key for item in pending}  # (a file no longer chosen doesn't count: _overall)
        active.partly = {of: size for of, size in active.partly.items() if keys.intersection(of)}
        # Files asked for first, those among them (in their order), at once: asked for as they
        # were read, the others wait.
        if first := [i for i in pending if i.idx in active.first]:
            active.first -= {i.idx for i in first}
            return first
        # Those too slow: once the rest are in, tried again (those too slow again, failed: not)
        out, slow = _keys(active.slow_out), _keys(active.slow)
        rest = [i for i in pending if i.idx not in tried and i.key not in out]
        return [i for i in rest if i.key not in slow] or rest

    async def _save_firmly(self, job: Job) -> None:
        """Save how a run ended. A full disk only delays it: the job can't be left
        looking as if it were still running."""
        delay = 1
        while True:
            try:
                return await self._save(job)
            except sqlite3.OperationalError as exc:
                log.warning("saving job %s failed (%s); trying again in %ss", job.id, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    @staticmethod
    def _slow_outcome(
        active: _Active, downloader: Downloader, ctx: RunContext, outcome: Outcome
    ) -> Outcome:
        """How a run ended, a file too slow again aside: failed, it's a file that failed (tried
        again by itself), unless the job has no other files, then the job failed."""
        if outcome.ok and active.slow_out and not (active.done or downloader.done_keys(ctx)):
            return Outcome(ok=False, error=TOO_SLOW)
        return outcome

    @staticmethod
    def _trickling(active: _Active) -> tuple[str, ...] | None:
        """The keys of the file a run is on, if it has had it for TRICKLE_TIME at under
        TRICKLE_RATE: too slow. Not as it does anything else (yt-dlp's post-processing, a
        wait), with a speed limit near that, where its bytes aren't known, or none came yet (a
        silent connection: the tools' own timeouts), nor where leaving it out can't be done."""
        stats = active.state.stats
        keys, got = tuple(stats.get("downloading") or ()), stats.get("file_bytes")
        held = active.limit is not None and active.limit < 2 * TRICKLE_RATE
        if not (keys and got is not None and active.can_skip) or held:
            active.watch = None
            return None
        if stats.get("stage") not in (None, "downloading"):  # (None: no step of its own)
            active.watch = None
            return None
        at = time.monotonic()
        if active.watch is None or active.watch[0] != keys or got < active.watch[2]:
            active.watch = keys, at, got  # (another file, or it started over)
            return None
        _, since, before = active.watch
        if at - since < TRICKLE_TIME:
            return None
        active.watch = keys, at, got
        return keys if got and (got - before) / (at - since) < TRICKLE_RATE else None

    def _too_slow(
        self, active: _Active, downloader: Downloader, ctx: RunContext, keys: tuple[str, ...]
    ) -> str:
        """Skip a file too slow for now: the run starts again without it (keeping what it has),
        and once the rest are in, it's tried again. Too slow again, it failed: tried again by
        itself later (a completed job's files that failed). What became of it, for the log."""
        self._restart(active)
        if keys not in active.slow:
            active.slow.add(keys)
            return "skipped for now, to try again once the rest are in"
        key = next((item.key for item in ctx.selection or () if item.key in keys), keys[0])
        downloader.note_failed(active.state, ctx, key, TOO_SLOW)
        active.slow_out.add(keys)
        return "too slow again: it failed, to try again later"

    async def _failed_left(
        self, job: Job, downloader: Downloader, ctx: RunContext
    ) -> dict[str, tuple[int, str]]:
        """A job's files that failed (not for good) and are still to download, a listed job's
        chosen ones: each with how many runs it failed in, and why."""
        failed = await asyncio.to_thread(downloader.failed_keys, ctx)
        if failed and job.listing and job.listing["state"] == "ready":
            chosen = {item.key for item in await self.store.list_items(job.id, pending=True)}
            failed = {key: record for key, record in failed.items() if key in chosen}
        return failed

    async def _failed_again(
        self,
        job: Job,
        active: _Active,
        downloader: Downloader,
        ctx: RunContext,
        error: str | None,
    ) -> bool:
        """Whether a run for a job's files that failed, which ended badly (its site's error,
        say), was for those alone: then each of them failed again (once more, those this run
        didn't see fail), and the job is as it was (failed, for them)."""
        if not (left := await self._failed_left(job, downloader, ctx)):
            return False
        if job.listing and job.listing["state"] == "ready":
            pending = await self.store.list_items(job.id, pending=True)
            if any(item.key not in left for item in pending):
                return False  # (others chosen since: a run of its own, which failed)
        for key in left.keys() - active.state.failed_files.keys():
            downloader.note_failed(active.state, ctx, key, error or "Failed")
        await self._mark(job, downloader, ctx, active.recorded)
        return True

    async def _retry_failed(self, job: Job, downloader: Downloader, ctx: RunContext) -> None:
        """A job's files that failed, as its run ended well but for them: tried again by
        themselves after 1, 5 and 30 min (by how many runs they failed in, the fewest), then
        only by hand; or when their site said (MEGA's transfer quota, used up), however
        often."""
        job.stats.pop(RETRY_FILES, None)
        if job.listing and job.listing["state"] == "ready":  # (never left out, unsaid)
            failed = await asyncio.to_thread(downloader.failed_keys, ctx)
            pending = await self.store.list_items(job.id, pending=True)
            if missed := [item for item in pending if item.key not in failed]:
                state = JobState()
                for item in missed:
                    downloader.note_failed(state, ctx, item.key, NOT_DOWNLOADED)
                failed = downloader.failed_keys(ctx)
                await self.store.mark_failed(job.id, {key: why for key, (_, why) in failed.items()})
                counts = await self.store.item_counts(job.id)
                job.listing |= counts  # (as below)
        left = await self._failed_left(job, downloader, ctx)
        if left or "files_failed" in job.stats:
            job.stats["files_failed"] = len(left)
        if left and (until := _waiting(job)):
            job.retry_at = until
            job.stats[RETRY_FILES] = True
        elif left and (tries := min(tries for tries, _ in left.values())) <= len(RETRY_DELAYS):
            job.retry_at = now(RETRY_DELAYS[max(tries, 1) - 1])
            job.stats[RETRY_FILES] = True

    async def _mark(
        self, job: Job, downloader: Downloader, ctx: RunContext, recorded: set[str]
    ) -> set[str]:
        """Mark the listed files that are downloaded, with their sizes on disk, and those
        that are gone. Return the keys of the downloaded ones. ``recorded``: those its tool
        said were before this run."""
        if not (job.listing and job.listing["state"] == "ready"):
            return set()
        done, moved = downloader.done_keys(ctx), set()
        # Of those not marked yet, those on disk: a file deleted (or moved) since its tool
        # got it isn't downloaded anymore, so that it can be chosen again (and one that a
        # download archive skipped isn't either). But one this run saved is, wherever it is
        # now: moved by the tool's own post-processing (--exec), and never looked for again.
        if _finds_files(downloader) and (fresh := await self.store.not_done(job.id, done)):
            paths = await asyncio.to_thread(downloader.paths, ctx, fresh)
            on_disk = {key for key, path in paths.items() if _in(path, ctx.download_dir)}
            missing = {item.key for item in fresh if item.key not in on_disk}
            moved = missing - recorded
            done -= missing - moved
        if new := await self.store.mark_done(job.id, done, moved):
            self.on_files(job.id)  # (where they are: to be watched)
            sizes, names = downloader.sizes(ctx, new), downloader.names(ctx, new)
            await self.store.update_items(
                job.id,
                {
                    item.idx: {"size": sizes.get(item.key), "name": names.get(item.key)}
                    for item in new
                    if item.key in sizes or item.key in names
                },
            )
        await self.store.mark_gone(job.id, downloader.gone_keys(ctx))
        failed = downloader.failed_keys(ctx)
        await self.store.mark_failed(job.id, {key: why for key, (_, why) in failed.items()})
        # Counted first, then added to the listing as it is then: ``|= await`` would take it as
        # it was before, and drop what was added meanwhile (its sizes, all looked up, say).
        counts = await self.store.item_counts(job.id)
        job.listing |= counts
        return done

    def _list(self, job: Job) -> None:
        """In the background (a running job's first): list its files, then look up what the
        listing lacked (sizes), then fetch pictures and clips ahead of time; each stage that
        isn't done already, unless they're under way."""
        tool = self.registry.find(job.tool)
        listed = bool(job.listing and job.listing["state"] == "ready")
        if not tool or not tool.can_list or job.id in self._listings:
            return
        if tool.one_file and not job.files:  # (its file, once a run has saved it)
            return
        if not listed:
            job.listing = {"state": "listing"}
            self._in_line.add(job.id)  # until its turn
            self._listing_files.add(job.id)  # until they're listed (or that ends otherwise)
        looked_up = bool(listed and job.listing.get("looked_up"))
        listing = self._listing(job.id, tool, listed, looked_up, profile=job.proxy_id)
        _track(self._listings, job.id, listing)

    def _refresh(self, job: Job, background: bool = False) -> None:
        """List a listed job's files again, adding new ones, then look up their sizes; in the
        ``background``, after everything else. Its listing stays as it is meanwhile."""
        tool = self.registry.find(job.tool)
        if not tool or not tool.can_list or job.id in self._listings:
            return
        self._refreshing.add(job.id)
        listing = self._listing(
            job.id, tool, False, refresh=True, background=background, profile=job.proxy_id
        )
        _track(self._listings, job.id, listing)
        self.bus.publish("job", self.job_api(job))

    async def _refresh_due(self) -> None:
        """Now and then, list again the files of jobs that look for new files, each listed
        longer ago than its own ``refresh_hours`` (but cancelled ones), the longest ago first, a
        few at a time, after everything else. One whose listing failed waits as long again,
        from then: its site isn't asked every minute."""
        while True:
            await asyncio.sleep(REFRESH_CHECK)
            if len(self._refreshing) >= REFRESHES:
                continue
            try:
                jobs = [job for job in await self.list_jobs() if self._due(job)]
            except Exception:  # e.g. the database, for now
                log.exception("looking for jobs to list again failed")
                continue
            jobs.sort(key=lambda job: job.listing.get("listed_at", ""))
            for job in jobs[: REFRESHES - len(self._refreshing)]:
                log.info("job %s: listing its files again", job.id)
                self._refresh(job, background=True)

    def _due(self, job: Job) -> bool:
        """Whether a job that looks for new files is due to be listed again: listed (or tried, in
        vain) longer ago than its ``refresh_hours`` (a year at most: an older dl-ui took more),
        but a cancelled one, or one being listed."""
        hours = min(job.refresh_hours, MAX_REFRESH_HOURS)
        return (
            hours > 0
            and job.status != CANCELLED
            and bool(job.listing)
            and job.listing["state"] == "ready"
            and job.listing.get("listed_at", "") < now(-hours * 3600)
            and self._refreshed.get(job.id, 0) < time.time() - hours * 3600
            and job.id not in self._listings
        )

    def _name(self, job: Job) -> None:
        """Find the title of a job that waits (in the queue, paused, or its run for its files),
        unless it has one, where its tool looks one up quickly (``quick_title``): it reports one
        only once it runs, and its list of files (which names it too) can take long. One whose
        tool Auto picked on a hunch that asks its link's site what it is (curl, for a file),
        waiting or paused, asks first (``_probe``)."""
        tool = self.registry.find(job.tool)
        if not tool or job.id in self._naming:
            return
        if self._probes(job):
            _track(self._naming, job.id, self._probe(job.id, tool))
        elif not job.title and tool.quick_title:  # (else its listing names it, as soon)
            _track(self._naming, job.id, self._find_title(job.id, tool))

    def _probes(self, job: Job) -> bool:
        """Whether a job's tool is Auto's pick on a hunch that its link's site is asked about
        before it's downloaded (``Downloader.probes``), and that hasn't been yet."""
        return (
            bool(job.fallback)
            and (tool := self.registry.find(job.tool)) is not None
            and tool.probes
        )

    async def _probe(self, job_id: str, downloader: Downloader) -> None:
        """Ask the site of a waiting (or paused) job's link that Auto gave its tool on a hunch
        what it is (``_ask_site``); a tool that takes it over goes on with it (``_go_on``). Where
        the site didn't say, its run asks."""
        stop = functools.partial(self._stop_naming, job_id)
        me = asyncio.current_task()
        with self._doing(job_id, TITLE, "Asking its site what it is", stop) as task:
            async with self._naming_slots:
                task.began = time.time()
                try:
                    job = await self.get_job(job_id)
                    if job.status not in (QUEUED, PAUSED) or not self._probes(job):
                        return
                    other = await self._ask_site(job, downloader)
                except Exception as exc:  # e.g. removed meanwhile: its run asks, if it runs
                    if not isinstance(exc, UserError):
                        log.exception("asking the site of job %s's link failed", job_id)
                    return
        if other:
            if self._naming.get(job_id) is me:
                del self._naming[job_id]  # (its title's to be found with the new tool: _go_on)
            with contextlib.suppress(JobError):
                self._go_on(await self.get_job(job_id))

    async def _ask_site(self, job: Job, downloader: Downloader) -> Downloader | None:
        """Ask the site of a job's link that Auto gave its tool on a hunch what it is
        (``Downloader.probe``). Its tool's kind: it's no hunch anymore, and its title is what
        the site names it (unless one was given). Not: Auto's next pick takes it over
        (``_fall_back``), and that tool is returned; ``Unsuited`` where it can't (another
        download has the link with it). Where the site didn't say, it's asked again as the job
        runs."""
        _, ctx = await self._context(job)
        held: list[_Logged] = []
        said = None
        try:
            found = await downloader.probe(
                job.url,
                job.options,
                ctx,
                lambda argv: self._capture(
                    job.id, argv, ctx, "asking its site what it is", held=held
                ),
            )
        except Unsuited as exc:
            if other := await self._fall_back(job.id, downloader, str(exc), exc.kind):
                said = f"{exc}: {other.name} takes it over"
                return other
            if (now := await self.get_job(job.id)).tool != downloader.id:  # (taken over meanwhile)
                return self.registry.find(now.tool)
            said = f"{exc}; another download of the link has the tool that would take it over"
            raise Unsuited(said) from None
        else:
            if found:
                said = f"A file: {found.name}" if found.name else "A file"
        finally:
            self._write_log(job.id, held, said)
        if found is None:
            return None
        job = await self.get_job(job.id)  # (as it is now)
        if job.tool != downloader.id:
            return None
        if found.name and not job.options.get("filename"):
            await self._set_title(job.id, found.name)
        await self.store.set_fallback(job.id, None)  # (that alone: it may be paused meanwhile)
        job = await self.get_job(job.id)
        job.fallback = None  # (a running one's own)
        self.bus.publish("job", self.job_api(job))
        return None

    async def _find_title(self, job_id: str, downloader: Downloader) -> None:
        stop = functools.partial(self._stop_naming, job_id)
        with self._doing(job_id, TITLE, "Finding its title", stop) as task:
            async with self._naming_slots:
                task.began = time.time()
                try:
                    job = await self.get_job(job_id)
                    waits = job.status in (QUEUED, PAUSED) or job_id in self.active  # (files)
                    if not waits or job.title:
                        return
                    _, ctx = await self._context(job)
                    held: list[_Logged] = []  # (written with what it found)
                    title = None
                    try:
                        title = await downloader.find_title(
                            job.url,
                            job.options,
                            ctx,
                            lambda argv: self._capture(
                                job_id, argv, ctx, "finding the title", shown=True, held=held
                            ),
                        )
                    finally:
                        self._write_log(job_id, held, f"title: {title}" if title else None)
                    job = await self.get_job(job_id)
                except Exception as exc:  # e.g. the site refused: the run will say why
                    if not isinstance(exc, UserError):
                        log.exception("finding the title of job %s failed", job_id)
                    return
        if title and not job.title:
            await self._set_title(job_id, title, publish=True)

    def _stop_naming(self, job_id: str) -> None:
        if task := self._naming.pop(job_id, None):
            task.cancel()

    def _stop_listing(self, job_id: str, clips: bool = True) -> None:
        """Stop a job's listing, lookup or pictures and clips ahead of time (none more are
        fetched; those under way finish); and with ``clips``, those under way too, the file
        picker's included: only for a job removed, one whose route changed, or as the running
        tasks window asks."""
        if task := self._listings.pop(job_id, None):
            task.cancel()
        for jobs in (self._in_line, self._listing_files, self._refreshing):
            jobs.discard(job_id)
        self._looking_up.pop(job_id, None)
        self._prefetching.pop(job_id, None)
        self._asked.discard(job_id)
        if clips:
            self._stop_clips(job_id)

    def _stop_clips(self, job_id: str) -> None:
        """Stop fetching a job's pictures and cutting its clips, and forget where its videos
        are (found its old way): its route changed, say, or it's gone."""
        stop_fetching(self._previews_dir(job_id) / "thumbs")
        for key in [key for key in self._clips if key[0] == job_id]:
            self._clips[key].cancel()
        for key in [key for key in self._sources if key[0] == job_id]:
            del self._sources[key]

    def _stop_ahead(self, job_id: str) -> None:
        """Stop fetching pictures and clips ahead of time (those under way finish); a listing or
        a lookup goes on."""
        if job_id in self._prefetching:
            self._stop_listing(job_id, clips=False)

    # --- running tasks ---------------------------------------------------------

    @contextlib.contextmanager
    def _doing(
        self, job_id: str, kind: str, what: str, stop: Callable[[], object]
    ) -> Iterator[Task]:
        """Show ``what`` a job has under way among the running tasks, while in the block: as
        waiting its turn until its ``began`` is set. ``stop`` stops it."""
        task = Task(str(next(self._task_ids)), job_id, kind, what, stop)
        self.tasks[task.id] = task
        try:
            yield task
        finally:
            del self.tasks[task.id]

    async def _stage(self, job_id: str, kind: str, work: Coroutine[Any, Any, None]) -> None:
        """A stage of a job's background work, in a task of its own: stopped alone (from the
        running tasks), the stages after it go on."""
        stage = self._stages[job_id, kind] = asyncio.create_task(work)
        try:
            await stage
        except asyncio.CancelledError:
            if (me := asyncio.current_task()) and me.cancelling():
                raise  # all of the job's background work stopped
            with contextlib.suppress(JobError):  # (no longer looking up its sizes, say)
                self.bus.publish("job", self.job_api(await self.get_job(job_id)))
        finally:
            if self._stages.get((job_id, kind)) is stage:  # (else another's begun since: its own)
                del self._stages[job_id, kind]
                self._backlog.pop((job_id, kind), None)

    async def running_tasks(self) -> list[dict[str, Any]]:
        """Jobs' downloads (under way, or in line) and background work, by the proxy profile
        it goes through (in their order), by job (in the queue's), then by kind: each task
        (what it's on, and when it began; None while it waits its turn), and how many more
        wait to start (a lookup's parts, say)."""
        jobs: dict[str, dict[str, dict[str, Any]]] = {}

        def add(job_id: str, kind: str, task_id: str, what: str, began: float | None) -> None:
            group = jobs.setdefault(job_id, {}).setdefault(kind, {"tasks": [], "waiting": 0})
            began_at = began and datetime.fromtimestamp(began, UTC).isoformat()
            group["tasks"].append({"id": task_id, "what": what, "began": began_at})

        heads = await self.store.job_heads()  # (running ones: their live copies, below)
        profiles_of = {job_id: profile for job_id, _, profile, _ in heads}
        for job_id, status, _, retry_at in heads:  # downloads (not one waiting for its file list)
            active = self.active.get(job_id)
            if active:
                status, profiles_of[job_id] = active.job.status, active.job.proxy_id
            if active and status == RUNNING:
                if active.state.stats.get("stage") != LISTING_FIRST:
                    what = _downloading(active.job)
                    add(job_id, DOWNLOAD, f"{DOWNLOAD}:{job_id}", what, active.began)
            elif status == QUEUED:
                what = _downloading(active.job) if active else _in_line(retry_at)
                add(job_id, DOWNLOAD, f"{DOWNLOAD}:{job_id}", what, None)
        for task in self.tasks.values():
            add(task.job_id, task.kind, task.id, task.what, task.began)
        for path, fetch in fetching().items():  # pictures, kept by thumbs
            job_id = path.parent.parent.name
            add(job_id, PICTURES, f"{PICTURES}:{path.stem}", fetch.name, fetch.began)
        for (job_id, kind), waiting in self._backlog.items():
            if count := waiting():
                jobs.setdefault(job_id, {}).setdefault(kind, {"tasks": [], "waiting": 0})
                jobs[job_id][kind]["waiting"] += count
        order = (DOWNLOAD, FILES, SIZES, PICTURES, CLIPS, TITLE)
        profiles: dict[str, list[dict[str, Any]]] = {}
        for job_id, kinds in sorted(jobs.items(), key=lambda j: self.positions.get(j[0], 0)):
            if (profile := profiles_of.get(job_id)) is None:  # gone: what it had under way stops
                continue
            groups = [
                {
                    "kind": kind,
                    "tasks": sorted(kinds[kind]["tasks"], key=lambda t: t["began"] or "~"),
                    "waiting": kinds[kind]["waiting"],
                }
                for kind in order
                if kind in kinds
            ]
            profiles.setdefault(profile, []).append({"id": job_id, "groups": groups})
        known = [DIRECT_ID, *(proxy.id for proxy in await self.store.list_proxies())]
        place = {profile: n for n, profile in enumerate(known)}  # (as Settings lists them)
        return [
            {"profile": profile, "jobs": profiles[profile]}
            for profile in sorted(profiles, key=lambda p: place.get(p, len(place)))
        ]

    async def stop_tasks(
        self, job_id: str, kind: str | None = None, task_id: str | None = None
    ) -> None:
        """Stop a job's download (it pauses) and background work (from the running tasks
        window): all of it, all of a ``kind``, or one task. What's stopped is done again when
        it's needed: its files, say, when the file picker asks for them, or when the job is
        paused again or dl-ui restarts; a download, when it's resumed."""
        thumbs = self._previews_dir(job_id) / "thumbs"
        if task_id == f"{DOWNLOAD}:{job_id}" or kind == DOWNLOAD or not (task_id or kind):
            await self._pause_quietly(job_id)
        if task_id:
            if (task := self.tasks.get(task_id)) and task.job_id == job_id:
                task.stop()
            elif task_id.startswith(f"{PICTURES}:"):
                stop_fetching(thumbs, thumbs / f"{task_id.partition(':')[2]}.webp")
        elif kind:
            if stage := self._stages.get((job_id, kind)):
                stage.cancel()
            for task in [t for t in self.tasks.values() if (t.job_id, t.kind) == (job_id, kind)]:
                task.stop()
            if kind == PICTURES:
                stop_fetching(thumbs)
        else:
            self._stop_listing(job_id)
            self._stop_naming(job_id)
        with contextlib.suppress(JobError):  # (the job is gone)
            job = await self.get_job(job_id)
            if job.listing and job.listing["state"] == "listing" and job_id not in self._listings:
                job.listing = None  # listed when it's paused again, or its files are asked for
            await self._set_listing(job_id, job.listing)

    async def _pause_quietly(self, job_id: str) -> None:
        """Pause a job's download, under way or in line, from the running tasks: nothing the
        pause would set off (its files listed, say) goes through its profile meanwhile."""
        with contextlib.suppress(JobError):  # (the job is gone)
            if job_id in self.active or (await self.get_job(job_id)).status == QUEUED:
                await self.pause_job(job_id, quiet=True)

    async def stop_profile(self, profile: str) -> None:
        """Stop all that goes through a proxy profile (from the running tasks window): its jobs'
        downloads pause, those in line first (so that none starts as the others stop), and
        their background work stops."""
        groups = [group for group in await self.running_tasks() if group["profile"] == profile]
        jobs = [job["id"] for group in groups for job in group["jobs"]]
        for job_id in sorted(jobs, key=lambda job_id: job_id in self.active):
            await self.stop_tasks(job_id)

    async def _listing(
        self,
        job_id: str,
        downloader: Downloader,
        listed: bool,
        looked_up: bool = False,
        refresh: bool = False,
        background: bool = False,
        profile: str = DIRECT_ID,
    ) -> None:
        """A job's files, then their sizes, then pictures and clips ahead of time: a stage
        at a time, each shown as it comes (sizes as they're found), each after the last. A
        ``refresh`` lists them again, adding new ones, and is done once they're shown; then
        their sizes are looked up. In the ``background``, after everything else, holding
        nothing up. Listed the first time, their sizes are looked up as they're found. Pictures
        and clips ahead of time through the job's ``profile`` go one at a time meanwhile
        (``_finding``)."""
        rank = self._rank(job_id, background)
        finding = functools.partial(self._finding, profile)
        if background:
            finding = contextlib.nullcontext
        me = asyncio.current_task()
        only = None  # the files whose sizes are looked up, if not all whose sizes aren't known
        feed = None
        if not (listed or refresh):

            def look_up() -> Coroutine[Any, Any, None]:
                return self._stage(
                    job_id, SIZES, self._look_up(job_id, downloader, rank, feed=feed)
                )

            feed = _Feed(look_up)
        try:
            # A completed job's: its files on disk, at once (as big as they are: nothing to
            # look up). Asking its site again for them is ⟳'s (refresh).
            disk = None if listed or refresh else await self._list_downloaded(job_id, downloader)
            if disk:
                self._in_line.discard(job_id)
                feed, looked_up = None, True
                with contextlib.suppress(JobError):  # unless the job was removed meanwhile
                    await self._set_listing(job_id, disk)
                self._listed(job_id, me)
            elif not listed:
                what = f"Listing{' again' * refresh} with {downloader.name}"
                stop = functools.partial(self._stop_listing, job_id, clips=False)
                with finding(), self._doing(job_id, FILES, what, stop) as task:
                    try:
                        async with self._listing_slots(rank):
                            task.began = time.time()
                            self._in_line.discard(job_id)
                            listing, only = await self._list_files(
                                job_id, downloader, refresh, task, feed
                            )
                    finally:
                        self._in_line.discard(job_id)
                    self._refreshing.discard(job_id)  # listed again: done (shown just below)
                    if refresh:  # (or tried; as its new listing's time is saved: _links_old)
                        self._refreshed[job_id] = time.time()
                    with contextlib.suppress(JobError):  # unless the job was removed meanwhile
                        if refresh and not listing:  # that failed: as it was (a running job
                            listing = (await self.get_job(job_id)).listing  # would get all)
                        await self._set_listing(job_id, None if listing is _FELL_BACK else listing)
                    self._listed(job_id, me)  # (its run goes on: its sizes, as it does)
                    if listing and listing["state"] == "error":  # shown as it is, now it's over
                        with contextlib.suppress(JobError):  # (till then: as being listed)
                            self.bus.publish("job", self.job_api(await self.get_job(job_id)))
                if listing is _FELL_BACK:  # another tool took its link over: it goes on with it
                    if self._listings.get(job_id) is me:
                        del self._listings[job_id]  # (its listing's its own: _go_on)
                    with contextlib.suppress(JobError):
                        self._go_on(await self.get_job(job_id))
                    return
                if not listing or listing["state"] != "ready":
                    return
                looked_up = bool(listing.get("looked_up"))  # listed again: nothing new
            await self._done_already(job_id)
            if feed:  # those found last, and those a listing cut short found (once it's shown)
                rest = await self.store.list_items(job_id)
                feed.add([item for item in rest if item.size is None and not item.done], end=True)
                with finding():
                    await feed.task  # type: ignore[misc]
            elif not looked_up:  # right away, as other jobs' files are listed; while it runs too
                with finding():
                    await self._stage(job_id, SIZES, self._look_up(job_id, downloader, rank, only))
        finally:
            if feed and feed.task:  # (stopped, or the listing failed)
                feed.task.cancel()
            self._listed(job_id, me)  # (stopped, say)
            asked = job_id in self._asked
            if self._listings.get(job_id) is me:  # (else stopped: what comes next is its own)
                self._asked.discard(job_id)
        await self._ahead(job_id, downloader, asked)

    async def _done_already(self, job_id: str) -> None:
        """A job that waits or is paused, never run, listed, its chosen files all downloaded (but
        unavailable ones): its link added again, its files there from before. Finished, as its
        run would end, finding nothing to fetch, with none run. Not one running (its run ends so
        itself), nor one that ran: paused, a finished job re-opens, for files to be chosen."""
        if job_id in self.active:
            return
        if job := await self.store.finish_waiting(job_id):
            log.info("job %s: its files are all downloaded already: finished", job_id)
            self.bus.publish("job", self.job_api(job))

    def _listed(self, job_id: str, listing: asyncio.Task | None) -> None:
        """A job's files are listed, or their listing ended otherwise: a run waiting for them
        goes on (``_listed_first``). Unless that was stopped, and another listing is its own."""
        if self._listings.get(job_id) is listing:
            self._listing_files.discard(job_id)

    def _rank(self, job_id: str, background: bool = False) -> Callable[[], int]:
        """A job's place among those whose files or sizes wait their turn: those its file
        picker waits for (or a refresh asked for) and a running job's come first, then the
        others', then those listed again in the ``background``."""

        def rank() -> int:
            if job_id in self._asked:
                return 0
            return 2 if background else 0 if job_id in self.active else 1

        return rank

    @contextlib.contextmanager
    def _finding(self, profile: str) -> Iterator[None]:
        """A job's files or sizes are being found through ``profile`` (or wait their turn):
        pictures and clips ahead of time through it go one at a time meanwhile (_Shared)."""
        self._finding_now[profile] = self._finding_now.get(profile, 0) + 1
        self._lookup_turns(profile).find(True)
        try:
            yield
        finally:
            self._finding_now[profile] -= 1
            if not self._finding_now[profile]:
                self._lookup_turns(profile).find(False)

    @contextlib.contextmanager
    def viewing(self) -> Iterator[None]:
        """What a window is showing is being made: a clip the file picker asked for, or a picture
        or clip of the download folder's (peeks): pictures and clips ahead of time wait
        meanwhile, every profile's (theirs are FFmpeg's too, at the same lowest priorities)."""
        self._viewing_now += 1
        self._not_viewing.clear()
        try:
            yield
        finally:
            self._viewing_now -= 1
            if not self._viewing_now:
                self._not_viewing.set()

    async def _ahead(self, job_id: str, downloader: Downloader, asked: bool = False) -> None:
        """Prefetch the pictures, then the first clips, of the files the file picker shows first,
        whichever its order, before it's opened, as Settings has it (``previews.chosen``): in the
        background, as many at once as the job's turns let (what the file picker asks for goes
        first), each a while after the last (``previews.rest``), each in a turn of its profile's
        lookups': one at a time while files or sizes are being found through it, else as many as
        it has, the jobs whose came first first (_Shared); none while what a window shows is
        made (viewing: a clip the file picker asked for, the download folder's pictures and
        clips); and not while the job downloads, nor while it waits to (it gets them: its file
        picker asks for those it shows), unless its file picker asked for its files
        (``asked``)."""
        chosen = previews.chosen
        if job_id in self.active or not chosen.prefetch:
            return
        with contextlib.suppress(JobError):  # (removed: as below)
            if (await self.get_job(job_id)).status == QUEUED and not asked:
                return
        me = self._prefetching[job_id] = object()  # (from here, a run that starts stops it)
        try:
            job = await self.get_job(job_id)
            _, ctx = await self._context(job)
            files = await asyncio.to_thread(firsts, await self.store.list_items(job_id))
            # Clips (and video-frame thumbnails), if Settings prefetches them: not of a site that
            # counts what it sends against a quota (MEGA's) unless it says so too (its clips
            # too), but those of downloaded files (from them)
            costs = downloader.quota and not (chosen.prefetch_quota and chosen.clips_quota)
            # (not a picture that's the file itself, of one not downloaded: fetching it would
            # download the file, which only the file picker asks for, or a run)
            pictures = deque(
                item
                for item in files
                if (item.done and pictured(downloader, item))  # (made from it: see pictured)
                or (item.thumb and not downloader.whole(item))
                or (downloader.previews(item) and not costs)
            )
            clipped = [i for i in files if downloader.previews(i) and (i.done or not costs)]
            videos = deque(clipped if chosen.prefetch_clips else [])
            began = time.monotonic()
            shared, first = self._lookup_turns(job.proxy_id), next(self._ahead_order)

            async def fetch(item: Item) -> None:
                turn = self._turns_of(job_id, PICTURES)(lambda: 1)
                await self._picture(
                    job, downloader, ctx, item, turn, allow_frame=not costs, idle=True
                )

            async def cut(item: Item) -> None:
                with contextlib.suppress(ClipLater):  # when it's asked for, then
                    await self._clip(job, downloader, ctx, item, 0)

            async def each(left: deque[Item], take: Callable[[Item], Awaitable[None]]) -> None:
                """One after another, each in a turn of the profile's lookups'."""
                while left:
                    await self._not_viewing.wait()
                    async with shared(lambda: AHEAD, ahead=True, order=first):
                        if left and self._not_viewing.is_set():  # (else after it, or none left)
                            await take(left.popleft())

            async def all_of(
                kind: str, left: deque[Item], take: Callable[[Item], Awaitable[None]]
            ) -> None:
                """As many at once as the job's turns let (those waiting take turns too)."""
                self._backlog[job_id, kind] = lambda: len(left)
                async with asyncio.TaskGroup() as group:
                    for _ in range(max(1, self._turns_of(job_id, kind).limit)):
                        group.create_task(each(left, take))

            await self._stage(job_id, PICTURES, all_of(PICTURES, pictures, fetch))
            await self._stage(job_id, CLIPS, all_of(CLIPS, videos, cut))
            log.info(
                "job %s: pictures and previews of the files shown first fetched ahead in %.0f s",
                job_id,
                time.monotonic() - began,
            )
        except JobError:  # the job is gone, or its proxy: when it's paused again
            pass
        except Exception:  # (the earlier stages are done)
            log.exception("fetching pictures and clips of job %s failed", job_id)
        finally:
            _done_by(self._prefetching, job_id, me)

    async def _list_downloaded(self, job_id: str, downloader: Downloader) -> dict[str, Any] | None:
        """A completed job's files as its tool's record and the disk have them, with nothing
        fetched (nor its profile needed, which may be gone): those still there, downloaded, as
        big as they are. Files listed before (a listing cut short) stay as they were. Listed
        as of when it ended, its link last asked. None if its tool can't tell, or none are
        there: listed as before, then."""
        try:
            job = await self.get_job(job_id)
            if job.status != COMPLETED:
                return None
            ctx = self._on_disk(job)
            items = await asyncio.to_thread(downloader.downloaded_items, ctx)
            if not items:
                return None
            known = {item.key: item.idx for item in await self.store.list_items(job_id)}
            fresh = [item for item in items if item.key not in known]
            await self.store.merge_items(job_id, fresh, True, new=False)
            done = {item.key: item.size for item in items if item.done}
            await self.store.mark_done(job_id, set(done))
            sizes = {known[key]: {"size": size} for key, size in done.items() if key in known}
            await self.store.update_items(job_id, sizes)
            await self.store.mark_gone(job_id, {item.key: item.gone for item in items if item.gone})
            if not job.title and (title := downloader.listing_title(items, ctx)):
                await self._set_title(job_id, title)
        except JobError:  # (removed meanwhile)
            return None
        except Exception:  # (listed as before, then)
            log.exception("job %s: its files couldn't be listed from disk", job_id)
            return None
        log.info("job %s: %d files listed from disk", job_id, len(items))
        listing = {"state": "ready", "listed_at": job.finished_at or now(), "looked_up": True}
        return listing | await self.store.item_counts(job_id)

    async def _list_files(
        self,
        job_id: str,
        downloader: Downloader,
        refresh: bool = False,
        task: Task | None = None,
        feed: _Feed | None = None,
    ) -> tuple[dict[str, Any] | None, set[int] | None]:
        """List a job's files (``refresh``: again, adding new ones); return its listing, and
        the files whose sizes are to be looked up, if not all whose sizes aren't known: listed
        again, the new ones (the others' were looked up already). Listed the first time, they're
        shown as they're found, if its tool tells (at once, then every LISTING_SHOW_INTERVAL s;
        its ``task`` says how many), each chosen if all of those before it are: files found
        after a choice that leaves some out come unchosen, as new ones of a job listed again
        do. Those without sizes go to the ``feed``, to be looked up meanwhile."""
        began = time.monotonic()
        held: list[_Logged] = []  # its commands' log, written once it's known what they found
        said: str | None = None
        try:
            job = await self.get_job(job_id)
            _, ctx = await self._context(job)
            again = " again" if refresh else ""
            log.info(
                "job %s: listing its files%s with %s: %s",
                job_id,
                again,
                downloader.name,
                redact(job.url),
            )
            self.bus.publish("job", self.job_api(await self.get_job(job_id)))  # no longer in line
            done, gone = downloader.done_keys(ctx), downloader.gone_keys(ctx)
            # Files listed from disk, which the site may know by other keys: as they are.
            aliases = downloader.aliases(ctx)
            known = {item.key for item in await self.store.list_items(job_id)} if aliases else ()
            aliases = {key: mine for key, mine in aliases.items() if mine in known}

            def mark(items: list[Item]) -> None:
                for item in items:
                    if item.key not in known and item.key in aliases:
                        item.key = aliases[item.key]
                    item.done = item.done or item.key in done
                    item.gone = None if item.done else gone.get(item.key)

            waiting: list[Item] = []  # found, not shown yet
            shown, what = 0.0, task.what if task else ""

            async def found(items: list[Item]) -> None:
                nonlocal shown
                mark(items)
                waiting.extend(items)
                if time.monotonic() - shown < LISTING_SHOW_INTERVAL:
                    return
                shown = time.monotonic()
                added = set(await self.store.merge_items(job_id, waiting, new=False))
                if feed:
                    feed.add(
                        [i for i in waiting if i.idx in added and i.size is None and not i.done]
                    )
                waiting.clear()
                counts = await self.store.item_counts(job_id)
                if task:
                    task.what = f"{what} · {counts['total']:,} found"
                listing = {"state": "listing", **counts, "found": counts["total"]}
                await self._set_listing(job_id, listing)

            def run(argv: list[str], lines: Callable[[str], Awaitable[None]] | None = None):
                return self._capture(job_id, argv, ctx, lines=lines, held=held)

            items = await downloader.list_items(
                job.url, job.options, ctx, run, None if refresh else found
            )
            if items is None:
                return None, None  # the tool can't list this one
            if not items:
                raise UserError("No files found")
            done, gone = downloader.done_keys(ctx), downloader.gone_keys(ctx)  # (by now)
            mark(items)
            downloaded = [i for i in items if i.done]
            sizes = await asyncio.to_thread(downloader.sizes, ctx, downloaded)
            names = await asyncio.to_thread(downloader.names, ctx, downloaded)
            for item in items:
                item.size = sizes.get(item.key, item.size)  # downloaded: as big as it is
                item.name = names.get(item.key, item.name)  # (one listed without its title)
            listing: dict[str, Any] = {"state": "ready", "listed_at": now()}
            if cut := downloader.cut_short(ctx):  # (its limits stopped it: more are there)
                listing["cut"] = cut
            only = None
            if refresh:  # new files: chosen if all of an unfinished job's are, and marked new
                chosen = False if job.status in FINISHED else None
                pictured = await self._pictured(job_id)
                added = await self.store.merge_items(job_id, items, chosen)
                await self._carry_pictures(job_id, pictured, items)
                if cached := [key for key in self._sources if key[0] == job_id]:
                    # Videos found as listed before: as listed now (their links, renewed)
                    renewed = {preview_id(i) for i in items if downloader.listed_source(i)}
                    for key in (key for key in cached if key[1] in renewed):
                        del self._sources[key]
                if (job.listing or {}).get("looked_up"):  # (else the rest are looked up too)
                    only = set(added)
                    listing["looked_up"] = not added  # nothing new: nothing to look up
            else:  # those not shown yet, and what all of them are by now (their names, say)
                await self.store.merge_items(job_id, items, new=False)
                await self.store.mark_done(job_id, {i.key for i in items if i.done})
                await self.store.mark_gone(job_id, {i.key: i.gone for i in items if i.gone})
            if title := downloader.listing_title(items, ctx):  # e.g. the playlist's
                await self._set_title(job_id, title)
            took = time.monotonic() - began
            new = f", {len(added)} new," if refresh else ""
            log.info("job %s: %d files listed%s%s in %.0f s", job_id, len(items), again, new, took)
            counts = await self.store.item_counts(job_id)
            said = f"{len(items):,} files listed{again}" + "".join(
                f", {n:,} {of}"
                for n, of in (
                    (len(added) if refresh else 0, "new"),
                    (counts["done"], "downloaded"),
                    (counts["gone"], "unavailable"),
                )
                if n
            )
            return listing | counts, only
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            fell = isinstance(exc, Unsuited) and not refresh
            if fell and (other := await self._fall_back(job_id, downloader, str(exc))):
                said = f"{exc}: {other.name} takes it over"
                return _FELL_BACK, None
            if isinstance(exc, UserError):
                log.info("job %s: no files listed%s: %s", job_id, " again" * refresh, exc)
            else:
                log.exception("listing job %s failed", job_id)
            # Listed again, it keeps its listing: a running job would get everything otherwise.
            return (None if refresh else {"state": "error", "error": str(exc)}), None
        finally:
            self._write_log(job_id, held, said)

    async def _fall_back(
        self, job_id: str, downloader: Downloader, why: str, kind: str = ""
    ) -> Downloader | None:
        """A job whose tool Auto picked on a hunch (``Downloader.on_a_hunch``), its link not that
        tool's kind after all (an open directory's: a web page, not a listing; curl's: a web
        page, not a file): the tool Auto would pick next takes it over (``Job.fallback``), or the
        one it has for what the link is (``kind``: "folder", open-dir's), with the options it was
        given for that, its listing and title starting over (``_go_on``); where that one has it on
        a hunch too, the next one is left to take it after that. None where there's none (a tool
        picked by hand), or another download has the link with that tool."""
        try:
            job = await self.get_job(job_id)
        except JobError:  # (removed meanwhile)
            return None
        fallback = job.fallback or {}
        target = fallback.get(kind) if kind and isinstance(fallback.get(kind), dict) else fallback
        if job.tool != downloader.id or target.get("tool") not in self.registry:
            return None
        other = self.registry.get(target["tool"])
        try:
            await self._check_unfinished(replace(job, tool=other.id))
        except JobError:
            return None
        try:
            options = other.validate(target.get("options"))
        except UserError:  # (a tool's options changed meanwhile: as by default)
            options = other.validate(None)
        rest = None  # (open-dir's, for a page that isn't a listing: yt-dlp's, as Auto picked it)
        if target is not fallback and other.on_a_hunch(job.url):
            rest = {"tool": fallback.get("tool"), "options": fallback.get("options")}
        title = other.initial_title(job.url, options)
        # As its run has it, if it runs (claimed meanwhile, say: its copy as it waited is older
        # now); else as it waits, unless another tool took it over meanwhile.
        async with self._claiming:
            if active := self.active.get(job_id):
                job = active.job
            was = None if active else downloader.id
            if job.tool != downloader.id or not await self.store.take_over(
                job, other.id, options, rest, title, was
            ):
                return None
            if active:
                active.state.title = job.title
            await self.store.save_items(job_id, [])
        log.info("job %s: %s: %s takes it over", job_id, why, other.name)
        with contextlib.suppress(JobError):  # (as it is now: paused meanwhile, say)
            self.bus.publish("job", self.job_api(await self.get_job(job_id)))
        return other

    def _go_on(self, job: Job) -> None:
        """A job another tool took over (``_fall_back``) goes on with it: its title found, and
        listed, if it waits (in line or paused; listed too if its file picker waits for its
        files). A running one runs again (``_listed_first``)."""
        if job.status in (QUEUED, PAUSED):
            self._name(job)
        if job.status in (QUEUED, PAUSED) or job.id in self._asked:
            self._list(job)
        self._wakeup.set()

    async def _look_up(
        self,
        job_id: str,
        downloader: Downloader,
        rank: Callable[[], int],
        only: set[int] | None = None,
        feed: _Feed | None = None,
    ) -> None:
        """Find the sizes (and such) that the listing lacked (of ``only`` these files, if given;
        of those the ``feed`` gives, as they're found, if given), new files' first, a part of the
        files at a time (``details_chunk``), each part waiting its turn (``rank``), so that other
        jobs' parts go between them, its profile's turns (``lookups_of``); ``details_at_once``
        parts at once (else as many as there are turns), if there are turns to spare. Save them
        as they come."""
        found: dict[int, dict[str, Any]] = {}
        sized, began, saved = 0, time.monotonic(), time.monotonic()
        job_title: str | None = None
        single_name: str | None = None

        async def save(**extra: Any) -> None:
            sizes = found.copy()  # (other parts find more meanwhile)
            found.clear()
            await self.store.update_items(job_id, sizes, undone_only=True)  # (it may be running)
            counts = await self.store.item_counts(job_id)
            if (
                found_title := job_title or (single_name if counts["total"] == 1 else None)
            ) and not (await self.get_job(job_id)).title:
                await self._set_title(job_id, found_title)
            await self._patch_listing(job_id, counts | extra)

        async def ask(job: Job, ctx: RunContext, files: list[Item], what: str) -> list[Item]:
            """Look up ``files``; return those whose server didn't answer (or said it's busy),
            and all the rest if it stopped answering (``LOOKUP_STREAK`` files in a row)."""
            nonlocal sized, saved, job_title, single_name
            again: list[Item] = []
            answered: set[int] = set()
            streak, stop = 0, asyncio.Event()  # (cancelling the task stops it too)
            command = downloader.details_command(job.options, ctx, files)
            if not command:
                return again
            argv, read = command
            with self._job_log(job_id, what, argv) as logged:

                async def on_line(line: str, stream: str) -> None:
                    nonlocal saved, sized, streak, job_title, single_name
                    if stream == "err":
                        logged.append(redact(line))
                    elif result := read(line):
                        item, details = result
                        answered.add(item.idx)
                        if details is None:
                            again.append(item)
                            streak += 1
                            if streak >= LOOKUP_STREAK:
                                stop.set()
                            return
                        streak = 0
                        if title := details.pop("job_title", None):
                            job_title = job_title or title
                        if name := details.get("name"):
                            single_name = single_name or name
                        found[item.idx] = details
                        sized += 1
                        if time.monotonic() - saved >= LOOKUP_SAVE_INTERVAL:
                            saved = time.monotonic()
                            await save()

                code = await run_process(
                    argv,
                    cwd=ctx.job_dir,
                    env=self._env(ctx),
                    on_line=on_line,
                    cancel=stop,
                    jail=sandbox.tools_jail(ctx, f"job {job_id}'s lookup"),
                )
                if stop.is_set():  # it stopped answering: the rest of them too, later
                    again += [item for item in files if item.idx not in answered]
                    why = f"no answer for {streak} files in a row: the rest later"
                else:
                    why = ""
                got = len(files) - len(again)
                later = f", {len(again):,} to ask again later" if again else ""
                logged.append(f"[dl-ui] sizes found: {got:,} of {len(files):,}{later}")
                if why:
                    logged.append(f"=== ended · {now()} · {why}")
                else:
                    logged.append(f"=== exit code {code} · {now()}")
            return again

        me = object()  # (this lookup, as _looking_up has it)
        try:
            job = await self.get_job(job_id)
            _, ctx = await self._context(job)
            items = (
                []
                if feed
                else [
                    i
                    for i in await self.store.list_items(job_id)
                    if i.size is None and not i.done and (only is None or i.idx in only)
                ]
            )
            items.sort(key=lambda i: not i.new)  # (listed again: the rest after the new ones)
            self._looking_up[job_id] = me
            self.bus.publish("job", self.job_api(await self.get_job(job_id)))
            # (yt-dlp's: as many videos as its profile has)
            chunk = self.lookup_videos_of(job.proxy_id) if downloader.lookup_videos else None
            size = max(1, chunk or downloader.details_chunk)
            # Each part: which of the files it has ("11-20"), them, how often they were asked
            # about, and when they may be (again)
            parts = deque(
                (f"{at + 1}–{min(at + size, len(items))}", items[at : at + size], 0, 0.0)
                for at in range(0, len(items), size)
            )
            self._backlog[job_id, SIZES] = lambda: len(parts)
            pause, calm = 0.0, 0.0  # (while its server doesn't answer: how long it pauses, until)

            def take() -> None:
                """Parts of the files found meanwhile: whole ones, and the rest once they've
                waited LOOKUP_GATHER s or the listing is done; before those asked about again."""
                while (
                    feed
                    and feed.files
                    and (
                        len(feed.files) >= size
                        or feed.ended
                        or time.monotonic() - feed.since >= LOOKUP_GATHER
                    )
                ):
                    files = feed.files[:size]
                    del feed.files[:size]
                    feed.since = time.monotonic()
                    span = f"{len(items) + 1}–{len(items) + len(files)}"
                    parts.insert(
                        next((k for k, p in enumerate(parts) if p[2]), len(parts)),
                        (span, files, 0, 0.0),
                    )
                    items.extend(files)

            async def turns() -> None:
                nonlocal pause, calm
                while True:
                    take()
                    if not parts:
                        if not feed or (feed.ended and not feed.files):
                            return
                        await feed.wait()  # (more found, or those found have waited enough)
                        continue
                    if (wait := max(calm, parts[0][3]) - time.monotonic()) > 0:
                        await asyncio.sleep(wait)  # (its server didn't answer: let it be)
                        continue
                    async with self._lookup_turns(job.proxy_id)(rank):
                        if not parts:
                            continue
                        span, files, asked, _ = parts.popleft()
                        again = " again" if asked else ""
                        what = f"{len(files)} of files {span}{again}" if asked else ""
                        what = what or f"Files {span} of {len(items)}"
                        one = asyncio.create_task(ask(job, ctx, files, f"looking up sizes{again}"))
                        with self._doing(job_id, SIZES, what, one.cancel) as task:
                            task.began = time.time()
                            try:
                                unanswered = await one
                            except asyncio.CancelledError:  # stopped alone: on to the next part
                                if (me := asyncio.current_task()) and me.cancelling():
                                    raise
                                continue
                    if 2 * len(unanswered) > len(files):  # most of them: let its server be a while
                        pause = min(max(2 * pause, LOOKUP_PAUSE[0]), LOOKUP_PAUSE[1])
                        calm = time.monotonic() + pause
                    else:
                        pause = 0.0
                    if not unanswered:
                        continue
                    if asked + 1 >= LOOKUP_TRIES:
                        log.warning(
                            "job %s: no answer about %d files, asked %d times: left without sizes",
                            job_id,
                            len(unanswered),
                            LOOKUP_TRIES,
                        )
                        continue
                    later = max(calm, time.monotonic() + LOOKUP_PAUSE[0])
                    parts.append((span, unanswered, asked + 1, later))
                    log.info(
                        "job %s: no answer about %d of %d files: asking again in %.0f s%s",
                        job_id,
                        len(unanswered),
                        len(files),
                        later - time.monotonic(),
                        f" (its lookup pauses for {pause:.0f} s)"
                        if calm > time.monotonic()
                        else "",
                    )

            if parts or feed:
                if feed:
                    log.info("job %s: looking up the sizes of its files as they're found", job_id)
                else:
                    log.info("job %s: looking up the sizes of %d files", job_id, len(items))
                at_once = downloader.details_at_once or self.lookups_of(job.proxy_id)
                workers = [
                    asyncio.create_task(turns())
                    for _ in range(at_once if feed else min(len(parts), at_once))
                ]
                try:
                    await asyncio.gather(*workers)
                finally:
                    for worker in workers:
                        worker.cancel()
                took = time.monotonic() - began
                log.info(
                    "job %s: sizes of %d of %d files found in %.0f s",
                    job_id,
                    sized,
                    len(items),
                    took,
                )
        except asyncio.CancelledError:
            raise
        except JobError:
            return  # the job is gone, or its proxy: try again when it's paused again
        except Exception:
            log.exception("looking up sizes for job %s failed", job_id)
        finally:
            _done_by(self._looking_up, job_id, me)
        with contextlib.suppress(JobError):
            await save(looked_up=True)

    async def _patch_listing(self, job_id: str, changes: dict[str, Any]) -> None:
        """Add ``changes`` (counts) to a job's listing as it is as they're saved, and publish it:
        one under way stays so, one done meanwhile stays done, and none stays none."""
        await self.store.patch_listing(job_id, changes)
        job = await self.get_job(job_id)
        if job_id in self.active and job.listing:  # (its live copy, saved as it runs)
            job.listing = {**job.listing, **changes}
        self.bus.publish("job", self.job_api(job))

    async def _set_listing(self, job_id: str, listing: dict[str, Any] | None) -> Job:
        """Save a job's listing (only that: the job may change meanwhile) and publish it."""
        await self.store.set_listing(job_id, listing)
        job = await self.get_job(job_id)
        job.listing = listing
        self.bus.publish("job", self.job_api(job))
        return job

    @contextlib.contextmanager
    def _job_log(
        self,
        job_id: str,
        what: str,
        argv: list[str],
        began: str | None = None,
        held: list[_Logged] | None = None,
    ) -> Iterator[list[str]]:
        """Lines of what a side command (listing, lookup) says, for the job's log: added as it
        ends, all at once (others may run meanwhile, a download too), under what it is and when
        it began (``began``, else now); last, its exit code and when it ended (the caller's to
        add), or why it ended otherwise (dl-ui stopped it, say). ``held``: kept there instead,
        for the caller to write once it knows what the command found (_write_log)."""
        lines: list[str] = []
        began = began or now()
        try:
            yield lines
        except BaseException as exc:
            why = "stopped by dl-ui" if isinstance(exc, asyncio.CancelledError) else str(exc)
            lines.append(f"=== ended · {now()} · {redact(why or type(exc).__name__)}")
            raise
        finally:
            if held is None:
                self._write_log(job_id, [(what, began, argv, lines)])
            else:
                held.append((what, began, argv, lines))

    def _log_ended(self, job_id: str, why: str) -> None:
        """Why a job's try ended, where no run of its tool did (its tool isn't installed, say): in
        its log, where its card points (it says why no more)."""
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"=== ended · {now()} · {redact(why)}\n")

    def _log_line(self, job_id: str, line: str) -> None:
        """A line of dl-ui's in a job's log, where no run of its tool is (as the tools' are)."""
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"[dl-ui] {redact(line)}\n")

    def _write_log(self, job_id: str, logged: list[_Logged], said: str | None = None) -> None:
        """Write side commands' lines to the job's log (_job_log), and what they found
        (``said``, a line of dl-ui's: "615 files listed"), at the end of the last, before the
        line that ends it."""
        if said and logged:
            lines = logged[-1][3]
            end = len(lines) - 1 if lines and lines[-1].startswith("=== ") else len(lines)
            lines.insert(end, f"[dl-ui] {said}")
        with (self.settings.logs_dir / f"{job_id}.log").open("a", encoding="utf-8") as log:
            for what, began, argv, lines in logged:
                log.write(f"\n=== {what} · {began}\n$ {_command(argv)}\n")
                log.writelines(f"{line}\n" for line in lines)

    async def _capture(
        self,
        job_id: str,
        argv: list[str],
        ctx: RunContext,
        what: str = "listing files",
        quiet: bool = False,
        lines: Callable[[str], Awaitable[None]] | None = None,
        shown: bool = False,
        held: list[_Logged] | None = None,
        idle: bool = False,
    ) -> str:
        """Run a listing command; return its output (errors go to the job log), giving each
        line of it to ``lines`` as it comes, if given. ``quiet``: it goes to the log only if it
        fails (finding previews, often). ``shown``: its output goes to the log too (a title's
        lookup: the whole title, as a card cuts it short), its first few lines. ``idle``: at the
        lowest priorities there are (finding a video ahead of time)."""
        began = now()
        with contextlib.ExitStack() as stack:
            logged = (
                None if quiet else stack.enter_context(self._job_log(job_id, what, argv, held=held))
            )
            proc = await sandbox.spawn(
                argv,
                sandbox.tools_jail(ctx, f"job {job_id}, {what}", idle=idle),
                cwd=ctx.job_dir,
                env=self._env(ctx),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # a group of its own, to stop with what it started
                limit=LINE_LIMIT,
            )
            try:
                out, err = await (_read(proc, lines) if lines else proc.communicate())
            except BaseException:  # stopped (or ``lines`` failed)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            errors = redact(err.decode("utf-8", "replace")).strip()
            if logged is None and proc.returncode:
                logged = stack.enter_context(self._job_log(job_id, what, argv, began, held))
            if logged is not None:
                if shown and (said := out.decode("utf-8", "replace").strip()):
                    logged.append(redact("\n".join(said.splitlines()[:SHOWN_LINES])))
                logged += [errors] if errors else []
                logged.append(f"=== exit code {proc.returncode} · {now()}")
        if proc.returncode and out.strip() in (b"", b"null"):  # yt-dlp's -J: null, when it fails
            last = errors.splitlines()[-1] if errors else f"exit code {proc.returncode}"
            raise UserError(f"Couldn't list the files: {last.removeprefix('ERROR: ')}")
        return out.decode("utf-8", "replace")

    async def _execute(
        self, job: Job, active: _Active, downloader: Downloader, ctx: RunContext
    ) -> tuple[Outcome, int]:
        state = active.state
        state.new_run()
        for of_the_last in ("downloading", "file_bytes", "file_size"):  # (no file yet)
            state.stats.pop(of_the_last, None)
        active.watch = None
        active.recorded = downloader.done_keys(ctx)  # (what this run saves: new to them)
        # The tool keeps the speed limit, as it starts: the job's own, else the overall one.
        active.limit = self._limit(job)
        options = {**job.options, "rate_limit": format_rate(active.limit) if active.limit else ""}
        argv = downloader.build_command(job.url, options, ctx)
        # What the plugin noted for the job's next runs (curl's own file): saved before the
        # tool starts, so that a restart can't lose it.
        if noted := {k: v for k, v in _kept(ctx.last).items() if state.stats.get(k) != v}:
            state.update(**noted)
            self._apply_state(job, active)
            await self._save(job)

        async def publish() -> None:
            """Live updates, at most twice a second (saved every few seconds), also of
            what came between output lines: a tool can be silent while it downloads."""
            last_save, marked = time.monotonic(), (0, 0)
            while True:
                await asyncio.sleep(EMIT_INTERVAL)
                try:
                    downloader.poll(state, ctx)
                except Exception:  # the download goes on regardless
                    log.exception("polling job %s failed", job.id)
                if not active.cancel.is_set():
                    try:
                        await self._deleted_under(active)
                    except Exception:  # the download goes on regardless
                        log.exception("looking at what job %s writes failed", job.id)
                # A new speed limit: the tool takes it as it starts over, if it can resume.
                new_limit = self._limit(job) != active.limit
                if new_limit and downloader.resumable(job.url, job.options, state.stats):
                    self._restart(active)
                if (keys := self._trickling(active)) and not active.cancel.is_set():
                    said = self._too_slow(active, downloader, ctx, keys)
                    log.info("job %s: %s under 10 KB/s for a minute: %s", job.id, keys[0], said)
                    if not log_file.closed:
                        log_file.write(f"[dl-ui] {keys[0]}: under 10 KB/s for a minute: {said}\n")
                if not state.dirty:
                    continue
                state.dirty = False
                try:
                    if job.listing and job.listing["state"] == "ready":  # listed files, live
                        active.done = downloader.done_keys(ctx)
                        marks = len(active.done), len(state.gone), len(state.failed_files)
                        if marks != marked:
                            marked = marks
                            active.done = await self._mark(job, downloader, ctx, active.recorded)
                    titled = job.title
                    self._apply_state(job, active)
                    if job.title != titled or time.monotonic() - last_save >= SAVE_INTERVAL:
                        last_save = time.monotonic()
                        await self._save(job)
                    else:
                        self.bus.publish("job", self.job_api(job))
                except Exception:  # the download goes on regardless
                    log.exception("updating job %s failed", job.id)

        log_path = self.settings.logs_dir / f"{job.id}.log"
        with log_path.open("a", encoding="utf-8", buffering=1) as log_file:
            via = ctx.proxy.name if ctx.proxy else "Direct"
            command = _command(argv)
            log_file.write(f"\n=== attempt {job.attempts} · {now()} · {downloader.name}")
            limit = f" · at most {format_rate(active.limit)}B/s" if active.limit else ""
            log_file.write(f" · via {via}{limit}\n")
            log_file.write(f"$ {command}\n")

            async def on_line(line: str, stream: str) -> None:
                verdict = downloader.parse_line(line, stream, state, ctx)
                if verdict is not True:  # True: progress noise, kept out of the log
                    log_file.write(redact(verdict if isinstance(verdict, str) else line) + "\n")

            def refused(text: str) -> None:
                if not log_file.closed:
                    log_file.write(f"[killswitch] refused {text}\n")

            jail = sandbox.tools_jail(ctx, f"job {job.id}'s download", refused=refused)
            updates = asyncio.create_task(publish())
            active.writing, active.writing_keys, active.tool_running = {}, (), True
            try:
                returncode = await run_process(
                    argv,
                    cwd=ctx.job_dir,
                    env=self._env(ctx),
                    on_line=on_line,
                    cancel=active.cancel,
                    jail=jail,
                    started=lambda pid: setattr(state, "pid", pid),
                )
            finally:
                active.tool_running = False
                active.runs += 1
                updates.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await updates
            outcome = downloader.finish(returncode, state, ctx)
            if jail.refusals:  # it would only be refused again
                error = f"The killswitch refused {jail.refusals[0]}"
                outcome = Outcome(ok=False, error=error, permanent=True)
            if outcome.error:
                outcome.error = redact(outcome.error)
            stopped = active.cancel.is_set()  # by dl-ui: no failure
            why = "stopped by dl-ui" if stopped else (outcome.error or "failed")
            ended = f"=== exit code {returncode} · {now()}"
            log_file.write(f"{ended}\n" if outcome.ok else f"{ended} · {why}\n")
        return outcome, returncode

    @staticmethod
    def _apply_state(job: Job, active: _Active) -> None:
        """Show what the tool says; of a listed job, how far it is with all its files."""
        state = active.state
        job.title = state.title or job.title
        job.progress = state.progress
        job.stats = dict(state.stats)
        job.files = list(state.files) or job.files
        job.file_count = state.file_count or job.file_count
        _held_speed(job.stats, active)  # (before a listed job's ETA, of its speed)
        if job.listing and job.listing["state"] == "ready":
            _overall(job, active.done, active.partly)
        _steady_eta(job.stats, active)
        if active.grab is not None:  # (its files asked for now: not all of those chosen)
            job.stats["eta"] = None
