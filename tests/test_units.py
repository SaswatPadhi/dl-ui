"""Unit tests: options, proxy URLs, command lines, output parsers, Auto mode."""

from __future__ import annotations

from pathlib import Path

import pytest

from dlui.downloaders import RunContext, default_registry
from dlui.downloaders.base import JobState
from dlui.options import OptionError, OptionSpec, validate_options
from dlui.proxies import (
    ProxyError,
    ProxyProfile,
    mask_url,
    merge_masked,
    normalize_proxy_url,
    redact,
    scrubbed_env,
)

REG = default_registry()
YT, GDL, CURL = REG.get("ytdlp"), REG.get("gallerydl"), REG.get("curl")
SOCKS = ProxyProfile("home", "Home", "socks5h://user:p%40ss@host.docker.internal:1080")
HTTP = ProxyProfile("corp", "Corp", "http://proxy.lan:3128")


def ctx(tmp_path: Path, proxy=None, url="https://example.com/x", cookies=None) -> RunContext:
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    return RunContext(
        url=url,
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "cfg",
        job_dir=job_dir,
        proxy=proxy,
        cookies=cookies,
    )


def flag(argv: list[str], name: str) -> str | None:
    """Value following the last occurrence of ``name`` in argv."""
    idx = [i for i, a in enumerate(argv) if a == name]
    return argv[idx[-1] + 1] if idx else None


# --- options ----------------------------------------------------------------


def test_options_fill_defaults_and_coerce():
    specs = (
        OptionSpec("a", "A", "bool", default=False),
        OptionSpec("b", "B", "select", default="x", choices=(("x", "X"), ("y", "Y"))),
        OptionSpec("c", "C", "int", default=1, min=1, max=5),
        OptionSpec("d", "D", "text", default="", pattern=r"\d+"),
    )
    assert validate_options(specs, None) == {"a": False, "b": "x", "c": 1, "d": ""}
    assert validate_options(specs, {"a": "true", "c": "3", "d": " 42 "}) == {
        "a": True,
        "b": "x",
        "c": 3,
        "d": "42",
    }
    for bad in ({"zzz": 1}, {"b": "q"}, {"c": 9}, {"d": "abc"}, {"d": "1\n2"}, {"a": "maybe"}):
        with pytest.raises(OptionError):
            validate_options(specs, bad)


def test_every_plugin_default_validates():
    for downloader in REG.all():
        validate_options(downloader.options, {})


# --- proxy URLs --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("socks5h://Host.Docker.Internal:1080", "socks5h://host.docker.internal:1080"),
        ("SOCKS5://10.0.0.2:9050/", "socks5://10.0.0.2:9050"),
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


def test_masking_and_redaction():
    url = "socks5h://user:secret@h:1080"
    assert mask_url(url) == "socks5h://user:••••@h:1080"
    assert merge_masked("socks5h://user:••••@h:1081", url) == "socks5h://user:secret@h:1081"
    assert merge_masked("socks5h://h:1080", url) == "socks5h://h:1080"
    line = "$ yt-dlp --proxy socks5h://user:secret@h:1080 -- 'https://a/b'"
    assert "secret" not in redact(line)
    assert ProxyProfile("x", "X", url).public()["url"] == "socks5h://user:••••@h:1080"


def test_scrubbed_env_drops_proxy_variables():
    env = scrubbed_env({"HTTPS_PROXY": "x", "all_proxy": "y", "No_Proxy": "z", "PATH": "/bin"})
    assert env["PATH"] == "/bin"
    assert not {"HTTPS_PROXY", "all_proxy", "No_Proxy"} & set(env)


# --- command lines --------------------------------------------------------------------------


def test_ytdlp_command_defaults(tmp_path):
    url = "https://www.youtube.com/watch?v=abc"
    argv = YT.build_command(url, validate_options(YT.options, {}), ctx(tmp_path))
    assert argv[1] == "--ignore-config"
    assert "--no-playlist" in argv
    assert flag(argv, "-S") == "res:1080,ext:mp4:m4a"
    assert flag(argv, "--merge-output-format") == "mp4"
    assert flag(argv, "--proxy") == ""  # Direct is explicit
    assert flag(argv, "-o").startswith("youtube/")
    assert argv[-2:] == ["--", url]


def test_ytdlp_command_audio_and_socks(tmp_path):
    opts = validate_options(YT.options, {"quality": "audio", "audio_format": "mp3"})
    argv = YT.build_command("https://vimeo.com/1", opts, ctx(tmp_path, SOCKS))
    assert flag(argv, "--audio-format") == "mp3"
    assert "-x" in argv
    assert flag(argv, "--proxy") == SOCKS.url
    assert flag(argv, "--downloader") == "dash,m3u8:native"


def test_ytdlp_http_proxy_keeps_ffmpeg(tmp_path):
    argv = YT.build_command(
        "https://vimeo.com/1", validate_options(YT.options, {}), ctx(tmp_path, HTTP)
    )
    assert flag(argv, "--proxy") == HTTP.url
    assert "--downloader" not in argv


def test_ytdlp_user_config(tmp_path):
    c = ctx(tmp_path)
    (c.config_dir / "yt-dlp").mkdir(parents=True)
    (c.config_dir / "yt-dlp" / "config").write_text("--no-mtime\n")
    argv = YT.build_command("https://x.y/v", validate_options(YT.options, {}), c)
    assert flag(argv, "--config-locations") == str(c.config_dir / "yt-dlp" / "config")


def test_gallerydl_command(tmp_path):
    opts = validate_options(GDL.options, {"range": "1-5", "images_only": True})
    argv = GDL.build_command("https://x.com/u", opts, ctx(tmp_path))
    assert argv[1] == "--config-ignore"
    assert flag(argv, "-d") == str(tmp_path / "dl")
    assert flag(argv, "--range") == "1-5"
    assert "--filter" in argv
    assert flag(argv, "-o") == "proxy=null"  # Direct overrides config files
    argv = GDL.build_command("https://x.com/u", opts, ctx(tmp_path, SOCKS))
    assert flag(argv, "--proxy") == SOCKS.url


def test_curl_command_names_and_resume(tmp_path):
    opts = validate_options(CURL.options, {})
    argv = CURL.build_command("https://ex.com/a/file.zip", opts, ctx(tmp_path))
    assert argv[1] == "-q"
    assert flag(argv, "-o") == "file.zip"
    assert flag(argv, "-C") == "-"
    assert flag(argv, "--output-dir") == str(tmp_path / "dl" / "ex.com")
    assert flag(argv, "--noproxy") == "*"
    assert flag(argv, "--proto") == "=http,https"
    # no file-like name: let the server name it (no resume possible)
    argv = CURL.build_command("https://ex.com/download?id=3", opts, ctx(tmp_path, SOCKS))
    assert "-J" in argv
    assert "-C" not in argv
    assert flag(argv, "--proxy") == SOCKS.url


def test_option_validation_blocks_path_tricks():
    for bad in ("../x", "a/b", "..", "."):
        with pytest.raises(OptionError):
            validate_options(CURL.options, {"filename": bad})


# --- output parsers ----------------------------------------------------------------------------


def test_ytdlp_progress_parsing(tmp_path):
    c, state = ctx(tmp_path), JobState()
    line = (
        '[dlui] {"status": "downloading", "downloaded_bytes": 1000, "total_bytes": 4000, '
        '"speed": 512.5, "eta": 6} {"id": "a", "title": "My video"}'
    )
    assert YT.parse_line(line, "out", state, c) is True
    assert state.progress == 25.0
    assert state.title == "My video"
    assert state.stats["speed"] == 512
    # playlist: item 2 of 4, half done -> 37.5%
    line = (
        '[dlui] {"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100} '
        '{"title": "t", "playlist_index": 2, "n_entries": 4}'
    )
    YT.parse_line(line, "out", state, c)
    assert state.progress == 37.5
    assert (state.stats["item"], state.stats["items"]) == (2, 4)
    YT.parse_line('[dlui-pp] {"status": "started", "postprocessor": "Merger"}', "out", state, c)
    assert state.stats["stage"] == "merging"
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
    (c.job_dir / "files.txt").write_text("/dl/a.mp4\n/dl/b.mp4\n/dl/a.mp4\n")
    assert YT.finish(0, state, c).ok
    assert state.files == ["/dl/a.mp4", "/dl/b.mp4"]


def test_gallerydl_parsing(tmp_path):
    c, state = ctx(tmp_path), JobState()
    root = str(tmp_path / "dl")
    GDL.parse_line(f"{root}/twitter/someone/1.jpg", "out", state, c)
    GDL.parse_line(f"# {root}/twitter/someone/2.jpg", "out", state, c)
    assert state.title == "twitter/someone"
    assert state.stats["files_done"] == 1
    assert state.stats["files_skipped"] == 1
    assert state.file_count == 2
    GDL.parse_line("[twitter][error] 404 Not Found", "err", state, c)
    outcome = GDL.finish(4, state, c)
    assert not outcome.ok
    assert outcome.error == "404 Not Found"
    assert GDL.finish(64, JobState(), c).error == "Unsupported URL"
    single = JobState()
    GDL.parse_line(f"{root}/directlink/example.com_a.jpg", "out", single, c)
    assert single.title == "example.com_a.jpg"


def test_curl_parsing(tmp_path):
    c, state = ctx(tmp_path, url="https://ex.com/f"), JobState()
    meter = " 65  585k   65  384k    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    assert CURL.parse_line(meter, "err", state, c) is True
    assert state.progress == 65.0
    assert state.stats["bytes_total"] == 585 * 1024
    assert state.stats["eta"] == 1
    result = '[dlui-result] {"http_code": 200, "filename_effective": "served.pdf", "exitcode": 0}'
    CURL.parse_line(result, "out", state, c)
    assert state.files == [str(tmp_path / "dl" / "ex.com" / "served.pdf")]
    CURL.parse_line("curl: (22) The requested URL returned error: 404", "err", state, c)
    assert CURL.finish(22, state, c).error == "The requested URL returned error: 404"
    glued = "  0     0    0     0    0     0      0      0 --:--:-- --:--:-- --:--:--     0"
    CURL.parse_line(glued + "curl: (6) Could not resolve host: x.invalid", "err", state, c)
    assert CURL.finish(6, state, c).error == "Could not resolve host: x.invalid"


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
        ("https://example.com/some/page", "ytdlp"),
    ],
)
def test_auto_resolution(url, tool):
    assert REG.resolve(url)[0].id == tool
