"""A site that files are shared on, for cyberdrop-dl: the site, and its crawler, which is a plugin
of the user's. Its links ask for what such sites' do: the cookie that its page sets, to be followed
from the site, and to be used before they expire. Of a share named "Posed…", it's asked as a
browser would (cyberdrop-dl's client for sites that let nothing else in)."""

from __future__ import annotations

import http.server
import json
import zlib
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tests.support.servers import _Threaded, make_payload

HOST = "share.test"
CRAWLER = '''
"""The tests' site."""

from cyberdrop_dl.crawlers.crawler import Crawler
from cyberdrop_dl.exceptions import PasswordProtectedError
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils.errors import error_handling_wrapper


class SharesCrawler(Crawler):
    PRIMARY_URL = AbsoluteHttpURL("http://share.test")
    SUPPORTED_DOMAINS = "share.test", "localhost"
    DOMAIN = "share.test"
    FOLDER_DOMAIN = "Shares"
    SUPPORTED_PATHS = {"Share": "/s/<share>", "File": "/f/<share>/<file>"}

    async def fetch(self, scrape_item):
        match scrape_item.url.parts[1:]:
            case ["s", share]:
                await self.share(scrape_item, share)
            case ["f", share, file]:
                await self.share(scrape_item, share, file)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def share(self, scrape_item, share, only=None):
        password = {"password": scrape_item.password} if scrape_item.password else {}
        site = scrape_item.url.origin()
        posed = True if share.startswith("Posed") else None
        api = (site / "api" / share).with_query(password)
        found = await self.request_json(api, impersonate=posed)
        if found.get("locked"):
            raise PasswordProtectedError
        if not only:
            scrape_item.setup_as_album(self.create_title(found["name"]))
        for file in found["files"]:
            if only in (None, file["id"]):
                await self.file(scrape_item, site / "f" / share / file["id"], file, only)
        for inner in found["inner"]:
            self.create_task(self.run(scrape_item.create_child(site / "s" / inner)))

    async def file(self, scrape_item, web, file, only):
        item = scrape_item if only else scrape_item.create_child(web)  # (as it was given)
        item.append_folders(*file["folders"])
        link = web.origin().join(AbsoluteHttpURL(file["link"], encoded=True))

        async def asked_for():
            return link

        filename, ext = self.get_filename_and_ext(file["name"])
        await self.handle_file(
            link if only else web,  # (what it tells a file by: some sites', only by its link)
            item,
            file["name"],
            ext,
            custom_filename=filename,
            debrid_link=asked_for if file["asked"] else link,
            m3u8=object() if file["stream"] else None,
        )
'''


class Shares(_Threaded):
    """The site. ``shares``: each one's files by their paths (a "#" and what's after it isn't of
    the name: two may have one), and their sizes (None: a stream's), what's in them, or their link
    on another site; ``inner``: the shares in one, by their names. Its links are good until
    ``expire``, or (``once``) for one use each."""

    def __init__(self) -> None:
        self.shares: dict[str, dict[str, int | bytes | str | None]] = {}
        self.inner: dict[str, list[str]] = {}
        self.names: dict[str, str] = {}  # those called something else than in their links
        self.locked: dict[str, str] = {}  # those behind a password
        self.asked: set[str] = set()  # files whose links are given only as they're asked for
        self.once = False
        self.pages = False  # a link that's no good leads to a page, not to an error
        self.sizes = True  # whether HEAD says them
        self.requests: list[tuple[str, str, str]] = []  # method, path, user agent
        self.sent: list[dict[str, str]] = []  # each one's headers
        self.ranges: list[str] = []  # the parts of files asked for
        self.good: dict[str, str] = {}  # the links that are: the file each is of
        self.given = 0  # listings
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]

    def expire(self) -> None:
        self.good.clear()

    def fetched(self) -> list[str]:
        """The files' links that were downloaded from."""
        return [path for how, path, _ in self.requests if how == "GET" and "/get/" in path]

    def listed(self, share: str, host: str) -> list[dict[str, Any]]:
        self.given += 1
        files = []
        for path, size in self.shares[share].items():
            *folders, name = path.partition("#")[0].split("/")
            id_ = id_of(path)
            link = f"/get/{self.given}/{share}/{id_}"
            self.good[link] = path
            at = size if isinstance(size, str) else f"http://{host}{link}"
            files.append(
                {"id": id_, "name": name, "folders": folders, "link": at}
                | {"asked": path in self.asked, "stream": size is None}
            )
        return files

    def _handler(site) -> type[http.server.BaseHTTPRequestHandler]:
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                url = urlsplit(self.path)
                site.requests.append((self.command, url.path, self.headers.get("User-Agent", "")))
                site.sent.append(dict(self.headers.items()))
                match url.path.split("/")[1:]:
                    case ["api", share] if share in site.shares:
                        password = parse_qs(url.query).get("password", [""])[0]
                        if site.locked.get(share, "") != password:
                            return self.json({"locked": True})
                        files = site.listed(share, self.headers["Host"])
                        inner = site.inner.get(share, [])
                        name = site.names.get(share, share)
                        return self.json({"name": name, "files": files, "inner": inner})
                    case ["get", _, share, id_]:
                        return self.file(url.path, share, id_)
                self.answer(404, b"not here", "text/plain")

            do_HEAD = do_GET

            def file(self, link: str, share: str, id_: str) -> None:
                known = f"visit={link.split('/')[2]}" in self.headers.get("Cookie", "")
                from_here = self.headers.get("Referer", "").endswith(f"://{self.headers['Host']}/")
                asked = self.command == "HEAD" or (known and from_here)
                if link not in site.good or not asked:
                    page = b"<!doctype html><title>Expired</title>"
                    return self.answer(200 if site.pages else 403, page, "text/html")
                if self.command == "HEAD" and not site.sizes:
                    return self.answer(405, b"", "text/plain")
                path = site.good[link]
                if site.once and self.command == "GET":
                    del site.good[link]
                size = site.shares[share][path] or 0
                whole = size if isinstance(size, bytes) else make_payload(path, size)
                kind = "application/octet-stream"
                if not (part := self.headers.get("Range")):
                    return self.answer(200, whole, kind)
                site.ranges.append(part)
                start, end = part.removeprefix("bytes=").split("-")
                body = whole[int(start) : int(end) + 1 if end else None]
                came = f"bytes {start}-{int(start) + len(body) - 1}/{len(whole)}"
                self.answer(206, body, kind, {"Content-Range": came})

            def json(self, what: Any) -> None:
                body = json.dumps(what).encode()
                visit = {"Set-Cookie": f"visit={site.given}; Path=/"}  # (that listing's)
                self.answer(200, body, "application/json", visit)

            def answer(
                self, status: int, body: bytes, kind: str, headers: dict[str, str] | None = None
            ) -> None:
                self.send_response(status)
                for name, value in {"Content-Type": kind, **(headers or {})}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        return Handler


def id_of(path: str) -> str:
    """What the site calls a file."""
    return f"{zlib.crc32(path.encode()):x}"
