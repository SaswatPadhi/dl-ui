"""The Downloads window's server side: each folder's size, searching through folders, pictures
and clips of downloaded files by their paths, and moving many to the trash (and back) at once."""

import asyncio
import contextlib
import errno
import os
import threading
import time
from types import SimpleNamespace

import pytest

from dlui import safefs
from dlui.api.common import Opened
from dlui.disk import browse, peeks, trash_fs
from dlui.media import previews
from tests.support.servers import picture, video


def wait_for(check, timeout=10.0):
    end = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)
    return found


def listing(client, path="", **params):
    answer = client.get("/api/files", params={"path": path, **params})
    assert answer.status_code == 200, answer.text
    return answer.json()


def folders(client, path=""):
    return {e["name"]: e for e in listing(client, path)["entries"] if e.get("folder")}


def test_a_folders_size_is_all_that_is_in_it(client, settings):
    """Each folder is listed with its size and number of files, all the way down: neither hidden
    files nor anything through a link counted. Counted again once something's moved to the
    trash (and every few seconds)."""
    root = settings.download_dir
    deep = root / "site" / "a" / "b"
    deep.mkdir(parents=True)
    (root / "site" / "one.bin").write_bytes(b"x" * 100)
    (root / "site" / "a" / "two.bin").write_bytes(b"x" * 20)
    (deep / "three.bin").write_bytes(b"x" * 3)
    (deep / ".hidden").write_bytes(b"x" * 1000)
    (root / "site" / "link").symlink_to(root / "site" / "a")  # (not counted twice)
    (root / "other").mkdir()
    counted = wait_for(lambda: (f := folders(client)) and f["site"]["size"] is not None and f)
    assert (counted["site"]["size"], counted["site"]["files"]) == (123, 3)
    assert (counted["other"]["size"], counted["other"]["files"]) == (0, 0)
    inner = folders(client, "site/a")
    assert (inner["b"]["size"], inner["b"]["files"]) == (3, 1)

    assert client.delete("/api/files/site/a/two.bin").status_code == 200
    wait_for(lambda: folders(client)["site"]["size"] == 103)


def test_totals_are_walked_once_at_a_time_and_kept_a_while(tmp_path, monkeypatch):
    """The walk runs in the background: asked for again meanwhile, the last totals come back
    at once (none at first), and no second walk starts until they're stale."""
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "x").write_bytes(b"12345")
    walks = []
    real = browse.totals
    monkeypatch.setattr(browse, "totals", lambda base, *_: walks.append(base) or real(base))

    async def run():
        totals = browse.Totals(tmp_path, tmp_path / "cache")
        assert totals.get() == {}  # (the first walk under way)
        assert totals.get() == {}
        await totals._walk
        assert totals.get()["f"][:2] == (5, 1)
        assert totals.get()["f"].saved is not None
        assert len(walks) == 1  # fresh: not walked again
        totals.changed()
        totals.get()
        await totals._walk
        assert len(walks) == 2
        await totals.stop()

    asyncio.run(run())


def test_searching_looks_through_every_folder_below(client, settings, monkeypatch):
    """A search finds names holding the text, whatever its case, in the folder and every folder
    in it (folders too), the nearest first, each with the folder it's in; never in hidden ones,
    nor through links; at most so many, saying there were more."""
    root = settings.download_dir
    (root / "site" / "Lunar Module" / "inside").mkdir(parents=True)
    (root / "site" / "EVA").mkdir()
    (root / "site" / "lunar map.png").write_bytes(b"1")
    (root / "site" / "EVA" / "Lunar panorama.jpg").write_bytes(b"12")
    (root / "site" / "Lunar Module" / "inside" / "lunar seat.jpg").write_bytes(b"123")
    (root / "site" / "EVA" / "flag.jpg").write_bytes(b"x")
    (root / ".dl-ui").mkdir(exist_ok=True)
    (root / ".dl-ui" / "lunar.txt").write_text("hidden")
    (root / "site" / "EVA" / "lunar link").symlink_to(root / "site" / "Lunar Module")

    found = listing(client, "site", search=" LUNAR ")
    assert found["search"] == "LUNAR" and found["more"] is False
    assert [(e["path"], e["name"]) for e in found["entries"]] == [
        ("", "lunar map.png"),
        ("", "Lunar Module"),
        ("EVA", "Lunar panorama.jpg"),
        ("Lunar Module/inside", "lunar seat.jpg"),
    ]  # (not "lunar link", a link: nor what's through it again)
    by_name = {e["name"]: e for e in found["entries"]}
    assert by_name["Lunar Module"]["folder"] is True
    assert (
        by_name["Lunar panorama.jpg"]["size"] == 2 and by_name["lunar map.png"]["kind"] == "image"
    )
    assert [e["name"] for e in listing(client, "site/EVA", search="lunar")["entries"]] == [
        "Lunar panorama.jpg"
    ]  # (from there down alone)

    monkeypatch.setattr(browse, "SEARCHED", 2)
    cut = listing(client, "site", search="lunar")
    assert len(cut["entries"]) == 2 and cut["more"] is True
    assert client.get("/api/files", params={"path": "nowhere", "search": "x"}).status_code == 404
    assert client.get("/api/files", params={"path": "site", "search": "x" * 201}).status_code == 422


def test_a_downloaded_files_picture_and_clips_by_its_path(client, settings):
    """A picture's or a video's picture, and a video's clips, are made from the file as they're
    first asked for, by its path; listings name them (a name that changes with the file), and
    say a video's length and which clips are cut once they're known."""
    root = settings.download_dir
    (root / "site").mkdir()
    (root / "site" / "photo.png").write_bytes(picture("red"))
    (root / "site" / "clip.mp4").write_bytes(video(20))
    (root / "site" / "notes.txt").write_text("not a picture")
    (root / "site" / "broken.jpg").write_bytes(b"not really")

    entries = {e["name"]: e for e in listing(client, "site")["entries"]}
    assert entries["notes.txt"].keys().isdisjoint({"thumb", "preview"})
    photo, clip = entries["photo.png"], entries["clip.mp4"]
    assert photo["thumb"] and "preview" not in photo
    assert clip["thumb"] and clip["preview"] and clip["clips"] == [] and clip["duration"] is None

    shot = client.get(f"/api/thumbs/site/photo.png?v={photo['thumb']}")
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/webp"
    frame = client.get("/api/thumbs/site/clip.mp4")
    assert frame.status_code == 200 and frame.headers["content-type"] == "image/webp"
    first = client.get("/api/clips/0/site/clip.mp4")
    assert first.status_code == 200 and first.headers["content-type"] == "video/mp4"
    again = {e["name"]: e for e in listing(client, "site")["entries"]}["clip.mp4"]
    assert again["clips"] == [0] and 19 < again["duration"] < 21

    assert client.get("/api/thumbs/site/notes.txt").status_code == 404
    assert client.get("/api/thumbs/site/broken.jpg").status_code == 404  # (none to be made)
    gone = {e["name"]: e for e in listing(client, "site")["entries"]}["broken.jpg"]
    assert gone["thumb"] is None  # (not asked for again)
    assert client.get("/api/thumbs/site/nothing.png").status_code == 404
    assert client.get("/api/thumbs/.dl-ui/x.png").status_code == 404
    assert client.get("/api/clips/0/site/photo.png").status_code == 404
    assert client.get("/api/clips/99/site/clip.mp4").status_code == 422

    (root / "site" / "photo.png").write_bytes(picture("blue", (640, 480)))
    changed = {e["name"]: e for e in listing(client, "site")["entries"]}["photo.png"]
    assert changed["thumb"] != photo["thumb"]  # (a new picture for the file as it is now)

    # Clips cut otherwise in Settings: none of the old ones; each cut anew, as many as it says
    assert client.put("/api/settings", json={"previews": {"clip_count": 2}}).status_code == 200
    two = {e["name"]: e for e in listing(client, "site")["entries"]}["clip.mp4"]
    assert (two["thumb"], two["clips"]) == (again["thumb"], []) and two["preview"] != again[
        "preview"
    ]
    assert client.get("/api/clips/2/site/clip.mp4").status_code == 422
    assert client.get("/api/clips/1/site/clip.mp4").status_code == 200
    assert {e["name"]: e for e in listing(client, "site")["entries"]}["clip.mp4"]["clips"] == [1]


def test_a_listing_asked_for_again_as_it_was_is_answered_so(client, settings):
    """A folder's listing is tagged: asked for with that tag, it answers 304, with nothing more,
    while the folder is as it was; once something in it changes, the listing, tagged anew."""
    (settings.download_dir / "site").mkdir()
    (settings.download_dir / "site" / "a.bin").write_bytes(b"x" * 10)
    first = client.get("/api/files", params={"path": "site"})
    tag = first.headers["etag"]
    again = client.get("/api/files", params={"path": "site"}, headers={"If-None-Match": tag})
    assert (again.status_code, again.content, again.headers["etag"]) == (304, b"", tag)
    weak = client.get("/api/files", params={"path": "site"}, headers={"If-None-Match": f"W/{tag}"})
    assert weak.status_code == 304  # (as a reverse proxy that compresses it says it)
    other = client.get("/api/files", params={"path": ""}, headers={"If-None-Match": tag})
    assert other.status_code == 200  # (another folder's)
    (settings.download_dir / "site" / "a.bin").write_bytes(b"x" * 20)
    changed = client.get("/api/files", params={"path": "site"}, headers={"If-None-Match": tag})
    assert changed.status_code == 200 and changed.headers["etag"] != tag
    assert changed.json()["entries"][0]["size"] == 20


def test_the_trash_looks_for_where_jobs_files_are_at_most_every_minute(client, monkeypatch):
    """Ahead of a deletion, where the jobs' files are is looked for as the window lists its folder:
    at most every minute (each look loads every job), not as it's listed every second."""
    trash = client.app.state.services.trash
    looks = []
    real = trash._warm

    async def warm():
        looks.append(time.monotonic())
        await real()

    monkeypatch.setattr(trash, "_warm", warm)
    for _ in range(5):
        listing(client)
        time.sleep(0.05)
    assert len(looks) == 1
    monkeypatch.setattr(trash, "_warmed", -1e9)  # (a minute on)
    listing(client)
    wait_for(lambda: len(looks) == 2)


def test_jobs_pictures_and_clips_ahead_of_time_wait_as_the_windows_are_made(tmp_path):
    """The download folder's pictures and clips are made as the window shows them: meanwhile, the
    jobs' pictures and clips ahead of time wait (JobManager.viewing)."""
    (tmp_path / "photo.png").write_bytes(picture("red"))
    seen = []

    @contextlib.contextmanager
    def viewing():
        seen.append("began")
        yield
        seen.append("ended")

    (cache := tmp_path / "cache").mkdir()
    made = peeks.Peeks(tmp_path, tmp_path, cache, viewing)
    assert asyncio.run(made.picture("photo.png"))
    assert seen == ["began", "ended"]
    assert asyncio.run(made.picture("photo.png")) and len(seen) == 2  # (made already: no wait)


def test_a_preview_that_took_too_long_is_made_next_time(client, settings, monkeypatch):
    """FFmpeg, at the lowest priority, may have no CPU to spare in time as downloads run: a
    video's length, picture or clip isn't made then, nor taken to be none (as one that FFmpeg
    can't read is): it's made as it's asked for next."""
    root = settings.download_dir
    (root / "site").mkdir()
    (root / "site" / "clip.mp4").write_bytes(video(20))
    # (None could, in no time: in a moment, one may, through before it's waited for, the loop held
    # up as it started)
    monkeypatch.setattr(previews, "_TIMEOUT_HERE", 0)
    assert client.get("/api/thumbs/site/clip.mp4").status_code == 404
    assert client.get("/api/clips/0/site/clip.mp4").status_code == 503  # (for now: asked again)
    clip = {e["name"]: e for e in listing(client, "site")["entries"]}["clip.mp4"]
    assert clip["thumb"] and clip["duration"] is None and clip["clips"] == []  # (not none)
    kept = settings.cache_dir / "files"
    assert not list(kept.glob("*.none")) and not list(kept.glob("*.len"))
    monkeypatch.setattr(previews, "_TIMEOUT_HERE", 600)
    assert client.get("/api/thumbs/site/clip.mp4").status_code == 200
    assert client.get("/api/clips/0/site/clip.mp4").status_code == 200
    again = {e["name"]: e for e in listing(client, "site")["entries"]}["clip.mp4"]
    assert again["clips"] == [0] and 19 < again["duration"] < 21
    assert list(kept.glob("*.len"))  # (kept there once known: none was, above)


def test_no_listing_waits_for_the_lengths_kept_to_be_read(client, settings, monkeypatch):
    """What was found of files before dl-ui last started is kept: the first listing tells by its
    names which clips are cut and what has no picture. How long videos are is a small file each,
    thousands of them: read after that, however slow the disk is."""
    site = settings.download_dir / "site"
    site.mkdir()
    keys = {}
    for name in ("clip.mp4", "broken.jpg"):
        (site / name).write_bytes(b"x")
        keys[name] = peeks.key_of(f"site/{name}", 1, browse.stamp((site / name).stat()))
    kept = settings.cache_dir / peeks.FILES
    kept.mkdir(parents=True)
    (kept / f"{keys['clip.mp4']}.len").write_text("20.0")
    (kept / f"{previews.clips_id(keys['clip.mp4'])}-0.mp4").write_bytes(b"x")
    (kept / f"{keys['broken.jpg']}.none").touch()

    read, spun = safefs.read, threading.Event()

    def slow(path, *args, **kwargs):
        if path.suffix == ".len":
            spun.wait(5)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(safefs, "read", slow)
    entries = {e["name"]: e for e in listing(client, "site")["entries"]}
    assert (entries["clip.mp4"]["clips"], entries["clip.mp4"]["duration"]) == ([0], None)
    assert entries["broken.jpg"]["thumb"] is None
    spun.set()
    wait_for(lambda: listing(client, "site")["entries"][1]["duration"] == 20)


def test_the_downloads_files_are_sent_as_they_are(client, settings):
    """The downloads' files (a PDF), their pictures and clips go as they are, a MiB at a time:
    compressing them would take CPU from downloading for little (most are compressed already).
    dl-ui's own answers (a listing) and its page are compressed still."""
    root = settings.download_dir
    (root / "site").mkdir()
    (root / "site" / "paper.pdf").write_bytes(b"%PDF-1.4 " + b"x" * 300_000)  # (compressible)
    for n in range(40):
        (root / "site" / f"page {n:02}.txt").write_text("text")
    gzip = {"Accept-Encoding": "gzip"}
    sent = client.get("/api/files/site/paper.pdf", headers=gzip)
    assert sent.status_code == 200 and "content-encoding" not in sent.headers
    assert len(sent.content) == 300_009
    assert (
        client.get("/api/files", params={"path": "site"}, headers=gzip).headers["content-encoding"]
        == "gzip"
    )
    assert client.get("/js/files.js", headers=gzip).headers["content-encoding"] == "gzip"
    part = client.get("/api/files/site/paper.pdf", headers={**gzip, "Range": "bytes=9-12"})
    assert part.status_code == 206 and part.content == b"xxxx"
    assert Opened.chunk_size == 1 << 20


def test_the_files_pictures_and_clips_outlive_the_jobs_cleanup(client, settings):
    """Kept beside each job's own folder, they're no job's: not taken for a gone job's leftovers."""
    kept = settings.cache_dir / peeks.FILES
    kept.mkdir(parents=True)
    (kept / "0123.webp").write_bytes(b"x")
    client.portal.call(client.app.state.services.manager._remove_orphans)
    assert (kept / "0123.webp").exists()


def test_many_moved_to_the_trash_and_back_at_once(client, settings):
    """Files and folders go to the trash in one request (each that can't, said why), and come
    back, or are purged, in one too."""
    root = settings.download_dir
    (root / "site" / "album").mkdir(parents=True)
    (root / "site" / "album" / "1.jpg").write_bytes(b"1")
    (root / "site" / "2.jpg").write_bytes(b"22")
    (root / "site" / "3.jpg").write_bytes(b"333")

    sent = {"paths": ["site/album", "site/2.jpg", "site/3.jpg", "site/missing.jpg", "site/2.jpg"]}
    moved = client.post("/api/files/delete", json=sent).json()
    assert [e["name"] for e in moved["moved"]] == ["album", "2.jpg", "3.jpg"]
    assert [(f["path"], f["status"]) for f in moved["failed"]] == [("site/missing.jpg", 404)]
    assert not (root / "site" / "2.jpg").exists()

    ids = [e["id"] for e in moved["moved"]]
    back = client.post("/api/trash/restore", json={"ids": [ids[0], ids[1], "0" * 12]}).json()
    assert [r["path"] for r in back["restored"]] == ["site/album", "site/2.jpg"]
    assert [(f["id"], f["status"]) for f in back["failed"]] == [("0" * 12, 404)]
    assert (root / "site" / "album" / "1.jpg").exists() and (root / "site" / "2.jpg").exists()

    purged = client.post("/api/trash/purge", json={"ids": [ids[2], ids[0]]}).json()
    assert purged["purged"] == 1 and [f["id"] for f in purged["failed"]] == [ids[0]]
    assert client.get("/api/trash").json()["entries"] == []
    assert client.post("/api/files/delete", json={"paths": []}).status_code == 422
    assert client.post("/api/trash/purge", json={"ids": ["nope"]}).status_code == 422


@pytest.mark.parametrize("name", ["a", "a/b"])
def test_totals_name_the_folders_as_listings_do(tmp_path, name):
    (tmp_path / name).mkdir(parents=True)
    (tmp_path / name / "f").write_bytes(b"xy")
    found = browse.totals(tmp_path)
    assert found[name][:2] == (2, 1) and found[""][:2] == (2, 1)
    assert found[name].saved == found[""].saved and found[name].saved is not None


def test_the_walk_finds_the_files_looked_for_as_listings_say(tmp_path):
    """The walk that counts what the folders hold finds the files looked for (by their names)
    too: each as listings have it, its size and when it last changed. Not a hidden one (those
    apart), nor what the tools are still writing, nor anything through a link (links to files
    apart, as what they're to is)."""
    base = tmp_path.resolve()
    (base / "g" / "h").mkdir(parents=True)
    (base / "g" / "a.jpg").write_bytes(b"x" * 3)
    (base / "g" / ".b.jpg").write_bytes(b"x" * 2)
    (base / "g" / ".c.jpg.part").write_bytes(b"x")
    (base / "g" / "h" / "Done [abc].mp4").write_bytes(b"x" * 5)
    (base / "g" / "h" / "Next [def].mp4.part").write_bytes(b"x")
    (base / "g" / "h" / "Next [def].f137.mp4").write_bytes(b"x")  # (a stream, not merged yet)
    (base / "g" / "h" / "Solo.f137.mp4").write_bytes(b"x" * 7)  # (one alone: finished, so)
    (base / "g" / "notes.txt").write_bytes(b"x")
    (base / ".kept").mkdir()
    (base / ".kept" / "b.jpg").write_bytes(b"x")
    (base / "c.jpg").symlink_to(base / "g" / "a.jpg")
    found = browse.totals(base, keep=lambda name: name.endswith((".jpg", ".mp4")))
    listed = {
        f"{folder}/{e['name']}": (e["size"], e["modified"])
        for folder in ("g", "g/h")
        for e in browse.folder(base, folder)
        if not e.get("folder")
    }
    assert found.files == {k: v for k, v in listed.items() if not k.endswith(".txt")}
    assert sorted(found.files) == ["g/a.jpg", "g/h/Done [abc].mp4", "g/h/Solo.f137.mp4"]
    infos = {path: (base / path).stat() for path in (".kept/b.jpg", "g/.b.jpg")}
    assert found.hidden == {path: (i.st_size, browse.stamp(i)) for path, i in infos.items()}
    assert found.linked == {"c.jpg": listed["g/a.jpg"]} and found.unread == set()


def test_the_walk_says_which_folders_it_couldnt_read(tmp_path, monkeypatch):
    """The walk says which folders it couldn't read (all of them, or some of what's in them),
    but not those gone as it went."""
    base = tmp_path.resolve()
    for folder in ("ok", "gone", "unreadable", "cut/short"):
        (base / folder).mkdir(parents=True)
    opened, scandir = safefs.opened, os.scandir

    def opening(path, root, *args, **kwargs):
        if path.name in ("gone", "unreadable"):
            raise OSError(errno.ENOENT if path.name == "gone" else errno.EIO, "no", str(path))
        return opened(path, root, *args, **kwargs)

    def listing(fd):
        if os.readlink(f"/proc/self/fd/{fd}").endswith("/cut"):
            raise OSError(errno.EIO, "no")
        return scandir(fd)

    monkeypatch.setattr(safefs, "opened", opening)
    monkeypatch.setattr(browse.os, "scandir", listing)
    assert browse.totals(base, keep=lambda name: True).unread == {"unreadable", "cut"}
    assert browse.totals(base).files == {}


def test_partial_files_and_partial_only_folders_are_hidden_and_uncounted(tmp_path):
    """In-progress and temp files (.part, .part-Frag*, .ytdl, yt-dlp unmerged .f<fmt>/.temp,
    curl .partial.<ts>) don't show up in listings or searches, don't count toward folder sizes,
    and folders containing only partial files stay hidden until something finishes."""
    base = tmp_path.resolve()

    # Completed download alongside yt-dlp / gallery-dl / opendir / curl partials
    mixed = base / "YouTube" / "ChannelA"
    mixed.mkdir(parents=True)
    (mixed / "Done [abc].mp4").write_bytes(b"x" * 100)
    (mixed / "Next [def].mp4.part").write_bytes(b"x" * 500)
    (mixed / "Next [def].f137.mp4.part-Frag3").write_bytes(b"x" * 400)
    (mixed / "Next [def].f137.mp4.part-Frag4.part").write_bytes(b"x" * 300)
    (mixed / "Next [def].mp4.ytdl").write_bytes(b"x" * 200)
    (mixed / "Next [def].f137.mp4").write_bytes(b"x" * 600)
    (mixed / "Next [def].f140-drc.m4a").write_bytes(b"x" * 700)
    (mixed / "Next [def].temp.mp4").write_bytes(b"x" * 800)
    (mixed / "pic.jpg.part").write_bytes(b"x" * 50)
    (mixed / "archive.zip.a1b2c3d4.part").write_bytes(b"x" * 50)
    (mixed / "file.bin.partial.20261216-235000").write_bytes(b"x" * 50)

    # Folder with ONLY partial files (nested under a site folder with nothing else completed)
    in_progress = base / "OnlyPartial" / "Sub"
    in_progress.mkdir(parents=True)
    (in_progress / "Clip [xyz].mp4.part").write_bytes(b"x" * 999)

    # Folder with only a sibling partial subfolder under YouTube (ChannelB hidden, ChannelA shown)
    ch_b = base / "YouTube" / "ChannelB"
    ch_b.mkdir()
    (ch_b / "WIP [999].f251.webm").write_bytes(b"x" * 777)

    # Folder with only a held/megatmp hidden partial stays hidden, while truly empty folder stays
    held_only = base / "HeldOnly"
    held_only.mkdir()
    (held_only / ".dl-ui-held-abcdef").write_bytes(b"x" * 123)
    mega_only = base / "MegaOnly"
    mega_only.mkdir()
    (mega_only / ".megatmp.handle1").write_bytes(b"x" * 123)
    empty = base / "EmptyDir"
    empty.mkdir()

    # Non-partial names that look vaguely similar must NOT be filtered
    (mixed / "part1.mp4").write_bytes(b"x" * 23)
    (mixed / "draft.temp.txt").write_bytes(b"x" * 7)

    assert [e["name"] for e in browse.folder(base, "")] == ["EmptyDir", "YouTube"]
    assert [e["name"] for e in browse.folder(base, "YouTube")] == ["ChannelA"]
    assert [e["name"] for e in browse.folder(base, "YouTube/ChannelA")] == [
        "Done [abc].mp4",
        "draft.temp.txt",
        "part1.mp4",
    ]

    # Folder sizes and file counts exclude all partial files
    counted = browse.totals(base)
    assert counted["YouTube/ChannelA"][:2] == (130, 3)
    assert counted["YouTube/ChannelB"] == (0, 0, None)
    assert counted["YouTube"][:2] == (130, 3)
    assert counted["OnlyPartial"] == (0, 0, None)
    assert counted[""][:2] == (130, 3)

    # Search skips partial files and partial-only folders
    hits, more = browse.search(base, "", "next")
    assert hits == [] and more is False
    hits, _ = browse.search(base, "", "channel")
    assert [(h["path"], h["name"]) for h in hits] == [("YouTube", "ChannelA")]
    hits, _ = browse.search(base, "", "onlypartial")
    assert hits == []

    # Once a file finishes inside OnlyPartial/Sub, the folder appears immediately
    (in_progress / "Clip [xyz].mp4").write_bytes(b"x" * 42)
    assert [e["name"] for e in browse.folder(base, "")] == ["EmptyDir", "OnlyPartial", "YouTube"]
    assert browse.totals(base)["OnlyPartial"][:2] == (42, 1)


# A folder's files, as the tools leave them at each step (their own names), and those of them that
# are theirs, still being written or worked on (all others: finished files, to be listed)
FOLDERS = [
    # yt-dlp: a video and its audio, downloaded to be merged, the picture to embed beside them
    # (a whole file, but for dl-ui's note: test_a_videos_picture_comes_as_its_done)
    (["T [id].f137.mp4.part", "T [id].webp"], {"T [id].f137.mp4.part"}),
    (
        ["T [id].f137.mp4", "T [id].f140.m4a.part", "T [id].webp"],
        {"T [id].f137.mp4", "T [id].f140.m4a.part"},
    ),
    (
        ["T [id].f137.mp4", "T [id].f140.m4a", "T [id].temp.mp4", "T [id].webp"],
        {"T [id].f137.mp4", "T [id].f140.m4a", "T [id].temp.mp4"},
    ),
    (  # merged: the picture embedded, the streams deleted once it's all done
        ["T [id].mp4", "T [id].f137.mp4", "T [id].f140.m4a", "T [id].temp.mp4", "T [id].webp"],
        {"T [id].f137.mp4", "T [id].f140.m4a", "T [id].temp.mp4"},
    ),
    (["T [id].mp4"], set()),
    # ... a format of its own (no merge), in fragments, their progress beside it
    (
        [
            "T [id].mp4.part",
            "T [id].mp4.part-Frag3",
            "T [id].mp4.part-Frag4.part",
            "T [id].mp4.ytdl",
        ],
        {
            "T [id].mp4.part",
            "T [id].mp4.part-Frag3",
            "T [id].mp4.part-Frag4.part",
            "T [id].mp4.ytdl",
        },
    ),
    (  # format ids as sites name them (a dash, letters, dots)
        ["T [id].fhls-1080p.mp4", "T [id].fdash-audio_eng=128000.m4a"],
        {"T [id].fhls-1080p.mp4", "T [id].fdash-audio_eng=128000.m4a"},
    ),
    (
        ["T [id].fhls-2.5M.mp4", "T [id].fhls-2.5M.mp4.ytdl"],
        {"T [id].fhls-2.5M.mp4", "T [id].fhls-2.5M.mp4.ytdl"},
    ),
    # ... FFmpeg's work on the file: metadata, its chapters, an embedded info.json
    (
        ["T [id].mkv", "T [id].temp.mkv", "T [id].meta", "T [id].info.json.temp"],
        {"T [id].temp.mkv", "T [id].meta", "T [id].info.json.temp"},
    ),
    (["T [id].mp4", "T [id].keyframes.temp.mp4"], {"T [id].keyframes.temp.mp4"}),
    # ... SponsorBlock's cuts: the uncut video set aside, deleted once it's all done
    (
        ["T [id].mp4", "T [id].uncut.mp4", "T [id].temp.mp4"],
        {"T [id].uncut.mp4", "T [id].temp.mp4"},
    ),
    (["T [id].mp4", "T [id].uncut.mp4"], set()),  # (kept, as yt-dlp's -k keeps it)
    # ... audio converted to its own format: the original set aside
    (["T [id].mp3", "T [id].orig.mp3", "T [id].temp.mp3"], {"T [id].orig.mp3", "T [id].temp.mp3"}),
    (["T [id].mp3", "T [id].orig.mp3"], set()),
    # ... subtitles to embed, written before the video; cut as it is
    (
        ["T [id].f137.mp4.part", "T [id].en.vtt", "T [id].en-US.srt", "T [id].en.vtt.part"],
        {"T [id].f137.mp4.part", "T [id].en.vtt.part"},
    ),
    (["T [id].mp4", "T [id].en.vtt", "T [id].temp.mp4"], {"T [id].temp.mp4"}),
    (["T [id].en.vtt", "T [id].en.temp.vtt"], {"T [id].en.temp.vtt"}),
    (["T [id].en.uncut.vtt", "T [id].en.temp.vtt"], {"T [id].en.uncut.vtt", "T [id].en.temp.vtt"}),
    (["T [id].mp4", "T [id].en.vtt"], set()),
    # ... FFmpeg's work on a file without an extension
    (["T [id]", "T [id].temp"], {"T [id].temp"}),
    # ... handed a video by gallery-dl, named its way (no "[id]")
    (["post_1.f137.mp4", "post_1.f140.m4a.part"], {"post_1.f137.mp4", "post_1.f140.m4a.part"}),
    (
        ["post_1.f137.mp4", "post_1.f140.m4a", "post_1.temp.mp4"],
        {"post_1.f137.mp4", "post_1.f140.m4a", "post_1.temp.mp4"},
    ),
    # gallery-dl: a file being written, one whose extension isn't known yet
    (["img_01.jpg", "img_02.png.part", "img_03.part"], {"img_02.png.part", "img_03.part"}),
    # an open directory's, curl's set aside as it starts over (its file written as itself)
    (["film.mkv.4f3a2b1c.part", "notes.txt"], {"film.mkv.4f3a2b1c.part"}),
    (["file.zip", "file.zip.partial.20261219-101500"], {"file.zip.partial.20261219-101500"}),
    # megatools', and dl-ui's held for a removed download (hidden)
    (
        [".megatmp.AbCdEfGh", ".dl-ui-held-0a1b2c3d4e5f"],
        {".megatmp.AbCdEfGh", ".dl-ui-held-0a1b2c3d4e5f"},
    ),
    # Finished files named as yt-dlp's work may be: alone, or beside the like of a person's own
    (["Holiday [2019].final.jpg"], set()),
    (["Album [Live].flac", "Album [Live].flac.cue"], set()),
    (["Movie [1080p].mkv", "Movie [1080p].fixed.mkv"], set()),
    (["Movie [1080p].fixed.mkv"], set()),
    (["Wedding [2019].final-cut.mp4", "Wedding [2019].first.mp4"], set()),  # (no format's id)
    (["X.final.jpg", "X.final.png"], set()),  # (one "format": not two streams)
    # ... a stream alone, as a merge that failed leaves it: as dl-ui names it, a format's id
    (["WIP [999].f251.webm"], {"WIP [999].f251.webm"}),
    (
        ["V [x].fhls-1080p.mp4", "A [y].fdash-audio_eng=1.m4a"],
        {"V [x].fhls-1080p.mp4", "A [y].fdash-audio_eng=1.m4a"},
    ),
    (["Wedding [2019].final-cut.mp4"], set()),
    (["post_1.f137.mp4"], set()),  # (gallery-dl's name for it: told from a person's by nothing)
    (["T [id].temp.mp4"], {"T [id].temp.mp4"}),  # (FFmpeg's, as dl-ui names yt-dlp's)
    (["notes.temp.txt"], set()),
    (["notes.txt", "notes.temp.txt"], set()),  # (not a video's)
    (["readme.temp"], set()),
    (["Asset.png", "Asset.png.meta"], set()),  # (a game engine's)
    (["Film.mkv", "Film.uncut.mkv"], set()),  # (not named as dl-ui names yt-dlp's)
    (["photo.jpg", "photo.orig.jpg"], set()),
    (["T [id].mp4", "T [id].webp"], set()),
    (["post.mp4.part", "post.jpg"], {"post.mp4.part"}),
    (["Talk 2.0 [abc].mp4", "Mr.foo [x].mp4", "part1.mp4", "partial.txt", "Temp.mp4"], set()),
    (["Notes.PART", "a.Part", "b.YTDL"], {"Notes.PART", "a.Part", "b.YTDL"}),  # (any case)
]


@pytest.mark.parametrize(("names", "theirs"), FOLDERS)
def test_what_the_tools_are_still_writing(names, theirs):
    """Each tool's own names for what it's writing, or working on (from their code: yt-dlp's
    prepend_extension, temp_name and fragments, gallery-dl's part files, an open directory's,
    curl's, megatools'), and finished files that are named like them, which stay listed."""
    assert browse.partials(names) == theirs
    assert browse.partials(reversed(names)) == theirs  # (whatever order they're listed in)


def test_a_videos_picture_comes_as_its_done(tmp_path):
    """yt-dlp writes a video's picture and subtitles first, to embed last: they're the tools' work,
    whatever's beside them, while dl-ui's note says that the video isn't finished (``undone``)."""
    base = tmp_path.resolve() / "downloads"
    cache, folder = tmp_path / "cache", base / "site" / "Someone"
    notes = cache / "formats"
    folder.mkdir(parents=True)
    notes.mkdir(parents=True)
    its = ["Talk 2.0 [a].en.vtt", "Talk 2.0 [a].webp"]
    others = ["Talk 2.0 [a].mp4", "Talk 2.0 [b].webp", "Talk 2.jpg"]
    for name in (*its, *others):
        (folder / name).write_bytes(b"x")

    def seen(**eyes) -> list[str]:
        entries = browse.folder(base, "site/Someone", **eyes, cache=cache)
        return [entry["name"] for entry in entries]

    def stays(partial: bool = False) -> list[str]:
        """What's left as its folder is deleted."""
        there = base, base / "site", "Someone", True, set(), partial, cache
        kept, _ = trash_fs.still_written(*there)
        return sorted(path.removeprefix("Someone/") for path in kept)

    assert seen() == sorted((*its, *others), key=str.casefold) and not stays()
    (notes / "Talk 2.0 [a]").write_text("137+140")
    assert seen() == others and seen(partial=True) == sorted((*its, *others), key=str.casefold)
    assert browse.totals(base, cache=cache)["site/Someone"][:2] == (3, 3)
    found, _ = browse.search(base, "", "talk 2.0", cache=cache)
    assert [hit["name"] for hit in found] == others[:2]
    assert stays() == stays(partial=True) == its  # (just written: with its video, still)
    for name in its:  # (some time ago; its video's being written)
        os.utime(folder / name, (1, 1))
    writing = ["site/Someone/Talk 2.0 [a].f137.mp4.part"]
    shown = browse.folder(base, "site/Someone", partial=True, writing=writing, cache=cache)
    assert [entry["name"] for entry in shown if entry.get("writing")] == its
    assert stays() == its and not stays(partial=True)
    for name in others:
        (folder / name).unlink()
    assert browse.folder(base, "site", cache=cache) == []  # (nothing finished in it)
    (notes / "Talk 2.0 [a]").unlink()
    assert seen() == its


def test_a_folder_with_a_finished_file_still_there_isnt_looked_through(tmp_path, monkeypatch):
    """Listed (or searched), a folder isn't looked through for a finished file where the one
    the downloads' last walk noted in it (``totals``' ``finished``) is still there; where it's
    gone, or there was none, it is: so it's listed (or not) just as if it were looked through."""
    base = tmp_path.resolve()
    (base / "a" / "deep").mkdir(parents=True)
    (base / "a" / "deep" / "x.mp4").write_bytes(b"x")
    (base / "a" / "y.mp4.part").write_bytes(b"x")
    (base / "b").mkdir()
    (base / "b" / "z.mp4.part").write_bytes(b"x")
    (base / "c").mkdir()
    (base / "c" / "post_1.f137.mp4").write_bytes(b"x")  # (finished, by what's beside it)
    looked: list[str] = []
    walk = browse._partial_only
    monkeypatch.setattr(
        browse, "_partial_only", lambda b, p, *how: looked.append(p.name) or walk(b, p, *how)
    )
    sizes = browse.totals(base)
    finished = sizes.finished
    assert sizes["a"][:2] == (1, 1) and sizes["c"][:2] == (1, 1)
    assert finished == {"a/deep": "a/deep/x.mp4", "a": "a/deep/x.mp4", "": "a/deep/x.mp4"}
    assert [e["name"] for e in browse.folder(base, "", finished)] == ["a", "c"]
    assert sorted(looked) == ["b", "c"]  # (none noted in them)
    looked.clear()
    assert [e["name"] for e in browse.folder(base, "")] == ["a", "c"]
    assert sorted(looked) == ["a", "b", "c"]
    hits, _ = browse.search(base, "", "x", finished)
    assert [h["name"] for h in hits] == ["x.mp4"]
    # The file noted, deleted since: looked through, so a folder of partial files alone goes
    (base / "a" / "deep" / "x.mp4").unlink()
    (base / "a" / "deep").rmdir()
    looked.clear()
    assert [e["name"] for e in browse.folder(base, "", finished)] == ["c"]
    assert sorted(looked) == ["a", "b", "c"]
    # Nor is a link followed to the file noted (a folder on its way swapped for one): looked
    # through instead (a folder with a link in it is listed, as ever)
    (base / "d" / "e").mkdir(parents=True)
    (base / "d" / "e" / "w.mp4").write_bytes(b"x")
    finished = browse.totals(base).finished
    assert finished["d"] == "d/e/w.mp4"
    (base / "d" / "e" / "w.mp4").rename(base / "w.mp4")
    (base / "d" / "e").rmdir()
    (base / "d" / "e").symlink_to(base, target_is_directory=True)
    looked.clear()
    assert "d" in [e["name"] for e in browse.folder(base, "", finished)]
    assert "d" in looked


def test_saved_timestamp_tracks_finish_time_and_propagates_to_folders(client, settings):
    """Files expose their completion timestamp (st_ctime, unaffected when tools backdate mtime to
    an upload/post date), and every folder's saved timestamp is the latest across all its
    subfolders and completed files (ignoring partial/hidden files; empty folders are None)."""
    import os

    root = settings.download_dir
    older_dir = root / "older"
    newer_dir = root / "newer" / "deep" / "sub"
    empty_dir = root / "empty"
    older_dir.mkdir(parents=True)
    newer_dir.mkdir(parents=True)
    empty_dir.mkdir()

    # 1. File downloaded first (newer upload mtime, older download ctime)
    first = older_dir / "first.mp4"
    first.write_bytes(b"111")
    time.sleep(0.02)

    # 2. File downloaded later deep inside newer/deep/sub, with mtime backdated to 2018
    second = newer_dir / "second.mp4"
    second.write_bytes(b"222")
    os.utime(second, (1514764800, 1514764800))  # 2018-01-01T00:00:00Z
    time.sleep(0.02)

    # 3. Partial and hidden files written even later must NOT advance older/'s saved timestamp
    (older_dir / "wip.mp4.part").write_bytes(b"999")
    (older_dir / ".hidden").write_bytes(b"999")

    top = wait_for(lambda: (f := folders(client)) and f["newer"]["saved"] is not None and f)
    assert top["empty"]["saved"] is None
    assert top["newer"]["saved"] > top["older"]["saved"]

    # Folder saved timestamp equals its deepest latest file's saved timestamp
    deep_files = {e["name"]: e for e in listing(client, "newer/deep/sub")["entries"]}
    assert deep_files["second.mp4"]["modified"].startswith("2018-01-01")
    assert deep_files["second.mp4"]["saved"] == top["newer"]["saved"]
    assert folders(client, "newer")["deep"]["saved"] == top["newer"]["saved"]
    assert folders(client, "newer/deep")["sub"]["saved"] == top["newer"]["saved"]

    # Search hits include saved timestamps for both files and folders
    hits = {e["name"]: e for e in listing(client, "", search="e")["entries"]}
    assert hits["second.mp4"]["saved"] == top["newer"]["saved"]
    assert hits["newer"]["saved"] == top["newer"]["saved"]
    assert hits["empty"]["saved"] is None


def test_hidden_items_and_partial_files_are_listed_when_asked_for(client, settings):
    """Hidden ones (a name that starts with ".") and the tools' partial files (and a folder of
    only those) are listed when asked for, each saying so, and folders counted with them; a
    partial file still being written says that too. How many there are, shown or not, comes
    with them. dl-ui's own folders never."""
    root = settings.download_dir
    site = root / "site"
    (site / ".h").mkdir(parents=True)
    (site / "Only").mkdir()
    (site / "a.mp4").write_bytes(b"x")
    (site / ".DS_Store").write_bytes(b"x" * 10)
    (site / ".h" / "in.jpg").write_bytes(b"x" * 100)
    (site / "old.mp4.part").write_bytes(b"x" * 1000)
    (site / "new.mp4.part").write_bytes(b"x" * 10000)
    (site / "Only" / "z.mp4.part").write_bytes(b"x" * 100000)
    long_ago = time.time() - 2 * browse.BUSY
    os.utime(site / "old.mp4.part", (long_ago, long_ago))
    os.utime(site / "Only" / "z.mp4.part", (long_ago, long_ago))
    (root / ".dl-ui").mkdir(exist_ok=True)
    (root / ".trash").mkdir(exist_ok=True)

    def shown(**eyes):
        found = listing(client, "site", **eyes)
        assert found["counts"] == {"all": 6, "hidden": 2, "partial": 3}
        return {
            e["name"]: {k for k in ("hidden", "partial", "writing") if e.get(k)}
            for e in found["entries"]
        }

    assert shown() == {"a.mp4": set()}
    assert shown(hidden=1) == {".h": {"hidden"}, ".DS_Store": {"hidden"}, "a.mp4": set()}
    assert shown(partial=1) == {
        "Only": {"partial"}, "a.mp4": set(), "new.mp4.part": {"partial", "writing"},
        "old.mp4.part": {"partial"},
    }  # fmt: skip
    assert len(shown(hidden=1, partial=1)) == 6
    assert [e["name"] for e in listing(client, "", hidden=1, partial=1)["entries"]] == ["site"]
    # What a folder holds, as it's shown
    sizes = {
        eyes: wait_for(lambda eyes=eyes: folders_shown(client, dict(eyes))["site"]["size"])
        for eyes in ((), (("hidden", 1),), (("partial", 1),), (("hidden", 1), ("partial", 1)))
    }
    assert list(sizes.values()) == [1, 111, 111001, 111111]
    # Searched, so too: what's in a hidden folder is hidden
    found = listing(client, "", search=".", hidden=1)
    assert sorted(e["name"] for e in found["entries"]) == [".DS_Store", ".h", "a.mp4", "in.jpg"]
    assert all(e.get("hidden") for e in found["entries"] if e["name"] != "a.mp4")
    assert found["counts"] == {"all": 6, "hidden": 3, "partial": 2}  # (none in Only: not shown)
    assert listing(client, "", search="in.jpg")["entries"] == []  # (not looked through)


def test_the_file_that_has_an_archives_id_is_a_hidden_item(client, settings):
    """As one with a dot first (``ids.beside``): in its folder's listing, in what that holds, and in
    a search. Not another that's named a little like it."""
    site = settings.download_dir / "site"
    site.mkdir(parents=True)
    its, others = "a.part1.rar_Ab-12.id", ["a.part1.rar", "b.zip_Cd34.id.txt", "c.txt_Ef56.id"]
    for name in (its, *others):
        (site / name).write_bytes(b"x")
    found = listing(client, "site")
    assert [e["name"] for e in found["entries"]] == others
    assert found["counts"] == {"all": 4, "hidden": 1, "partial": 0}
    found = listing(client, "site", hidden=1)
    assert [e["name"] for e in found["entries"] if e.get("hidden")] == [its]
    assert wait_for(lambda: folders_shown(client, {})["site"]["size"]) == 3
    assert folders_shown(client, {"hidden": 1})["site"]["size"] == 4
    assert listing(client, "", search="Ab-12")["entries"] == []
    assert len(listing(client, "", search="Ab-12", hidden=1)["entries"]) == 1


def folders_shown(client, eyes):
    return {e["name"]: e for e in listing(client, "", **eyes)["entries"] if e.get("folder")}


def test_partial_files_left_over_go_to_the_trash_those_being_written_stay(client, settings):
    """A partial file no download is writing (nor has, of the same file, in the last minute)
    goes to the trash, chosen by itself or in a folder while they're shown; one being written
    stays, and so does every partial file in a folder deleted while they aren't shown. A hidden
    file goes, and comes back."""
    root = settings.download_dir
    (root / "g").mkdir()
    (root / "g" / "done.jpg").write_bytes(b"x")
    (root / "g" / "old.mp4.part").write_bytes(b"x")
    (root / "g" / "T [id].f137.mp4").write_bytes(b"x")  # (a stream, its audio being written)
    (root / "g" / "T [id].f140.m4a.part").write_bytes(b"x")
    long_ago = time.time() - 2 * browse.BUSY
    for name in ("old.mp4.part", "T [id].f137.mp4"):
        os.utime(root / "g" / name, (long_ago, long_ago))
    (root / "h").mkdir()
    (root / "h" / "left.mp4.part").write_bytes(b"x")
    os.utime(root / "h" / "left.mp4.part", (long_ago, long_ago))

    failed = client.post("/api/files/delete", json={"paths": ["g/T [id].f137.mp4"]}).json()
    assert [f["status"] for f in failed["failed"]] == [409]  # (beside one being written)
    assert client.delete("/api/files/g/old.mp4.part").status_code == 200  # (left over)
    failed = client.post("/api/files/delete", json={"paths": ["h"]}).json()["failed"]
    assert [f["status"] for f in failed] == [409]  # (not shown: it stays, and that's all of it)
    assert sorted(os.listdir(root / "h")) == ["left.mp4.part"]
    moved = client.post("/api/files/delete", json={"paths": ["h"], "partial": True}).json()
    assert moved["failed"] == [] and not (root / "h").exists()
    (root / "g" / "older.mp4.part").write_bytes(b"x")
    os.utime(root / "g" / "older.mp4.part", (long_ago, long_ago))
    assert client.post("/api/files/delete", json={"paths": ["g"], "partial": True}).json()["moved"]
    assert sorted(os.listdir(root / "g")) == ["T [id].f137.mp4", "T [id].f140.m4a.part"]

    (root / ".DS_Store").write_bytes(b"x")
    entry = client.delete("/api/files/.DS_Store").json()
    assert not (root / ".DS_Store").exists()
    assert client.post("/api/trash/restore", json={"ids": [entry["id"]]}).status_code == 200
    assert (root / ".DS_Store").exists()
    for path in (".trash", ".dl-ui", "g/%2e%2e/.trash"):
        assert client.delete(f"/api/files/{path}").status_code == 404, path


@pytest.mark.parametrize(
    ("partial", "writing", "busy"),
    [
        ({"a.mp4.part": 0}, set(), set()),  # (left over)
        ({"a.mp4.part": 1}, set(), {"a.mp4.part"}),  # (changed just now)
        ({"a.mp4.part": 0}, {"a.mp4.part"}, {"a.mp4.part"}),  # (its download says so)
        (
            {"T [x].f137.mp4": 0, "T [x].f140.m4a.part": 1},
            set(),
            {"T [x].f137.mp4", "T [x].f140.m4a.part"},
        ),
        ({"T [x].f137.mp4": 0, "T [x].temp.mp4": 1}, set(), {"T [x].f137.mp4", "T [x].temp.mp4"}),
        ({"T [x].f137.mp4": 0, "U [y].f140.m4a.part": 1}, set(), {"U [y].f140.m4a.part"}),
        (
            {"f.zip.partial.20261219-101500": 0},
            {"f.zip"},
            {"f.zip.partial.20261219-101500"},
        ),  # (curl's)
        ({".megatmp.Ab": 0, ".dl-ui-held-0a": 1}, set(), {".dl-ui-held-0a"}),
    ],
)
def test_which_partial_files_are_still_being_written(partial, writing, busy):
    """By what downloads are writing, and what's changed in the last minute: all of the same
    file's (yt-dlp's video, its streams and FFmpeg's work on it), or a file and curl's beside it."""
    now = 1000.0
    when = {name: now - (1 if recent else 2 * browse.BUSY) for name, recent in partial.items()}
    assert browse.busy(when, writing, now) == busy


def test_a_file_being_written_says_so_whatever_its_name(client, settings, monkeypatch):
    """A file a download is writing now says so, listed or found, the eyes shut or open, though
    its name is a finished file's (curl's); Delete leaves it."""
    root = settings.download_dir
    (root / "host").mkdir()
    (root / "host" / "big.iso").write_bytes(b"x")
    (root / "host" / "done.iso").write_bytes(b"x")

    async def writing_now():
        return {"host/big.iso": ("its job", None)}

    monkeypatch.setattr(client.app.state.services.manager.files, "writing_now", writing_now)
    for eyes in ({}, {"hidden": 1, "partial": 1}):
        for path, more in (("host", {}), ("", {"search": "iso"})):
            entries = listing(client, path, **eyes, **more)["entries"]
            assert {e["name"]: bool(e.get("writing")) for e in entries} == {
                "big.iso": True, "done.iso": False
            }  # fmt: skip
    assert client.delete("/api/files/host/big.iso").status_code == 409


def test_a_file_being_written_has_a_thumbnail_of_its_own_once_its_whole(
    client, settings, monkeypatch
):
    """Not before: it'd be another each time it's listed, as the file grows. (A download of one
    file, curl's, has none of its site's: ``test_pictures``.)"""
    for name in ("coming.jpg", "there.jpg"):
        (settings.download_dir / name).write_bytes(b"x")
    writing = {"coming.jpg": ("its job", None)}

    async def writing_now():
        return writing

    monkeypatch.setattr(client.app.state.services.manager.files, "writing_now", writing_now)
    pictured = lambda: {e["name"] for e in listing(client, "")["entries"] if e["thumb"]}  # noqa: E731
    assert pictured() == {"there.jpg"}
    writing.clear()
    assert pictured() == {"coming.jpg", "there.jpg"}


def test_a_file_being_written_is_known_by_its_download(client, settings, monkeypatch):
    """And by its number there, as its tool says which file it's on; none out of the downloads."""

    async def now():
        return {str(settings.download_dir / "g" / "a.mp4.part"): 3, "/elsewhere/b.mp4.part": 4}

    run = SimpleNamespace(job=SimpleNamespace(id="its job"), writing=SimpleNamespace(now=now))
    files = client.app.state.services.manager.files
    monkeypatch.setattr(files, "manager", SimpleNamespace(active={"its job": run}))
    assert client.portal.call(files.writing_now) == {"g/a.mp4.part": ("its job", 3)}


def test_a_partial_file_thats_whole_by_now_is_found_by_its_old_name(client, settings):
    """By that one alone, however many ".part"s are asked for."""
    (settings.download_dir / "a.txt").write_text("whole")
    assert client.get("/api/files/a.txt.part").text == "whole"
    for more in (2, 5000):
        assert client.get("/api/files/a.txt" + ".part" * more).status_code == 404
