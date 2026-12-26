"""The HTTP proxy that a tool which can't use SOCKS ones has beside it (``downloaders.httpproxy``):
served in the job's jail, through the profile's proxy, whichever kind that is."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

from dlui.downloaders.httpproxy import Refused, _asked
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
    assert said[2][0] != 0 and said[3][1:] == ["", "502"], said  # (its tunnel turned down)
    assert said[4][1:] == ["", "407"] and said[5][0] != 0
    assert len(proxy.connections) == 4  # (none for those two)
    asked = {(host, port) for _, host, port in proxy.connections}
    assert asked == {(FAKE_HOST, file_server.port), ("nowhere.test", 80)}
    assert not jail.refusals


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
    assert (
        said
        == b"GET /b?c=d HTTP/1.1\r\nConnection: close\r\nHost: a.example\r\nCookie: e=f\r\n\r\n"
    )
    for wrong in (
        b"hello\r\n\r\n",
        b"GET /b HTTP/1.1\r\n\r\n",
        b"GET ftp://a.example/b HTTP/1.1\r\n\r\n",
        b"CONNECT a.example:port HTTP/1.1\r\n\r\n",
        b"CONNECT 127.1:80 HTTP/1.1\r\n\r\n",
        b"CONNECT a\x01b:80 HTTP/1.1\r\n\r\n",
    ):
        with pytest.raises(Refused):
            _asked(wrong)
