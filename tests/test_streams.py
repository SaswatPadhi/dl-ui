"""Streaming of videos that are not downloaded (``queue.streams``): a video is looked up first, then
sent in the byte ranges a player requests, fetched from its site through the job's proxy."""

from __future__ import annotations

import logging
import threading
import time

import pytest

from dlui.disk import browse
from dlui.downloaders import Item, Media, base, mega
from dlui.downloaders.gallerydl import GalleryDl
from dlui.downloaders.megatools import Megatools
from dlui.media import previews
from dlui.store import Job
from tests.conftest import wait_listed, wait_tasks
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
    file is sent as MP4. The site's bytes never run as a page of dl-ui's, as for downloaded files.
    Other files cannot be streamed, nor downloaded files, nor files that the site no longer has."""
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
    assert res.headers["content-security-policy"] == browse.SANDBOX
    assert res.headers["x-content-type-options"] == "nosniff"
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
def test_a_stream_is_never_compressed(client, file_server, monkeypatch):
    """A video is streamed as it is, never compressed, whatever type it is sent as: its length is
    kept, for the player to seek."""
    data = video(2)
    file_server.given["/given/v.mpg"] = data

    async def stream_source(self, item, options, ctx, run):
        return Media(item.url), "mpg"  # (sent as application/octet-stream)

    monkeypatch.setattr(GalleryDl, "stream_source", stream_source)
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=file_server.url("/given/v.mpg")))
    res = client.get(f"/api/jobs/{job}/items/0/stream", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200 and res.content == data
    assert "content-encoding" not in res.headers and res.headers["content-length"] == str(len(data))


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
def test_a_stream_its_server_sends_less_of_is_looked_up_again(client, file_server):
    """A stream that its server sends less of than the size it gave (its link leads to another
    file by now, for example) ends there, and the video is looked up again on the next request."""
    data = video(20)
    file_server.given["/given/v.mp4"] = data
    job = seeded(client, "opendir", Item("v", "v.mp4", url=file_server.url("/given/v.mp4")))
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    file_server.given["/given/v.mp4"] = data[: len(data) // 2]
    res = streamed(client, job, 0, "bytes=0-")
    assert res.status_code == 206 and res.content == data[: len(data) // 2]
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    assert asked(file_server, "/given/v.mp4") == ["bytes=0-0", "bytes=0-", "bytes=0-0"]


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
def test_a_streams_lookup_is_not_kept_once_its_files_are_listed_again(
    client, file_server, monkeypatch
):
    """A video's lookup is not kept once its job's files are listed again: the link from the new
    listing may differ, and the video streams from that."""
    data = video(2)

    def files(when: str) -> list[Item]:
        file_server.given[f"/given/{when}/v.mp4"] = data
        return [Item("v", "v.mp4", url=file_server.url(f"/given/{when}/v.mp4"))]

    async def list_items(self, url, options, ctx, run, found=None):
        return files("new")

    monkeypatch.setattr(GalleryDl, "list_items", list_items)
    job = seeded(client, "gallerydl", *files("old"))
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    assert client.portal.call(client.app.state.services.manager.listings.relisted, job)
    wait_tasks(client)  # (the new listing's own lookups: its sizes, its pictures)
    before = len(asked(file_server, "/given/new/v.mp4"))
    res = streamed(client, job, 0, "bytes=0-")
    assert res.status_code == 206 and res.content == data
    assert asked(file_server, "/given/new/v.mp4")[before:] == ["bytes=0-0", "bytes=0-"]


@pytest.mark.integration
def test_a_streams_lookup_is_not_kept_once_its_downloads_options_change(client, file_server):
    """A video's lookup is not kept once its download's options change: the video is looked up
    again with them (curl's, with the Referer header that the new options give)."""
    file_server.given["/given/v.mp4"] = video(2)
    url = file_server.url("/given/v.mp4")
    job = seeded(client, "curl", Item(url, "v.mp4", url=url), url=url)
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    page = "http://media.test/watch"
    assert client.patch(f"/api/jobs/{job}", json={"options": {"referer": page}}).status_code == 200
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    probes = [h.get("Referer") for _, _, h in file_server.requests if h.get("Range") == "bytes=0-0"]
    assert probes == [file_server.url("/"), "http://media.test/"]  # (the pages' origins)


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
        wait_tasks(client)  # (its thumbnail, fetched ahead of time, asks for the page too)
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
def test_a_megas_stream_that_comes_to_nothing_says_why(client, mega_file):
    """A MEGA stream of which nothing comes from where the player asked (MEGA sent less than the
    size it gave) is turned down, not sent empty."""
    _, node, data = mega_file
    link = f"https://mega.nz/folder/AbCdEfGh#{b64(bytes(16))}"
    job = seeded(client, "megatools", Item("h", "v.mp4", data={"key": b64(node.key)}), url=link)
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    end = len(data) - len(data) % 16 - 8  # (inside an AES block: its first bytes are dropped)
    node.data = data[:end]
    assert streamed(client, job, 0, f"bytes={end}-").status_code == 502


@pytest.mark.integration
def test_a_stopped_stream_fetches_nothing_more(client, mega_file, monkeypatch, caplog):
    """A stream that is stopped (its job's route changed, for example) fetches nothing more, even
    if its player reads on: MEGA's next piece is not requested by the old route. A stop is not
    logged as a failure."""
    caplog.set_level(logging.INFO, "dlui.queue.streams")
    _, node, data = mega_file
    monkeypatch.setattr(previews, "_PIECE", 1 << 16)  # (the first piece: the first chunk)
    real, fetched = previews._curl, []

    async def fetch(media, ctx, *args, url=None, kind="script"):
        fetched.append(proc := await real(media, ctx, *args, url=url, kind=kind))
        return proc

    monkeypatch.setattr(previews, "_curl", fetch)
    link = f"https://mega.nz/folder/AbCdEfGh#{b64(bytes(16))}"
    job = seeded(client, "megatools", Item("h", "v.mp4", data={"key": b64(node.key)}), url=link)
    streams = client.app.state.services.manager.streams
    asked = client.portal.call(streams.found, job, 0)
    body = client.portal.call(streams.sent, asked, 0, len(data))  # (read as a player reads it)
    got = b""
    while len(got) < 1 << 16:  # (all of the first piece)
        got += client.portal.call(body.__anext__)
    assert got == data[: 1 << 16]
    deadline = time.monotonic() + 10
    while fetched[0].returncode is None and time.monotonic() < deadline:  # (its fetch ended)
        time.sleep(0.05)
    client.portal.call(streams.stop, job)
    with pytest.raises(StopAsyncIteration):
        client.portal.call(body.__anext__)
    assert len(fetched) == 1 and not streams.jobs()
    assert not [record for record in caplog.records if record.name == "dlui.queue.streams"]


@pytest.mark.integration
def test_a_stream_stops_as_its_route_changes(client, file_server, caplog):
    """A stream being sent stops at once when its job's route changes, even while nothing comes
    from its server, as everything else of the job's on the old route does; its video is looked
    up again by the new route. A stop is not logged as a failure."""
    caplog.set_level(logging.INFO, "dlui.queue.streams")
    data = video(20)
    file_server.given["/given/v.mp4"] = data
    stalled = file_server.url(f"/given/v.mp4?stall={len(data) // 4}")  # (then nothing)
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=stalled))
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
    sent = got["res"].content
    assert not asking.is_alive() and 0 < len(sent) <= len(data) // 4 and data.startswith(sent)
    assert not manager.streams.jobs()
    assert not [record for record in caplog.records if record.name == "dlui.queue.streams"]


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


@pytest.mark.integration
def test_a_stream_whose_route_changes_before_it_comes_starts_over(client, file_server):
    """A stream whose job's route changes before its first bytes arrive starts over by the new
    route: the request made by the old route stops at once, and the player gets all of the
    video."""
    data = video(2)
    file_server.given["/given/v.mp4"] = data
    paused = file_server.url("/given/v.mp4?pause=0")  # (its bytes come once the test allows it)
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=paused))
    assert client.post(f"/api/jobs/{job}/items/0/stream").status_code == 200
    got = {}
    asking = threading.Thread(target=lambda: got.update(res=streamed(client, job, 0, "bytes=0-")))
    asking.start()
    deadline = time.monotonic() + 10
    while "bytes=0-" not in asked(file_server, "/given/v.mp4") and time.monotonic() < deadline:
        time.sleep(0.05)
    client.portal.call(client.app.state.services.manager.listings.stop, job)
    while asked(file_server, "/given/v.mp4").count("bytes=0-") < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    file_server.held.set()
    asking.join(10)
    assert got["res"].status_code == 206 and got["res"].content == data
    assert asked(file_server, "/given/v.mp4") == ["bytes=0-0", "bytes=0-"] * 2


@pytest.mark.integration
def test_a_stream_whose_route_changes_as_it_comes_starts_over(client, file_server, monkeypatch):
    """A stream whose job's route changes just as its first bytes arrive starts over by the new
    route, as one whose route changes before them does."""
    data = video(2)
    file_server.given["/given/v.mp4"] = data
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=file_server.url("/given/v.mp4")))
    manager, real, first = client.app.state.services.manager, previews._curl, []

    async def fetch(media, ctx, *args, url=None, kind="script"):
        proc = await real(media, ctx, *args, url=url, kind=kind)
        if "-I" not in args and not first:  # (the stream's first fetch: not a lookup's)
            first.append(read := proc.stdout.read)

            async def arrived(size: int = -1) -> bytes:
                proc.stdout.read = read
                chunk = await read(size)
                manager.listings.stop(job)  # (the route changes as it comes)
                return chunk

            proc.stdout.read = arrived
        return proc

    monkeypatch.setattr(previews, "_curl", fetch)
    res = streamed(client, job, 0, "bytes=0-")
    assert res.status_code == 206 and res.content == data
    assert asked(file_server, "/given/v.mp4") == ["bytes=0-0", "bytes=0-"] * 2


@pytest.mark.integration
def test_a_profile_streaming_a_video_is_busy(client, file_server):
    """While a video streams, its profile is busy: the thumbnails fetched while it's idle, and the
    pictures and clips fetched ahead of time, wait till the stream ends."""
    data = video(2)
    file_server.given["/given/v.mp4"] = data
    job = seeded(client, "gallerydl", Item("v", "v.mp4", url=file_server.url("/given/v.mp4")))
    manager = client.app.state.services.manager
    ahead = manager.pictures._viewed_by[client.portal.call(manager.get_job, job).proxy_id].over
    asked = client.portal.call(manager.streams.found, job, 0)
    body = client.portal.call(manager.streams.sent, asked, 0, len(data))
    assert job in manager.tasks.fetching_jobs() and not ahead.is_set()
    client.portal.call(body.aclose)
    assert job not in manager.tasks.fetching_jobs() and ahead.is_set()
