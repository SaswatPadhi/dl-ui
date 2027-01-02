"""File hosts, by their parts: which links are theirs and what those are of (``filehosts.hosts``),
what the browser's container says, as far as it's taken (``filehosts.browser``), where a browser
gets by its way out (``filehosts/relay_run.py``), and a file asked for as its Firefox would have
(``downloaders/filehost_run.py``), from a stand-in host."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import random
import re
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dlui.downloaders import JobState, default_registry, filehost_run
from dlui.downloaders.filehost_run import NOTE, Dead, numbered, safe_name, sent_on
from dlui.downloaders.matchers import same_key
from dlui.filehosts import browser
from dlui.filehosts.hosts import KNOWN, PLUGINS, Hosts
from dlui.queue.runs import kept_stats
from tests.support.browser import HEADERS
from tests.support.servers import HttpProxy, Socks5Proxy

# --- whose links are whose ------------------------------------------------------------------------

FIRST = {
    "name": "First",
    "links": r"^https?://(www\.)?first\.test/file/(?<id>\w+)(/(?<name>[^/?#]+?)(\.html?)?)?/?([?#]|$)",
    "between": 3600,
    "pages": r"^https?://(www\.)?first\.test/",
    "steps": [{"press": "a.free"}],
}


def plugins(config: Path, **given: Any) -> Hosts:
    """Those a dl-ui finds in its /config."""
    folder = config / PLUGINS
    folder.mkdir(parents=True, exist_ok=True)
    for name, plugin in given.items():
        text = plugin if isinstance(plugin, str) else json.dumps(plugin)
        (folder / f"{name}.json").write_text(text)
    KNOWN.look(config)
    return KNOWN


@pytest.fixture(autouse=True)
def none_after(tmp_path) -> Iterator[None]:
    yield
    KNOWN.look(tmp_path / "none")


@pytest.mark.parametrize(
    ("link", "id_", "name"),
    [
        ("https://first.test/file/0a1B/Some.File.part1.rar.html", "0a1B", "Some.File.part1.rar"),
        ("http://www.first.test/file/0a1B/A%20film.mkv?from=there", "0a1B", "A film.mkv"),
        ("https://first.test/file/0a1B/..%2F..%2Fetc%2Fpasswd", "0a1B", "passwd"),
        ("https://FIRST.test/file/0a1B/", "0a1B", None),
    ],
)
def test_a_link_is_its_hosts(tmp_path, link, id_, name):
    host = plugins(tmp_path, first=FIRST).of(link)
    assert (host.id, host.of(link)["id"], host.file_name(link)) == ("first", id_, name)
    assert same_key(link) == same_key(link.replace("https:", "http:")) == f"first {id_}"
    tool = default_registry().resolve(link)
    assert (tool.id, tool.site(link), tool.initial_title(link, {})) == ("filehost", "First", name)


def test_other_links_arent(tmp_path):
    """A host's own pages neither, but a file's; nor any, without a plugin for it."""
    link = "https://first.test/file/0a1B"
    tool = default_registry().get("filehost")
    assert not tool.score(link) and "plugin" in tool.refuses(link)
    plugins(tmp_path, first=FIRST)
    assert tool.score(link) and tool.refuses(link) is None
    others = (
        "https://first.test/",
        "https://first.test/premium",
        "https://notfirst.test/file/0a1B",
    )
    for other in (*others, "https://example.com/first.test/file/0a1B"):
        assert KNOWN.of(other) is None and not tool.score(other), other


def test_plugins_are_taken_as_they_are_now(tmp_path):
    """Changed, added or gone, while dl-ui runs; one can be like another; and one that isn't a
    plugin says why."""
    given = {
        "first": FIRST,
        "sister": {
            **{"like": "first", "name": "Sister", "links": "^https?://sister\\.test/"},
            **{"alone": True, "no_resume": True},
        },
        "nameless": {"links": "x", "pages": "x"},
        "wrong": {"name": "Wrong", "links": "(", "pages": "x"},
        "orphan": {"like": "nobody", "name": "Orphan"},
        "odd": {"like": ["first"], "name": "Odd"},
        "never": {"name": "Never", "links": "x", "pages": "x", "between": "an hour"},
        "maybe": {"name": "Maybe", "links": "x", "pages": "x", "alone": "mostly"},
        "mostly": {"name": "Mostly", "links": "x", "pages": "x", "no_resume": "mostly"},
        "broken": "{",
        "deep": "[" * 200_000,
        "list": "[]",
        "huge": json.dumps({**FIRST, "notes": "x" * (1 << 20)}),
    }
    hosts = plugins(tmp_path, **given)
    (tmp_path / PLUGINS / "notes.txt").write_text("not one")
    assert hosts.of("https://sister.test/a").plugin == {k: FIRST[k] for k in ("pages", "steps")}
    assert hosts.of("https://sister.test/a").between == 3600
    assert [(host.alone, host.no_resume) for host in hosts] == [(False, False), (True, True)]
    assert hosts.plugins == sorted(given)
    assert set(hosts.wrong) == set(given) - {"first", "sister"}
    assert "nobody" in hosts.wrong["orphan"] and "pattern" in hosts.wrong["wrong"]
    hosts = plugins(tmp_path, first={**FIRST, "name": "First, mended"}, wrong=FIRST)
    assert hosts.of("https://first.test/file/a").name == "First, mended"
    assert "wrong" not in hosts.wrong
    (tmp_path / PLUGINS / "first.json").unlink()
    (tmp_path / PLUGINS / "wrong.json").unlink()
    KNOWN.look(tmp_path)
    assert hosts.of("https://first.test/file/a") is None and "sister" in hosts.wrong


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ({}, 'missing "name", "links", "pages"'),
        ({**FIRST, "extra": 1}, "unknown keys: extra"),
        ({k: v for k, v in FIRST.items() if k != "pages"}, 'missing "pages"'),
        ({**FIRST, "pages": "("}, 'invalid "pages" pattern'),
        ({**FIRST, "notes": 123}, '"notes" must be a string'),
        ({**FIRST, "file": "https://dl/"}, '"file" must be a list'),
        ({**FIRST, "file": ["["]}, 'invalid "file" \\[1\\] pattern'),
        ({**FIRST, "title": "div >"}, 'invalid "title" selector'),
        ({**FIRST, "captcha": []}, '"captcha" must be an object'),
        ({**FIRST, "captcha": {"sitekey": "x"}}, "unknown keys: sitekey"),
        ({**FIRST, "captcha": {"box": "a["}}, 'invalid "captcha": box selector'),
        ({**FIRST, "captcha": {"within": 0}}, '"captcha": within'),
        ({**FIRST, "captcha": {"typing": "yes"}}, '"captcha": typing'),
        ({**FIRST, "steps": {}}, '"steps" must be a list'),
        ({**FIRST, "steps": [{"press": "a"}] * 101}, "at most 100"),
        ({**FIRST, "steps": ["click"]}, "step 1 must be an object"),
        ({**FIRST, "steps": [{"click": "a"}]}, "step 1 has unknown keys: click"),
        ({**FIRST, "steps": [{"name": "only"}]}, r"step 1 \(only\) must have exactly one action"),
        ({**FIRST, "steps": [{"press": "a", "gone": "x"}]}, "must have exactly one action"),
        ({**FIRST, "steps": [{"press": "a", "in": "#x"}]}, "in requires"),
        ({**FIRST, "steps": [{"limit": "wait", "says": "^Go"}]}, "says requires press or close"),
        ({**FIRST, "steps": [{"wait": r"\d+", "seconds": 30}]}, "seconds requires limit"),
        ({**FIRST, "steps": [{"gone": "missing", "wait": r"\d+"}]}, "wait cannot be combined"),
        ({**FIRST, "steps": [{"limit": "wait", "alone": True}]}, "alone cannot be combined"),
        ({**FIRST, "steps": [{"wait": r"\d+", "alone": "yes"}]}, "alone must be true or false"),
        ({**FIRST, "steps": [{"press": "a", "says": "("}]}, "invalid step 1: says pattern"),
        ({**FIRST, "steps": [{"press": "div > > a"}]}, "invalid step 1: press selector"),
        ({**FIRST, "steps": [{"press": "div:not(.a"}]}, "invalid step 1: press selector"),
        ({**FIRST, "steps": [{"press": "|"}]}, "invalid step 1: press selector"),
        ({**FIRST, "steps": [{"press": "a", "name": "   "}]}, "step 1: name must be"),
    ],
)
def test_invalid_plugin_schema_is_rejected(tmp_path, bad, why):
    """Browser-side plugin fields, regexes, CSS selectors and step combinations are validated in
    dl-ui too, with line numbers when loaded from JSON."""
    text = json.dumps(bad, indent=2)
    hosts = plugins(tmp_path, bad=text)
    assert "bad" in hosts.wrong
    assert re.search(why, hosts.wrong["bad"]), hosts.wrong["bad"]


def test_modern_selectors_lookbehinds_and_like_chains(tmp_path):
    """Valid modern CSS selectors (:nth-child, :has, :popover-open, +, ~), JS variable-width
    lookbehinds, and multi-level ``like`` chains are accepted; ``like`` cycles are rejected with a
    line number."""
    rich = {
        **FIRST,
        "title": "div.main > h1:nth-child(2) + span ~ a:has(> em)",
        "pages": r"(?<=https?://)[^/]+\.test/",
        "steps": [
            {"press": 'button[data-x="a>b" i]:not(.off):popover-open', "says": r"^(?<word>free)$"},
            {"wait": r"^\d+$", "in": ".timer\\:box", "alone": True},
            {"limit": "Come back", "in": "#notice", "seconds": 3600},
        ],
    }
    mid = {"like": "base", "name": "Mid", "links": r"^https?://mid\.test/"}
    leaf = {"like": "mid", "name": "Leaf", "links": r"^https?://leaf\.test/"}
    loop_a = json.dumps({"like": "loop_b", "name": "A", "links": "a"}, indent=2)
    loop_b = json.dumps({"like": "loop_a", "name": "B", "links": "b"}, indent=2)
    self_ref = json.dumps({"like": "self_ref", "name": "S", "links": "s"}, indent=2)
    hosts = plugins(
        tmp_path, base=rich, mid=mid, leaf=leaf, loop_a=loop_a, loop_b=loop_b, self_ref=self_ref
    )
    assert hosts.of("https://leaf.test/1").plugin == hosts.of("https://first.test/file/1").plugin
    for name in ("loop_a", "loop_b", "self_ref"):
        assert "cycle" in hosts.wrong[name] and hosts.wrong[name].endswith("(line 2)")


def test_edited_validation_order(tmp_path, monkeypatch):
    """``Hosts.edited`` checks size before JSON, and JSON before disk/schema; oversized sibling
    files on disk are skipped without reading."""
    from dlui.filehosts.hosts import BIGGEST, TOO_BIG, NotOne

    hosts = Hosts()
    looked = []
    monkeypatch.setattr(hosts, "look", lambda config_dir=None: looked.append(config_dir))
    with pytest.raises(NotOne, match=re.escape(TOO_BIG)):
        hosts.edited("a", "{" + "x" * BIGGEST, tmp_path)
    with pytest.raises(NotOne, match=r"^Invalid JSON:.*\(line 1\)$"):
        hosts.edited("a", "{", tmp_path)
    assert looked == []  # Neither size nor JSON errors touch disk

    monkeypatch.undo()
    (tmp_path / PLUGINS).mkdir(parents=True)
    (tmp_path / PLUGINS / "huge.json").write_text("{" + "x" * BIGGEST)
    hosts = Hosts()
    edited = hosts.edited("first", json.dumps(FIRST), tmp_path)
    assert list(edited) == ["first"]
    with pytest.raises(NotOne, match=r"unknown keys: extra \(line 11\)$"):
        hosts.edited("first", json.dumps({**FIRST, "extra": 1}, indent=2), tmp_path)


# --- what the container says ----------------------------------------------------------------------

GET = {"url": "https://media.test/a", "method": "GET", "headers": [["Host", "media.test"]]}


def test_a_files_request_is_taken_as_it_is():
    given = {"headers": [["Host", "media.test"]], "url": "https://media.test/a"}
    assert browser.link(GET) == {**given, "body": None, "asked": False}
    form = {**GET, "method": "POST", "body": "a=1&b=%20", "asked": True}
    assert browser.link(form) == {**given, "body": "a=1&b=%20", "asked": True}
    assert browser.link({**GET, "method": "POST"})["body"] == ""


@pytest.mark.parametrize(
    "wrong",
    [
        {"url": "file:///etc/passwd"},
        {"url": "https://media.test/a\nX: 1"},
        {"method": "PUT"},
        {"body": "a=1"},  # (a GET's)
        {"method": "POST", "body": "a=1\r\n\r\nGET /"},
        {"method": "POST", "body": {"a": 1}},
        {"headers": []},
        {"headers": None},
        {"headers": [["X"]]},
        {"headers": [["X", 1]]},
        {"headers": [["X", "1\r\nHost: elsewhere"]]},
        {"headers": [["X: 1\r\nY", "1"]]},
        {"headers": [["", "1"]]},
        {"headers": [["X y", "1"]]},
        {"headers": [["X", "\x01"]]},
        {"headers": [["X", "1"]] * 101},
    ],
)
def test_what_isnt_a_files_request(wrong):
    assert browser.link({**GET, **wrong}) is None


def heard(session: browser.Session) -> dict:
    """The last thing that's said of a browser, soon."""

    async def all_of_it() -> dict:
        async with asyncio.timeout(5):
            while (said := await session.next())["say"] != "ended":
                pass
        return said

    return asyncio.run(all_of_it())


def test_how_it_ended_is_heard_whatever_was_said_before(tmp_path):
    session = browser.Session(browser.Browser(tmp_path), "one")
    for _ in range(5000):
        session.heard({"say": "pressed", "step": "x"})
    session.heard({"say": "ended", "how": "link"})
    session.heard({"say": "ended", "how": "lost"})
    assert heard(session)["how"] == "link"


def test_a_browser_that_isnt_there_any_more_says_so(tmp_path):
    """Its container has just gone: nothing's waited for, nor as it's closed."""

    async def asked() -> dict:
        async with asyncio.timeout(5), browser.Browser(tmp_path).open("one") as session:
            return await session.next()

    assert asyncio.run(asked()) == {"say": "ended", "how": "lost"}


def test_words_and_numbers():
    assert browser.words("  a\n b\tc ", 3) == "a b" and len(browser.words("x" * 9000)) == 500
    assert browser.words(7) is None and browser.words(" \n") is None
    assert [browser.number(n) for n in (True, "1", None, float("nan"), -1)] == [None] * 5
    assert browser.number(float("inf")) is None and browser.number(10**9) == 7 * 86400


# --- a browser's way out --------------------------------------------------------------------------


class _Heard(socketserver.BaseRequestHandler):
    """An HTTP proxy that reaches nothing: what it's told."""

    said: list[str]

    def handle(self) -> None:
        self.request.settimeout(20)
        told = b""
        while not told.endswith(b"\r\n\r\n") and (data := self.request.recv(4096)):
            told += data
        self.said.append(told.decode())
        self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")


@pytest.fixture
def way(tmp_path) -> Iterator[Callable[[int, str], tuple[int, list[str], list[dict]]]]:
    """One through an HTTP proxy, asked for a host (as SOCKS5 has it: which kind of address it is,
    and that): its answer, what the proxy was told, and what the relay said of it."""

    class Heard(_Heard):
        said: list[str] = []

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Heard)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    spec = {"proxy": f"http://user:secret@127.0.0.1:{server.server_address[1]}", "mine": []}
    (given := tmp_path / "way.json").write_text(json.dumps(spec))
    run = Path(browser.__file__).with_name("relay_run.py")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(tmp_path / "way.sock"))
        listener.listen()
        argv = [sys.executable, "-I", "-S", str(run), str(given)]
        relay = subprocess.Popen(argv, stdin=listener, stdout=subprocess.PIPE, text=True)

    def ask(kind: int, host: str) -> tuple[int, list[str], list[dict]]:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(20)
            sock.connect(str(tmp_path / "way.sock"))
            if kind in (1, 4):
                name = socket.inet_pton(socket.AF_INET if kind == 1 else socket.AF_INET6, host)
            else:
                name = bytes([len(host.encode())]) + host.encode()
            sock.sendall(
                b"\x05\x01\x00\x05\x01\x00" + bytes([kind]) + name + struct.pack("!H", 443)
            )
            answers = sock.makefile("rb").read(12)
        relay.kill()
        said = relay.communicate()[0].splitlines()
        return answers[3], Heard.said, [json.loads(line) for line in said]

    yield ask
    relay.kill()
    relay.wait()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("kind", "host", "as_"),
    [
        (3, "media.test", "media.test"),
        (3, "xn--caf-dma.media.test.", "xn--caf-dma.media.test."),
        (3, "r3---sn_a.media.test", "r3---sn_a.media.test"),
        (3, "1.media.test", "1.media.test"),
        (3, "93.184.216.34", "93.184.216.34"),
        (1, "93.184.216.34", "93.184.216.34"),
        (3, "2606:4700:0::1111", "[2606:4700::1111]"),
        (4, "2606:4700::1111", "[2606:4700::1111]"),
    ],
)
def test_a_host_out_there_is_the_proxys_to_reach(way, kind, host, as_):
    code, told, said = way(kind, host)
    sign_in = "Proxy-Authorization: Basic dXNlcjpzZWNyZXQ="
    assert told == [f"CONNECT {as_}:443 HTTP/1.1\r\nHost: {as_}:443\r\n{sign_in}\r\n\r\n"]
    assert code == 4 and [list(line) for line in said] == [["host"], ["failed", "why"]]


@pytest.mark.parametrize(
    "host",
    [
        *(
            "127.0.0.1",
            "127.0.0.1.",
            "127.1",
            "0177.0.0.1",
            "0x7f.0.0.1",
            "0x7f000001",
            "017700000001",
        ),
        *(
            "2130706433",
            "0",
            "0.0.0.0",
            "10.0.0.1",
            "192.168.1",
            "169.254.169.254",
            "169.254.43518",
        ),
        *("::1", "[::1]", "::ffff:127.0.0.1", "[::ffff:127.0.0.1]", "::7f00:1", "64:ff9b::7f00:1"),
        *("fe80::1", "fe80::1%eth0", "fd00::1", "localhost", "LOCALHOST.", "nas", "nas.home.arpa"),
        *("metadata.google.internal", "dl-ui.lan", "a.localhost."),
        *("224.0.0.1", "ff02::1", "fec0::1"),
    ],
)
def test_nothing_local_is_asked_of_the_proxy(way, host):
    """However it's written: a proxy may look it up as the C library does, which takes many ways
    (a browser has only the first of them)."""
    code, told, said = way(3, host)
    assert code and told == []
    assert said in ([], [{"failed": repr(host), "why": "not a valid host"}])


@pytest.mark.parametrize(
    ("kind", "host"),
    [
        (
            3,
            "media.test:80 HTTP/1.1\r\nX: 1\r\n\r\nGET http://media.test/ HTTP/1.1\r\nHost: a.test",
        ),
        (3, "2606:4700::1111%1 HTTP/1.1\r\nX: 1\r\nY: "),
        (3, "media.test\n=== Exit code 0"),
        (3, "media.test\x1b[2J"),
        (3, "me dia.test"),
        (3, "media.test:80"),
        (3, "media.test/a"),
        (3, "user@media.test"),
        (3, "media..test"),
        (3, "."),
        (3, ""),
        (3, "caf\u00e9.test"),
        (3, f"{'a' * 64}.test"),
        (0, "media.test"),
        (2, "media.test"),
        (5, "media.test"),
    ],
)
def test_what_isnt_a_host_gets_nowhere(way, kind, host):
    """Only a browser that's been taken over asks so. Not a word of it reaches the proxy, which
    would take a line of it for dl-ui's own; and the log has it with its line's ends spelled out."""
    code, told, said = way(kind, host)
    assert code and told == []
    assert [line["failed"].isprintable() for line in said] == ([True] if kind == 3 else [])


# --- its file -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("a.rar", "a.rar"),
        ("../../etc/passwd", "passwd"),
        ("C:\\films\\a.mkv", "a.mkv"),
        ("..hidden", "hidden"),
        (". .bashrc", "bashrc"),
        (" . . a.rar ", "a.rar"),
        (". ..", None),
        (". .", None),
        ("a\0b\n.zip", "ab.zip"),
        (" / ", None),
        ("", None),
        ("é" * 150 + ".rar", "é" * 98 + ".rar"),
    ],
)
def test_a_files_name_is_a_name_alone(said, name):
    assert safe_name(said) == name


def test_a_name_thats_taken_is_numbered():
    names = {"a.rar": "a (1).rar", "a.tar.gz": "a (1).tar.gz", "a": "a (1)", ".a": ".a (1)"}
    assert {name: numbered(name, 1) for name in names} == names


FILE = random.Random(1).randbytes(5_000_000)  # (nothing in it comes twice)
MB, BLOCK = 1 << 20, 1 << 16
WORDS = b"<html>A free download is closed after an hour</html>\r\n" * 100
Asked = tuple[str, str, list[tuple[str, str]], bytes]  # how, what, its headers, what was sent


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    asked: list[Asked]

    def log_message(self, format: str, *args: object) -> None:
        pass

    def say(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        for name, value in {**headers, "Content_Length": str(len(body))}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def drip(self, status: int, body: bytes, **headers: str) -> None:
        """An answer without an end, a byte of it now and then."""
        self.send_response(status)
        for name, value in {**headers, "Connection": "close"}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.close_connection = True
        with contextlib.suppress(OSError):  # (till nobody listens any more)
            self.wfile.write(body)
            while True:
                time.sleep(0.1)
                self.wfile.write(b".")

    def do_POST(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.asked.append((self.command, self.path, self.headers.items(), sent))
        what, at = self.path.split("?")[0], self.headers.get("Range")
        page = {"Content_Type": "text/html; charset=utf-8"}
        port = self.server.server_address[1]
        if what == "/on":  # (to another host)
            return self.say(302, b"there", Location=f"http://b.test:{port}/file")
        if what == "/in":  # (to one of the proxy's own network)
            return self.say(302, b"there", Location=f"http://127.0.0.1:{port}/file")
        if what == "/disguised":
            return self.say(302, b"there", Location=f"http://127.1:{port}/file")
        if what == "/nowhere":
            return self.say(302, b"there", Location="http://[b.test/file")
        if what == "/spaced":  # (as hosts send them, and Firefox takes them)
            there = "/file/A caf\u00e9 (1).rar?a=b c&d=%20"
            return self.say(302, b"there", Location=there.encode().decode("latin-1"))
        if what == "/on-and-on":  # (its head says it all, and then it never stops)
            return self.drip(302, b"x", Location="/file")
        if what == "/over" and at:
            return self.drip(416, b"x", Content_Range=f"bytes */{len(FILE)}")
        if what == "/slow-page":
            return self.drip(200, b"<title>Come back later</title>", **page)
        if what == "/page":
            return self.say(200, b"<html><title>Limit &amp; wait</title>" + b"x" * 90_000, **page)
        if what == "/word":
            return self.say(200, b"volume is downloaded already", Content_Type="text/plain")
        if what in ("/403", "/503"):
            return self.say(int(what[1:]), b"<p>No <b>way</b>", **page)
        if what == "/empty":
            return self.say(200, Content_Disposition="attachment; filename=empty.bin")
        if what == "/named":
            name = "attachment; filename=\"x\"; filename*=UTF-8''Caf%C3%A9%20%281%29.rar"
            return self.say(200, FILE, Content_Disposition=name)
        if what == "/none":  # (no part of it, though it says that it sends them)
            said = {"Content_Type": "application/x-rar", "Accept_Ranges": "bytes"}
            return self.say(416) if at else self.say(200, FILE, **said)
        if what in ("/block", "/mute"):  # (its parts: from a block's start; or not a word of where)
            start = int(at[6:-1]) // (2 * MB) * 2 * MB if at else 0
            said = {"Content_Type": "application/x-rar", "Accept_Ranges": "bytes"}
            if at and what == "/block":
                said["Content_Range"] = f"bytes {start}-{len(FILE) - 1}/{len(FILE)}"
            return self.say(206 if at else 200, FILE[start:], **said)
        if what == "/once" and len(self.asked) > 1:
            return self.say(403, b"used", **page)
        if what == "/open":  # (a part that breaks off after 100 KB, with nothing to tell by)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {at[6:-1]}-{len(FILE) - 1}/{len(FILE)}")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(FILE[int(at[6:-1]) :][:100_000])
            self.close_connection = True
            return None
        if what in ("/part", "/cut", "/brief", "/old", "/short", "/once", "/few"):  # (its parts;
            # 2.5 MB at a time; 100 KB of a part; one that begins with 64 KB from elsewhere in the
            # file; one that isn't all of the rest, as it says; or none of it: 500 KB at a time)
            start = int(at[6:-1]) if at else 0
            if start > len(FILE):
                return self.say(416, Content_Range=f"bytes */{len(FILE)}")
            comes = FILE[start:-100_000] if what == "/short" else FILE[start:]
            if what == "/few" and at:
                comes = comes[:500_000]
            if what == "/cut":
                comes = comes[:2_500_000]
            elif what == "/brief":
                comes = comes[:100_000]
            elif what == "/old":
                comes = FILE[2_900_000 : 2_900_000 + BLOCK] + comes[BLOCK:]
            self.send_response(206 if at else 200)
            size = len(comes) if what in ("/short", "/few") else len(FILE) - start
            if at:
                self.send_header("Content-Range", f"bytes {start}-{start + size - 1}/{len(FILE)}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/x-rar")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self.wfile.write(comes)
            self.close_connection = True
            return None
        return self.say(200, FILE, Content_Type="application/x-rar")


@pytest.fixture
def host() -> Iterator[tuple[int, list[Asked]]]:
    """The host's port, and what it's asked for."""

    class Handler(_Handler):
        asked: list[Asked] = []

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], Handler.asked
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy() -> Iterator[Socks5Proxy]:
    with Socks5Proxy(hosts=("a.test", "b.test"), username="u", password="p") as proxy:
        yield proxy


@pytest.fixture
def fetch(host, proxy, tmp_path) -> Callable[..., tuple[int, list[dict]]]:
    """A run of it: its exit code, and what it said."""
    port, _ = host

    def one(path: str, **more: Any) -> tuple[int, list[dict]]:
        spec = {
            "url": f"http://a.test:{port}{path}",
            "headers": [["Host", f"a.test:{port}"], *HEADERS],
            "body": None,
            "impersonate": "firefox147",
            "curves": "X25519MLKEM768:X25519:P-256:P-384:P-521",
            "proxy": proxy.url(),
            "folder": str(tmp_path / "a.test"),
            "tag": "0123456789",
            "name": None,
            "title": "told.rar",
            "resume": True,
            "limit": None,
        }
        (given := tmp_path / "spec.json").write_text(json.dumps({**spec, **more}))
        run = Path(browser.__file__).parents[1] / "downloaders" / "filehost_run.py"
        argv = [sys.executable, "-I", str(run), str(given)]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        assert not done.stderr, done.stderr
        lines = [line.removeprefix("[dlui-filehost] ") for line in done.stdout.splitlines()]
        return done.returncode, [said for said in map(json.loads, lines) if "got" not in said]

    return one


def there(tmp_path: Path) -> dict[str, int]:
    folder = tmp_path / "a.test"
    return {p.name: p.stat().st_size for p in sorted(folder.iterdir())} if folder.is_dir() else {}


def test_its_asked_for_as_firefox_would_have(fetch, host, proxy, tmp_path):
    """The headers as they were given, in their order, and no other; through the proxy alone."""
    port, asked = host
    code, said = fetch("/file")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "told.rar")}
    assert (tmp_path / "a.test" / "told.rar").read_bytes() == FILE
    how, path, headers, _ = asked[0]
    assert (how, path) == ("GET", "/file")
    assert headers == [("Host", f"a.test:{port}"), *map(tuple, HEADERS)]
    assert proxy.connections == [("domain", "a.test", port)]
    with HttpProxy(hosts=("a.test",)) as other:
        assert fetch("/file", proxy=other.url())[0] == 0
        assert other.connections == [("connect", "a.test", port)]
    assert there(tmp_path) == {"told (1).rar": len(FILE), "told.rar": len(FILE)}


def test_by_a_form(fetch, host):
    """Its fields are sent with it; not on to where it's sent from there, by a plain request."""
    port, asked = host
    form = [
        ["Host", f"a.test:{port}"],
        *HEADERS[:4],
        ["Content-Type", "application/x-www-form-urlencoded"],
        ["Content-Length", "9"],
        ["Origin", "http://a.test"],
        *HEADERS[4:],
    ]
    assert fetch("/file", headers=form, body="a=1&b=%20")[0] == 0
    assert asked[0] == ("POST", "/file", [tuple(pair) for pair in form], b"a=1&b=%20")
    assert fetch("/on", headers=form, body="a=1&b=%20")[0] == 0
    how, _, headers, sent = asked[-1]
    assert (how, sent) == ("GET", b"")
    names = [name for name, _ in HEADERS if name not in ("Cookie", "Sec-Fetch-Dest")]
    assert [name for name, _ in headers] == ["Host", *names]


def test_another_host_gets_no_cookies(fetch, host):
    port, asked = host
    assert fetch("/on")[0] == 0
    headers = dict(asked[-1][2])
    assert headers["Host"] == f"b.test:{port}" and "Cookie" not in headers


def test_it_isnt_led_into_the_proxys_network(fetch, host, tmp_path):
    """Neither by its link nor by where that sends it on to: nothing's asked for there."""
    port, asked = host
    for link in ("http://127.0.0.1", "http://nas", "http://0x7f.1", "http://127.1", "http://["):
        code, said = fetch("", url=f"{link}:{port}/file")
        assert code == 3 and "lead" in said[-1]["dead"] and not asked
    for path in ("/in", "/disguised"):
        code, said = fetch(path)
        assert code == 3 and "lead" in said[-1]["dead"]
    assert [path for _, path, _, _ in asked] == ["/in", "/disguised"] and there(tmp_path) == {}


def test_its_sent_on_as_firefox_goes(fetch, host, tmp_path):
    _, asked = host
    assert fetch("/spaced")[0] == 0
    assert asked[-1][1] == "/file/A%20caf%C3%A9%20(1).rar?a=b%20c&d=%20"
    code, said = fetch("/nowhere")
    assert code == 3 and "does not lead to a file" in said[-1]["dead"]


PAGE = ["Referer", "https://a.test/b?c=d"]
SITE = ["Sec-Fetch-Site", "same-origin"]


@pytest.mark.parametrize(
    ("onward", "to", "changed"),
    [
        ("/e", "https://a.test/e", {}),
        ("https://a.test:443/e", "https://a.test:443/e", {}),
        (
            "https://a.test:8443/e",
            "https://a.test:8443/e",
            {"Host": "a.test:8443", "Referer": "https://a.test/", "Sec-Fetch-Site": "same-site"},
        ),
        (
            "//F.a.test/e",
            "https://F.a.test/e",
            {
                **{"Host": "f.a.test", "Referer": "https://a.test/", "Cookie": None},
                "Sec-Fetch-Site": "same-site",
            },
        ),
        (
            "https://b.test/e",
            "https://b.test/e",
            {
                **{"Host": "b.test", "Referer": "https://a.test/", "Cookie": None},
                "Sec-Fetch-Site": "cross-site",
            },
        ),
        *(
            (
                f"http://{host}/e",
                f"http://{host}/e",
                {
                    **{"Host": host, "Referer": None, "Cookie": None, "Sec-Fetch-Dest": None},
                    **{"Accept-Encoding": "gzip, deflate", "Sec-Fetch-Site": None},
                },
            )
            for host in ("a.test", "b.test")
        ),
    ],
)
def test_a_request_is_sent_on_as_firefox_would(onward, to, changed):
    """As the real one did (162), on hosts of the tests'."""
    headers = [["Host", "a.test"], *HEADERS[:4], PAGE, *HEADERS[4:6], SITE, *HEADERS[6:]]
    expected = [[name, changed.get(name, value)] for name, value in headers]
    given = [*headers, ["Authorization", "Basic eA=="]]
    link, sent = sent_on("https://a.test/dl", given, onward)
    assert link == to and [pair for pair in sent if pair[0] != "Authorization"] == [
        pair for pair in expected if pair[1] is not None
    ]
    assert (given[-1] in sent) == (not changed)


def test_what_a_request_was_stays_so():
    """Of a link that was typed; or once it has been to another site, back at the first."""
    typed = [["Sec-Fetch-Site", "none"]]
    assert sent_on("https://a.test/a", typed, "https://b.test/b")[1] == typed
    elsewhere = [["Sec-Fetch-Site", "cross-site"], ["Referer", "https://a.test/"]]
    assert sent_on("https://b.test/b", elsewhere, "https://a.test/c")[1] == elsewhere


@pytest.mark.parametrize("page", ["", "http://[a.test/b", "about:blank"])
def test_the_page_its_from_if_that_is_one(page):
    """Else there's none, for another host."""
    given = [["Host", "a.test"], ["Referer", page], ["Accept", "*/*"]]
    _, sent = sent_on("https://a.test/a", given, "https://b.test/b")
    assert sent == [["Host", "b.test"], ["Accept", "*/*"]]


@pytest.mark.parametrize("onward", ["ftp://a.test/b", "file:///b", "http://[a.test/b"])
def test_nowhere_a_file_could_be(onward):
    with pytest.raises(Dead):
        sent_on("https://a.test/a", HEADERS, onward)


def test_what_came_is_kept_for_the_next(fetch, host, tmp_path):
    """Cut off, it goes on from there, to a whole file; one named by its host is named so."""
    _, asked = host
    sizes = [2_500_000, 5_000_000 - MB]
    for size in sizes:
        code, said = fetch("/cut")
        assert code == 1 and "failed" in said[-1]
        assert there(tmp_path) == {"told.rar.0123456789.part": size}
    code, said = fetch("/cut")
    assert code == 0 and said[0]["had"] == size and said[0]["ranges"] is True
    ranges = [dict(headers).get("Range") for _, _, headers, _ in asked]
    assert ranges == [None, *(f"bytes={size - MB}-" for size in sizes)]
    assert [name for name, _ in asked[-1][2]][-2:] == ["Range", "Priority"]
    assert (tmp_path / "a.test" / "told.rar").read_bytes() == FILE
    assert fetch("/named")[0] == 0 and "Café (1).rar" in there(tmp_path)
    assert fetch("/named", name="mine.rar")[0] == 0 and "mine.rar" in there(tmp_path)
    assert fetch("/empty")[0] == 0 and there(tmp_path)["empty.bin"] == 0


@pytest.mark.parametrize("path", ["/block", "/mute", "/few"])
def test_another_part_than_the_rest_is_never_taken_for_the_file(fetch, host, tmp_path, path):
    """All of it is asked for then, in its next runs too, if this one doesn't get it."""
    (folder := tmp_path / "a.test").mkdir()
    (folder / "told.rar.0123456789.part").write_bytes(FILE[:4_000_000])
    code, said = fetch(path)
    assert code == 0 and (folder / "told.rar").read_bytes() == FILE
    ranges = [dict(headers).get("Range") for _, _, headers, _ in host[1]]
    assert ranges == [f"bytes={4_000_000 - MB}-", None]
    assert said[0] == {"anew": True} and (said[1]["had"], said[1]["ranges"]) == (0, False)
    tool, state = default_registry().get("filehost"), JobState()
    tool.parse_line(f"{NOTE}{json.dumps(said[0])}", "out", state, None)
    assert kept_stats(state.stats) == {"ranges": False}


def test_a_host_that_sends_no_part_of_a_file_is_known_for_it(fetch, host, tmp_path):
    """Whatever its server says: a part that the file has was refused. It isn't asked for one again,
    and its plugin could say so (``queue.learned``)."""
    (folder := tmp_path / "a.test").mkdir()
    (folder / "told.rar.0123456789.part").write_bytes(FILE[:4_000_000])
    code, said = fetch("/none")
    assert code == 0 and (folder / "told.rar").read_bytes() == FILE
    begun = next(line for line in said if "file" in line)
    assert (begun["ranges"], begun["refused"]) == (False, True)
    tool, state = default_registry().get("filehost"), JobState()
    ctx = SimpleNamespace(url="http://a.test/none", job_dir=tmp_path, via=None)
    tool.parse_line(f"{NOTE}{json.dumps(begun)}", "out", state, ctx)
    assert state.stats["refused"] is True and state.stats["ranges"] is False
    (folder / "told.rar").unlink()
    (folder / "told.rar.0123456789.part").write_bytes(FILE + JUNK[:3_500_000])
    code, said = fetch("/part")  # (what's asked for is past the file's end, at first)
    assert code == 0 and not next(line for line in said if "file" in line)["refused"]


JUNK = random.Random(3).randbytes(4_000_000)


@pytest.mark.parametrize(
    ("path", "had", "asked", "found"),
    [
        ("/part", FILE[:3_000_000], [1], ["all match"]),
        # The partial file ends with bytes that are not the file's there: text, zeros, or a block
        # from another place in it; or it's longer than the file
        *(
            ("/part", FILE[:2_990_000] + odd, [1], [f"replaced {len(odd):,} wrong bytes"])
            for odd in (WORDS, bytes(8000), FILE[2_980_000:2_990_000])
        ),
        ("/part", FILE + b"!" * 99, [1], ["replaced 99 wrong bytes"]),
        # The host starts its answer with a block from another place in the file
        ("/old", FILE[:3_000_000], [1], [IGNORED := "ignored 65,536 wrong bytes from the host"]),
        ("/old", FILE[:900_000], [None], [IGNORED]),
        ("/old", FILE[:2_999_000] + b"!" * 999, [1], [f"{IGNORED}, replaced 999 wrong bytes"]),
        # More than a megabyte is wrong: further back, three times at most, then from byte 0
        (
            "/part",
            FILE[:2_000_000] + JUNK[:1_500_000],
            [1, 2],
            [AGAIN := "none match, downloading them again", "replaced 451,424 wrong bytes"],
        ),
        (
            "/part",
            FILE[:2_000_000] + JUNK[:2_900_000],
            [1, 2, 3],
            [AGAIN, AGAIN, "replaced 802,848 wrong bytes"],
        ),
        (
            "/part",
            FILE[:900_000] + JUNK[:3_200_000],
            [1, 2, 3, None],
            [AGAIN, AGAIN, OVER := "none match, restarting"],
        ),
        (
            "/part",
            FILE + JUNK[:1_500_000],
            [1, 2],
            [AGAIN, "replaced 451,424 wrong bytes"],
        ),
        # Less than that to go back: what there is of it
        (
            "/part",
            FILE[:300_000] + JUNK[:2_200_000],
            [1, 2, None],
            [AGAIN, AGAIN, "replaced 102,848 wrong bytes"],
        ),
        ("/part", JUNK[:900_000], [None, None], [OVER]),
        # Too little to compare: it's asked for once, from byte 0 (its link may work only once)
        ("/part", FILE[: BLOCK - 1], [None], []),
        ("/once", FILE[:20_000], [None], []),
    ],
)
def test_a_resumed_download_checks_the_end_of_its_partial_file(
    fetch, host, tmp_path, path, had, asked, found
):
    """It requests the last megabyte again, and compares: from the first bytes that match, what the
    host sends is the file. The log says what was wrong."""
    (folder := tmp_path / "a.test").mkdir()
    (folder / "told.rar.0123456789.part").write_bytes(had)
    code, said = fetch(path)
    assert code == 0 and (folder / "told.rar").read_bytes() == FILE
    ranges = [dict(headers).get("Range") for _, _, headers, _ in host[1]]
    assert ranges == [n and f"bytes={len(had) - n * MB}-" for n in asked]
    tool = default_registry().get("filehost")
    told = [line for line in said if {"checked", "mismatch"} & set(line)]
    logged = [
        tool.parse_line(f"{NOTE}{json.dumps(line)}", "out", JobState(), None) for line in told
    ]
    assert [line.partition(" already downloaded: ")[2] for line in logged] == found


@pytest.mark.parametrize("path", ["/brief", "/open"])
def test_a_partial_file_is_unchanged_until_it_is_compared(fetch, tmp_path, path):
    """The connection breaks off before that: nothing is lost."""
    (folder := tmp_path / "a.test").mkdir()
    (part := folder / "told.rar.0123456789.part").write_bytes(FILE[:3_000_000])
    code, said = fetch(path)
    assert code == 1 and "failed" in said[-1] and part.read_bytes() == FILE[:3_000_000]


def test_curl_is_told_that_all_that_comes_is_taken(fetch, host, tmp_path, monkeypatch):
    """What's there already isn't written again, but it's taken: said to be less, it's an error."""
    fetch("/403")
    (folder := tmp_path / "a.test").mkdir()
    (folder / "told.rar.0123456789.part").write_bytes(FILE[:3_000_000])
    body, took = filehost_run.Download._body, []

    def seen(self: filehost_run.Download, data: bytes) -> int:
        took.append((len(data), body(self, data)))
        return took[-1][1]

    monkeypatch.setattr(filehost_run.Download, "_body", seen)
    spec = json.loads((tmp_path / "spec.json").read_text())
    spec["url"] = f"http://a.test:{host[0]}/part"
    assert filehost_run.Download(spec).run() == 0
    assert took and all(came == taken for came, taken in took)


def test_wrong_bytes_are_dropped_at_once_and_a_short_file_is_not_saved(fetch, tmp_path):
    """None of the bytes compared match, and the link works only once: they are dropped anyway, so
    that the next run compares the ones before them. And a host that sends less than the rest of the
    file, and says so: the next run gets what's missing."""
    (folder := tmp_path / "a.test").mkdir()
    (part := folder / "told.rar.0123456789.part").write_bytes(JUNK)
    assert fetch("/once")[0] == 3 and there(tmp_path) == {part.name: len(JUNK) - MB}
    part.write_bytes(FILE[:3_000_000])
    code, said = fetch("/short")
    assert code == 1 and "only part of the rest" in said[-1]["failed"]
    assert part.read_bytes() == FILE[:-100_000]


@pytest.mark.parametrize(
    ("path", "code", "why"),
    [
        ("/page", 3, "Limit & wait"),
        ("/word", 3, "volume is downloaded already"),
        ("/403", 3, "HTTP 403: No way"),
        ("/503", 1, "HTTP 503: No way"),
    ],
)
def test_what_comes_instead_of_a_file(fetch, tmp_path, path, code, why):
    """It isn't saved; whether the link's dead by it, or may do yet."""
    ended, said = fetch(path)
    assert ended == code and why in said[-1]["dead" if code == 3 else "failed"], said
    assert there(tmp_path) == {}


def test_a_host_that_never_stops_talking(fetch, host, proxy, tmp_path, monkeypatch, capsys):
    """What it says besides isn't waited for: its line at that host would be, too."""
    began = time.monotonic()
    code, said = fetch("/on-and-on")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "told.rar")}
    (tmp_path / "a.test" / "more.rar.0123456789.part").write_bytes(FILE + bytes(3 * MB))
    assert fetch("/over")[0] == 0 and there(tmp_path)["more.rar"] == len(FILE)
    assert time.monotonic() - began < 20
    monkeypatch.setattr(filehost_run, "_READING", 0.5)
    spec = json.loads((tmp_path / "spec.json").read_text())
    url = f"http://a.test:{host[0]}/slow-page"
    assert filehost_run.Download({**spec, "url": url}).run() == 3
    assert "Come back later" in capsys.readouterr().out and time.monotonic() - began < 30


def test_a_proxy_that_isnt_there(fetch, host, tmp_path):
    with socket.socket() as sock:  # (a port that nobody listens at)
        sock.bind(("127.0.0.1", 0))
        code, said = fetch("/file", proxy=f"socks5h://127.0.0.1:{sock.getsockname()[1]}")
    assert code == 1 and "failed" in said[-1] and not host[1] and there(tmp_path) == {}


def test_file_host_saves_with_id_even_after_custom_filename(fetch, tmp_path):
    """A link's ID is appended as ``[ID]`` before the extension (including when a custom filename
    is given), skipped if already present, and placed in a ``.id`` sidecar for archives."""
    code, said = fetch("/file", title="movie.mp4", id="AbCd1234")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "movie [AbCd1234].mp4")}

    code, said = fetch("/file", name="custom.mp4", title="movie.mp4", id="AbCd1234")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "custom [AbCd1234].mp4")}

    code, said = fetch("/file", name="already [AbCd1234].mp4", id="AbCd1234")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "already [AbCd1234].mp4")}

    code, said = fetch("/file", title="told.rar", id="AbCd1234")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "told.rar")}
    assert (tmp_path / "a.test" / "told.rar_AbCd1234.id").is_file()

    code, said = fetch("/file", name="pack.zip", id="AbCd1234")
    assert code == 0 and said[-1] == {"done": str(tmp_path / "a.test" / "pack.zip")}
    assert (tmp_path / "a.test" / "pack.zip_AbCd1234.id").is_file()


def test_file_host_extracts_id_from_plugin_or_url_and_strips_for_title(tmp_path):
    """``FileHost.build_command`` passes the ID from the plugin's ``(?<id>)`` group (or
    ``ids.of(url)`` fallback) unless ``ctx.ids`` is false; ``named`` and ``parse_line`` keep the
    ID on disk while stripping it from the display title."""
    from dlui.downloaders.base import RunContext

    plugins(tmp_path, first=FIRST)
    tool = default_registry().get("filehost")
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    downloads = tmp_path / "downloads"
    link = {"url": "https://dl.first.test/file", "headers": [], "body": None}
    curl = {"impersonate": "firefox135", "curves": None}

    def spec_for(url: str, *, ids_on: bool = True, filename: str | None = None) -> dict:
        ctx = RunContext(
            url=url,
            download_dir=downloads,
            config_dir=tmp_path,
            job_dir=job_dir,
            proxy=None,
            ids=ids_on,
        )
        tool.keep_link(ctx, link, curl)
        argv = tool.build_command(url, {"filename": filename} if filename else {}, ctx)
        return json.loads(argv[-1].text)

    url = "https://first.test/f/xK9mP2qR/clip.mp4"
    assert spec_for(url)["id"] == "xK9mP2qR"
    assert spec_for(url, filename="my_clip.mp4")["id"] == "xK9mP2qR"
    assert spec_for(url, filename="my_clip.mp4")["name"] == "my_clip.mp4"
    assert spec_for(url, ids_on=False)["id"] is None
    assert spec_for("https://other.test/d/Wtn2b3hC/clip.mp4")["id"] == "Wtn2b3hC"
    assert spec_for("https://other.test/files/clip.mp4")["id"] is None

    # On disk: keeps [ID]; in job title / item name: strips [ID]
    ctx = RunContext(
        url=url, download_dir=downloads, config_dir=tmp_path, job_dir=job_dir, proxy=None
    )
    saved_path = str(downloads / "first.test" / "my_clip [xK9mP2qR].mp4")
    state = JobState()
    tool.parse_line(f"{NOTE}{json.dumps({'done': saved_path})}", "out", state, ctx)
    assert state.files == [saved_path]
    assert state.stats["output"] == "my_clip [xK9mP2qR].mp4"
    assert state.title == "my_clip.mp4"
    assert tool.named(saved_path, url) == "my_clip.mp4"
