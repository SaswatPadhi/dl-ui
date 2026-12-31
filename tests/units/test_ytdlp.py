"""yt-dlp: its command lines, the files it lists, and what its output says."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from dlui.db import Database
from dlui.downloaders import Item, ytdlp
from dlui.downloaders.base import JobState, told
from dlui.downloaders.options import OptionError
from dlui.jail.sandbox import Secret
from dlui.reasons import FOR_NOW
from dlui.store import Job, Store
from tests.units.common import HTTP, SOCKS, YT, ctx, flag, marked, runner, values, ytdlp_proxy


def test_ytdlp_command_has_only_the_downloads_own_options(tmp_path):
    """The rest are its config files' to say (``test_configs``)."""
    url = "https://www.youtube.com/watch?v=abc"

    def command(**options) -> list[str]:
        return YT.build_command(url, YT.validate(options), ctx(tmp_path))

    argv = command()
    assert argv[1] == "--ignore-config"
    assert "--no-playlist" in argv
    assert not {"-S", "-f", "-x", "--merge-output-format", "--audio-format"} & set(argv)
    assert not [arg for arg in argv if re.match(r"--(no-)?(embed|write|sub|sponsor)", arg)]
    assert flag(command(quality="1080", container="mp4"), "-S") == "res:1080,ext:mp4:m4a"
    assert flag(command(container="mp4"), "--merge-output-format") == "mp4"
    # Best: the biggest video there is, its format only between those alike
    assert flag(command(quality="best", container="mp4"), "-S") == "res,ext:mp4:m4a"
    assert "-S" not in command(quality="best", container="mkv")  # (yt-dlp's own: by size)
    assert ytdlp_proxy(argv) == ["--proxy", "", "--geo-verification-proxy", ""]  # Direct
    assert flag(argv, "-o").startswith("youtube/")
    assert argv[-2:] == ["--", url]


def test_ytdlp_embeds_and_cuts_as_chosen(tmp_path):
    """Embed: subtitles, metadata and the thumbnail (not into webm), each its own; SponsorBlock:
    a video's segments of the categories chosen, cut out. A video inside a playlist is the video
    alone; nothing is kept of what was downloaded but the files (no archive)."""
    url = "https://www.youtube.com/watch?v=abc&list=PL1"

    def command(**options) -> list[str]:
        return YT.build_command(url, YT.validate(options), ctx(tmp_path))

    argv = command(embed_metadata=True, embed_thumbnail=True)
    assert "--embed-metadata" in argv and "--embed-thumbnail" in argv
    assert "--download-archive" not in argv
    assert "--no-playlist" in argv and "--yes-playlist" not in argv
    assert "--no-embed-metadata" in command(embed_metadata=False)
    assert "--no-embed-thumbnail" in command(embed_thumbnail=False)
    webm = command(container="webm", embed_thumbnail=True)  # (it can't hold one)
    assert "--no-embed-thumbnail" in webm and "--embed-thumbnail" not in webm
    sound = command(container="webm", quality="audio", embed_thumbnail=True)
    assert "--embed-thumbnail" in sound
    cut = command(cut_sponsor=True, cut_selfpromo=False, cut_interaction=True)
    assert flag(cut, "--sponsorblock-remove") == "sponsor,-selfpromo,interaction"
    groups = {(o.group, o.label) for o in YT.options if o.group}
    assert groups == {("Embed", "Subtitles"), ("Embed", "Metadata"), ("Embed", "Thumbnail")} | {
        ("SponsorBlock", "Sponsor"),
        ("SponsorBlock", "Self-promo"),
        ("SponsorBlock", "Reminder"),
    }
    # A download's options from before 3.4: as they are now
    older = {"playlist": True, "archive": True, "embed": False, "sponsorblock": True}
    assert YT.validate(older) == YT.validate(
        {"embed_metadata": False, "embed_thumbnail": False, "cut_sponsor": True}
    )
    assert YT.validate({"embed": False, "embed_thumbnail": True})[
        "embed_thumbnail"
    ]  # (now's, first)
    assert "--yes-playlist" not in YT.build_command(url, YT.validate(older), ctx(tmp_path))
    with pytest.raises(OptionError, match="unknown option"):
        YT.validate({"no_such": True})


def test_ytdlp_subtitles_take_automatic_ones_too(tmp_path):
    """A video with none in the languages asked for gets its site's automatic ones, unless
    they're turned off."""
    url = "https://www.youtube.com/watch?v=abc"

    def command(**options) -> list[str]:
        opts = YT.validate({"subtitles": True, **options})
        return YT.build_command(url, opts, ctx(tmp_path))

    assert flag(command(), "--sub-langs") == "en.*"
    assert "--write-subs" in command() and "--write-auto-subs" in command()
    assert "--write-auto-subs" not in command(auto_subs=False)
    off = command(subtitles=False)
    assert {"--no-embed-subs", "--no-write-subs", "--no-write-auto-subs"} <= set(off)


def test_ytdlp_saves_no_video_of_a_versions_extension(tmp_path):
    """A video's extension that's a version or a time (from its link: ".v1694136009") is MP4's,
    and its picture to embed, at such a link, is left out: yt-dlp saves neither (it failed the
    video). Other extensions and links are left as they are, with nothing said."""
    url = "https://example.com/v/1"

    def parsing(**options) -> list[str]:
        return values(
            YT.build_command(url, YT.validate(options), ctx(tmp_path)), "--parse-metadata"
        )

    def parse(given: str, rule: str) -> dict[str, str]:  # as yt-dlp's MetadataParser does
        when, _, rest = rule.partition(":")
        template, _, regex = rest.partition(":")
        assert when == "video" and "%(" in template
        found = re.search(regex, given)
        assert found  # (always: else yt-dlp says it couldn't)
        return {key: value for key, value in found.groupdict().items() if value is not None}

    ext, thumbnails = parsing(embed_thumbnail=True)
    assert parsing(embed_thumbnail=False) == [ext]  # (no picture to embed)
    for odd in ("v1694136009", "1694136009", "v2"):
        assert parse(f"{odd} mp4", ext) == {"ext": "mp4"}
    for kept in ("mp4", "webm", "m4a", "3gp", "mp3", "unknown_video", "NA"):
        assert parse(f"{kept} mp4", ext) == {}
    for odd in ("v1694136009", "https://cdn.example.com/t/1.v1694136009?w=720"):
        assert parse(odd, thumbnails) == {"thumbnails": ""}
    for kept in (
        "jpg",
        "NA",
        "https://cdn.example.com/t/1.jpg?v=1694136009",
        "https://cdn.example.com/t/1694136009",  # (no extension: yt-dlp's jpg)
        "https://cdn.example.v2/t/x",
        "https://cdn.example.com/t/1.v2#x",  # (not one yt-dlp takes for an extension)
    ):
        assert parse(kept, thumbnails) == {}


def test_ytdlp_command_audio_and_socks(tmp_path):
    opts = YT.validate({"quality": "audio", "audio_format": "mp3"})
    argv = YT.build_command("https://vimeo.com/1", opts, ctx(tmp_path, SOCKS))
    assert flag(argv, "--audio-format") == "mp3"
    assert "-x" in argv
    assert ytdlp_proxy(argv)[:2] == ["--proxy", SOCKS.url]
    assert flag(argv, "--downloader") == "dash,m3u8:native"


def test_ytdlp_http_proxy_keeps_ffmpeg(tmp_path):
    argv = YT.build_command("https://vimeo.com/1", YT.validate({}), ctx(tmp_path, HTTP))
    assert ytdlp_proxy(argv)[:2] == ["--proxy", HTTP.url]
    assert "--downloader" not in argv


def test_ytdlp_user_config(tmp_path):
    c = ctx(tmp_path)
    (c.config_dir / "yt-dlp").mkdir(parents=True)
    (c.config_dir / "yt-dlp" / "config").write_text("--no-mtime\n")
    argv = YT.build_command("https://x.y/v", YT.validate({}), c)
    # After the profile's: yt-dlp takes it first, then the profile's, which wins.
    locations = values(argv, "--config-locations")
    assert isinstance(locations[0], Secret)
    assert locations[1:] == [str(c.config_dir / "yt-dlp" / "config")]


async def test_ytdlp_says_what_a_video_listed_by_its_title_is(tmp_path):
    """Its kind, and its file's extension: as its lookup found it, in the format its download is
    to have (which its listing and lookups take too), kept as it's listed again till its sizes
    are looked up anew; with its sound alone saved, the format asked for (none: it's kept as it
    comes); once downloaded, as it was saved. A playlist's entry, listed by its link alone, says
    nothing of it."""
    entry = {"_type": "url", "url": "https://s.test/v1", "title": "Lecture 3.1", "ext": "mp4"}
    playlist = {"_type": "playlist", "id": "p", "extractor_key": "Site", "entries": [entry]}
    c = ctx(tmp_path)
    run, _ = runner({"https://s.test/p": playlist})
    video = YT.validate({"container": "mkv"})
    [item] = await YT.list_items("https://s.test/p", video, c, run)
    assert item.ext is None
    assert flag(YT._flat(video, c, "https://s.test/p"), "--merge-output-format") == "mkv"
    argv, read = YT.details_command(video, c, [item])
    assert flag(argv, "--merge-output-format") == "mkv" and ",ext," in flag(argv, "--print")
    _, details = read(json.dumps({"playlist_index": 1, "ext": "mkv", "width": 1920, "height": 1}))
    assert details["ext"] == "mkv"
    sound = YT.validate({"quality": "audio", "audio_format": "mp3"})
    _, read_sound = YT.details_command(sound, c, [item])
    assert "ext" not in read_sound(json.dumps({"playlist_index": 1, "ext": "webm"}))[1]
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    try:
        store = Store(db)
        await store.add_job(Job("j", "https://s.test/p", "ytdlp", "yt-dlp"))
        await store.save_items("j", [item])
        await store.update_items("j", {0: details})
        await store.merge_items("j", await YT.list_items("https://s.test/p", video, c, run), True)
        [kept] = await store.list_items("j")
        assert YT.listed_as(kept, video) == ("video", "mkv")
        await store.forget_sizes("j")
        [forgotten] = await store.list_items("j")
        assert YT.listed_as(forgotten, video) == ("video", None)
    finally:
        await db.close()
    assert YT.listed_as(kept, sound) == ("audio", "mp3")
    assert YT.listed_as(kept, YT.validate({"quality": "audio"})) == ("audio", None)
    kept.done, kept.path = True, "s/Lecture 3.1 [v1].webm"
    assert YT.listed_as(kept, video) == ("video", "webm")
    whole = {"id": "v2", "title": "Lecture 3.2", "ext": "webm", "extractor_key": "Site"}
    assert ytdlp._item(whole).ext == "webm" and ytdlp._item(whole, picture=False).ext is None


async def test_ytdlp_videos_listed_without_titles(tmp_path):
    """Some sites' playlists list their videos by their links alone: named by what follows the
    links' last "/" (else by their ids) till their titles are found, with their sizes or from
    their files once downloaded; listed again, they keep them."""
    playlist = {
        "_type": "playlist",
        "id": "p",
        "title": "Someone",
        "extractor_key": "Site",
        "entries": [
            {"_type": "url", "url": "https://s.test/videos/first-video/"},
            {"_type": "url", "url": "https://s.test/view.php?key=a%20b"},
            {"_type": "url", "id": "v3", "url": "https://s.test/v3"},
            {"_type": "url", "url": "https://s.test/titled", "title": "Titled"},
        ],
    }
    c = ctx(tmp_path)
    run, _ = runner({"https://s.test/p": playlist})
    items = await YT.list_items("https://s.test/p", YT.validate({}), c, run)
    assert [(i.key, i.name, i.titled) for i in items] == [
        ("https://s.test/videos/first-video/", "first-video", False),
        ("https://s.test/view.php?key=a%20b", "view.php?key=a b", False),
        ("v3", "v3", False),
        ("https://s.test/titled", "Titled", True),
    ]
    for n, item in enumerate(items):
        item.idx = n
    # Their titles, found with their sizes (not where there's none, nor for those titled)
    _, read = YT.details_command(YT.validate({}), c, items)
    found = read(json.dumps({"playlist_index": 1, "title": "First video", "filesize": 9}))
    assert found == (items[0], {"size": 9, "duration": None, "date": None, "name": "First video"})
    assert "name" not in read(json.dumps({"playlist_index": 2, "filesize": 9}))[1]
    assert "name" not in read(json.dumps({"playlist_index": 4, "title": "Titled again"}))[1]
    # ... and their pictures (as listings' are chosen)
    pictures = [
        {"url": "https://i/1s.jpg", "width": 320},
        {"url": "https://i/1.jpg", "width": 1280},
    ]
    line = {"playlist_index": 1, "thumbnail": "https://i/1b.jpg", "thumbnails": pictures}
    assert read(json.dumps(line))[1]["thumb"] == "https://i/1.jpg"
    line = {"playlist_index": 2, "thumbnail": "https://i/2.jpg"}
    assert read(json.dumps(line))[1]["thumb"] == "https://i/2.jpg"
    # ... or from their files (not those named since)
    folder = c.download_dir / "s" / "Someone"
    rows = [
        ("x1", items[0].key, folder / "First video [x1].mp4"),
        ("x2", items[1].key, folder / "a b [x2].mp4"),
        ("v3", "https://s.test/v3", folder / "Third [v3].mp4"),
        ("x4", items[3].key, folder / "Titled [x4].mp4"),
    ]
    (c.job_dir / "files.tsv").write_text("".join(f"{v}\t{p}\t{f}\n" for v, p, f in rows))
    assert YT.names(c, items) == {items[0].key: "First video", items[1].key: "a b", "v3": "Third"}
    items[0].name = "First video, as found"
    assert set(YT.names(c, items)) == {items[1].key, "v3"}
    # Named by their links before 2.1, and by a migration since (as is, not decoded)
    old = [Item(i.key, i.key, data=i.data) for i in items[:3]]
    old[1].name = "view.php?key=a%20b"
    assert set(YT.names(c, old)) == {items[0].key, items[1].key, "v3"}

    # Listed again, those named since keep their names; those titled take their new ones
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    store = Store(db)
    await store.add_job(Job("j", "https://s.test/p", "ytdlp", "yt-dlp"))
    await store.save_items("j", items)
    found = {"name": "First video", "thumb": "https://i/1.jpg"}
    await store.update_items("j", {0: found, 2: {"name": "Third"}})
    again = await YT.list_items("https://s.test/p", YT.validate({}), c, run)
    again[3].name, again[3].thumb = "Titled again", "https://i/4.jpg"
    await store.merge_items("j", again, True)
    listed = [(item.name, item.thumb) for item in await store.list_items("j")]
    assert listed == [
        ("First video", "https://i/1.jpg"),  # (its picture, found since, kept)
        ("view.php?key=a b", None),
        ("Third", None),
        ("Titled again", "https://i/4.jpg"),
    ]
    await db.close()


def test_ytdlp_lists_what_it_downloaded_from_disk(tmp_path):
    """A finished playlist's videos as yt-dlp's record of them and the disk have them, with
    nothing run: each once, as it was saved last, keyed by its id (as listings mostly have them;
    else by their links, which say which they are), named from its file and as big as it is, to
    download again by its link alone; not those deleted since; those gone, by their ids."""
    c = ctx(tmp_path)
    assert YT.downloaded_items(c) is None  # no record: its listing is found
    folder = c.download_dir / "YouTube" / "Someone"
    folder.mkdir(parents=True)
    first, again, odd = folder / "First [aaa].mp4", folder / "First [aaa].mkv", folder / "Odd.m4a"
    for n, path in enumerate((first, again, odd), 2):
        path.write_bytes(b"x" * n)
    page = "https://ex.com/w?v={}".format
    lines = [("aaa", first), ("bbb", folder / "Deleted [bbb].mp4"), ("ccc", odd), ("aaa", again)]
    (c.job_dir / "files.tsv").write_text("".join(f"{v}\t{page(v)}\t{f}\n" for v, f in lines))
    YT.note_gone(JobState(), c, "ddd", "Video unavailable")
    items = YT.downloaded_items(c)
    assert [(i.key, i.name, i.size, i.done, i.gone) for i in items] == [
        ("aaa", "First", 3, True, None),
        ("ccc", "Odd", 4, True, None),
        ("ddd", "ddd", None, False, "Video unavailable"),
    ]
    assert YT.aliases(c) == {page(v): v for v in ("aaa", "bbb", "ccc")}
    assert items[0].data == {"_type": "url", "url": page("aaa"), "id": "aaa", "title": "First"}
    assert YT.paths(c, items[:2]) == {"aaa": str(again), "ccc": str(odd)}
    c.selection = items[:1]
    argv = YT.build_command(page("list"), YT.validate({}), c)
    assert argv[-2:] == ["--", page("aaa")]  # (no playlist listed: by its link)


def test_ytdlp_progress_parsing(tmp_path):
    c, state = ctx(tmp_path), JobState()
    # Before a file comes: what it does, in a few words (its own are its log's)
    looks_up, waits = "Fetching info", "Waiting for site"
    for line, stage in (
        ("[youtube] Extracting URL: https://youtu.be/dQw4w9WgXcQ", looks_up),
        ("[youtube] dQw4w9WgXcQ: Downloading player 0004de42", looks_up),
        ("[youtube] [jsc:deno] Solving JS challenges using deno", looks_up),
        ("[download] Sleeping 6.00 seconds as required by the site...", waits),
        ("[info] dQw4w9WgXcQ: Downloading 1 format(s): 137+140", waits),  # not a step
        ("[download] Got error: timed out. Retrying (1/10)...", "No answer; retrying"),
        (
            "[download] Got error: HTTP Error 503: Service Unavailable. Retrying (2/10)...",
            "Server busy; retrying",
        ),
    ):
        assert YT.parse_line(line, "err", state, c) is None  # logged
        assert state.stats["stage"] == stage
    line = (
        '[dlui] {"status": "downloading", "downloaded_bytes": 1000, "total_bytes": 4000, '
        '"speed": 512.5, "eta": 6} {"id": "a", "original_url": "https://y/a", "title": "My video"}'
    )
    assert YT.parse_line(marked(line, c), "out", state, c) is True
    assert state.progress == 25.0
    assert state.title == "My video"
    assert state.stats["speed"] == 512
    assert state.stats["downloading"] == ["a", "https://y/a"]  # as a listing may know it
    # playlist: item 2 of 4, half done -> 37.5%; the job is the playlist
    line = (
        '[dlui] {"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100} '
        '{"title": "t", "playlist_title": "My channel", "playlist_index": 2, "n_entries": 4}'
    )
    YT.parse_line(marked(line, c), "out", state, c)
    assert state.progress == 37.5
    assert (state.stats["item"], state.stats["items"]) == (2, 4)
    assert (state.title, state.stats["current"]) == ("My channel", "t")
    # One without a title: never named after the video it's on, but after its channel if the
    # job has no title (else as it is)
    untitled = (
        '[dlui] {"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100} '
        '{"title": "u", "playlist_index": 3, "n_entries": 4, "channel": "Someone"}'
    )
    YT.parse_line(marked(untitled, c), "out", state, c)
    assert (state.title, state.stats["current"]) == ("My channel", "u")
    fresh, bare = JobState(), JobState()
    YT.parse_line(marked(untitled, c), "out", fresh, c)
    assert fresh.title == "Someone"
    YT.parse_line(marked(untitled.replace("Someone", "Someone else"), c), "out", fresh, c)
    assert fresh.title == "Someone"
    YT.parse_line(marked(untitled.replace(', "channel": "Someone"', ""), c), "out", bare, c)
    assert bare.title is None
    # One of its videos, chosen alone: the job is still the playlist
    alone = JobState(title="My channel")
    YT.parse_line(marked(untitled.replace('"n_entries": 4', '"n_entries": 1'), c), "out", alone, c)
    assert alone.title == "My channel"
    YT.parse_line(
        marked('[dlui-pp] {"status": "started", "postprocessor": "Merger"}', c), "out", state, c
    )
    assert state.stats["stage"] == "Merging"
    assert YT.parse_line("ERROR: [youtube] abc: Video unavailable", "err", state, c) is None
    assert state.errors[-1] == "[youtube] abc: Video unavailable"
    noisy = (
        "ERROR: [x] y: Unable to download; please report this issue on "
        "https://github.com/yt-dlp/yt-dlp/issues?q= , filling out the template."
    )
    YT.parse_line(noisy, "err", state, c)
    assert state.errors[-1] == "[x] y: Unable to download"


def test_ytdlp_finish_reads_files(tmp_path):
    c, state = ctx(tmp_path), JobState()
    lines = ["a\thttps://v/a\t/dl/a.mp4", "b\thttps://v/b\t/dl/b.mp4", "a\thttps://v/a\t/dl/a.mp4"]
    (c.job_dir / "files.tsv").write_text("\n".join(lines) + "\n")
    assert YT.finish(0, state, c).ok
    assert state.files == ["/dl/a.mp4", "/dl/b.mp4"]
    assert YT.done_keys(c) == {"a", "b", "https://v/a", "https://v/b"}


def test_ytdlp_pictures_as_big_as_pictures_are_kept():
    """A video's picture: the smallest as big as pictures are kept, else the biggest of known
    size, rather than one that yt-dlp made up (which may not be there)."""
    small = {"url": "https://i/s.jpg", "width": 336, "height": 188}
    fits = {"url": "https://i/f.jpg", "width": 1280, "height": 720}
    huge = {"url": "https://i/h.jpg", "width": 1920, "height": 1080}
    made_up = {"url": "https://i/maxres.jpg"}
    assert ytdlp._thumb({"thumbnails": [small, huge, fits, made_up]}) == "https://i/f.jpg"
    assert ytdlp._thumb({"thumbnails": [small, made_up]}) == "https://i/s.jpg"
    assert ytdlp._thumb({"thumbnails": [{"url": "https://i/a.jpg"}, made_up]}) == made_up["url"]


async def test_ytdlp_lists_a_channel(tmp_path):
    channel = {
        "_type": "playlist",
        "id": "UC1",
        "title": "Channel",
        "extractor_key": "YoutubeTab",
        "webpage_url": "https://www.youtube.com/@c",
        "entries": [
            {"_type": "url", "ie_key": "YoutubeTab", "url": "https://www.youtube.com/@c/videos"},
            {
                "_type": "url",
                "ie_key": "Youtube",
                "id": "v3",
                "url": "https://y/v3",
                "title": "C",
                "thumbnails": [{"url": "https://i/v3/a.jpg"}, {"url": "https://i/v3/b.jpg"}],
            },
        ],
    }
    videos = {
        "_type": "playlist",
        "entries": [
            {
                "_type": "url",
                "ie_key": "Youtube",
                "id": "v1",
                "title": "A",
                "duration": 61.0,
                "timestamp": 1794218400,
                "url": "https://y/v1",
                "thumbnails": [
                    {"url": "https://i/v1/s.jpg", "width": 168},
                    {"url": "https://i/v1/l.jpg", "width": 480},
                    {"url": "https://i/v1/m.jpg", "width": 336},
                ],
            },
            {
                "_type": "url",
                "ie_key": "Youtube",
                "id": "v2",
                "title": "B",
                "upload_date": "20261102",
                "url": "https://y/v2",
            },
        ],
    }
    c = ctx(tmp_path)
    run, calls = runner(
        {"https://www.youtube.com/@c": channel, "https://www.youtube.com/@c/videos": videos}
    )
    items = await YT.list_items("https://www.youtube.com/@c", YT.validate({}), c, run)
    assert [(i.key, i.name, i.duration, i.date, i.thumb) for i in items] == [
        ("v1", "A", 61.0, "2026-11-09T10:00:00+00:00", "https://i/v1/l.jpg"),  # the biggest
        ("v2", "B", None, "2026-11-02", None),
        ("v3", "C", None, None, "https://i/v3/b.jpg"),  # the best, without sizes
    ]
    assert "--flat-playlist" in calls[0]
    assert "webpage_url" not in json.loads((c.job_dir / "playlist.json").read_text())

    c.selection = [items[0], items[2]]
    argv = YT.build_command("https://www.youtube.com/@c", YT.validate({}), c)
    assert argv[-3:] == [
        "--no-clean-info-json",
        "--load-info-json",
        str(c.job_dir / "selection.json"),
    ]
    chosen = json.loads((c.job_dir / "selection.json").read_text())
    assert [e["id"] for e in chosen["entries"]] == ["v1", "v3"]
    assert chosen["title"] == "Channel"

    # Sizes come from extracting each video in full, in a playlist cut down to them.
    argv, read = YT.details_command(YT.validate({}), c, [items[1], items[2]])
    assert argv[-3:] == [
        "--no-clean-info-json",
        "--load-info-json",
        str(c.job_dir / f"details-{items[1].idx}.json"),  # (a part's: others run too)
    ]
    assert flag(argv, "--print").startswith("%(.{playlist_index,")
    looked_up = json.loads((c.job_dir / f"details-{items[1].idx}.json").read_text())
    assert [e["id"] for e in looked_up["entries"]] == ["v2", "v3"]
    line = {
        "playlist_index": 2,
        "filesize_approx": 1234.5,
        "duration": 7,
        "upload_date": "20261103",
    }
    said = {"size": 1234, "duration": 7, "date": "2026-11-03"}
    assert read(json.dumps(line)) == (items[2], said)
    line |= {"width": 1920, "height": 1080}
    assert read(json.dumps(line)) == (items[2], said | {"width": 1920, "height": 1080})
    for noise in ("WARNING: slow", '{"playlist_index": 9}', '{"playlist_index": null}', "{}"):
        assert read(noise) is None
    # Pictures, of those listed without one (v2), and only then asked for: YouTube's have dozens
    assert flag(argv, "--print").endswith(",thumbnail,thumbnails})j")
    line = {"playlist_index": 2, "thumbnail": "https://i/v3/other.jpg"}
    assert "thumb" not in read(json.dumps(line))[1]  # (v3's: its own, as listed)
    argv, _ = YT.details_command(YT.validate({}), c, [items[0], items[2]])
    assert "thumbnail" not in flag(argv, "--print")


async def test_ytdlp_lists_a_single_video(tmp_path):
    video = {"id": "abc", "title": "Clip", "duration": 5, "filesize_approx": 123456.7}
    run, _ = runner({"https://vimeo.com/1": video})
    items = await YT.list_items("https://vimeo.com/1", YT.validate({}), ctx(tmp_path), run)
    assert [(i.key, i.size, i.data) for i in items] == [("abc", 123456, None)]
    assert YT.details_command(YT.validate({}), ctx(tmp_path), items) is None  # has its size
    c = ctx(tmp_path)
    c.selection = items
    assert YT.build_command("https://vimeo.com/1", YT.validate({}), c)[-2:] == [
        "--",
        "https://vimeo.com/1",
    ]


def test_a_playlists_page_without_its_videos_is_left_out(tmp_path):
    """YouTube sends one so at times: asked again in vain, yt-dlp ends its list there, and says so
    in a warning alone."""
    says = "WARNING: [youtube:tab] Incomplete data received. "
    tries = [f"{says}Retrying ({n}/3)..." for n in (1, 2, 3)]
    assert not YT.left_out(ctx(tmp_path), tries)
    [part] = told(YT.left_out(ctx(tmp_path), [*tries, f"{says}Giving up after 3 retries"]))
    assert part == {"what": "video", "count": None, "why": "Connection lost"}
    assert part["why"] in FOR_NOW  # (listed again a while later)


def test_ytdlp_s_own_lines_are_its_own(tmp_path):
    """yt-dlp's lines for dl-ui are its run's: a site's text it prints (a server's reason for an
    error, whose bare CR ends a line) can't pose as one."""
    c, state = ctx(tmp_path), JobState()
    progress = '{"status": "downloading", "downloaded_bytes": 9, "total_bytes": 10}'
    for posed in (
        f'[dlui] {progress} {{"id": "a", "title": "Posed"}}',
        "[dlui-size] a 1",
        '[dlui-pp] {"status": "started", "postprocessor": "Merger"}',
    ):
        for stream in ("out", "err"):
            YT.parse_line(posed, stream, state, c)
    assert (state.title, state.progress, state.stats, state.notes) == (None, None, {}, {})


def test_ytdlp_videos_that_fail_this_time(tmp_path):
    """A video's error that isn't its being gone: it failed this time, tried again. The one it
    names, else the one it's on (a download's error names none), as a listing has it; of a job
    not listed, the one it's on alone (another named may be the playlist's: its site's error)."""
    c, state = ctx(tmp_path), JobState()
    on = '{"status": "downloading", "downloaded_bytes": 1, "total_bytes": 9}'
    YT.parse_line(
        marked(f'[dlui] {on} {{"id": "v1", "original_url": "https://y/v1"}}', c), "out", state, c
    )
    YT.parse_line(
        "ERROR: unable to download video data: HTTP Error 403: Forbidden", "err", state, c
    )
    YT.parse_line(
        "ERROR: [youtube:tab] UCabc: Unable to download API page: HTTP Error 429: Too Many "
        "Requests",
        "err",
        state,
        c,
    )
    assert state.failed_files == {"v1": "unable to download video data: HTTP Error 403: Forbidden"}
    assert state.failed == 2 and not YT.finish(1, state, c).ok  # (its site's error too)
    listed = JobState()
    link = "https://f/videos/%C3%A9p4.mp4"  # ("ép4", to yt-dlp)
    feed = Item(link, "ép4.mp4", data={"url": link})
    c.selection = [Item("https://y/v2", "v2"), Item("v3", "v3"), feed]  # (by link, or by id)
    YT.parse_line(
        marked(f'[dlui] {on} {{"id": "v2", "original_url": "https://y/v2"}}', c), "out", listed, c
    )
    YT.parse_line("ERROR: [generic] v2: Unable to extract the video", "err", listed, c)
    YT.parse_line("ERROR: [youtube] v3: The page needs to be reloaded", "err", listed, c)
    # One it isn't on yet, named by the id yt-dlp gives one known by its link alone
    YT.parse_line("ERROR: [generic] ép4: HTTP Error 503: Service Unavailable", "err", listed, c)
    assert listed.failed_files == {
        "https://y/v2": "Unable to extract the video",
        "v3": "The page needs to be reloaded",
        link: "HTTP Error 503: Service Unavailable",
    }


def test_ytdlp_videos_that_are_gone(tmp_path):
    """Removed, deleted, private or not found; not those that another proxy (a country),
    cookies (members, age) or a later try (its site down for now) could get."""
    c, state = ctx(tmp_path), JobState()
    for line in (
        "ERROR: [youtube] gone1: Video unavailable. This video has been removed by the uploader",
        "ERROR: [youtube] geo1: Video unavailable. The uploader has not made this video "
        "available in your country",
        "ERROR: [youtube] priv1: Private video. Sign in if you've been granted access to this "
        "video",
        "ERROR: [youtube] age1: Sign in to confirm your age. This video may be inappropriate",
        "ERROR: [generic] ep2: Unable to download webpage: HTTP Error 404: Not Found (caused by "
        "<HTTPError 404: Not Found>)",
        "ERROR: [generic] ep3: Unable to download webpage: HTTP Error 503: Service Unavailable",
        "ERROR: unable to download video data: HTTP Error 403: Forbidden",
    ):
        YT.parse_line(line, "err", state, c)
    assert state.gone == {
        "gone1": "Video unavailable. This video has been removed by the uploader",
        "priv1": "Private video. Sign in if you've been granted access to this video",
        "ep2": "Unable to download webpage: HTTP Error 404: Not Found",
    }
    assert state.failed == 7
    # Of a run of chosen videos, as they were listed: a feed's by their links
    listed, link = JobState(), "https://f/videos/ep2.mp4?t=1"
    c.selection = [Item("gone1", "a"), Item(link, "ep2.mp4", data={"url": link})]
    for line in (
        "ERROR: [youtube] gone1: Video unavailable. This video has been removed by the uploader",
        "ERROR: [generic] ep2: Unable to download webpage: HTTP Error 404: Not Found",
        "ERROR: [generic] ep9: Unable to download webpage: HTTP Error 404: Not Found",
    ):
        YT.parse_line(line, "err", listed, c)
    assert list(listed.gone) == ["gone1", link, "ep9"]  # (one not chosen: as named)
    assert YT.gone_keys(c) == {key: why for key, why in (state.gone | listed.gone).items()}


@pytest.mark.parametrize(
    ("why", "gone", "again"),
    [
        ("Video unavailable. This video has been removed by the uploader", True, False),
        ("This content is no longer available", True, False),
        ("Private video. Sign in if you've been granted access to this video", True, False),
        # Its site for now
        ("Video unavailable. This content isn't available, try again later. …", False, True),
        ("Video unavailable. YouTube is requiring a captcha challenge", False, True),
        ("Service temporarily unavailable", False, True),
        ("This video is currently unavailable. It may still be processing", False, True),
        ("Model is in a private show", False, True),
        # Through another profile, or signed in
        ("This video may be deleted or geo-restricted. … try a VPN or a proxy", False, True),
        ("The uploader has not made this video available in your country", False, True),
    ],
)
def test_ytdlp_videos_that_may_come_later(tmp_path, why, gone, again):
    """Gone for good, or for now: in a playlist (left out of later runs, or not), and alone (the
    job not tried again, or tried)."""
    c, state = ctx(tmp_path), JobState()
    c.selection = [Item("v1", "a"), Item("v2", "b")]
    YT.parse_line(f"ERROR: [site] v1: {why}", "err", state, c)
    assert ("v1" in state.gone, "v1" in state.failed_files) == (gone, not gone)
    c.selection, alone = None, JobState()
    (c.job_dir / "gone.tsv").unlink(missing_ok=True)
    YT.parse_line(f"ERROR: [site] v1: {why}", "err", alone, c)
    outcome = YT.finish(1, alone, c)
    assert (outcome.ok, outcome.permanent) == (False, not again)


async def test_ytdlp_lists_a_channels_playlists_a_few_at_a_time(tmp_path):
    """Each a yt-dlp of its own: as many at once as its profile's lookups, not hundreds; their
    videos in their order."""
    playlists = {
        "_type": "playlist",
        "extractor_key": "YoutubeTab",
        "webpage_url": "https://www.youtube.com/@c/playlists",
        "entries": [
            {"_type": "url", "ie_key": "YoutubeTab", "url": f"https://y/list{n}"} for n in range(9)
        ],
    }
    running, most = 0, 0

    async def run(argv: list[str]) -> str:
        nonlocal running, most
        if argv[-1] == playlists["webpage_url"]:
            return json.dumps(playlists)
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        n = argv[-1].removeprefix("https://y/list")
        return json.dumps({"entries": [{"_type": "url", "id": f"v{n}", "url": f"https://y/v{n}"}]})

    c = ctx(tmp_path)
    c.lookups = 2
    items = await YT.list_items(playlists["webpage_url"], YT.validate({}), c, run)
    assert [item.key for item in items] == [f"v{n}" for n in range(9)]
    assert most == 2


def test_ytdlp_titles_from_names_with_ids_cut_to_40_bytes():
    """Its file names cut a video's id to 40 bytes, not characters: the title is what's before
    it, however many bytes its characters are."""
    assert ytdlp._title_of("あ" * 20, f"/d/YouTube/U/My Video [{'あ' * 13}].mp4") == "My Video"
    assert ytdlp._title_of("abc", "/d/YouTube/U/T [abc].mp4") == "T"


async def test_ytdlp_title_from_flat_items_nested_and_details(tmp_path):
    """Untitled flat playlists still get a title from flat entry metadata, expanded nested
    playlists, a single titled item, or background details_command lookups."""
    c = ctx(tmp_path)
    (c.job_dir / "playlist.json").write_text('{"id": "x"}')
    entries = [Item("a", "V1", data={"id": "a", "uploader": "Creator"}), Item("b", "V2", data={})]
    assert YT.listing_title(entries, c) == "Creator"
    assert YT.listing_title([Item("a", "Only video", titled=True, data={"id": "a"})], c) == (
        "Only video"
    )

    _, read = YT.details_command(YT.validate({}), c, entries)
    line = {"playlist_index": 1, "filesize": 100, "uploader": "Full Creator"}
    assert read(json.dumps(line)) == (
        entries[0],
        {"size": 100, "duration": None, "date": None, "job_title": "Full Creator"},
    )

    outer = {
        "id": "u",
        "extractor_key": "YoutubeTab",
        "entries": [{"_type": "url", "ie_key": "YoutubeTab", "url": "https://y/tab"}],
    }
    inner = {"id": "t", "uploader": "Nested Channel", "entries": [{"id": "v1", "title": "V1"}]}

    async def run(argv: list[str]) -> str:
        return json.dumps(inner if argv[-1] == "https://y/tab" else outer)

    nested = tmp_path / "nested"
    nested.mkdir()
    c2 = ctx(nested)
    items = await YT.list_items("https://y/u", YT.validate({}), c2, run)
    assert YT.listing_title(items, c2) == "Nested Channel"
