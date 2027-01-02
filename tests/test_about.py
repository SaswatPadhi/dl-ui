"""What a picture says of itself (media.about): its size, as it's shown, and its EXIF, from its
first bytes and a part further on, little of it read; a broken one says what it can."""

from __future__ import annotations

import io
import json
import os
import random
import sqlite3
import struct
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from PIL import Image
from PIL.TiffImagePlugin import IFDRational as R

from dlui.downloaders import Item
from dlui.downloaders.gallerydl import GalleryDl
from dlui.media.about import HEAD, MOST_READS, look, look_fd, picture
from dlui.media.thumbs import thumb_id
from dlui.queue.tasks import PICTURES
from dlui.store import Job
from tests.conftest import wait_listed
from tests.support.archives import pack
from tests.support.servers import video

SAID = {
    "taken": "2026-07-01T10:29:00",
    "camera": "Google Pixel 8",
    "lens": "Pixel 8 back camera 6.9mm f/1.68",
    "aperture": 1.7,
    "shutter": 1 / 640,
    "iso": 45,
    "place": [36.62, -121.9],
    "width": 300,  # (400 wide, turned)
    "height": 400,
}


def exif(turned: int = 6) -> Image.Exif:
    """A phone's EXIF: its camera, lens, exposure, when and where; turned a quarter."""
    said = Image.Exif()
    said[0x010F], said[0x0110], said[0x0112] = "Google", "Pixel 8", turned
    shot = said.get_ifd(0x8769)
    shot[0x9003], shot[0x829D], shot[0x829A] = "2026:07:01 10:29:00", R(17, 10), R(1, 640)
    shot[0x8827], shot[0xA434] = 45, "Pixel 8 back camera 6.9mm f/1.68"
    gps = said.get_ifd(0x8825)
    gps[1], gps[2] = "N", (R(36, 1), R(37, 1), R(12, 1))
    gps[3], gps[4] = "W", (R(121, 1), R(54, 1), R(0, 1))
    return said


def saved(kind: str, size: tuple[int, int] = (400, 300), noisy: bool = False, **options) -> bytes:
    """A picture of ``kind``, as Pillow writes it (``noisy``: its data too big to fit in HEAD)."""
    if noisy:
        pixels = random.Random(1).randbytes(size[0] * size[1] * 3)
        img = Image.frombytes("RGB", size, pixels)
    else:
        img = Image.new("RGB", size, "teal")
    out = io.BytesIO()
    img.save(out, kind, **options)
    return out.getvalue()


def read_from(data: bytes, reads: list | None = None):
    """``data`` read as a file's parts are: each read noted in ``reads``."""

    def read(at: int, size: int) -> bytes:
        if reads is not None:
            reads.append((at, size))
        return data[at : at + size]

    return read


def box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + kind + body


def full(kind: bytes, body: bytes, version: int = 0) -> bytes:
    return box(kind, bytes([version, 0, 0, 0]) + body)


def heic(tiff: bytes, turned: bool = True) -> bytes:
    """A HEIC as a phone's is laid out: its primary picture 4032 by 3024 (a tile of it smaller)
    turned a quarter (``irot``; not, if not ``turned``), and its EXIF (``tiff``), in its ``mdat``
    where ``iloc`` says."""
    payload = struct.pack(">I", 6) + b"Exif\0\0" + tiff
    items = struct.pack(">H", 2)
    items += full(b"infe", struct.pack(">HH", 1, 0) + b"hvc1\0", version=2)
    items += full(b"infe", struct.pack(">HH", 2, 0) + b"Exif\0", version=2)
    props = box(
        b"ipco",
        full(b"ispe", struct.pack(">II", 512, 512))  # 1: a tile's
        + full(b"ispe", struct.pack(">II", 4032, 3024))  # 2: the picture's
        + box(b"irot", bytes([1 if turned else 0])),  # 3: a quarter turn
    )
    has = full(b"ipma", struct.pack(">IHB", 1, 1, 2) + bytes([2, 3]))

    def meta(at: int) -> bytes:
        where = struct.pack(">BBH", 0x44, 0, 1) + struct.pack(">HHH", 2, 0, 1)
        where += struct.pack(">II", at, len(payload))
        return full(
            b"meta",
            full(b"hdlr", b"\0" * 4 + b"pict" + b"\0" * 13)
            + full(b"pitm", struct.pack(">H", 1))
            + full(b"iinf", items)
            + box(b"iprp", props + has)
            + full(b"iloc", where),
        )

    head = box(b"ftyp", b"heic\0\0\0\0mif1heic")
    at = len(head) + len(meta(0)) + 8  # (the payload's place: past the mdat box's header)
    return head + meta(at) + box(b"mdat", payload)


def tiff_of(said: Image.Exif) -> bytes:
    data = said.tobytes()
    return data[6:] if data.startswith(b"Exif\0\0") else data


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_a_picture_says_its_size_as_shown_and_its_exif(kind):
    data = saved(kind, exif=exif())
    assert look(read_from(data), len(data)) == SAID


def test_others_say_their_size():
    """GIF, BMP, a TIFF (its camera too: Pillow writes no EXIF directory of its own), a lossless
    WebP and a lossy one with nothing else; a picture whose EXIF doesn't turn it, as it is."""
    for kind, options in [("GIF", {}), ("BMP", {}), ("WEBP", {"lossless": True}), ("WEBP", {})]:
        data = saved(kind, **options)
        assert look(read_from(data), len(data)) == {"width": 400, "height": 300}, kind
    data = saved("TIFF", exif=exif(turned=1))
    upright = {"width": 400, "height": 300}
    assert look(read_from(data), len(data)) == {"camera": "Google Pixel 8", **upright}
    data = saved("JPEG", exif=exif(turned=1))
    assert look(read_from(data), len(data)) == SAID | upright


def test_a_heic_says_its_pictures_size_turned_once():
    """A HEIC's size is its primary picture's (not a tile's), turned as it says: its EXIF's turn,
    the same, isn't taken again; its EXIF is where its start says."""
    data = heic(tiff_of(exif()))
    reads = []
    assert look(read_from(data, reads), len(data)) == SAID | {"width": 3024, "height": 4032}
    assert len(reads) == 1  # (all of it in its start)
    data = heic(tiff_of(exif()), turned=False)  # (its EXIF's turn isn't its own)
    assert look(read_from(data), len(data)) == SAID | {"width": 4032, "height": 3024}


def test_a_cameras_name_is_its_makers_once():
    said = exif()
    said[0x010F], said[0x0110] = "Canon", "Canon EOS R5"
    data = saved("JPEG", exif=said)
    assert look(read_from(data), len(data))["camera"] == "Canon EOS R5"


def test_little_of_a_picture_is_read():
    """A JPEG's size past its start (a big colour profile before it), and a WebP's EXIF at its end,
    come from a part or two more; past MOST_READS parts, no more is read, and it says what it
    had found."""
    reads = []
    data = saved("JPEG", exif=exif(), icc_profile=b"\0" * 150_000)
    assert look(read_from(data, reads), len(data)) == SAID
    assert 1 < len(reads) <= MOST_READS and all(size <= HEAD for _, size in reads)
    reads = []
    data = saved("WEBP", size=(400, 300), noisy=True, exif=exif(), quality=100)
    assert len(data) > 2 * HEAD
    assert look(read_from(data, reads), len(data)) == SAID
    assert len(reads) == 2  # (its start, and its end: its EXIF)
    reads = []
    data = saved("JPEG", exif=exif(), icc_profile=b"\0" * (MOST_READS * HEAD + HEAD))
    said = look(read_from(data, reads), len(data))
    assert "width" not in said and len(reads) == MOST_READS
    # (its EXIF came first)
    assert said == {k: v for k, v in SAID.items() if k not in ("width", "height")}


def test_a_broken_picture_says_what_it_can():
    """Bytes changed anywhere in its start, or cut short: what it says is what it can, nothing is
    raised, and no more of it is read than of any. A file that's no picture says nothing."""
    samples = [
        saved("JPEG", exif=exif()),
        saved("PNG", exif=exif()),
        saved("WEBP", exif=exif()),
        saved("TIFF", exif=exif()),
        heic(tiff_of(exif())),
    ]
    rnd = random.Random(7)
    for data in samples:
        for _ in range(300):
            broken = bytearray(data)
            for _ in range(rnd.randint(1, 8)):
                broken[rnd.randrange(min(len(broken), 4096))] = rnd.randrange(256)
            reads = []
            said = look(read_from(bytes(broken), reads), len(broken))
            assert isinstance(said, dict) and len(reads) <= MOST_READS
        for cut in (0, 1, 7, 30, 200):
            look(read_from(data[:cut]), cut)
    assert look(read_from(b"%PDF-1.7\n" + b"x" * 100), 109) == {}
    assert look(read_from(b""), 0) == {}


def test_pictures_by_their_names():
    assert picture("Tide pools.JPG") and picture("x.heic") and picture("a.b.webp")
    assert not picture("clip.mp4") and not picture("notes.txt") and not picture("jpg")


def test_look_fd_reads_from_open_file_descriptor(tmp_path):
    """``look_fd`` reads EXIF and dimensions directly from an open descriptor without moving its
    file offset, for JPEGs, WebPs with trailing EXIF, PNGs, and returns {} for non-images."""
    samples = [
        ("shot.jpg", saved("JPEG", exif=exif(), icc_profile=b"\0" * 150_000), SAID),
        ("shot.webp", saved("WEBP", size=(400, 300), noisy=True, exif=exif(), quality=100), SAID),
        ("shot.png", saved("PNG", exif=exif()), SAID),
        ("notes.txt", b"hello world", {}),
    ]
    for name, data, expected in samples:
        path = tmp_path / name
        path.write_bytes(data)
        fd = os.open(path, os.O_RDONLY)
        try:
            assert look_fd(fd, len(data)) == expected, name
        finally:
            os.close(fd)


# --- as dl-ui fetches them: for a file's window, and as its picture is fetched --------------


def eventually(check: Callable[[], Any], timeout: float = 30) -> Any:
    deadline = time.monotonic() + timeout
    while not (result := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return result


def seeded(client, tool: str, *items: Item) -> str:
    """A paused download of ``tool``'s, its files listed (``items``)."""
    store = client.app.state.services.manager.store
    job = Job("about00", "http://127.0.0.1/given/", tool, tool, status="paused", title="given")
    job.listing = {"state": "ready", "looked_up": True}
    client.portal.call(store.add_job, job)
    client.portal.call(store.save_items, job.id, list(items))
    return job.id


def asked(file_server, path: str) -> list[str]:
    """The parts of a file its server was asked for, in turn."""
    return [h.get("Range", "all") for _, at, h in file_server.requests if at.split("?")[0] == path]


@pytest.mark.integration
def test_a_files_window_has_what_it_says_of_itself(client, settings, file_server):
    """Asked for (its window), a picture not downloaded says what its first 64 KB, then a part
    further on (a big colour profile before its size), say of it, kept: asked again, nothing's
    fetched. A video says how big it is (ffprobe, through the relay); a text file, nothing."""
    file_server.given["/given/shot.jpg"] = saved("JPEG", exif=exif(), icc_profile=b"\0" * 150_000)
    file_server.given["/given/v.mp4"] = file_server.given["/given/w.mp4"] = video(2)
    file_server.given["/given/notes.txt"] = b"x" * 100
    files = [
        Item(name, name, url=file_server.url(f"/given/{name}"))
        for name in ("shot.jpg", "v.mp4", "notes.txt", "w.mp4")
    ]
    job = seeded(client, "opendir", *files)
    assert client.get(f"/api/jobs/{job}/items/0/about").json() == SAID
    parts = asked(file_server, "/given/shot.jpg")
    assert parts[0] == f"bytes=0-{HEAD - 1}" and 1 < len(parts) <= MOST_READS
    assert client.get(f"/api/jobs/{job}/items/0/about").json() == SAID
    assert asked(file_server, "/given/shot.jpg") == parts
    assert client.get(f"/api/jobs/{job}/items/1/about").json() == {"width": 320, "height": 240}
    clip = client.get(f"/api/jobs/{job}/items/3/preview/0")  # (its size kept as it's cut)
    assert clip.status_code == 200
    kept = settings.cache_dir / job / "about" / f"{thumb_id('about:w.mp4')}.json"
    assert json.loads(kept.read_text()) == {"width": 320, "height": 240}
    assert client.get(f"/api/jobs/{job}/items/2/about").json() == {}
    assert not asked(file_server, "/given/notes.txt")


@pytest.mark.integration
def test_a_videos_size_is_that_of_the_version_it_downloads(client, settings, file_server):
    """A video whose clips are cut from a smaller version than is downloaded (yt-dlp's) is as big
    as the one its quality picks: as its site says, listed with it, or asked again (one listed
    by 3.9); else as that version's own file says. Not as its clips are."""
    client.put("/api/settings", json={"previews": {"prefetch": 0}})
    file_server.given["/given/small.mp4"] = video(2)
    file_server.given["/given/big.mp4"] = video(2, size="640x360")

    def listed(name: str, small: str, big: str) -> str:
        page = "<!doctype html><title>Two versions</title><video>"
        for version, said in (("small", small), ("big", big)):
            page += f'<source src="/given/{version}.mp4" type="video/mp4" {said}>'
        file_server.given[f"/given/{name}.html"] = f"{page}</video>".encode()
        body = {"url": file_server.url(f"/given/{name}.html"), "tool": "ytdlp", "paused": True}
        job = client.post("/api/jobs", json=body).json()[0]["id"]
        assert wait_listed(client, job)["listing"]["state"] == "ready"
        return job

    def about(job: str) -> dict[str, int]:
        return client.get(f"/api/jobs/{job}/items/0/about").json()

    job = listed("both", 'width="854" height="480"', 'width="1920" height="1080"')
    item = client.get(f"/api/jobs/{job}/items").json()[0]
    assert (item["width"], item["height"]) == (1920, 1080)
    assert client.get(f"/api/jobs/{job}/items/0/preview/0").status_code == 200
    assert asked(file_server, "/given/small.mp4") and not asked(file_server, "/given/big.mp4")
    assert about(job) == {"width": 1920, "height": 1080}
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE items SET width = NULL, height = NULL")
    db.commit()
    db.close()
    assert about(job) == {"width": 1920, "height": 1080}
    assert not asked(file_server, "/given/big.mp4")
    options = client.get(f"/api/jobs/{job}").json()["options"] | {"quality": "480"}
    assert client.patch(f"/api/jobs/{job}", json={"options": options}).status_code == 200
    wait_listed(client, job)
    assert about(job) == {"width": 854, "height": 480}

    job = listed("high", 'label="480p"', 'label="1080p"')
    assert "width" not in client.get(f"/api/jobs/{job}/items").json()[0]
    assert about(job) == {"width": 640, "height": 360}
    assert asked(file_server, "/given/big.mp4")


@pytest.mark.integration
def test_a_picture_says_of_itself_as_its_picture_is_fetched(client, settings, file_server):
    """A picture whose site has a smaller picture of it (gallery-dl's): as that's fetched, what it
    says of itself is looked at too, in the background, from its first bytes alone."""
    file_server.given["/given/shot.jpg"] = saved("JPEG", exif=exif())
    file_server.given["/given/small.png"] = saved("PNG", size=(40, 30))
    item = Item("shot", "shot.jpg", url=file_server.url("/given/shot.jpg"))
    item.thumb = file_server.url("/given/small.png")
    job = seeded(client, "gallerydl", item)
    assert client.get(f"/api/jobs/{job}/items/0/thumb").status_code == 200
    kept = settings.cache_dir / job / "about"
    eventually(lambda: kept.is_dir() and any(kept.iterdir()))
    assert asked(file_server, "/given/shot.jpg") == [f"bytes=0-{HEAD - 1}"]
    assert client.get(f"/api/jobs/{job}/items/0/about").json() == SAID
    assert asked(file_server, "/given/shot.jpg") == [f"bytes=0-{HEAD - 1}"]  # (as it was kept)
    for picture_kept in (settings.cache_dir / job / "thumbs").iterdir():  # (fetched again)
        picture_kept.unlink()
    assert client.get(f"/api/jobs/{job}/items/0/thumb").status_code == 200
    eventually(lambda: not client.app.state.services.manager.pictures._learning)
    assert asked(file_server, "/given/shot.jpg") == [f"bytes=0-{HEAD - 1}"]  # (known already)


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["jpg", "mp4"])
def test_a_file_whose_link_expired_is_looked_at_by_its_new_one(
    client, file_server, monkeypatch, kind
):
    """A picture or a video whose link has expired (410), as its window asks what it says of
    itself: its download's files are listed again, and it's looked at by its new link. One turned
    down by its new link too says nothing: its files aren't listed again, as they just were."""
    data = saved("JPEG", exif=exif()) if kind == "jpg" else video(2)
    listed = []

    def files(when: str) -> list[Item]:
        for name in "ab":
            file_server.given[f"/given/{when}/{name}.{kind}"] = data
        return [
            Item(name, f"{name}.{kind}", url=file_server.url(f"/given/{when}/{name}.{kind}"))
            for name in "ab"
        ]

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        return files("new")

    monkeypatch.setattr(GalleryDl, "list_items", list_items)
    job = seeded(client, "gallerydl", *files("old"))
    for path in ("old/a", "old/b", "new/b"):
        file_server.refused[f"/given/{path}.{kind}"] = 410
    said = client.get(f"/api/jobs/{job}/items/0/about").json()
    assert said == (SAID if kind == "jpg" else {"width": 320, "height": 240})
    assert client.get(f"/api/jobs/{job}/items/1/about").json() == {}
    assert len(listed) == 1


@pytest.mark.integration
def test_a_windows_asking_goes_first(client, file_server):
    """What a window asks for goes before what else of its download's pictures waits: the
    pictures asked for, and what pictures say of themselves, looked at in the background."""
    client.put("/api/settings", json={"previews": {"prefetch": 0, "pictures_at_once": 1}})
    small = saved("PNG", size=(40, 30))
    files = []
    for name in "abcd":
        file_server.given[f"/given/{name}.jpg"] = saved("JPEG", exif=exif())
        file_server.given[f"/given/{name}.png"] = small
        files.append(Item(name, f"{name}.jpg", url=file_server.url(f"/given/{name}.jpg")))
        held = "?hold=1" if name == "a" else ""  # (its server answers once it's let)
        files[-1].thumb = file_server.url(f"/given/{name}.png{held}")
    job = seeded(client, "gallerydl", *files)
    pictures = client.app.state.services.manager.pictures
    got: dict[str, Any] = {}

    def get(what: str) -> threading.Thread:
        ask = threading.Thread(
            target=lambda: got.update({what: client.get(f"/api/jobs/{job}/{what}")})
        )
        ask.start()
        return ask

    def waiting() -> int:
        turns = pictures._turns.get((job, PICTURES))
        return len(turns._waiting) if turns else 0

    asks = [get("items/0/thumb")]  # (its turn held)
    eventually(lambda: asked(file_server, "/given/a.png"))
    asks += [get("items/1/thumb"), get("items/2/thumb")]
    eventually(lambda: waiting() == 5)  # (b's and c's pictures; what a, b and c say of themselves)
    asks.append(get("items/3/about"))
    eventually(lambda: waiting() == 6)
    file_server.held.set()
    for ask in asks:
        ask.join(30)
    assert got["items/3/about"].json() == SAID
    eventually(lambda: all(asked(file_server, f"/given/{name}.jpg") for name in "abc"))
    order = [at.split("?")[0] for _, at, _ in file_server.requests]
    after = order[order.index("/given/a.png") + 1 :]
    assert after[0] == "/given/d.jpg", order  # (then the pictures asked for, then the rest)
    assert after.index("/given/c.png") < after.index("/given/a.jpg"), order


@pytest.mark.integration
def test_downloaded_and_trashed_pictures_say_their_exif(client, settings):
    """Downloaded pictures, pictures inside local archives, and trashed files/folders report
    their dimensions and EXIF through ``/api/about/{path}`` and ``/api/trash/{id}/about``."""
    shot = saved("JPEG", exif=exif())
    album = settings.download_dir / "album"
    album.mkdir(parents=True, exist_ok=True)
    (album / "shot.jpg").write_bytes(shot)
    (album / "notes.txt").write_text("hello")
    pack(settings.download_dir / "trip.zip", {"day1/pic.jpg": shot, "day1/readme.txt": b"hi"})

    assert client.get("/api/about/album/shot.jpg").json() == SAID
    assert client.get("/api/about/album/notes.txt").json() == {}
    assert client.get("/api/about/album/missing.jpg").status_code == 404
    assert client.get("/api/about/trip.zip/day1/pic.jpg").json() == SAID
    assert client.get("/api/about/trip.zip/day1/readme.txt").json() == {}

    trashed_file = client.delete("/api/files/album/shot.jpg").json()
    assert client.get(f"/api/trash/{trashed_file['id']}/about").json() == SAID
    assert client.get(f"/api/trash/{trashed_file['id']}/about?path=nope.jpg").status_code == 404

    (album / "nested.jpg").write_bytes(shot)
    trashed_dir = client.delete("/api/files/album").json()
    assert client.get(f"/api/trash/{trashed_dir['id']}/about?path=nested.jpg").json() == SAID
    assert client.get(f"/api/trash/{trashed_dir['id']}/about?path=notes.txt").json() == {}
    assert client.get(f"/api/trash/{trashed_dir['id']}/about?path=missing.jpg").status_code == 404
