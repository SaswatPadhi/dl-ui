"""Stand-ins for file hosts and for captchas, as the real ones' pages work: a countdown, then a
captcha, then a link that works once, for the one who was given it. One host has that link in a
script, one leads to it by its last form. The captchas are other sites' frames, the first in a
closed shadow root (Turnstile's way), the second with a challenge that it opens (hCaptcha's); both
take a person's clicks alone.
"""

from __future__ import annotations

import contextlib
import json
import queue
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from tests.support.servers import _Threaded

HOSTS = ("media.test", "ads.test", "challenges.cloudflare.com", "newassets.hcaptcha.com")
# Their certificate and its key, and the authority's that signed it (the tests' alone)
FOLDER = Path(__file__).parent
CERTIFICATE, AUTHORITY = FOLDER / "hosts.pem", FOLDER / "ca.pem"
FILE = b"Rar!" * 1000
HUGE = ("\u6f22" * 30 + "\U0001f600") * 100_000  # 9 MB, in 3.2 million letters

PAGE = "<!doctype html><title>{title}</title><body style='font:16px sans-serif'>{body}"
FILLER = "".join(f"<p style='height:80px;background:#{c}'>AD</p>" for c in ("c99", "9c9", "99c"))
TURNSTILE = """<div class="cf-turnstile" data-sitekey=0x4 style="margin:9px 90px"></div><script>
setTimeout(() => {  // (its own script comes after the page's)
  const [box, frame, field] = ["div", "iframe", "input"].map((e) => document.createElement(e));
  frame.src = "https://challenges.cloudflare.com/turnstile";
  frame.style = "border:0;width:300px;height:65px";
  box.attachShadow({mode: "closed"}).append(frame);
  field.type = "hidden";
  field.name = "cf-turnstile-response";
  document.querySelector(".cf-turnstile").append(box, field);
  addEventListener("message", ({data}) => { field.value = data; });
}, 1500)</script>"""
HCAPTCHA = """<div style="position:relative"><iframe id=box style="border:0;width:302px;height:76px"
 src="https://newassets.hcaptcha.com/captcha/v1/static#frame=checkbox"></iframe>
<div id=over style="visibility:hidden;position:absolute;left:40px;top:10px"><iframe
 src="https://newassets.hcaptcha.com/captcha/v1/static#frame=challenge"
 style="border:0;width:400px;height:500px"></iframe></div></div>
<textarea name=h-captcha-response hidden></textarea><script>
addEventListener("message", ({data}) => {
  over.style.visibility = data === "open" ? "visible" : "hidden";
  if (data !== "open") document.querySelector("[name=h-captcha-response]").value = data;
})</script>"""
# A tick box: its answer goes to the page, for a click that a person made
WIDGET = """<!doctype html><body style="margin:0;background:#eee;font:15px sans-serif"><script>
const ticked = (e) => { if (e.isTrusted && !navigator.webdriver) parent.postMessage(
  location.hash === "#frame=checkbox" ? "open" : "good", "*") }</script>
<label style="display:block;padding:20px 14px"><input type=checkbox onclick="ticked(event)"
 style="width:24px;height:24px"> I am human</label>"""


# A host that gets in the way of its own buttons. The first says something in a box, asks to send
# notifications, and opens an ad by way of the host's own address: by a redirect, and the next time
# by a script. The second, which is where Firefox's question comes up, asks something in a box, and
# leads to an ad, and the next time to a new tab, whose page the host's service worker answers with.
# It also asks whether it's really to be left.
PUSHY = """<button id=first style="position:absolute;left:420px;top:300px">First</button>
<button id=second hidden style="position:absolute;left:400px;top:60px">Second</button><script>
navigator.serviceWorker.register("/worker.js");
addEventListener("beforeunload", (e) => e.preventDefault());
const again = sessionStorage.length > 0;
first.onclick = () => {
  alert("Free downloads are slow");
  Notification.requestPermission();
  open(again ? "/leads" : "/out");
  first.remove();
  setTimeout(() => { second.hidden = false; }, 2000);
};
second.onclick = () => {
  if (!confirm("Go on?")) return;
  if (again) return open("/worked");
  sessionStorage.ad = 1;
  location = "https://ads.test/stay";
};</script>"""
WORKER = """addEventListener("fetch", (e) => {
  if (!e.request.url.endsWith("/worked")) return;
  const headers = { "Content-Type": "text/html" };
  e.respondWith(new Response("<title>part1.rar</title>Premium only", { headers }));
});
addEventListener("activate", (e) => e.waitUntil(clients.claim()));"""
# An ad that has something to say, comes again and again, and makes itself a past for whoever goes
# back
STAY = """Buy!<script>for (const n of "123") history.pushState({}, "", `/stay${n}`);
addEventListener("popstate", () => { location = "/again"; });
setTimeout(() => alert("Wait!"), 500);
setTimeout(() => { location = "/stay"; }, 6000);</script>"""


class Asked(NamedTuple):
    verb: str
    host: str
    path: str  # with its query
    headers: list[tuple[str, str]]  # in their order


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server

    def log_message(self, format: str, *args: object) -> None:
        pass

    def answer(self, body: str | bytes, status: int = 200, **headers: str) -> None:
        body = body.encode() if isinstance(body, str) else body
        headers = {"Content_Type": "text/html; charset=utf-8", **headers}
        self.send_response(status)
        for name, value in {**headers, "Content_Length": str(len(body))}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def page(self, title: str, body: str, **headers: str) -> None:
        self.answer(PAGE.format(title=title, body=body), **headers)

    def file(self, key: str, anyones: bool = False) -> None:
        """Once, for the one who has the page's cookie."""
        if key in self.server.used:
            return self.answer("Link used already", 403)
        if not anyones and "session=" not in (self.headers.get("Cookie") or ""):
            return self.answer("Not yours", 403)
        self.server.used.add(key)
        name = 'attachment; filename="part1.rar"'
        self.answer(FILE, Content_Type="application/octet-stream", Content_Disposition=name)
        return None

    def do_GET(self) -> None:
        self.asked()
        host, path = self.headers.get("Host", ""), urlsplit(self.path).path
        if host in ("challenges.cloudflare.com", "newassets.hcaptcha.com"):
            return self.answer(WIDGET)
        if host == "ads.test":
            if path == "/cdn/part9.rar":  # (or somebody else's place for a host's files)
                return self.file(path, anyones=True)
            if path == "/letters":  # (or somebody else's captcha: letters, typed into its frame)
                field = "<input oninput='parent.postMessage(this.value, \"*\")'>"
                return self.page("Letters", f"{field}<p>7Kq</p>")
            if path == "/hop":  # (it only leads on, to a page of a host's)
                return self.answer("", 302, Location="https://media.test/tabs")
            if path == "/stay":
                return self.page("ADS", STAY)
            # (by itself, once a file host's page that opened it would have been closed)
            closes = "<script>setTimeout(() => close(), 6000)</script>"
            return self.page("ADS", f"Buy!{closes if path == '/brief' else ''}")
        if (FOLDER / f"{path[1:]}.html").is_file():
            return self.answer((FOLDER / f"{path[1:]}.html").read_bytes())
        cookie = {"Set_Cookie": "session=1; Path=/"}
        if path == "/file/abc":  # (under a layer that opens an ad, once)
            ad = (
                "<div id=ad style='position:fixed;inset:0' onclick=\"this.remove();"
                "window.open('https://ads.test/')\"></div>"
            )
            script = "var secs = 2; function go() { setTimeout(() => location = '/download/captcha'"
            script += ", secs * 1000) }"
            button = "<a class=btn-free href='#' onclick='go(); return false'>Slow download</a>"
            body = f"{FILLER * 4}{button}{FILLER}{ad}<script>{script}</script>"
            return self.page("Download file part1.rar", body, **cookie)
        if path == "/download/captcha":
            return self.page("Captcha", self.form("captchaform", "/download/captcha", TURNSTILE))
        if path == "/dl":
            return self.file(self.path)
        if path == "/part1":
            hidden = "<input type=hidden name=op value=download1>"
            button = "<input type=submit name=method_free value='Free Download'>"
            body = f"{FILLER}<form method=post>{hidden}{button}</form>"
            return self.page("part1.rar", body, **cookie)
        if path.startswith("/files/"):
            return self.file(path)
        if path == "/own":  # (a captcha of the host's own: letters to type, a slider to drag)
            field = "<input name=code style='position:absolute;left:10px;top:10px;width:120px'>"
            slider = "<input type=range name=slide value=0 min=0 max=100 "
            slider += "style='position:absolute;left:10px;top:60px;width:200px;margin:0'>"
            button = "<button style='position:absolute;left:10px;top:110px;width:80px'>Go</button>"
            style = "position:relative;width:250px;height:150px;background:#eee"
            form = f"<form id=own method=post action=/own style='{style}'>{field}{slider}{button}"
            name = "<h1 class=name>\n  Part <b>1</b>\n</h1>"
            return self.page("Captcha", f"{name}{FILLER * 5}{form}</form>", **cookie)
        if path == "/framed":
            frame = "<iframe id=own src='https://ads.test/letters' style='width:300px'></iframe>"
            script = (
                "addEventListener('message', (e) => e.data === '7Kq' && open('/premium', '_self'))"
            )
            return self.page("Captcha", f"{frame}<script>{script}</script>", **cookie)
        if path == "/pushy":
            return self.page("part1.rar", PUSHY, **cookie)
        if path == "/worker.js":
            return self.answer(WORKER, Content_Type="text/javascript")
        if path == "/out":  # (addresses of its own that lead to ads)
            return self.answer("", 302, Location="https://ads.test/")
        if path == "/leads":
            script = "setTimeout(() => { location = 'https://ads.test/'; }, 50)"
            return self.page("Wait", f"<script>{script}</script>")
        if path == "/direct":  # (no page at all: a file, elsewhere)
            return self.answer("", 302, Location="https://ads.test/cdn/part9.rar")
        if path == "/tab":  # (its steps are in a new tab, by a form)
            hidden = "<input type=hidden name=op value=download1>"
            button = "<input type=submit name=method_free value='Free Download'>"
            form = f"<form method=post target=_blank action=/part1>{hidden}{button}</form>"
            video = "<iframe src=/clip></iframe>"  # (not the file, whatever it is)
            return self.page("part1.rar", form + video, **cookie)
        if path == "/clip":
            return self.answer(b"\0" * 100, Content_Type="video/mp4")
        if path == "/form":  # (the file's what a form is answered with)
            fields = "".join(
                f"<input type=hidden name='{name}' value='{value}'>"
                for name, value in (
                    ("op", "get"),
                    ("name", "Café & co.rar"),
                    ("7", "a"),
                    ("op", "x"),
                )
            )
            button = "<button id=btn_download>Download</button>"
            form = f"<form method=post action=/files/ab/part1.rar>{fields}{button}</form>"
            return self.page("part1.rar", form, **cookie)
        if path == "/both":  # (a captcha, and once it's answered, another kind's)
            more = json.dumps(HCAPTCHA).replace("</", "<\\/")
            script = f"""const more = {more};
              const timer = setInterval(() => {{
                if (!document.querySelector("[name=cf-turnstile-response]")?.value) return;
                clearInterval(timer);
                const place = document.querySelector("#more");
                place.innerHTML = more;
                const script = document.createElement("script");
                script.textContent = place.querySelector("script").textContent;
                place.append(script);
              }}, 100);"""
            form = self.form("both", "/both", f"{TURNSTILE}<div id=more></div>")
            return self.page("Captchas", f"{form}<script>{script}</script>", **cookie)
        if path == "/alone":  # (nothing to solve, and buttons that only their words tell apart)
            script = """const go = (e) => {
              if (!/^Slow/.test(e.target.closest("button").innerText)) return location = "/new";
              e.target.closest("div").innerHTML = "<p>Your download starts in 00:00:02</p>";
              setTimeout(() => location = "/files/a0/part1.rar", 2000);
            }"""
            buttons = "<button>Fast<br>Premium</button> <button>\n Slow <b>for free</b></button>"
            body = f"<div onclick='go(event)'>{buttons}</div><script>{script}</script>"
            return self.page("part1.rar", body, **cookie)
        if path == "/surprise":
            return self.page("A file", "<a class=btn-free href='/get?id=7'>Slow download</a>")
        if path == "/get":  # (an address that no plugin knows)
            return self.answer(FILE, Content_Type="application/x-rar")
        said = {
            "/gone": "<h1>File not found</h1>",
            "/later": "Delay between downloads must be not less than 120 min.",
            "/waiting": "You have to wait 1 hour, 23 minutes, 45 seconds till next download",
            "/clock": "<p>Next download in <b id=left>1:05:09</b></p><script>let n = 9;"
            "setInterval(() => { left.innerText = `1:05:0${--n}` }, 1000)</script>",
            "/premium": "Premium only",
            "/new": "<p>We have a new design</p>",
            "/huge": f"<p>We have a new design</p><script type=text/plain>{HUGE}</script>",
        }
        if path in said:
            return self.page("part1.rar", said[path])
        return self.answer("Nothing here", 404)

    def form(self, name: str, action: str, captcha: str, more: str = "") -> str:
        button = f"<button id=btn_download {more}>Send</button>"
        return f"{FILLER * 4}<form id={name} method=post action='{action}'>{captcha}{button}</form>"

    def do_POST(self) -> None:
        self.asked()
        sent = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.path == "/found":  # (what a page of the tests' own says)
            self.server.found.put(json.loads(sent))
            return self.answer("", 204)
        fields = {name: values[0] for name, values in parse_qs(sent).items()}
        good = "good" in (fields.get("cf-turnstile-response"), fields.get("h-captcha-response"))
        if self.path == "/download/captcha":
            if not good:
                return self.page("Captcha", "The verification code is incorrect")
            link = "https://media.test/dl?r=index&session_id=k7Q"
            script = f"function link() {{ return '{link}' }}"
            button = "<a class=download href='#' onclick='location = link()'>Click here</a>"
            return self.page("Your link", f"{button}<script>{script}</script>")
        if self.path == "/both":
            both = all(fields.get(f"{kind}-response") for kind in ("cf-turnstile", "h-captcha"))
            return self.page("part1.rar", "Premium only" if both else f"Wrong captcha: {fields}")
        if self.path == "/files/ab/part1.rar":
            self.server.sent.append(sent)
            return self.file(self.path)
        if self.path == "/own":
            solved = fields.get("code") == "W8k-q!" and int(fields.get("slide", 0)) >= 90
            return self.page("part1.rar", "Premium only" if solved else f"Wrong captcha: {fields}")
        if fields.get("op") == "download1":
            script = "setTimeout(() => btn_download.disabled = false, 2000)"
            body = f"<p>Wait 2 seconds</p><script>{script}</script>"
            hidden = "<input type=hidden name=op value=download2>"
            return self.page("part1.rar", body + self.form("F1", "", HCAPTCHA + hidden, "disabled"))
        if fields.get("op") == "download2" and good:
            return self.answer("", 302, Location="https://media.test/files/9f/part1.rar")
        return self.page("part1.rar", "Wrong captcha")

    def asked(self) -> None:
        found = Asked(self.command, self.headers["Host"], self.path, self.headers.items())
        self.server.asked.append(found)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    asked: list[Asked]
    sent: list[str]
    used: set[str]
    found: queue.Queue[dict]

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(CERTIFICATE)

    def finish_request(self, request, client_address) -> None:  # (in the connection's thread)
        with contextlib.suppress(OSError):  # (hung up, or not TLS)
            super().finish_request(self.tls.wrap_socket(request, server_side=True), client_address)


class Hosts(_Threaded):
    """All of them, on one port of this machine, over TLS. ``asked``: what they were asked for;
    ``sent``: the fields of the form that a file is the answer to; ``found``: what the tests' own
    pages (*.html, beside this) found."""

    def __init__(self) -> None:
        self._server = _Server()
        self._server.asked = self.asked = []
        self._server.sent = self.sent = []
        self._server.found = self.found = queue.Queue()
        self._server.used = set()
        self.port = self._server.server_address[1]
