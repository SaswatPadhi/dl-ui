"""Every download's files compared, and their copies: found, in sets, ignored, gone and back."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import random
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from dlui import safefs
from dlui.api import dupes
from dlui.app import create_app
from dlui.disk import browse
from dlui.downloaders import Media
from dlui.errors import JobError
from dlui.media import previews, thumbs
from dlui.queue import pictures, tasks
from dlui.queue.dupes import copies
from dlui.queue.dupes import folder as dupes_folder
from dlui.queue.dupes import prints as dupes_prints
from tests.api import common
from tests.api.common import _LISTED, _counted, _dupes, _pictured, _serving
from tests.conftest import wait_until
from tests.support.dummy import Dummy
from tests.support.servers import video


def test_a_files_copies_are_counted_among_the_jobs_files(client, file_server, monkeypatch):
    """A picture's copies among every job's files, chosen or downloaded: found by what they look
    like as their pictures are fingerprinted (the same picture, whatever their names), and by
    their names (the same name, till both pictures are there: then, unlike, no copy); counted on
    each, with how many are downloaded. A file unchosen is no copy, nor is one of a job removed."""
    jobs = _pictured(client, file_server, monkeypatch, paths=True)

    def dupes(name: str) -> list:
        return _dupes(client, jobs[name])

    wait_until(lambda: dupes("a") == dupes("b") == [[2, 0], [2, 0], None])
    client.put(f"/api/jobs/{jobs['b']}/items", json={"selected": [1, 2]})
    wait_until(lambda: dupes("a") == [None, [2, 0], None])
    client.put(f"/api/jobs/{jobs['b']}/items", json={"selected": [0, 1, 2]})
    wait_until(lambda: dupes("a") == [[2, 0], [2, 0], None])
    services = client.app.state.services
    (services.settings.download_dir / "b").mkdir()
    (services.settings.download_dir / "b" / "Sunset (1).jpg").write_bytes(b"its bytes")
    client.portal.call(services.store.mark_done, jobs["b"], {"k0"})
    client.portal.call(services.store.found_at, jobs["b"], {0: "b/Sunset (1).jpg"})
    wait_until(lambda: dupes("a") == dupes("b") == [[2, 1], [2, 0], None])
    trashed = client.delete(f"/api/jobs/{jobs['b']}/items/0/file")
    assert trashed.status_code == 200, trashed.text
    wait_until(lambda: dupes("a") == [None, [2, 0], None])  # (in the trash: neither now)
    assert client.post("/api/trash/restore", json={"ids": [trashed.json()["id"]]}).json()[
        "restored"
    ]
    wait_until(lambda: dupes("a") == [[2, 1], [2, 0], None])
    client.delete(f"/api/jobs/{jobs['b']}")
    wait_until(lambda: dupes("a") == [None, None, None])


def test_a_files_copies_as_their_windows_list_them(client, file_server, monkeypatch):
    """A file's copies, each as its own window lists it, with how alike it is to the file, tagged
    (304 while they're the same). Ignored, a copy isn't one (nor once downloaded), till it's
    unignored. Those chosen go: downloaded ones to the trash, the others no longer chosen; and
    they're put back, chosen again."""
    jobs = _pictured(client, file_server, monkeypatch, paths=True)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
    asked = client.get(f"/api/dupes?job={jobs['a']}&idx=0")
    answer = asked.json()
    file, [copy] = answer["file"], answer["copies"]
    assert (file["job"], file["idx"], file["name"], file["width"], file["height"]) == (
        jobs["a"],
        0,
        "sunset.jpg",
        None,  # (its site's picture's size isn't its own)
        None,
    )
    assert (copy["job"], copy["idx"], copy["name"], copy["pictured"]) == (
        jobs["b"],
        0,
        "Sunset (1).jpg",
        True,
    )
    likeness = {k: copy[k] for k in ("exact", "visual", "named", "overall")}
    assert likeness == {"exact": False, "visual": 1, "named": 1, "overall": 1}
    assert (copy["width"], copy["height"]) == (None, None)  # (nor its)
    assert (file["tool"], copy["tool"]) == ("dummy", "dummy")
    assert answer["comparing"] is False and answer["thresholds"]["overall"] == 0.7
    again = {"If-None-Match": asked.headers["ETag"]}
    assert client.get(f"/api/dupes?job={jobs['a']}&idx=0", headers=again).status_code == 304
    assert client.get(f"/api/dupes?job={jobs['a']}&idx=9").status_code == 404
    assert client.get(f"/api/dupes?job={jobs['a']}&idx=2").json()["copies"] == []  # (beach's)

    cats = {"file": {"job": jobs["a"], "idx": 1}, "copies": [{"job": jobs["b"], "idx": 1}]}
    assert client.post("/api/dupes/ignore", json=cats).json() == {"ignored": 1}
    assert _dupes(client, jobs["a"]) == [[2, 0], None, None]
    services = client.app.state.services
    (services.settings.download_dir / "b").mkdir()
    for name in ("Sunset (1).jpg", "dog.jpg"):
        (services.settings.download_dir / "b" / name).write_bytes(b"its bytes")
    client.portal.call(services.store.mark_done, jobs["b"], {"k0", "k1"})
    client.portal.call(services.store.found_at, jobs["b"], {0: "b/Sunset (1).jpg", 1: "b/dog.jpg"})
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], None, None])  # (dog's, downloaded too)
    assert client.post("/api/dupes/unignore", json=cats).json() == {"unignored": 1}  # (its path)
    assert _dupes(client, jobs["a"]) == [[2, 1], [2, 1], None]

    sunsets = {"file": {"job": jobs["a"], "idx": 0}, "copies": [{"path": "b/Sunset (1).jpg"}]}
    gone = client.post("/api/dupes/trash", json=sunsets).json()
    assert (len(gone["entries"]), gone["unchosen"], gone["failed"]) == (1, [], [])
    wait_until(lambda: _dupes(client, jobs["a"]) == [None, [2, 1], None])
    client.post("/api/trash/restore", json={"ids": [gone["entries"][0]["id"]]})
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], [2, 1], None])
    beach = {"file": {"job": jobs["b"], "idx": 1}, "copies": [{"job": jobs["a"], "idx": 1}]}
    gone = client.post("/api/dupes/trash", json=beach).json()
    assert gone == {"entries": [], "unchosen": [{"job": jobs["a"], "idx": 1}], "failed": []}
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], None, None])
    client.post(f"/api/jobs/{jobs['a']}/items/choose", json={"items": [1]})
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], [2, 1], None])


def test_all_files_compared_anew_show_as_dl_uis_own(client, file_server, monkeypatch):
    """Files compared with each other anew, as Settings' thresholds change, show among the running
    tasks once that takes long, not before: as dl-ui's own, after the jobs', how far it is and with
    no way to stop it; and no longer once they are."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
    wait_until(lambda: client.get("/api/tasks").json() == [])
    go, rested, mine = asyncio.Event(), copies._rested, client.app.state.services.manager.copies

    async def resting(began: float) -> float:
        await go.wait()
        return await rested(began)

    def choose(overall: float) -> None:
        client.portal.call(go.clear)
        changes = {"duplicates": {"overall": overall}}
        assert client.put("/api/settings", json=changes).status_code == 200
        assert mine._rematching is not None

    monkeypatch.setattr(copies, "_rested", resting)
    monkeypatch.setattr(tasks, "LASTING", 60)
    choose(0.8)
    assert client.get("/api/tasks").json() == []
    client.portal.call(go.set)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, None])  # (the cat, the dog: 75%)
    wait_until(lambda: mine._rematching is None)

    monkeypatch.setattr(tasks, "LASTING", 0)
    choose(0.7)
    wait_until(lambda: client.get("/api/tasks").json())
    for body in ({"profile": ":server"}, {"job": "duplicates"}):  # (nothing of it stops)
        assert client.post("/api/tasks/stop", json=body).status_code == 200
        [own] = client.get("/api/tasks").json()
        [job] = own["jobs"]
        [group] = job["groups"]
        [task] = group["tasks"]
        assert (own["profile"], job["id"], group["kind"]) == (":server", "duplicates", "comparing")
        assert (task["what"], task["stops"], group["waiting"]) == ("6 files · 0%", False, 0)
        assert task["began"]
    client.portal.call(go.set)
    wait_until(lambda: client.get("/api/tasks").json() == [])
    assert _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None]


def _sets(client) -> dict[str, list[dict]]:
    """The sets of copies there are: by where the file kept in each is, its copies."""
    return {_at(one["file"]): one["copies"] for one in client.get("/api/dupes/sets").json()["sets"]}


def _at(file: dict) -> str:
    """Where a file is, as the sets have it."""
    return file.get("path") or f"{file['job']}:{file['idx']}"


def test_every_file_that_has_copies_is_in_a_set(client, file_server, monkeypatch):
    """The files that have copies, in sets of them, chosen or downloaded: the one to keep as its
    window lists it, the others by where they are, with how alike they are to it and how big they
    are, if that's known; and when it was last updated: as a copy was found, whatever became of its
    files since. One that's downloaded is kept unless another's clearly bigger."""

    def updated() -> list[str]:
        """When the sunsets' set was, and the cat's and the dog's."""
        sets = client.get("/api/dupes/sets").json()["sets"]
        return [one["updated"] for one in sorted(sets, key=lambda one: one["file"]["idx"])]

    def the_same() -> bool:
        """Whether they're told to be as they were, asked for again."""
        tag = client.get("/api/dupes/sets").headers["ETag"]
        return client.get("/api/dupes/sets", headers={"If-None-Match": tag}).status_code == 304

    began = browse.stamp_at(time.time())
    jobs = _pictured(client, file_server, monkeypatch, paths=True)
    a, b = jobs["a"], jobs["b"]
    # (the sunsets, the cat and the dog; not the beaches, of one name, till they're looked at)
    wait_until(lambda: {at.rpartition(":")[2] for at in _sets(client)} == {"0", "1"})
    wait_until(the_same)
    first = updated()
    assert min(first) > began
    asked = client.get("/api/dupes/sets")
    assert asked.json()["comparing"] in (True, False)
    sunset = next(one for one in asked.json()["sets"] if one["file"]["name"] == "sunset.jpg")
    assert (_at(sunset["file"]), sunset["file"]["thumb"] is not None) == (f"{a}:0", True)
    assert (sunset["file"]["dupes"], sunset["file"]["selected"]) == ([2, 0], True)
    assert sunset["copies"] == [
        {"job": b, "idx": 0, "name": "Sunset (1).jpg", "size": None, "overall": 1, "twin": None}
    ]

    services = client.app.state.services
    client.portal.call(services.store.update_items, a, {0: {"size": 5000}})
    (services.settings.download_dir / "b").mkdir()
    (services.settings.download_dir / "b" / "Sunset (1).jpg").write_bytes(b"x" * 4900)
    client.portal.call(services.store.mark_done, b, {"k0"})
    client.portal.call(services.store.update_items, b, {0: {"size": 4900}})
    client.portal.call(services.store.found_at, b, {0: "b/Sunset (1).jpg"})
    wait_until(lambda: "b/Sunset (1).jpg" in _sets(client))  # (not much smaller: it's kept)
    kept = next(
        one["file"]
        for one in client.get("/api/dupes/sets").json()["sets"]
        if one["file"].get("path") == "b/Sunset (1).jpg"
    )
    assert (kept["name"], kept["size"], kept["kind"]) == ("Sunset (1).jpg", 4900, "image")
    assert client.get("/api/thumbs/b/Sunset (1).jpg", params={"v": kept["thumb"]}).status_code in (
        200,
        404,  # (these bytes are no picture)
    )

    def copies() -> list[tuple]:
        of = _sets(client).get("b/Sunset (1).jpg", ())
        return [(_at(copy), copy["size"], copy["overall"]) for copy in of]

    wait_until(lambda: copies() == [(f"{a}:0", 5000, 1)])  # (its size, once that's gathered too)
    client.portal.call(services.store.update_items, a, {0: {"size": 9000}})
    wait_until(lambda: f"{a}:0" in _sets(client))  # (clearly bigger: that one is)
    assert updated() == first

    cats = {"file": {"job": a, "idx": 1}, "copies": [{"job": b, "idx": 1}]}
    client.post("/api/dupes/ignore", json=cats)
    assert list(_sets(client)) == [f"{a}:0"]
    client.post("/api/dupes/unignore", json=cats)
    assert len(_sets(client)) == 2
    client.put("/api/settings", json={"duplicates": {"overall": 0.8}})  # (the cat and the dog: 75%)
    wait_until(lambda: list(_sets(client)) == [f"{a}:0"])
    client.put("/api/settings", json={"duplicates": {"overall": 0.7}})
    wait_until(lambda: len(_sets(client)) == 2)
    assert (updated()[0], updated()[1] > first[1]) == (first[0], True)  # (found again)
    client.delete(f"/api/jobs/{b}")  # (its file's still in the downloads, till that goes too)
    wait_until(lambda: {_at(c) for c in _sets(client)[f"{a}:0"]} == {"b/Sunset (1).jpg"})
    client.delete("/api/files/b/Sunset (1).jpg")
    wait_until(lambda: _sets(client) == {})


def test_a_set_isnt_updated_as_its_files_are_downloaded(client, file_server, monkeypatch):
    """Copies found as they were listed are none found anew as they're downloaded, and known by
    their paths from then on: two of a set at once, too."""
    monkeypatch.setitem(_LISTED, "a", [("sunset.jpg", 1)])
    monkeypatch.setitem(_LISTED, "b", [("Sunset (1).jpg", 1), ("Sunset (2).jpg", 1)])
    jobs = _pictured(client, file_server, monkeypatch, paths=True)

    def copies() -> dict[str, float | None]:
        """The set's, but the one kept: how alike each is to it."""
        return {_at(copy): copy["overall"] for them in _sets(client).values() for copy in them}

    wait_until(lambda: [*copies().values()] == [1, 1])  # (by what they look like)
    [was] = client.get("/api/dupes/sets").json()["sets"]
    services = client.app.state.services
    paths = {0: "b/Sunset (1).jpg", 1: "b/Sunset (2).jpg"}
    (services.settings.download_dir / "b").mkdir()
    for path in paths.values():
        (services.settings.download_dir / path).write_bytes(b"its bytes")
    client.portal.call(services.store.update_items, jobs["b"], {0: {"size": 9}})
    client.portal.call(services.store.mark_done, jobs["b"], {"k0", "k1"})
    client.portal.call(services.store.found_at, jobs["b"], paths)
    wait_until(lambda: copies().keys() == {f"{jobs['a']}:0", paths[1]})
    [now] = client.get("/api/dupes/sets").json()["sets"]
    assert (_at(now["file"]), now["updated"]) == (paths[0], was["updated"])


def test_the_sets_of_copies_are_there_before_theyre_asked_for(client, file_server, monkeypatch):
    """They're listed as they change, whether or not a window asks: it has them at once as it
    opens, however long listing them again takes; what a window did alone is waited for."""
    monkeypatch.setattr(dupes, "READY", 0.02)
    services = client.app.state.services
    mine = services.manager.copies
    client.portal.call(mine.folder._walk_first.set)  # (the download folder's files, found now)
    jobs = _pictured(client, file_server, monkeypatch)

    def listed() -> list:
        return json.loads(was.answer.body)["sets"] if (was := dupes._listed.get(mine)) else []

    wait_until(lambda: {one["file"]["idx"] for one in listed()} == {0, 1})  # (none has asked)
    held, sets = [], mine.sets

    async def slow():
        held.append(asyncio.Event())
        await held[-1].wait()
        return await sets()

    monkeypatch.setattr(mine, "sets", slow)
    client.delete(f"/api/jobs/{jobs['b']}")
    wait_until(lambda: held)  # (being listed anew: the last ones meanwhile)
    assert len(_sets(client)) == 2
    monkeypatch.setattr(mine, "sets", sets)
    client.portal.call(held[0].set)
    wait_until(lambda: _sets(client) == {})


def test_a_sets_extra_copies_go_and_come_back(settings, registry, file_server, monkeypatch):
    """What's extra in sets of copies goes, as copies chosen do: downloaded, to the trash; to be,
    no longer chosen; at once no copies of what stays. A file that stays in a set never goes, nor
    does one that wouldn't leave a copy behind: what stays must be there, and downloaded if what
    goes is."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    data = random.Random(3).randbytes(1 << 16)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name in ("sunset.jpg", "sunset (1).jpg", "copy of it.jpg"):
        (folder / name).write_bytes(data)  # (no picture: the same bytes)

    def trash(*sets: tuple[dict, list[dict]]) -> dict:
        body = {"sets": [{"file": file, "copies": copies} for file, copies in sets]}
        answer = client.post("/api/dupes/sets/trash", json=body)
        assert answer.status_code == 200, answer.text
        return answer.json()

    def path(name: str) -> dict:
        return {"path": f"x/{name}"}

    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: [c["twin"] for c in _sets(client).get("x/sunset.jpg", [])] == [0, 0])
        jobs = _pictured(client, file_server, monkeypatch, paths=True)
        a, b = jobs["a"], jobs["b"]
        # (the jobs' sunsets, sure of each other, are a set; and by their names may be in this one)
        wait_until(lambda: len(_sets(client)) == 3)
        assert {_at(c) for c in _sets(client)["x/sunset.jpg"]} == {
            "x/sunset (1).jpg",
            "x/copy of it.jpg",
            f"{a}:0",
            f"{b}:0",
        }
        # a file that stays never goes; one goes once, though it's in two sets
        gone = trash(
            (path("sunset.jpg"), [path("sunset (1).jpg"), path("copy of it.jpg")]),
            (path("copy of it.jpg"), [path("sunset.jpg"), path("sunset (1).jpg")]),
        )
        assert (len(gone["entries"]), gone["unchosen"], gone["failed"]) == (1, [], [])
        assert sorted(p.name for p in folder.iterdir()) == ["copy of it.jpg", "sunset.jpg"]
        assert "x/sunset (1).jpg" not in {_at(c) for c in _sets(client)["x/sunset.jpg"]}  # (now)
        ids = [entry["id"] for entry in gone["entries"]]
        client.post("/api/trash/restore", json={"ids": ids})
        wait_until(
            lambda: (
                {_at(c) for c in _sets(client)["x/sunset.jpg"]}
                >= {"x/sunset (1).jpg", "x/copy of it.jpg"}
            )
        )
        # those to be: no longer chosen, and chosen again
        gone = trash((path("sunset.jpg"), [{"job": a, "idx": 0}, {"job": b, "idx": 0}]))
        assert gone["entries"] == gone["failed"] == []
        assert gone["unchosen"] == [{"job": a, "idx": 0}, {"job": b, "idx": 0}]
        assert all("path" in c for c in _sets(client)["x/sunset.jpg"])
        client.post(f"/api/jobs/{a}/items/choose", json={"items": [0]})
        wait_until(lambda: f"{a}:0" in {_at(c) for c in _sets(client)["x/sunset.jpg"]})
        # nothing that's here goes for one that isn't yet, nor for one that's gone
        gone = trash(({"job": a, "idx": 0}, [path("sunset.jpg"), {"job": b, "idx": 1}]))
        assert (gone["entries"], gone["unchosen"]) == ([], [{"job": b, "idx": 1}])
        why = "The item that stays isn't downloaded yet"
        assert gone["failed"] == [{"name": "x/sunset.jpg", "error": why}]
        (folder / "copy of it.jpg").unlink()
        outside = [{"path": "../x/sunset.jpg"}, {"path": "/etc/passwd"}, {"job": "none", "idx": 0}]
        for stays in (path("copy of it.jpg"), *outside):
            gone = trash((stays, [path("sunset.jpg")]))
            why = "The item that stays isn't there anymore"
            assert gone["failed"] == [{"name": "x/sunset.jpg", "error": why}]
        gone = trash((path("sunset.jpg"), [path("copy of it.jpg"), *outside]))
        assert [f["error"] for f in gone["failed"]] == ["This file isn't there anymore"] * 4
        assert sorted(p.name for p in folder.iterdir()) == ["sunset (1).jpg", "sunset.jpg"]
        assert client.post("/api/dupes/sets/trash", json={"sets": []}).status_code == 422


def test_what_an_open_copies_window_lacks_is_fetched(client, file_server, monkeypatch):
    """Only what's there is compared: files of the same name are copies till their pictures say,
    and those of other names aren't. A copies window opened fetches what it lacks (those of the
    file and its copies alone), and they're compared as they come."""
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, [2, 0]])  # (by their names)
    monkeypatch.setattr(
        dupes_folder, "AGAIN_AFTER", 60
    )  # (as one is fetched, gathered again at once)

    def asked(idx: int) -> dict:
        return client.get(f"/api/dupes?job={jobs['a']}&idx={idx}").json()

    first = asked(0)  # (once: asked again, what it lacked may have come)
    assert first["comparing"] and first["copies"][0]["visual"] is None
    wait_until(lambda: not asked(0)["comparing"])
    assert asked(0)["copies"][0]["visual"] == 1
    assert asked(2)["comparing"]
    wait_until(lambda: not asked(2)["comparing"])
    assert asked(2)["copies"] == []  # (unlike)
    assert _dupes(client, jobs["a"]) == [[2, 0], None, None]  # (cat's and dog's: never fetched)


def test_a_videos_copies_window_fetches_nothing_of_it_yet(client, file_server, monkeypatch):
    """What a video looks like is its frames' (to come): its copies window doesn't fetch its
    picture (again each time it asks, as that tells nothing more), nor says it's comparing."""
    monkeypatch.setitem(_LISTED, "a", [("clip.mp4", 1)])
    monkeypatch.setitem(_LISTED, "b", [("clip (1).mp4", 1)])
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0]])  # (by their names)
    asked, thumbnail = [], pictures.Pictures.thumbnail

    async def counted(self, job_id, idx, rank=0):
        asked.append((job_id, idx))
        return await thumbnail(self, job_id, idx, rank)

    monkeypatch.setattr(pictures.Pictures, "thumbnail", counted)
    for _ in range(3):
        assert not client.get(f"/api/dupes?job={jobs['a']}&idx=0").json()["comparing"]
    assert asked == []


def test_an_open_windows_lack_is_fetched_first_while_it_asks(client, file_server, monkeypatch):
    """What an open copies window lacks is fetched first, before what the file picker asks for,
    as long as it asks again within LEASE: then, a fetch still waiting its turn isn't."""
    monkeypatch.setattr(copies, "LEASE", 0.1)  # (and as often, it's looked at)
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    wait_until(lambda: _dupes(client, jobs["a"])[0] == [2, 0])
    now = [time.monotonic()]  # (the lease's clock: the test's, that moves as it says alone)
    monkeypatch.setattr(copies, "time", SimpleNamespace(monotonic=lambda: now[0]))
    waited, gone = [], []

    async def waiting(self, job_id, idx, rank=0):  # (its turn never comes)
        waited.append((job_id, idx, rank))
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            gone.append((job_id, idx))
            raise

    monkeypatch.setattr(pictures.Pictures, "thumbnail", waiting)
    for _ in range(4):  # (asked again within LEASE, twice that in all, looked at meanwhile: kept)
        assert client.get(f"/api/dupes?job={jobs['a']}&idx=0").json()["comparing"]
        now[0] += 0.05
        time.sleep(0.15)
    assert sorted(waited) == sorted([(jobs["a"], 0, -1), (jobs["b"], 0, -1)]) and not gone
    now[0] += 0.2  # (asked no more)
    wait_until(lambda: len(gone) == 2)
    failed = []

    async def failing(self, job_id, idx, rank=0):  # (there's none)
        failed.append(idx)
        raise JobError("Couldn't get a picture of this file", 404)

    monkeypatch.setattr(pictures.Pictures, "thumbnail", failing)
    client.get(f"/api/dupes?job={jobs['a']}&idx=2")
    wait_until(lambda: len(failed) == 2)  # (beach's, both)
    for _ in range(3):
        assert not client.get(f"/api/dupes?job={jobs['a']}&idx=2").json()["comparing"]
    assert len(failed) == 2  # (not asked for again, for a while)


def test_pictures_kept_before_fingerprints_get_theirs(settings, registry, file_server, monkeypatch):
    """Pictures an older dl-ui kept have no fingerprints: as dl-ui starts, they're fingerprinted,
    from themselves, one at a time, and their files' copies are found by them."""
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
    kept = list(settings.previews_dir.rglob("*.phash"))
    assert len(kept) == 6
    for fingerprint in kept:
        fingerprint.unlink()
    with contextlib.closing(sqlite3.connect(settings.db_path)) as db, db:
        for table in ("compared", "copies"):  # (nor did it keep what's compared)
            db.execute(f"DELETE FROM {table}")
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
        assert sorted(settings.previews_dir.rglob("*.phash")) == sorted(kept)


def test_pictures_and_videos_are_told_as_the_downloads_window_tells_them(
    client, file_server, monkeypatch
):
    """Pictures and videos are told by their names as the Downloads window tells them, whatever
    Python's types say; a job's file of a name that says nothing, or that it's an archive, a video
    if its tool says it may be (yt-dlp's, named by their titles); music not, whatever its tool
    says."""
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    names = ("My clip{}", "song{}.mp3", "a{}.jxl", "What's in my{}.zip")
    for album, more in (("a", ""), ("b", " (1)")):
        monkeypatch.setitem(_LISTED, album, [(name.format(more), 1) for name in names])
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    dupes = [[2, 0], None, [2, 0], [2, 0]]  # (by their names)
    wait_until(lambda: _dupes(client, jobs["a"]) == dupes)
    listed = client.get(f"/api/jobs/{jobs['a']}/items").json()
    assert not any(item.get("archive") for item in listed)


def test_videos_are_compared_by_the_clips_they_share(client, file_server, monkeypatch):
    """A video is compared by what it looks like as its clips are cut (from the file, downloaded;
    else through the relay), told as each is: the same video under another name is a copy;
    another of its name isn't, once their clips are cut. Their pictures count for them: two of
    unlike names, of the same picture (their sites' covers), are copies. Settings' clips changed,
    those cut before are of other moments than those cut since: no longer compared. (The clip of
    one downloaded gets to its job after its frames are fingerprinted: they count all the same.)"""
    patterns = {"trip.mp4": "testsrc", "Trip (1).mp4": "testsrc"}
    patterns |= {"clip.mp4": "testsrc2", "holiday.mp4": "testsrc", "IMG_77.mp4": "testsrc2"}

    async def source(self, item, options, ctx, run):
        video = f"/videos/{item.key}.mp4?seconds=20&source={patterns[item.name]}"
        return Media(file_server.url(video), duration=20.0)

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    share = safefs.share

    def late(source: Path, dest: Path, root: Path) -> None:
        if source.suffix == ".mp4":
            wait_until(lambda: source not in thumbs.framing())
        share(source, dest, root)

    monkeypatch.setattr(safefs, "share", late)
    monkeypatch.setitem(_LISTED, "a", [("trip.mp4", 1), ("clip.mp4", 2), ("holiday.mp4", 3)])
    monkeypatch.setitem(_LISTED, "b", [("Trip (1).mp4", 1), ("clip (1).mp4", 2), ("IMG_77.mp4", 3)])
    jobs = _pictured(client, file_server, monkeypatch, paths=True, fetched=False)
    services = client.app.state.services
    (services.settings.download_dir / "b").mkdir()
    (services.settings.download_dir / "b" / "clip (1).mp4").write_bytes(
        video(20, source="smptebars")
    )
    client.portal.call(services.store.mark_done, jobs["b"], {"k1"})
    client.portal.call(services.store.found_at, jobs["b"], {1: "b/clip (1).mp4"})
    clips = previews.Choice(prefetch=0, prefetch_clips=False, clip_places=(0.25, 0.75))
    monkeypatch.setattr(previews, "chosen", clips)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 1], None])  # (by their names)
    for job in jobs.values():
        assert client.get(f"/api/jobs/{job}/items/2/thumb").status_code == 200
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 1], [2, 0]])  # (by covers)
    for job, idx, n in itertools.product(jobs.values(), range(2), range(2)):
        assert client.get(f"/api/jobs/{job}/items/{idx}/preview/{n}").status_code == 200
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, [2, 0]])  # (another video)
    index = services.manager.copies.index  # (each clip's frames read)
    wait_until(lambda: sorted(len(p.clips) for p in index.prints.values()) == [0, 0, 2, 2, 2, 2])
    assert client.put("/api/settings", json={"previews": {"clip_count": 3}}).status_code == 200
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 1], [2, 0]])  # (names again)


def test_a_downloaded_videos_clips_count_whichever_window_cut_them(
    settings, registry, file_server, monkeypatch
):
    """A job's downloaded video is one video compared, the download folder's too: the clips the
    Downloads window cut of it count, though its job's file picker cut none."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(common, "_LISTED", {"a": [("trip.mp4", 1)]})
    for folder, name in (("x", "IMG_9.mp4"), ("b", "trip.mp4")):
        (settings.download_dir / folder).mkdir(parents=True)
        last = name == "IMG_9.mp4"  # (the same video, not the same bytes: by its looks)
        (settings.download_dir / folder / name).write_bytes(video(20, index_last=last))
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch, fetched=False)
        services = client.app.state.services
        client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
        client.portal.call(services.store.found_at, jobs["a"], {0: "b/trip.mp4"})
        for path, n in itertools.product(("b/trip.mp4", "x/IMG_9.mp4"), range(2)):
            assert client.get(f"/api/clips/{n}/{path}").status_code == 200
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 2]])
        assert _counted(client, "x") == {"IMG_9.mp4": [2, 2]}


def test_clips_cut_without_hashes_get_them_from_themselves(
    settings, registry, file_server, monkeypatch
):
    """Clips cut without their frames' fingerprints (by an older dl-ui, or their fingerprinting
    stopped) get them from the clips themselves, in the background, one at a time, a job's and
    the download folder's alike, shown among the running tasks: compared by them as they come."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_prints.Reader, "_lacks", lambda *args: None)  # (made only as asked)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(common, "_LISTED", {"a": [("trip.mp4", 1)]})

    async def source(self, item, options, ctx, run):
        return Media(file_server.url(f"/videos/{item.key}.mp4?seconds=20"), duration=20.0)

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    (settings.download_dir / "x").mkdir(parents=True)
    (settings.download_dir / "x" / "IMG_9.mp4").write_bytes(video(20))
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch, fetched=False)
        for n in range(2):
            assert client.get(f"/api/jobs/{jobs['a']}/items/0/preview/{n}").status_code == 200
            assert client.get(f"/api/clips/{n}/x/IMG_9.mp4").status_code == 200
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1]])  # (by their clips)
    hashes = sorted(settings.previews_dir.rglob("*.phash"))
    assert len(hashes) == 4
    for kept in hashes:  # (as an older dl-ui cut them)
        kept.unlink()
    go, grays = threading.Event(), previews.grays

    async def held(clip, root):
        await asyncio.to_thread(go.wait, 30)
        return await grays(clip, root)

    monkeypatch.setattr(previews, "grays", held)
    with TestClient(create_app(settings, registry)) as client:  # (dl-ui started again)
        with contextlib.ExitStack() as later:
            later.callback(go.set)

            def hashing() -> list[tuple[str, int, int]]:  # (whose, under way, waiting)
                return sorted(
                    (job["id"], len(group["tasks"]), group["waiting"])
                    for profile in client.get("/api/tasks").json()
                    for job in profile["jobs"]
                    for group in job["groups"]
                    if group["kind"] == "hashing"
                )

            wait_until(lambda: sum(n for _, _, n in hashing()) == 3)  # (one under way)
            assert [(job, sum(n)) for job, *n in hashing()] == sorted(
                [(jobs["a"], 2), ("downloads", 2)]
            )
        wait_until(lambda: sorted(settings.previews_dir.rglob("*.phash")) == hashes)
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1]])  # (by their clips, again)


def test_what_a_removed_jobs_files_were_said_not_to_be_copies_of_goes_with_it(
    client, file_server, monkeypatch
):
    """A job removed, what its files were said not to be copies of is forgotten: kept no more,
    nor known (what another job's were, still is); so it is of a job that's gone, as what
    removed jobs left is looked for (as dl-ui starts, and every day)."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["b"]) == [[2, 0], [2, 0], None])
    for idx in (0, 1):
        pair = {"file": {"job": jobs["a"], "idx": idx}, "copies": [{"job": jobs["b"], "idx": idx}]}
        assert client.post("/api/dupes/ignore", json=pair).json() == {"ignored": 1}
    services = client.app.state.services
    store, copies_ = services.store, services.manager.copies
    kept = (f"j:{jobs['b']}:0", f"j:{jobs['b']}:2")
    others = {kept, tuple(sorted(("j:gone:0", f"j:{jobs['b']}:1")))}
    client.portal.call(store.ignore, {*others, (f"j:{jobs['a']}:5", "j:zz:0")})  # (either way)
    assert client.delete(f"/api/jobs/{jobs['a']}").status_code == 204
    assert client.portal.call(store.ignored) == others
    assert copies_.ignored == set()  # (those added by hand weren't known)
    client.portal.call(services.manager._remove_orphans)
    assert client.portal.call(store.ignored) == {kept}


def test_a_job_removed_as_its_files_are_gathered_is_no_longer_compared(
    client, file_server, monkeypatch
):
    """A job removed while its files are being gathered (what was said not to be a copy of one,
    carried over as it's downloaded) isn't compared once that's done: nothing of it put back."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["b"]) == [[2, 0], [2, 0], None])
    sunsets = {"file": {"job": jobs["a"], "idx": 0}, "copies": [{"job": jobs["b"], "idx": 0}]}
    assert client.post("/api/dupes/ignore", json=sunsets).json() == {"ignored": 1}
    rekey, gather, gathered = copies.Copies._rekey, copies.Copies._gather, threading.Event()

    async def removing(self, was, now):  # (as its ignore's carried over)
        self.removed(jobs["a"])
        await rekey(self, was, now)

    async def told(self, job_id):
        await gather(self, job_id)
        if job_id == jobs["a"]:
            gathered.set()

    monkeypatch.setattr(copies.Copies, "_rekey", removing)
    monkeypatch.setattr(copies.Copies, "_gather", told)
    services = client.app.state.services
    client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
    client.portal.call(services.store.found_at, jobs["a"], {0: "a/sunset.jpg"})
    assert gathered.wait(10)
    assert _dupes(client, jobs["b"]) == [None, None, None]


def test_a_job_whose_files_take_long_to_gather_is_gathered_less_often(
    client, file_server, monkeypatch
):
    """A job's files are gathered again soon after they're written, but for a tenth of the time at
    most: one that downloads thousands of them writes one all along."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["b"]) == [[2, 0], [2, 0], None])
    services = client.app.state.services
    copies_, gathered = services.manager.copies, []
    wait_until(lambda: not copies_._due)
    gather = copies_._gather

    async def told(job_id):
        gathered.append(job_id)
        await gather(job_id)

    monkeypatch.setattr(copies_, "_gather", told)
    assert copies_._took[jobs["a"]] > 0
    copies_._took[jobs["a"]] = 60.0
    monkeypatch.setattr(dupes_folder, "RESTS", 10)
    for job in (jobs["a"], jobs["b"]):
        client.portal.call(services.store.update_items, job, {0: {"size": 5}})
    wait_until(lambda: jobs["b"] in gathered)
    time.sleep(0.2)
    assert jobs["a"] not in gathered and jobs["a"] in copies_._due
