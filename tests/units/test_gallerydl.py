"""gallery-dl: its command lines, the files it lists, and what its output says."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from gallery_dl.config import interpolate, load

from dlui.downloaders import Item, RunContext, default_registry, gallerydl
from dlui.downloaders.base import JobState, told
from dlui.jail import sandbox
from dlui.jail.sandbox import Secret
from dlui.proxies import ProxyProfile, scrubbed_env
from dlui.queue.commands import logged_command
from tests.units.common import GDL, SOCKS, YT, ctx, flag, left, runner, secret, values


def gallerydl_proxy(argv: list[str]) -> Any:
    """gallery-dl's proxy, from its config file of the profile's."""
    return json.loads(secret(argv, "-c"))["proxy"]


def test_gallerydl_command(tmp_path):
    # (a range, and Skip videos, as before 3.4: gone, as the file picker chooses files instead;
    # and a download archive: a file on disk is skipped, as gallery-dl does by itself)
    opts = GDL.validate({"range": "1-5", "images_only": True, "archive": True})
    assert opts == GDL.validate({})
    argv = GDL.build_command("https://x.com/u", opts, ctx(tmp_path))
    assert argv[1] == "--config-ignore"
    assert flag(argv, "-d") == str(tmp_path / "dl")
    assert "--range" not in argv and "--download-archive" not in argv
    assert not (tmp_path / "job" / "selection.json").exists()  # (no filter: all of them)
    assert "recursive=true" in values(argv, "-o")  # (a folder's subfolders, always)
    assert gallerydl_proxy(argv) is None  # Direct overrides config files
    assert "metadata-path=_path" in argv  # the files' keys need it
    argv = GDL.build_command("https://x.com/u", opts, ctx(tmp_path, SOCKS))
    assert gallerydl_proxy(argv) == SOCKS.url


def test_gallerydl_lists_what_it_downloaded_from_disk(tmp_path):
    """A finished gallery's files as gallery-dl's record of them and the disk have them, with
    nothing run: those there, each once, in the order they came, found by their names sans
    extension (a dot in one too), named from the folder they share and as big as they are; not
    those deleted since (nor one only begun), and those gone, by their keys. Downloaded videos'
    clips are cut from them."""
    c = ctx(tmp_path)
    assert GDL.downloaded_items(c) is None  # no record: its listing is found
    folder = c.download_dir / "site" / "Some gallery"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "a.png").write_bytes(b"x" * 5)
    (folder / "b.v2.jpg").write_bytes(b"x" * 3)
    (folder / "c.mp4.part").write_bytes(b"x")
    (folder / "d.mp4").write_bytes(b"x" * 7)
    (folder / "not-its.jpg").write_bytes(b"x")
    keys = ["sub/a", "b.v2", "sub/a", "c", "deleted", "d"]
    (c.job_dir / "done.txt").write_text("".join(f"site/Some gallery/{key}\n" for key in keys))
    GDL.note_gone(JobState(), c, "site/Some gallery/gone", "404 Not Found")
    items = GDL.downloaded_items(c)
    assert [(i.key[18:], i.name, i.size, i.done, i.gone) for i in items] == [
        ("sub/a", "sub/a.png", 5, True, None),
        ("b.v2", "b.v2.jpg", 3, True, None),
        ("d", "d.mp4", 7, True, None),
        ("gone", "gone", None, False, "404 Not Found"),
    ]
    assert GDL.paths(c, items[:3]) == {
        i.key: str(c.download_dir / i.key[:5] / "Some gallery" / i.name) for i in items[:3]
    }
    assert GDL.listing_title(items, c) == "Some gallery"
    assert GDL.previews(items[2]) and not GDL.previews(items[0])  # a video, downloaded
    assert asyncio.run(GDL.preview_source(items[2], {}, c, run=None)) is None  # (not fetched)
    assert not GDL.previews(replace(items[2], done=False))  # deleted, with no link to it


def test_how_fast_gallerydl_goes(tmp_path, monkeypatch):
    """From how its files grow (it doesn't say), smoothed; a file done between two looks
    counts once, from where it was."""
    c, state, clock = ctx(tmp_path), JobState(), [100.0]
    monkeypatch.setattr(gallerydl.time, "monotonic", lambda: clock[0])
    part = c.download_dir / "a.jpg.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    c.selection = [Item("a", "a.jpg", size=10_000)]
    GDL.parse_line("[dlui] a", "out", state, c)

    def look(size: int | None, later: float = 1.0) -> int | None:
        clock[0] += later
        if size is None:
            part.unlink(missing_ok=True)
        else:
            part.write_bytes(b"x" * size)
        GDL.poll(state, c)
        return state.stats.get("speed")

    assert look(1000) is None  # where it starts from
    assert look(3000) == 2000
    assert look(5000) == 2000
    assert look(None) == 2000  # done, but its line not read yet: no change
    (c.download_dir / "a.jpg").write_bytes(b"x" * 8000)
    GDL.parse_line(str(c.download_dir / "a.jpg"), "out", state, c)
    assert look(None) == 1850  # 3000 bytes more in 2 seconds: 1500/s, smoothed
    assert look(None) == 1295  # nothing more: slower


async def test_gallerydl_lists_nothing_where_there_is_nothing(tmp_path):
    async def run(argv: list[str]) -> str:
        return ""

    assert await GDL.list_items("https://k.party/u", GDL.validate({}), ctx(tmp_path), run) == []


async def test_gallerydl_takes_a_password_in_a_file_of_its_own(tmp_path):
    """A protected folder's password, as gallery-dl's --password gives it (top-level: it beats
    any extractor's), in a file in memory of its own, after the user's config: never on its
    command line (any process can read that), nor in the job's log; listing its files too.
    Changed, its files are listed again, and a running download's tool runs again with it."""
    c = ctx(tmp_path)
    (c.config_dir / "gallery-dl").mkdir(parents=True)
    (c.config_dir / "gallery-dl" / "config.json").write_text("{}")
    url = "https://gofile.io/d/AbC123"
    opts = GDL.validate({"password": " hunter2 x "})
    run, calls = runner({url: line_of("gofile/AbC123/a.jpg")})
    assert await GDL.list_items(url, opts, c, run)
    for argv in (GDL.build_command(url, opts, c), calls[0]):
        assert not any("hunter2" in arg for arg in argv) and "hunter2" not in logged_command(argv)
        user = str(c.config_dir / "gallery-dl" / "config.json")
        assert values(argv, "-c") == [user, "<proxy.json>", "<password.json>"]
        given = next(arg for arg in values(argv, "-c") if arg == "<password.json>")
        assert isinstance(given, Secret) and json.loads(given.text) == {"password": "hunter2 x"}
    assert "<password.json>" not in GDL.build_command(url, GDL.validate({}), c)
    spec = next(o for o in GDL.options if o.key == "password")
    assert (spec.secret, spec.advanced) == (True, True)
    assert (GDL.lists_by, GDL.lists_alone) == ({"password", "referer"}, frozenset())


def line_of(path: str) -> str:
    """A file as gallery-dl's listing prints it."""
    info = {"path": path, "url": f"https://x/{path}", "size": 1, "date": None, "duration": None}
    return json.dumps(info | {"image": True}) + "\n"


async def test_gallerydl_lists_and_chooses(tmp_path):
    def line(path, size=None, date=None, duration=None, image=True):
        url = f"https://k.party/data/{path}"
        return json.dumps(locals() | {"url": url}) + "\n"

    # Files are told apart by where gallery-dl saves them: "01.jpg" of two posts are
    # two files, while files saved alike (whatever the extension) are one.
    listed = line("kemono/u/1/01.jpg", 2048, "2026-11-02 10:00:00") + line("kemono/u/2/01.jpg")
    listed += line("kemono/u/2/01.png", 5) + line("kemono/u/2/c.mp4", "big", None, 9.5, False)
    run, calls = runner({"https://k.party/u": listed})
    options = GDL.validate({})
    c = ctx(tmp_path)
    (c.download_dir / "kemono/u/2").mkdir(parents=True)
    (c.download_dir / "kemono/u/2/01.jpeg").write_bytes(b"x" * 77)  # downloaded before
    items = await GDL.list_items("https://k.party/u", options, c, run)
    assert [(i.key, i.name, i.size, i.date, i.duration, i.done) for i in items] == [
        ("kemono/u/1/01", "1/01.jpg", 2048, "2026-11-02T10:00:00+00:00", None, False),
        ("kemono/u/2/01", "2/01.jpg", 77, None, None, True),
        ("kemono/u/2/c", "2/c.mp4", None, None, 9.5, False),
    ]
    assert (items[0].url, items[0].thumb) == ("https://k.party/data/kemono/u/1/01.jpg",) * 2
    assert items[2].thumb is None  # not a picture
    assert "--filter" not in calls[0]  # (videos too)
    assert "recursive=true" in values(calls[0], "-o")  # (a folder's subfolders, as its run)
    assert flag(calls[0], "--print").startswith(r"\fE ")

    c.selection = [Item("it's", "x.jpg"), items[1]]
    argv = GDL.build_command("https://k.party/u", options, c)
    assert flag(argv, "-c") == str(c.job_dir / "selection.json")
    assert "--filter" not in argv  # (the selection's filter, alone)
    expr = json.loads((c.job_dir / "selection.json").read_text())["image-filter"]
    assert expr.startswith("std.os.path.splitext(")
    assert expr.endswith(""" in {"it's", 'kemono/u/2/01'}""")
    assert flag(argv, "--Print-to-file").startswith(r"skip:\fE std.os.path.splitext(")
    prints = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--Print"]
    assert [p.split(":", 1)[0] for p in prints] == ["prepare", "error"]  # the file it is on
    assert all("std.os.path.splitext(" in p for p in prints)  # and one that failed
    (c.job_dir / "done.txt").write_text("kemono/u/2/01\nit's\n")
    assert GDL.done_keys(c) == {"kemono/u/2/01", "it's"}


@pytest.mark.parametrize(
    ("line", "left_out"),  # (how many posts, None: some; and why)
    [
        ("[site][warning] Not allowed to view post 1", (1, "Access denied")),
        ("[site][warning] gallery 1a: deleted", (1, "Removed")),
        (
            "[site][error] gallery 1a: unable to fetch download URL for item 2",
            (1, "Can't read page"),
        ),
        (
            "[site][warning] Skipping post 1 (HttpError: '404 Not Found' for 'https://s.test/1')",
            (1, "Not found"),
        ),
        ("[site][warning] 1: 'Followers only' locked", (1, None)),
        ('[site][warning] "Age-restricted adult content"', (None, "Sign in required")),
        ("[site][warning] Private posts detected! Provide login credentials", (None, "Private")),
        (
            "[site][error] HttpError: '503 Busy' for 'https://s.test/?page=2'",
            (None, "Server error"),
        ),
        ("[site][error] Rate limit exceeded", (None, "Too many requests")),
        # Not what it only does without, nor what the user's config leaves out
        ("[site][warning] 1: Unable to retrieve album metadata (HttpError: '404 Not Found')", None),
        ("[site][warning] Unable to fetch higher-resolution version of a.jpg (1)", None),
        ("[site][warning] Failed to find photo download URL for 1. Retrying in 5 seconds.", None),
        ("[site][warning] Skipping post 1 (feeRequired of 500 > 100)", None),
        ("[site][warning] cookies: .s.test/session expired at 2026-01-01", None),
        ("[site][info] No results for https://s.test/", None),
        ("[config][error] JSONDecodeError when loading 'gallery-dl.conf': Extra data", None),
        ("[download][error] Failed to download 1.jpg", None),  # (a file's own: note_failed)
    ],
)
def test_gallerydl_tells_what_it_left_out(tmp_path, line, left_out):
    """By a line of its log, as it lists a link's files or as it runs."""
    c, state = ctx(tmp_path), JobState()
    GDL.parse_line(line, "err", state, c)
    parts = told(GDL.left_out(c, [line]))
    assert [(part["count"], part["why"]) for part in parts] == ([left_out] if left_out else [])
    assert told(state.left_out) == parts


async def test_gallerydl_files_are_found_as_they_come(tmp_path):
    """Each file as gallery-dl comes to it, as far as the files so far tell: named from the
    folder they share, with its own picture once another has its preview, and downloaded if
    it's there. Once the listing ends, it tells how they all are."""

    def line(path, preview=None):
        url = f"https://k.party/data/{path}"
        meta = {"thumbnail_url": preview} if preview else {}
        info = {"path": path, "url": url, "size": None, "date": None, "duration": None}
        return json.dumps(info | {"image": True, "video": False, "meta": meta})

    post = "https://k.party/thumbnail/post.jpg"  # a preview of two files: their post's
    printed = [line("kemono/u/1/a.jpg", post), line("kemono/u/1/b.jpg", post)]
    printed += [line("kemono/u/1/a.png"), line("kemono/u/2/c.jpg")]  # (a.png: saved as a.jpg)
    c = ctx(tmp_path)
    (c.download_dir / "kemono/u/2").mkdir(parents=True)
    (c.download_dir / "kemono/u/2/c.jpg").write_bytes(b"x" * 9)
    found = []

    async def run(argv, lines):
        for text in printed:  # as gallery-dl comes to them
            await lines(text)
        return "\n".join(printed)

    async def collect(items):
        found.extend((i.key, i.name, i.thumb, i.size, i.done) for i in items)

    items = await GDL.list_items("https://k.party/u", GDL.validate({}), c, run, collect)
    data = "https://k.party/data/kemono/u"
    assert found == [
        ("kemono/u/1/a", "a.jpg", post, None, False),
        ("kemono/u/1/b", "b.jpg", f"{data}/1/b.jpg", None, False),
        ("kemono/u/2/c", "2/c.jpg", f"{data}/2/c.jpg", 9, True),
    ]
    assert [(i.key, i.name, i.thumb, i.size, i.done) for i in items] == [
        ("kemono/u/1/a", "1/a.jpg", f"{data}/1/a.jpg", None, False),
        ("kemono/u/1/b", "1/b.jpg", f"{data}/1/b.jpg", None, False),
        ("kemono/u/2/c", "2/c.jpg", f"{data}/2/c.jpg", 9, True),
    ]


def test_gallerydl_previews():
    """Pictures from the previews gallery-dl tells of, whatever the site, else the files
    themselves: no site's sizes or URLs are built in."""

    def preview(url, image=True, **meta):
        info = {"url": url, "image": image, "video": not image, "meta": meta}
        return gallerydl._preview(info)

    # Metadata that tells of no preview: the picture itself, and none for a video.
    twitter = "https://pbs.twimg.com/media/Ab1?format=jpg&name=orig"
    assert preview(twitter) == twitter
    assert preview("https://i.4cdn.org/g/1712.webm", False) is None
    kemono = "https://n1.kemono.cr/data/ab/cd/f.png"
    assert preview(kemono, thumbnail=True, path="/ab/cd/f.png") == kemono  # a flag, no picture
    # The smallest preview as big as pictures are kept (Reddit's 960 px, a sample), else the
    # biggest (Danbooru's 360 px).
    sizes = [
        {"url": f"https://p.test/{w}.jpg", "width": w, "height": w} for w in (108, 320, 640, 960)
    ]
    reddit = {"preview": {"images": [{"resolutions": sizes}]}, "thumbnail": "nsfw"}
    assert preview("https://i.redd.it/a.jpg", **reddit) == "https://p.test/960.jpg"
    variants = [
        {"type": t, "url": f"https://d.test/{t}", "width": w, "height": w}
        for t, w in (("180x180", 180), ("360x360", 360), ("original", 4000))
    ]
    assert (
        preview("https://d.test/o.png", media_asset={"variants": variants})
        == "https://d.test/360x360"
    )
    booru = {
        "preview_url": "https://b.test/p",
        "preview_width": 150,
        "sample_url": "https://b.test/s",
        "sample_width": 850,
        "sample_height": "1200",
    }
    assert preview("https://b.test/o.jpg", **booru) == "https://b.test/s"
    assert preview("https://ig.test/v.mp4", False, display_url="https://ig.test/c.jpg") == (
        "https://ig.test/c.jpg"
    )
    assert preview("https://x.test/a.jpg") == "https://x.test/a.jpg"  # the picture itself
    assert preview("https://x.test/a.mp4", False, thumbnail=False) is None


async def test_gallerydl_shared_previews_are_the_posts(tmp_path):
    """A preview that several files have is their post's, not theirs."""

    def line(path, thumb):
        url = f"https://r.test/{path}"
        meta = {"thumbnail": thumb}
        return (
            json.dumps(
                {
                    "path": path,
                    "url": url,
                    "size": None,
                    "date": None,
                    "duration": None,
                    "image": True,
                    "video": False,
                    "meta": meta,
                }
            )
            + "\n"
        )

    listed = line("g/1/a.jpg", "https://r.test/post.jpg") + line(
        "g/1/b.jpg", "https://r.test/post.jpg"
    )
    listed += line("g/2/c.jpg", "https://r.test/own.jpg")
    run, _ = runner({"https://r.test/g": listed})
    items = await GDL.list_items("https://r.test/g", GDL.validate({}), ctx(tmp_path), run)
    assert [i.thumb for i in items] == [
        "https://r.test/g/1/a.jpg",
        "https://r.test/g/1/b.jpg",
        "https://r.test/own.jpg",
    ]


def test_gallerydl_looks_up_sizes(tmp_path):
    c = ctx(tmp_path, SOCKS, cookies=tmp_path / "cookies.txt")
    items = [
        Item("a", "a.jpg", url="https://k/a b.jpg", idx=0),
        Item("t", "t.txt", url="text:hello", idx=1),  # not a file on the web
        Item("q", 'q".jpg', url='https://k/q".jpg', idx=2),
    ]
    argv, read = GDL.details_command(GDL.validate({}), c, items)
    assert (c.job_dir / "sizes-0.curlrc").read_text() == (  # (a part's: others run too)
        'url = "https://k/a b.jpg"\noutput = "/dev/null"\n'
        'url = "https://k/q\\".jpg"\noutput = "/dev/null"\n'
    )
    assert argv[1] == "-q" and "--head" in argv and "--globoff" in argv
    assert secret(argv, "-K") == f'proxy = "{SOCKS.url}"\nnoproxy = ""\n'
    assert flag(argv, "--cookie") == str(c.cookies)
    assert flag(argv, "-K") == str(c.job_dir / "sizes-0.curlrc")  # (its URLs alone)
    assert flag(argv, "--rate") == "2/s" and "--parallel" not in argv and "--retry" not in argv
    assert read("1\t200\t5120") == read("1\t200\t5120\timage/jpeg") == (items[2], {"size": 5120})
    assert read("1\t000\t") == read("1\t503\t") == (items[2], None)  # to ask again
    for noise in ("0\t404\t12", "0\t200\t", "2\t200\t1", "curl: (6) Could not resolve host"):
        assert read(noise) is None
    # A web page, not the picture (a viewer, a sign-in or age check): no size, and none later
    for page in ("1\t200\t3379\ttext/html; charset=utf-8", "1\t200\t3379\tText/HTML"):
        assert read(page) is None
    assert GDL.details_command(GDL.validate({}), c, items[1:2]) is None


def test_gallerydl_lookups_say_which_to_ask_again(tmp_path, file_server):
    """With the real curl: a file whose server didn't answer (a refused connection: a busy
    server, or proxy) or said it's busy is to be asked about again; one it said is gone isn't."""
    with socket.socket() as closed:  # (nothing listens on its port once it's closed)
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    urls = {
        "a": file_server.url("/files/a.bin?size=5120"),
        "b": file_server.url("/files/b.bin?status=503"),
        "c": f"http://127.0.0.1:{port}/c.bin",
        "d": file_server.url("/files/d.bin?status=404"),
        "e": file_server.url("/page"),  # a web page where a picture was looked for
        "f": file_server.url("/files/f.jpg?redirect=/page"),  # sent to one (a sign-in, say)
        "g.html": file_server.url("/page"),  # one that is the file
    }
    items = [
        Item(key, key if "." in key else f"{key}.bin", url=url, idx=idx)
        for idx, (key, url) in enumerate(urls.items())
    ]
    argv, read = GDL.details_command(GDL.validate({}), ctx(tmp_path), items)

    async def run() -> str:  # (its proxy settings are in memory: dl-ui's to start it)
        jail = sandbox.Jail(to=sandbox.Direct(frozenset({"127.0.0.1"})), read=(tmp_path,))
        env = scrubbed_env(dict(os.environ))
        proc = await sandbox.spawn(argv, jail, env=env, stdout=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
        return out.decode()

    found = [found for line in asyncio.run(run()).splitlines() if (found := read(line))]
    page = len(b"<!doctype html><title>Hello</title>")
    assert {item.key: info for item, info in found} == {
        "a": {"size": 5120},
        "b": None,
        "c": None,
        "g.html": {"size": page},
    }


def test_gallerydl_listing_takes_each_files_own_size():
    """A gallery's total size (ExHentai's filesize, which comes with its filecount) isn't a
    file's: its image's own is."""
    expr = gallerydl._LISTING.removeprefix(r"\fE ")
    show = eval(  # (as gallery-dl's formatter runs it)
        expr[: expr.rindex("(locals(), _path)")],
        {"std": SimpleNamespace(json=json), "exts_image": {"jpg"}, "exts_video": set()},
    )
    path = SimpleNamespace(directory="/d/x/", basedirectory="/d/", build_filename=lambda d: "a.jpg")

    def size(**d):
        return json.loads(show({"extension": "jpg", **d}, path))["size"]

    assert size(filesize=123_000_000, filecount="40", size=389_632) == 389_632  # ExHentai
    assert size(filesize=5_000) == 5_000  # DeviantArt
    assert size(file_size=7_000) == 7_000  # boorus
    assert size(size=9) is None  # (a size of anything else: not taken)
    assert size() is None


def test_gallerydl_parsing(tmp_path):
    c, state = ctx(tmp_path), JobState()
    root = str(tmp_path / "dl")
    (tmp_path / "dl" / "twitter" / "someone").mkdir(parents=True)
    (tmp_path / "dl" / "twitter" / "someone" / "1.jpg").write_bytes(b"x" * 5000)
    GDL.parse_line(f"{root}/twitter/someone/1.jpg", "out", state, c)
    assert state.stats["bytes_done"] == 5000  # files, not progress
    GDL.parse_line(f"# {root}/twitter/someone/2.jpg", "out", state, c)
    assert GDL.parse_line("[dlui] twitter/someone/3", "out", state, c) is True
    assert state.stats["downloading"] == ["twitter/someone/3"]  # the file it is on
    assert state.title == "someone"  # the gallery's folder
    assert state.stats["files_done"] == 1
    assert state.stats["files_skipped"] == 1
    assert state.file_count == 2
    GDL.parse_line(
        "[twitter][error] HttpError: '404 Not Found' for 'https://x.com/a'", "err", state, c
    )
    outcome = GDL.finish(4, state, c)
    assert (outcome.ok, outcome.permanent) == (False, True)
    assert outcome.error == "HttpError: '404 Not Found' for 'https://x.com/a'"
    assert GDL.finish(64, JobState(), c).error == "gallery-dl exited with code 64"
    single = JobState()
    GDL.parse_line(f"{root}/directlink/example.com_a.jpg", "out", single, c)
    assert single.title == "example.com_a.jpg"
    starting = JobState()  # titled as soon as the first file starts
    GDL.parse_line("[dlui] instagram/someone/123_1", "out", starting, c)
    assert starting.title == "someone"


def test_gallerydl_failures_name_their_cause(tmp_path):
    # The downloader warns why, try by try; the error that follows only names the file.
    c, state = ctx(tmp_path), JobState()
    for line in (
        "[downloader.http][warning] NewConnectionError: Connection refused (1/5)",
        "[downloader.http][warning] NewConnectionError: Connection refused (5/5)",
        "[download][error] Failed to download a.jpg",
        "[downloader.http][warning] '404 Not Found' for 'https://i/b.jpg'",
        "[download][error] Failed to download b.jpg",
    ):
        GDL.parse_line(line, "err", state, c)
    assert state.errors[2] == "Failed to download a.jpg: NewConnectionError: Connection refused"
    outcome = GDL.finish(4, state, c)
    assert outcome.error == "Failed to download b.jpg: '404 Not Found' for 'https://i/b.jpg'"
    assert outcome.permanent
    GDL.parse_line("[download][error] Failed to download c.jpg", "err", state, c)
    assert state.errors[-1] == "Failed to download c.jpg"  # no cause of its own
    GDL.parse_line(
        "[download][warning] OSError: [Errno 36] File name too long: 'x'", "err", state, c
    )
    GDL.parse_line("[download][error] Failed to download d.jpg", "err", state, c)
    assert GDL.finish(4, state, c).permanent  # retrying won't shorten it
    for words in ("File name too long", "Filename too long"):  # (glibc's, musl's: the image's)
        assert GDL.permanent_errors.search(f"OSError: [Errno 36] {words}: 'x'")
        assert YT.permanent_errors.search(f"ERROR: unable to open for writing: [Errno 36] {words}")


def test_gallerydl_files_that_are_gone(tmp_path):
    """A file is gone if its site answers 404 or 410, or sends what it has for removed ones (not
    where that's something else, or it says why). Its key, printed on the other stream, may come
    before or after why."""
    c, state = ctx(tmp_path), JobState()
    for stream, line in (
        ("out", "[dlui-failed] imgur\ts/1"),
        ("err", "[downloader.http][warning] '404 Not Found' for 'https://x/1.jpg'"),
        ("err", "[download][error] Failed to download 1.jpg"),
        ("err", "[downloader.http][warning] '503 Service Unavailable' for 'https://x/2.jpg' (5/5)"),
        ("err", "[download][error] Failed to download 2.jpg"),
        ("err", "[downloader.http][warning] Invalid response"),
        ("err", "[download][error] Failed to download 3.png"),
        ("err", "[bunkr][warning] File server in maintenance mode"),
        ("err", "[downloader.http][warning] Invalid response"),
        ("err", "[download][error] Failed to download 4.mp4"),
        ("out", "[dlui-failed] imgur\ts/2"),
        ("out", "[dlui-failed] imgur\ts/3"),
        ("out", "[dlui-failed] bunkr\ts/4"),
        ("err", "[downloader.http][warning] Invalid response"),  # (its link had expired)
        ("err", "[download][error] Failed to download e.png"),
        ("out", "[dlui-failed] sankaku\ts/e"),
    ):
        assert GDL.parse_line(line, stream, state, c) is not False
    assert state.gone == GDL.gone_keys(c) == {"s/1": "404 Not Found", "s/3": "Removed"}
    assert state.errors[1] == "Failed to download 1.jpg: '404 Not Found' for 'https://x/1.jpg'"
    # The others failed this time, not for good: to try again (why, without the link)
    unsaid = "Invalid response"
    assert state.failed_files == {"s/2": "503 Service Unavailable", "s/4": unsaid, "s/e": unsaid}
    assert GDL.failed_keys(c) == {key: (1, why) for key, why in state.failed_files.items()}
    assert not GDL.finish(4, state, c).ok  # and none came: the job failed
    only = JobState()
    for stream, line in (
        ("err", "[downloader.http][warning] '410 Gone' for 'https://x/5.jpg'"),
        ("err", "[download][error] Failed to download 5.jpg"),
        ("out", "[dlui-failed] x\ts/5"),
    ):
        GDL.parse_line(line, stream, only, c)
    outcome = GDL.finish(4, only, c)  # nothing else: the job failed for good
    assert (outcome.ok, outcome.permanent) == (False, True)
    (c.job_dir / "done.txt").write_text("s/6\n")
    assert GDL.finish(4, only, c).ok  # with another file: done
    assert GDL.finish(4, state, c).ok  # also with files that failed this time: done, but those
    gallery = GDL.build_command("https://x/u", GDL.validate({}), c)  # not tried again
    filters = json.loads((c.job_dir / "selection.json").read_text())["image-filter"]
    assert flag(gallery, "-c") and filters.endswith(" not in {'s/1', 's/3', 's/5'}")


def test_gallerydl_files_with_other_links(tmp_path):
    """A file with other links (a smaller copy's, say) is gone if all of them say so: not where
    its server is down, or turns it down, for one of them. How another file's link failed that came
    by its next one isn't taken for this one's."""
    c, state = ctx(tmp_path), JobState()
    down = "[downloader.http][warning] '503 Service Unavailable' for 'https://x/1.jpg' (5/5)"
    missing = "[downloader.http][warning] '404 Not Found' for 'https://x/1s.jpg'"
    another = "[download][info] Trying fallback URL #1"
    failed = "[download][error] Failed to download 1.jpg"
    for name, *lines in (
        ("s/down", down, another, missing, failed),
        ("s/gone", missing, another, missing, failed),
        ("s/came", down, another),
        ("s/gone2", missing, failed),
        ("s/down2", missing, another, down, failed),
    ):
        GDL.parse_line(f"[dlui] {name}", "out", state, c)
        for line in lines:
            GDL.parse_line(line, "err", state, c)
        if lines[-1] == failed:
            GDL.parse_line(f"[dlui-failed] x\t{name}", "out", state, c)
    assert state.gone == dict.fromkeys(("s/gone", "s/gone2"), "404 Not Found")
    assert state.failed_files == dict.fromkeys(("s/down", "s/down2"), "503 Service Unavailable")


def test_gallerydl_files_that_fail_this_time(tmp_path):
    """A file that fails, not for good, is tried again: a run counts once for it, however often
    it failed in it; yt-dlp's errors through gallery-dl, try by try, are why (a failure, once,
    as gallery-dl says). Downloaded, or gone, it's forgotten."""
    c, state = ctx(tmp_path), JobState()
    for stream, line in (
        ("err", "[downloader.ytdl][error] HTTP Error 403: Forbidden (1/5)"),
        ("err", "[downloader.ytdl][error] HTTP Error 403: Forbidden (5/5)"),
        ("err", "[download][error] Failed to download v.mp4"),
        ("out", "[dlui-failed] x\ts/v"),
        ("err", "[downloader.http][warning] HTTPConnectionPool: Read timed out. (5/5)"),
        ("err", "[download][error] Failed to download w.jpg"),
        ("out", "[dlui-failed] x\ts/w"),
    ):
        GDL.parse_line(line, stream, state, c)
    assert state.failed == 2
    assert state.failed_files == {
        "s/v": "HTTP Error 403: Forbidden",
        "s/w": "HTTPConnectionPool: Read timed out.",
    }
    assert state.errors[-1] == "Failed to download w.jpg: HTTPConnectionPool: Read timed out."
    GDL.note_failed(state, c, "s/v", "again")  # (the same run)
    assert GDL.failed_keys(c)["s/v"] == (1, "again")
    state.new_run()
    GDL.note_failed(state, c, "s/v", "'500 Internal Server Error' for 'https://x/v'")
    assert GDL.failed_keys(c)["s/v"] == (2, "'500 Internal Server Error' for 'https://x/v'")
    (c.job_dir / "done.txt").write_text("s/w\n")
    GDL.prune_failed(c)
    assert set(GDL.failed_keys(c)) == {"s/v"}
    GDL.note_gone(state, c, "s/v", "404 Not Found")
    GDL.prune_failed(c)
    assert GDL.failed_keys(c) == {} and not (c.job_dir / "failed.tsv").exists()


def test_gallerydl_says_what_it_waits_for(tmp_path):
    """Its site's limit, till it goes on, by the time it says that is (to the second, tomorrow's
    too), else by how long it says; a try of a file's that failed, till more of it comes."""
    c, state = ctx(tmp_path), JobState()

    def says(line: str) -> str:
        GDL.parse_line(line, "err", state, c)
        return state.stats["stage"]

    till = datetime.now() + timedelta(seconds=899)
    limit = f"[twitter][info] Waiting for 14 minutes until {till:%H:%M:%S} (rate limit)"
    assert says(limit) == "Too many requests; retrying"
    assert 896 < left(state.stats["until"]) <= 899
    elsewhere = till + timedelta(hours=5)  # (another time zone's)
    says(f"[x][info] Waiting for 14 minutes until {elsewhere:%H:%M:%S} (rate limit)")
    assert 838 < left(state.stats["until"]) <= 840
    late = datetime.now() + timedelta(hours=30, minutes=2, seconds=30)
    says(f"[tumblr][info] Waiting for 30h 2min until {late:%H:%M:%S} (rate limit)")
    assert abs(left(state.stats["until"]) - 108150) < 3
    says(f"[deviantart][info] Waiting for 1 seconds until {till:%H:%M:%S} (CloudFront block)")
    assert state.stats["stage"] == "Blocked; retrying"
    state.stats["until"] = "2026-01-01T00:00:00.000+00:00"  # (over)
    GDL.poll(state, c)
    assert (state.stats["stage"], state.stats["until"]) == ("Finding files", None)
    GDL.parse_line("[dlui] s/a", "out", state, c)
    assert state.stats["stage"] == "downloading"
    busy = "[downloader.http][warning] '503 Service Unavailable' for 'https://x/a.jpg' (1/5)"
    assert says(busy) == "Server busy; retrying"
    assert says("[downloader.http][warning] Read timed out. (2/5)") == "No answer; retrying"
    GDL.poll(state, c)
    (c.download_dir / "s").mkdir()
    (c.download_dir / "s" / "a.jpg.part").write_bytes(b"x" * 10)
    GDL.poll(state, c)
    assert state.stats["stage"] == "downloading"


def test_gallerydl_goes_on_from_where_its_site_failed(tmp_path):
    """Where a run its site failed stopped (the extractor's cursor, as it says), the next run
    starts; not after a run that went through it all (only files failed), nor with a range."""
    c, state = ctx(tmp_path), JobState()
    for line in (
        "[twitter][error] HttpError: '429 Too Many Requests' for 'https://x.com/i/api/x'",
        "[twitter][info] Use '-o cursor=DAAB-Cg==' to continue downloading from the current "
        "position",
    ):
        GDL.parse_line(line, "err", state, c)
    assert state.stats["cursor"] == "DAAB-Cg=="
    assert not GDL.finish(4, state, c).ok and state.stats["cursor"] == "DAAB-Cg=="  # (kept)
    c.last = {"cursor": "DAAB-Cg=="}
    argv = GDL.build_command("https://x.com/u/media", GDL.validate({}), c)
    assert argv[argv.index("cursor=DAAB-Cg==") - 1] == "-o"
    done = JobState()
    for stream, line in (
        ("err", "[downloader.http][warning] '503 Service Unavailable' for 'https://x/1.jpg'"),
        ("err", "[download][error] Failed to download 1.jpg"),
        ("out", "[dlui-failed] x\ts/1"),
        ("err", "[twitter][info] Use '-o cursor=END' to continue downloading from the current "),
    ):
        GDL.parse_line(line, stream, done, c)
    (c.job_dir / "done.txt").write_text("s/2\n")
    assert done.stats["cursor"] == "END" and GDL.finish(4, done, c).ok
    assert "cursor" not in done.stats  # (it went through it all)


def test_gallerydl_paths_found_by_listing(tmp_path):
    """gallery-dl's files by key: with the listed extension, else another (as the content
    showed), never a partial file."""
    downloader = gallerydl.GalleryDl()
    ctx = RunContext(
        url="https://x.example/g",
        download_dir=tmp_path,
        config_dir=tmp_path,
        job_dir=tmp_path,
        proxy=None,
    )
    (tmp_path / "site" / "user").mkdir(parents=True)
    (tmp_path / "site" / "user" / "1.jpg").write_bytes(b"x")
    (tmp_path / "site" / "user" / "2.png").write_bytes(b"x")  # listed as .jpg
    (tmp_path / "site" / "user" / "3.jpg.part").write_bytes(b"x")
    (tmp_path / "site" / "user" / "4.1.jpg").write_bytes(b"x")  # another file's: "4.1"'s
    (tmp_path / "site" / "user" / "5.json").write_bytes(b"x")  # 5's metadata
    (tmp_path / "site" / "user" / "6.png.part").write_bytes(b"x")  # 6, under way
    (tmp_path / "site" / "user" / "6.1.png.part").write_bytes(b"x")
    keys = (1, 2, 3, 4, 5, 6)
    items = [Item(f"site/user/{n}", f"{n}.jpg") for n in keys] + [Item("other/9", "9.jpg")]
    assert downloader.partial(ctx, items[5], JobState()) == str(tmp_path / "site/user/6.png.part")
    assert downloader.partial(ctx, items[3], JobState()) is None  # (not 4.1's)
    assert downloader.paths(ctx, items) == {
        "site/user/1": str(tmp_path / "site" / "user" / "1.jpg"),
        "site/user/2": str(tmp_path / "site" / "user" / "2.png"),
    }


@pytest.mark.parametrize("named", [False, True], ids=["", "in a file that its config names"])
@pytest.mark.parametrize(
    "theirs",
    [
        *(None, "", "downloader", "downloader ytdl", "extractor", "extractor ytdl"),
        *("extractor ytdl Youtube", "extractor ytdl ytdl", "extractor ytdl-generic"),
    ],
)
def test_gallerydl_pins_embedded_ytdl_proxy_and_cachedir(tmp_path, theirs, named):
    """gallery-dl pins embedded yt-dlp proxy (even in Direct) and profile cachedir, wherever the
    user's config has options for it (which stay, else): as gallery-dl itself has it, for a site
    that yt-dlp knows, for any other page, and as its downloader (or an extractor's own)."""
    gdl = default_registry().get("gallerydl")
    opts = gdl.validate({})
    cache = tmp_path / "cache" / "p1"
    folder = tmp_path / "cfg" / "gallery-dl"
    folder.mkdir(parents=True)
    has = {"raw-options": {"proxy": "http://theirs", "cachedir": "/theirs", "retries": 7}}
    at = None if theirs is None else theirs.split()
    for name in reversed(at or ()):
        has = {name: has}
    (folder / "more.json").write_text(json.dumps({} if at is None else has))
    more = {"subconfigs": [str(folder / "more.json")]}
    (folder / "config.json").write_text(json.dumps(more if named or at is None else has))
    for proxy, expected in (
        (ProxyProfile("p1", "P1", "socks5h://10.0.0.1:1080"), "socks5h://10.0.0.1:1080"),
        (None, ""),
    ):
        ctx = RunContext(
            url="https://example.com/g",
            download_dir=tmp_path / "dl",
            config_dir=tmp_path / "cfg",
            job_dir=tmp_path / "job",
            proxy=proxy,
            cache_dir=cache,
        )
        argv = gdl._shared(opts, ctx)
        secret = next(a for a in argv if isinstance(a, sandbox.Secret) and a == "<proxy.json>")
        (tmp_path / "proxy.json").write_text(secret.text)
        load([str(folder / "config.json"), str(tmp_path / "proxy.json")], conf=(both := {}))
        places = ("downloader ytdl", "extractor ytdl Youtube", "extractor ytdl-generic a.example")
        found = {place: interpolate(place.split(), "raw-options", conf=both) for place in places}
        if theirs == "extractor ytdl ytdl":
            found[theirs] = both["extractor"]["ytdl"]["ytdl"]["raw-options"]
        for place, raw in found.items():
            assert raw["proxy"] == raw["geo_verification_proxy"] == expected, place
            assert raw["cachedir"] == str(cache / "yt-dlp"), place
            assert ("retries" in raw) is (at is not None and place.split()[: len(at)] == at), place


@pytest.mark.parametrize(
    ("link", "its"),
    [
        ("https://imgbox.com/qHhw7lpG", "qHhw7lpG"),
        ("https://imagetwist.com/f1i2s4vhvbrq/test.png", "f1i2s4vhvbrq"),
        ("https://imx.to/i/qdevab", "qdevab"),  # (a word, by its looks)
        ("https://imagepond.net/image/IMG-20250217-160622.TJNphg", "TJNphg"),
        ("https://i.redd.it/upjtjcx2npzz.jpg", None),  # (it's the file's own name)
        ("https://pixeldrain.com/u/jW9E6s4h", None),  # (gallery-dl's own names have it)
        ("https://imagetwist.com/p/gdldev/747223/digits", None),  # (a gallery's)
        ("https://a.test/qHhw7lpG", None),
    ],
)
def test_the_id_of_a_single_file_whose_name_has_none(link, its):
    assert gallerydl._its_id(link) == its
