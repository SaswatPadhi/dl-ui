"""A file host's browser's screen, as pages watch it (Inspect: filehosts/screen.py). The container
sends it as it changes (a stand-in's: tests/support/browser.py), and each page is sent what changed
since its last frame, as JPEGs, till the browser closes. A page's watch is a stream, so dl-ui runs
on a port of its own here."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import json
import os
import platform
import random
import struct
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from PIL import Image

from dlui.api.captchas import streamed
from dlui.app import create_app
from dlui.filehosts import browser as the_browser
from dlui.filehosts.hosts import KNOWN, PLUGINS
from dlui.filehosts.screen import Encoder, Screen, Wrong
from tests.conftest import wait_until
from tests.support.browser import StandIn, Visit, framed
from tests.support.servers import serve_app

RECIPE = {
    "name": "Stand",
    "links": r"^https?://[^/]+/stand/(?<id>\w+)(?:/(?<name>[^/?#]+?)(?:\.html)?(?=[?#]|$))?",
    "pages": r"^https?://[^/]+/stand/",
    "alone": True,  # (its browser opens by itself: nobody's to solve anything first)
    "steps": [{"name": "free", "press": "a.free"}],
}
ASKS = {**RECIPE, "name": "Asks", "alone": False, "links": r"^https?://[^/]+/asks/(?<id>\w+)"}
SIZE = (200, 120)
RED, GREEN, BLUE = (230, 20, 20), (20, 200, 20), (20, 20, 230)


@pytest.fixture
def settings(settings, file_server, monkeypatch):
    monkeypatch.setattr(the_browser, "_MACHINES", (platform.machine(),))
    settings.browser_dir.mkdir()
    settings.proxy_test_url = file_server.url("/ip")
    folder = settings.config_dir / PLUGINS
    folder.mkdir(parents=True)
    (folder / "stand.json").write_text(json.dumps(RECIPE))
    (folder / "asks.json").write_text(json.dumps(ASKS))
    yield settings
    KNOWN.look(settings.config_dir / "none")


@pytest.fixture
def http(settings, registry) -> Iterator[httpx2.Client]:
    with (
        serve_app(create_app(settings, registry)) as port,
        httpx2.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=20) as client,
    ):
        yield client


def add(http, file_server, name: str = "a", host: str = "stand") -> dict:
    res = http.post("/api/jobs", json={"url": file_server.url(f"/{host}/{name}/{name}.rar.html")})
    assert res.status_code == 201, res.text
    return res.json()[0]


def until(http, job: dict, check: Callable[[dict], Any], timeout: float = 20) -> dict:
    deadline = time.monotonic() + timeout
    while not check(now := http.get(f"/api/jobs/{job['id']}").json()):
        assert time.monotonic() < deadline, f"never so: {now}"
        time.sleep(0.02)
    return now


def watchable(now: dict) -> bool:
    return bool((now["solve"] or {}).get("watch"))


def encoders() -> list[str]:
    """dl-ui's JPEG encoders that are running (filehosts/jpegs.py, each in its jail): this
    process's children."""
    found = []
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            ppid = int((process / "stat").read_text().rpartition(")")[2].split()[1])
            if ppid == os.getpid() and b"filehosts/jpegs.py" in (process / "cmdline").read_bytes():
                found.append(process.name)
    return found


def near(color: tuple[int, ...], wanted: tuple[int, int, int]) -> bool:
    """A JPEG's color, as near as it keeps one."""
    return all(abs(a - b) <= 16 for a, b in zip(color, wanted, strict=False))


class Page:
    """A page that watches a job's screen: what it's sent, as it comes, drawn as a page draws it."""

    def __init__(
        self,
        http: httpx2.Client,
        job: dict | None,
        quality: int | None = None,
        fields: bool = False,
        path: str | None = None,  # (a profile's browser's)
    ) -> None:
        asked = {} if quality is None else {"quality": quality}
        asked |= {"fields": "true"} if fields else {}
        path = path or f"/api/jobs/{job and job['id']}/screen"
        self._stream = http.stream("GET", path, params=asked)
        self.response = self._stream.__enter__()
        self._chunks = self.response.iter_bytes()
        self._buffer = b""
        self.canvas: Image.Image | None = None
        self.mouse: tuple[int, int, bool] | None = None
        self.jpegs = 0  # bytes of JPEGs it's been sent

    def __enter__(self) -> Page:
        return self

    def __exit__(self, *exc: object) -> None:
        self._stream.__exit__(None, None, None)

    def _take(self, n: int) -> bytes:
        while len(self._buffer) < n:
            self._buffer += next(self._chunks)
        taken, self._buffer = self._buffer[:n], self._buffer[n:]
        return taken

    def next(self) -> tuple:
        """The next thing it's sent: its size (``S``), where its page's text fields are (``T``),
        a frame (``F``: the mouse, and each part, where it is and its picture), or the end
        (``E``)."""
        kind = self._take(1)
        if kind == b"S":
            size = struct.unpack("<HH", self._take(4))
            self.canvas = Image.new("RGB", size)
            return ("S", size)
        if kind == b"T":
            (count,) = struct.unpack("<H", self._take(2))
            return ("T", [struct.unpack("<HHHH", self._take(8)) for _ in range(count)])
        if kind == b"E":
            return ("E",)
        assert kind == b"F", kind
        mx, my, down, count = struct.unpack("<HHBH", self._take(7))
        parts = []
        for _ in range(count):
            x, y, w, h, length = struct.unpack("<HHHHI", self._take(12))
            self.jpegs += length
            shown = Image.open(io.BytesIO(self._take(length))).convert("RGB")
            assert shown.size == (w, h)
            parts.append(((x, y, w, h), shown))
            assert self.canvas
            self.canvas.paste(shown, (x, y))
        self.mouse = None if mx == 0xFFFF else (mx, my, bool(down))
        return ("F", self.mouse, parts)

    def until(self, check: Callable[[Page], bool]) -> None:
        """What it's sent, drawn, till ``check`` is so (it's never so after the end)."""
        while not (self.canvas and check(self)):
            assert self.next() != ("E",), "the browser closed first"

    def at(self, x: int, y: int) -> tuple[int, int, int]:
        assert self.canvas
        return self.canvas.getpixel((x, y))


# --- shown -------------------------------------------------------------------------------------


def test_a_browsers_screen_is_shown_as_it_changes(http, settings, file_server):
    """All of it first, then what changes, with where the mouse is, till the browser closes
    (whether its container lets go of the screen's socket or not)."""
    done, sent, kept = threading.Event(), [], []

    def script(visit: Visit) -> None:
        kept.append(shown := visit.screen())
        sent.append(shown.send(SIZE, [((0, 0, *SIZE), RED)], mouse=(10, 20, False)))
        sent.append(shown.send(SIZE, [((64, 0, 64, 64), BLUE)], mouse=(70, 30, True)))
        assert done.wait(20)
        visit.ends("gone", text="No such file")

    with StandIn(settings.browser_dir, script):
        job = until(http, add(http, file_server), watchable)
        with Page(http, job) as page:
            assert "content-encoding" not in page.response.headers  # (gzip would hold it back)
            assert page.next() == ("S", SIZE)
            page.until(lambda p: p.mouse == (70, 30, True) and near(p.at(96, 32), BLUE))
            assert near(page.at(20, 100), RED) and near(page.at(150, 32), RED)
            done.set()
            while (said := page.next()) != ("E",):
                assert said[0] == "F"
        assert sent == [True, True]
        until(http, job, lambda now: not watchable(now))
        assert http.get(f"/api/jobs/{job['id']}/screen").status_code == 409


def test_a_page_that_comes_later_is_sent_all_of_it_at_once(http, settings, file_server):
    done = threading.Event()

    def script(visit: Visit) -> None:
        shown = visit.screen()
        shown.send(SIZE, [((0, 0, *SIZE), GREEN)])
        shown.send(SIZE, [((128, 64, 64, 56), BLUE)])
        assert done.wait(20)
        visit.ends("gone", text="No such file")

    with StandIn(settings.browser_dir, script):
        job = until(http, add(http, file_server), watchable)
        with Page(http, job) as first:
            first.next()
            first.until(lambda p: near(p.at(150, 100), BLUE))
            with Page(http, job) as second:
                assert second.next() == ("S", SIZE)
                kind, _, parts = second.next()
                assert kind == "F"
                assert sum(w * h for (_, _, w, h), _ in parts) == SIZE[0] * SIZE[1]
                assert near(second.at(150, 100), BLUE) and near(second.at(20, 20), GREEN)
        done.set()


async def test_a_page_that_goes_away_stops_watching_at_once():
    """A page that closes its window while dl-ui is still sending it a frame stops watching right
    away: the screen is let go, so the browser sends no more. Starlette cancels the response while
    it waits on that send and leaves the body unclosed, so without closing it here, letting go
    waited for the garbage collector (which this test turns off)."""
    left, sent = asyncio.Event(), asyncio.Event()

    class Watching:
        async def said(self):
            while True:  # (frames, one after another)
                yield b"F"
                await asyncio.sleep(0.01)

    class Session:
        @contextlib.asynccontextmanager
        async def watched(self, quality, fields):
            try:
                yield Watching()
            finally:
                left.set()

    async def receive():
        await sent.wait()  # (the page goes once dl-ui is sending it a frame)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            sent.set()
            await asyncio.Event().wait()  # (a page that reads no more: the send never ends)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}}
    gc.disable()
    try:
        await asyncio.wait_for(streamed(Session(), 75, False)(scope, receive, send), 5)
        assert left.is_set()  # (at once: not when the body is garbage collected)
    finally:
        gc.enable()


def test_the_browser_sends_it_only_while_a_page_watches(http, settings, file_server):
    """And its socket is gone with the last page, and its JPEGs' encoder; another page has it sent
    again."""
    done, closed, again = threading.Event(), threading.Event(), []

    def script(visit: Visit) -> None:
        shown = visit.screen()
        shown.send(SIZE, [((0, 0, *SIZE), RED)])
        if shown.closed():
            closed.set()
        shown = visit.screen()
        again.append(shown.send(SIZE, [((0, 0, *SIZE), GREEN)]))
        assert done.wait(20)
        visit.ends("gone", text="No such file")

    with StandIn(settings.browser_dir, script) as browser:
        job = until(http, add(http, file_server), watchable)
        with Page(http, job) as page:
            page.next()
            page.until(lambda p: near(p.at(5, 5), RED))
        assert closed.wait(20)
        run = browser.seen[0].name
        assert not (settings.browser_dir / f"{run}.screen.sock").exists()
        wait_until(lambda: not encoders())
        with Page(http, job) as page:
            page.next()
            page.until(lambda p: near(p.at(5, 5), GREEN))
        done.set()
        assert again == [True]


def test_what_a_browser_sends_wrong_ends_its_screen_not_its_download(http, settings, file_server):
    done, refused = threading.Event(), []

    def script(visit: Visit) -> None:
        shown = visit.screen()
        shown.send(SIZE, [((0, 0, *SIZE), RED)])
        refused.append(shown.send(SIZE, [((180, 100, 64, 64), BLUE)]))  # (out of it)
        assert done.wait(20)
        visit.ends("gone", text="No such file")

    with StandIn(settings.browser_dir, script):
        job = until(http, add(http, file_server), watchable)
        with Page(http, job) as page:
            page.next()
            while page.next() != ("E",):
                pass
        assert refused == [False]
        assert until(http, job, lambda now: now["status"] == "running")["solve"]["state"] == "going"
        done.set()
        until(http, job, lambda now: now["status"] == "failed")


def test_a_screen_whose_jpegs_cant_be_made_ends_not_its_download(
    http, settings, file_server, monkeypatch, caplog
):
    """Their encoder (a jail of its own) dead, pages are sent its end, as if the browser closed."""
    monkeypatch.setattr("dlui.filehosts.screen._JPEGS", Path("/nowhere/jpegs.py"))
    done = threading.Event()

    def script(visit: Visit) -> None:
        visit.screen().send(SIZE, [((0, 0, *SIZE), RED)])
        assert done.wait(20)
        visit.ends("gone", text="No such file")

    with StandIn(settings.browser_dir, script):
        job = until(http, add(http, file_server), watchable)
        with Page(http, job) as page:
            assert [page.next(), page.next()] == [("S", SIZE), ("E",)]
        assert "can't open file" in caplog.text
        assert until(http, job, lambda now: now["status"] == "running")["solve"]["state"] == "going"
        done.set()
        until(http, job, lambda now: now["status"] == "failed")


def test_each_page_has_the_quality_it_asks_for(http, settings, file_server):
    """Two pages that watch the same screen: one that asks for sharper JPEGs is sent more of
    them, of the same parts (each at once, as it comes). A quality JPEGs can't have is refused."""
    done = threading.Event()
    noise = random.Random(7).randbytes(SIZE[0] * SIZE[1] * 4)
    said = struct.pack("<HHHHBH", *SIZE, 0xFFFF, 0xFFFF, 0, 1) + struct.pack("<HHHH", 0, 0, *SIZE)

    def script(visit: Visit) -> None:
        shown = visit.screen()
        shown.raw(b"F" + struct.pack("<I", len(said) + len(noise)) + said + noise)
        assert done.wait(20)
        visit.ends("gone", text="No such file")

    with StandIn(settings.browser_dir, script):
        job = until(http, add(http, file_server), watchable)
        with Page(http, job, quality=30) as blurred, Page(http, job, quality=90) as sharp:
            for page in (blurred, sharp):
                assert page.next() == ("S", SIZE)
                page.next()
            assert sharp.jpegs > blurred.jpegs * 1.5
        for wrong in (0, 96):
            refused = http.get(f"/api/jobs/{job['id']}/screen", params={"quality": wrong})
            assert refused.status_code == 422
        done.set()
        until(http, job, lambda now: now["status"] == "failed")


def test_a_jpeg_left_unread_leaves_the_next_part_its_own():
    """A page gone between a part and its JPEG: the next part, another page's, gets its JPEG, not
    that one."""

    def pixels(color: tuple[int, int, int], count: int) -> bytes:
        return bytes((*reversed(color), 0)) * count

    async def encoded() -> Image.Image:
        encoder = Encoder()
        await encoder.jpegs([((0, 0, 1, 1), pixels(RED, 1))], 75)  # (started)
        stdout = encoder._proc.stdout
        reading, read = asyncio.Event(), stdout.readexactly

        async def waited(n: int) -> bytes:
            reading.set()
            return await read(n)

        stdout.readexactly = waited
        left = asyncio.create_task(encoder.jpegs([((0, 0, 512, 512), pixels(RED, 512 * 512))], 75))
        await reading.wait()
        left.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await left
        [(_, jpeg)] = await encoder.jpegs([((0, 0, 64, 32), pixels(BLUE, 64 * 32))], 75)
        encoder.close()
        return Image.open(io.BytesIO(jpeg)).convert("RGB")

    shown = asyncio.run(asyncio.wait_for(encoded(), 20))
    assert shown.size == (64, 32) and near(shown.getpixel((32, 16)), BLUE)


def test_only_an_open_browser_that_can_send_it_is_watched(http, settings, file_server):
    asked = threading.Event()

    def script(visit: Visit) -> None:
        assert asked.wait(20)
        visit.ends("gone", text="No such file")

    assert http.get("/api/jobs/nope/screen").status_code == 404
    with StandIn(settings.browser_dir, script, watch=False):  # (an image from before Inspect)
        waiting = add(http, file_server, "b", host="asks")  # (its captcha waits for the user)
        until(http, waiting, lambda now: (now["solve"] or {}).get("state") == "ready")
        res = http.get(f"/api/jobs/{waiting['id']}/screen")
        assert res.status_code == 409 and "is not open" in res.text
        job = until(http, add(http, file_server), lambda now: (now["solve"] or {}).get("state"))
        deadline = time.monotonic() + 20
        while "update" not in (res := http.get(f"/api/jobs/{job['id']}/screen")).text:
            assert time.monotonic() < deadline, res.text  # (till its browser's open)
            time.sleep(0.02)
        assert res.status_code == 409
        assert not watchable(http.get(f"/api/jobs/{job['id']}").json())
        asked.set()


# --- what's kept of it, and sent on ---------------------------------------------------------


def test_a_page_thats_slow_gets_fewer_frames_never_older_ones():
    """What changed while it wasn't sent anything comes in one frame, as it is by then."""

    async def watched() -> list[bytes]:
        screen = Screen(Path("/nowhere"), "r", lambda **message: True)
        watcher = screen.join()
        for color in (RED, GREEN, BLUE):  # (three frames before it's sent anything)
            watcher.dirty |= screen.take(framed((64, 64), [((0, 0, 64, 64), color)]))
            watcher.wake.set()
        said = watcher.said()
        out = [await anext(said), await anext(said)]
        screen.end()
        out.append(await anext(said))
        screen.leave(watcher)  # (its JPEGs' encoder stopped)
        return out

    size, frame, end = asyncio.run(watched())
    assert size == b"S" + struct.pack("<HH", 64, 64) and end == b"E"
    assert frame[:1] == b"F" and struct.unpack_from("<HHBH", frame, 1)[3] == 1
    (length,) = struct.unpack_from("<I", frame, 16)
    shown = Image.open(io.BytesIO(frame[20 : 20 + length])).convert("RGB")
    assert near(shown.getpixel((32, 32)), BLUE)


def test_a_page_knows_the_screens_size_before_any_frame_of_it():
    """Also of a screen whose first frame, or first of another size, comes as the page is being
    sent something else (where its text fields are, say)."""

    async def watched() -> list[bytes]:
        screen = Screen(Path("/nowhere"), "r", lambda **message: True)
        watcher = screen.join(fields=True)

        def comes(size: tuple[int, int]) -> None:
            watcher.dirty |= screen.take(framed(size, [((0, 0, *size), RED)]))
            watcher.wake.set()

        screen.type_at([(1, 2, 3, 4)])
        said = watcher.said()
        out = [await anext(said)]
        comes((64, 64))
        out.append(await anext(said))
        comes((64, 128))
        out += [await anext(said), await anext(said)]
        screen.leave(watcher)  # (its JPEGs' encoder stopped)
        return out

    typed, small, tall, frame = asyncio.run(watched())
    assert typed[:1] == b"T"
    assert small == b"S" + struct.pack("<HH", 64, 64) and tall == b"S" + struct.pack("<HH", 64, 128)
    assert frame[:1] == b"F" and struct.unpack_from("<HHHH", frame, 8) == (0, 0, 64, 128)


def test_a_page_is_sent_something_now_and_then_though_nothing_changes(monkeypatch):
    """So that one that has gone without a word (its phone locked, say) is noticed."""
    monkeypatch.setattr("dlui.filehosts.screen.STILL", 0.01)

    async def watched() -> list[bytes]:
        screen = Screen(Path("/nowhere"), "r", lambda **message: True)
        watcher = screen.join()
        watcher.dirty |= screen.take(framed((64, 64), [((0, 0, 64, 64), RED)]))
        watcher.wake.set()
        said = watcher.said()
        out = [await asyncio.wait_for(anext(said), 10) for _ in range(4)]
        screen.leave(watcher)  # (its JPEGs' encoder stopped)
        return out

    size, frame, *more = asyncio.run(watched())
    assert frame[:1] == b"F" and more == [size, size]


@pytest.mark.parametrize(
    "body",
    [
        framed(SIZE, [((0, 0, 10, 10), RED)])[:-1],  # cut short
        framed(SIZE, [((0, 0, 10, 10), RED)]) + b"\0",  # more than its parts
        framed(SIZE, [((195, 0, 10, 10), RED)]),  # out of the screen
        framed(SIZE, [((0, 0, 0, 10), RED)]),  # a part of nothing
        framed((0, 120), []),  # a screen of nothing
        framed((9000, 120), []),  # too big a one
        framed((64, 64), [((0, 0, 1, 1), RED), ((1, 0, 1, 1), RED)]),  # more parts than tiles
        b"\0\0",
    ],
)
def test_a_frame_thats_not_as_it_should_be_is_refused(body):
    with pytest.raises(Wrong):
        Screen(Path("/nowhere"), "r", lambda **message: True).take(body)
