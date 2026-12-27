"""Unit tests: options, proxies, command lines, output parsers, errors, Auto mode."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import random
import re
import shlex
import socket
import struct
import subprocess
import sys
import time
import zipfile
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from PIL import Image
from yt_dlp.extractor import gen_extractor_classes

from dlui import alike, safefs
from dlui.config import Settings
from dlui.db import Database
from dlui.disk import storage, sums
from dlui.disk.storage import anonymous_volume
from dlui.downloaders import (
    Item,
    Media,
    RunContext,
    cyberdl,
    default_registry,
    gallerydl,
    listed,
    mega,
    megatools,
    megatools_run,
    opendir,
    ytdlp,
)
from dlui.downloaders.auto import BEST, TOOLS, Preference, domain
from dlui.downloaders.base import (
    Downloader,
    JobState,
    Probed,
    Unsuited,
    fetch_args,
    fit_name,
    limit_rate,
    mended,
    same_server,
    told,
    url_basename,
)
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.matchers import site_label
from dlui.downloaders.megatools_run import (
    NO_COLLECTIONS,
    agree,
    certain,
    handling_order,
    link_id,
    link_kind,
    numbers,
    parse_list,
    parse_tree,
    size_of,
)
from dlui.downloaders.options import OptionError, OptionSpec, validate_options
from dlui.downloaders.rates import MOST, format_rate, kept_rate, parse_rate
from dlui.downloaders.registry import Registry, given_after
from dlui.downloaders.ytdlp import YtDlp
from dlui.errors import JobError, NoSourceNow, OverQuota, UserError
from dlui.jail import sandbox
from dlui.jail.ffmpeg import around
from dlui.jail.sandbox import Secret
from dlui.media import previews, thumbs
from dlui.media.previews import rest as REST  # (the tests' own does nothing: conftest)
from dlui.proxies import (
    GEO_URL,
    ProxyError,
    ProxyProfile,
    cache_key,
    exit_info,
    normalize_proxy_url,
    redact,
    remote_dns,
    scrubbed_env,
    submitted_url,
)
from dlui.queue import JobManager, copies, partials, progress, tasks
from dlui.queue.commands import logged_command
from dlui.queue.files import _name
from dlui.queue.progress import Pace
from dlui.queue.runs import Run
from dlui.queue.tasks import PICTURES, SIZES
from dlui.queue.turns import AHEAD, Shared, Turns
from dlui.reasons import FOR_NOW
from dlui.store import FIRST, GRAB, PAUSED, QUEUED, RETRY_FILES, RUNNING, Job, Store
from tests.support.servers import scene, video
from tests.test_alike import prints

REG = default_registry()
YT, GDL, CURL = REG.get("ytdlp"), REG.get("gallerydl"), REG.get("curl")
MEGA = REG.get("megatools")
# MEGA's links: a file's (its key: 43 characters), a folder's (22), one of a folder's files
MEGA_FILE = "https://mega.nz/file/AbCdEfGh#0123456789abcdefghijklmnopqrstuvwxyzABCDEFG"
MEGA_FOLDER = "https://mega.nz/folder/hhhhhhhz#ms1HLf-D_9R3CoIFHwPJ3g"
SOCKS = ProxyProfile("home", "Home", "socks5h://user:p%40ss@host.docker.internal:1080")
HTTP = ProxyProfile("corp", "Corp", "http://proxy.lan:3128")


def ctx(tmp_path: Path, proxy=None, url="https://example.com/x", cookies=None) -> RunContext:
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    (tmp_path / "dl").mkdir(exist_ok=True)  # as the queue makes sure, before a download
    return RunContext(
        url=url,
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "cfg",
        job_dir=job_dir,
        proxy=proxy,
        cookies=cookies,
    )


def marked(line: str, c: RunContext) -> str:
    """A line of yt-dlp's own (``[dlui] ...``, ``[dlui-pp] ...``), as its run marks them: with
    the run's token; any other as it is."""
    return re.sub(r"^\[(dlui(?:-\w+)?)\] ", lambda m: f"[{m[1]} {c.token}] ", line)


def flag(argv: list[str], name: str) -> str | None:
    """Value following the last occurrence of ``name`` in argv."""
    idx = [i for i, a in enumerate(argv) if a == name]
    return argv[idx[-1] + 1] if idx else None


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


def values(argv: list[str], name: str) -> list[str]:
    """The values following each occurrence of ``name`` in argv."""
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == name]


def secret(argv: list[str], name: str) -> str:
    """What the one file that dl-ui gives a command in memory after ``name`` says (but for the
    headers it gives curl: ``sent``)."""
    found = [value for value in values(argv, name) if isinstance(value, Secret)]
    found = [value for value in found if value != "<headers.curlrc>"]
    assert len(found) == 1, argv
    return found[0].text


def sent(argv: list[str]) -> dict[str, str]:
    """The headers that dl-ui gives a curl command, in a file in memory."""
    text = next(value.text for value in values(argv, "-K") if value == "<headers.curlrc>")
    lines = [json.loads(line.removeprefix("header = ")) for line in text.splitlines()]
    return dict(line.split(": ", 1) for line in lines)


def ytdlp_proxy(argv: list[str]) -> list[str]:
    """yt-dlp's proxy settings, from its config file of the profile's."""
    return shlex.split(secret(argv, "--config-locations"))


def gallerydl_proxy(argv: list[str]) -> Any:
    """gallery-dl's proxy, from its config file of the profile's."""
    return json.loads(secret(argv, "-c"))["proxy"]


# --- options ----------------------------------------------------------------


def test_options_fill_defaults_and_coerce():
    specs = (
        OptionSpec("a", "A", "bool", default=False),
        OptionSpec("b", "B", "select", default="x", choices=(("x", "X"), ("y", "Y"))),
        OptionSpec("d", "D", "text", default="", pattern=r"\d+"),
    )
    assert validate_options(specs, None) == {"a": False, "b": "x", "d": ""}
    assert validate_options(specs, {"a": "true", "d": " 42 "}) == {"a": True, "b": "x", "d": "42"}
    for bad in ({"zzz": 1}, {"b": "q"}, {"d": "abc"}, {"d": "1\n2"}, {"a": "maybe"}):
        with pytest.raises(OptionError):
            validate_options(specs, bad)
    with pytest.raises(OptionError, match=r"^tool: D: invalid value 'x'$"):
        validate_options(specs, {"d": "x"}, "tool")


def test_every_plugin_default_validates():
    for downloader in REG.all():
        validate_options(downloader.options, {})
    # An option a tool no longer has is dropped (curl's own, before 3.4)
    assert CURL.validate({"user_agent": "Mine/1.0"}) == CURL.validate({})


# --- proxy URLs --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("socks5h://Host.Docker.Internal:1080", "socks5h://host.docker.internal:1080"),
        ("SOCKS5H://10.0.0.2:9050/", "socks5h://10.0.0.2:9050"),
        ("http://u:p%40ss@proxy.lan:3128", "http://u:p%40ss@proxy.lan:3128"),
        ("socks5h://[::1]:1080", "socks5h://[::1]:1080"),
    ],
)
def test_normalize_proxy_url(raw, expected):
    assert normalize_proxy_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "host:1080", "ftp://h:21", "socks5h://host", "socks5h://h:1080/path", "socks5h://:1080"],
)
def test_normalize_proxy_url_rejects(raw):
    with pytest.raises(ProxyError):
        normalize_proxy_url(raw)


def test_socks5_is_turned_down():
    """socks5:// has the tools look up host names here, around the proxy: socks5h:// leaves
    them to it. Saved ones (an older dl-ui's) become socks5h:// as dl-ui starts."""
    with pytest.raises(ProxyError, match="use socks5h://"):
        normalize_proxy_url("SOCKS5://u:p@10.0.0.2:9050")
    assert remote_dns("socks5://u:p@10.0.0.2:9050") == "socks5h://u:p@10.0.0.2:9050"
    for url in ("socks5h://h:1080", "http://socks5://x", "https://h:443"):
        assert remote_dns(url) == url


def test_masking_and_redaction():
    url = "socks5h://user:secret@h:1080"
    assert redact(url) == "socks5h://user:••••@h:1080"
    assert submitted_url("socks5h://user:••••@H:1080", url) == "socks5h://user:secret@h:1080"
    assert submitted_url("socks5h://h:1080", url) == "socks5h://h:1080"
    with pytest.raises(ProxyError, match="full proxy URL"):
        submitted_url("socks5h://user:••••@h:1081")  # nothing saved to fill in
    # The saved password only goes to its own proxy (scheme, host and port), as its own user.
    for elsewhere in (
        "http://user:••••@h:1080",
        "socks5h://user:••••@evil:1080",
        "socks5h://user:••••@h:1081",
        "socks5h://other:••••@h:1080",
    ):
        with pytest.raises(ProxyError, match="password again"):
            submitted_url(elsewhere, url)
    with pytest.raises(ProxyError, match="password again"):
        submitted_url("http://user:••••@h:8443", "https://user:secret@h:8443")
    with pytest.raises(ProxyError, match="Invalid port"):
        submitted_url("socks5h://user:••••@h:99999", url)
    line = "$ yt-dlp --proxy socks5h://user:secret@h:1080 -- 'https://a/b'"
    assert "secret" not in redact(line)
    assert ProxyProfile("x", "X", url).public()["url"] == "socks5h://user:••••@h:1080"


def test_exit_info():
    geojs = '{"ip": "203.0.113.7", "city": "Frankfurt am Main", "country": "Germany",'
    geojs += ' "country_code": "DE", "organization_name": "Unknown", "timezone": "Europe/Berlin"}'
    assert exit_info(geojs) == {
        "ip": "203.0.113.7",
        "place": "Frankfurt am Main, Germany",
        "country_code": "DE",
        "timezone": "Europe/Berlin",
        "org": None,
    }
    # GeoJS often knows no city for a hosting provider's address.
    hosted = '{"ip": "198.51.100.4", "region": "California", "country": "United States",'
    hosted += ' "country_code": "US", "organization_name": "Google LLC"}'
    assert exit_info(hosted)["place"] == "California, United States"
    bare = exit_info("2001:db8::1\n")  # the IP alone: GeoJS is asked for the rest
    assert (bare["ip"], bare["place"]) == ("2001:db8::1", "")
    assert exit_info("<!doctype html><title>Hi</title>") is None
    assert exit_info('{"origin": "1.2.3.4"}') is None
    assert Settings.model_fields["proxy_test_url"].default == GEO_URL


def test_scrubbed_env_drops_proxy_variables():
    env = scrubbed_env({"HTTPS_PROXY": "x", "all_proxy": "y", "No_Proxy": "z", "PATH": "/bin"})
    assert env["PATH"] == "/bin"
    assert env["DENO_NO_UPDATE_CHECK"] == "1"  # nothing calls home
    assert not {"HTTPS_PROXY", "all_proxy", "No_Proxy"} & set(env)


def test_dl_ui_keeps_its_memory_from_the_tools():
    """dl-ui isn't dumpable, so processes of its user can't read its memory or environment
    (its password), whatever the kernel's ptrace setting; what it starts is, once started."""
    dumpable = "ctypes.CDLL(None).prctl(3, 0, 0, 0, 0)"  # PR_GET_DUMPABLE
    child = f"import ctypes; print({dumpable})"
    code = (
        "import ctypes, subprocess, sys; from dlui.__main__ import harden; harden(); "
        f"print({dumpable}, flush=True); subprocess.run([sys.executable, '-c', {child!r}])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["0", "1"]


def test_tools_get_only_what_they_need_of_the_environment():
    """Never dl-ui's own settings, such as its password, nor anything else it was given."""
    given = {
        "DLUI_PASSWORD": "hunter2",
        "DLUI_CONFIG_DIR": "/config",
        "AWS_SECRET_ACCESS_KEY": "k",
        "PATH": "/bin",
        "HOME": "/home/u",
        "TZ": "Europe/Paris",
        "XDG_CACHE_HOME": "/config/cache",
        "DENO_DIR": "/config/cache/deno",
        "PYTHONPATH": "/x",
        "MEGATOOLS_API_URL": "http://m",
        "SSL_CERT_FILE": "/etc/ca.pem",
        "LANG": "de_DE.UTF-8",
    }
    env = scrubbed_env(given)
    assert not {"DLUI_PASSWORD", "DLUI_CONFIG_DIR", "AWS_SECRET_ACCESS_KEY"} & set(env)
    kept = ("PATH", "HOME", "TZ", "XDG_CACHE_HOME", "DENO_DIR", "PYTHONPATH", "SSL_CERT_FILE")
    assert all(env[name] == given[name] for name in (*kept, "MEGATOOLS_API_URL"))
    assert env["LANG"] == env["LC_ALL"] == "C.UTF-8"  # the tools' output is read as UTF-8
    # Through a profile, whatever falls back to them keeps to it.
    env = scrubbed_env({"HTTPS_PROXY": "x", "no_proxy": "*"}, SOCKS.url)
    assert {k: v for k, v in env.items() if "proxy" in k.lower()} == {
        name: SOCKS.url
        for var in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy")
        for name in (var, var.upper())
    }


def test_ffmpeg_never_fetches_around_a_proxy():
    """FFmpeg only goes through http:// proxies, and only over http(s)."""
    live = ["-y", "-headers", "Referer: https://a.b/\r\n", "-i", "https://a.b/live.m3u8"]
    live += ["-c", "copy", "-metadata", "purl=https://a.b/", "file:out.mp4"]
    assert around(live, HTTP.url) is None
    for proxy in (SOCKS.url, "socks5://p:1080", "https://p:443", ""):
        assert around(live, proxy) == "https://a.b/live.m3u8"
    for url in ("rtmp://a.b/live", "async:http://a.b/x", "tcp://a.b:80", "srt://a.b:9000"):
        assert around(["-i", url, "file:out.flv"], HTTP.url) == url
    assert around(["-show_streams", "https://a.b/x.mp4"], SOCKS.url)  # ffprobe's input
    local = ["-i", "file:a.mp4", "-i", "/tmp/b.m4a", "-i", "pipe:0", "-i", "-", "-i", "c.txt"]
    local += ["-map", "0:v", "-map", "1:a", "file:out.mkv"]
    assert around(local, SOCKS.url) is None


# --- command lines --------------------------------------------------------------------------


def test_ytdlp_command_defaults(tmp_path):
    url = "https://www.youtube.com/watch?v=abc"
    argv = YT.build_command(url, validate_options(YT.options, {}), ctx(tmp_path))
    assert argv[1] == "--ignore-config"
    assert "--no-playlist" in argv
    assert flag(argv, "-S") == "res:1080,ext:mp4:m4a"
    assert flag(argv, "--merge-output-format") == "mp4"
    # Best: the biggest video there is, its format only between those alike
    best = YT.build_command(url, validate_options(YT.options, {"quality": "best"}), ctx(tmp_path))
    assert flag(best, "-S") == "res,ext:mp4:m4a"
    mkv = validate_options(YT.options, {"quality": "best", "container": "mkv"})
    assert "-S" not in YT.build_command(url, mkv, ctx(tmp_path))  # (yt-dlp's own: by size)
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

    argv = command()
    assert "--embed-metadata" in argv and "--embed-thumbnail" in argv and "--write-subs" not in argv
    assert "--sponsorblock-remove" not in argv and "--download-archive" not in argv
    assert "--no-playlist" in argv and "--yes-playlist" not in argv
    assert "--embed-metadata" not in command(embed_metadata=False)
    assert "--embed-thumbnail" not in command(embed_thumbnail=False)
    assert "--embed-thumbnail" not in command(container="webm")  # (it can't hold one)
    assert "--embed-thumbnail" in command(container="webm", quality="audio")
    cut = command(cut_sponsor=True, cut_interaction=True)
    assert flag(cut, "--sponsorblock-remove") == "sponsor,interaction"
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
    they're turned off; a job from before that choice gets them too."""
    url = "https://www.youtube.com/watch?v=abc"

    def command(**options) -> list[str]:
        opts = validate_options(YT.options, {"subtitles": True, **options})
        return YT.build_command(url, opts, ctx(tmp_path))

    assert flag(command(), "--sub-langs") == "en.*"
    assert "--write-subs" in command() and "--write-auto-subs" in command()
    assert "--write-auto-subs" not in command(auto_subs=False)
    older = validate_options(YT.options, {"subtitles": True})
    del older["auto_subs"]
    assert "--write-auto-subs" in YT.build_command(url, older, ctx(tmp_path))
    no_subs = YT.build_command(url, validate_options(YT.options, {}), ctx(tmp_path))
    assert "--write-subs" not in no_subs and "--write-auto-subs" not in no_subs


def test_speed_limits_in_either_case(tmp_path):
    for tool in (YT, GDL, CURL, MEGA):
        spec = next(o for o in tool.options if o.key == "rate_limit")
        assert re.fullmatch(spec.pattern, "5m") and re.fullmatch(spec.pattern, "1.5G")
        opts = validate_options(tool.options, {"rate_limit": "5m"})
        assert opts["rate_limit"] == "5m"
        assert tool.validate({"rate_limit": "1024G"})["rate_limit"] == "1024G"
        with pytest.raises(OptionError, match=r"Max speed: .* more than 1024G"):
            tool.validate({"rate_limit": "99999999999999G"})  # (more than the tools take)
        # One an older dl-ui took: none
        url, old = MEGA_FILE if tool is MEGA else "https://a.b/c", "99999999999999G"
        argv = tool.build_command(url, {**tool.validate({}), "rate_limit": old}, ctx(tmp_path))
        assert not {"--limit-rate", "--limit-speed"} & set(argv)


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

    ext, thumbnails = parsing()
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
    opts = validate_options(YT.options, {"quality": "audio", "audio_format": "mp3"})
    argv = YT.build_command("https://vimeo.com/1", opts, ctx(tmp_path, SOCKS))
    assert flag(argv, "--audio-format") == "mp3"
    assert "-x" in argv
    assert ytdlp_proxy(argv)[:2] == ["--proxy", SOCKS.url]
    assert flag(argv, "--downloader") == "dash,m3u8:native"


def test_ytdlp_http_proxy_keeps_ffmpeg(tmp_path):
    argv = YT.build_command(
        "https://vimeo.com/1", validate_options(YT.options, {}), ctx(tmp_path, HTTP)
    )
    assert ytdlp_proxy(argv)[:2] == ["--proxy", HTTP.url]
    assert "--downloader" not in argv


def test_ytdlp_user_config(tmp_path):
    c = ctx(tmp_path)
    (c.config_dir / "yt-dlp").mkdir(parents=True)
    (c.config_dir / "yt-dlp" / "config").write_text("--no-mtime\n")
    argv = YT.build_command("https://x.y/v", validate_options(YT.options, {}), c)
    # After the profile's: yt-dlp takes it first, then the profile's, which wins.
    locations = values(argv, "--config-locations")
    assert isinstance(locations[0], Secret)
    assert locations[1:] == [str(c.config_dir / "yt-dlp" / "config")]


def test_gallerydl_command(tmp_path):
    # (a range, and Skip videos, as before 3.4: gone, as the file picker chooses files instead;
    # and a download archive: a file on disk is skipped, as gallery-dl does by itself)
    opts = GDL.validate({"range": "1-5", "images_only": True, "archive": True})
    assert opts == validate_options(GDL.options, {})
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


def test_curl_command_names_and_resume(tmp_path):
    opts = validate_options(CURL.options, {})
    argv = CURL.build_command("https://ex.com/a/file.zip", opts, ctx(tmp_path))
    assert argv[1] == "-q"
    assert flag(argv, "-o") == "file.zip"
    assert flag(argv, "-C") == "-"
    assert flag(argv, "--output-dir") == str(tmp_path / "dl" / "ex.com")
    assert secret(argv, "-K") == 'noproxy = "*"\n'
    assert flag(argv, "--proto") == "=http,https"
    assert (flag(argv, "--speed-limit"), flag(argv, "--speed-time")) == ("1", "60")  # stalls
    assert flag(argv, "-D") == "-"  # the response headers: whether the server can resume
    # A server that can't send part of a file: the download starts over
    no_ranges = replace(ctx(tmp_path), last={"ranges": False})
    argv = CURL.build_command("https://ex.com/a/file.zip", opts, no_ranges)
    assert flag(argv, "-o") == "file.zip"
    assert "-C" not in argv
    # no file-like name: let the server name it (no resume possible)
    argv = CURL.build_command("https://ex.com/download?id=3", opts, ctx(tmp_path, SOCKS))
    assert "-J" in argv
    assert "-C" not in argv
    assert secret(argv, "-K") == f'proxy = "{SOCKS.url}"\nnoproxy = ""\n'
    assert CURL.resumable("https://ex.com/download?id=3", opts, {"ranges": True}) is False
    # Starting over, what the last run left keeps its own name: the file gets the server's.
    left = tmp_path / "dl" / "ex.com" / "served.zip"
    left.parent.mkdir(parents=True, exist_ok=True)
    left.write_bytes(b"part")
    CURL.build_command(
        "https://ex.com/download?id=3", opts, replace(ctx(tmp_path), last={"partial": str(left)})
    )
    assert not left.exists()
    kept = [p.name.rsplit(".", 1)[0] for p in left.parent.glob("served*")]
    assert kept == ["served.zip.partial"]
    assert CURL.resumable("https://ex.com/a/file.zip", opts, {}) is None  # not known yet


def test_curl_keeps_a_links_credentials_off_its_command_line(tmp_path):
    """``user:password@``: in a file of curl's own (a command line is anyone's to read), the link
    going without them, as it's downloaded and as its server is asked what it is."""
    url = "https://me:s3cret@ex.com/a/file.zip"
    c, options = ctx(tmp_path, url=url), CURL.validate({})
    for argv in (CURL.build_command(url, options, c), CURL._probe_command(url, options, c, True)):
        assert "s3cret" not in " ".join(argv) and argv[-1] == "https://ex.com/a/file.zip"
        configs = [value.text for value in values(argv, "-K") if isinstance(value, Secret)]
        assert 'user = "me:s3cret"\n' in configs


async def test_ytdlp_and_gallerydl_keep_a_links_credentials_off_their_command_lines(tmp_path):
    """``user:password@``, as it's listed and named (and gallery-dl's downloaded): yt-dlp's link
    in a file of their own (a command line is anyone's to read), which it keeps to the link's
    server; gallery-dl's without them (its direct link's Referer would send them on), and they go
    apart, in its config, for a direct link's request alone. (yt-dlp's downloads and clips go
    from its listing: ``test_ytdlp_downloads_…``.)"""
    url = "https://me:s3cret@ex.com/a/pic.jpg"
    c, asked = ctx(tmp_path, url=url), []

    async def run(argv: list[str], **_: Any) -> str:
        asked.append(argv)
        found = {"id": "a", "title": "A", "path": "x/a.jpg", "url": None, "size": None}
        return json.dumps(found | {"date": None, "duration": None, "image": True, "video": False})

    for tool in (YT, GDL):
        options = tool.validate({})
        asked.clear()
        if tool is GDL:
            asked.append(tool.build_command(url, options, c))
        await tool.list_items(url, options, c, run)
        await tool.find_title(url, options, c, run)
        assert len(asked) == (3 if tool is GDL else 2)
        for argv in asked:
            assert "s3cret" not in " ".join(argv), argv
            if tool is YT:
                assert secret(argv, "--batch-file") == f"{url}\n", argv
            else:
                assert argv[-2:] == ["--", "https://ex.com/a/pic.jpg"], argv
    told = json.loads(secret(GDL.build_command(url, GDL.validate({}), c), "-c"))
    auth = "Basic " + base64.b64encode(b"me:s3cret").decode()
    assert told["extractor"] == {"directlink": {"headers": {"Authorization": auth}}}
    plain = ctx(tmp_path, url="https://ex.com/a/pic.jpg")  # (none: as it is, named as it was)
    for tool in (YT, GDL):
        argv = tool.build_command(plain.url, tool.validate({}), plain)
        assert argv[-2:] == ["--", "https://ex.com/a/pic.jpg"]
    assert "extractor" not in json.loads(
        secret(GDL.build_command(plain.url, GDL.validate({}), plain), "-c")
    )


def test_names_with_other_digits_sort_by_their_decimal_ones():
    """Superscript, subscript and circled digits are no numbers to sort by ("2²": 2, then "²"),
    so the files shown first are found whatever their names."""
    names = ["10²", "2²", "①", "x²", "1₀2.png"]
    assert sorted(names, key=previews._natural) == ["1₀2.png", "2²", "10²", "x²", "①"]
    files = [Item(name, name, idx=n) for n, name in enumerate(names)]
    assert {item.name for item in previews.firsts(files, 1)} >= {"1₀2.png", "①"}  # (either way)


async def test_curl_lists_its_one_file_as_its_written_and_once_saved(tmp_path):
    """curl's listing is the one file a job's runs write (nothing is run): as one writes it, by its
    name then, to play as far as it's there (the file its run is on, as far as it is); then as it
    was saved, found there, and a video's clips cut from it."""
    url, context = "https://ex.com/a/clip.mp4", ctx(tmp_path, url="https://ex.com/a/clip.mp4")
    options = validate_options(CURL.options, {})
    assert CURL.can_list and CURL.one_file
    assert await CURL.list_items(url, options, context, run=None) is None  # nothing there yet
    assert CURL.done_keys(context) == set()
    saved = tmp_path / "dl" / "ex.com" / "clip (1).mp4"  # (its name was taken)
    saved.parent.mkdir()
    saved.write_bytes(b"x" * 4)
    state = JobState()
    state.update(partial=str(saved), bytes_done=4, bytes_total=10)  # (as its run writes it)
    context.last = dict(state.stats)  # (its job's, as its listing has them)
    [item] = await CURL.list_items(url, options, context, run=None)
    assert (item.key, item.name, item.url, item.done) == (url, "clip (1).mp4", url, False)
    CURL.poll(state, context)
    assert [state.stats[k] for k in ("downloading", "file_bytes", "file_size")] == [[url], 4, 10]
    assert CURL.partial(context, item, state) == str(saved) and CURL.done_keys(context) == set()
    assert CURL.partial(context, replace(item, key="other"), state) is None
    saved.write_bytes(b"x" * 10)
    state.update(partial=None)  # (saved)
    CURL.poll(state, context)
    assert state.stats["downloading"] == [] and CURL.partial(context, item, state) is None
    context.files = [str(saved)]
    [item] = await CURL.list_items(url, options, context, run=None)
    assert (item.key, item.name, item.url) == (url, "clip (1).mp4", url)
    assert CURL.done_keys(context) == {url}
    assert CURL.paths(context, [item]) == {url: str(saved)}
    assert CURL.sizes(context, [item]) == {url: 10}
    done = replace(item, done=True)  # (as the listing marks it: done_keys)
    assert CURL.previews(done) and not CURL.previews(replace(done, name="a.iso"))
    assert not CURL.previews(item)  # (not downloaded: in the trash, say)
    saved.unlink()
    assert CURL.paths(context, [item]) == {}  # deleted: not there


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
    argv = YT.build_command(page("list"), validate_options(YT.options, {}), c)
    assert argv[-2:] == ["--", page("aaa")]  # (no playlist listed: by its link)


def test_curl_writes_only_its_own_file(tmp_path):
    """A job's file is one no other file had when it first ran: another job's, or one
    already there, is never resumed as if it were its own."""
    opts = validate_options(CURL.options, {})
    folder = tmp_path / "dl" / "ex.com"
    first = ctx(tmp_path)
    argv = CURL.build_command("https://ex.com/v1/setup.exe", opts, first)
    assert flag(argv, "-o") == "setup.exe"
    assert first.last["output"] == "setup.exe"  # kept for its next runs (stats.output)
    assert (folder / "setup.exe").read_bytes() == b""  # claimed: nothing else takes it
    (folder / "setup.exe").write_bytes(b"first job's")
    # Another link with the same name, and a third: names of their own
    second = ctx(tmp_path)
    assert flag(CURL.build_command("https://ex.com/v2/setup.exe", opts, second), "-o") == (
        "setup (1).exe"
    )
    assert flag(CURL.build_command("https://ex.com/v3/setup.exe", opts, ctx(tmp_path)), "-o") == (
        "setup (2).exe"
    )
    # The first job's next run resumes its own file
    again = replace(ctx(tmp_path), last={"output": "setup.exe", "ranges": True})
    argv = CURL.build_command("https://ex.com/v1/setup.exe", opts, again)
    assert (flag(argv, "-o"), flag(argv, "-C")) == ("setup.exe", "-")
    assert (folder / "setup.exe").read_bytes() == b"first job's"
    # One that wrote its file before dl-ui kept names (it knows whether its server resumes)
    old = replace(ctx(tmp_path), last={"ranges": True})
    assert flag(CURL.build_command("https://ex.com/v1/setup.exe", opts, old), "-o") == "setup.exe"
    # Numbered names keep their extension, a double one too
    for name, numbered in [
        ("a.tar.gz", "a (1).tar.gz"),
        ("notes", "notes (1)"),
        (".bashrc", ".bashrc (1)"),
        ("x.y.zip", "x.y (1).zip"),
    ]:
        (folder / name).write_bytes(b"there")
        argv = CURL.build_command(
            "https://ex.com/f", validate_options(CURL.options, {"filename": name}), ctx(tmp_path)
        )
        assert flag(argv, "-o") == numbered
    # Retried with another name: that one, claimed; the old one goes if none of it came
    (folder / "setup (2).exe").write_bytes(b"")
    renamed = replace(ctx(tmp_path), last={"output": "setup (2).exe", "ranges": True})
    opts = validate_options(CURL.options, {"filename": "tool.exe"})
    assert flag(CURL.build_command("https://ex.com/v3/setup.exe", opts, renamed), "-o") == (
        "tool.exe"
    )
    assert renamed.last["output"] == "tool.exe" and not (folder / "setup (2).exe").exists()
    # The same name again (numbered, as claimed): kept
    kept = replace(ctx(tmp_path), last={"output": "tool (1).exe", "ranges": True})
    assert flag(CURL.build_command("https://ex.com/x", opts, kept), "-o") == "tool (1).exe"


def test_curl_gives_up_an_empty_file_it_claimed(tmp_path):
    """A download that fails for good before any of the file came, or a job removed before
    it did, leaves no empty file behind; one with some of the file keeps it."""
    opts = validate_options(CURL.options, {})
    c, state = ctx(tmp_path, url="https://ex.com/gone.zip"), JobState()
    CURL.build_command(c.url, opts, c)
    state.update(**c.last)  # as the queue keeps it
    claimed = tmp_path / "dl" / "ex.com" / "gone.zip"
    assert claimed.exists()
    CURL.parse_line("curl: (22) The requested URL returned error: 503", "err", state, c)
    assert not CURL.finish(22, state, c).permanent  # retried: the name stays its own
    assert claimed.exists()
    CURL.parse_line("curl: (22) The requested URL returned error: 404", "err", state, c)
    assert CURL.finish(22, state, c).permanent
    assert not claimed.exists()
    assert state.stats["output"] is None  # a retry by hand claims a name again
    # Removed from the list
    c = ctx(tmp_path, url="https://ex.com/later.zip")
    CURL.build_command(c.url, opts, c)
    claimed = tmp_path / "dl" / "ex.com" / "later.zip"
    CURL.removed(c.url, {"output": "later.zip"}, tmp_path / "dl")
    assert not claimed.exists()
    c = ctx(tmp_path, url="https://ex.com/half.zip")
    CURL.build_command(c.url, opts, c)
    (tmp_path / "dl" / "ex.com" / "half.zip").write_bytes(b"half")
    CURL.removed(c.url, {"output": "half.zip"}, tmp_path / "dl")
    assert (tmp_path / "dl" / "ex.com" / "half.zip").read_bytes() == b"half"  # never a download


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://ex.com/..%2F..%2Fescaped.txt", "escaped.txt"),
        ("https://ex.com/a%5C..%5Cb.zip", "b.zip"),
        ("https://ex.com/..%2F..%2Fconfig%2Fgallery-dl%2Fconfig.json", "config.json"),
        ("https://ex.com/%2e%2e", ""),
        ("https://ex.com/nul%00l.zip", "null.zip"),
        ("https://ex.com/dir/", ""),
    ],
)
def test_curl_names_never_leave_the_folder(tmp_path, url, name):
    """A name a link decodes to is a name, not a path: a download never lands outside its
    folder."""
    assert url_basename(url) == name
    argv = CURL.build_command(url, validate_options(CURL.options, {}), ctx(tmp_path, url=url))
    out = flag(argv, "-o")
    assert out is None or ("/" not in out and "\\" not in out and out not in (".", ".."))
    with pytest.raises(OptionError):
        validate_options(CURL.options, {"filename": "-"})  # curl's standard output


def left(until: str) -> float:
    """How long till then, in seconds (a step's: ``JobState.step``)."""
    return (datetime.fromisoformat(until) - datetime.now(UTC)).total_seconds()


def test_curl_shows_no_error_page_as_the_file(tmp_path):
    """While curl tries again (a busy server), the card says so, not the size of the
    server's error page."""
    c, state = ctx(tmp_path, url="https://ex.com/busy.zip"), JobState()
    CURL.parse_line("HTTP/1.1 503 Service Unavailable", "out", state, c)
    meter = "100   367  100   367    0     0   1000      0 --:--:-- --:--:-- --:--:--  1000"
    assert CURL.parse_line(meter, "err", state, c) is True
    assert "bytes_total" not in state.stats and state.progress is None
    retry = "Warning: Problem : HTTP error. Will retry in 2 seconds. 3 retries left."
    assert CURL.parse_line(retry, "err", state, c) is None  # logged
    assert state.stats["stage"] == "Server busy; retrying"
    assert 1 < left(state.stats["until"]) <= 2
    CURL.parse_line("HTTP/1.1 200 OK", "out", state, c)
    meter = " 10  1000   10   100    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    CURL.parse_line(meter, "err", state, c)
    assert (state.stats["stage"], state.stats["bytes_total"]) == ("downloading", 1000)


def test_curls_meter_is_read_as_a_newer_libcurl_draws_it(tmp_path):
    """curl's meter as a newer libcurl draws it (curl-firefox's), each time 7 letters wide and
    blank where it isn't known, is read as an older one's: what's come, of how much, and the time
    left, if known. Its file is coming as soon as some of it has, while nothing more comes for a
    while (the time left blank meanwhile): curl's download knows which one it's writing. And
    open-dir's downloads, by curl too, are read so."""

    def line(pct, total, recv, times, speed):  # (as libcurl 8.23 prints it)
        t_total, t_spent, t_left = (f"{t:>7}" for t in times)
        return (
            f"{pct:3} {total:>6} {pct:3} {recv:>6} {0:3} {0:>6} {speed:>6} {0:>6} "
            f"{t_total} {t_spent} {t_left} {speed:>6}"
        )

    c, state = ctx(tmp_path, url="https://ex.com/clip.mp4"), JobState()
    coming = c.download_dir / "ex.com" / "clip.mp4"
    coming.parent.mkdir()
    coming.write_bytes(b"x" * 65536)
    for head in ("HTTP/1.1 200 OK", "Accept-Ranges: bytes"):
        CURL.parse_line(head, "out", state, c)
    stalled = line(78, "83480", "65536", ("00:01", "00:01", ""), "65392")
    assert CURL.parse_line(stalled, "err", state, c) is True
    assert (state.stats["bytes_done"], state.stats["bytes_total"]) == (65536, 83480)
    assert (state.stats.get("eta"), state.stats["partial"]) == (None, str(coming))
    for left, seconds in (("00:08", 8), ("1:00:05", 3605), ("12h 05m", 43500), (" 3d 05h", 277200)):
        CURL.parse_line(
            line(10, "97.65k", "9.76k", (left, "00:01", left), "1.22k"), "err", state, c
        )
        assert (state.stats["bytes_done"], state.stats["eta"]) == (9994, seconds)
    files = JobState()
    files.update(downloading=["https://a.b/1.jpg"])
    assert opendir.OpenDirectory().parse_line(stalled, "out", files, None) is True
    assert (files.stats["file_bytes"], files.stats["file_size"]) == (65536, 83480)


def _tool(argv: list[str]) -> str:
    """The tool a command runs (megatools, also as megatools_run runs it)."""
    names = [Path(arg).name for arg in argv[:5]]
    return "megatools" if "megatools" in names else names[0].removesuffix("-firefox")


# Every command a tool runs for a job: its listing, title lookup and size lookup too.
async def _commands(tool, url: str, c: RunContext) -> list[list[str]]:
    seen: list[list[str]] = []

    async def run(argv: list[str]) -> str:
        seen.append(argv)
        return ""

    opts = validate_options(tool.options, {})
    for step in (tool.list_items, tool.find_title):
        with contextlib.suppress(Exception):  # nothing listed: that's all we need
            await step(url, opts, c, run)
    item = Item("k", "k.jpg", url="https://cdn.example.com/k.jpg")
    if details := tool.details_command(opts, c, [item]):
        seen.append(details[0])
    return [tool.build_command(url, opts, c), *seen]


@pytest.mark.parametrize("proxy", [None, SOCKS, HTTP], ids=["direct", "socks", "http"])
def test_every_command_goes_only_through_its_profile(tmp_path, proxy):
    c = ctx(tmp_path, proxy)
    c.ffmpeg = tmp_path / "ffmpeg"  # dl-ui's (dlui.jail.ffmpeg)
    configs = ("curl/curlrc", "yt-dlp/config", "gallery-dl/config.json", "megatools/megarc")
    for name in configs:
        (c.config_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (c.config_dir / name).write_text("{}" if name.endswith("json") else "")
    url = proxy.url if proxy else None
    commands = [*asyncio.run(_commands(YT, "https://vimeo.com/1", c))]
    commands += asyncio.run(_commands(GDL, "https://x.com/u", c))
    commands += asyncio.run(_commands(CURL, "https://ex.com/a.zip", c))
    commands += asyncio.run(_commands(MEGA, MEGA_FOLDER, c))
    commands += asyncio.run(_commands(MEGA, MEGA_FILE, c))
    commands.append(fetch_args(c))  # pictures
    tools = Counter(_tool(argv) for argv in commands)
    assert tools["yt-dlp"] >= 3 and tools["gallery-dl"] >= 3 and tools["curl"] >= 3, tools
    assert tools["megatools"] >= 4, tools  # (its listing and downloads by megatools_run)
    for argv in commands:
        tool = _tool(argv)
        native = proxy is SOCKS  # FFmpeg can't go through it
        # In a file of the command's own, not on its command line, which any process reads
        assert not url or not any(url in arg for arg in argv), argv
        assert not {"--proxy", "--geo-verification-proxy", "--noproxy"} & set(argv), argv
        if tool == "megatools":  # the profile's proxy, whatever its config file says
            rc = secret(argv, "--config").splitlines()
            assert [line for line in rc if "Proxy" in line] == ([f"Proxy={url}"] if url else [])
            assert "--no-ask-password" in argv
        elif tool == "yt-dlp":
            assert ytdlp_proxy(argv) == [
                "--proxy",
                url or "",
                "--geo-verification-proxy",
                url or "",
            ]
            # (the first config file: yt-dlp takes it last, after the user's)
            assert isinstance(argv[argv.index("--config-locations") + 1], Secret)
            assert flag(argv, "--ffmpeg-location") == str(c.ffmpeg)
            assert (flag(argv, "--downloader") == "dash,m3u8:native") is native
        elif tool == "gallery-dl":
            ytdl = {
                "proxy": url or "",
                "geo_verification_proxy": url or "",
            }  # the yt-dlp it hands videos to
            settings = {"proxy": url, "downloader": {"ytdl": {"raw-options": ytdl}}}
            assert json.loads(secret(argv, "-c")) == settings
            configs = values(argv, "-c")
            assert configs[:2] == [str(c.config_dir / "gallery-dl" / "config.json"), "<proxy.json>"]
            ytdl = {
                a.removeprefix("downloader.ytdl.raw-options.")
                for a in argv
                if a.startswith("downloader.ytdl.raw-options.")
            }
            assert f"ffmpeg_location={c.ffmpeg}" in ytdl
            native_hls = 'external_downloader={"dash": "native", "m3u8": "native"}'
            assert (native_hls in ytdl) is native
        else:  # curl: after any config file, clearing its no-proxy list
            assert argv[1] == "-q"
            blank = {argv[i - 1] for i, arg in enumerate(argv) if arg == ""}
            assert not blank, blank  # curl turns down most empty values
            configs = [config for config in values(argv, "-K") if config != "<headers.curlrc>"]
            at = next(i for i, config in enumerate(configs) if isinstance(config, Secret))
            assert configs[:at] in ([], [str(c.config_dir / "curl" / "curlrc")]), configs
            assert all(re.search(r"/sizes-\d+\.curlrc$", f) for f in configs[at + 1 :]), configs
            if url:
                assert secret(argv, "-K") == f'proxy = "{url}"\nnoproxy = ""\n'
                assert "--preproxy" not in argv  # curl turns down an empty one
            else:
                assert secret(argv, "-K") == 'noproxy = "*"\n'


def test_curl_leaves_out_a_config_files_pre_proxy(tmp_path):
    """A pre-proxy would lead to the profile's proxy through another, and curl can't
    clear it on the command line: it reads a copy of its config file without it."""
    rc = tmp_path / "cfg" / "curl" / "curlrc"
    rc.parent.mkdir(parents=True)
    rc.write_text("retry = 5\npreproxy = socks5h://elsewhere:1080\n  --preproxy x:1\n")
    opts = validate_options(CURL.options, {})
    argv = CURL.build_command("https://ex.com/a.zip", opts, ctx(tmp_path, SOCKS))
    assert Path(values(argv, "-K")[1]).read_text() == "retry = 5\n"  # (then the profile's)
    argv = CURL.build_command("https://ex.com/a.zip", opts, ctx(tmp_path))  # no proxy at all
    assert values(argv, "-K") == ["<headers.curlrc>", str(rc), "<proxy.curlrc>"]


def test_tools_keep_a_cache_per_profile(tmp_path):
    c = ctx(tmp_path, SOCKS)
    c.cache_dir = tmp_path / "cache" / cache_key(SOCKS)
    argv = YT.build_command("https://vimeo.com/1", validate_options(YT.options, {}), c)
    assert flag(argv, "--cache-dir") == str(c.cache_dir / "yt-dlp")
    argv = GDL.build_command("https://x.com/u", validate_options(GDL.options, {}), c)
    assert f"cache.file={c.cache_dir / 'gallery-dl.sqlite3'}" in argv
    moved = ProxyProfile("home", "Home", "socks5h://elsewhere:1080")
    keys = {cache_key(None), cache_key(SOCKS), cache_key(HTTP), cache_key(moved)}
    assert len(keys) == 4 and cache_key(None) == "direct"  # a new place, a new cache


def test_tools_get_their_own_speed_limit_in_bytes(tmp_path):
    assert limit_rate("1.5M") == ["--limit-rate", str(3 << 19)]  # curl can't read "1.5M"
    assert limit_rate("0") == limit_rate("") == []  # yt-dlp turns 0 down: no limit of its own
    for tool, url in (
        (YT, "https://vimeo.com/1"),
        (GDL, "https://x.com/u"),
        (CURL, "https://e.x/a"),
    ):
        opts = validate_options(tool.options, {"rate_limit": "409.6K"})
        assert flag(tool.build_command(url, opts, ctx(tmp_path)), "--limit-rate") == "419430"


def test_keys_with_other_line_breaks(tmp_path):
    c = ctx(tmp_path)
    key = "site/u/a\u2028b"  # a name may hold any character but a newline
    GDL.note_gone(JobState(), c, key, "404 Not Found")
    assert GDL.gone_keys(c) == {key: "404 Not Found"}
    (c.job_dir / gallerydl._DONE).write_text(f"{key}\nsite/u/c\n", "utf-8")
    assert GDL.done_keys(c) == {key, "site/u/c"}


def test_tools_load_the_users_plugins(tmp_path):
    """yt-dlp's from /config/yt-dlp/plugins (its layout: <folder>/yt_dlp_plugins/extractor/),
    gallery-dl's from /config/gallery-dl/plugins (each *.py), once those folders are there: a
    folder that isn't, yt-dlp takes for an error. gallery-dl's yt-dlp loads yt-dlp's too, from
    its default folder there."""
    c = ctx(tmp_path)
    url, gallery = "https://vimeo.com/1", "https://x.com/u"

    def ytdlp_runs() -> list[list[str]]:
        opts = validate_options(YT.options, {})
        return [YT.build_command(url, opts, c), YT._shared(opts, c), YT._shared(opts, c, False)]

    def gallerydl_runs() -> list[list[str]]:
        return [
            GDL.build_command(gallery, validate_options(GDL.options, {}), c),
            GDL._shared(validate_options(GDL.options, {}), c),
        ]

    assert not any("--plugin-dirs" in argv for argv in ytdlp_runs())
    assert not any("-X" in argv for argv in gallerydl_runs()) and GDL.environment(c) == {}
    (c.config_dir / "yt-dlp" / "plugins").mkdir(parents=True)
    plugins = str(c.config_dir / "yt-dlp" / "plugins")
    assert all(values(argv, "--plugin-dirs") == [plugins] for argv in ytdlp_runs())
    assert GDL.environment(c) == {"XDG_CONFIG_HOME": str(c.config_dir)}  # (its yt-dlp's)
    assert YT.environment(c) == {} and CURL.environment(c) == {}
    assert not any("-X" in argv for argv in gallerydl_runs())
    (c.config_dir / "gallery-dl" / "plugins").mkdir(parents=True)
    extractors = str(c.config_dir / "gallery-dl" / "plugins")
    assert all(values(argv, "-X") == [extractors] for argv in gallerydl_runs())
    # Their jails read them, wherever they link to
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (c.config_dir / "gallery-dl" / "plugins").rmdir()
    (c.config_dir / "gallery-dl" / "plugins").symlink_to(elsewhere)
    for tool, folders in (("ytdlp", ["yt-dlp"]), ("gallerydl", ["gallery-dl", "yt-dlp"])):
        c.tool = tool
        read = sandbox.tools_jail(c, "a test").read
        assert all(c.config_dir / name / "plugins" in read for name in folders)
    c.tool = "curl"
    assert not [p for p in sandbox.tools_jail(c, "a test").read if p.name == "plugins"]


def test_the_users_plugins_are_named_as_the_tools_find_them(tmp_path):
    """Settings names them under each tool: yt-dlp's packages (a folder holding yt_dlp_plugins,
    or an archive that does), gallery-dl's modules (each *.py); none where there are none."""
    config = tmp_path
    assert YT.plugins(config) == [] and GDL.plugins(config) == [] and CURL.plugins(config) == []
    ytdlp, gallerydl = config / "yt-dlp" / "plugins", config / "gallery-dl" / "plugins"
    (ytdlp / "profile-pages" / "yt_dlp_plugins" / "extractor").mkdir(parents=True)
    (ytdlp / "notes").mkdir()  # (no yt_dlp_plugins in it: yt-dlp finds nothing there)
    with zipfile.ZipFile(ytdlp / "Packed.zip", "w") as packed:
        packed.writestr("yt_dlp_plugins/extractor/packed.py", "")
    with zipfile.ZipFile(ytdlp / "other.zip", "w") as other:
        other.writestr("elsewhere/x.py", "")
    (ytdlp / "broken.whl").write_text("not a zip")
    assert YT.plugins(config) == ["Packed", "profile-pages"]
    elsewhere = tmp_path / "elsewhere"  # (linked in from elsewhere: found all the same)
    elsewhere.mkdir()
    for name in ("zeta.py", "Alpha.py", "README.txt"):
        (elsewhere / name).write_text("")
    (elsewhere / "folder.py").mkdir()
    gallerydl.parent.mkdir()
    gallerydl.symlink_to(elsewhere)
    assert GDL.plugins(config) == ["Alpha", "zeta"]
    assert CURL.plugins(config) == []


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


def test_curl_carries_on_its_own_file_put_back():
    """Of a removed download's files put back for its run, curl's own (a name it would have,
    numbered or not, where it saves): carried on, unless it has its own already. None where it
    has no name up front (the server's: it can't resume), nor a file set aside."""
    url, opts, folder = (
        "https://ex.com/files/a.zip",
        validate_options(CURL.options, {}),
        "/d/ex.com",
    )
    own = {"output": "a.zip", "partial": f"{folder}/a.zip"}
    assert (
        CURL.adopt(url, opts, [f"{folder}/a.zip.partial.20261216-120000", own["partial"]], {})
        == own
    )
    assert CURL.adopt(url, opts, [f"{folder}/a (2).zip"], {})["output"] == "a (2).zip"
    assert CURL.adopt(url, opts, ["/d/other.com/a.zip"], {}) == {}
    assert CURL.adopt(url, opts, [f"{folder}/a.zip"], {"output": "a (1).zip"}) == {}
    assert CURL.adopt("https://ex.com/page", opts, [f"{folder}/page"], {}) == {}
    assert CURL.saved_stats(f"{folder}/a.zip") == {"output": "a.zip", "partial": None}
    assert CURL.remembers_saved and not YT.remembers_saved and YT.adopt(url, {}, [], {}) == {}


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


def test_speed_limits_read_as_the_tools_do():
    assert [parse_rate(v) for v in ("5M", "500k", "1.5G", "2048", 4096, "", None, "0")] == [
        5 << 20,
        500 << 10,
        3 << 29,
        2048,
        4096,
        None,
        None,
        None,
    ]
    for wrong in ("fast", "5 MB/s", "-1", -1, "1025G", 1024**4 + 1, "9" * 400 + "G", 10**400):
        with pytest.raises(ValueError):
            parse_rate(wrong)
    assert parse_rate("1024G") == parse_rate(1024**4) == MOST  # (as much as the tools take)
    rates = (5 << 20, 419_430, 1536, 300)
    assert [format_rate(n) for n in rates] == ["5M", "409.6K", "1.5K", "300"]
    assert parse_rate(format_rate(419_430)) == 419_430  # as the tools and the API read them
    assert parse_rate(format_rate(MOST)) == MOST
    # Saved by an older dl-ui, which took any: as good as none
    assert kept_rate("99999999999999G") is None and kept_rate("5M") == 5 << 20


def test_names_fit_file_systems(tmp_path):
    assert fit_name("short.zip") == "short.zip"
    long = "日本語のタイトル" * 20  # 480 bytes
    fitted = fit_name(f"{long}.mp4")
    assert fitted.endswith(".mp4") and len(fitted.encode()) <= 200 and long.startswith(fitted[:-4])
    assert len(fit_name(long).encode()) <= 200  # no extension
    opts = validate_options(CURL.options, {})
    argv = CURL.build_command(f"https://ex.com/{long}.iso", opts, ctx(tmp_path))
    assert flag(argv, "-o") == fit_name(f"{long}.iso")
    argv = YT.build_command("https://y/v", YT.validate({}), ctx(tmp_path))
    assert flag(argv, "-o").endswith("/%(title).150B [%(id).40B].%(ext)s")  # bytes, not characters


def test_option_validation_blocks_path_tricks():
    for bad in ("../x", "a/b", "..", "."):
        with pytest.raises(OptionError):
            validate_options(CURL.options, {"filename": bad})


# --- output parsers ----------------------------------------------------------------------------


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


async def test_gallerydl_lists_nothing_where_there_is_nothing(tmp_path):
    async def run(argv: list[str]) -> str:
        return ""

    assert await GDL.list_items("https://k.party/u", GDL.validate({}), ctx(tmp_path), run) == []


def test_ytdlp_finish_reads_files(tmp_path):
    c, state = ctx(tmp_path), JobState()
    lines = ["a\thttps://v/a\t/dl/a.mp4", "b\thttps://v/b\t/dl/b.mp4", "a\thttps://v/a\t/dl/a.mp4"]
    (c.job_dir / "files.tsv").write_text("\n".join(lines) + "\n")
    assert YT.finish(0, state, c).ok
    assert state.files == ["/dl/a.mp4", "/dl/b.mp4"]
    assert YT.done_keys(c) == {"a", "b", "https://v/a", "https://v/b"}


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


# --- listing files, and downloading the chosen ones ----------------------------------------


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


def runner(outputs: dict[str, object]):
    """A fake ``run`` for list_items(): JSON output by the URL at the end of argv."""
    calls = []

    async def run(argv: list[str]) -> str:
        calls.append(argv)
        out = outputs[argv[-1]]
        return out if isinstance(out, str) else json.dumps(out)

    return run, calls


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


async def test_running_jobs_listings_and_lookups_go_first():
    """Listings and lookups wait their turn: a running job's before a paused one's, also one
    that started running as it waited, else the first to wait; one stopped as it waited
    holds up none."""
    turns, running, order = Turns(1), set(), []

    async def take(name):
        async with turns(lambda: 0 if name in running else 1):
            order.append(name)
            await asyncio.sleep(0.01)

    async with turns(lambda: 1):  # one under way
        tasks = {name: asyncio.create_task(take(name)) for name in ("paused", "stopped", "later")}
        tasks["resumed"] = asyncio.create_task(take("resumed"))
        await asyncio.sleep(0.01)  # all waiting
        running.add("resumed")
        tasks["stopped"].cancel()
    await asyncio.gather(*(task for name, task in tasks.items() if name != "stopped"))
    assert order == ["resumed", "paused", "later"]


async def test_turns_take_a_new_limit():
    """More turns at once: those waiting go now; fewer: those under way end as they would, and
    no more start until there are fewer than the limit."""
    turns, under_way, most = Turns(1), set(), 0

    async def take(name, hold):
        nonlocal most
        async with turns(lambda: 0):
            under_way.add(name)
            most = max(most, len(under_way))
            await hold.wait()
            under_way.discard(name)

    hold = asyncio.Event()
    tasks = [asyncio.create_task(take(n, hold)) for n in range(4)]
    await asyncio.sleep(0.01)
    assert len(under_way) == 1
    turns.resize(3)  # two of those waiting go now
    await asyncio.sleep(0.01)
    assert len(under_way) == 3
    turns.resize(1)  # (those under way go on)
    hold.set()
    await asyncio.gather(*tasks)
    assert most == 3 and turns._busy == 0


async def test_pictures_and_clips_ahead_of_time_take_turns_with_lookups():
    """A profile's pictures and clips ahead of time take its lookups' turns, before lookups
    waiting: while files or sizes are being found through it, one at a time, the lookups keeping
    the rest (those waiting go on, though one ahead of time waits); else as many as there are.
    With a single turn, none while they're found; one stopped as it waited holds none."""
    shared, under_way, holds = Shared(3), set(), {}

    def take(name: str) -> asyncio.Task:
        ahead, hold = name.startswith("ahead"), holds.setdefault(name, asyncio.Event())

        async def run() -> None:
            rank = AHEAD if ahead else 0  # (a lookup's: 0 to 2)
            async with shared(lambda: rank, ahead=ahead, order=0 if ahead else None):
                under_way.add(name)
                await hold.wait()
                under_way.discard(name)

        return asyncio.create_task(run())

    async def end(name: str) -> None:
        holds[name].set()
        await asyncio.sleep(0.01)

    shared.find(True)  # (files or sizes being found through it)
    tasks = [take(name) for name in ("ahead0", "ahead1", "lookup0", "lookup1", "lookup2")]
    await asyncio.sleep(0.01)
    assert under_way == {"ahead0", "lookup0", "lookup1"}
    await end("lookup0")
    assert under_way == {"ahead0", "lookup1", "lookup2"}  # (still one ahead of time)
    tasks.append(take("lookup3"))
    stopped = take("ahead3")
    await asyncio.sleep(0.01)
    stopped.cancel()
    await end("ahead0")
    assert under_way == {"ahead1", "lookup1", "lookup2"}  # before the lookup waiting
    tasks.append(take("ahead2"))
    shared.find(False)  # nothing being found: as many as there are
    await end("lookup1")
    assert under_way == {"ahead1", "ahead2", "lookup2"}
    for hold in holds.values():
        hold.set()
    await asyncio.gather(*tasks)
    assert (shared._busy, shared._ahead, shared._waiting) == (0, 0, [])

    single, went = Shared(1), asyncio.Event()

    async def ahead() -> None:
        async with single(lambda: AHEAD, ahead=True, order=0):
            went.set()

    single.find(True)
    task = asyncio.create_task(ahead())
    await asyncio.sleep(0.01)
    assert not went.is_set()  # (its one turn, the lookups')
    single.find(False)
    await task


async def test_a_rest_is_random_up_to_settings_sleep(monkeypatch):
    """Before asking a site for a picture or a clip, a while at random, up to Settings' sleep."""
    monkeypatch.setattr(previews, "chosen", previews.Choice(sleep=0.2))
    monkeypatch.setattr(previews.random, "uniform", lambda low, high: high)  # (the longest)
    began = asyncio.get_running_loop().time()
    await REST()
    assert asyncio.get_running_loop().time() - began >= 0.2
    monkeypatch.setattr(previews, "chosen", previews.Choice(sleep=0))
    began = asyncio.get_running_loop().time()
    await REST()
    assert asyncio.get_running_loop().time() - began < 0.05


def test_previews_choices():
    """Settings' previews: a count of clips spreads them evenly; their places go in order; what
    an older dl-ui saved, or what's no longer offered, is as by default."""
    choice = previews.Choice()
    assert choice.clip_places == (0.1, 0.3, 0.5, 0.7, 0.9)  # (as before 3.0)
    assert choice.changed({"clip_count": 3}).clip_places == (0.167, 0.5, 0.833)
    assert choice.changed({"clip_places": [0.05, 0.123456]}).clip_places == (0.05, 0.123)
    for wrong in (
        {"clip_places": [0.5, 0.2]},
        {"clip_places": [0.2, 0.2]},
        {"clip_places": [1.0]},
        {"clip_places": []},
        {"clip_count": 2, "clip_places": [0.1]},
        {"clip_count": 9},  # (8 at most; 10 before 3.4)
        {"pictures_at_once": 0},
        {"sleep": -1},
        {"prefetch": 501},
        {"ends_most": 0},
        {"ends_most": 51},
    ):
        with pytest.raises(ValueError):
            choice.changed(wrong)
    saved = json.dumps({"prefetch": 6, "clip_places": [0.5, 0.2], "gone": True})
    assert previews.Choice.loaded(saved) == previews.Choice(prefetch=6)
    # More clips than there can be now (10, before 3.4): as many as can be, spread evenly
    ten = json.dumps({"clip_places": list(previews.spread(10)), "clip_seconds": 3})
    assert previews.Choice.loaded(ten) == previews.Choice(
        clip_places=previews.spread(8), clip_seconds=3
    )
    assert choice.clips_quota and not choice.changed({"clips_quota": False}).clips_quota
    assert (
        previews.Choice.loaded(json.dumps({"clips_quota": False})).public()["clips_quota"] is False
    )
    assert previews.Choice.loaded("not JSON") == previews.Choice.loaded(None) == choice
    # A video's clips' name changes with their places or length (not with the others)
    item = Item("k", "v.mp4")
    ids = set()
    for change in ({}, {"prefetch": 6}, {"clip_count": 3}, {"clip_seconds": 3}):
        with contextlib.ExitStack() as stack:
            stack.callback(previews.choose, previews.chosen)
            previews.choose(choice.changed(change))
            ids.add(previews.preview_id(item))
    assert len(ids) == 3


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
    assert read(json.dumps(line)) == (items[2], {"size": 1234, "duration": 7, "date": "2026-11-03"})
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
    assert (spec.secret, spec.per_link, spec.advanced) == (True, True, True)
    assert (GDL.lists_by, GDL.lists_alone) == ({"password"}, frozenset())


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


def test_a_playlists_page_without_its_videos_is_left_out(tmp_path):
    """YouTube sends one so at times: asked again in vain, yt-dlp ends its list there, and says so
    in a warning alone."""
    says = "WARNING: [youtube:tab] Incomplete data received. "
    tries = [f"{says}Retrying ({n}/3)..." for n in (1, 2, 3)]
    assert not YT.left_out(ctx(tmp_path), tries)
    [part] = told(YT.left_out(ctx(tmp_path), [*tries, f"{says}Giving up after 3 retries"]))
    assert part == {"what": "video", "count": None, "why": "Connection lost"}
    assert part["why"] in FOR_NOW  # (listed again a while later)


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


def test_pictures_that_cant_be_made(tmp_path, monkeypatch):
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"\xff\xd8\xff\xe0 not a picture")
    assert not asyncio.run(thumbs._shrink(broken, tmp_path / "a.webp", tmp_path))
    big = tmp_path / "big.png"
    Image.new("RGB", (1000, 750), "red").save(big)
    monkeypatch.setattr(thumbs, "MAX_PIXELS", 100_000)  # 1000 x 750 is more
    assert not asyncio.run(thumbs._shrink(big, tmp_path / "b.webp", tmp_path))
    assert not list(tmp_path.glob("*.phash"))  # (no fingerprint of none)
    monkeypatch.setattr(thumbs, "MAX_PIXELS", 1_000_000)
    assert asyncio.run(thumbs._shrink(big, tmp_path / "c.webp", tmp_path))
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
    assert asyncio.run(thumbs._shrink(picture, tmp_path / "out" / "a.webp", tmp_path))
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
        assert asyncio.run(thumbs._shrink(tmp_path / name, made, tmp_path))
    big, small, other = (
        thumbs.fingerprint(tmp_path / f"{n}.webp", tmp_path) for n in ("big", "small", "other")
    )
    assert ((big.width, big.height), (small.width, small.height)) == ((800, 600), (400, 300))
    turned = Image.Exif()
    turned[0x0112] = 6  # (a quarter turn: shown 600 wide)
    scene(1).save(tmp_path / "turned.jpg", exif=turned)
    assert asyncio.run(thumbs._shrink(tmp_path / "turned.jpg", tmp_path / "turned.webp", tmp_path))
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
    assert asyncio.run(thumbs._shrink(tmp_path / "a.jpg", tmp_path / "made.webp", tmp_path))
    jails, spawn = [], sandbox.spawn

    async def spying(argv, jail, **kwargs):
        jails.append(jail)
        return await spawn(argv, jail, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spying)
    kept = tmp_path / ".dl-ui" / "files" / "key.webp"
    measured = asyncio.run(thumbs.measure(tmp_path / "a.jpg", kept, tmp_path))
    assert measured == thumbs.fingerprint(kept, tmp_path)
    assert measured == thumbs.fingerprint(tmp_path / "made.webp", tmp_path)
    assert (measured.width, measured.height) == (600, 800)
    [jail] = jails
    read = sandbox.Beneath(tmp_path, tmp_path / "a.jpg", True)
    assert (jail.to, jail.read, jail.write) == (frozenset(), (read,), ())
    (tmp_path / "b.jpg").write_bytes(b"x")
    assert asyncio.run(thumbs.measure(tmp_path / "b.jpg", kept.with_stem("b"), tmp_path)) is None
    assert asyncio.run(thumbs.measure(tmp_path / "c.jpg", kept.with_stem("c"), tmp_path)) is None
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
    kept = tmp_path / ".dl-ui"
    thumbs.makedirs(kept, tmp_path)

    async def stopped(name: str, *args: str, url: str, root: Path, output: Path) -> None:
        for begun in (output, Path(args[-1])):  # (the clip's, and its frames')
            begun.write_bytes(b"begun")
        raise TimeoutError(f"{name} took more than 0 s")

    monkeypatch.setattr(previews, "_run", stopped)
    with pytest.raises(TimeoutError):
        asyncio.run(previews.cut(f"file:{tmp_path / 'v.mp4'}", 0.0, kept / "v.mp4", tmp_path))
    with pytest.raises(TimeoutError):
        asyncio.run(previews.grays(kept / "v.mp4", tmp_path))
    assert list(kept.iterdir()) == []


async def test_fingerprints_and_checksums_under_way_stop_with_their_loop():
    """Those under way (as many at once as Settings says) stop as their loop does (dl-ui stopping,
    say): they aren't waited for."""
    crew, under_way, both = copies._Crew(lambda: 2), [], asyncio.Event()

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
    kept = tmp_path / ".dl-ui"
    thumbs.makedirs(kept, tmp_path)

    def cut(name: str, start: float) -> bool:
        clip = kept / f"{name}-{start}.mp4"
        if not asyncio.run(previews.cut(f"file:{tmp_path / name}", start, clip, tmp_path)):
            return False
        assert clip.with_suffix(".gray").exists() and not clip.with_suffix(".phash").exists()
        return previews.keep_frames(clip, tmp_path, start)

    assert cut("v.mp4", 4.0) and cut("v.mp4", 0.0) and cut("black.mp4", 4.0)
    assert not cut("v.mp4", 30.0)
    tiny = ["-vf", "fps=4,scale=32:32:flags=area,format=gray", "-f", "rawvideo", "-"]

    def frames(start: float) -> tuple[int, ...]:
        at = ["-ss", f"{start:.2f}", "-i", str(tmp_path / "v.mp4"), "-t", "2", *tiny]
        said = subprocess.run(["ffmpeg", "-v", "error", *at], capture_output=True).stdout
        looks = (alike.looks_of(said[n : n + 1024]) for n in range(0, len(said), 1024))
        return tuple(dict.fromkeys(f for f in looks if f is not None))

    def kept_of(clip: str) -> tuple[bool, tuple[int, ...]] | None:
        return previews.frames_of(kept / f"{clip}.phash", tmp_path)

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
    assert await thumbs._make(shot, tmp_path / "a.webp", None, tmp_path)
    assert await thumbs._make(clip, tmp_path / "b.webp", 4.0, tmp_path)
    assert await thumbs._make(clip, tmp_path / "c.webp", 600.0, tmp_path)  # past its end: start
    assert not await thumbs._make(notes, tmp_path / "d.webp", None, tmp_path)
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


async def test_the_store_tells_of_each_job_whose_files_it_writes(tmp_path):
    """Whatever writes a job's files (listed, chosen, downloaded, deleted, gone, to the trash and
    back) tells of it (``Store.listen``), as their copies are found by what they are now."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    try:
        await _tells(Store(db))
    finally:
        await db.close()


async def _tells(store: Store) -> None:
    told = []
    store.listen(told.append)
    for job in ("j", "k"):
        await store.add_job(Job(job, f"https://s.test/{job}", "dummy", "dummy"))
    await store.add_trash("t", "x", folder=True)
    writes = {
        "save_items": lambda: store.save_items("j", [Item("a", "a.jpg"), Item("b", "b.jpg")]),
        "merge_items": lambda: store.merge_items("j", [Item("c", "c.jpg")], True),
        "update_items": lambda: store.update_items("j", {0: {"name": "A.jpg"}}),
        "choose_items": lambda: store.choose_items("j", {0}, 2, False),
        "unselect_items": lambda: store.unselect_items("j", [1]),
        "select_items": lambda: store.select_items("j", [1]),
        "mark_done": lambda: store.mark_done("j", {"a"}),
        "found_at": lambda: store.found_at("j", {0: "x/a.jpg"}),
        "mark_deleted": lambda: store.mark_deleted("j", [0]),
        "mark_back": lambda: store.mark_back("j", [0]),
        "mark_gone": lambda: store.mark_gone("j", {"b": "Removed"}),
        "clear_gone": lambda: store.clear_gone("j"),
        "trash_items": lambda: store.trash_items("t", [("j", 0, "x/a.jpg"), ("k", 0, "y.jpg")]),
        "untrash_items": lambda: store.untrash_items([("j", 0)], True),
        "purged_items": lambda: store.purged_items([("k", 0, "y.jpg")]),
    }
    jobs = {"trash_items": {"j", "k"}, "purged_items": {"k"}}
    for what, write in writes.items():
        told.clear()
        await write()
        assert set(told) == jobs.get(what, {"j"}), what


def test_pictures_never_make_the_download_folder(tmp_path):
    """Kept with the downloads, pictures and clips don't make the download folder in place of
    a volume that isn't mounted: the queue waits for it to be back."""
    downloads = tmp_path / "nas" / "downloads"
    folder = downloads / ".dl-ui" / "job" / "thumbs"
    with pytest.raises(FileNotFoundError):
        thumbs.makedirs(folder, downloads)
    assert not downloads.exists()
    downloads.mkdir(parents=True)
    thumbs.makedirs(folder, downloads)
    assert folder.is_dir()


def test_curl_parsing(tmp_path):
    c, state = ctx(tmp_path, url="https://ex.com/f"), JobState()
    meter = " 65  585k   65  384k    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    assert CURL.parse_line(meter, "err", state, c) is True
    assert state.progress == 65.6  # 384k of 585k
    assert state.stats["bytes_total"] == 585 * 1024
    assert state.stats["eta"] == 1
    result = '{"http_code": 200, "filename_effective": "served.pdf", "exitcode": 0}'
    CURL.parse_line(f"[dlui-result {c.token}] {result}", "out", state, c)
    assert state.files == [str(tmp_path / "dl" / "ex.com" / "served.pdf")]
    CURL.parse_line("curl: (22) The requested URL returned error: 404", "err", state, c)
    assert CURL.finish(22, state, c).error == "The requested URL returned error: 404"
    glued = "  0     0    0     0    0     0      0      0 --:--:-- --:--:-- --:--:--     0"
    CURL.parse_line(glued + "curl: (6) Could not resolve host: x.invalid", "err", state, c)
    assert CURL.finish(6, state, c).error == "Could not resolve host: x.invalid"


def test_curl_s_result_is_its_own(tmp_path):
    """Its result can't come from its server, among the headers it passes on (as curl passes on
    any line: one without the run's token), and names a file in its folder, or none."""
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    victim = str(tmp_path / "dl" / "other.com" / "victim.mp4")
    posed = json.dumps({"http_code": 200, "filename_effective": victim, "exitcode": 0})
    assert CURL.parse_line(f"[dlui-result] {posed}", "out", state, c) is True  # (a header)
    for elsewhere in (victim, "../other.com/victim.mp4", str(tmp_path / "dl" / "ex.com")):
        said = json.dumps({"http_code": 200, "filename_effective": elsewhere, "exitcode": 0})
        CURL.parse_line(f"[dlui-result {c.token}] {said}", "out", state, c)
    assert state.files == []
    assert ctx(tmp_path).token != c.token  # (each run's own)


def test_curl_counts_what_a_resumed_file_had(tmp_path):
    """The meter is of the part sent; the bar and bytes are of the whole file."""
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    for line in ("HTTP/1.1 206 Partial Content", "Content-Range: bytes 600-999/1000"):
        CURL.parse_line(line, "out", state, c)
    meter = " 25   400   25   100    0     0    100      0  0:00:04  0:00:01  0:00:03    100"
    CURL.parse_line(meter, "err", state, c)
    stats = state.stats
    assert (state.progress, stats["bytes_done"], stats["bytes_total"]) == (70, 700, 1000)


def test_curl_s_file_once_saved_isnt_the_one_it_writes(tmp_path):
    """Its result (out) may come before the meter's last line (err), as they're read apart: the
    file it saved isn't taken for the one it's writing then (which a removal would hold, as
    unfinished, and hide)."""
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    (tmp_path / "dl" / "ex.com").mkdir(parents=True)
    (tmp_path / "dl" / "ex.com" / "f.zip").write_bytes(b"x" * 1000)
    for line in ("HTTP/1.1 200 OK", "Accept-Ranges: bytes"):
        CURL.parse_line(line, "out", state, c)
    result = '{"http_code": 200, "filename_effective": "f.zip", "exitcode": 0}'
    CURL.parse_line(f"[dlui-result {c.token}] {result}", "out", state, c)
    meter = "100  1000  100  1000    0     0   287k      0 --:--:-- --:--:-- --:--:--  287k"
    CURL.parse_line(meter, "err", state, c)
    assert state.stats.get("partial") is None and state.stats["ranges"] is True
    saved = str(tmp_path / "dl" / "ex.com" / "f.zip")
    assert CURL.leftovers(replace(c, files=[saved]), [], {"partial": saved}) == {}


@pytest.mark.parametrize(
    ("headers", "ranges"),
    [
        (["HTTP/1.1 200 OK", "Accept-Ranges: bytes"], True),
        (["HTTP/2 206", "content-range: bytes 100-999/1000"], True),  # a part, as asked
        (["HTTP/1.1 200 OK", "Content-Length: 1000"], False),  # says nothing: can't
        (["HTTP/1.1 302 Found", "Accept-Ranges: bytes", "HTTP/1.1 200 OK"], False),  # the file's
    ],
)
def test_curl_finds_whether_the_server_can_resume(tmp_path, headers, ranges):
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    for line in headers:
        assert CURL.parse_line(line, "out", state, c) is True  # kept out of the log
    assert "ranges" not in state.stats  # until the file comes
    meter = " 10  1000   10   100    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    CURL.parse_line(meter, "err", state, c)
    assert state.stats["ranges"] is ranges
    # One that said it could, yet sent the whole file when asked for the rest
    CURL.parse_line("curl: (33) HTTP server doesn't seem to support byte ranges", "err", state, c)
    assert state.stats["ranges"] is False


# --- Auto mode ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "tool"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "ytdlp"),
        ("https://youtu.be/dQw4w9WgXcQ", "ytdlp"),
        ("https://vimeo.com/123456", "ytdlp"),
        ("https://www.tiktok.com/@user/video/123", "ytdlp"),
        ("https://x.com/user/status/123456789", "gallerydl"),
        ("https://www.instagram.com/p/abc123/", "gallerydl"),
        ("https://www.pixiv.net/en/artworks/12345", "gallerydl"),
        ("https://danbooru.donmai.us/posts/123", "gallerydl"),
        ("https://example.com/files/archive.zip", "curl"),
        ("https://i.imgur.com/abc.jpg", "curl"),
        # No site's, nor a file's or a folder's by its name: curl's on a hunch, as its server
        # says (a feed's: yt-dlp's, for its episodes, not the feed)
        ("https://example.com/some/page", "curl"),
        ("https://example.com/podcast/feed.xml", "curl"),
        (MEGA_FILE, "megatools"),
        (MEGA_FOLDER, "megatools"),
        (f"{MEGA_FOLDER}/file/hhhhhhhn", "megatools"),  # a folder's file
        ("https://mega.co.nz/#!AbCdEfGh!0123456789abcdefghijklmnopqrstuvwxyzABCDEFG", "megatools"),
        ("https://www.mega.nz/#F!hhhhhhhz!ms1HLf-D_9R3CoIFHwPJ3g!hhhhhhhn", "megatools"),
        ("https://mega.app/folder/hhhhhhhz?ref=x#ms1HLf-D_9R3CoIFHwPJ3g", "megatools"),
        ("https://mega.nz/?_escaped_fragment_=F!hhhhhhhz!ms1HLf-D_9R3CoIFHwPJ3g", "megatools"),
        ("https://mega.nz/folder/hhhhhhhz%23ms1HLf-D_9R3CoIFHwPJ3g", "megatools"),  # (%23: #)
        # MEGA's links megatools can't take are its all the same, to say so (never yt-dlp's)
        ("https://mega.nz/chat/AbCdEfGh#0123456789abcdefghijkl", "megatools"),
        (
            "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl",
            "megatools",
        ),  # (dl-ui lists)
        ("https://www.mega.app/", "megatools"),
        ("https://mega.nz.example.com/folder/x", "curl"),  # (not MEGA's: on a hunch)
    ],
)
def test_auto_resolution(url, tool):
    assert REG.resolve(url).id == tool


def test_auto_has_curl_on_a_hunch_for_a_link_no_site_claims():
    """A web link no site's tool claims, nor a file's or a folder's by its name: curl's, on a
    hunch, taken over by yt-dlp if its server says it's a web page (by open-dir, a page at a
    folder's link), with the options given for them. Open-dir's hunch goes to yt-dlp, not to
    curl (on a hunch too). No hunch where a tool knows the link."""
    reg = default_registry()
    given = {
        "ytdlp": {"embed_metadata": False},
        "opendir": {"depth": "5"},
        "curl": {"filename": "x"},
    }
    page = "https://example.com/download?id=7"
    assert reg.resolve(page).id == "curl" and CURL.on_a_hunch(page)
    fallback = reg.fallback(page, CURL, given)
    assert (fallback["tool"], fallback["options"]["embed_metadata"]) == ("ytdlp", False)
    assert (fallback["folder"]["tool"], fallback["folder"]["options"]["depth"]) == ("opendir", "5")
    folder = "https://example.com/pub/"
    assert reg.resolve(folder).id == "opendir"
    fallback = reg.fallback(folder, reg.get("opendir"), given)
    assert fallback["tool"] == "ytdlp" and "folder" not in fallback
    for sure in ("https://example.com/a.zip", "https://www.youtube.com/watch?v=x", MEGA_FILE):
        assert reg.fallback(sure, reg.resolve(sure)) is None, sure
    assert not CURL.on_a_hunch("https://example.com/a.zip")
    assert not CURL.on_a_hunch("sftp://example.com/x") and CURL.score("sftp://example.com/x") == 1


def _said(code: int, kind: str = "", disposition: str = "", at: str = "") -> str:
    """What curl's probe prints of its server's answer (``Curl.probe``)."""
    info = {
        "http_code": code,
        "content_type": kind or None,
        "url_effective": at or "https://ex.com/d",
    }
    return f"[dlui-result] {json.dumps(info)}\n[dlui-result] {disposition}\n"


@pytest.mark.parametrize(
    ("answers", "found"),
    [
        (
            [_said(200, "application/zip", 'attachment; filename="report 2026.zip"')],
            "report 2026.zip",
        ),
        ([_said(200, "application/octet-stream")], None),
        ([_said(200, "text/plain; charset=utf-8")], None),
        # One to save, whatever it is; named as -J names it (its folders left out)
        ([_said(200, "text/html", "attachment")], None),
        ([_said(200, "text/html", "inline; filename=../../etc/notes.html")], "notes.html"),
        # HEAD turned down: a GET of its first byte
        ([_said(405), _said(206, "video/mp4")], None),
        ([_said(403), _said(200, "application/pdf", "attachment; filename=a.pdf")], "a.pdf"),
    ],
)
async def test_curl_asks_whether_a_link_on_a_hunch_is_a_file(tmp_path, answers, found):
    asked = []

    async def run(argv: list[str]) -> str:
        asked.append(argv)
        return answers[len(asked) - 1]

    options = CURL.validate({"referer": "https://ex.com/"})
    context = ctx(tmp_path, url="https://ex.com/d", cookies=tmp_path / "cookies.txt")
    assert await CURL.probe("https://ex.com/d", options, context, run) == Probed(found)
    assert len(asked) == len(answers)
    head = asked[0]
    assert (
        "--head" in head
        and flag(head, "-o") == "/dev/null"
        and head[-2:] == ["--", "https://ex.com/d"]
    )
    assert sent(head)["Referer"] == "https://ex.com/"
    assert flag(head, "--cookie") == str(context.cookies)
    assert flag(head, "--proto-redir") == "=http,https" and "--location" in head
    assert "--globoff" in head  # (the link as it is, its brackets too)
    if len(asked) > 1:  # (cut short at the headers: curl's exit 63)
        assert "--head" not in asked[1] and flag(asked[1], "--range") == "0-0"
        assert flag(asked[1], "--max-filesize") == "1"


@pytest.mark.parametrize(
    ("answers", "why", "kind"),
    [
        ([_said(200, "text/html; charset=utf-8")], "A web page, not a file", ""),
        ([_said(200, "application/xhtml+xml")], "A web page, not a file", ""),
        (
            [_said(200, "text/html", at="https://ex.com/pub/")],
            "A web page at a folder's link",
            "folder",
        ),
        ([_said(200, "application/rss+xml")], "A feed or a manifest", ""),
        ([_said(200, "text/xml")], "A feed or a manifest", ""),
        ([_said(200, "application/dash+xml")], "A feed or a manifest", ""),
        ([_said(200, "application/vnd.apple.mpegurl")], "A stream's playlist", ""),
        ([_said(405), _said(200, "text/html")], "A web page, not a file", ""),
    ],
)
async def test_curl_finds_a_link_on_a_hunch_isnt_a_file(tmp_path, answers, why, kind):
    async def run(argv: list[str]) -> str:
        return answers.pop(0)

    with pytest.raises(Unsuited, match=why) as raised:
        await CURL.probe("https://ex.com/d", CURL.validate({}), ctx(tmp_path), run)
    assert raised.value.kind == kind


@pytest.mark.parametrize(
    "answers",
    [
        [_said(0)],  # no answer: nor would a GET have one
        ["curl: (6) Could not resolve host: ex.com\n"],
        [_said(404), _said(404)],
        [_said(503), _said(503)],
        [_said(302)],  # (more redirects than it follows)
    ],
)
async def test_curl_cant_tell_what_a_link_on_a_hunch_is(tmp_path, answers):
    """Its server didn't say: it stays as it is (asked again as it runs)."""
    asked = []

    async def run(argv: list[str]) -> str:
        asked.append(argv)
        return answers[len(asked) - 1]

    assert await CURL.probe("https://ex.com/d", CURL.validate({}), ctx(tmp_path), run) is None
    assert len(asked) == len(answers)


def test_megas_links_megatools_cant_take_are_refused_as_theyre_added(client):
    """A MEGA link megatools can't take is refused as it's added, saying why; its others aren't."""
    chat = "https://mega.nz/chat/AbCdEfGh#0123456789abcdefghijkl"
    res = client.post("/api/jobs", json={"url": chat, "paused": True})
    assert res.status_code == 422 and "megatools takes links to MEGA's files" in res.text, res.text
    assert not client.get("/api/jobs").json()
    for link in (MEGA_FOLDER, "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl"):
        res = client.post("/api/jobs", json={"url": link, "paused": True})
        assert res.status_code == 201, res.text


def with_cyberdrop_dl(*parts: str) -> Registry:
    """The tools, cyberdrop-dl installed, which knows sites by these parts of their hosts' names."""
    reg = default_registry()
    reg.versions["cyberdl"] = "10.18.0"
    reg.get("cyberdl").sites = dict.fromkeys(parts, "Its name")
    return reg


def chain(reg: Registry, url: str) -> list[str]:
    """The tool that Auto picks for a link, and those to take it over from it, one after another."""
    tools, after = [(picked := reg.resolve(url)).id], reg.fallback(url, picked)
    while after:
        tools.append(after["tool"])
        after = after.get("next")
    return tools


@pytest.mark.parametrize("priority", [TOOLS, TOOLS[::-1]])
def test_auto_gives_each_site_to_the_tool_thats_best_there(priority):
    """Whatever the settings' order: videos' and sound's sites to yt-dlp, but for what it doesn't
    have there (a set of photos); those that files are shared on to cyberdrop-dl, a link named as a
    file is too (that's the file's page), where it's installed; to who else knows them, if not."""
    reg = with_cyberdrop_dl("vk.com", "soundcloud", "gofile.io", "dropbox")
    reg.preference = Preference.made(priority, None)
    best = {
        "https://www.facebook.com/radio/videos/3676516585958356/": "ytdlp",
        "https://www.facebook.com/media/set/?set=a.123": "gallerydl",
        "https://www.bbc.co.uk/programmes/b039g8p7": "ytdlp",
        "https://www.tiktok.com/@user/video/123": "ytdlp",
        "https://vm.tiktok.com/ZTR45GpSF/": "ytdlp",
        "https://vk.com/video-1_2": "ytdlp",
        "https://soundcloud.com/someone/a-song": "ytdlp",
        "https://gofile.io/d/abc123": "cyberdl",
        "https://www.dropbox.com/scl/fo/key/hash?rlkey=k&dl=0": "cyberdl",
        "https://www.dropbox.com/scl/fi/abc/report.pdf?rlkey=k&dl=0": "cyberdl",
        "https://www.mediafire.com/file/abc/a.zip": "cyberdl",
    }
    assert {url: reg.resolve(url).id for url in best} == best
    reg.versions["cyberdl"] = None
    assert [reg.resolve(url).id for url in list(best)[-4:]] == [
        "gallerydl",
        "ytdlp",
        "curl",
        "curl",
    ]
    assert "cyberdl" not in chain(reg, "https://gofile.io/d/abc123")


def test_auto_goes_by_the_order_where_none_is_best(monkeypatch):
    """Of the tools that know a link, the first in the settings' order, but one whose extractor for
    it doesn't work after the others. Cyberdrop-dl knows a site by a whole part of its host's name,
    not by some letters of it. Any other link, the tool that fits it best, whatever the order; one
    that a tool knows better than all of them, its."""
    reg = with_cyberdrop_dl("bsky.app", "kick")
    broken = "https://www.reddit.com/r/pics/comments/ab1/t/"
    monkeypatch.setattr(YtDlp, "works", lambda self, url: url != broken)
    others = {
        "https://www.kickstarter.com/projects/1/a": "ytdlp",
        "https://www.pixiv.net/en/artworks/12345": "gallerydl",
        "https://i.bsky.app/a.jpg": "curl",
        "https://example.com/some/page": "curl",
        MEGA_FILE: "megatools",
    }
    post = "https://bsky.app/profile/someone.bsky.social/post/3l4omssdl632g"
    for order in (TOOLS, ("ytdlp", "gallerydl", "cyberdl"), ("cyberdl", "ytdlp", "gallerydl")):
        reg.preference = Preference.made(order, None)
        assert [reg.resolve(url).id for url in (post, broken)] == [order[0], "gallerydl"], order
        assert {url: reg.resolve(url).id for url in others} == others, order

    class Better(Downloader):
        id = "better"

        def score(self, url: str) -> int:
            return 95 if "bsky.app" in url else 0

    reg.add(Better())
    assert reg.resolve(post).id == "better"


def test_yt_dlp_says_which_of_its_extractors_dont_work():
    """Those it has marked as broken, and those that only say why it won't have their site."""
    broken = (ie for ie in gen_extractor_classes() if not ie.working())
    tests = (test["url"] for ie in broken for test in ie.get_testcases(include_onlymatching=True))
    for url in (next(filter(YT.knows_site, tests)), "https://dood.to/e/5s1wmbdacezb"):
        assert YT.knows_site(url) and not YT.works(url), url
    for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://example.com/some/page"):
        assert YT.works(url), url


def test_a_site_thats_an_exception_has_its_tool(monkeypatch):
    """Before all else, the user's plugin for a file host too: with its subdomains, unless one is an
    exception of its own; whatever its links look like, but one that its tool doesn't know and
    another does. It's their word: none takes such a link over."""
    reg = with_cyberdrop_dl()
    monkeypatch.setattr(FileHost, "score", lambda self, url: 120 if "crate" in url else 0)
    sites = {"x.com": "ytdlp", "tiktok.com": "gallerydl", "vm.tiktok.com": "curl"}
    sites |= {"a.example": "curl", "b.example": "ytdlp", "c.example": "opendir"}
    reg.preference = Preference.made(None, sites | {"crate.example": "cyberdl"})
    picks = {
        "https://x.com/user/status/123456789": "ytdlp",
        "https://x.com/user/media": "gallerydl",  # (not yt-dlp's)
        "https://www.tiktok.com/@user/video/123": "gallerydl",
        "https://vm.tiktok.com/ZTR45GpSF/": "curl",
        "https://www.a.example/some/page": "curl",
        "https://a.example/pub/": "curl",
        "https://b.example/some/page": "ytdlp",
        "https://b.example/a.zip": "curl",
        "https://c.example/some/page": "opendir",
        "https://c.example/a.zip": "curl",
        "https://dl.crate.example/f/a.zip": "cyberdl",
        "https://crate.example.org/f/1": "filehost",
        "ftp://x.com/pub/": "opendir",
    }
    assert {url: reg.resolve(url).id for url in picks} == picks
    for url in ("https://x.com/user/status/1", "https://a.example/page", "https://c.example/pub/"):
        assert len(chain(reg, url)) == 1, url
    assert reg.for_page("https://b.example/a.zip", CURL)["tool"] == "ytdlp"


def test_what_takes_a_link_over_from_autos_pick():
    """The next tools that know its site, in order, each with the options given for it; after
    cyberdrop-dl alone, which knows a link by its host only, those that ask what it is."""
    reg = with_cyberdrop_dl("bsky.app", "bunkr", "gofile.io")
    post = "https://bsky.app/profile/someone.bsky.social/post/3l4omssdl632g"
    chains = {
        post: ["gallerydl", "ytdlp", "cyberdl"],
        "https://gofile.io/d/abc123": ["cyberdl", "gallerydl", "ytdlp"],
        "https://bunkr.cr/a/abc123": ["gallerydl", "cyberdl"],
        "https://www.pixiv.net/en/artworks/12345": ["gallerydl"],
        "https://www.mediafire.com/folder/abc/x": ["cyberdl", "curl", "ytdlp"],
        "https://1fichier.com/?abcdefghij": ["cyberdl", "opendir", "ytdlp"],
        "https://www.dropbox.com/scl/fi/abc/report.pdf?rlkey=k&dl=0": ["cyberdl", "curl"],
    }
    assert {url: chain(reg, url) for url in chains} == chains
    given = {"ytdlp": {"quality": "720"}, "cyberdl": {"password": "secret"}}
    after = reg.fallback(post, reg.resolve(post), given)
    assert after["options"]["quality"] == "720" and after["next"]["options"]["password"] == "secret"
    assert given_after(after).keys() == {"ytdlp", "cyberdl"}
    # A link named as a file, which led to a page: whoever has an extractor for it, but one that has
    # had it already
    assert reg.for_page("https://i.imgur.com/AbCdEfG.jpg", CURL)["tool"] == "gallerydl"
    share = "https://www.dropbox.com/scl/fi/abc/report.pdf?rlkey=k&dl=0"
    assert reg.for_page(share, CURL)["tool"] == "ytdlp"


def test_auto_gives_cyberdrop_dl_no_link_that_it_asks_others_about():
    """X's, TikTok's and Reddit's: it asks another service about them, which is told the link so.
    Not as Auto's pick, nor after it, even first in the order; but as an exception, the user's."""
    reg = with_cyberdrop_dl("x.com", "twitter.com", "tiktok", "reddit.com")
    reg.preference = Preference.made(["cyberdl"], None)
    links = {
        "https://x.com/user/status/123456789": ["gallerydl", "ytdlp"],
        "https://www.reddit.com/r/pics/comments/ab1/t/": ["gallerydl", "ytdlp"],
        "https://www.tiktok.com/@user/video/123": ["ytdlp", "gallerydl"],
        "https://www.tiktok.com/some/page": ["curl", "ytdlp"],
    }
    assert {url: chain(reg, url) for url in links} == links
    reg.preference = Preference.made(None, {"x.com": "cyberdl"})
    assert reg.resolve("https://x.com/user/status/123456789").id == "cyberdl"


def test_what_cyberdrop_dl_says_of_a_file_is_a_web_link_and_headers():
    """curl is told of a file by what cyberdrop-dl says of it, in a config file: nothing else gets
    there (a line of its own, a local file, headers read from one)."""

    def said(**more):
        return cyberdl._item({"key": "k", "path": "Trip/a.jpg", **more}, "https://a.b/s/1")

    item = said(
        url="https://a.b/a.jpg", headers={"Referer": "https://a.b/", "@/etc/x": "", "X": "1\n"}
    )
    assert (item.url, item.thumb) == ("https://a.b/a.jpg", "https://a.b/a.jpg")
    assert item.data == {"path": "a.b/Trip/a.jpg", "headers": {"Referer": "https://a.b/"}}
    for wrong in (
        'https://a.b/"\nproxy = ""',
        "file:///etc/x",
        "https:///x",
        "https://a.b/ x",
        None,
    ):
        assert said(url=wrong) is None, wrong
    assert said(url="https://a.b/a.jpg", thumb="file:///etc/x").thumb is None


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("tiktok.com", "tiktok.com"),
        ("  TikTok.COM ", "tiktok.com"),
        ("https://www.TikTok.com/@someone?lang=en", "tiktok.com"),
        ("www.x.com", "x.com"),
        ("*.reddit.com", "reddit.com"),
        (".reddit.com.", "reddit.com"),
        ("vm.tiktok.com:443", "vm.tiktok.com"),
        ("x.com/someone", "x.com"),
        ("bbc.co.uk", "bbc.co.uk"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
    ],
)
def test_sites_as_auto_keeps_them(text, written):
    assert domain(text) == written


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "localhost",
        "not a domain",
        "1.2.3.4",
        "http://[::1]/",
        "a..b",
        "-x.com",
        f"{'x' * 64}.com",
        "x.com:port:",
        "https://",
        "*",
        "tiktok,com",
    ],
)
def test_lines_that_arent_sites(text):
    with pytest.raises(ValueError, match="Not a site's domain"):
        domain(text)


def test_autos_preference_made_and_kept():
    """Sites as their domains, each once (the last said is its tool); the tools that an order leaves
    out after it; None: the defaults. One kept wrong is the default (and says so)."""
    given = {"https://www.X.com/a": "curl", "reddit.com": "ytdlp", "x.com": "ytdlp"}
    made = Preference.made(["ytdlp"], given)
    assert made == Preference(
        ("ytdlp", "gallerydl", "cyberdl"), {"x.com": "ytdlp", "reddit.com": "ytdlp"}
    )
    assert Preference.made(None, None) == Preference() == Preference(TOOLS, {})
    for order, sites, why in (
        (["curl"], None, "not 'curl'"),
        (None, {"x.com": "megatools"}, "not 'megatools'"),
        (None, {"nowhere": "curl"}, "Not a site's domain"),
        (None, {f"{n}.com": "curl" for n in range(1001)}, "At most 1000"),
    ):
        with pytest.raises(ValueError, match=why):
            Preference.made(order, sites)
    for order, sites in (('["nope"]', None), ("{bad json", None), (None, "[1, 2]"), (None, '"x"')):
        assert Preference.loaded(order, sites) == Preference(), (order, sites)
    for mine in (made, Preference(), Preference.made(["cyberdl"], None)):  # kept, and back
        assert Preference.loaded(*mine.kept().values()) == mine
    # An order that's the default as that, to be a newer dl-ui's then
    assert Preference().kept() == {"auto_priority": "null", "auto_exceptions": "{}"}
    # A link's host as its domains are written: its case, IDNA, a dot at its end
    bucher = Preference.made(None, {"bücher.de": "curl"})
    for url, tool in (
        ("https://WWW.Bücher.de./x", "curl"),
        ("http://bücher.de", "curl"),
        ("https://notbücher.de/x", None),
        ("nonsense", None),
    ):
        assert bucher.exception(url) == tool, url


def test_the_sites_a_tool_is_best_at_are_domains_each_ones_alone():
    """As links are looked up by them: a domain written otherwise would have no effect, and one of
    two tools', or part of another, only the first's."""
    sites = [site for theirs in BEST.values() for site in theirs]
    assert [domain(site) for site in sites] == sites and len(set(sites)) == len(sites)
    assert not [site for site in sites if any(site.endswith(f".{other}") for other in sites)]


def test_site_labels():
    assert site_label("https://youtu.be/dQw4w9WgXcQ") == "YouTube"
    assert site_label("https://www.flickr.com/photos/someone/albums/72157720123456789") == "Flickr"
    assert site_label("https://x.com/user/status/123456789") == "X"
    assert site_label("https://edition.cnn.com/2026/11/30/world/video/x") == "CNN"
    # yt-dlp's: by their domains, as its extractors are named for what they get there too
    assert site_label("https://rumble.com/c/Styxhexenhammer666") == "Rumble"
    assert site_label("https://space.bilibili.com/3985676/video") == "Bilibili"
    assert site_label("https://tv.nrk.no/serie/groenn-glede") == "NRK"
    assert site_label("http://espn.go.com/video/clip?id=10365079") == "ESPN"  # (its own host)
    assert site_label("https://t.me/europa_press/613") == "Telegram"
    # ... or by their domains themselves, where their names say no more
    assert site_label("https://vid.ly/2i3o9j/embed") == "vid.ly"  # (VidLy)
    assert site_label("https://music.163.com/#/song?id=550136151") == "163.com"
    assert site_label("http://www.bbc.co.uk/iplayer/episodes/b05rcz9v") == "bbc.co.uk"
    # Hosts: the domain they are part of
    assert site_label("https://cdimage.debian.org/debian-cd/current/a.iso") == "debian.org"
    assert site_label("https://download.example.co.uk/a.zip") == "example.co.uk"
    assert site_label("http://127.0.0.1:8080/a.zip") == "127.0.0.1"
    # Sites the tools have no name for: Mega (megatools')
    assert site_label(MEGA_FILE) == site_label("https://mega.co.nz/#!x!y") == "MEGA"
    assert site_label("https://www.mega.app/folder/x#y") == "MEGA"


def test_quick_titles(tmp_path):
    c, argvs = ctx(tmp_path), []

    def replying(out: str):
        async def run(argv: list[str]) -> str:
            argvs.append(argv)
            return out

        return run

    options = YT.validate({})

    def yt(out: str) -> str | None:  # (--print prints the first entry's fields, as JSON)
        return asyncio.run(YT.find_title("https://y/p", options, c, replying(out)))

    first = '"playlist_index": 1, "title": "Its first video"'
    assert yt(f'{{{first}, "playlist_title": "My channel"}}\n') == "My channel"
    assert {"--flat-playlist", "1"} <= set(argvs[-1])  # the first entry only
    # A playlist without a title: its channel's (or uploader's), never its first video's
    assert yt(f'{{{first}, "playlist_channel": "Someone"}}\n') == "Someone"
    assert yt(f'{{{first}, "playlist_uploader": "Someone else"}}\n') == "Someone else"
    assert yt(f"{{{first}}}\n") is None
    assert yt('{"title": "A video on its own"}\n') == "A video on its own"
    assert yt("{}\n") is None
    assert yt("NA\n") is None
    line = '{"path": "flickr/someone/Albums/72157720123456789 My photos/1.jpg"}\n'
    options = validate_options(GDL.options, {})
    assert asyncio.run(GDL.find_title("https://f/a", options, c, replying(line))) == "My photos"
    assert argvs[-1][argvs[-1].index("--range") + 1] == "1"


def test_listing_titles(tmp_path):
    c = ctx(tmp_path)
    assert YT.listing_title([Item("a", "My video")], c) == "My video"
    (c.job_dir / "playlist.json").write_text('{"title": "My channel"}')
    assert YT.listing_title([Item("a", "My video"), Item("b", "Another")], c) == "My channel"
    (c.job_dir / "playlist.json").write_text('{"id": "x", "uploader": "Someone"}')  # untitled
    assert YT.listing_title([Item("a", "My video"), Item("b", "Another")], c) == "Someone"
    (c.job_dir / "playlist.json").write_text('{"id": "x"}')
    assert YT.listing_title([Item("a", "My video"), Item("b", "Another")], c) is None
    album = [Item(f"flickr/someone/Albums/72157720123456789 My photos/{n}", "") for n in (1, 2)]
    assert GDL.listing_title(album, c) == "My photos"  # without the album's id
    assert GDL.listing_title([Item("deviantart/someone/2024 sketches/1", "")], c) == "2024 sketches"
    assert GDL.listing_title([Item("directlink/example.com_a", "example.com_a.jpg")], c) == (
        "example.com_a.jpg"
    )


# --- which failures are permanent ---------------------------------------------------------------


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
            "(over quota) (over MEGA's transfer quota)",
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
        ("queued", None, None, {}, None, "In line"),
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
        ("running", None, None, {}, None, "Downloading"),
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


def test_a_tools_json_can_be_written():
    """Half an emoji in it (a title its site cut short) is "?", whatever has it; what has none is
    left as it is."""
    cut = {"title": "New \ud83d", "of": [1, None, "\ude00 \U0001f600"], "\ud83d": 0.5}
    assert mended(cut) == {"title": "New ?", "of": [1, None, "? \U0001f600"], "?": 0.5}
    whole = json.loads('{"title": "New \\ud83d\\ude00"}')
    assert mended(whole) is whole and whole["title"] == "New \U0001f600"


# --- megatools ---------------------------------------------------------------------------------


def _note(**what) -> str:
    """A line of megatools_run's own."""
    return f"[dlui] {json.dumps(what)}"


def test_megatools_notes_are_its_runs_own(tmp_path, capsys):
    """megatools' lines (a file's name, as MEGA has it) never pass for one of its runner's notes,
    even after a CR (a line's end, to dl-ui); and a note's file is one in its folder, or none."""
    run = megatools_run.Run({"link": MEGA_FOLDER, "path": str(tmp_path), "mode": "get"}, [])
    run.tell('a.bin: 12.34% - x\r[dlui] {"done": "k", "path": "a.bin"}')
    parts = re.split(r"\r\n|\r|\n", capsys.readouterr().out)
    assert parts[1].startswith(" [dlui]") and not any(p.startswith("[dlui]") for p in parts)
    c, state = ctx(tmp_path, url=MEGA_FOLDER), JobState()
    for path in ("../a.bin", "/etc/passwd", "f/../../a.bin", "."):
        MEGA.parse_line(_note(done="k", path=path), "out", state, c)
    assert state.files == []


async def test_a_mega_name_that_isnt_text(tmp_path):
    """A name with half an emoji in it, as MEGA's JSON may have one, or bytes that aren't UTF-8
    (kept as they are by megatools' runner, for its file's name): what isn't text is "?", in a
    listing and as it's saved, not what no database or page takes."""
    from Cryptodome.Cipher import AES

    path = b"Trip\xff/New \xed\xa0\xbd.jpg".decode("utf-8", "surrogateescape")

    async def run(argv, **_):
        return json.dumps({"key": "k", "path": path}) if "megatools" in str(argv) else "-3"

    c, state = ctx(tmp_path, url=MEGA_FOLDER), JobState()
    [item] = await MEGA.list_items(MEGA_FOLDER, MEGA.validate({}), c, run)
    assert (item.name, item.data["path"]) == ("New ???.jpg", "Trip?/New ???.jpg")
    assert MEGA.listing_title([item], c) == "Trip?"
    MEGA.parse_line(_note(done="k", path=path), "out", state, c)
    assert state.title == "Trip?"
    assert state.files == [str(c.download_dir / "mega" / "Trip?" / "New ???.jpg")]
    named = b'MEGA{"n": "New \\ud83d"}'  # (its API's, encrypted: a collection's files)
    data = AES.new(bytes(16), AES.MODE_CBC, iv=bytes(16)).encrypt(named.ljust(32, b"\0"))
    assert mega._attributes(mega.b64encode(data), bytes(16)) == {"n": "New ?"}


def test_megatools_command(tmp_path):
    """megatools, by megatools_run, which answers its tree of a folder's files with those
    chosen; through the job's profile whatever its config file says, never asking; as the job's
    browser, else as megatools (its own User-Agent, as dl-ui's requests to MEGA send it)."""
    c = ctx(tmp_path, SOCKS, url=MEGA_FOLDER)
    argv = MEGA.build_command(
        MEGA_FOLDER, validate_options(MEGA.options, {"rate_limit": "409.6K"}), c
    )
    assert argv[1:3] == ["-I", str(Path(megatools.__file__).with_name("megatools_run.py"))]
    assert json.loads(Path(argv[3]).read_text()) == {
        "mode": "get",
        "link": MEGA_FOLDER,
        "path": str(c.download_dir / "mega"),  # (made)
        "keys": None,  # all of them
        "done": str(c.job_dir / "done.jsonl"),
    }
    assert (c.download_dir / "mega").is_dir() and argv[5] == "dl"
    assert "--no-ask-password" in argv and "--proxy" not in argv
    # (no file of the user's)
    assert secret(argv, "--config") == f"[Network]\nProxy={SOCKS.url}\n"
    assert flag(argv, "--limit-speed") == "410"  # KiB/s
    # The files chosen, by their keys; Direct: no proxy (the environment has none)
    rc = c.config_dir / "megatools" / "megarc"
    rc.parent.mkdir(parents=True)
    rc.write_text("[Login]\nUsername = me\n[Network]\nProxy = socks5h://elsewhere:1080\n")
    chosen = replace(c, proxy=None, selection=[Item("hhhhhhhn", "a.txt"), Item("hhhhhhhx", "b")])
    argv = MEGA.build_command(MEGA_FOLDER, validate_options(MEGA.options, {}), chosen)
    assert json.loads(Path(argv[3]).read_text())["keys"] == ["hhhhhhhn", "hhhhhhhx"]
    assert secret(argv, "--config") == "[Login]\nUsername = me\n[Network]\n\n"
    assert "--proxy" not in argv and "--limit-speed" not in argv
    assert MEGA.parse_version("megatools 1.12.3 - command line tools for Mega.nz") == "1.12.3"
    assert MEGA.version_args == ("dl", "--version")  # (megatools --version: its usage)


def test_megatools_config_file_gets_the_profiles_proxy(tmp_path):
    """megatools reads one config file: the user's, with the profile's proxy in place of
    any it names in [Network] (as GLib reads it: other groups', comments and translations
    are no proxy of megatools'), and none for Direct."""
    rc = tmp_path / "megarc"
    assert megatools.megarc(rc, None) == "\n"  # (none of the user's)
    assert megatools.megarc(rc, "http://u:p@h:1") == "[Network]\nProxy=http://u:p@h:1\n"
    rc.write_text(
        "# mine\n[Login]\nUsername = me\nProxy = kept\n"
        "  [Network]  \r\n  Proxy\t= a\r\nProxy[de]=kept\n#Proxy=kept\nSpeedLimit=5\n"
        "[network]\nProxy=kept\n[Network]\nProxy=b\nProxyX=kept\n"
    )
    kept = (
        "# mine\n[Login]\nUsername = me\nProxy = kept\n"
        "  [Network]  \r\n{}Proxy[de]=kept\n#Proxy=kept\nSpeedLimit=5\n"
        "[network]\nProxy=kept\n[Network]\nProxyX=kept\n\n"
    )
    assert megatools.megarc(rc, None) == kept.format("")
    proxied = megatools.megarc(rc, "socks5h://u:p\\q@h:1")
    assert proxied == kept.format("Proxy=socks5h://u:p\\\\q@h:1\n")  # (GLib's escapes)


def test_megatools_reads_its_output():
    """megatools_run's readers of megatools' listing and tree: the tree's numbers are the
    listing's when they agree, file by file (by name: its levels can be wrong)."""
    links = "https://mega.nz/folder/hhhhhhhz#ms1HLf-D_9R3CoIFHwPJ3g"
    listed = parse_list(
        f"{links} Trip/\n"
        f"{links}/file/aaaaaaaa Trip/a (1).txt\n"
        f"{links}/file/bbbbbbbb Trip/dup.txt\n"
        f"{links}/file/cccccccc Trip/dup.txt\n"
        f"{links}/folder/dddddddd Trip/x (1 byte)/\n"
        f"{links}/file/eeeeeeee Trip/x (1 byte)/b.jpg\n"
        "WARNING: something else\n"
    )
    assert [(e.path, e.folder, e.handle) for e in listed] == [
        ("Trip", True, None),
        ("Trip/a (1).txt", False, "aaaaaaaa"),
        ("Trip/dup.txt", False, "bbbbbbbb"),
        ("Trip/dup.txt", False, "cccccccc"),
        ("Trip/x (1 byte)", True, "dddddddd"),
        ("Trip/x (1 byte)/b.jpg", False, "eeeeeeee"),
    ]
    tree = parse_tree(
        [
            "1. Trip/",
            "|--2. a (1).txt (6 bytes)",
            "|--3. dup.txt (4 bytes)",
            "|--4. dup.txt (1.5\xa0KiB)",
            "|--5. x (1 byte)/",
            "   |--6. b.jpg (8.0\xa0MiB)",
            "Enter numbers of files or folders to download separated by spaces (or type 'all' …",
            "|--7. not.this (1 byte)",
        ]
    )
    assert [(e.path, e.folder, e.size) for e in tree] == [
        ("Trip", True, None),
        ("a (1).txt", False, 6),
        ("dup.txt", False, 4),
        ("dup.txt", False, 1536),  # (about: as MEGA's apps show sizes)
        ("x (1 byte)", True, None),
        ("b.jpg", False, 8 << 20),
    ]
    assert agree(listed, tree)
    assert not agree(listed[:-1], tree)  # a file more, or one other than listed: changed
    assert not agree(listed, [tree[0], tree[2], tree[1], *tree[3:]])
    # Two folders of the same name: megatools' tree puts their files a level too high
    twins = parse_list(
        f"{links} Top/\n{links}/folder/aaaaaaaa Top/x/\n{links}/folder/bbbbbbbb Top/x/\n"
        f"{links}/file/cccccccc Top/x/a.jpg\n{links}/file/dddddddd Top/x/b.jpg\n"
    )
    tree = parse_tree(
        ["1. Top/", "|--2. x/", "|--3. x/", "   |--4. a.jpg (1 byte)", "|--5. b.jpg (1 byte)"]
    )
    assert agree(twins, tree)
    # Saved where their paths say: not files of the same name, nor those in folders of one
    assert certain(listed) == [True, True, False, False, True, True]
    assert certain(twins) == [True, False, False, False, False]
    # Files of the same path come the other way round, as megatools handles them
    assert handling_order(listed, [2, 3, 4, 6]) == [2, 4, 3, 6]
    assert handling_order(twins, [4, 5]) == [4, 5]  # (paths of their own)
    assert numbers([1, 2, 3, 5, 7, 8]) == "1-3 5 7-8"
    assert numbers(list(range(1, 12002))) == "1-4999 5000-9998 9999-12001"  # (5000 at most)
    assert numbers([]) == ""
    sizes = ("512 bytes", "1 byte", "1.0\xa0KiB", "2.5 MiB", "1,5 GiB", "3 kB", "about 3")
    assert [size_of(text) for text in sizes] == [512, 1, 1024, 5 << 19, 3 << 29, 3000, None]
    assert link_kind(MEGA_FILE) == ("file", "AbCdEfGh")
    assert link_kind(f"{MEGA_FOLDER}/file/hhhhhhhn") == ("folder", "hhhhhhhz")
    assert link_id(MEGA_FILE) == "file AbCdEfGh" and link_id(MEGA_FOLDER) == "folder hhhhhhhz"
    assert link_id(f"{MEGA_FOLDER}/folder/hhhhhhhn") == "folder hhhhhhhz hhhhhhhn"
    assert link_id("https://example.com/a#b") is None
    assert link_kind(MEGA_FILE.replace("/file/", "/embed/")) is None  # (megatools' links only)
    assert link_kind("https://mega.nz/") is None and link_kind("https://mega.nz.evil.com/x") is None
    collection = "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl"
    assert link_kind(collection) == ("collection", "AbCdEfGh")
    assert link_kind(f"{collection}/file/IjKlMnOp") is None  # (dl-ui's, for megatools: not one)


def test_a_megatools_without_dl_uis_change_says_so(tmp_path):
    """A megatools that can't take a collection's file (a distro's: without dl-ui's change to
    it) is said to be so, plainly, and the run ends there."""
    fake = tmp_path / "megatools"
    said = 'echo "ERROR: Skipping invalid Mega download link: $last"'
    fake.write_text(f"#!/bin/sh\nfor a; do last=$a; done\n{said}\nexit 1\n")
    fake.chmod(0o755)
    collection = "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl"
    files = [
        {
            "key": f"hhhhhhh{n}",
            "link": f"https://mega.nz/collection/AbCdEfGh/file/hhhhhhh{n}#{'k' * 43}",
            "path": f"A/{n}.jpg",
        }
        for n in range(2)
    ]
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps({"mode": "get", "link": collection, "path": str(tmp_path), "files": files})
    )
    run = subprocess.run(
        [
            sys.executable,
            "-I",
            str(Path(megatools.__file__).with_name("megatools_run.py")),
            str(spec),
            str(fake),
            "dl",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert run.stdout.strip().endswith(NO_COLLECTIONS), run.stdout
    assert run.stdout.count("Skipping invalid Mega download link") == 1  # (the first: then no more)


def test_a_megatools_without_dl_uis_change_is_stopped_over_the_quota(tmp_path):
    """A megatools without dl-ui's change to it tries again by itself over MEGA's transfer quota,
    for hours: it's stopped at once, and its file failed with it, how long MEGA said to wait not
    known (dl-ui waits an hour then, as MEGA's apps do)."""
    fake = tmp_path / "megatools"
    again = "WARNING: chunk download failed (Server returned 509 (over quota)), re-trying after 2"
    fake.write_text(f'#!/bin/sh\necho "{again}"\nexec sleep 60\n')
    fake.chmod(0o755)
    link = f"https://mega.nz/file/AbCdEfGh#{'k' * 43}"
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"mode": "get", "link": link, "path": str(tmp_path)}))
    runner = str(Path(megatools.__file__).with_name("megatools_run.py"))
    started = time.monotonic()
    run = subprocess.run(
        [sys.executable, "-I", runner, str(spec), str(fake), "dl"],
        capture_output=True,
        text=True,
        timeout=50,
    )
    assert time.monotonic() - started < 20, run.stdout
    notes = [json.loads(line[7:]) for line in run.stdout.splitlines() if line.startswith("[dlui] ")]
    assert run.returncode == 1 and {"quota": None} in notes, run.stdout
    assert {"failed": "AbCdEfGh", "why": "Over MEGA's transfer quota"} in notes


def test_over_megas_transfer_quota_the_files_are_tried_again_when_it_said(tmp_path):
    """The runner's word that the quota's used up: its files are tried again when MEGA said, and
    a little after (an hour, MEGA saying nothing), not as tries of theirs."""
    c, state = ctx(tmp_path), JobState()
    assert MEGA.parse_line(_note(quota=100), "out", state, c)
    wait = datetime.fromisoformat(state.stats["wait_until"]).timestamp() - time.time()
    assert 100 < wait <= 100 + mega.QUOTA_MARGIN
    MEGA.parse_line(_note(quota=None), "out", state, c)
    wait = datetime.fromisoformat(state.stats["wait_until"]).timestamp() - time.time()
    assert mega.QUOTA_WAIT - 5 < wait <= mega.QUOTA_WAIT
    MEGA.parse_line(_note(failed="aaaaaaaa", why="Over MEGA's transfer quota"), "out", state, c)
    MEGA.parse_line(_note(failed="bbbbbbbb", why="MAC mismatch"), "out", state, c)
    assert MEGA.failed_keys(c) == {
        "aaaaaaaa": (0, "Over MEGA's transfer quota"),
        "bbbbbbbb": (1, "MAC mismatch"),
    }


def test_a_mega_file_damaged_twice_isnt_tried_again(tmp_path):
    """A file that isn't what its link's checksum says may have been damaged on its way: it's
    tried again. The same again, it was uploaded so, and it's given up, as one that's gone."""
    c, damaged = ctx(tmp_path), _note(failed="aaaaaaaa", why="MAC mismatch")
    for why in ("size mismatch", "MAC mismatch"):  # (another error before it doesn't count)
        MEGA.parse_line(_note(failed="aaaaaaaa", why=why), "out", JobState(), c)
        assert MEGA.failed_keys(c)["aaaaaaaa"][1] == why and not MEGA.gone_keys(c)
    MEGA.parse_line(damaged, "out", state := JobState(), c)
    assert MEGA.gone_keys(c) == {"aaaaaaaa": "Damaged"}
    assert MEGA.finish(1, state, c).permanent


def test_megas_answers_over_the_transfer_quota():
    """MEGA's word that its transfer quota is used up, and how long to wait where it says: its
    API's (EOVERQUOTA, "tl"), and its storage's (509, X-MEGA-Time-Left, as curl says it)."""
    with pytest.raises(OverQuota) as over:
        mega.answer("[-17]")
    assert over.value.wait is None
    with pytest.raises(OverQuota) as over:
        mega.media({"e": -17, "tl": 99}, b"k" * 32)
    assert over.value.wait == 99
    said = b"curl: (22) The requested URL returned error: 509\nx-mega-time-left: 77\n"
    why = previews._why(22, said)
    assert isinstance(why, OverQuota) and why.wait == 77
    unsaid = previews._why(
        22, b"curl: (22) The requested URL returned error: 509\nx-mega-time-left: \n"
    )
    assert isinstance(unsaid, OverQuota) and unsaid.wait is None
    other = previews._why(
        22, b"curl: (22) The requested URL returned error: 503\nx-mega-time-left: \n"
    )
    assert str(other) == "the video's server answered 503 Service Unavailable"
    assert isinstance(other, previews.Refused) and other.status == 503 and not other.stale


def test_no_referer_carries_whats_after_a_links_hash(tmp_path):
    """A browser never sends what's after a page's "#" (MEGA's key, say), nor does dl-ui."""
    argv = fetch_args(ctx(tmp_path, url="https://mega.nz/folder/AbCdEfGh#SeCrEtKeY"))
    assert sent(argv)["Referer"] == "https://mega.nz/"
    assert not any("SeCrEtKeY" in str(arg) for arg in argv)


def test_no_referer_carries_a_links_credentials(tmp_path):
    """Nor its credentials (``user:password@``), which a browser never sends either."""
    argv = fetch_args(ctx(tmp_path, url="https://me:s3cret@h/a/?x=1#key"))
    assert sent(argv)["Referer"] == "https://h/"
    assert not any("s3cret" in str(arg) for arg in argv)


def test_a_links_credentials_are_its_servers_alone_whichever_tool_has_it(tmp_path, monkeypatch):
    """Told apart from the link (in a file of their own), for its server: an open directory's
    files are on it, so its curl has them; cyberdrop-dl's are on other servers, so neither it nor
    its curl has them. gallery-dl's link goes without them, its direct link's request with them;
    dl-ui's own requests for what's on that server have them too (yt-dlp's files' too, and an open
    directory's pictures), but none for another one's."""
    link = "https://me:s3cret@files.test/share/x.jpg#k"
    c = ctx(tmp_path, url=link)

    def told(argv) -> str:
        return " ".join(arg.text if isinstance(arg, Secret) else str(arg) for arg in argv)

    assert 'user = "me:s3cret"' in told(opendir.OpenDirectory()._curl({}, c))
    tool = cyberdl.Cyberdl()
    monkeypatch.setattr(cyberdl.Cyberdl, "_python", lambda self: Path(sys.executable))
    spec: dict = {"mode": "download"}
    assert "s3cret" not in told(tool._run({"password": None}, c, spec))
    assert spec["list"]["url"] == "https://files.test/share/x.jpg#k"
    gdl = gallerydl.GalleryDl()
    argv = gdl._shared({}, c) + gallerydl._link(link)
    assert "s3cret" not in " ".join(map(str, argv))
    auth = "Basic " + base64.b64encode(b"me:s3cret").decode()
    assert f'"Authorization": "{auth}"' in told(argv)
    # (yt-dlp keeps them to the link's server itself, but for dl-ui's)
    for tool in (gdl, YT, opendir.OpenDirectory()):
        on = told(tool.asks_with(Item("x", "x.jpg"), "https://files.test/x.jpg", c)[0])
        assert 'user = "me:s3cret"' in on
        assert tool.asks_with(Item("x", "x.jpg"), "https://cdn.files.test/x.jpg", c) == ((), {})


async def test_ytdlps_links_on_a_links_server_dont_say_its_credentials(tmp_path):
    """yt-dlp keeps a link's ``user:password@`` in its videos' links on that server: a video's
    clip and picture are fetched by those links without them (a command line is anyone's to
    read), with them apart for that server alone (nor in the page's link that it says they need),
    as the page's listing has them; and its videos, without the listed playlist, are handed to
    yt-dlp in a file of their own."""
    c = ctx(tmp_path, url="https://me:s3cret@files.test/page")
    (c.job_dir / "listed.json").write_text("{}")

    def printing(line: str):  # (yt-dlp, printing a video's link and the rest)
        async def run(argv: list[str], **_: Any) -> str:
            assert argv[-2:] == ["--load-info-json", str(c.job_dir / "listed.json")]
            assert "--batch-file" not in argv  # (its page never asked for again)
            return line

        return run

    needs = json.dumps({"Referer": "https://me:s3cret@files.test/page"})
    for at, kept in (("files.test", True), ("cdn.test", False)):
        found = printing(f"https://me:s3cret@{at}/v.mp4\t20\thttps\tavc1\t{needs}\n")
        media = await YT.preview_source(Item("v", "v.mp4"), YT.validate({}), c, found)
        assert media.url == f"https://{at}/v.mp4"
        assert media.headers == {"Referer": "https://files.test/page"}
        told = " ".join(arg.text for arg in media.args if isinstance(arg, Secret))
        assert ('user = "me:s3cret"' in told) is kept
    item = ytdlp._item({"id": "v", "thumbnail": "https://me:s3cret@files.test/v.jpg"})
    assert item.thumb == "https://files.test/v.jpg"
    videos = [Item("v", "v.mp4", data={"url": "https://me:s3cret@files.test/v.mp4"})]
    argv = ytdlp._playlist_of(videos, c, "some.json")  # (no listed playlist)
    assert "s3cret" not in " ".join(map(str, argv))
    assert secret(argv, "--batch-file") == "https://me:s3cret@files.test/v.mp4\n"


async def test_ytdlp_downloads_a_password_links_videos_from_its_listing_without_it(tmp_path):
    """yt-dlp keeps a link's ``user:password@`` in all it finds there, its videos' Referer too
    (the page's link), which it would send with them: such a link's listing is kept without it
    but in the links yt-dlp fetches, a page there that it would extract anew listed in full (a
    page further down extracted without it), and its downloads go from that, never from the
    link (nor, listed before, from none)."""
    link, on = "https://me:s3cret@files.test/page", "https://me:s3cret@files.test"
    c = ctx(tmp_path, url=link)

    def video(n: int) -> dict:
        own = {"url": f"{on}/v{n}.mp4", "http_headers": {"Referer": f"{on}/page"}}
        return {"id": f"v{n}", "title": f"V{n}", "webpage_url": f"{on}/page", **own} | {
            "webpage_url_domain": "me:s3cret@files.test",
            "formats": [own],
            "thumbnails": [{"url": f"{on}/v{n}.jpg"}],
        }

    def page(*entries: dict) -> dict:
        return {"_type": "playlist", "id": "page", "webpage_url": f"{on}/page"} | {
            "extractor_key": "Generic",
            "entries": list(entries),
        }

    def there(at: str) -> dict:  # (a link to a page there, of another site's: not a playlist)
        return {"_type": "url", "url": f"{on}/{at}", "ie_key": "Elsewhere"}

    listed = {
        link: page(video(1), there("sub"), there("v3")),
        f"{on}/sub": page(video(2), there("deeper")),
        f"{on}/v3": video(3),
    }

    async def run(argv: list[str], **_: Any) -> str:
        return json.dumps(listed[secret(argv, "--batch-file").strip()])

    def said(value: Any, key: str | None = None) -> list[str | None]:
        """Where the password is in what's handed to yt-dlp: its fields' names."""
        if isinstance(value, dict):
            return [name for key, each in value.items() for name in said(each, key)]
        if isinstance(value, list):
            return [name for each in value for name in said(each, key)]
        return [key] if "s3cret" in str(value) else []

    items = await YT.list_items(link, YT.validate({}), c, run)
    deeper = "https://files.test/deeper"
    assert [item.key for item in items] == ["v1", "v2", deeper, "v3"]
    kept = json.loads((c.job_dir / "listed.json").read_text())
    assert [entry.get("id") or entry["url"] for entry in kept["entries"]] == [
        "v1",
        "v2",
        deeper,
        "v3",
    ]
    assert set(said(kept)) == set(said([item.data for item in items])) == {"url"}
    assert kept["entries"][0]["formats"][0]["http_headers"] == {
        "Referer": "https://files.test/page"
    }
    assert kept["entries"][0]["webpage_url_domain"] == "files.test"
    argv = YT.build_command(link, YT.validate({}), c)
    assert argv[-3:] == ["--no-clean-info-json", "--load-info-json", str(c.job_dir / "listed.json")]
    assert "--batch-file" not in argv and "s3cret" not in " ".join(argv)
    assert YT.lists_first(link) and not YT.lists_first("https://files.test/page")
    single = Item("v", "v.mp4")  # (a single video: its listing's too, through its profile, and
    for by in (YT.listed_link, YT.listed_source, YT.downloads_listed):  # listed again once old)
        assert by(single, link) and not by(single, "https://files.test/page")
    before = [Item("v4", "v4.mp4", data=video(4)), Item("on", "on", data=there("on"))]
    assert ytdlp._playlist_of(before, c, "chosen.json")[-1] == str(c.job_dir / "chosen.json")
    chosen = json.loads((c.job_dir / "chosen.json").read_text())  # (listed by an older dl-ui)
    assert set(said(chosen)) == {"url"} and chosen["entries"][1]["url"] == "https://files.test/on"
    (c.job_dir / "listed.json").unlink()
    with pytest.raises(UserError, match="weren't listed"):
        YT.build_command(link, YT.validate({}), c)


@pytest.mark.parametrize("times", [0, 1, 2])
async def test_a_player_in_a_page_behind_a_password_is_asked_for_without_it(tmp_path, times):
    """yt-dlp tells another site's player in a page that page's link, password and all, as it asks
    for it: so it's to say what's in a page behind a password, not to follow it. What that is, or
    where its page leads on (once), is asked for without it, but to sign in to its own server:
    however many times over it's encoded in there."""
    login, clean = "me:p%40s3cret@", "https://files.test/page"
    link = f"https://{login}files.test/page"
    c, given = ctx(tmp_path, url=link), []

    def saying(link: str, page: str) -> str:  # (which page it's in)
        for _ in range(times):
            page = quote(page, safe="")
        return f"{link}?in={page}&x=1#page={page}"

    next_ = f"https://{login}files.test/next"
    leads = {
        link: saying(next_, link),
        saying(next_, clean): saying("https://player.test/1", next_),
        (round_ := f"https://{login}files.test/round"): round_,
    }

    async def run(argv: list[str], **_: Any) -> str:
        if "--batch-file" in argv:
            assert Path(argv[2]).name == "ytdlp_run.py"
            return json.dumps({"_type": "url", "url": leads[secret(argv, "--batch-file").strip()]})
        assert Path(argv[0]).name == "yt-dlp"
        given.append(json.loads(secret(argv, "--load-info-json"))["url"])
        return json.dumps({"id": "1", "title": "Lecture"})

    items = await YT.list_items(link, YT.validate({}), c, run)
    assert [item.key for item in items] == ["1"]
    await YT.list_items(round_, YT.validate({}), c, run)
    player = saying("https://player.test/1", "https://files.test/next")
    assert given == [player, "https://files.test/round"]


async def test_ytdlp_follows_nothing_from_a_page_behind_a_password_for_its_title(tmp_path):
    """Its title's looked up as it waits: a player in the page would be told the password too."""
    ran = []

    async def run(argv: list[str], **_: Any) -> str:
        ran.append(Path(argv[2]).name == "ytdlp_run.py")
        return '{"title": "Page"}'

    for link in ("https://me:s3cret@files.test/page", "https://files.test/page"):
        assert await YT.find_title(link, YT.validate({}), ctx(tmp_path, url=link), run) == "Page"
    assert ran == [True, False]


@pytest.mark.parametrize(
    ("url", "other", "same"),
    [
        ("https://me:s3cret@h.test/a", "https://h.test/b", True),
        ("https://h.test/a", "https://H.TEST/b", True),
        ("https://h.test/a", "http://h.test/a", False),
        ("https://h.test/a", "https://h.test:8443/a", False),
        ("https://h.test/a", "https://cdn.h.test/a", False),
        ("https://h.test:99999/a", "https://h.test/a", False),
    ],
)
def test_links_on_one_server(url, other, same):
    assert same_server(url, other) is same


@pytest.mark.parametrize(
    ("page", "links", "told"),
    [
        ("https://h.test/g?key=1", [], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://h.test/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://cdn.h.test/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://h.test:8443/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://h.test/1.jpg", "http://h.test/2.jpg"], None),
        ("http://h.test:81/g?key=1", ["http://h.test/1.jpg"], "http://h.test:81/"),
        ("http://h.test/g?key=1", ["https://h.test/1.jpg"], "http://h.test/"),
        # (however it's written: curl takes any case, and what has no scheme for http://)
        ("HTTPS://h.test/g?key=1", ["HTTPS://h.test/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["HTTP://h.test/1.jpg"], None),
        ("https://h.test/g?key=1", ["h.test/1.jpg"], None),
    ],
)
def test_a_site_is_told_a_pages_site_alone(tmp_path, page, links, told):
    """Which page a picture's asked for from (a key in its link, say) no site is told, not the
    page's own, which may send it on to another: curl says the same there. In the clear, to
    http:// from https://, nothing's said, as browsers have it."""
    argv = fetch_args(ctx(tmp_path, url=page), *links)
    assert (sent(argv).get("Referer") if "-K" in argv else None) == told


@pytest.mark.parametrize("tool", [GDL, REG.get("opendir")], ids=lambda tool: tool.id)
def test_nor_is_it_as_sizes_are_looked_up_in_the_clear(tmp_path, tool):
    """Their links are in a file of their own, not on the command line. (An open directory's are
    by http://, say, where its https:// link leads there.)"""
    c, told = ctx(tmp_path, url="https://h.test/od/"), {}
    for scheme in ("https", "http"):
        item = Item("a", "a.bin", url=f"{scheme}://h.test/od/a.bin", idx=0)
        argv, _ = tool.details_command(tool.validate({}), c, [item])
        told[scheme] = sent(argv).get("Referer")
    assert told == {"https": "https://h.test/", "http": None}


@pytest.mark.parametrize(
    ("link", "told"),
    [
        ("https://cdn.test/1.mp4", "https://embed.test/"),
        ("https://embed.test/1.mp4", "https://embed.test/"),
        ("http://cdn.test/1.mp4", None),
    ],
)
def test_nor_is_it_where_a_tool_says_which_page_a_file_is_on(tmp_path, link, told):
    """yt-dlp gives a video's link with its page's whole address (a Referer), for dl-ui's clips."""
    own = {"referer": "https://embed.test/v?key=1", "X-Its-Own": "said"}
    said = sent(fetch_args(ctx(tmp_path, url="https://h.test/g"), link, kind="video", own=own))
    assert (said.get("Referer"), said["X-Its-Own"]) == (told, "said")


def test_mega_links_answers_and_pictures(tmp_path):
    """MEGA's links' keys, its API's commands (which never send the link's key) and answers,
    the pictures it keeps of a file and one in its reply (each: its handle, its length, it,
    encrypted with its file's key)."""
    from Cryptodome.Cipher import AES

    key, folder = os.urandom(32), os.urandom(16)
    assert mega.link(f"https://mega.nz/file/AbCdEfGh#{mega.b64encode(key)}") == mega.Link(
        "file", "AbCdEfGh", key
    )
    shared = f"https://mega.nz/folder/AbCdEfGh#{mega.b64encode(folder)}/file/IjKlMnOp"
    assert mega.link(shared) == mega.Link("folder", "AbCdEfGh", folder)
    command = mega.argv(
        ctx(tmp_path, url=shared), mega.link(shared), mega.listing(mega.link(shared))
    )
    assert command[-1].endswith("&n=AbCdEfGh") and json.loads(flag(command, "--data-binary")) == [
        {"a": "f", "c": 1, "r": 1}
    ]
    assert not any(mega.b64encode(folder) in str(arg) for arg in command)
    assert mega.link("https://mega.nz/file/AbCdEfGh#tooshort") is None
    assert mega.link("https://example.com/file/AbCdEfGh") is None
    assert mega.answer('[{"p": "https://x"}]') == {"p": "https://x"}
    with pytest.raises(mega.Gone):
        mega.answer("[-9]")
    with pytest.raises(OSError, match="-3"):
        mega.answer("-3")  # (try again later)
    with pytest.raises(OSError):
        mega.answer("<html>")
    assert mega.picture("924:0*AAAAAAAAAAA/924:1*BBBBBBBBBBB") == "1*BBBBBBBBBBB"
    assert mega.picture("924:0*AAAAAAAAAAA/9:8*CCCCCCCCCCC") == "0*AAAAAAAAAAA"
    assert mega.picture("9:8*CCCCCCCCCCC") is None and mega.picture("") is None
    aes = mega.file_key(key)[0]
    data = AES.new(aes, AES.MODE_CBC, iv=bytes(16)).encrypt(b"JPEG".ljust(32, b"\0"))
    reply = b"another!" + struct.pack("<I", 16) + bytes(16)
    reply += b"wanted!!" + struct.pack("<I", len(data)) + data
    assert mega.picture_in(reply, b"wanted!!", aes) == b"JPEG".ljust(32, b"\0")
    assert mega.picture_in(reply[:-1], b"wanted!!", aes) is None  # (cut short)
    assert mega.picture_in(reply, b"neither!", aes) is None


def test_a_part_of_a_megas_file_decrypted_from_anywhere():
    """MEGA's files are AES-CTR'd: a part from any byte decrypts, fetched from its block."""
    from Cryptodome.Cipher import AES

    key, nonce, data = os.urandom(16), os.urandom(8), os.urandom(1000)
    encrypted = AES.new(key, AES.MODE_CTR, nonce=nonce, initial_value=0).encrypt(data)
    for start in (0, 5, 16, 333, 999):
        plain = previews._Decrypted((key, nonce), start)
        assert plain.first == start - start % 16
        pieces = [encrypted[at : at + 7] for at in range(plain.first, len(encrypted), 7)]
        assert b"".join(plain(piece) for piece in pieces) == data[start:]


def test_megatools_parsing(tmp_path):
    c = ctx(tmp_path, url=MEGA_FOLDER)
    c.selection = [Item("aaaaaaaa", "a.bin", size=3 << 20), Item("bbbbbbbb", "sub/b.txt", size=3)]
    state = JobState()
    run = ["megatools", "dl", "--list", MEGA_FOLDER]
    assert MEGA.parse_line(_note(run=run), "out", state, c) == f"$ {shlex.join(run)}"
    assert MEGA.parse_line(_note(files=2), "out", state, c) is True
    # The file it's on, which a run before got a third of
    assert MEGA.parse_line(_note(file="aaaaaaaa", path="Trip/a.bin", had=1 << 20), "out", state, c)
    assert state.title == "Trip" and state.stats["downloading"] == ["aaaaaaaa"]
    assert (state.stats["file_bytes"], state.stats["file_size"]) == (1 << 20, 3 << 20)
    line = "a.bin: 50.00% - 1.0\xa0MiB (1048576 bytes) of 2.0\xa0MiB (512.0\xa0KiB/s)"  # (its rest)
    assert MEGA.parse_line(line, "out", state, c) is True
    assert (state.stats["file_bytes"], state.stats["file_size"]) == (2 << 20, 3 << 20)
    assert state.stats["speed"] == 512 << 10 and state.progress == pytest.approx(33.3)
    # It tries again by itself, a while later: the card says so until more comes
    again = "WARNING: chunk download failed (Server returned 509 (over quota)), re-trying after 64"
    assert MEGA.parse_line(again, "out", state, c) is None  # (logged)
    stage = "Over quota; retrying"
    assert state.stats["stage"] == stage and 63 < left(state.stats["until"]) <= 64
    line = "a.bin: 50.00% - 1.0\xa0MiB (1048576 bytes) of 2.0\xa0MiB (0 bytes/s)"
    MEGA.parse_line(line, "out", state, c)
    assert state.stats["stage"] == stage
    MEGA.parse_line("a.bin: 100.00% - done 2.0\xa0MiB (avg. 1.0\xa0MiB/s)", "out", state, c)
    assert (state.stats["stage"], state.stats["file_bytes"]) == ("downloading", 3 << 20)
    again = "WARNING: chunk download failed (CURL error: Partial file), re-trying after 2 seconds"
    MEGA.parse_line(again, "out", state, c)
    assert state.stats["stage"] == "Connection lost; retrying"
    saved = c.download_dir / "mega" / "Trip" / "a.bin"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"x" * 100)
    (c.job_dir / "done.jsonl").write_text('{"key": "aaaaaaaa", "path": "Trip/a.bin"}\n')  # (its)
    assert MEGA.parse_line(_note(done="aaaaaaaa", path="Trip/a.bin"), "out", state, c) == (
        f"[megatools] saved {saved}"
    )
    assert state.files == [str(saved)] and state.stats["files_done"] == 1
    assert state.stats["downloading"] == [] and state.progress == 50
    assert state.stats["bytes_done"] == 100  # (as big as it is)
    # One taken down: noted so (its error follows), and one no longer in the folder
    why = "API call 'g' failed: Server returned error EBLOCKED"
    assert MEGA.parse_line(_note(failed="bbbbbbbb", why=why), "out", state, c) is True
    error = f"ERROR: Download failed for /Trip/sub/b.txt: {why}"
    assert MEGA.parse_line(error, "out", state, c) is None
    assert state.errors[-1] == f"Download failed for /Trip/sub/b.txt: {why} (taken down by MEGA)"
    assert MEGA.parse_line(_note(gone="cccccccc"), "out", state, c) == (
        "[megatools] cccccccc: no longer in the folder"
    )
    assert MEGA.gone_keys(c) == {"bbbbbbbb": "Taken down", "cccccccc": "Removed"}
    assert (state.failed, state.progress) == (2, 100)
    assert MEGA.finish(1, state, c).ok  # only files that are gone failed, and it has others
    # One MEGA can't send just now: failed this time, tried again
    busy = "API call 'g' failed: Server returned error ETEMPUNAVAIL"
    assert MEGA.parse_line(_note(failed="eeeeeeee", why=busy), "out", state, c) is True
    assert MEGA.failed_keys(c) == {"eeeeeeee": (1, f"{busy} (MEGA can't send it just now)")}
    assert MEGA.finish(1, state, c).ok  # (the job has others: done, but that one)
    # One there already: skipped
    assert MEGA.parse_line(_note(present="dddddddd", path="Trip/d.txt"), "out", state, c)
    assert state.stats["files_skipped"] == 1 and state.files[-1] == str(saved.with_name("d.txt"))
    assert MEGA.parse_line("WARNING: Nothing was selected", "out", state, c) is True


def test_megatools_lists_and_finds_its_files(tmp_path):
    """A folder's files, named from the folder they share, with their sizes (about, but of
    those downloaded); those that are in the downloads folder already are downloaded, but
    for files of the same name as another: megatools numbers them (by age, not listed)."""
    c = ctx(tmp_path, url=MEGA_FOLDER)
    listed = [
        {"key": "aaaaaaaa", "path": "Trip/photos/1.jpg", "size": 49971, "local": True},
        {"key": "bbbbbbbb", "path": "Trip/photos/2.jpg", "size": 60006, "local": True},
        {"key": "cccccccc", "path": "Trip/dup.txt", "size": 4, "local": False},
        {"key": "dddddddd", "path": "Trip/dup.txt", "size": 3, "local": False},
    ]
    seen = []

    async def run(argv: list[str], lines=None) -> str:
        seen.append(argv)
        return "".join(f"{json.dumps(info)}\n" for info in listed)

    folder = c.download_dir / "mega" / "Trip"
    (folder / "photos").mkdir(parents=True)
    (folder / "photos" / "2.jpg").write_bytes(b"x" * 60000)
    (folder / "dup.txt").write_bytes(b"one")
    options = validate_options(MEGA.options, {})
    items = asyncio.run(MEGA.list_items(MEGA_FOLDER, options, c, run))
    assert [(i.key, i.name, i.size, i.done) for i in items] == [
        ("aaaaaaaa", "photos/1.jpg", 49971, False),
        ("bbbbbbbb", "photos/2.jpg", 60000, True),
        ("cccccccc", "dup.txt", 4, False),
        ("dddddddd", "dup.txt", 3, False),
    ]
    spec = {"mode": "list", "link": MEGA_FOLDER, "path": str(c.job_dir)}
    assert json.loads(Path(seen[0][3]).read_text()) == spec
    assert MEGA.listing_title(items, c) == "Trip"
    assert MEGA.paths(c, items) == {"bbbbbbbb": str(folder / "photos" / "2.jpg")}
    # Its record of the files it saved: where they are, as big as they are
    (c.job_dir / "done.jsonl").write_text('{"key": "dddddddd", "path": "Trip/dup (1).txt"}\n')
    (folder / "dup (1).txt").write_bytes(b"two")
    assert MEGA.done_keys(c) == {"dddddddd"}
    assert MEGA.paths(c, items)["dddddddd"] == str(folder / "dup (1).txt")
    found = MEGA.downloaded_items(c)
    assert [(i.key, i.name, i.size, i.done) for i in found] == [
        ("dddddddd", "dup (1).txt", 3, True)
    ]
    assert MEGA.listing_title(found, c) == "Trip"
    (folder / "dup (1).txt").unlink()  # (deleted since)
    assert MEGA.downloaded_items(c) is None and "dddddddd" not in MEGA.paths(c, items)

    # No title looked up apart: that would ask MEGA what its listing does, which names it
    assert not MEGA.quick_title and YT.quick_title and GDL.quick_title


# --- the database ------------------------------------------------------------------------------


async def test_a_transaction_is_all_or_nothing_and_nothing_else_gets_in(tmp_path):
    """Other tasks' statements wait till it ends (else theirs would be undone with it); undone
    by an error, or by its task being cancelled, and the next one starts as it should."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    await db.execute("CREATE TABLE t (n INTEGER)")
    seen = []

    async def other() -> None:
        seen.append((await db.fetchone("SELECT count(*) FROM t"))[0])
        await db.execute("INSERT INTO t VALUES (100)")

    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.execute("INSERT INTO t VALUES (1)")
            waiting = asyncio.create_task(other())
            await asyncio.sleep(0.05)
            async with db.transaction():  # (the task's own: part of it)
                await db.executemany("INSERT INTO t VALUES (?)", [(2,), (3,)])
            assert not seen
            raise RuntimeError
    await waiting
    assert seen == [0]  # (it read after, nothing of it there)

    async def cancelled() -> None:
        async with db.transaction():
            await db.execute("INSERT INTO t VALUES (4)")
            await asyncio.sleep(10)

    task = asyncio.create_task(cancelled())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with db.transaction():
        await db.execute("INSERT INTO t VALUES (5)")
    assert [row[0] for row in await db.fetchall("SELECT n FROM t ORDER BY n")] == [5, 100]
    await db.close()


async def test_a_job_saved_keeps_its_files_listed_meanwhile(tmp_path):
    """A copy of a job read as its files were being listed, saved once they were (paused, say),
    doesn't undo their listing, nor options or a next tool set meanwhile; those that copy
    changed itself are saved."""
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    try:  # (closed however it ends: else its thread keeps the tests from ending)
        store = Store(db)
        job = Job("j", "https://a.b/g", "auto", "dummy", listing={"state": "listing"})
        await store.add_job(job)
        copy = await store.get_job("j")
        await store.set_listing("j", {"state": "ready", "total": 3})
        copy.status = "paused"
        await store.save_job(copy)
        saved = await store.get_job("j")
        assert (saved.status, saved.listing) == ("paused", {"state": "ready", "total": 3})
        copy.listing = {"state": "error", "error": "Gone"}
        await store.save_job(copy)
        assert (await store.get_job("j")).listing == {"state": "error", "error": "Gone"}
        copy.title = "Saved again"
        await store.set_listing("j", None)
        await store.save_job(copy)  # (its listing as it last saved it: the one since stays)
        saved = await store.get_job("j")
        assert (saved.title, saved.listing) == ("Saved again", None)
        # Its options too, and its next tool; each as a value (a listing patched by SQLite
        # reads back without spaces: the same one)
        await store.set_listing("j", {"state": "ready", "total": 3})
        await store.patch_listing("j", {"looked_up": True})
        copy = await store.get_job("j")
        await store.set_options("j", {"embed_metadata": False})
        await store.set_fallback("j", {"tool": "curl"})
        await store.set_listing("j", {"state": "ready", "total": 4})
        copy.status = "queued"
        await store.save_job(copy)
        saved = await store.get_job("j")
        assert (saved.status, saved.options, saved.fallback) == (
            "queued",
            {"embed_metadata": False},
            {"tool": "curl"},
        )
        assert saved.listing == {"state": "ready", "total": 4}
        copy.options = {"embed_metadata": True}  # (changed by the copy: saved)
        await store.save_job(copy)
        saved = await store.get_job("j")
        assert (saved.options, saved.fallback) == ({"embed_metadata": True}, {"tool": "curl"})
    finally:
        await db.close()


async def test_a_listing_bigger_than_sqlites_variables_limit(tmp_path):
    """Its files chosen, marked downloaded, failed or not, and looked for, each in one
    statement: a list of them is one variable (one each, past SQLite's limit, failed); saved
    in one transaction, not a commit each."""
    import sqlite3

    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    # Past its connection's limit, made the usual build's (32,766): a build of 250,000 (CI's
    # Python) had as many items take 30 s on a busy runner. (aiosqlite's own connection, on
    # its own thread)
    was = await db.conn._execute(
        db.conn._conn.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32766
    )
    n = min(was, 32766) + 1
    store = Store(db)
    await store.add_job(Job("j", "https://a.b/g", "gallerydl", "gallery-dl"))
    items = [Item(f"site/{i}", f"{i}.jpg") for i in range(n)]
    began = time.monotonic()
    await store.save_items("j", items)
    assert time.monotonic() - began < 30
    keys = {item.key for item in items}
    await store.choose_items("j", set(range(n)), last=n - 1, rest=True)
    assert len(await store.not_done("j", keys)) == n
    await store.mark_failed("j", dict.fromkeys(keys, "429"))
    await store.mark_failed("j", {"site/0": "429"})  # (the others' cleared)
    assert [item.key for item in await store.list_items("j") if item.failed] == ["site/0"]
    assert len(await store.mark_done("j", keys, moved=["site/1"])) == n
    await store.mark_deleted("j", list(range(n)))
    assert not [item for item in await store.list_items("j") if item.done or item.selected]
    assert time.monotonic() - began < 30  # (each found by its key at once: minutes, else)
    await db.close()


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


def test_curls_errors_never_say_a_proxys_password():
    """Kept in logs and shown: a proxy's address in one, its password masked."""
    said = b"curl: (97) Can't complete SOCKS5 connection to socks5h://u:p4ss@10.0.0.2:1080\n"
    assert "p4ss" not in str(previews._why(97, said))
    assert "socks5h://u:" in str(previews._why(97, said))


def test_ytdlp_titles_from_names_with_ids_cut_to_40_bytes():
    """Its file names cut a video's id to 40 bytes, not characters: the title is what's before
    it, however many bytes its characters are."""
    assert ytdlp._title_of("あ" * 20, f"/d/YouTube/U/My Video [{'あ' * 13}].mp4") == "My Video"
    assert ytdlp._title_of("abc", "/d/YouTube/U/T [abc].mp4") == "T"


def test_closing_reaches_every_subscriber_however_far_behind():
    """A stream that fell behind still gets CLOSED (it was told to reload instead, and waited
    on, the server with it, till its timeout); nothing comes after it."""
    from dlui.events import CLOSED, EventBus

    bus = EventBus(queue_size=2)
    events = bus.subscribe()
    for n in range(3):
        bus.publish("job", n)
    assert [events.get_nowait() for _ in range(events.qsize())] == [("resync", {})]
    bus.publish("job", 4)
    bus.publish("job", 5)  # (full again)
    bus.close()
    bus.publish("job", 6)
    assert [events.get_nowait() for _ in range(events.qsize())] == [(CLOSED, {})]


def test_curls_clips_are_its_downloaded_files_alone():
    """Cut from its file: one not downloaded (in the trash, say) has none, rather than none
    for good (its clips taken for none, they stayed none once it was back)."""
    video = Item("https://a.b/v.mp4", "v.mp4")
    assert not CURL.previews(video) and CURL.previews(replace(video, done=True))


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
            Settings(download_dir=downloads, config_dir=config),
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


async def test_title_never_reverts_to_none_on_stale_save_or_active_update(tmp_path):
    """A stale Job(title=None) saved concurrently (e.g. on pause) never wipes a title set in
    DB, and _set_title keeps an active job and its JobState in sync."""
    from dlui.config import Settings
    from dlui.db import Database
    from dlui.downloaders import Registry
    from dlui.events import EventBus
    from dlui.queue import JobManager
    from dlui.queue.runs import Run
    from dlui.store import Job, Store

    downloads = tmp_path / "downloads"
    config = tmp_path / "config"
    downloads.mkdir()
    config.mkdir()
    db = Database(config / "dlui.db")
    await db.connect()
    try:
        store = Store(db)
        bus = EventBus()
        mgr = JobManager(
            Settings(download_dir=downloads, config_dir=config),
            store,
            Registry([]),
            bus,
        )
        job = Job(id="j1", url="https://y/p", requested_tool="ytdlp", tool="ytdlp")
        await store.add_job(job)

        # Simulate a running job whose active copy started with title=None while listing sets title
        active_job = await store.get_job("j1")
        assert active_job is not None and active_job.title is None
        mgr.active["j1"] = Run(mgr, active_job)
        await mgr.set_title("j1", "My Playlist")
        assert mgr.active["j1"].job.title == "My Playlist"
        assert mgr.active["j1"].state.title == "My Playlist"

        # A stale copy with title=None saved afterwards must preserve the DB title
        stale = Job(id="j1", url="https://y/p", requested_tool="ytdlp", tool="ytdlp", title=None)
        await mgr.save(stale)
        assert stale.title == "My Playlist"
        assert (await store.get_job("j1")).title == "My Playlist"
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
            Settings(download_dir=downloads, config_dir=config),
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


def test_error_and_item_failure_redaction(tmp_path):
    """Proxy credentials in tool errors and per-file failure records are always redacted."""
    from dlui.downloaders.base import Downloader, JobState, RunContext

    class _Dummy(Downloader):
        id = "dummy"
        name = "Dummy"

    tool = _Dummy()
    ctx = RunContext(
        url="https://example.com",
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "cfg",
        job_dir=tmp_path / "job",
        proxy=None,
    )
    ctx.job_dir.mkdir()
    state = JobState()
    raw = "ProxyError: http://alice:supersecret@10.0.0.5:8080 refused connection"
    state.add_error(raw)
    assert "supersecret" not in state.errors[-1]
    assert "alice:••••@10.0.0.5:8080" in state.errors[-1]

    tool.note_gone(state, ctx, "k1", f"404 via {raw}")
    assert "supersecret" not in state.gone["k1"]
    assert "supersecret" not in tool.gone_keys(ctx)["k1"]

    tool.note_failed(state, ctx, "k2", f"502 via {raw}")
    assert "supersecret" not in state.failed_files["k2"]
    assert "supersecret" not in tool.failed_keys(ctx)["k2"][1]

    state.errors = [raw]  # even if appended directly, finish() redacts
    outcome = tool.finish(1, state, ctx)
    assert outcome.error and "supersecret" not in outcome.error


def test_gallerydl_pins_embedded_ytdl_proxy_and_cachedir(tmp_path):
    """gallery-dl pins embedded yt-dlp proxy (even in Direct) and profile cachedir."""
    gdl = default_registry().get("gallerydl")
    opts = validate_options(gdl.options, {})
    cache = tmp_path / "cache" / "p1"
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
        data = json.loads(secret.text)
        raw = data["downloader"]["ytdl"]["raw-options"]
        assert raw["proxy"] == expected
        assert raw["geo_verification_proxy"] == expected
        assert f"downloader.ytdl.raw-options.cachedir={cache / 'yt-dlp'}" in argv


def test_tools_environment_isolates_xdg_cache_home(tmp_path):
    """The tools' environment has each profile's own XDG_CACHE_HOME: none share /config/cache."""
    settings = Settings(download_dir=tmp_path / "dl", config_dir=tmp_path / "cfg")
    mgr = JobManager(settings, store=None, registry=default_registry(), bus=None)  # type: ignore[arg-type]
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    cache = tmp_path / "cfg" / "cache" / "profiles" / "p1"
    ctx = RunContext(
        url="https://example.com",
        download_dir=settings.download_dir,
        config_dir=settings.config_dir,
        job_dir=job_dir,
        proxy=None,
        cache_dir=cache,
    )
    env = mgr.commands.env(ctx)
    assert env["XDG_CACHE_HOME"] == str(cache)
    assert env["DENO_DIR"] == str(cache / "deno")


@pytest.mark.asyncio
async def test_mega_preview_curl_strips_cookies_and_job_referer(tmp_path, monkeypatch):
    """MEGA media fetches (media.ctr set) must not pass ctx.cookies or job URL to curl."""
    captured: dict = {}

    async def fake_spawn(argv, jail, **kwargs):
        captured["argv"] = argv
        captured["jail"] = jail
        return object()

    monkeypatch.setattr(sandbox, "spawn", fake_spawn)
    cache = tmp_path / "cache"
    cache.mkdir()
    cookies = cache / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    ctx = RunContext(
        url="https://mega.nz/file/abc#secretkey",
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "cfg",
        job_dir=tmp_path / "job",
        proxy=None,
        cookies=cookies,
        cache_dir=cache,
    )
    media = Media(
        url="https://gfs.mega.co.nz/dl/xyz",
        headers={"User-Agent": "TestUA", "Referer": "https://mega.nz/"},
        size=1024,
        ctr=(b"\x00" * 16, b"\x00" * 8),
    )
    await previews._curl(media, ctx, url=f"{media.url}/0-15")
    assert "--cookie" not in captured["argv"]
    assert captured["jail"].read == ()
    assert sent(captured["argv"]) == media.headers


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
        settings = Settings(download_dir=downloads, config_dir=config)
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
            proxy=old,
        )
        with pytest.raises(OSError, match="2099-01-01T00:00:00"):
            await mgr.pictures._video_frame(
                job, mega_tool, ctx, Item("k1", "v.mp4"), downloads / "x.webp"
            )
    finally:
        await db.close()


@contextlib.asynccontextmanager
async def _manager(tmp_path: Path) -> Any:
    """A job manager on a database of its own, its dispatcher not started."""
    from dlui.events import EventBus

    (tmp_path / "downloads").mkdir()
    (tmp_path / "config").mkdir()
    db = Database(tmp_path / "config" / "dlui.db")
    await db.connect()
    try:
        settings = Settings(
            download_dir=tmp_path / "downloads", config_dir=tmp_path / "config", min_free_gb=0
        )
        yield JobManager(settings, Store(db), default_registry(), EventBus())
    finally:
        await db.close()


async def test_a_job_whose_run_isnt_over_isnt_claimed_again(tmp_path):
    """A job runs once at a time: not claimed again till its run is over, though the database
    says it waits (its run saved how it ended, just before; or a copy of it saved as it waited,
    after it was claimed)."""
    async with _manager(tmp_path) as mgr:
        await mgr.store.add_job(Job("j1", "https://example.com/a.bin", "curl", "curl"))
        job = await mgr.dispatcher._claim()
        assert job and job.id == "j1"
        mgr.active["j1"] = Run(mgr, job)
        await mgr.store.save_job(replace(job, status=QUEUED))
        assert await mgr.dispatcher._claim() is None
        del mgr.active["j1"]  # (its run's over)
        assert (again := await mgr.dispatcher._claim()) and again.id == "j1"


async def test_a_job_that_comes_as_the_queue_goes_to_wait(tmp_path, monkeypatch):
    """A job added just as the queue finds none to start: it's started all the same, not only
    once something else wakes the queue."""
    async with _manager(tmp_path) as mgr:
        claim = mgr.store.claim_next

        async def claiming(*args: Any) -> Job | None:
            found = await claim(*args)
            if not found:  # (none: one comes, and wakes the queue, before it's told so)
                await mgr.store.add_job(Job("j1", "https://example.com/a.bin", "curl", "curl"))
                mgr.dispatcher.wake()
            return found

        monkeypatch.setattr(mgr.store, "claim_next", claiming)
        job = await asyncio.wait_for(mgr.dispatcher._next_job(), 5)
        assert job and job.id == "j1"


async def test_a_job_claimed_as_dl_ui_stops_waits_on(tmp_path, monkeypatch):
    """A job claimed just as dl-ui stops isn't started then: it's in line still, for when dl-ui is
    back."""
    async with _manager(tmp_path) as mgr:
        await mgr.store.add_job(Job("j1", "https://example.com/a.bin", "curl", "curl"))
        claim = mgr.store.claim_next

        async def claiming(*args: Any) -> Job | None:
            found = await claim(*args)
            mgr.stopping = True
            return found

        monkeypatch.setattr(mgr.store, "claim_next", claiming)
        await asyncio.wait_for(mgr.dispatcher._dispatch(), 5)
        assert not mgr.active and (await mgr.store.get_job("j1")).status == "queued"


async def test_whats_asked_of_a_job_whose_run_ends_as_its_turn_comes(tmp_path):
    """What's asked of a running job waits its turn (another's being claimed): the run's end,
    begun meanwhile, is waited for too, and it's done to the job as that left it, not to the run,
    where it would be lost."""
    async with _manager(tmp_path) as mgr:
        done = Job("j1", "https://example.com/a.bin", "curl", "curl", status="running")
        await mgr.store.add_job(done)
        run = mgr.active["j1"] = Run(mgr, done)
        async with mgr.claiming:  # (another job's being claimed)
            pausing = asyncio.create_task(mgr.pause_job("j1", quiet=True))
            await asyncio.sleep(0.05)
            run.finishing = True
        await asyncio.sleep(0.05)
        assert not run.paused and not pausing.done()
        done.status = "completed"
        await mgr.store.save_job(done)
        del mgr.active["j1"]
        run.settled.set()
        assert (await pausing).status == "paused"  # (re-opened, as a finished one is)


async def test_a_listing_changed_as_a_run_reads_it_stays_so(tmp_path, monkeypatch):
    """A run takes its job's listing as it's saved now, listed as it was claimed: changed again as
    that's read (its sizes all found, say), the change stays."""
    async with _manager(tmp_path) as mgr:
        listing = {"state": "ready", "total": 1, "selected": 1}
        url = "https://example.com/g"
        await mgr.store.add_job(Job("j1", url, "gallerydl", "gallerydl", listing=listing))
        await mgr.store.save_items("j1", [Item("a", "a.jpg")])
        job = await mgr.store.get_job("j1")
        run = mgr.active["j1"] = Run(mgr, job)
        run.tool = mgr.registry.get("gallerydl")
        read = mgr.store.get_job

        async def changing(job_id: str) -> Job | None:
            found = await read(job_id)
            if "looked_up" not in job.listing:
                await mgr.listings._patch(job_id, {"looked_up": True})
            return found

        monkeypatch.setattr(mgr.store, "get_job", changing)
        assert await run._listed_first() is None
        assert job.listing == {**listing, "looked_up": True}


@pytest.mark.parametrize("meanwhile", ["claimed", "paused", "taken over"])
async def test_a_link_taken_over_as_its_job_changes(tmp_path, monkeypatch, meanwhile):
    """Another tool takes a waiting job's link over (``Hunches.fall_back``) as the job changes
    otherwise: claimed (its run's copy is what's taken over: it runs again, with that), or paused
    (it stays so): the copy of it read as it waited, older then, isn't what's saved. Taken over by
    another tool meanwhile, it stays so."""
    async with _manager(tmp_path) as mgr:
        url = "ftp://127.0.0.1/pub/sub"
        fallback = {"tool": "opendir", "options": {}}
        await mgr.store.add_job(Job("j1", url, "auto", "curl", fallback=fallback))
        check, runs = mgr.check_unfinished, []

        async def dispatched() -> None:  # (as the dispatcher does: claimed, then started)
            if job := await mgr.dispatcher._claim():
                mgr.active[job.id] = Run(mgr, job)
                runs.append(job)

        async def changed(job: Job) -> None:  # (as it's taken over, once it's read)
            await check(job)
            if meanwhile == "paused":
                await mgr.pause_job("j1", quiet=True)
            elif meanwhile == "taken over":  # (by yt-dlp, say)
                await mgr.store.take_over(
                    await mgr.store.get_job("j1"), "ytdlp", {}, None, None, None
                )
            else:
                runs.append(asyncio.create_task(dispatched()))
                await asyncio.sleep(0)  # (its claim under way)

        monkeypatch.setattr(mgr, "check_unfinished", changed)
        other = await mgr.hunches.fall_back("j1", mgr.registry.get("curl"), "A folder", "folder")
        saved = await mgr.store.get_job("j1")
        if meanwhile == "taken over":
            assert (other, saved.tool) == (None, "ytdlp")
            return
        assert other and other.id == "opendir"
        status = PAUSED if meanwhile == "paused" else RUNNING
        assert (saved.status, saved.tool) == (status, "opendir")
        if meanwhile == "claimed":
            await runs[0]
            assert runs[1].tool == "opendir"  # (its run's)


DUE = {"retry_at": "2000-01-01T00:00:00+00:00"}  # (a retry due: of all of it, or of its files)
FILES_DUE = {"stats": {RETRY_FILES: True}, "listing": {"state": "ready"}, **DUE}
# What's asked of a job (of files a and b; b failed, if it did) as it's claimed: the job's fields;
# the ask; the job as saved if that's done first and it waits no more then (else: claimed, it
# runs); and what its run has of it, asked once it runs (None: turned down then)
ASKED = {
    "pause": ({}, lambda m: m.pause_job("j1", quiet=True), "paused", lambda run: run.paused),
    "cancel": ({}, lambda m: m.cancel("j1"), "cancelled", lambda run: run.cancelled),
    "remove": ({}, lambda m: m.remove("j1"), None, None),
    "start next": (DUE, lambda m: m.start_next("j1"), "running", None),
    "resume": (
        {"stats": {GRAB: [0]}},
        lambda m: m.resume_job("j1"),
        "running",
        lambda run: run.first == {0} and run.grab is None,
    ),
    "download now": (
        {"stats": {FIRST: [0]}},
        lambda m: m.choosing.download_now("j1", [1]),
        "running",
        lambda run: run.first == {0, 1},
    ),
    "choose": (FILES_DUE, lambda m: m.choosing.select("j1", {0, 1}), "running", lambda run: True),
    "unchoose": (
        FILES_DUE,
        lambda m: m.choosing.unchoose("j1", [1]),
        "completed",
        lambda run: True,
    ),
    "choose again": (
        {"stats": {"cursor": "x"}},
        lambda m: m.choosing.rechoose("j1", [1]),
        "running",
        lambda run: "cursor" not in run.state.stats,
    ),
    "retry": (FILES_DUE, lambda m: m.retry("j1"), "running", None),
    "options": (
        {},
        lambda m: m.set_options("j1", {"rate_limit": "1M"}),
        "running",
        lambda run: run.job.options["rate_limit"] == "1M",
    ),
    "hide": ({}, lambda m: m.set_hidden("j1", True), "running", lambda run: run.job.hidden),
    "refresh": ({}, lambda m: m.set_refresh("j1", 6), "running", lambda run: run.job.refresh_hours),
}


@pytest.mark.parametrize("asked", ASKED)
@pytest.mark.parametrize("claimed", ["as it's done", "just before"])
async def test_whats_asked_of_a_job_as_its_claimed(tmp_path, monkeypatch, claimed, asked):
    """What's asked of a waiting job just as it's claimed (to be paused, resumed, chosen from,
    retried, its options changed...) is done before its claim, or after it, to its run; never in
    between, saved over its run (it's running: the database says so) or lost."""
    fields, ask, ends, on_run = ASKED[asked]
    async with _manager(tmp_path) as mgr:
        job = Job("j1", "https://example.com/g", "gallerydl", "gallerydl", **fields)
        await mgr.store.add_job(job)
        failed = "503" if job.stats.get(RETRY_FILES) else None
        files = [Item("a", "a.jpg", done=bool(failed)), Item("b", "b.jpg", failed=failed)]
        await mgr.store.save_items("j1", files)

        async def idle(run: Run) -> None:  # (its run, as long as the test is)
            await asyncio.Event().wait()

        looked, due = asyncio.Event(), mgr.store.next_retry

        async def looking(*args: Any) -> str | None:  # (none to start: the dispatcher waits)
            looked.set()
            return await due(*args)

        dispatching: list[asyncio.Task] = []

        def claiming(then: Any) -> Any:  # (as it's read, to be changed: claimed then)
            async def meanwhile(*args: Any) -> Any:
                read = await then(*args)
                if not dispatching:
                    dispatching.append(asyncio.create_task(mgr.dispatcher._dispatch()))
                    await asyncio.sleep(0)  # (its claim under way)
                return read

            return meanwhile

        monkeypatch.setattr(Run, "run", idle)
        monkeypatch.setattr(mgr.titles, "start", lambda job: None)  # (not looked up here)
        monkeypatch.setattr(mgr.store, "next_retry", looking)
        if claimed == "just before":
            dispatching.append(asyncio.create_task(mgr.dispatcher._dispatch()))
            await asyncio.sleep(0)  # (its claim under way)
        else:
            monkeypatch.setattr(mgr.store, "get_job", claiming(mgr.store.get_job))
        try:
            await ask(mgr)
            refused = False
        except JobError:
            refused = True
        looked.clear()
        mgr.dispatcher.wake()
        await asyncio.wait_for(looked.wait(), 5)  # (it has looked since)
        run, saved = mgr.active.get("j1"), await mgr.store.get_job("j1")
        try:
            if run or ends == "running":
                assert run and saved.status == "running"
            else:
                assert (saved and saved.status) == ends
            if claimed == "just before":
                assert refused == (on_run is None) and (refused or on_run(run))
            else:
                assert not refused and (not run or on_run is None or on_run(run))
        finally:
            tasks = [*dispatching, *mgr.dispatcher._running]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_stopped_stages_end_leaves_the_next_ones_be(tmp_path, monkeypatch):
    """A job's lookup of sizes, or its fetch of pictures ahead of time, stopped, and begun again
    before the first one has ended (its tool's process to end, say): that one's end leaves the
    other under way, with what it has left."""
    async with _manager(tmp_path) as mgr:
        await mgr.store.add_job(Job("j1", "https://example.com/a", "curl", "curl", status="paused"))
        await mgr.store.save_items(
            "j1", [Item("a.bin", "a.bin", thumb="https://example.com/a.jpg")]
        )
        started, ends = asyncio.Event(), asyncio.Event()

        @contextlib.asynccontextmanager
        async def turn(*_: Any, **__: Any) -> Any:  # (one never had)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await ends.wait()  # (a while to stop)
                raise
            yield

        monkeypatch.setattr(mgr.lookup_turns, "of", lambda profile: turn)
        curl = mgr.registry.get("curl")
        for kind, doing, begin in [
            (SIZES, mgr.listings._looking_up, lambda: mgr.listings._look_up("j1", curl, lambda: 0)),
            (PICTURES, mgr.pictures.prefetching, lambda: mgr.pictures.ahead("j1", curl)),
        ]:
            first = asyncio.create_task(mgr.tasks.stage("j1", kind, begin()))
            await started.wait()
            first.cancel()  # (as the job's background work is stopped: _stop_listing)
            started.clear()
            again = asyncio.create_task(mgr.tasks.stage("j1", kind, begin()))
            await started.wait()
            ends.set()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            assert "j1" in doing and mgr.tasks.waiting["j1", kind]() == 1
            again.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await again
            assert "j1" not in doing and ("j1", kind) not in mgr.tasks.waiting
            started.clear()
            ends.clear()


@pytest.mark.parametrize(
    "named, name", [("a.zip", "a.zip"), ("g/a.zip", "a.zip"), ("AC/", "x"), ("..", "x"), ("", "x")]
)
def test_a_file_being_downloaded_is_to_have_a_files_name(named, name):
    """What it's named may be a title: its last part, if that can be one, else its own for now."""
    assert _name(named, "x") == name
