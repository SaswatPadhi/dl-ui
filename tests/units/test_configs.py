"""The tools' config files: what a download goes by, of its own options, its proxy profile's config
and GLOBAL; and what dl-ui reads from those to show (``dlui.downloaders.configs``)."""

from __future__ import annotations

import json
import re
import subprocess
from importlib import metadata
from pathlib import Path
from typing import Any

import pytest
import yt_dlp
from yt_dlp.utils.networking import HTTPHeaderDict

from dlui.downloaders import Downloader, RunContext, curl
from dlui.downloaders.configs import PROFILES, Refused, json_keys, values_of, yaml_keys
from dlui.downloaders.megatools import megarc
from dlui.jail.sandbox import Secret
from tests.conftest import enabled
from tests.units.common import CURL, GDL, MEGA, MEGA_FILE, REG, SOCKS, YT, ctx, flag, secret, values

ROOT = Path(__file__).parents[2]
HOST, DIR, CYBER = REG.get("filehost"), REG.get("opendir"), REG.get("cyberdl")
FIRST = YT.config.first
URL = "https://a.example/v"


def set_up(
    tmp_path: Path, tool: Downloader, text: str | None, its: str | None = None
) -> tuple[RunContext, dict[str, Any]]:
    """A run's context, with a tool's GLOBAL and its profile's config, and what they say."""
    c = ctx(tmp_path, url=URL)
    c.profile, file = "away", tool.config
    for base, said in ((c.config_dir, text), (c.config_dir / PROFILES / "away", its)):
        if said is not None:
            (base / file.folder).mkdir(parents=True, exist_ok=True)
            (base / file.folder / file.name).write_text(said)
    return c, tool.configured([said for said in (text, its) if said is not None])


def ytdlp(tmp_path: Path, text: str | None, its: str | None = None, **own: Any) -> dict[str, Any]:
    """What yt-dlp makes of a download's command line and config files, by its own parser: its
    options, and which of its steps come after the download (``after``)."""
    c, said = set_up(tmp_path, YT, text, its)
    argv = YT.build_command(URL, YT.over(YT.validate(own).set_for_it(), said), c)
    for n, arg in enumerate(argv):
        if isinstance(arg, Secret):
            (tmp_path / f"secret{n}").write_text(arg.text)
            argv[n] = str(tmp_path / f"secret{n}")
    found = yt_dlp.parse_options(argv[1:])
    after = [step["key"] for step in found.ydl_opts["postprocessors"]]
    return {**vars(found.options), **found.ydl_opts, "after": after, "urls": found.urls}


def test_the_first_config_has_downloads_as_they_were(tmp_path):
    """With what dl-ui writes first, and nothing of its own, a download is as 3.9's was; and so it
    is by each option that's set for it."""
    has = ytdlp(tmp_path, FIRST)
    assert (has["format"], has["format_sort"]) == (None, ["res:1080", "ext:mp4:m4a"])
    assert (has["merge_output_format"], has["extractaudio"]) == ("mp4", False)
    assert {"FFmpegMetadata", "EmbedThumbnail"} <= set(has["after"])
    assert not {"FFmpegEmbedSubtitle", "SponsorBlock"} & set(has["after"])
    assert not (has["writesubtitles"] or has["writeautomaticsub"])
    assert ytdlp(tmp_path, FIRST, quality="best")["format_sort"] == ["res", "ext:mp4:m4a"]
    assert ytdlp(tmp_path, FIRST, quality="720")["format_sort"] == ["res:720", "ext:mp4:m4a"]
    webm = ytdlp(tmp_path, FIRST, container="webm")
    assert webm["format_sort"] == ["res:1080", "ext:webm:webm"]
    assert webm["merge_output_format"] == "webm"
    assert "EmbedThumbnail" not in webm["after"]  # (webm can't hold one)
    mkv = ytdlp(tmp_path, FIRST, container="mkv")
    assert (mkv["format_sort"], mkv["merge_output_format"]) == (["res:1080"], "mkv")
    # The sound alone: the best there is, whatever order videos are in
    sound = ytdlp(tmp_path, FIRST, quality="audio")
    assert (sound["format"], sound["format_sort"]) == ("ba/b", [])
    assert (sound["extractaudio"], sound["audioformat"]) == (True, "m4a")
    assert ytdlp(tmp_path, FIRST, quality="audio", audio_format="mp3")["audioformat"] == "mp3"
    subs = ytdlp(tmp_path, FIRST, subtitles=True)
    assert "FFmpegEmbedSubtitle" in subs["after"] and subs["subtitleslangs"] == ["en.*"]
    assert subs["writesubtitles"] and subs["writeautomaticsub"]
    assert ytdlp(tmp_path, FIRST, embed_metadata=False)["addmetadata"] is False
    assert "EmbedThumbnail" not in ytdlp(tmp_path, FIRST, embed_thumbnail=False)["after"]
    assert ytdlp(tmp_path, FIRST, cut_sponsor=True)["sponsorblock_remove"] == {"sponsor"}


ALL_ON = """--format "bv*[height<=480]+ba"
--format-sort res:1080,vcodec:h264
--merge-output-format mkv
--write-subs
--write-auto-subs
--embed-subs
--sub-langs de,fr
--embed-metadata
--embed-thumbnail
--sponsorblock-remove sponsor,selfpromo
--add-headers "Referer:https://theirs.example/"
"""


def test_a_downloads_own_options_go_over_its_config_files(tmp_path):
    """Each of them, on or off, over what a config file has it be; and what else a config file says
    of the same (a codec to prefer, say) stays."""
    has = ytdlp(tmp_path, FIRST, ALL_ON)
    assert (has["merge_output_format"], has["subtitleslangs"]) == ("mkv", ["de", "fr"])
    assert has["sponsorblock_remove"] == {"sponsor", "selfpromo"}
    assert has["headers"] == {"referer": "https://theirs.example/"}
    small = ytdlp(tmp_path, FIRST, ALL_ON, quality="720")
    assert (small["format"], small["format_sort"]) == ("bv*+ba/b", ["res:720", "vcodec:h264"])
    off = dict.fromkeys(("subtitles", "embed_metadata", "embed_thumbnail", "cut_sponsor"), False)
    none = ytdlp(tmp_path, FIRST, ALL_ON, **off, referer="https://mine.example/")
    assert not {"FFmpegEmbedSubtitle", "FFmpegMetadata", "EmbedThumbnail"} & set(none["after"])
    assert not (none["writesubtitles"] or none["writeautomaticsub"])
    assert none["sponsorblock_remove"] == {"selfpromo"}
    assert HTTPHeaderDict(none["http_headers"])["Referer"] == "https://mine.example/"
    # Other languages: theirs aren't asked for too (yt-dlp takes them one after another)
    assert ytdlp(tmp_path, FIRST, ALL_ON, sub_langs="es")["subtitleslangs"][-2:] == ["-all", "es"]


@pytest.mark.parametrize(
    "sound",
    [
        "--extract-audio\n--no-mtime\n-t mp3\n",
        "\ufeff-x\n--no-mtime\n-tmp3\n",
        "--extract-audi\n--preset-alias=aac\n--no-mtime\n",
        "--alias quieter -q\n--quieter\n-x\n--no-mtime\n",
        "--alias sound,-X '-x --audio-format {0}'\n--no-mtime\n-X mp3\n",
    ],
)
def test_a_video_where_a_config_file_has_the_sound_alone(tmp_path, sound):
    """No option of yt-dlp's undoes --extract-audio, however it's written: it's left out of what
    that download has."""
    assert ytdlp(tmp_path, FIRST, sound)["extractaudio"] is True
    has = ytdlp(tmp_path, FIRST, sound, quality="1080")
    assert (has["extractaudio"], has["updatetime"], has["urls"]) == (False, False, [URL])
    assert has["format_sort"][0] == "res:1080"


def test_a_profiles_config_goes_over_global_or_without_it(tmp_path):
    c, _ = set_up(tmp_path, YT, FIRST, "--format-sort res:720\n--no-embed-metadata\n")
    assert ytdlp(tmp_path, None)["format_sort"] == ["res:720", "res:1080", "ext:mp4:m4a"]
    assert ytdlp(tmp_path, None)["addmetadata"] is False
    globe, its = (c.config_dir / at / "yt-dlp" / "config" for at in ("", "profiles/away"))
    assert values(YT.build_command(URL, YT.validate({}), c), "--config-locations")[1:] == [
        *(str(its), str(globe)),  # (yt-dlp takes the last first)
    ]
    c.apart = frozenset({"yt-dlp"})
    assert values(YT.build_command(URL, YT.validate({}), c), "--config-locations")[1:] == [str(its)]
    # Each tool's, its own way: later ones over earlier ones; megatools reads one
    for tool, text, name in ((GDL, "{}", "-c"), (CURL, "retry = 1\n", "-K")):
        c, _ = set_up(tmp_path, tool, text, text)
        file = f"{tool.config.folder}/{tool.config.name}"
        there = [str(c.config_dir / at / file) for at in ("", "profiles/away")]
        url = "https://x.com/u" if tool is GDL else URL
        given = values(tool.build_command(url, tool.validate({}), c), name)
        assert [path for path in given if path in there] == there, tool.name
    c, _ = set_up(tmp_path, MEGA, "[Network]\nSpeedLimit=5\n", "[Network]\nSpeedLimit=9\n")
    said = secret(MEGA.build_command(MEGA_FILE, MEGA.validate({}), c), "--config")
    assert said == "[Network]\nSpeedLimit=5\n\n[Network]\nSpeedLimit=9\n\n"


def test_what_a_config_says_of_ytdlps_options():
    """As a job's sheet has them: what no choice of an option is, it says so; and what a config
    doesn't say, is as yt-dlp has it."""

    def says(*texts: str) -> dict[str, Any]:
        options = YT.over({}, YT.configured(texts))
        return {key: options[key] for key in (spec.key for spec in YT.options)}

    first = {"quality": "1080", "container": "mp4", "audio_format": "m4a", "subtitles": False}
    first |= {"embed_metadata": True, "embed_thumbnail": True, "sub_langs": "en.*"}
    first |= {"auto_subs": True, "cut_sponsor": False, "cut_selfpromo": False, "referer": ""}
    assert says(FIRST) == first | {"cut_interaction": False}
    theirs = says(FIRST, ALL_ON)
    assert (theirs["quality"], theirs["container"]) == ("config", "mkv")  # (a --format of its own)
    assert (theirs["subtitles"], theirs["sub_langs"]) == (True, "de,fr")
    assert theirs["referer"] == "https://theirs.example/"
    assert says() == says("# nothing\n") | {} and says()["container"] is None
    assert says("-x\n")["quality"] == "audio" and says("-S res:900\n")["quality"] == "config"
    assert says(FIRST, "-S res:480\n")["quality"] == "480"
    assert says("--embed-subs\n--write-subs\n")["auto_subs"] is False
    assert says('--alias sound "-x"\n--sound\n')["quality"] == "audio"  # (its own, and only its)
    for wrong in ("--no-such-option\n", '-o "open\n', "--version\n", "--sound\n"):
        with pytest.raises(ValueError):
            YT.configured([wrong])


def test_what_a_config_says_of_the_other_tools_options():
    page = 'referer = "https://a.example/\\"b"\n# referer = no\n'
    assert CURL.configured([page]) == {"referer": 'https://a.example/"b'}
    both = CURL.configured([page, "--referer https://c.example/\nssl-reqd\n"])
    assert both == {"referer": "https://c.example/", "ftp_tls": "required"}
    undone = CURL.configured(["ssl-reqd", "no-ssl-reqd\n-e x"])
    assert undone == {"referer": "x", "ftp_tls": "offered"}
    assert GDL.configured(['{"extractor": {"referer": "https://a.example/"}}']) == {
        "referer": "https://a.example/"
    }
    theirs = '{"extractor": {"referer": "https://a.example/"}}'
    assert GDL.configured(['{"extractor": {"referer": false}}', "{}"]) == {}
    assert GDL.configured([theirs, '{"extractor": {"referer": false}}']) == {}
    for none in ("5", "true", '"referer"', '["referer"]', '{"referer": 5}'):
        assert GDL.configured([f'{{"extractor": {none}}}']) == {}
    top = '{"referer": "https://top.example/"}'  # (over any extractor's, a profile's too)
    assert GDL.configured([top, theirs]) == {"referer": "https://top.example/"}
    # dl-ui's own: what they write first is what the options were before there were any
    assert HOST.configured([HOST.config.first]) == {"take_over": "300", "limit_wait": "3600"}
    assert DIR.configured([DIR.config.first, "depth = 5\n"]) == {
        "depth": "5",
        "files": "100000",
        "folders": "5000",
        "ftp_tls": "offered",
    }


def test_a_byte_order_mark_is_no_part_of_a_config(tmp_path):
    """Tools that take it for a part of the first line are given a copy without it."""
    c, _ = set_up(tmp_path, CURL, '\ufeffpreproxy = "x"\nretry = 3\n')
    assert curl.user_config(c)[1].text == 'preproxy = "x"\nretry = 3\n'
    c.proxy = SOCKS  # (which a pre-proxy would be before)
    assert curl.user_config(c)[1].text == "retry = 3\n"
    c, _ = set_up(tmp_path, GDL, "{}")
    (c.config_dir / "gallery-dl" / "config.json").write_text('\ufeff{"sleep": 1}')
    given = values(GDL.build_command(URL, GDL.validate({}), c), "-c")[0]
    assert isinstance(given, Secret) and given.text == '{"sleep": 1}'
    rc = tmp_path / "megarc"
    rc.write_text("\ufeff[Login]\nUsername = me\n")
    assert megarc([rc], None).startswith("[Login]\n")


def test_dl_uis_own_configs_say_what_is_wrong_and_where():
    names = {"wait": ("w", {"0": 0, "2m": 120, "5m": 300})}
    assert values_of("\n # wait = 1\n\twait\t=  5m \r\n", names) == {"w": 300}
    for text, why in (
        ("wait", "expected name = value (line 1)"),
        ("\nwiat = 5m", "unknown setting: wiat (line 2)"),
        ("wait = 3m", "wait must be 0, 2m or 5m (line 1)"),
    ):
        with pytest.raises(Refused) as refused:
            values_of(text, names)
        assert str(refused.value) == why


def test_a_configs_keys_by_their_lines():
    text = '{\n "a": 1, "b": {\n  "c \\"d": [\n ]}}'
    assert list(json_keys(text)) == [(2, "a"), (2, "b"), (3, 'c \\"d')]
    text = "a: 1\nb:\n  - c: 2\n    d:\n      e: 3\n# f: 4\n'g': x\nurl: http://h:1/\n"
    assert list(yaml_keys(text)) == [
        *((1, ("a",)), (2, ("b",)), (3, ("b", "c")), (4, ("b", "d")), (5, ("b", "d", "e"))),
        *((7, ("g",)), (8, ("url",))),
    ]


def test_lines_that_dl_uis_own_options_go_over():
    """They do nothing: the editor says so."""
    text = '# x\n--output "%(title)s"\n-P /elsewhere\n--proxy http://p\n--no-playlist\n--no-mtime\n'
    assert YT.beaten(text + "--limit-rate 5M\n") == [2, 3, 4, 5]
    assert YT.beaten("--limit-rate 5M\n", limit=1000) == [1]
    assert YT.beaten(FIRST) == YT.beaten(FIRST, limit=1000) == []
    # What isn't an option (yet: it's being typed) is no reason to say nothing of the others
    assert YT.beaten('--proxy http://p\n--no-suc\n-o "open\n-P /elsewhere\n') == [1, 4]
    for many in ("--no-mtime\n" * 1000, "--no-mtime " * 1000):  # (it'd take too long)
        assert YT.beaten(f"--proxy http://p\n{many}") == []
    assert YT.beaten("--alia mine -x\n") == []
    with pytest.raises(Refused):  # (one config's alias is no option in another)
        YT.configured(["--mine\n"])
    theirs = {"extractor": {"proxy": "x", "base-directory": "/", "pixiv": {"referer": "x"}}}
    assert GDL.beaten(json.dumps(theirs, indent=1)) == [3, 4]
    curl = 'proxy = "x"\nheader = "a: b"\n--retry 9\nuser-agent = me\nlimit-rate = 5M\n'
    assert (CURL.beaten(curl), CURL.beaten(curl, limit=1000)) == ([1, 3], [1, 3, 5])
    megarc = "[Network]\nProxy = x\nSpeedLimit = 5\nDownloadSpeedLimit = 9\n"
    assert (MEGA.beaten(megarc), MEGA.beaten(megarc, limit=1000)) == ([2], [2, 3, 4])
    yaml = "download_folder: x\ndownloads:\n  delay: 3\n  max_speed: 3\nnetwork:\n  proxy: x\n"
    assert CYBER.beaten(yaml) == [1, 3, 6]
    assert HOST.beaten(HOST.config.first) == []


def test_settings_that_a_tool_doesnt_know(tmp_path):
    """gallery-dl and megatools take them, and say nothing of it. What the user names (a cookie, a
    site's instance) is no setting, and what a plugin of theirs has is one."""
    theirs = {
        "extractor": {
            "#": "Said of what's below",
            "#sleep-request": 1,
            "sleep-request": 1,
            "sleep-requests": 1,
            "file-unique": True,  # (gallery-dl's code has it in halves)
            "cookies": {"mine": "1"},
            "pixiv": {"usernmae": "me", "headers": {"X-Mine": "1"}, "favorite": {"tagz": 1}},
            "pixvi": {"username": "me"},
            "mastodon": {"mine.example": {"root": "https://mine.example"}},
            "pixiv>mastodon": {"videos": True},
            "ours": {"our-setting": 1},
        },
        "downloader": {"http": {"rate": "1M", "raet": "1M"}},
        "postprocessor": {"mine": {"name": "exec"}},
        "ouptut": {"mode": "null"},
    }
    text = json.dumps(theirs, indent=1)

    def unknown() -> list[str]:
        lines = text.split("\n")
        return [lines[n - 1].split('"')[1] for n in GDL.unknown(text, tmp_path)]

    its = ["sleep-requests", "usernmae", "tagz", "pixvi", "raet", "ouptut"]
    assert unknown() == [*its[:4], "ours", *its[4:]]
    plugin = tmp_path / "gallery-dl" / "plugins" / "ours.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("category = 'ours'\nprint(self.config('our-setting'))\n")
    assert unknown() == its
    assert GDL.unknown('{"extractor": {"filen', tmp_path) is None  # (being typed)
    assert GDL.unknown("", tmp_path) == GDL.unknown("[1]", tmp_path) == []
    megarc = (
        "[Network]\nSpedLimit = 5\nSpeedLimit=5\n# Nope = 1\n[UI]\nProxy = x\n[network]\nProxy=x"
    )
    assert MEGA.unknown(megarc, tmp_path) == [2, 6, 7, 8]


LOCKED = re.search(r'name = "gallery-dl"\nversion = "(.*)"', (ROOT / "uv.lock").read_text())


@pytest.mark.skipif(
    not LOCKED or metadata.version("gallery-dl") != LOCKED[1],
    reason="for the lock's weekly update: a new image's newer gallery-dl doesn't wait for it",
)
def test_gallery_dls_own_manual_has_few_settings_it_doesnt_know(tmp_path):
    """Of the settings and sites in its manual, no more than one in 20 is taken for unknown (some
    are of what it no longer has), and with a letter twice, no more than one in 20 for known. Else
    its code has them another way now (``gallerydl._names_in``)."""
    files = [file for file in metadata.files("gallery-dl") or [] if file.name.endswith(".conf.5")]
    names = re.findall(r"^\.SS (\S+)$", files[0].read_text().replace("\\-", "-"), re.M)
    settings = [name.replace("*.", "") for name in names if name.startswith(("extractor.", "down"))]

    def unknown(twice: str = "") -> float:
        found = 0
        for name in settings:
            *groups, last = re.sub(r"\[(.*?)\]", r"\1", name).split(".")
            said: dict[str, Any] = {last[:2] + twice.replace("x", last[1]) + last[2:]: 1}
            for group in reversed(groups):
                said = {group: said}
            found += bool(GDL.unknown(json.dumps(said, indent=1), tmp_path))
        return found / len(settings)

    assert len(settings) > 400 and unknown() <= 0.05 and unknown("x") >= 0.95


@pytest.mark.parametrize("tool", [tool for tool in REG.all() if tool.config], ids=lambda t: t.id)
def test_what_dl_ui_writes_first_does_what_it_says(tmp_path, tool):
    """No line of it is one that does nothing."""
    assert tool.beaten(tool.config.first, 1000) == tool.unknown(tool.config.first, tmp_path) == []
    on = enabled(tool.config.first)
    assert tool.beaten(on) == tool.unknown(on, tmp_path) == []


def test_a_downloads_own_referer(tmp_path):
    """For sites that have files for none but their own pages: each tool says it, its own way, over
    what its config file says."""
    page = "https://mine.example/page"
    c = ctx(tmp_path, url="https://k.party/u")
    given = json.loads(secret(GDL.build_command(c.url, GDL.validate({"referer": page}), c), "-c"))
    assert given["referer"] == page  # (at the top level: over any site's own)
    assert given["extractor"]["directlink"]["http"]["headers"] == {"Referer": page}
    given = json.loads(secret(GDL.build_command(c.url, GDL.validate({}), c), "-c"))
    assert "referer" not in given and "directlink" not in given["extractor"]
    c, said = set_up(tmp_path, CURL, 'referer = "https://theirs.example/"\n')
    none = CURL.build_command(URL, CURL.over({"referer": ""}, said), c)
    assert flag(none, "--referer") == "" and none.index("--referer") > none.index("-K", 5)
    assert flag(CURL.build_command(URL, CURL.over({}, said), c), "--referer") is None
    # (yt-dlp's --referer goes over its --add-headers, whichever comes last)
    theirs = '--referer https://r.example/\n--add-headers "Referer:https://h.example/"\n'
    assert YT.configured([theirs])["referer"] == "https://r.example/"
    for own, sent in (({}, "https://r.example/"), ({"referer": page}, page)):
        assert HTTPHeaderDict(ytdlp(tmp_path, theirs, **own)["http_headers"])["Referer"] == sent


@pytest.mark.parametrize("tls", ["offered", "required"])
def test_ftps_tls_over_a_config_that_requires_it(tmp_path, tls):
    c, said = set_up(tmp_path, CURL, "ssl-reqd\n")
    argv = CURL.build_command("ftp://f.example/a", CURL.over({"ftp_tls": tls}, said), c)
    subprocess.run(["curl", "-q", "--no-ssl-reqd", "--version"], check=True)  # (it takes that)
    assert ("--no-ssl-reqd" in argv, "--ssl-reqd" in argv) == (tls == "offered", tls == "required")
