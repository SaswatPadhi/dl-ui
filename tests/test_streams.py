"""Streaming of videos that are not downloaded (``queue.streams``): a video is looked up first, then
sent in the byte ranges a player requests, fetched from its site through the job's proxy."""

from __future__ import annotations

import threading
import time

import pytest

from dlui.downloaders import Item, base, mega
from dlui.downloaders.gallerydl import GalleryDl
from dlui.downloaders.megatools import Megatools
from dlui.store import Job
from tests.conftest import wait_listed
from tests.support.mega import MegaServer, b64
from tests.support.servers import video


def seeded(
    client, tool: str, *items: Item, url: str = "http://127.0.0.1/given/", job_id: str = "stream0"
) -> str:
    """A paused download by ``tool`` with ``items`` as its listed files."""
    store = client.app.state.services.manager.store
    job = Job(job_id, url, tool, tool, status="paused", title="given")
    job.listing = {"state": "ready", "looked_up": True}
    client.portal.call(store.add_job, job)
    client.portal.call(store.save_items, job.id, list(items))
    return job.id


def asked(file_server, path: str) -> list[str]:
    """The ranges requested of a file from its server, in order."""
    return [h.get("Range", "all") for _, at, h in file_server.requests if at.split("?")[0] == path]


def streamed(client, job: str, idx: int, part: str | None = None):
    return client.get(
        f"/api/jobs/{job}/items/{idx}/stream", headers={"Range": part} if part else {}
    )


@pytest.mark.integration
def test_a_video_not_downloaded_is_streamed_as_it_is(client, file_server):
    """A video that is not downloaded is streamed from its site: it is looked up once (its server
    is asked for its size), then each requested range is fetched from that offset on. A QuickTime
    file is sent as MP4. Other files cannot be streamed, nor downloaded files, nor files that the
    site no longer has."""
    data, short = video(20), video(2)
    file_server.given["/given/v.mp4"], file_server.given["/given/w.mov"] = data, short
    file_server.given["/given/notes.txt"] = b"x" * 100
    files = [
        Item(name, name, url=file_server.url(f"/given/{name}"), done=name == "done.mp4")
        for name in ("v.mp4", "w.mov", "notes.txt", "done.mp4", "gone.mp4")
    ]
    files[4].gone = "404 Not Found"
    job = seeded(client, "opendir", *files)
    listed = client.get(f"/api/jobs/{job}/items").json()
    assert [it.get("stream", False) for it in listed] == [True, True, False, False, False]
    found = client.post(f"/api/jobs/{job}/items/0/stream")
    assert found.status_code == 200 and found.json() == {"ext": "mp4", "type": "video/mp4"}
    assert client.post(f"/api/jobs/{job}/items/1/stream").json() == {
        "ext": "mov",
        "type": "video/mp4",
    }
    for idx in (2, 3, 4):
        res = client.post(f"/api/jobs/{job}/items/{idx}/stream")
        assert (res.status_code, res.json()["detail"]) == (404, "No stream for this file")
    res = streamed(client, job, 0, "bytes=0-")
    assert res.status_code == 206 and res.content == data
    assert res.headers["content-range"] == f"bytes 0-{len(data) - 1}/{len(data)}"
    assert res.headers["content-type"] == "video/mp4" and res.headers["accept-ranges"] == "bytes"
    res = streamed(client, job, 0, "bytes=1000-1999")
    assert res.status_code == 206 and res.content == data[1000:2000]
    assert res.headers["content-range"] == f"bytes 1000-1999/{len(data)}"
    res = streamed(client, job, 0)
    assert res.status_code == 200 and res.content == data and "content-range" not in res.headers
    assert streamed(client, job, 0, f"bytes={len(data)}-").status_code == 416
    assert asked(file_server, "/given/v.mp4") == [
        "bytes=0-0",
        "bytes=0-",
        "bytes=1000-",
        "bytes=0-",
    ]


@pytest.mark.integration
def test_a_stream_whose_server_turns_it_down_says_why(client, file_server):
    """A stream refused by its server reports the server's answer, and the video is looked up
    again on the next request (its link may have expired); the server's answer is reported again
    if it still refuses. A video whose server only sends whole files cannot be streamed, as a
    player needs partial requests to seek."""
    file_server.given["/given/v.mp4"] = file_server.given["/given/w.mp4"] = video(2)
    job = seeded(client, "opendir", Item("v", "v.mp4", url=file_server.url("/given/v.mp4")))
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200  # (cached)
    assert asked(file_server, "/given/v.mp4") == ["bytes=0-0"]
    for status, why in ((429, "429 Too Many Requests"), (403, "403 Forbidden")):
        file_server.refused["/given/v.mp4"] = status
        res = streamed(client, job, 0, "bytes=0-")
        said = f"Cannot stream: the video server returned {why}"
        assert (res.status_code, res.json()["detail"]) == (502, said)
        res = client.post(f"/api/jobs/{job}/items/0/stream")  # (looked up again: refused)
        assert (res.status_code, res.json()["detail"]) == (409, said)
        del file_server.refused["/given/v.mp4"]
        assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200  # (served again)
    assert asked(file_server, "/given/v.mp4").count("bytes=0-0") == 5
    whole = Item("w", "w.mp4", url=file_server.url("/given/w.mp4?noranges=1"))  # (query kept)
    res = client.post(f"/api/jobs/{seeded(client, 'gallerydl', whole, job_id='w')}/items/0/stream")
    assert (res.status_code, res.json()["detail"]) == (
        409,
        "Cannot stream: the video server does not support partial requests",
    )
    assert client.get("/api/jobs/w/items").json()[0]["stream"]  # (until its clips find out)
    assert client.get("/api/jobs/w/items/0/preview/0").status_code == 404  # (no clips, for good)
    assert "stream" not in client.get("/api/jobs/w/items").json()[0]


@pytest.mark.integration
def test_a_stream_whose_listed_link_expired_comes_from_its_new_one(
    client, file_server, monkeypatch
):
    """A video whose link from the listing has expired (410): the job's files are listed again,
    and the video streams from its new link."""
    data = video(2)
    listed = []

    def files(when: str) -> list[Item]:
        file_server.given[f"/given/{when}/v.mp4"] = data
        return [Item("v", "v.mp4", url=file_server.url(f"/given/{when}/v.mp4"))]

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        return files("new")

    monkeypatch.setattr(GalleryDl, "list_items", list_items)
    job = seeded(client, "gallerydl", *files("old"))
    file_server.refused["/given/old/v.mp4"] = 410
    found = client.post(f"/api/jobs/{job}/items/0/stream")
    assert found.status_code == 200 and len(listed) == 1
    res = streamed(client, job, 0, "bytes=0-")
    assert res.status_code == 206 and res.content == data
    assert "bytes=0-" in asked(file_server, "/given/new/v.mp4")
    assert "bytes=0-" not in asked(file_server, "/given/old/v.mp4")


@pytest.mark.integration
def test_a_video_its_site_has_in_parts_or_apart_cannot_be_streamed(client, file_server):
    """yt-dlp finds a video's best single file with video and audio, to stream it. A video that
    its site serves only in segments (HLS), or with video and audio apart (DASH), cannot be
    streamed; the reason is cached for a while, so asking again does not run yt-dlp again."""
    body = {"url": file_server.url("/feed.xml?video=1"), "tool": "ytdlp", "paused": True}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    items = f"/api/jobs/{job['id']}/items"
    episode = client.get(items).json()[1]
    assert episode["stream"]
    found = client.post(f"{items}/{episode['idx']}/stream")
    assert found.status_code == 200, client.get(f"/api/jobs/{job['id']}/log").text
    assert found.json() == {"ext": "mp4", "type": "video/mp4"}
    res = streamed(client, job["id"], episode["idx"], "bytes=0-")
    assert res.status_code == 206 and res.content == video(20)
    for page, why in (
        ("/streamed.html", "the site serves this video in segments"),
        ("/apart.html", "the site serves video and audio separately"),
    ):
        body = {"url": file_server.url(page), "tool": "ytdlp", "paused": True}
        job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
        res = client.post(f"/api/jobs/{job['id']}/items/0/stream")
        assert res.status_code == 409, client.get(f"/api/jobs/{job['id']}/log").text
        assert res.json()["detail"] == f"Cannot stream: {why}"
        looked = len(file_server.requests)
        assert client.post(f"/api/jobs/{job['id']}/items/0/stream").json()["detail"].endswith(why)
        assert len(file_server.requests) == looked  # (cached)


@pytest.fixture
def mega_file(monkeypatch):
    """A video on a stand-in for MEGA, encrypted as MEGA encrypts files, which a megatools
    download's ``file_source`` returns, as MEGA's API would."""
    data = video(20)
    with MegaServer() as server:
        _, node = server.share_file("v.mp4", data)
        server.downloads["t"] = node

        async def file_source(self, item, options, ctx, run, state=None):
            return mega.media({"s": len(data), "g": f"{server.api_url()}dl/t"}, node.key)

        monkeypatch.setattr(Megatools, "file_source", file_source)
        yield server, node, data


@pytest.mark.integration
def test_a_megas_video_streams_decrypted(client, mega_file):
    """A MEGA video is decrypted as it streams, with the size that MEGA's API gave (not asked for
    again). Over the transfer quota, the stream reports it, and the profile's MEGA downloads,
    clips and streams wait. With Settings' clips of MEGA videos off, nothing streams from MEGA,
    as streams count against the quota."""
    server, node, data = mega_file
    link = f"https://mega.nz/folder/AbCdEfGh#{b64(bytes(16))}"
    job = seeded(client, "megatools", Item("h", "v.mp4", data={"key": b64(node.key)}), url=link)
    assert client.get(f"/api/jobs/{job}/items").json()[0]["stream"]
    assert client.post(f"/api/jobs/{job}/items/0/stream").json()["type"] == "video/mp4"
    res = streamed(client, job, 0, "bytes=100000-299999")
    assert res.status_code == 206 and res.content == data[100_000:300_000]
    assert streamed(client, job, 0, "bytes=0-").content == data
    server.quota.add(node.handle)
    server.time_left = 600
    res = streamed(client, job, 0, "bytes=5-")
    assert (res.status_code, res.json()["detail"]) == (
        502,
        "Cannot stream: the video server returned 509: MEGA transfer quota exceeded",
    )
    manager = client.app.state.services.manager
    assert manager.quotas.until(client.portal.call(manager.store.get_job, job).proxy_id)
    res = client.post(f"/api/jobs/{job}/items/0/stream")
    assert res.json()["detail"] == "Cannot stream: MEGA transfer quota exceeded"
    client.put("/api/settings", json={"previews": {"clips_quota": False}})
    assert "stream" not in client.get(f"/api/jobs/{job}/items").json()[0]
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 404


@pytest.mark.integration
def test_a_stream_stops_as_its_route_changes(client, file_server):
    """A stream being sent stops when its job's route changes, as everything else of the job's on
    the old route does; its video is looked up again by the new route."""
    data = video(20)
    file_server.given["/given/v.mp4"] = data
    slow = file_server.url(f"/given/v.mp4?rate={len(data) // 10}")  # (10 s for all of it)
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=slow))
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    manager = client.app.state.services.manager
    got = {}
    asking = threading.Thread(target=lambda: got.update(res=streamed(client, job, 0, "bytes=0-")))
    asking.start()
    deadline = time.monotonic() + 10
    while "bytes=0-" not in asked(file_server, "/given/v.mp4") and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(1)  # (part of it sent)
    client.portal.call(manager.listings.stop, job)
    asking.join(10)
    assert not asking.is_alive() and 0 < len(got["res"].content) < len(data) // 2
    assert not manager.streams.jobs()


@pytest.mark.integration
def test_a_stream_comes_however_long_it_takes(client, file_server, monkeypatch):
    """A stream is sent for as long as data keeps arriving, however long the whole takes (other
    fetches of parts have 30 s; one second here)."""
    real = base.side_args

    def quick(ctx):
        argv = real(ctx)
        at = argv.index("--max-time")
        return [*argv[: at + 1], "1", *argv[at + 2 :]]

    monkeypatch.setattr(base, "side_args", quick)
    data = video(20)
    file_server.given["/given/v.mp4"] = data
    slow = file_server.url(f"/given/v.mp4?rate={len(data) // 3}")  # (3 s for all of it)
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=slow))
    res = streamed(client, job, 0, "bytes=0-")
    assert res.status_code == 206 and res.content == data


@pytest.mark.integration
def test_a_streams_lookup_starts_over_as_its_route_changes(client, file_server):
    """A lookup under way when its job's route changes starts over by the new route, and the
    request that waits for it succeeds."""
    file_server.given["/given/v.mp4"] = video(2)
    held = file_server.url("/given/v.mp4?hold=1")  # (answered once the test allows it)
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=held))
    got = {}
    asking = threading.Thread(
        target=lambda: got.update(res=client.post(f"/api/jobs/{job}/items/0/stream"))
    )
    asking.start()
    deadline = time.monotonic() + 10
    while not asked(file_server, "/given/v.mp4") and time.monotonic() < deadline:
        time.sleep(0.05)
    manager = client.app.state.services.manager
    client.portal.call(manager.listings.stop, job)
    while len(asked(file_server, "/given/v.mp4")) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    file_server.held.set()
    asking.join(10)
    assert got["res"].status_code == 200 and asked(file_server, "/given/v.mp4") == ["bytes=0-0"] * 2
