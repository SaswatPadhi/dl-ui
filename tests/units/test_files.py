"""Files on disk: their names, sizes and folders, and those a tool didn't finish."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from dlui import safefs
from dlui.db import Database
from dlui.disk import storage
from dlui.disk.storage import anonymous_volume
from dlui.downloaders import Item, gallerydl
from dlui.downloaders.base import JobState, fit_name
from dlui.queue import partials
from dlui.queue.files import _name
from dlui.store import Job, Store
from tests.units.common import CURL, GDL, MEGA, REG, YT, ctx, flag, marked


def test_a_record_is_read_on_as_it_grows(tmp_path):
    """What a tool's record says of the files it saved: each line read once, when it's whole; all
    of it again once it's another file."""
    c, read = ctx(tmp_path), []

    def entry(line: bytes) -> str | None:
        read.append(line)
        return None if line == b"-" else line.decode()

    assert c.record("done.txt", entry) == ()
    (record := c.job_dir / "done.txt").write_text("a\n-\nb\nhal")
    assert c.record("done.txt", entry) == ("a", "b")
    with record.open("a") as adding:
        adding.write("f\nc\n")
    for _ in range(2):
        assert c.record("done.txt", entry) == ("a", "b", "half", "c")
    assert read == [b"a", b"-", b"b", b"half", b"c"]
    record.unlink()
    record.write_text("z\n")
    assert c.record("done.txt", entry) == ("z",)
    record.unlink()
    assert c.record("done.txt", entry) == ()


def test_a_record_has_names_with_unicodes_line_breaks(tmp_path):
    """A file whose name has one of Unicode's own line breaks is downloaded too, as its tool's
    record says: a line of it ends where the tool ended it."""
    c, name = ctx(tmp_path), "a\u2028b\x85c.jpg"
    (c.job_dir / "done.jsonl").write_text(
        json.dumps({"key": "k", "path": name}, ensure_ascii=False) + "\n"
    )
    assert MEGA.done_keys(c) == {"k"}
    (c.job_dir / "done.txt").write_text(f"{name}\n")
    assert GDL.done_keys(c) == {name}


def test_keys_with_other_line_breaks(tmp_path):
    c = ctx(tmp_path)
    key = "site/u/a\u2028b"  # a name may hold any character but a newline
    GDL.note_gone(JobState(), c, key, "404 Not Found")
    assert GDL.gone_keys(c) == {key: "404 Not Found"}
    (c.job_dir / gallerydl._DONE).write_text(f"{key}\nsite/u/c\n", "utf-8")
    assert GDL.done_keys(c) == {key, "site/u/c"}


def test_a_held_file_is_hidden_beside_where_it_was(tmp_path):
    """A removed download's partial file is held by renaming it beside itself, hidden (never a
    link, nor anything out of the downloads), and put back where it was, never over anything
    there; purged, a link is left alone."""
    root = tmp_path / "downloads"
    (root / "site").mkdir(parents=True)
    part = root / "site" / "a.mp4.part"
    part.write_bytes(b"12345")
    hidden = partials._hide(str(part), root)
    assert hidden and Path(hidden).parent == part.parent and Path(hidden).name.startswith(".")
    assert not part.exists() and Path(hidden).read_bytes() == b"12345"
    back = partials._unhide(hidden, str(part), root)
    assert isinstance(back, tuple) and part.read_bytes() == b"12345"
    assert not Path(hidden).exists() and safefs.as_it_was(part, root, *back)
    assert partials._hide(str(part), root, hidden) == hidden  # (the name it had, as it's free)
    part.write_bytes(b"other")  # something there now: it stays hidden
    assert partials._unhide(hidden, str(part), root) is False and Path(hidden).exists()
    assert not safefs.as_it_was(part, root, *back)
    part.unlink()
    Path(hidden).unlink()
    assert partials._unhide(hidden, str(part), root) is True  # (gone)
    mine = tmp_path / "mine.txt"
    mine.write_text("x")
    link = root / "site" / "link.part"
    link.symlink_to(mine)
    assert partials._hide(str(link), root) is None and partials._hide(str(mine), root) is None
    partials._drop_held(str(link), root)
    assert link.is_symlink() and mine.read_text() == "x"


def test_the_file_a_tool_is_writing_is_found(tmp_path):
    """Each tool's partial file, as far as it has it (the file picker plays it): yt-dlp's as its
    progress says, gallery-dl's <file>.part, megatools' .megatmp.<handle>; none where it isn't
    there (yet, or a file finished: yt-dlp's says the file itself then)."""
    c, state = ctx(tmp_path), JobState()
    part = c.download_dir / "site" / "Channel" / "A video [a].f137.mp4.part"
    part.parent.mkdir(parents=True)
    line = (
        '[dlui] {"status": "downloading", "downloaded_bytes": 10, "total_bytes": 40, '
        f'"tmpfilename": {json.dumps(str(part))}}} {{"id": "a", "original_url": "https://y/a"}}'
    )
    YT.parse_line(marked(line, c), "out", state, c)
    video, other = Item("a", "A video [a].mp4"), Item("b", "B [b].mp4")
    assert YT.partial(c, video, state) is None  # (not there yet)
    part.write_bytes(b"x" * 10)
    assert YT.partial(c, video, state) == str(part) and YT.partial(c, other, state) is None
    done = line.replace('"downloading"', '"finished"').replace(".f137.mp4.part", ".mp4")
    YT.parse_line(marked(done, c), "out", state, c)
    assert YT.partial(c, video, state) == str(part)  # (as it said last, till another starts)
    picture = Item("site/u/1", "1.jpg")
    assert GDL.partial(c, picture, JobState()) is None
    (c.download_dir / "site" / "u").mkdir(parents=True)
    (c.download_dir / "site" / "u" / "1.jpeg.part").write_bytes(b"j")  # (another extension)
    assert GDL.partial(c, picture, JobState()) == str(c.download_dir / "site" / "u" / "1.jpeg.part")
    (c.download_dir / "site" / "u" / "1.jpg.part").write_bytes(b"j")
    assert GDL.partial(c, picture, JobState()) == str(c.download_dir / "site" / "u" / "1.jpg.part")
    mega = Item("H4ndle", "film.mkv", data={"path": "Folder/film.mkv"})
    MEGA = REG.get("megatools")
    assert MEGA.partial(c, mega, JobState()) is None
    (c.download_dir / "mega" / "Folder").mkdir(parents=True)
    (c.download_dir / "mega" / "Folder" / ".megatmp.H4ndle").write_bytes(b"m")
    assert MEGA.partial(c, mega, JobState()) == str(
        c.download_dir / "mega" / "Folder" / ".megatmp.H4ndle"
    )
    assert (
        MEGA.partial(c, Item("x", "x"), JobState()) is None
        and CURL.partial(c, video, state) is None
    )


def test_what_a_tool_left_of_files_it_didnt_finish_is_found(tmp_path):
    """A removed job's leftovers, by the keys of the files they're of: gallery-dl's <file>.part
    (any extension, not another file's), yt-dlp's parts, fragments, .ytdl, formats not merged
    and .temp files (by the videos' ids: never a finished file), megatools' .megatmp.<handle>,
    curl's file unfinished and those it set aside; nothing of what's finished."""
    c = ctx(tmp_path)
    album = c.download_dir / "site" / "u"
    album.mkdir(parents=True)
    for name in ("1.jpg.part", "1.jpg", "1.x.jpg.part", "2.png.part", "3.jpg", "4.jpeg.part"):
        (album / name).write_bytes(b"g")
    pictures = [Item("site/u/1", "1.jpg"), Item("site/u/3", "3.jpg"), Item("site/u/9", "9.jpg")]
    left = GDL.leftovers(c, pictures, {"downloading": ["site/u/4"]})
    assert left == {
        "site/u/1": [str(album / "1.jpg.part")],
        "site/u/4": [str(album / "4.jpeg.part")],
    }

    (tmp_path / "yt").mkdir()
    yt = ctx(tmp_path / "yt", url="https://www.youtube.com/@someone/videos")
    channel = yt.download_dir / "youtube" / "Someone"
    channel.mkdir(parents=True)
    names = [
        "A [a].f137.mp4.part", "A [a].f137.mp4.ytdl", "A [a].f137.mp4.part-Frag3",
        "A [a].f137.mp4.part-Frag4.part", "A [a].f251.webm", "A [a].temp.mp4", "A [a].mp4.part",
        "A [a].en.vtt", "B [b].mp4", "B [b].mp4.part", "C [x] D [c].mp4.part", "E [e].mp4.part",
    ]  # fmt: skip
    for name in names:
        (channel / name).write_bytes(b"y")
    videos = [Item("a", "A [a].mp4"), Item("c", "C"), Item("https://y/f", "F")]
    left = YT.leftovers(yt, videos, {"downloading": ["b", "https://y/b"]})
    assert {key: sorted(os.path.basename(p) for p in paths) for key, paths in left.items()} == {
        "a": sorted(names[:7]),
        "b": ["B [b].mp4.part"],
        "c": ["C [x] D [c].mp4.part"],
    }
    # ... and what goes with a video not finished, as noted: its picture and subtitles
    (channel / "B [b].webp").write_bytes(b"y")
    (yt.kept_dir / "formats").mkdir(parents=True)
    (yt.kept_dir / "formats" / "A [a]").write_text("137+140")
    left = YT.leftovers(yt, videos, {"downloading": ["b", "https://y/b"]})
    assert str(channel / "A [a].en.vtt") in left["a"] and len(left["a"]) == 8
    assert left["b"] == [str(channel / "B [b].mp4.part")]
    (yt.job_dir / "files.tsv").write_text(f"z\thttps://y/z\t{yt.download_dir}/Other/Z [z].mp4\n")
    assert YT.leftovers(yt, videos, {}) == {}  # (where its videos went: elsewhere)

    MEGA = REG.get("megatools")
    film, done = Item("H4ndle", "film.mkv", data={"path": "F/film.mkv"}), Item("Other", "a.mkv")
    (c.download_dir / "mega" / "F").mkdir(parents=True)
    (c.download_dir / "mega" / "F" / ".megatmp.H4ndle").write_bytes(b"m")
    assert MEGA.leftovers(c, [film, done], {}) == {
        "H4ndle": [str(c.download_dir / "mega" / "F" / ".megatmp.H4ndle")]
    }

    iso = c.download_dir / "example.com" / "a.iso"
    iso.parent.mkdir()
    for name in ("a.iso", "a.iso.partial.20261216-011500", "a.iso.partial.x", "b.iso"):
        (iso.parent / name).write_bytes(b"c")
    assert CURL.leftovers(c, [], {"partial": str(iso)}) == {
        c.url: [str(iso), f"{iso}.partial.20261216-011500"]
    }
    assert CURL.leftovers(c, [], {"partial": None, "output": "a.iso"}) == {}  # (saved)


def test_names_fit_file_systems(tmp_path):
    assert fit_name("short.zip") == "short.zip"
    long = "日本語のタイトル" * 20  # 480 bytes
    fitted = fit_name(f"{long}.mp4")
    assert fitted.endswith(".mp4") and len(fitted.encode()) <= 200 and long.startswith(fitted[:-4])
    assert len(fit_name(long).encode()) <= 200  # no extension
    opts = CURL.validate({})
    argv = CURL.build_command(f"https://ex.com/{long}.iso", opts, ctx(tmp_path))
    assert flag(argv, "-o") == fit_name(f"{long}.iso")
    argv = YT.build_command("https://y/v", YT.validate({}), ctx(tmp_path))
    assert flag(argv, "-o").endswith("/%(title).150B [%(id).40B].%(ext)s")  # bytes, not characters


def test_sizes_of_downloaded_files(tmp_path):
    """As big as they are on disk, not as listed."""
    c = ctx(tmp_path)
    (c.download_dir / "v").mkdir(parents=True)
    (c.download_dir / "v" / "a.mp4").write_bytes(b"x" * 1234)
    (c.job_dir / "files.tsv").write_text(f"a\thttps://v/a\t{c.download_dir / 'v' / 'a.mp4'}\n")
    assert YT.sizes(c, [Item("a", "A"), Item("https://v/a", "A"), Item("b", "B")]) == {
        "a": 1234,
        "https://v/a": 1234,
    }
    (c.download_dir / "g").mkdir()
    (c.download_dir / "g" / "1.jpg").write_bytes(b"x" * 10)
    (c.download_dir / "g" / "2.png").write_bytes(b"x" * 20)  # listed as a .jpg
    (c.download_dir / "g" / "3.jpg.part").write_bytes(b"x" * 30)  # not done
    items = [Item(f"g/{n}", f"{n}.jpg", size=99) for n in (1, 2, 3)]
    assert GDL.sizes(c, items) == {"g/1": 10, "g/2": 20}


async def test_looked_up_sizes_leave_downloaded_files_as_on_disk(tmp_path):
    """A lookup that ends after some of its files were downloaded (its job runs meanwhile)
    leaves their sizes as on disk."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    store = Store(db)
    await store.add_job(Job("j", "https://a.b/c", "dummy", "dummy"))
    await store.save_items("j", [Item("a", "a", idx=0), Item("b", "b", idx=1)])
    await store.mark_done("j", {"a"})
    await store.update_items("j", {0: {"size": 1234}})  # as on disk
    await store.update_items("j", {0: {"size": 999}, 1: {"size": 999}}, undone_only=True)
    assert [item.size for item in await store.list_items("j")] == [1234, 999]
    await db.close()


def test_anonymous_volumes_told_apart(tmp_path, monkeypatch):
    """Docker's (or Podman's) anonymous volumes, by their source: 64 hex digits, not a name."""
    hexid = "3f" * 32
    info = tmp_path / "mountinfo"
    monkeypatch.setattr(storage, "MOUNTINFO", info)
    info.write_text(
        "22 1 0:21 / / rw,relatime - overlay overlay rw\n"
        f"40 22 8:1 /var/lib/docker/volumes/{hexid}/_data /downloads rw - ext4 /dev/sda1 rw\n"
        "41 22 8:1 /var/lib/docker/volumes/dlui_config/_data /dlui-test-config rw - ext4 x rw\n"
        "42 22 8:1 /home/me/My\\040Files /dlui-test-media rw - ext4 /dev/sda1 rw\n"
        f"43 42 8:17 /volumes/{hexid}/_data /dlui-test-media/a\\040b rw - ext4 /dev/sdb1 rw\n"
    )
    anonymous = f"/var/lib/docker/volumes/{hexid}/_data"
    assert anonymous_volume(Path("/downloads")) == ("/downloads", anonymous)
    assert anonymous_volume(Path("/downloads/youtube/x")) == ("/downloads", anonymous)
    assert anonymous_volume(Path("/dlui-test-config")) is None  # a named volume
    assert anonymous_volume(Path("/dlui-test-media/c")) is None  # a folder of yours
    deeper = anonymous_volume(Path("/dlui-test-media/a b/c"))  # a mount in a mount
    assert deeper == ("/dlui-test-media/a b", f"/volumes/{hexid}/_data")
    assert anonymous_volume(Path("/dlui-test-elsewhere")) is None  # the container's own
    with info.open("a") as f:  # a folder mounted over it: the last at one place is on top
        f.write("44 22 8:1 /srv/dl /downloads rw - ext4 /dev/sda1 rw\n")
    assert anonymous_volume(Path("/downloads")) is None
    monkeypatch.setattr(storage, "MOUNTINFO", tmp_path / "none")  # not Linux
    assert anonymous_volume(Path("/downloads")) is None


def test_files_found_a_folder_at_a_time(tmp_path, monkeypatch):
    """Downloaded files are found by listing each folder once (a share answers one listing
    faster than thousands of questions), as os.path.isfile would find them."""
    from dlui.downloaders.base import Folders

    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "one.jpg").write_bytes(b"x")
    (tmp_path / "a" / "two.webp").write_bytes(b"x")
    (tmp_path / "a" / "two.webp.part").write_bytes(b"x")
    (tmp_path / "a" / "dir.jpg").mkdir()
    (tmp_path / "a" / "link.jpg").symlink_to(tmp_path / "a" / "one.jpg")
    (tmp_path / "a" / "dangling.jpg").symlink_to(tmp_path / "nowhere")
    listed = []
    real = safefs.listed
    monkeypatch.setattr(safefs, "listed", lambda p, root: listed.append(str(p)) or real(p, root))
    few = Folders([str(tmp_path / "a" / "one.jpg")], tmp_path)  # a few: each asked about alone
    assert few.is_file(str(tmp_path / "a" / "one.jpg")) and not listed
    monkeypatch.setattr(Folders, "LISTED", 1)  # (many)
    names = ["one.jpg", "two.webp", "missing.jpg", "dir.jpg", "link.jpg", "dangling.jpg"]
    folders = Folders([str(tmp_path / d / n) for d in ("a", "gone") for n in names], tmp_path)
    for name, expected in [
        ("one.jpg", True),
        ("two.webp", True),
        ("missing.jpg", False),
        ("dir.jpg", False),
        ("link.jpg", True),
        ("dangling.jpg", False),
    ]:
        path = str(tmp_path / "a" / name)
        assert folders.is_file(path) is expected is os.path.isfile(path), name
    assert folders.is_file(str(tmp_path / "gone" / "x.jpg")) is False  # a folder that's gone
    assert folders.is_file(str(tmp_path / "gone" / "y.jpg")) is False
    assert listed == [str(tmp_path / "a"), str(tmp_path / "gone")]  # each once
    assert sorted(folders.starting(str(tmp_path / "a"), "two.")) == ["two.webp", "two.webp.part"]
    assert folders.starting(str(tmp_path / "gone"), "x") == []

    def refused(path):  # a folder that can be gone into but not listed
        raise PermissionError(path)

    monkeypatch.setattr(os, "scandir", refused)
    one = str(tmp_path / "a" / "one.jpg")
    assert Folders([one], tmp_path).is_file(one)  # asked about alone
    assert Folders([one], tmp_path).starting(str(tmp_path / "a"), "one") == []


@pytest.mark.parametrize("many", [False, True])
def test_files_a_tool_names_are_looked_at_in_the_downloads_alone(tmp_path, monkeypatch, many):
    """A tool names them (and writes the downloads, links too): one out of them, or through a
    link out of them, isn't there, nor how big it is (dl-ui's database, say), whatever it's
    called; one through a link that stays in them is."""
    from dlui.downloaders.base import Folders, size_in

    monkeypatch.setattr(Folders, "LISTED", 1 if many else 64)  # (listed, or asked about alone)
    root, config = tmp_path / "downloads", tmp_path / "config"
    (root / "site").mkdir(parents=True)
    config.mkdir()
    (config / "dlui.db").write_bytes(b"x" * 100)
    (root / "site" / "a.jpg").write_bytes(b"x" * 3)
    (root / "out").symlink_to(config)  # a tool's link to a folder out of them
    (root / "in").symlink_to(root / "site")  # one that stays in them (a user's, say)
    (root / "site" / "db.jpg").symlink_to(config / "dlui.db")
    assert os.path.getsize(root / "out" / "dlui.db") == 100
    assert size_in(root / "out" / "dlui.db", root) is None
    assert size_in("../config/dlui.db", root) is None
    assert size_in(root / "in" / "a.jpg", root) == 3
    names = [root / "out" / "dlui.db", root / "site" / "db.jpg", config / "dlui.db"]
    folders = Folders([str(p) for p in [*names, root / "in" / "a.jpg"]], root)
    assert [p for p in names if folders.is_file(str(p))] == []
    assert folders.is_file(str(root / "in" / "a.jpg"))
    found = gallerydl._on_disk(root, ["out/dlui", "site/a", "in/a"])
    assert found == {"site/a": ("site/a.jpg", 3), "in/a": ("in/a.jpg", 3)}
    c = ctx(tmp_path)
    c.download_dir = root
    (c.job_dir / "files.tsv").write_text(f"x\thttps://y/x\t{config}/T [x].mp4\n")
    (config / "T [x].mp4.part").write_bytes(b"x")  # (not its: out of the downloads)
    assert YT.leftovers(c, [Item("x", "T")], {}) == {}


def test_common_folder_and_job_api_files(tmp_path):
    """A job's download folder is the deepest directory holding all of its files, "" for files
    at the root, or None with none; the API's job has its first few files, from the downloads
    (its folder: GET /jobs/{id}/folder, looked up as it's opened)."""
    from dlui.downloaders.base import common_folder
    from dlui.store import Job

    assert common_folder([]) is None
    assert common_folder(["/outside/a.mp4", "../escape.mp4"]) is None
    assert common_folder(["a.mp4"]) == ""
    assert common_folder(["YouTube/v.mp4"]) == "YouTube"
    assert common_folder(["mega/Pack/CD1/1.mp4", "mega/Pack/CD2/2.mp4"]) == "mega/Pack"
    assert common_folder(["YouTube/a.mp4", "Vimeo/b.mp4"]) == ""

    root = tmp_path / "downloads"
    files = [str(root / f"mega/Pack/CD1/{i}.mp4") for i in range(25)]
    files.append(str(root / "mega/Pack/CD2/26.mp4"))
    job = Job(
        id="j1",
        url="https://mega.nz/folder/x",
        requested_tool="mega",
        tool="mega",
        files=files,
    )
    api_view = job.to_api(root, max_files=20)
    assert api_view["files"] == [f"mega/Pack/CD1/{i}.mp4" for i in range(20)]
    assert "folder" not in api_view
    assert len(job.to_api(root, max_files=None)["files"]) == 26


async def test_job_folder_combines_files_and_located_items(tmp_path):
    """``Files.folder`` unions job.files and done items' cached paths, returning None with none."""
    from dlui.config import Settings
    from dlui.db import Database
    from dlui.downloaders import Registry
    from dlui.events import EventBus
    from dlui.queue import JobManager
    from dlui.store import Job, Store

    downloads = tmp_path / "downloads"
    config = tmp_path / "config"
    downloads.mkdir()
    config.mkdir()
    db = Database(config / "dlui.db")
    await db.connect()
    try:
        store = Store(db)
        mgr = JobManager(
            Settings(download_dir=downloads, config_dir=config, cache_dir=tmp_path / "cache"),
            store,
            Registry([]),
            EventBus(),
        )
        empty = Job(id="j0", url="https://example.com/a", requested_tool="curl", tool="curl")
        await store.add_job(empty)
        assert await mgr.files.folder("j0") is None

        job = Job(
            id="j1",
            url="https://mega.nz/folder/x",
            requested_tool="mega",
            tool="mega",
            files=[str(downloads / "mega/Pack/CD1/1.mp4")],
            listing={"state": "ready", "total": 2, "selected": 2, "done": 2},
        )
        await store.add_job(job)
        await store.save_items(
            "j1",
            [
                Item("k1", "CD1/1.mp4", done=True),
                Item("k2", "CD2/2.mp4", done=True),
            ],
        )
        await store.found_at("j1", {0: "mega/Pack/CD1/1.mp4", 1: "mega/Pack/CD2/2.mp4"})
        assert await mgr.files.folder("j1") == "mega/Pack"
    finally:
        await db.close()


async def test_downloader_folders_open_root_not_nested_subfolders(tmp_path):
    """Opening a download's folder lands on the download's own root (X), never too deep
    inside a nested subfolder (X/Y/Z) when only some files are done or nested in a chain."""
    from dlui.config import Settings
    from dlui.db import Database
    from dlui.downloaders import Registry
    from dlui.downloaders.opendir import OpenDirectory
    from dlui.events import EventBus
    from dlui.queue import JobManager
    from dlui.store import Job, Store

    downloads = tmp_path / "downloads"
    config = tmp_path / "config"
    downloads.mkdir()
    config.mkdir()
    od = OpenDirectory()
    db = Database(config / "dlui.db")
    await db.connect()
    try:
        store = Store(db)
        mgr = JobManager(
            Settings(download_dir=downloads, config_dir=config, cache_dir=tmp_path / "cache"),
            store,
            Registry([MEGA, GDL, od, YT, CURL]),
            EventBus(),
        )

        # 1. MEGA folder X where only X/Y/Z/1.mp4 downloaded (and even as a single nested chain)
        mega_job = Job(
            id="m1",
            url="https://mega.nz/folder/abc#key",
            requested_tool="megatools",
            tool="megatools",
            files=[str(downloads / "mega/X/Y/Z/1.mp4")],
            listing={"state": "ready", "total": 2, "selected": 2, "done": 1},
        )
        await store.add_job(mega_job)
        await store.save_items(
            "m1",
            [
                Item("h1", "Y/Z/1.mp4", done=True, data={"path": "X/Y/Z/1.mp4"}),
                Item("h2", "Y/Z/2.mp4", done=False, data={"path": "X/Y/Z/2.mp4"}),
            ],
        )
        assert await mgr.files.folder("m1") == "mega/X"

        # Single MEGA file lives directly in mega/
        mega_file = Job(
            id="m2",
            url="https://mega.nz/file/abc#key",
            requested_tool="megatools",
            tool="megatools",
            files=[str(downloads / "mega/solo.mp4")],
        )
        await store.add_job(mega_file)
        assert await mgr.files.folder("m2") == "mega"

        # 2. Open directory https://example.org/X/?C=M;O=A with nested X/Y/Z/1.bin downloaded
        od_job = Job(
            id="o1",
            url="https://example.org/X/?C=M;O=A",
            requested_tool="opendir",
            tool="opendir",
            files=[str(downloads / "example.org/X/Y/Z/1.bin")],
            listing={"state": "ready", "total": 2, "selected": 2, "done": 1},
        )
        await store.add_job(od_job)
        await store.save_items(
            "o1",
            [
                Item("u1", "Y/Z/1.bin", done=True, data={"path": "example.org/X/Y/Z/1.bin"}),
                Item("u2", "Y/Z/2.bin", done=False, data={"path": "example.org/X/Y/Z/2.bin"}),
            ],
        )
        assert await mgr.files.folder("o1") == "example.org/X"

        # S3 bucket open directory with ?prefix=X/
        s3_job = Job(
            id="o2",
            url="https://my-bucket.s3.amazonaws.com/?prefix=X/",
            requested_tool="opendir",
            tool="opendir",
            files=[str(downloads / "my-bucket.s3.amazonaws.com/X/Y/Z/1.bin")],
            listing={"state": "ready", "total": 1, "selected": 1, "done": 1},
        )
        await store.add_job(s3_job)
        await store.save_items(
            "o2",
            [
                Item(
                    "s1",
                    "Y/Z/1.bin",
                    done=True,
                    data={"path": "my-bucket.s3.amazonaws.com/X/Y/Z/1.bin"},
                )
            ],
        )
        assert await mgr.files.folder("o2") == "my-bucket.s3.amazonaws.com/X"

        # Redirected open directory derives root from listed item path minus relative name
        redir_job = Job(
            id="o3",
            url="https://example.org/old/",
            requested_tool="opendir",
            tool="opendir",
            files=[str(downloads / "cdn.example.org/new/X/Y/Z/1.bin")],
            listing={"state": "ready", "total": 1, "selected": 1, "done": 1},
        )
        await store.add_job(redir_job)
        await store.save_items(
            "o3",
            [
                Item(
                    "r1",
                    "Y/Z/1.bin",
                    done=True,
                    data={"path": "cdn.example.org/new/X/Y/Z/1.bin"},
                )
            ],
        )
        assert await mgr.files.folder("o3") == "cdn.example.org/new/X"

        # 3. gallery-dl creator with posts in Y/Z (done) and A (not yet done) -> opens creator X
        gdl_job = Job(
            id="g1",
            url="https://example.com/creator",
            requested_tool="gallerydl",
            tool="gallerydl",
            files=[str(downloads / "site/X/Y/Z/1.jpg")],
            listing={"state": "ready", "total": 2, "selected": 2, "done": 1},
        )
        await store.add_job(gdl_job)
        await store.save_items(
            "g1",
            [
                Item("site/X/Y/Z/1", "Y/Z/1.jpg", done=True),
                Item("site/X/A/2", "A/2.jpg", done=False),
            ],
        )
        assert await mgr.files.folder("g1") == "site/X"

        # Single gallery-dl album opens that album folder
        gdl_album = Job(
            id="g2",
            url="https://flickr.com/photos/u/albums/1",
            requested_tool="gallerydl",
            tool="gallerydl",
            files=[str(downloads / "flickr/u/Album/1.jpg")],
            listing={"state": "ready", "total": 2, "selected": 2, "done": 1},
        )
        await store.add_job(gdl_album)
        await store.save_items(
            "g2",
            [
                Item("flickr/u/Album/1", "1.jpg", done=True),
                Item("flickr/u/Album/2", "2.jpg", done=False),
            ],
        )
        assert await mgr.files.folder("g2") == "flickr/u/Album"

        # Unlisted gallery-dl job uses done.txt even when job.files only kept recent subfolder
        gdl_unlisted = Job(
            id="g3",
            url="https://example.com/creator",
            requested_tool="gallerydl",
            tool="gallerydl",
            files=[str(downloads / "site/X/post2/sub/500.jpg")],
        )
        await store.add_job(gdl_unlisted)
        g3dir = config / "jobs" / "g3"
        g3dir.mkdir(parents=True)
        (g3dir / "done.txt").write_text("site/X/post1/1\nsite/X/post2/sub/500\n")
        assert await mgr.files.folder("g3") == "site/X"

        # 4. yt-dlp uses files.tsv past job.files if spanning multiple uploaders
        yt_job = Job(
            id="y1",
            url="https://youtube.com/playlist?list=1",
            requested_tool="ytdlp",
            tool="ytdlp",
            files=[str(downloads / "YouTube/ChannelA/v1 [1].mp4")],
        )
        await store.add_job(yt_job)
        jdir = config / "jobs" / "y1"
        jdir.mkdir(parents=True)
        (jdir / "files.tsv").write_text(
            f"1\thttps://y/1\t{downloads / 'YouTube/ChannelA/v1 [1].mp4'}\n"
            f"2\thttps://y/2\t{downloads / 'YouTube/ChannelB/v2 [2].mp4'}\n"
        )
        assert await mgr.files.folder("y1") == "YouTube"
    finally:
        await db.close()


@pytest.mark.parametrize(
    "named, name", [("a.zip", "a.zip"), ("g/a.zip", "a.zip"), ("AC/", "x"), ("..", "x"), ("", "x")]
)
def test_a_file_being_downloaded_is_to_have_a_files_name(named, name):
    """What it's named may be a title: its last part, if that can be one, else its own for now."""
    assert _name(named, "x") == name
