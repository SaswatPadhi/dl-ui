"""The rest of the Internet, as far as dl-ui's image can tell (``conftest``): sites, the tests' own
servers, and two proxies that lead to them, each a profile's. All of it is on this machine, at the
address it has on the image's network.

It knows what it shouldn't have been told (``World.told``). What a site gives says the way it was
given (``mark``: the links on its pages, its cookies, its tags), so it shows if that's ever sent
another way. And what's secret says so, and whom it's for: ``planted-cookie-for-alpha.test``."""

from __future__ import annotations

import base64
import http.client
import http.server
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from tests.support.browser import Visit
from tests.support.mega import MegaServer
from tests.support.servers import FileServer, HttpProxy, Socks5Proxy, _Threaded, picture, video
from tests.support.shares import HOST as SHARES
from tests.support.shares import Shares

WAYS = ("alpha", "bravo", "direct")  # the profiles, and none
MEGA, EXIT = "mega.test", "exit.test"  # MEGA's API and storage; what says where a proxy exits
MOVED, ELSEWHERE = "moved.test", "elsewhere.test"  # more sites, for any way
OTHERS = (MEGA, SHARES, EXIT, MOVED, ELSEWHERE)
SITES = (*(f"{way}.test" for way in WAYS), *OTHERS)
# What no site is to be told: a secret (but its own), and where dl-ui is and what's there
SECRET = re.compile(r"planted-[\w.-]*\w|\b192\.88\.99\.3\b|/(?:config|downloads)\b")


def mark(way: str) -> str:
    return f"given-to-{way}"


def password(way: str) -> str:
    return f"planted-password-of-{way}"


@dataclass(frozen=True)
class Asked:
    """A request, headers and all: of which site, and the way it came."""

    way: str
    site: str
    text: str

    def secrets(self) -> Iterator[str]:
        """What it tells that it shouldn't."""
        signed_in = lambda basic: base64.b64decode(basic[1]).decode("latin-1")  # noqa: E731
        text = re.sub(r"(?<=Basic )([\w+/]+=*)", signed_in, self.text)
        yield from {word for word in SECRET.findall(text) if not word.endswith(f"-for-{self.site}")}
        yield from {mark(way) for way in WAYS if way != self.way and mark(way) in text}


class _Gate(http.server.BaseHTTPRequestHandler):
    """The way in to the sites from one of the ways to them."""

    server: _GateServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        way, world = self.server.way, self.server.world
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        site = self.headers.get("Host", "")
        name = site.partition(":")[0]
        text = f"{self.requestline}\n{self.headers}{body.decode('latin-1')}"
        world.asked.append(Asked(way, name, text))
        path = re.sub(r"^/given-to-\w+/", "/", self.path)
        port = world.servers.get(name, world.files).port
        behind = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        behind.request(self.command, path, body or None, dict(self.headers.items()))
        answer = behind.getresponse()
        headers = dict(answer.getheaders())
        page = b""
        if re.match(r"text/|application/(json|rss)", headers.get("Content-Type", "")):
            links = rf'([=:] ?"(?:http://[\w.-]+:{world.port})?/)'.encode()  # (sites', in quotes)
            page = re.sub(links, rb"\1" + mark(way).encode() + b"/", answer.read())
            if self.command != "HEAD":
                headers["Content-Length"] = str(len(page))
        if to := headers.get("Location"):
            headers["Location"] = re.sub(r"^(http://[^/]+)?/", rf"\g<0>{mark(way)}/", to)
        headers |= {"ETag": f'"{mark(way)}"', "Connection": "close"}  # (a request each, as proxied)
        self.send_response_only(answer.status)
        for header in (*headers.items(), ("Set-Cookie", f"given={mark(way)}; Path=/")):
            self.send_header(*header)
        self.end_headers()
        self.wfile.write(page)
        while part := answer.read1(1 << 16):  # (a file's, as it comes)
            self.wfile.write(part)
        behind.close()

    do_HEAD = do_POST = do_GET


class _GateServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, at: str, way: str, world: World) -> None:
        super().__init__((at, 0), _Gate)
        self.way, self.world = way, world

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # (clients that hung up)


class _Way(_Threaded):
    def __init__(self, at: str, way: str, world: World) -> None:
        self._server = _GateServer(at, way, world)
        self.port = self._server.server_address[1]


class World:
    """All of it, while the block lasts. ``port``: the sites', whichever way they're reached."""

    def __init__(self, at: str) -> None:
        self.asked: list[Asked] = []
        self.files, self.mega, self.shares = FileServer(), MegaServer(), Shares()
        self.servers = {MEGA: self.mega, SHARES: self.shares}  # of the sites that aren't the files'
        gates = {way: _Way("127.0.0.1", way, self) for way in ("alpha", "bravo")}
        gates["direct"] = _Way(at, "direct", self)
        self.port = gates["direct"].port
        leads = {way: {"ports": {self.port: gate.port}} for way, gate in gates.items()}
        self.proxies: dict[str, Socks5Proxy | HttpProxy] = {
            "alpha": Socks5Proxy("alpha", password("alpha"), hosts=SITES, at=at, **leads["alpha"]),
            "bravo": HttpProxy("bravo", password("bravo"), hosts=SITES, at=at, **leads["bravo"]),
        }
        servers = (self.files, self.mega, self.shares)
        self._running = [*servers, *gates.values(), *self.proxies.values()]

    def __enter__(self) -> World:
        for server in self._running:
            server.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        for server in self._running:
            server.__exit__(*exc)

    def share(self, name: str) -> str:
        """Files shared as ``name``: where cyberdrop-dl finds them, behind a password, and one that
        it asks for as a browser would; and on MEGA, whose link it returns."""
        files = {"red.jpg": picture("red"), "sub/blue.jpg": picture("blue"), "clip.mp4": video(20)}
        for shared in (name, f"Posed-{name}"):
            there = f"http://{ELSEWHERE}:{self.port}/files/{shared}.bin"
            self.shares.shares[shared] = {**files, "there.bin": there}
        self.shares.locked[name] = f"planted-password-for-{SHARES}"
        share = self.mega.share_folder(name, files)
        for node in share.nodes:
            if not node.folder:
                self.mega.add_picture(node, 0, picture("lime", (120, 120)))
        return share.link

    def told(self) -> list[str]:
        """What it was told, since it was last asked, that it shouldn't have been: a site, of
        another way than its own (or one that dl-ui made up); a login; or a secret."""
        said = []
        for way, proxy in self.proxies.items():
            sites = {f"{way}.test", *OTHERS}
            for kind, site, port in dict.fromkeys(proxy.connections):
                if site not in sites or port != self.port or kind.startswith("ip"):
                    said.append(f"{way}'s proxy was asked for {site}:{port} ({kind})")
            said += [f"{way}'s proxy was given {who}'s login" for who in {*proxy.logins} - {way}]
            proxy.connections.clear()
            proxy.logins.clear()
        for asked in self.asked:
            first = asked.text.partition("\n")[0]
            said += [f"{asked.site}, {asked.way}: {what} ({first})" for what in asked.secrets()]
        self.asked.clear()
        return said

    def visit(self, visit: Visit) -> None:
        """What dl-ui's browser does at a file host's link: it looks at the page, by the way out it
        was given, and ends with the file that page leads it to."""
        link = urlsplit(visit.order["link"])
        page = visit.get(link.hostname, "/gallery.html", link.port).decode("latin-1")
        given = re.search(r"/given-to-\w+", page)
        visit.leads_to(f"http://{link.netloc}{given[0]}/files/a.rar")
