"""Whose turn it is, and what's asked of a download as its turn comes or its run ends."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dlui.config import Settings
from dlui.db import Database
from dlui.downloaders import Item, default_registry
from dlui.errors import JobError
from dlui.media import previews
from dlui.media.previews import rest as REST  # (the tests' own does nothing: conftest)
from dlui.queue import JobManager
from dlui.queue import runs as queue_runs
from dlui.queue.lookups import Lookup
from dlui.queue.runs import Run
from dlui.queue.tasks import PICTURES, SIZES
from dlui.queue.turns import AHEAD, Shared, Turns
from dlui.store import FIRST, GRAB, PAUSED, QUEUED, RETRY_FILES, RUNNING, Job, Store


async def test_running_jobs_listings_and_lookups_go_first():
    """Listings and lookups wait their turn: a running job's before a paused one's, also one
    that started running as it waited, else the first to wait; one stopped as it waited
    holds up none."""
    turns, running, order = Turns(1), set(), []

    async def take(name):
        async with turns(lambda: 0 if name in running else 1):
            order.append(name)
            await asyncio.sleep(0.01)

    async with turns(lambda: 1):  # one under way
        tasks = {name: asyncio.create_task(take(name)) for name in ("paused", "stopped", "later")}
        tasks["resumed"] = asyncio.create_task(take("resumed"))
        await asyncio.sleep(0.01)  # all waiting
        running.add("resumed")
        tasks["stopped"].cancel()
    await asyncio.gather(*(task for name, task in tasks.items() if name != "stopped"))
    assert order == ["resumed", "paused", "later"]


async def test_turns_take_a_new_limit():
    """More turns at once: those waiting go now; fewer: those under way end as they would, and
    no more start until there are fewer than the limit."""
    turns, under_way, most = Turns(1), set(), 0

    async def take(name, hold):
        nonlocal most
        async with turns(lambda: 0):
            under_way.add(name)
            most = max(most, len(under_way))
            await hold.wait()
            under_way.discard(name)

    hold = asyncio.Event()
    tasks = [asyncio.create_task(take(n, hold)) for n in range(4)]
    await asyncio.sleep(0.01)
    assert len(under_way) == 1
    turns.resize(3)  # two of those waiting go now
    await asyncio.sleep(0.01)
    assert len(under_way) == 3
    turns.resize(1)  # (those under way go on)
    hold.set()
    await asyncio.gather(*tasks)
    assert most == 3 and turns._busy == 0


async def test_pictures_and_clips_ahead_of_time_take_turns_with_lookups():
    """A profile's pictures and clips ahead of time take its lookups' turns, before lookups
    waiting: while files or sizes are being found through it, one at a time, the lookups keeping
    the rest (those waiting go on, though one ahead of time waits); else as many as there are.
    With a single turn, none while they're found; one stopped as it waited holds none."""
    shared, under_way, holds = Shared(3), set(), {}

    def take(name: str) -> asyncio.Task:
        ahead, hold = name.startswith("ahead"), holds.setdefault(name, asyncio.Event())

        async def run() -> None:
            rank = AHEAD if ahead else 0  # (a lookup's: 0 to 2)
            async with shared(lambda: rank, ahead=ahead, order=0 if ahead else None):
                under_way.add(name)
                await hold.wait()
                under_way.discard(name)

        return asyncio.create_task(run())

    async def end(name: str) -> None:
        holds[name].set()
        await asyncio.sleep(0.01)

    shared.find(True)  # (files or sizes being found through it)
    tasks = [take(name) for name in ("ahead0", "ahead1", "lookup0", "lookup1", "lookup2")]
    await asyncio.sleep(0.01)
    assert under_way == {"ahead0", "lookup0", "lookup1"}
    await end("lookup0")
    assert under_way == {"ahead0", "lookup1", "lookup2"}  # (still one ahead of time)
    tasks.append(take("lookup3"))
    stopped = take("ahead3")
    await asyncio.sleep(0.01)
    stopped.cancel()
    await end("ahead0")
    assert under_way == {"ahead1", "lookup1", "lookup2"}  # before the lookup waiting
    tasks.append(take("ahead2"))
    shared.find(False)  # nothing being found: as many as there are
    await end("lookup1")
    assert under_way == {"ahead1", "ahead2", "lookup2"}
    for hold in holds.values():
        hold.set()
    await asyncio.gather(*tasks)
    assert (shared._busy, shared._ahead, shared._waiting) == (0, 0, [])

    single, went = Shared(1), asyncio.Event()

    async def ahead() -> None:
        async with single(lambda: AHEAD, ahead=True, order=0):
            went.set()

    single.find(True)
    task = asyncio.create_task(ahead())
    await asyncio.sleep(0.01)
    assert not went.is_set()  # (its one turn, the lookups')
    single.find(False)
    await task


async def test_a_rest_is_random_up_to_settings_sleep(monkeypatch):
    """Before asking a site for a picture or a clip, a while at random, up to Settings' sleep."""
    monkeypatch.setattr(previews, "chosen", previews.Choice(sleep=0.2))
    monkeypatch.setattr(previews.random, "uniform", lambda low, high: high)  # (the longest)
    began = asyncio.get_running_loop().time()
    await REST()
    assert asyncio.get_running_loop().time() - began >= 0.2
    monkeypatch.setattr(previews, "chosen", previews.Choice(sleep=0))
    began = asyncio.get_running_loop().time()
    await REST()
    assert asyncio.get_running_loop().time() - began < 0.05


@contextlib.asynccontextmanager
async def _manager(tmp_path: Path) -> Any:
    """A job manager on a database of its own, its dispatcher not started."""
    from dlui.events import EventBus

    for name in ("downloads", "config", "cache"):
        (tmp_path / name).mkdir()
    db = Database(tmp_path / "config" / "dlui.db")
    await db.connect()
    try:
        settings = Settings(
            download_dir=tmp_path / "downloads",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            min_free_gb=0,
        )
        yield JobManager(settings, Store(db), default_registry(), EventBus())
    finally:
        await db.close()


async def test_a_job_whose_run_isnt_over_isnt_claimed_again(tmp_path):
    """A job runs once at a time: not claimed again till its run is over, though the database
    says it waits (its run saved how it ended, just before; or a copy of it saved as it waited,
    after it was claimed)."""
    async with _manager(tmp_path) as mgr:
        await mgr.store.add_job(Job("j1", "https://example.com/a.bin", "curl", "curl"))
        job = await mgr.dispatcher._claim()
        assert job and job.id == "j1"
        mgr.active["j1"] = Run(mgr, job)
        await mgr.store.save_job(replace(job, status=QUEUED))
        assert await mgr.dispatcher._claim() is None
        del mgr.active["j1"]  # (its run's over)
        assert (again := await mgr.dispatcher._claim()) and again.id == "j1"


async def test_a_job_that_comes_as_the_queue_goes_to_wait(tmp_path, monkeypatch):
    """A job added just as the queue finds none to start: it's started all the same, not only
    once something else wakes the queue."""
    async with _manager(tmp_path) as mgr:
        claim = mgr.store.claim_next

        async def claiming(*args: Any) -> Job | None:
            found = await claim(*args)
            if not found:  # (none: one comes, and wakes the queue, before it's told so)
                await mgr.store.add_job(Job("j1", "https://example.com/a.bin", "curl", "curl"))
                mgr.dispatcher.wake()
            return found

        monkeypatch.setattr(mgr.store, "claim_next", claiming)
        job = await asyncio.wait_for(mgr.dispatcher._next_job(), 5)
        assert job and job.id == "j1"


async def test_a_job_claimed_as_dl_ui_stops_waits_on(tmp_path, monkeypatch):
    """A job claimed just as dl-ui stops isn't started then: it's in line still, for when dl-ui is
    back."""
    async with _manager(tmp_path) as mgr:
        await mgr.store.add_job(Job("j1", "https://example.com/a.bin", "curl", "curl"))
        claim = mgr.store.claim_next

        async def claiming(*args: Any) -> Job | None:
            found = await claim(*args)
            mgr.stopping = True
            return found

        monkeypatch.setattr(mgr.store, "claim_next", claiming)
        await asyncio.wait_for(mgr.dispatcher._dispatch(), 5)
        assert not mgr.active and (await mgr.store.get_job("j1")).status == "queued"


async def test_whats_asked_of_a_job_whose_run_ends_as_its_turn_comes(tmp_path):
    """What's asked of a running job waits its turn (another's being claimed): the run's end,
    begun meanwhile, is waited for too, and it's done to the job as that left it, not to the run,
    where it would be lost."""
    async with _manager(tmp_path) as mgr:
        done = Job("j1", "https://example.com/a.bin", "curl", "curl", status="running")
        await mgr.store.add_job(done)
        run = mgr.active["j1"] = Run(mgr, done)
        async with mgr.claiming:  # (another job's being claimed)
            pausing = asyncio.create_task(mgr.pause_job("j1", quiet=True))
            await asyncio.sleep(0.05)
            run.finishing = True
        await asyncio.sleep(0.05)
        assert not run.paused and not pausing.done()
        done.status = "completed"
        await mgr.store.save_job(done)
        del mgr.active["j1"]
        run.settled.set()
        assert (await pausing).status == "paused"  # (re-opened, as a finished one is)


async def test_a_listing_changed_as_a_run_reads_it_stays_so(tmp_path, monkeypatch):
    """A run takes its job's listing as it's saved now, listed as it was claimed: changed again as
    that's read (its sizes all found, say), the change stays."""
    async with _manager(tmp_path) as mgr:
        listing = {"state": "ready", "total": 1, "selected": 1}
        url = "https://example.com/g"
        await mgr.store.add_job(Job("j1", url, "gallerydl", "gallerydl", listing=listing))
        await mgr.store.save_items("j1", [Item("a", "a.jpg")])
        job = await mgr.store.get_job("j1")
        run = mgr.active["j1"] = Run(mgr, job)
        run.tool = mgr.registry.get("gallerydl")
        read = mgr.store.get_job

        async def changing(job_id: str) -> Job | None:
            found = await read(job_id)
            if "looked_up" not in job.listing:
                await mgr.listings.patch(job_id, {"looked_up": True})
            return found

        monkeypatch.setattr(mgr.store, "get_job", changing)
        assert await run._listed_first() is None
        assert job.listing == {**listing, "looked_up": True}


@pytest.mark.parametrize("meanwhile", ["claimed", "paused", "taken over"])
async def test_a_link_taken_over_as_its_job_changes(tmp_path, monkeypatch, meanwhile):
    """Another tool takes a waiting job's link over (``Hunches.fall_back``) as the job changes
    otherwise: claimed (its run's copy is what's taken over: it runs again, with that), or paused
    (it stays so): the copy of it read as it waited, older then, isn't what's saved. Taken over by
    another tool meanwhile, it stays so."""
    async with _manager(tmp_path) as mgr:
        url = "ftp://127.0.0.1/pub/sub"
        fallback = {"tool": "opendir", "options": {}}
        await mgr.store.add_job(Job("j1", url, "auto", "curl", fallback=fallback))
        check, runs = mgr.check_unfinished, []

        async def dispatched() -> None:  # (as the dispatcher does: claimed, then started)
            if job := await mgr.dispatcher._claim():
                mgr.active[job.id] = Run(mgr, job)
                runs.append(job)

        async def changed(job: Job) -> None:  # (as it's taken over, once it's read)
            await check(job)
            if meanwhile == "paused":
                await mgr.pause_job("j1", quiet=True)
            elif meanwhile == "taken over":  # (by yt-dlp, say)
                await mgr.store.take_over(
                    await mgr.store.get_job("j1"), "ytdlp", {}, None, None, None
                )
            else:
                runs.append(asyncio.create_task(dispatched()))
                await asyncio.sleep(0)  # (its claim under way)

        monkeypatch.setattr(mgr, "check_unfinished", changed)
        other = await mgr.hunches.fall_back("j1", mgr.registry.get("curl"), "A folder", "folder")
        saved = await mgr.store.get_job("j1")
        if meanwhile == "taken over":
            assert (other, saved.tool) == (None, "ytdlp")
            return
        assert other and other.id == "opendir"
        status = PAUSED if meanwhile == "paused" else RUNNING
        assert (saved.status, saved.tool) == (status, "opendir")
        if meanwhile == "claimed":
            await runs[0]
            assert runs[1].tool == "opendir"  # (its run's)


DUE = {"retry_at": "2000-01-01T00:00:00+00:00"}  # (a retry due: of all of it, or of its files)
FILES_DUE = {"stats": {RETRY_FILES: True}, "listing": {"state": "ready"}, **DUE}
# What's asked of a job (of files a and b; b failed, if it did) as it's claimed: the job's fields;
# the ask; the job as saved if that's done first and it waits no more then (else: claimed, it
# runs); and what its run has of it, asked once it runs (None: turned down then)
ASKED = {
    "pause": ({}, lambda m: m.pause_job("j1", quiet=True), "paused", lambda run: run.paused),
    "cancel": ({}, lambda m: m.cancel("j1"), "cancelled", lambda run: run.cancelled),
    "remove": ({}, lambda m: m.remove("j1"), None, None),
    "start next": (DUE, lambda m: m.start_next("j1"), "running", None),
    "resume": (
        {"stats": {GRAB: [0]}},
        lambda m: m.resume_job("j1"),
        "running",
        lambda run: run.first == {0} and run.grab is None,
    ),
    "download now": (
        {"stats": {FIRST: [0]}},
        lambda m: m.choosing.download_now("j1", [1]),
        "running",
        lambda run: run.first == {0, 1},
    ),
    "choose": (FILES_DUE, lambda m: m.choosing.select("j1", {0, 1}), "running", lambda run: True),
    "unchoose": (
        FILES_DUE,
        lambda m: m.choosing.unchoose("j1", [1]),
        "completed",
        lambda run: True,
    ),
    "choose again": (
        {"stats": {"cursor": "x"}},
        lambda m: m.choosing.rechoose("j1", [1]),
        "running",
        lambda run: "cursor" not in run.state.stats,
    ),
    "retry": (FILES_DUE, lambda m: m.retry("j1"), "running", None),
    "options": (
        {},
        lambda m: m.set_options("j1", {"password": "sesame"}),
        "running",
        lambda run: run.job.options["password"] == "sesame",
    ),
    "hide": ({}, lambda m: m.set_hidden("j1", True), "running", lambda run: run.job.hidden),
    "refresh": ({}, lambda m: m.set_refresh("j1", 6), "running", lambda run: run.job.refresh_hours),
}


@pytest.mark.parametrize("asked", ASKED)
@pytest.mark.parametrize("claimed", ["as it's done", "just before"])
async def test_whats_asked_of_a_job_as_its_claimed(tmp_path, monkeypatch, claimed, asked):
    """What's asked of a waiting job just as it's claimed (to be paused, resumed, chosen from,
    retried, its options changed...) is done before its claim, or after it, to its run; never in
    between, saved over its run (it's running: the database says so) or lost."""
    fields, ask, ends, on_run = ASKED[asked]
    async with _manager(tmp_path) as mgr:
        job = Job("j1", "https://example.com/g", "gallerydl", "gallerydl", **fields)
        await mgr.store.add_job(job)
        failed = "503" if job.stats.get(RETRY_FILES) else None
        files = [Item("a", "a.jpg", done=bool(failed)), Item("b", "b.jpg", failed=failed)]
        await mgr.store.save_items("j1", files)

        async def idle(run: Run) -> None:  # (its run, as long as the test is)
            await asyncio.Event().wait()

        looked, due = asyncio.Event(), mgr.store.next_retry

        async def looking(*args: Any) -> str | None:  # (none to start: the dispatcher waits)
            looked.set()
            return await due(*args)

        dispatching: list[asyncio.Task] = []

        def claiming(then: Any) -> Any:  # (as it's read, to be changed: claimed then)
            async def meanwhile(*args: Any) -> Any:
                read = await then(*args)
                if not dispatching:
                    dispatching.append(asyncio.create_task(mgr.dispatcher._dispatch()))
                    await asyncio.sleep(0)  # (its claim under way)
                return read

            return meanwhile

        monkeypatch.setattr(Run, "run", idle)
        monkeypatch.setattr(mgr.titles, "start", lambda job: None)  # (not looked up here)
        monkeypatch.setattr(mgr.store, "next_retry", looking)
        if claimed == "just before":
            dispatching.append(asyncio.create_task(mgr.dispatcher._dispatch()))
            await asyncio.sleep(0)  # (its claim under way)
        else:
            monkeypatch.setattr(mgr.store, "get_job", claiming(mgr.store.get_job))
        try:
            await ask(mgr)
            refused = False
        except JobError:
            refused = True
        looked.clear()
        mgr.dispatcher.wake()
        await asyncio.wait_for(looked.wait(), 5)  # (it has looked since)
        run, saved = mgr.active.get("j1"), await mgr.store.get_job("j1")
        try:
            if run or ends == "running":
                assert run and saved.status == "running"
            else:
                assert (saved and saved.status) == ends
            if claimed == "just before":
                assert refused == (on_run is None) and (refused or on_run(run))
            else:
                assert not refused and (not run or on_run is None or on_run(run))
        finally:
            tasks = [*dispatching, *mgr.dispatcher._running]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_stopped_stages_end_leaves_the_next_ones_be(tmp_path, monkeypatch):
    """A job's lookup of sizes, or its fetch of pictures ahead of time, stopped, and begun again
    before the first one has ended (its tool's process to end, say): that one's end leaves the
    other under way, with what it has left."""
    async with _manager(tmp_path) as mgr:
        await mgr.store.add_job(Job("j1", "https://example.com/a", "curl", "curl", status="paused"))
        await mgr.store.save_items(
            "j1", [Item("a.bin", "a.bin", thumb="https://example.com/a.jpg")]
        )
        started, ends = asyncio.Event(), asyncio.Event()

        @contextlib.asynccontextmanager
        async def turn(*_: Any, **__: Any) -> Any:  # (one never had)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await ends.wait()  # (a while to stop)
                raise
            yield

        monkeypatch.setattr(mgr.lookup_turns, "of", lambda profile: turn)
        curl = mgr.registry.get("curl")
        for kind, doing, begin in [
            (
                SIZES,
                mgr.listings.looking_up,
                lambda: Lookup(mgr.listings, "j1", curl, lambda: 0).run(),
            ),
            (PICTURES, mgr.pictures.prefetching, lambda: mgr.pictures.ahead("j1", curl)),
        ]:
            first = asyncio.create_task(mgr.tasks.stage("j1", kind, begin()))
            await started.wait()
            first.cancel()  # (as the job's background work is stopped: _stop_listing)
            started.clear()
            again = asyncio.create_task(mgr.tasks.stage("j1", kind, begin()))
            await started.wait()
            ends.set()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            assert "j1" in doing and mgr.tasks.waiting["j1", kind]() == 1
            again.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await again
            assert "j1" not in doing and ("j1", kind) not in mgr.tasks.waiting
            started.clear()
            ends.clear()


async def test_a_tool_told_to_stop_while_its_paused_isnt_started_again(monkeypatch):
    """Not for a moment: what it was to run with (its profile's old proxy, say) is out of date."""
    began, runs_of_it = asyncio.Event(), []

    async def runs(argv: list[str], *, cancel: asyncio.Event, **_: Any) -> int:
        runs_of_it.append(argv)
        began.set()
        await cancel.wait()
        return -15

    monkeypatch.setattr(queue_runs, "run_process", runs)
    lent = contextlib.nullcontext((["tool"], lambda _: None))
    run = SimpleNamespace(
        connection=asyncio.Lock(),
        told_to_stop=asyncio.Event(),
        tool_stops=asyncio.Event(),
        ctx=SimpleNamespace(job_dir=None),
        commands=SimpleNamespace(lent=lambda *_: lent, env=lambda _: {}),
        ends=SimpleNamespace(cancel=lambda: None),
    )
    tool = asyncio.create_task(Run._run_tool(run, ["tool"], None, None))
    await began.wait()
    for stops in (False, True):
        began.clear()
        async with Run.tool_paused(run):
            if stops:
                Run.stop(run)
        if not stops:
            await began.wait()
    assert await asyncio.wait_for(tool, 5) == -15 and len(runs_of_it) == 2
