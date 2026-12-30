"""A site that checks who comes before it lets anyone in, as Cloudflare does for others, and
stricter than that says it is: what it lets a browser in with is good for as long as it says, and
only from the same address, by the same name, on a connection that begins just the same (its TLS,
its HTTP/2)."""

from __future__ import annotations

import contextlib
import json
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from email.utils import formatdate
from typing import Any

from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, RequestReceived, StreamEnded
from h2.exceptions import ProtocolError

from tests.browser.hello import http2
from tests.browser.hosts import CERTIFICATE, WIDGET
from tests.support.asked import FIREFOX, _hello
from tests.support.servers import make_payload

SITE, FILES = "media.test", "ads.test"  # (where its pictures are)
YEAR = 365 * 86400
# Its page, while it looks at who's there: a script of its own answers for them, or they tick a box
CHECK = """<!doctype html><title>Just a moment...</title><h1>{host}</h1>
<p id=told>Checking that you're not a robot</p>{box}
<script>
const passed = async (token) => {{
  const said = {{ sum: {a} * {b}, robot: navigator.webdriver, token }};
  await fetch("/check/answer", {{ method: "POST", body: JSON.stringify(said) }});
  location.reload();
}};
if ({by_itself}) setTimeout(passed, 700);
</script>"""
# A box to tick, as Turnstile's: another site's frame, in a closed shadow root
BOX = """<div class="cf-turnstile" style="margin:9px 90px"></div><script>
setTimeout(() => {
  const [box, frame, field] = ["div", "iframe", "input"].map((e) => document.createElement(e));
  frame.src = "https://challenges.cloudflare.com/turnstile";
  frame.style = "border:0;width:300px;height:65px";
  box.attachShadow({mode: "closed"}).append(frame);
  field.type = "hidden";
  field.name = "cf-turnstile-response";
  document.querySelector(".cf-turnstile").append(box, field);
  addEventListener("message", ({data}) => { field.value = data; passed(data); });
}, 500)</script>"""
TICK = """<!doctype html><body style="margin:0;background:#eee;font:15px sans-serif"><script>
let left = %d;
const ticked = (e) => {
  if (!e.isTrusted || navigator.webdriver) return;
  if (--left) setTimeout(() => { e.target.checked = false; }, 300);
  else parent.postMessage("good", "*");
};
</script><label style="display:block;padding:20px 14px"><input type=checkbox
 onclick="ticked(event)" style="width:24px;height:24px"> I am human</label>"""


@dataclass
class Came:
    """A request, and how its connection began."""

    address: str
    hello: dict[str, Any]
    opens: list[Any] | None  # HTTP/2's frames before the first request (None: HTTP/1.1)
    method: str
    host: str
    path: str
    headers: dict[str, str]
    body: bytes = b""
    status: int = 0  # as it was answered
    at: float = field(default_factory=time.time)

    @property
    def agent(self) -> str:
        return self.headers.get("user-agent", "")

    @property
    def cookies(self) -> dict[str, str]:
        pairs = (part.partition("=") for part in self.headers.get("cookie", "").split("; "))
        return {name: value for name, _, value in pairs}

    @property
    def is_firefoxs(self) -> bool:
        """Its connection is the real one's (recorded), and so is its name."""
        same = {**self.hello, "shares": [list(s) for s in self.hello["shares"]]} == FIREFOX["hello"]
        opens = [list(frame) for frame in self.opens or ()]
        return same and opens == FIREFOX["opens"] and "Firefox/" in self.agent

    def who(self) -> tuple[str, str, str]:
        return self.address, self.agent, json.dumps([self.hello, self.opens], sort_keys=True)


def _fields(said: Iterable[tuple[str, str]]) -> dict[str, str]:
    """A request's headers; of several with cookies, one, as a server reads them."""
    fields: dict[str, str] = {}
    for name, value in said:
        more = name == "cookie" and name in fields
        fields[name] = f"{fields[name]}; {value}" if more else value
    return fields


Answer = tuple[int, dict[str, str], bytes]


def page(body: str, title: str = "Crate") -> Answer:
    text = f"<!doctype html><title>{title}</title>{body}"
    return 200, {"content-type": "text/html; charset=utf-8"}, text.encode()


@dataclass
class Checked:
    """The site, on 127.0.0.1 (any host's that the tests have a certificate for). ``goes_by``: what
    it has to be sure of, "connection" (a Firefox's is let in at once, nobody else's is) or "cookie"
    (everybody's checked). ``box``: its check is a box to tick (the HTML that shows it), ``ticks``
    times over (it takes the others back). ``says``: the headers that tell its check from a no."""

    goes_by: str = "cookie"
    lasts: float = 3600.0  # seconds that a cookie is good for
    box: str = ""
    ticks: int = 1
    says: dict[str, str] = field(default_factory=lambda: {"cf-mitigated": "challenge"})
    checks: Callable[[Came], bool] = lambda came: came.host == SITE  # which requests it checks
    came: list[Came] = field(default_factory=list)
    let_in: dict[str, tuple[tuple[str, str, str], float]] = field(default_factory=dict)
    routes: dict[str, Callable[[Came], Answer]] = field(default_factory=dict)

    def __enter__(self) -> Checked:
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(CERTIFICATE)
        self._tls.set_alpn_protocols(["h2", "http/1.1"])
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._listen, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._listener.close()

    def _listen(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, (address, _) = self._listener.accept()
                conn.settimeout(120)
                threading.Thread(target=self._serve, args=(conn, address), daemon=True).start()

    def _serve(self, conn: socket.socket, address: str) -> None:
        with contextlib.suppress(OSError, ProtocolError), conn:
            hello = _hello(conn)
            with self._tls.wrap_socket(conn, server_side=True) as secure:
                talk = self._two if secure.selected_alpn_protocol() == "h2" else self._one
                talk(secure, address, hello)

    def _two(self, conn: ssl.SSLSocket, address: str, hello: dict[str, Any]) -> None:
        line = H2Connection(H2Configuration(client_side=False, header_encoding="utf-8"))
        line.initiate_connection()
        conn.sendall(line.data_to_send())
        said, opens, asked = b"", None, {}
        while data := conn.recv(65536):
            if opens is None:
                said += data
            for event in line.receive_data(data):
                if isinstance(event, RequestReceived):
                    if opens is None:
                        opens = http2(said)[0]
                    fields = _fields((str(k), str(v)) for k, v in event.headers)
                    asked[event.stream_id] = Came(
                        address,
                        hello,
                        opens,
                        *(fields.pop(key) for key in (":method", ":authority", ":path")),
                        fields,
                    )
                elif isinstance(event, DataReceived):
                    asked[event.stream_id].body += event.data
                    line.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                elif isinstance(event, StreamEnded):
                    came = asked.pop(event.stream_id)
                    status, headers, body = self._answer(came)
                    head = [(":status", str(status)), *headers.items()]
                    line.send_headers(event.stream_id, [*head, ("content-length", str(len(body)))])
                    self._send(conn, line, event.stream_id, b"" if came.method == "HEAD" else body)
            conn.sendall(line.data_to_send())

    @staticmethod
    def _send(conn: ssl.SSLSocket, line: H2Connection, stream: int, body: bytes) -> None:
        """A body, as the other end has room for it (small enough for what a client opens with)."""
        while body:
            room = min(line.local_flow_control_window(stream), line.max_outbound_frame_size)
            if not room:
                conn.sendall(line.data_to_send())
                line.receive_data(conn.recv(65536))
                continue
            line.send_data(stream, body[:room])
            body = body[room:]
        line.end_stream(stream)

    def _one(self, conn: ssl.SSLSocket, address: str, hello: dict[str, Any]) -> None:
        with conn.makefile("rb") as lines:
            while first := lines.readline():
                method, path, _ = first.decode().split(" ")
                said = []
                while (text := lines.readline().decode().strip()) and ":" in text:
                    name, _, value = text.partition(":")
                    said.append((name.strip().lower(), value.strip()))
                fields = _fields(said)
                body = lines.read(int(fields.get("content-length", 0)))
                came = Came(
                    address, hello, None, method, fields.pop("host", ""), path, fields, body
                )
                status, headers, body = self._answer(came)
                head = [f"HTTP/1.1 {status} OK", *(f"{k}: {v}" for k, v in headers.items())]
                head += [f"content-length: {len(body)}", "", ""]
                conn.sendall("\r\n".join(head).encode())
                conn.sendall(b"" if method == "HEAD" else body)

    # --- what it answers --------------------------------------------------------------------------

    def _answer(self, came: Came) -> Answer:
        came.host = came.host.split(":")[0]
        self.came.append(came)
        status, headers, body = self._said(came)
        came.status = status
        return status, {"server": "cloudflare", **headers}, body

    def _said(self, came: Came) -> Answer:
        if came.host == "challenges.cloudflare.com":
            return page(TICK % self.ticks)
        if came.host == "newassets.hcaptcha.com":  # (a box that opens a challenge)
            return page(WIDGET)
        path = came.path.partition("?")[0]
        if path == "/check/answer":
            return self._judged(came)
        if self.checks(came) and not self._knows(came):
            a, b = secrets.randbelow(90) + 10, secrets.randbelow(90) + 10
            by_itself = "false" if self.box else "true"
            text = CHECK.format(host=came.host, box=self.box, a=a, b=b, by_itself=by_itself)
            self._sums = getattr(self, "_sums", set()) | {a * b}
            headers = {"content-type": "text/html; charset=utf-8", **self.says}
            return 403, headers, text.encode()
        if route := self.routes.get(path):
            return route(came)
        return 404, {"content-type": "text/plain"}, b"Nothing here"

    def _knows(self, came: Came) -> bool:
        if self.goes_by == "connection":
            return came.is_firefoxs
        who, since = self.let_in.get(came.cookies.get("cf_clearance", ""), (None, 0.0))
        return who == came.who() and time.time() - since < self.lasts

    def _judged(self, came: Came) -> Answer:
        """An answer to its check: right, and from nobody that says it's a robot."""
        said = json.loads(came.body or b"{}")
        right = said.get("sum") in getattr(self, "_sums", ()) and said.get("robot") is False
        if not right or not came.is_firefoxs or (self.box and not said.get("token")):
            return 403, {"content-type": "text/plain"}, b"No"
        token = secrets.token_urlsafe(24)
        self.let_in[token] = came.who(), time.time()
        until = formatdate(time.time() + YEAR, usegmt=True)  # (as Cloudflare's: not how long it is)
        kept = f"cf_clearance={token}; Path=/; Expires={until}; Domain={came.host}"
        cookie = f"{kept}; HttpOnly; Secure; SameSite=None; Partitioned"
        return 200, {"content-type": "text/plain", "set-cookie": cookie}, b"Come in"

    def asked(self, path: str) -> list[Came]:
        """What came for a page of its, in order."""
        return [came for came in self.came if came.path.partition("?")[0] == path]


PICTURES = {f"photo-{n}.jpg": make_payload(f"photo-{n}.jpg", 40_000) for n in range(1, 4)}


def gallery(site: Checked) -> None:
    """A gallery of three pictures, each file's link asked for by itself, as an API has it."""

    def link(came: Came) -> Answer:
        if came.method != "POST":  # (a page's address, to a browser)
            return 405, {"content-type": "application/json"}, b"{}"
        name = json.loads(came.body)["name"]
        said = json.dumps({"url": f"https://{FILES}/{name}"}).encode()
        return 200, {"content-type": "application/json"}, said

    site.routes["/g/holiday"] = lambda came: page(
        "".join(f'<a class=file data-name="{name}">{name}</a>' for name in PICTURES), "Holiday"
    )
    site.routes["/api/link"] = link
    for name, data in PICTURES.items():
        site.routes[f"/{name}"] = lambda came, data=data: (
            200,
            {"content-type": "image/jpeg"},
            data,
        )
