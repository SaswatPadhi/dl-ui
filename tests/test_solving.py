"""File hosts' downloads (queue/solving.py): whose turn it is, the captcha the user solves in
dl-ui's browser, what becomes of a download by how that ended, and its file. The browser's
container is a stand-in (tests/support/browser.py), and the host the tests' file server, by a
plugin of the user's."""

from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import json
import os
import platform
import sqlite3
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.downloaders.matchers import same_key
from dlui.filehosts import browser as the_browser
from dlui.filehosts.hosts import KNOWN, PLUGINS
from dlui.media import previews
from dlui.queue import ends as queue_ends
from dlui.queue import runs
from dlui.queue.solving import Solving
from dlui.store import Store
from tests.conftest import wait_job
from tests.support.browser import HEADERS, StandIn, Visit
from tests.support.servers import Socks5Proxy, make_payload, video

PLUGIN = {
    "name": "Stand",
    "links": r"^https?://[^/]+/stand/(?<id>\w+)(?:/(?<name>[^/?#]+?)(?:\.html)?(?=[?#]|$))?",
    "pages": r"^https?://[^/]+/stand/",
    "steps": [{"name": "free", "press": "a.free"}],
}
OTHER = {**PLUGIN, "name": "Other", "links": r"/other/(?<id>\w+)"}


def plugin(settings, **more: Any) -> None:
    folder = settings.config_dir / PLUGINS
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stand.json").write_text(json.dumps({**PLUGIN, **more}))


@pytest.fixture
def settings(settings, file_server, monkeypatch):
    """A dl-ui with a folder to share with its browser, and the stand-in host's plugin."""
    # (the browser's image is for Intel and AMD alone: its stand-in, for this machine)
    monkeypatch.setattr(the_browser, "_MACHINES", (platform.machine(),))
    settings.browser_dir.mkdir()
    settings.proxy_test_url = file_server.url("/ip")
    plugin(settings)
    yield settings
    KNOWN.look(settings.config_dir / "none")


@pytest.fixture
def add(client, file_server) -> Callable[..., dict]:
    def one(name: str, **more: Any) -> dict:
        url = file_server.url(f"/stand/{name}/{name}.rar.html")
        res = client.post("/api/jobs", json={"url": url, **more})
        assert res.status_code == 201, res.text
        return res.json()[0]

    return one


def until(client, job: dict, check: Callable[[dict], Any], timeout: float = 20) -> dict:
    deadline = time.monotonic() + timeout
    while not check(now := client.get(f"/api/jobs/{job['id']}").json()):
        assert time.monotonic() < deadline, f"never so: {now}"
        time.sleep(0.02)
    return now


def state(client, job: dict, name: str | None) -> dict:
    """The job, once that's what its card says of its captcha (None: nothing)."""
    return until(client, job, lambda now: (now["solve"] or {}).get("state") == name)


def solve(client, *jobs: dict) -> None:
    """The user's tap on Solve."""
    for job in jobs:
        state(client, job, "ready")
    ids = [job["id"] for job in jobs]
    assert client.post("/api/jobs/solve", json={"ids": ids}).json() == {"solving": ids}


def tap(client, job: dict, x: float = 30, y: float = 40) -> None:
    until(client, job, lambda now: (now["solve"] or {}).get("picture"))
    points = [[x, y, True, 0], [x, y, False, 80]]
    res = client.post(f"/api/jobs/{job['id']}/captcha", json={"points": points})
    assert res.status_code == 204, res.text


def opened(client, job: dict) -> Any:
    """The answer to a player that opens the download's file, once the file comes (again)."""
    [item] = client.get(f"/api/jobs/{job['id']}/items").json()
    answers: list[Any] = []

    def comes(_: dict) -> bool:
        answers.append(client.head(f"/api/jobs/{job['id']}/items/{item['idx']}/file"))
        return answers[-1].status_code == 200

    until(client, job, comes)
    return answers[-1]


def log(client, job: dict) -> str:
    return client.get(f"/api/jobs/{job['id']}/log").text


def solved(to: Callable[[Visit], str]) -> Callable[[Visit], None]:
    """A captcha, tapped once: it leads to the file at ``to(visit)``."""

    def script(visit: Visit) -> None:
        visit.captcha()
        visit.tapped()
        visit.captcha(None)
        visit.leads_to(to(visit))

    return script


def ends(how: str, **more: Any) -> Callable[[Visit], None]:
    return lambda visit: visit.ends(how, **more)


def saved(settings, name: str) -> Path:
    return settings.download_dir / "127.0.0.1" / name


# --- a captcha, solved ----------------------------------------------------------------------------


def test_a_captcha_is_solved_and_its_file_comes(client, settings, file_server, add):
    file, hands = file_server.url("/files/a.rar?size=300000&delay=0.3"), []

    def script(visit: Visit) -> None:
        visit.say("pressed", step="free")
        visit.say("wait", seconds=30)
        hands.append(visit.told.get(timeout=20))  # (nothing: till the test has seen the countdown)
        visit.captcha("white", seconds=120)
        hands.append(visit.tapped())
        visit.captcha("red", seconds=110, typing=True)
        hands.append(visit.heard("write")["text"])
        visit.captcha(None)
        visit.leads_to(file)

    with StandIn(settings.browser_dir, script) as browser:
        job = add("a")
        assert (job["tool"], job["site"], job["title"]) == ("filehost", "Stand", "a.rar")
        assert client.get(f"/api/jobs/{job['id']}/captcha").status_code == 404
        solve(client, job)
        going = until(client, job, lambda now: (now["solve"] or {}).get("phase") == "countdown")
        assert going["status"] == "running" and going["stats"]["stage"] == "Countdown"
        assert 25 < going["solve"]["left"] <= going["solve"]["of"] == 30
        browser.seen[0].told.put({"do": "go on"})

        until(client, job, lambda now: now["solve"].get("picture") == 1)
        assert "captcha to solve" in log(client, job)  # (as it goes)
        white = client.get(f"/api/jobs/{job['id']}/captcha")
        assert (white.headers["content-type"], white.content[:4]) == ("image/png", b"\x89PNG")
        assert client.post(f"/api/jobs/{job['id']}/captcha", json={"text": "x"}).status_code == 409
        tap(client, job)
        red = until(client, job, lambda now: now["solve"].get("picture") == 2)["solve"]
        assert (red["width"], red["height"], red["typing"], red["of"]) == (300, 80, True, 120)
        assert client.get(f"/api/jobs/{job['id']}/captcha").content != white.content
        res = client.post(f"/api/jobs/{job['id']}/captcha", json={"text": "7Kq"})
        assert res.status_code == 204
        done = wait_job(client, job["id"])
    assert done["status"] == "completed", log(client, job)
    assert hands[1:] == [(30, 40), "7Kq"]
    assert (done["title"], done["solve"], done["attempts"]) == ("a.rar", None, 1)
    assert saved(settings, "a.rar").read_bytes() == make_payload("a.rar", 300000)
    # What its browser was told; and the file's host was asked for it once, as that browser would
    order = browser.seen[0].order
    assert order["link"] == job["url"] and order["relay"] == f"{order['run']}.sock"
    assert order["plugin"] == {key: PLUGIN[key] for key in ("pages", "steps")}
    assert order["exit"].items() >= {"address": "203.0.113.7", "timezone": "Europe/Berlin"}.items()
    asked = [h for _, path, h in file_server.requests if path.startswith("/files/a.rar")]
    assert [dict(HEADERS) | {"Host": f"127.0.0.1:{file_server.port}"}] == asked
    # Nothing's left of it: no socket, no link; and its log says how it went, with no secret in it
    assert [p.name for p in settings.browser_dir.iterdir()] == ["control.sock"]
    assert not (settings.jobs_dir / job["id"] / "link.json").exists()
    said = log(client, job)
    assert "clicked: free" in said and "captcha to solve" in said and "session=" not in said


def test_what_isnt_a_touch_is_turned_down(client, settings, add):
    with StandIn(settings.browser_dir, lambda visit: visit.captcha() or visit.tapped()):
        solve(client, job := add("a"))
        until(client, job, lambda now: now["solve"].get("picture"))
        for body in (
            {"points": [[-1, 0, True, 0]]},
            {"points": [[1, 1, True]]},
            {"text": "é"},
            {"text": "x" * 401},
        ):
            assert client.post(f"/api/jobs/{job['id']}/captcha", json=body).status_code == 422
        client.post(f"/api/jobs/{job['id']}/cancel")


# --- whose turn it is -----------------------------------------------------------------------------


def test_one_at_a_time_for_a_host_through_a_profile(client, settings, file_server, add):
    file = file_server.url("/files/a.rar?size=400000&rate=200000")
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        first, second, third = add("a"), add("b"), add("c")
        assert state(client, first, "ready")["solve"] == {
            "state": "ready",
            "host": "Stand",
            "place": 1,
        }
        assert state(client, second, "line")["solve"]["place"] == 2
        assert client.post("/api/jobs/solve", json={"ids": [second["id"]]}).status_code == 409
        # Another's put first: it's that one's turn
        client.post(f"/api/jobs/{third['id']}/next")
        state(client, third, "ready")
        assert state(client, first, "line")["solve"]["place"] == 2
        solve(client, third)
        tap(client, third)
        until(client, third, lambda now: now["stats"].get("bytes_done"))
        assert state(client, first, "line")["solve"]["place"] == 1  # (the third's file comes still)
        assert wait_job(client, third["id"])["status"] == "completed"
        state(client, first, "ready")
        state(client, second, "line")


def test_as_many_at_a_time_as_a_hosts_plugin_says(client, settings, file_server, add):
    path = settings.config_dir / PLUGINS / "stand.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "parallel": 2}))
    with StandIn(settings.browser_dir, solved(lambda visit: file_server.url("/files/a.rar"))):
        jobs = [add(name) for name in "abc"]
        state(client, jobs[0], "ready")
        state(client, jobs[1], "ready")
        third = state(client, jobs[2], "line")["solve"]
        assert (third["place"], third["limit"]) == (3, 2)
        solve(client, jobs[1])
        until(client, jobs[1], lambda now: now["solve"].get("picture"))
        state(client, jobs[0], "ready")
        assert state(client, jobs[2], "line")["solve"]["place"] == 2
        client.post(f"/api/jobs/{jobs[1]['id']}/cancel")
        state(client, jobs[2], "ready")


def test_others_go_on_as_they_would(client, settings, file_server, add):
    """A captcha that waits takes no slot; one being solved starts whatever else runs."""
    client.put("/api/settings", json={"max_active": 1})
    slow = file_server.url("/files/slow.bin?size=3000000&rate=600000")
    with StandIn(settings.browser_dir, solved(lambda visit: file_server.url("/files/a.rar"))):
        waits = add("a")
        state(client, waits, "ready")
        other = client.post("/api/jobs", json={"url": slow, "tool": "curl"}).json()[0]
        until(client, other, lambda now: now["status"] == "running")
        solve(client, waits)
        tap(client, waits)
        assert wait_job(client, waits["id"])["status"] == "completed"
        assert client.get(f"/api/jobs/{other['id']}").json()["status"] == "running"


@pytest.fixture
def other(client, settings, file_server) -> Callable[[], dict]:
    """A download of another host's, which its own plugin is for."""
    (settings.config_dir / PLUGINS / "other.json").write_text(json.dumps(OTHER))
    KNOWN.look(settings.config_dir)
    url = file_server.url("/other/b")
    return lambda: client.post("/api/jobs", json={"url": url}).json()[0]


def test_as_many_at_once_as_theres_room_for(client, settings, add, other):
    """The others whose turn it is go after them, in place of a captcha that has been left."""
    with StandIn(settings.browser_dir, lambda v: v.captcha() or v.tapped(), room=1) as browser:
        solve(client, one := add("a"), two := other())
        until(client, one, lambda now: now["solve"].get("picture"))
        state(client, two, "told")
        assert len(browser.visits) == 1
        res = client.post("/api/jobs/solve/leave", json={"ids": [one["id"]]})
        assert res.status_code == 204
        seen = []
        until(client, two, lambda now: seen.append(now["solve"]) or now["solve"].get("picture"))
        assert {said["state"] for said in seen} <= {"told", "going"}  # (nothing else between)
        assert state(client, one, "ready")["attempts"] == 0
        client.post("/api/jobs/solve/leave", json={"ids": [one["id"], two["id"]]})
        time.sleep(0.5)
        assert state(client, two, "going")["solve"]["alone"]  # (nobody else needs its room)


def test_told_twice_at_once_its_begun_once(client, settings, add, monkeypatch):
    """By two of the user's devices, or a tap that's sent again."""
    claim = Store.claim

    async def slow(store: Store, job_id: str) -> Any:
        await asyncio.sleep(0.2)
        return await claim(store, job_id)

    monkeypatch.setattr(Store, "claim", slow)
    with StandIn(settings.browser_dir, lambda v: v.captcha() or v.tapped()) as browser:
        state(client, job := add("a"), "ready")
        ask = {"url": "/api/jobs/solve", "json": {"ids": [job["id"]]}}
        with ThreadPoolExecutor() as pool:
            asked = [pool.submit(client.post, **ask) for _ in range(3)]
            assert {one.result().status_code for one in asked} == {200}
        until(client, job, lambda now: (now["solve"] or {}).get("picture"))
        time.sleep(0.5)
        assert state(client, job, "going") and len(browser.seen) == 1


def test_the_queue_held_begins_none(client, settings, add, other):
    """Nor those told already: they're to be solved again, once it's resumed."""
    with StandIn(settings.browser_dir, lambda v: v.captcha() or v.tapped(), room=1) as browser:
        solve(client, one := add("a"), two := other())
        until(client, one, lambda now: now["solve"].get("picture"))
        state(client, two, "told")
        client.post("/api/queue/pause")
        for job in (one, two):
            assert state(client, job, "ready")["status"] == "queued"
        client.post("/api/queue/resume")
        time.sleep(0.5)
        assert len(browser.seen) == 1 and state(client, two, "ready")


@pytest.fixture
def looked_at(client, monkeypatch) -> Iterator[tuple[threading.Event, threading.Event]]:
    """The lines, as a ``solve()`` looks at them, once the first event is cleared: it's set then,
    and that waits for the second one."""
    begun, over = threading.Event(), threading.Event()
    solve, look, solving = Solving.solve, Solving._look, set()
    begun.set()

    async def told(self: Solving, ids: list[str]) -> list[str]:
        solving.add(asyncio.current_task())
        return await solve(self, ids)

    async def slow(self: Solving) -> None:
        await look(self)
        if asyncio.current_task() in solving and not begun.is_set():
            begun.set()
            await asyncio.to_thread(over.wait, 20)

    monkeypatch.setattr(Solving, "solve", told)
    monkeypatch.setattr(Solving, "_look", slow)
    yield begun, over
    over.set()


def test_closed_as_its_told_theres_no_browser(client, settings, add, looked_at):
    """The sheet's closed before Solve has got through: what it opens isn't left for nobody."""
    begun, over = looked_at
    with StandIn(settings.browser_dir, lambda v: v.captcha() or v.tapped()) as browser:
        state(client, job := add("a"), "ready")
        ask = {"json": {"ids": [job["id"]]}}
        with ThreadPoolExecutor() as pool:
            begun.clear()
            solving = pool.submit(client.post, "/api/jobs/solve", **ask)
            assert begun.wait(10)
            closing = pool.submit(client.post, "/api/jobs/solve/leave", **ask)
            time.sleep(0.3)
            over.set()
            assert (solving.result().status_code, closing.result().status_code) == (200, 204)
        time.sleep(0.5)
        assert state(client, job, "ready") and not browser.visits


def test_held_as_its_told_it_says_so(client, settings, add, looked_at):
    """Not that it's being solved, when it isn't."""
    begun, over = looked_at
    with StandIn(settings.browser_dir, lambda v: v.captcha() or v.tapped()) as browser:
        state(client, job := add("a"), "ready")
        with ThreadPoolExecutor() as pool:
            begun.clear()
            ask = {"json": {"ids": [job["id"]]}}
            solving = pool.submit(client.post, "/api/jobs/solve", **ask)
            assert begun.wait(10)
            client.post("/api/queue/pause")
            over.set()
            res = solving.result()
        assert (res.status_code, res.json()["detail"]) == (
            409,
            "The queue is paused: resume it first",
        )
        client.post("/api/queue/resume")
        time.sleep(0.3)
        assert state(client, job, "ready") and not browser.seen


def test_dl_ui_begins_none_as_it_stops(settings, registry, file_server):
    (settings.config_dir / PLUGINS / "other.json").write_text(json.dumps(OTHER))
    with contextlib.ExitStack() as stack:
        with TestClient(create_app(settings, registry)) as client:
            script = lambda v: v.captcha() or v.tapped()  # noqa: E731
            browser = stack.enter_context(StandIn(settings.browser_dir, script, room=1))
            urls = [file_server.url(path) for path in ("/stand/a", "/other/b")]
            one, two = (client.post("/api/jobs", json={"url": url}).json()[0] for url in urls)
            solve(client, one, two)
            until(client, one, lambda now: now["solve"].get("picture"))
            state(client, two, "told")
        with contextlib.closing(sqlite3.connect(settings.db_path)) as db:
            left = db.execute("SELECT status, attempts FROM jobs WHERE id = ?", (two["id"],))
            assert left.fetchall() == [("queued", 0)]
        assert len(browser.seen) == 1


def test_told_as_long_as_its_its_turn(client, settings, add, other):
    """Another that's put before it, or a pause, and it isn't any more: it's for the user to say
    again. Never two of a host's at once through a profile."""
    with StandIn(settings.browser_dir, lambda v: v.captcha() or v.tapped(), room=1) as browser:
        first, second = add("a"), add("b")
        solve(client, busy := other(), first)
        until(client, busy, lambda now: now["solve"].get("picture"))
        state(client, first, "told")
        client.post(f"/api/jobs/{second['id']}/next")
        state(client, first, "line")
        solve(client, second)
        client.post(f"/api/jobs/{second['id']}/pause")
        client.post(f"/api/jobs/{second['id']}/resume")
        state(client, second, "ready")
        client.post("/api/jobs/solve/leave", json={"ids": [busy["id"]]})
        time.sleep(0.5)
        assert len(browser.seen) == 1 and state(client, second, "ready")
        solve(client, second)
        until(client, second, lambda now: now["solve"].get("picture"))
        assert state(client, first, "line") and len(browser.seen) == 2


def test_closed_before_its_begun_or_once_its_answered(
    client, settings, file_server, add, monkeypatch
):
    """Closed at once, there's no browser; answered, or with nothing to answer, it goes on by
    itself."""
    monkeypatch.setattr("dlui.queue.solving.ALONE", 0.5)
    answered = threading.Event()

    def script(visit: Visit) -> None:
        if visit.order["link"].endswith("a.rar.html"):
            visit.captcha()
            visit.tapped()
            visit.captcha(None)
            visit.say("wait", seconds=60)
        else:  # (a host that asks for none)
            visit.say("wait", seconds=60, alone=True)
        assert answered.wait(20)
        visit.leads_to(file_server.url("/files/a.rar"))

    with StandIn(settings.browser_dir, script) as browser:
        job = add("a")
        for _ in range(2):  # (its run hardly under way)
            solve(client, job)
            client.post("/api/jobs/solve/leave", json={"ids": [job["id"]]})
            state(client, job, "ready")
        seen = len(browser.seen)
        solve(client, job)
        tap(client, job)
        for one in (job, add("b")):
            if one is not job:
                answered.clear()
                solve(client, one)
            now = until(client, one, lambda now: now["solve"].get("phase") == "countdown")["solve"]
            assert now["solved"] is True and "picture" not in now
            client.post("/api/jobs/solve/leave", json={"ids": [one["id"]]})
            answered.set()
            assert wait_job(client, one["id"])["status"] == "completed"
        assert len(browser.seen) == seen + 2


def test_a_plugin_that_goes_and_comes_back(client, settings, monkeypatch, add):
    """Without it, its downloads can be done by hand; with it, they go on."""
    monkeypatch.setattr("dlui.queue.solving.LOOK", 0.1)
    with StandIn(settings.browser_dir, ends("late")):
        state(client, job := add("a"), "ready")
        plugin = settings.config_dir / PLUGINS / "stand.json"
        text = plugin.read_text()
        plugin.write_text("{")
        client.post(f"/api/jobs/{job['id']}/pause")
        client.post(f"/api/jobs/{job['id']}/resume")
        said = state(client, job, "take")["solve"]
        assert said["by_hand"] and "why" not in said
        filehost = {tool["id"]: tool for tool in client.get("/api/tools").json()}["filehost"]
        assert (filehost["plugins"], filehost["loaded_plugins"]) == (["stand"], [])
        plugin.write_text(text)
        state(client, job, "ready")


def test_a_hosts_wait(client, settings, file_server, add):
    """Till it's over, the next one waits; "Retry now" goes by the host's word, not dl-ui's; it's
    kept for the next dl-ui; and another profile's address has none."""
    plugin(settings, between=3600)
    KNOWN.look(settings.config_dir)
    scripts = [
        solved(lambda visit: file_server.url("/files/a.rar")),
        ends("limit", text="Wait 90 s", seconds=90),
    ]
    with StandIn(settings.browser_dir, lambda visit: scripts.pop(0)(visit)):
        first, second = add("a"), add("b")
        solve(client, first)
        tap(client, first)
        assert wait_job(client, first["id"])["status"] == "completed"
        waits = state(client, second, "wait")
        left = datetime.fromisoformat(waits["solve"]["until"]) - datetime.now(UTC)
        assert 3500 < left.total_seconds() <= 3600
        client.post(f"/api/jobs/{second['id']}/next")
        solve(client, second)
        until(client, second, lambda now: "Wait 90 s" in log(client, second))
        waits = state(client, second, "wait")
        left = datetime.fromisoformat(waits["solve"]["until"]) - datetime.now(UTC)
        assert 80 < left.total_seconds() <= 91
        assert (waits["status"], waits["attempts"], waits["error"]) == ("queued", 0, None)


@pytest.mark.parametrize(
    ("config", "own", "seconds"),
    [
        (None, {}, 3600),
        ("wait-if-limited = 2h\n", {}, 7200),
        ("wait-if-limited = 2h\n", {"limit_wait": "900"}, 900),
    ],
)
def test_a_limit_that_gives_no_time(client, settings, add, config, own, seconds):
    """It's waited for as long as file-host's config says, an hour at first; or as the download's
    own option does."""
    if config:
        saved = client.put("/api/tools/filehost/config", json={"text": config})
        assert saved.status_code == 200, saved.text
    with StandIn(settings.browser_dir, ends("limit", text="Come back later")):
        solve(client, job := add("a", options={"filehost": own}))
        waits = state(client, job, "wait")
        left = datetime.fromisoformat(waits["solve"]["until"]) - datetime.now(UTC)
        assert seconds - 100 < left.total_seconds() <= seconds


def test_a_link_is_said_to_come_from_the_page_its_download_has(client, settings, add):
    page = "https://forum.example/topic/12?page=3"
    with StandIn(settings.browser_dir, ends("gone", text="File not found")) as container:
        for name, own in (("a", {}), ("b", {"referer": page})):
            solve(client, job := add(name, options={"filehost": own}))
            wait_job(client, job["id"])
        assert [visit.order["referer"] for visit in container.seen] == [None, page]


# --- a host that mostly asks for nothing ----------------------------------------------------------


@pytest.fixture
def alone(settings) -> None:
    """The stand-in host is one."""
    plugin(settings, alone=True)
    KNOWN.look(settings.config_dir)


def test_with_nothing_to_solve_they_start_by_themselves(client, settings, file_server, add, alone):
    """One after another, each once its host's wait is over; and in the queue's turn."""
    client.put("/api/settings", json={"max_active": 1})
    waits = [1.0]  # (the host's, before the second)

    def script(visit: Visit) -> None:
        if visit.order["link"].endswith("b.rar.html") and waits:
            return visit.ends("limit", text="Wait a second", seconds=waits.pop())
        visit.say("wait", seconds=1, alone=True)
        return visit.leads_to(file_server.url(f"/files/{visit.order['link'][-10:-5]}?size=5000"))

    slow = file_server.url("/files/slow.bin?size=900000&rate=600000")
    other = client.post("/api/jobs", json={"url": slow, "tool": "curl"}).json()[0]
    with StandIn(settings.browser_dir, script) as browser:
        first, second = add("a"), add("b")
        now = client.get(f"/api/jobs/{first['id']}").json()
        assert (now["status"], now["solve"], browser.seen) == ("queued", None, [])  # (as any other)
        assert state(client, second, "line")["solve"]["place"] == 2
        assert wait_job(client, other["id"])["status"] == "completed"
        for job in (first, second):
            done = wait_job(client, job["id"])
            assert (done["status"], done["attempts"]) == ("completed", 1), log(client, job)
        assert [visit.order["link"][-10:-9] for visit in browser.seen] == ["a", "b", "b"]
    assert "Host pages (automatic)" in log(client, first)


def test_a_captcha_that_comes_all_the_same(client, settings, file_server, add, alone, monkeypatch):
    """It waits for the user for a while; unanswered, no more of them are asked for, till one's
    solved. Then they start by themselves again."""
    monkeypatch.setattr("dlui.queue.solving.ALONE", 0.5)
    asks = [True, True, False]

    def script(visit: Visit) -> None:
        if asks.pop(0):
            visit.captcha()
            visit.tapped()
            visit.captcha(None)
        visit.leads_to(file_server.url(f"/files/{visit.order['link'][-10:-5]}?size=5000"))

    with StandIn(settings.browser_dir, script) as browser:
        first, second = add("a"), add("b")
        seen = until(client, first, lambda now: (now["solve"] or {}).get("picture"))["solve"]
        assert (seen["alone"], seen["solved"]) == (True, False)
        left = state(client, first, "ready")  # (nobody came)
        assert (left["status"], left["attempts"]) == ("queued", 0)
        assert "nobody was there" in log(client, first)
        time.sleep(1)
        assert len(browser.seen) == 1 and state(client, second, "line")
        solve(client, first)
        until(client, first, lambda now: (now["solve"] or {}).get("picture"))
        time.sleep(1)  # (longer than nobody's waited for: the user's there)
        tap(client, first)
        for job in (first, second):
            assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert len(browser.seen) == 3


def test_one_solved_as_its_file_comes_has_the_next_start(client, settings, file_server, add, alone):
    """The page goes on to the file at once, before anything's said of its captcha: it's solved."""

    def script(visit: Visit) -> None:
        if visit.order["link"].endswith("a.rar.html"):
            visit.captcha()
            visit.tapped()
        visit.leads_to(file_server.url(f"/files/{visit.order['link'][-10:-5]}?size=5000"))

    with StandIn(settings.browser_dir, script):
        first, second = add("a"), add("b")
        until(client, first, lambda now: (now["solve"] or {}).get("picture"))
        client.post("/api/jobs/solve", json={"ids": [first["id"]]})
        tap(client, first)
        for job in (first, second):
            assert wait_job(client, job["id"])["status"] == "completed", log(client, job)


def test_one_that_cant_start_yet_holds_up_no_other(client, settings, file_server, two, alone):
    """As its profile has as many downloads as it may: there's room for one browser alone, and
    another profile's gets it."""
    (away, _), _ = two
    client.put("/api/settings", json={"profile_max_active": {"direct": 1}, "max_active": 5})
    slow = file_server.url("/files/slow.bin?size=9000000&rate=300000")
    busy = client.post("/api/jobs", json={"url": slow, "tool": "curl"}).json()[0]
    until(client, busy, lambda now: now["status"] == "running")

    def script(visit: Visit) -> None:
        base, name = visit.order["link"].split("/stand/")
        visit.leads_to(f"{base}/files/{name.split('/')[0]}.rar?size=5000")

    def add(url: str, proxy: str) -> dict:
        return client.post("/api/jobs", json={"url": url, "proxy": proxy}).json()[0]

    with StandIn(settings.browser_dir, script, room=1) as browser:
        first = add(file_server.url("/stand/a/a.rar.html"), "direct")
        second = add("http://stand.test/stand/b/b.rar.html", away)
        assert wait_job(client, second["id"])["status"] == "completed", log(client, second)
        assert client.get(f"/api/jobs/{first['id']}").json()["status"] == "queued"
        assert len(browser.seen) == 1
        client.post(f"/api/jobs/{busy['id']}/cancel")
        assert wait_job(client, first["id"])["status"] == "completed", log(client, first)


def test_one_thats_to_be_tried_again_holds_up_no_other(
    client, settings, file_server, add, alone, monkeypatch
):
    """The next of its host's goes meanwhile; it goes itself, once it's to be."""
    monkeypatch.setattr(runs, "RETRIES", (1, 6))
    with StandIn(settings.browser_dir, lambda visit: visit.told.get(timeout=20)) as browser:
        first = add("a")
        until(client, first, lambda now: browser.seen)
    until(client, first, lambda now: now["retry_at"])  # (the browser went away)

    def script(visit: Visit) -> None:
        visit.leads_to(file_server.url(f"/files/{visit.order['link'][-10:-5]}?size=5000"))

    with StandIn(settings.browser_dir, script) as browser:
        second = add("b")
        assert wait_job(client, second["id"])["status"] == "completed", log(client, second)
        now = client.get(f"/api/jobs/{first['id']}").json()
        assert (now["status"], now["solve"], bool(now["retry_at"])) == ("queued", None, True)
        assert wait_job(client, first["id"])["status"] == "completed", log(client, first)
        assert len(browser.seen) == 2


def test_the_user_comes_to_a_captcha_thats_there(
    client, settings, file_server, add, alone, monkeypatch
):
    monkeypatch.setattr("dlui.queue.solving.ALONE", 1.0)
    to = file_server.url("/files/a.rar")
    with StandIn(settings.browser_dir, solved(lambda visit: to)) as browser:
        job = add("a")
        until(client, job, lambda now: (now["solve"] or {}).get("picture"))
        res = client.post("/api/jobs/solve", json={"ids": [job["id"]]})
        assert res.json() == {"solving": [job["id"]]}
        assert until(client, job, lambda now: not now["solve"]["alone"])["solve"]["picture"]
        time.sleep(1.5)
        tap(client, job)
        assert wait_job(client, job["id"])["status"] == "completed"
        assert len(browser.seen) == 1


def test_a_captcha_thats_left_waits_a_while_for_the_user_to_come_back(
    client, settings, file_server, add, monkeypatch
):
    """Its window closed, its browser stays open as long as one that nobody has come to, and says
    so; they find it as it was, and it closes if they don't come."""
    monkeypatch.setattr("dlui.queue.solving.ALONE", 1.5)
    to = file_server.url("/files/a.rar")
    with StandIn(settings.browser_dir, solved(lambda visit: to)) as browser:
        solve(client, job := add("a"))
        there = until(client, job, lambda now: now["solve"].get("picture"))["solve"]
        assert (there["alone"], there["left"]) == (False, None)
        ids = {"ids": [job["id"]]}
        client.post("/api/jobs/solve/leave", json=ids)
        left = until(client, job, lambda now: now["solve"]["alone"])["solve"]
        assert left["picture"] and 0 < left["left"] <= 1.5
        assert client.post("/api/jobs/solve", json=ids).json() == {"solving": ids["ids"]}
        time.sleep(2)
        now = until(client, job, lambda now: not now["solve"]["alone"])["solve"]
        assert (now["picture"], now["left"], len(browser.seen)) == (there["picture"], None, 1)
        client.post("/api/jobs/solve/leave", json=ids)
        assert state(client, job, "ready")["attempts"] == 0
        assert "nobody was there" in log(client, job)


def test_the_users_hand_goes_to_a_browser_that_asks_for_a_captcha(
    client, settings, file_server, add
):
    """Anywhere on its screen, as they watch it; not before there's one, nor once it's solved."""
    hears: list[dict] = []
    asks, over = threading.Event(), threading.Event()

    def script(visit: Visit) -> None:
        visit.say("wait", seconds=30)
        asks.wait(10)
        visit.captcha()
        hears.append(visit.heard("mouse"))
        visit.captcha(None)
        over.wait(10)
        visit.leads_to(file_server.url("/files/a.rar"))

    with StandIn(settings.browser_dir, script):
        solve(client, job := add("a"))
        until(client, job, lambda now: now["solve"].get("phase") == "countdown")
        screen, did = f"/api/jobs/{job['id']}/screen", {"did": [{"mouse": [70, 30, True, 0]}]}
        assert client.post(screen, json=did).status_code == 409
        asks.set()
        until(client, job, lambda now: now["solve"].get("picture"))
        assert client.post(screen, json=did).status_code == 204
        until(client, job, lambda now: not now["solve"].get("picture"))
        assert client.post(screen, json=did).status_code == 409
        over.set()
        assert wait_job(client, job["id"])["status"] == "completed"
    assert [(did["x"], did["y"], did["down"]) for did in hears] == [(70, 30, True)]


def test_at_another_address_they_start_by_themselves_again(
    client, settings, add, alone, monkeypatch
):
    """That host's captcha went unanswered at the one its profile led to before."""
    monkeypatch.setattr("dlui.queue.solving.ALONE", 0.3)
    with (
        Socks5Proxy() as first,
        Socks5Proxy() as second,
        StandIn(settings.browser_dir, lambda visit: visit.captcha() or visit.tapped()) as browser,
    ):
        given = {"name": "Away", "url": first.url()}
        away = client.post("/api/proxies", json=given).json()["id"]
        state(client, job := add("a", proxy=away), "ready")
        assert len(browser.seen) == 1
        res = client.put(f"/api/proxies/{away}", json={**given, "url": second.url()})
        assert res.status_code == 200, res.text
        until(client, job, lambda now: len(browser.seen) == 2)
        state(client, job, "ready")


def test_a_browser_that_goes_as_nobodys_there_is_a_failed_try(client, settings, add, alone):
    """Tried again as any other download is: not at once, over and over."""
    with StandIn(settings.browser_dir, lambda visit: visit.told.get(timeout=20)) as browser:
        job = add("a")
        until(client, job, lambda now: (now["solve"] or {}).get("state") == "going")
        until(client, job, lambda now: browser.seen)
    again = until(client, job, lambda now: now["retry_at"])
    assert (again["status"], again["error"]) == ("queued", "dl-ui's browser disconnected")


# --- how else it ends -----------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["gone", "refused"])
def test_what_the_host_wont_give_fails_for_good(client, settings, add, how):
    with StandIn(settings.browser_dir, ends(how, text="File  not\nfound")):
        solve(client, job := add("a"))
        failed = wait_job(client, job["id"])
    assert (failed["status"], failed["error"]) == ("failed", "Stand: File not found")
    assert failed["retry_at"] is None and failed["solve"] is None


def test_a_page_it_doesnt_know_is_kept(client, settings, add):
    """The browser's failed at it: its page can be had, to mend the plugin by; a retry asks for the
    captcha again."""
    page = {"address": "https://stand.test/new", "title": "New look", "status": 200}
    ended = {"why": "free: nothing to press", "page": page, "html": "<p>New look"}
    png = "iVBORw0KGgo="

    def script(visit: Visit) -> None:
        visit.say("pressed", step="first")
        visit.ends("failed", **ended, picture=png)

    with StandIn(settings.browser_dir, script):
        solve(client, job := add("a"))
        failed = wait_job(client, job["id"])
        assert (failed["status"], failed["stats"]["page"]) == ("failed", True)
        assert failed["error"] == "Host page: free: nothing to press"
        res = client.get(f"/api/jobs/{job['id']}/page")
        assert res.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(res.content)) as pack:
            assert sorted(pack.namelist()) == ["page.html", "page.json", "page.png"]
            assert pack.read("page.html") == b"<p>New look"
            said = json.loads(pack.read("page.json"))
        assert (said["address"], said["steps"], said["host"]) == (
            page["address"],
            ["first"],
            "stand",
        )
        assert said["plugin"]["steps"] == PLUGIN["steps"] and said["link"] == job["url"]
        client.post(f"/api/jobs/{job['id']}/retry")
        state(client, job, "ready")
    assert client.get(f"/api/jobs/{add('b')['id']}/page").status_code == 404


def test_half_a_letter_from_a_page_does_no_harm(client, settings, add):
    """As a page's script leaves one, cutting a text short in the middle of an emoji: no UTF-8 has
    it, so neither the database nor a file would."""
    half = "New \ud83d"

    def script(visit: Visit) -> None:
        visit.say("title", text=half)
        visit.say("pressed", step=half)
        page = {"address": "https://stand.test/new", "title": half, "status": 200}
        visit.ends("failed", why="nothing to press", page=page, html=f"<p>{half}")

    url = "http://127.0.0.1:9/other/0"
    (settings.config_dir / PLUGINS / "other.json").write_text(json.dumps(OTHER))
    KNOWN.look(settings.config_dir)
    with StandIn(settings.browser_dir, script):
        solve(client, job := client.post("/api/jobs", json={"url": url}).json()[0])
        failed = wait_job(client, job["id"])
    assert (failed["status"], failed["title"]) == ("failed", "New ?"), failed
    assert failed["error"] == "Host page: nothing to press"
    res = client.get(f"/api/jobs/{job['id']}/page")
    with zipfile.ZipFile(io.BytesIO(res.content)) as pack:
        assert pack.read("page.html").decode() == "<p>New ?"


def test_nobody_there_to_solve_it(client, settings, add):
    """Too late, it's to be solved again, and no more are asked for."""

    def script(visit: Visit) -> None:
        visit.captcha(seconds=0.1)
        time.sleep(0.1)
        visit.ends("late")

    with StandIn(settings.browser_dir, script) as browser:
        solve(client, job := add("a"))
        until(client, job, lambda now: "not answered in time" in log(client, job))
        again = state(client, job, "ready")
        assert (again["status"], again["attempts"], len(browser.seen)) == ("queued", 0, 1)
        assert again["solve"]["why"] == "the captcha was not answered in time"


def test_the_browser_comes_and_goes(client, settings, add, monkeypatch):
    monkeypatch.setattr("dlui.queue.solving.ALONE", 0.5)
    job = add("a")
    assert state(client, job, "off")["solve"]["why"] == "Browser not running"
    res = client.post("/api/jobs/solve", json={"ids": [job["id"]]})
    assert (res.status_code, res.json()["detail"]) == (503, "dl-ui's browser is not running")
    with StandIn(settings.browser_dir, lambda visit: visit.captcha() or visit.tapped()):
        solve(client, job)
        until(client, job, lambda now: now["solve"].get("picture"))
    off = state(client, job, "off")  # (it went away as it was solved: no failed try)
    assert (off["status"], off["attempts"]) == ("queued", 0)
    for its, why in (("3.0", "dl-ui out of date"), (None, "Browser out of date")):  # (None: 3.9's)
        with StandIn(settings.browser_dir, ends("late"), version=its):
            until(client, job, lambda now, why=why: now["solve"]["why"] == why)
    with StandIn(settings.browser_dir, ends("late"), problem="it has no memory"):
        until(client, job, lambda now: now["solve"]["why"] == "It has no memory")
    with StandIn(settings.browser_dir, lambda visit: visit.captcha() or visit.tapped()):
        assert state(client, job, "ready")["solve"]["why"] == "dl-ui's browser disconnected"
        solve(client, job)
        until(client, job, lambda now: now["solve"].get("picture"))
        client.post("/api/jobs/solve/leave", json={"ids": [job["id"]]})
        assert "why" not in state(client, job, "ready")["solve"]  # (the user knows)


def test_why_is_of_the_last_time_alone(client, settings, add, other):
    """Told to be solved again, and the browser gone before it began: not that it was too late."""
    with StandIn(settings.browser_dir, ends("late")):
        solve(client, job := add("a"))
        until(client, job, lambda now: "not answered in time" in log(client, job))
        assert state(client, job, "ready")["solve"]["why"] == "the captcha was not answered in time"
    script = lambda v: v.captcha() or v.tapped()  # noqa: E731
    with StandIn(settings.browser_dir, script, room=1):
        solve(client, busy := other(), job)
        until(client, busy, lambda now: now["solve"].get("picture"))
        state(client, job, "told")
    with StandIn(settings.browser_dir, script):
        assert "answered" not in state(client, job, "ready")["solve"].get("why", "")


def test_the_browser_goes_as_ones_to_begin(client, settings, add, monkeypatch):
    """While its exit's address was looked up: it's to be solved again once there's a browser,
    not waited for till the end of time."""
    looks, gone = threading.Event(), threading.Event()

    async def look(*_: Any) -> dict:
        looks.set()
        await asyncio.to_thread(gone.wait, 20)
        return {}

    monkeypatch.setattr("dlui.queue.solving.check_proxy", look)
    with StandIn(settings.browser_dir, ends("late")):
        solve(client, job := add("a"))
        assert looks.wait(20)
    until(client, add("b"), lambda now: (now["solve"] or {}).get("state") == "off")
    gone.set()
    assert state(client, job, "off")["attempts"] == 0
    assert "disconnected" in log(client, job)


def test_settings_say_how_the_browser_is(client, settings):
    """Each part with its version, and which of them is what's wrong: its image isn't of dl-ui's
    version (one of dl-ui 3.9's doesn't say of which it is), or its Firefox is old."""
    tool = client.app.state.services.registry.get("filehost")

    def said() -> tuple:
        now = tool.status()
        parts = [(part["name"], part["version"], part["wrong"]) for part in now["parts"]]
        return parts, now["wrong"], now["problem"] is None

    assert said() == ([("browser", None, True), ("Firefox", None, True)], False, False)
    mine, new, firefox = the_browser.VERSION, "3.0", ("Firefox", "162.0.2", False)
    for hello, *expected in (
        ({}, [("browser", mine, False), firefox], False, True),
        ({"version": None}, [("browser", "1.x", True), firefox], False, False),
        ({"version": new}, [("browser", new, False), firefox], True, False),
        ({"problem": "it has no memory"}, [("browser", mine, True), firefox], False, False),
        ({"built": "2020-01-01"}, [("browser", mine, False), ("Firefox", *firefox[1:2], True)],
         False, False),
    ):  # fmt: skip
        with StandIn(settings.browser_dir, ends("late"), **hello):
            deadline = time.monotonic() + 10
            while (now := said()) != tuple(expected):
                assert time.monotonic() < deadline, (hello, now)
                time.sleep(0.01)


# --- its link -------------------------------------------------------------------------------------


def test_paused_it_carries_on_with_its_link(client, settings, file_server, add):
    """No other captcha: it's asked for the rest, from a little before."""
    file = file_server.url("/files/a.rar?size=6000000&pause=5000000")
    with StandIn(settings.browser_dir, solved(lambda visit: file)) as browser:
        solve(client, job := add("a"))
        tap(client, job)
        until(client, job, lambda now: now["stats"].get("bytes_done") == 5_000_000)
        client.post(f"/api/jobs/{job['id']}/pause")
        paused = until(client, job, lambda now: now["status"] == "paused")
        assert paused["solve"] is None and paused["resumable"] is True
        file_server.held.set()
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert len(browser.seen) == 1
    asked = [h.get("Range") for _, path, h in file_server.requests if path.startswith("/files/a.")]
    assert asked == [None, f"bytes={5_000_000 - (1 << 20)}-"]
    assert "checked the last 1,048,576 bytes already downloaded: all match" in log(client, job)
    assert saved(settings, "a.rar").read_bytes() == make_payload("a.rar", 6000000)


@pytest.mark.parametrize("how", ["by itself", "by hand"])
def test_broken_off_it_carries_on_with_its_link(
    client, settings, file_server, add, monkeypatch, how
):
    """Its file broken off, it's tried again by its link, for the rest: by itself, or by hand once
    it's failed. No other captcha."""
    monkeypatch.setattr(runs, "RETRIES", (1, 1) if how == "by itself" else (0, 1))
    file = file_server.url("/files/a.rar?size=6000000&drop=5000000")
    with StandIn(settings.browser_dir, solved(lambda visit: file)) as browser:
        solve(client, job := add("a"))
        tap(client, job)
        if how == "by hand":
            assert wait_job(client, job["id"])["status"] == "failed", log(client, job)
            client.post(f"/api/jobs/{job['id']}/retry")
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert len(browser.seen) == 1
    asked = [h.get("Range") for _, path, h in file_server.requests if path.startswith("/files/a.")]
    assert asked == [None, f"bytes={5_000_000 - (1 << 20)}-"]
    assert saved(settings, "a.rar").read_bytes() == make_payload("a.rar", 6000000)


def test_dl_ui_started_again_carries_on_with_its_link(settings, registry, file_server):
    """dl-ui stopped as its file comes: started again, it asks for the rest by its link, with no
    other captcha."""
    file = file_server.url("/files/a.rar?size=6000000&pause=5000000")
    script = solved(lambda visit: file)
    with (
        TestClient(create_app(settings, registry)) as client,
        StandIn(settings.browser_dir, script),
    ):
        job = client.post("/api/jobs", json={"url": file_server.url("/stand/a/a.rar.html")}).json()[
            0
        ]
        solve(client, job)
        tap(client, job)
        until(client, job, lambda now: now["stats"].get("bytes_done") == 5_000_000)
    file_server.held.set()
    KNOWN.look(settings.config_dir / "none")  # (as in a new process: no plugin is loaded yet)
    same_key.cache_clear()
    with (
        TestClient(create_app(settings, registry)) as client,
        StandIn(settings.browser_dir, script) as browser,
    ):  # (started again)
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert browser.seen == []
    asked = [h.get("Range") for _, path, h in file_server.requests if path.startswith("/files/a.")]
    assert asked == [None, f"bytes={5_000_000 - (1 << 20)}-"]
    assert saved(settings, "a.rar").read_bytes() == make_payload("a.rar", 6000000)


@pytest.mark.parametrize("how", ["pause", "hold", "restart"])
def test_stopped_just_as_its_file_is_saved_it_is_done(
    settings, registry, file_server, monkeypatch, how
):
    """A pause, a hold of the queue or a stop of dl-ui that comes between the end of its tool and
    its own. Run again, it would need another captcha, and save its file a second time."""
    get = runs.Run._get

    async def told_then(run: runs.Run) -> Any:
        ended = await get(run)
        if how == "restart":
            run.manager.stopping = True
            run.stop()
        else:
            getattr(run, how)()
        return ended

    monkeypatch.setattr(runs.Run, "_get", told_then)
    file, rar = file_server.url("/files/a.rar?size=300000"), saved(settings, "a.rar")
    with (
        TestClient(create_app(settings, registry)) as client,
        StandIn(settings.browser_dir, solved(lambda visit: file)),
    ):
        body = {"url": file_server.url("/stand/a/a.rar.html")}
        solve(client, job := client.post("/api/jobs", json=body).json()[0])
        tap(client, job)
        until(client, job, lambda now: rar.is_file() and now["status"] != "running")
    with TestClient(create_app(settings, registry)) as client:
        now = client.get(f"/api/jobs/{job['id']}").json()
    assert (now["status"], now["progress"], now["attempts"]) == ("completed", 100.0, 1)


def test_a_links_file_belongs_to_one_download(client, settings, file_server, add, monkeypatch):
    """A second download of a link fails at once, for good, while the first one has a partial file:
    no captcha, no request, nothing written. Once the first is removed, a retry carries on from the
    partial file. Once a download is complete, the link is free again."""

    def asked() -> list[str | None]:
        return [h.get("Range") for _, path, h in file_server.requests if "/files/" in path]

    monkeypatch.setattr(runs, "RETRIES", (0, 1))
    file = file_server.url("/files/a.rar?size=6000000&drop=5000000")
    with StandIn(settings.browser_dir, solved(lambda visit: file)) as browser:
        solve(client, first := add("a"))
        tap(client, first)
        assert wait_job(client, first["id"])["status"] == "failed", log(client, first)
        [part] = settings.download_dir.rglob("*.part")
        was = part.read_bytes()
        monkeypatch.setattr(runs, "RETRIES", (3, 1))
        second = wait_job(client, add("a")["id"])
        assert (second["status"], second["attempts"]) == ("failed", 1), log(client, second)
        assert second["why"] == "Another download has this link"
        assert len(browser.seen) == 1 and asked() == [None] and part.read_bytes() == was
        client.delete(f"/api/jobs/{first['id']}")
        client.post(f"/api/jobs/{second['id']}/retry")
        solve(client, second)
        tap(client, second)
        assert wait_job(client, second["id"])["status"] == "completed", log(client, second)
        file = saved(settings, "a.rar")
        assert file.read_bytes() == make_payload("a.rar", 6000000)
        file.unlink()  # (else a third download would have it at once)
        state(client, add("a"), "ready")
    assert asked() == [None, f"bytes={len(was) - (1 << 20)}-"]


def test_a_cancelled_downloads_file_goes_to_the_next(client, settings, file_server, add):
    """The next download of its link, however that is written, carries on from its partial file,
    and keeps it when the cancelled one is removed."""
    file = file_server.url("/files/a.rar?size=6000000&pause=2000000")
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        solve(client, first := add("a"))
        tap(client, first)
        until(client, first, lambda now: now["stats"].get("bytes_done") == 2_000_000)
        client.post(f"/api/jobs/{first['id']}/cancel")
        until(client, first, lambda now: now["status"] == "cancelled")
        [part] = settings.download_dir.rglob("*.part")
        url = first["url"] + "?again=1"
        solve(client, second := client.post("/api/jobs", json={"url": url}).json()[0])
        tap(client, second)
        until(client, second, lambda now: (now["stats"].get("bytes_done") or 0) > 2_500_000)
        client.post(f"/api/jobs/{second['id']}/pause")
        until(client, second, lambda now: now["status"] == "paused")
        assert client.delete(f"/api/jobs/{first['id']}").status_code == 204
        assert list(settings.download_dir.rglob("*.part")) == [part]
        file_server.held.set()
        client.post(f"/api/jobs/{second['id']}/resume")
        assert wait_job(client, second["id"])["status"] == "completed", log(client, second)
    assert saved(settings, "a.rar").read_bytes() == make_payload("a.rar", 6000000)
    asked = [h.get("Range") for _, path, h in file_server.requests if "/files/" in path]
    assert asked[0] is None and len(asked) == 3 and all(asked[1:])


def test_its_file_is_listed_and_played_as_it_comes(client, settings, file_server):
    """Its file, listed as it comes, by the name it'll have (not its part's), plays as far as it's
    there, its end fetched once, asked for as the file was: with the download paused, as the host
    serves one connection at a time. Paused by the user, it has that end when it resumes. Saved,
    it's the same one, downloaded."""
    whole = video(20, index_last=True)
    file = file_server.url("/given/clip.mp4?single=1&pause=200000")
    file_server.given["/given/clip.mp4"] = whole
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        url = file_server.url("/stand/c/clip.mp4.html")
        job = client.post("/api/jobs", json={"url": url}).json()[0]
        solve(client, job)
        tap(client, job)
        coming = until(client, job, lambda now: (now["listing"] or {}).get("state") == "ready")
        assert coming["status"] == "running" and coming["stats"]["downloading"] == [job["url"]]
        items = f"/api/jobs/{job['id']}/items"
        [item] = client.get(items).json()
        assert (item["name"], item["done"]) == ("clip.mp4", False)
        url = f"{items}/{item['idx']}/file"
        half = client.get(url)
        assert (half.status_code, half.headers["content-type"]) == (200, "video/mp4")
        assert 0 < len(half.content) < len(whole) and whole.startswith(half.content)
        assert client.head(url).headers["x-whole"] == str(len(whole))
        client.post(f"/api/jobs/{job['id']}/pause")
        until(client, job, lambda now: now["status"] == "paused")
        client.post(f"/api/jobs/{job['id']}/resume")
        until(client, job, lambda now: client.head(url).headers.get("x-whole") == str(len(whole)))
        part = {"params": {"size": len(whole)}, "headers": {"Range": f"bytes={len(whole) - 99}-"}}
        assert client.get(url, **part).content == whole[-99:]
        file_server.held.set()
        done = wait_job(client, job["id"])
        assert (done["status"], done["attempts"]) == ("completed", 1), log(client, job)
        assert not list(settings.cache_dir.glob("*/ends/*"))
    [saved] = client.get(items).json()
    assert (saved["idx"], saved["done"], saved["size"]) == (item["idx"], True, len(whole))
    assert (settings.download_dir / done["files"][0]).read_bytes() == whole
    asked = [h for _, path, h in file_server.requests if path.startswith("/given/")]
    assert len({(h["User-Agent"], h["Accept"], h["Cookie"]) for h in asked}) == 1
    first, end, *rest = [h.get("Range") for h in asked]
    assert first is None and end.endswith("-") and rest and not any(rest)  # (its end once)
    assert file_server.broken == []


@pytest.mark.parametrize("server", ["noranges=1", "refuse=300000"])
def test_a_download_goes_on_without_the_end_of_its_file(client, settings, file_server, server):
    """No end is requested from a host that can't resume the download. One that refuses the end
    isn't asked for it again."""
    whole = video(20, index_last=True)
    file = file_server.url(f"/given/clip.mp4?single=1&pause=200000&{server}")
    file_server.given["/given/clip.mp4"] = whole
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        url = file_server.url("/stand/c/clip.mp4.html")
        job = client.post("/api/jobs", json={"url": url}).json()[0]
        solve(client, job)
        tap(client, job)
        for _ in range(2):
            until(client, job, lambda now: (now["listing"] or {}).get("state") == "ready")
            until(client, job, lambda now: now["stats"].get("bytes_done") == 200_000)
            assert "x-whole" not in opened(client, job).headers
            if server == "noranges=1":
                break
            client.post(f"/api/jobs/{job['id']}/pause")
            until(client, job, lambda now: now["status"] == "paused")
            client.post(f"/api/jobs/{job['id']}/resume")
        file_server.held.set()
        done = wait_job(client, job["id"])
        assert (done["status"], done["attempts"]) == ("completed", 1), log(client, job)
    assert (settings.download_dir / done["files"][0]).read_bytes() == whole
    asked = [h.get("Range") for _, path, h in file_server.requests if path.startswith("/given/")]
    assert len([part for part in asked if part]) == (server != "noranges=1")
    assert file_server.broken == []
    assert ("could not fetch the end" in log(client, job)) == (server != "noranges=1")


def test_a_host_that_never_resumes(client, settings, file_server):
    """Its plugin says so, as its server says that it can. A download is not paused for its file's
    end, and always asks for the whole file: paused, by the same link; once that's dead, or for a
    download added again after a cancel, by a new one, its captcha solved."""
    plugin(settings, no_resume=True)
    whole, most, visits = video(20, index_last=True), 2 << 20, itertools.count()
    at = int.from_bytes(whole[:4])  # (after its first box: 2 MB of nothing, to stop in)
    whole = whole[:at] + most.to_bytes(4) + b"free" + bytes(most - 8) + whole[at:]
    file_server.given |= {f"/given/{n}.mp4": whole for n in range(3)}

    def link(visit: Visit) -> str:
        return file_server.url(f"/given/{next(visits)}.mp4?single=1&pause=1500000")

    def asked() -> list[tuple[str, str | None]]:
        files = [(path, h) for _, path, h in file_server.requests if path.startswith("/given/")]
        return [(path[7], h.get("Range")) for path, h in files]

    def comes(times: int) -> None:
        """Its file comes, asked for as often as that by now, and its end isn't."""
        until(client, job, lambda now: len(asked()) == times)
        until(client, job, lambda now: now["stats"].get("bytes_done") == 1_500_000)
        until(client, job, lambda now: (now["listing"] or {}).get("state") == "ready")
        assert "x-whole" not in opened(client, job).headers

    def pause_and_resume() -> None:
        client.post(f"/api/jobs/{job['id']}/pause")
        until(client, job, lambda now: now["status"] == "paused")
        client.post(f"/api/jobs/{job['id']}/resume")

    body = {"url": file_server.url("/stand/c/clip.mp4.html")}
    with StandIn(settings.browser_dir, solved(link)):
        job = client.post("/api/jobs", json=body).json()[0]
        assert job["resumable"] is False
        solve(client, job)
        tap(client, job)
        comes(1)
        assert "the host cannot resume" in log(client, job)
        pause_and_resume()
        comes(2)
        file_server.refused["/given/0.mp4"] = 403
        pause_and_resume()
        solve(client, job)
        tap(client, job)
        comes(4)
        client.post(f"/api/jobs/{job['id']}/cancel")
        until(client, job, lambda now: now["status"] == "cancelled")
        job = client.post("/api/jobs", json=body).json()[0]
        solve(client, job)
        tap(client, job)
        comes(5)
        file_server.held.set()
        done = wait_job(client, job["id"])
    assert done["status"] == "completed", log(client, job)
    assert (settings.download_dir / done["files"][0]).read_bytes() == whole
    assert asked() == [("0", None), ("0", None), ("0", None), ("1", None), ("2", None)]
    assert file_server.broken == []


def test_the_end_of_its_file_purged_as_its_paused_is_fetched_once_more(
    client, settings, file_server, monkeypatch
):
    monkeypatch.setattr(queue_ends, "AFTER", 0.0)
    file = file_server.url("/given/clip.mp4?single=1&pause=200000")
    file_server.given["/given/clip.mp4"] = video(20, index_last=True)

    def kept() -> list[bytes]:
        return [end.read_bytes() for end in settings.cache_dir.glob("*/ends/[!.]*")]

    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        url = file_server.url("/stand/c/clip.mp4.html")
        job = client.post("/api/jobs", json={"url": url}).json()[0]
        solve(client, job)
        tap(client, job)
        until(client, job, lambda now: kept())
        client.post(f"/api/jobs/{job['id']}/pause")
        until(client, job, lambda now: now["status"] == "paused")
        was = kept()
        assert client.delete("/api/storage/ends").status_code == 204
        assert was and not kept()
        client.post(f"/api/jobs/{job['id']}/resume")
        until(client, job, lambda now: kept() == was)
        file_server.held.set()
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)


def test_paused_while_the_end_of_its_file_is_fetched(client, settings, file_server, monkeypatch):
    """It's paused at once: the fetch is given up, not waited for."""

    async def never(*_: Any, **__: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(queue_ends, "AFTER", 0.0)
    monkeypatch.setattr(previews, "fetch_part", never)
    file = file_server.url("/given/clip.mp4?pause=200000")
    file_server.given["/given/clip.mp4"] = video(20, index_last=True)
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        url = file_server.url("/stand/c/clip.mp4.html")
        job = client.post("/api/jobs", json={"url": url}).json()[0]
        solve(client, job)
        tap(client, job)
        until(client, job, lambda now: "paused to fetch the end of the file" in log(client, job))
        client.post(f"/api/jobs/{job['id']}/pause")
        until(client, job, lambda now: now["status"] == "paused")


def test_resumed_with_its_link_it_waits_as_others_do(
    client, settings, file_server, add, monkeypatch
):
    """In the queue's line, not its host's: that's what its card says, and so the pages open."""
    file = file_server.url("/files/a.rar?size=2000000&rate=500000")
    slow = file_server.url("/files/slow.bin?size=9000000&rate=600000")
    client.put("/api/settings", json={"max_active": 1})
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        solve(client, job := add("a"))
        tap(client, job)
        until(client, job, lambda now: (now["stats"].get("bytes_done") or 0) > 400_000)
        client.post(f"/api/jobs/{job['id']}/pause")
        until(client, job, lambda now: now["status"] == "paused")
        busy = client.post("/api/jobs", json={"url": slow, "tool": "curl"}).json()[0]
        until(client, busy, lambda now: now["status"] == "running")
        bus = client.app.state.services.manager.bus
        shown, publish = [], bus.publish
        monkeypatch.setattr(bus, "publish", lambda *said: shown.append(said) or publish(*said))
        client.post(f"/api/jobs/{job['id']}/resume")
        assert state(client, job, None)["status"] == "queued"
        time.sleep(0.3)
        last = [said for topic, said in shown if topic == "job" and said["id"] == job["id"]][-1]
        assert (last["status"], last["solve"]) == ("queued", None)


def test_paused_as_its_captcha_waits(client, settings, add):
    with StandIn(settings.browser_dir, lambda visit: visit.captcha() or visit.tapped()) as browser:
        solve(client, job := add("a"))
        until(client, job, lambda now: now["solve"].get("picture"))
        client.post(f"/api/jobs/{job['id']}/pause")
        paused = until(client, job, lambda now: now["status"] == "paused")
        assert (paused["solve"], paused["error"]) == (None, None)
        until(client, job, lambda now: not browser.visits)
        client.post(f"/api/jobs/{job['id']}/resume")
        state(client, job, "ready")


def test_one_at_its_captcha_among_the_running_tasks(client, settings, add):
    """As a download, by what it's at; the next in its line, as one in line. Stopped from there,
    it's paused, and its browser goes."""

    def tasks() -> dict[str, list[str]]:
        jobs = [job for profile in client.get("/api/tasks").json() for job in profile["jobs"]]
        assert {group["kind"] for job in jobs for group in job["groups"]} <= {"download"}
        return {job["id"]: [t["what"] for t in job["groups"][0]["tasks"]] for job in jobs}

    with StandIn(settings.browser_dir, lambda visit: visit.captcha() or visit.tapped()) as browser:
        solve(client, first := add("a"))
        second = add("b")
        until(client, first, lambda now: now["solve"].get("picture"))
        state(client, second, "line")
        assert tasks() == {first["id"]: ["Captcha needed"], second["id"]: [""]}
        client.post("/api/tasks/stop", json={"job": first["id"], "kind": "download"})
        paused = until(client, first, lambda now: now["status"] == "paused")
        assert (paused["solve"], paused["error"]) == (None, None)
        until(client, first, lambda now: not browser.visits)
        state(client, second, "ready")
        assert tasks() == {second["id"]: [""]}


def test_a_link_thats_dead(client, settings, file_server, add):
    """One that never led to its file fails; one that did, before a pause, takes another captcha."""
    page = file_server.url("/page")
    files = [page, file_server.url("/files/b.rar?size=2000000&rate=500000&refuse=1")]
    with StandIn(settings.browser_dir, solved(lambda visit: files.pop(0))):
        solve(client, job := add("a"))
        tap(client, job)
        failed = wait_job(client, job["id"])
        assert failed["status"] == "failed" and "Hello" in failed["error"], failed
        client.post(f"/api/jobs/{job['id']}/cancel")

        solve(client, other := add("b"))
        tap(client, other)
        until(client, other, lambda now: (now["stats"].get("bytes_done") or 0) > 400_000)
        client.post(f"/api/jobs/{other['id']}/pause")
        until(client, other, lambda now: now["status"] == "paused")
        link = settings.jobs_dir / other["id"] / "link.json"
        kept = json.loads(link.read_text())
        link.write_text(json.dumps({**kept, "url": page}))  # (it leads there from now on)
        client.post(f"/api/jobs/{other['id']}/resume")
        again = state(client, other, "ready")
        assert (again["status"], again["attempts"], again["error"]) == ("queued", 0, None)
        assert not link.exists()


def test_a_file_saved_before_takes_no_captcha(client, settings, file_server, add):
    with StandIn(settings.browser_dir, solved(lambda visit: file_server.url("/files/a.rar"))) as b:
        solve(client, job := add("a"))
        tap(client, job)
        assert wait_job(client, job["id"])["status"] == "completed"
        client.delete(f"/api/jobs/{job['id']}")
        assert wait_job(client, add("a")["id"])["status"] == "completed"
        assert len(b.seen) == 1
        saved(settings, "a.rar").unlink()
        client.delete(f"/api/jobs/{client.get('/api/jobs').json()[0]['id']}")
        state(client, add("a"), "ready")


# --- its profile ----------------------------------------------------------------------------------


@pytest.fixture
def two(client, file_server):
    """Two proxies, each of a profile's: they alone know the stand-in host by its name."""
    known = {"hosts": ("stand.test",), "ports": {80: file_server.port}}
    with Socks5Proxy(**known) as a, Socks5Proxy(**known) as b:
        ids = []
        for name, proxy in (("A", a), ("B", b)):
            res = client.post("/api/proxies", json={"name": name, "url": proxy.url()})
            ids.append(res.json()["id"])
        yield (ids[0], a), (ids[1], b)


def test_all_of_it_goes_its_profiles_way(client, settings, two):
    """The address its browser is told it has, all its browser asks for, and the file."""
    settings.proxy_test_url = "http://stand.test/ip"
    (id_a, a), (_, b) = two

    def script(visit: Visit) -> None:
        assert b"<title>Hello</title>" in visit.get("stand.test", "/page")
        for own in ("localhost", "127.0.0.1", "192.168.1.1", "nas.lan"):
            assert visit.connect(own, 80)[0] == 5  # refused, as if nothing were there
        assert visit.connect("firefox.settings.services.mozilla.com", 443)[0] == 2
        visit.captcha()
        visit.tapped()
        visit.leads_to("http://stand.test/files/a.rar")

    with StandIn(settings.browser_dir, script):
        body = {"url": "http://stand.test/stand/a/a.rar.html", "proxy": id_a}
        solve(client, job := client.post("/api/jobs", json=body).json()[0])
        tap(client, job)
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    asked = [(kind, host, port) for kind, host, port in a.connections]
    assert asked == [("domain", "stand.test", 80)] * 3  # its address, its page, its file
    assert not b.connections
    assert "Firefox's own service, blocked" in log(client, job)


def test_moved_it_needs_its_captcha_at_once(client, settings, two, file_server):
    """Its link's for another address: it's said now, not once it's its turn in the queue."""
    (id_a, _), _ = two
    client.put("/api/settings", json={"max_active": 1})
    file = "http://stand.test/files/a.rar?size=3000000&rate=300000"
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        body = {"url": "http://stand.test/stand/a/a.rar.html", "proxy": id_a}
        solve(client, job := client.post("/api/jobs", json=body).json()[0])
        tap(client, job)
        until(client, job, lambda now: now["stats"].get("bytes_done"))
        client.post(f"/api/jobs/{job['id']}/pause")
        until(client, job, lambda now: now["status"] == "paused")
        slow = file_server.url("/files/slow.bin?size=9000000&rate=300000")
        busy = client.post("/api/jobs", json={"url": slow, "tool": "curl"}).json()[0]
        until(client, busy, lambda now: now["status"] == "running")
        client.post(f"/api/jobs/{job['id']}/resume")
        time.sleep(0.5)
        assert client.get(f"/api/jobs/{job['id']}").json()["solve"] is None  # (it has its link)
        with Socks5Proxy(hosts=("stand.test",), ports={80: file_server.port}) as c:
            res = client.put(f"/api/proxies/{id_a}", json={"name": "A", "url": c.url()})
            assert res.status_code == 200, res.text
            state(client, job, "ready")
            assert client.get(f"/api/jobs/{busy['id']}").json()["status"] == "running"


def test_a_link_isnt_used_through_another_profile(client, settings, two):
    """It's its host's word to one address: after a move to another, it takes a new one. (And a
    host's wait there is no wait here.)"""
    (id_a, _), (id_b, _) = two
    plugin(settings, between=3600)
    KNOWN.look(settings.config_dir)
    file = "http://stand.test/files/a.rar?size=3000000&rate=300000"
    with StandIn(settings.browser_dir, solved(lambda visit: file)):
        body = {"url": "http://stand.test/stand/a/a.rar.html", "proxy": id_a}
        solve(client, job := client.post("/api/jobs", json=body).json()[0])
        tap(client, job)
        until(client, job, lambda now: now["stats"].get("bytes_done"))
        body = {"url": "http://stand.test/stand/b/b.rar.html", "proxy": id_a}
        state(client, client.post("/api/jobs", json=body).json()[0], "line")
        client.post(f"/api/jobs/{job['id']}/cancel")
        until(client, job, lambda now: now["status"] == "cancelled")
        client.post(f"/api/jobs/{job['id']}/retry", json={"proxy": id_b})
        state(client, job, "ready")
        # The profile itself goes to another proxy: what ran through it starts over there
        solve(client, job)
        tap(client, job)
        until(client, job, lambda now: (now["stats"].get("bytes_done") or 0) > 1000)
        with Socks5Proxy(hosts=("stand.test",), ports={80: 9}) as c:
            body = {"name": "B", "url": c.url()}
            assert client.put(f"/api/proxies/{id_b}", json=body).status_code == 200
            again = state(client, job, "ready")
            assert (again["status"], again["attempts"]) == ("queued", 0)
            assert not c.connections


# --- a dl-ui without it ---------------------------------------------------------------------------


def test_with_no_browser_set_up_its_links_are_turned_down(settings):
    settings.browser_dir.rmdir()
    with TestClient(create_app(settings)) as client:
        for tool in ("auto", "filehost"):
            body = {"url": "https://media.test/stand/0a1b2c/a.rar.html", "tool": tool}
            res = client.post("/api/jobs", json=body)
            assert res.status_code == 422 and "browser is not set up" in res.text, res.text
        tools = {tool["id"]: tool for tool in client.get("/api/tools").json()}
        status = tools["filehost"]["status"]
        assert (status["parts"], status["problem"]) == ([], "dl-ui's browser is not set up")


def test_on_a_processor_its_not_for(settings, monkeypatch):
    """dl-ui runs on ARM too; its browser doesn't."""
    monkeypatch.setattr(the_browser, "_MACHINES", ())
    with TestClient(create_app(settings)) as client:
        res = client.post("/api/jobs", json={"url": "https://media.test/stand/0a1b2c/a.rar.html"})
        assert res.status_code == 422 and "needs an Intel or AMD processor" in res.text, res.text
        status = {t["id"]: t["status"] for t in client.get("/api/tools").json()}["filehost"]
        assert not status["parts"] and not list(settings.browser_dir.iterdir())


def test_a_folder_it_cant_share(settings):
    """dl-ui starts all the same (the folder is there, but not dl-ui's to write in)."""
    settings.browser_dir.chmod(0o500)
    with TestClient(create_app(settings)) as client:
        why = {t["id"]: t["status"] for t in client.get("/api/tools").json()}["filehost"]
    if os.geteuid():  # (root writes anywhere)
        assert not why["parts"] and "cannot write" in why["problem"]


async def test_each_place_asked_about_gets_its_own_answer():
    """Two at once (a double tap's): the second's asked about once the first is answered, as an
    answer doesn't say which it's of."""
    asked: asyncio.Queue[float] = asyncio.Queue()

    class Container:
        def say(self, **message: Any) -> None:
            asked.put_nowait(message["x"])

    session = the_browser.Session(Container(), "run")  # type: ignore[arg-type]
    both = [asyncio.create_task(session.read(x, 1)) for x in (1, 2)]
    for x in (1, 2):
        assert await asked.get() == x
        await asyncio.sleep(0.01)
        assert asked.empty()
        session.heard({"say": "read", "found": {"text": f"at {x}"}})
    assert [found and found.text for found in await asyncio.gather(*both)] == ["at 1", "at 2"]
