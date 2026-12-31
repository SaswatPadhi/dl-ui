"""Listed files' pictures: fetched as a window asks for them, or ahead of time."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from dlui.downloaders import Item
from dlui.media import previews, thumbs
from dlui.queue import listings, pictures
from dlui.store import now
from tests.api.common import add, held_last
from tests.conftest import refresh_listing, wait_listed, wait_until
from tests.support.dummy import Dummy
from tests.support.servers import FAKE_HOST, Socks5Proxy, picture


def test_pictures_of_listed_files(client, file_server):
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    pic = add(client, files="a,b", thumb=file_server.url("/pics/red/a.png"))
    # A picture, the server says, but not one that can be read: given up on.
    none = add(client, "https://a.b/d", files="c", thumb=file_server.url("/files/c.jpg"))
    for job in (pic, none):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    items = client.get(f"/api/jobs/{pic['id']}/items").json()
    assert items[0]["thumb"] == items[1]["thumb"] and len(items[0]["thumb"]) == 16
    assert "url" not in items[0] and items[0]["key"] == "a"

    res = client.get(f"/api/jobs/{pic['id']}/items/0/thumb?v={items[0]['thumb']}")
    assert res.status_code == 200 and res.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(res.content)) as image:
        assert image.size == (720, 540) and image.convert("RGB").getpixel((5, 5))[0] > 200
    assert client.get(f"/api/jobs/{pic['id']}/items/1/thumb").status_code == 200
    assert client.get(f"/api/jobs/{none['id']}/items/0/thumb").status_code == 404  # no picture
    assert client.get(f"/api/jobs/{none['id']}/items/0/thumb").status_code == 404
    assert client.get(f"/api/jobs/{pic['id']}/items/7/thumb").status_code == 404
    # Each fetched once, before they were asked for (listed, the first files' pictures are),
    # or as they were: the two files' one picture is kept, and the one that isn't, given up on.
    fetched = Counter(path for _, path, _ in file_server.requests)
    assert fetched == {"/pics/red/a.png": 1, "/files/c.jpg": 1}


def test_a_picture_thats_the_whole_file_is_its_download(client, file_server, settings, monkeypatch):
    """Where a file's picture is the file itself (no smaller one known), it has none, unless
    Settings has full images fetched. Fetching it is downloading it: a chosen file's is kept as
    its download, never fetched again, at the speed limit; a file there already stays. Another
    file's isn't kept as its download. None is fetched while there's no room for downloads."""
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # as they're asked for only
    argvs: list[list[str]] = []
    spawn = thumbs.sandbox.spawn

    async def spawned(argv, *args, **kwargs):
        argvs.append(argv)
        return await spawn(argv, *args, **kwargs)

    monkeypatch.setattr(thumbs.sandbox, "spawn", spawned)
    options = {"files": "a,b,c,d", "thumb": file_server.url("/pics/red/{name}.png"), "whole": True}
    body = {"url": "https://a.b/w", "tool": "dummy", "paused": True, "options": options}
    job = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, job["id"])
    url = f"/api/jobs/{job['id']}"
    idx = {item["key"]: item["idx"] for item in client.get(f"{url}/items").json()}
    client.put(f"{url}/items", json={"selected": [idx["a"], idx["c"]]})
    assert [item["thumb"] for item in client.get(f"{url}/items").json()] == [None] * 4
    assert client.get(f"{url}/items/{idx['a']}/thumb").status_code == 404
    assert not file_server.requests
    client.put("/api/settings", json={"previews": {"full_images": True}})
    saved = settings.download_dir / "dummy"
    saved.mkdir(parents=True)
    (saved / "c.bin").write_bytes(b"mine")  # there already: it stays
    client.put("/api/settings", json={"speed_limit": "1M"})

    assert all(item["thumb"] for item in client.get(f"{url}/items").json())
    assert client.get(f"{url}/items/{idx['a']}/thumb").status_code == 200
    assert (saved / "a.bin").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    fetch = next(argv for argv in argvs if "--output" in argv and "--limit-rate" in argv)
    assert "--remote-time" in fetch and fetch[fetch.index("--limit-rate") + 1] == "1048576"
    assert client.get(f"{url}/items/{idx['b']}/thumb").status_code == 200
    assert not (saved / "b.bin").exists()
    assert client.get(f"{url}/items/{idx['c']}/thumb").status_code == 200
    assert (saved / "c.bin").read_bytes() == b"mine"
    items = {item["key"]: item for item in client.get(f"{url}/items").json()}
    assert (items["a"]["done"], items["b"]["done"], items["c"]["done"]) == (True, False, True)
    assert items["a"]["size"] == (saved / "a.bin").stat().st_size
    assert client.get(url).json()["listing"]["done"] == 2
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["a", "c"]

    client.put(f"{url}/items", json={"selected": [idx["a"], idx["c"], idx["d"]]})
    dispatcher = client.app.state.services.manager.dispatcher
    monkeypatch.setattr(dispatcher, "reason", "Less than 2 GB free")
    assert client.get(f"{url}/items/{idx['d']}/thumb").status_code == 404  # for now
    monkeypatch.setattr(dispatcher, "reason", None)
    client.post("/api/queue/pause")  # (by hand: no job starts; a window's still shown)
    assert client.get(f"{url}/items/{idx['d']}/thumb").status_code == 200
    assert (saved / "d.bin").is_file() and client.get(url).json()["listing"]["done"] == 3
    fetched = Counter(path for _, path, _ in file_server.requests)
    assert fetched == {f"/pics/red/{name}.png": 1 for name in "abcd"}
    assert not list(saved.glob(".dlui-*"))  # nothing left of the fetches


def test_a_picture_thats_the_whole_file_stops_with_its_download(client, file_server, settings):
    """Being fetched, a picture that's the file itself (its download) stops as the queue holds
    downloads, or as its file is no longer chosen: nothing of it is kept."""
    client.put("/api/settings", json={"previews": {"prefetch": 0, "full_images": True}})
    slow = file_server.url("/pics/red/{name}.png?delay=2")
    options = {"files": "a,b", "thumb": slow, "whole": True}
    body = {"url": "https://a.b/w", "tool": "dummy", "paused": True, "options": options}
    job = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, job["id"])
    url = f"/api/jobs/{job['id']}"
    idx = {item["key"]: item["idx"] for item in client.get(f"{url}/items").json()}
    client.put(f"{url}/items", json={"selected": list(idx.values())})
    stops = {
        "a": lambda: client.post("/api/queue/pause"),
        "b": lambda: client.put(f"{url}/items", json={"selected": [idx["a"]]}),
    }
    with concurrent.futures.ThreadPoolExecutor() as pool:
        for key, stop in stops.items():
            asked = pool.submit(client.get, f"{url}/items/{idx[key]}/thumb")
            for _ in range(100):  # its fetch under way
                if any(
                    path.startswith(f"/pics/red/{key}.png") for _, path, _ in file_server.requests
                ):
                    break
                time.sleep(0.05)
            stop()
            assert asked.result(timeout=10).status_code == 404
            client.post("/api/queue/resume")
    time.sleep(2.5)  # (the server's answers, too late)
    saved = settings.download_dir / "dummy"
    assert not saved.exists() or not list(saved.iterdir())  # nothing of either fetch
    assert not [item for item in client.get(f"{url}/items").json() if item["done"]]


def test_pictures_that_fail_for_now(client, file_server, monkeypatch):
    """A failing server, an error page or a full disk isn't the picture's fault: it's
    tried again."""
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # as they're asked for only, to count them
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    down = add(client, files="a", thumb=file_server.url("/pics/red/a.png?status=503"))
    page = add(client, "https://a.b/e", files="a", thumb=file_server.url("/page"))
    full = add(client, "https://a.b/d", files="a", thumb=file_server.url("/pics/red/a.png"))
    for job in (down, page, full):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    fetched = len(file_server.requests)
    for _ in range(2):
        assert client.get(f"/api/jobs/{down['id']}/items/0/thumb").status_code == 404
        assert client.get(f"/api/jobs/{page['id']}/items/0/thumb").status_code == 404
    assert len(file_server.requests) == fetched + 4

    async def no_space(*_: object, **__: object) -> bool:
        raise OSError(28, "No space left on device")

    shrink = thumbs._shrink
    monkeypatch.setattr(thumbs, "_shrink", no_space)
    assert client.get(f"/api/jobs/{full['id']}/items/0/thumb").status_code == 404
    monkeypatch.setattr(thumbs, "_shrink", shrink)  # space again
    assert client.get(f"/api/jobs/{full['id']}/items/0/thumb").status_code == 200


def test_files_with_no_picture_or_clips_are_listed_without(client, file_server, monkeypatch):
    """A picture given up on, and a file its tool finds no video in, are listed without one
    (``thumb``, ``preview``: null), so that the file picker counts them before it asks; a
    picture that couldn't be had for now is listed with it, not fetched yet (``pictured``), as
    one is until it's fetched."""

    async def source(self, item, options, ctx, run):
        return None  # no video in it after all

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    # c.jpg: a picture, the server says, but not one that can be read
    none = add(client, files="a,b", thumb=file_server.url("/files/c.jpg"))
    down = file_server.url("/pics/red/a.png?status=503")
    down = add(client, "https://a.b/d", files="a", thumb=down)
    pic = add(client, "https://a.b/e", files="a", thumb=file_server.url("/pics/red/a.png"))
    for job in (none, down, pic):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    items = f"/api/jobs/{none['id']}/items"
    assert all(i["thumb"] and i["preview"] for i in client.get(items).json())
    assert not any(i["pictured"] for i in client.get(items).json())
    assert client.get(f"{items}/0/thumb").status_code == 404  # given up on (a and b share it)
    assert client.get(f"{items}/1/preview/0").status_code == 404  # no video in it
    listed = client.get(items).json()
    assert [(i["thumb"], bool(i["preview"])) for i in listed] == [(None, True), (None, False)]
    assert client.get(f"/api/jobs/{down['id']}/items/0/thumb").status_code == 404  # for now
    down = client.get(f"/api/jobs/{down['id']}/items").json()[0]
    assert down["thumb"] and not down["pictured"]
    assert not client.get(f"/api/jobs/{pic['id']}/items").json()[0]["pictured"]
    assert client.get(f"/api/jobs/{pic['id']}/items/0/thumb").status_code == 200
    assert client.get(f"/api/jobs/{pic['id']}/items").json()[0]["pictured"]


def test_video_frame_thumbnail_fallback(client, file_server, settings, monkeypatch, caplog):
    """Videos without thumbnails (e.g. open directories) or whose remote thumbnail fails
    permanently (404) fall back to grabbing a single frame via the relay at clip_places[0] *
    duration (reusing clip 0 locally if already cut). Transient 503 thumbnail errors stay
    transient without pulling video bytes, unseekable servers are marked .none, and quota tools
    skip video-frame prefetch unless prefetch_quota is enabled (an ask answered meanwhile by such
    a fetch ahead of time grabs the frame itself)."""
    from dlui.media.previews import preview_id

    caplog.set_level(logging.INFO, logger="dlui")  # (that says when pictures ahead of time are in)
    frames: list[tuple[str, float]] = []
    sources: list[str] = []

    async def source(self, item, options, ctx, run):
        sources.append(item.key)
        if item.key == "unseekable.mp4":
            return previews.Media("http://127.0.0.1:9/unseekable.mp4")
        return previews.Media(f"http://127.0.0.1:9/{item.key}")

    @contextlib.asynccontextmanager
    async def serving(self, media, ctx):
        if media.url.endswith("/unseekable.mp4"):
            raise previews.Unseekable("no range support")
        yield media.url

    async def fake_length(url, root):
        return 100.0

    async def fake_frame(url, at, path, size, root):
        frames.append((url, at))
        path.write_bytes(picture("blue"))
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: item.key.endswith(".mp4"))
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", serving)
    monkeypatch.setattr(pictures, "length", fake_length)
    monkeypatch.setattr(thumbs, "frame", fake_frame)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))

    client.post("/api/queue/pause")

    # 1. Open-dir-like job: video (no thumb) gets synthetic thumb & frame at 10% (10.0s);
    #    non-video (notes.txt) stays without thumb.
    no_thumb = add(client, "https://a.b/v1", files="clip.mp4,notes.txt,unseekable.mp4")
    # 2. Video whose remote thumbnail returns 404 -> falls back to video frame
    gone_thumb = add(
        client,
        "https://a.b/v2",
        files="vid404.mp4",
        thumb=file_server.url("/pics/red/missing.png?status=404"),
    )
    # 3. Video whose remote thumbnail returns 503 -> transient, must NOT pull video frame
    busy_thumb = add(
        client,
        "https://a.b/v3",
        files="vid503.mp4",
        thumb=file_server.url("/pics/red/busy.png?status=503"),
    )
    # 4. Video with clip 0 already on disk -> extracts frame locally, zero preview_source calls
    cached_clip = add(client, "https://a.b/v4", files="already.mp4")

    for job in (no_thumb, gone_thumb, busy_thumb, cached_clip):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])

    # Case 1: video without remote thumb vs non-video
    listed = client.get(f"/api/jobs/{no_thumb['id']}/items").json()
    assert listed[0]["thumb"] and not listed[0]["pictured"]
    assert listed[1]["thumb"] is None  # notes.txt: not a video
    assert listed[2]["thumb"] and not listed[2]["pictured"]

    res = client.get(f"/api/jobs/{no_thumb['id']}/items/0/thumb")
    assert res.status_code == 200 and res.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(res.content)) as img:
        assert img.convert("RGB").getpixel((5, 5))[2] > 200  # blue frame
    assert frames[-1] == ("http://127.0.0.1:9/clip.mp4", 10.0)  # 10% of 100s
    assert client.get(f"/api/jobs/{no_thumb['id']}/items").json()[0]["pictured"] is True
    assert client.get(f"/api/jobs/{no_thumb['id']}/items/1/thumb").status_code == 404

    # Unseekable server -> 404 + marked .none (thumb becomes None, not retried)
    assert client.get(f"/api/jobs/{no_thumb['id']}/items/2/thumb").status_code == 404
    assert client.get(f"/api/jobs/{no_thumb['id']}/items").json()[2]["thumb"] is None

    # Case 2: 404 remote thumbnail falls back to video frame
    res404 = client.get(f"/api/jobs/{gone_thumb['id']}/items/0/thumb")
    assert res404.status_code == 200 and res404.headers["content-type"] == "image/webp"
    assert frames[-1] == ("http://127.0.0.1:9/vid404.mp4", 10.0)

    # Case 3: 503 remote thumbnail stays transient and does NOT invoke video frame fallback
    before_frames = len(frames)
    assert client.get(f"/api/jobs/{busy_thumb['id']}/items/0/thumb").status_code == 404
    assert len(frames) == before_frames
    assert client.get(f"/api/jobs/{busy_thumb['id']}/items").json()[0]["thumb"] is not None

    # Case 4: clip 0 already on disk -> extracted locally with zero preview_source calls
    clip_item = client.get(f"/api/jobs/{cached_clip['id']}/items").json()[0]
    pdir = settings.previews_dir / cached_clip["id"] / "previews"
    pdir.mkdir(parents=True, exist_ok=True)
    clip0 = pdir / f"{preview_id(previews.Item(clip_item['key'], clip_item['name']))}-0.mp4"
    clip0.write_bytes(b"fake-clip")
    before_sources = len(sources)
    res_local = client.get(f"/api/jobs/{cached_clip['id']}/items/0/thumb")
    assert res_local.status_code == 200
    assert len(sources) == before_sources  # never called preview_source
    assert frames[-1] == (f"file:{clip0}", 0.0)

    # Case 5: quota tool with prefetch_quota=False defers video-frame during prefetch,
    #         never writes .none, and still succeeds on demand
    monkeypatch.setattr(Dummy, "quota", True)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=4, prefetch_quota=False))
    quota_job = add(
        client,
        "https://a.b/v5",
        files="mega.mp4",
        thumb=file_server.url("/pics/red/mega404.png?status=404"),
    )
    client.post(f"/api/jobs/{quota_job['id']}/pause")
    wait_listed(client, quota_job["id"])
    # Its pictures fetched ahead of time, done: not just not begun yet (an ask while that one's
    # fetch is under way is answered by it, which grabs no frame over the quota)
    wait_until(lambda: f"Job {quota_job['id']}: prefetched thumbnails and previews" in caplog.text)
    assert "mega.mp4" not in sources  # prefetch did NOT pull video frame over quota
    assert client.get(f"/api/jobs/{quota_job['id']}/items").json()[0]["thumb"] is not None
    # On-demand request DOES grab the frame
    assert client.get(f"/api/jobs/{quota_job['id']}/items/0/thumb").status_code == 200
    assert "mega.mp4" in sources

    # Case 6: asked for as such a fetch ahead of time is under way, the ask is answered by it
    #         (which grabs no frame over the quota), and asks again itself: it grabs the frame
    held, go, keep = [], threading.Event(), thumbs._keep
    joined, thumbnail = [], pictures.thumbnail

    async def holding(url, ctx, path, slots, *args):
        if "late404" in url and args[5] is thumbs.frame_later:  # (ahead of time: held)
            held.append(path)
            await asyncio.to_thread(go.wait, 30)
        return await keep(url, ctx, path, slots, *args)

    async def asking(url, *args, fallback=None, **kwargs):
        answer = asyncio.ensure_future(thumbnail(url, *args, fallback=fallback, **kwargs))
        await asyncio.sleep(0)  # (the fetch under way, joined)
        if "late404" in url and fallback is not thumbs.frame_later:
            joined.append(url)
        return await answer

    monkeypatch.setattr(thumbs, "_keep", holding)
    monkeypatch.setattr(pictures, "thumbnail", asking)
    thumb = file_server.url("/pics/red/late404.png?status=404")
    late = add(client, "https://a.b/v7", files="late.mp4", thumb=thumb)
    client.post(f"/api/jobs/{late['id']}/pause")
    wait_listed(client, late["id"])
    try:
        wait_until(lambda: held)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            answer = pool.submit(client.get, f"/api/jobs/{late['id']}/items/0/thumb")
            wait_until(lambda: joined)
            go.set()
            assert answer.result(timeout=30).status_code == 200
    finally:
        go.set()
    assert "late.mp4" in sources
    monkeypatch.setattr(thumbs, "_keep", keep)
    monkeypatch.setattr(pictures, "thumbnail", thumbnail)

    # Case 7: Settings' clips without "MEGA too": none of a quota tool's videos not downloaded,
    #         nor a frame of one, on demand either (prefetching them on: as off); those made
    #         before are still shown
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=4, prefetch_quota=True, clips_quota=False)
    )
    spared = add(client, "https://a.b/v6", files="spared.mp4")
    client.post(f"/api/jobs/{spared['id']}/pause")
    wait_listed(client, spared["id"])
    wait_until(lambda: spared["id"] not in client.app.state.services.manager.pictures.prefetching)
    listed = client.get(f"/api/jobs/{spared['id']}/items").json()[0]
    assert (listed["thumb"], listed["preview"]) == (None, None)
    assert client.get(f"/api/jobs/{spared['id']}/items/0/thumb").status_code == 404
    assert client.get(f"/api/jobs/{spared['id']}/items/0/preview/0").status_code == 404
    assert "spared.mp4" not in sources
    grabbed = client.get(f"/api/jobs/{quota_job['id']}/items").json()[0]
    assert grabbed["thumb"] and grabbed["pictured"] and grabbed["preview"] is None


def test_pictures_only_ever_come_from_the_web_and_whole(client, file_server, tmp_path, monkeypatch):
    """Whatever a site says a file's picture is, it's only fetched over http(s); pictures too
    big, or too big once decoded, are given up on, unread."""
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # as they're asked for only, to count them
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    local = tmp_path / "local.png"
    local.write_bytes(picture("red"))
    cases = {
        "file": f"file://{local}",  # a file here
        "sent": file_server.url(f"/page?redirect=file://{local}"),  # sent to one
        "big": file_server.url("/files/big.png?size=30000000"),  # over 25 MB
        "bomb": file_server.url("/bomb.png"),  # 900 million pixels
    }
    jobs = {
        name: add(client, f"https://a.b/{name}", files="a", thumb=url)
        for name, url in cases.items()
    }
    for job in jobs.values():
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    fetched = len(file_server.requests)
    for _ in range(2):
        for name, job in jobs.items():
            assert client.get(f"/api/jobs/{job['id']}/items/0/thumb").status_code == 404, name
    paths = [path.split("?")[0] for _, path, _ in file_server.requests[fetched:]]
    assert sorted(paths) == ["/bomb.png", "/files/big.png", "/page", "/page"]  # given up, or not

    # A job removed while its picture is on the way: nothing breaks, nothing is left.
    slow = add(
        client, "https://a.b/slow", files="a", thumb=file_server.url("/pics/red/a.png?delay=1")
    )
    client.post(f"/api/jobs/{slow['id']}/pause")
    wait_listed(client, slow["id"])
    with concurrent.futures.ThreadPoolExecutor() as pool:
        picture_of = pool.submit(client.get, f"/api/jobs/{slow['id']}/items/0/thumb")
        time.sleep(0.3)
        assert client.delete(f"/api/jobs/{slow['id']}").status_code == 204
        assert picture_of.result().status_code == 404
    settings = client.app.state.services.settings
    assert not (settings.jobs_dir / slow["id"]).exists()
    assert not (settings.previews_dir / slow["id"]).exists()


def test_a_jobs_pictures_stop_with_it(client, file_server):
    """Fetched ahead of time, a job's pictures wait their turn: removed, or cleared with
    others, the job fetches no more of them, and leaves nothing behind."""
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    names = ",".join(f"f{n}" for n in range(12))
    slow = file_server.url("/pics/red/{name}.png?delay=0.5")  # each file's own
    jobs = [add(client, f"https://a.b/{n}", files=names, thumb=slow) for n in range(2)]
    for job in jobs:
        client.post(f"/api/jobs/{job['id']}/pause")
    for job in jobs:
        wait_listed(client, job["id"], looked_up=False)
    time.sleep(0.2)  # four on the way, the others waiting
    client.post(f"/api/jobs/{jobs[1]['id']}/cancel")
    assert client.delete(f"/api/jobs/{jobs[0]['id']}").status_code == 204
    assert client.post("/api/jobs/clear").json()["removed"] == [jobs[1]["id"]]
    time.sleep(3.5)  # time enough for all 24, four at a time
    fetched = [path for _, path, _ in file_server.requests if path.startswith("/pics/")]
    assert len(fetched) <= 2 * previews.chosen.pictures_at_once, fetched  # (on the way)
    settings = client.app.state.services.settings
    for job in jobs:
        assert not (settings.previews_dir / job["id"]).exists()
    assert not settings.previews_dir.exists()


@pytest.mark.parametrize("then", ["cancel", "resume"])
def test_pictures_under_way_finish(client, file_server, then):
    """Pictures on their way are kept as they come, though their job is cancelled or starts
    downloading meanwhile: no more are fetched ahead of time, but those under way aren't thrown
    away (only removing the job stops them)."""
    client.post("/api/queue/pause")  # the job waits, paused, its pictures fetched ahead of time
    names = ",".join(f"f{n}" for n in range(12))
    slow = file_server.url("/pics/red/{name}.png?delay=1")
    job = add(client, files=names, thumb=slow, delay="0")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"], looked_up=False)
    at_once = previews.chosen.pictures_at_once

    def until(check: Callable[[], bool], timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while not check():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.05)

    def asked() -> list[str]:
        return [path for _, path, _ in file_server.requests if path.startswith("/pics/")]

    until(lambda: len(asked()) == at_once)  # four under way
    if then == "resume":
        client.post("/api/queue/resume")  # (it downloads at once)
    client.post(f"/api/jobs/{job['id']}/{then}")
    kept = client.app.state.services.settings.previews_dir / job["id"] / "thumbs"
    until(lambda: len(list(kept.glob("*.webp"))) == at_once)
    time.sleep(1.5)  # none more ahead of time (it's cancelled, or downloading)
    assert len(asked()) == at_once
    if then == "resume":
        assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"


def test_a_job_waiting_to_download_gets_no_pictures_ahead_of_time(client, file_server):
    """Its files are listed, but it downloads them: no pictures are fetched ahead of time (its
    file picker, opened, asks for those it shows). Paused, they are."""
    client.post("/api/queue/pause")  # (it waits in line)
    job = add(client, files="a,b", thumb=file_server.url("/pics/red/{name}.png"))
    wait_listed(client, job["id"])
    time.sleep(1)

    def pictures() -> list[str]:
        return [path for _, path, _ in file_server.requests if path.startswith("/pics/")]

    assert pictures() == []
    client.post(f"/api/jobs/{job['id']}/pause")
    for _ in range(200):
        if len(pictures()) == 2:
            break
        time.sleep(0.05)
    assert sorted(pictures()) == ["/pics/red/a.png", "/pics/red/b.png"]


def test_pictures_ahead_of_time_arent_whole_files(client, file_server, settings, caplog):
    """Pictures fetched ahead of time leave out those that are the files themselves (whole), as
    fetching one would download its file, a paused job's too, till Settings has full images
    fetched: then a paused job's chosen files' come as well, and are their downloads."""
    caplog.set_level(logging.INFO, logger="dlui")  # (that says when they're done)
    ids = {}
    for name, color, whole in (("whole", "red", True), ("previews", "blue", False)):
        options = {"files": "a,b", "thumb": file_server.url(f"/pics/{color}/{{name}}.png")}
        body = {"url": f"https://a.b/{name}", "tool": "dummy", "paused": True}
        body["options"] = {**options, "whole": whole}
        ids[name] = client.post("/api/jobs", json=body).json()[0]["id"]
    for _ in range(200):
        if all(
            f"Job {id}: prefetched thumbnails and previews" in caplog.text for id in ids.values()
        ):
            break
        time.sleep(0.05)
    else:
        raise AssertionError(caplog.text)
    fetched = [path for _, path, _ in file_server.requests if path.startswith("/pics/")]
    assert sorted(fetched) == ["/pics/blue/a.png", "/pics/blue/b.png"]
    assert not (settings.download_dir / "dummy").exists()
    url = f"/api/jobs/{ids['whole']}"
    client.put(f"{url}/items", json={"selected": [0]})
    client.put("/api/settings", json={"previews": {"full_images": True}})
    wait_until(lambda: client.get(url).json()["listing"]["done"] == 1)
    assert [p.name for p in (settings.download_dir / "dummy").iterdir()] == ["a.bin"]


def test_pictures_ahead_of_time_wait_for_whats_shown_through_their_profile(client, file_server):
    """While a window's clip is fetched through a profile, no pictures ahead of time are; what's
    fetched for one through another, or made here of downloaded files, holds none up."""
    pictures = client.app.state.services.manager.pictures
    shown = {through: pictures.viewing(through) for through in ("direct", "another", None)}
    for viewing in shown.values():
        client.portal.call(viewing.__enter__)
    thumb = file_server.url("/pics/red/{name}.png")
    wait_listed(client, paused_job(client, "https://a.b/c", files="a,b", thumb=thumb)["id"])
    time.sleep(0.3)
    assert not file_server.requests
    client.portal.call(shown["direct"].__exit__, None, None, None)
    wait_until(lambda: len(file_server.requests) == 2)


def paused_job(client: TestClient, url: str, proxy: str | None = None, **options) -> dict:
    body = {"url": url, "tool": "dummy", "paused": True, "proxy": proxy, "options": options}
    return client.post("/api/jobs", json=body).json()[0]


def test_pictures_ahead_of_time_go_one_at_a_time_as_their_profiles_files_are_found(
    client, file_server, monkeypatch, tmp_path
):
    """Pictures and clips ahead of time take turns with their profile's lookups: one at a time
    while files or sizes are being found through it (another job's files, here), then as many
    at once as it has lookups (4 at first; and the job's own turns, 4)."""
    client.post("/api/queue/pause")  # (nothing downloads)
    last = held_last(monkeypatch, tmp_path)
    slow = paused_job(client, "https://a.b/slow", files="c,d", list_each="0.1", list_last=str(last))
    held = file_server.url("/pics/red/{name}.png?hold=1")  # (answered once let go: held)
    quick = paused_job(client, "https://a.b/quick", files="a,b,c,d,e", thumb=held)
    wait_listed(client, quick["id"])
    pictures = lambda: [path for _, path, _ in file_server.requests if path.startswith("/pics/")]  # noqa: E731
    wait_until(lambda: len(pictures()) == 1)
    time.sleep(0.5)  # (more would have been asked for by now)
    assert len(pictures()) == 1
    assert client.get(f"/api/jobs/{slow['id']}").json()["listing"]["state"] == "listing"
    last.touch()  # its files listed: as many at once as there are turns
    wait_until(lambda: len(pictures()) == 4)  # (the first one still held)
    file_server.held.set()
    wait_until(lambda: len(pictures()) == 5)


def test_a_profiles_pictures_ahead_of_time_take_its_turns_as_anothers_files_are_found(
    client, file_server
):
    """Files being found through another profile leave a profile's pictures ahead of time as
    many at once as it has lookups: a profile's work holds up no other's."""
    client.post("/api/queue/pause")  # (nothing downloads)
    assert client.post(
        "/api/proxies", json={"name": "Far", "url": "socks5h://127.0.0.1:9"}
    ).is_success
    slow = paused_job(client, "https://a.b/slow", "far", files="c", list_delay="30")
    held = file_server.url("/pics/red/{name}.png?hold=1")
    quick = paused_job(client, "https://a.b/quick", files="a,b,c,d", thumb=held)
    wait_listed(client, quick["id"])
    pictures = lambda: [path for _, path, _ in file_server.requests if path.startswith("/pics/")]  # noqa: E731
    wait_until(lambda: len(pictures()) == 4)  # (all at once, as the other's are listed)
    assert client.get(f"/api/jobs/{slow['id']}").json()["listing"]["state"] == "listing"
    file_server.held.set()
    client.delete(f"/api/jobs/{slow['id']}")


def test_a_profiles_pictures_ahead_of_time_dont_wait_for_anothers(client, file_server):
    """Each profile's pictures ahead of time take its own turns: one profile's, slow to come,
    hold up no other's."""
    client.post("/api/queue/pause")  # (nothing downloads)
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        res = client.post("/api/proxies", json={"name": "Far", "url": proxy.url("socks5h")})
        far = res.json()["id"]

        def paused(url: str, proxy: str, thumb: str) -> dict:
            body = {"url": url, "tool": "dummy", "paused": True, "proxy": proxy}
            body["options"] = {"files": ",".join("abcdefgh"), "thumb": thumb}
            return client.post("/api/jobs", json=body).json()[0]

        slowly = f"http://{FAKE_HOST}/pics/red/{{name}}.png?delay=10"  # (8, 4 at once: 20 s)
        slow = paused("https://a.b/slow", far, slowly)
        wait_listed(client, slow["id"])
        wait_until(lambda: any("delay=10" in path for _, path, _ in file_server.requests))
        quick = paused("https://a.b/quick", "direct", file_server.url("/pics/blue/{name}.png"))
        wait_listed(client, quick["id"])
        blue = lambda: [path for _, path, _ in file_server.requests if "/pics/blue/" in path]  # noqa: E731
        wait_until(lambda: len(blue()) == 8, timeout=15)  # (as the other's still come)
        client.delete(f"/api/jobs/{slow['id']}")


def test_a_file_being_downloaded_has_its_sites_picture_meanwhile(
    client, file_server, settings, monkeypatch
):
    """In the download folder, once that's here: it's fetched as the folder's listed, once,
    whatever comes of it; or a frame that was grabbed of it. Not one that's the file itself
    (that's on its way already)."""
    client.post("/api/queue/pause")  # (jobs that wait have none fetched by themselves)
    pics = file_server.url("/pics/red/{name}.png")
    file_server.refused["/pics/red/b.png"] = 503
    job = add(client, files="a,b", thumb=pics)["id"]
    whole = add(client, "https://a.b/whole", files="w", thumb=pics, whole=True)["id"]
    plain = add(client, "https://a.b/plain", files="p")["id"]
    for one in (job, whole, plain):
        wait_listed(client, one)
    writing = {"a.mp4": (job, 0), "b.mp4": (job, 1), "w.jpg": (whole, 0), "p.mp4": (plain, 0)}
    for name in writing:
        (settings.download_dir / name).write_bytes(b"x")

    async def writing_now():
        return writing

    monkeypatch.setattr(client.app.state.services.manager.files, "writing_now", writing_now)

    def listed() -> dict[str, tuple]:
        entries = client.get("/api/files").json()["entries"]
        return {entry["name"]: (entry["thumb"], entry.get("download")) for entry in entries}

    assert listed() == dict.fromkeys(writing, (None, None))
    name = thumbs.thumb_id(pics.replace("{name}", "a"))
    wait_until(lambda: listed()["a.mp4"] == (name, {"job": job, "idx": 0}))
    for _ in range(3):
        wait_until(lambda: not thumbs.fetching())
        now = listed()
        assert now["b.mp4"] == now["w.jpg"] == now["p.mp4"] == (None, None)
    frame = thumbs.thumb_id("video:p")
    grabbed = settings.previews_dir / plain / "thumbs" / f"{frame}.webp"
    grabbed.parent.mkdir(parents=True)
    grabbed.write_bytes(b"x")
    assert listed()["p.mp4"] == (frame, {"job": plain, "idx": 0})
    asked = Counter(path for _, path, _ in file_server.requests)
    assert asked == {"/pics/red/a.png": 1, "/pics/red/b.png": 1}
    got = client.get(f"/api/jobs/{job}/items/0/thumb")
    assert got.status_code == 200 and got.headers["content-type"] == "image/webp"


def test_a_picture_that_waits_as_its_profile_moves_goes_the_new_way(
    client, file_server, settings, monkeypatch
):
    """One of a file being downloaded, which waits for what windows ask for: as its folder's listed
    the next time. And as dl-ui stops, one that's about to be fetched isn't."""
    client.post("/api/queue/pause")
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0, pictures_at_once=1))
    with Socks5Proxy() as first, Socks5Proxy(ports={80: file_server.port}) as second:
        far = client.post("/api/proxies", json={"name": "Far", "url": first.url()}).json()["id"]
        body = {"url": "https://a.b/c", "tool": "dummy", "proxy": far, "paused": True}
        body["options"] = {"files": "a,b", "thumb": f"http://{FAKE_HOST}/pics/red/{{name}}.png"}
        job = client.post("/api/jobs", json=body).json()[0]["id"]
        wait_listed(client, job)
        (settings.download_dir / "a.mp4").write_bytes(b"x")
        manager = client.app.state.services.manager
        writing = {"a.mp4": (job, 0)}

        async def writing_now():
            return writing

        async def turn() -> contextlib.AbstractAsyncContextManager:
            held = manager.pictures._turns_of(job, pictures.PICTURES)(lambda: 0)
            await held.__aenter__()  # (a window's)
            return held

        async def over(held) -> None:
            await held.__aexit__(None, None, None)

        def thumb(name: str) -> str | None:
            entries = client.get("/api/files").json()["entries"]
            return next(entry["thumb"] for entry in entries if entry["name"] == name)

        monkeypatch.setattr(manager.files, "writing_now", writing_now)
        held = client.portal.call(turn)
        assert thumb("a.mp4") is None
        wait_until(lambda: thumbs.fetching())  # (in line for its turn)
        moved = {"name": "Far", "url": second.url()}
        assert client.put(f"/api/proxies/{far}", json=moved).status_code == 200
        client.portal.call(over, held)
        wait_until(lambda: thumb("a.mp4"))
        assert second.connections and not first.connections

        writing = {"b.mp4": (job, 1)}
        (settings.download_dir / "b.mp4").write_bytes(b"x")

        async def slowly(job):
            await asyncio.Event().wait()

        monkeypatch.setattr(manager.commands, "context", slowly)
        assert thumb("b.mp4") is None and manager.pictures.jobs() == {job}
        client.portal.call(manager.stop)
        assert not manager.pictures.jobs()


def test_pictures_asked_for_come_first(client, file_server):
    """Pictures fetched ahead of time never hold up one the file picker asks for: it's the next
    to be fetched, as many at once as Settings has it (for each download, theirs and its)."""
    client.put("/api/settings", json={"previews": {"pictures_at_once": 2}})
    client.post("/api/queue/pause")  # the job is paused before it could run and finish
    names = ",".join(f"f{n}" for n in range(20))
    slow = file_server.url("/pics/red/{name}.png?delay=0.5")
    job = add(client, files=names, thumb=slow)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"], looked_up=False)
    time.sleep(0.2)  # ahead of time, two at a time: five seconds' worth
    assert client.get(f"/api/jobs/{job['id']}/items/19/thumb").status_code == 200
    # Its picture asked for right after those under way (a few more, on a busy machine), not
    # behind the 18 others (by when each was asked: a busy machine takes longer, not otherwise)
    asked = [path for _, path, _ in file_server.requests if path.startswith("/pics/red/")]
    assert next(n for n, path in enumerate(asked) if path.startswith("/pics/red/f19.")) < 6


def test_a_picture_whose_listed_link_expired_has_its_files_listed_again(
    client, file_server, monkeypatch
):
    """A file's picture from the link its listing found, turned down as if it had expired (a
    410, as a site answers for its signed links once they're stale): the job's files are listed
    again if they were listed a while ago, and its picture comes from its link as it is now. Not
    if they were listed lately: that picture is given up on."""
    listed = []

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        stale = "?status=410" if len(listed) == 1 else ""
        thumb = f"/pics/red/{{}}{len(listed)}.png{stale}"
        return [
            Item(
                key,
                f"{key}.jpg",
                url=f"http://127.0.0.1:9/{key}.jpg",
                thumb=file_server.url(thumb.format(key)),
            )
            for key in "ab"
        ]

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "listed_source", lambda self, item, link: bool(link))
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))  # (asked for alone)
    db = client.app.state.services.store.db
    sql = "UPDATE jobs SET listing = json_set(listing, '$.listed_at', ?) WHERE id = ?"
    client.post("/api/queue/pause")
    job = add(client, files="a,b")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    items = f"/api/jobs/{job['id']}/items"
    assert client.get(f"{items}/0/thumb").status_code == 404  # (turned down)
    time.sleep(0.5)  # (a listing it set off would have begun)
    assert len(listed) == 1  # (listed just now)
    client.portal.call(db.execute, sql, (now(-listings.RELIST_AFTER - 1), job["id"]))  # a while ago
    assert client.get(f"{items}/1/thumb").status_code == 404
    wait_until(lambda: client.get(f"{items}/1/thumb").status_code == 200)  # (listed again)
    assert len(listed) == 2 and client.get(f"{items}/0/thumb").status_code == 200


def test_pictures_fetched_stay_as_their_files_links_change(client, file_server, monkeypatch):
    """Pictures fetched of a job's files listed again with other links to them (sites sign
    theirs anew) are those of their new links, not fetched again; but one whose link another
    file still has stays its, the file whose link changed getting its own."""
    listed = []

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        n = len(listed)
        thumbs = {"a": f"/pics/red/a.png?n={n}", "b": f"/pics/blue/s.png?n={n}"}
        thumbs["c"] = "/pics/blue/s.png?n=1"  # (b's first: still)
        return [
            Item(
                key, f"{key}.jpg", url=f"http://127.0.0.1:9/{key}.jpg", thumb=file_server.url(thumb)
            )
            for key, thumb in thumbs.items()
        ]

    def fetched():
        return sum("/pics/" in path for _, path, _ in file_server.requests)

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))  # (asked for alone)
    client.post("/api/queue/pause")
    job = add(client, files="a,b,c")
    client.post(f"/api/jobs/{job['id']}/pause")
    listing = wait_listed(client, job["id"])["listing"]
    items = f"/api/jobs/{job['id']}/items"
    for idx in range(3):
        assert client.get(f"{items}/{idx}/thumb").status_code == 200
    before = fetched()
    assert before == 2  # (b's and c's the same)
    folder = client.app.state.services.settings.previews_dir / job["id"] / "thumbs"
    was, now = (thumbs.thumb_id(file_server.url(f"/pics/red/a.png?n={n}")) for n in (1, 2))
    fingerprint = (folder / f"{was}.phash").read_text()
    refresh_listing(client, job["id"], listing)
    pictured = [item["pictured"] for item in client.get(items).json()]
    assert pictured == [True, False, True]  # (a's carried over; b's its own, to fetch)
    assert (folder / f"{now}.phash").read_text() == fingerprint  # (its fingerprint too)
    for idx in range(3):
        assert client.get(f"{items}/{idx}/thumb").status_code == 200
    assert fetched() == before + 1  # (b's alone)


def test_a_sites_requests_rest(client, file_server, monkeypatch):
    """Before each request to a site for a picture (prefetched, or asked for), a while at
    random up to Settings' sleep (previews.rest); none for a picture kept already."""
    rests = []

    async def rest():
        rests.append(previews.chosen.sleep)

    monkeypatch.setattr(previews, "rest", rest)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0, sleep=0.3))
    client.post("/api/queue/pause")  # the job is paused before it could run and finish
    job = add(client, files="a,b", thumb=file_server.url("/pics/red/{name}.png"))
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    for idx in (0, 1, 0):
        assert client.get(f"/api/jobs/{job['id']}/items/{idx}/thumb").status_code == 200
    assert rests == [0.3, 0.3]  # (the third: kept)
