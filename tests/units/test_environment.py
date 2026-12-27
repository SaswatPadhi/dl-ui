"""What every tool is run with: its environment, cache, proxy, speed limit and plugins."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import subprocess
import sys
import zipfile
from collections import Counter
from pathlib import Path

import pytest

from dlui.config import Settings
from dlui.downloaders import Item, RunContext, default_registry
from dlui.downloaders.base import fetch_args, limit_rate
from dlui.downloaders.options import validate_options
from dlui.jail import sandbox
from dlui.jail.ffmpeg import around
from dlui.jail.sandbox import Secret
from dlui.proxies import ProxyProfile, cache_key, scrubbed_env
from dlui.queue import JobManager
from tests.units.common import (
    CURL,
    GDL,
    HTTP,
    MEGA,
    MEGA_FILE,
    MEGA_FOLDER,
    SOCKS,
    YT,
    ctx,
    flag,
    secret,
    values,
    ytdlp_proxy,
)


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
