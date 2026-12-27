"""The database (``dlui.store``): what's saved as other things change it, and titles."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from dlui.db import Database
from dlui.downloaders import Item
from dlui.downloaders.base import mended
from dlui.downloaders.options import validate_options
from dlui.store import Job, Store
from tests.units.common import GDL, YT, ctx


async def test_the_store_tells_of_each_job_whose_files_it_writes(tmp_path):
    """Whatever writes a job's files (listed, chosen, downloaded, deleted, gone, to the trash and
    back) tells of it (``Store.listen``), as their copies are found by what they are now."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    try:
        await _tells(Store(db))
    finally:
        await db.close()


async def _tells(store: Store) -> None:
    told = []
    store.listen(told.append)
    for job in ("j", "k"):
        await store.add_job(Job(job, f"https://s.test/{job}", "dummy", "dummy"))
    await store.add_trash("t", "x", folder=True)
    writes = {
        "save_items": lambda: store.save_items("j", [Item("a", "a.jpg"), Item("b", "b.jpg")]),
        "merge_items": lambda: store.merge_items("j", [Item("c", "c.jpg")], True),
        "update_items": lambda: store.update_items("j", {0: {"name": "A.jpg"}}),
        "choose_items": lambda: store.choose_items("j", {0}, 2, False),
        "unselect_items": lambda: store.unselect_items("j", [1]),
        "select_items": lambda: store.select_items("j", [1]),
        "mark_done": lambda: store.mark_done("j", {"a"}),
        "found_at": lambda: store.found_at("j", {0: "x/a.jpg"}),
        "mark_deleted": lambda: store.mark_deleted("j", [0]),
        "mark_back": lambda: store.mark_back("j", [0]),
        "mark_gone": lambda: store.mark_gone("j", {"b": "Removed"}),
        "clear_gone": lambda: store.clear_gone("j"),
        "trash_items": lambda: store.trash_items("t", [("j", 0, "x/a.jpg"), ("k", 0, "y.jpg")]),
        "untrash_items": lambda: store.untrash_items([("j", 0)], True),
        "purged_items": lambda: store.purged_items([("k", 0, "y.jpg")]),
    }
    jobs = {"trash_items": {"j", "k"}, "purged_items": {"k"}}
    for what, write in writes.items():
        told.clear()
        await write()
        assert set(told) == jobs.get(what, {"j"}), what


def test_quick_titles(tmp_path):
    c, argvs = ctx(tmp_path), []

    def replying(out: str):
        async def run(argv: list[str]) -> str:
            argvs.append(argv)
            return out

        return run

    options = YT.validate({})

    def yt(out: str) -> str | None:  # (--print prints the first entry's fields, as JSON)
        return asyncio.run(YT.find_title("https://y/p", options, c, replying(out)))

    first = '"playlist_index": 1, "title": "Its first video"'
    assert yt(f'{{{first}, "playlist_title": "My channel"}}\n') == "My channel"
    assert {"--flat-playlist", "1"} <= set(argvs[-1])  # the first entry only
    # A playlist without a title: its channel's (or uploader's), never its first video's
    assert yt(f'{{{first}, "playlist_channel": "Someone"}}\n') == "Someone"
    assert yt(f'{{{first}, "playlist_uploader": "Someone else"}}\n') == "Someone else"
    assert yt(f"{{{first}}}\n") is None
    assert yt('{"title": "A video on its own"}\n') == "A video on its own"
    assert yt("{}\n") is None
    assert yt("NA\n") is None
    line = '{"path": "flickr/someone/Albums/72157720123456789 My photos/1.jpg"}\n'
    options = validate_options(GDL.options, {})
    assert asyncio.run(GDL.find_title("https://f/a", options, c, replying(line))) == "My photos"
    assert argvs[-1][argvs[-1].index("--range") + 1] == "1"


def test_listing_titles(tmp_path):
    c = ctx(tmp_path)
    assert YT.listing_title([Item("a", "My video")], c) == "My video"
    (c.job_dir / "playlist.json").write_text('{"title": "My channel"}')
    assert YT.listing_title([Item("a", "My video"), Item("b", "Another")], c) == "My channel"
    (c.job_dir / "playlist.json").write_text('{"id": "x", "uploader": "Someone"}')  # untitled
    assert YT.listing_title([Item("a", "My video"), Item("b", "Another")], c) == "Someone"
    (c.job_dir / "playlist.json").write_text('{"id": "x"}')
    assert YT.listing_title([Item("a", "My video"), Item("b", "Another")], c) is None
    album = [Item(f"flickr/someone/Albums/72157720123456789 My photos/{n}", "") for n in (1, 2)]
    assert GDL.listing_title(album, c) == "My photos"  # without the album's id
    assert GDL.listing_title([Item("deviantart/someone/2024 sketches/1", "")], c) == "2024 sketches"
    assert GDL.listing_title([Item("directlink/example.com_a", "example.com_a.jpg")], c) == (
        "example.com_a.jpg"
    )


def test_a_tools_json_can_be_written():
    """Half an emoji in it (a title its site cut short) is "?", whatever has it; what has none is
    left as it is."""
    cut = {"title": "New \ud83d", "of": [1, None, "\ude00 \U0001f600"], "\ud83d": 0.5}
    assert mended(cut) == {"title": "New ?", "of": [1, None, "? \U0001f600"], "?": 0.5}
    whole = json.loads('{"title": "New \\ud83d\\ude00"}')
    assert mended(whole) is whole and whole["title"] == "New \U0001f600"


async def test_a_transaction_is_all_or_nothing_and_nothing_else_gets_in(tmp_path):
    """Other tasks' statements wait till it ends (else theirs would be undone with it); undone
    by an error, or by its task being cancelled, and the next one starts as it should."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    await db.execute("CREATE TABLE t (n INTEGER)")
    seen = []

    async def other() -> None:
        seen.append((await db.fetchone("SELECT count(*) FROM t"))[0])
        await db.execute("INSERT INTO t VALUES (100)")

    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.execute("INSERT INTO t VALUES (1)")
            waiting = asyncio.create_task(other())
            await asyncio.sleep(0.05)
            async with db.transaction():  # (the task's own: part of it)
                await db.executemany("INSERT INTO t VALUES (?)", [(2,), (3,)])
            assert not seen
            raise RuntimeError
    await waiting
    assert seen == [0]  # (it read after, nothing of it there)

    async def cancelled() -> None:
        async with db.transaction():
            await db.execute("INSERT INTO t VALUES (4)")
            await asyncio.sleep(10)

    task = asyncio.create_task(cancelled())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with db.transaction():
        await db.execute("INSERT INTO t VALUES (5)")
    assert [row[0] for row in await db.fetchall("SELECT n FROM t ORDER BY n")] == [5, 100]
    await db.close()


async def test_a_job_saved_keeps_its_files_listed_meanwhile(tmp_path):
    """A copy of a job read as its files were being listed, saved once they were (paused, say),
    doesn't undo their listing, nor options or a next tool set meanwhile; those that copy
    changed itself are saved."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    try:  # (closed however it ends: else its thread keeps the tests from ending)
        store = Store(db)
        job = Job("j", "https://a.b/g", "auto", "dummy", listing={"state": "listing"})
        await store.add_job(job)
        copy = await store.get_job("j")
        await store.set_listing("j", {"state": "ready", "total": 3})
        copy.status = "paused"
        await store.save_job(copy)
        saved = await store.get_job("j")
        assert (saved.status, saved.listing) == ("paused", {"state": "ready", "total": 3})
        copy.listing = {"state": "error", "error": "Gone"}
        await store.save_job(copy)
        assert (await store.get_job("j")).listing == {"state": "error", "error": "Gone"}
        copy.title = "Saved again"
        await store.set_listing("j", None)
        await store.save_job(copy)  # (its listing as it last saved it: the one since stays)
        saved = await store.get_job("j")
        assert (saved.title, saved.listing) == ("Saved again", None)
        # Its options too, and its next tool; each as a value (a listing patched by SQLite
        # reads back without spaces: the same one)
        await store.set_listing("j", {"state": "ready", "total": 3})
        await store.patch_listing("j", {"looked_up": True})
        copy = await store.get_job("j")
        await store.set_options("j", {"embed_metadata": False})
        await store.set_fallback("j", {"tool": "curl"})
        await store.set_listing("j", {"state": "ready", "total": 4})
        copy.status = "queued"
        await store.save_job(copy)
        saved = await store.get_job("j")
        assert (saved.status, saved.options, saved.fallback) == (
            "queued",
            {"embed_metadata": False},
            {"tool": "curl"},
        )
        assert saved.listing == {"state": "ready", "total": 4}
        copy.options = {"embed_metadata": True}  # (changed by the copy: saved)
        await store.save_job(copy)
        saved = await store.get_job("j")
        assert (saved.options, saved.fallback) == ({"embed_metadata": True}, {"tool": "curl"})
    finally:
        await db.close()


async def test_a_listing_bigger_than_sqlites_variables_limit(tmp_path):
    """Its files chosen, marked downloaded, failed or not, and looked for, each in one
    statement: a list of them is one variable (one each, past SQLite's limit, failed); saved
    in one transaction, not a commit each."""
    import sqlite3

    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    # Past its connection's limit, made the usual build's (32,766): a build of 250,000 (CI's
    # Python) had as many items take 30 s on a busy runner. (aiosqlite's own connection, on
    # its own thread)
    was = await db.conn._execute(
        db.conn._conn.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32766
    )
    n = min(was, 32766) + 1
    store = Store(db)
    await store.add_job(Job("j", "https://a.b/g", "gallerydl", "gallery-dl"))
    items = [Item(f"site/{i}", f"{i}.jpg") for i in range(n)]
    began = time.monotonic()
    await store.save_items("j", items)
    assert time.monotonic() - began < 30
    keys = {item.key for item in items}
    await store.choose_items("j", set(range(n)), last=n - 1, rest=True)
    assert len(await store.not_done("j", keys)) == n
    await store.mark_failed("j", dict.fromkeys(keys, "429"))
    await store.mark_failed("j", {"site/0": "429"})  # (the others' cleared)
    assert [item.key for item in await store.list_items("j") if item.failed] == ["site/0"]
    assert len(await store.mark_done("j", keys, moved=["site/1"])) == n
    await store.mark_deleted("j", list(range(n)))
    assert not [item for item in await store.list_items("j") if item.done or item.selected]
    assert time.monotonic() - began < 30  # (each found by its key at once: minutes, else)
    await db.close()


def test_closing_reaches_every_subscriber_however_far_behind():
    """A stream that fell behind still gets CLOSED (it was told to reload instead, and waited
    on, the server with it, till its timeout); nothing comes after it."""
    from dlui.events import CLOSED, EventBus

    bus = EventBus(queue_size=2)
    events = bus.subscribe()
    for n in range(3):
        bus.publish("job", n)
    assert [events.get_nowait() for _ in range(events.qsize())] == [("resync", {})]
    bus.publish("job", 4)
    bus.publish("job", 5)  # (full again)
    bus.close()
    bus.publish("job", 6)
    assert [events.get_nowait() for _ in range(events.qsize())] == [(CLOSED, {})]


async def test_title_never_reverts_to_none_on_stale_save_or_active_update(tmp_path):
    """A stale Job(title=None) saved concurrently (e.g. on pause) never wipes a title set in
    DB, and _set_title keeps an active job and its JobState in sync."""
    from dlui.config import Settings
    from dlui.db import Database
    from dlui.downloaders import Registry
    from dlui.events import EventBus
    from dlui.queue import JobManager
    from dlui.queue.runs import Run
    from dlui.store import Job, Store

    downloads = tmp_path / "downloads"
    config = tmp_path / "config"
    downloads.mkdir()
    config.mkdir()
    db = Database(config / "dlui.db")
    await db.connect()
    try:
        store = Store(db)
        bus = EventBus()
        mgr = JobManager(
            Settings(download_dir=downloads, config_dir=config),
            store,
            Registry([]),
            bus,
        )
        job = Job(id="j1", url="https://y/p", requested_tool="ytdlp", tool="ytdlp")
        await store.add_job(job)

        # Simulate a running job whose active copy started with title=None while listing sets title
        active_job = await store.get_job("j1")
        assert active_job is not None and active_job.title is None
        mgr.active["j1"] = Run(mgr, active_job)
        await mgr.set_title("j1", "My Playlist")
        assert mgr.active["j1"].job.title == "My Playlist"
        assert mgr.active["j1"].state.title == "My Playlist"

        # A stale copy with title=None saved afterwards must preserve the DB title
        stale = Job(id="j1", url="https://y/p", requested_tool="ytdlp", tool="ytdlp", title=None)
        await mgr.save(stale)
        assert stale.title == "My Playlist"
        assert (await store.get_job("j1")).title == "My Playlist"
    finally:
        await db.close()
