"""File hosts, each by its plugin: which links are its, how long it wants between two free
downloads, and how to go about its pages, which is the browser's to do (docs/BROWSER.md,
*Plugins*). dl-ui comes with none: they're the user's plugins, a file each
(``/config/file-host/plugins/<host>.json``), taken as they are whenever they're needed, so that one
just mended is the one tried.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from dlui.domains import domain_of

log = logging.getLogger(__name__)

PLUGINS = Path("file-host", "plugins")  # in /config
# dl-ui's: the rest, the browser's
OURS = ("name", "links", "between", "parallel", "alone", "no_resume", "like", "notes")
LONGEST = 7 * 86400  # seconds between two downloads
LONGEST_NAME = 40  # characters
MOST_PARALLEL = 20  # downloads at once
BIGGEST = 1 << 20  # bytes of a plugin
TOO_BIG = f"file exceeds {BIGGEST >> 20} MB"
# A link that ends as a file's name does (not as a page's), with ".html" after it or not
_NAMED = re.compile(
    r"/(?P<name>[^/?#]+?\.(?!html?\b|php|aspx?\b)\w{2,5})(\.html?)?/?([?#]|$)", re.I
)


class NotOne(ValueError):
    """A plugin that isn't one: what's wrong with it."""


def python_pattern(pattern: str) -> str:
    """A plugin's pattern, for Python: its named groups are written as JavaScript writes them."""
    return re.sub(r"\(\?<(?=[A-Za-z_])", "(?P<", pattern)


@dataclass(frozen=True)
class Host:
    id: str  # its file's name, without .json
    name: str  # as the host writes it
    links: re.Pattern[str]  # with what a link is of in its group ``id``, and its file's ``name``
    between: float  # seconds from one free download's start to the next's, through an address
    parallel: int  # how many of them it lets an address have at once
    alone: bool  # it mostly asks for nothing that's seen: its downloads start by themselves
    no_resume: bool  # it never sends part of a file, so a stopped download starts over
    plugin: dict[str, Any] | None  # the browser's (None: there's none, the user does it by hand)

    @classmethod
    def unknown(cls, url: str) -> Host:
        """The host of a link that no plugin is for, by its domain. What ends as a file's name does
        is taken for its file's."""
        site = domain_of(urlsplit(url).hostname or "")
        return cls(site, site, _NAMED, 0, 1, alone=False, no_resume=False, plugin=None)

    @classmethod
    def made(cls, id_: str, given: dict[str, Any]) -> Host:
        """One as its file has it. What's the browser's in it, the browser checks."""
        if "links" not in given:
            raise NotOne('missing "links"')
        if not isinstance(given["links"], str):
            raise NotOne('"links" must be a string')
        try:
            links = re.compile(python_pattern(given["links"]), re.I)
        except re.error as exc:
            raise NotOne(f'invalid "links" pattern: {exc}') from None
        name, between, parallel = (
            given.get("name"),
            given.get("between", 0),
            given.get("parallel", 1),
        )
        alone, no_resume = given.get("alone", False), given.get("no_resume", False)
        if not isinstance(name, str) or not name.strip():
            raise NotOne('missing "name"')
        if len(name.strip()) > LONGEST_NAME:
            raise NotOne(f'"name" must be at most {LONGEST_NAME} characters')
        if type(between) not in (int, float) or not 0 <= between <= LONGEST:
            raise NotOne('"between" must be a number of seconds (at most one week)')
        if type(parallel) is not int or not 1 <= parallel <= MOST_PARALLEL:
            raise NotOne(f'"parallel" must be a whole number from 1 to {MOST_PARALLEL}')
        if not isinstance(alone, bool):
            raise NotOne('"alone" must be true or false')
        if not isinstance(no_resume, bool):
            raise NotOne('"no_resume" must be true or false')
        plugin = {key: value for key, value in given.items() if key not in OURS}
        return cls(id_, name.strip(), links, float(between), parallel, alone, no_resume, plugin)

    def of(self, url: str) -> dict[str, str | None] | None:
        """What a link of this host's says (its pattern's groups); None for another's."""
        found = self.links.search(url.strip())
        return found and found.groupdict()

    def file_name(self, url: str) -> str | None:
        """Its file's name, where the link says it."""
        name = re.split(r"[/\\]", unquote((self.of(url) or {}).get("name") or ""))[-1]
        return re.sub(r"[\x00-\x1f\x7f]", "", name).strip() or None


def _files(folder: Path) -> dict[str, tuple[Path, int, int]]:
    """The files of plugins in a folder, by their names: each with its size and when it changed."""
    found = {}
    try:
        for path in sorted(folder.iterdir()):
            if path.suffix == ".json" and path.name[0] != "." and path.is_file():
                info = path.stat()
                found[path.stem] = (path, info.st_size, info.st_mtime_ns)
    except OSError:  # (no such folder)
        pass
    return found


def _read(files: dict[str, tuple[Path, int, int]]) -> tuple[dict[str, Host], dict[str, str]]:
    """The hosts of those files, and those that aren't plugins: why."""
    given: dict[str, dict[str, Any]] = {}
    wrong = {}
    for id_, (path, size, _) in files.items():
        try:
            if size > BIGGEST:
                raise NotOne(TOO_BIG)
            given[id_] = json.loads(path.read_text("utf-8"))
            if not isinstance(given[id_], dict):
                raise NotOne("top level must be an object")
        except (OSError, ValueError, RecursionError) as exc:
            given.pop(id_, None)
            wrong[id_] = str(exc)
    made, more = _made(given)
    return made, wrong | more


def _made(given: dict[str, dict[str, Any]]) -> tuple[dict[str, Host], dict[str, str]]:
    """The hosts of what plugins' files have, and those that aren't: why. One that's ``like``
    another has all of that one's but what it says itself (a site of the same system's)."""
    made, wrong = {}, {}
    for id_, own in given.items():
        like = own.get("like")
        try:
            if like is not None and not (isinstance(like, str) and like in given):
                raise NotOne(f'"like": no plugin named {json.dumps(like, ensure_ascii=False)}')
            made[id_] = Host.made(id_, {**given.get(like, {}), **own} if like else own)
        except NotOne as exc:
            wrong[id_] = str(exc)
    return made, wrong


class Hosts:
    """Those there's a plugin for."""

    def __init__(self) -> None:
        self.plugins: list[str] = []  # their files' names
        self.wrong: dict[str, str] = {}  # those of them that aren't plugins: why
        self._all: dict[str, Host] = {}
        self._folder: Path | None = None
        self._files: dict[str, tuple[Path, int, int]] = {}  # as they were read
        self._looked = 0.0

    def __iter__(self) -> Iterator[Host]:
        return iter(self._all.values())

    def look(self, config_dir: Path | None = None) -> None:
        """Take the plugins as they are now, in ``config_dir``; without it, where they were, if
        they weren't looked at this very second (as it's asked for each link)."""
        if config_dir is not None:
            self._folder = config_dir / PLUGINS
        elif self._folder is None or time.monotonic() - self._looked < 1:
            return
        self._looked = time.monotonic()
        if (files := _files(self._folder)) == self._files:
            return
        made, wrong = _read(files)
        for id_, why in wrong.items():
            if wrong != self.wrong:
                log.warning("Invalid plugin %s: %s", files[id_][0], why)
        self._all, self.wrong, self.plugins, self._files = made, wrong, sorted(files), files

    def edited(self, plugin: str, text: str) -> dict[str, Host]:
        """The hosts that go by a plugin, by their names, as they'd be if it had that text: its own,
        and those of the plugins that are like it. A NotOne if it's no plugin."""
        if not plugin or plugin[0] == "." or re.search(r"[/\x00]", plugin):
            raise NotOne("invalid name")  # (none that's there has one like it)
        if len(text.encode()) > BIGGEST:
            raise NotOne(TOO_BIG)
        given = {}
        for id_, (path, *_) in self._files.items():
            with contextlib.suppress(OSError, ValueError, RecursionError):
                given[id_] = json.loads(path.read_text("utf-8"))
        try:
            given[plugin] = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise NotOne(str(exc)) from None
        made, wrong = _made({id_: own for id_, own in given.items() if isinstance(own, dict)})
        if plugin not in made:
            raise NotOne(wrong.get(plugin, "top level must be an object"))
        mine = [id_ for id_ in made if plugin in (id_, given[id_].get("like"))]
        return {id_: made[id_] for id_ in mine}

    def of(self, url: str) -> Host | None:
        """The host a link is of; None if there's no plugin for it."""
        return next((host for host in self if host.of(url) is not None), None)

    def file(self, url: str) -> str | None:
        """What a link is of, however it's written ("host 1f0…"), where its host's plugin says
        which part of it that is."""
        host = self.of(url)
        id_ = host and (host.of(url) or {}).get("id")
        return f"{host.id} {id_}" if host and id_ else None


KNOWN = Hosts()
