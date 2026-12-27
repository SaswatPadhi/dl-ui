"""The files compared, and their copies, as they're kept from one run of dl-ui to the next
(``queue.dupes.compared``)."""

from __future__ import annotations

import asyncio
import contextlib
import random
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

from fastapi.testclient import TestClient

from dlui import alike
from dlui.alike import Rules
from dlui.api import dupes
from dlui.app import create_app
from dlui.db import Database
from dlui.disk import browse, sums
from dlui.media import thumbs
from dlui.queue.dupes import compared, copies
from dlui.queue.dupes import folder as dupes_folder
from dlui.queue.dupes import prints as dupes_prints
from dlui.queue.dupes.copies import Copies
from dlui.queue.tasks import Tasks
from dlui.store import Store
from tests.api.common import _dupes, _pictured
from tests.conftest import wait_until
from tests.support.servers import scene
from tests.test_alike import every_pair, prints


def _counted(client, folder: str) -> dict:
    entries = client.get("/api/files", params={"path": folder}).json()["entries"]
    return {entry["name"]: entry.get("dupes") for entry in entries}


def _of(client, jobs: dict[str, str]) -> dict:
    return {name: _dupes(client, job_id) for name, job_id in jobs.items()}


def _sets(client) -> list:
    return client.get("/api/dupes/sets").json()["sets"]


def _as_they_are(client) -> bool:
    """Whether the sets were last listed as they are now: asked for, they're told as they were."""
    copies = client.app.state.services.manager.copies
    was = dupes._listed.get(copies)
    return was is not None and was.same(copies)


def _updated(client) -> dict[str, str]:
    """When each set was updated: by the names of all of its files."""
    return {
        file.get("path") or file["name"]: one["updated"]
        for one in _sets(client)
        for file in (one["file"], *one["copies"])
    }


def _done(client) -> bool:
    return not client.app.state.services.manager.copies.comparing()


def test_nothing_is_compared_again_as_dlui_starts_again(
    settings, registry, file_server, monkeypatch
):
    """As dl-ui starts again, the files compared before are there with their copies, from the start:
    neither read again from what's kept of each (a small file), nor compared again. What changed
    meanwhile is: a file that's gone, one that's new, one that's another now; the sets with a copy
    more are updated, no others."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes, "READY", 0.02)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    for name, seed in (("one.jpg", 1), ("two.png", 1), ("three.jpg", 3), ("four.jpg", 4)):
        scene(seed).save(folder / name)
    (folder / "same.png").write_bytes((folder / "two.png").read_bytes())
    for name in ("clip.mp4", "Clip (1).mp4"):
        (folder / name).write_bytes(name.encode())  # (by their names alone)
    clips = {"clip.mp4": [2, 2], "Clip (1).mp4": [2, 2]}
    was = {"one.jpg": [5, 3], "two.png": [5, 3], "same.png": [5, 3], **clips}
    was |= {"three.jpg": None, "four.jpg": [2, 1]}
    theirs = {"a": [[5, 3], [2, 0], [2, 1]], "b": [[5, 3], [2, 0], None]}  # (as they're listed)
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)
        wait_until(lambda: _of(client, jobs) == theirs)
        wait_until(lambda: _counted(client, "x") == was and _done(client))
        wait_until(lambda: _as_they_are(client))
        listed = _sets(client)
        assert len(listed) == 4  # (scenes 1, 2 and 4, and the clips)

    done: list[str] = []

    def told(module, name: str) -> None:
        real = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *args: done.append(name) or real(*args))

    for module, name in ((alike, "compare"), (thumbs, "fingerprint"), (sums, "kept")):
        told(module, name)
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: client.app.state.services.manager.copies.recalled)
        assert _counted(client, "x") == was
        assert _sets(client) == listed
        wait_until(lambda: _done(client))  # (gathered, and walked)
        assert (_counted(client, "x"), _of(client, jobs), done) == (was, theirs, [])

    (folder / "one.jpg").unlink()
    scene(4).save(folder / "five.png")
    scene(3).save(folder / "two.png")
    looked = []
    real = alike.compare
    monkeypatch.setattr(alike, "compare", lambda a, *args: looked.append(a.key) or real(a, *args))
    now = {"same.png": [3, 1], "two.png": [2, 2], "three.jpg": [2, 2], **clips}
    now |= {"four.jpg": [3, 2], "five.png": [3, 2]}
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: _counted(client, "x") == now and _done(client))
        assert _of(client, jobs) == {"a": [[3, 1], [2, 0], [3, 2]], "b": [[3, 1], [2, 0], None]}
        assert {*looked} <= {"p:x/five.png", "p:x/two.png"}
        last = max(one["updated"] for one in listed)
        anew = {"x/two.png", "x/three.jpg", "x/four.jpg", "x/five.png", "beach.jpg"}
        wait_until(lambda: {name for name, at in _updated(client).items() if at > last} == anew)
        was = _updated(client)

    # (3.8 didn't keep that: as the last of each set's was saved, as far as that's known)
    with contextlib.closing(sqlite3.connect(settings.db_path)) as db, db:
        db.execute("UPDATE compared SET updated = NULL")
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: client.app.state.services.manager.copies.recalled)
        now = _updated(client)
        assert now.keys() == was.keys() and None not in now.values()
        saved = [(folder / name).stat().st_ctime for name in ("two.png", "three.jpg")]
        assert now["x/two.png"] == browse.stamp_at(max(saved))


def test_copies_are_kept_whole_or_found_again(tmp_path, monkeypatch):
    """Files coming, changing and going, known by a job, by the download folder, or both, with dl-ui
    stopped, killed (as it was keeping them, too), or its Settings' rules changed, now and then:
    each time it starts, every file's copies are those comparing every pair finds."""
    monkeypatch.setattr(copies, "KEPT_AT_ONCE", 7)

    async def run(seed: int) -> None:
        rng = random.Random(seed)
        await (db := Database(tmp_path / f"{seed}.db")).connect()
        store = Store(db)
        known = prints(rng, 120), prints(random.Random(seed + 100), 120)
        rules, there = alike.DEFAULT, {}

        async def started() -> Copies:
            mine = Copies(SimpleNamespace(store=store, tasks=Tasks(None)))
            mine.choose(rules)
            await mine._recall()
            for key in {*mine._from_jobs, *mine.folder.prints, *there}:  # (gathered, and walked)
                put(mine, key)
            merged = [p for both in there.values() if (p := dupes_prints.merged(*both))]
            pairs = {key: them for key, them in mine.pairs.items() if them}
            assert pairs == {key: them for key, them in every_pair(merged, rules).items() if them}
            return mine

        def put(mine: Copies, key: str) -> None:
            for kept, p in zip(
                (mine._from_jobs, mine.folder.prints), there.get(key, (None, None)), strict=True
            ):
                if kept.get(key) != p:
                    mine.change(key)
                    kept.update({key: p}) if p else kept.pop(key)
            mine.folder.files[key[2:]] = (len(key), "2026-12-26T10:00:00+00:00")
            mine._show(key)

        mine = await started()
        for turn in range(12):
            for n in rng.sample(range(120), 25):
                key = f"p:{n}"
                job, disk = (replace(rng.choice(known)[n], key=key) for _ in range(2))
                there[key] = rng.choice([(job, None), (None, disk), (job, disk), (None, None)])
                put(mine, key)
            if turn % 4 == 1:  # (killed: some kept, or none)
                keeping = asyncio.create_task(mine._keep())
                await asyncio.sleep(rng.random() / 100)
                keeping.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keeping
            elif turn % 4 != 2:
                await mine._keep()
                assert await store.get_setting("compared") == mine._compared_by()
                kept = compared.unpacked(*await store.compared())
                assert kept.pairs == {key: them for key, them in mine.pairs.items() if them}
            if turn % 4 == 3:
                rules = Rules(overall=rng.choice((0.6, 0.8)), named=0.6, named_most=20)
            mine = await started()
        await db.close()

    for seed in range(4):
        asyncio.run(run(seed))
