"""Files' ends, fetched as they download (Settings' File ends): where a file's end is, by its
format (``media.ends``), and a run's fetching each beside its tool, kept till it's whole
(``queue.ends``)."""

from __future__ import annotations

import concurrent.futures
import functools
import io
import os
import struct
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dlui.downloaders import Item, JobState, RunContext
from dlui.downloaders.curl import Curl
from dlui.downloaders.cyberdl import Cyberdl
from dlui.downloaders.megatools import Megatools
from dlui.downloaders.opendir import OpenDirectory
from dlui.errors import UserError
from dlui.jail import sandbox
from dlui.media import ends, previews
from dlui.queue import ends as queue_ends
from tests.conftest import wait_job, wait_until
from tests.support.mega import b64
from tests.support.servers import video


def reader(data: bytes, have: int | None = None) -> ends.Read:
    """A reader of ``data``, as far as its first ``have`` bytes are downloaded (all of them)."""
    have = len(data) if have is None else have
    return lambda at, size: data[at : min(at + size, have)]


def fetched(data: bytes) -> tuple[int, int] | None:
    """Where a file's end is, from where to where, as ``ends`` finds it and checks each part of it
    that would come; None if it needs none."""
    read = reader(data)
    if not (found := ends.first(read)):
        return None
    kind, part = found
    for _ in range(2):
        start = part.start if part.start is not None else max(0, len(data) - (part.last or 0))
        stop = part.stop or len(data)
        if (part := ends.then(kind, read, data[start:stop], start, len(data))) is None:
            return start, stop
    raise AssertionError("more than two parts")


@functools.cache
def matroska(seconds: int) -> bytes:
    """A real Matroska video, as FFmpeg writes one: its cues at its end."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "video.mkv")
        argv = ["ffmpeg", "-v", "error", "-f", "lavfi"]
        argv += ["-i", f"testsrc=duration={seconds}:size=320x240:rate=25", "-c:v", "libx264"]
        subprocess.run([*argv, "-preset", "ultrafast", "-g", "25", out], check=True)
        with open(out, "rb") as file:
            return file.read()


def zipped(files: int, big: int = 0, zip64: bool = False) -> tuple[bytes, int]:
    """A zip of ``files`` small files (and one of ``big`` bytes first, if any), and where its list
    of them begins; with ``zip64``, its end as a Zip64's."""
    out = io.BytesIO()
    limit = zipfile.ZIP_FILECOUNT_LIMIT
    zipfile.ZIP_FILECOUNT_LIMIT = 1 if zip64 else limit  # (fewer files than that: as Zip64)
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
            if big:
                archive.writestr("big.bin", os.urandom(big))
            for n in range(files):
                archive.writestr(f"a folder with a long name/file number {n:05}.txt", b"x")
            listed = archive.start_dir
    finally:
        zipfile.ZIP_FILECOUNT_LIMIT = limit
    return out.getvalue(), listed


def number(value: int) -> bytes:
    """A 7z number: its first byte's first bits say how many bytes follow it."""
    extra = next(n for n in range(9) if n == 8 or value < 1 << 7 * (n + 1))
    if extra == 8:
        return b"\xff" + value.to_bytes(8, "little")
    first = (0xFF << (8 - extra)) & 0xFF | value >> 8 * extra
    return bytes([first]) + (value & ((1 << 8 * extra) - 1)).to_bytes(extra, "little")


def seven_zip(header: bytes, before: bytes = b"") -> bytes:
    """A 7z: its start header, what's ``before`` its header (its packed files), its ``header``."""
    said = struct.pack("<QQI", len(before), len(header), zlib.crc32(header))
    start = b"7z\xbc\xaf\x27\x1c\x00\x04" + struct.pack("<I", zlib.crc32(said)) + said
    return start + before + header


def vint(value: int) -> bytes:
    """A RAR 5 number: 7 bits a byte, the lowest first."""
    out = bytearray()
    while True:
        out.append(value & 0x7F | (0x80 if value > 0x7F else 0))
        value >>= 7
        if not value:
            return bytes(out)


def rar_block(kind: int, body: bytes = b"", extra: bytes = b"") -> bytes:
    """A RAR 5 block's head: its type, flags (an extra area, if any), the rest, and the area."""
    head = vint(kind) + vint(1 if extra else 0) + (vint(len(extra)) if extra else b"")
    head += body + extra
    size = vint(len(head))
    return struct.pack("<I", zlib.crc32(size + head)) + size + head


def rar(quick: bool = True, recovery: bool = True) -> tuple[bytes, int, int]:
    """A RAR 5 archive, and where its quick open block and recovery record are: its main header
    says where, in a locator (``quick``; ``recovery`` too)."""
    files, opened, record = os.urandom(5000), rar_block(3, b"QO"), rar_block(3, b"RR" * 300)
    at = after = 0
    for _ in range(4):  # (how long its main header is goes by the places it says)
        said = 1 | (2 if recovery else 0)
        locator = vint(1) + vint(said) + vint(at) + (vint(after) if recovery else b"")
        main = rar_block(1, vint(0), extra=vint(len(locator)) + locator if quick else b"")
        at = len(main) + len(files)
        after = at + len(opened)
    data = b"Rar!\x1a\x07\x01\x00" + main + files + opened + record + rar_block(5)
    return data, 8 + at, 8 + after


def flac(biggest: int) -> bytes:
    """A FLAC file whose frames are ``biggest`` bytes at most (0: not known), 16-bit stereo."""
    info = struct.pack(">HH", 4096, 4096) + bytes(3) + biggest.to_bytes(3, "big")
    info += ((44100 << 44) | (1 << 41) | (15 << 36) | 10**6).to_bytes(8, "big") + bytes(16)
    return b"fLaC\x80" + (34).to_bytes(3, "big") + info + bytes(100_000) + b"\xff\xf8" + bytes(9)


def test_a_files_kind_goes_by_its_name():
    assert [ends.group(n) for n in ("a.MP4", "b.opus", "c.cbz", "d.7z", "e.mp3", "f")] == [
        "videos",
        "audio",
        "archives",
        "archives",
        None,
        None,
    ]


def test_an_mp4s_end_is_its_index_after_what_it_plays():
    data = video(4, index_last=True)
    start, stop = fetched(data)
    assert data[start + 4 : start + 8] == b"moov" and stop == len(data)
    assert fetched(video(4)) is None  # its index first: nothing to fetch
    with pytest.raises(ends.Later):  # (where what it plays ends isn't there yet)
        ends.first(reader(data, 20))
    with pytest.raises(ValueError, match="no index"):  # (another file by now)
        ends.then("mp4", reader(data), bytes(len(data) - start), start, len(data))


def test_a_matroskas_end_is_its_cues_where_its_seek_head_says(monkeypatch):
    data = matroska(4)
    assert ends.first(reader(data)) is None  # (cues near its start: they come with it)
    monkeypatch.setattr(ends, "HEAD", 4096)
    start, stop = fetched(data)
    assert data[start : start + 4] == b"\x1c\x53\xbb\x6b" and stop == len(data)
    with pytest.raises(ends.Later):
        ends.first(reader(data, 30))
    with pytest.raises(ValueError, match="no cues"):
        ends.then("matroska", reader(data), data[start + 1 :], start + 1, len(data))


@pytest.mark.parametrize(
    ("data", "last"),
    [
        (b"OggS" + bytes(200_000) + b"OggS" + bytes(100), 27 + 255 + 255 * 255),
        (flac(1234), 2 * 1234),
        (flac(0), 2 * (4096 * 2 * 2 + 64)),  # (as big as a frame can be, its heads too)
    ],
)
def test_an_oggs_or_flacs_end_is_its_last_page_or_frame(data, last):
    assert fetched(data) == (len(data) - last, len(data))
    kind = ends.first(reader(data))[0]
    with pytest.raises(ValueError, match="at the end"):
        ends.then(kind, reader(data), bytes(last), len(data) - last, len(data))


def test_a_flacs_end_waits_for_its_streams_info():
    with pytest.raises(ends.Later):
        ends.first(reader(flac(1234), 30))


@pytest.mark.parametrize(
    ("files", "big", "zip64"),
    [(3, 200_000, False), (2000, 200_000, False), (2000, 0, True), (3, 0, True)],
)
def test_a_zips_end_is_its_list_of_files(files, big, zip64):
    """Its very end says where its list is: fetched first, then the rest of its list, if it's
    longer (a Zip64's too)."""
    data, listed = zipped(files, big, zip64)
    last = max(0, len(data) - 65_557)  # (its end, with the longest comment it could have)
    assert fetched(data) == (listed if listed < last else last, len(data))
    with pytest.raises(
        ValueError, match="no end of central directory record"
    ):  # (cut short: changed)
        ends.then("zip", reader(data), data[last:-1], last, len(data) - 1)


def test_a_7zs_end_is_its_header_where_its_start_header_says():
    plain = seven_zip(b"\x01" + bytes(50), os.urandom(70_000))
    assert fetched(plain) == (len(plain) - 51, len(plain))
    # Packed, its header says where what it's packed in is: that too
    packed = 500
    files = os.urandom(70_000)
    header = b"\x17\x06" + number(len(files)) + b"\x01\x09" + number(packed) + b"\x00\x00"
    data = seven_zip(header, files + os.urandom(packed))
    assert fetched(data) == (32 + len(files), len(data))
    with pytest.raises(ends.Later):
        ends.first(reader(data, 20))
    start = len(data) - len(header)
    with pytest.raises(ValueError, match="no 7z header"):  # (its CRC isn't right)
        ends.then("7z", reader(data), header[:-1] + b"\x01", start, len(data))
    assert ends.first(reader(seven_zip(b""))) is None  # (empty)


def test_a_rars_end_is_its_quick_open_block_where_its_locator_says():
    data, opened, record = rar()
    assert fetched(data) == (opened, record)  # (not its recovery record, after it)
    data, opened, _ = rar(recovery=False)
    assert fetched(data) == (opened, len(data))
    with pytest.raises(ValueError, match="quick open"):
        ends.then("rar", reader(data), data[opened + 1 :], opened + 1, len(data))
    with pytest.raises(ends.Later):
        ends.first(reader(data, 12))
    assert ends.first(reader(rar(quick=False)[0])) is None  # its list is spread through it
    assert ends.first(reader(b"Rar!\x1a\x07\x00" + bytes(100))) is None  # (RAR 4's: so too)


def test_other_files_need_no_end():
    for data in (b"ID3\x04" + bytes(100), b"\xff\xfb" + bytes(100), bytes(100)):
        assert ends.first(reader(data)) is None


def test_an_mp4_with_its_index_last_or_an_ogg_doesnt_play_without_its_end():
    """The others do (and aren't kept waiting for it)."""
    needs = video(4, index_last=True), b"OggS" + bytes(100)
    assert all(ends.plays_with(reader(data)) for data in needs)
    others = video(4), matroska(4), flac(9000), b"ID3\x04" + bytes(100)
    assert not any(ends.plays_with(reader(data)) for data in others)


# --- a run's files' ends, fetched beside its tool -------------------------------------------------


class Tool:
    """A stand-in for a run's tool: its file as far as it has it (``partial``), whether its site
    counts what it sends against a quota, and how often its file's source was asked for."""

    one_connection = False

    def __init__(self, partial: Path | None, quota: bool = False) -> None:
        self.file, self.quota, self.asked = partial, quota, 0

    def partial(self, ctx: object, item: Item, state: JobState) -> str | None:
        return str(self.file) if self.file and self.file.exists() else None

    def named(self, path: str, url: str, item: Item) -> str:
        return item.name

    async def file_source(self, *args: object) -> None:
        self.asked += 1


def stand_in(root: Path, tool: Tool, name: str, over_quota: bool = False) -> queue_ends.Ends:
    """A run's ends, its tool on a file of ``name`` (``tool``'s, in ``root``)."""
    quotas = SimpleNamespace(until=lambda _: "soon" if over_quota else None, note=AsyncMock())
    store = SimpleNamespace(undone=AsyncMock(return_value=[Item("k", name)]))
    run = SimpleNamespace(
        manager=SimpleNamespace(store=store, quotas=quotas, options=lambda job: job.options),
        settings=SimpleNamespace(download_dir=root, previews_dir=root / ".dl-ui"),
        job=SimpleNamespace(id="j", proxy_id="direct", options={}),
        tool=tool,
        ctx=SimpleNamespace(url="https://a.example/"),
        state=JobState(stats={"downloading": ["k"]}),
    )
    return queue_ends.Ends(run)


async def test_a_files_end_is_fetched_where_settings_and_its_format_say(tmp_path, monkeypatch):
    """Of a kind Settings has (of a site with a quota, with its MEGA too, and not while that's
    used up), as big as it lets one be, and that its format says it needs: what says isn't
    downloaded yet, looked at again; nothing asked of its site otherwise."""
    data = video(4, index_last=True)
    for name, have in (("last.mp4", 10_000), ("short.mp4", 20), ("first.mp4", 10_000)):
        (tmp_path / name).write_bytes((video(4) if name == "first.mp4" else data)[:have])

    async def fetched(choice: previews.Choice, tool: Tool, name: str = "clip.mp4", **of) -> object:
        monkeypatch.setattr(previews, "chosen", choice)
        return await stand_in(tmp_path, tool, name, **of)._fetched("k")

    last, megas = Tool(tmp_path / "last.mp4"), Tool(tmp_path / "last.mp4", quota=True)
    assert await fetched(previews.Choice(ends_videos=False), last) is None
    assert await fetched(previews.Choice(), last, "clip.mp3") is None  # (none of Settings' kinds)
    assert await fetched(previews.Choice(), megas) is None  # (MEGA's)
    mega = previews.Choice(ends_quota=True)
    assert await fetched(mega, megas, over_quota=True) is None
    first = Tool(tmp_path / "first.mp4")
    assert await fetched(previews.Choice(), first) is None  # (its index first)
    assert last.asked == megas.asked == first.asked == 0
    later = queue_ends._LATER
    assert await fetched(previews.Choice(), Tool(tmp_path / "short.mp4")) is later
    assert await fetched(previews.Choice(), Tool(None)) is later  # (no file yet)
    assert await fetched(mega, megas) is None and megas.asked == 1  # (no source, as asked)
    assert await fetched(previews.Choice(), last) is None and last.asked == 1
    (tmp_path / "a.flac").write_bytes(flac(1_000_000))
    song = Tool(tmp_path / "a.flac")  # (its end: twice that)
    assert await fetched(previews.Choice(ends_most=1), song, "a.flac") is None and not song.asked
    assert await fetched(previews.Choice(ends_most=2), song, "a.flac") is None and song.asked == 1


def test_a_videos_sound_isnt_taken_for_its_picture(tmp_path):
    """yt-dlp has a video's two files one after the other, both known as that video: the first's end
    goes as it's on the second."""
    its = stand_in(tmp_path, Tool(None), "clip.mp4")
    its.run.state.notes["writing"] = ["k"], "a.f1.mp4.part"
    its.look()
    its.kept["k"] = queue_ends.End(tmp_path / "end", 1, 2, False)
    its.look()
    assert its.kept
    its.run.state.notes["writing"] = ["k"], "a.f2.m4a.part"
    its.look()
    assert not its.kept


async def test_a_files_end_that_its_tool_doesnt_find_isnt_fetched(tmp_path):
    """Its lookup fails (MEGA's, say): the server log says so, and nothing else comes of it."""
    (tmp_path / "x.mp4").write_bytes(video(4, index_last=True)[:10_000])
    tool = Tool(tmp_path / "x.mp4")
    tool.file_source = AsyncMock(side_effect=UserError("Could not list the files"))
    run_ends = stand_in(tmp_path, tool, "x.mp4")
    await run_ends._fetch("k")
    assert tool.file_source.await_count == 1 and not run_ends.kept


async def test_any_file_a_run_is_on_comes_from_where_its_tool_fetches_it(tmp_path):
    """Not its videos alone (as their clips do): any file, asked for as its run asks for it."""
    link = "https://me:s3cret@files.test/folder/"
    ctx = RunContext(link, tmp_path, tmp_path, tmp_path, proxy=None)
    zipped = Item("k", "a.zip", url="https://files.test/folder/a.zip")

    async def source(tool, item: Item = zipped, options: dict | None = None):
        return await tool.file_source(item, options or {}, ctx, AsyncMock())

    for tool in (OpenDirectory(), Cyberdl()):
        assert (await source(tool)).url == zipped.url
        assert await tool.preview_source(zipped, {}, ctx, AsyncMock()) is None  # (no video)
    secret = "".join(str(arg) for arg in (await source(OpenDirectory())).args)
    assert "s3cret" not in secret and (await source(OpenDirectory())).args  # (in a file of its own)
    ctx = RunContext(
        file := "https://me:s3cret@files.test/a.zip", tmp_path, tmp_path, tmp_path, None
    )
    page = {"referer": "https://files.test/page"}
    media = await source(Curl(), Item(file, "a.zip"), page)
    assert (media.url, media.headers) == ("https://files.test/a.zip", {"Referer": page["referer"]})
    assert media.args  # (its link's credentials)
    assert await source(Curl(), Item("another", "a.zip")) is None
    # MEGA's, where MEGA says it is (asked by the job's tool), encrypted
    ctx = RunContext(
        f"https://mega.nz/folder/AbCdEfGh#{b64(bytes(16))}", tmp_path, tmp_path, tmp_path, None
    )
    item = Item("h", "a.zip", data={"key": b64(bytes(32))})
    run = AsyncMock(return_value='[{"g": "https://storage.test/dl/t", "s": 100}]')
    media = await Megatools().file_source(item, {}, ctx, run)
    assert (media.url, media.size) == ("https://storage.test/dl/t", 100) and media.ctr
    assert await Megatools().preview_source(item, {}, ctx, run) is None


async def test_a_part_comes_as_asked_or_not_at_all(file_server, tmp_path):
    """Where it begins, or its last bytes; at most so many bytes; never all of the file, from a
    server that sends no part of it."""
    data = os.urandom(300_000)
    file_server.given["/given/a.bin"] = data
    local = sandbox.Direct(frozenset({"127.0.0.1"}))  # (its server: a site, standing in)
    ctx = RunContext("https://a.b/c", tmp_path, tmp_path, tmp_path, proxy=None, reach=local)

    async def part(part: ends.Part, most: int = 100_000, query: str = "") -> tuple:
        media = previews.Media(file_server.url(f"/given/a.bin{query}"))
        return await previews.fetch_part(media, ctx, part, most)

    assert await part(ends.Part(start=250_000)) == (data[250_000:], 250_000, len(data))
    assert await part(ends.Part(last=1000)) == (data[-1000:], len(data) - 1000, len(data))
    assert await part(ends.Part(start=1000, stop=2000)) == (data[1000:2000], 1000, len(data))
    with pytest.raises(OSError, match="size"):  # (more than that: curl's --max-filesize)
        await part(ends.Part(start=100_000))
    with pytest.raises(previews.Unseekable):
        await part(ends.Part(start=250_000), most=1_000_000, query="?noranges=1")


def test_a_file_done_sooner_has_no_end_fetched(tmp_path):
    run_ends = stand_in(tmp_path, Tool(None), "clip.mp4")
    run_ends.look()  # (on it now)
    run_ends.run.state.stats["downloading"] = []
    run_ends.look()  # (done within AFTER)
    assert not run_ends._fetching


def queued(client, url: str) -> dict:
    res = client.post("/api/jobs", json={"url": url, "tool": "curl", "proxy": "direct"})
    assert res.status_code == 201, res.text
    return res.json()[0]


def kept(settings, job_id: str) -> list[bytes]:
    """The ends kept for a job's files. Files still being written are skipped: safefs writes each
    as a temporary ".dlui-..." file and renames it, so one listed may be gone a moment later."""
    folder = settings.previews_dir / job_id / "ends"
    if not folder.is_dir():
        return []
    return [path.read_bytes() for path in folder.iterdir() if not path.name.startswith(".dlui-")]


def ranges(file_server) -> list[str]:
    """The parts of files its server was asked for."""
    return [headers["Range"] for _, _, headers in file_server.requests if "Range" in headers]


@pytest.mark.integration
def test_a_downloading_videos_end_is_fetched_beside_it_till_its_whole(
    client, settings, file_server, monkeypatch
):
    monkeypatch.setattr(queue_ends, "AFTER", 0)
    data = video(20, index_last=True)
    file_server.given["/given/clip.mp4"] = data
    job = queued(client, file_server.url("/given/clip.mp4?pause=200000"))  # (the rest: later)
    wait_until(lambda: kept(settings, job["id"]))
    [end] = kept(settings, job["id"])
    # (from the start of the block it's in, of 32 KB, as browsers ask for it)
    start = (data.rindex(b"moov") - 4) // 32768 * 32768
    assert end == data[start:] and ranges(file_server) == [f"bytes={start}-"]
    [asked] = [headers for _, _, headers in file_server.requests if "Range" in headers]
    assert asked["Accept"].startswith("video/")  # (as a player asks)
    file_server.held.set()
    assert wait_job(client, job["id"])["status"] == "completed"
    wait_until(lambda: not kept(settings, job["id"]))


@pytest.mark.integration
@pytest.mark.parametrize("then", ["the rest comes", "it stops"])
def test_a_video_still_downloading_is_sent_as_all_of_it(client, file_server, then):
    """One that doesn't play without its end has that fetched as it's opened, and says how big it's
    to be: asked for as that big, what's there of it comes, and its end, and what's still to come as
    it does (cut short as its download stops); what's further on is refused, not waited for."""
    data = video(20, index_last=True)
    file_server.given["/given/clip.mp4"] = data
    job = queued(client, file_server.url("/given/clip.mp4?pause=200000"))
    url, said = "/api/files/127.0.0.1/clip.mp4", {}

    def opened() -> bool:
        said.update(client.head(url).headers)
        return said.get("cache-control") == "no-store"

    def part(start: int, stop: int | None = None):
        wanted = f"bytes={start}-{'' if stop is None else stop - 1}"
        return client.get(url, params={"size": len(data)}, headers={"Range": wanted})

    wait_until(opened)
    # (at once: not once it has been downloading for 5 s)
    assert (said["x-whole"], said["x-end"]) == (str(len(data)), "needed")
    for start, stop in ((100, 1000), (len(data) - 9000, None)):
        res = part(start, stop)
        assert (res.status_code, res.content) == (206, data[start:stop])
    assert part(300_000).status_code == 409
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        rest = pool.submit(part, 150_000)
        assert not concurrent.futures.wait([rest], 0.5).done
        if then == "it stops":
            client.post(f"/api/jobs/{job['id']}/pause")
            come = rest.result(10).content
            assert come and data[150_000:200_000].startswith(come)
            return
        file_server.held.set()
        res = rest.result(10)
    assert (res.status_code, res.content) == (206, data[150_000:])
    assert wait_job(client, job["id"])["status"] == "completed"
    assert part(0).headers["etag"] == res.headers["etag"]  # (the same file, to its player)


@pytest.mark.integration
@pytest.mark.parametrize("tool", ["ytdlp", "gallerydl"])
def test_its_end_comes_whichever_tool_it_is(client, file_server, tool):
    """What a file is says whether its end's fetched, not what downloads it (the other tools' are
    in their own tests)."""
    data = video(20, index_last=True)
    file_server.given["/given/clip.mp4"] = data
    link = {"url": file_server.url("/given/clip.mp4?pause=200000"), "tool": tool, "proxy": "direct"}
    job = client.post("/api/jobs", json=link).json()[0]
    items = f"/api/jobs/{job['id']}/items"
    wait_until(lambda: client.get(items).json())
    url = f"{items}/{client.get(items).json()[0]['idx']}/file"
    wait_until(lambda: client.head(url).headers.get("x-whole") == str(len(data)))
    res = client.get(url, params={"size": len(data)}, headers={"Range": "bytes=-9000"})
    assert (res.status_code, res.content) == (206, data[-9000:])
    file_server.held.set()
    assert wait_job(client, job["id"])["status"] == "completed"


@pytest.mark.integration
def test_a_downloading_zips_list_is_fetched_where_its_end_says(
    client, settings, file_server, monkeypatch
):
    monkeypatch.setattr(queue_ends, "AFTER", 0)
    data, listed = zipped(2000, 400_000)
    file_server.given["/given/many.zip"] = data
    job = queued(client, file_server.url("/given/many.zip?pause=300000"))
    wait_until(lambda: kept(settings, job["id"]))
    assert kept(settings, job["id"]) == [data[listed:]]
    assert ranges(file_server) == ["bytes=-65557", f"bytes={listed}-"]
    asked = [headers for _, _, headers in file_server.requests if "Range" in headers]
    assert all(headers["Accept"].startswith("text/html") for headers in asked)  # (a link's)
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_job(client, job["id"])["status"] == "cancelled"
    wait_until(lambda: not kept(settings, job["id"]))  # (its tool stopped)
