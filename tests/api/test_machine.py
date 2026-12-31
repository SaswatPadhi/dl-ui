"""The machine figures at the top of the Tasks window (GET /api/machine): the whole machine's CPU,
memory, disk and load, dl-ui's share of them (its own container and its browser's), its browsers,
and what its own files take."""

from __future__ import annotations

import math
import os
import platform
import shutil
import threading
import time
from pathlib import Path

import pytest

from dlui.disk import temporaries
from dlui.disk.temporaries import taken
from dlui.filehosts import browser as the_browser
from dlui.filehosts.browser import Browser
from dlui.machine import STEP, Gauges, Usage
from tests.conftest import wait_until
from tests.support.browser import StandIn, Visit
from tests.units.test_machine import fake_proc

GB = 1 << 30


def stays(visit: Visit) -> None:
    """A browser that stays open till dl-ui ends it."""
    visit.heard("nothing", timeout=60)


def own_cgroup(root: Path, cpu_usec: int, memory: int) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "cpu.stat").write_text(f"usage_usec {cpu_usec}\n")
    (root / "memory.current").write_text(f"{memory}\n")
    (root / "memory.stat").write_text("inactive_file 0\n")
    return root


@pytest.fixture
def settings(settings, monkeypatch):
    monkeypatch.setattr(the_browser, "_MACHINES", (platform.machine(),))
    settings.browser_dir.mkdir()  # (set up: a container may connect)
    return settings


@pytest.fixture
def proc(client, tmp_path) -> Path:
    """dl-ui reading a made-up machine (two cores, 6 of 8 GB in use) and its own container (1 GB,
    no CPU time)."""
    found = fake_proc(tmp_path, ticks="0 0 0 1000 0 0 0 0 0 0")
    cgroup = own_cgroup(tmp_path / "cgroup", 0, GB)
    client.app.state.services.machine = Gauges(found, cgroup)
    return found


def test_with_no_browser_container_dl_uis_share_is_its_own(client, proc):
    figures = client.get("/api/machine").json()
    assert figures["cpu"] == {"used": 0.0, "dlui": 0.0, "cores": 2}
    assert figures["memory"] == {"used": 6_000_000 * 1024, "total": 8_000_000 * 1024, "dlui": GB}
    assert figures["disk"] == {"used": 0.0, "dlui": None, "speed": 0, "pending": 4000 * 1024}
    assert figures["load"] == [1.42, 1.31, 0.98]
    assert figures["browsers"] == {"used": 0, "room": 0}


def test_dl_uis_share_counts_its_browser_container(client, proc, settings):
    """dl-ui's browser container reports its own CPU time and memory when asked, and both are
    added to dl-ui's share once it has reported twice. Open browsers count against its room."""
    reports = iter(range(1, 10_000))

    def report() -> dict:
        n = next(reports)
        return {"at": float(n), "cpu": 200_000 * n, "memory": 512 << 20}  # (0.2 s of CPU a second)

    with StandIn(settings.browser_dir, stays) as container:
        container.usage = report
        browser = client.app.state.services.manager.solving.browser
        wait_until(lambda: browser.hello is not None)
        first = client.get("/api/machine").json()  # (it's asked twice, a moment apart)
        assert first["browsers"] == {"used": 0, "room": 2}
        assert first["cpu"]["dlui"] is None and first["memory"]["dlui"] is None
        # Half of the machine's CPU busy from here on: 50 of 100 ticks
        (proc / "stat").write_text("cpu  50 0 0 1050 0 0 0 0 0 0\ncpu0 0\ncpu1 0\n")
        time.sleep(STEP + 0.1)
        figures = client.get("/api/machine").json()  # (the next look: both reports are in)
        assert figures["cpu"] == {"used": 50.0, "dlui": 10.0, "cores": 2}  # (the browser's 10%)
        assert figures["memory"]["dlui"] == GB + (512 << 20)
        assert client.post("/api/proxies/direct/browser").status_code == 204  # (a browser opens)
        wait_until(lambda: client.get("/api/machine").json()["browsers"]["used"] == 1)
        assert client.delete("/api/proxies/direct/browser").status_code == 204
        wait_until(lambda: client.get("/api/machine").json()["browsers"]["used"] == 0)


def test_usage_reports_that_dont_follow_on_are_not_compared(tmp_path):
    """A report from a container that restarted since (an earlier ``at``) starts over; one that
    isn't numbers is left out."""
    browser = Browser(tmp_path)
    browser._used({"at": 1.0, "cpu": 100, "memory": 5})
    browser._used({"at": 2.0, "cpu": 300, "memory": 6})
    assert browser.usage_pair() == (Usage(1.0, 100, 5), Usage(2.0, 300, 6))
    for wrong in ({"at": "2.5", "cpu": 1, "memory": 1}, {"at": math.nan, "cpu": 1, "memory": 1},
                  {"at": 3.0, "cpu": -1, "memory": 1}, {"at": 3.0, "cpu": 1, "memory": True},
                  {"at": 3.0, "cpu": None, "memory": 1}):  # fmt: skip
        browser._used(wrong)
    assert browser.usage_pair() == (Usage(1.0, 100, 5), Usage(2.0, 300, 6))
    browser._used({"at": 0.5, "cpu": 10, "memory": 7})  # (it restarted)
    assert browser.usage_pair() is None and list(browser.usage) == [Usage(0.5, 10, 7)]


def test_a_browser_container_thats_too_old_leaves_dl_uis_share_its_own(client, proc, settings):
    """It isn't asked for its usage: it may not know how to say it."""
    asked, browser = [], client.app.state.services.manager.solving.browser
    with StandIn(settings.browser_dir, stays, version="1.0") as container:
        container.usage = lambda: asked.append(1) or {"at": 1.0, "cpu": 0, "memory": 0}
        wait_until(lambda: browser.hello is not None)
        figures = client.get("/api/machine").json()
        assert figures["cpu"]["dlui"] == 0.0 and figures["memory"]["dlui"] == GB
    assert not asked


# --- what dl-ui's own files take ----------------------------------------------------------------


def on_disk(path: Path) -> int:
    return os.lstat(path).st_blocks * 512


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


def test_storage_is_what_dl_uis_own_files_take_beside_the_downloads(client, settings, monkeypatch):
    """Files' pictures and clips, held partial files, the jobs' folders, their logs and the tools'
    caches; not what's downloaded, nor the trash, nor a partial file that's in use again. Beside
    it, what's free where the downloads are, and how full that disk is, as `df` says it."""
    monkeypatch.setattr(temporaries, "FRESH", 0)
    monkeypatch.setattr(temporaries, "RESTS", 0)
    downloads, config = settings.download_dir, settings.config_dir

    def storage() -> dict:
        return client.get("/api/machine").json()["storage"]

    def grows_by(*files: Path) -> bool:
        """Whether it's measured as so much more, for these files (and the folders they're in,
        some KB)."""
        most = sum(on_disk(file) for file in files) + (256 << 10)
        wait_until(lambda: (storage()["used"] or 0) - before > sum(map(on_disk, files)) - 1)
        return storage()["used"] - before <= most

    wait_until(lambda: storage()["used"] is not None)
    before = storage()["used"]
    counted = [
        write(downloads / ".dl-ui" / "0123456789" / "a.webp", 1 << 20),
        write(downloads / ".dl-ui" / "files" / "b.mp4", 2 << 20),
        write(config / "jobs" / "0123456789" / "done.txt", 1 << 20),
        write(config / "logs" / "0123456789.log", 1 << 20),
        write(config / "cache" / "profiles" / "x" / "kept", 1 << 20),
        write(downloads / "Album" / ".dl-ui-held-0a1b2c", 3 << 20),
    ]
    in_use = write(downloads / "Album" / "c.jpg.part", 10 << 20)  # (each more than all of those)
    write(downloads / "Album" / "d.jpg", 10 << 20)
    write(downloads / ".trash" / "1" / "e.jpg", 10 << 20)
    store, call = client.app.state.services.store, client.portal.call
    call(store.hold, [(str(downloads / "Album" / "f.jpg.part"), str(counted[-1]), "curl", "x")])
    call(store.hold, [(str(in_use), str(in_use), "curl", "y")])
    info = in_use.stat()
    call(store.held_out, str(in_use), info.st_size, info.st_mtime_ns)
    assert grows_by(*counted)
    disk = shutil.disk_usage(downloads)
    said = storage()
    assert abs(said["free"] - disk.free) < 1 << 30
    assert said["full"] == pytest.approx(100 * disk.used / (disk.used + disk.free), abs=1)
    settings.download_dir = downloads / "gone"
    assert storage() is None


def test_it_is_measured_anew_only_once_a_while_has_passed(client, settings):
    """A minute, or ten times as long as it took."""
    kept = client.app.state.services.temporaries
    wait_until(lambda: client.get("/api/machine").json()["storage"]["used"] is not None)
    assert kept._next - time.monotonic() > 50
    write(settings.logs_dir / "x.log", 5 << 20)
    used = kept.get()
    assert kept._task is None and kept.get() == used


def test_a_files_size_is_counted_once_and_never_through_a_link(tmp_path):
    """As `du` counts: what's written of a file (one with a hole takes less than it's long), once
    for all of its names; a link leads nowhere, and what isn't there takes nothing."""
    top = tmp_path / "top"
    file = write(top / "a" / "file", 1 << 20)
    os.link(file, top / "same")
    with (top / "hole").open("wb") as hole:
        hole.truncate(1 << 30)
    outside = write(tmp_path / "outside" / "big", 8 << 20)
    (top / "folder").symlink_to(outside.parent)
    (top / "link").symlink_to(outside)
    folders = dict.fromkeys([top, tmp_path / "nowhere"], lambda inner, name: ("logs", ""))
    inside = [file, top / "hole", top / "link"]
    kinds = {"": sum(map(on_disk, [top, top / "a"])), "logs": sum(map(on_disk, inside))}
    assert taken(folders, [tmp_path / "gone"]) == kinds
    assert taken(folders, [outside]) == {**kinds, "partials": on_disk(outside)}
    over = threading.Event()
    over.set()
    assert not taken(folders, [], over)  # (dl-ui stops: it's cut short)
