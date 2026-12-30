"""Archives not downloaded, looked into from their file pickers (queue/inside.py, media/lists.py):
their lists read from their start and end alone, fetched from their site (a zip's, a 7z's, a RAR 5's
headers and their quick open copies, of each volume); any volume tapped, the same archive; kept;
and why one can't be opened."""

from __future__ import annotations

import asyncio
import io
import random
import shutil
import struct
import tarfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dlui.downloaders import Item
from dlui.downloaders.gallerydl import GalleryDl
from dlui.media import ends, lists, unpack
from dlui.media.unpack import Files
from dlui.queue.inside import HEAD
from dlui.store import Job
from tests.conftest import wait_until
from tests.support.archives import _Rar5, pack, rar, spanned
from tests.support.servers import FAKE_HOST, Socks5Proxy
from tests.test_about import SAID, exif, saved

SEVEN = pytest.mark.skipif(not shutil.which("7zz"), reason="7-Zip isn't installed")
RANDOM = random.Random(7)
FILES = {
    "Day 1/a.jpg": RANDOM.randbytes(150_000),
    "Day 1/deep/notes.txt": b"hello\n" * 500,
    "ü b.txt": b"bye",
    "big.bin": RANDOM.randbytes(300_000),
}
SMALL = {f"small/{n:02}.txt": RANDOM.randbytes(2_000) for n in range(40)}  # (40 x 2 KB)


def listed_by_7zip(path: Path) -> list[tuple[str, int, bool, str | None]]:
    """What 7-Zip lists of an archive on the disk, as the download folder has it."""
    files = Files(path.parent, (path,), path, (path.stat().st_size,), (0,))
    listing = asyncio.run(unpack.Unpacking().listed(files))
    return sorted((one.path, one.size, one.folder, one.modified) for one in listing.files)


def said(listing: unpack.Listing) -> list[tuple[str, int, bool, str | None]]:
    return sorted((one.path, one.size, one.folder, one.modified) for one in listing.files)


def zip64(data: bytes) -> bytes:
    """A zip made a Zip64 (as one with a file of 4 GB or more, or more than 65,535 of them): each
    file's sizes and place in its entry's extra field, its list's end in a record of Zip64's."""
    end = data.rfind(b"PK\x05\x06")
    count, size, at = struct.unpack_from("<HII", data, end + 10)
    entries, listed = b"", at
    while at < listed + size:
        named, extra, said = struct.unpack_from("<HHH", data, at + 28)
        packed, whole = struct.unpack_from("<II", data, at + 20)
        offset = struct.unpack_from("<I", data, at + 42)[0]
        entry = bytearray(data[at : at + 46 + named + extra + said])
        struct.pack_into("<IIH", entry, 20, 0xFFFFFFFF, 0xFFFFFFFF, named)
        struct.pack_into("<HH", entry, 28, named, extra + 28)
        struct.pack_into("<I", entry, 42, 0xFFFFFFFF)
        more = struct.pack("<HHQQQ", 1, 24, whole, packed, offset)
        entries += bytes(entry[: 46 + named + extra]) + more + bytes(entry[46 + named + extra :])
        at += 46 + named + extra + said
    record = struct.pack("<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count,
                         len(entries), listed)  # fmt: skip
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, listed + len(entries), 1)
    ending = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF,
                         0xFFFFFFFF, 0)  # fmt: skip
    return data[:listed] + entries + record + locator + ending


def zip_end(data: bytes) -> unpack.Listing:
    """A zip's list, from its end alone, fetched as it's fetched: its last bytes, then the rest of
    its list, where those say."""
    start = max(0, len(data) - 22 - 0xFFFF)
    part = ends.then("zip", lambda at, size: b"", data[start:], start, len(data))
    start = part.start if part and part.start is not None else start
    return lists.zip_list(data[start:], start, len(data))


def volume(data: bytes, head: int = HEAD) -> lists.Volume:
    """What's fetched of a RAR's volume: its start, its end, and its quick open block."""
    tail = max(0, len(data) - 22 - 0xFFFF)
    first = ends.first(lambda at, size: data[at : at + size])
    quick = first[1].start if first else None
    pieces = [(tail, data[tail:])]
    if quick is not None and quick < tail:
        pieces.append((quick, data[quick:tail]))
    return lists.Volume(data[:head], len(data), tuple(pieces), quick)


# --- a zip's list -------------------------------------------------------------------------------


@SEVEN
@pytest.mark.parametrize("kind", ["7-Zip's", "Zip64", "Info-ZIP's volumes"])
def test_a_zips_list_from_its_end_is_as_7zip_lists_it(tmp_path, kind):
    """A zip's list, read from its end alone, is as 7-Zip lists the whole zip: its files' paths
    (one not in UTF-8 as zips say), sizes, folders and dates; a Zip64's too; and that of a zip in
    volumes (".z01" to ".zip"), from its last alone."""
    if kind == "7-Zip's":
        path = pack(tmp_path / "x.zip", FILES)
    elif kind == "Zip64":
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as made:
            made.writestr(zipfile.ZipInfo("dir/", (2026, 7, 1, 9, 14, 0)), b"")
            made.writestr(zipfile.ZipInfo("dir/big.bin", (2026, 7, 1, 9, 15, 0)), b"\0" * 1000)
            made.writestr(zipfile.ZipInfo("cafX.txt", (2026, 7, 2, 0, 0, 2)), b"x")
        path = tmp_path / "x.zip"  # (its name not in UTF-8, nor said to be: code page 437's)
        path.write_bytes(zip64(out.getvalue()).replace(b"cafX.txt", b"caf\x82.txt"))
    else:
        files = FILES | {"Day 1/": b""}
        path = spanned(tmp_path / "x.zip", files, 100_000)
        assert (tmp_path / "x.z03").exists()
    data = path.read_bytes()
    found = zip_end(data)
    assert said(found) == listed_by_7zip(path)
    assert not found.cut and not found.more


def test_a_zips_list_past_its_end_as_fetched_is_fetched_too():
    """A zip's list bigger than its last 64 KB: its end says where it begins, before that; read
    from there, it's all there. (Its comment says it ends earlier, in its own words: not taken
    for it.)"""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as made:
        for n in range(2_000):
            made.writestr(f"a folder with a long name/file number {n:05}.txt", b"")
        made.comment = b"PK\x05\x06" + bytes(18) + b" (not where it ends)"
    data = out.getvalue()
    start = len(data) - 22 - 0xFFFF
    part = ends.then("zip", lambda at, size: b"", data[start:], start, len(data))
    assert part is not None and part.start < start
    listing = lists.zip_list(data[part.start :], part.start, len(data))
    assert len(listing.files) == 2_000 and not listing.cut
    with pytest.raises(lists.Damaged):  # (not all of it there)
        lists.zip_list(data[start:], start, len(data))


# --- a RAR 5's ----------------------------------------------------------------------------------


def test_a_rars_list_is_its_start_and_its_quick_open_copies(tmp_path):
    """A RAR 5's list: the headers in its start, then those its quick open block copies. Of one
    whose block copies them all, all of it; of one whose block copies its big files' alone
    (WinRAR's, at first), those in its start and its big files, and it says not all are there."""
    files = SMALL | FILES
    every = rar(tmp_path / "every.rar", files, quick=0).read_bytes()
    listing, more = lists.rar_list([volume(every, head=8_000)])
    assert sorted(one.path for one in listing.files) == sorted(files)
    assert not listing.cut and not more
    found = {one.path: one for one in listing.files}
    assert (
        found["big.bin"].size == 300_000
        and found["ü b.txt"].modified == "2026-01-01T00:00:00+00:00"
    )
    big = rar(tmp_path / "big.rar", files, quick=100_000).read_bytes()
    listing, _ = lists.rar_list([volume(big, head=8_000)])
    named = {one.path for one in listing.files}
    assert {"Day 1/a.jpg", "big.bin"} <= named < set(files)
    assert "small/00.txt" in named and "small/39.txt" not in named  # (its start's, not after)
    assert listing.cut
    alone = rar(tmp_path / "alone.rar", files).read_bytes()  # (none: its start alone)
    listing, _ = lists.rar_list([volume(alone, head=8_000)])
    assert 0 < len(listing.files) < len(files) and listing.cut


@pytest.mark.integration
def test_a_rars_quick_open_block_before_its_end_is_fetched_too(client, file_server, tmp_path):
    """A RAR of many files, whose quick open block begins before its end, as fetched first: that's
    fetched too, where its locator says; all of its files are listed."""
    files = {f"many/{n:04}.txt": b"x" * 10 for n in range(1_500)}
    path = rar(tmp_path / "many.rar", files, quick=0)
    job = seeded(client, served(file_server, path))
    assert len(inside(client, job, 0, "many")["entries"]) == 1_500
    parts = asked(file_server)
    assert len(parts) == 3 and parts[2].startswith("bytes=") and not parts[2].startswith("bytes=0-")
    opened = client.app.state.services.manager.insides._open
    assert not any(one.cut for one in opened.values())


def test_a_rar_in_volumes_is_listed_once_of_all_of_them(tmp_path):
    """A RAR 5 in volumes: each one's start, its end and its quick open block; a file in several
    of them listed once, all of it; a missing last volume said, as its last one's end says."""
    files = SMALL | FILES
    rar(tmp_path / "v.rar", files, volume=120_000, quick=0)
    parts = sorted(tmp_path.glob("v.part*.rar"), key=lambda p: int(p.stem.rpartition("t")[2]))
    assert len(parts) >= 4
    volumes = [volume(part.read_bytes(), head=4_000) for part in parts]
    listing, more = lists.rar_list(volumes)
    assert sorted(one.path for one in listing.files) == sorted(files)
    assert {one.path: one.size for one in listing.files}["big.bin"] == 300_000
    assert sum(one.packed for one in listing.files) == sum(len(data) for data in files.values())
    assert not listing.cut and not more
    listing, more = lists.rar_list(volumes[:-1])
    assert more


def test_a_rar_whose_headers_are_encrypted_has_a_password():
    """A RAR 5 whose headers are encrypted (its first, after its mark): its list has a password."""
    head = b"Rar!\x1a\x07\x01\x00" + _Rar5(False)._head(4, 0, b"\x00\x00" + bytes(16))
    with pytest.raises(lists.Locked):
        lists.rar_list([lists.Volume(head + bytes(100), len(head) + 100)])


@pytest.mark.parametrize("seed", range(4))
def test_a_broken_list_says_so_and_reads_nothing_past_it(tmp_path, seed):
    """Any zip or RAR cut short, or with bytes changed: its list reads what it can, or says it's
    damaged; nothing else."""
    rnd = random.Random(seed)
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as made:
        for name, data in (SMALL | FILES).items():
            made.writestr(name, data[:500])
    whole = {"zip": zipped.getvalue(), "rar": rar(tmp_path / "x.rar", SMALL, quick=0).read_bytes()}
    for _ in range(400):
        kind = rnd.choice(["zip", "rar"])
        data = bytearray(whole[kind])
        for _ in range(rnd.randint(1, 8)):
            data[rnd.randrange(len(data))] = rnd.randrange(256)
        data = bytes(data[: rnd.randint(len(data) // 2, len(data))])
        try:
            if kind == "zip":
                zip_end(data)
            else:
                lists.rar_list([volume(data, head=rnd.choice([64, 4_000, HEAD]))])
        except (ValueError, lists.Locked, ends.Later):  # (Damaged, ends' own)
            pass


# --- fetched, through the API -------------------------------------------------------------------


def seeded(client, *items: Item, tool: str = "opendir", job_id: str = "inside0", **more) -> str:
    """A paused download (an open directory's), its files listed (``items``), none downloaded."""
    store = client.app.state.services.manager.store
    more |= {"status": "paused", "title": "given"}
    job = Job(job_id, "http://127.0.0.1/given/", tool, tool, **more)
    job.listing = {"state": "ready", "looked_up": True}
    client.portal.call(store.add_job, job)
    client.portal.call(store.save_items, job.id, list(items))
    return job.id


def served(file_server, path: Path, name: str | None = None, sized: bool = True) -> Item:
    """An archive's file, served at /given/, as its listing has it."""
    name = name or path.name
    file_server.given[f"/given/{name}"] = data = path.read_bytes()
    url = file_server.url(f"/given/{name}")
    return Item(name, name, size=len(data) if sized else None, url=url)


def asked(file_server, name: str | None = None) -> list[str]:
    """The parts of the files (of one) asked for, in turn."""
    return [
        h.get("Range", "all")
        for _, at, h in file_server.requests
        if name is None or at.split("?")[0] == f"/given/{name}"
    ]


def inside(client, job: str, idx: int, path: str = "", search: str = "") -> dict:
    answer = client.get(
        f"/api/jobs/{job}/items/{idx}/inside", params={"path": path, "search": search}
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


def names(answer: dict) -> list[str]:
    return sorted(entry["name"] for entry in answer["entries"])


def why(client, job: str, idx: int) -> str:
    answer = client.get(f"/api/jobs/{job}/items/{idx}/inside")
    assert answer.status_code == 422, answer.text
    return answer.json()["detail"]


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["zip", "7z", "7z -mhc=off", "rar"])
def test_an_archive_not_downloaded_is_looked_into(client, settings, file_server, tmp_path, kind):
    """An archive not downloaded, tapped: its folders and files, as listed from its start and its
    end, fetched at once, then from where those say (a 7z's header, packed or not; a RAR's quick
    open copies); searched; and kept: asked again, nothing's fetched."""
    name, *options = kind.split()
    files = SMALL | FILES
    if name == "rar":
        path = rar(tmp_path / "x.rar", files, quick=0)
    else:
        path = pack(tmp_path / f"x.{name}", files, *options) if shutil.which("7zz") else None
    if path is None:
        pytest.skip("7-Zip isn't installed")
    job = seeded(client, served(file_server, path), Item("other", "other.txt"))
    top = inside(client, job, 0)
    assert names(top) == ["Day 1", "big.bin", "small", "ü b.txt"]
    assert top["archive"] == {"name": f"x.{name}"} and top["path"] == ""
    folder = next(entry for entry in top["entries"] if entry["name"] == "Day 1")
    assert folder["folder"] and folder["files"] == 2 and folder["size"] == 150_000 + 3_000
    assert names(inside(client, job, 0, "Day 1")) == ["a.jpg", "deep"]
    found = inside(client, job, 0, search="notes")["entries"]
    assert [(entry["name"], entry["path"]) for entry in found] == [("notes.txt", "Day 1/deep")]
    parts = asked(file_server)
    assert parts and all(part.startswith("bytes=") for part in parts) and len(parts) <= 4
    assert inside(client, job, 0) == top
    assert asked(file_server) == parts  # (kept)
    client.app.state.services.manager.insides._open.clear()  # (as after a restart: on the disk)
    assert inside(client, job, 0) == top and asked(file_server) == parts
    assert client.get(f"/api/jobs/{job}/items/0/inside", params={"path": "no"}).status_code == 404


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["7z volumes", "zip volumes", "rar volumes"])
def test_any_volume_tapped_is_the_same_archive(client, file_server, tmp_path, kind):
    """An archive in volumes, whichever of them is tapped: the same archive, by its first's name; a
    7z's in parts of one file read as one; a zip's (".z01" to ".zip"), its last one's list; a RAR's,
    each one's start and end."""
    files = SMALL | FILES
    if kind == "7z volumes":
        if not shutil.which("7zz"):
            pytest.skip("7-Zip isn't installed")
        pack(tmp_path / "x.7z", files, "-v100k")
        first = "x.7z.001"
    elif kind == "zip volumes":
        spanned(tmp_path / "x.zip", files, 100_000)
        first = "x.zip"
    else:
        rar(tmp_path / "x.rar", files, volume=100_000, quick=0)
        first = "x.part1.rar"
    parts = sorted(tmp_path.glob("x.*"))
    assert len(parts) > 3
    job = seeded(client, *(served(file_server, part) for part in parts))
    answers = [inside(client, job, n) for n in range(len(parts))]
    assert all(answer == answers[0] for answer in answers)
    assert names(answers[0]) == ["Day 1", "big.bin", "small", "ü b.txt"]
    assert answers[0]["archive"] == {"name": first}
    if kind == "zip volumes":  # (its list in its last alone)
        assert all(not asked(file_server, part.name) for part in parts[:-1])


@pytest.mark.integration
@pytest.mark.parametrize("what", ["inside", "about"])
def test_what_comes_as_its_profile_goes_to_another_proxy(client, file_server, what):
    """An archive's list, or what a picture says of itself: no more of it comes the old way. The
    list is fetched anew, for who asked for it; the picture's looked at as it's asked for again."""
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as made:
        made.writestr("a.txt", b"hello")
    data = zipped.getvalue() if what == "inside" else saved("JPEG", exif=exif())
    file_server.given["/given/x"] = data
    url = file_server.url("/given/x?hold=1", host=FAKE_HOST)
    item = Item("x", "x.zip" if what == "inside" else "x.jpg", size=len(data), url=url)
    with Socks5Proxy() as old, Socks5Proxy() as new:
        body = {"name": "Away", "url": old.url()}
        away = client.post("/api/proxies", json=body).json()["id"]
        job = seeded(client, item, tool="gallerydl", proxy_id=away)
        got = []

        def ask() -> None:
            got.append(client.get(f"/api/jobs/{job}/items/0/{what}"))

        asking = threading.Thread(target=ask)
        asking.start()
        wait_until(lambda: old.connections)
        moved = client.put(f"/api/proxies/{away}", json=body | {"url": new.url()})
        assert moved.status_code == 200, moved.text
        file_server.held.set()
        asking.join(30)
        if what == "about":
            ask()
        assert got[-1].status_code == 200 and new.connections
        said = got[-1].json()
        assert names(said) == ["a.txt"] if what == "inside" else said == SAID


@pytest.mark.integration
def test_an_archive_whose_link_expired_opens_by_its_new_one(client, file_server, monkeypatch):
    """Archives whose links have expired (410): their job's files are listed again, once for all
    those that wait for it, and they open by their new links. One turned down by its new link too
    says so: its files aren't listed again, as they just were."""
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as made:
        made.writestr("a.txt", b"hello")
    listed = []

    def files(when: str) -> list[Item]:
        for name in ("x.zip", "y.zip", "z.zip"):
            file_server.given[f"/given/{when}/{name}"] = zipped.getvalue()
        return [
            Item(name, name, url=file_server.url(f"/given/{when}/{name}"))
            for name in ("x.zip", "y.zip", "z.zip")
        ]

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        await asyncio.sleep(0.5)
        return files("new")

    monkeypatch.setattr(GalleryDl, "list_items", list_items)
    job = seeded(client, *files("old"), tool="gallerydl")
    for path in ("old/x.zip", "old/y.zip", "old/z.zip", "new/z.zip"):
        file_server.refused[f"/given/{path}"] = 410
    with ThreadPoolExecutor() as asking:
        answers = list(asking.map(lambda n: inside(client, job, n), (0, 1)))
    assert [names(answer) for answer in answers] == [["a.txt"], ["a.txt"]]
    assert why(client, job, 2).startswith("could not fetch the file list: ")
    assert len(listed) == 1


@pytest.mark.integration
def test_an_archive_that_cant_be_opened_says_why(client, settings, file_server, tmp_path):
    """One that can't be opened says why: a tar has no list of its files (nothing fetched to tell),
    nor has a RAR 4; a volume not listed is missing; the sizes of parts of one file aren't known;
    its server sends all of a file; its list is bigger than File ends' Max."""
    tarred = io.BytesIO()
    with tarfile.open(fileobj=tarred, mode="w") as made:
        made.addfile(tarfile.TarInfo("a.txt"), io.BytesIO(b""))
    (tmp_path / "t.tar").write_bytes(tarred.getvalue())
    (tmp_path / "t.zip").write_bytes(tarred.getvalue())  # (a tar called a zip)
    rar(tmp_path / "old.rar", FILES, old=True)
    rar(tmp_path / "v.rar", FILES, volume=100_000)
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as made:
        for n in range(30_000):
            made.writestr(f"file {n:05}.txt", b"")
    (tmp_path / "many.zip").write_bytes(zipped.getvalue())
    named = ("t.tar", "t.zip", "old.rar", "many.zip", "v.part1.rar", "v.part3.rar")
    split = tmp_path / "p.7z.001"
    split.write_bytes(b"7z")
    items = [served(file_server, tmp_path / name) for name in named]
    items += [served(file_server, split, sized=False), served(file_server, split, "p.7z.002")]
    job = seeded(client, *items)
    assert why(client, job, 0) == "tar archives have no file list"
    assert not asked(file_server, "t.tar")
    assert why(client, job, 1) == "tar archives have no file list"
    assert why(client, job, 2) == "RAR 4 archives have no file list"
    assert why(client, job, 4) == why(client, job, 5) == "v.part2.rar is missing"
    assert why(client, job, 6) == why(client, job, 7) == "part sizes are not known yet"
    client.put("/api/settings", json={"previews": {"ends_most": 1}})
    assert why(client, job, 3) == "file list exceeds 1 MB (Settings: File ends, Max.)"
    client.put("/api/settings", json={"previews": {"ends_most": 5}})
    assert len(inside(client, job, 3)["entries"]) == 30_000
    file_server.given["/given/whole.zip"] = (tmp_path / "many.zip").read_bytes()
    whole = Item("whole", "whole.zip", url=file_server.url("/given/whole.zip?noranges=1"))
    other = seeded(client, whole, tool="gallerydl", job_id="inside1")  # (its link as it is)
    assert why(client, other, 0) == "the server does not support partial downloads"
