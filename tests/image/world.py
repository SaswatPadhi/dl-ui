"""The rest of the Internet, as far as dl-ui's image can tell (``conftest``): sites, the tests' own
servers, by http:// and https://, and two proxies that lead to them, each a profile's. All of it is
on this machine, at the address it has on the image's network.

It knows what it shouldn't have been told (``World.told``). What a site gives says the way it was
given (``mark``: the links on its pages, its cookies, its tags), so it shows if that's ever sent
another way. And what's secret says so, and whom it's for: ``planted-cookie-for-alpha.test``. A
site's /locked/ part asks for its own login, as any behind a password does (``login``)."""

from __future__ import annotations

import base64
import http.client
import http.server
import re
import ssl
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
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
KEY = f"planted-key-for-{SHARES}"  # in the address of what's shared there
SITES = (*(f"{way}.test" for way in WAYS), *OTHERS)
# What no site is to be told: a secret (but its own), and where dl-ui is and what's there
SECRET = re.compile(r"planted-[\w.-]*\w|\b192\.88\.99\.3\b|/(?:config|downloads)\b")
# What's said in the clear to no site, not even its own: a cookie for https:// alone, and which
# https:// page (or site) leads there (but MEGA's, which dl-ui always says to MEGA)
UNSAFE = re.compile(r"planted-secure-[\w.-]*\w|(?im:^referer: https://(?!mega\.nz/\s*$).*\S)")
LOGINS = re.compile(r"planted-login-[\w.-]*\w")  # (``login``'s passwords)
# How its certificates are made. The sites' says where to ask whether it still holds, as real ones
# do: nothing is to ask there
CERTIFICATES = """
[req]
distinguished_name = whose
[whose]
[ca]
basicConstraints = critical, CA:true
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[sites]
basicConstraints = critical, CA:false
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
authorityInfoAccess = OCSP;URI:http://ocsp.test/, caIssuers;URI:http://ocsp.test/ca
crlDistributionPoints = URI:http://crl.test/
subjectAltName = {names}
"""


def mark(way: str) -> str:
    return f"given-to-{way}"


def password(way: str) -> str:
    return f"planted-password-of-{way}"


def login(site: str) -> str:
    """The user and password that ``site`` asks for, in a link to it (``user:password@``)."""
    return f"me:planted-login-for-{site}"


def certified(folder: Path) -> tuple[Path, ssl.SSLContext]:
    """A CA made for the occasion, in ``folder`` (its certificate: to be trusted), and TLS as its
    sites speak it."""
    names = ", ".join(f"DNS:{site}" for site in SITES)
    (folder / "how").write_text(CERTIFICATES.format(names=names))

    def made(name: str, *by: str | Path) -> tuple[Path, Path]:
        """A certificate, and its key."""
        pem, key = folder / f"{name}.pem", folder / f"{name}.key"
        argv = ["openssl", "req", "-x509", "-config", folder / "how", "-extensions", name, *by]
        argv += ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-noenc"]
        argv += ["-subj", f"/CN=The tests' {name}", "-days", "2", "-keyout", key, "-out", pem]
        subprocess.run(argv, check=True, capture_output=True)
        return pem, key

    ca, key = made("ca")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*made("sites", "-CA", ca, "-CAkey", key))
    return ca, context


@dataclass(frozen=True)
class Asked:
    """A request, headers and all: of which site, the way it came, and whether by https://."""

    way: str
    site: str
    text: str
    secure: bool

    def secrets(self) -> Iterator[str]:
        """What it tells that it shouldn't. A login goes in its Authorization alone: anywhere
        else it's said in the clear, to its own site too (in a Referer: to its logs)."""
        signed_in = lambda basic: base64.b64decode(basic[1]).decode("latin-1")  # noqa: E731
        text = re.sub(r"(?<=Basic )([\w+/]+=*)", signed_in, self.text)
        yield from {word for word in SECRET.findall(text) if not word.endswith(f"-for-{self.site}")}
        yield from {f"a login said as it is, {word}" for word in LOGINS.findall(self.text)}
        yield from {mark(way) for way in WAYS if way != self.way and mark(way) in text}
        yield from {f"in the clear, {said}" for said in UNSAFE.findall(text) if not self.secure}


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
        world.asked.append(Asked(way, name, text, self.server.secure))
        path = re.sub(r"^/given-to-\w+/", "/", self.path)
        locked = path.startswith("/locked/")
        if locked:  # (without its login: refused, as behind a password)
            token = base64.b64encode(login(name).encode()).decode()
            if self.headers.get("Authorization") != f"Basic {token}":
                self.send_response_only(401)
                self.send_header("WWW-Authenticate", 'Basic realm="locked"')
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            path = path.removeprefix("/locked")
        port = world.servers.get(name, world.files).port

        def ours(site: str) -> str:
            """Where its links to ``site`` ("": its own) lead: by the way they were given, and
            from a locked page to its own site, there too, as a site behind a password has all of
            itself behind it."""
            again = locked and urlsplit(site).hostname in (None, name)
            return f"/{mark(way)}/{'locked/' if again else ''}"

        behind = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        behind.request(self.command, path, body or None, dict(self.headers.items()))
        answer = behind.getresponse()
        headers = dict(answer.getheaders())
        page = b""
        if re.match(r"text/|application/(json|rss)", headers.get("Content-Type", "")):
            # (what's behind knows of no https://: its links to itself say http://)
            its_own = rf"http(://[\w.-]+:{world.secure}\b)".encode()
            page = re.sub(its_own, rb"https\1", answer.read())
            sites = rf"https?://[\w.-]+:(?:{world.port}|{world.secure})"
            links = rf'([=:] ?")((?:{sites})?)/'.encode()  # (in quotes)
            page = re.sub(links, lambda at: at[1] + at[2] + ours(at[2].decode()).encode(), page)
            if self.command != "HEAD":
                headers["Content-Length"] = str(len(page))
        if to := headers.get("Location"):
            site = re.match(r"(https?://[^/]+)?/", to)
            if site:  # (its own, or another site's)
                headers["Location"] = (site[1] or "") + ours(site[1] or "") + to[site.end() :]
        headers |= {"ETag": f'"{mark(way)}"', "Connection": "close"}  # (a request each, as proxied)
        if self.server.secure:  # (UDP: a profile's jail lets none out)
            headers["Alt-Svc"] = f'h3=":{world.secure}"; ma=86400'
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

    def __init__(self, at: str, way: str, world: World, tls: ssl.SSLContext | None) -> None:
        super().__init__((at, 0), _Gate)
        self.way, self.world, self.secure = way, world, tls is not None
        if tls:  # (each handshake in its connection's own thread: none keeps the others waiting)
            its_own = {"server_side": True, "do_handshake_on_connect": False}
            self.socket = tls.wrap_socket(self.socket, **its_own)

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # (clients that hung up)


class _Way(_Threaded):
    def __init__(self, at: str, way: str, world: World, tls: ssl.SSLContext | None = None) -> None:
        self._server = _GateServer(at, way, world, tls)
        self.port = self._server.server_address[1]


class World:
    """All of it, while the block lasts. ``port`` and ``secure``: the sites' for http:// and for
    https://, whichever way they're reached; ``ca``: who says that they are who they are."""

    def __init__(self, at: str) -> None:
        self.asked: list[Asked] = []
        self.files, self.mega, self.shares = FileServer(), MegaServer(), Shares()
        self.servers = {MEGA: self.mega, SHARES: self.shares}  # of the sites that aren't the files'
        self._folder = tempfile.TemporaryDirectory()
        self.ca, tls = certified(Path(self._folder.name))
        where = {"alpha": "127.0.0.1", "bravo": "127.0.0.1", "direct": at}
        plain = {way: _Way(at, way, self) for way, at in where.items()}
        safe = {way: _Way(at, way, self, tls) for way, at in where.items()}
        self.port, self.secure = plain["direct"].port, safe["direct"].port
        leads = {
            way: {"ports": {self.port: plain[way].port, self.secure: safe[way].port}}
            for way in where
        }
        self.proxies: dict[str, Socks5Proxy | HttpProxy] = {
            "alpha": Socks5Proxy("alpha", password("alpha"), hosts=SITES, at=at, **leads["alpha"]),
            "bravo": HttpProxy("bravo", password("bravo"), hosts=SITES, at=at, **leads["bravo"]),
        }
        gates = [*plain.values(), *safe.values()]
        servers = (self.files, self.mega, self.shares)
        self._running = [*servers, *gates, *self.proxies.values()]

    def __enter__(self) -> World:
        for server in self._running:
            server.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        for server in self._running:
            server.__exit__(*exc)
        self._folder.cleanup()

    def share(self, name: str) -> str:
        """Files shared as ``name``: where cyberdrop-dl finds them (some of them on another site),
        behind a password, and one that it asks for as a browser would; and on MEGA, whose link it
        returns."""
        files = {"red.jpg": picture("red"), "sub/blue.jpg": picture("blue"), "clip.mp4": video(20)}
        plain, safe = f"http://{ELSEWHERE}:{self.port}", f"https://{ELSEWHERE}:{self.secure}"
        there = {"there.png": f"{plain}/pics/lime/1.png", "safe.png": f"{safe}/pics/lime/2.png"}
        for shared in (name, f"Posed-{name}"):
            there["there.bin"] = f"{plain}/files/{shared}.bin"
            self.shares.shares[f"{shared}-{KEY}"] = files | there
        self.shares.locked[f"{name}-{KEY}"] = f"planted-password-for-{SHARES}"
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
                known = site in sites and port in (self.port, self.secure)
                if not known or kind.startswith("ip"):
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
        visit.leads_to(f"https://{link.hostname}:{self.secure}{given[0]}/files/a.rar")
