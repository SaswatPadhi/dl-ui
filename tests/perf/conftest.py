"""How dl-ui holds up with a big library: tens of thousands of files, thousands of them duplicates.
It has been too slow to use with one, more than once, by ten times or a thousand. These tests are
to notice that, not a tenth more: what each thing costs may be several times what it does now
(their table, at the end, says both), and is the least of three tries if the first is over.

dl-ui runs as it does for its users, a program of its own, with nothing else beside it: CI has a job
for them alone, and they're left out unless they're asked for (``pytest tests/perf``)."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from dlui.config import Settings
from dlui.db import Database
from dlui.disk.peeks import key_of
from dlui.downloaders import Item
from dlui.proxies import DIRECT_ID, ProxyProfile
from dlui.store import Job, Store, now
from tests.web.conftest import browser  # noqa: F401  (its fixture)

SETS = 3000  # of two to four pictures alike, some of the same bytes
SAME = 2000  # files that are all one picture (a site's, for those it removed)
NOTES = 5000  # files in one folder
INSIDE = 20_000  # files in a zip
GALLERIES = 200  # paused, each with the same names: 01.jpg to 40.jpg
BIG = 10_000  # files of one more
FINISHED = 799  # downloads: with those two, a thousand
PROFILES = [DIRECT_ID, "far1", "far2", "far3", "far4"]  # each with as many of them, in its tab
PER_TAB = (GALLERIES + 1 + FINISHED) // len(PROFILES)
BIG_ID = "big0000000"
TRIES = 3


class Cost(NamedTuple):
    what: str
    took: float
    most: float
    unit: str


class Costs:
    def __init__(self) -> None:
        self.all: list[Cost] = []

    def check(self, measure: Callable[[], list[Cost]]) -> None:
        """What ``measure`` finds, each the least of its tries: a machine that's busy with something
        else is slow once, what's slow is each time."""
        least: dict[str, Cost] = {}
        for _ in range(TRIES):
            for cost in measure():
                least[cost.what] = min(cost, least.get(cost.what, cost), key=lambda c: c.took)
            if not (over := [cost for cost in least.values() if cost.took > cost.most]):
                break
        self.all += least.values()
        said = [f"{c.what}: {c.took:.2f} {c.unit}, {c.most:g} at most" for c in over]
        assert not over, "\n".join(said)


_costs = Costs()


@pytest.fixture(scope="session")
def costs() -> Costs:
    return _costs


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """All that was measured, here and on the page of GitHub's run."""
    rows = [
        f"| {'❌ ' * (c.took > c.most)}{c.what} | {c.took:,.2f} {c.unit} | {c.most:,g} {c.unit} |"
        for c in _costs.all
    ]
    table = "\n".join(["| | took | at most |", "|---|---:|---:|", *rows])
    terminalreporter.write_line(table)
    if page := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(page, "a", encoding="utf-8") as summary:
            summary.write(f"{table}\n")


MADE = int(time.time()) - 86_400  # when the library's files were


class Library(NamedTuple):
    downloads: Path
    config: Path
    cache: Path

    def add(self, name: str, size: int, look: int) -> None:
        """A picture in its downloads: a file as big, and what dl-ui keeps of one that it has looked
        at (its fingerprint, checksum and small copy: making those is the decoder's work)."""
        (path := self.downloads / name).parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as file:
            file.truncate(size)
        os.utime(path, (MADE, MADE))
        modified = datetime.fromtimestamp(MADE, UTC).isoformat(timespec="seconds")
        kept = self.cache / "files" / key_of(name, size, modified)
        kept.with_suffix(".phash").write_text(f"{look:016x} 3000 2000")
        kept.with_suffix(".sum").write_text(f"{size:064x} {size:064x}")
        os.link(self.config.parent / "small.webp", kept.with_suffix(".webp"))


@pytest.fixture(scope="session")
def library(tmp_path_factory: Any) -> Library:
    """The big library, never seen by dl-ui: its files, and its downloads."""
    root = tmp_path_factory.mktemp("library")
    made = Library(root / "downloads", root / "config", root / "cache")
    made.downloads.mkdir()
    (made.cache / "files").mkdir(parents=True)
    Image.new("RGB", (720, 480), "teal").save(root / "small.webp", "WEBP")
    chance = random.Random(1)
    for n in range(SETS):
        name, look, size = f"{chance.getrandbits(40):x}.jpg", chance.getrandbits(64), 60_000 + 5 * n
        made.add(f"site{n % 7}/Gallery {n // 40}/{name}", size, look)
        for copy in range(1 + n % 3):
            exact = n % 2
            away = (
                (name, size, look) if exact else (f"of {name}", size - 1 - copy, look ^ 1 << copy)
            )
            made.add(f"backup{copy}/Album {n % 97}/{away[0]}", *away[1:])
    for n in range(SAME):
        made.add(f"removed/{n:05d}.jpg", 9000, 0x5555AAAA5555AAAA)
    (made.downloads / "notes").mkdir()
    for n in range(NOTES):
        (made.downloads / "notes" / f"note {n:05d}.txt").write_text("x")
    (made.downloads / "archives").mkdir()
    with zipfile.ZipFile(made.downloads / "archives" / "big.zip", "w") as packed:
        for n in range(INSIDE):
            packed.writestr(f"file {n:05d}.txt", "x")

    through = itertools.cycle(PROFILES)  # (the big one first: through Direct, opened first)

    def job(id: str, title: str, tool: str = "gallerydl", **more: Any) -> Job:
        url = f"http://127.0.0.1:9/{id}"
        return Job(id, url, tool, tool, title=title, proxy_id=next(through), **more)

    def listed(id: str, title: str) -> Job:
        listing = {"state": "ready", "looked_up": True}
        return job(id, title, status="paused", listing=listing)

    async def seed() -> None:
        db = Database(settings.db_path)
        await db.connect()
        store = Store(db)
        for id in PROFILES[1:]:  # (nothing's there: none of their downloads runs)
            await store.add_proxy(ProxyProfile(id, id.title(), "socks5h://127.0.0.1:9"))
        names = [f"{n:05d} {chance.getrandbits(40):x}.jpg" for n in range(BIG)]
        galleries = {
            f"gallery{n:03d}": [f"{k:02d}.jpg" for k in range(1, 41)] for n in range(GALLERIES)
        }
        for id, files in ({BIG_ID: names} | galleries).items():
            await store.add_job(listed(id, f"Gallery {id[-3:]}"))
            await store.save_items(
                id, [Item(name, name, size=1000 + n) for n, name in enumerate(files)]
            )
        for n in range(FINISHED):
            await store.add_job(
                job(f"done{n:06d}", f"{n}.zip", "curl", status="completed", finished_at=now())
            )
        await db.close()

    settings = Settings(
        config_dir=made.config,
        cache_dir=made.cache,
        download_dir=made.downloads,
        min_free_gb=0,
        auth="none",
    )
    settings.ensure_dirs()
    with ThreadPoolExecutor(1) as seeding:  # (Playwright's loop runs in this thread)
        seeding.submit(lambda: asyncio.run(seed())).result()
    return made


class DlUi:
    """dl-ui, as it's run, and what it costs: to be stopped."""

    def __init__(self, library: Library) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        options = {"config_dir": library.config, "download_dir": library.downloads, "port": port}
        options |= {"cache_dir": library.cache}
        options |= {"host": "127.0.0.1", "auth": "none", "min_free_gb": 0, "log_level": "error"}
        env = os.environ | {f"DLUI_{name.upper()}": str(value) for name, value in options.items()}
        self.config, self.url = library.config, f"http://127.0.0.1:{port}"
        self.began = time.monotonic()
        self.process = subprocess.Popen([sys.executable, "-m", "dlui"], env=env)
        while True:
            with contextlib.suppress(OSError):
                self.ask("/api/health")
                break
            assert self.process.poll() is None, "dl-ui didn't start"
            time.sleep(0.05)

    def ask(self, path: str, body: Any = None, method: str | None = None) -> tuple[Any, float]:
        """What it answers (told ``body``), and how long that took. An error says what was asked,
        and why it was refused."""
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        asked = Request(self.url + path, data, headers, method=method)
        began = time.monotonic()
        try:
            with urlopen(asked, timeout=120) as answer:
                said = answer.read()
        except HTTPError as e:
            why = e.read().decode(errors="replace")
            raise AssertionError(f"{asked.get_method()} {path}: {e.code} {why}") from e
        return json.loads(said or "null"), time.monotonic() - began

    def compared(self) -> tuple[float, float, float]:
        """Once all files are compared: how long since it started till it had nearly all sets of
        them, and till that was over, and the longest that it took to answer anything meanwhile."""
        had: list[tuple[float, int]] = []
        longest = 0.0
        while True:
            for _ in range(10):  # (the sets, twice a second: they're big)
                longest = max(longest, self.ask("/api/health")[1])
                time.sleep(0.05)
            said, _ = self.ask("/api/dupes/sets")
            since, count = time.monotonic() - self.began, len(said["sets"])
            had.append((since, count))
            if count and not said["comparing"]:
                return next(at for at, n in had if n > 0.9 * count), since, longest
            assert since < 150, f"not all files are compared yet: {count} sets so far"

    def cpu(self) -> float:
        """The seconds of a core it has taken so far (what it runs, not)."""
        said = Path(f"/proc/{self.process.pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return (int(said[11]) + int(said[12])) / os.sysconf("SC_CLK_TCK")

    def memory(self) -> float:
        """The most it has taken, in MB."""
        said = Path(f"/proc/{self.process.pid}/status").read_text().splitlines()
        return next(int(line.split()[1]) / 1024 for line in said if line.startswith("VmHWM"))

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(60)


@pytest.fixture(scope="session")
def dlui(library: Library, tmp_path_factory: Any) -> Iterator[DlUi]:
    """dl-ui with the big library, all compared: its config, a copy."""
    config = tmp_path_factory.mktemp("running") / "config"
    shutil.copytree(library.config, config)
    running = DlUi(library._replace(config=config))
    running.compared()
    yield running
    running.stop()
