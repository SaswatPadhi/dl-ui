"""The machine figures at the top of the Tasks window (GET /api/machine): the whole machine's CPU,
memory and load, dl-ui's share of them (its own container and its browser's), and its browsers."""

from __future__ import annotations

import math
import platform
import time
from pathlib import Path

import pytest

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
    assert figures["load"] == [1.42, 1.31, 0.98]
    assert figures["browsers"] == {"used": 0, "room": 0}


def test_dl_uis_share_counts_its_browser_container(client, proc, settings):
    """dl-ui's browser container reports its own CPU time and memory when asked, and both are
    added to dl-ui's share once it has reported twice. Open browsers count against its room."""
    reports = iter(range(1, 10_000))

    def report() -> dict:
        n = next(reports)
        return {"at": float(n), "cpu": 200_000 * n, "memory": 512 << 20}  # (0.2 s of CPU a second)

    with StandIn(settings.browser_dir, stays, usage=True) as container:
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


def test_a_browser_container_that_cant_report_leaves_dl_uis_share_its_own(client, proc, settings):
    """An older browser image, which says nothing of its usage, isn't asked for it."""
    asked = []
    with StandIn(settings.browser_dir, stays) as container:
        container.usage = lambda: asked.append(1) or {"at": 1.0, "cpu": 0, "memory": 0}
        wait_until(lambda: client.get("/api/machine").json()["browsers"]["room"] == 2)
        figures = client.get("/api/machine").json()
        assert figures["cpu"]["dlui"] == 0.0 and figures["memory"]["dlui"] == GB
    assert not asked
