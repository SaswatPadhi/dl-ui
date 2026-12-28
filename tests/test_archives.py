"""Archives opened from where they are (disk/archives.py, media/unpack.py): what's in each kind of
one, read, shown and played; passwords; volumes; one still downloading; and some made to do harm."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import random
import shutil
import struct
import subprocess
import tarfile
import time
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote

import pytest
from PIL import Image

from dlui.api.common import Cut
from dlui.app import create_app
from dlui.disk import archives
from dlui.disk.archives import Archives, Growing
from dlui.jail import sandbox
from dlui.media import inflate, previews, stored, unpack
from dlui.queue import ends as queue_ends
from tests.conftest import wait_job, wait_until
from tests.support.archives import pack, rar
from tests.support.servers import picture, serve_app, video

pytestmark = pytest.mark.skipif(not shutil.which("7zz"), reason="7-Zip isn't installed")
NOISE = random.Random(5).randbytes(300_000)  # (packed, it's as big)
FILES = {
    "Day 1/a.png": picture("red"),
    "Day 1/deep/notes.txt": b"hello\n" * 500,
    "ü b.bin.txt": b"bye",
    "noise.mp3": NOISE,
    ".hidden": b"h",
}


def made(to: Path, kind: str) -> str:
    """An archive of FILES of a kind, in ``to``: its name (one of its volumes')."""
    if kind == "rar volumes":
        rar(to / "x.rar", FILES, volume=90_000)
        return "x.part2.rar"
    if kind == "7z volumes":
        pack(to / "x.7z", FILES, "-v90k")
        return "x.7z.003"
    if kind in ("rar", "old rar"):
        return rar(to / "x.rar", FILES, old=kind == "old rar").name
    name, *options = kind.split()
    return pack(to / f"x.{name}", FILES, *options).name


@pytest.mark.parametrize(
    "kind",
    [
        *("zip", "zip -mx0", "zip -mm=deflate64", "7z", "7z -mx0", "7z -ms=off", "tar"),
        *("rar", "old rar", "rar volumes", "7z volumes"),
    ],
)
def test_an_archive_is_a_folder(client, settings, kind):
    """What's in it is listed, searched and read as in a folder: a file all at once, from any
    place in it, or its end; not again, as the browser has it. None of it can go."""
    name = made(settings.download_dir, kind)
    listed = client.get(f"/api/files?path={name}").json()
    assert listed["archive"] == {"path": name}
    assert [(e["name"], e["size"], e.get("files")) for e in listed["entries"]] == [
        ("Day 1", len(FILES["Day 1/a.png"]) + 3000, 2),
        ("noise.mp3", len(NOISE), None),
        ("ü b.bin.txt", 3, None),
    ]
    assert listed["counts"] == {"all": 4, "hidden": 1, "partial": 0}
    [note] = client.get(f"/api/files?path={name}&search=NOTES").json()["entries"]
    assert (note["path"], note["name"], note["kind"]) == ("Day 1/deep", "notes.txt", "text")
    for inner, data in FILES.items():
        there = client.get(f"/api/files/{name}/{inner}")
        assert (there.status_code, there.content) == (200, data)
    at = f"/api/files/{name}/noise.mp3"
    for asked, part in (("bytes=150000-250000", NOISE[150_000:250_001]), ("bytes=-9", NOISE[-9:])):
        some = client.get(at, headers={"Range": asked})
        assert (some.status_code, some.content) == (206, part)
    assert client.get(at, headers={"Range": "bytes=300000-"}).status_code == 416
    assert client.get(at, headers={"If-None-Match": some.headers["ETag"]}).status_code == 304
    small = client.get(f"/api/thumbs/{name}/Day 1/a.png")
    assert Image.open(io.BytesIO(small.content)).format == "WEBP"
    assert client.get(f"/api/files/{name}/nope").status_code == 404
    assert client.get(f"/api/files?path={name}/nope").status_code == 404
    assert client.delete(f"/api/files/{name}/noise.mp3").status_code == 404
    gone = client.post("/api/files/delete", json={"paths": [f"{name}/Day 1"]}).json()
    assert not gone["moved"] and client.get(at).content == NOISE


def test_a_file_in_one_is_shown_as_any_other(client, settings):
    """As what its name, or its start, says it is; a page as its text, in a sandbox."""
    files = {"a.html": b"<script>1</script>", "b": b"words", "c": b"\0\1\2", "d.jpg": b"no picture"}
    pack(settings.download_dir / "x.7z", files)
    page = client.get("/api/files/x.7z/a.html")
    assert page.headers["content-type"].startswith("text/plain") and page.headers["x-page"] == "1"
    assert page.headers["content-security-policy"].startswith("sandbox")
    assert client.head("/api/files/x.7z/b").headers["content-type"].startswith("text/plain")
    assert client.get("/api/files/x.7z/c").status_code == 415
    assert client.get("/api/thumbs/x.7z/d.jpg").status_code == 404


def test_a_name_is_only_a_name(client, settings):
    """An archive's, or its files': none stands for others ("*", or as it has a line's end in it),
    and its spaces are its own. One kept once under two names is both."""
    files = {"a?.txt": b"1", "a!.txt": b"2", " c.txt ": b"3", '"d".txt': b"4", "e.mp3": NOISE}
    files['f\r"a!.txt"\r.txt'] = b"5"
    for folder in ("who?", "whom"):
        (settings.download_dir / folder).mkdir()
        (settings.download_dir / folder / "what! x.7z").write_bytes(b"another")
        (settings.download_dir / folder / "what! x set.7z.001").write_bytes(b"another")
    pack(settings.download_dir / "who?/what? *.7z", files, "-spd")
    pack(settings.download_dir / "who?/what? * set.7z", files, "-spd", "-v90k")
    for archive in ("what? *.7z", "what? * set.7z.001"):
        for name, data in files.items():
            at = f"/api/files/{quote('who?/' + archive)}/{quote(name)}"
            assert client.get(at).content == data
    with tarfile.open(settings.download_dir / "x.tar", "w") as packed:
        for name, info in (("a.txt", tarfile.REGTYPE), ("b.txt", tarfile.LNKTYPE)):
            (one := tarfile.TarInfo(name)).type = info
            one.size, one.linkname = (5, "") if name == "a.txt" else (0, "a.txt")
            packed.addfile(one, io.BytesIO(b"twice"))
    assert client.get("/api/files/x.tar/b.txt").content == b"twice"


@pytest.mark.parametrize("options", [[], ["-ps3cret"]])
def test_names_from_before_unicode_open_too(client, settings, options):
    """Each is one of its own, as zips say it is (code page 437), whether its file is read from
    where it is or unpacked by 7-Zip; and one in Unicode is as it's named, whatever's in it."""
    names = {
        b"\x82.txt": "\u00e9.txt",
        b"\x8a.txt": "\u00e8.txt",
        b"\x82/\xe6\x97\xa5.txt": "\u00e9/\u65e5.txt",
        "\uef85\U0001f600.txt".encode(): "\uef85\U0001f600.txt",
    }
    stands = {str(n).ljust(len(raw), "-"): raw for n, raw in enumerate(names)}
    files = {stand: raw * 9 for stand, raw in stands.items()}
    packed = pack(settings.download_dir / "x.zip", files, *options).read_bytes()
    for stand, raw in stands.items():
        packed = packed.replace(stand.encode(), raw)
    (settings.download_dir / "x.zip").write_bytes(packed)
    if options:
        client.post("/api/files/unlock", json={"path": "x.zip", "password": "s3cret"})
    listed = client.get("/api/files?path=x.zip").json()["entries"]
    assert {entry["name"] for entry in listed} == {name.split("/")[0] for name in names.values()}
    for raw, name in names.items():
        assert client.get(f"/api/files/x.zip/{quote(name)}").content == raw * 9


@pytest.mark.parametrize("kind", ["zip", "rar volumes", "old rar volumes", "7z -mx0", "7z"])
def test_a_video_in_one_has_a_picture_and_clips(client, settings, kind):
    """Its clips where any part of it is had at once: not where all before it is to be unpacked
    first (a 7z that packs it)."""
    files = {"a.txt": b"a" * 5000, "clip.mp4": video(20, index_last=True)}
    if "rar" in kind:
        old = kind.startswith("old")
        name = rar(settings.download_dir / "x.rar", files, volume=100_000, old=old).name
    else:
        name = pack(settings.download_dir / f"x.{kind.split()[0]}", files, *kind.split()[1:]).name
    assert client.get(f"/api/thumbs/{name}/clip.mp4").status_code == 200
    clip = client.get(f"/api/clips/3/{name}/clip.mp4")
    assert clip.status_code == (404 if kind == "7z" else 200)
    [entry] = [e for e in client.get(f"/api/files?path={name}").json()["entries"] if "clips" in e]
    assert (entry["duration"], entry["clips"]) == (20.0, [] if kind == "7z" else [3])


def test_pictures_packed_as_one_come_in_one_go(client, settings, monkeypatch):
    """Those of a 7z's block, each packed on from the one before: unpacked once for all of them,
    not from its start for each."""
    files = {f"{n:02}.jpg": picture(color) for n, color in enumerate(("red", "blue", "green") * 6)}
    pack(settings.download_dir / "x.7z", files, "-ms=on")
    flows, flow = [], unpack.Unpacking.flow

    async def counted(self, *args, **kwargs):
        flows.append(args[1])
        return await flow(self, *args, **kwargs)

    monkeypatch.setattr(unpack.Unpacking, "flow", counted)
    for name, data in files.items():
        assert client.get(f"/api/thumbs/x.7z/{name}").status_code == 200
        assert client.get(f"/api/files/x.7z/{name}").content == data
    assert len(flows) == 2  # (one for the small ones, one for those looked at)


# --- passwords ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name, options", [("x.zip", ["-mem=AES256"]), ("x.7z", ["-mhe=on"])])
def test_a_password_opens_a_locked_one(client, settings, monkeypatch, name, options):
    """A zip's files are locked, or a 7z's names too: nothing's told of it till its password's
    given, the right one. That goes to 7-Zip on no command line, and nothing of it stays on the
    disk."""
    pack(settings.download_dir / name, FILES | {"b.mp4": video(3)}, "-ps3cret", *options)
    said, spawn = [], sandbox.spawn

    async def listened(argv, jail, **kwargs):
        said.extend(argv)
        return await spawn(argv, jail, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", listened)

    def unlock(password: str) -> int:
        body = {"path": name, "password": password}
        return client.post("/api/files/unlock", json=body).status_code

    before = client.get(f"/api/files?path={name}").json()
    assert (before["archive"], before["entries"]) == ({"path": name, "locked": True}, [])
    assert client.get(f"/api/files/{name}/noise.mp3").status_code == 403
    assert client.get(f"/api/files?path={name}/Day 1").status_code == 404
    assert (unlock("wrong"), unlock("s3cret")) == (403, 204)
    assert len(client.get(f"/api/files?path={name}").json()["entries"]) == 4
    for inner, data in FILES.items():
        assert client.get(f"/api/files/{name}/{inner}").content == data
    for shown in ("Day 1/a.png", "b.mp4"):
        small = client.get(f"/api/thumbs/{name}/{shown}")
        assert Image.open(io.BytesIO(small.content)).format == "WEBP"
    assert not [*(settings.previews_dir / "files").glob("*")]
    assert said and not any("s3cret" in str(arg) for arg in said)


def test_another_archive_in_its_place_asks_for_its_own_password(client, settings):
    """A password is an archive's as it was given for it: another by that name has its own, and
    the one before's is forgotten."""
    at = settings.download_dir / "x.zip"
    each = ("one", True), ("one", False), ("two", True), ("one", True)
    for n, (password, locked) in enumerate(each):
        at.unlink(missing_ok=True)
        pack(at, {"a.txt": b"a" * n}, f"-p{password}")
        assert ("locked" in client.get("/api/files?path=x.zip").json()["archive"]) == locked
        client.post("/api/files/unlock", json={"path": "x.zip", "password": "one"})


# --- volumes --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, beside, names, missing",
    [
        ("a.part2.rar", "a.part1.rar b.part1.rar", "a.part1.rar a.part2.rar", None),
        ("a.part03.rar", "a.part01.rar", "a.part01.rar a.part03.rar", "a.part02.rar"),
        ("a.r00", "a.rar a.r02", "a.rar a.r00 a.r02", "a.r01"),
        ("a.rar", "a.r00 a.R01", "a.rar a.r00 a.R01", None),
        ("a.zip", "a.z01 a.z03", "a.z01 a.z03 a.zip", "a.z02"),
        ("a.7z.002", "a.7z.001 a.7z", "a.7z.001 a.7z.002", None),
        ("a.zip", "a.zip.001 b.z01", "a.zip", None),
    ],
)
def test_volumes_are_found_by_their_names(name, beside, names, missing):
    found = unpack.volumes(name, [name, *beside.split()])
    assert (found.names, found.missing) == (names.split(), missing)


@pytest.mark.parametrize("gone", [2, 4])
def test_a_missing_volume_is_named(client, settings, gone):
    """One between others, or the last: what's in those before it is there all the same (a RAR's);
    a 7z is nothing without it."""
    rar(settings.download_dir / "r.rar", {"a.txt": b"a" * 900, "b.bin": NOISE}, volume=90_000)
    pack(settings.download_dir / "s.7z", {"b.bin": NOISE}, "-mx0", "-v90k")
    (settings.download_dir / f"r.part{gone}.rar").unlink()
    (settings.download_dir / f"s.7z.{gone:03}").unlink()
    listed = client.get("/api/files?path=r.part1.rar").json()
    assert listed["archive"]["missing"] == f"r.part{gone}.rar"
    assert client.get("/api/files/r.part1.rar/a.txt").content == b"a" * 900
    split = client.get("/api/files?path=s.7z.001").json()["archive"]
    assert split["error"] == f"s.7z.{gone:03} is missing"


def test_a_volume_the_downloads_dont_show_is_missing(client, settings, tmp_path):
    """A link to somewhere else, or into the trash: it isn't read. One to another file of the
    downloads is."""
    base = settings.download_dir
    rar(base / "r.rar", {"b.mp3": NOISE}, volume=90_000)
    data = (part := base / "r.part2.rar").read_bytes()
    missing = {"error": "r.part2.rar is missing"}
    for folder, about in ((tmp_path / "away", missing), (base / ".trash", missing), (base, {})):
        folder.mkdir(exist_ok=True)
        (folder / "x").write_bytes(data)
        part.unlink()
        part.symlink_to(folder / "x")
        listed = client.get("/api/files?path=r.part1.rar").json()
        assert listed["archive"] == {"path": "r.part1.rar"} | about
        assert client.get("/api/files/r.part1.rar/b.mp3").status_code == (404 if about else 200)
    assert client.get("/api/files/r.part1.rar/b.mp3").content == NOISE


# --- one still downloading ------------------------------------------------------------------------


@pytest.mark.integration
def test_a_downloading_zip_opens_as_far_as_its_there(client, settings, file_server, monkeypatch):
    """Its list comes from its end, fetched ahead: a file that's there opens, one that isn't yet
    says so; once it's whole, all of it is there, in the same place, by its name, and what was
    there is what it was (a browser that has a part of it goes on)."""
    monkeypatch.setattr(queue_ends, "AFTER", 0)
    monkeypatch.setattr(archives, "_ASKED", 0)
    with zipfile.ZipFile(out := io.BytesIO(), "w") as whole:
        for n in range(4):
            whole.writestr(f"{n}.txt", os.urandom(100_000).hex())
    file_server.given["/given/x.zip"] = out.getvalue()
    url = file_server.url("/given/x.zip?pause=450000")
    job = client.post("/api/jobs", json={"url": url, "tool": "curl"}).json()[0]["id"]
    wait_until(lambda: [*(settings.previews_dir / job).glob("ends/*")])
    wait_until(lambda: client.get(f"/api/jobs/{job}/items").json())
    assert client.get(f"/api/jobs/{job}/items").json()[0]["archive"] is True
    path = client.get(f"/api/jobs/{job}/items/0/path").json()["path"]
    there = client.get(f"/api/files?path={path}").json()["entries"]
    assert [entry.get("later", False) for entry in there] == [False, False, True, True]
    had = client.get(f"/api/files/{path}/1.txt")
    assert len(had.content) == 200_000
    assert client.get(f"/api/files/{path}/3.txt").status_code == 409
    file_server.held.set()
    assert wait_job(client, job)["status"] == "completed"
    assert client.get(f"/api/jobs/{job}/items/0/path").json()["path"] == path
    assert not any("later" in e for e in client.get(f"/api/files?path={path}").json()["entries"])
    assert len(client.get(f"/api/files/{path}/3.txt").content) == 200_000
    same = {"If-None-Match": had.headers["ETag"]}
    assert client.get(f"/api/files/{path}/1.txt", headers=same).status_code == 304


async def test_one_still_downloading_goes_by_the_name_its_to_have(tmp_path):
    """Whatever its tool calls it meanwhile (megatools' ".megatmp.x"): the same place, before and
    after."""
    now = {"g/x.zip": Growing("g/.megatmp.x", None)}

    async def growing():
        return now

    (tmp_path / "g").mkdir()
    pack(tmp_path / "g/x.zip", FILES).rename(tmp_path / "g/.megatmp.x")
    opened = Archives(tmp_path, tmp_path, growing)
    try:
        before = await opened.listing("g/x.zip")
        (tmp_path / "g/.megatmp.x").rename(tmp_path / "g/x.zip")
        now.clear()
        opened._asked = 0
        assert before and before == await opened.listing("g/x.zip")
        assert await opened.listing("g/y.zip") is None
    finally:
        await opened.stop()


async def test_a_password_given_as_it_downloads_is_its_own_alone(tmp_path):
    """It's still open once it's whole; another that takes its place later asks for its own."""
    at, now = tmp_path / "x.zip", {"x.zip": Growing("x.zip", None)}

    async def growing():
        return now

    async def about() -> dict:
        opened._asked = 0
        return (await opened.listing("x.zip") or {})["archive"]

    pack(at, {"a.txt": b"a"}, "-pone")
    opened = Archives(tmp_path, tmp_path, growing)
    try:
        assert await about() == {"path": "x.zip", "locked": True}
        assert await opened.unlock("x.zip", "one")
        now.clear()
        assert await about() == {"path": "x.zip"}
        at.unlink()
        pack(at, {"a.txt": b"another"}, "-ptwo")
        assert await about() == {"path": "x.zip", "locked": True}
    finally:
        await opened.stop()


# --- made to do harm ------------------------------------------------------------------------------


def zipped(files: dict[str, tuple[bytes, int]]) -> bytes:
    """A zip that says what it likes: each file as it's packed (deflated), and how big it says it
    is."""
    data, listed = b"", b""
    for name, (packed, size) in files.items():
        sizes = 0, len(packed), size, len(name), 0
        head = struct.pack("<HHHHHIIIHH", 20, 0, 8, 0, 0x5C21, *sizes)
        listed += b"PK\1\2" + bytes([20, 0]) + head + bytes(10) + struct.pack("<I", len(data))
        listed += name.encode()
        data += b"PK\3\4" + head + name.encode() + packed
    end = struct.pack("<HHHHIIH", 0, 0, len(files), len(files), len(listed), len(data), 0)
    return data + listed + b"PK\5\6" + end


def zeros(size: int) -> bytes:
    """So many zeros, deflated: a thousandth of that."""
    deflate = zlib.compressobj(9, zlib.DEFLATED, -15)
    whole = b"".join(deflate.compress(bytes(1 << 20)) for _ in range(size >> 20))
    return whole + deflate.flush()


def test_its_names_lead_nowhere_outside_it(client, settings):
    """However they're written, they're looked up in what it lists alone; its links aren't."""
    (settings.download_dir.parent / "secret.txt").write_text("secret")
    odd = ["../secret.txt", "/etc/passwd", "a/../../up.txt", "C:\\win.ini", "same", "same/in.txt"]
    odd += ["d/" * 101 + "deep.txt", "n" * 1025, "twice.txt", "twice.txt", "-rf", "@x", "*?.txt"]
    with zipfile.ZipFile(settings.download_dir / "x.zip", "w") as packed:
        for n, name in enumerate(odd):
            packed.writestr(zipfile.ZipInfo(name), str(n))
        link = zipfile.ZipInfo("link.txt")
        link.create_system, link.external_attr = 3, 0o120777 << 16
        packed.writestr(link, "../secret.txt")

    def read(name: str) -> str:
        there = client.get(f"/api/files/x.zip/{name}")
        return there.text if there.status_code == 200 else str(there.status_code)

    named = [e["name"] for e in client.get("/api/files?path=x.zip").json()["entries"]]
    files = ["*?.txt", "-rf", "@x", "same", "secret.txt", "twice.txt"]
    assert named == ["a", "C:", "etc", "same", *files]
    where = ["secret.txt", "etc/passwd", "a/up.txt", "C:/win.ini", "same", "same/in.txt"]
    assert [read(name) for name in where] == list("012345")
    assert [read(name) for name in ("twice.txt", "-rf", "@x", "*%3F.txt")] == [
        "8",
        "10",
        "11",
        "12",
    ]
    assert [read(name) for name in ("../secret.txt", "%2e%2e/secret.txt", "link.txt")] == [
        "404"
    ] * 3


@pytest.mark.parametrize("last", [b"", b"\x17\x06", b"\x17\x06\x81", b"\x17\x06\xff" + bytes(7)])
def test_a_7zs_last_header_cut_short_says_nothing(last):
    data = b"7z\xbc\xaf\x27\x1c" + bytes(26) + last
    assert stored.seven(lambda at, size: data[at : at + size], [0]) is False


def test_what_it_says_of_a_files_size_is_all_thats_read(client, settings):
    """One that says it's smaller than it is ends there; one that says it's bigger is cut short,
    not made up."""
    said = {"less.txt": (zeros(64 << 20), 1000), "more.txt": (zeros(1 << 20), 1 << 30)}
    (settings.download_dir / "x.zip").write_bytes(zipped(said))
    assert client.get("/api/files/x.zip/less.txt").content == bytes(1000)
    with pytest.raises(Cut):
        client.get("/api/files/x.zip/more.txt")


def test_a_bomb_does_no_more_than_its_asked(settings, registry):
    """A small zip whose picture and film are of gigabytes of zeros: nothing's made of them by
    itself; and one jumped into, far, no longer goes on once what asked for it leaves."""
    packed = zeros(2 << 30)
    said = {name: (packed, 2 << 30) for name in ("a.jpg", "b.mp4", "c.txt")}
    settings.ensure_dirs()
    (settings.download_dir / "x.zip").write_bytes(zipped(said))
    app = create_app(settings, registry)
    with serve_app(app) as port:
        unpacking = app.state.services.archives.unpacking

        def ask(path: str) -> str:
            url = f"http://127.0.0.1:{port}/api{path}"
            return asyncio.run(_curl("-w", "%{http_code}", "-o", os.devnull, url))[-3:]

        assert ask("/files?path=x.zip") == "200"
        for made_of_it in ("/thumbs/x.zip/a.jpg", "/thumbs/x.zip/b.mp4", "/clips/1/x.zip/b.mp4"):
            assert ask(made_of_it) == "404"
            assert not unpacking.kept
        end = ["-r", f"{(2 << 30) - 9}-", f"http://127.0.0.1:{port}/api/files/x.zip/c.txt"]
        with subprocess.Popen(["curl", "-s", "-o", os.devnull, *end]) as asking:
            try:
                wait_until(lambda: unpacking.kept and unpacking.kept[0].far)  # (on its way there)
            finally:
                asking.kill()
        [inflater] = unpacking.kept
        wait_until(lambda: inflater.unused)
        far = inflater.far
        time.sleep(0.3)
        assert far == inflater.far < (2 << 30) - unpack._STEP  # (it never got there)


async def _curl(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec("curl", "-s", *args, stdout=asyncio.subprocess.PIPE)
    return (await proc.communicate())[0].decode()


def asks_for(archive: Path, dictionary: int) -> None:
    """A 7z changed to ask for a dictionary of a size (as LZMA2 has it: 32, 256 MB; 40, 4 GB)."""
    data = bytearray(archive.read_bytes())
    at, size = struct.unpack("<QQ", data[12:28])
    data[data.index(b"\x21\x21\x01", 32 + at) + 3] = dictionary
    data[28:32] = struct.pack("<I", zlib.crc32(data[32 + at : 32 + at + size]))
    data[8:12] = struct.pack("<I", zlib.crc32(data[12:32]))
    archive.write_bytes(data)


def test_one_that_takes_too_much_memory_isnt_unpacked(client, settings, monkeypatch):
    """A 7z asks for as much as its dictionary is, whatever's in it: each file that's unpacked may
    have that, and no more; one that asks for more than dl-ui gives says so."""
    for name, dictionary in (("a.7z", 12), ("b.7z", 32), ("c.7z", 40)):
        pack(settings.download_dir / name, {"x.txt": b"abc" * 9000}, "-m0=lzma2", "-mhc=off")
        asks_for(settings.download_dir / name, dictionary)
    limits, spawn = [], sandbox.spawn

    async def limited(argv, jail, memory=None, **kwargs):
        if memory is not None:  # (else a tool's asked its version, as dl-ui starts)
            limits.append(memory)
        return await spawn(argv, jail, memory=memory, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", limited)
    assert client.get("/api/files/a.7z/x.txt").content == b"abc" * 9000
    assert client.get("/api/files/b.7z/x.txt").content == b"abc" * 9000
    assert limits[1::2] == [128 << 20, (256 + 64) << 20]  # (after each one's list)
    refused = client.get("/api/files/c.7z/x.txt")
    assert refused.status_code == 413
    assert refused.json()["detail"] == "This file takes 4.1 GB of memory to unpack"


def test_so_many_files_and_folders_are_listed(client, settings, monkeypatch):
    """Of one with more, the first; a file's folders count too (one may have a hundred)."""
    monkeypatch.setattr(unpack, "MOST_LISTED", 50)
    pack(settings.download_dir / "files.zip", {f"{n:02}.txt": b"" for n in range(60)})
    pack(settings.download_dir / "deep.zip", {f"{n}/" + "d/" * 9 + "x": b"" for n in range(20)})
    files = client.get("/api/files?path=files.zip").json()
    assert (len(files["entries"]), files["archive"]["more"]) == (50, 50)
    folders = client.get("/api/files?path=deep.zip").json()
    assert (len(folders["entries"]), folders["archive"]["more"]) == (6, 50)


def test_a_broken_one_says_so_and_no_more(client, settings):
    """Cut short, or changed at random: listed as far as it goes, or it can't be opened; never a
    failure of dl-ui's, nor a wait."""
    whole = [
        pack(settings.download_dir / "x.zip", FILES).read_bytes(),
        pack(settings.download_dir / "x.7z", FILES).read_bytes(),
        rar(settings.download_dir / "x.rar", FILES).read_bytes(),
        rar(settings.download_dir / "x.rar", FILES, old=True).read_bytes(),
    ]
    rng, seen = random.Random(1), set()
    for n in range(60):
        data = bytearray(whole[n % 4])
        if n % 3:
            for _ in range(8):
                at = rng.choice([rng.randrange(200), len(data) - 1 - rng.randrange(200)])
                data[at] = rng.randrange(256)
        else:
            del data[rng.randrange(len(data)) :]
        name = f"{n}.{('zip', '7z', 'rar', 'rar')[n % 4]}"
        (settings.download_dir / name).write_bytes(data)
        listed = client.get(f"/api/files?path={name}")
        assert listed.status_code == 200
        seen.add("error" in listed.json()["archive"])
        for entry in listed.json()["entries"]:
            with contextlib.suppress(Cut):
                there = client.get(f"/api/files/{name}/{entry['name']}").status_code
                assert there in (200, 404, 413, 415, 422)
    assert seen == {True, False}


def test_one_that_takes_forever_to_list_isnt_waited_for(client, settings, monkeypatch):
    pack(settings.download_dir / "x.7z", FILES)
    monkeypatch.setattr(unpack, "_LISTING", 0)
    listed = client.get("/api/files?path=x.7z").json()["archive"]
    assert listed["error"] == "This archive takes too long to list"


async def test_what_unpacks_for_ffmpeg_stops_as_it_goes_away():
    """A file's to be unpacked up to what FFmpeg asks for, which may take a while: not on and on
    once it's stopped."""
    stopped = asyncio.Event()

    class Slow:
        size, quick = 2, False

        async def read(self, start, stop):
            try:
                yield b"x"
                await asyncio.sleep(60)
            finally:
                stopped.set()

    relay = previews.Relay()
    await relay.start()
    async with relay.giving(Slow()) as url:
        reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
        writer.write(f"GET /{url.rpartition('/')[2]} HTTP/1.1\r\n\r\n".encode())
        await reader.readuntil(b"\r\n\r\nx")
        writer.close()
        await asyncio.wait_for(stopped.wait(), 5)
    relay.stop()


async def test_what_unpacks_shares_so_much_memory(tmp_path, monkeypatch):
    """One there's none left for has that of one nothing reads now (not of one that has ended: it
    has none to give), or waits till there's one."""
    monkeypatch.setattr(unpack, "_MEMORY", 3 * unpack._LEAST)
    path = pack(tmp_path / "x.7z", {f"{n}.bin": NOISE * 8 for n in range(6)}, "-ms=off", "-mx1")
    info = path.stat()
    files = unpack.Files(tmp_path, (path,), path, (info.st_size,), (info.st_mtime_ns,))
    unpacking = unpack.Unpacking()
    monkeypatch.setattr(unpack, "_LISTS", unpack._LEAST)
    some = (await unpacking.listed(files)).files

    async def begun(n: int):
        source = await unpacking.source(files, some[n])
        reading = source.read(0, source.size)
        await anext(reading)
        return reading

    try:
        ended = await begun(0)
        [flow] = unpacking.kept
        while flow.size - flow.at > 1 << 19:  # (the rest's in its pipe)
            await anext(ended)
        await ended.aclose()
        await asyncio.wait_for(flow.proc.wait(), 5)
        first, second, third = [await begun(n) for n in (1, 2, 3)]
        await second.aclose()
        fourth = await asyncio.wait_for(begun(4), 5)
        waiting = asyncio.ensure_future(begun(5))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await third.aclose()
        await asyncio.wait_for(waiting, 5)
        assert await anext(first) and await anext(fourth)
    finally:
        await unpacking.stop()
    assert unpacking.taken == 0


def test_inflating_keeps_so_many_places(tmp_path, monkeypatch):
    """What it goes on from, the nearest, is one of so many, twice as far apart each time there
    are more; and it reads right from any."""
    monkeypatch.setattr(inflate, "STEP", 1 << 16)
    monkeypatch.setattr(inflate, "PLACES", 8)
    data = b"".join(random.Random(n).randbytes(1 << 15) for n in range(100))
    deflate = zlib.compressobj(1, zlib.DEFLATED, -15)
    packed = deflate.compress(data) + deflate.flush()
    (tmp_path / "x").write_bytes(b"before" + packed)
    file = inflate.Inflate([str(tmp_path / "x")], [6 + len(packed)], 6, len(packed), len(data))
    read, raw = [], file.raw
    monkeypatch.setattr(file, "raw", lambda size: read.append(len(more := raw(size))) or more)
    for at in (len(data) - 5000, 10, 1_500_000, 3_000_000, 700_000):
        read.clear()
        assert file.piece(at, 5000) == data[at : at + 5000]
        assert sum(read) < 1_500_000 or at == len(data) - 5000  # (all of it, the first time)
    assert 4 <= len(file.places) <= 8


def test_a_list_says_what_a_file_takes():
    """As 7-Zip writes how it's packed: its dictionary's size, or the power of 2 that is."""
    for method, mb, plain in (
        ("LZMA2:26", 128, False),
        ("LZMA:768m", 832, False),
        ("v6:m3:1G", 1088, False),
        ("PPMD:o16:mem29", 576, False),
        ("Copy 7zAES:19", 128, False),
        ("v6:m0:128K", 128, True),
        ("m0:17", 128, True),
        ("Copy", 128, True),
    ):
        one = unpack.Inner("a", 1, 1, None, None, method, False, False, False, None, 0, None, 0)
        assert (one.needs, one.plain) == (mb << 20, plain)
