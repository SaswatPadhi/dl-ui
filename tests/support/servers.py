"""Local test servers: a file server, a SOCKS5 proxy, and uvicorn for the app.

They let the integration tests run the real yt-dlp, gallery-dl and curl
binaries without network access:

* ``FileServer`` serves generated files, with Range support and optional
  throttling so that the tools report progress. It can also misbehave, as
  servers do: be slow, fail, drop a connection or stall (see ``_FileHandler``).
* ``Socks5Proxy`` is a small SOCKS5 server that resolves a fake host name
  (``media.test``) itself. A tool can only reach ``http://media.test:<port>``
  by passing the host name to the proxy, which shows that it used the proxy
  and did not resolve the name locally (``socks5h`` semantics, no DNS leak).
* ``FtpServer`` serves a folder over FTP, as curl meets FTP servers: passive mode,
  MLSD or LIST, resumes, logins, and TLS (offered, required, or implicit).
"""

from __future__ import annotations

import base64
import contextlib
import functools
import gzip
import http.server
import io
import json
import mimetypes
import os
import posixpath
import random
import re
import select
import socket
import socketserver
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import uvicorn
from PIL import Image, ImageDraw

try:
    from tests.support import listings
except ImportError:  # (copied alone, as the image's smoke test does for its proxy: no listings)
    listings = None

FAKE_HOST = "media.test"
TEST_IP = "203.0.113.7"  # TEST-NET-3, reserved for documentation
# The environment variables that would take a dl-ui started by a test (or for the screenshots)
# through a proxy of this machine's: theirs is left out (its tools get none: proxies.TOOL_ENV)
PROXY_ENV = frozenset(
    {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy", "socks_proxy"}
)
# What /ip returns, in the format of GeoJS (the default proxy test URL).
GEO = {
    "ip": TEST_IP,
    "city": "Frankfurt am Main",
    "country": "Germany",
    "country_code": "DE",
    "timezone": "Europe/Berlin",
    "organization_name": "Example Hosting",
}

_SIGNATURES = {
    ".jpg": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00",
    ".png": b"\x89PNG\r\n\x1a\n",
    ".mp4": b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom",
}
_PATTERN = bytes((i * 31 + 7) % 251 for i in range(251))  # repeats every 251 bytes


def _payload_range(name: str, start: int, length: int) -> bytes:
    """Bytes ``start`` to ``start + length`` of the generated file ``name``."""
    head = _SIGNATURES.get(os.path.splitext(name)[1].lower(), b"")
    out = bytearray()
    if start < len(head):
        out += head[start : start + length]
    offset = max(0, start - len(head))
    remaining = length - len(out)
    if remaining > 0:
        first = offset % len(_PATTERN)
        repeats = (first + remaining) // len(_PATTERN) + 1
        out += (_PATTERN * repeats)[first : first + remaining]
    return bytes(out)


def make_payload(name: str, size: int) -> bytes:
    """Deterministic file content that starts with a plausible magic number."""
    return _payload_range(name, 0, size)


class _FileHandler(http.server.BaseHTTPRequestHandler):
    server: _FileHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        """Suppress per-request logging."""

    def end_headers(self) -> None:
        if cookie := parse_qs(urlsplit(self.path).query).get("cookie"):  # a site's own
            self.send_header("Set-Cookie", f"{cookie[0]}; Path=/")
        super().end_headers()

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def do_POST(self) -> None:  # (a player's page asking what to play: ``_player``)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.requests.append((self.command, self.path, {**self.headers, "body": body}))
        video = json.loads(body)["getPlayerOptionsRequest"]["ResourceId"]
        plays = json.dumps(_plays(self.headers.get("Host", ""), video))
        self._send_bytes(plays.encode(), "application/json", head=False)

    def _serve(self, head: bool) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.server.requests.append((self.command, self.path, dict(self.headers)))
        if "hold" in query:  # one that answers once the test lets it (``held``)
            self.server.held.wait(30)
        if delay := float(query.get("delay", ["0"])[0]):  # a slow server
            time.sleep(delay)
        status = self.server.refused.get(parts.path) or int(query.get("status", ["0"])[0])
        if status:  # a failing one
            self.send_error(status)
            return
        if head and "nohead" in query:  # one that only answers GET
            self.send_error(405)
            return
        if target := query.get("redirect", [""])[0]:  # one that sends you elsewhere
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if parts.path == "/bomb.png":  # a picture far too big to decode
            self._send_bytes(bomb(), "image/png", head)
            return
        if parts.path == "/ip":  # behaves like GeoJS
            self._send_bytes(json.dumps(GEO).encode(), "application/json", head)
            return
        if parts.path == "/ip.txt":  # the IP alone, like api.ipify.org
            self._send_bytes(TEST_IP.encode(), "text/plain", head)
            return
        if parts.path == "/page":  # an ordinary web page
            self._send_bytes(b"<!doctype html><title>Hello</title>", "text/html", head)
            return
        if parts.path == "/blog/":  # a web page at a folder's link, with a video (no listing)
            post = b'<!doctype html><title>A post</title><a href="older/">Older posts</a>'
            post += b'<video src="/videos/post.mp4?seconds=2"></video>'
            self._send_bytes(post, "text/html", head)
            return
        if parts.path == "/feed.xml":  # a podcast with three video episodes
            feed = _feed(self.headers["Host"], query)
            self._send_bytes(feed.encode(), "application/rss+xml", head)
            return
        if parts.path == "/episode.html":  # an episode's page: its video, and its picture (with
            # ?late=1, once the test lets it: ``held``)
            n = query.get("n", ["1"])[0]
            image = f"http://{self.headers['Host']}/pics/red/ep{n}.png"  # (not picture())
            image += "?hold=1" if "late" in query else ""
            page = (
                f'<title>Episode {n}</title><meta property="og:image" content="{image}">'
                f'<video src="/videos/ep{n}.mp4?seconds=2"></video>'
            )
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path == "/versioned.html":  # a video at a link ending in a version, as some
            # sites' do (".v1694136009"); its picture's too, with ?picture=1
            picture_at = "/pics/red/clip." + ("v1694136009" if "picture" in query else "png")
            page = (
                f'<title>Versioned</title><video src="/videos/clip.v1694136009?seconds=2" '
                f'poster="{picture_at}"></video>'
            )
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path == "/sizes.html":  # a video in two sizes, a file each: the test's own
            sources = "".join(
                f'<source src="/given/{lines}.mp4?{parts.query}" type="video/mp4" '
                f'res="{lines}" label="{lines}p">'
                for lines in (360, 720)
            )
            page = f"<title>In two sizes</title><video>{sources}</video>"
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path == "/streamed.html":  # a video streamed in parts alone (HLS), as some
            # sites' are for now; with ?sound=1, its sound alone
            page = (
                '<title>Sound</title><audio src="/files/sound.mp3"></audio>'
                if "sound" in query
                else '<title>Streamed</title><video src="/streamed.m3u8"></video>'
            )
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path == "/apart.html":  # a video with video and audio as separate files (DASH)
            page = '<title>Apart</title><video src="/apart.mpd"></video>'
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path == "/apart.mpd":  # its manifest: one video file and one audio file
            manifest = (
                '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"'
                ' mediaPresentationDuration="PT2S" minBufferTime="PT1S"'
                ' profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period>'
                '<AdaptationSet mimeType="video/mp4" contentType="video"><Representation id="v"'
                ' bandwidth="500000" codecs="avc1.42E01E" width="320" height="240">'
                "<BaseURL>/videos/picture.mp4?seconds=2</BaseURL></Representation></AdaptationSet>"
                '<AdaptationSet mimeType="audio/mp4" contentType="audio"><Representation id="a"'
                ' bandwidth="64000" codecs="mp4a.40.2" audioSamplingRate="44100">'
                "<BaseURL>/files/sound.m4a</BaseURL></Representation></AdaptationSet>"
                "</Period></MPD>"
            )
            self._send_bytes(manifest.encode(), "application/dash+xml", head)
            return
        if parts.path == "/streamed.m3u8":  # its parts' playlist (one part)
            playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n/videos/part.ts\n"
            playlist += "#EXT-X-ENDLIST\n"
            self._send_bytes(playlist.encode(), "application/vnd.apple.mpegurl", head)
            return
        if parts.path == "/gallery.html":  # two pictures with the same file name
            gone = "?status=404" if "gone" in query else ""  # the second one removed
            page = f'<img src="/pics/red/pic.png"> <img src="/pics/blue/pic.png{gone}">'
            if "slow" in query:  # two big ones, sent slowly
                big = "?size=1000000&rate=250000"
                page = f'<img src="/files/red.jpg{big}"> <img src="/files/blue.jpg{big}">'
            for n in range(int(query.get("video", ["0"])[0])):  # and so many videos
                page += f' <video src="/videos/clip{n or ""}.mp4?seconds=20"></video>'
            if at := query.get("at"):  # its files on another site ("http://b.test")
                page = page.replace('src="', f'src="{at[0]}')
            if on := query.get("on"):  # but the second picture: on its own, which sends it on there
                blue = "/pics/blue/pic.png"
                page = re.sub(rf'src="[^"]*{blue}', f'src="{blue}?redirect={on[0]}{blue}', page)
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path == "/player.html":  # its videos in players of another site's (``at``)
            page = "".join(  # (in single quotes: links as they are, for the image's checks)
                f"<iframe src='{query['at'][0]}/Mediasite/Play/{n:032x}'></iframe>"
                for n in range(int(query.get("players", ["1"])[0]))
            )
            self._send_bytes(page.encode(), "text/html", head)
            return
        if parts.path.startswith("/Mediasite/Play/"):  # (a kind of player that any site may have)
            self._send_bytes(b"<title>Player</title>", "text/html", head)
            return
        if match := re.fullmatch(r"/pics/(\w+)/\w+\.(?:png|v\d+)", parts.path):  # in that color
            self._send_bytes(picture(match[1]), "image/png", head)
            return
        if match := re.fullmatch(r"/scenes/(\d+)\.png", parts.path):  # with something in it
            width, height = map(int, query.get("size", ["800x600"])[0].split("x"))
            buf = io.BytesIO()
            scene(int(match[1]), (width, height)).save(buf, "PNG")
            self._send_bytes(buf.getvalue(), "image/png", head)
            return
        if parts.path.startswith(("/od/", "/s3/")):  # open directories (listings.py)
            if not (served := self._open_directory(parts.path, query, head)):
                return
            kind, name, size, data = served
        elif (data := self.server.given.get(parts.path)) is not None:  # a test's own file
            kind, name, size = "files", unquote(parts.path.rsplit("/", 1)[-1]), len(data)
        else:
            match = re.fullmatch(r"/(files|cd|videos)/([^/]+)(?:/download)?", parts.path)
            if not match:
                self.send_error(404)
                return
            kind, name = match[1], unquote(match[2])
            size = int(query.get("size", ["65536"])[0])
            source = query.get("source", ["testsrc"])[0]  # (another video: testsrc2, say)
            data = (
                video(int(query.get("seconds", ["20"])[0]), source=source)
                if kind == "videos"
                else None
            )
            size = len(data) if data else size
        # packed=gzip: compressed as it's sent, to who takes it so (but not a part of it);
        # packed=gzip,said: a .gz itself, that it says is compressed so; or another way: said alone
        packed, *said = query.get("packed", [""])[0].split(",")
        if packed == "gzip" and said:
            data = gzip.compress(make_payload(name, size), mtime=0)
            size = len(data)
        # page=video: a web page in the file's place, with a video on it; page=later: once its
        # download broke off (drop=N); page=browser: to browsers alone
        page, agent = query.get("page", [""])[0], self.headers.get("User-Agent", "")
        shown = {"later": parts.path in self.server.dropped, "browser": "Mozilla/" in agent}
        if page and shown.get(page, True):
            body = "<!-- hi -->\n<!DOCTYPE html>\n<title>Sign in</title>"
            body += '<video src="/videos/on-a-page.mp4?seconds=2"></video>'
            self._send_bytes(body.encode(), "text/html; charset=utf-8", head)
            return
        rate = int(query.get("rate", ["0"])[0])  # bytes per second; 0 = unthrottled
        if "single" in query:
            self._single(parts.path)

        start, end, status = 0, size - 1, 200
        ranges = "noranges" not in query  # one that can't send a part: the whole file, always
        requested = self.headers.get("Range") if ranges else None
        if requested and (rm := re.fullmatch(r"bytes=(\d*)-(\d*)", requested.strip())):
            start = int(rm[1]) if rm[1] else max(0, size - int(rm[2] or 0))  # (else its last N)
            end = min(int(rm[2]), size - 1) if rm[1] and rm[2] else size - 1
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        if (refuse := int(query.get("refuse", ["0"])[0])) and start >= refuse:  # refuse=N:
            self.send_error(429)  # parts from byte N on turned down, by a site limiting requests
            return
        takes = packed in self.headers.get("Accept-Encoding", "") and status == 200
        if packed and not said and takes:
            typed = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._send_bytes(gzip.compress(make_payload(name, size)), typed, head, packed)
            return

        self.send_response(status)
        typed = query.get("typed", [mimetypes.guess_type(name)[0]])[0]  # (typed=text/html: any)
        self.send_header("Content-Type", typed or "application/octet-stream")
        if said:
            self.send_header("Content-Encoding", packed)
        self.send_header("Content-Length", str(end - start + 1))
        if ranges:
            self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if kind == "cd":
            self.send_header("Content-Disposition", f'attachment; filename="served-{name}"')
        self.end_headers()
        if head:
            return
        # drop=N: the first download of the file breaks off after N bytes;
        # stall=N: every download stops sending after N bytes, keeping the connection.
        drop = int(query.get("drop", ["-1"])[0]) if parts.path not in self.server.dropped else -1
        cut = drop if drop >= 0 else int(query.get("stall", ["-1"])[0])
        pause = int(query.get("pause", ["-1"])[0])  # pause=N: the rest once ``held`` is set
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            sent = 0
            for chunk in self._chunks(name, start, end, rate, data):
                if 0 <= pause < sent + len(chunk) and not self.server.held.is_set():
                    self.wfile.write(chunk[: pause - sent])
                    self.wfile.flush()
                    self.server.held.wait(30)
                    chunk, sent = chunk[pause - sent :], pause
                if 0 <= cut < sent + len(chunk):
                    self.wfile.write(chunk[: cut - sent])
                    self.wfile.flush()
                    if drop >= 0:
                        self.server.dropped.add(parts.path)
                        self.connection.shutdown(socket.SHUT_RDWR)
                    else:
                        time.sleep(600)
                    return
                self.wfile.write(chunk)
                sent += len(chunk)

    def _single(self, path: str) -> None:
        """Serve one connection at a time for a file (``single``), as file hosts do: break off the
        one before, unless its client has closed it."""
        before, self.server.serving[path] = self.server.serving.get(path), self.connection
        if before is None or before is self.connection:
            return
        with contextlib.suppress(OSError, ValueError):  # (reset, or closed by the server)
            closed = select.select([before], [], [], 0)[0] and not before.recv(1, socket.MSG_PEEK)
            if not closed:
                self.server.broken.append(path)
                before.shutdown(socket.SHUT_RDWR)

    def _open_directory(
        self, path: str, query: dict[str, list[str]], head: bool
    ) -> tuple[str, str, int, bytes | None] | None:
        """An open directory's listing (sent; None), or a file of it: what's to be sent as one of
        /files/ (its kind, name, size and bytes, if not generated)."""
        if path.startswith("/s3/"):
            key = unquote(path[len("/s3/") :])
            if not key:
                prefix, marker = query.get("prefix", [""])[0], query.get("marker", [""])[0]
                self._send_bytes(listings.bucket_page(prefix, marker), "application/xml", head)
                return None
            what = listings.bucket_file(key)
        else:
            # "/od/nginx+slow+noranges/": nginx's listings, of files sent slowly, whole every time
            # ("+rate9000000": at 9 MB/s)
            flavor, _, rest = path[len("/od/") :].partition("/")
            flavor, *how = unquote(flavor).split("+")
            if flavor not in listings.FLAVORS:
                self.send_error(404)
                return None
            if "slow" in how:
                query["rate"] = ["200000"]
            for option in how:
                if option.startswith("rate") and option[4:].isdigit():
                    query["rate"] = [option[4:]]
            if "noranges" in how:
                query["noranges"] = [""]
            if "refuse" in how and not rest.endswith("/"):  # (its files, not its listings)
                self.send_error(403)
                return None
            if "page" in how:  # (its files all lead to web pages: a sign-in, say)
                query["page"] = ["video"]
            if packed := next((option[7:] for option in how if option.startswith("packed=")), ""):
                query["packed"] = [packed]
            found = listings.find(unquote(rest))
            if found.kind == "redirect":
                self.send_response(301)
                self.send_header("Location", f"{path}/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            if found.kind == "folder":
                top = path[: len(path) - len(rest)]  # ("/od/nginx+slow/")
                page = listings.page(flavor, unquote(top), found.path, found.entries or {})
                self._send_bytes(page, "text/html; charset=utf-8", head)
                return None
            what = found.what if found.kind == "file" else None
        if what is None or what == "gone":
            self.send_error(404)
            return None
        name = unquote(path.rsplit("/", 1)[-1])
        data = listings.content(what)
        return "files", name, len(data) if data is not None else what, data

    @staticmethod
    def _chunks(
        name: str, start: int, end: int, rate: int, data: bytes | None = None
    ) -> Iterator[bytes]:
        step = 64 * 1024
        for offset in range(start, end + 1, step):
            length = min(step, end + 1 - offset)
            yield data[offset : offset + length] if data else _payload_range(name, offset, length)
            if rate:
                time.sleep(length / rate)

    def _send_bytes(self, body: bytes, content_type: str, head: bool, encoding: str = "") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.end_headers()
        if not head:
            self.wfile.write(body)


_FEED = (("slow", "0"), ("size", "30000"), ("rate", "0"))  # the feed's options, by default


@functools.cache
def bomb() -> bytes:
    """A small PNG that says it is 30,000 pixels square (900 million pixels)."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", crc)

    header = struct.pack("!IIBBBBB", 30_000, 30_000, 8, 2, 0, 0, 0)
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(1000)))
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


@functools.cache
def video(
    seconds: int, index_last: bool = False, source: str = "testsrc", size: str = "320x240"
) -> bytes:
    """A real video of ``seconds``: a test pattern in H.264 (``source``, FFmpeg's: another one's
    another video, "color=c=black" nothing at all) of a ``size``, its index first (or last, as
    cameras write it)."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "video.mp4")
        argv = ["ffmpeg", "-v", "error", "-f", "lavfi"]
        shape = f"{':' if '=' in source else '='}duration={seconds}:size={size}:rate=25"
        argv += ["-i", f"{source}{shape}", "-c:v", "libx264"]
        argv += [
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "-faststart" if index_last else "+faststart",  # (said: some builds put it first)
        ]
        subprocess.run([*argv, out], check=True)
        with open(out, "rb") as file:
            return file.read()


@functools.cache
def scene(seed: int, size: tuple[int, int] = (800, 600)) -> Image.Image:
    """A picture with something in it, as ``seed`` has it: discs of their own colours, at places
    of their own. (A picture of one color looks like any other: there's nothing in it.)"""
    rng = random.Random(seed)
    image = Image.new("RGB", (800, 600), tuple(rng.randrange(256) for _ in range(3)))
    draw = ImageDraw.Draw(image)
    for _ in range(12):
        x, y, r = rng.randrange(800), rng.randrange(600), rng.randrange(30, 200)
        draw.ellipse((x - r, y - r, x + r, y + r), fill=tuple(rng.randrange(256) for _ in range(3)))
    return image.resize(size) if size != (800, 600) else image


def picture(color: str, size: tuple[int, int] = (800, 600)) -> bytes:
    """A PNG picture of one color."""
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _plays(host: str, video: str) -> dict[str, Any]:
    """What a player (``/player.html``'s) plays, as Mediasite says it."""
    file = {"Location": f"http://{host}/videos/{video[-4:]}.mp4?seconds=2", "MimeType": "video/mp4"}
    streams = [{"StreamType": 0, "VideoUrls": [file | {"MediaType": "MP4"}]}]
    return {"d": {"Presentation": {"Title": f"Lecture {video[-1]}", "Streams": streams}}}


def _feed(host: str, query: dict[str, list[str]]) -> str:
    """The feed. ``slow``: seconds the server takes to answer for each episode; ``gone``:
    episodes that are no longer there; ``size`` and ``rate`` (bytes per second) of each;
    ``noranges``: their server can't send a part of one; ``notitles``: neither it nor its
    episodes have titles (as some sites' playlists list their videos: by their links);
    ``pages``: its episodes are their pages' links, without their pictures (their pages have);
    with ``video``, two more that are; ``held``: episodes that stop after their first 15,000
    bytes (half, at first), till ``held`` is set."""
    slow, size, rate = (query.get(key, [default])[0] for key, default in _FEED)
    kind = "videos" if "video" in query else "files"  # real videos, or bytes
    title = "" if "notitles" in query else "<title>{}</title>".format
    pages = "".join(
        f"<item><title>Episode {n}</title><link>http://{host}/episode.html?n={n}</link></item>"
        for n in (((4, 5) if "video" in query else (1, 2)) if "pages" in query else ())
    )
    if pages and "video" not in query:
        return f'<?xml version="1.0"?><rss version="2.0"><channel>{pages}</channel></rss>'
    items = pages + "".join(
        f"<item>{title and title(f'Episode {n}')}"
        f"<pubDate>Mon, 0{n} Nov 2026 10:00:00 GMT</pubDate>"
        f"<itunes:duration>{'0:20' if kind == 'videos' else f'{n}:00'}</itunes:duration>"
        f'<enclosure url="http://{host}/{kind}/ep{n}.mp4?size={size}&amp;rate={rate}&amp;delay={slow}'
        f"{'&amp;status=404' if str(n) in query.get('gone', ()) else ''}"
        f"{'&amp;pause=15000' if str(n) in query.get('held', ()) else ''}"
        f'{"&amp;noranges=1" if "noranges" in query else ""}" type="video/mp4"/></item>'
        for n in (1, 2, 3)
    )
    return (
        '<?xml version="1.0"?><rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/'
        f'podcast-1.0.dtd"><channel>{title and title("Test feed")}{items}</channel></rss>'
    )


class _FileHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    requests: list
    dropped: set[str]
    refused: dict[str, int]
    given: dict[str, bytes]
    held: threading.Event
    serving: dict[str, socket.socket]
    broken: list[str]

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], ConnectionError):  # clients that hung up
            super().handle_error(request, client_address)


class _Threaded:
    """Runs ``self._server`` in a background thread inside a ``with`` block."""

    _server: socketserver.BaseServer

    def __enter__(self) -> Any:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class FileServer(_Threaded):
    """Threaded HTTP file server on 127.0.0.1 with a random port. A request with ``hold`` in
    its query is answered once ``held`` is set (30 s at most), and one with ``pause=N`` sends the
    rest of its file after N bytes once it is; one for a path in ``refused``, with the status that
    has for it; one for a path in ``given``, with those bytes, as a file. With ``single``, a second
    request for a file breaks off the first (``broken``: the paths of those)."""

    def __init__(self) -> None:
        self._server = _FileHTTPServer(("127.0.0.1", 0), _FileHandler)
        self._server.requests = self.requests = []
        self._server.dropped = set()
        self._server.refused = self.refused = {}
        self._server.given = self.given = {}
        self._server.held = self.held = threading.Event()
        self._server.serving = {}
        self._server.broken = self.broken = []
        self.port = self._server.server_address[1]

    def __exit__(self, *exc: object) -> None:
        self.held.set()  # (those still held answered)
        super().__exit__(*exc)

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"


@dataclass
class _ProxyState:
    hosts: dict[str, str]
    ports: dict[int, int]
    username: str | None = None
    password: str | None = None
    connections: list[tuple[str, str, int]] = field(default_factory=list)  # (atyp, host, port)
    logins: list[str] = field(default_factory=list)  # the user names it was asked to accept


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise ConnectionError("client closed")
        buf += part
    return buf


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := src.recv(65536):
            dst.sendall(data)
    with contextlib.suppress(OSError):
        dst.shutdown(socket.SHUT_WR)


class _Socks5Handler(socketserver.BaseRequestHandler):
    server: _Socks5Server

    def handle(self) -> None:
        state = self.server.state
        client: socket.socket = self.request
        try:
            ver, nmethods = _recv_exact(client, 2)
            methods = _recv_exact(client, nmethods)
            if ver != 5:
                return
            if state.username is not None:
                if 2 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x02")
                _, ulen = _recv_exact(client, 2)
                user = _recv_exact(client, ulen).decode()
                (plen,) = _recv_exact(client, 1)
                pwd = _recv_exact(client, plen).decode()
                state.logins.append(user)
                if (user, pwd) != (state.username, state.password):
                    client.sendall(b"\x01\x01")
                    return
                client.sendall(b"\x01\x00")
            else:
                client.sendall(b"\x05\x00")

            ver, cmd, _, atyp = _recv_exact(client, 4)
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact(client, 4))
                kind = "ipv4"
            elif atyp == 3:
                (length,) = _recv_exact(client, 1)
                host = _recv_exact(client, length).decode()
                kind = "domain"
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
                kind = "ipv6"
            else:
                return
            (port,) = struct.unpack("!H", _recv_exact(client, 2))
            state.connections.append((kind, host, port))
            if cmd != 1:  # only CONNECT
                client.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                return
            target = state.hosts.get(host, host)
            if target not in ("127.0.0.1", "::1", "localhost"):
                # Never let tests reach the real network.
                client.sendall(b"\x05\x02\x00\x01" + b"\x00" * 6)
                return
            try:
                upstream = socket.create_connection((target, state.ports.get(port, port)), 10)
            except OSError:
                client.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)
                return
            client.sendall(
                b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 0)
            )
            upstream.settimeout(None)
            client.settimeout(None)
            t = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t.start()
            _pipe(client, upstream)
            t.join(timeout=30)
            upstream.close()
        except (ConnectionError, OSError, ValueError):
            return


class _Socks5Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    state: _ProxyState


class Socks5Proxy(_Threaded):
    """SOCKS5 proxy on 127.0.0.1 (or ``at``) that resolves ``media.test`` to 127.0.0.1.

    ``hosts`` adds more fake host names that only the proxy can resolve, and
    ``ports`` connects to other ports than asked, e.g. ``{80: file_server.port}``.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        port: int = 0,
        hosts: tuple[str, ...] = (),
        ports: dict[int, int] | None = None,
        at: str = "127.0.0.1",
    ) -> None:
        self._server = _Socks5Server((at, port), _Socks5Handler)
        hosts = dict.fromkeys((FAKE_HOST, "localhost", *hosts), "127.0.0.1")
        self.state = self._server.state = _ProxyState(hosts, ports or {}, username, password)
        self.connections, self.logins = self.state.connections, self.state.logins
        self.at, self.port = self._server.server_address

    def url(self, scheme: str = "socks5h") -> str:
        st = self.state
        auth = f"{st.username}:{st.password}@" if st.username is not None else ""
        return f"{scheme}://{auth}{self.at}:{self.port}"


class _ConnectHandler(socketserver.StreamRequestHandler):
    """An HTTP proxy: CONNECT tunnels, and plain http:// requests (FFmpeg's), with Basic
    sign-in when the proxy has one."""

    server: _Socks5Server  # the same state: fake hosts and credentials

    def handle(self) -> None:
        state = self.server.state
        head = self.rfile.readline().decode().split()
        headers = {}
        while (line := self.rfile.readline().decode().strip()) and ":" in line:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        target = urlsplit(head[1]) if len(head) > 1 else None
        if not target or (head[0] != "CONNECT" and target.scheme != "http"):
            self.wfile.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        if given := headers.get("proxy-authorization", "").removeprefix("Basic "):
            state.logins.append(base64.b64decode(given).decode().partition(":")[0])
        if state.username is not None:
            token = base64.b64encode(f"{state.username}:{state.password}".encode()).decode()
            if headers.get("proxy-authorization") != f"Basic {token}":
                self.wfile.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                return
        if head[0] != "CONNECT":  # forwarded as is, one request a connection
            host, port = target.hostname or "", target.port or 80
        else:
            host, _, number = head[1].rpartition(":")
            port = int(number)
        state.connections.append(("connect" if head[0] == "CONNECT" else "get", host, port))
        at = state.hosts.get(host, host)
        if at not in ("127.0.0.1", "::1", "localhost"):
            # Never let tests reach the real network.
            self.wfile.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((at, state.ports.get(port, port)), timeout=10)
        except OSError:
            self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        if head[0] != "CONNECT":
            path = target.path + (f"?{target.query}" if target.query else "")
            lines = [f"{head[0]} {path} HTTP/1.0"]
            lines += [f"{k}: {v}" for k, v in headers.items() if not k.startswith("proxy-")]
            body = self.rfile.read(int(headers.get("content-length") or 0))  # (a POST's)
            with upstream:
                upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
                _pipe(upstream, self.request)
            return
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        self.wfile.flush()
        with upstream:
            thread = threading.Thread(target=_pipe, args=(upstream, self.request), daemon=True)
            thread.start()
            _pipe(self.request, upstream)
            thread.join(30)


class HttpProxy(_Threaded):
    """HTTP proxy on 127.0.0.1 (or ``at``) that tunnels with CONNECT, and resolves
    ``media.test``."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        hosts: tuple[str, ...] = (),
        ports: dict[int, int] | None = None,
        at: str = "127.0.0.1",
    ) -> None:
        self._server = _Socks5Server((at, 0), _ConnectHandler)
        hosts = dict.fromkeys((FAKE_HOST, "localhost", *hosts), "127.0.0.1")
        self.state = self._server.state = _ProxyState(hosts, ports or {}, username, password)
        self.connections, self.logins = self.state.connections, self.state.logins
        self.at, self.port = self._server.server_address

    def url(self) -> str:
        st = self.state
        auth = f"{st.username}:{st.password}@" if st.username is not None else ""
        return f"http://{auth}{self.at}:{self.port}"


# The tests' FTPS servers' certificate (self-signed: media.test, localhost, 127.0.0.1) and its key
FTPS_PEM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ftps.pem")


@dataclass
class _FtpState:
    root: str  # what it serves (a real path)
    user: str | None  # with ``password``, a login it takes (and anonymous ones, if ``anonymous``)
    password: str | None
    anonymous: bool
    mlsd: bool  # MLSD (machine-readable listings), else LIST alone
    rest: bool  # REST (resuming)
    tls: ssl.SSLContext | None  # TLS, if it has a certificate
    require_tls: bool  # no login, nor clear data connections, without it
    implicit: bool  # TLS from the start (ftps://)
    epsv: bool  # EPSV, else PASV alone
    pasv_ip: str  # the address PASV says its data comes from (its own, unless told otherwise)
    commands: list[str] = field(default_factory=list)  # as sent (but passwords)


class _FtpHandler(socketserver.BaseRequestHandler):
    """A control connection: a command a line, a reply each."""

    server: _FtpTcpServer

    def setup(self) -> None:
        self.state = self.server.state
        self.sock: socket.socket = self.request
        self.pending = b""
        self.cwd = "/"
        self.user: str | None = None
        self.logged_in = self.secure = self.private = False
        self.offset = 0  # REST's
        self.passive: socket.socket | None = None

    def handle(self) -> None:
        st = self.state
        try:
            if st.implicit and st.tls:
                self.sock = st.tls.wrap_socket(self.sock, server_side=True)
                self.secure = True
            self.reply("220 dl-ui's test FTP server")
            while (line := self.readline()) is not None:
                verb, _, arg = line.partition(" ")
                verb = verb.upper()
                st.commands.append("PASS ***" if verb == "PASS" else f"{verb} {arg}".rstrip())
                if not self.command(verb, arg):
                    break
        except (OSError, ValueError):  # (ssl.SSLError is an OSError)
            pass
        finally:
            if self.passive:
                self.passive.close()

    def readline(self) -> str | None:
        while b"\r\n" not in self.pending:
            if not (chunk := self.sock.recv(4096)):
                return None
            self.pending += chunk
        line, self.pending = self.pending.split(b"\r\n", 1)
        return line.decode("utf-8", "replace")

    def reply(self, text: str) -> None:
        self.sock.sendall(f"{text}\r\n".encode())

    def real(self, arg: str) -> str:
        """Where an FTP path (from the folder it's in, or from the top) is, in the root."""
        path = posixpath.normpath(posixpath.join(self.cwd, arg.strip() or "."))
        return os.path.join(self.state.root, path.lstrip("/"))

    def command(self, verb: str, arg: str) -> bool:
        """Do what a command says: False once the connection's over."""
        st = self.state
        if verb == "QUIT":
            self.reply("221 Bye")
            return False
        if verb == "AUTH":
            if not st.tls or self.secure:
                self.reply("502 No TLS here")
                return True
            self.reply("234 Go ahead with TLS")
            self.sock = st.tls.wrap_socket(self.sock, server_side=True)
            self.secure = True
            return True
        if verb == "PBSZ":
            self.reply("200 PBSZ=0")
        elif verb == "PROT":
            private = arg.strip().upper() == "P"
            if (private and not self.secure) or (not private and st.require_tls):
                self.reply("536 Not that protection level")
            else:
                self.private = private
                self.reply("200 Protection set")
        elif verb in ("SYST", "FEAT", "OPTS", "NOOP", "ABOR"):
            self.reply({"SYST": "215 UNIX Type: L8", "FEAT": "211 No features"}.get(verb, "200 OK"))
        elif verb in ("USER", "PASS") and st.require_tls and not self.secure:
            self.reply("530 TLS first (AUTH TLS)")
        elif verb == "USER":
            self.user = arg
            self.reply("331 Password, please")
        elif verb == "PASS":
            guest = st.anonymous and self.user in ("anonymous", "ftp")
            self.logged_in = guest or (
                st.user is not None and (self.user, arg) == (st.user, st.password)
            )
            self.reply("230 Logged in" if self.logged_in else "530 Login incorrect")
        elif not self.logged_in:
            self.reply("530 Log in first")
        else:
            self.logged(verb, arg)
        return True

    def logged(self, verb: str, arg: str) -> None:
        """A logged in client's command."""
        st = self.state
        path = self.real(arg)
        if verb == "PWD":
            self.reply(f'257 "{self.cwd}" is the folder you are in')
        elif verb in ("CWD", "CDUP"):
            target = self.real(".." if verb == "CDUP" else arg)
            if os.path.isdir(target):
                rel = os.path.relpath(target, st.root)
                self.cwd = "/" if rel == "." else f"/{rel}"
                self.reply("250 Done")
            else:
                self.reply("550 No such folder")
        elif verb == "TYPE":
            self.reply("200 Type set")
        elif verb == "EPSV" and not st.epsv:
            self.reply("500 EPSV not understood")
        elif verb in ("EPSV", "PASV"):
            if self.passive:
                self.passive.close()
            self.passive = socket.create_server(("127.0.0.1", 0))
            port = self.passive.getsockname()[1]
            if verb == "EPSV":
                self.reply(f"229 Extended passive mode (|||{port}|)")
            else:
                ip = st.pasv_ip.replace(".", ",")
                self.reply(f"227 Passive mode ({ip},{port >> 8},{port & 255})")
        elif verb in ("PORT", "EPRT"):
            self.reply("500 Passive mode only")
        elif verb in ("SIZE", "MDTM"):
            if not os.path.isfile(path):
                self.reply("550 Not a file")
            elif verb == "SIZE":
                self.reply(f"213 {os.path.getsize(path)}")
            else:
                self.reply(
                    f"213 {time.strftime('%Y%m%d%H%M%S', time.gmtime(os.path.getmtime(path)))}"
                )
        elif verb == "REST" and st.rest and arg.strip().isdigit():
            self.offset = int(arg)
            self.reply(f"350 Restarting at {self.offset}")
        elif verb == "RETR":
            if not os.path.isfile(path):
                self.reply("550 No such file")
                return
            offset, self.offset = self.offset, 0
            with open(path, "rb") as file:
                file.seek(offset)
                self.transfer(file.read())
        elif verb in ("LIST", "NLST") or (verb == "MLSD" and st.mlsd):
            folder = self.real(" ".join(w for w in arg.split() if not w.startswith("-")))
            if not os.path.isdir(folder):
                self.reply("550 No such folder")
                return
            self.transfer(
                "".join(_listed(verb, folder, name) for name in sorted(os.listdir(folder))).encode()
            )
        else:
            self.reply("502 Not implemented")

    def transfer(self, data: bytes) -> None:
        """``data`` over the passive data connection (its TLS too, after PROT P)."""
        if not (listener := self.passive):
            self.reply("425 EPSV or PASV first")
            return
        self.passive = None
        self.reply("150 Here it comes")
        listener.settimeout(10)
        try:
            conn, _ = listener.accept()
        finally:
            listener.close()
        with conn:
            if self.private and self.state.tls:
                conn = self.state.tls.wrap_socket(conn, server_side=True)
            conn.sendall(data)
            if isinstance(conn, ssl.SSLSocket):
                with contextlib.suppress(OSError):
                    conn.unwrap()
        self.reply("226 Done")


def _listed(verb: str, folder: str, name: str) -> str:
    """A file's or folder's line of a listing: MLSD's facts, LIST's ``ls -l``, NLST's name."""
    info = os.stat(os.path.join(folder, name))
    folder_ = stat.S_ISDIR(info.st_mode)
    when = time.gmtime(info.st_mtime)
    if verb == "NLST":
        return f"{name}\r\n"
    if verb == "MLSD":
        facts = "type=dir;" if folder_ else f"type=file;size={info.st_size};"
        return f"{facts}modify={time.strftime('%Y%m%d%H%M%S', when)}; {name}\r\n"
    recent = time.time() - info.st_mtime < 180 * 86400
    day = time.strftime("%b %d %H:%M" if recent else "%b %d  %Y", when)
    mode = "drwxr-xr-x" if folder_ else "-rw-r--r--"
    return f"{mode}   1 ftp      ftp {info.st_size:>12} {day} {name}\r\n"


class _FtpTcpServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    state: _FtpState


class FtpServer(_Threaded):
    """An FTP server on 127.0.0.1 serving the folder ``root``, as curl meets them: passive mode,
    MLSD (or not: ``mlsd``) and LIST, SIZE, MDTM, REST (or not: ``rest``); anonymous logins (or
    not: ``anonymous``) and ``user``'s with ``password``; with ``tls``, TLS (its certificate:
    FTPS_PEM): offered (AUTH TLS), required (``require_tls``), or from the start (``implicit``:
    an ftps:// server). Without ``epsv``, PASV alone, saying its data comes from ``pasv_ip``.
    ``commands``: those it was sent, in order (no password)."""

    def __init__(
        self,
        root: Any,
        user: str | None = None,
        password: str | None = None,
        anonymous: bool = True,
        mlsd: bool = True,
        rest: bool = True,
        tls: bool = False,
        require_tls: bool = False,
        implicit: bool = False,
        epsv: bool = True,
        pasv_ip: str = "127.0.0.1",
    ) -> None:
        context = None
        if tls or require_tls or implicit:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(FTPS_PEM)
        self._server = _FtpTcpServer(("127.0.0.1", 0), _FtpHandler)
        state = _FtpState(
            os.path.realpath(root),
            user,
            password,
            anonymous,
            mlsd,
            rest,
            context,
            require_tls,
            implicit,
            epsv,
            pasv_ip,
        )
        self._server.state = state
        self.commands = state.commands
        self.port = self._server.server_address[1]

    def url(self, path: str = "/", host: str = "127.0.0.1", scheme: str = "ftp") -> str:
        return f"{scheme}://{host}:{self.port}{path}"


class _LiveHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        self.server.requests.append(self.path)
        path = self.server.folder / urlsplit(self.path).path.lstrip("/")
        if not path.is_file():
            self.send_error(404)
            return
        body = path.read_bytes()
        if path.suffix == ".m3u8" and "Icy-MetaData" not in self.headers:
            body = body.replace(b"#EXT-X-ENDLIST\n", b"")  # no end yet, to all but FFmpeg
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LiveServer(_Threaded):
    """HLS from ``folder`` on 127.0.0.1: a live stream to yt-dlp, which so hands it to
    FFmpeg; FFmpeg (which asks for stream metadata) finds its end, and stops there."""

    def __init__(self, folder: Any) -> None:
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LiveHandler)
        self._server.folder, self._server.requests = folder, []
        self.requests: list[str] = self._server.requests
        self.port = self._server.server_address[1]


@contextlib.contextmanager
def serve_app(app: Any) -> Iterator[int]:
    """Run an ASGI app with uvicorn on a free local port; yield the port."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 60  # (a machine with more to do than it can: a while)
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    try:
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
