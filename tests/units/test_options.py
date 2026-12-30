"""What users set: options, proxies, speed limits, previews."""

from __future__ import annotations

import contextlib
import json
import re

import pytest

from dlui.config import Settings
from dlui.downloaders import Item
from dlui.downloaders.options import OptionError, OptionSpec, validate_options
from dlui.downloaders.rates import MOST, format_rate, kept_rate, parse_rate
from dlui.media import previews
from dlui.proxies import (
    GEO_URL,
    ProxyError,
    ProxyProfile,
    exit_info,
    normalize_proxy_url,
    redact,
    remote_dns,
    submitted_url,
)
from tests.units.common import CURL, GDL, MEGA, MEGA_FILE, REG, YT, ctx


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


def test_speed_limits_in_either_case(tmp_path):
    for tool in (YT, GDL, CURL, MEGA):
        spec = next(o for o in tool.options if o.key == "rate_limit")
        assert re.fullmatch(spec.pattern, "5m") and re.fullmatch(spec.pattern, "1.5G")
        opts = validate_options(tool.options, {"rate_limit": "5m"})
        assert opts["rate_limit"] == "5m"
        assert tool.validate({"rate_limit": "1024G"})["rate_limit"] == "1024G"
        with pytest.raises(OptionError, match=r"Max speed: .* cannot exceed 1024G"):
            tool.validate({"rate_limit": "99999999999999G"})  # (more than the tools take)
        # One an older dl-ui took: none
        url, old = MEGA_FILE if tool is MEGA else "https://a.b/c", "99999999999999G"
        argv = tool.build_command(url, {**tool.validate({}), "rate_limit": old}, ctx(tmp_path))
        assert not {"--limit-rate", "--limit-speed"} & set(argv)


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


def test_option_validation_blocks_path_tricks():
    for bad in ("../x", "a/b", "..", "."):
        with pytest.raises(OptionError):
            validate_options(CURL.options, {"filename": bad})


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
