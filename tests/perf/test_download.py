"""What a download takes as it goes on: of dl-ui, and of a browser that shows its files."""

from __future__ import annotations

import http.server
import itertools
import json
import math
import random
import shutil
import statistics
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from tests.perf.conftest import Cost, Costs, DlUi, Library
from tests.perf.test_page import THERE, Steps
from tests.support.servers import FAKE_HOST, Socks5Proxy
from tests.support.shares import CRAWLER, HOST, Shares
from tests.web.conftest import FADED_IN

# A gallery's files, and how many of them aren't there yet: enough for its file picker to open as
# half of those have come, which takes as long as another hundred or more do
FILES, COMING = 20_000, 800
PICTURE = b"\xff\xd8\xff" + b"x" * 1000


class _Site(http.server.BaseHTTPRequestHandler):
    """A page of pictures, and each of them."""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        page = self.path == "/gallery.html"
        data = b"".join(b'<img src="/%05d.jpg">' % n for n in range(FILES)) if page else PICTURE
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if page else "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.server.sent += not page

    def log_message(self, *args: Any) -> None:
        pass


def last_files(
    browser: Any, dlui: DlUi, link: dict, sent: Callable[[], int]
) -> tuple[float, float]:
    """A download's last few hundred files (``link``'s; ``sent``, how many of them its site has
    sent so far), half of them with its file picker open: the seconds of a core that a hundred take,
    of dl-ui and of the page."""
    job = dlui.ask("/api/jobs", link)[0][0]["id"]

    def work(of: Callable[[], float], start: int, end: int) -> float:
        """The seconds of a core that a hundred files take, from one that comes to another: the
        median of three parts (in one of them, dl-ui may find the folder's other files)."""
        marks = []
        for count in (start, (2 * start + end) // 3, (start + 2 * end) // 3, end):
            while sent() < count:
                assert not (said := dlui.ask(f"/api/jobs/{job}")[0])["error"], said["error"]
                time.sleep(0.1)
            marks.append((sent(), of()))
        return statistics.median(  # (none came: it was so slow that they all had by then)
            100 * (after - before) / (last - first) if last > first else math.inf
            for (first, before), (last, after) in itertools.pairwise(marks)
        )

    of_dlui = work(dlui.cpu, 30, COMING // 2)
    steps = Steps(browser, dlui.url, "")
    steps.page.click(f".queue-tab[data-proxy='{link['proxy']}']")
    steps.page.click(f".job[data-id='{job}'] .job-open")
    steps.settles(THERE, FADED_IN)
    late = sent() > COMING - 60  # (its window took so long that nearly all had come)
    of_page = math.inf if late else work(steps.busy, sent(), COMING - 10)
    while (said := dlui.ask(f"/api/jobs/{job}")[0])["status"] != "completed":
        time.sleep(0.2)
    assert said["listing"]["done"] == FILES, said["listing"]
    steps.over()
    dlui.ask(f"/api/jobs/{job}", method="DELETE")
    return of_dlui, of_page


def test_the_last_files_of_thousands(
    browser: Any, dlui: DlUi, library: Library, costs: Costs
) -> None:
    """A gallery's last few hundred files, by gallery-dl, half of them with its file picker open:
    each takes no more of either than if they were all there were."""
    folder, chance = f"generic/{FAKE_HOST}/gallery.html", random.Random(2)
    names = [f"{folder}/{n + 1:05d}_{n:05d}.jpg" for n in range(FILES)]
    for name in names[:-COMING]:
        library.add(name, len(PICTURE), chance.getrandbits(64))
    named = {"enabled": True, "filename": "{num:>05}_{filename}.{extension}"}
    (dlui.config / "gallery-dl").mkdir(exist_ok=True)
    (dlui.config / "gallery-dl" / "config.json").write_text(
        json.dumps({"extractor": {"generic": named}})
    )
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()

    def goes() -> list[Cost]:
        site.sent = 0
        for name in names[-COMING:]:
            (library.downloads / name).unlink(missing_ok=True)
        link = {"url": f"http://{FAKE_HOST}/gallery.html", "tool": "gallerydl", "proxy": "gallery"}
        of_dlui, of_page = last_files(browser, dlui, link, lambda: site.sent)
        return [
            Cost("A hundred files more: dl-ui's work", of_dlui, 5, "s"),
            Cost("A hundred files more: the page's work", of_page, 2, "s"),
        ]

    with Socks5Proxy(ports={80: site.server_port}) as proxy:
        dlui.ask("/api/proxies", {"name": "Gallery", "url": proxy.url()})
        costs.check(goes)
    site.shutdown()
    shutil.rmtree(library.downloads / folder)


@pytest.mark.skipif(not shutil.which("cyberdrop-dl"), reason="no cyberdrop-dl here")
def test_the_last_files_shared_of_thousands(
    browser: Any, dlui: DlUi, library: Library, costs: Costs
) -> None:
    """A share's last few hundred files, listed by cyberdrop-dl and each downloaded by curl, half
    of them with its file picker open: each takes no more of either than if they were all there
    were."""
    names, chance = [f"{n:05d}.jpg" for n in range(FILES)], random.Random(3)
    for name in names[:-COMING]:
        library.add(f"{HOST}/Big/{name}", len(PICTURE), chance.getrandbits(64))
    plugins = dlui.config / "cyberdrop-dl" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "shares.py").write_text(CRAWLER)

    def goes() -> list[Cost]:
        for name in names[-COMING:]:
            (library.downloads / HOST / "Big" / name).unlink(missing_ok=True)
        link = {"url": f"http://{HOST}/s/Big", "tool": "cyberdl", "proxy": "shares"}
        of_dlui, of_page = last_files(browser, dlui, link, lambda: len(site.fetched()))
        site.requests.clear()
        return [
            Cost("A hundred files shared more: dl-ui's work", of_dlui, 5, "s"),
            Cost("A hundred files shared more: the page's work", of_page, 2, "s"),
        ]

    with Shares() as site:
        site.shares["Big"] = dict.fromkeys(names, len(PICTURE))
        with Socks5Proxy(hosts=(HOST,), ports={80: site.port}) as proxy:
            dlui.ask("/api/proxies", {"name": "Shares", "url": proxy.url()})
            costs.check(goes)
    shutil.rmtree(library.downloads / HOST)
