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

import cssselect

from dlui.domains import domain_of

log = logging.getLogger(__name__)

PLUGINS = Path("file-host", "plugins")  # in /config
# dl-ui's: the rest, the browser's
OURS = ("name", "links", "between", "parallel", "alone", "no_resume", "like", "notes")
BROWSER = ("pages", "file", "title", "captcha", "steps")
CAPTCHA = ("box", "within", "typing")
DEEDS = ("press", "close", "limit", "gone", "refused")
ENDS = ("limit", "gone", "refused")
WORDS = ("wait", "limit", "gone", "refused")
STEP_KEYS = ("name", "on", "says", "wait", "in", "alone", "seconds", *DEEDS)
STEP_PATTERNS = ("on", "says", "wait", "limit", "gone", "refused")
STEP_SELECTORS = ("press", "close", "in")
LONGEST = 7 * 86400  # seconds between two downloads
LONGEST_NAME = 40  # characters
MOST_PARALLEL = 20  # downloads at once
MOST_TEXT = 4000  # characters in a pattern or selector
MOST_STEPS = 100
BIGGEST = 1 << 20  # bytes of a plugin
TOO_BIG = f"file exceeds {BIGGEST >> 20} MB"
# A link that ends as a file's name does (not as a page's), with ".html" after it or not
_NAMED = re.compile(
    r"/(?P<name>[^/?#]+?\.(?!html?\b|php|aspx?\b)\w{2,5})(\.html?)?/?([?#]|$)", re.I
)
_WS = re.compile(r"[ \t\r\n]*")
_DECODER = json.JSONDecoder()


class NotOne(ValueError):
    """A plugin that isn't one: what's wrong with it (and where in its JSON, ``at``)."""

    def __init__(self, message: str, at: tuple[str | int, ...] = ()) -> None:
        super().__init__(message)
        self.at = at


def python_pattern(pattern: str) -> str:
    """A plugin's pattern, for Python: its named groups are written as JavaScript writes them."""
    return re.sub(r"\(\?<(?=[A-Za-z_])", "(?P<", pattern)


def _known(
    given: dict[str, Any], where: str, fields: tuple[str, ...], at: tuple[str | int, ...] = ()
) -> None:
    if more := [str(key) for key in given if key not in fields]:
        prefix = f"{where} has " if where else ""
        raise NotOne(f"{prefix}unknown keys: {', '.join(more)}", (*at, more[0]))


def _text(given: object, where: str, at: tuple[str | int, ...]) -> str:
    if not isinstance(given, str) or not 0 < len(given) <= MOST_TEXT:
        raise NotOne(f"{where} must be a non-empty string", at)
    return given


def _seconds(given: object, where: str, at: tuple[str | int, ...]) -> float | None:
    if given is None:
        return None
    if isinstance(given, bool) or not isinstance(given, int | float) or not 0 < given <= LONGEST:
        raise NotOne(f"{where} must be a number of seconds (at most one week)", at)
    return float(given)


def _pattern(
    given: object, where: str, at: tuple[str | int, ...], *, strict: bool = False
) -> re.Pattern[str] | None:
    text = _text(given, where, at)
    try:
        return re.compile(python_pattern(text), re.I)
    except re.error as exc:
        if not strict and "look-behind" in str(exc):
            return None
        raise NotOne(f"invalid {where} pattern: {exc}", at) from None


def _selector(given: object, where: str, at: tuple[str | int, ...]) -> str:
    """A CSS selector, validated by ``cssselect``'s parser."""
    text = _text(given, where, at)
    if not text.strip():
        raise NotOne(f"{where} must be a non-empty CSS selector", at)
    try:
        cssselect.parse(text)
    except cssselect.SelectorSyntaxError as exc:
        raise NotOne(f"invalid {where} selector: {exc}", at) from None
    except RecursionError:
        raise NotOne(f"invalid {where} selector: nested too deeply", at) from None
    return text


def _captcha(given: object) -> None:
    if given is None:
        return
    if not isinstance(given, dict):
        raise NotOne('"captcha" must be an object', ("captcha",))
    _known(given, '"captcha"', CAPTCHA, ("captcha",))
    if given.get("box") is not None:
        _selector(given["box"], '"captcha": box', ("captcha", "box"))
    _seconds(given.get("within"), '"captcha": within', ("captcha", "within"))
    if "typing" in given and given["typing"] is not None and not isinstance(given["typing"], bool):
        raise NotOne('"captcha": typing must be true or false', ("captcha", "typing"))


def _step(given: object, index: int) -> None:
    at: tuple[str | int, ...] = ("steps", index)
    where = f"step {index + 1}"
    if not isinstance(given, dict):
        raise NotOne(f"{where} must be an object", at)
    if isinstance(given.get("name"), str) and given["name"].strip():
        where = f"{where} ({given['name']})"
    _known(given, where, STEP_KEYS, at)
    deeds = [deed for deed in DEEDS if deed in given]
    if len(deeds) > 1 or not (deeds or "wait" in given):
        raise NotOne(f"{where} must have exactly one action: {', '.join(DEEDS)} or wait", at)
    ends = [kind for kind in ENDS if kind in given]
    if "in" in given and not any(key in given for key in WORDS):
        raise NotOne(f"{where}: in requires one of {', '.join(WORDS)}", (*at, "in"))
    if "says" in given and not any(key in given for key in ("press", "close")):
        raise NotOne(f"{where}: says requires press or close", (*at, "says"))
    if "seconds" in given and "limit" not in given:
        raise NotOne(f"{where}: seconds requires limit", (*at, "seconds"))
    if "wait" in given and ends:
        raise NotOne(f"{where}: wait cannot be combined with {', '.join(ends)}", (*at, "wait"))
    if "alone" in given and ends:
        raise NotOne(f"{where}: alone cannot be combined with {', '.join(ends)}", (*at, "alone"))
    if "alone" in given and not isinstance(given["alone"], bool):
        raise NotOne(f"{where}: alone must be true or false", (*at, "alone"))
    if "seconds" in given:
        _seconds(given["seconds"], f"{where}: seconds", (*at, "seconds"))
    if "name" in given and (not isinstance(given["name"], str) or not given["name"].strip()):
        raise NotOne(f"{where}: name must be a non-empty string", (*at, "name"))
    for key in given:
        if key in ("alone", "seconds", "name"):
            continue
        if key in STEP_PATTERNS:
            _pattern(given[key], f"{where}: {key}", (*at, key))
        elif key in STEP_SELECTORS:
            _selector(given[key], f"{where}: {key}", (*at, key))
        else:
            _text(given[key], f"{where}: {key}", (*at, key))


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
        """One as its file has it: both dl-ui's keys and the browser's validated."""
        _known(given, "", (*OURS, *BROWSER))
        missing = [key for key in ("name", "links", "pages") if key not in given]
        if missing:
            raise NotOne(f"missing {', '.join(json.dumps(key) for key in missing)}")
        links = _pattern(given["links"], '"links"', ("links",), strict=True)
        assert links is not None
        name = given.get("name")
        between = 0 if given.get("between") is None else given["between"]
        parallel = 1 if given.get("parallel") is None else given["parallel"]
        alone = False if given.get("alone") is None else given["alone"]
        no_resume = False if given.get("no_resume") is None else given["no_resume"]
        if not isinstance(name, str) or not name.strip():
            raise NotOne('missing "name"', ("name",))
        if len(name.strip()) > LONGEST_NAME:
            raise NotOne(f'"name" must be at most {LONGEST_NAME} characters', ("name",))
        if type(between) not in (int, float) or not 0 <= between <= LONGEST:
            raise NotOne('"between" must be a number of seconds (at most one week)', ("between",))
        if type(parallel) is not int or not 1 <= parallel <= MOST_PARALLEL:
            raise NotOne(
                f'"parallel" must be a whole number from 1 to {MOST_PARALLEL}', ("parallel",)
            )
        if not isinstance(alone, bool):
            raise NotOne('"alone" must be true or false', ("alone",))
        if not isinstance(no_resume, bool):
            raise NotOne('"no_resume" must be true or false', ("no_resume",))
        if "notes" in given and given["notes"] is not None and not isinstance(given["notes"], str):
            raise NotOne('"notes" must be a string', ("notes",))
        _pattern(given["pages"], '"pages"', ("pages",))
        if (files := given.get("file")) is not None:
            if not isinstance(files, list):
                raise NotOne('"file" must be a list of patterns', ("file",))
            for i, pattern in enumerate(files):
                _pattern(pattern, f'"file" [{i + 1}]', ("file", i))
        if given.get("title") is not None:
            _selector(given["title"], '"title"', ("title",))
        _captcha(given.get("captcha"))
        if (steps := given.get("steps")) is not None:
            if not isinstance(steps, list) or len(steps) > MOST_STEPS:
                raise NotOne(f'"steps" must be a list of at most {MOST_STEPS} steps', ("steps",))
            for i, step in enumerate(steps):
                _step(step, i)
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


def _skip(text: str, pos: int) -> int:
    found = _WS.match(text, pos)
    return found.end() if found else pos


def _line(text: str, at: tuple[str | int, ...]) -> int | None:
    """The 1-based line number of a key or list item in JSON ``text``, or None if not found."""
    if not at:
        return None
    try:
        pos = _skip(text, 0)
        for depth, part in enumerate(at):
            last = depth == len(at) - 1
            if isinstance(part, str):
                if pos >= len(text) or text[pos] != "{":
                    return None
                pos = _skip(text, pos + 1)
                while pos < len(text) and text[pos] != "}":
                    key_pos = pos
                    key, pos = _DECODER.raw_decode(text, pos)
                    pos = _skip(text, pos)
                    if pos >= len(text) or text[pos] != ":":
                        return None
                    pos = _skip(text, pos + 1)
                    if key == part:
                        if last:
                            return text.count("\n", 0, key_pos) + 1
                        break
                    _, pos = _DECODER.raw_decode(text, pos)
                    pos = _skip(text, pos)
                    if pos < len(text) and text[pos] == ",":
                        pos = _skip(text, pos + 1)
                else:
                    return None
            else:
                if pos >= len(text) or text[pos] != "[":
                    return None
                pos = _skip(text, pos + 1)
                for index in range(part + 1):
                    if pos >= len(text) or text[pos] == "]":
                        return None
                    if index == part:
                        if last:
                            return text.count("\n", 0, pos) + 1
                        break
                    _, pos = _DECODER.raw_decode(text, pos)
                    pos = _skip(text, pos)
                    if pos < len(text) and text[pos] == ",":
                        pos = _skip(text, pos + 1)
    except (ValueError, IndexError, RecursionError):
        return None
    return None


def _with_line(exc: NotOne, text: str | None) -> str:
    """``exc``'s message, with the line number in ``text`` when it can be placed there."""
    if not text:
        return str(exc)
    line = _line(text, exc.at)
    if line is None and exc.at:
        line = _line(text, ("like",))
    return f"{exc} (line {line})" if line else str(exc)


def _parse(text: str) -> dict[str, Any]:
    """Parse a plugin file's JSON text; raises ``NotOne`` with a line number on syntax errors."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise NotOne(f"Invalid JSON: {exc.msg} (line {exc.lineno})") from None
    except RecursionError:
        raise NotOne("Invalid JSON: nesting too deep") from None
    if not isinstance(parsed, dict):
        raise NotOne("top level must be an object")
    return parsed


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
    texts: dict[str, str] = {}
    wrong = {}
    for id_, (path, size, _) in files.items():
        try:
            if size > BIGGEST:
                raise NotOne(TOO_BIG)
            texts[id_] = text = path.read_text("utf-8")
            given[id_] = _parse(text)
        except (OSError, NotOne) as exc:
            given.pop(id_, None)
            wrong[id_] = str(exc)
    made, more = _made(given, texts)
    return made, wrong | more


def _resolve(id_: str, given: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], set[str]]:
    """Merge ``id_`` with any plugins it is ``like`` (raising ``NotOne`` on missing or cyclic
    references), and return the merged object along with all ancestor ids."""
    chain: list[dict[str, Any]] = []
    seen: list[str] = [id_]
    cur = given[id_]
    while (like := cur.get("like")) is not None:
        if not isinstance(like, str) or like not in given:
            raise NotOne(
                f'"like": no plugin named {json.dumps(like, ensure_ascii=False)}', ("like",)
            )
        if like in seen:
            raise NotOne(f'"like": cycle through {json.dumps(like, ensure_ascii=False)}', ("like",))
        chain.append(cur)
        seen.append(like)
        cur = given[like]
    chain.append(cur)
    merged: dict[str, Any] = {}
    for part in reversed(chain):
        merged |= part
    return merged, set(seen)


def _made(
    given: dict[str, dict[str, Any]], texts: dict[str, str] | None = None
) -> tuple[dict[str, Host], dict[str, str]]:
    """The hosts of what plugins' files have, and those that aren't: why. One that's ``like``
    another has all of that one's but what it says itself (a site of the same system's)."""
    made, wrong = {}, {}
    for id_ in given:
        try:
            merged, _ = _resolve(id_, given)
            made[id_] = Host.made(id_, merged)
        except NotOne as exc:
            wrong[id_] = _with_line(exc, (texts or {}).get(id_))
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

    def edited(self, plugin: str, text: str, config_dir: Path | None = None) -> dict[str, Host]:
        """The hosts that go by a plugin, by their names, as they'd be if it had that text: its own,
        and those of the plugins that are like it. A NotOne if it's no plugin."""
        if not plugin or plugin[0] == "." or re.search(r"[/\x00]", plugin):
            raise NotOne("invalid name")  # (none that's there has one like it)
        if len(text.encode()) > BIGGEST:
            raise NotOne(TOO_BIG)
        own = _parse(text)
        if config_dir is not None:
            self.look(config_dir)
        given: dict[str, dict[str, Any]] = {}
        texts: dict[str, str] = {plugin: text}
        for id_, (path, size, _) in self._files.items():
            if id_ == plugin or size > BIGGEST:
                continue
            with contextlib.suppress(OSError, NotOne):
                raw = path.read_text("utf-8")
                given[id_] = _parse(raw)
                texts[id_] = raw
        given[plugin] = own
        made, wrong = _made(given, texts)
        if plugin not in made:
            raise NotOne(wrong.get(plugin, "top level must be an object"))
        mine = []
        for id_ in made:
            _, lineage = _resolve(id_, given)
            if plugin in lineage:
                mine.append(id_)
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
