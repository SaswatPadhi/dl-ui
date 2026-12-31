"""Edge cases: tools that are missing, crash, ignore SIGTERM, print garbage or are stopped
midway; listings and lookups that fail; a database that can't be written; storage trouble;
restarts in the middle of things."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import gc
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.config import ConfigError
from dlui.disk import storage
from dlui.downloaders import Item, RunContext
from dlui.jail.runner import run_process
from dlui.jail.sandbox import Jail
from dlui.queue import dispatcher, runs
from dlui.store import Store
from tests.conftest import FINISHED, wait_job, wait_listed, wait_retry, wait_until
from tests.support.dummy import Dummy

# A tool that ignores SIGTERM, with a child process of its own (as yt-dlp has ffmpeg).
_STUBBORN = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen(["sleep", "300"])
open(sys.argv[1], "w").write(str(child.pid))
print("PROGRESS 1 2", flush=True)
time.sleep(300)
"""
# Bytes that aren't UTF-8, a 2 MB line, and progress separated by carriage returns.
_NOISY = r"""
import sys
sys.stdout.buffer.write(b"\xff\xfe broken \xc3\x28\n" + b"x" * 2_000_000 + b"\n")
sys.stdout.write("PROGRESS 1 2\rPROGRESS 2 2\r\n")
"""
# Writes its cookies file as yt-dlp does as it ends: emptied, then written again, with one more.
# With half of it written, it says so (a file, half), and waits to go on (another, go).
_WRITES = """
import pathlib, sys, time
cookies = open(sys.argv[1]).read() + "b.test\\tFALSE\\t/\\tFALSE\\t0\\tset\\tyes\\n"
with open(sys.argv[1], "w", buffering=1) as file:
    first, *others = cookies.splitlines(keepends=True)
    file.write(first)
    pathlib.Path("half").touch()
    for _ in range(1000):
        if pathlib.Path("go").exists():
            break
        time.sleep(0.02)
    file.writelines(others)
"""
COOKIES = "# Netscape HTTP Cookie File\na.test\tFALSE\t/\tFALSE\t0\tmine\tyes\n"
SET = "b.test\tFALSE\t/\tFALSE\t0\tset\tyes\n"  # (by the site)


class Tool(Dummy):
    """The dummy, running other code."""

    script = ""

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        return [sys.executable, "-c", self.script, str(ctx.job_dir / "child.pid")]


class Missing(Tool):
    id = name = "missing"

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        return ["no-such-tool-dlui", url]


class Crashing(Tool):
    id = name = "crashing"
    script = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"


class Stubborn(Tool):
    id = name = "stubborn"
    script = _STUBBORN


class Noisy(Tool):
    id = name = "noisy"
    script = _NOISY


class Baker(Tool):
    id = name = "baker"

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        return [sys.executable, "-c", _WRITES, str(ctx.cookies)]


class Listless(Dummy):
    """Listings that fail: ``files`` is "fail" or "empty"."""

    id = name = "listless"

    async def list_items(self, url, options, ctx, run, found=None):  # type: ignore[no-untyped-def]
        if options["files"] == "fail":
            script = "import sys; print('null'); sys.exit('ERROR: Unable to list it')"  # as yt-dlp
            await run([sys.executable, "-c", script])
        return []


class Large(Dummy):
    """A listing of 3000 files, with a lookup that dies halfway with garbage."""

    id = name = "large"

    async def list_items(self, url, options, ctx, run, found=None):  # type: ignore[no-untyped-def]
        return [Item(f"f{i}", f"file {i}.bin") for i in range(3000)]

    def details_command(self, options, ctx, items):  # type: ignore[no-untyped-def]
        script = "print('0 100'); print('nonsense'); import os; os._exit(3)"

        def read(line: str) -> tuple[Item, dict[str, Any]]:
            i, size = map(int, line.split())  # raises on "nonsense"
            return items[i], {"size": size}

        return [sys.executable, "-c", script], read


@pytest.fixture
def registry(registry):  # the tests' registry, plus misbehaving tools
    for plugin in (Missing(), Crashing(), Stubborn(), Noisy(), Baker(), Listless(), Large()):
        registry.add(plugin)
    return registry


def add(client: TestClient, tool: str, url: str = "https://a.b/c", **body: Any) -> dict:
    res = client.post("/api/jobs", json={"url": url, "tool": tool, **body})
    assert res.status_code == 201, res.text
    return res.json()[0]


def alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # gone, or going as it was read
        return False


# --- tools ------------------------------------------------------------------------


def test_tool_not_installed(client):
    """It failed, saying why in its log (where its card points), as no run of it ended there."""
    job = wait_job(client, add(client, "missing")["id"])
    assert (job["status"], job["error"]) == ("failed", "no-such-tool-dlui is not installed")
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert re.search(r"^=== Ended · \S+ · no-such-tool-dlui is not installed$", log, re.M), log


def test_tool_killed_by_a_signal_is_retried(client):
    job = wait_job(client, add(client, "crashing")["id"], until=("queued",), timeout=10)
    for _ in range(50):
        if (job := client.get(f"/api/jobs/{job['id']}").json())["retry_at"]:
            break
        time.sleep(0.1)
    assert job["error"] == "crashing exited with code -9" and job["retry_at"]


def test_cancel_stops_a_tool_that_ignores_sigterm(client, settings, monkeypatch):
    monkeypatch.setattr(runs, "run_process", functools.partial(run_process, kill_grace=0.5))
    job = add(client, "stubborn")
    wait_job(client, job["id"], until=("running",))
    pid_file = settings.jobs_dir / job["id"] / "child.pid"
    for _ in range(50):
        if pid_file.is_file() and pid_file.read_text():
            break
        time.sleep(0.1)
    started = time.monotonic()
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_job(client, job["id"], timeout=10)["status"] == "cancelled"
    assert time.monotonic() - started < 5
    child = int(pid_file.read_text())
    for _ in range(20):  # its child went with it: they share a process group
        if not alive(child):
            break
        time.sleep(0.1)
    assert not alive(child)


def test_a_download_paused_then_cancelled_as_its_tool_stops_is_cancelled(
    client, settings, monkeypatch
):
    monkeypatch.setattr(runs, "run_process", functools.partial(run_process, kill_grace=1))
    job = add(client, "stubborn")
    wait_until((settings.jobs_dir / job["id"] / "child.pid").is_file)
    for what in ("pause", "cancel"):
        assert client.post(f"/api/jobs/{job['id']}/{what}").json()["status"] == "running"
    assert wait_job(client, job["id"], until=("paused", "cancelled"))["status"] == "cancelled"


@pytest.mark.parametrize(
    ("options", "ends"),
    [
        ({"files": "a,b"}, "completed"),
        ({"files": "a,b", "unlisted": True}, "completed"),
        ({"files": "a,b", "broken": "b"}, "paused"),
        ({"files": "a,b", "broken": "b", "unlisted": True}, "paused"),
    ],
)
def test_a_download_paused_just_as_its_tool_ends(client, monkeypatch, options, ends):
    """Is done if it has all of its files. One without some of them stays paused: it does not try
    them again by itself."""
    get = runs.Run._get

    async def paused_then(run: runs.Run) -> Any:
        ended = await get(run)
        run.pause()
        return ended

    monkeypatch.setattr(runs.Run, "_get", paused_then)
    job = wait_job(client, add(client, "dummy", options=options)["id"], until=(*FINISHED, "paused"))
    assert (job["status"], job["retry_at"]) == (ends, None)


def test_output_that_isnt_text(client, settings):
    job = wait_job(client, add(client, "noisy")["id"])
    assert job["status"] == "completed" and job["progress"] == 100.0
    log = (settings.logs_dir / f"{job['id']}.log").read_text(encoding="utf-8")
    assert "� broken" in log and "x" * 1000 in log


def test_a_tool_stopped_midway_leaves_no_errors(tmp_path):
    """Lookups are stopped by cancelling them: the tool's output readers go quietly, rather
    than as an error nobody saw (a traceback in the log)."""
    errors = []

    async def stop_midway() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, ctx: errors.append(ctx))
        printed = asyncio.Event()

        async def on_line(line: str, stream: str) -> None:
            printed.set()

        script = "import time; print('listing', flush=True); time.sleep(30)"
        task = asyncio.create_task(
            run_process(
                [sys.executable, "-c", script],
                cwd=tmp_path,
                env=dict(os.environ),
                on_line=on_line,
                cancel=asyncio.Event(),
                jail=Jail(to=frozenset()),
            )
        )
        await asyncio.wait_for(printed.wait(), 10)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
        gc.collect()

    asyncio.run(stop_midway())
    assert errors == []


def test_commands_at_once_each_have_their_cookies_whole(client, settings):
    """A tool empties its cookies file and writes it again as it ends. Another command through the
    same profile just then (a download's files listed as its title is looked up) has all of it:
    each has a copy of its own. (One in some hundreds found none, and failed.) What one left is
    its profile's once it has ended by itself: not if it was stopped, nor over a new version of
    the user's file."""
    mine = settings.cookies_dir / "site.txt"
    mine.write_text(COOKIES)
    manager, portal = client.app.state.services.manager, client.portal
    job = portal.call(manager.get_job, add(client, "baker", paused=True, cookies="site.txt")["id"])
    _, ctx = portal.call(manager.commands.context, job)
    kept, half, go = ctx.cookies, ctx.job_dir / "half", ctx.job_dir / "go"

    def run(script: str) -> Any:
        argv = [sys.executable, "-c", script, str(kept)]
        return portal.start_task_soon(manager.commands.capture, job.id, argv, ctx)

    def writing() -> Any:  # (half of it's there by now)
        for left in (half, go):
            left.unlink(missing_ok=True)
        writer = run(_WRITES)
        wait_until(half.exists)
        return writer

    writer = writing()
    reads = "import sys; print(open(sys.argv[1]).read(), end='')"
    assert run(reads).result(20) == kept.read_text() == COOKIES
    go.touch()
    writer.result(20)
    assert kept.read_text() == COOKIES + SET

    writing().cancel()
    wait_until(lambda: sorted(os.listdir(kept.parent)) == ["site.txt", "site.txt.from"])
    assert kept.read_text() == COOKIES + SET

    writer = writing()
    mine.write_text(newer := COOKIES.replace("yes", "newer"))
    portal.call(manager.commands.context, job)  # (another command's)
    go.touch()
    writer.result(20)
    assert kept.read_text() == newer


def test_a_download_stopped_as_it_writes_its_cookies_leaves_them_whole(settings, registry):
    """So does a download: one stopped as it wrote its cookies file left half of it to every one
    after it, till the user's changed. What's left of a command that dl-ui didn't see end (it
    was killed) is taken away as it starts: cyberdrop-dl's settings too."""
    settings.ensure_dirs()
    (settings.cookies_dir / "site.txt").write_text(COOKIES)
    cookies = settings.config_dir / "cache" / "profiles" / "direct" / "cookies"
    cookies.mkdir(parents=True)
    for left in ("site.txt.lent-0a1b2c3d", "site.txt.lent-0a1b2c3d.tmp"):
        (cookies / left).write_text("")
    with TestClient(create_app(settings, registry)) as client:
        assert os.listdir(cookies) == []
        job = add(client, "baker", cookies="site.txt")["id"]
        half, go = (settings.jobs_dir / job / name for name in ("half", "go"))
        wait_until(half.exists)
        client.post(f"/api/jobs/{job}/pause")
        wait_job(client, job, until=("paused",))
        assert sorted(os.listdir(cookies)) == ["site.txt", "site.txt.from"]
        assert (cookies / "site.txt").read_text() == COOKIES
        go.touch()
        client.post(f"/api/jobs/{job}/resume")
        assert wait_job(client, job)["status"] == "completed"
        assert (cookies / "site.txt").read_text() == COOKIES + SET
    folder = settings.jobs_dir / job
    for left in ("cyberdrop-dl", ".cyberdrop-dl-ab12", ".scratch-ab12"):
        (folder / left).mkdir()
        (folder / left / "config.yaml").write_text("")
    with TestClient(create_app(settings, registry)):
        assert folder.is_dir() and not [*folder.glob("*/config.yaml")]


def test_a_listing_stopped_midway_leaves_nothing_running(client, tmp_path):
    """Listings and title lookups are stopped by cancelling them (a retry through another
    profile, say): what the tool started goes with it."""
    manager = client.app.state.services.manager
    pid_file = tmp_path / "child.pid"
    script = "import subprocess, sys, time\nchild = subprocess.Popen(['sleep', '60'])\n"
    script += "open(sys.argv[1], 'w').write(str(child.pid))\ntime.sleep(60)"
    ctx = RunContext("https://a.b/c", tmp_path, tmp_path, tmp_path, proxy=None)

    async def stop_midway() -> None:
        argv = [sys.executable, "-c", script, str(pid_file)]
        task = asyncio.create_task(manager.commands.capture("listed", argv, ctx))
        for _ in range(200):  # until the tool has started its own
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    client.portal.call(stop_midway)
    child = int(pid_file.read_text())
    for _ in range(50):
        if not alive(child):
            break
        time.sleep(0.1)
    assert not alive(child)


# --- listings and lookups -----------------------------------------------------------------


def test_failed_listings(client):
    failed = add(client, "listless", "https://a.b/1", paused=True, options={"files": "fail"})
    empty = add(client, "listless", "https://a.b/2", paused=True, options={"files": "empty"})
    assert wait_listed(client, failed["id"])["listing"] == {
        "state": "error",
        "error": "Could not list the files: Unable to list it",
    }
    assert wait_listed(client, empty["id"])["listing"]["error"] == "No files found"
    # Resumed anyway, its files are listed first again (in vain: it says why), and the job
    # downloads everything.
    client.post(f"/api/jobs/{failed['id']}/resume")
    done = wait_job(client, failed["id"])
    assert (done["status"], done["listing"]["state"]) == ("completed", "error")


def test_large_listing_and_a_failing_lookup(client):
    job = add(client, "large", paused=True)
    started = time.monotonic()
    job = wait_listed(client, job["id"])
    assert job["listing"]["total"] == 3000 and job["listing"]["looked_up"]
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert (len(items), items[0]["size"], items[1]["size"]) == (3000, 100, None)  # cut short
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": list(range(10, 3000))})
    assert res.json()["listing"]["selected"] == 2990
    assert time.monotonic() - started < 10


# --- the database and storage -------------------------------------------------------------


def test_database_errors_answer_503(client, monkeypatch):
    async def full(*_: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Store, "add_job", full)
    res = client.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"})
    assert res.status_code == 503
    assert "database or disk is full" in res.json()["detail"]


def test_a_full_disk_delays_saving_a_finished_job(client, monkeypatch):
    save_job, failures = Store.save_job, []

    async def flaky(store: Store, job: Any) -> None:
        if job.status == "completed" and len(failures) < 2:
            failures.append(job.id)
            raise sqlite3.OperationalError("database or disk is full")
        await save_job(store, job)

    monkeypatch.setattr(Store, "save_job", flaky)
    job = wait_job(client, add(client, "dummy")["id"], timeout=15)
    for _ in range(100):  # (running till it's saved: tried again after 1, then 2 s)
        if not client.get("/api/state").json()["queue"]["running"]:
            break
        time.sleep(0.1)
    assert job["status"] == "completed" and len(failures) == 2  # not left "running"
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"


def paused(client: TestClient) -> dict:
    """The queue's state, once it's paused."""
    for _ in range(50):
        if (state := client.get("/api/state").json()["queue"])["paused"]:
            break
        time.sleep(0.1)
    return state


def test_storage_trouble_pauses_and_resumes_the_queue(settings, registry, monkeypatch):
    monkeypatch.setattr(dispatcher, "STORAGE_CHECK_INTERVAL", 0.2)
    monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 2**62)  # no disk has that much
    reason = f"Less than 50 MB free in {settings.config_dir} (the database and logs)."
    with TestClient(create_app(settings, registry)) as client:
        job = add(client, "dummy")
        assert paused(client)["reason"] == reason
    with TestClient(create_app(settings, registry)) as client:  # restarted: checked again
        assert paused(client)["reason"] == reason
        assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "queued"
        monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 0)
        assert wait_job(client, job["id"], timeout=10)["status"] == "completed"  # by itself

        client.post("/api/queue/pause")  # paused by hand: stays paused
        later = add(client, "dummy")
        time.sleep(1)
        assert client.get(f"/api/jobs/{later['id']}").json()["status"] == "queued"


def test_storage_trouble_holds_downloads_under_way(settings, registry, monkeypatch):
    """Running out of room mid-download, the queue pauses with what they have, as it does held
    by hand (not a failed try), and they carry on once there's room again."""
    monkeypatch.setattr(dispatcher, "STORAGE_CHECK_INTERVAL", 0.2)
    monkeypatch.setattr(dispatcher, "SPACE_INTERVAL", 0.1)
    with TestClient(create_app(settings, registry)) as client:
        job = add(client, "dummy", options={"steps": "100", "delay": "0.05"})
        wait_job(client, job["id"], until=("running",))
        monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 2**62)  # no disk has that much
        assert "Less than 50 MB free" in paused(client)["reason"]
        held = wait_job(client, job["id"], until=("queued",))
        assert (held["attempts"], held["error"]) == (0, None)
        monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 0)
        assert wait_job(client, job["id"], timeout=20)["status"] == "completed"
        assert client.get("/api/state").json()["queue"]["paused"] is False


def test_an_idle_queue_held_for_storage_goes_on_by_itself(settings, registry, monkeypatch):
    """With nothing under way whose end would have it looked at again."""
    monkeypatch.setattr(dispatcher, "STORAGE_CHECK_INTERVAL", 0.2)
    monkeypatch.setattr(dispatcher, "SPACE_INTERVAL", 0.1)
    with TestClient(create_app(settings, registry)) as client:
        monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 2**62)
        assert "Less than 50 MB free" in paused(client)["reason"]
        monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 0)
        deadline = time.monotonic() + 10
        while client.get("/api/state").json()["queue"]["paused"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)


@pytest.mark.parametrize("why", ["by hand", "for storage", "as dl-ui stops"])
def test_a_job_claimed_as_the_queue_is_held_stays_in_line(settings, registry, monkeypatch, why):
    """Held in the very moment between its claim and its start, it isn't started, nor is that a
    try: it goes once the queue does."""
    monkeypatch.setattr(dispatcher, "STORAGE_CHECK_INTERVAL", 0.2)
    monkeypatch.setattr(dispatcher, "SPACE_INTERVAL", 0.1)
    claim, claimed, held = Store.claim_next, threading.Event(), threading.Event()

    async def claiming(self, *args):
        if job := await claim(self, *args):
            claimed.set()
            await asyncio.to_thread(held.wait, 20)
        return job

    monkeypatch.setattr(Store, "claim_next", claiming)
    started = []
    monkeypatch.setattr(dispatcher, "Run", lambda *a: started.append(a) or runs.Run(*a))

    def left() -> tuple:
        with contextlib.closing(sqlite3.connect(settings.config_dir / "dlui.db")) as db:
            return db.execute("SELECT status, attempts, started_at FROM jobs").fetchone()

    with TestClient(create_app(settings, registry)) as client:
        job = add(client, "dummy")
        assert claimed.wait(10)
        if why == "as dl-ui stops":
            threading.Timer(0.5, held.set).start()
        else:
            if why == "by hand":
                client.post("/api/queue/pause")
            else:
                monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 2**62)
                paused(client)
            held.set()
            wait_job(client, job["id"], until=("queued",))
            time.sleep(0.5)
            assert (left(), started) == (("queued", 0, None), [])
            if why == "by hand":
                client.post("/api/queue/resume")
            else:
                monkeypatch.setattr(storage, "MIN_CONFIG_FREE", 0)  # (by itself)
            done = wait_job(client, job["id"])
            assert (done["status"], done["attempts"]) == ("completed", 1)
    if why == "as dl-ui stops":
        assert (left(), started) == (("queued", 0, None), [])


def test_missing_downloads_folder(settings, registry):
    settings.ensure_dirs()
    with TestClient(create_app(settings, registry)) as c:
        settings.download_dir.rmdir()
        add(c, "dummy")
        assert (
            paused(c)["reason"] == f"{settings.download_dir} does not exist. Is its volume mounted?"
        )


def test_an_unmounted_downloads_volume_is_never_made(settings, registry, monkeypatch):
    """The container's /downloads isn't made when it's missing (a volume not mounted): the
    queue waits for it, saying so, rather than download into the container."""
    monkeypatch.setattr("dlui.config.MOUNTED_DOWNLOADS", settings.download_dir)
    monkeypatch.setattr(dispatcher, "STORAGE_CHECK_INTERVAL", 0.2)
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, "dummy")
        assert paused(c)["reason"].endswith("does not exist. Is its volume mounted?")
        assert not settings.download_dir.exists()
        settings.download_dir.mkdir()  # mounted
        assert wait_job(c, job["id"])["status"] == "completed"


def test_a_hidden_volume_is_warned_about(settings, registry, monkeypatch, tmp_path):
    """A folder of dl-ui's on an anonymous volume (Docker made it for the image's VOLUME, as
    nothing was mounted there) is easily lost: the queue's state says so, as does the log."""
    volume = "/var/lib/docker/volumes/" + "3f" * 32 + "/_data"
    info = tmp_path / "mountinfo"
    info.write_text(
        "22 1 0:21 / / rw - overlay overlay rw\n"
        f"40 22 8:1 {volume} {settings.download_dir} rw - ext4 /dev/sda1 rw\n"
    )
    monkeypatch.setattr(storage, "MOUNTINFO", info)
    with TestClient(create_app(settings, registry)) as c:
        state = c.get("/api/state").json()["queue"]
        assert state["anonymous_volumes"] == [str(settings.download_dir)]
        lines = c.get("/api/logs", params={"level": "WARNING", "text": "anonymous"}).json()
        assert volume in lines["lines"][0]["message"]
    info.write_text("22 1 0:21 / / rw - overlay overlay rw\n")  # mounted since
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["anonymous_volumes"] == []


def test_one_job_per_link_and_tool_at_a_time(client):
    # Two at once would write the same files (yt-dlp's would end up broken).
    first = add(client, "dummy", "https://a.b/same", paused=True)
    res = client.post("/api/jobs", json={"url": "https://a.b/same", "tool": "dummy"})
    assert (res.status_code, res.json()["detail"]) == (409, "Already in the queue")
    res = client.post(
        "/api/jobs", json={"urls": ["https://a.b/same", "https://a.b/new"], "tool": "dummy"}
    )
    assert [j["url"] for j in res.json()] == ["https://a.b/new"]  # the other is left out
    assert add(client, "noisy", "https://a.b/same")["tool"] == "noisy"  # another tool: fine
    client.post(f"/api/jobs/{first['id']}/cancel")
    again = add(client, "dummy", "https://a.b/same", paused=True)
    res = client.post(f"/api/jobs/{first['id']}/retry")  # the new one has the link now
    assert (res.status_code, res.json()["detail"]) == (
        409,
        "This link is already in the queue with the same tool",
    )
    assert client.post(f"/api/jobs/{first['id']}/pause").status_code == 409  # re-opening
    client.post(f"/api/jobs/{again['id']}/cancel")
    assert client.post(f"/api/jobs/{first['id']}/retry").status_code == 200


def test_the_same_link_written_another_way(client):
    """A link is the same however it's written: a video's other forms, a share link's
    tracking, www., the host's case or a fragment don't make it another."""
    first = add(client, "dummy", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", paused=True)
    for same in (
        "https://youtu.be/dQw4w9WgXcQ?si=Xy1",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    ):
        res = client.post("/api/jobs", json={"url": same, "tool": "dummy"})
        assert (res.status_code, res.json()["detail"]) == (409, "Already in the queue"), same
    add(client, "dummy", "https://Example.com/a/file.zip?utm_source=chat#top", paused=True)
    res = client.post(
        "/api/jobs",
        json={
            "urls": [
                "https://example.com/a/file.zip",  # the one above
                "https://example.com/b.zip",
                "https://www.example.com/b.zip?fbclid=1",  # the one before it
            ],
            "tool": "dummy",
            "paused": True,
        },
    )
    assert [j["url"] for j in res.json()] == ["https://example.com/b.zip"]
    client.post(f"/api/jobs/{first['id']}/cancel")
    assert add(client, "dummy", "https://youtu.be/dQw4w9WgXcQ", paused=True)  # finished: fine
    # Not the same: two videos of one playlist (each its own, but with Full playlist), a
    # channel and one of its tabs, a post and one of its pictures
    res = client.post(
        "/api/jobs",
        json={
            "urls": [
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLxyz&index=1",
                "https://www.youtube.com/watch?v=9bZkp7q19f0&list=PLxyz&index=2",
                "https://www.youtube.com/@someone",
                "https://www.youtube.com/@someone/shorts",
                "https://x.com/someone/status/123",
                "https://x.com/someone/status/123/photo/2",
            ],
            "tool": "dummy",
            "paused": True,
        },
    )
    assert len(res.json()) == 6, res.text


def test_resolve_tells_the_same_links(client):
    """Links to the same thing, however they're written, have a key in common, and no others; one
    in the queue already names the jobs that have it, whatever their tool, till they're done."""
    link, same = "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtu.be/dQw4w9WgXcQ?si=Xy1"

    def resolve(*urls: str) -> list[dict]:
        return client.post("/api/resolve", json={"urls": list(urls)}).json()

    ids = [add(client, tool, link, paused=True)["id"] for tool in ("dummy", "noisy")]
    one, two, new, none = resolve(link, same, "https://a.b/new", "nonsense")
    assert one["key"] == two["key"] != new["key"] and "key" not in none
    assert sorted(one["jobs"]) == sorted(two["jobs"]) == sorted(ids) and "jobs" not in new
    client.post(f"/api/jobs/{ids[0]}/cancel")
    assert resolve(same)[0]["jobs"] == ids[1:]


def test_megas_links_are_the_files_and_folders_they_name(client):
    """MEGA's links say what they're of after "#": two files' links aren't one link, nor a
    folder's and one file of it, though their host and path are the same; a file's link in
    another form (or on another of MEGA's hosts) is the same link."""
    key, folder_key = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFG", "ms1HLf-D_9R3CoIFHwPJ3g"
    folder = f"https://mega.nz/#F!hhhhhhhz!{folder_key}"
    links = [
        f"https://mega.nz/#!AbCdEfGh!{key}",
        f"https://mega.nz/#!HgFeDcBa!{key}",
        folder,
        f"{folder}!hhhhhhhn",
        f"{folder}!hhhhhhhx",
    ]
    res = client.post("/api/jobs", json={"urls": links, "tool": "dummy", "paused": True})
    assert [j["url"] for j in res.json()] == links, res.text
    for same in (
        f"https://www.mega.co.nz/file/AbCdEfGh#{key}",
        f"https://mega.app/folder/hhhhhhhz#{folder_key}/file/hhhhhhhn",
        f"https://mega.nz/?_escaped_fragment_=F!hhhhhhhz!{folder_key}",
    ):
        res = client.post("/api/jobs", json={"url": same, "tool": "dummy"})
        assert (res.status_code, res.json()["detail"]) == (409, "Already in the queue"), same


def test_links_on_one_line(client):
    """Links shared on one line, with spaces between them, are each a link; a line of a
    link and other words is one link, as it was given (and turned down if it isn't one)."""
    res = client.post(
        "/api/jobs",
        json={"url": "https://a.b/1 https://a.b/2\thttps://a.b/3", "tool": "dummy", "paused": True},
    )
    assert [j["url"] for j in res.json()] == ["https://a.b/1", "https://a.b/2", "https://a.b/3"]
    res = client.post("/api/jobs", json={"url": "look https://a.b/4", "tool": "dummy"})
    assert (res.status_code, res.json()["detail"]) == (
        422,
        "Not an http(s) or ftp(s) URL: look https://a.b/4",
    )
    res = client.post("/api/jobs", json={"url": "https://[nope", "tool": "dummy"})
    assert res.status_code == 422  # not a crash
    # One link with spaces (a file's name, as a listing shows it): as browsers send them
    res = client.post(
        "/api/jobs",
        json={"url": "https://a.b/My Video\u00a01.mp4", "tool": "dummy", "paused": True},
    )
    assert [j["url"] for j in res.json()] == ["https://a.b/My%20Video%C2%A01.mp4"]


def test_retry_now_a_job_waiting_to_be_retried(client):
    job = add(client, "dummy", options={"fail": "HTTP Error 503: Service Unavailable"})
    job = wait_retry(client, job["id"])
    assert job["status"] == "queued" and job["attempts"] == 1
    res = client.post(f"/api/jobs/{job['id']}/retry")
    assert res.status_code == 200 and res.json()["retry_at"] is None
    job = wait_retry(client, job["id"])  # it ran again at once, and failed again
    assert job["attempts"] == 1 and "503" in job["error"]


def test_jobs_added_one_by_one_start_in_the_order_they_came(client):
    """Jobs added one by one within a second (a script's, say) start in the order they came, as
    their cards say: when they came is kept to the microsecond. To the second, they came at once,
    and the cards, which go by it alone, put the newest first, as they're shown."""
    client.put("/api/settings", json={"max_active": 1})
    slow = {"steps": "200", "delay": "0.05"}
    blocker = add(client, "dummy", "https://a.b/0", options=slow)
    wait_job(client, blocker["id"], until=("running",))
    came = [add(client, "dummy", f"https://a.b/{n}", options=slow) for n in range(1, 4)]
    times = [job["created_at"] for job in came]
    assert times == sorted(set(times))  # each apart, in the order they came
    client.post(f"/api/jobs/{blocker['id']}/cancel")
    wait_job(client, came[0]["id"], until=("running",))
    later = [client.get(f"/api/jobs/{job['id']}").json()["status"] for job in came[1:]]
    assert later == ["queued", "queued"]
    for job in client.get("/api/jobs").json():
        client.post(f"/api/jobs/{job['id']}/cancel")


def test_start_a_waiting_job_next(client):
    """Waiting jobs start in the order they came; one can go first in line instead, also
    one that waits to be retried (at once, then)."""
    client.put("/api/settings", json={"max_active": 1})
    slow = {"steps": "20", "delay": "0.05"}
    first = add(client, "dummy", "https://a.b/1", options=slow)
    wait_job(client, first["id"], until=("running",))
    second = add(client, "dummy", "https://a.b/2", options=slow)
    third = add(client, "dummy", "https://a.b/3", options=slow)
    res = client.post(f"/api/jobs/{third['id']}/next")
    assert res.status_code == 200 and res.json()["created_at"] < second["created_at"]
    wait_job(client, third["id"], until=("running",))
    assert client.get(f"/api/jobs/{second['id']}").json()["status"] == "queued"
    assert client.post(f"/api/jobs/{third['id']}/next").status_code == 409  # it runs
    retried = add(client, "dummy", "https://a.b/4", options={"fail": "HTTP Error 503"})
    client.put("/api/settings", json={"max_active": 2})
    wait_retry(client, retried["id"])
    assert client.post(f"/api/jobs/{retried['id']}/next").json()["retry_at"] is None
    assert wait_retry(client, retried["id"])["attempts"] == 2  # it ran again at once, and failed


# --- restarts ------------------------------------------------------------------------------


def test_one_dl_ui_per_config_folder(settings, registry, monkeypatch):
    first, second = create_app(settings, registry), create_app(settings, registry)
    with (
        TestClient(first),
        pytest.raises(ConfigError, match="Another dl-ui is using"),
        TestClient(second),
    ):
        pass
    with TestClient(create_app(settings, registry)) as c:  # free again once stopped
        assert c.get("/api/health").status_code == 200

    def no_locks(*_: object) -> None:
        raise OSError(37, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)  # a file system without them: go on
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/health").status_code == 200


def test_a_lookup_cut_short_by_a_restart_carries_on(settings, registry):
    options = {"files": "a,bb,ccc,dddd", "look_up": True, "delay": "0.5"}
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, "dummy", paused=True, options=options)
        wait_listed(c, job["id"], looked_up=False)
        time.sleep(0.7)  # one or two sizes found
    with TestClient(create_app(settings, registry)) as c:
        job = wait_listed(c, job["id"])
        assert job["listing"]["size"] == 10000
        assert job["status"] == "paused"
