"""How a run goes: its speed, the file it's on, one too slow, and whether it failed for good."""

from __future__ import annotations

import json

import pytest

from dlui.downloaders import Item, listed, opendir
from dlui.downloaders.base import JobState
from dlui.queue import progress, tasks
from dlui.queue.progress import Pace
from dlui.store import Job
from tests.units.common import CURL, GDL, MEGA, YT, ctx, marked


def test_an_eta_is_of_a_steady_speed(monkeypatch):
    """A download's ETA goes by its speed over the last 10 s or so, not the moment's: a stall
    for a moment took it to years ("435633:08:37")."""
    clock = iter([0.0, 1.0, 2.0, 60.0])
    monkeypatch.setattr(progress.time, "monotonic", lambda: next(clock))
    pace = Pace()
    steady = {"speed": 1_000_000, "eta": 100}  # 100 MB left
    pace.steady(steady)
    assert steady["eta"] == 100
    stall = {"speed": 10, "eta": 10_000_000}  # (as a tool says: at 10 bytes/s)
    pace.steady(stall)
    assert 100 < stall["eta"] < 120  # (the speed, steadied: 90% of what it was)
    again = {"speed": 1_000_000, "eta": 99}
    pace.steady(again)
    assert 95 < again["eta"] < 120
    slow = {"speed": 10_000, "eta": 9_900}  # slow for a minute: near the slow speed's ETA
    pace.steady(slow)
    assert 7_000 < slow["eta"] <= 9_900
    unknown = {"speed": None, "eta": 50}
    pace.steady(unknown)
    assert unknown["eta"] == 50


def test_a_downloads_speed_holds_as_each_of_its_files_starts():
    """Its tool saying no speed for a moment (a file of several starting: curl's meter, anew, at
    nothing), its card's speed and ETA stay as they were, for SPEED_HOLD s at most: a stall
    shows as none once that's past, and a speed said again is shown at once."""
    pace = Pace()
    said = {"speed": 8_000_000, "eta": 30}
    pace.hold(said, now=100.0)
    assert said == {"speed": 8_000_000, "eta": 30}
    starting = {"speed": 0, "eta": None, "file_bytes": 0}
    pace.hold(starting, now=102.0)
    assert starting == {"speed": 8_000_000, "eta": 28, "file_bytes": 0}
    told = {"speed": 0, "eta": 40}  # (an ETA of its own: as it is)
    pace.hold(told, now=103.0)
    assert told == {"speed": 8_000_000, "eta": 40}
    stalled = {"speed": 0, "eta": None}
    pace.hold(stalled, now=100.0 + progress.SPEED_HOLD)
    assert stalled == {"speed": 0, "eta": None}
    again = {"speed": 9_000_000, "eta": 20}
    pace.hold(again, now=200.0)
    assert again == {"speed": 9_000_000, "eta": 20}
    after = {"speed": 0, "eta": None}  # (held from there)
    pace.hold(after, now=202.0)
    assert after == {"speed": 9_000_000, "eta": 18}
    unknown = {"speed": None, "eta": None}  # (none said yet: none shown)
    Pace().hold(unknown, now=1.0)
    assert unknown == {"speed": None, "eta": None}


def test_an_open_directorys_speed_holds_as_each_of_its_files_starts(monkeypatch):
    """curl's meter starts anew at each file, at nothing ("0 0 0 …"): its download's speed is
    the last file's still, for a moment (else its card's speed came and went every second), and
    none once nothing has come for 5 s (a stall). A file too quick for curl to say a speed as it
    ends: its average."""
    clock = [100.0]
    monkeypatch.setattr(listed.time, "monotonic", lambda: clock[0])
    tool, state = opendir.OpenDirectory(), JobState()
    state.update(downloading=["https://a.b/1.jpg"])

    def meter(at: float, got: str, average: str, now: str) -> int | None:
        clock[0] = at
        pct = "100" if got != "0" else "0"
        times = "--:--:-- --:--:-- --:--:--"
        line = f"{pct:>3} 5957k {pct:>4} {got:>5}    0     0 {average:>6}      0 {times} {now:>5}"
        assert tool.parse_line(line, "out", state, None) is True
        return state.stats.get("speed")

    assert meter(100.0, "5957k", "8481k", "8473k") == 8473 * 1024
    assert meter(100.2, "0", "0", "0") == 8473 * 1024  # (the next file, nothing of it yet)
    assert meter(104.9, "0", "0", "0") == 8473 * 1024
    assert meter(105.0, "0", "0", "0") == 0  # (nothing for 5 s: none)
    assert meter(106.0, "5957k", "8481k", "0") == 8481 * 1024  # (too quick: its average)
    fresh = JobState()  # (nothing come yet at all: none)
    fresh.update(downloading=["https://a.b/2.jpg"])
    clock[0] = 1.0
    zero = "  0     0    0     0    0     0      0      0 --:--:-- --:--:-- --:--:--     0"
    assert tool.parse_line(zero, "out", fresh, None) is True and fresh.stats["speed"] == 0


def test_the_file_each_tool_is_on(tmp_path):
    """How far a download is with its current file: yt-dlp's formats add up, and gallery-dl's
    partial file is measured, against its listed size."""
    c, state = ctx(tmp_path), JobState()

    def progress(status, done, total, video="v"):
        info = {"status": status, "downloaded_bytes": done, "total_bytes": total}
        YT.parse_line(
            marked(f"[dlui] {json.dumps(info)} {json.dumps({'id': video})}", c), "out", state, c
        )
        return state.stats["file_bytes"], state.stats["file_size"]

    assert progress("downloading", 300, 1000) == (300, 1000)  # the video
    assert progress("finished", 1000, 1000) == (1000, 1000)
    assert progress("downloading", 50, 200) == (1050, 1200)  # then its audio
    assert progress("downloading", 10, 500, video="w") == (10, 500)  # the next one
    # Expected in full before it downloads, it goes on from its video to its audio.
    assert YT.parse_line(marked("[dlui-size] x 1200", c), "out", state, c) is True
    steps = [("downloading", 300, 1000), ("finished", 1000, 1000), ("downloading", 50, 200)]
    bars = [progress(*step, video="x") for step in steps]
    assert bars == [(300, 1200), (1000, 1200), (1050, 1200)]
    stats = state.stats
    assert (state.progress, stats["bytes_done"], stats["bytes_total"]) == (87.5, 1050, 1200)
    YT.parse_line(marked("[dlui-size] y NA", c), "out", state, c)  # not known
    assert progress("downloading", 10, 500, video="y") == (10, 500)

    folder = c.download_dir / "site" / "u"
    folder.mkdir(parents=True)
    (folder / "1.jpg.part").write_bytes(b"x" * 700)
    (folder / "2[a].png.part").write_bytes(b"x" * 30)
    gallery = JobState()
    c.selection = [Item("site/u/1", "u/1.jpg", size=2000)]
    GDL.poll(gallery, c)  # not on a file yet
    assert "file_bytes" not in gallery.stats
    GDL.parse_line("[dlui] site/u/1", "out", gallery, c)
    GDL.poll(gallery, c)
    assert (gallery.stats["file_bytes"], gallery.stats["file_size"]) == (700, 2000)
    GDL.parse_line("[dlui] site/u/2[a]", "out", gallery, c)  # not listed: found as it shows up
    GDL.poll(gallery, c)
    assert (gallery.stats["file_bytes"], gallery.stats["file_size"]) == (30, None)


def test_a_file_started_over_means_its_job_cant_resume(tmp_path):
    """yt-dlp says when a file's server sent all of it again (it starts it over); gallery-dl,
    only in its debug output, so its file shrinking tells: as its run begins (what a run
    before left of it), or as it goes. Either way the job can't resume (kept by its runs), as
    a curl download whose server can't (its own rule)."""
    c, video = ctx(tmp_path), JobState()
    assert YT.resumable("u", {}, video.stats) is True  # (unless a file starts over)
    YT.parse_line("[download] Resuming download at byte 2096128", "err", video, c)
    assert video.stats.get("ranges") is None
    assert YT.parse_line("[download] Unable to resume", "err", video, c) is None  # (logged)
    assert (video.stats["ranges"], YT.resumable("u", {}, video.stats)) == (False, False)

    folder = c.download_dir / "site" / "u"
    folder.mkdir(parents=True)
    c.selection = [Item("site/u/1", "u/1.jpg", size=9000), Item("site/u/2", "u/2.jpg", size=9000)]
    part = folder / "1.jpg.part"
    for shrinks_before_a_look in (True, False):
        gallery = JobState()
        part.write_bytes(b"x" * 4000)  # a run before this one's
        GDL.parse_line("[dlui] site/u/1", "out", gallery, c)
        if not shrinks_before_a_look:
            GDL.poll(gallery, c)
            assert gallery.stats.get("ranges") is None
        part.write_bytes(b"x" * 100)  # all of it again: from its start
        GDL.poll(gallery, c)
        assert (gallery.stats["ranges"], GDL.resumable("u", {}, gallery.stats)) == (False, False)
    gallery = JobState()  # carried on, then the next file: nothing started over
    GDL.parse_line("[dlui] site/u/1", "out", gallery, c)
    for size in (100, 3000, 9000):
        part.write_bytes(b"x" * size)
        GDL.poll(gallery, c)
    part.unlink()
    (folder / "2.jpg.part").write_bytes(b"x" * 10)  # (less than the last one had)
    GDL.parse_line("[dlui] site/u/2", "out", gallery, c)
    GDL.poll(gallery, c)
    assert gallery.stats.get("ranges") is None and GDL.resumable("u", {}, gallery.stats)


@pytest.mark.parametrize("tool", [YT, GDL])
def test_a_run_that_finds_nothing_fails(tmp_path, tool):
    """One that went well through all of its link, and saved no file there, nor has one from before
    (kept in its record: as it finds it downloaded already). Not one for chosen files, nor one that
    left files out."""
    c = ctx(tmp_path)
    ended = tool.finish(0, JobState(), c)
    assert (ended.ok, ended.error, ended.permanent) == (False, "No files found", True)
    assert tool.finish(0, JobState(files=["/dl/a.mp4"]), c).ok
    c.selection = []
    assert tool.finish(0, JobState(), c).ok
    c.selection, c.skip = None, frozenset({"a"})
    assert tool.finish(0, JobState(), c).ok
    c.skip = frozenset()
    record = {
        "ytdlp": ("files.tsv", "a\thttps://v/a\t/dl/a.mp4\n"),
        "gallerydl": ("done.txt", "a\n"),
    }
    name, line = record[tool.id]
    (c.job_dir / name).write_text(line)
    assert tool.finish(0, JobState(), c).ok


def test_how_far_a_listed_job_is():
    """Over all of its runs: by the sizes of its chosen files when all are known, else by
    their number; the file it is on counts once, among the downloaded once it's done. One it
    left for a file asked for first (Download now) still counts, as far as it got: 226 MB of
    1.5 GB went to 34 MB as another file was asked for."""
    job = Job("j", "https://a.b/g", "auto", "dummy")
    job.listing = {"state": "ready", "selected": 4, "done": 2, "size": 1000, "done_size": 400}
    on = {"downloading": ["c"], "file_bytes": 100, "file_size": 200, "speed": 50}

    def overall(keys: set[str], partly: dict | None = None, **listing) -> tuple:
        job.listing |= listing
        job.stats = dict(on)
        progress.overall(job, keys, {} if partly is None else partly)
        return job.progress, job.stats["bytes_done"], job.stats["bytes_total"], job.stats["eta"]

    assert overall({"a", "b"}, unsized=0) == (50, 500, 1000, 10)  # 500 more at 50/s
    assert overall({"a", "b", "c"}, done=3, done_size=600) == (60, 600, 1000, 8)
    assert overall({"a", "b"}, done=2, done_size=400, unsized=1) == (62.5, 500, None, None)
    partly: dict = {}
    assert overall({"a", "b"}, partly, unsized=0)[1] == 500  # on c: 100
    on.update(downloading=["d"], file_bytes=20)  # d asked for first: c waits, with its 100
    assert overall({"a", "b"}, partly)[:2] == (52, 520)
    assert overall({"a", "b"}, partly, unsized=1)[:2] == (65, 520)  # (half of c, a tenth of d)
    on.update(downloading=["c"], file_bytes=150)  # back on c, d downloaded meanwhile
    assert overall({"a", "b", "d"}, partly, done=3, done_size=500, unsized=0)[:2] == (65, 650)
    assert overall({"a", "b", "c", "d"}, partly, done=4, done_size=1000)[:2] == (100, 1000)
    # A job of one file listed without its size: as big as its tool says (not by number)
    job.listing = {"state": "ready", "selected": 1, "done": 0, "size": 0, "done_size": 0}
    on.update(downloading=["v"], file_bytes=100, file_size=400)
    assert overall(set(), unsized=1) == (25, 100, 400, 6)
    on.update(file_size=None)
    assert overall(set(), unsized=1) == (0, 100, None, None)  # (nor its tool: by number)


def test_a_file_too_slow(monkeypatch):
    """Under 10 KB/s for a minute: not while it does anything else (yt-dlp post-processing),
    under a speed limit near that, with its bytes unknown or none yet, nor where it can't be
    left out (an unlisted job of a tool that can't)."""
    clock = [0.0]
    monkeypatch.setattr(progress.time, "monotonic", lambda: clock[0])
    pace, limit, can_skip = Pace(), None, True

    def at(t: float, **stats) -> tuple | None:
        clock[0] = t
        return pace.trickling(stats, limit, can_skip)

    assert at(0, downloading=["a"], file_bytes=100) is None  # (watched from here)
    assert at(59, downloading=["a"], file_bytes=500) is None
    assert at(60, downloading=["a"], file_bytes=700_100) is None  # over 10 KB/s
    assert at(120, downloading=["a"], file_bytes=1_000_000) == ("a",)  # 5 KB/s
    assert at(121, downloading=["b"], file_bytes=5) is None  # another file: from here
    assert at(181, downloading=["b"], file_bytes=5, stage="downloaded") is None
    assert at(182, downloading=["b"], file_bytes=5) is None  # (from here again)
    assert at(242, downloading=["b"], file_bytes=5) == ("b",)  # nothing more
    assert at(243, downloading=["c"], file_bytes=0) is None
    assert at(303, downloading=["c"], file_bytes=0) is None  # none yet: the tool's timeouts
    assert at(304, downloading=["d"]) is None and at(364, downloading=["d"]) is None  # unknown
    limit = 15_000  # a speed limit near it
    assert (
        at(400, downloading=["e"], file_bytes=1) is None
        and at(460, downloading=["e"], file_bytes=1) is None
    )
    limit, can_skip = None, False
    assert (
        at(500, downloading=["f"], file_bytes=1) is None
        and at(560, downloading=["f"], file_bytes=1) is None
    )


@pytest.mark.parametrize(
    ("downloader", "error", "permanent"),
    [
        (YT, "Unable to download webpage: HTTP Error 404: Not Found", True),
        (YT, "unable to download video data: HTTP Error 403: Forbidden", False),
        (YT, "HTTP Error 503: Service Unavailable", False),
        (YT, "[youtube] abc: Video unavailable. This video has been removed", True),
        (YT, "[youtube] abc: Private video. Sign in if you've been granted access", True),
        (YT, "[youtube] abc: Sign in to confirm you're not a bot", False),
        (YT, "Unable to download webpage: <urlopen error timed out>", False),
        (GDL, "HttpError: '429 Too Many Requests' for 'https://x.com/a'", False),
        (GDL, "NotFoundError: Requested gallery could not be found", True),
        (GDL, "Unsupported URL 'https://example.com/'", True),
        (GDL, "Failed to download 1.jpg", False),
        (CURL, "The requested URL returned error: 410", True),
        (CURL, "The requested URL returned error: 502", False),
        (CURL, "Could not resolve host: x.invalid", False),
        (
            MEGA,
            "Can't list 'https://mega.nz/folder/x#y': API call 'f' failed: Server "
            "returned error ENOENT (not on MEGA: removed, or the link is wrong)",
            True,
        ),
        (
            MEGA,
            "Download failed for /a/b.jpg: API call 'g' failed: Server returned error "
            "EBLOCKED (taken down by MEGA)",
            True,
        ),
        (MEGA, "Download failed for '<link>': Invalid key", True),
        (MEGA, "Can't list '<link>': Node not found: hhhhhhhn", True),
        (MEGA, "Nothing in the folder '<link>' could be read (wrong key in the link?)", True),
        (MEGA, "Skipping invalid Mega download link: https://mega.nz/x", True),
        (
            MEGA,
            "Download failed for /a/b.jpg: Data download failed: Server returned 509 "
            "(over quota) (MEGA transfer quota exceeded)",
            False,
        ),
        (MEGA, "Can't list '<link>': API call 'f' failed: Server returned error EAGAIN", False),
        (MEGA, "Download failed for /a/b.jpg: MAC mismatch", False),
        (
            MEGA,
            "Can't list '<link>': API call 'f' failed: HTTP POST failed: CURL error: "
            "Couldn't connect to server",
            False,
        ),
    ],
)
def test_permanent_errors(downloader, error, permanent):
    assert downloader.is_permanent(error) is permanent


LISTED = {"state": "ready", "total": 40}


@pytest.mark.parametrize(
    ("status", "title", "listing", "stats", "progress", "said"),
    [
        ("queued", None, None, {}, None, ""),
        ("running", "Album", LISTED, {"stage": "Signing in"}, 12.5, "Signing in · 12%"),
        # A file of several, by its name (open-dir's, MEGA's, gallery-dl's): how far it is,
        # not the download (whose 12% would read as the file's)
        (
            "running",
            "Album",
            LISTED,
            {"current": "IMG_0423.jpg", "file_bytes": 750, "file_size": 1000},
            12.5,
            "IMG_0423.jpg · 75%",
        ),
        (
            "running",
            "Album",
            LISTED,
            {"current": "a.jpg", "file_bytes": 9, "file_size": 0},
            12.5,
            "a.jpg",
        ),
        (
            "running",
            "Album",
            LISTED,
            {"current": "a.jpg", "file_bytes": 12, "file_size": 10},
            1,
            "a.jpg · 100%",
        ),
        # yt-dlp's playlist, before it's listed: the video, by its title
        (
            "running",
            "List",
            None,
            {"items": 9, "item": 2, "current": "AC/DC - Live", "file_bytes": 1, "file_size": 4},
            3,
            "AC/DC - Live · 25%",
        ),
        # Its file not named yet: the download's title
        ("running", "Album", LISTED, {}, 12.5, "Album"),
        # A download of one file (curl's, a video's): its title, and how far it is
        ("running", "debian.iso", {"state": "ready", "total": 1}, {}, 45.6, "debian.iso · 45%"),
        ("running", "A video", None, {"file_bytes": 1, "file_size": 2}, 45.6, "A video · 45%"),
        ("running", None, None, {}, None, ""),
        ("running", None, None, {}, 45.6, "45%"),
    ],
)
def test_downloads_running_task_names_the_file_it_is_on(
    status, title, listing, stats, progress, said
):
    """A download in the running tasks: what it's doing, rather than that it's downloading."""
    job = Job("j", "https://a.b/c", "auto", "dummy", status=status, title=title, listing=listing)
    job.stats, job.progress = stats, progress
    assert tasks._downloading(job) == said
    job.retry_at = "2026-12-20T00:00:00+00:00"
    assert tasks._downloading(job) == ("Retrying later" if status == "queued" else said)
