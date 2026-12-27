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

from tests.perf.conftest import Cost, Costs, DlUi, Library
from tests.perf.test_page import THERE, Steps
from tests.support.servers import FAKE_HOST, Socks5Proxy
from tests.web.conftest import FADED_IN

FILES, COMING = 20_000, 400  # a gallery's, all but so many there already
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
        job = dlui.ask("/api/jobs", link)[0][0]["id"]

        def work(of: Callable[[], float], start: int, end: int) -> float:
            """The seconds of a core that a hundred files take, from one that comes to another: the
            median of three parts (in one of them, dl-ui may find the folder's other files)."""
            marks = []
            for count in (start, (2 * start + end) // 3, (start + 2 * end) // 3, end):
                while site.sent < count:
                    assert not (said := dlui.ask(f"/api/jobs/{job}")[0])["error"], said["error"]
                    time.sleep(0.1)
                marks.append((site.sent, of()))
            return statistics.median(  # (none came: it was so slow that they all had by then)
                100 * (after - before) / (last - first) if last > first else math.inf
                for (first, before), (last, after) in itertools.pairwise(marks)
            )

        of_dlui = work(dlui.cpu, 30, COMING // 2)
        steps = Steps(browser, dlui.url, "")
        steps.page.click(".queue-tab[data-proxy='gallery']")
        steps.page.click(f".job[data-id='{job}'] .job-open")
        steps.settles(THERE, FADED_IN)
        late = site.sent > COMING - 60  # (its window took so long that nearly all had come)
        of_page = math.inf if late else work(steps.busy, site.sent, COMING - 10)
        while (said := dlui.ask(f"/api/jobs/{job}")[0])["status"] != "completed":
            time.sleep(0.2)
        assert said["listing"]["done"] == FILES
        steps.over()
        dlui.ask(f"/api/jobs/{job}", method="DELETE")
        return [
            Cost("A hundred files more: dl-ui's work", of_dlui, 2, "s"),
            Cost("A hundred files more: the page's work", of_page, 2, "s"),
        ]

    with Socks5Proxy(ports={80: site.server_port}) as proxy:
        dlui.ask("/api/proxies", {"name": "Gallery", "url": proxy.url()})
        costs.check(goes)
    site.shutdown()
    shutil.rmtree(library.downloads / folder)
