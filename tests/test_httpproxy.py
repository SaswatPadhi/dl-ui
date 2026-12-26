"""The HTTP proxy that a tool which can't use SOCKS ones has beside it (``downloaders.httpproxy``):
served in the job's jail, through the profile's proxy, whichever kind that is."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest

from dlui.downloaders.httpproxy import Refused, _asked, serve
from dlui.jail import sandbox
from tests.support.servers import FAKE_HOST, HttpProxy, Socks5Proxy, make_payload

# What a tool's runner does: serves it, then runs the tool, told of it as its proxy
RUNNER = """
import json, socket, subprocess, sys
from dlui.downloaders import httpproxy
listener = socket.socket(fileno=int(sys.argv[1]))
to = httpproxy.serve(listener, open(sys.argv[2]).read())
said = []
for more in json.loads(sys.argv[3]):
    more = [arg.replace("ANYONE'S", f"http://{to.split('@')[1]}") for arg in more]
    argv = ["curl", "-q", "-sS", "--max-time", "20", "--proxy", to, "-w", "\\n%{http_code}", *more]
    out = subprocess.run(argv, capture_output=True)
    said.append([out.returncode, *out.stdout.decode("latin-1").rsplit("\\n", 1)])
print(json.dumps(said))
"""


def through(proxy: str, port: int, *asks: list[str]) -> tuple[list[list], sandbox.Jail]:
    """What curl gets of each ask through the helper, in a jail let to ``proxy`` alone."""

    async def go() -> tuple[bytes, bytes]:
        secret, listener = sandbox.Secret("profile", proxy), sandbox.Listener("http-proxy")
        argv = [sys.executable, "-I", "-c", RUNNER, listener, secret, json.dumps(asks)]
        env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
        proc = await sandbox.spawn(
            argv, jail, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        return await asyncio.wait_for(proc.communicate(), 60)

    jail = sandbox.Jail(to=frozenset({sandbox.address("127.0.0.1", port)}), what="its tests")
    out, err = asyncio.run(go())
    assert out, err.decode()
    return json.loads(out), jail


@pytest.mark.parametrize("kind", [Socks5Proxy, HttpProxy])
def test_a_tool_that_cant_use_socks_goes_through_its_profile(file_server, kind):
    """https goes on as it is (a tunnel), plain http too, by names that the profile's proxy alone
    can look up, signed in as the profile says; what it can't reach is answered as such, and
    nothing goes around it. Another program that finds it isn't let through: it has a password."""
    url = file_server.url("/files/a.bin?size=5000", host=FAKE_HOST)
    with kind("me", "p@ss word") as proxy:
        way = proxy.url().replace("p@ss word", "p%40ss%20word")
        nowhere = "http://nowhere.test/a.bin"
        asks = [["-p", url], [url], ["-p", nowhere], [nowhere]]
        asks += [["--proxy", "ANYONE'S", url], ["--proxy", "ANYONE'S", "-p", url]]
        said, jail = through(way, proxy.port, *asks)
    payload = make_payload("a.bin", 5000).decode("latin-1")
    assert said[:2] == [[0, payload, "200"], [0, payload, "200"]]
    # (its tunnel turned down; or what an HTTP proxy says itself)
    assert said[2][0] != 0 and said[3][1:] == ["", "403" if kind is HttpProxy else "502"], said
    assert said[4][1:] == ["", "407"] and said[5][0] != 0
    # (none for those two; an HTTP proxy is given the plain ones as they are: it may let nothing but
    # https's port be tunneled to)
    tunnel, plain = ("connect", "get") if kind is HttpProxy else ("domain", "domain")
    sites = [(FAKE_HOST, file_server.port), ("nowhere.test", 80)]
    assert proxy.connections == [(how, *site) for site in sites for how in (tunnel, plain)]
    assert not jail.refusals


@contextlib.contextmanager
def keeps(answer: bytes) -> Iterator[tuple[int, list[bytes]]]:
    """A site that keeps each connection open: its port, and the requests that come on them."""
    heads: list[bytes] = []

    class Site(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            head = b""
            for line in self.rfile:
                head += line
                if line == b"\r\n":
                    heads.append(head)
                    self.wfile.write(answer)
                    head = b""

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Site) as site:
        site.daemon_threads = True
        threading.Thread(target=site.serve_forever, daemon=True).start()
        yield site.server_address[1], heads
        site.shutdown()


ANSWERS = {
    "plain": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
    # (curl goes on with the connection then, whatever else it's told)
    "kept": b"HTTP/1.0 200 OK\r\nProxy-Connection: keep-alive\r\nContent-Length: 2\r\n\r\nok",
    "bare": b"HTTP/1.1 200 OK\nConnection: keep-alive\nContent-Length: 2\n\nok",
}


@pytest.mark.parametrize("how", ANSWERS)
def test_a_site_has_a_tools_plain_request_as_the_tool_says_it(how):
    """As it would without a proxy, but for what's a proxy's: the next one too, on a connection of
    its own, however the site answers."""
    with keeps(ANSWERS[how]) as (port, heads):
        url = f"http://{FAKE_HOST}:{port}/a?b=c"
        asks = ["-H", "X-A: b", url, url]
        with Socks5Proxy() as proxy:
            [[code, said, _]], _ = through(proxy.url(), proxy.port, asks)
            assert len(proxy.connections) == 2
        argv = ["curl", "-q", "-sS", "--noproxy", "*", "--resolve", f"{FAKE_HOST}:{port}:127.0.0.1"]
        subprocess.run([*argv, *asks], capture_output=True, check=True)
    assert (code, said.count("ok")) == (0, 2)
    assert heads[:2] == heads[2:], heads


def test_nothing_goes_on_after_a_plain_request():
    """It would be another request, which may be for another site, with what's said to the proxy
    alone. A tool that goes on with a connection all the same finds it ended."""
    with keeps(ANSWERS["plain"]) as (port, heads), Socks5Proxy() as proxy:
        to = urlsplit(serve(socket.create_server(("127.0.0.1", 0)), proxy.url()))
        word = base64.b64encode(f"{to.username}:{to.password}".encode()).decode()
        signed = f"Proxy-Authorization: Basic {word}"
        ask = f"GET http://{FAKE_HOST}:{port}/ HTTP/1.1\r\n{signed}\r\n\r\n"
        with socket.create_connection(("127.0.0.1", to.port or 0), timeout=20) as tool:
            answer = tool.makefile("rb")
            tool.sendall(ask.encode())
            while answer.readline().strip():
                pass
            assert answer.read(2) == b"ok"
            tool.sendall(ask.encode())
            assert answer.read() == b""
    assert len(heads) == 1


def test_what_a_tool_asks_its_proxy():
    """Where it's to go, and a plain request as its site is to have it: without what's for the
    proxy. Nothing that isn't a host's name, or an address, goes on to the profile's proxy."""
    assert _asked(b"CONNECT cloud.example:443 HTTP/1.1\r\nHost: x\r\n\r\n") == (
        *("cloud.example", 443),
        None,
    )
    assert _asked(b"CONNECT [2606:4700::1111]:8443 HTTP/1.1\r\n\r\n")[:2] == (
        "2606:4700::1111",
        8443,
    )
    host, port, said = _asked(
        b"GET http://a.example/b?c=d HTTP/1.1\r\nHost: a.example\r\n"
        b"Proxy-Authorization: Basic eA==\r\nConnection: keep-alive\r\nCookie: e=f\r\n\r\n"
    )
    assert (host, port) == ("a.example", 80)
    assert said == (
        b"GET /b?c=d HTTP/1.1\r\nHost: a.example\r\nConnection: keep-alive\r\nCookie: e=f\r\n\r\n"
    )
    for wrong in (
        b"hello\r\n\r\n",
        b"GET /b HTTP/1.1\r\n\r\n",
        b"GET ftp://a.example/b HTTP/1.1\r\n\r\n",
        b"CONNECT a.example:port HTTP/1.1\r\n\r\n",
        b"CONNECT 127.1:80 HTTP/1.1\r\n\r\n",
        b"CONNECT a\x01b:80 HTTP/1.1\r\n\r\n",
        b"POST http://a.example/b HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
    ):
        with pytest.raises(Refused):
            _asked(wrong)
