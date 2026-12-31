from __future__ import annotations

import re
import time
from collections.abc import Iterator
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.config import Settings
from dlui.downloaders import base as downloaders_base
from dlui.downloaders import default_registry
from dlui.downloaders.cyberdl import Cyberdl
from dlui.jail import sandbox
from dlui.media import previews
from dlui.queue import idle
from dlui.queue.dupes import folder as dupes_folder
from tests.support.dummy import Dummy
from tests.support.servers import FileServer, Socks5Proxy

FINISHED = ("completed", "failed", "cancelled")

# The performance tests (tests/perf) are to have the machine to themselves: only as they're asked
# for. The page's (tests/web) need Playwright, which isn't one of dl-ui's dependencies (CI's web
# job adds it): without it, they're left out, rather than each listed as skipped.
collect_ignore = ["perf"]
try:
    import playwright  # noqa: F401
except ImportError:
    collect_ignore.append("web")
# What a folder's tests share says as much as they do where an assert of its own fails.
pytest.register_assert_rewrite("tests.api.common", "tests.units.common")


@pytest.fixture(autouse=True)
def previews_at_once(monkeypatch) -> None:
    """Settings' previews as by default (a test that changes them changes them for itself), but
    without its sleep before each request to a site (``test_a_sites_requests_rest`` has it)."""

    async def rest() -> None:
        pass

    monkeypatch.setattr(previews, "chosen", previews.Choice())
    monkeypatch.setattr(previews, "rest", rest)


@pytest.fixture(autouse=True)
def viewing_as_the_rest(monkeypatch) -> None:
    """Viewing's work (a preview's FFmpeg, a picture shrunk) at the priorities of the rest, not
    the lowest: with tests run at once, the CPU is busy, and it would wait for as long as it is."""
    monkeypatch.setattr(sandbox, "IDLE", False)


@pytest.fixture(autouse=True)
def nothing_unasked(monkeypatch) -> None:
    """What dl-ui does by itself once it's been up for a while (the download folder's files looked
    at, pictures fetched while a profile's idle) isn't done in a test that takes as long, on a busy
    machine: those of it have it done at once."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 1e9)
    monkeypatch.setattr(idle, "QUIET", 1e9)


@pytest.fixture(autouse=True)
def duplicates_at_once(monkeypatch) -> None:
    """Files are compared again, and the sets of copies listed, as soon as they change, not ten
    times as long after as that took the last time: once a busy machine had been slow for a second,
    a test waited for over 10."""
    monkeypatch.setattr(dupes_folder, "RESTS", 0)


@pytest.fixture(autouse=True)
def configs_checked_in_the_end(monkeypatch) -> None:
    """A tool has all the time it needs to say whether it takes a config: on a busy machine, one
    has taken longer than it's given (a test of that limit sets it)."""
    monkeypatch.setattr(downloaders_base, "CHECKED", None)


@pytest.fixture(autouse=True)
def local_sites(monkeypatch) -> None:
    """The tests' servers, on this machine, stand in for sites: Direct jobs reach them (a test
    of where Direct reaches takes them away)."""
    monkeypatch.setattr(sandbox, "EXTRA_REACH", {"127.0.0.1", "::1"})


@pytest.fixture(autouse=True)
def cyberdrop_dl_apart(request, monkeypatch) -> None:
    """cyberdrop-dl isn't there but in tests of its own (``test_cyberdl``): it takes seconds to say
    its version, as each test's dl-ui starts."""
    if not request.module.__name__.endswith("test_cyberdl"):
        monkeypatch.setattr(Cyberdl, "_python", lambda self: None)


@pytest.fixture
def settings(tmp_path) -> Settings:
    # Authentication is exercised in test_auth.py; elsewhere it's off.
    return Settings(
        config_dir=tmp_path / "config",
        cache_dir=tmp_path / "cache",
        download_dir=tmp_path / "downloads",
        browser_dir=tmp_path / "b",  # (none there: dl-ui's browser isn't set up)
        min_free_gb=0,
        auth="none",
    )


@pytest.fixture
def registry():
    reg = default_registry()
    reg.add(Dummy())
    return reg


@pytest.fixture
def client(settings, registry) -> Iterator[TestClient]:
    with TestClient(create_app(settings, registry)) as c:
        yield c


@pytest.fixture
def file_server() -> Iterator[FileServer]:
    with FileServer() as server:
        yield server


@pytest.fixture
def socks_proxy() -> Iterator[Socks5Proxy]:
    with Socks5Proxy() as proxy:
        yield proxy


def enabled(config: str) -> str:
    """A config file with each of the settings that it has as a comment ("#ssl-reqd") on."""
    return re.sub(r'(?m)^( *"?)#(?=[\w\[-])', r"\1", config)


def wait_until(condition, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.05)


def wait_listed(client: TestClient, job_id: str, looked_up: bool = True) -> dict:
    """Wait until a job's files are listed (or listing failed), and with ``looked_up``
    their sizes too."""
    for _ in range(600):
        job = client.get(f"/api/jobs/{job_id}").json()
        listing = job["listing"] or {}
        if listing.get("state") == "error" or (
            listing.get("state") == "ready" and (listing.get("looked_up") or not looked_up)
        ):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} was never listed: {job}")


def refresh_listing(client: TestClient, job_id: str, listing: dict) -> dict:
    """List a job's link again (⟳) and wait for its new listing, once the second its last one was
    stamped with is over: a listing's time is to the second, and tells the new one apart."""
    listed = datetime.fromisoformat(listing["listed_at"]).timestamp()
    time.sleep(max(0.0, listed + 1 - time.time()))
    client.post(f"/api/jobs/{job_id}/refresh")
    for _ in range(600):
        again = client.get(f"/api/jobs/{job_id}").json()["listing"]
        if again["listed_at"] != listing["listed_at"] and not again.get("refreshing"):
            return again
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} was never listed again: {again}")


def wait_tasks(client: TestClient, timeout: float = 30) -> None:
    """Wait until no job has anything under way: pictures and clips fetched ahead of time
    finish, though their job started downloading meanwhile."""
    deadline = time.monotonic() + timeout
    while tasks := client.get("/api/tasks").json():
        assert time.monotonic() < deadline, f"still under way: {tasks}"
        time.sleep(0.1)


def wait_job(client: TestClient, job_id: str, until=FINISHED, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in until:
            return job
        if time.monotonic() > deadline:
            raise AssertionError(f"job {job_id} stuck in {job['status']}: {job}")
        time.sleep(0.1)


def wait_retry(client: TestClient, job_id: str, timeout: float = 30) -> dict:
    """The job once it waits to be tried again: the whole of it, or its files that failed."""
    deadline = time.monotonic() + timeout
    while not (job := client.get(f"/api/jobs/{job_id}").json())["retry_at"]:
        assert time.monotonic() < deadline, f"job {job_id} waits for no retry: {job}"
        time.sleep(0.05)
    return job
