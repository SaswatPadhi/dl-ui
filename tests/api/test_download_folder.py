"""The download folder's files compared: their pictures, clips, fingerprints and checksums, made
as they come and as the folder's walked."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import os
import random
import threading
import time

from fastapi.testclient import TestClient

from dlui import safefs
from dlui.app import create_app
from dlui.disk import browse, peeks, sums
from dlui.downloaders import Item, Media
from dlui.media import previews, thumbs
from dlui.queue import pictures
from dlui.queue.dupes import folder as dupes_folder
from tests.api import common
from tests.api.common import _counted, _dupes, _pictured, _serving, add
from tests.conftest import wait_listed, wait_until
from tests.support.dummy import Dummy
from tests.support.servers import picture, scene, video


def test_hashing_shows_among_the_running_tasks(settings, registry, file_server, monkeypatch):
    """Hashing shows among the running tasks while it's under way: a job's clips' frames under the
    job, the download folder's (of its files no job lists) under a job of its own, through no
    proxy, and there its files' pictures being made too, with how many wait their turn; and it
    stops from there, one at a time or all of it, those waiting too: not again till dl-ui starts
    again (as the job's files are gathered again, say)."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    go, held = threading.Event(), asyncio.Event()  # (the pool's threads, as few as can be)
    keep, make = previews.keep_frames, thumbs.from_file

    def keep_frames(clip, root, start):  # (in a thread: as they are)
        go.wait(30)
        return keep(clip, root, start)

    async def making(file, *args):
        await held.wait()
        return await make(file, *args)

    async def source(self, item, options, ctx, run):
        return Media(file_server.url(f"/videos/{item.key}.mp4?seconds=20"), duration=20.0)

    monkeypatch.setattr(previews, "keep_frames", keep_frames)
    monkeypatch.setattr(thumbs, "from_file", making)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    (folder / "v.mp4").write_bytes(video(20))
    for n in range(3):
        scene(n).save(folder / f"{n}.jpg")

    def shown(kind: str) -> dict[tuple[str, str], tuple[list[str], int]]:
        return {
            (p["profile"], job["id"]): ([t["what"] for t in group["tasks"]], group["waiting"])
            for p in client.get("/api/tasks").json()
            for job in p["jobs"]
            for group in job["groups"]
            if group["kind"] == kind
        }

    hashing = functools.partial(shown, "hashing")

    def making_now() -> tuple[list[str], int]:  # (the download folder's pictures)
        return shown("pictures").get((":server", "downloads"), ([], 0))

    def stop(**what) -> None:
        assert client.post("/api/tasks/stop", json=what).status_code == 200

    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(go.set)  # (before dl-ui stops: its threads, done)
        later.callback(client.portal.call, held.set)
        client.post("/api/queue/pause")
        job = add(client, files="a.mp4")["id"]
        client.post(f"/api/jobs/{job}/pause")
        wait_listed(client, job)
        for n in range(2):
            assert client.get(f"/api/jobs/{job}/items/0/preview/{n}").status_code == 200
        assert client.get("/api/clips/0/x/v.mp4").status_code == 200
        mine, folder, clip = ("direct", job), (":server", "downloads"), "v.mp4 · clip 1"
        name = client.get(f"/api/jobs/{job}/items").json()[0]["name"]
        wait_until(lambda: len(making_now()[0]) == 1)
        [made] = making_now()[0]
        assert made in {"0.jpg", "1.jpg", "2.jpg"}  # (then the others, and then the video)
        assert making_now()[1] == 3
        clips = [f"{name} · clip {n}" for n in (1, 2)]
        assert hashing() == {mine: (clips, 0), folder: ([clip], 0)}
        assert list(hashing()) == [folder, mine]  # (dl-ui's own first)

        def tasks(job_id: str, kind: str) -> list[dict]:
            return next(
                group["tasks"]
                for profile in client.get("/api/tasks").json()
                for shown in profile["jobs"]
                if shown["id"] == job_id
                for group in shown["groups"]
                if group["kind"] == kind
            )

        copies_ = client.app.state.services.manager.copies
        stop(job=job, task=tasks(job, "hashing")[0]["id"])
        wait_until(lambda: hashing()[mine] == (clips[1:], 0))
        client.portal.call(copies_._gather, job)  # (its clip without, not fingerprinted from it)
        assert hashing()[mine] == (clips[1:], 0)
        stop(job="downloads", task=tasks("downloads", "pictures")[0]["id"])  # (the next one's turn)
        wait_until(lambda: making_now()[0] not in ([], [made]) and making_now()[1] == 2)
        stop(job="downloads", kind="pictures")  # (all of those: not its hashing)
        wait_until(lambda: making_now() == ([], 0))
        assert folder in hashing()
        client.portal.call(
            copies_.folder.read_now, "x/0.jpg"
        )  # (not made as it's read again, either)
        assert making_now() == ([], 0)
        stop(profile=":server")  # (all of it)
        wait_until(lambda: folder not in hashing())
        assert mine in hashing()
        stop(job=job)
        wait_until(lambda: hashing() == {})
        client.portal.call(copies_._gather, job)
        assert hashing() == {}


def test_the_download_folders_videos_are_compared_by_the_clips_they_share(
    settings, registry, monkeypatch
):
    """The download folder's videos are compared by their clips too, as the Downloads window
    cuts them (named for Settings' clips then, whatever they were), and by their pictures: the
    same video by a name unlike its own is a copy. A short video's clip, from its start, shares
    nothing with a long one's, from other moments: their names tell. Settings' clips changed,
    they're no longer compared by them, till they're cut again."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(pictures.Pictures, "unviewed", _never)  # (cut as they're asked for alone)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    sources = {"trip.mp4": "testsrc", "IMG_9.mp4": "testsrc", "spin.mp4": "testsrc2"}
    sources |= {"whirl.mp4": "testsrc2", "bars.mp4": "smptebars", "tv.mp4": "smptebars"}
    for name, source in sources.items():  # (the same videos, not the same bytes: by their looks)
        last = name in ("IMG_9.mp4", "whirl.mp4", "tv.mp4")
        (folder / name).write_bytes(video(20, index_last=last, source=source))
    (folder / "Spin (1).mp4").write_bytes(video(5, source="testsrc2"))
    named = dict.fromkeys(sources) | {"spin.mp4": [2, 2], "Spin (1).mp4": [2, 2]}
    pictured = {"bars.mp4": [2, 2], "tv.mp4": [2, 2]}

    def clipped(*names: str, clips: int = 2) -> None:
        for name, n in itertools.product(names, range(clips)):
            assert client.get(f"/api/clips/{n}/x/{name}").status_code == 200

    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: _counted(client, "x") == named)
        clipped("trip.mp4", "IMG_9.mp4", clips=1)  # (as Settings has clips first)
        trips = {"trip.mp4": [2, 2], "IMG_9.mp4": [2, 2]}
        wait_until(lambda: _counted(client, "x") == named | trips)
        monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
        clipped("spin.mp4", "whirl.mp4")
        clipped("Spin (1).mp4", clips=1)
        for name in pictured:
            assert client.get(f"/api/thumbs/x/{name}").status_code == 200
        spins = {"spin.mp4": [3, 3], "whirl.mp4": [2, 2]}  # (whirl's: by its clips alone)
        wait_until(lambda: _counted(client, "x") == named | trips | spins | pictured)
        index = client.app.state.services.manager.copies.index  # (each clip's frames read)
        wait_until(
            lambda: sorted(len(p.clips) for p in index.prints.values()) == [0, 0, 1, 1, 1, 2, 2]
        )
        assert client.put("/api/settings", json={"previews": {"clip_count": 3}}).status_code == 200
        wait_until(lambda: _counted(client, "x") == named | pictured)


async def _never(self) -> None:
    """(What windows show is never done: what's made in the background never gets its turn.)"""
    await asyncio.Event().wait()


def test_the_download_folders_pictures_stopped_stay_stopped_as_its_files_are_read_again(
    settings, registry, monkeypatch
):
    """The download folder's files whose pictures were stopped from the running tasks, one being
    made and one waiting, don't have them made as they're read again (their whole checksums had,
    say), till dl-ui starts again or they change."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for n in range(2):
        scene(n).save(folder / f"{n}.png")
    go, made, make = threading.Event(), [], thumbs.from_file

    async def holding(*args):
        made.append(args[0].name)
        await asyncio.to_thread(go.wait, 30)
        return await make(*args)

    monkeypatch.setattr(thumbs, "from_file", holding)
    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(go.set)
        copies_ = client.app.state.services.manager.copies
        wait_until(
            lambda: made and len(copies_.folder.unmade) == 1
        )  # (one being made, one waiting)
        stop = {"job": "downloads", "kind": "pictures"}
        assert client.post("/api/tasks/stop", json=stop).status_code == 200
        wait_until(lambda: copies_.folder._makes is None)
        for n in range(2):
            client.portal.call(copies_.folder.read_now, f"x/{n}.png")
        assert (copies_.folder._makes, len(made)) == (None, 1)


def _flipped(data: bytes, *at: int) -> bytes:
    """``data`` with a bit of each of these bytes changed."""
    changed = bytearray(data)
    for n in at:
        changed[n] ^= 1
    return bytes(changed)


def _holding(monkeypatch) -> tuple[list[str], list[threading.Event]]:
    """Each whole checksum held till the last of the events given is set; the files they're of,
    as they're held."""
    gates, held, whole = [threading.Event()], [], sums.whole

    async def holding(root, rel):
        held.append(rel)
        await asyncio.to_thread(gates[-1].wait, 30)
        return await whole(root, rel)

    monkeypatch.setattr(sums, "whole", holding)
    return held, gates


def _sums_kept(settings) -> list[int]:
    """How many checksums are kept of each file (partial, and whole), in order."""
    kept = settings.previews_dir / peeks.FILES
    return sorted(len(p.read_text().split()) for p in kept.glob("*.sum"))


def test_the_download_folders_files_of_the_same_bytes_are_exact_copies(
    settings, registry, monkeypatch
):
    """Files of the download folder that are the same bytes are exact copies, whatever their names:
    of those of the same size as another, a partial checksum is made (of their start, middle and
    end), and of those whose partial ones are the same too, the whole one: in the background,
    once what windows show is made, shown among the running tasks, and kept (not made again as
    dl-ui starts again). One of another size isn't read at all, nor an empty one."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    waiting, idle = [], threading.Event()

    async def unviewed(self):  # (what windows show, made: once it's set)
        waiting.append(asyncio.current_task())
        await asyncio.to_thread(idle.wait, 30)

    monkeypatch.setattr(pictures.Pictures, "unviewed", unviewed)
    data = random.Random(5).randbytes(1 << 20)
    alike = {"trip.mp4": data, "IMG_9.mp4": data, "x.mp4": _flipped(data, 100_000)}  # (unread)
    unlike = {f"{n}.mp4": _flipped(data, at) for n, at in enumerate([10, 1 << 19, (1 << 20) - 9])}
    others = {"y.mp4": data[:-1], "a.mp4": b"", "b.mp4": b""}
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name, content in (alike | unlike | others).items():
        (folder / name).write_bytes(content)
    held, gates = _holding(monkeypatch)
    counted = dict.fromkeys([*alike, *unlike, *others]) | {"trip.mp4": [2, 2], "IMG_9.mp4": [2, 2]}
    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(gates[-1].set)
        later.callback(idle.set)
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: copies_.checksums._summing in waiting)
        assert _sums_kept(settings) == []  # (none made meanwhile)
        idle.set()
        wait_until(lambda: held)  # (the first whole one, of three)
        [folder_shown] = [
            group
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            if job["id"] == "downloads"
            for group in job["groups"]
            if group["kind"] == "hashing"
        ]
        name = held[0].rpartition("/")[2]
        assert ([t["what"] for t in folder_shown["tasks"]], folder_shown["waiting"]) == (
            [f"{name} · checksum"],
            2,
        )
        gates[-1].set()
        wait_until(lambda: _counted(client, "x") == counted)
        [copy] = client.get("/api/dupes", params={"path": "x/trip.mp4"}).json()["copies"]
        assert (copy["path"], copy["exact"], copy["overall"]) == ("x/IMG_9.mp4", True, 1)
        wait_until(lambda: _sums_kept(settings) == [1, 1, 1, 2, 2, 2])  # (none of y, a, b)
    assert sorted(held) == ["x/IMG_9.mp4", "x/trip.mp4", "x/x.mp4"]
    with TestClient(create_app(settings, registry)) as client:
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: copies_.gathered)  # (walked again: what's to be had is known)
        assert (client.portal.call(copies_.checksums._todo), len(held)) == ([], 3)
        assert _counted(client, "x") == counted


def test_a_jobs_downloaded_file_is_an_exact_copy_of_one_of_the_same_bytes(
    settings, registry, file_server, monkeypatch
):
    """A job's downloaded file and a file of the download folder of the same bytes, by unlike
    names, are exact copies: of the job's file, as its job has it too."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(common, "_LISTED", {"a": [("trip.mp4", 1)]})
    data = random.Random(7).randbytes(1 << 16)
    for folder, name in (("x", "IMG_9.mp4"), ("b", "trip.mp4")):
        (settings.download_dir / folder).mkdir(parents=True)
        (settings.download_dir / folder / name).write_bytes(data)
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch, fetched=False)
        services = client.app.state.services
        client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
        client.portal.call(services.store.found_at, jobs["a"], {0: "b/trip.mp4"})
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 2]])
        asked = client.get("/api/dupes", params={"job": jobs["a"], "idx": 0}).json()
        assert [(c["path"], c["exact"]) for c in asked["copies"]] == [("x/IMG_9.mp4", True)]


def test_checksums_stopped_from_the_running_tasks_stay_stopped(settings, registry, monkeypatch):
    """Checksums stopped from the running tasks aren't made again (till dl-ui starts again, or
    their files change): one, and then the whole ones of those its partial one was the same as,
    if none other's is (those of others still are); or all of the download folder's, those
    waiting their turn too, no longer shown waiting (nor those of files gone meanwhile) though
    what windows show is being made."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    data, other = (random.Random(n).randbytes(1 << 16) for n in (8, 9))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name, content in (("p.mp4", data), ("q.mp4", data), ("u.mp4", other), ("v.mp4", other)):
        (folder / name).write_bytes(content)
    held, gates = _holding(monkeypatch)
    partly, partial, idle = [], sums.partial, threading.Event()
    idle.set()

    def counting(root, rel, size):  # (in a thread)
        partly.append(rel)
        return partial(root, rel, size)

    async def unviewed(self):  # (what windows show, made: while it's set)
        await asyncio.to_thread(idle.wait, 30)

    monkeypatch.setattr(sums, "partial", counting)
    monkeypatch.setattr(pictures.Pictures, "unviewed", unviewed)

    def stop(**what) -> None:
        assert client.post("/api/tasks/stop", json={"job": "downloads", **what}).status_code == 200

    def hashing() -> list[tuple[list[str], int]]:  # (the download folder's: under way, waiting)
        return [
            ([task["id"] for task in group["tasks"]], group["waiting"])
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            if job["id"] == "downloads"
            for group in job["groups"]
            if group["kind"] == "hashing"
        ]

    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(idle.set)
        later.callback(lambda: gates[-1].set())
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: held)
        [([task], _)] = hashing()
        stop(task=task)
        wait_until(lambda: len(held) == 2)  # (the other two's first: neither of its pair's)
        assert [waiting for _, waiting in hashing()] == [1]
        gates[-1].set()
        wait_until(lambda: copies_.checksums._summing is None)
        assert (len(held), _sums_kept(settings)) == (3, [1, 1, 2, 2])
        idle.clear()
        for name in ("r.mp4", "s.mp4", "t.mp4"):
            (folder / name).write_bytes(data + b"!")
        client.portal.call(copies_.folder.walk_soon)
        wait_until(lambda: hashing() == [([], 3)])  # (their partial ones, after the windows')
        (folder / "r.mp4").unlink()
        client.portal.call(copies_.folder.walk_soon)
        wait_until(lambda: hashing() == [([], 2)])  # (r's no longer: it's gone)
        stop(kind="hashing")
        assert hashing() == []
        idle.set()
        wait_until(lambda: copies_.checksums._summing is None)
        assert (len(partly), len(held), _sums_kept(settings)) == (4, 3, [1, 1, 2, 2])
        names = ["p.mp4", "q.mp4", "u.mp4", "v.mp4", "s.mp4", "t.mp4"]
        pair = names[2:4] if held[0].rpartition("/")[2] in names[:2] else names[:2]  # (not stopped)
        assert _counted(client, "x") == dict.fromkeys(names) | {name: [2, 2] for name in pair}
        was = peeks.key_of(held[0], *copies_.folder.files[held[0]])
        (changed := settings.download_dir / held[0]).write_bytes(_flipped(data, 0))  # (stopped)
        os.utime(changed, (when := changed.stat().st_mtime + 5, when))
        now = peeks.key_of(held[0], changed.stat().st_size, browse.stamp(changed.stat()))
        client.portal.call(copies_.folder.walk_soon)
        kept = settings.previews_dir / peeks.FILES
        wait_until(lambda: (kept / f"{now}.sum").exists() and not (kept / f"{was}.sum").exists())
        assert _sums_kept(settings) == [1, 1, 2, 2]  # (as it is now: as it was, gone)


def test_a_file_changed_as_its_checksum_is_made_is_had_again(settings, registry, monkeypatch):
    """A file of the download folder that changes as its whole checksum is made (seen to, as the
    folder's walked meanwhile): what's made of it isn't kept, and its checksums are had again,
    as it is now."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    data = random.Random(6).randbytes(1 << 18)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name in ("p.mp4", "q.mp4"):
        (folder / name).write_bytes(data)
    held, gates = _holding(monkeypatch)
    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(gates[-1].set)
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: held)
        changed = settings.download_dir / held[0]
        was = peeks.key_of(held[0], *copies_.folder.files[held[0]])
        changed.write_bytes(_flipped(data, 0))  # (its partial checksum is another now)
        os.utime(changed, (when := changed.stat().st_mtime + 5, when))
        now = peeks.key_of(held[0], changed.stat().st_size, browse.stamp(changed.stat()))
        client.portal.call(copies_.folder.walk_soon)
        wait_until(lambda: copies_.folder.files[held[0]][1] == browse.stamp(changed.stat()))
        gates[-1].set()
        kept = settings.previews_dir / peeks.FILES
        wait_until(lambda: (kept / f"{now}.sum").exists() and not (kept / f"{was}.sum").exists())
        assert _sums_kept(settings) == [1, 1]  # (the other's, and its own as it is now)
        assert _counted(client, "x") == {"p.mp4": None, "q.mp4": None}
    assert len(held) == 1


def test_the_download_folders_files_are_compared_too(settings, registry, monkeypatch):
    """The download folder's pictures and videos are compared too, from FIRST_WALK on: a picture
    by what it looks like, a video by its name; not a file of another kind, nor a hidden one.
    Counted on the folder's listing. One moved to the trash is no longer compared, and one put
    back is again."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    scene(1).save(folder / "sunset.jpg")
    scene(1).save(folder / "IMG_0001.png")  # (the same picture, another name)
    scene(2).save(folder / "lake.jpg")
    for name in ("clip.mp4", "Clip (1).mp4", "sunset.txt"):
        (folder / name).write_bytes(name.encode())  # (not the same bytes: by their names)
    (settings.download_dir / ".kept").mkdir()
    scene(1).save(settings.download_dir / ".kept" / "sunset.jpg")
    sunsets, clips = {"sunset.jpg": [2, 2], "IMG_0001.png": [2, 2]}, [2, 2]
    with TestClient(create_app(settings, registry)) as client:
        wait_until(
            lambda: (
                _counted(client, "x")
                == {
                    **sunsets,
                    "lake.jpg": None,
                    "clip.mp4": clips,
                    "Clip (1).mp4": clips,
                    "sunset.txt": None,
                }
            )
        )
        gone = client.delete("/api/files/x/IMG_0001.png").json()
        wait_until(lambda: _counted(client, "x")["sunset.jpg"] is None)
        client.post("/api/trash/restore", json={"ids": [gone["id"]]})
        wait_until(lambda: _counted(client, "x")["sunset.jpg"] == [2, 2])


def test_a_files_picture_and_clips_are_made_as_its_downloaded(settings, registry, monkeypatch):
    """As a job's files are downloaded, their pictures and videos' clips are made from them, with
    what they look like, before any window asks, and once for every window: a copy of one is
    found, and its job's window has them too, its picture still there once it's in the trash."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    files = {"trip.mp4": video(20), "beach.png": picture("red")}

    async def list_items(self, url, options, ctx, run, found=None):
        beach = "http://127.0.0.1:9/beach.png"  # (as an open directory's: its picture is itself)
        return [
            Item("trip.mp4", "trip.mp4"),
            Item("beach.png", "beach.png", url=beach, thumb=beach),
        ]

    def found(self, ctx, items):
        return {item.key: str(ctx.download_dir / "b" / item.key) for item in items}

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "paths", found)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: item.name.endswith(".mp4"))
    (settings.download_dir / "x").mkdir(parents=True)
    (settings.download_dir / "x" / "IMG_9.mp4").write_bytes(video(20, index_last=True))
    with TestClient(create_app(settings, registry)) as client:
        manager = client.app.state.services.manager
        wait_until(lambda: manager.copies.gathered and not manager.copies.comparing(), timeout=60)
        body = {"url": "https://a.b/c", "tool": "dummy", "paused": True}
        job = client.post("/api/jobs", json=body).json()[0]["id"]
        wait_listed(client, job)
        (settings.download_dir / "b").mkdir()
        for name, content in files.items():
            (settings.download_dir / "b" / name).write_bytes(content)
        client.portal.call(manager.store.mark_done, job, {*files})
        client.portal.call(manager.store.found_at, job, {n: f"b/{f}" for n, f in enumerate(files)})
        # (by its clips, or its picture)
        wait_until(lambda: _dupes(client, job) == [[2, 2], None], timeout=60)
        wait_until(
            lambda: not (manager.copies.comparing() or manager.copies.folder._makes), timeout=60
        )

        async def never(*args) -> bool:
            raise AssertionError("made again")

        for module, made in ((thumbs, "from_file"), (thumbs, "_make"), (previews, "cut")):
            monkeypatch.setattr(module, made, never)
        monkeypatch.setattr(pictures, "cut", never)
        items = f"/api/jobs/{job}/items"
        for path in (
            f"{items}/0/thumb",
            f"{items}/1/thumb",
            *(f"{items}/0/preview/{n}" for n in (0, 1)),
        ):
            assert client.get(path).status_code == 200, path
        client.delete("/api/files/b/beach.png")
        beach = client.get(items).json()[1]
        assert (beach["done"], beach["pictured"]) == (False, True)
        assert client.get(f"{items}/1/thumb").status_code == 200


def test_what_was_there_has_its_pictures_made_after_whats_just_come(
    settings, registry, monkeypatch
):
    """The download folder's files that were there have their pictures made too, the photos
    first, from the newest, then the videos; a file downloaded meanwhile goes before them (one
    that comes just after the folder's walked past it, too: it's known from then on)."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir).mkdir(parents=True)
    for age, name in enumerate(["v.mp4", "c.jpg", "b.jpg", "a.jpg"]):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (1e9 - age * 60, 1e9 - age * 60))
    made, first = [], asyncio.Event()

    async def making(real, *args) -> bool:
        made.append(real.name)
        await first.wait()
        return False

    def come(name: str) -> None:
        (folder / name).write_bytes(b"x")
        client.portal.call(
            client.app.state.services.manager.copies.folder.came, [str(folder / name)]
        )

    walked, totals = threading.Event(), browse.totals

    def walking(*args):
        found = totals(*args)
        walked.wait(30)
        return found

    monkeypatch.setattr(browse, "totals", walking)
    monkeypatch.setattr(thumbs, "from_file", making)
    with TestClient(create_app(settings, registry)) as client:
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: copies_.folder.since is not None)
        come("early.jpg")
        wait_until(lambda: made)
        walked.set()
        wait_until(lambda: len(copies_.folder.unmade) == 4)
        come("new.jpg")
        wait_until(lambda: "new.jpg" in copies_.folder.unmade)
        client.portal.call(first.set)
        wait_until(lambda: len(made) == 6)
        assert made == ["early.jpg", "new.jpg", "c.jpg", "b.jpg", "a.jpg", "v.mp4"]
        assert "early.jpg" in copies_.folder.files


def test_pictures_and_clips_last_as_long_as_their_file(settings, registry, monkeypatch):
    """A month on, the pictures and clips of files that are still there stay (not made again),
    and those of files gone go, as does what was left half made."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    scene(1).save(folder / "photo.png")
    scene(2).save(folder / "gone.png")
    (folder / "clip.mp4").write_bytes(video(20))
    kept = settings.previews_dir / peeks.FILES
    with TestClient(create_app(settings, registry)) as client:
        copies_ = client.app.state.services.manager.copies
        # (each picture with its fingerprint; the video's length, and its clips with theirs)
        names = functools.partial(safefs.names, kept, settings.download_dir)
        wait_until(
            lambda: len(names()) == 3 * 2 + 1 + 2 * 2 and not copies_.folder._makes, timeout=60
        )
        keys = {path: key for key, path in copies_.folder._kept_as.items()}
    there = {path.name for path in kept.iterdir() if keys["x/gone.png"] not in path.name}
    (kept / f"{keys['x/photo.png']}-0123abcd.part").touch()
    for path in kept.iterdir():
        os.utime(path, (time.time() - 40 * 86400,) * 2)
    (folder / "gone.png").unlink()
    made = []

    async def making(real, *args) -> bool:
        made.append(real.name)
        return False

    monkeypatch.setattr(thumbs, "from_file", making)
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: {path.name for path in kept.iterdir()} == there)
        assert made == []


def test_what_an_open_copies_window_of_the_download_folders_lacks_is_made_first(
    settings, registry, monkeypatch
):
    """What an open copies window of the download folder's files lacks is made first, from the
    files (their small copies, as it shows them), the background's fingerprinting waiting its
    turn; and they're compared as they come."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(pictures.Pictures, "unviewed", _never)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    for name, seed in (("sunset.jpg", 1), ("Sunset (1).jpg", 1), ("sunset (2).jpg", 3)):
        scene(seed).save(folder / name)
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: list(_counted(client, "x").values()) == [[3, 3]] * 3)  # (by name)

        def asked() -> dict:
            return client.get("/api/dupes", params={"path": "x/sunset.jpg"}).json()

        first = asked()  # (once: asked again, what it lacked may have come)
        assert first["comparing"] and [c["visual"] for c in first["copies"]] == [None, None]
        wait_until(lambda: not asked()["comparing"])
        assert [(c["path"], c["visual"]) for c in asked()["copies"]] == [("x/Sunset (1).jpg", 1)]
        assert (asked()["file"]["width"], asked()["file"]["height"]) == (800, 600)  # (its own)
        roundabout = client.get("/api/dupes", params={"path": "x//./sunset.jpg"}).json()
        assert roundabout["file"] == asked()["file"]  # (as its path is said plainly)
        assert _counted(client, "x")["sunset (2).jpg"] is None  # (unlike)
        assert len(list((settings.previews_dir / peeks.FILES).glob("*.webp"))) == 3


def test_the_download_folders_pictures_are_fingerprinted_once_windows_are_shown(
    settings, registry, monkeypatch
):
    """The download folder's pictures are fingerprinted in the background once what a window
    shows is made, not meanwhile."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    walk, totals = threading.Event(), browse.totals

    def walked(*args):  # (once the window's under way)
        walk.wait(10)
        return totals(*args)

    monkeypatch.setattr(browse, "totals", walked)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    scene(1).save(folder / "sunset.jpg")
    scene(2).save(folder / "Sunset (1).jpg")
    with TestClient(create_app(settings, registry)) as client:
        viewing = client.app.state.services.manager.pictures.viewing()
        client.portal.call(viewing.__enter__)
        walk.set()
        both = {"sunset.jpg": [2, 2], "Sunset (1).jpg": [2, 2]}  # (by their names)
        wait_until(lambda: _counted(client, "x") == both)
        time.sleep(0.3)  # (no fingerprint meanwhile)
        assert not list((settings.previews_dir / peeks.FILES).glob("*.phash"))
        client.portal.call(viewing.__exit__, None, None, None)
        wait_until(lambda: _counted(client, "x") == {"sunset.jpg": None, "Sunset (1).jpg": None})


def test_a_downloaded_file_is_one_file_compared_its_jobs_and_the_folders(
    settings, registry, file_server, monkeypatch
):
    """A job's downloaded file is one file compared, the download folder's too: the fingerprint
    the folder tells of it (made from the file) where its job's listing has a thumbnail's (its
    site's picture of it, unlike it). Its job removed, it's still compared, as the folder's."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(common, "_LISTED", {"a": [("beach.jpg", 5)]})
    (settings.download_dir / "x").mkdir(parents=True)
    scene(4).save(settings.download_dir / "x" / "IMG_7.png")
    (settings.download_dir / "x" / "notes.txt").write_text("x")
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)
        (settings.download_dir / "b").mkdir()
        scene(4).save(settings.download_dir / "b" / "beach.jpg")  # (not its site's picture)
        services = client.app.state.services
        client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
        client.portal.call(services.store.found_at, jobs["a"], {0: "b/beach.jpg"})
        asked = f"/api/dupes?job={jobs['a']}&idx=0"
        wait_until(lambda: client.get(asked).status_code == 200)  # (by its path)
        client.delete("/api/files/x/notes.txt")  # (walked again, its job's thumbnail known)
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 2]])
        assert _counted(client, "b") == {"beach.jpg": [2, 2]}
        file = client.get(asked).json()["file"]
        assert (file["width"], file["height"]) == (800, 600)  # (the file's own)
        assert client.delete(f"/api/jobs/{jobs['a']}").status_code == 204
        assert _counted(client, "x") == {"IMG_7.png": [2, 2]}


def test_the_download_folder_is_walked_again_now_and_then(settings, registry, monkeypatch):
    """The download folder is walked again every WALK_EVERY: a file put there by something else
    is compared then."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(dupes_folder, "WALK_EVERY", 0.05)
    (settings.download_dir / "x").mkdir(parents=True)
    scene(4).save(settings.download_dir / "x" / "IMG_7.png")
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: list((settings.previews_dir / peeks.FILES).glob("*.phash")))
        scene(4).save(settings.download_dir / "x" / "IMG_8.png")
        wait_until(lambda: _counted(client, "x") == {"IMG_7.png": [2, 2], "IMG_8.png": [2, 2]})


def test_files_are_fingerprinted_and_checksummed_as_many_at_once_as_settings_say(
    settings, registry, monkeypatch
):
    """The download folder's files have their pictures made, what they look like with them, and
    their checksums, as many at once as Settings says: one of each, by default; more as soon as it
    says so, or as more come. The photos' come first."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for n in range(3):
        (folder / f"{n}.mp4").write_bytes(b"the same bytes" * 1000)
    for n in range(2):
        scene(n).save(folder / f"{n}.jpg")
    held, gates = _holding(monkeypatch)  # (whole checksums)
    making, make, gate = [], thumbs.from_file, asyncio.Event()  # (few threads in the pool)

    async def holding(real, *args):
        making.append(real.name)
        await gate.wait()
        return await make(real, *args)

    monkeypatch.setattr(thumbs, "from_file", holding)

    def shown() -> dict[str, tuple[int, int]]:  # (the download folder's: under way, waiting)
        return {
            group["kind"]: (len(group["tasks"]), group["waiting"])
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            if job["id"] == "downloads"
            for group in job["groups"]
        }

    def at_once(**changes) -> None:
        assert client.put("/api/settings", json={"duplicates": changes}).status_code == 200

    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(client.portal.call, gate.set)
        later.callback(lambda: gates[-1].set())
        wait_until(lambda: making and held)
        assert making[0].endswith(".jpg")
        assert shown() == {"pictures": (1, 4), "hashing": (1, 2)}
        at_once(fingerprints=6)
        wait_until(lambda: len(making) == 5)
        scene(2).save(folder / "2.jpg")
        client.portal.call(client.app.state.services.manager.copies.folder.walk_soon)
        wait_until(lambda: len(making) == 6)  # (as it's found: there's room)
        assert (len(held), shown()) == (1, {"pictures": (6, 0), "hashing": (1, 2)})
        at_once(checksums=3)
        wait_until(lambda: len(held) == 3)
        client.portal.call(gate.set)
        gates[-1].set()
        mp4s = {f"{n}.mp4": [3, 3] for n in range(3)}  # (exact copies: three, downloaded)
        jpgs = dict.fromkeys(f"{n}.jpg" for n in range(3))
        wait_until(lambda: _counted(client, "x") == jpgs | mp4s and shown() == {})
