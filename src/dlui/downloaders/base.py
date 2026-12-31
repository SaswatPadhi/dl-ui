"""The downloader plugin interface.

A plugin describes one command-line tool: which URLs it's good for, its
options, how to build its command line, and how to read its output. The queue,
API and UI only ever talk to this interface.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import unquote, urlsplit, urlunsplit

from dlui import look, safefs
from dlui.downloaders import ids
from dlui.downloaders.configs import PROFILES, ConfigFile
from dlui.downloaders.options import Options, OptionSpec, validate_options
from dlui.errors import UserError
from dlui.jail import sandbox
from dlui.proxies import ProxyProfile, curl_proxy_args, curl_quoted, redact, scrubbed_env
from dlui.reasons import known

_T = TypeVar("_T")

MAX_FILES_KEPT = 500  # paths stored per job; the count is always exact
CHECKED = 5  # seconds a tool has to say whether it takes a config
# HTTP statuses that a retry won't change. 403 is retried: sites also use it for
# rate limiting and expired links.
PERMANENT_STATUS = frozenset({400, 401, 404, 405, 410, 451})
# yt-dlp: "HTTP Error 404: ...", gallery-dl: "'404 Not Found' for ...",
# curl: "The requested URL returned error: 404"
_HTTP_STATUS = re.compile(r"(?:HTTP Error |returned error: |')(\d{3})\b")
# In the job directory: the files that the site no longer has, "key\twhy" per line; and those
# that failed to download, but not for good, "key\ttries\twhy" (how many runs they failed in).
_GONE = "gone.tsv"
_FAILED = "failed.tsv"
# What a run is at as something of it goes wrong, for now (``JobState.step``)
NO_ANSWER = "No answer; retrying"
SERVER_BUSY = "Server busy; retrying"
NO_FILES = "No files found"  # what a link that a tool went all through, in vain, is said to have


class Unsuited(UserError):
    """A link that turned out not to be its tool's kind, though it looked so (an open
    directory's: its page isn't a listing; curl's: a web page, not a file): the tool Auto would
    have chosen next takes it, where Auto chose. ``kind``: what it is instead, where Auto has a
    tool of its own for that ("folder": a page at a folder's link, a listing perhaps)."""

    def __init__(self, message: str, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class Probed:
    """What a link's site said it is, asked before the link is downloaded (``Downloader.probe``):
    its tool's kind, which the site names ``name`` (if it does)."""

    name: str | None = None


@dataclass
class Item:
    """One file (or video) of a job, listed before it is downloaded."""

    key: str  # identifies the item in the tool's output and in filters
    name: str
    size: int | None = None  # bytes
    duration: float | None = None  # seconds
    date: str | None = None  # ISO 8601
    url: str | None = None  # where the file itself is, if known
    thumb: str | None = None  # URL of a picture of it
    data: dict[str, Any] | None = None  # what the plugin needs to download just this item
    idx: int = 0  # position in the listing
    selected: bool = True
    done: bool = False
    gone: str | None = None  # why the site no longer has it (removed, unavailable)
    failed: str | None = None  # why it failed to download last (not for good: tried again)
    new: bool = False  # found by listing the job again, not seen yet
    # Its name is its title (not a stand-in for one, from its link, which listing it again
    # doesn't put back over the title found since)
    titled: bool = True
    path: str | None = None  # where its file was found, downloaded (as the downloads name it)
    deleted: bool = False  # its file was deleted since (not into dl-ui's trash): not downloaded
    # Whom its links were given to (``RunContext.via``), as it was listed, if it's asked for by
    # any (``Downloader.listed_link``)
    via: str | None = None
    # A video's picture, as it's to be downloaded, where its site says how big it is (yt-dlp's)
    width: int | None = None
    height: int | None = None
    # The extension its file is to have, where its name is its title, as its tool says once it's
    # looked up (yt-dlp's videos; ``Downloader.listed_as``)
    ext: str | None = None


@dataclass
class Media:
    """Where a listed video can be fetched from, part by part (to preview it): its URL, the
    headers to send for it, and how long it is, if known."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)
    duration: float | None = None
    size: int | None = None  # as its server says when asked for a part (dl-ui's relay asks)
    # MEGA's: each part is asked for by its place in the URL ("<url>/<start>-<end>"), and comes
    # encrypted (AES-128-CTR, with this key and nonce), for the relay to decrypt
    ctr: tuple[bytes, bytes] | None = None
    # curl's options of its own for it, over the job's (an FTP server's: its protocols and TLS;
    # its link's credentials, in a file of their own)
    args: tuple[str, ...] = ()
    # A file host's: what it's asked for as (``look.headers``), as its download is, not as what's to
    # come of it would have it; and the fields it's to be sent, by a form (None: not by one)
    kind: str = ""
    form: str | None = None


@dataclass
class RunContext:
    """Everything a plugin needs to build a command line for one attempt."""

    url: str
    download_dir: Path
    config_dir: Path
    job_dir: Path  # per-job scratch directory (exists, writable)
    proxy: ProxyProfile | None  # None = Direct; at its address (sandbox.pinned)
    cookies: Path | None = None
    # The listed items chosen for download and not downloaded yet; None: everything.
    selection: list[Item] | None = None
    # Files to leave out of this run, by key: too slow, tried again once the rest are in (a
    # tool that ``skips`` leaves them out of everything; others get a selection without them)
    skip: frozenset[str] = frozenset()
    # The profile's own folder for the tools' caches (tokens, sessions); None: theirs.
    cache_dir: Path | None = None
    # What dl-ui makes of files (``Settings.cache_dir``): their pictures and clips, yt-dlp's notes
    kept_dir: Path = Path("/cache")
    ffmpeg: Path | None = None  # a folder with dl-ui's own (dlui.jail.ffmpeg); None: the system's
    # What the job's last run found out (its stats, as kept): whether the server sends part of
    # a file (``ranges``), and the file it left unfinished (``partial``).
    last: dict[str, Any] = field(default_factory=dict)
    # The files the job's runs saved, as recorded (absolute paths): curl's one, once it's saved.
    files: list[str] = field(default_factory=list)
    # curl's options, and headers, of its own for a picture asked for by this
    # (``Downloader.asks_with``)
    own: tuple[str, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)
    # Where its tools may connect (sandbox.Jail): its proxy's address; Direct, where it says.
    reach: frozenset[tuple[str, int]] | sandbox.Direct = frozenset()
    tool: str = ""  # its tool's id, whose config files its jail can read
    profile: str = ""  # its proxy profile's id, whose config files it has over GLOBAL's
    apart: frozenset[str] = frozenset()  # tools' folders whose GLOBAL that profile goes without
    installed: tuple[Path, ...] = ()  # where that is, if the jails don't know (installed_in)
    lookups: int = 4  # its lookups that run at once (its profile's): a listing's own too
    limit: int | None = None  # bytes per second, at most (Settings' Speed limit), as it starts
    ids: bool = True  # whether its files' names have its link's ID (``its_id``): its job's word
    # The run's own, which nothing a site sends can have: a mark of the lines a tool's run says
    # itself, among those it passes on from a site (curl's result, among a server's headers)
    token: str = field(default_factory=lambda: secrets.token_hex(8))
    # What its records say, as far as they were read, and how far that is (``record``)
    _records: dict[str, tuple[tuple[int, int], tuple[Any, ...]]] = field(
        default_factory=dict, repr=False
    )

    def record(self, name: str, entry: Callable[[bytes], _T | None]) -> tuple[_T, ...]:
        """What the lines of a record in the job's folder say (``entry``: None for a line that says
        nothing), in the order they came. A tool adds one for each file it saves, and it's asked
        for as each is: it's read on from where it was read to, not all of it again."""
        was, said = self._records.get(name, ((0, 0), ()))
        more, (file, start) = safefs.read_on(self.job_dir / name, self.job_dir, was)
        lines = more.split(b"\n")
        end = start + len(more) - len(lines.pop())  # (a line still being written: later)
        if start == 0:
            said = ()
        said += tuple(e for line in lines if (e := entry(line)) is not None)
        self._records[name] = (file, end), said
        return said

    def config_dirs(self, folder: str) -> list[Path]:
        """Where a tool's config files for the run may be, the later ones over the earlier: GLOBAL's
        (unless its profile goes without), and its profile's."""
        found = [] if folder in self.apart else [self.config_dir / folder]
        if self.profile:
            found.append(self.config_dir / PROFILES / self.profile / folder)
        return found

    def configs(self, file: ConfigFile) -> list[Path]:
        """Those there are."""
        paths = [folder / file.name for folder in self.config_dirs(file.folder)]
        return [path for path in paths if path.is_file()]

    @property
    def scratch(self) -> Path:
        """A folder in the job's for what the job's next tool isn't to see (the user's settings,
        say): a command's to make, that has it as an argument, and gone once that has ended, however
        it did (``Commands.lent``)."""
        return self.job_dir / f".scratch-{self.token}"

    @property
    def its_id(self) -> str | None:
        """Its link's ID, for the name of the folder shared, or of a file on its own (``ids``)."""
        return ids.of(self.url) if self.ids else None

    @property
    def via(self) -> str | None:
        """Whom what a site gives is given to: the job's profile, at its address (as its cache is
        named: ``proxies.cache_key``)."""
        return self.cache_dir.name if self.cache_dir else None

    def anothers(self, item: Item) -> bool:
        """Whether a file's links were given to another than this: its site could tell by them that
        both are one, so nothing's asked for by them. Its job's files are listed again first."""
        return None not in (item.via, self.via) and item.via != self.via


# A command line, and what each of its output lines says about which item.
# A lookup's command, and a reader of its lines: (item, what it found); (item, None) if it
# couldn't be asked about just now (a busy server), to ask about again; None for other lines.
Details = tuple[list[str], Callable[[str], tuple[Item, dict[str, Any] | None] | None]] | None


@dataclass(frozen=True)
class LeftOut:
    """A part of a link that its tool couldn't get at, so that its files aren't known: a folder its
    server doesn't open, a post its site doesn't let it see."""

    what: str  # in a word: "folder", "post"
    why: str  # as its tool says it
    some: bool = False  # one or more: how many isn't known (all that was left, say)


def told(parts: Iterable[LeftOut]) -> list[dict[str, Any]]:
    """What was left out, as a job's listing has it: how many (None: not known), of what, and why
    in a few words (None: its log says), the most first."""
    kinds: dict[tuple[str, str | None], int | None] = {}
    for part in parts:
        kind = part.what, known(part.why)
        had = kinds.get(kind, 0)
        kinds[kind] = None if part.some or had is None else had + 1
    most_first = sorted(kinds.items(), key=lambda kind: -(kind[1] or sys.maxsize))
    return [{"what": what, "count": count, "why": why} for (what, why), count in most_first]


@dataclass
class JobState:
    """Live state of a running job, updated by ``parse_line``."""

    title: str | None = None
    progress: float | None = None  # 0-100, None = indeterminate
    stats: dict[str, Any] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)  # absolute paths
    file_count: int = 0
    errors: list[str] = field(default_factory=list)
    dirty: bool = False
    started: float = field(default_factory=time.monotonic)
    # Of the tool's current run: its failures, the files among them that are gone and those
    # that failed otherwise (by key, with why), and the plugin's own notes.
    failed: int = 0
    gone: dict[str, str] = field(default_factory=dict)
    failed_files: dict[str, str] = field(default_factory=dict)
    left_out: list[LeftOut] = field(default_factory=list)  # (for a job whose files aren't listed)
    notes: dict[str, Any] = field(default_factory=dict)
    pid: int | None = None  # the tool's process, as it runs (its open files: /proc/<pid>/fd)

    def new_run(self) -> None:
        self.failed, self.gone, self.failed_files, self.notes, self.pid = 0, {}, {}, {}, None
        self.left_out = []

    def update(self, **stats: Any) -> None:
        for key, value in stats.items():
            if self.stats.get(key) != value:
                self.stats[key] = value
                self.dirty = True

    def step(self, stage: str | None, again: float | None = None) -> None:
        """What it's at, for its card: in a word or a few of dl-ui's own ("Merging"), not the
        tool's, which its log has; None: nothing to say. ``again``: in how many seconds it goes
        on, where it waits to ("No answer; retrying")."""
        until = None if again is None else datetime.now(UTC) + timedelta(seconds=again)
        self.update(stage=stage, until=until and until.isoformat(timespec="milliseconds"))

    def set_progress(self, value: float | None) -> None:
        if value is not None:
            value = round(max(0.0, min(100.0, value)), 1)
        if value != self.progress:
            self.progress = value
            self.dirty = True

    def set_title(self, title: str | None) -> None:
        if title and title != self.title:
            self.title = title[:300]
            self.dirty = True

    def add_file(self, path: str) -> None:
        if path in self.files:
            return
        self.file_count += 1
        if len(self.files) < MAX_FILES_KEPT:
            self.files.append(path)
        self.dirty = True

    def add_error(self, message: str) -> None:
        message = redact(message.strip())
        if message:
            self.errors = [*self.errors[-9:], message[:1000]]
            self.dirty = True


@dataclass
class Outcome:
    ok: bool
    error: str | None = None
    permanent: bool = False  # retrying won't help, e.g. HTTP 404
    # It runs again at once, as it is now, and that isn't a try: another tool took its link over
    # (Auto's next pick, its link not its tool's kind after all).
    again: bool = False
    until: str | None = None  # when it runs again, and that isn't one either: it couldn't start
    # Files that failed by something that's over by now, by their keys: its tool runs again for
    # them at once, once
    once_more: frozenset[str] = frozenset()
    # Its link, a file's by its name, led to a web page (curl's): where Auto picked its tool, one
    # with an extractor of its own for such links takes it over (``Hunches.page_instead``)
    page: bool = False


class Downloader:
    """Base class for downloader plugins. Subclasses override the hooks."""

    id: str = ""
    name: str = ""
    binary: str = ""
    homepage: str = ""
    description: str = ""
    options: tuple[OptionSpec, ...] = ()
    config: ConfigFile | None = None  # its config file, which its runs have and Settings edits
    also: tuple[str, ...] = ()  # other tools that its runs use, by those tools' config files
    # Options it no longer has, each with those it has now that take its value (none: it's
    # dropped): a request's, or a download's saved before, are as they would be now (upgrade).
    retired: dict[str, tuple[str, ...]] = {}
    # Options its listing goes by (an open directory's limits, a gallery's password): changed
    # for a download, its files are listed again; of those, the ones its runs don't go by (an
    # open directory's limits): a running one's tool goes on. And those its files' sizes go by
    # (yt-dlp's quality): looked up again (``JobManager.set_options``)
    lists_by: frozenset[str] = frozenset()
    lists_alone: frozenset[str] = frozenset()
    sized_by: frozenset[str] = frozenset()
    # Errors (besides HTTP statuses) that retrying can't fix, e.g. removed videos.
    permanent_errors: re.Pattern[str] | None = None
    can_list = False  # implements list_items()
    # The user's plugins, as Settings' editor has them: their folder in /config, and what's in it
    # (``api/plugins.py``): Python modules, yt-dlp's packages of them, or JSON. None: it takes
    # none.
    plugin_folder: tuple[str, ...] = ()
    plugin_kind: Literal["modules", "packages", "hosts"] | None = None
    skips = False  # leaves the files of ``RunContext.skip`` out of a run of everything
    # Its runs read their link's pages again, and download by the links found there, not by those
    # its listing found (gallery-dl's)
    reads_again = False
    # Its listing is the one file a job of it saved, once saved: to see and play in the file
    # picker, with nothing to choose (nor to look for again).
    one_file = False
    # Its listed files are named by their paths from the folder they all share ("photos/1.jpg"):
    # the file picker draws them under a heading for each folder.
    folders = False
    # Auto picks it on a hunch (an open directory, for a link to a folder): it may find that the
    # link isn't its kind after all (``Unsuited``), and give it to the tool Auto would pick next.
    tentative = False
    # Its site is asked what a link it has on a hunch is (``probe``), before it's downloaded,
    # rather than its files being listed (an open directory's)
    probes = False
    # Its title is looked up as it waits (``find_title``), from its first file: before a listing
    # of all of them names it. Not where a listing asks its site no more (MEGA's).
    quick_title = False
    # Its videos' clips are cut from another version than it downloads, a smaller one (yt-dlp's):
    # how big the one downloaded is, ``as_downloaded`` says
    clips_smaller = False
    # Its site counts what it sends against a transfer quota (MEGA's): its videos' clips aren't
    # cut ahead of time, only as the file picker asks for them (a downloaded one's are, from it).
    quota = False
    # It knows no file it saved before (curl's next name is "a (1).zip"): dl-ui notes the one
    # each link's download saved, and a download of the link has it already while it's there
    # as it was (``saved_stats``: its job's stats then).
    remembers_saved = False
    # Its downloads begin with a browser, and the user, who solves a captcha there (a file host's):
    # none starts by itself but one that has its link already (``queue.solving``)
    needs_solving = False
    # Its links serve one connection at a time (a file host's): a second one makes the host drop the
    # first. The download is paused while the end of its file is fetched (``queue.ends``).
    one_connection = False
    # Files a lookup (details_command) gets at once: other jobs' take turns between them.
    details_chunk = 50
    # Such parts of a job's files looked up at the same time (as there are turns to spare);
    # None: as many as its profile's lookups at once
    details_at_once: int | None = 2
    # What a run of it is at till it says so (``JobState.step``), where that takes a while
    begins: str | None = None
    version_args: tuple[str, ...] = ("--version",)  # what makes it print its version

    def upgrade(self, raw: dict[str, Any]) -> dict[str, Any]:
        """``raw`` with the options it no longer has (``retired``) as those it has now: one of
        those given too goes first."""
        retired = {"rate_limit": ()} | self.retired  # (every tool's, before 4.0)
        options = {key: value for key, value in raw.items() if key not in retired}
        for key, now in retired.items():
            if key in raw:
                for new in now:
                    options.setdefault(new, raw[key])
        return options

    def validate(self, raw: dict[str, Any] | None) -> Options:
        """The options given for a download, checked (see ``validate_options``), those it no
        longer has as it has them now (``upgrade``); and the tool's defaults."""
        return self.over(validate_options(self.options, self.upgrade(raw or {}), self.name))

    def over(self, own: dict[str, Any], said: Mapping[str, Any] | None = None) -> Options:
        """A download's ``own`` options, over what its config files say (``configured``)."""
        return Options(own, {spec.key: spec.default for spec in self.options} | dict(said or {}))

    # --- its config file --------------------------------------------------------------------------

    def configured(self, texts: Sequence[str]) -> dict[str, Any]:
        """What the texts of its config files, the later over the earlier, say of its options, and
        what else its command needs to know of them. Raises ValueError if they can't be read."""
        return {}

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        """Why it doesn't take a config file of this text, in its own words, as it's run on it, in a
        jail with no network that reads its folders in /config (``read``: the text may name another
        file there); None if it does (or isn't installed)."""
        return None

    def beaten(self, text: str, limit: int | None = None) -> list[int]:
        """The lines of a config file's text that do nothing, as dl-ui's own options for its runs go
        over them (with a speed limit, if there's one)."""
        return []

    def unknown(self, text: str, config_dir: Path) -> list[int] | None:
        """And those that do nothing as it doesn't know their settings, where it says nothing of
        that itself (``refuses_config``). None if that can't be told (it's being typed, say)."""
        return []

    async def asked(self, argv: list[str], read: Sequence[Path]) -> tuple[int, str]:
        """How a command of it that needs no network ends, and what it says."""
        what = f"{self.name}, asked about a config"
        jail = sandbox.Jail(to=frozenset(), read=(*self.installed_in(), *read), what=what)
        proc = await sandbox.spawn(
            argv,
            jail,
            env=scrubbed_env(dict(os.environ)) | {"COLUMNS": "1000"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), CHECKED)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return proc.returncode or 0, out.decode("utf-8", "replace").strip()

    def score(self, url: str) -> int:
        """How well this tool fits ``url``: 0 = can't, higher = better (Auto)."""
        return 0

    def lists_first(self, url: str) -> bool:
        """Whether its files are listed before it downloads them (it downloads only those it's
        named: a MEGA collection's, say), else when they're chosen."""
        return False

    def on_a_hunch(self, url: str) -> bool:
        """Whether Auto picks it for ``url`` on a hunch (``tentative``): the link may turn out not
        to be its kind, and then the tool Auto would pick next takes it (``Registry.fallback``)."""
        return self.tentative

    async def probe(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Probed | None:
        """Ask the site of a link it has on a hunch (``probes``) what it is: ``Probed`` if it's
        its kind, ``Unsuited`` if it isn't, None if the site didn't say. ``run`` is as for
        ``list_items``."""
        return None

    def taken(self, url: str, options: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """A link and its options (checked) as a job of it has them: what's an option here, but
        came in the link (its password), as that."""
        return url, options

    def refuses(self, url: str) -> str | None:
        """Why it can't take ``url`` at all (said as the job's added, rather than once it runs);
        None if it may."""
        return None

    def site(self, url: str) -> str | None:
        """What the site of ``url`` is called, where the tool knows better than its address."""
        return None

    def knows_site(self, url: str) -> bool:
        """Whether the tool has an extractor of its own for ``url``'s site (not a generic one,
        nor a link to a file). Where more than one does, Auto picks the best (``auto``)."""
        return False

    def works(self, url: str) -> bool:
        """Whether its extractor for ``url`` works, as far as it says itself: where it doesn't,
        another tool that knows the site goes before it (Auto)."""
        return True

    def takes(self, url: str) -> bool:
        """Whether it gets a link of a site that the user gives it (``auto.Preference``), whichever
        tool else knows it: by default, one that it knows itself."""
        return self.extracts(url)

    def extracts(self, url: str) -> bool:
        """Whether the tool has an extractor of its own for ``url``, even if that's named as a
        file is (``.../report.pdf``): for a link so named that led to a web page."""
        return self.knows_site(url)

    def environment(self, ctx: RunContext) -> dict[str, str]:
        """What the tool's runs get in their environment, besides what every tool gets."""
        return {}

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        """argv for one attempt. Always a list (no shell)."""
        raise NotImplementedError

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        """Consume one line of output (``stream`` is "out" or "err").

        Return True to keep the line out of the job log (progress noise), or a
        string to log instead of the line (e.g. a short summary).

        Plugins report the file they are on as ``stats.downloading`` (its keys), and how
        far they are with it as ``stats.file_bytes`` and ``stats.file_size`` (if known).
        """
        return None

    def poll(self, state: JobState, ctx: RunContext) -> None:
        """Update ``state`` with what the tool doesn't print, twice a second while it runs."""

    def comes(self, state: JobState) -> bool:
        """Whether its site has sent it any of a file in this run (of a tool with a ``quota``)."""
        return False

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item] | None:
        """The files a job would download, so that some can be skipped.

        ``run(argv)`` runs a command and returns its output; ``run(argv, lines=...)`` also
        gives each line of it to ``lines`` as it comes. ``found``, if given, takes the files
        new to the listing as they're found, in order, to be shown meanwhile (a tool that
        can't tell them before its listing ends needn't). None: this tool can't list (the
        job then always downloads everything).
        """
        return None

    async def find_title(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> str | None:
        """The job's title, looked up quickly (from the first file, not a whole listing)
        while it waits in the queue. ``run`` is as for ``list_items``."""
        return None

    def cut_short(self, ctx: RunContext) -> dict[str, int]:
        """Where its last listing stopped short, by its limits, each with how far it went
        (an open directory's: ``{"files": 100000}``); none if it didn't."""
        return {}

    def left_out(self, ctx: RunContext, said: list[str]) -> list[LeftOut]:
        """What its last listing couldn't tell of (``said``: its commands' lines, but their
        output): none if it went through all of its link."""
        return []

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        """The job's title, from what ``list_items`` found: a playlist's or gallery's
        name, or the only file's."""
        return None

    def done_keys(self, ctx: RunContext) -> set[str]:
        """Keys of the items this job has downloaded (or found on disk) so far."""
        return set()

    def newest_keys(self, ctx: RunContext) -> set[str]:
        """Keys of the item last in its record, where the tool writes that itself as it's done
        with each (before its own post-processing, which may move it: --exec): the one it may be
        at still, ahead of what's been read of what it says. None where it keeps no such record."""
        return set()

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        """A job's files as it downloaded them, from its tool's record of them and the disk
        alone, with nothing fetched: those still there, downloaded, each as big as it is and
        keyed and named as a listing would have it, in the order they came; then those its
        site no longer had (``gone_keys``), for a retry to try again. None: this tool can't
        tell (nor if none are there)."""
        return None

    def aliases(self, ctx: RunContext) -> dict[str, str]:
        """Other keys a listing may know downloaded files by, each with the key
        ``downloaded_items`` gave the file: a video by its link, say, where a listing has no
        id for it."""
        return {}

    def paths(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        """Where downloaded ``items`` are on disk, by key (of those found)."""
        return {}

    def sizes(self, ctx: RunContext, items: list[Item]) -> dict[str, int]:
        """The sizes on disk of downloaded ``items``, by key (of those found): a listing
        has only what the site said, if that."""
        found = {}
        for key, path in self.paths(ctx, items).items():
            if (size := size_in(path, ctx.download_dir)) is not None:
                found[key] = size
        return found

    def names(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        """Better names for downloaded ``items``, by key, from their files: of those listed
        without their titles (and not named since)."""
        return {}

    def whole(self, item: Item) -> bool:
        """Whether a listed file's picture is the file itself, fetched whole (no smaller one is
        known): fetched only if Settings has full images fetched, as that's downloading it; a
        chosen file's is kept as its download (``destination``)."""
        return False

    def destination(self, ctx: RunContext, item: Item) -> Path | None:
        """Where the tool would save a listed file whose picture is ``whole``."""
        return None

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        """The download's own folder in ``download_dir`` ("" for the top), from its listed
        ``items`` (if any) and already-``saved`` relative paths."""
        return common_folder(saved)

    def note_done(self, ctx: RunContext, keys: list[str]) -> None:
        """Record files dl-ui saved for the tool (whole pictures) as it records those it
        downloads, for ``done_keys`` and ``downloaded_items``."""

    def asks_with(
        self, item: Item, url: str, ctx: RunContext
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """What its site gave to go with its links, to ask for a listed file, or its picture, at
        ``url``: curl's options (cookies), over the job's, and headers."""
        return (), {}

    def own_picture(self, item: Item) -> bool:
        """Whether a listed file's picture is fetched by ``fetch_picture``, the tool's own way
        (MEGA's, encrypted), rather than from the URL its ``thumb`` is."""
        return False

    async def fetch_picture(self, item: Item, ctx: RunContext) -> bytes | None:
        """A listed file's picture (``own_picture``), as fetched (not decoded: dl-ui decodes it
        in a jail); None if it has none, for good. Raises OSError if it can't be fetched just
        now."""
        return None

    def previews(self, item: Item) -> bool:
        """Whether a listed file may be a video, which clips of can preview."""
        return False

    def listed_as(self, item: Item, options: Mapping[str, Any]) -> tuple[str, str | None] | None:
        """What a listed file is, where its name is a title rather than a file's name: its kind
        ("video" or "audio") and the extension its file is to have, if known. None: its name
        says."""
        return None

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """Where a listed video can be fetched from, for its clips; None if it has no video.
        ``run`` is as for ``list_items``; raising means: maybe next time."""
        return None

    def streams(self, item: Item) -> bool:
        """Whether a listed file can be streamed from its site (``stream_source``). By default, a
        video that is not downloaded and whose clips are cut from the remote file
        (``previews``)."""
        return not item.done and self.previews(item)

    async def stream_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> tuple[Media, str] | None:
        """Where a listed video can be streamed from, and its file extension. Returns None if it
        has no video, or no source to fetch it from. Raises Unstreamable if it cannot be streamed
        as a single file. ``run`` is as for ``list_items``."""
        media = await self.file_source(item, options, ctx, run)
        return (media, os.path.splitext(item.name)[1][1:].lower()) if media else None

    async def as_downloaded(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> dict[str, int] | Media | None:
        """A listed video as it's to be downloaded, where its clips are cut from another version
        (``clips_smaller``): how big its picture is (``width``, ``height``), if its site says;
        else where it can be fetched from, for it to say; None if neither. ``run`` is as for
        ``list_items``."""
        return None

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """Where a listed file can be fetched from, part by part: for what it says of itself, an
        archive's list of files, or its end as a run downloads it (``queue.ends``; ``state``:
        that run's, which may say what link it has it from). None where it can't say. ``run`` is
        as for ``list_items``."""
        return None

    def named(self, path: str, url: str, item: Item | None = None) -> str:
        """The name that the file a run of ``url``'s writes at ``path`` is to have, once it's
        saved: its listed one (``item``'s), if it has that; else as it's written."""
        return (item and item.name) or os.path.basename(path)

    def listed_source(self, item: Item, link: str = "") -> bool:
        """Whether a file's video (for its clips: ``preview_source``) and picture come from the
        links its listing found, which may expire (sites sign theirs): one turned down as if it
        had is found again by listing the job's files again. Not where its tool finds the video
        anew each time (a playlist's listed as a link to it: yt-dlp extracts it again). ``link``:
        its job's."""
        return False

    def listed_link(self, item: Item, link: str = "") -> bool:
        """Whether a file is asked for by any link that its listing found: its video's and its
        picture's, or its page's, which doesn't expire, but which a site may have made for who
        asked all the same: not for another profile, so (``RunContext.anothers``). ``link``: its
        job's."""
        return self.listed_source(item, link)

    def downloads_listed(self, item: Item, link: str = "") -> bool:
        """Whether a run downloads a file from the links its listing found, which may expire:
        found again by listing the job's files again before it runs, once they're old."""
        return self.listed_source(item, link) and not self.reads_again

    def gone_keys(self, ctx: RunContext) -> dict[str, str]:
        """Keys of the items whose site no longer has them, with why: they aren't
        downloaded again (until the job is retried by hand)."""
        lines = safefs.text(ctx.job_dir / _GONE, ctx.job_dir).split("\n")
        return dict(line.rsplit("\t", 1) for line in lines if "\t" in line)

    def note_gone(self, state: JobState, ctx: RunContext, key: str, why: str) -> None:
        """Record that a file failed because its site no longer has it (for parse_line)."""
        state.gone[key] = why = redact(" ".join(why.split()))
        with contextlib.suppress(OSError):  # (a link where the record goes: not kept, then)
            safefs.append(ctx.job_dir / _GONE, ctx.job_dir, f"{key}\t{why}\n")

    def failed_keys(self, ctx: RunContext) -> dict[str, tuple[int, str]]:
        """Keys of the items that failed to download, not for good (to try again), each with
        how many runs it failed in, and why it failed last."""
        found = {}
        for line in safefs.text(ctx.job_dir / _FAILED, ctx.job_dir).split("\n"):
            key, tries, why = [*line.rsplit("\t", 2), "", ""][:3]
            if tries.isdigit() and key:
                found[key] = int(tries), why
        return found

    def save_root(self, url: str) -> str | None:
        """Return the folder that a link's files go to, for a tool that names a file the same
        whichever link it comes from: two jobs then share a file if it has the same key in both,
        and this folder is the same (``JobManager.taken_files``). None if each link has files of
        its own."""
        return None

    def note_all_failed(
        self, state: JobState, ctx: RunContext, keys: Iterable[str], why: str
    ) -> None:
        """Record that several files failed for the same reason (see ``note_failed``)."""
        record = self.failed_keys(ctx)
        for key in keys:
            state.failed_files[key] = why
            record[key] = record.get(key, (0, ""))[0] + 1, why
        _write_failed(ctx, record)

    def note_failed(
        self, state: JobState, ctx: RunContext, key: str, why: str, tried: bool = True
    ) -> None:
        """Record that a file failed to download, not for good: its site may have it next time
        (for parse_line). A run counts once for a file, however often it failed in it; not at
        all (``tried`` false) where its site said to wait for all of them (MEGA's transfer
        quota): it's tried again then, however often that comes."""
        why = redact(" ".join(why.split())) or "Failed"
        first = key not in state.failed_files and tried
        state.failed_files[key] = why
        record = self.failed_keys(ctx)
        record[key] = record.get(key, (0, ""))[0] + first, why
        _write_failed(ctx, record)

    def prune_failed(self, ctx: RunContext) -> None:
        """Forget the files that failed that are downloaded now, or gone (``forget_failed``
        forgets them all)."""
        if record := self.failed_keys(ctx):
            left = _left(record, self.done_keys(ctx) | set(self.gone_keys(ctx)))
            if len(left) < len(record):
                _write_failed(ctx, left)

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """A command that finds what the listing lacked for ``items``, such as sizes,
        and a reader for its output lines that returns ``(item, {"size": ...})``, or
        ``(item, None)`` for one that couldn't be asked about just now (its server was busy):
        it's asked about again, after a pause.

        Runs in the background after listing, for the files without a size.
        """
        return None

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        """A title to show before the tool reports one."""
        return None

    def resumable(self, url: str, options: dict[str, Any], stats: dict[str, Any]) -> bool | None:
        """Whether the download, stopped, carries on where it was: False if the file it's on
        starts over, None if not known yet. yt-dlp and gallery-dl carry on what they can, and
        start a file over whose server sends all of it again: once one has (``ranges``
        false, which a run keeps), the job can't resume."""
        return stats.get("ranges") is not False

    def partial(self, ctx: RunContext, item: Item, state: JobState) -> str | None:
        """Where the tool is writing a listed file that it's downloading now (``state``: its
        run's), as far as it has it: its partial file. None where it can't say."""
        return None

    def plugins(self, config_dir: Path) -> list[str]:
        """The names of the user's plugins that the tool loads from its folder in ``config_dir``
        (/config), as they're there now; none for a tool that takes none."""
        return sorted(self.plugin_entries(config_dir), key=str.casefold)

    def plugin_entries(self, config_dir: Path) -> dict[str, Path]:
        """The user's plugins, by name, each where it is in its folder (``given_plugins``); none
        for a tool that takes none."""
        return {}

    def plugin_problems(self, config_dir: Path) -> dict[str, str]:
        """Of the user's Python plugins, those the tool can't load as they are (a module, or one of
        a package's, that doesn't compile): why, by name ("Line 2: invalid syntax")."""
        problems = {}
        for name, entry in self.plugin_entries(config_dir).items():
            modules = [entry] if entry.suffix == ".py" else []
            if entry.is_dir():  # (a package: its modules; a packed one's are read as it's loaded)
                modules = sorted(entry.rglob("*.py"))
            for module in modules:
                try:
                    compile(module.read_bytes(), module.name, "exec", dont_inherit=True)
                except SyntaxError as exc:
                    problems[name] = f"Line {exc.lineno}: {exc.msg}" if exc.lineno else exc.msg
                    break
                except (OSError, ValueError, RecursionError, MemoryError) as exc:
                    problems[name] = str(exc) or type(exc).__name__
                    break
        return problems

    def removed(self, url: str, stats: dict[str, Any], download_dir: Path) -> None:
        """The job is gone from the list: tidy up what was only ever its own and holds
        nothing (curl's empty file, which kept its name). Never its downloads."""

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """What the tool left of the files it didn't finish downloading that is there, by the
        keys of the files it's of: their partial files, as it names them, never a finished
        file. ``items``: the job's listed files not downloaded; ``stats``: its last run's
        (``downloading``: the files it was on). A removed job's go with it (but those of files
        another job may download yet). None by default."""
        return {}

    def adopt(
        self, url: str, options: dict[str, Any], paths: list[str], stats: dict[str, Any]
    ) -> dict[str, Any]:
        """Partial files of a removed download of the same link (``paths``), put back where it
        left them for a run of this one (``stats``: its last run's): what the run needs to know
        to carry on from them, as its stats. Nothing by default: the tools find theirs where
        they put them."""
        return {}

    def saved_stats(self, path: str) -> dict[str, Any]:
        """A job's stats once it has ``path``, its link's file, saved before (``remembers_saved``)
        as the run that saved it left them."""
        return {}

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        if returncode == 0:
            return Outcome(ok=True)
        files = len(state.gone) + len(state.failed_files)
        why = f"{self.name} exited with code {returncode}"
        if files and state.failed == files:  # only files failed (gone, or this time)
            why = next(reversed(state.failed_files.values()), why)  # (as the last one did)
            if self.done_keys(ctx):
                return Outcome(ok=True)  # the job has others: done, but those
            if not state.failed_files:  # all of them gone
                error = redact(
                    state.errors[-1] if state.errors else next(iter(state.gone.values()))
                )
                return Outcome(ok=False, error=error, permanent=True)
        error = redact(state.errors[-1] if state.errors else why)
        return Outcome(ok=False, error=error, permanent=self.is_permanent(error))

    def found_any(self, outcome: Outcome, state: JobState, ctx: RunContext) -> Outcome:
        """How a run ended: badly, if it went well through all of its link and found no file there
        (nor has one from before)."""
        some = ctx.selection is not None or ctx.skip or state.files or self.done_keys(ctx)
        if some or not outcome.ok:
            return outcome
        return Outcome(ok=False, error=NO_FILES, permanent=True)

    def is_permanent(self, error: str) -> bool:
        """Whether retrying can't fix ``error``: missing content, bad input and so on."""
        if match := _HTTP_STATUS.search(error):
            return int(match[1]) in PERMANENT_STATUS
        return bool(self.permanent_errors and self.permanent_errors.search(error))

    async def version(self) -> str | None:
        """The tool's version string, or None if it isn't installed."""
        proc = None
        try:
            proc = await sandbox.spawn(
                [find_binary(self.binary), *self.version_args],
                sandbox.Jail(to=frozenset(), what=f"{self.name}'s version"),
                env=scrubbed_env(dict(os.environ)),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
        except (OSError, TimeoutError):
            return None
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
        first = out.decode("utf-8", "replace").strip().splitlines()
        return self.parse_version(first[0]) if first else None

    def installed_in(self) -> tuple[Path, ...]:
        """Its folders, for its jail to read, where they aren't what every jail does (the system's,
        dl-ui's own environment, PATH's): an environment of its own, with its own Python."""
        return ()

    def status(self) -> dict[str, Any] | None:
        """How it is now, for Settings, where its version doesn't say it all: the ``parts`` that it
        runs on, each with its ``name``, its ``version`` (None: it isn't there), a page about that
        (``url``), and whether it's what's ``wrong``; whether its own is; and the ``problem``."""
        return None

    def parse_version(self, first_line: str) -> str:
        return first_line.strip()

    def release_notes(self, version: str) -> str | None:
        """A page with what's new in a version of it; None: none's known."""
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "homepage": self.homepage,
            "description": self.description,
            "config": self.config is not None,
            "can_list": self.can_list,
            "one_file": self.one_file,
            "folders": self.folders,
            "plugin_kind": self.plugin_kind,
            "options": [o.to_dict() for o in self.options],
        }


# --- helpers shared by plugins -------------------------------------------


def mended(said: Any) -> Any:
    """What a tool said in JSON, as text that can be written: half an emoji in it (a site that cuts
    a title short can leave one), which Python's json reads but no database, log or page takes,
    is "?"."""
    text = json.dumps(said, ensure_ascii=False)
    try:
        text.encode()
    except UnicodeEncodeError:
        return json.loads(text.encode("utf-8", "replace"))
    return said


def shared_names(paths: list[str]) -> dict[str, str]:
    """Files' names, from the folder they all share: "photos/1.jpg" of "Trip/photos/1.jpg",
    "1.jpg" of all of them in "Trip/photos" (megatools' and open-dir's records' paths)."""
    folders = [os.path.dirname(path) for path in paths]
    common = os.path.commonpath(folders) if folders and all(folders) else ""
    start = len(common) + 1 if common else 0
    return {path: path[start:] or path for path in paths}


def size_in(path: str | Path, folder: Path) -> int | None:
    """The size of the regular file at ``path`` (a tool's word for where it saved one), if it's in
    ``folder`` (the downloads) as it's written and as it's found (through links that stay in it
    alone), and not a link: a tool could name any file (dl-ui's database, say), or link to it,
    or to a folder it's in, whose size would be taken for a download's."""
    full = os.path.normpath(os.path.join(folder, path))
    if not full.startswith(os.path.join(os.path.normpath(folder), "")):
        return None
    try:
        info = safefs.lstat(Path(full), folder, safefs.LINKS)
    except (OSError, ValueError):
        return None
    return info.st_size if info is not None and stat.S_ISREG(info.st_mode) else None


def forget_gone(job_dir: Path) -> None:
    """Forget which files of a job were gone, to try them again."""
    safefs.unlink(job_dir / _GONE, job_dir)


def forget_failed(job_dir: Path) -> None:
    """Forget which files of a job failed, and how often: tried again by hand."""
    safefs.unlink(job_dir / _FAILED, job_dir)


def _left(record: dict[str, tuple[int, str]], but: set[str]) -> dict[str, tuple[int, str]]:
    return {key: failed for key, failed in record.items() if key not in but}


def _write_failed(ctx: RunContext, record: dict[str, tuple[int, str]]) -> None:
    """The record of the files that failed, as it is now (none: no record)."""
    with contextlib.suppress(OSError):  # (a link where the record goes: not kept, then)
        if not record:
            safefs.unlink(ctx.job_dir / _FAILED, ctx.job_dir)
            return
        lines = "".join(f"{key}\t{tries}\t{why}\n" for key, (tries, why) in record.items())
        safefs.write(ctx.job_dir / _FAILED, ctx.job_dir, lines)


def find_binary(name: str) -> str:
    """Prefer the tool installed next to this Python (same venv), then PATH."""
    local = os.path.join(os.path.dirname(sys.executable), name)
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return shutil.which(name) or name


# Has a tool's own code read a config file (yt-dlp's, cyberdrop-dl's), in its own Python
CONFIG_RUN = Path(__file__).with_name("config_run.py")
# The page that a download is to say it comes from: some sites have files for none but their own
REFERER = OptionSpec(
    "referer",
    "Referer",
    "text",
    "",
    advanced=True,
    placeholder="https://…",
    pattern=r"https?://[!-~]+",  # (as an address bar copies it: a header has ASCII alone)
    max_length=2000,
    help="Page to send as the referrer (some sites require their own)",
)


def limit_rate(ctx: RunContext) -> list[str]:
    """A run's speed limit, as the tools take it (curl can't read "1.5M": bytes per second)."""
    return ["--limit-rate", str(ctx.limit)] if ctx.limit else []


def firefox(
    kind: str,
    *links: str,
    page: str | None = None,
    own: Mapping[str, str] | None = None,
    part: bool = False,
    name: str = "",
) -> list[str]:
    """curl's start to ask for ``links`` as Firefox does (``look.curl``)."""
    argv, headers = look.curl(kind, *links, page=page, own=own, part=part, name=name)
    return [*argv, *header_args(headers)]


def fetch_args(
    ctx: RunContext,
    *links: str,
    kind: str = "script",
    own: Mapping[str, str] | None = None,
    part: bool = False,
) -> list[str]:
    """curl options to fetch a job's files (at ``links``) on the side (sizes, pictures, ``part`` of
    a video) as a page of its site would, in a browser: through the job's proxy, with its cookies;
    and with headers of the files' ``own`` (from the page that those name, if they do: told as
    ``look.asked_from`` has it). An FTP server's: as curl itself."""
    if any(link.lower().startswith(("ftp:", "ftps:")) for link in links):
        return [find_binary("curl"), "-q", *side_args(ctx)]
    own, page = look.asked_from({**ctx.headers, **(own or {})}, ctx.url)
    argv = firefox(kind, *links, page=page, own=own, part=part)
    return [*argv, *side_args(ctx)]


def side_args(ctx: RunContext) -> list[str]:
    """What follows, however it asks (``fetch_args``)."""
    argv = ["-sS", "--globoff", "--location", "--max-time", "30"]
    argv += ["--proto", "=http,https", "--proto-redir", "=http,https"]
    argv += curl_proxy_args(ctx.proxy and ctx.proxy.url)
    if ctx.cookies:
        argv += ["--cookie", str(ctx.cookies)]
    return [*argv, *ctx.own]


def header_args(headers: Mapping[str, str]) -> list[str]:
    """curl's options to send ``headers``, in a config file of their own: a command line is
    anyone's to read."""
    lines = [
        f"header = {curl_quoted(f'{name}: {value}')}\n"
        for name, value in headers.items()
        if "\r" not in name + value and "\n" not in name + value
    ]
    return ["-K", sandbox.Secret("headers.curlrc", "".join(lines))] if lines else []


_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._\-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

# Links to these go to curl (Auto). Not XML: podcast and video feeds (.xml, .rss) are
# yt-dlp's, which downloads their episodes rather than the feed.
DIRECT_EXTENSIONS = frozenset(
    """
    zip 7z rar tar gz tgz bz2 tbz2 xz txz zst lz lzma cab
    iso img dmg exe msi deb rpm apk appimage pkg jar whl bin
    pdf epub mobi azw3 cbz cbr djvu doc docx xls xlsx ppt pptx odt ods odp csv txt json
    mp4 mkv webm mov avi m4v wmv flv mp3 m4a flac wav ogg oga opus aac wma
    jpg jpeg png gif webp avif bmp tif tiff svg heic heif jxl
    torrent srt vtt ass
    """.split()
)


class Folders:
    """Which of ``paths`` are files, in ``root`` (the downloads) alone, through links that stay
    in it (``safefs``): its tools write it, and name these paths. A folder that many are in
    (``LISTED``) is listed once, as it's first asked about, as a network share answers one
    listing much faster than a question for each of thousands of files; the others are asked
    about alone, as is a name a listing hasn't (a share that ignores case has it by another),
    a link, and any in a folder that can't be listed (one that can only be gone into)."""

    LISTED = 64  # files asked about in a folder, from which it's listed

    def __init__(self, paths: Iterable[str], root: Path) -> None:
        self._root = root
        self._asked = collections.Counter(os.path.dirname(path) for path in paths)
        self._listed: dict[str, dict[str, str] | None] = {}
        self._gone: set[str] = set()

    def _names(self, folder: str) -> dict[str, str] | None:
        """What's in the folder by name (``safefs.listed``; nothing if it's gone); None if it
        can't be listed."""
        if folder not in self._listed:
            try:
                listed = safefs.listed(Path(folder), self._root)
            except OSError:
                listed = None
            else:
                if listed is None:
                    listed = {}
                    self._gone.add(folder)
            self._listed[folder] = listed
        return self._listed[folder]

    def is_file(self, path: str) -> bool:
        """As ``os.path.isfile``, in the downloads alone."""
        folder, name = os.path.split(path)
        if self._asked[folder] < self.LISTED:
            return safefs.is_file(Path(path), self._root)
        names = self._names(folder)
        if folder in self._gone:
            return False  # (and so are its files)
        if names is not None and (kind := names.get(name)) not in (None, safefs.LINK):
            return kind == safefs.FILE
        return safefs.is_file(Path(path), self._root)

    def starting(self, folder: str, prefix: str) -> list[str]:
        """The names in ``folder`` that start with ``prefix``, as listed (as ``glob`` has
        them, of a pattern that does)."""
        names = self._names(folder)
        if names is None:
            return []
        return [name for name in names if name.startswith(prefix)]


def url_basename(url: str) -> str:
    """Last path segment of a URL, percent-decoded ('' if none), as a file name: a slash or
    backslash it decodes to (``%2F``) can't make it a path, so only what follows the last
    one is kept, without control characters; '.' and '..' are none."""
    path = urlsplit(url).path
    name = unquote(path.rsplit("/", 1)[-1]) if path else ""
    name = _CONTROL.sub("", re.split(r"[/\\]", name)[-1]).strip()
    return "" if name in (".", "..") else name


def url_extension(url: str) -> str:
    name = url_basename(url)
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def is_direct_file_url(url: str) -> bool:
    return url_extension(url) in DIRECT_EXTENSIONS


def is_web_url(url: str) -> bool:
    """Whether ``url`` is a web (http or https) link (not an FTP one, say)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


# A link's credentials (``user:password@``) are its server's alone: a tool that would pass them on
# (as a Referer, or to another server it's sent to) is told the link without them, and given them
# apart, for that server (curl's ``credentials``, gallery-dl's ``basic_auth``). yt-dlp keeps them
# to it itself.


def without_credentials(url: str) -> str:
    """``url`` without its credentials (``user:password@``), all else as it is."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def same_server(url: str, other: str) -> bool:
    """Whether two links are on one server (scheme, host and port: credentials aside)."""
    try:
        a, b = urlsplit(url.strip()), urlsplit(other.strip())
        return (a.scheme.lower(), a.hostname, a.port) == (b.scheme.lower(), b.hostname, b.port)
    except ValueError:  # (a port out of range)
        return False


def basic_auth(url: str) -> str | None:
    """The ``Authorization`` header that ``url``'s credentials (``user:password@``) make; None
    for a link without them."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.username is None:
        return None
    user = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
    return f"Basic {base64.b64encode(user.encode()).decode()}"


def fit_name(name: str, limit: int = 200) -> str:
    """``name`` cut to ``limit`` bytes (file systems allow 255), keeping its extension."""
    if len(name.encode()) <= limit:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, ext = name, ""
    room = limit - len(ext.encode()) - (1 if ext else 0)
    cut = stem.encode()[:room].decode("utf-8", "ignore")
    return f"{cut}.{ext}" if ext else cut


def safe_segment(text: str, fallback: str = "unknown") -> str:
    """A string usable as a single folder name."""
    cleaned = _SAFE_SEGMENT.sub("-", text).strip(".-")
    return cleaned[:80] or fallback


PLUGINS = "plugins"  # in /config/cache: what dl-ui gives the tools of their plugins (given_plugins)
SKIPPED = "skipped.json"  # there: the plugins not loaded, by tool (upstream.py)


def skipped_plugins(config_dir: Path, tool: str) -> frozenset[str]:
    """The user's plugins of a tool that aren't loaded, by name: those whose bugs are all fixed
    in the tool installed (``upstream`` notes them)."""
    try:
        found = json.loads((config_dir / "cache" / PLUGINS / SKIPPED).read_text("utf-8"))
        return frozenset(name for name in found.get(tool, ()) if isinstance(name, str))
    except (OSError, ValueError, AttributeError, TypeError):
        return frozenset()


def given_plugins(
    tool: str, folder: Path, entries: Callable[[Path], dict[str, Path]], config_dir: Path
) -> Path:
    """The folder of the user's plugins that a tool's runs load: theirs (``folder``, holding
    ``entries``), or, while some of them aren't loaded (``skipped_plugins``), a folder of links
    to the others, made once by dl-ui where the tools can't write:
    ``/config/cache/plugins/<tool>-<hash of them>``."""
    if not (skipped := skipped_plugins(config_dir, tool)):
        return folder
    found = entries(folder)
    kept = sorted(name for name in found if name not in skipped)
    if len(kept) == len(found):
        return folder
    names = "\0".join(f"{name}\0{found[name]}" for name in kept)
    given = (
        config_dir / "cache" / PLUGINS / f"{tool}-{hashlib.sha256(names.encode()).hexdigest()[:12]}"
    )
    if not given.is_dir():
        given.parent.mkdir(parents=True, exist_ok=True)
        made = given.parent / f".{given.name}-{secrets.token_hex(4)}"
        made.mkdir()
        for name in kept:
            os.symlink(found[name], made / found[name].name)
        try:
            os.rename(made, given)
        except OSError:  # (made meanwhile, for another run)
            shutil.rmtree(made, ignore_errors=True)
    return given


def host_folder(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    host = host.removeprefix("www.")
    return safe_segment(host)


def common_folder(paths: Iterable[str]) -> str | None:
    """The deepest folder holding every relative path in ``paths`` ("" for the top), or None."""
    dirs = [
        os.path.dirname(p)
        for p in paths
        if p and not os.path.isabs(p) and p != ".." and not p.startswith("../")
    ]
    if not dirs:
        return None
    if "" in dirs:
        return ""
    common = os.path.commonpath(dirs)
    return "" if common == "." else common


def downloaded_path(tool: Downloader, ctx: RunContext, item: Item) -> Path | None:
    """Where a downloaded file is, if it's still there, in the download folder."""
    found = tool.paths(ctx, [item]).get(item.key)
    path = Path(found).resolve() if found else None
    inside = path and path.is_relative_to(ctx.download_dir.resolve())
    return path if inside and path.is_file() else None
