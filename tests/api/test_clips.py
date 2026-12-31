"""Videos' clips, cut as a window asks for them: which goes first, and one that can't be cut just
now."""

from __future__ import annotations

import asyncio
import concurrent.futures
import sys
import threading
import time

from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.downloaders import Item, Media
from dlui.errors import NoSourceNow
from dlui.jail import sandbox
from dlui.media import previews, thumbs
from dlui.queue import listings, pictures
from dlui.store import now
from tests.api.common import _meanwhile, _serving, add
from tests.conftest import wait_listed, wait_until
from tests.support.dummy import Dummy
from tests.support.servers import video


def test_the_file_asked_for_last_has_its_clips_cut_first(settings, registry, monkeypatch):
    """The file picker's clips are cut a few at a time (here one): those of the file it asked
    for last first, before those of files asked for before (a swipe goes across many)."""
    cut = []

    async def cutting(url, start, path, root, cache):  # FFmpeg, slowly
        cut.append(path.name)
        await asyncio.sleep(0.3)
        path.write_bytes(b"clip")
        return True

    async def source(self, item, options, ctx, run):
        return Media("http://example.invalid/video.mp4", duration=60.0)

    monkeypatch.setattr(pictures, "cut", cutting)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    with TestClient(create_app(settings, registry)) as client:
        one = {"clips_at_once": 1, "prefetch_clips": False}  # (none ahead)
        assert client.put("/api/settings", json={"previews": one}).status_code == 200
        body = {"url": "https://a.b/v", "tool": "dummy", "paused": True}
        body["options"] = {"files": "a,b"}
        job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
        items = f"/api/jobs/{job_id}/items"
        a, b = (item["preview"] for item in client.get(items).json())
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            first = [pool.submit(client.get, f"{items}/0/preview/{n}") for n in (1, 2, 3)]
            time.sleep(0.15)  # one of a's being cut, the others waiting
            then = pool.submit(client.get, f"{items}/1/preview/1")  # b, hovered next
            assert [res.result().status_code for res in [*first, then]] == [200] * 4
    assert cut[1] == f"{b}-1.mp4"  # before a's that waited
    assert sorted(cut) == sorted([f"{a}-1.mp4", f"{a}-2.mp4", f"{a}-3.mp4", f"{b}-1.mp4"])


def test_clips_that_cant_be_cut_keep_out_of_the_way(client, monkeypatch):
    """A clip that can't be cut (here, there's no FFmpeg) is tried again when it's next asked
    for (503, not 404, which would say it's none), and the job's sizes are looked up all the
    same."""

    async def source(self, item, options, ctx, run):
        return previews.Media("http://127.0.0.1:9/v.mp4", duration=30.0)

    async def no_ffmpeg(*_: object) -> bool:
        raise FileNotFoundError(2, "No such file or directory", "ffmpeg")

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", no_ffmpeg)
    client.post("/api/queue/pause")
    job = add(client, files="a,b", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    for _ in range(100):  # listed, then sizes found, after the clips were tried
        if (client.get(f"/api/jobs/{job['id']}").json()["listing"] or {}).get("looked_up"):
            break
        time.sleep(0.05)
    sizes = [i["size"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert sizes == [1000, 1000]
    assert client.get(f"/api/jobs/{job['id']}/items/0/preview/0").status_code == 503


def test_a_clip_that_couldnt_be_cut_just_now_isnt_taken_for_none(client, monkeypatch):
    """The file picker takes a 404 for one past a video's last clip, so a clip that couldn't
    be cut just now is 503; nor is a length that couldn't be read taken for unknown (one
    clip, from the start): once the site answers, the video has its five clips."""
    lengths = {"a": [OSError("FFmpeg could not read the video: Connection refused"), 30.0]}
    lengths["b"] = [5.0]  # short: one clip

    async def source(self, item, options, ctx, run):
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4")  # its length not given

    async def length(url, root):
        found = lengths[url.rsplit("/", 1)[1].removesuffix(".mp4")].pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    async def cut(url, start, path, root, cache):
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "length", length)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a,b", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/{{}}/preview/{{}}"
    assert client.get(clip.format(0, 1)).status_code == 503  # its site didn't answer
    assert [client.get(clip.format(0, n)).status_code for n in range(5)] == [200] * 5
    assert [client.get(clip.format(1, n)).status_code for n in range(2)] == [200, 404]


def test_a_video_with_no_source_of_one_file_just_now_is_asked_again(client, monkeypatch):
    """Its tool finding no source of one file for it just now (NoSourceNow: streamed in parts,
    or its site's answer for now), its clips are for later (503, after a while), not none (its
    video stays one): asked again then, they're cut."""
    found = [NoSourceNow("no video of one file just now")]
    asked = []

    async def source(self, item, options, ctx, run):
        asked.append(item.key)
        if isinstance(answer := found[0], Exception):
            raise answer
        return answer

    async def cut(url, start, path, root, cache):
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/0"
    later = client.get(clip)
    assert later.status_code == 503 and 590 <= int(later.headers["Retry-After"]) <= 600
    assert client.get(clip).status_code == 503 and asked == ["a"]  # (not asked again till then)
    assert client.get(f"/api/jobs/{job['id']}/items").json()[0]["preview"]  # (a video still)
    found[0] = previews.Media("http://127.0.0.1:9/a.mp4", duration=30.0)
    monkeypatch.setattr(pictures, "NO_SOURCE_TTL", 0.0)
    assert client.get(clip).status_code == 200 and asked == ["a", "a"]


def test_a_clip_whose_part_didnt_come_is_for_later(client, monkeypatch):
    """A part of a video that didn't come, which FFmpeg made nothing of and said nothing of,
    as if the video ended there: its clip is for later (503), not none. Its link is found again
    if it may have expired (a 403), not for an answer for now alone (too many requests)."""
    failed = [  # (the last first)
        previews.Refused("the video server returned 403 Forbidden", 403),
        previews.Refused("the video server returned 429 Too Many Requests", 429),
    ]
    asked = []

    async def source(self, item, options, ctx, run):
        asked.append(item.key)
        return previews.Media(f"http://127.0.0.1:9/{item.key}-{len(asked)}.mp4", duration=30.0)

    async def cut(url, start, path, root, cache):
        if failed:
            return False  # (nothing, and nothing said)
        path.write_bytes(b"clip")
        return True

    def check(self, url):
        if failed:
            raise failed.pop()

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews.Relay, "check", check)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/0"
    assert client.get(clip).status_code == 503 and asked == ["a"]  # (not 404: none)
    assert client.get(clip).status_code == 503 and asked == ["a"]  # (its link, as it was)
    assert client.get(clip).status_code == 200 and asked == ["a", "a"]  # (its link again)


def test_a_video_whose_listed_link_expired_has_its_files_listed_again(client, monkeypatch):
    """A video whose clips come from the link its listing found (a gallery's file's): that link
    turned down as if it had expired (a 403), the job's files are listed again, first in line,
    if they were listed a while ago, and its clips come from its link as it is now. Not if they
    were listed lately: so fresh, it hadn't expired (the video's gone, say); nor once more as
    they were just listed again, their listing not saved yet (a clip asked for meanwhile)."""
    listed, expired, turned = [], {"listing=1"}, []
    real = listings.Listings.save

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        return [Item("a", "a.mp4", url=f"http://127.0.0.1:9/a.mp4?listing={len(listed)}")]

    async def source(self, item, options, ctx, run):
        return previews.Media(item.url, duration=30.0)

    async def cut(url, start, path, root, cache):
        if url.rsplit("?", 1)[1] in expired:
            return False  # (nothing, and nothing said)
        path.write_bytes(b"clip")
        return True

    def check(self, url):
        if url.rsplit("?", 1)[1] in expired:
            raise previews.Refused("the video server returned 403 Forbidden", 403)

    async def set_listing(self, job_id, listing):
        if len(listed) == 2 and not turned:  # (listed again, not saved yet: its old link,
            turned.append(job_id)  # turned down meanwhile)
            await self.relist(job_id)
        return await real(self, job_id, listing)

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(Dummy, "listed_source", lambda self, item, link: bool(link))
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews.Relay, "check", check)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    monkeypatch.setattr(listings.Listings, "save", set_listing)
    db = client.app.state.services.store.db
    sql = "UPDATE jobs SET listing = json_set(listing, '$.listed_at', ?) WHERE id = ?"
    client.post("/api/queue/pause")
    job = add(client, files="a")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/{{}}"
    assert client.get(clip.format(0)).status_code == 503  # (its link, turned down)
    time.sleep(0.5)  # (a listing it set off would have begun)
    assert len(listed) == 1  # (listed just now)
    client.portal.call(db.execute, sql, (now(-listings.RELIST_AFTER - 1), job["id"]))  # a while ago
    assert client.get(clip.format(0)).status_code == 503
    wait_until(lambda: client.get(clip.format(0)).status_code == 200)  # (listed again)
    wait_until(lambda: turned)  # (its listing is saved a moment after its files are)
    assert len(listed) == 2
    expired.add("listing=2")
    assert client.get(clip.format(1)).status_code == 503
    time.sleep(0.5)
    assert len(listed) == 2  # (listed again just now)


def test_a_videos_source_ahead_of_time_is_found_at_the_lowest_priorities(client, monkeypatch):
    """Where a video is (its tool run to find it) for its clips or its picture (a frame) ahead of
    time is found at the lowest priorities there are, as FFmpeg cuts them: it takes the CPU no
    window, nor download, wants; for one the file picker asks for, as any of the job's runs."""
    jails = []
    real = sandbox.spawn

    async def spawn(argv, jail, **kwargs):
        jails.append((jail.what, jail.idle))
        return await real(argv, jail, **kwargs)

    async def source(self, item, options, ctx, run):
        await run([sys.executable, "-c", "print('found')"])
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4", duration=30.0)

    async def cut(url, start, path, root, cache):
        path.write_bytes(b"clip")
        return True

    def finding(job):
        return [idle for what, idle in jails if what == f"job {job['id']}, finding a preview"]

    monkeypatch.setattr(sandbox, "spawn", spawn)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(
        pictures, "firsts", lambda items, count=None: [i for i in items if i.key == "a"]
    )
    client.post("/api/queue/pause")

    async def no_frame(self, job, tool, ctx, item, path, idle=False):
        return False  # (none: a's clips alone find it)

    with monkeypatch.context() as clipped:
        clipped.setattr(pictures.Pictures, "_video_frame", no_frame)
        job = add(client, "https://a.b/clips", files="a,b")
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_until(lambda: finding(job))  # (a's clip, ahead of time)
        assert client.get(f"/api/jobs/{job['id']}/items/1/preview/0").status_code == 200  # (b's)
        assert finding(job) == [True, False]
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch_clips=False))
    job = add(client, "https://a.b/pictures", files="a")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_until(lambda: finding(job))  # (a's picture, a frame of it, ahead of time)
    assert finding(job) == [True]


def test_a_clip_is_shown_before_its_frames_are_fingerprinted(
    client, settings, file_server, monkeypatch
):
    """A clip goes to the window that asks for it as soon as it's cut, a job's or the download
    folder's: its frames are fingerprinted after that, in a thread (nothing waits for them), and
    that's told."""
    order, go, told = [], threading.Event(), []
    keep = previews.keep_frames

    def keep_frames(clip, root, start):
        go.wait(10)  # (till it's shown; if it's waited for instead, in a while: before)
        order.append("fingerprinted")
        return keep(clip, root, start)

    async def source(self, item, options, ctx, run):
        return Media(file_server.url(f"/videos/{item.key}.mp4?seconds=20"), duration=20.0)

    monkeypatch.setattr(previews, "keep_frames", keep_frames)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))
    client.post("/api/queue/pause")
    job = add(client, files="a.mp4")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    (settings.download_dir / "x").mkdir()
    (settings.download_dir / "x" / "v.mp4").write_bytes(video(20))
    thumbs.listen(told.append)
    try:
        for n, clip in enumerate(
            (f"/api/jobs/{job['id']}/items/0/preview/0", "/api/clips/0/x/v.mp4")
        ):
            assert client.get(clip).status_code == 200
            order.append("shown")
            go.set()
            wait_until(lambda n=n: len(told) == n + 1)
            go.clear()
    finally:
        thumbs.unlisten(told.append)
    assert order == ["shown", "fingerprinted"] * 2
    assert all(
        clip.suffix == ".mp4" and previews.frames_of(clip.with_suffix(".phash"), settings.cache_dir)
        for clip in told
    )


def test_a_clip_whose_cut_was_stopped_is_for_later(client, monkeypatch):
    """A cut stopped as the file picker waits for it (from the running tasks, or its job's
    route changed) is for later (503), not none: cut when it's asked for again."""
    cuts = []

    async def source(self, item, options, ctx, run):
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4", duration=30.0)

    async def cut(url, start, path, root, cache):
        cuts.append(start)
        if len(cuts) == 1:
            await asyncio.sleep(30)  # (till it's stopped)
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/0"
    thread, done = _meanwhile(lambda: client.get(clip))
    wait_until(lambda: cuts)
    client.post("/api/tasks/stop", json={"job": job["id"], "kind": "clips"})
    thread.join(15)
    assert done and done[0].status_code == 503  # (not 404: none)
    assert client.get(clip).status_code == 200 and len(cuts) == 2
