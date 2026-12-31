"""dl-ui's browser: a container of its own (its driver: src/dlui_browser), which opens a file host's
link, has the user solve its captcha, and hands over the request for the file. This is dl-ui's end
of the line between them, as docs/BROWSER.md has it (*Communication protocol*): a local socket in a
folder they share, that dl-ui listens on and the container connects to; JSON, a line each.

What the container says is a web page's word, more or less: it's taken as that.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import math
import os
import platform
import re
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

from dlui import RELEASES
from dlui.filehosts.screen import Box, Screen, Watcher
from dlui.machine import Usage

log = logging.getLogger(__name__)

# File hosts' own version, as open-dir has one: a release that changes what dl-ui does for them
# raises the second number, once. The browser's image has its own (``dlui_browser.protocol``). They
# work together if the first number is the same in both: it's raised where both have to be updated.
VERSION = "2.0"
CONTROL = "control.sock"
LINE = 16 << 20  # bytes the container may say at once (a page given up on, with its picture)
STALE = 35  # days after which its Firefox is behind (a new one comes every two weeks)
GOODBYE = 20  # seconds a browser may take to go, told to
FRESH = 5  # seconds for which the container's last usage report counts as current
READS = 5  # seconds a browser may take to say what its page says at a place
# What's outlined on its page: what its plugin does, waits for or ended by; and, once it's
# the user's, its countdown, and what may be its host's limit or say that the file's gone
MARKS = ("press", "close", "captcha", "count", "limit", "gone", "refused")
_MACHINES = ("x86_64", "AMD64")  # that there's an image for

_LINK = re.compile(r"https?://[!-~]{1,8000}")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,200}")  # (RFC 9110's, a header's name)
_VALUE = re.compile(r"[^\x00-\x08\x0a-\x1f\x7f]{0,16000}")
_FORM = re.compile(r"[!-~]{0,100000}")  # (a form's fields, as they're sent: urlencoded)


class Lost(Exception):
    """A browser that ended without a word (its container stopped, say)."""


class Browser:
    """The container, as far as dl-ui knows: there or not, and what it said of itself; and the
    browsers it has open (``Session``)."""

    def __init__(self, folder: Path, changed: Callable[[], None] = lambda: None) -> None:
        self.folder = folder
        self.changed = changed  # told as it comes, or goes
        self.hello: dict[str, Any] | None = None  # what it said first; None: it isn't there
        self.off: str | None = "dl-ui has not started"  # why there can't be one; None: there can
        self.sessions: dict[str, Session] = {}
        # The last two usage reports of its container (its CPU time and memory), when it was heard
        self.usage: deque[Usage] = deque(maxlen=2)
        self._usage_heard = 0.0
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._turn = asyncio.Lock()  # one container at a time (a second waits for the first to go)
        self._serving: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Listen for it, if there's a folder to share with one (a volume, mounted in both)."""
        self.off = await asyncio.to_thread(self._ready)
        if self.off:
            return
        path = self.folder / CONTROL
        self._server = await asyncio.start_unix_server(self._serve, path, limit=LINE)
        path.chmod(0o666)  # (the container's user is another)

    def _ready(self) -> str | None:
        """Why the folder won't do; what a dl-ui before this one left in it goes."""
        if platform.machine() not in _MACHINES:
            return "dl-ui's browser needs an Intel or AMD processor"
        if not self.folder.is_dir():
            return "dl-ui's browser is not set up"
        if not os.access(self.folder, os.W_OK):
            return f"dl-ui cannot write to {self.folder}, which it shares with its browser"
        for left in self.folder.glob("*.sock"):
            with contextlib.suppress(OSError):
                left.unlink()
        return None

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for task in list(self._serving):
            task.cancel()
        await asyncio.gather(*self._serving, return_exceptions=True)
        with contextlib.suppress(OSError):
            (self.folder / CONTROL).unlink()

    # --- how it is --------------------------------------------------------------------------------

    @property
    def problem(self) -> str | None:
        """Why it can't open a link now; None if it can."""
        if self.off:
            return self.off
        if self.hello is None:
            return "dl-ui's browser is not running"
        if self._ahead:
            old, new = "dl-ui's browser", "dl-ui"
            if self._ahead > 0:
                old, new = new, old
            return f"{old} is too old for this {new}: update it"
        return self.hello["problem"]

    @property
    def _ahead(self) -> int:
        """How far its version's first number is ahead of dl-ui's (under 0: behind)."""
        its, mine = (self.hello or {}).get("version", VERSION), VERSION
        return int(its.split(".")[0]) - int(mine.split(".")[0])

    @property
    def room(self) -> int:
        """How many browsers at once it has memory for."""
        return 0 if self.problem or not self.hello else self.hello["room"]

    def ask_usage(self) -> None:
        """Ask its container for a usage report (``usage`` keeps the answer)."""
        if not self.problem:
            self.say(do="usage")

    def usage_pair(self) -> tuple[Usage, Usage] | None:
        """Its container's last two usage reports, if both came recently enough to compare."""
        if len(self.usage) < 2 or time.monotonic() - self._usage_heard > FRESH:
            return None
        return self.usage[0], self.usage[1]

    def _used(self, said: dict[str, Any]) -> None:
        """A usage report from its container. One that follows a stale one replaces it."""
        at, cpu, memory = said.get("at"), said.get("cpu"), said.get("memory")
        if not (isinstance(at, int | float) and math.isfinite(at)):
            return
        counts = (cpu, memory)
        if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in counts):
            return
        now = time.monotonic()
        if now - self._usage_heard > FRESH or (self.usage and at <= self.usage[-1].at):
            self.usage.clear()
        self.usage.append(Usage(float(at), cpu, memory))
        self._usage_heard = now

    def public(self) -> dict[str, Any]:
        """What Settings says of it (``Downloader.status``)."""
        hello, problem, ahead = self.hello or {}, self.problem, self._ahead > 0
        firefox, stale = hello.get("firefox"), _age(hello.get("built")) > STALE
        notes = f"{quote(firefox)}/releasenotes/" if firefox else "notes/"
        browser = {"name": "browser", "version": hello.get("version"), "url": RELEASES}
        parts = [
            {**browser, "wrong": bool(problem) and not ahead},
            {"name": "Firefox", "version": firefox, "wrong": stale or not firefox}
            | {"url": f"https://www.firefox.com/firefox/{notes}"},
        ]
        if stale and not problem:
            problem = "Firefox is out of date: update dl-ui's browser"
        return {"parts": [] if self.off else parts, "wrong": ahead, "problem": problem}

    # --- the line ---------------------------------------------------------------------------------

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task
        self._serving.add(task)
        try:
            async with self._turn:
                await self._hear(reader, writer)
        except asyncio.CancelledError:  # (dl-ui stops)
            pass
        except (OSError, ValueError) as exc:  # (ValueError: a line too long, or not JSON)
            log.warning("dl-ui's browser: %s", exc)
        finally:
            self._serving.discard(task)
            writer.close()

    async def _hear(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not (line := await reader.readline()):
            return
        hello = _hello(json.loads(line))
        self.hello, self._writer = hello, writer
        log.info(
            "dl-ui's browser connected: Firefox %s, capacity %d%s",
            *(hello["firefox"], hello["room"], f" ({why})" if (why := self.problem) else ""),
        )
        self.changed()
        try:
            while line := await reader.readline():
                said = json.loads(line)
                if not isinstance(said, dict):
                    continue
                if said.get("say") == "usage":  # (its container's: no run's)
                    self._used(said)
                elif session := self.sessions.get(str(said.get("run"))):
                    session.heard(said)
        finally:
            self.hello = self._writer = None
            self.usage.clear()
            for session in self.sessions.values():
                session.heard({"say": "ended", "how": "lost"})
            log.info("dl-ui's browser disconnected")
            self.changed()

    def say(self, **message: Any) -> bool:
        """Tell the container. Whether it's there to be told (else its sessions know, by now)."""
        if there := self._writer is not None and not self._writer.is_closing():
            self._writer.write(json.dumps(message).encode() + b"\n")
        return there

    @contextlib.asynccontextmanager
    async def open(self, name: str, **order: Any) -> AsyncIterator[Session]:
        """A browser of a run's own, for as long as the block lasts: ``name`` is the run's, and
        ``order`` what the container is told of it. There's nothing left of it after."""
        session = self.sessions[name] = Session(self, name)
        if not self.say(do="run", run=name, **order):  # (it has just gone)
            session.heard({"say": "ended", "how": "lost"})
        try:
            yield session
        finally:
            try:
                if not session.ended.is_set():
                    self.say(do="end", run=name)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(session.ended.wait(), GOODBYE)
            finally:
                del self.sessions[name]


def new_name() -> str:
    """One for a run, and its socket: no two alike."""
    return secrets.token_hex(8)


@dataclass
class Captcha:
    """What's to be solved, as it looks now."""

    picture: bytes  # PNG
    width: int
    height: int
    typing: bool  # it has a field to type in
    until: float | None  # when it's too late (time.time()), if its host has it so


@dataclass(frozen=True)
class Found:
    """A part of its page: what's at a place that the user asked about, or what the browser found by
    itself (``Session.marks``)."""

    box: Box | None  # where it is on its screen (None: out of view)
    text: str | None  # what it says there
    seconds: float | None  # how long that says to wait
    by: str | None  # a CSS selector for it

    def shown(self) -> dict[str, Any]:
        """As the user's page is told of it."""
        return {"box": self.box, "text": self.text, "seconds": self.seconds}


@dataclass(eq=False)
class Session:
    """A browser that's open, for one run."""

    browser: Browser
    name: str
    said: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    captcha: Captcha | None = None
    looks: int = 0  # how often it has changed
    screen: Screen | None = None  # its screen, while a page watches it
    typed: list[Box] = field(default_factory=list)  # where its page's text fields are, if stuck
    marks: dict[str, Found] = field(default_factory=dict)  # what's to be outlined on it (``MARKS``)
    asking: asyncio.Future[Found | None] | None = None  # what its page has at a place (``read``)
    # (one place at a time: an answer doesn't say which it's of)
    reading: asyncio.Lock = field(default_factory=asyncio.Lock)

    @contextlib.asynccontextmanager
    async def watched(self, quality: int, fields: bool = False) -> AsyncIterator[Watcher]:
        """A page that watches its screen, sent JPEGs of that ``quality`` (and with ``fields``,
        where its page's text fields are), for as long as the block lasts: the container sends it
        while one does."""
        if self.screen is None or self.screen.over:
            self.screen = screen = Screen(self.browser.folder, self.name, self.browser.say)
            screen.typed, screen.marks = self.typed, self._marked()
            try:
                await screen.start()
            except BaseException:
                screen.end()
                if self.screen is screen:
                    self.screen = None
                raise
            if self.ended.is_set():  # (meanwhile)
                screen.end()
        screen = self.screen
        watcher = screen.join(quality, fields)
        try:
            yield watcher
        finally:
            screen.leave(watcher)
            if not screen.watchers:
                screen.end()
                if self.screen is screen:
                    self.screen = None

    def heard(self, message: dict[str, Any]) -> None:
        """What the container says of it: a captcha as it is now is kept, the last alone."""
        if self.ended.is_set():
            return
        if message.get("say") == "captcha":
            self.captcha = _captcha(message)
            self.looks += 1
            message = {"say": "captcha"}
        elif message.get("say") == "marks":  # (at once: before its end's told, what it ended by)
            self.mark_at(message.get("marks"))
        elif message.get("say") == "read":
            if self.asking and not self.asking.done():
                self.asking.set_result(_found(message.get("found")))
            return
        elif message.get("say") == "ended":  # (the last thing there is: heard, whatever was)
            self.captcha = None
            self.ended.set()
            if self.screen:
                self.screen.end()
        if self.said.qsize() < 1000 or self.ended.is_set():  # (a page can make it say a lot)
            self.said.put_nowait(message)

    async def next(self) -> dict[str, Any]:
        """The next thing said. The last one is how it ended."""
        return await self.said.get()

    def point(self, x: float, y: float, down: bool) -> None:
        """The user's finger, on the captcha's picture."""
        self.browser.say(do="point", run=self.name, x=x, y=y, down=down)

    def write(self, text: str) -> None:
        self.browser.say(do="write", run=self.name, text=text)

    # (stuck, and taken over: anywhere on its screen, as it's sent)

    def type_at(self, boxes: list[Box]) -> None:
        """Where its page's text fields are now: pages that watch its screen are told."""
        self.typed = boxes
        if self.screen:
            self.screen.type_at(boxes)

    def mark_at(self, given: Any) -> None:
        """What there is to be outlined on its page now (``marks``): pages that watch are told."""
        self.marks = {}
        for one in given if isinstance(given, list) else ():
            if (found := _found(one)) and one.get("as") in MARKS:
                self.marks[one["as"]] = found
        if self.screen:
            self.screen.mark_at(self._marked())

    def _marked(self) -> list[dict[str, Any]]:
        return [{"as": kind, **found.shown()} for kind, found in self.marks.items()]

    def mouse(self, x: float, y: float, down: bool) -> None:
        self.browser.say(do="mouse", run=self.name, x=x, y=y, down=down)

    def wheel(self, x: float, y: float, down: int, right: int) -> None:
        self.browser.say(do="wheel", run=self.name, x=x, y=y, down=down, right=right)

    def key(self, key: str, ctrl: bool, shift: bool) -> None:
        self.browser.say(do="key", run=self.name, key=key, ctrl=ctrl, shift=shift)

    def typed_in(self, text: str) -> None:
        self.browser.say(do="type", run=self.name, text=text)

    def open(self, link: str) -> None:
        """A pop-up that was closed, after all."""
        self.browser.say(do="open", run=self.name, link=link)

    async def read(self, x: float, y: float) -> Found | None:
        """What its page has at a place on its screen; None if there's nothing, or it doesn't
        answer."""
        async with self.reading:
            self.asking = asyncio.get_running_loop().create_future()
            self.browser.say(do="read", run=self.name, x=x, y=y)
            with contextlib.suppress(TimeoutError):
                return await asyncio.wait_for(self.asking, READS)
            return None

    def mark(self, kind: str) -> None:
        """What was read last is its page's countdown (``count``), or its ``captcha``."""
        self.browser.say(do="mark", run=self.name, **{"as": kind})

    def over(self, **how: Any) -> None:
        """How it ends, by dl-ui's own word: heard as the browser's own is, and then it's closed."""
        self.said.put_nowait({"say": "ended", **how})


# --- what it says, as far as it's what it should be ---------------------------------------------


def _hello(said: Any) -> dict[str, Any]:
    if not isinstance(said, dict) or said.get("say") != "hello":
        raise ValueError("the browser did not send a hello message")
    curl = said.get("curl") if isinstance(said.get("curl"), dict) else {}
    room, version = said.get("room"), words(said.get("version"), 20) or ""
    return {
        "version": version
        if re.fullmatch(r"\d+\.\d+", version)
        else "1.x",  # (up to 3.9's say none)
        "firefox": words(said.get("firefox"), 40) or "?",
        "built": words(said.get("built"), 10),
        "curl": {key: words(curl.get(key), 200) or "" for key in ("impersonate", "curves")},
        "room": min(max(room, 0), 32) if isinstance(room, int) else 1,
        "problem": words(said.get("problem"), 500),
    }


def _age(built: str | None) -> int:
    """How many days ago its Firefox was the newest (0, if it doesn't say)."""
    with contextlib.suppress(ValueError):
        return (date.today() - date.fromisoformat(built or "")).days
    return 0


def _captcha(said: dict[str, Any]) -> Captcha | None:
    picture, width, height = said.get("picture"), said.get("width"), said.get("height")
    if not (isinstance(picture, str) and isinstance(width, int) and isinstance(height, int)):
        return None
    try:
        data = base64.b64decode(picture, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or not (0 < width < 10_000 > height > 0):
        return None
    left = number(said.get("seconds"))
    until = None if left is None else time.time() + left
    return Captcha(data, width, height, said.get("typing") is True, until)


def boxes(said: Any, most: int = 32) -> list[Box]:
    """Where a page's text fields are, as its browser says (each its x, y, width and height, on its
    screen as it's sent): those that are, ``most`` of them."""
    if not isinstance(said, list):
        return []
    found: list[Box] = []
    for one in said[:most]:
        if not isinstance(one, list) or len(one) != 4:
            continue
        if all(type(side) is int and 0 <= side <= 0xFFFF for side in one) and one[2] and one[3]:
            found.append((one[0], one[1], one[2], one[3]))
    return found


def _found(said: Any) -> Found | None:
    """A part of its page, as its browser says."""
    if not isinstance(said, dict):
        return None
    box = next(iter(boxes([said.get("box")])), None)
    return Found(box, words(said.get("text")), number(said.get("seconds")), words(said.get("by")))


def link(said: Any) -> dict[str, Any] | None:
    """The file's request, as Firefox had it ready: its ``url`` and ``headers``, a form's fields
    (``body``; None: it's not a form's), and whether its host has been ``asked`` for it already;
    None if it isn't one that can be made again."""
    if not isinstance(said, dict):
        return None
    url, headers = said.get("url"), said.get("headers")
    if not isinstance(url, str) or not _LINK.fullmatch(url) or not isinstance(headers, list):
        return None
    if not 0 < len(headers) <= 100 or not all(map(_header, headers)):
        return None
    method, body = said.get("method"), said.get("body")
    if method == "POST":
        body = body or ""
        if not isinstance(body, str) or not _FORM.fullmatch(body):
            return None
    elif method != "GET" or body is not None:
        return None
    return {"url": url, "headers": headers, "body": body, "asked": said.get("asked") is True}


def _header(said: Any) -> bool:
    """Whether it's one: its name, and its value."""
    if not isinstance(said, list) or len(said) != 2 or not all(isinstance(s, str) for s in said):
        return False
    return bool(_TOKEN.fullmatch(said[0]) and _VALUE.fullmatch(said[1]))


def words(said: Any, most: int = 500) -> str | None:
    """A text, on one line and no longer than that; None if it isn't one. (Half an emoji, which a
    page's script may leave of one, no file or database would take: "?".)"""
    if not isinstance(said, str):
        return None
    return " ".join(said[: 4 * most].split())[:most].encode("utf-8", "replace").decode() or None


def number(said: Any, most: float = 7 * 86400) -> float | None:
    """A number from 0 to ``most``; None if it isn't one."""
    if isinstance(said, bool) or not isinstance(said, int | float) or not 0 <= said < float("inf"):
        return None
    return min(said, most)
