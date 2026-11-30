"""Regenerate the README screenshots in docs/screenshots/.

Runs dl-ui against the local test servers (no network access needed): a few
finished downloads are seeded into the history, and two live downloads run
through a local SOCKS5 proxy. The UI is then captured in headless Chrome.

    uv run --with playwright python scripts/screenshots.py

Uses the installed Google Chrome by default; to use Playwright's Chromium
instead, run ``playwright install chromium`` and set
``DLUI_SCREENSHOT_CHANNEL=chromium``.
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
from playwright.sync_api import Page, sync_playwright  # noqa: E402

from dlui.app import create_app  # noqa: E402
from dlui.config import Settings  # noqa: E402
from dlui.db import Database  # noqa: E402
from dlui.store import Job, Store  # noqa: E402
from tests.support.servers import FileServer, Socks5Proxy  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
PASSWORD = "demo-password"
HOSTS = ("media.example.org", "releases.example.org", "ip.example.org")


def ago(minutes: float) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def history() -> list[Job]:
    """Finished downloads shown in the queue (illustrative)."""
    return [
        Job(
            id="a1b2c3d4e5",
            url="https://www.youtube.com/watch?v=eRsGyueVLvQ",
            requested_tool="auto",
            tool="ytdlp",
            status="completed",
            title="Sintel (2010) · Open Movie",
            progress=100.0,
            stats={"bytes_total": 1_311_528_000},
            files=["youtube/Blender Studio/Sintel (2010) · Open Movie [eRsGyueVLvQ].mp4"],
            file_count=1,
            attempts=1,
            created_at=ago(9),
            finished_at=ago(6),
        ),
        Job(
            id="b2c3d4e5f6",
            url="https://www.instagram.com/p/C9xYz12AbCd/",
            requested_tool="auto",
            tool="gallerydl",
            status="failed",
            error="HttpError: '429 Too Many Requests' for 'https://www.instagram.com/api/v1/media/…'",
            exit_code=4,
            attempts=1,
            created_at=ago(14),
            finished_at=ago(13),
        ),
        Job(
            id="c3d4e5f6a7",
            url="https://www.flickr.com/photos/nasa2explore/albums/72157719264386711",
            requested_tool="auto",
            tool="gallerydl",
            proxy_id="vps-frankfurt",
            status="completed",
            title="flickr/NASA Johnson",
            progress=100.0,
            stats={"files_done": 48, "files_skipped": 0},
            files=["flickr/NASA Johnson/53642315011_1f0c0b2d4a_o.jpg"],
            file_count=48,
            attempts=1,
            created_at=ago(31),
            finished_at=ago(27),
        ),
        Job(
            id="d4e5f6a7b8",
            url="https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/debian-13.2.0-amd64-netinst.iso",
            requested_tool="auto",
            tool="curl",
            status="completed",
            title="debian-13.2.0-amd64-netinst.iso",
            progress=100.0,
            stats={"bytes_total": 790_626_304},
            files=["cdimage.debian.org/debian-13.2.0-amd64-netinst.iso"],
            file_count=1,
            attempts=1,
            created_at=ago(52),
            finished_at=ago(44),
        ),
    ]


async def seed(settings: Settings, proxy_port: int) -> None:
    db = Database(settings.db_path)
    await db.connect()
    store = Store(db)
    await store.add_proxy("Home SSH", f"socks5h://127.0.0.1:{proxy_port}")
    await store.add_proxy("VPS (Frankfurt)", "socks5h://alice:secret@vps.example.net:1080")
    await store.set_setting("default_proxy", "home-ssh")
    for job in history():
        await store.add_job(job)
    await db.close()


def free_socket() -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


def proxy_on_1080() -> Socks5Proxy:
    """A local SOCKS5 proxy, on port 1080 when available (as a real one would be)."""
    try:
        return Socks5Proxy(port=1080, hosts=HOSTS)
    except OSError:
        return Socks5Proxy(hosts=HOSTS)


def wait_for(predicate, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met in time")
        time.sleep(0.25)


def sign_in(page: Page, base: str) -> None:
    page.goto(base)
    page.fill("#login-user", "admin")
    page.fill("#login-pass", PASSWORD)
    page.click("#login-btn")
    page.wait_for_selector("#conn.ok")


def main() -> None:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ.pop(name, None)
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dlui-screenshots-"))

    with FileServer() as files, proxy_on_1080() as proxy:
        settings = Settings(
            config_dir=tmp / "config",
            download_dir=tmp / "downloads",
            password=PASSWORD,
            max_concurrent=2,
            min_free_gb=0,
            proxy_test_url=files.url("/ip", host="ip.example.org"),
        )
        settings.ensure_dirs()
        asyncio.run(seed(settings, proxy.port))

        sock = free_socket()
        server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="warning"))
        threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
        wait_for(lambda: server.started)
        base = f"http://127.0.0.1:{sock.getsockname()[1]}/"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel=os.environ.get("DLUI_SCREENSHOT_CHANNEL", "chrome")
            )
            desktop = browser.new_context(
                viewport={"width": 1280, "height": 800}, device_scale_factor=2
            )
            page = desktop.new_page()
            sign_in(page, base)

            # Live downloads through the "Home SSH" profile, plus one waiting in line.
            def queue(body: dict) -> None:
                page.request.post(f"{base}api/jobs", data=body).json()

            video = files.url(
                "/files/Big%20Buck%20Bunny.mp4?size=276000000&rate=9500000", host=HOSTS[0]
            )
            image = files.url(
                "/files/alpine-standard-3.24.4-x86_64.iso?size=231000000&rate=7800000",
                host=HOSTS[1],
            )
            queue({"url": video, "tool": "ytdlp", "options": {"embed": False}})
            queue({"url": image})
            queue({"url": "https://vimeo.com/76979871", "proxy": "direct"})
            page.request.post(f"{base}api/auth/tokens", data={"name": "iOS Shortcut"})

            page.locator("#urls").press_sequentially(" ")  # focus the box like a user would
            page.fill(
                "#urls",
                "https://www.youtube.com/watch?v=YE7VzlLtp-4\n"
                "https://www.flickr.com/photos/nasa2explore/albums/72157719264386711\n"
                "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/debian-13.2.0-amd64-netinst.iso",
            )
            page.dispatch_event("#urls", "input")
            page.wait_for_selector(".tool-group[data-tool='curl']")

            def progress() -> list[float]:
                jobs = page.request.get(f"{base}api/jobs").json()
                return [j["progress"] or 0 for j in jobs if j["status"] == "running"]

            wait_for(lambda: len(progress()) == 2 and min(progress()) > 30)
            page.evaluate("document.activeElement.blur()")
            page.screenshot(path=OUT / "overview.png")

            page.set_viewport_size({"width": 1280, "height": 1300})
            page.click("[data-bs-target='#settings-modal']")
            page.wait_for_selector("#settings-modal.show")
            page.click("[data-id='home-ssh'] [data-act='test']")
            page.wait_for_selector("[data-id='home-ssh'] [data-result] .text-success")
            page.evaluate("document.activeElement.blur()")
            page.mouse.move(1, 1)  # no hover highlight on the clicked button
            page.wait_for_timeout(400)
            page.locator("#settings-modal .modal-content").screenshot(path=OUT / "settings.png")

            phone = browser.new_context(
                viewport={"width": 390, "height": 844}, device_scale_factor=3, is_mobile=True
            )
            phone.add_init_script("localStorage.setItem('dlui.theme', JSON.stringify('dark'))")
            mobile = phone.new_page()
            sign_in(mobile, base)
            mobile.wait_for_timeout(1500)
            mobile.screenshot(path=OUT / "mobile.png")
            browser.close()
        server.should_exit = True

    for name in ("overview.png", "settings.png", "mobile.png"):
        print(OUT / name)


if __name__ == "__main__":
    main()
