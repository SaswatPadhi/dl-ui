"""The parts of the browser's driver (src/dlui_browser), each by itself: what it takes from
dl-ui and from a page, the desktops it draws, its jail, its address server, its extension's line;
and how its image is picked. The whole of it is in test_image.py and test_leaks.py.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import itertools
import json
import os
import random
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pick
import pytest
from PIL import Image

from dlui.filehosts.browser import LINE, VERSION
from dlui.filehosts.screen import Screen as Kept
from dlui.machine import Usage
from dlui_browser import desktops, extension, health, jail, picture, protocol, settings, stun
from tests.browser.plugins import FORMS, SCRIPTED
from tests.test_sandbox import ATTEMPT, Echo, jailed, listeners, run  # noqa: F401

for name in ("Xlib", "Xlib.ext"):  # (in the image alone: the display's a stand-in's here)
    sys.modules.setdefault(name, MagicMock())
from dlui_browser import screen, watch  # noqa: E402
from dlui_browser.__main__ import Driver, _typed, line  # noqa: E402
from dlui_browser.run import Run  # noqa: E402

ROOT = Path(__file__).parents[2]
ORDER = {
    "run": "a1",
    "relay": "a1.sock",
    "link": "https://media.test/file/abc",
    "exit": {"address": "203.0.113.9", "trip": 0.06, "timezone": "Europe/Amsterdam"},
    "plugin": SCRIPTED,
}


# --- what dl-ui says --------------------------------------------------------------------------


def test_an_order():
    order = protocol.order(ORDER)
    assert (order.run, order.link) == ("a1", "https://media.test/file/abc")
    assert order.relay == "/run/dl-ui-browser/a1.sock"
    assert (order.address, order.trip, order.timezone) == ("203.0.113.9", 0.06, "Europe/Amsterdam")
    assert order.plugin["captcha"] == {"box": None, "within": 60, "typing": False}
    assert [step["name"] for step in order.plugin["steps"]] == [
        *("gone", "limit", "start", "answer", "link")
    ]
    # What isn't known of the exit: no address, and UTC
    for given in ({}, {"exit": None}, {"exit": {"address": "2001:db8::1", "timezone": "Mars"}}):
        order = protocol.order({**{k: v for k, v in ORDER.items() if k != "exit"}, **given})
        assert (order.address, order.timezone) == (None, "UTC")
    assert order.referer is None and protocol.order({**ORDER, "referer": None}).referer is None
    page = "https://forum.test/topic/12?page=3"
    assert protocol.order({**ORDER, "referer": page}).referer == page
    assert protocol.order({**ORDER, "plugin": FORMS}).plugin["captcha"]["within"] is None
    alone = {
        **FORMS,
        "steps": [{"wait": "\\d+", "in": "#left", "alone": True}, {"press": "a", "says": "^Go"}],
    }
    first, second = protocol.order({**ORDER, "plugin": alone}).plugin["steps"]
    assert first == {"name": "wait", "wait": "\\d+", "in": "#left", "alone": True}
    assert second == {"name": "press", "press": "a", "says": "^Go", "alone": False}


def test_a_profiles_browser_has_no_link_nor_plugin():
    """None that dl-ui sends, either: a blank page, and nothing's done on any it goes to."""
    order = protocol.order({**ORDER, "browse": True})
    assert (order.browse, order.link) == (True, None)
    assert order.plugin == {
        "pages": "(?!)",
        "file": [],
        "title": None,
        "captcha": {"box": None, "within": None, "typing": False},
        "steps": [],
    }
    assert protocol.order({"run": "a1", "relay": "a1.sock", "browse": True}).link is None
    assert not protocol.order(ORDER).browse


def test_whose_a_run_is():
    """A link without a plugin is the user's from the start."""
    given = {key: value for key, value in ORDER.items() if key != "plugin"}
    for changed, taken in ((ORDER, False), (given, True), ({**given, "plugin": None}, True)):
        assert protocol.order(changed).taken is taken, changed


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"link": "javascript:alert(1)"}, "link"),
        ({"link": "https://media.test/\n"}, "link"),
        ({"link": "https://médias.test/"}, "link"),
        ({"referer": "forum.test"}, "referer"),
        ({"relay": "../control.sock"}, "relay"),
        ({"relay": "control.sock"}, "relay"),
        ({"relay": None}, "relay"),
        ({"run": "a/b"}, "run"),
        ({"exit": "Amsterdam"}, "exit"),
        ({"plugin": []}, "plugin"),
        ({"plugin": {**SCRIPTED, "pages": ""}}, "pages"),
        ({"plugin": {**SCRIPTED, "script": "alert(1)"}}, "has unknown keys: script"),
        ({"plugin": {**SCRIPTED, "captcha": {"within": -1}}}, "within"),
        ({"plugin": {**SCRIPTED, "captcha": {"within": True}}}, "within"),
        ({"plugin": {**SCRIPTED, "captcha": {"within": float("inf")}}}, "within"),
        (
            {"plugin": {**SCRIPTED, "steps": [{"name": "first"}]}},
            r"step 1 \(first\) must have exactly one action",
        ),
        (
            {"plugin": {**SCRIPTED, "steps": [{"press": "a", "gone": "b"}]}},
            "step 1 must have exactly one action",
        ),
        ({"plugin": {**SCRIPTED, "captcha": {"typing": "yes"}}}, "typing"),
        ({"plugin": {**SCRIPTED, "steps": [{"press": 1}]}}, "step 1: press"),
        ({"plugin": {**SCRIPTED, "steps": [{"press": "a", "in": "b"}]}}, "step 1: in requires"),
        ({"plugin": {**SCRIPTED, "steps": [{"limit": "x", "says": "y"}]}}, "step 1: says requires"),
        (
            {"plugin": {**SCRIPTED, "steps": [{"wait": r"\d+", "seconds": 30}]}},
            "step 1: seconds requires",
        ),
        (
            {"plugin": {**SCRIPTED, "steps": [{"gone": "x", "wait": r"\d+"}]}},
            "step 1: wait cannot be combined",
        ),
        (
            {"plugin": {**SCRIPTED, "steps": [{"limit": "x", "alone": True}]}},
            "step 1: alone cannot be combined",
        ),
        (
            {"plugin": {**SCRIPTED, "steps": [{"wait": r"\d+", "alone": "yes"}]}},
            "step 1: alone must be",
        ),
    ],
)
def test_an_order_that_isnt_one(changed, why):
    with pytest.raises(protocol.Wrong, match=why):
        protocol.order({**ORDER, **changed})


def test_what_the_extension_says_is_taken_as_a_pages_word():
    given = {"url": "https://media.test/a", "headers": [["Host", "media.test"]], "method": "GET"}
    assert protocol.link({**given, "more": 1}) == {**given, "asked": False}
    form = {**given, "method": "POST", "body": "a=1&b=%20", "asked": True}
    assert protocol.link(form) == form
    for wrong in (
        {"url": "file:///etc/passwd"},
        {"url": "https://media.test/a\r\nX: 1"},
        {"method": "PUT"},
        {"method": "POST"},  # (with what can't be sent again: a file, say)
        {"method": "POST", "body": "a=1\r\n"},
        {"body": "a=1"},
        {"headers": [["X", "1\r\nHost: elsewhere"]]},
        {"headers": [["X", "1"], "Y"]},
        {"headers": [["X", "1", "2"]]},
        {"headers": [["X", None]]},
        {"headers": [["", "1"]]},
        {"headers": [["X: 1", "2"]]},
        {"headers": [["X", "\x7f"]]},
        {"headers": []},
        {"headers": None},
        {"headers": [["X", "1"]] * 200},
    ):
        with pytest.raises(protocol.Wrong):
            protocol.link({**given, **wrong})
    screen = (1920, 1080)
    at = {"x": 10, "y": 1000, "width": 300, "height": 200}
    assert protocol.box(at, screen) == (10, 1000, 300, 80)  # (what there is of it)
    for nowhere in (None, {}, {**at, "y": 1080}, {**at, "width": -5}, {**at, "x": "10; rm"}):
        assert protocol.box(nowhere, screen) in (None, (0, 1000, 300, 80))
    for nothing in (float("nan"), None, "3", True):
        assert protocol.number(nothing, 5) == 0
    assert protocol.number(float("inf"), 5) == 5
    assert protocol.words("x" * 900) == "x" * 500 and protocol.words(7) is None


# --- the desktops --------------------------------------------------------------------------------


def test_desktops_are_drawn_by_how_common_they_are():
    chance = random.Random(1)
    drawn = [desktops.draw(8, chance) for _ in range(4000)]
    kinds = Counter(desktop.kind for desktop in drawn)
    assert set(kinds) == {"ubuntu", "mint", "xubuntu", "kde"}
    assert 0.6 < kinds["ubuntu"] / len(drawn) < 0.76
    assert len(set(drawn)) > 500  # (two runs are hardly ever alike)
    for desktop in drawn:
        assert desktop.processors <= 8
        x, y, width, height = desktop.window
        assert x + width <= desktop.screen[0] and y + height <= desktop.screen[1]
        assert desktop.fonts.startswith("noble") or not desktop.voices  # (22.04's are others)
        assert not (desktop.kind == "mint" and desktop.ubuntu)
    ubuntu = next(d for d in drawn if d.kind == "ubuntu" and d.screen == (1920, 1080))
    assert ubuntu.window[2:] in ((1854, 1048), (1850, 1053))
    assert {desktops.draw(1, chance).processors for _ in range(20)} == {1}


def test_no_desktop_is_drawn_that_fewer_than_1_in_2_15_people_have():
    """All of it together, its parts' shares multiplied (of everyone's processors, not those
    here): a rarer one's drawn again."""
    table = json.loads(desktops.TABLE.read_text())

    def share(desktop: desktops.Desktop) -> float:
        fonts = next(
            s for s in table["sets"] if (s["fonts"], s["font"]) == (desktop.fonts, desktop.font)
        )
        look = next(look for look in fonts["looks"] if look[:2] == [desktop.kind, desktop.accent])
        colors = table["accents"][desktop.accent]
        screen = next(s for s in table["screens"] if tuple(s[:2]) == desktop.screen)
        count = next(p for p in table["processors"] if p[0] == desktop.processors)
        part = lambda chances, yes: chances if yes else 1 - chances  # noqa: E731
        voices = part(table["voices"], desktop.voices) if desktop.fonts.startswith("noble") else 1
        return (
            (fonts["share"] / 100)
            * (look[-1] / 100)
            * (screen[-1] / 100)
            * part(colors["dark"], desktop.dark)
            * part(colors["ubuntu"], desktop.ubuntu)
            * voices
            * (count[-1] / 100)
        )

    chance = random.Random(3)
    drawn = [desktops.draw(4, chance) for _ in range(20_000)]  # (2 of its 6 counts here)
    assert min(share(desktop) for desktop in drawn) >= 2**-15
    assert len(set(drawn)) > 400  # (still, two runs are hardly ever alike)


def test_a_table_with_no_desktop_common_enough_is_told(monkeypatch):
    monkeypatch.setattr(desktops, "RARE", 1.0)  # (everyone's alone)
    with pytest.raises(ValueError):
        desktops.draw(8, random.Random(1))


def test_a_desktops_settings():
    desktop = next(d for d in iter(lambda: desktops.draw(4), None) if d.ubuntu and not d.dark)
    told = desktop.settings("163.0.1")
    name = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:163.0) Gecko/20100101 Firefox/163.0"
    assert told["general.useragent.override"] == name
    assert told["general.appversion.override"] == "5.0 (X11; Ubuntu)"
    lines = settings.user_js(told).splitlines()
    assert 'user_pref("network.proxy.type", 0);' in lines
    webgl = 'user_pref("privacy.baselineFingerprintingProtection.overrides", "+WebGLRenderInfo");'
    assert webgl in lines
    assert f'user_pref("ui.accentcolor", "{desktop.accent}");' in lines
    assert 'user_pref("ui.systemUsesDarkTheme", 0);' in lines
    assert all(re.fullmatch(r'user_pref\("[\w.-]+", .+\);', line) for line in lines)


# --- the jail -------------------------------------------------------------------------------------


@jailed
def test_a_jail_reaches_the_local_sockets_it_names(tmp_path):
    """And no other: one it doesn't name isn't there, nor one without a path (an abstract one)."""
    named, other = str(tmp_path / "named"), str(tmp_path / "other")
    servers = {path: socket.socket(socket.AF_UNIX) for path in (named, other, "\0dl-ui-test")}
    for path, server in servers.items():
        server.bind(path)
        server.listen()

    def answer() -> None:
        for _ in range(2):
            conn, _ = servers[named].accept()
            with conn:
                conn.sendall(conn.recv(10))

    threading.Thread(target=answer, daemon=True).start()
    code = (
        ATTEMPT
        + """
def talk(path, blocking=True):
    s = socket.socket(socket.AF_UNIX)
    s.setblocking(blocking)
    s.connect(path)
    flags = bool(fcntl.fcntl(s, fcntl.F_GETFL) & os.O_NONBLOCK)
    s.setblocking(True)
    s.sendall(b"hi")
    return [s.recv(2).decode(), flags]
attempt("named", lambda: talk(sys.argv[1]))
attempt("nonblocking", lambda: talk(sys.argv[1], False))
attempt("other", lambda: talk(sys.argv[2]))
attempt("abstract", lambda: talk("\\0dl-ui-test"))
print(json.dumps(found))
"""
    )
    jailed_ = jail.Jail(to=jail.Nowhere(), sockets={named: os.getpid()}, quiet=True)
    found = run(code, jailed_, named, other)
    for server in servers.values():
        server.close()
    assert found == {
        "named": ["hi", False],
        "nonblocking": ["hi", True],
        "other": "ENOENT",
        "abstract": "ENOENT",
    }


@jailed
def test_a_jails_sockets_are_no_others(tmp_path):
    """What's at a path it names is its own, or nobody's: not another run's, which something that
    writes there would lead it to, by a link or in its place."""
    (theirs := tmp_path / "theirs").mkdir()
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(theirs / "socket"))
    server.listen()
    (own := tmp_path / "own").mkdir()
    (own / "link").symlink_to(theirs / "socket")
    (tmp_path / "folder").symlink_to(theirs)
    os.link(theirs / "socket", own / "instead")
    (own / "file").write_text("")
    code = (
        ATTEMPT
        + """
for path in sys.argv[1:]:
    attempt(path.rpartition("/")[2], lambda: socket.socket(socket.AF_UNIX).connect(path))
print(json.dumps(found))
"""
    )
    # (dl-ui's, which isn't in the container: nobody's here; a helper's, by its number)
    whose = {own / "link": None, tmp_path / "folder/socket": None, own / "instead": os.getppid()}
    whose |= {own / "file": None, own / "none": None}
    paths = {str(path): pid for path, pid in whose.items()}
    found = run(code, jail.Jail(to=jail.Nowhere(), sockets=paths, quiet=True), *paths)
    server.close()
    refused = dict.fromkeys(("link", "socket", "instead", "file"), "ECONNREFUSED")
    assert found == {**refused, "none": "ENOENT"}


@jailed
def test_a_jails_udp_hears_address_servers_alone(listeners):  # noqa: F811
    """Its sockets send, but hear nothing: not another jail, say; only STUN's messages from the
    ports it's told of. It can't take that off, and it connects to no address."""
    _, elsewhere = listeners
    server, other = Echo(), Echo()
    code = (
        ATTEMPT
        + """
server, other, tcp = map(int, sys.argv[1:])
STUN = struct.pack(">HHI", 0x0101, 0, 0x2112A442) + bytes(12)
def ask(port, message, connected):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1)
    if connected:
        s.connect(("127.0.0.1", port))
        s.send(message)
    else:
        s.sendto(message, ("127.0.0.1", port))
    try:
        return "heard" if s.recv(100) == message else "something else"
    except TimeoutError:
        return "nothing"
for connected in (False, True):
    how = "connected" if connected else "sent"
    attempt(f"a server's, {how}", lambda: ask(server, STUN, connected))
    attempt(f"not STUN, {how}", lambda: ask(server, bytes(20), connected))
    attempt(f"another's, {how}", lambda: ask(other, STUN, connected))
def unfilter():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, 27, 0)  # SO_DETACH_FILTER
attempt("the filter off", unfilter)
attempt("tcp", lambda: socket.create_connection(("127.0.0.1", tcp), 5).close())
print(json.dumps(found))
"""
    )
    hears = jail.Jail(to=jail.Nowhere(), hears=(1, server.port), quiet=True)
    found = run(code, hears, server.port, other.port, elsewhere.port)
    none = run(code, jail.Jail(to=jail.Nowhere(), quiet=True), server.port, other.port, 9)
    server.sock.close()
    other.sock.close()
    assert found == {
        **{f"a server's, {how}": "heard" for how in ("sent", "connected")},
        **{f"not STUN, {how}": "nothing" for how in ("sent", "connected")},
        **{f"another's, {how}": "nothing" for how in ("sent", "connected")},
        "the filter off": "EPERM",
        "tcp": "EPERM",
    }
    assert elsewhere.taken == 0
    assert set(none.values()) == {"EAFNOSUPPORT", "EPERM"} and none["tcp"] == "EPERM"


def test_the_driver_starts_nothing_outside_the_jail():
    """As dl-ui itself (test_sandbox.py): what it starts, it starts by ``jail.spawn``."""
    starts = re.compile(r"subprocess_\w+|\bsubprocess\.\w+\(|os\.(?:system|popen|exec|spawn|fork)")
    found = {
        path.name: sorted(set(starts.findall(path.read_text())))
        for path in (ROOT / "src/dlui_browser").glob("*.py")
    }
    assert {name for name, those in found.items() if those} == {"hold.py"}  # (in the jail)


# --- its address server ------------------------------------------------------------------------


def udp(host: str = "127.0.0.1", port: int = 0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, port))
    sock.setblocking(False)
    return sock


def free_port() -> int:
    with udp() as free:
        return free.getsockname()[1]


async def test_an_address_server_answers_with_the_exits_address():
    """The one whose socket asked, and nobody else: not one at the same port of another address,
    nor one that has that port by the time the answer's there."""
    ours, others = udp(), udp()
    port, at = free_port(), ours.getsockname()[1]
    mine = os.fstat(ours.fileno()).st_ino
    with udp("127.0.0.2", at) as beside:
        assert stun.inode("127.0.0.1", at) == stun.inode("::ffff:127.0.0.1", at) == mine
        assert stun.inode("127.0.0.2", at) == os.fstat(beside.fileno()).st_ino
    assert stun.inode("127.0.0.1", port) is None
    with udp("0.0.0.0") as any_:
        sender = any_.getsockname()[1]
        assert stun.inode("127.0.0.1", sender) == os.fstat(any_.fileno()).st_ino
    seen = {mine: stun.Seen("203.0.113.9", 0.05)}
    assert await stun.serve(seen.get, (port,)) == (port,)
    loop = asyncio.get_running_loop()
    request = struct.pack(">HHI", 0x0001, 0, stun.COOKIE) + b"twelve bytes"
    began = loop.time()
    for sock, sent in ((others, request), (ours, b"\0" * 20), (ours, request)):
        sock.sendto(sent, ("127.0.0.1", port))
    said = await asyncio.wait_for(loop.sock_recv(ours, 100), 5)
    assert loop.time() - began >= 0.05
    kind, size, cookie = struct.unpack_from(">HHI", said)
    assert (kind, size, cookie, said[8:20]) == (0x0101, 12, stun.COOKIE, b"twelve bytes")
    family, at, address = struct.unpack_from(">BHI", said, 25)
    assert (family, at ^ 0x2112) == (1, ours.getsockname()[1])
    assert socket.inet_ntoa(struct.pack(">I", address ^ stun.COOKIE)) == "203.0.113.9"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(loop.sock_recv(others, 100), 0.3)
    ours.sendto(request, ("127.0.0.1", port))
    await asyncio.sleep(0.02)
    ours.close()
    with udp(port=at) as next_, pytest.raises(TimeoutError):
        await asyncio.wait_for(loop.sock_recv(next_, 100), 0.3)
    others.close()


async def test_an_address_servers_ports_are_its_own():
    """On every address of this machine's: nothing else can send from them. Those it couldn't have
    are left out (nobody hears what's sent from there)."""
    port, taken = free_port(), udp()
    ports = (port, taken.getsockname()[1])
    assert await stun.serve(lambda inode: None, ports) == (port,)
    taken.close()
    for host in ("127.0.0.1", "127.0.0.2", "0.0.0.0"):
        with pytest.raises(OSError, match="in use"):
            udp(host, port)
    if socket.has_dualstack_ipv6():
        for host in ("::1", "::", "::ffff:127.0.0.3"):
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            with sock, pytest.raises(OSError, match="in use"):
                sock.bind((host, port))


# --- a run -------------------------------------------------------------------------------------


class Pointer:
    """A display's mouse and keyboard, as a run moves them."""

    def __init__(self) -> None:
        self.did: list[object] = []
        self.pressed = False
        self.at = (0, 0)

    def point(self, x: int, y: int, down: bool) -> None:
        self.pressed, self.at = down, (x, y)
        self.did.append((x, y, down))

    def release(self) -> None:
        if self.pressed:
            self.point(0, 0, False)

    async def write(self, text: str, over: bool = False) -> None:
        await asyncio.sleep(0.01)
        self.did.append(("over" if over else "in", text))

    async def press(self, x: int, y: int) -> None:
        self.did.append(("press", x, y))

    async def glide(self, x: int, y: int) -> None:
        self.at = (x, y)
        self.did.append(("glide", x, y))

    async def wheel(self, x: int, y: int, down: int, right: int) -> None:
        self.did.append(("wheel", x, y, down, right))

    async def key(self, name: str, ctrl: bool = False, shift: bool = False) -> None:
        self.did.append(("key", name, ctrl, shift))

    def look(self, box: tuple[int, int, int, int]) -> bytes:
        return bytes(4 * box[2] * box[3])


def a_run(**captcha: object) -> tuple[Run, Pointer, list[dict]]:
    said: list[dict] = []
    order = protocol.order({**ORDER, "plugin": {**FORMS, "captcha": captcha}})
    one = Run(order, 1, lambda message: said.append(message) or True)
    one.browser.screen = pointer = Pointer()
    return one, pointer, said


BOX = {"x": 100, "y": 50, "width": 300, "height": 80, "typing": True}


async def test_the_users_hand_is_followed_in_its_order():
    """What's typed first, then where they tap after it; never out of the captcha; and a button
    they still hold as it goes is let go."""
    one, pointer, said = a_run()
    one._asked(BOX)
    doing = [one.write("abc"), one.point(10, 10, True), one.point(999, 999, True)]
    await asyncio.gather(*map(asyncio.create_task, doing))
    assert pointer.did == [("in", "abc"), (110, 60, True), (399, 129, True)] and pointer.pressed
    one._asked(None)
    assert pointer.did[-1] == (0, 0, False)
    assert said == [{"say": "captcha", "run": "a1", "picture": None}]
    await one.point(10, 10, True)
    assert not pointer.pressed


async def test_whats_typed_is_in_place_of_what_there_is():
    """In its field: typed before, or the page's. Not once the captcha's gone, though it was there
    as it was said: into whatever comes after it."""
    one, pointer, _ = a_run()
    one._asked(BOX)
    await asyncio.gather(one.write("abc"), one.write("abd"))
    one._asked(None)
    one._asked({**BOX, "filled": True})
    await one.write("x")
    one._asked({**BOX, "filled": False})
    await one.write("y")
    assert pointer.did == [("in", "abc"), ("over", "abd"), ("over", "x"), ("in", "y")]
    late = [asyncio.create_task(one.write(text)) for text in ("a", "b")]
    await asyncio.sleep(0.005)
    one._asked(None)
    await asyncio.gather(*late)
    assert [text for _, text in pointer.did[4:]] == ["a"]


def test_each_captcha_has_its_own_time(monkeypatch):
    """One that's drawn again hasn't any more; the next one has, whatever became of the first."""
    now = 1000.0
    monkeypatch.setattr("dlui_browser.run.time.monotonic", lambda: now)
    one, _, _ = a_run(box="#tiles", within=60)
    one._asked(BOX)
    assert one._answer_by == 1060
    now = 1030
    one._asked(None)
    now = 1032
    one._asked({**BOX, "x": 0})
    assert one._answer_by == 1060
    one._asked(None)
    now = 1500
    one._asked(BOX)
    assert one._answer_by == 1560


def held(hold: bool = True) -> tuple[Run, Pointer, list[dict]]:
    """A run whose plugin gets stuck: held for the user, as dl-ui asks, or not."""
    said: list[dict] = []
    order = protocol.order({**ORDER, "plugin": FORMS, "hold": hold})
    one = Run(order, 1, lambda message: said.append(message) or True)
    one.browser.screen = pointer = Pointer()
    return one, pointer, said


async def test_a_run_the_plugin_gets_stuck_in_is_held_for_the_users_hand_on_its_window(
    monkeypatch,
):
    """dl-ui's told how it is, as it would be of its failure, and the run waits for them, however
    long its page says nothing: their hand goes anywhere on its window, never out of it, and of the
    plugin's nothing's done but what ends it (the file's request). Before, their hand does
    nothing."""
    monkeypatch.setattr("dlui_browser.run.SILENCE", 0.05)
    one, pointer, said = held()
    left, top, width, _ = one.browser.desktop.window
    await one.mouse(10, 20, True)  # (not stuck yet)
    following = asyncio.create_task(one._follow())
    heard = one.browser.heard.put_nowait
    heard({"page": {"address": "https://media.test/file/abc", "title": "part1.rar"}})
    heard({"stuck": "free: another element covers it", "html": "<p>A wall</p>"})
    for _ in range(500):
        if said:
            break
        await asyncio.sleep(0.01)
    (stuck,) = said
    assert stuck["say"] == "stuck" and stuck["run"] == "a1" and "how" not in stuck
    assert (stuck["why"], stuck["html"]) == ("free: another element covers it", "<p>A wall</p>")
    assert stuck["page"]["address"] == "https://media.test/file/abc"
    assert base64.b64decode(stuck["picture"]).startswith(b"\x89PNG")
    await asyncio.sleep(0.1)  # (past its silence)
    await one.mouse(10, 20, True)  # (not where the mouse is: it glides there first)
    await one.mouse(99_999, -5, False)
    await one.mouse(99_999, -5, True)  # (there already: aside and back)
    await one.mouse(99_999, -5, False)
    await one.wheel(5, 6, 3, -1)
    await one.key("a", True, False)
    await one.typed("7Kq")
    right = left + width - 1
    assert pointer.did == [
        ("glide", left + 10, top + 20),
        (left + 10, top + 20, True),
        (right, top, False),
        (right - 1, top, False),
        (right, top, False),
        (right, top, True),
        (right, top, False),
        ("glide", left + 5, top + 6),
        ("wheel", left + 5, top + 6, 3, -1),
        ("key", "a", True, False),
        ("in", "7Kq"),
    ]
    pointer.did.clear()
    for nothing in ({"press": [100, 100], "step": "free"}, {"captcha": BOX}, {"wait": 60}):
        heard(nothing)
    heard({"lost": "NS_ERROR_NET_RESET"})
    heard({"fields": [[left + 5, top + 5, 300, 30], [left + width + 10, top, 40, 40], "x"]})
    the_file = {"url": "https://media.test/files/a/part1.rar", "method": "GET"}
    heard({"link": {**the_file, "headers": [["Host", "media.test"]]}})
    ended = await following
    assert (ended["how"], ended["link"]["url"]) == ("link", the_file["url"])
    told = {"say": "fields", "run": "a1", "boxes": [[5, 5, 300, 30]]}
    assert pointer.did == [] and said[1:] == [told]


async def test_what_the_user_does_while_the_mouse_glides_keeps_its_own_timing(monkeypatch):
    """A tap's press waits for the mouse to glide there; its drag's moves and its release, which
    come meanwhile, follow it with the gaps they came with, not all at once. After a pause, what
    comes is played as it comes."""
    one, pointer, said = held()
    following = asyncio.create_task(one._follow())
    heard = one.browser.heard.put_nowait
    heard({"page": {"address": "https://media.test/file/abc", "title": "part1.rar"}})
    heard({"stuck": "free: another element covers it", "html": "<p>A wall</p>"})
    for _ in range(500):
        if said:
            break
        await asyncio.sleep(0.01)
    played: list[float] = []
    point = pointer.point

    def timed(x: int, y: int, down: bool) -> None:
        point(x, y, down)
        played.append(time.monotonic())

    async def glide(x: int, y: int) -> None:
        await asyncio.sleep(0.3)
        pointer.at = (x, y)

    monkeypatch.setattr(pointer, "point", timed)
    monkeypatch.setattr(pointer, "glide", glide)
    doing = [asyncio.create_task(one.mouse(10, 20, True))]
    for x, down, gap in ((30, True, 0.08), (40, True, 0.05), (40, False, 0.05)):
        await asyncio.sleep(gap)
        doing.append(asyncio.create_task(one.mouse(x, 20, down)))
    await asyncio.gather(*doing)
    gaps = [after - before for before, after in itertools.pairwise(played)]
    assert len(gaps) == 3 and gaps[0] > 0.07 and min(gaps[1:]) > 0.04, gaps
    await asyncio.sleep(0.6)  # (longer than the glide, and GAP)
    asked = time.monotonic()
    await one.mouse(50, 20, False)
    assert played[-1] - asked < 0.03
    following.cancel()
    await asyncio.gather(following, return_exceptions=True)


async def test_what_the_user_does_in_a_run_of_theirs_is_told_as_the_extension_records_it():
    """And as they want it, a pop-up that was closed is opened, and what's at a place on its window
    is told, and marked: by the extension, which is asked to. Not before the run is theirs. What's
    to be outlined is where it is on the window; of another page, there's nothing till it's told."""
    said: list[dict] = []
    one = Run(protocol.order({**ORDER, "plugin": None}), 1, lambda m: said.append(m) or True)
    left, top, _, _ = one.browser.desktop.window
    one.open("https://ads.test/")
    assert one.browser.asks.empty()
    one._stuck = {"how": "taken"}
    following = asyncio.create_task(one._follow())
    one.open("https://ads.test/")
    one.read(10, 20)
    assert one.browser.asks.get_nowait() == {"open": "https://ads.test/"}
    assert one.browser.asks.get_nowait() == {"read": (left + 10, top + 20)}
    one.mark("ad")  # (none of what there is to be marked as)
    one.mark("captcha")
    assert one.browser.asks.get_nowait() == {"mark": "captcha"}
    press = {"k": "press", "t": 1, "n": 3}
    found = {"text": "Wait 2 hours", "seconds": 7200, "by": "#sorry"}
    there = {**found, "box": [left + 10, top + 5, 30, 20]}
    marks = [{"as": "limit", **there}, {"as": "ad", **there}]
    page = {"address": "https://media.test/b", "title": "b", "status": 200}
    for word in (
        {"seen": press},
        {"read": there},
        {"read": None},
        {"marks": marks},
        {"page": page},
    ):
        one.browser.heard.put_nowait(word)
    the_file = {"url": "https://media.test/files/a/part1.rar", "method": "GET"}
    one.browser.heard.put_nowait({"link": {**the_file, "headers": [["Host", "media.test"]]}})
    assert (await following)["how"] == "link"
    assert said == [
        {"say": "seen", "run": "a1", "seen": press},
        {"say": "read", "run": "a1", "found": {**found, "box": [10, 5, 30, 20]}},
        {"say": "read", "run": "a1", "found": None},
        {"say": "marks", "run": "a1", "marks": [{"as": "limit", **found, "box": [10, 5, 30, 20]}]},
        {"say": "fields", "run": "a1", "boxes": []},
        {"say": "marks", "run": "a1", "marks": []},
    ]


async def test_whats_seen_in_a_plugins_run_is_told_too_and_is_no_sign_of_life(monkeypatch):
    """Its page has come to nothing still, whatever's asked for on it."""
    monkeypatch.setattr("dlui_browser.run.SILENCE", 0.3)
    one, _, said = held()
    seen = {"k": "ask", "t": 1, "id": "1", "url": "https://ads.test/"}

    async def goes_on() -> None:
        while True:
            one.browser.heard.put_nowait({"seen": seen})
            await asyncio.sleep(0.05)

    asking = asyncio.create_task(goes_on())
    ended = await asyncio.wait_for(one._follow(), 20)
    asking.cancel()
    assert ended["how"] == "failed" and ended["why"] == "the page is empty"
    assert {"say": "seen", "run": "a1", "seen": seen} in said


async def test_the_extension_asks_what_there_is_for_it_to_do(tmp_path, monkeypatch):
    """It's answered once there's something; or with nothing, after a while, to ask anew. What it
    says meanwhile, on another connection, is heard."""
    heard: list[dict] = []
    asks: asyncio.Queue[dict] = asyncio.Queue()
    path = str(tmp_path / "driver")
    server = await extension.listen(path, heard.append, asks)

    async def ask(request: bytes) -> bytes:
        reader, writer = await asyncio.open_unix_connection(path)
        with contextlib.closing(writer):
            writer.write(b"\5\1\0" + b"\5\1\0\3\6driver" + b"\0\x50" + request)
            assert len(await reader.readexactly(12)) == 12
            answer = await reader.readuntil(b"\r\n\r\n")
            size = int(re.search(rb"Content-Length: (\d+)", answer)[1])
            return answer + await reader.readexactly(size)

    asked = asyncio.create_task(ask(b"GET / HTTP/1.1\r\nHost: driver\r\n\r\n"))
    said = b'{"seen": 1}'
    head = b"POST / HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(said)
    assert (await ask(head + said)).startswith(b"HTTP/1.1 204")
    assert heard == [{"seen": 1}] and not asked.done()
    asks.put_nowait({"read": [1, 2]})
    assert (await asked).endswith(b'\r\n\r\n{"read": [1, 2]}')
    monkeypatch.setattr(extension, "WAITS", 0.01)
    nothing = asyncio.wait_for(ask(b"GET / HTTP/1.1\r\n\r\n"), 10)
    assert (await nothing).startswith(b"HTTP/1.1 204")
    server.close()


async def test_a_profiles_browser_is_the_users_and_its_address_bar_the_first_of_its_fields():
    """It's theirs from the start (``_browse``): a file's request ends nothing, nor does a host's
    word; where its page's text fields are is told with its address bar first, 32 in all."""
    said: list[dict] = []
    one = Run(protocol.order({**ORDER, "browse": True}), 1, lambda m: said.append(m) or True)
    one.browser.screen = pointer = Pointer()
    left, top, _, _ = one.browser.desktop.window
    one.browser.bar = [260, 48, 1400, 32]
    one._stuck = {"how": "taken"}
    following = asyncio.create_task(one._follow())
    heard = one.browser.heard.put_nowait
    the_file = {"url": "https://media.test/files/a/part1.rar", "method": "GET", "headers": []}
    heard({"link": the_file})
    heard({"ended": "limit", "text": "Wait 2 minutes", "seconds": 120})
    heard({"fields": [[left + 5, top + 5 + i, 300, 30] for i in range(40)]})
    for _ in range(500):
        if said:
            break
        await asyncio.sleep(0.01)
    (fields,) = said
    assert fields["boxes"][:2] == [[260, 48, 1400, 32], [5, 5, 300, 30]]
    assert len(fields["boxes"]) == 32 and not following.done()
    await one.mouse(10, 20, True)
    assert pointer.did[-1] == (left + 10, top + 20, True)
    following.cancel()


async def test_a_button_held_as_its_window_closes_is_let_go(monkeypatch):
    """Else it would be down still as they come back: a drag, of whatever they press then."""
    one, pointer, _ = held()
    closes = asyncio.Event()

    class Watch:
        def __init__(self, *given: object) -> None:
            pass

        async def send(self, path: str) -> None:
            await closes.wait()

    monkeypatch.setattr("dlui_browser.run.Watch", Watch)
    one._stuck = {"how": "failed"}
    one._shown.set()
    one.watch("a.sock")
    await one.mouse(10, 20, True)
    assert pointer.pressed
    closes.set()
    assert one._watched
    await one._watched
    assert not pointer.pressed


async def test_what_the_user_does_ends_with_the_run(monkeypatch):
    """What they do in a row stops where it is as the run ends, and what comes after that isn't
    begun: its screen goes then."""
    one, pointer, _ = held()
    gliding, does = asyncio.Event(), []

    async def glide(x: int, y: int) -> None:
        gliding.set()
        await asyncio.Event().wait()

    async def wiped() -> None:
        later = one.does(one.typed("late"))
        await asyncio.sleep(0.01)
        does.extend([later, one.browser.screen, [task.done() for task in doing]])

    async def browsing() -> dict:
        one._stuck = {"how": "failed"}
        doing.extend([one.does(one.mouse(10, 20, True)), one.does(one.typed("after"))])
        await gliding.wait()
        return {"how": "link"}

    doing: list[asyncio.Task | None] = []
    monkeypatch.setattr(pointer, "glide", glide)
    monkeypatch.setattr(one, "_browse", browsing)
    monkeypatch.setattr(one.browser, "wipe", wiped)
    await asyncio.wait_for(one.go(), 10)
    assert does == [None, pointer, [True, True]] and pointer.did == []


async def test_a_run_not_held_has_failed_as_its_plugin_gets_stuck():
    one, _, said = held(hold=False)
    one.browser.heard.put_nowait({"stuck": "no plugin step matched this page", "html": "<p>"})
    ended = await one._follow()
    assert (ended["how"], ended["html"]) == ("failed", "<p>") and said == []
    assert ended["why"] == "no plugin step matched this page"


def test_what_the_user_does_to_a_run_they_took_over():
    """Keys that a keyboard has, Ctrl with those that edit alone; a wheel's clicks, as many as
    there may be at once; and where a page's text fields are, on its window, as much of each as is
    there."""
    assert protocol.order({**ORDER, "hold": True}).hold
    assert not protocol.order(ORDER).hold and not protocol.order({**ORDER, "hold": 1}).hold
    assert protocol.key({"key": "a"}) == ("a", False, False)
    assert protocol.key({"key": "Enter", "shift": True, "ctrl": "yes"}) == ("Enter", False, True)
    assert protocol.key({"key": "v", "ctrl": True}) == ("v", True, False)
    held_down = {"key": "ArrowLeft", "ctrl": True, "shift": True}
    assert protocol.key(held_down) == ("ArrowLeft", True, True)
    for wrong in (
        {"key": "w", "ctrl": True},
        {"key": "A", "ctrl": True},
        {"key": "Tab", "ctrl": True},
        {"key": "Escape"},
        {"key": "F4"},
        {"key": "é"},
        {"key": "ab"},
        {"key": 7},
        {},
    ):
        with pytest.raises(protocol.Wrong):
            protocol.key(wrong)
    turned = [protocol.clicks(n) for n in (3, -2.7, 99, -99, True, "3", None, float("nan"))]
    assert turned == [3, -2, 20, -20, 0, 0, 0, 0]
    window = (100, 50, 800, 600)
    given = [
        [110, 60, 300, 30],
        [50, 40, 100, 20],
        [880, 640, 50, 50],
        [2000, 0, 10, 10],
        [1, 2, 3],
        "x",
        [100, 50, "w", 9],
    ]
    assert protocol.boxes(given, window) == [[10, 10, 300, 30], [0, 0, 50, 10], [780, 590, 20, 10]]
    assert len(protocol.boxes([[110, 60, 5, 5]] * 40, window)) == 32
    assert protocol.boxes({"x": 1}, window) == []


async def test_a_wheel_and_keys_as_the_user_has_them(monkeypatch):
    """Its wheel, where the mouse is taken: so many clicks each way. A named key with Shift and
    Ctrl as they were held; a letter with its own case, and Ctrl."""
    events: list[tuple] = []

    def fake_input(_x, kind, detail, **at) -> None:
        events.append((kind, detail, at))

    async def no_sleep(_seconds: float) -> None:
        pass

    # (the module's own names, not the stand-in Xlib's: what's patched there stays deleted after)
    monkeypatch.setattr(screen, "xtest", SimpleNamespace(fake_input=fake_input))
    keysyms = {"string_to_keysym": lambda name: f"<{name}>"}
    monkeypatch.setattr(screen, "XK", SimpleNamespace(**keysyms, XK_Shift_L="L", XK_Control_L="C"))
    monkeypatch.setattr(screen.asyncio, "sleep", no_sleep)
    s = screen.Screen(":99")
    s.x.keysym_to_keycodes.side_effect = lambda sym: [(sym, 1 if sym == ord("A") else 0)]
    s.x.keysym_to_keycode.side_effect = lambda sym: sym
    await s.wheel(300, 200, 2, -1)
    assert events[0] == (screen.X.MotionNotify, 0, {"x": 300, "y": 200})
    press, release = screen.X.ButtonPress, screen.X.ButtonRelease
    turned = [(kind, detail) for kind, detail, _ in events[1:]]
    assert turned == [(press, 5), (release, 5), (press, 5), (release, 5), (press, 6), (release, 6)]
    down, up = screen.X.KeyPress, screen.X.KeyRelease
    shift, ctrl, enter = "L", "C", "<Return>"
    for name, held_down, keys in (
        ("Enter", {"shift": True}, [(down, shift), (down, enter), (up, enter), (up, shift)]),
        ("a", {"ctrl": True}, [(down, ctrl), (down, ord("a")), (up, ord("a")), (up, ctrl)]),
        ("A", {"shift": True}, [(down, shift), (down, ord("A")), (up, ord("A")), (up, shift)]),
    ):
        events.clear()
        await s.key(name, **held_down)
        assert [(kind, detail) for kind, detail, _ in events] == keys


def test_what_the_user_types_is_what_a_keyboard_has():
    assert _typed("7Kq \n~") == "7Kq \n~"
    for wrong in (None, 7, "é", "\t", "\b", "\x1b", "x" * 401):
        with pytest.raises(protocol.Wrong):
            _typed(wrong)


@pytest.mark.parametrize(
    ("problem", "there", "answer"),
    [
        (None, True, (0, "ok")),
        (None, False, (1, "Not connected to dl-ui")),
        ("No namespaces", True, (1, "No namespaces")),
    ],
)
async def test_its_health_is_whether_dl_ui_can_use_it(
    monkeypatch, tmp_path, capsys, problem, there, answer
):
    """As its image checks it; and with no driver there, that."""
    monkeypatch.setattr(health, "ASKED", str(tmp_path / "health.sock"))
    assert await asyncio.to_thread(health.main) == 1
    assert "does not answer" in capsys.readouterr().out
    driver = Driver(problem)
    driver.writer = MagicMock(**{"is_closing.return_value": not there})
    async with await asyncio.start_unix_server(driver.health, health.ASKED):
        code = await asyncio.to_thread(health.main)
    assert (code, capsys.readouterr().out.strip()) == answer


async def test_the_users_hand_goes_to_a_run_only_while_its_theirs_or_a_captcha_waits(monkeypatch):
    """Its keys and text too."""
    did: list[str] = []
    one = Run(protocol.order(ORDER), 1, lambda _: True)
    screen_ = MagicMock(at=(0, 0), pressed=False)
    for name in ("glide", "key", "write", "wheel"):
        setattr(screen_, name, AsyncMock(side_effect=lambda *_, name=name: did.append(name)))
    screen_.point.side_effect = lambda *_: did.append("point")
    one.browser.screen = screen_

    async def hand() -> list[str]:
        did.clear()
        await one.mouse(10, 20, True)
        await one.wheel(10, 20, 1, 0)
        await one.key("a", False, False)
        await one.typed("x")
        return did[:]

    assert await hand() == []
    one._asked({"x": 5, "y": 5, "width": 300, "height": 65})
    assert await hand() == ["glide", "point", "glide", "wheel", "key", "write"]
    one._asked(None)
    assert await hand() == []


def test_it_reports_its_containers_usage_when_dl_ui_asks(monkeypatch):
    """The CPU time and memory of its own container (null where they can't be read), asked for
    without a run: they're no run's."""
    driver, written = Driver(), []
    driver.writer = MagicMock(**{"is_closing.return_value": False, "write": written.append})
    driver.writer.transport.get_write_buffer_size.return_value = 0
    monkeypatch.setattr("dlui_browser.__main__.usage", lambda: Usage(12.5, 3_000_000, 200 << 20))
    driver.obey(b'{"do": "usage"}')
    assert json.loads(written[-1]) == {
        "say": "usage",
        "at": 12.5,
        "cpu": 3_000_000,
        "memory": 200 << 20,
    }
    monkeypatch.setattr("dlui_browser.__main__.usage", lambda: None)
    driver.obey(b'{"do": "usage"}')
    assert json.loads(written[-1]) == {"say": "usage", "at": None, "cpu": None, "memory": None}


def test_the_mouse_is_where_the_display_has_it(monkeypatch):
    """In its middle, as a run begins. Taken to be in a corner, it would cross the page's top on
    its first way, and open a menu there that's in the way of the click."""
    there = MagicMock(root_x=960, root_y=540)
    shown = MagicMock()
    shown.Display().screen().root.query_pointer.return_value = there
    monkeypatch.setattr(screen, "display", shown)
    assert screen.Screen(":1").at == (960, 540)


def test_a_mouse_moves_along_a_curve():
    assert screen._curve((10, 20), (10, 20)) == [(10, 20)]
    path = screen._curve((100, 100), (600, 400), random.Random(1))
    assert len(path) >= 8 and path[-1] == (600, 400)
    assert all(x >= 0 and y >= 0 for x, y in path)
    assert all(a != b for a, b in itertools.pairwise(path))
    # Not a straight line: some intermediate point bows off the segment
    assert max(abs((y - 100) * 500 - (x - 100) * 300) for x, y in path) > 5000


async def test_a_press_moves_before_clicking_and_writes_hold_each_key(monkeypatch):
    events: list[tuple] = []

    def fake_input(_x, kind, detail, **at):
        events.append((kind, detail, at))

    sleeps: list[float] = []

    async def fast_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        events.append(("sleep", seconds, {}))

    monkeypatch.setattr(screen.xtest, "fake_input", fake_input)
    monkeypatch.setattr(screen.asyncio, "sleep", fast_sleep)

    s = screen.Screen(":99")
    s.x.keysym_to_keycodes.side_effect = lambda sym: [
        (sym, 1 if isinstance(sym, int) and ord("A") <= sym <= ord("Z") else 0)
    ]
    s.x.keysym_to_keycode.side_effect = lambda k: k

    s.at = (100, 100)
    await s.press(500, 350)
    motions = [at for kind, _, at in events if kind == screen.X.MotionNotify]
    assert len(motions) >= 8 and motions[-1] == {"x": 500, "y": 350}
    buttons = (screen.X.ButtonPress, screen.X.ButtonRelease)
    clicks = [kind for kind, _, _ in events if kind in buttons]
    assert clicks == [*buttons] and not s.pressed

    events.clear()
    await s.write("A")
    kinds = [kind for kind, _, _ in events]
    assert kinds == [
        screen.X.KeyPress,  # Shift
        screen.X.KeyPress,  # A
        "sleep",  # dwell
        screen.X.KeyRelease,  # A
        screen.X.KeyRelease,  # Shift
        "sleep",  # inter-key pause
    ]
    assert 0.035 <= events[2][1] <= 0.095

    # Cancelled mid-dwell still releases both key and modifier; mid-click releases button
    events.clear()

    async def cancel_sleep(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(screen.asyncio, "sleep", cancel_sleep)
    with pytest.raises(asyncio.CancelledError):
        await s.write("A")
    assert [kind for kind, _, _ in events] == [
        screen.X.KeyPress,
        screen.X.KeyPress,
        screen.X.KeyRelease,
        screen.X.KeyRelease,
    ]
    events.clear()

    async def cancel_on_click(_seconds: float) -> None:
        if s.pressed:
            raise asyncio.CancelledError

    monkeypatch.setattr(screen.asyncio, "sleep", cancel_on_click)
    with pytest.raises(asyncio.CancelledError):
        await s.press(500, 350)
    assert not s.pressed and events[-1][0] == screen.X.ButtonRelease

    # URL entry in open() uses no dwell between KeyPress and KeyRelease
    events.clear()
    monkeypatch.setattr(screen.asyncio, "sleep", fast_sleep)
    await s.open("a")
    first_release = next(i for i, (k, _, _) in enumerate(events) if k == screen.X.KeyRelease)
    assert "sleep" not in [k for k, _, _ in events[:first_release]]


# --- its screen, as dl-ui watches it ------------------------------------------------------------


def test_what_was_drawn_is_sent_in_the_tiles_it_touched():
    """As few rectangles of whole tiles as cover them, at the screen's edges no more of it."""
    assert watch.tiles([(70, 10, 1, 1)], 200, 120) == {(0, 1)}
    assert watch.boxes({(0, 1)}, 200, 120) == [(64, 0, 64, 64)]
    every = watch.tiles([(0, 0, 200, 120)], 200, 120)
    assert len(every) == 8 and watch.boxes(every, 200, 120) == [(0, 0, 200, 120)]
    # An L: a row of tiles at a time, those alike merged
    found = watch.tiles([(0, 0, 10, 120), (0, 100, 200, 20)], 200, 120)
    assert sorted(watch.boxes(found, 200, 120)) == [(0, 0, 64, 64), (0, 64, 200, 56)]
    assert watch.tiles([(-5, -5, 3, 3), (300, 0, 10, 10), (250, 0, 100, 10)], 200, 120) == set()


def test_only_the_tiles_whose_pixels_changed_are_sent():
    width, height = 128, 64
    shadow = bytearray(width * height * 4)
    pixels = bytearray(shadow)
    pixels[(10 * width + 100) * 4] = 255  # (a pixel of the second tile)
    found = watch.changed(shadow, bytes(pixels), (0, 0, width, height), width)
    assert found == {(0, 1)} and shadow == pixels
    assert watch.changed(shadow, bytes(pixels), (0, 0, width, height), width) == set()
    everything = watch.changed(shadow, bytes(pixels), (0, 0, width, height), width, True)
    assert everything == {(0, 0), (0, 1)}


def test_a_frame_is_as_dl_ui_reads_it():
    """dl-ui's half (filehosts/screen.py) puts it on the screen it keeps, as it was."""
    width, height = 200, 120
    shown = bytearray(random.Random(3).randbytes(width * height * 4))
    kept = Kept(Path("/nowhere"), "a1", lambda **message: True)
    whole = [((0, 0, width, height), watch.cut(shown, (0, 0, width, height), width))]
    assert len(kept.take(watch.frame((width, height), None, whole)[5:])) == 8  # (all, at first)
    shown[(70 * width + 70) * 4] ^= 0xFF
    boxes = [(0, 0, 200, 64), (64, 64, 64, 56)]
    parts = [(box, watch.cut(shown, box, width)) for box in boxes]
    said = watch.frame((width, height), (5, 6, True), parts)
    assert said[:1] == b"F" and struct.unpack("<I", said[1:5])[0] == len(said) - 5
    assert kept.take(said[5:]) == watch.tiles(boxes, width, height)
    assert (kept.size, kept.mouse) == ((width, height), (5, 6, True))
    assert kept.pixels == shown
    kept.take(watch.frame((width, height), None, [])[5:])
    assert kept.mouse is None


class Drawn:
    """A display, as a run's Watch has it: its pixels, and what's drawn on it (DAMAGE's word)."""

    def __init__(self, size: tuple[int, int]) -> None:
        self.size, self.events = size, []
        self.pixels = bytearray(size[0] * size[1] * 4)

    def draw(self, box: tuple[int, int, int, int], color: bytes) -> None:
        x, y, w, h = box
        for row in range(y, y + h):
            at = (row * self.size[0] + x) * 4
            self.pixels[at : at + w * 4] = color * w
        area = SimpleNamespace(x=x, y=y, width=w, height=h)
        self.events.append(SimpleNamespace(type="drawn", area=area))

    def pending_events(self) -> int:
        return len(self.events)

    def next_event(self) -> SimpleNamespace:
        return self.events.pop(0)

    def get_image(self, x: int, y: int, w: int, h: int, *_: object) -> SimpleNamespace:
        return SimpleNamespace(data=self.part((x, y, w, h)))

    def part(self, box: tuple[int, int, int, int]) -> bytes:
        return watch.cut(self.pixels, box, self.size[0])


def test_what_is_sent_is_firefoxs_window():
    """Where it was put alone, bars and all: all of it first, then what changes there (not around
    it), with the mouse while it's on it."""
    shown, mouse = Drawn((200, 120)), [(5, 5, False)]
    sent = watch.Watch(":1", lambda: mouse[0], (0, 30, 200, 90))
    sent.x = sent.root = shown
    sent.drawn = "drawn"
    kept = Kept(Path("/nowhere"), "a1", lambda **message: True)
    shown.draw((0, 0, 200, 120), b"\x10\x20\x30\x00")
    shown.events.clear()  # (drawn before it's watched: nothing says so)
    kept.take(sent.look()[5:])
    assert (kept.size, kept.mouse) == ((200, 90), None)
    assert kept.pixels == shown.part((0, 30, 200, 90))
    shown.draw((10, 5, 20, 20), b"\xff\0\0\0")  # (not on it)
    assert sent.look() is None
    shown.draw((70, 70, 10, 10), b"\0\0\xff\0")
    mouse[0] = (75, 55, True)
    assert kept.take(sent.look()[5:]) == {(0, 1)}
    assert (kept.size, kept.mouse) == ((200, 90), (75, 25, True))
    assert kept.pixels == shown.part((0, 30, 200, 90))
    mouse[0] = (75, 20, False)
    assert kept.take(sent.look()[5:]) == set() and kept.mouse is None


async def test_a_frame_is_sent_once_dl_ui_has_had_the_one_before(tmp_path, monkeypatch):
    """And none once dl-ui lets go of it: the display's left as it was."""
    monkeypatch.setattr(watch, "EVERY", 0)
    looked, closed = [], []
    sent = watch.Watch(":1", lambda: (0, 0, False), (0, 0, 64, 64))
    monkeypatch.setattr(sent, "open", lambda: None)
    monkeypatch.setattr(sent, "close", lambda: closed.append(True))
    one = b"F" + struct.pack("<I", 1) + b"x"
    monkeypatch.setattr(sent, "look", lambda: looked.append(1) or one)
    heard: asyncio.Queue[tuple] = asyncio.Queue()

    async def dl_ui(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await heard.put((reader, writer))

    path = tmp_path / "a1.screen.sock"
    server = await asyncio.start_unix_server(dl_ui, str(path))
    sending = asyncio.create_task(sent.send(str(path)))
    reader, writer = await asyncio.wait_for(heard.get(), 10)
    assert await reader.readexactly(6) == b"F\x01\x00\x00\x00x"
    with pytest.raises(TimeoutError):  # (not before it's had)
        await asyncio.wait_for(reader.readexactly(1), 0.3)
    writer.write(watch.GOT)
    assert await asyncio.wait_for(reader.readexactly(6), 10) == b"F\x01\x00\x00\x00x"
    writer.close()
    await asyncio.wait_for(sending, 10)
    server.close()
    assert len(looked) == 2 and closed == [True]


async def test_its_sent_no_more_once_dl_ui_lets_go_though_nothing_changes(tmp_path, monkeypatch):
    """(No frame for its letting go to be found by: the display isn't watched on and on.)"""
    closed = []
    sent = watch.Watch(":1", lambda: (0, 0, False), (0, 0, 64, 64))
    monkeypatch.setattr(sent, "open", lambda: None)
    monkeypatch.setattr(sent, "close", lambda: closed.append(True))
    frames = iter([b"F" + struct.pack("<I", 1) + b"x"])
    monkeypatch.setattr(sent, "look", lambda: next(frames, None))
    heard: asyncio.Queue[tuple] = asyncio.Queue()

    async def dl_ui(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await heard.put((reader, writer))

    path = tmp_path / "a1.screen.sock"
    server = await asyncio.start_unix_server(dl_ui, str(path))
    sending = asyncio.create_task(sent.send(str(path)))
    reader, writer = await asyncio.wait_for(heard.get(), 10)
    assert await reader.readexactly(6) == b"F\x01\x00\x00\x00x"
    writer.write(watch.GOT)
    await writer.drain()
    writer.close()
    await asyncio.wait_for(sending, 10)
    server.close()
    assert closed == [True]


async def test_a_runs_screen_is_sent_from_its_display_on_and_to_the_last_socket_asked(
    monkeypatch,
):
    """Asked for before its display is there, it waits for that; asked for again, it goes to
    the new socket alone; and it's sent no more as the run ends. Its mouse is where its screen
    has it, and what's sent is Firefox's window, where its desktop put it."""
    began: asyncio.Queue[str] = asyncio.Queue()
    ended: list[str] = []
    made: list[Sent] = []

    class Sent:
        def __init__(self, name: str, mouse, part) -> None:
            self.mouse, self.part = mouse, part
            made.append(self)

        async def send(self, path: str) -> None:
            await began.put(path)
            try:
                await asyncio.Event().wait()
            finally:
                ended.append(path)

    monkeypatch.setattr("dlui_browser.run.Watch", Sent)
    one, pointer, _ = a_run()
    pointer.at = (3, 4)
    one.watch("/run/dl-ui-browser/first.sock")
    await asyncio.sleep(0)
    assert began.empty()  # (no display yet)
    one._shown.set()
    assert await asyncio.wait_for(began.get(), 10) == "/run/dl-ui-browser/first.sock"
    assert made[0].mouse() == (3, 4, False) and made[0].part == one.browser.desktop.window
    one.watch("/run/dl-ui-browser/second.sock")
    assert await asyncio.wait_for(began.get(), 10) == "/run/dl-ui-browser/second.sock"
    await one.unwatch()
    assert ended == ["/run/dl-ui-browser/first.sock", "/run/dl-ui-browser/second.sock"]


def test_where_its_screen_goes_is_a_socket_in_the_shared_folder():
    message = {"run": "a1", "screen": "a1.screen.sock"}
    assert protocol.screen(message) == "/run/dl-ui-browser/a1.screen.sock"
    for wrong in ("../x.sock", "control.sock", "", None, 7, "x" * 65):
        with pytest.raises(protocol.Wrong):
            protocol.screen({**message, "screen": wrong})


# --- its extension -----------------------------------------------------------------------------


def test_what_dl_ui_is_told_fits_its_line():
    """However much a page has to it: a line too long ends what's said, for every browser. And the
    two halves are for each other."""
    assert protocol.MOST == LINE and protocol.VERSION.split(".")[0] == VERSION.split(".")[0]
    said = {"say": "ended", "run": "a1", "how": "failed", "why": "nothing to press"}
    html, picture_ = "\u6f22" * (1 << 20), "A" * (14 << 20)
    whole = {**said, "html": html, "picture": "A" * (5 << 20)}
    assert json.loads(line(whole)) == whole
    assert json.loads(line({**whole, "picture": picture_})) == {**whole, "picture": None}
    assert json.loads(line({**said, "html": html * 6})) == {**said, "html": None}
    stuck = {**whole, "say": "stuck", "picture": picture_}  # (held: as it'd be of its failure)
    assert json.loads(line(stuck)) == {**stuck, "picture": None}
    assert line({"say": "captcha", "run": "a1", "picture": "A" * (17 << 20)}) is None
    assert json.loads(line({**said, "why": "\ud83d"}))["why"] == "?"  # (half a letter)
    assert protocol.words("New \ud83d") == "New ?"


async def test_what_the_extension_says_is_heard(tmp_path):
    """As Firefox sends it: SOCKS5, for a host that isn't there, then HTTP."""
    heard: list[dict] = []
    server = await extension.listen(str(tmp_path / "driver"), heard.append, asyncio.Queue())
    reader, writer = await asyncio.open_unix_connection(str(tmp_path / "driver"))
    writer.write(b"\5\1\0")
    assert await reader.readexactly(2) == b"\5\0"
    name = b"driver.invalid"
    writer.write(b"\5\1\0\3" + bytes([len(name)]) + name + b"\0\x50")
    assert (await reader.readexactly(10))[:2] == b"\5\0"
    for said in ({"ready": True}, {"wait": 5}, []):
        body = json.dumps(said).encode()
        head = f"POST / HTTP/1.1\r\nHost: driver.invalid\r\nContent-Length: {len(body)}\r\n\r\n"
        writer.write(head.encode() + body)
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 204 ")
    assert heard == [{"ready": True}, {"wait": 5}]
    writer.write(b"POST / HTTP/1.1\r\nContent-Length: 99999999\r\n\r\n")
    assert await reader.read() == b""  # (too much at once: hung up on)
    server.close()


def test_a_runs_extension_has_its_plugin_and_its_sockets(tmp_path):
    order = protocol.order(ORDER)
    extension.write(tmp_path / "x", order, "/runs/1/driver")
    text = (tmp_path / "x/run.js").read_text()
    given = json.loads(text[text.index("{") : text.rindex("}") + 1])
    assert given["relay"] == f"file://{order.relay}"
    assert given["driver"] == "file:///runs/1/driver"
    assert given["plugin"] == order.plugin and given["taken"] is given["browse"] is False
    extension.write(tmp_path / "y", protocol.order({**ORDER, "plugin": None}), "/d")
    text = (tmp_path / "y/run.js").read_text()
    given = json.loads(text[text.index("{") : text.rindex("}") + 1])
    assert given["taken"] is True
    manifest = json.loads((tmp_path / "x/manifest.json").read_text())
    named = {*manifest["background"]["scripts"], *manifest["content_scripts"][0]["js"]}
    assert named <= {path.name for path in (tmp_path / "x").iterdir()}


def test_a_picture():
    red, blue = b"\0\0\xff\0", b"\xff\0\0\0"  # (as X has them)
    shown = Image.open(io.BytesIO(picture.png((red * 2 + blue) * 2, 3, 2)))
    assert shown.size == (3, 2)
    assert [shown.getpixel((x, 1)) for x in range(3)] == [(255, 0, 0)] * 2 + [(0, 0, 255)]


# --- its image ----------------------------------------------------------------------------------


@pytest.mark.skipif(not shutil.which("ldd") or sys.platform != "linux", reason="needs ldd")
def test_a_program_is_picked_with_its_libraries(tmp_path):
    """Those it names itself, as the loader finds them; no more of a folder than is asked for;
    nothing setuid."""
    program = os.path.realpath(shutil.which("sh"))
    names = pick.needed(program)
    listed = subprocess.run(["ldd", program], capture_output=True, text=True, check=True).stdout
    assert names and all(name in listed for name in names)
    assert pick.needed(__file__) == []
    source = tmp_path / "source"
    (source / "more").mkdir(parents=True)
    (source / "tool").write_text("x")
    (source / "tool").chmod(0o4755)
    (source / "more/kept").write_text("x")
    (source / "more/left").write_text("x")
    (source / "link").symlink_to("more/kept")
    os.utime(source / "more", (10**9, 10**9))
    picker = pick.Picker(str(tmp_path / "image"))
    (tmp_path / "image").mkdir()
    picker.pick(f"{source}/link")
    picker.pick(f"{source}/more but */left")
    picker.pick(f"{source}/tool")
    with pytest.raises(SystemExit, match="there's no"):
        picker.pick(f"{source}/none")
    picker.finish()
    image = Path(f"{tmp_path}/image{source}")
    assert sorted(str(p.relative_to(image)) for p in image.rglob("*")) == [
        *("link", "more", "more/kept", "tool")
    ]
    assert stat.S_IMODE((image / "tool").stat().st_mode) == 0o755
    assert (image / "more").stat().st_mtime == 10**9
