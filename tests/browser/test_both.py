"""The two halves together: dl-ui, and the browser's image as its container, from a link added to
its file on the disk, by way of a captcha solved as the page solves one."""

from __future__ import annotations

import http.server
import io
import json
import threading
import time
from collections.abc import Iterator

import pytest
from PIL import Image

from dlui.filehosts.hosts import KNOWN, PLUGINS
from tests.browser.conftest import IMAGE
from tests.conftest import wait_job
from tests.support.servers import GEO, Socks5Proxy, make_payload

FILE = make_payload("part1.rar", 700_000)
PAGE = """<!doctype html><title>part1.rar</title><p style="height:1500px;background:#cde">AD</p>
<form id=tiles style="position:relative;width:300px;height:120px;background:#eee">
<input name=code style="position:absolute;left:10px;top:10px;width:150px;height:30px">
<button style="position:absolute;left:10px;top:60px;width:100px;height:40px">Go</button></form>
<script>
tiles.onsubmit = (e) => {
  e.preventDefault();
  if (!e.isTrusted || tiles.code.value !== "7Kq") return;
  tiles.remove();
  document.body.insertAdjacentHTML("beforeend", "<a class=get href='/files/part1'>Download</a>");
};
</script>"""
RECIPE = {
    "name": "Media",
    "links": r"^http://media\.test/stand/(?<id>\w+)(?:/(?<name>[^/?#]+?)\.html)?$",
    "between": 3600,
    "pages": r"^http://media\.test/",
    "file": ["/files/"],
    "captcha": {"box": "#tiles", "within": 90},
    "steps": [{"gone": "File not found"}, {"name": "download", "press": "a.get"}],
}


@pytest.fixture
def host() -> Iterator[tuple[int, list]]:
    """media.test, and the address that dl-ui asks for its own: its port, and what it's asked."""
    asked: list[tuple[str, list[tuple[str, str]]]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            asked.append((self.path, self.headers.items()))
            answers = {
                "/ip": (json.dumps(GEO).encode(), "application/json"),
                "/stand/a/part1.rar.html": (PAGE.encode(), "text/html; charset=utf-8"),
                "/stand/b": (b"<h1>File not found</h1>", "text/html"),
                "/files/part1": (FILE, "application/x-rar"),
            }
            body, kind = answers.get(self.path, (b"Nothing here", "text/plain"))
            self.send_response(200 if self.path in answers else 404)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            if self.path.startswith("/stand/"):
                self.send_header("Set-Cookie", "session=its-own; Path=/")
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], asked
    server.shutdown()
    server.server_close()


@pytest.fixture
def settings(settings):
    """A dl-ui with the folder that it shares with its browser, and the host's recipe."""
    settings.browser_dir.mkdir()
    settings.proxy_test_url = "http://media.test/ip"
    (folder := settings.config_dir / PLUGINS).mkdir(parents=True)
    (folder / "media.json").write_text(json.dumps(RECIPE))
    yield settings
    KNOWN.look(settings.config_dir / "none")


@pytest.fixture
def container(client, settings) -> Iterator[str]:
    if not IMAGE:
        pytest.skip("needs the browser's image: DLUI_BROWSER_IMAGE=... pytest tests/browser")
    from tests.browser.half import SEALED, docker, given_options

    shared = f"{settings.browser_dir}:/run/dl-ui-browser:ro"
    name = docker("run", "-d", *SEALED, "-v", shared, *given_options(), IMAGE)
    yield name
    docker("rm", "-f", name)


def until(client, job: dict, check) -> dict:
    deadline = time.monotonic() + 60
    while not check(now := client.get(f"/api/jobs/{job['id']}").json()):
        assert time.monotonic() < deadline, now
        time.sleep(0.1)
    return now


def test_from_a_link_to_its_file(client, settings, container, host):
    port, asked = host
    with Socks5Proxy(hosts=("media.test",), ports={80: port}) as proxy:
        body = {"name": "Away", "url": proxy.url()}
        away = client.post("/api/proxies", json=body).json()["id"]

        def add(path: str) -> dict:
            body = {"url": f"http://media.test/stand/{path}", "proxy": away}
            return client.post("/api/jobs", json=body).json()[0]

        def tap(x: int, y: int) -> None:
            points = {"points": [[x, y, True, 0], [x, y, False, 90]]}
            assert client.post(f"{at}/captcha", json=points).status_code == 204

        job, other = add("a/part1.rar.html"), add("b")
        at = f"/api/jobs/{job['id']}"
        until(client, job, lambda now: now["solve"]["state"] == "ready")
        assert client.post("/api/jobs/solve", json={"ids": [job["id"]]}).status_code == 200
        shown = until(client, job, lambda now: (now["solve"] or {}).get("picture"))["solve"]
        assert (shown["width"], shown["height"], shown["typing"]) == (300, 120, True)
        assert 60 < shown["left"] <= shown["of"] <= 90

        def look() -> Image.Image:
            return Image.open(io.BytesIO(client.get(f"{at}/captcha").content)).convert("RGB")

        # (its first may be from before Firefox has drawn the page: the next is, a moment later)
        until(client, job, lambda now: look().getpixel((280, 20)) == (238,) * 3)
        assert look().size == (300, 120)
        time.sleep(0.5)  # (no person is quicker, and Firefox takes no click on what just came)
        tap(80, 25)
        for text in ("7Kx", "7Kq"):  # (typed again, as it was wrong)
            assert client.post(f"{at}/captcha", json={"text": text}).status_code == 204
        tap(60, 80)
        done = wait_job(client, job["id"], timeout=60)
        log = client.get(f"{at}/log").text
        assert done["status"] == "completed", log
        path = settings.download_dir / "media.test" / "part1.rar"
        assert path.read_bytes() == FILE and done["title"] == "part1.rar"
        # The host saw one browser: the file asked for once, by the headers of the one at its page
        paths = [path for path, _ in asked if path != "/favicon.ico"]
        assert paths == ["/ip", "/stand/a/part1.rar.html", "/files/part1"]
        page, file = (dict(headers) for path, headers in asked if path in paths[1:])
        same = ("Host", "User-Agent", "Accept", "Accept-Language", "Accept-Encoding", "Connection")
        assert {name: file[name] for name in same} == {name: page[name] for name in same}
        assert file["Cookie"] == "session=its-own"
        assert file["Referer"] == "http://media.test/stand/a/part1.rar.html"
        assert {(kind, name) for kind, name, _ in proxy.connections} == {("domain", "media.test")}
        assert "-> media.test" in log and "pressed: download" in log and "its-own" not in log

        # The host's wait, then a link it has nothing for
        until(client, other, lambda now: (now["solve"] or {}).get("state") == "wait")
        client.post(f"/api/jobs/{other['id']}/next")
        until(client, other, lambda now: (now["solve"] or {}).get("state") == "ready")
        client.post("/api/jobs/solve", json={"ids": [other["id"]]})
        gone = wait_job(client, other["id"], timeout=60)
        assert (gone["status"], gone["error"]) == ("failed", "Media: File not found")
    assert [path.name for path in settings.browser_dir.iterdir()] == ["control.sock"]
