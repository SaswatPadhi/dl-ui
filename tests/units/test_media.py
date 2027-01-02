"""Pictures, clips and fingerprints as they're made (``dlui.media``), and files compared by them."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from Cryptodome.Cipher import AES
from PIL import Image

from dlui import alike
from dlui.config import Settings
from dlui.db import Database
from dlui.disk import sums
from dlui.downloaders import Item, JobState, Media, RunContext, default_registry
from dlui.errors import NoSourceNow, Unstreamable, UserError
from dlui.jail import sandbox
from dlui.media import previews, thumbs
from dlui.proxies import ProxyProfile
from dlui.queue import JobManager, tasks
from dlui.queue.dupes import copies, fingerprints
from tests.support.servers import scene, video
from tests.test_alike import prints
from tests.units.common import CURL, GDL, REG, YT, ctx, flag, marked, runner


def test_names_with_other_digits_sort_by_their_decimal_ones():
    """Superscript, subscript and circled digits are no numbers to sort by ("2²": 2, then "²"),
    so the files shown first are found whatever their names."""
    names = ["10²", "2²", "①", "x²", "1₀2.png"]
    assert sorted(names, key=previews._natural) == ["1₀2.png", "2²", "10²", "x²", "①"]
    files = [Item(name, name, idx=n) for n, name in enumerate(names)]
    assert {item.name for item in previews.firsts(files, 1)} >= {"1₀2.png", "①"}  # (either way)


def test_the_files_shown_first_in_each_order():
    """Their pictures and first clips are fetched as files are listed: whichever the order,
    with downloaded and unavailable files or without, the first ones are there."""
    names = ["b10", "a2", "B1", "c", "a10"]
    items = [
        Item(n, n, size=s, date=d, idx=i, done=i == 1)
        for i, (n, s, d) in enumerate(zip(names, (5, 1, None, 3, 2), "54321", strict=True))
    ]
    shown = previews.firsts(items, 1)
    # As listed (0, 4), by name (a2, c: 1, 3), size (1, 0) and date (4, 0); not B1 (2)
    assert sorted(i.idx for i in shown) == [0, 1, 3, 4]
    assert [i.idx for i in previews.firsts(items, 0)] == []
    assert previews.starts(None) == previews.starts(11) == [0.0]  # short: from its start
    assert previews.starts(100) == [10.0, 30.0, 50.0, 70.0, 90.0]


async def test_where_videos_are_for_previews(tmp_path):
    c = ctx(tmp_path, url="https://www.youtube.com/watch?v=a")
    video, picture = Item("g/1", "clip.MP4", url="https://x/1.mp4"), Item("g/2", "2.jpg", url="u")
    assert (GDL.previews(video), GDL.previews(picture)) == (True, False)
    assert GDL.previews(Item("g/3", "3.mp4", url="ytdl:https://x")) is False  # not a file's
    found = await GDL.preview_source(video, GDL.validate({}), c, runner({})[0])
    assert found == Media("https://x/1.mp4")
    # yt-dlp: the smallest format of the video, as one file over HTTP, from extracting it
    run, calls = runner({c.url: 'https://v/a.mp4\t212.0\thttps\tavc1\t{"User-Agent": "UA"}'})
    found = await YT.preview_source(Item("a", "A"), YT.validate({}), c, run)
    assert found == Media("https://v/a.mp4", {"User-Agent": "UA"}, 212)
    assert flag(calls[0], "-f").startswith("wv*[height>=480][protocol^=http]")
    assert flag(calls[0], "-f").endswith("/wv*/w*")  # (else: what it has)
    assert "-S" not in calls[0]  # not the job's quality
    run, _ = runner({c.url: "https://v/a\tNA\thttp\tNA\tnull"})  # (what it is not said)
    assert await YT.preview_source(Item("a", "A"), YT.validate({}), c, run) == Media("https://v/a")
    for none in ("https://v/a.mp3\t30.0\thttps\tnone\t{}", "NA\tNA\thttps\tNA\tNA"):
        run, _ = runner({c.url: none})  # its sound alone; no link of it
        assert await YT.preview_source(Item("a", "A"), YT.validate({}), c, run) is None

    async def nothing(argv: list[str]) -> str:  # no format of a video, nor of its sound
        raise UserError("ERROR: [x] a: Requested format is not available. Use --list-formats")

    assert await YT.preview_source(Item("a", "A"), YT.validate({}), c, nothing) is None
    for parts in ("m3u8_native", "http_dash_segments"):  # none of one file: later, not none
        run, _ = runner({c.url: f"https://v/a.m3u8\t30.0\t{parts}\tavc1\t{{}}"})
        with pytest.raises(NoSourceNow, match=rf"just now \(streamed in parts: {parts}\)$"):
            await YT.preview_source(Item("a", "A"), YT.validate({}), c, run)
    # Videos as listed (whose links are found again by listing them again): a gallery's, and a
    # playlist's listed formats and all; not one's extracted anew each time (from a link to it)
    assert GDL.listed_source(video) and not YT.listed_source(Item("a", "A"))
    assert YT.listed_source(Item("a", "A", data={"id": "a", "formats": []}))
    for link in ("url", "url_transparent"):
        listed = Item("a", "A", data={"_type": link, "url": "https://v/a"})
        assert not YT.listed_source(listed) and YT.listed_link(listed)


async def test_where_videos_are_streamed_from(tmp_path):
    """A video that is not downloaded is streamed from the file itself, as its tool finds it: the
    file's link and extension. yt-dlp extracts the best single-file format with video and audio.
    A video that its site serves only in segments, or with video and audio apart, cannot be
    streamed, and the reason is given; one with no video track has nothing to stream. A file
    host's video is not streamed: its link is for its run alone."""
    c = ctx(tmp_path, url="https://videos.test/watch?v=a")
    video = Item("g/1", "clip.MP4", url="https://x/1.mp4")
    assert GDL.streams(video) and CURL.streams(Item("c", "c.mkv"))
    assert not REG.get("filehost").streams(Item("c", "c.mkv"))
    assert not GDL.streams(Item("g/1", "clip.mp4", url="https://x/1.mp4", done=True))
    assert not CURL.streams(Item("c", "c.mkv", done=True)) and not CURL.streams(Item("c", "c.zip"))
    found = await GDL.stream_source(video, GDL.validate({}), c, runner({})[0])
    assert found == (Media("https://x/1.mp4"), "mp4")
    one = 'https://v/a.mp4\thttps\tavc1\tmp4\t{"Referer": "https://v/"}'
    run, calls = runner({c.url: one})
    found = await YT.stream_source(Item("a", "A"), YT.validate({}), c, run)
    assert found == (Media("https://v/a.mp4", {"Referer": "https://v/"}), "mp4")
    assert flag(calls[0], "-f") == "b[protocol^=http][protocol!*=dash]/b/bv*+ba/bv*"
    assert "-S" not in calls[0]  # (not the job's quality)
    for said, why in (
        ("NA\thttps+https\tavc1\tmp4\tNA", "the site serves video and audio separately"),
        ("https://v/a.m3u8\tm3u8_native\tavc1\tmp4\t{}", "the site serves this video in segments"),
        ("https://v/a.mpd\thttp_dash_segments\tavc1\tmp4\t{}", "in segments"),
    ):
        run, _ = runner({c.url: said})
        with pytest.raises(Unstreamable, match=why):
            await YT.stream_source(Item("a", "A"), YT.validate({}), c, run)
    for none in ("https://v/a.mp3\thttps\tnone\tmp3\t{}", "NA\thttps\tNA\tmp4\tNA"):
        run, _ = runner({c.url: none})  # audio only; no link
        assert await YT.stream_source(Item("a", "A"), YT.validate({}), c, run) is None

    async def nothing(argv: list[str]) -> str:  # no video format
        raise UserError("[x] a: Requested format is not available. Use --list-formats")

    assert await YT.stream_source(Item("a", "A"), YT.validate({}), c, nothing) is None


class _Curl:
    """A stand-in for a curl process fetching a part: ``chunks`` come on its output, then it ends
    (0); once killed, nothing more comes, and it ends with -9."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks, self.returncode = chunks, None
        self.stdout, self.stderr = self, SimpleNamespace(read=_nothing)

    async def read(self, size: int = -1) -> bytes:
        return self.chunks.pop(0) if self.chunks and self.returncode is None else b""

    async def wait(self) -> int:
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9 if self.returncode is None else self.returncode


async def _nothing() -> bytes:
    return b""


async def test_a_megas_part_never_comes_as_an_empty_chunk(tmp_path, monkeypatch):
    """A MEGA part asked for from inside an AES block is fetched from the block's start, and the
    bytes before the part are dropped: no chunk that comes is empty (an empty one ends a stream),
    however little the first read has."""
    key, nonce, data = os.urandom(16), os.urandom(8), os.urandom(100)
    encrypted = AES.new(key, AES.MODE_CTR, nonce=nonce, initial_value=0).encrypt(data)

    async def curl(media, ctx, *args, url="", kind="script"):
        at, last = map(int, url.rsplit("/", 1)[1].split("-"))
        return _Curl([encrypted[at:][:3], encrypted[at + 3 : last + 1]])

    monkeypatch.setattr(previews, "_curl", curl)
    media = Media("https://media.test/dl", size=100, ctr=(key, nonce))
    got = [chunk async for chunk in previews.pieces(media, ctx(tmp_path), 7, 99)]
    assert b"" not in got and b"".join(got) == data[7:]


async def test_a_fetch_killed_as_its_curl_starts_stops_at_once(tmp_path, monkeypatch):
    """A part's fetch that its caller kills (``Fetches``) as its curl starts stops at once: that
    curl is killed, and nothing more is fetched."""
    fetches, started = previews.Fetches(), []

    async def curl(media, ctx, *args, url="", kind="script"):
        started.append(proc := _Curl([b"x" * 10] * 10))
        fetches.kill()  # (meanwhile)
        return proc

    monkeypatch.setattr(previews, "_curl", curl)
    fetching = previews.pieces(
        Media("https://media.test/v.mp4"), ctx(tmp_path), 0, 99, fetches=fetches
    )
    with pytest.raises(previews.Unsent):
        await anext(fetching)
    assert [proc.returncode for proc in started] == [-9]


async def test_a_file_is_fetched_from_where_its_run_has_it(tmp_path):
    """A part of the file that a run is on: of a video's two, yt-dlp's, that being written (what
    its site needs, and nothing of yt-dlp's own); gallery-dl's from its run's link, as its listed
    one may be old by now, or else from that."""
    c, state = ctx(tmp_path), JobState()
    video, sound = (
        {"format_id": f, "url": f"https://v/{f}", "protocol": "https", "http_headers": {"X": f}}
        for f in ("137", "140")
    )
    assert YT.parse_line(
        marked(f"[dlui-links] {json.dumps([video, sound])}\t{{}}", c), "out", state, c
    )
    for writing, media in {
        "A [a].f137.mp4.part": Media("https://v/137", {"X": "137"}),
        "A [a].f140.m4a.part": Media("https://v/140", {"X": "140"}),
        "A [a].f9.mp4.part": None,
    }.items():
        state.notes["writing"] = ["a"], f"/dl/{writing}"
        assert await YT.file_source(Item("a", "A"), {}, c, None, state) == media
    hls = json.dumps({**video, "protocol": "m3u8_native"})
    YT.parse_line(marked(f"[dlui-links] []\t{hls}", c), "out", state, c)
    assert await YT.file_source(Item("a", "A"), {}, c, None, state) is None  # (it comes in parts)
    item = Item("g/1", "g/1.zip", url="https://g/listed.zip")
    assert await GDL.file_source(item, {}, c, None) == Media("https://g/listed.zip")
    GDL.parse_line('[dlui] g/1\t"https://g/now.zip"', "out", state, c)
    assert await GDL.file_source(item, {}, c, None, state) == Media("https://g/now.zip")


def shrunk(picture: Path, dest: Path, root: Path) -> bool:
    """Whether a small copy of a picture is made (both in ``root``)."""
    return asyncio.run(thumbs._shrink(sandbox.Beneath(root, picture), dest, root))


def test_pictures_that_cant_be_made(tmp_path, monkeypatch):
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"\xff\xd8\xff\xe0 not a picture")
    assert not shrunk(broken, tmp_path / "a.webp", tmp_path)
    big = tmp_path / "big.png"
    Image.new("RGB", (1000, 750), "red").save(big)
    monkeypatch.setattr(thumbs, "MAX_PIXELS", 100_000)  # 1000 x 750 is more
    assert not shrunk(big, tmp_path / "b.webp", tmp_path)
    assert not list(tmp_path.glob("*.phash"))  # (no fingerprint of none)
    monkeypatch.setattr(thumbs, "MAX_PIXELS", 1_000_000)
    assert shrunk(big, tmp_path / "c.webp", tmp_path)
    with Image.open(tmp_path / "c.webp") as image:
        assert image.size == (720, 540)


def test_pictures_are_decoded_in_a_jail_of_their_own(tmp_path, monkeypatch):
    """Never in dl-ui, which doesn't even load Pillow: in a jail that reaches nothing, reads
    the picture and writes where its copy goes alone."""
    code = "import sys, dlui.app; print('PIL' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"
    jails = []
    spawn = sandbox.spawn

    async def spying(argv, jail, **kwargs):
        jails.append(jail)
        return await spawn(argv, jail, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spying)
    picture = tmp_path / "in" / "a.png"
    picture.parent.mkdir()
    Image.new("RGB", (100, 50), "red").save(picture)
    (tmp_path / "out").mkdir()
    assert shrunk(picture, tmp_path / "out" / "a.webp", tmp_path)
    [jail] = jails  # (each opened by dl-ui, in the downloads: never through a link)
    read, write = sandbox.Beneath(tmp_path, picture), sandbox.Beneath(tmp_path, tmp_path / "out")
    assert (jail.to, jail.read, jail.write) == (frozenset(), (read,), (write,))


def test_a_pictures_fingerprint_is_kept_beside_it(tmp_path, monkeypatch):
    """What a picture looks like is said by its decoder as it's made: alike for a copy of it,
    smaller and saved again, unlike for another picture. Kept beside it; one made before
    pictures had theirs gets it from itself, in the decoder's jail too, which writes nothing."""
    scene(1).save(tmp_path / "big.png")
    scene(1).resize((400, 300)).save(tmp_path / "small.jpg", quality=60)
    scene(2).save(tmp_path / "other.png")
    for name in ("big.png", "small.jpg", "other.png"):
        made = tmp_path / Path(name).with_suffix(".webp")
        assert shrunk(tmp_path / name, made, tmp_path)
    big, small, other = (
        thumbs.fingerprint(tmp_path / f"{n}.webp", tmp_path) for n in ("big", "small", "other")
    )
    assert ((big.width, big.height), (small.width, small.height)) == ((800, 600), (400, 300))
    turned = Image.Exif()
    turned[0x0112] = 6  # (a quarter turn: shown 600 wide)
    scene(1).save(tmp_path / "turned.jpg", exif=turned)
    assert shrunk(tmp_path / "turned.jpg", tmp_path / "turned.webp", tmp_path)
    shown = thumbs.fingerprint(tmp_path / "turned.webp", tmp_path)
    assert (shown.width, shown.height) == (600, 800)
    assert (big.looks ^ small.looks).bit_count() <= 4 and (
        big.looks ^ other.looks
    ).bit_count() >= 16
    (tmp_path / "big.phash").unlink()
    assert thumbs.fingerprint(tmp_path / "big.webp", tmp_path) is None
    jails = []
    spawn = sandbox.spawn

    async def spying(argv, jail, **kwargs):
        jails.append(jail)
        return await spawn(argv, jail, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spying)
    again = asyncio.run(thumbs.refingerprint(tmp_path / "big.webp", tmp_path))
    assert again == thumbs.fingerprint(tmp_path / "big.webp", tmp_path)
    assert (
        again.looks ^ big.looks
    ).bit_count() <= 2  # (from the picture kept: as it was, or nearly)
    assert (again.width, again.height) == (None, None)  # (the picture kept's isn't its own)
    [jail] = jails
    read = sandbox.Beneath(tmp_path, tmp_path / "big.webp")
    assert (jail.to, jail.read, jail.write) == (frozenset(), (read,), ())
    assert asyncio.run(thumbs.refingerprint(tmp_path / "gone.webp", tmp_path)) is None


def test_a_downloaded_pictures_fingerprint_is_kept_without_its_picture(tmp_path, monkeypatch):
    """A downloaded picture gets the fingerprint (and its own size) that making its small copy
    would keep, where that copy's would be, without that copy: in the decoder's jail, which
    reads the file alone and writes nothing. None for one that isn't a picture, or isn't there."""
    turned = Image.Exif()
    turned[0x0112] = 6  # (a quarter turn: shown 600 wide)
    scene(1).save(tmp_path / "a.jpg", exif=turned)
    assert shrunk(tmp_path / "a.jpg", tmp_path / "made.webp", tmp_path)
    jails, spawn = [], sandbox.spawn

    async def spying(argv, jail, **kwargs):
        jails.append(jail)
        return await spawn(argv, jail, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spying)
    (cache := tmp_path / "cache").mkdir()
    kept = cache / "files" / "key.webp"
    measured = asyncio.run(thumbs.measure(tmp_path / "a.jpg", kept, tmp_path, cache))
    assert measured == thumbs.fingerprint(kept, cache)
    assert measured == thumbs.fingerprint(tmp_path / "made.webp", tmp_path)
    assert (measured.width, measured.height) == (600, 800)
    [jail] = jails
    read = sandbox.Beneath(tmp_path, tmp_path / "a.jpg", True)
    assert (jail.to, jail.read, jail.write) == (frozenset(), (read,), ())
    (tmp_path / "b.jpg").write_bytes(b"x")
    for name in ("b.jpg", "c.jpg"):
        measuring = thumbs.measure(tmp_path / name, kept.with_stem(name[0]), tmp_path, cache)
        assert asyncio.run(measuring) is None
    assert [p.name for p in kept.parent.iterdir()] == ["key.phash"]


def test_a_files_whole_checksum_is_its_alone(tmp_path):
    """A downloaded file's whole checksum, made in a jail: its SHA-256. None for what isn't a file
    of the downloads (a link out of them, or to itself), nor for a pipe (swapped in for a file,
    say: nothing waits on it)."""
    (folder := tmp_path / "downloads" / "x").mkdir(parents=True)
    (folder / "a.mp4").write_bytes(data := os.urandom(300_000))
    (tmp_path / "secret.txt").write_text("not the downloads'")
    (folder / "out.mp4").symlink_to(tmp_path / "secret.txt")
    (folder / "loop.mp4").symlink_to("loop.mp4")
    os.mkfifo(folder / "pipe.mp4")

    def whole(name: str) -> str | None:  # (30 s: a cap, for one that would wait forever)
        return asyncio.run(asyncio.wait_for(sums.whole(tmp_path / "downloads", f"x/{name}"), 30))

    assert whole("a.mp4") == hashlib.sha256(data).hexdigest()
    assert [whole(name) for name in ("out.mp4", "loop.mp4", "pipe.mp4")] == [None] * 3


def test_what_ffmpeg_began_of_a_clip_is_gone_as_its_stopped(tmp_path, monkeypatch):
    """What FFmpeg had begun to write of a clip and its frames, cutting it or reading its frames
    from it, is taken away as FFmpeg is stopped (it took too long, or what asked for the clip no
    longer does)."""
    (kept := tmp_path / "cache").mkdir()

    async def stopped(name: str, *args: str, url: str, root: Path, output: object) -> None:
        for begun in [Path(arg) for arg in args if arg.startswith(f"{kept}/v-")]:
            begun.write_bytes(b"begun")  # (the clip's, and its frames')
        raise TimeoutError(f"{name} took more than 0 s")

    monkeypatch.setattr(previews, "_run", stopped)
    with pytest.raises(TimeoutError):
        asyncio.run(previews.cut(f"file:{tmp_path / 'v'}", 0.0, kept / "v.mp4", tmp_path, kept))
    with pytest.raises(TimeoutError):
        asyncio.run(previews.grays(kept / "v.mp4", kept))
    assert list(kept.iterdir()) == []


async def test_fingerprints_and_checksums_under_way_stop_with_their_loop():
    """Those under way (as many at once as Settings says) stop as their loop does (dl-ui stopping,
    say): they aren't waited for."""
    crew, under_way, both = fingerprints.Crew(lambda: 2), [], asyncio.Event()

    async def work() -> None:
        under_way.append(asyncio.current_task())
        if len(under_way) == 2:
            both.set()
        await asyncio.Event().wait()  # (till it's stopped)

    async def loop() -> None:
        async with crew:
            crew.go(work())
            crew.go(work())
            await crew.room()  # (none: two are under way)

    looping = asyncio.create_task(loop())
    await both.wait()
    looping.cancel()
    await asyncio.wait_for(asyncio.gather(looping, return_exceptions=True), 5)
    assert [task.cancelled() for task in under_way] == [True, True] and not crew.busy


async def test_files_are_compared_anew_as_settings_change_and_as_they_come_and_go(monkeypatch):
    """Settings changed, every file is compared anew, a slice at a time (in a new index, first,
    where their fingerprints' parts change); files that come and go meanwhile are compared as they
    are then: in the end, their copies are those the new rules make."""
    monkeypatch.setattr(copies, "SLICE", -1)  # (a file at a time)
    files = prints(random.Random(7), 60)
    manager = SimpleNamespace(tasks=tasks.Tasks(None))
    mine, rules = copies.Copies(manager), alike.Rules(overall=0.6, picture_apart=10)

    def shown(p: alike.Print, there: bool) -> None:
        if there:
            mine._from_jobs[p.key] = p
        else:
            del mine._from_jobs[p.key]
        mine._show(p.key)

    for p in files[:50]:
        shown(p, True)
    mine.choose(rules)
    await asyncio.sleep(0)
    assert mine._indexing is not None  # (its new index begun)
    for p in files[50:]:
        shown(p, True)
    for p in files[:5]:
        shown(p, False)
    await mine._rematching
    kept = files[5:]
    assert set(mine.index.prints) == {p.key for p in kept} and mine._indexing is None

    def copies_of(p: alike.Print) -> set[str]:
        return {
            q.key for q in kept if q != p and (a := alike.compare(p, q, rules)) and a.copy(rules)
        }

    found = {key: set(them) for key, them in mine.pairs.items() if them}
    assert found == {p.key: them for p in kept if (them := copies_of(p))}


def test_a_clips_frames_fingerprinted_twice_at_once_end_quietly(tmp_path, monkeypatch):
    """A clip cut again as its frames are still being fingerprinted: whichever run ends first,
    the later one is among the running tasks while it's under way, and neither after; nothing
    fails."""
    clip, gates = tmp_path / "v.mp4", []

    async def frames(clip: Path, root: Path, start: float) -> None:
        gates.append(gate := asyncio.Event())
        await gate.wait()

    monkeypatch.setattr(thumbs, "_frames", frames)

    async def twice(order: list[int]) -> tuple[list[dict], list[int | None]]:
        failed: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _, said: failed.append(said))
        gates.clear()
        runs = []
        for _ in range(2):
            thumbs.frames_later(clip, tmp_path, 0.0, "v.mp4")
            runs.append(thumbs.framing()[clip].task)
        await asyncio.sleep(0)  # (both begun)
        shown = []
        for n in order:
            gates[n].set()
            await runs[n]
            under_way = thumbs.framing().get(clip)
            shown.append(None if under_way is None else runs.index(under_way.task))
        return failed, shown

    assert asyncio.run(twice([1, 0])) == ([], [None, None])
    assert asyncio.run(twice([0, 1])) == ([], [1, None])


def test_a_clips_frames_are_fingerprinted_once_its_cut(tmp_path):
    """A clip's frames, FRAME_RATE a second, are left beside it as it's cut (FFmpeg's raw gray
    pixels), to be fingerprinted after (``keep_frames``): as from the video itself at those
    moments, each once, and whether the clip is from its start; then they're gone. None with
    nothing in them (a black screen); none at all for a clip from past the video's end."""
    for name, source in (("v.mp4", "testsrc"), ("black.mp4", "color=c=black")):
        (tmp_path / name).write_bytes(video(20, source=source))
    (kept := tmp_path / "cache").mkdir()

    def cut(name: str, start: float) -> bool:
        clip = kept / f"{name}-{start}.mp4"
        if not asyncio.run(previews.cut(f"file:{tmp_path / name}", start, clip, tmp_path, kept)):
            return False
        assert clip.with_suffix(".gray").exists() and not clip.with_suffix(".phash").exists()
        return previews.keep_frames(clip, kept, start)

    assert cut("v.mp4", 4.0) and cut("v.mp4", 0.0) and cut("black.mp4", 4.0)
    assert not cut("v.mp4", 30.0)
    tiny = ["-vf", "fps=4,scale=32:32:flags=area,format=gray", "-f", "rawvideo", "-"]

    def frames(start: float) -> tuple[int, ...]:
        at = ["-ss", f"{start:.2f}", "-i", str(tmp_path / "v.mp4"), "-t", "2", *tiny]
        said = subprocess.run(["ffmpeg", "-v", "error", *at], capture_output=True).stdout
        looks = (alike.looks_of(said[n : n + 1024]) for n in range(0, len(said), 1024))
        return tuple(dict.fromkeys(f for f in looks if f is not None))

    def kept_of(clip: str) -> tuple[bool, tuple[int, ...]] | None:
        return previews.frames_of(kept / f"{clip}.phash", kept)

    assert kept_of("v.mp4-4.0") == (False, frames(4.0)) and len(frames(4.0)) > 1
    assert kept_of("v.mp4-0.0") == (True, frames(0.0)) and kept_of("black.mp4-4.0") is None
    assert sorted(p.name for p in kept.iterdir()) == [
        "black.mp4-4.0.mp4",
        "black.mp4-4.0.phash",
        "v.mp4-0.0.mp4",
        "v.mp4-0.0.phash",
        "v.mp4-4.0.mp4",
        "v.mp4-4.0.phash",
    ]


async def test_a_downloaded_files_picture_is_made_from_it(tmp_path):
    """A downloaded picture's own picture is the file itself, shrunk; a video's, a frame of it
    (from its start, if its site said it was longer than it is); anything else has none."""
    shot = tmp_path / "shot.png"
    Image.new("RGB", (1600, 1200), "blue").save(shot)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(video(4))
    notes = tmp_path / "notes.zip"
    notes.write_bytes(b"PK\x03\x04 not a picture")
    assert await thumbs._make(shot, tmp_path / "a.webp", None, tmp_path, tmp_path)
    assert await thumbs._make(clip, tmp_path / "b.webp", 4.0, tmp_path, tmp_path)
    assert await thumbs._make(
        clip, tmp_path / "c.webp", 600.0, tmp_path, tmp_path
    )  # past its end: start
    assert not await thumbs._make(notes, tmp_path / "d.webp", None, tmp_path, tmp_path)
    with Image.open(tmp_path / "a.webp") as image:
        assert image.size == (720, 540) and image.convert("RGB").getpixel((5, 5))[2] > 200
    with Image.open(tmp_path / "b.webp") as image:
        assert image.size == (320, 240)  # (not made bigger)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "a.phash",
        "a.webp",
        "b.phash",
        "b.webp",
        "c.phash",
        "c.webp",
        "clip.mp4",
        "notes.zip",
        "shot.png",
    ]  # (no frames left behind)


def test_pictures_never_make_the_download_folder(tmp_path):
    """A picture that's kept as its download doesn't make the download folder in place of a volume
    that isn't mounted: the queue waits for it to be back."""
    downloads = tmp_path / "nas" / "downloads"
    folder = downloads / "site" / "album"
    with pytest.raises(FileNotFoundError):
        thumbs.makedirs(folder, downloads, own=False)
    assert not downloads.exists()
    downloads.mkdir(parents=True)
    thumbs.makedirs(folder, downloads, own=False)
    assert folder.is_dir()


@pytest.mark.asyncio
async def test_proxy_moved_evicts_cached_sources_and_video_frame_quota_msg(tmp_path):
    """proxy_moved evicts idle _sources, bumps _profile_gen; _video_frame formats ISO quota."""
    from dlui.events import EventBus
    from dlui.store import Job, Store

    downloads = tmp_path / "downloads"
    config = tmp_path / "config"
    downloads.mkdir()
    config.mkdir()
    db = Database(config / "dlui.db")
    await db.connect()
    try:
        store = Store(db)
        settings = Settings(download_dir=downloads, config_dir=config, cache_dir=tmp_path / "cache")
        mgr = JobManager(settings, store, default_registry(), EventBus())
        old = ProxyProfile("p1", "P1", "http://10.0.0.1:8080")
        job = Job(
            id="j1",
            url="https://example.com/v",
            requested_tool="ytdlp",
            tool="ytdlp",
            proxy_id="p1",
        )
        await store.add_job(job)
        mgr.pictures._sources[("j1", "k1")] = (9999999999.0, Media("https://cdn.example/old-ip"))
        await mgr.proxy_moved(old)
        assert ("j1", "k1") not in mgr.pictures._sources
        assert mgr.pictures._profile_gen["p1"] == 1

        # _video_frame raises OSError (not ValueError) when quota_until is an ISO timestamp
        await mgr.quotas.note("p1", "2099-01-01T00:00:00+00:00")
        mega_tool = mgr.registry.get("megatools")
        ctx = RunContext(
            url="https://mega.nz/file/abc#key",
            download_dir=downloads,
            config_dir=config,
            job_dir=config / "jobs" / "j1",
            kept_dir=tmp_path / "cache",
            proxy=old,
        )
        with pytest.raises(OSError, match="2099-01-01T00:00:00"):
            await mgr.pictures._video_frame(
                job, mega_tool, ctx, Item("k1", "v.mp4"), downloads / "x.webp"
            )
    finally:
        await db.close()


async def test_kill_reaps_subprocess_with_paused_stdout():
    """Killing a subprocess whose unread stdout filled past StreamReader's pause threshold
    (> 128 KiB) closes its pipes so ``await proc.wait()`` finishes instead of deadlocking."""
    script = (
        "import sys, time; "
        "sys.stdout.buffer.write(b'x' * 300000); "
        "sys.stdout.buffer.flush(); "
        "time.sleep(30)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert len(await proc.stdout.read(1000)) == 1000
    transport = getattr(proc.stdout, "_transport", None)
    for _ in range(100):
        if transport and not transport.is_reading():
            break
        await asyncio.sleep(0.02)
    assert transport and not transport.is_reading()
    await asyncio.wait_for(sandbox.kill(proc), 5.0)
    assert proc.returncode is not None
