"""Regenerate the screenshots (docs/screenshots/, of docs/SCREENSHOTS.md and the README) and the
touch icon.

Runs dl-ui against the local test servers (no network access needed): a few
finished downloads are seeded into the history, and two live downloads (a
video and an open directory) run through a local SOCKS5 proxy. The UI is then
captured in headless Chrome, each window twice: on a desktop (light), and on a
phone (dark; ``-phone``), for whoever reads the page on one. The running tasks
window shows the live downloads as they are, and the other kinds of work staged
beside them (each as dl-ui words it): they'd need the sites themselves. So would
the file hosts, which are made up, as are their captcha and their page: the
tests' stand-in for dl-ui's browser shows them.

    uv run --with playwright python scripts/screenshots.py [overview tasks ...]

(all of them, or those named, by ``LIVE`` and ``SHOTS`` below).
Uses the installed Google Chrome by default; to use Playwright's Chromium
instead, run ``playwright install chromium`` and set
``DLUI_SCREENSHOT_CHANNEL=chromium``.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import io
import json
import math
import os
import platform
import queue
import random
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFilter  # noqa: E402
from playwright.sync_api import Browser, Page, sync_playwright  # noqa: E402

from dlui.app import create_app  # noqa: E402
from dlui.config import Settings  # noqa: E402
from dlui.db import Database  # noqa: E402
from dlui.downloaders import Item  # noqa: E402
from dlui.filehosts import browser as the_browser  # noqa: E402
from dlui.filehosts.hosts import PLUGINS  # noqa: E402
from dlui.media.previews import preview_id, starts  # noqa: E402
from dlui.media.thumbs import thumb_id  # noqa: E402
from dlui.proxies import ProxyProfile  # noqa: E402
from dlui.queue import liveness  # noqa: E402
from dlui.queue.dupes import folder as dupes_folder  # noqa: E402
from dlui.queue.tasks import CLIPS, FILES, FOLDER, HASHING, PICTURES, SIZES, TITLE, Task  # noqa: E402
from dlui.store import Job, Store  # noqa: E402
from tests.support import listings  # noqa: E402
from tests.support.browser import Shown, StandIn, Visit  # noqa: E402
from tests.support.servers import PROXY_ENV, FileServer, Socks5Proxy, serve_app  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
WEB = ROOT / "src" / "dlui" / "web"
PASSWORD = "demo-password"
HOSTS = ("media.example.net", "archive.example.org", "ip.example.org")
# What each proxy profile's check finds, by its proxy's host (None: Direct's): made up, as they'd
# need the Internet
EXITS = {
    None: ("198.51.100.24", "Amsterdam, Netherlands", "NL", "Example Fiber", 0.021),
    "127.0.0.1": ("203.0.113.7", "Lisbon, Portugal", "PT", "Example Telecom", 0.048),
    "vps.example.net": ("192.0.2.80", "Frankfurt am Main, Germany", "DE", "Example Hosting", 0.036),
}

# An open directory of the Apollo 11 mission's photos, downloading live: the file server's tree
# for this run, listed as nginx lists a folder, its files sent at 9 MB/s (illustrative sizes: each
# takes some seconds, so that how far into its file a download is shows).
APOLLO = "/od/nginx+rate9000000/nasa/apollo-11/"
APOLLO_TREE = {
    "nasa/": {
        "apollo-11/": {
            f"AS11-40-{5850 + n}.jpg": 28_200_000 + (n * 2_674_000) % 20_000_000 for n in range(36)
        }
    }
}


def finished(minutes_ago: float, url: str, tool: str, **fields) -> Job:
    """A finished download for the history shown in the queue (illustrative)."""
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
    fields = {
        "status": "completed",
        "attempts": 1,
        "created_at": stamp,
        "finished_at": stamp,
        **fields,
    }
    if fields["status"] == "completed":
        fields = {"progress": 100.0, "file_count": 1, **fields}
    job_id = f"{int(minutes_ago):02d}{tool}"[:10]
    return Job(job_id, url, "auto", tool, **fields)


# Finished: as few as leave the queue about as tall as the form beside it, in the overview.
HISTORY = [
    finished(
        8,
        "https://mega.nz/folder/q3RzWYpA#tH6nKd0sXu2LbE9vCfJ4Mw",
        "megatools",
        title="Field recordings",
        proxy_id="home-ssh",
        file_count=48,
        stats={"saved": 2_310_000_000},
    ),
]

# File hosts, made up: what their links are like; and a file of one's, whose captcha is to be solved
FILE_HOSTS = {
    "Attic": r"^https?://attic\.example/f/(?<id>\w+)(/(?<name>[^/?#]+))?$",
    "Crate": r"^https?://crate\.example/(?<id>\w+)$",
}
HOSTED = "https://attic.example/f/3vR7pYcN/aurora-timelapse-4k.mp4"


# A channel added paused, with its videos listed and partly chosen, looking for new ones every
# day (illustrative).
CHANNEL = finished(
    3,
    "https://www.youtube.com/@BlenderStudio/videos",
    "ytdlp",
    status="paused",
    title="Blender Studio - Videos",
    finished_at=None,
    proxy_id="vps-fra",
    refresh_hours=24,
)
VIDEOS = [  # title, seconds, date, chosen, downloaded
    ("Charge - Blender Open Movie", 233, "2022-06-21", True, False),
    ("Sprite Fright - Blender Open Movie", 629, "2021-10-29", True, True),
    ("Coffee Run - Blender Open Movie", 184, "2020-05-29", True, True),
    ("Spring - Blender Open Movie", 464, "2019-04-04", True, True),
    ("Agent 327: Operation Barbershop", 231, "2017-05-15", False, False),
    ("Cosmos Laundromat - First Cycle", 730, "2015-08-10", True, False),
    ("Glass Half - Blender Animated Cartoon", 192, "2015-12-01", False, False),
    ("Tears of Steel - Blender Open Movie", 734, "2012-09-26", True, False),
    ("Sintel - Third Open Movie by Blender Foundation", 888, "2010-09-27", True, True),
    (
        "Big Buck Bunny 60fps 4K - Official Blender Foundation Short Film",
        634,
        "2014-11-10",
        True,
        False,
    ),
]

# A photo album added paused: pictures and a few timelapse videos, some downloaded (illustrative).
ALBUM = finished(
    1,
    "https://www.flickr.com/photos/skyline-nights/albums/72177720324412345",
    "gallerydl",
    status="paused",
    title="Northern Lights",
    finished_at=None,
    proxy_id="home-ssh",
)
ALBUM_DIR = "flickr/skyline-nights/Northern Lights"  # where gallery-dl saves it, in the downloads
PHOTOS = 15
ON_DISK = 9  # the first ones, in the downloads folder
CLIPS_OF = {5: (24, 5), 10: (72, 3), 14: (48, 1)}  # timelapse videos: seconds, clips cut so far
# One of the album's pictures, kept elsewhere too, bigger and named otherwise (its copies window)
COPIED = 7
COPIES = {  # where, how big (pixels, bytes), and when
    "deviantart/skyline-nights/aurora-over-the-ridge.jpg": ((1920, 1280), 2_870_000, "2026-11-14"),
}
EXACT = f"Backups/phone/IMG_{4021 + COPIED * 3}.jpg"  # and the same bytes as it: an exact copy
# A link just added, its title being found (the running tasks: removed before the queue's shots)
VIMEO = finished(
    0,
    "https://vimeo.com/channels/staffpicks/1084537",
    "ytdlp",
    status="paused",
    finished_at=None,
    proxy_id="vps-fra",
)


@functools.cache
def night_sky(n: int, by: int = 1) -> Image.Image:
    """An original picture of a night sky for the album, different for each ``n``: 360 by 240, or
    ``by`` times as big, as sharp."""
    rng = random.Random(n)
    w, h = 360, 240
    top, bottom = rng.choice(SKIES)
    sky = Image.new("RGB", (w * by, h * by))
    draw = ImageDraw.Draw(sky)
    for y in range(h * by):
        draw.line(
            [(0, y), (w * by, y)],
            tuple(round(a + (b - a) * y / h / by) for a, b in zip(top, bottom, strict=True)),
        )
    for _ in range(160):
        x, y, light = rng.randrange(w), rng.randrange(h * 3 // 4), rng.randint(150, 255)
        draw.ellipse([x * by, y * by, x * by + by // 2, y * by + by // 2], (light, light, light))
    glow = Image.new("RGBA", sky.size)
    shine = ImageDraw.Draw(glow)
    if n % 3:  # an aurora
        phase, color = (
            rng.uniform(0, 6),
            rng.choice(((60, 255, 160), (120, 200, 255), (200, 120, 255))),
        )
        for x in range(0, w, 3):
            y = h * 0.35 + 25 * math.sin(x / 45 + phase)
            shine.line([(x * by, (y - 45) * by), (x * by, (y + 10) * by)], (*color, 70), 3 * by)
    else:  # the moon
        x, y = rng.randrange(60, w - 60), rng.randrange(30, 80)
        shine.ellipse([v * by for v in (x - 16, y - 16, x + 16, y + 16)], (250, 245, 225, 255))
    glow = glow.filter(ImageFilter.GaussianBlur(6 * by))
    sky.paste(glow, mask=glow)
    hills = [(x * by, (h * 0.78 + 14 * math.sin(x / 50 + n)) * by) for x in range(0, w + 5, 5)]
    draw.polygon([(0, h * by), *hills, (w * by, h * by)], (8, 12, 24))
    return sky


def timelapse(n: int, seconds: int, path: Path) -> None:
    """A video of such a sky, going by."""
    night_sky(n, 4).save(still := path.with_suffix(".png"))
    going = f"crop=1080:720:x='(iw-ow)*t/{seconds}':y=(ih-oh)/2,format=yuv420p"
    film(["-loop", "1", "-framerate", "24", "-t", str(seconds), "-i", still, "-vf", going, path])
    still.unlink()


def film(args: list[str | Path]) -> None:
    made = ["ffmpeg", "-loglevel", "error", "-y", *args[:-1], "-movflags", "+faststart", args[-1]]
    subprocess.run(made, check=True)


SKIES = [((8, 16, 48), (38, 62, 120)), ((14, 10, 40), (72, 46, 110)), ((4, 22, 40), (24, 86, 112))]


async def seed(settings: Settings, proxy_port: int) -> None:
    db = Database(settings.db_path)
    await db.connect()
    store = Store(db)
    url = f"socks5h://127.0.0.1:{proxy_port}"
    await store.add_proxy(ProxyProfile("", "Home SSH", url, "teal", "house-door"))
    vps = "socks5h://alice:secret@vps.example.net:1080"
    await store.add_proxy(ProxyProfile("", "VPS FRA", vps, "violet", "cloud"))
    await store.set_setting("default_proxy", "home-ssh")
    await store.set_setting("speed_limit", str(20 << 20))  # 20 MB/s for each download
    await store.set_setting("profile_max_active", json.dumps({"vps-fra": 1}))
    for job in HISTORY:
        job.files = [str(settings.download_dir / "mega" / job.title / "1.flac")]
        await store.add_job(job)
    videos = [  # about 4 Mbit/s in 1080p
        Item(
            f"v{n}",
            title,
            length * 537_000,
            length,
            date,
            data={},
            idx=n,
            selected=chosen,
            done=done,
        )
        for n, (title, length, date, chosen, done) in enumerate(VIDEOS)
    ]
    photos = []
    # The album's first files on disk too, where gallery-dl saved them, for the downloads folder:
    # its pictures bigger, and each file as big as it is (zeros past its end, which browsers and
    # FFmpeg read past).
    album = settings.download_dir / ALBUM_DIR
    album.mkdir(parents=True, exist_ok=True)
    for n in range(PHOTOS):
        thumb = f"https://live.staticflickr.com/65535/541990{n:02d}_b.jpg"
        name, size = f"IMG_{4021 + n * 3}.jpg", 3_100_000 + (n * 937_000) % 5_000_000
        seconds, url, cut = None, None, 0
        if n in CLIPS_OF:  # a video, some of whose clips are cut already (a dot for each)
            seconds, cut = CLIPS_OF[n]
            name, size = f"VID_{4021 + n * 3}.mp4", seconds * 1_000_000
            url = f"https://live.staticflickr.com/video/541990{n:02d}/orig.mp4"
        date = f"2026-10-{1 + n // 3:02d}T2{n % 4}:1{n % 6}:00"
        chosen, done = n not in (6, 9, 11), n < 4
        gone = "404 Not Found" if n == 9 else None  # deleted from the album
        failed = "Read timed out" if n == 12 else None  # tried again by itself
        key = f"{ALBUM_DIR}/{name[:-4]}"  # as gallery-dl's: where it's saved, but its extension
        item = Item(key, name, size, seconds, date, url, thumb, None, n, chosen, done, gone, failed)
        photos.append(item)
        if n < ON_DISK:
            path = album / name
            if seconds:
                timelapse(n, seconds, path)
            else:
                night_sky(n, 3).save(path, quality=90)
            stamp = datetime.fromisoformat(f"{date}+00:00").timestamp()
        # The pictures are kept as if fetched already, and so are the clips cut so far.
        kept = settings.cache_dir / ALBUM.id / "thumbs" / f"{thumb_id(thumb)}.webp"
        kept.parent.mkdir(parents=True, exist_ok=True)
        night_sky(n, 3).save(kept, "WEBP", quality=85)
        clips = settings.cache_dir / ALBUM.id / "previews"
        clips.mkdir(exist_ok=True)
        for clip, at in enumerate(starts(seconds)[:cut] if seconds else ()):
            made = clips / f"{preview_id(item)}-{clip}.mp4"
            if n < ON_DISK:  # (what's on disk of it, so that they're found alike)
                film(["-ss", str(at), "-t", "2", "-i", path, made])
            else:
                made.touch()
        if n < ON_DISK:  # (as big as it is)
            os.truncate(path, size)
            os.utime(path, (stamp, stamp))
    for path, (pixels, size, date) in COPIES.items():  # (as other sites, or a hand, saved it)
        (copy := settings.download_dir / path).parent.mkdir(parents=True, exist_ok=True)
        night_sky(COPIED, 4).resize(pixels, Image.Resampling.LANCZOS).save(copy, quality=90)
        os.truncate(copy, size)  # (as big as such a photo is: zeros past its end)
        stamp = datetime.fromisoformat(f"{date}T21:30:00+00:00").timestamp()
        os.utime(copy, (stamp, stamp))
    (exact := settings.download_dir / EXACT).parent.mkdir(parents=True, exist_ok=True)
    exact.write_bytes((album / f"IMG_{4021 + COPIED * 3}.jpg").read_bytes())
    stamp = datetime.fromisoformat("2026-12-20T09:12:00+00:00").timestamp()
    os.utime(exact, (stamp, stamp))
    await store.add_job(VIMEO)
    listed = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    for job, items in ((CHANNEL, videos), (ALBUM, photos)):
        await store.add_job(job)
        await store.save_items(job.id, items)
        if job is CHANNEL:
            await on_no_disk(db, job.id)
        counts = await store.item_counts(job.id)
        listing = {"state": "ready", **counts, "looked_up": True, "listed_at": listed}
        await store.set_listing(job.id, listing)
    await db.close()


async def on_no_disk(db: Database, job_id: str) -> None:
    """A job's downloaded files that aren't on disk here (illustrative): as if their tool moved
    them away (``moved``), never looked for, else dl-ui would find them deleted."""
    await db.execute("UPDATE items SET moved = 1 WHERE job_id = ? AND done", (job_id,))


def local_proxy() -> Socks5Proxy:
    """A SOCKS5 proxy on port 1080 when available, as a real one would be."""
    try:
        return Socks5Proxy(port=1080, hosts=HOSTS)
    except OSError:
        return Socks5Proxy(hosts=HOSTS)


def moving(page: Page, timeout: float = 30.0) -> None:
    """Once each running download's card shows its speed: an open directory's goes to nothing
    as each of its files starts (curl's meter, anew), for a moment. (Looked at from here: the
    phones' pages keep their policy, which turns down Playwright's own waits.)"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        said = page.locator("#jobs .job.status-running .foot").all_inner_texts()
        if said and all("/s" in each for each in said):
            return
        page.wait_for_timeout(50)
    raise TimeoutError("the running downloads' speeds never all showed")


def wait_for(predicate, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met in time")
        time.sleep(0.25)


def open_tab(page: Page, profile: str) -> None:
    """A profile's downloads, in the queue (the default's, "Home SSH", are open at first)."""
    page.click(f".queue-tab[data-proxy='{profile}']")
    page.wait_for_selector(f".queue-tab[data-proxy='{profile}'][aria-selected='true']")


def sign_in(page: Page, base: str) -> None:
    page.goto(base)
    page.fill("#login-user", "admin")
    page.fill("#login-pass", PASSWORD)
    page.click("#login-btn")
    page.wait_for_selector("#conn.ok")
    page.mouse.move(0, 0)  # away from where the button was, so nothing shows a hover


def downloading(page: Page, job_id: str, key: str, done: int, size: int) -> None:
    """Show a paused job as if it were downloading the file ``key`` (in the page only)."""
    page.evaluate(
        """async ([id, key, done, size]) => {
          const { state, emit } = await import("./js/state.js");
          const job = state.jobs.get(id), prev = structuredClone(job);
          job.status = "running";
          job.stats = { ...job.stats, downloading: [key], file_bytes: done, file_size: size };
          emit("job", { job, prev });
        }""",
        [job_id, key, done, size],
    )


def staged(manager) -> list[str]:
    """Work of every kind but downloads among the running tasks, as dl-ui words it, beside the
    live downloads (in the server alone: its jobs', and the download folder's), begun a moment
    ago (again, as it's staged again): each one's id, to take it away again."""
    now, ids = time.time(), []

    def task(job_id: str, kind: str, what: str, ago: float | None) -> None:
        shown = Task(f"staged-{len(ids)}", job_id, kind, what, lambda: None)
        shown.began = None if ago is None else now - ago
        manager.tasks.under_way[shown.id] = shown
        ids.append(shown.id)

    task(VIMEO.id, TITLE, "", 3)
    task(CHANNEL.id, FILES, "38 found", 12)
    task(CHANNEL.id, SIZES, "11–20 of 40", 2)
    manager.tasks.waiting[CHANNEL.id, SIZES] = lambda: 2
    for name, ago in (("IMG_4045.jpg", 1), ("IMG_4048.jpg", 0.5), ("IMG_4054.jpg", None)):
        task(ALBUM.id, PICTURES, name, ago)
    task(ALBUM.id, CLIPS, "VID_4051.mp4 · clip 2", 4)
    task(ALBUM.id, HASHING, "VID_4036.mp4 · clip 4", 0.2)
    manager.tasks.waiting[ALBUM.id, HASHING] = lambda: 6
    task(FOLDER, HASHING, "aurora-over-the-ridge.jpg", 1)
    manager.tasks.waiting[FOLDER, HASHING] = lambda: 3
    return ids


def unstaged(manager, ids: list[str]) -> None:
    for task_id in ids:
        manager.tasks.under_way.pop(task_id, None)
    for key in ((CHANNEL.id, SIZES), (ALBUM.id, HASHING), (FOLDER, HASHING)):
        manager.tasks.waiting.pop(key, None)


def captcha(browser: Browser) -> dict[str, object]:
    """A captcha, as dl-ui's browser has it of a host's page: six skies, two of them with a moon,
    one picked already."""
    skies = []
    for n in (1, 3, 5, 7, 24, 8):  # (each third has a moon: night_sky)
        night_sky(n).crop((60, 0, 300, 200)).save(sky := io.BytesIO(), "PNG")
        picked = ' class="picked"' if n == 3 else ""
        skies.append(
            f"<img{picked} src='data:image/png;base64,{base64.b64encode(sky.getvalue()).decode()}'>"
        )
    page = browser.new_page(viewport={"width": 320, "height": 330}, device_scale_factor=3)
    page.set_content(
        """<style>
          body { margin: 0; padding: 16px; font: 600 16px Inter, system-ui, sans-serif;
            color: #1f2937; background: #fff; }
          p { margin: 0 0 12px; text-align: center; }
          div { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
          img { width: 100%; border-radius: 8px; box-sizing: border-box; }
          .picked { outline: 4px solid #7c3aed; outline-offset: -1px; }
          button { width: 100%; margin-top: 14px; padding: 11px; border: 0; border-radius: 8px;
            font: inherit; color: #fff; background: #7c3aed; }
        </style>
        <p>Tap every sky with a moon</p><div>"""
        + "".join(skies)
        + "</div><button>Continue</button>"
    )
    height = (
        math.ceil(page.evaluate("document.querySelector('button').getBoundingClientRect().bottom"))
        + 16
    )
    look = page.screenshot(clip={"x": 0, "y": 0, "width": 320, "height": height})
    page.close()
    return {"picture": base64.b64encode(look).decode(), "width": 320, "height": height}


def touch_icon(browser: Browser) -> None:
    """A 180 px PNG of the icon, full-bleed (iOS rounds the corners itself)."""
    svg = (WEB / "icon.svg").read_text().replace('rx="16"', 'rx="0"')
    page = browser.new_page(viewport={"width": 180, "height": 180})
    page.set_content(f"<body style='margin:0'><div style='width:180px;height:180px'>{svg}</div>")
    page.screenshot(path=WEB / "icon-180.png", omit_background=True)


class Running:
    """dl-ui as it runs for the pictures: its queue, and its file host's browser."""

    def __init__(self) -> None:
        self.manager: Any = None
        self.staged: list[str] = []  # the tasks made up for their window
        self.captcha: dict[str, object] = {}
        self.host = Image.new("RGB", (1, 1))  # the browser's screen, at the host's page
        self.visit: Any = None  # the browser, at HOSTED (a Visit)
        self.over = threading.Event()  # (all are taken: the browser may go)

    def browse(self, visit: Visit) -> None:
        """The browser: it asks for the captcha, and shows its screen to whoever watches, till all
        the pictures are taken."""
        self.visit = visit
        self.asks_captcha()
        while not self.over.is_set():
            with contextlib.suppress(queue.Empty):
                self.shows(visit.screen(timeout=0.5))

    def asks_captcha(self) -> None:
        self.visit.say("captcha", seconds=118, **self.captcha)

    def shows(self, screen: Shown) -> None:
        """Its screen, as long as a page watches it: all of it, then a part again and again (the
        countdown's), as one that changes there comes."""
        whole = (0, 0, *self.host.size)
        while screen.raw(frame(self.host, whole, MOUSE)):
            whole = (512, 384, 64, 64)
            time.sleep(1 / 30)


def frame(screen: Image.Image, part: tuple[int, int, int, int], mouse: tuple[int, int]) -> bytes:
    """A frame of a browser's screen, as its container sends it (docs/BROWSER.md, *Its screen*):
    ``part`` of it (where it is, and how big), and where the mouse is."""
    x, y, width, height = part
    pixels = screen.crop((x, y, x + width, y + height)).convert("RGBA").tobytes("raw", "BGRA")
    said = struct.pack("<HHHHBH", *screen.size, *mouse, False, 1)
    said += struct.pack("<HHHH", *part) + pixels
    return b"F" + struct.pack("<I", len(said)) + said


MOUSE = (644, 487)  # where the browser has it: on the button of the host's page, below


def host_page(browser: Browser) -> Image.Image:
    """The browser's screen: a window at a file host's page, both made up."""
    night_sky(1).save(sky := io.BytesIO(), "PNG")
    page = browser.new_page(viewport={"width": 1280, "height": 720})
    page.set_content(
        f"""<style>
          body {{ margin: 0; font: 15px Inter, system-ui, sans-serif; color: #1f2937; }}
          .bar {{ display: flex; align-items: center; gap: 14px; height: 44px; padding: 0 14px;
            background: #f0f0f4; color: #5b5b66; }}
          .tab {{ padding: 9px 16px; border-radius: 6px; background: #fff; color: #15141a;
            box-shadow: 0 0 3px rgba(0, 0, 0, .3); }}
          .url {{ flex: 1; padding: 7px 14px; border-radius: 6px; background: #fff; }}
          .page {{ display: grid; justify-items: center; align-content: start; gap: 16px;
            height: 596px; padding-top: 36px; background: linear-gradient(#ede9fe, #fff 60%); }}
          h1 {{ margin: 0; font-size: 26px; }} p {{ margin: 0; color: #6b7280; }}
          img {{ width: 300px; border-radius: 12px; }}
          button {{ position: absolute; left: 500px; top: 444px; width: 280px; height: 52px;
            border: 0; border-radius: 10px; color: #fff; background: #7c3aed;
            font: 600 17px Inter, system-ui, sans-serif; }}
          .rest {{ position: absolute; top: 516px; left: 0; width: 100%; text-align: center; }}
        </style>
        <div class="bar"><span class="tab">aurora-timelapse-4k.mp4 - Attic</span></div>
        <div class="bar" style="background: #f9f9fb">&larr; &nbsp; &rarr; &nbsp; &#8635;
          <span class="url">{HOSTED.removeprefix("https://")}</span></div>
        <div class="page"><h1>aurora-timelapse-4k.mp4</h1><p>1.8 GB &middot; MP4 video</p>
          <img src="data:image/png;base64,{base64.b64encode(sky.getvalue()).decode()}"></div>
        <button>Your download starts in 42 s</button>
        <p class="rest">Free downloads: one at a time, at 5 MB/s</p>"""
    )
    look = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
    page.close()
    return look


# --- What's shown -------------------------------------------------------------------------------
# Each opens on a page just loaded: a desktop's, or a phone's.

LINKS = f"""\
https://www.youtube.com/watch?v=YE7VzlLtp-4
https://www.flickr.com/photos/nasa2explore/albums/72157719264386711
ftp://ftp.example.org/pub/notes.txt
https://mega.nz/folder/NkQ2xbZT#Lr8yP3dVwqH5sT0aE7cJ1g
{HOSTED}
https://www.dropbox.com/scl/fo/7kq2m9xw4t1r8zp/h?dl=0
https://photos.app.goo.gl/Qm4tZ8rWc2KpNd7XA
https://crate.example/x4Tn9wLb
For the homelab:
https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/debian-13.2.0-amd64-netinst.iso
https://download.blender.org/release/
ftps://ftp.example.org/pub/releases/
"""  # a link to each tool, one that's in the queue already, a note, and a line with nothing yet


def load(page: Page) -> None:
    """The page anew, with no window open, at "Home SSH" (the tab that's open at first)."""
    page.evaluate("localStorage.removeItem('dlui.queue.tab')")
    page.reload()
    page.wait_for_selector("#conn.ok")


def links(page: Page) -> None:
    page.fill("#urls", LINKS)
    page.dispatch_event("#urls", "input")
    page.wait_for_selector("#detected:has-text('already in the queue')")
    page.evaluate("document.querySelector('#urls').scrollTop = 0")  # from the first


def show_overview(page: Page, phone: bool, dlui: Running) -> None:
    """Links for every tool beside the live downloads; on a phone, the queue."""
    if not phone:
        links(page)
    page.wait_for_selector("#jobs .solve")
    moving(page)


def show_tasks(page: Page, phone: bool, dlui: Running) -> None:
    """The running tasks: the live downloads, and every other kind of work beside them, staged as
    each download is far enough into its file to say so."""
    if not phone:
        page.set_viewport_size({"width": 1280, "height": 2400})  # (all of it)
    page.click("[data-bs-target='#tasks-modal']")
    texts = "#tasks-tree .task-group[data-kind=download] .task-item .task-of"
    title = "#tasks-tree .task-group[data-kind='title']"
    for last in (*[False] * 7, True):  # (else as it is: they're live)
        dlui.staged = staged(dlui.manager)
        page.wait_for_selector(title)
        page.wait_for_timeout(1100)  # (shown as the next look has it, every second)
        said = page.locator(texts).all_inner_texts()
        if last or (len(said) == 2 and all(re.search(r"\b[1-9]\d*%$", each) for each in said)):
            break
        unstaged(dlui.manager, dlui.staged)
        page.wait_for_selector(title, state="detached")
    if phone:
        return
    spare = page.evaluate(  # (the window as tall as what's in it)
        """() => {
          const body = document.querySelector('#tasks-modal .modal-body');
          const tree = document.querySelector('#tasks-tree');
          const pad = parseFloat(getComputedStyle(body).paddingBottom);
          const end = (el) => el.getBoundingClientRect().bottom;
          return end(body) - pad - end(tree);
        }"""
    )
    page.set_viewport_size({"width": 1280, "height": 2400 - math.floor(spare)})


def show_options(page: Page, phone: bool, dlui: Running) -> None:
    """A link's own tool and options, from its cell beside it."""
    links(page)
    page.click("button.link-opts[data-line='0']")
    page.wait_for_selector("#link-sheet[open]")


def show_files(page: Page, phone: bool, dlui: Running) -> None:
    """A channel's videos, as a list, one under way."""
    open_tab(page, "vps-fra")
    page.click(f".job[data-id='{CHANNEL.id}'] .job-open")
    page.wait_for_selector("#files-list input")
    size = VIDEOS[5][1] * 537_000  # Cosmos Laundromat, under way
    downloading(page, CHANNEL.id, "v5", size * 43 // 100, size)
    page.wait_for_selector("#files-list .ring")


def album(page: Page) -> None:
    page.click(f".job[data-id='{ALBUM.id}'] .job-open")
    page.wait_for_selector("#files-list input")
    page.click("#files-modal [data-view='grid']")
    pictures(page)


def pictures(page: Page) -> None:
    """Once all that are on the page are there."""
    page.wait_for_function(
        "(() => { const all = [...document.querySelectorAll('#files-list img')];"
        " return all.length > 0 && all.every((i) => i.complete && i.naturalWidth); })()",
        timeout=60000,
    )


def show_files_grid(page: Page, phone: bool, dlui: Running) -> None:
    """An album's pictures and videos, as a grid, one under way."""
    album(page)
    downloading(page, ALBUM.id, f"{ALBUM_DIR}/IMG_4033", 4_100_000, 6_848_000)
    page.wait_for_selector("#files-list .ring")


def show_file(page: Page, phone: bool, dlui: Running) -> None:
    """One of its pictures, not downloaded yet: what's known of it (its EXIF made up)."""
    said = {"width": 6000, "height": 4000, "taken": "2026-10-05T22:14:00", "camera": "Nikon Z 8"}
    said |= {"lens": "NIKKOR Z 14-24mm f/2.8 S", "aperture": 2.8, "shutter": 6, "iso": 1600}
    page.route("**/about", lambda route: route.fulfill(json=said))
    album(page)
    page.click("#files-list .file-tile:has-text('IMG_4060.jpg') .pic")
    page.wait_for_function("document.querySelector('#about .about-stage img')?.naturalWidth > 0")
    page.wait_for_selector("#about :text('Nikon Z 8')")


def show_explorer(page: Page, phone: bool, dlui: Running) -> None:
    """The downloads folder, at the album's."""
    page.click("#open-downloads")
    page.wait_for_selector("#files-list .file-tile:has-text('IMG_4033.jpg')")
    video = "#files-list .file-tile:has-text('VID_4036.mp4')"
    for made in (f"{video} img", f"{video} [data-dupes]"):  # (in the background)
        page.wait_for_selector(made, timeout=60000)
    pictures(page)


def show_viewer(page: Page, phone: bool, dlui: Running) -> None:
    """One of its pictures."""
    show_explorer(page, phone, dlui)
    page.click("#files-list .file-tile:has-text('IMG_4033.jpg') .pic")
    page.wait_for_selector("#viewer .viewer-stage > img")  # (put there once it's in)


def show_dupes(page: Page, phone: bool, dlui: Running) -> None:
    """All sets of duplicates."""
    page.click("#open-dupes")
    page.wait_for_selector("#files-list .file-tile", timeout=60000)
    page.wait_for_selector("#files-list .bi-hourglass-split", state="detached", timeout=60000)
    pictures(page)


def show_dupes_of(page: Page, phone: bool, dlui: Running) -> None:
    """One picture's: in Flickr's album (not downloaded yet), and elsewhere in the downloads,
    bigger, named otherwise; how alike each is."""
    show_explorer(page, phone, dlui)
    copied = f"IMG_{4021 + COPIED * 3}.jpg"
    asked = json.dumps(f"api/dupes?path={quote(f'{ALBUM_DIR}/{copied}')}")
    exact = f"async () => (await (await fetch({asked})).json()).copies.some((c) => c.exact)"
    for _ in range(600):  # (its checksums made, in the background)
        if page.evaluate(exact):
            break
        page.wait_for_timeout(100)
    else:
        raise RuntimeError(f"{EXACT} was never found the same bytes as {copied}")
    page.click(f"#files-list :is(.file-row, .file-tile):has-text('{copied}') [data-dupes]")
    page.click("#files-modal [data-view='grid']")  # (their pictures, two to a row)
    page.click("#files-cols-menu")
    page.click("#files-modal .files-cols [data-cols='2']")
    page.wait_for_function(
        "document.querySelectorAll('#files-list .file-tile, #files-list .file-row')"
        f".length === {1 + len(COPIES) + 2}"
    )
    pictures(page)
    page.wait_for_timeout(1100)  # (its rings, as they're drawn)


def show_captcha(page: Page, phone: bool, dlui: Running) -> None:
    """A file host's captcha, to be solved."""
    page.click("#jobs .solve")  # (its browser opens, if it isn't yet)
    if dlui.visit:
        dlui.asks_captcha()  # (its time anew)
    page.wait_for_function("document.querySelector('#solve-box img')?.naturalWidth > 0")


def show_inspect(page: Page, phone: bool, dlui: Running) -> None:
    """The host's browser, watched as its page counts down."""
    if not dlui.visit:  # (taken by itself: its browser is yet to open)
        show_captcha(page, phone, dlui)
        load(page)
    dlui.visit.say("captcha", picture=None)
    dlui.visit.say("wait", seconds=42, alone=True)
    page.click("#jobs [data-action='inspect']")
    page.wait_for_function("document.querySelector('#inspect canvas').width > 0")
    page.wait_for_timeout(1500)  # (its frames counted for a second)


async def checked(url: str | None, *_: Any) -> dict[str, Any]:
    """What a proxy profile's check finds (``EXITS``)."""
    ip, place, country, org, seconds = EXITS[url and urlsplit(url).hostname]
    found = {"ip": ip, "place": place, "country_code": country, "org": org}
    return {"ok": True, "seconds": seconds, "error": None, **found}


def show_proxies(page: Page, phone: bool, dlui: Running) -> None:
    """Settings' profiles, each one checked."""
    page.click("[data-bs-target='#settings-modal']")
    page.wait_for_selector("#settings-modal.show")
    page.click("#tab-btn-proxies")
    for profile in ("direct", "home-ssh", "vps-fra"):
        page.wait_for_selector(f"#proxy-list [data-live='{profile}'].up")


def show_settings(page: Page, phone: bool, dlui: Running) -> None:
    page.click("[data-bs-target='#settings-modal']")
    page.wait_for_selector("#settings-modal.show")


@dataclass(frozen=True)
class Shot:
    """A picture, taken on a desktop and on a phone (``<name>-phone``)."""

    name: str
    view: Callable[[Page, bool, Running], None]
    height: int = 1000  # the desktop's
    window: str = ".modal.show .modal-content"  # what's taken of the desktop: a window, or ("") all


LIVE = (Shot("tasks", show_tasks), Shot("overview", show_overview, 800, "main"))
SHOTS = (
    Shot("options", show_options, 800, ""),
    Shot("files", show_files),
    Shot("files-grid", show_files_grid, 1400),
    Shot("file", show_file, 1000, "#about"),
    Shot("explorer", show_explorer, 1000),
    Shot("viewer", show_viewer, 800, ""),
    Shot("dupes", show_dupes, 1000),
    Shot("dupes-of", show_dupes_of, 1400),
    Shot("captcha", show_captcha, 800, ""),
    Shot("inspect", show_inspect, 800, ""),
    Shot("proxies", show_proxies),
    Shot("settings", show_settings),
)


# A window with nothing behind it, so that nothing shows at its round corners
ALONE = """(window) => {
  for (let at = window; at !== document.body; at = at.parentElement)
    for (const other of at.parentElement.children)
      if (other !== at) other.style.visibility = "hidden";
  const none = `html, body, .modal, dialog::backdrop { background: none !important; }
    dialog { border: 1px solid var(--bs-border-color) !important; }`;
  document.head.append(Object.assign(document.createElement("style"), { textContent: none }));
}"""


def take(shot: Shot, pages: dict[str, Page], dlui: Running) -> None:
    if sys.argv[1:] and shot.name not in sys.argv[1:]:
        return
    for kind, page in pages.items():
        if not kind:
            page.set_viewport_size({"width": 1280, "height": shot.height})
        load(page)
        shot.view(page, bool(kind), dlui)
        page.evaluate("document.activeElement.blur()")
        page.mouse.move(1, 1)  # (nothing shows a hover)
        page.wait_for_timeout(500)
        if kind or not shot.window:
            taken = page.screenshot()
        elif shot.window == "main":  # (all of the page, but no empty band under it)
            end = "document.querySelector('main').getBoundingClientRect().bottom"
            clip = {"x": 0, "y": 0, "width": 1280, "height": page.evaluate(end)}
            taken = page.screenshot(clip=clip, full_page=True)
        else:
            window = page.locator(shot.window)
            window.evaluate(ALONE)
            taken = window.screenshot(omit_background=True)
        save(Image.open(io.BytesIO(taken)), f"{shot.name}{kind}")
        unstaged(dlui.manager, dlui.staged)
        dlui.staged = []


def save(picture: Image.Image, name: str) -> None:
    """As WebP: a third of a PNG's size, and nothing of it to be seen."""
    picture.save(path := OUT / f"{name}.webp", quality=90, method=6)
    print(path)


# A phone's, side by side: what a desktop's reader sees of phones
PHONES = ("overview", "files-grid", "options", "captcha")


def side_by_side() -> None:
    some = [Image.open(OUT / f"{name}-phone.webp") for name in PHONES]
    gap, (width, height) = 60, some[0].size
    row = Image.new("RGBA", (len(some) * (width + gap) - gap, height))
    for n, phone in enumerate(some):
        row.paste(phone, (n * (width + gap), 0))
    save(row.resize((2400, round(2400 * height / row.width)), Image.Resampling.LANCZOS), "phones")


def main() -> None:
    for name in [k for k in os.environ if k.lower() in PROXY_ENV]:
        del os.environ[name]
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dlui-screenshots-"))
    listings.TREE = APOLLO_TREE  # (in this run alone: the tests keep theirs)

    dupes_folder.FIRST_WALK = 0  # (the download folder's pictures compared at once: their copies)
    liveness.check_proxy = checked
    with FileServer() as files, local_proxy() as proxy:
        settings = Settings(
            config_dir=tmp / "config",
            cache_dir=tmp / "cache",
            download_dir=tmp / "downloads",
            password=PASSWORD,
            browser_dir=tmp / "browser",
            min_free_gb=0,
            proxy_test_url=files.url("/ip", host="ip.example.org"),
        )
        settings.ensure_dirs()
        settings.browser_dir.mkdir()
        (plugins := settings.config_dir / PLUGINS).mkdir(parents=True)
        for name, links in FILE_HOSTS.items():
            host = {"name": name, "links": links, "pages": ".", "steps": []}
            (plugins / f"{name.lower()}.json").write_text(json.dumps(host))
        the_browser._MACHINES = (platform.machine(),)  # (its image's: Intel's and AMD's alone)
        dlui = Running()
        asyncio.run(seed(settings, proxy.port))

        app = create_app(settings)
        with (
            serve_app(app) as port,
            StandIn(settings.browser_dir, dlui.browse),
            sync_playwright() as pw,
        ):
            channel = os.environ.get("DLUI_SCREENSHOT_CHANNEL", "chrome")
            browser = pw.chromium.launch(channel=channel)
            touch_icon(browser)
            dlui.captcha, dlui.host = captcha(browser), host_page(browser)
            dlui.manager = app.state.services.manager

            # Playwright's waits run code the pages' policy otherwise turns down (eval).
            desktop = browser.new_context(
                viewport={"width": 1280, "height": 800}, device_scale_factor=2, bypass_csp=True
            )
            phone = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=3,
                is_mobile=True,
                has_touch=True,  # (no arrows beside a picture: a swipe)
                bypass_csp=True,
            )
            phone.add_init_script("localStorage.setItem('dlui.theme', JSON.stringify('dark'))")
            where = json.dumps(json.dumps(ALBUM_DIR))  # (Downloads opens at the album's)
            for context, columns in ((desktop, 4), (phone, 2)):
                context.add_init_script(
                    f"localStorage.setItem('dlui.explorer.path', {where});"
                    "localStorage.setItem('dlui.explorer.view', '\"grid\"');"
                    f"localStorage.setItem('dlui.explorer.cols', '{columns}');"
                )
            pages = {"": desktop.new_page(), "-phone": phone.new_page()}
            for page in pages.values():
                sign_in(page, f"http://127.0.0.1:{port}/")
            api = f"http://127.0.0.1:{port}/api"
            page = pages[""]

            # Live downloads through "Home SSH".
            video = "/files/Big%20Buck%20Bunny.mp4?size=1391000000&rate=9500000"  # (its 4K)
            for body in (
                {
                    "url": files.url(video, host=HOSTS[0]),
                    "tool": "ytdlp",
                    "options": {"embed": False},
                },
                {"url": files.url(APOLLO, host=HOSTS[1]), "tool": "opendir"},
            ):
                page.request.post(f"{api}/jobs", data=body)

            def progress() -> list[float]:
                jobs = page.request.get(f"{api}/jobs").json()
                return [j["progress"] or 0 for j in jobs if j["status"] == "running"]

            wait_for(lambda: len(progress()) == 2 and min(progress()) > 30, 120)
            moving(page)
            take(LIVE[0], pages, dlui)
            page.request.delete(f"{api}/jobs/{VIMEO.id}")  # (the running tasks' alone)
            page.request.post(f"{api}/jobs", data={"url": HOSTED})
            page.request.post(f"{api}/jobs/sort", data={"by": "status"})  # (downloading first)
            take(LIVE[1], pages, dlui)
            for shot in SHOTS:
                take(shot, pages, dlui)
            dlui.over.set()
            browser.close()
    side_by_side()


if __name__ == "__main__":
    main()
