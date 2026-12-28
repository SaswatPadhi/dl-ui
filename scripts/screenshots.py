"""Regenerate the README screenshots (docs/screenshots/) and the touch icon.

Runs dl-ui against the local test servers (no network access needed): a few
finished downloads are seeded into the history, and two live downloads (a
video and an open directory) run through a local SOCKS5 proxy. The UI is then
captured in headless Chrome. The running tasks window shows the live downloads
as they are, and the other kinds of work staged beside them (each as dl-ui
words it): they'd need the sites themselves. So would the file hosts, which are
made up, as is their captcha: the tests' stand-in for dl-ui's browser shows it.

    uv run --with playwright python scripts/screenshots.py

Uses the installed Google Chrome by default; to use Playwright's Chromium
instead, run ``playwright install chromium`` and set
``DLUI_SCREENSHOT_CHANNEL=chromium``.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import platform
import random
import re
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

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
from dlui.media.previews import preview_id  # noqa: E402
from dlui.media.thumbs import thumb_id  # noqa: E402
from dlui.proxies import ProxyProfile  # noqa: E402
from dlui.queue.dupes import folder as dupes_folder  # noqa: E402
from dlui.queue.tasks import CLIPS, FILES, FOLDER, HASHING, PICTURES, SIZES, TITLE, Task  # noqa: E402
from dlui.store import Job, Store  # noqa: E402
from tests.support import listings  # noqa: E402
from tests.support.browser import StandIn, Visit  # noqa: E402
from tests.support.servers import PROXY_ENV, FileServer, Socks5Proxy, serve_app  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
SHOTS = (
    "overview",
    "settings",
    "files",
    "files-grid",
    "mobile",
    "explorer",
    "viewer",
    "dupes",
    "tasks",
    "captcha",
)
WEB = ROOT / "src" / "dlui" / "web"
PASSWORD = "demo-password"
HOSTS = ("media.example.net", "archive.example.org", "ip.example.org")

# An open directory of the Apollo 11 mission's photos, downloading live: the file server's tree
# for this run, listed as nginx lists a folder, its files sent at 9 MB/s (illustrative sizes: each
# takes a couple of seconds, so that how far into its file a download is shows).
APOLLO = "/od/nginx+rate9000000/nasa/apollo-11/"
APOLLO_TREE = {
    "nasa/": {
        "apollo-11/": {
            f"AS11-40-{5850 + n}.jpg": 14_100_000 + (n * 1_337_000) % 10_000_000 for n in range(36)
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


def night_sky(n: int) -> Image.Image:
    """An original picture of a night sky for the album, different for each ``n``."""
    rng = random.Random(n)
    w, h = 360, 240
    top, bottom = rng.choice(SKIES)
    sky = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(sky)
    for y in range(h):
        draw.line(
            [(0, y), (w, y)],
            tuple(round(a + (b - a) * y / h) for a, b in zip(top, bottom, strict=True)),
        )
    for _ in range(160):
        x, y, light = rng.randrange(w), rng.randrange(h * 3 // 4), rng.randint(150, 255)
        draw.point((x, y), (light, light, light))
    glow = Image.new("RGBA", (w, h))
    shine = ImageDraw.Draw(glow)
    if n % 3:  # an aurora
        phase, color = (
            rng.uniform(0, 6),
            rng.choice(((60, 255, 160), (120, 200, 255), (200, 120, 255))),
        )
        for x in range(0, w, 3):
            y = h * 0.35 + 25 * math.sin(x / 45 + phase)
            shine.line([(x, y - 45), (x, y + 10)], (*color, 70), 3)
    else:  # the moon
        x, y = rng.randrange(60, w - 60), rng.randrange(30, 80)
        shine.ellipse([x - 16, y - 16, x + 16, y + 16], (250, 245, 225, 255))
    sky.paste(
        glow.filter(ImageFilter.GaussianBlur(6)), mask=glow.filter(ImageFilter.GaussianBlur(6))
    )
    hills = [(0, h)] + [(x, h * 0.78 + 14 * math.sin(x / 50 + n)) for x in range(0, w + 10, 10)]
    draw.polygon([*hills, (w, h)], (8, 12, 24))
    return sky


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
    # its pictures bigger, and each file as big as it is (zeros past a picture's end, which
    # browsers read past, and a video's).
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
            if not seconds:
                night_sky(n).resize((1080, 720), Image.Resampling.LANCZOS).save(path, quality=90)
            path.touch()
            os.truncate(path, size)
            stamp = datetime.fromisoformat(f"{date}+00:00").timestamp()
            os.utime(path, (stamp, stamp))
        # The pictures are kept as if fetched already, and so are the clips cut so far.
        kept = settings.previews_dir / ALBUM.id / "thumbs" / f"{thumb_id(thumb)}.webp"
        kept.parent.mkdir(parents=True, exist_ok=True)
        night_sky(n).save(kept, "WEBP", quality=85)
        clips = settings.previews_dir / ALBUM.id / "previews"
        clips.mkdir(exist_ok=True)
        for clip in range(cut):
            (clips / f"{preview_id(item)}-{clip}.mp4").touch()
    for path, (pixels, size, date) in COPIES.items():  # (as other sites, or a hand, saved it)
        (copy := settings.download_dir / path).parent.mkdir(parents=True, exist_ok=True)
        night_sky(COPIED).resize(pixels, Image.Resampling.LANCZOS).save(copy, quality=90)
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
        said = page.locator("#jobs .job.status-running .stats").all_inner_texts()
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

    task(VIMEO.id, TITLE, "Finding its title", 3)
    task(CHANNEL.id, FILES, "Listing again with yt-dlp · 38 found", 12)
    task(CHANNEL.id, SIZES, "Files 11–20 of 40", 2)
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


def balance(readme: Path) -> None:
    """Make the screenshots side by side in the README (a paragraph of them) as tall as each other,
    and as wide as the page together: all of them in a row, or on a phone two at a time (their
    ``<source>``'s width; a phone's by itself, as wide as one of two). What's left of 100% is
    between them (``hspace``, and a space)."""
    row = re.compile(r'<p align="center">\s*(?:<a [^>]+><picture>.*?</picture></a>\s*)+</p>', re.S)
    shot = re.compile(r'<img src="docs/screenshots/([\w-]+\.png)"')

    def share(aspects: list[float], total: float) -> list[float]:
        return [total * aspect / sum(aspects) for aspect in aspects]

    def even(match: re.Match[str]) -> str:
        sizes = [Image.open(OUT / name).size for name in shot.findall(match[0])]
        aspects = [width / height for width, height in sizes]
        twos = [aspects[i : i + 2] for i in range(0, len(aspects), 2)]
        alone = [len(two) == 1 and two[0] < 0.6 for two in twos]
        phone = [
            w for two, one in zip(twos, alone, strict=True) for w in share(two, 47.5 if one else 95)
        ]
        widths = iter(w for pair in zip(phone, share(aspects, 92.5), strict=True) for w in pair)
        return re.sub(r'width="[\d.]+%"', lambda _: f'width="{next(widths):.2f}%"', match[0])

    text = readme.read_text("utf-8")
    readme.write_text(row.sub(even, text), "utf-8")


def main() -> None:
    for name in [k for k in os.environ if k.lower() in PROXY_ENV]:
        del os.environ[name]
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="dlui-screenshots-"))
    listings.TREE = APOLLO_TREE  # (in this run alone: the tests keep theirs)

    dupes_folder.FIRST_WALK = 0  # (the download folder's pictures compared at once: their copies)
    with FileServer() as files, local_proxy() as proxy:
        settings = Settings(
            config_dir=tmp / "config",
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
        shows: dict[str, object] = {}

        def solving(visit: Visit) -> None:
            visit.say("captcha", seconds=118, **shows)
            visit.tapped()

        asyncio.run(seed(settings, proxy.port))

        app = create_app(settings)
        with (
            serve_app(app) as port,
            StandIn(settings.browser_dir, solving),
            sync_playwright() as pw,
        ):
            base = f"http://127.0.0.1:{port}/"
            channel = os.environ.get("DLUI_SCREENSHOT_CHANNEL", "chrome")
            browser = pw.chromium.launch(channel=channel)
            touch_icon(browser)
            shows |= captcha(browser)

            # Playwright's waits run code the pages' policy otherwise turns down (eval).
            desktop = browser.new_context(
                viewport={"width": 1280, "height": 800}, device_scale_factor=2, bypass_csp=True
            )
            page = desktop.new_page()
            sign_in(page, base)

            # Live downloads through "Home SSH".
            def queue(body: dict) -> None:
                page.request.post(f"{base}api/jobs", data=body)

            video = "/files/Big%20Buck%20Bunny.mp4?size=691000000&rate=9500000"  # (its 4K)
            queue(
                {
                    "url": files.url(video, host=HOSTS[0]),
                    "tool": "ytdlp",
                    "options": {"embed": False},
                }
            )
            queue({"url": files.url(APOLLO, host=HOSTS[1]), "tool": "opendir"})
            page.request.post(f"{base}api/auth/tokens", data={"name": "iOS Shortcut"})

            # A link to each tool (FTP and FTPS ones too), one that will be in the queue already
            # (marked), a note (no link: no cell, and a word under the box), and a line with
            # nothing on it yet, at the end
            page.fill(
                "#urls",
                "https://www.youtube.com/watch?v=YE7VzlLtp-4\n"
                "https://www.flickr.com/photos/nasa2explore/albums/72157719264386711\n"
                "ftp://ftp.example.org/pub/notes.txt\n"
                "https://mega.nz/folder/NkQ2xbZT#Lr8yP3dVwqH5sT0aE7cJ1g\n"
                f"{HOSTED}\n"
                "https://www.dropbox.com/scl/fo/7kq2m9xw4t1r8zp/h?dl=0\n"
                "https://photos.app.goo.gl/Qm4tZ8rWc2KpNd7XA\n"
                "https://crate.example/x4Tn9wLb\n"
                "For the homelab:\n"
                "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/debian-13.2.0-amd64-netinst.iso\n"
                "https://download.blender.org/release/\n"
                "ftps://ftp.example.org/pub/releases/\n",
            )
            page.dispatch_event("#urls", "input")
            page.wait_for_selector("#tool-counts .tool-opendir")

            def progress() -> list[float]:
                jobs = page.request.get(f"{base}api/jobs").json()
                return [j["progress"] or 0 for j in jobs if j["status"] == "running"]

            wait_for(lambda: len(progress()) == 2 and min(progress()) > 30)
            moving(page)
            # The running tasks: the live downloads, and every other kind of work beside them,
            # staged as each download is far enough into its file to say so
            manager = app.state.services.manager
            page.set_viewport_size({"width": 1280, "height": 2400})  # (all of it)
            page.click("[data-bs-target='#tasks-modal']")
            texts = "#tasks-tree .task-group[data-kind=download] .task-item .task-name"
            title = "#tasks-tree .task-group[data-kind='title']"
            for _ in range(8):  # (else as it is: they're live)
                ids = staged(manager)
                page.wait_for_selector(title)
                page.wait_for_timeout(1100)  # (shown as the next look has it, every second)
                said = page.locator(texts).all_inner_texts()
                if len(said) == 2 and all(re.search(r" [1-9]\d*%$", each) for each in said):
                    break
                unstaged(manager, ids)
                page.wait_for_selector(title, state="detached")
            else:
                ids = staged(manager)
                page.wait_for_selector(title)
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
            page.mouse.move(1, 1)
            page.wait_for_timeout(400)
            page.locator("#tasks-modal .modal-content").screenshot(path=OUT / "tasks.png")
            page.click("#tasks-modal .btn-close")
            page.wait_for_selector("#tasks-modal", state="hidden")
            unstaged(manager, ids)
            page.set_viewport_size({"width": 1280, "height": 800})
            page.request.delete(f"{base}api/jobs/{VIMEO.id}")  # (the running tasks' alone)
            page.wait_for_selector(f".job[data-id='{VIMEO.id}']", state="detached")
            page.wait_for_function(  # (the navbar's count: the downloads' alone again)
                "document.querySelector('#tasks-count').textContent === '2'"
            )
            moving(page)

            queue({"url": HOSTED})
            page.wait_for_selector("#jobs .solve")
            page.wait_for_selector("#detected:has-text('already in the queue')")

            # By status: running ones first, then paused, failed, completed
            page.click("#sort-btn")
            page.click("#sort-menu [data-sort='status']")  # (first: downloading first)
            page.wait_for_selector("#jobs .job:first-child.status-running")
            page.evaluate("document.activeElement.blur()")
            page.evaluate("document.querySelector('#urls').scrollTop = 0")  # from the first link
            page.mouse.move(1, 1)  # no hover effects
            # Crop to the content, so there is no empty band under it.
            height = page.evaluate("document.querySelector('main').getBoundingClientRect().bottom")
            panes = page.evaluate(
                "['.add-card', '#queue-panel'].map((s) => document.querySelector(s)"
                ".getBoundingClientRect().bottom)"
            )
            print(f"overview: the form ends at {panes[0]:.0f} px, the queue at {panes[1]:.0f} px")
            clip = {"x": 0, "y": 0, "width": 1280, "height": height}
            page.screenshot(path=OUT / "overview.png", clip=clip, full_page=True)

            # The queue on a phone, dark, while the downloads are still live
            phone = browser.new_context(
                viewport={"width": 390, "height": 844}, device_scale_factor=3, is_mobile=True
            )
            phone.add_init_script("localStorage.setItem('dlui.theme', JSON.stringify('dark'))")
            mobile = phone.new_page()
            sign_in(mobile, base)
            mobile.wait_for_timeout(1500)
            moving(mobile)
            mobile.screenshot(path=OUT / "mobile.png")
            signed_out = "() => fetch('api/auth/logout', {method: 'POST'}).then((r) => r.ok)"
            assert mobile.evaluate(signed_out)  # (Settings shows this device's sign-in alone)
            phone.close()

            page.set_viewport_size({"width": 1280, "height": 1000})
            page.click("[data-bs-target='#settings-modal']")
            page.wait_for_selector("#settings-modal.show")
            page.click("#tab-btn-proxies")
            page.click("[data-id='home-ssh'] [data-act='test']")
            page.wait_for_selector("[data-id='home-ssh'] [data-result] .text-success")
            page.click("#tab-btn-downloads")
            page.evaluate("document.activeElement.blur()")
            page.mouse.move(1, 1)  # no hover highlight on the clicked button
            page.wait_for_timeout(400)
            page.locator("#settings-modal .modal-content").screenshot(path=OUT / "settings.png")

            page.click("#settings-modal .btn-close")
            page.wait_for_selector("#settings-modal", state="hidden")
            page.set_viewport_size({"width": 1280, "height": 1400})
            page.click(f".job[data-id='{ALBUM.id}'] .job-open")
            page.wait_for_selector("#files-list input")
            page.click("#files-modal [data-view='grid']")
            downloading(page, ALBUM.id, f"{ALBUM_DIR}/IMG_4033", 4_100_000, 6_848_000)
            page.wait_for_selector("#files-list .ring")
            page.wait_for_function(
                "[...document.querySelectorAll('#files-list img')].every((i) => i.complete)"
            )
            page.evaluate("document.activeElement.blur()")
            page.mouse.move(1, 1)
            page.wait_for_timeout(400)
            page.locator("#files-modal .modal-content").screenshot(path=OUT / "files-grid.png")

            # A picture's copies: in Flickr's album (not downloaded yet), and elsewhere in the
            # downloads, bigger, named otherwise; how alike each is
            page.click("#files-modal .btn-close")
            page.wait_for_selector("#files-modal", state="hidden")
            page.click("#open-downloads")
            copied = f"IMG_{4021 + COPIED * 3}.jpg"
            page.wait_for_selector("#files-path")
            for folder in ALBUM_DIR.split("/"):
                page.click(f"#files-list :is(.file-row, .file-tile):has-text('{folder}')")
            tile = f"#files-list :is(.file-row, .file-tile):has-text('{copied}')"
            page.wait_for_selector(f"{tile} [data-dupes]", timeout=60000)
            asked = json.dumps(f"api/dupes?path={quote(f'{ALBUM_DIR}/{copied}')}")
            exact = f"async () => (await (await fetch({asked})).json()).copies.some((c) => c.exact)"
            for _ in range(600):  # (its checksums made, in the background)
                if page.evaluate(exact):
                    break
                page.wait_for_timeout(100)
            else:
                raise RuntimeError(f"{EXACT} was never found the same bytes as {copied}")
            page.click(f"{tile} [data-dupes]")
            page.set_viewport_size({"width": 1280, "height": 1400})  # (all of them)
            page.click("#files-modal [data-view='grid']")  # (their pictures, two to a row)
            page.click("#files-cols-menu")
            page.click("#files-modal .files-cols [data-cols='2']")
            page.wait_for_function(
                "document.querySelectorAll('#files-list .file-tile, #files-list .file-row')"
                f".length === {1 + len(COPIES) + 2}"
            )
            page.wait_for_function(
                "[...document.querySelectorAll('#files-list img')].every((i) => i.complete)"
            )
            page.mouse.move(1, 1)
            page.wait_for_timeout(1500)  # (its rings, as they're drawn)
            page.locator("#files-modal .modal-content").screenshot(path=OUT / "dupes.png")

            # The channel's videos on a phone, beside the gallery's pictures in the README
            small = browser.new_context(
                viewport={"width": 390, "height": 780}, device_scale_factor=3, is_mobile=True
            )
            page = small.new_page()
            sign_in(page, base)
            open_tab(page, "vps-fra")
            page.click(f".job[data-id='{CHANNEL.id}'] .job-open")
            page.wait_for_selector("#files-list input")
            size = VIDEOS[5][1] * 537_000  # Cosmos Laundromat, under way
            downloading(page, CHANNEL.id, "v5", size * 43 // 100, size)
            page.wait_for_selector("#files-list .ring")
            page.wait_for_timeout(400)
            page.screenshot(path=OUT / "files.png")

            # The downloads folder on a phone, at the album's (its pictures, two to a row, made
            # as they come into view), and one of its pictures shown
            pocket = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=3,
                is_mobile=True,
                has_touch=True,  # (no arrows beside the picture: a swipe)
                bypass_csp=True,  # (to wait for the pictures, below)
            )
            where = json.dumps(json.dumps(ALBUM_DIR))
            pocket.add_init_script(
                f"localStorage.setItem('dlui.explorer.path', {where});"
                "localStorage.setItem('dlui.explorer.view', '\"grid\"');"
                "localStorage.setItem('dlui.explorer.cols', '2');"
            )
            page = pocket.new_page()
            sign_in(page, base)
            page.click("#open-downloads")
            page.wait_for_selector("#files-list .file-tile:has-text('IMG_4033.jpg')")
            page.wait_for_function(
                "[...document.querySelectorAll('#files-list .file-tile img')]"
                ".filter((img) => img.complete && img.naturalWidth).length >= 6",
                timeout=60000,
            )
            page.mouse.move(1, 1)  # (off the header's buttons, where the navbar's was)
            page.wait_for_timeout(400)
            page.screenshot(path=OUT / "explorer.png")
            page.click("#files-list .file-tile:has-text('IMG_4033.jpg') .pic")
            page.wait_for_selector("#viewer .viewer-stage > img")  # (put there once it's in)
            page.wait_for_timeout(400)
            page.screenshot(path=OUT / "viewer.png")

            # A file host's captcha, solved on a phone
            hand = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=3,
                is_mobile=True,
                has_touch=True,
                bypass_csp=True,
            )
            page = hand.new_page()
            sign_in(page, base)
            page.tap("#jobs .solve")
            page.wait_for_function("document.querySelector('#solve-box img')?.naturalWidth > 0")
            page.wait_for_timeout(600)
            page.screenshot(path=OUT / "captcha.png")
            browser.close()

    balance(ROOT / "README.md")
    for path in (
        *(OUT / f"{n}.png" for n in SHOTS),
        WEB / "icon-180.png",
        ROOT / "README.md",
    ):
        print(path)


if __name__ == "__main__":
    main()
