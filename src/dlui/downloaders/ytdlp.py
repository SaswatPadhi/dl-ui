"""yt-dlp: video and audio from YouTube and ~1800 other sites."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import optparse
import os
import re
import shlex
import sys
import zipfile
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlsplit

from dlui import safefs
from dlui.downloaders.base import (
    CONFIG_RUN,
    NO_ANSWER,
    REFERER,
    SERVER_BUSY,
    Details,
    Downloader,
    Folders,
    Item,
    JobState,
    LeftOut,
    Media,
    Outcome,
    RunContext,
    common_folder,
    find_binary,
    given_plugins,
    host_folder,
    is_direct_file_url,
    is_web_url,
    limit_rate,
    mended,
    safe_segment,
    size_in,
    without_credentials,
)
from dlui.downloaders.configs import ConfigFile, Refused
from dlui.downloaders.curl import credentials_on
from dlui.downloaders.matchers import site_name, ytdlp_returns_playlist, ytdlp_works
from dlui.downloaders.options import OptionSpec, own
from dlui.errors import NoSourceNow, Unstreamable, UserError
from dlui.jail.sandbox import Secret

_VIDEO_QUALITIES = ("best", "2160", "1440", "1080", "720", "480")
# An option whose choices don't have what a config file says of it: shown so, and never a job's own
IN_CONFIG = "config"
_VIDEO = (*_VIDEO_QUALITIES, IN_CONFIG)
# SponsorBlock's categories a video's segments can be cut out of it for: each its toggle's name,
# and what it cuts
_CUTS = (
    ("sponsor", "Sponsor", "paid promotions"),
    ("selfpromo", "Self-promo", "unpaid self-promotion"),
    ("interaction", "Reminder", "reminders to like, subscribe or follow"),
)
_PLUGINS = "yt_dlp_plugins"  # (the namespace a plugin package holds)

_SIZE_OR_FORMAT = re.compile(r"\+?(?:res|height|ext|vext|aext)\b")  # (a part of a -S)
_DEFAULTS = """\
# Default settings from dl-ui

# Preferred quality and format
--format-sort res:1080,ext:mp4:m4a
--merge-output-format mp4
--audio-format m4a

# Embed in each file
--embed-metadata
--embed-thumbnail

# Subtitles (uncomment to enable)
#--write-subs
#--write-auto-subs
#--sub-langs en.*
#--embed-subs

# SponsorBlock (uncomment to enable)
#--sponsorblock-remove sponsor
"""

# Its progress (after its mark: _mark), its postprocessing's, and the size each video is expected
# to be, before it downloads (that of all of its formats: a video's and its audio's)
_PROGRESS = (
    "%(progress.{status,downloaded_bytes,total_bytes,total_bytes_estimate,"
    "speed,eta,fragment_index,fragment_count,tmpfilename})j "
    "%(info.{id,original_url,title,playlist_title,playlist_index,playlist_autonumber,"
    "n_entries,playlist_count,playlist_channel,playlist_uploader,channel,uploader})j"
)
_POSTPROCESS = "%(progress.{status,postprocessor})j"
_EXPECTED = "%(id)s %(filesize,filesize_approx)s"
# Where each file of a video comes from (its picture's and its sound's, or its only one)
_LINK = "{format_id,url,protocol,http_headers}"
_LINKS = f"%(requested_formats.:.{_LINK})j\t%(.{_LINK})j"
_SIZED = f"%(.{{width,height}})j\t{_LINKS}"
# yt-dlp saves no file of an extension it doesn't know (it fails the video: "The extracted
# extension ('v1694136009') is unusual"), and takes one from the end of a link's path, which
# some sites end with a version or a time (".v1694136009", ".1694136009"). Such a video's is
# MP4 (the file is named so); such a picture of it to embed is left out (the video goes without
# it). Each regex matches whatever it's given: nothing is said where nothing changes.
_VERSIONED = r"v?\d+"
_EXT_FIXED = f"video:%(ext)s mp4:^(?:{_VERSIONED} (?P<ext>mp4)|.*)$"
_THUMB_LEFT = (
    "video:%(thumbnails.-1.ext,thumbnails.-1.url)s:"
    f"^(?:(?:{_VERSIONED}|[^?]*/[^/?]*\\.{_VERSIONED}(?:\\?.*)?)$(?P<thumbnails>)|.*)$"
)
# A preview's video: the smallest of 480 lines or more (as many as clips are cut at:
# previews.HEIGHT), else the biggest below that, else (its lines unknown) the smallest, as one
# file over HTTP(S) (which dl-ui's relay hands FFmpeg part by part), not a playlist of parts.
# Else the smallest video of any kind (streamed in parts: none for now), else its sound (no
# video): what it is says whether its clips are tried again later.
_PLAIN = "[protocol^=http][protocol!*=dash]"
_PREVIEW = f"wv*[height>=480]{_PLAIN}/bv*[height<480]{_PLAIN}/wv*{_PLAIN}/wv*/w*"
_FIT = 720  # pixels on the longer side: a picture as big as pictures are kept (thumbs.SIZE)
# What yt-dlp says of itself in each request: a browser's name (a Chrome's, picked as it starts, but
# where a site needs another), and what goes with it
_ITS_OWN = re.compile(
    r"(?:Accept|Accept-Language|Accept-Encoding|Sec-Fetch-Mode): "
    r"|User-Agent: Mozilla/5\.0 \(Windows NT 10\.0; Win64; x64\) AppleWebKit/537\.36 "
    r"\(KHTML, like Gecko\) Chrome/[\d.]+ Safari/537\.36$",
    re.I,
)
_SOURCE = "%(url)s\t%(duration)s\t%(protocol)s\t%(vcodec)s\t%(http_headers)j"
# Format selection for streaming: the best single file with both video and audio, served over
# plain HTTP. The fallbacks only report why a video cannot be streamed: a segmented format (HLS),
# separate video and audio formats (merged on download, so their protocols are joined by "+"), or
# video alone (no audio track).
_STREAM = f"b{_PLAIN}/b/bv*+ba/bv*"
_STREAMED = "%(url)s\t%(protocol)s\t%(vcodec)s\t%(ext)s\t%(http_headers)j"

# What its postprocessors do, as the job's step (what it says of it, its log has)
_PP_STEPS = {
    "Merger": "Merging",
    "ExtractAudio": "Extracting audio",
    "EmbedThumbnail": "Embedding thumbnail",
    "FFmpegMetadata": "Writing metadata",
    "Metadata": "Writing metadata",
    "EmbedSubtitle": "Embedding subtitles",
    "SponsorBlock": "Removing sponsors",
    "ModifyChapters": "Removing sponsors",
    "MoveFiles": "Moving files",
}

# In the job directory: one "id, webpage URL, path" line per file, and the playlist
# a listing found (without its entries); of a link with a password, all of its listing, what its
# downloads go from (``_cleaned``).
_FILES, _PLAYLIST, _LISTED = "files.tsv", "playlist.json", "listed.json"
# What yt-dlp fetches, of what it says of a link: a link's credentials stay in those (it signs in
# with them, to their server alone), and go from all else (a Referer: what it sends with a video
# found on its page, to that video's server; the page, as what its files say they're from)
_FETCHED = frozenset({"url", "manifest_url", "fragment_base_url"})
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)
_ONWARD = ("url", "url_transparent")  # its types for a link that a page leads to, not a video
_RUN = Path(__file__).with_name("ytdlp_run.py")
# How yt-dlp is given a file of what it said: all of it (else it'd drop a playlist's entries)
_LOAD = ("--no-clean-info-json", "--load-info-json")
_CREDENTIALS = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/?#@]*@", re.I)
# What it leaves of a video it didn't finish, "<title> [<id>].<what>" (its id as its files are
# named): a part (".mp4.part", a format's ".f137.mp4.part", their fragments, "-Frag3"), what it
# resumes them by (".ytdl"), a format not merged yet (".f137.mp4") and FFmpeg's ".temp.mp4".
_LEFT = re.compile(
    r" \[(?P<id>[^\]]+)\]\.(?:(?:f[\w+=-]+\.)?\w+\.(?:part(?:-Frag\d+(?:\.part)?)?|ytdl)"
    r"|f[\w+=-]+\.\w+|temp\.\w+)$"
)
# And what it writes first, to embed: the video's picture and its subtitles (".webp", ".en.vtt")
_LEFT_BESIDE = re.compile(
    r"(?P<named>.* \[(?P<id>[^\]]+)\])\.(?:[\w-]+\.)?"
    r"(?:webp|jpe?g|png|avif|vtt|srt|ass|ssa|lrc|ttml|json3?|srv\d|description)"
)

_NAMED = "%(title).150B [%(id).40B]"  # a video's files, but for what follows (".mp4", ".webp")
# The videos begun and not finished (``_formats_apart``): a file each, in the downloads' .dl-ui
FORMATS = "formats"
_APART = "[Exec] Executing command: file="  # (its commands, as yt-dlp says them)
_BEGUN = "[info] Writing '' to: "  # (its note)

_decoder = json.JSONDecoder()
# yt-dlp appends bug-report instructions to many errors; they don't help here.
_BOILERPLATE = re.compile(r";?\s*please report this issue on https://github\.com/yt-dlp.*$", re.I)
# An error about one video, e.g. of a playlist: "[youtube] dQw4w9WgXcQ: Video unavailable".
_VIDEO_ERROR = re.compile(r"\[[^\]]+\] (?P<id>[^\s:]+): (?P<why>.+?)(?: \(caused by .*\))?$")
# Errors that make a video gone for good (removed, deleted, private, not found), but not
# those that another proxy or cookies can get past, nor those a later try can.
_GONE = re.compile(
    r"HTTP Error 4(?:04|10)\b|unavailable|removed|deleted|private|no longer available"
    r"|terminated|copyright",
    re.I,
)
_ELSEWHERE = re.compile(
    r"country|region|location|geo.?restrict|members|confirm your age",
    re.I,
)
_LATER = re.compile(
    r"try again|temporar|currently|captcha|in (?:a )?private show"
    r"|HTTP Error 5\d\d",  # (its site's down for now: "Service Unavailable")
    re.I,
)
# What it does before a file comes, one after another ("[youtube] dQw4w9WgXcQ: Downloading player
# 0004de42", "[youtube] [jsc:deno] Solving JS challenges using deno"): one step of the job
_LOOKING_UP = re.compile(
    r"\[(?!download\]|info\])[^\]]+\] (?:\[[^\]]+\] )?(?:[^\s:]+: )?"
    r"(?:Extracting|Downloading|Solving) [^:]+"
)
# As its site has it wait before a video's download, or the user's config between two; and as it
# tries (a part of) a file again
_SLEEPS = re.compile(r"(?:\[[^\]]+\] )?Sleeping \d+(?:\.\d+)? seconds")
_RETRIES = re.compile(r"\[download\] Got error: .* Retrying")
# A playlist's next page came without its videos, however often it was asked for: its list ends
# there, with no more than a warning
_CUT_OFF = re.compile(r"WARNING: .*\bIncomplete (?:\w+ )*data received\. Giving up")


class YtDlp(Downloader):
    id = "ytdlp"
    name = "yt-dlp"
    binary = "yt-dlp"
    homepage = "https://github.com/yt-dlp/yt-dlp"
    description = "Video and audio from YouTube and ~1800 other sites."
    can_list = True
    plugin_folder = ("yt-dlp", "plugins")
    plugin_kind = "packages"
    begins = "Fetching info"
    details_chunk = 10  # videos a lookup asks about, one after another (a few seconds each)
    details_at_once = None  # as many as its profile's lookups (each video mostly waits on its site)
    permanent_errors = re.compile(
        r"Unsupported URL|not a valid URL|video unavailable|video is (?:private|unavailable)"
        r"|private video|has been removed|members[- ]only|copyright|terminated"
        r"|not available in your country|confirm your age|Requested format is not available"
        r"|File ?name too long|bypassing the proxy profile",  # (glibc's words, or musl's)
        re.I,
    )
    options = (
        OptionSpec(
            "quality",
            "Quality",
            "select",
            "best",
            choices=(
                ("best", "Best"),
                *((q, f"{q}p") for q in _VIDEO_QUALITIES[1:]),
                ("audio", "Audio only"),
            ),
        ),
        OptionSpec(
            "container",
            "Format",
            "select",
            choices=(("mp4", "mp4"), ("mkv", "mkv"), ("webm", "webm")),
            show_if={"quality": _VIDEO},
        ),
        OptionSpec(
            "audio_format",
            "Format",
            "select",
            choices=(("m4a", "m4a"), ("mp3", "mp3"), ("opus", "opus"), ("flac", "flac")),
            show_if={"quality": ("audio",)},
        ),
        OptionSpec(
            "subtitles",
            "Subtitles",
            "bool",
            False,
            help="Download and embed subtitles",
            show_if={"quality": _VIDEO},
            group="Embed",
        ),
        OptionSpec(
            "embed_metadata",
            "Metadata",
            "bool",
            False,
            help="Title, artist, date and chapters, in the file",
            group="Embed",
        ),
        OptionSpec(
            "embed_thumbnail",
            "Thumbnail",
            "bool",
            False,
            help="The thumbnail, in the file (not supported in webm)",
            group="Embed",
        ),
        OptionSpec(
            "sub_langs",
            "Subtitle languages",
            "text",
            "en.*",
            advanced=True,
            placeholder="en.*,de",
            pattern=r"[\w.*,\-]+",
            show_if={"subtitles": (True,)},
        ),
        OptionSpec(
            "auto_subs",
            "Automatic subtitles",
            "bool",
            True,
            advanced=True,
            help="Auto-generated (YouTube), for languages with no other subtitles",
            show_if={"subtitles": (True,)},
        ),
        *(
            OptionSpec(
                f"cut_{category}",
                label,
                "bool",
                False,
                advanced=True,
                help=f"Remove {what} (YouTube videos, using SponsorBlock data)",
                group="SponsorBlock",
            )
            for category, label, what in _CUTS
        ),
        REFERER,
    )
    config = ConfigFile("yt-dlp", "config", "flags", _DEFAULTS, above=True)
    # A playlist's link gets the playlist, a video's the video (one inside a playlist too); a
    # video already on disk isn't downloaded again (the tools' own way), however it was before.
    retired = {
        "playlist": (),
        "archive": (),
        "embed": ("embed_metadata", "embed_thumbnail"),
        "sponsorblock": ("cut_sponsor",),
    }
    lists_by = frozenset({"referer"})
    sized_by = frozenset({"quality", "container"})  # (the format chosen: -S)
    clips_smaller = True  # (_PREVIEW)

    def release_notes(self, version: str) -> str | None:
        return f"https://github.com/yt-dlp/yt-dlp/releases/tag/{version}"

    # --- its config file --------------------------------------------------------------------------

    def configured(self, texts: Sequence[str]) -> dict[str, Any]:
        """And for its command: the formats' order (``sort``), a ``format`` picked, whether only
        the sound is saved (``extract``), and the subtitles' languages (``langs``)."""
        said = _parsed([arg for text in texts for arg in _args(text)])
        sort, extract = list(said["format_sort"]), bool(said["extractaudio"])
        size = next((part for part in sort if re.match(r"\+?(?:res|height)\b", part)), "res")
        quality = _choice(size.partition(":")[2] or "best", *_VIDEO_QUALITIES)
        subs = said["embedsubtitles"]
        languages = ",".join(said["subtitleslangs"] or ())
        cuts = set(said["sponsorblock_remove"] or ())
        headers = {name.lower(): value for name, value in (said["headers"] or {}).items()}
        audio = None if said["audioformat"] == "best" else said["audioformat"]
        found = {
            "quality": "audio" if extract else IN_CONFIG if said["format"] else quality,
            "container": _choice(said["merge_output_format"], "mp4", "mkv", "webm"),
            "audio_format": _choice(audio, "m4a", "mp3", "opus", "flac"),
            "subtitles": bool(subs),
            "sub_langs": languages if subs else languages or "en.*",
            "auto_subs": bool(said["writeautomaticsub"]) if subs else True,
            "embed_metadata": bool(said["addmetadata"]),
            "embed_thumbnail": bool(said["embedthumbnail"]),
            # (--referer goes over --add-headers, whichever comes last)
            "referer": headers.get("referer", "") if said["referer"] is None else said["referer"],
        }
        found |= {f"cut_{category}": category in cuts for category, *_ in _CUTS}
        found |= {"sort": sort, "format": said["format"], "extract": extract}
        return found | {"langs": languages}

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        python, file = sys.executable or "python3", Secret("config", text)
        code, said = await self.asked([python, "-I", str(CONFIG_RUN), self.id, file], read)
        return said.splitlines()[-1] if code and said else None

    def beaten(self, text: str, limit: int | None = None) -> list[int]:
        """Those that make a difference by themselves, and none with dl-ui's options."""
        nowhere = Path("/nonexistent")
        ctx = RunContext("https://a.example/", nowhere, nowhere, nowhere, None, limit=limit)
        ctx.cache_dir = ctx.ffmpeg = nowhere
        argv = self.build_command(ctx.url, self.over({}), ctx)[2:]  # (without --ignore-config)
        proxy = next(arg for arg in argv if isinstance(arg, Secret))  # (its --config-locations)
        at = argv.index(proxy)
        ours = [*_args(proxy.text), *argv[: at - 1], *argv[at + 1 : argv.index("--")]]
        lines: list[list[str]] = []  # each one's options
        options = 0
        for line in text.split("\n"):
            lines.append([])
            with contextlib.suppress(ValueError):  # (half typed, say: the others are known)
                args = _args(line)
                options += sum(arg.startswith("-") for arg in args)
                if options > MANY:
                    return []
                _parsed(args)
                lines[-1] = args

        def makes(without: int, *more: str) -> dict[str, Any]:
            its = [arg for n, args in enumerate(lines) if n != without for arg in args]
            return _parsed([*its, *more])

        its = [number for number, args in enumerate(lines) if args]
        alone, together = makes(-1), makes(-1, *ours)
        return [n + 1 for n in its if makes(n) != alone and makes(n, *ours) == together]

    def score(self, url: str) -> int:
        if not is_web_url(url):
            return 0
        if is_direct_file_url(url):
            return 5
        if site_name(url) is None:
            return 10  # the generic extractor still finds embedded media
        return 80  # (as others that know a site: ``Registry`` says which goes first)

    def refuses(self, url: str) -> str | None:
        return None if is_web_url(url) else "yt-dlp only supports http(s) links"

    def knows_site(self, url: str) -> bool:
        return not is_direct_file_url(url) and site_name(url) is not None

    def works(self, url: str) -> bool:
        return ytdlp_works(url)

    def extracts(self, url: str) -> bool:
        return site_name(url) is not None

    def save_root(self, url: str) -> str:
        return safe_segment(site_name(url) or host_folder(url))

    def plugin_entries(self, config_dir: Path) -> dict[str, Path]:
        return plugin_entries(config_dir.joinpath(*self.plugin_folder))

    def _shared(self, options: dict[str, Any], ctx: RunContext, quality: bool = True) -> list[str]:
        """Options for listing, downloading and previews (which choose a format of their own)."""
        argv = [find_binary(self.binary), "--ignore-config"]
        # The user's plugins (yt-dlp's layout: <folder>/yt_dlp_plugins/extractor/…), beside
        # those of its default folders, but those fixed upstream. A folder that isn't there is an
        # error to yt-dlp.
        plugins = ctx.config_dir / "yt-dlp" / "plugins"
        if plugins.is_dir():
            given = given_plugins(self.id, plugins, plugin_entries, ctx.config_dir)
            argv += ["--plugin-dirs", str(given)]
        # The profile's proxy ("": Direct), in a config file of its own (a command line is
        # anyone's to read). yt-dlp takes its config files' options last to first, then
        # the command line's: listed first, it beats the user's config file. Some sites
        # check where a download comes from with their own proxy: the same one.
        proxy = ctx.proxy.url if ctx.proxy else ""
        settings = ["--proxy", proxy, "--geo-verification-proxy", proxy]
        if "referer" in own(options):  # (over both of theirs: see ``configured``)
            settings += ["--referer", options["referer"]]
            settings += ["--add-headers", f"Referer:{options['referer']}"]
        argv += ["--config-locations", Secret("proxy.conf", f"{shlex.join(settings)}\n")]
        for path in reversed(ctx.configs(self.config)):
            given = _with_video(path) if self._undoes_audio(options) else str(path)
            argv += ["--config-locations", given]
        argv.append("--no-playlist")  # (a video's link inside a playlist: the video)
        # (a clip's is a small one, whatever order the config files have them in)
        argv += _picked(options) if quality else ["--format-sort-reset"]
        if ctx.cookies:
            argv += ["--cookies", str(ctx.cookies)]
        if ctx.cache_dir:
            argv += ["--cache-dir", str(ctx.cache_dir / "yt-dlp")]
        if ctx.ffmpeg:
            argv += ["--ffmpeg-location", str(ctx.ffmpeg)]
        if ctx.proxy and not ctx.proxy.ffmpeg_can_use:
            # Keep HLS and DASH on yt-dlp's own downloader (live HLS is FFmpeg's regardless)
            argv += ["--downloader", "dash,m3u8:native"]
        return argv

    @staticmethod
    def _undoes_audio(options: dict[str, Any]) -> bool:
        """Whether a download is to be a video by its own word, where a config file has only the
        sound saved."""
        return bool(options.get("extract") and "quality" in own(options)) and (
            options["quality"] != "audio"
        )

    def _flat(self, options: dict[str, Any], ctx: RunContext, url: str) -> list[str]:
        """yt-dlp for what ``url`` has: a playlist's videos by their links alone. Of one with a
        password, what its page leads to isn't asked for either (``ytdlp_run``)."""
        argv = [*self._shared(options, ctx), "--flat-playlist"]
        return [sys.executable or "python3", "-I", str(_RUN), *argv[1:]] if _login(url) else argv

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = self._shared(options, ctx)
        argv += ["--newline", "--progress-delta", "0.5"]
        argv += ["--progress-template", f"download:{_mark(ctx)}{_PROGRESS}"]
        argv += ["--progress-template", f"postprocess:{_mark(ctx, 'pp')}{_POSTPROCESS}"]
        argv += ["--print", f"before_dl:{_mark(ctx, 'size')}{_EXPECTED}"]
        argv += ["--print", f"before_dl:{_mark(ctx, 'links')}{_LINKS}"]
        argv += ["--no-quiet"]  # (--print alone would quiet it)
        files = str(ctx.job_dir / _FILES)
        argv += ["--print-to-file", "after_move:%(id)s\t%(webpage_url)s\t%(filepath)s", files]

        argv += _added(options)
        argv += ["--parse-metadata", _EXT_FIXED]
        argv += _formats_apart(ctx.download_dir)
        if options["embed_thumbnail"]:
            argv += ["--parse-metadata", _THUMB_LEFT]
        argv += limit_rate(ctx)

        site = self.save_root(url)
        # Names are cut to fit file systems' 255 bytes, with room for ".f137.mp4.part".
        template = f"{site}/%(uploader,channel|Unknown).100B/{_NAMED}.%(ext)s"
        argv += ["-P", str(ctx.download_dir), "-o", template]
        if ctx.selection and ctx.selection[0].data is not None:
            return [*argv, *_playlist_of(ctx.selection, ctx, "selection.json")]
        if _login(url):  # (all of it, from its listing: never extracted anew, ``_cleaned``)
            return [*argv, *_listed(ctx)]
        return [*argv, *_link(url)]

    def lists_first(self, url: str) -> bool:
        """A link with a password: its downloads go by its listing alone (``_cleaned``)."""
        return _login(url) is not None

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item]:
        """Videos of a playlist or channel from a flat listing (fast; few details), or
        the single video. Nested playlists, such as a channel's tabs, are expanded once, as
        many at a time as its profile's lookups (a channel's playlists: hundreds). (Its one
        JSON document tells of none before it ends.) Of a link with a password, all of it is
        kept for its downloads too, the password taken out (``_cleaned``)."""
        login = _login(url)

        async def flat(target: str, further: bool = True) -> dict[str, Any]:
            argv = [*self._flat(options, ctx, target), "-J", *_link(target)]
            info = mended(json.loads(await run(argv)))
            if not login:
                return info
            info = _cleaned(info, login)
            if not _login(target) or info.get("_type") not in _ONWARD:
                return info
            # All that its page has is a link: to another on its server (once), or to a player of
            # another site's, which is asked for without the password
            if further and f"://{login}" in info["url"]:
                return await flat(info["url"], further=False)
            argv = [*self._shared(options, ctx), "--flat-playlist", "-J"]
            onward = Secret("link.json", json.dumps(_without(info, login)))
            return mended(json.loads(await run([*argv, *_LOAD, onward])))

        info = await flat(url)
        picture = options["quality"] != "audio"
        if "entries" not in info:
            if login:
                safefs.write(ctx.job_dir / _LISTED, ctx.job_dir, json.dumps(info))
            return [_item(info, picture=picture)]
        turns = asyncio.Semaphore(max(ctx.lookups, 1))

        expanded: list[dict[str, Any]] = []

        async def expand(entry: dict[str, Any]) -> list[dict[str, Any]]:
            ie_key = entry.get("ie_key")
            nested = ie_key and (
                ie_key == info.get("extractor_key") or ytdlp_returns_playlist(ie_key)
            )
            # (a page on the link's server, which yt-dlp would extract anew as it downloads,
            # what it found there saying the password: listed in full now, a video too)
            ours = login is not None and f"://{login}" in str(entry.get("url"))
            if (nested or ours) and entry.get("_type") in _ONWARD:
                async with turns:
                    listed = await flat(entry["url"])
                expanded.append(listed)
                if ours and "entries" not in listed:
                    return [listed]
                return list(filter(None, listed.get("entries") or ()))
            return [entry]

        # A channel's tabs (videos, shorts, live), or its playlists, in their order
        parts = await asyncio.gather(*map(expand, filter(None, info["entries"] or ())))
        entries = [entry for part in parts for entry in part]
        skip = ("entries", "requested_entries", "webpage_url", "original_url")
        # Without webpage_url, a failure can't make yt-dlp fall back to the whole playlist.
        header = {key: value for key, value in info.items() if key not in skip}
        if not header.get("title") and not _channel(header):
            for sub in expanded:
                if found_ch := _channel(sub):
                    header["channel"] = found_ch
                    break
        safefs.write(ctx.job_dir / _PLAYLIST, ctx.job_dir, json.dumps(header))
        if login:  # (a page further down than that: extracted anew without the password)
            entries = [_without(entry, login) for entry in entries]
            safefs.write(
                ctx.job_dir / _LISTED, ctx.job_dir, json.dumps(header | {"entries": entries})
            )
        return [_item(entry, data=entry, picture=picture) for entry in entries]

    def left_out(self, ctx: RunContext, said: list[str]) -> list[LeftOut]:
        """A playlist's videos from the page on that its site sent without them."""
        return [LeftOut("video", line, some=True) for line in said if _CUT_OFF.match(line)]

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """Each video's size, and its picture's (in the chosen quality), date and duration, from
        extracting it in full: a few seconds per video. And of those listed without them, their
        titles and pictures (some sites' playlists have only links)."""
        videos = [item for item in items if item.data is not None]
        if not videos or not (ctx.job_dir / _PLAYLIST).is_file():
            return None
        fields = (
            "playlist_index,filesize,filesize_approx,width,height,ext,"
            "duration,timestamp,upload_date,title,"
            "playlist_title,playlist_channel,playlist_uploader,channel,uploader"
        )
        if any(not item.thumb for item in videos):  # (YouTube's have theirs: dozens each)
            fields += ",thumbnail,thumbnails"
        argv = [*self._shared(options, ctx), "--print", f"%(.{{{fields}}})j"]

        def read(line: str) -> tuple[Item, dict[str, Any]] | None:
            try:
                info = mended(json.loads(line))
                item = videos[info["playlist_index"] - 1]  # the cut-down playlist's order
            except (ValueError, LookupError, TypeError):
                return None
            found = _item(info)
            details = {"size": found.size, "duration": found.duration, "date": found.date}
            if options["quality"] != "audio":
                details |= _sized(info) | ({"ext": found.ext} if found.ext else {})
            if found.titled and _untitled(item):  # (listed without its title)
                details["name"] = found.name
            if found.thumb and not item.thumb:  # (listed without its picture)
                details["thumb"] = found.thumb
            if title := info.get("playlist_title") or _channel(info):
                details["job_title"] = title
            return item, details

        return [*argv, *_playlist_of(videos, ctx, f"details-{videos[0].idx}.json")], read

    quick_title = True

    async def find_title(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> str | None:
        argv = [*self._flat(options, ctx, url), "-I", "1"]
        fields = "%(.{playlist_index,playlist_title,playlist_channel,playlist_uploader,title})j"
        out = await run([*argv, "--print", fields, *_link(url)])
        try:
            info = mended(json.loads(out.strip().split("\n")[0]))
        except ValueError:
            return None
        if info.get("playlist_index") is None:  # a video on its own: its own
            return info.get("title") or None
        return info.get("playlist_title") or _channel(info)  # (not its first video's)

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        if (playlist := _playlist(ctx)) is not None:  # a playlist's or channel's
            if title := playlist.get("title") or _channel(playlist):
                return title
            for item in items:
                if item.data and (title := item.data.get("playlist_title") or _channel(item.data)):
                    return title
            return items[0].name if len(items) == 1 and items[0].titled else None
        return items[0].name if len(items) == 1 else None  # a single video's

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        roots = (os.path.normpath(ctx.download_dir), os.path.realpath(ctx.download_dir))
        paths = list(saved)
        for *_, path in _lines(ctx):
            for top in roots:
                full = os.path.normpath(os.path.join(top, path))
                if full.startswith(os.path.join(top, "")):
                    paths.append(os.path.relpath(full, top))
                    break
        return common_folder(paths)

    def done_keys(self, ctx: RunContext) -> set[str]:
        return {key for line in _lines(ctx) for key in line[:2]}

    def newest_keys(self, ctx: RunContext) -> set[str]:
        lines = _lines(ctx)
        return set(lines[-1][:2]) if lines else set()

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        """Those its record has (files.tsv: the last file of each video, if it's there),
        keyed by their ids, as listings mostly have them (else by their links: ``aliases``),
        named from their files' names ("<title> [<id>].<ext>"); each can be downloaded again
        by its link alone. Those gone, by their ids (or links: chosen by them), the only names
        they have here: a retry tries them again (the whole link)."""
        lines = _lines(ctx)
        last = {video: (page, path) for video, page, path in lines}
        folders, items = Folders((path for *_, path in lines), ctx.download_dir), []
        for video, (page, path) in last.items():
            size = size_in(path, ctx.download_dir) if folders.is_file(path) else None
            if size is None:
                continue
            title = _title_of(video, path)
            data = {"_type": "url", "url": page, "id": video, "title": title}
            items.append(Item(video, title, size=size, done=True, data=data))
        if not items:
            return None
        gone = {key: why for key, why in self.gone_keys(ctx).items() if key not in last}
        return items + [Item(key, _gone_name(key), gone=why) for key, why in gone.items()]

    def aliases(self, ctx: RunContext) -> dict[str, str]:
        return {page: video for video, page, _ in _lines(ctx) if page != video}

    def names(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        keys, found = {item.key for item in items if _untitled(item)}, {}
        for video, page, path in _lines(ctx) if keys else ():
            for key in keys.intersection((video, page)):
                found[key] = _title_of(video, path)
        return found

    def paths(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        keys, found = {item.key for item in items}, {}
        saved = [(ours, path) for *ids, path in _lines(ctx) if (ours := keys.intersection(ids))]
        folders = Folders((path for _, path in saved), ctx.download_dir)
        for ours, path in saved:
            if folders.is_file(path):
                found |= dict.fromkeys(ours, path)
        return found

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """Of the videos listed, and of the one it was on (by their ids, as their files are
        named: links aren't), what it leaves of them (``_LEFT``; ``_LEFT_BESIDE``, of one not
        finished): in the folders that its videos went to, else in any of the link's site's (an
        uploader's: ``build_command``)."""
        on = [key for key in stats.get("downloading") or () if isinstance(key, str)]
        named = {_named_id(key): key for key in (*(i.key for i in items), *on) if "/" not in key}
        if not named:
            return {}
        root = ctx.download_dir  # (the folders its record names, in the downloads alone)
        folders = {os.path.dirname(path) for *_, path in _lines(ctx)}
        if not folders:
            site = root / self.save_root(ctx.url)
            with contextlib.suppress(OSError):
                listed = safefs.listed(site, root) or {}
                folders = {
                    str(site / name) for name, kind in listed.items() if kind == safefs.FOLDER
                }
        found: dict[str, list[str]] = {}
        begun = undone(root)
        for folder in folders:
            try:
                names = safefs.listed(Path(folder), root) or {}
            except OSError:
                continue
            for name in names:
                if not (match := _LEFT.search(name)):
                    match = _LEFT_BESIDE.fullmatch(name)
                    if not match or match["named"] not in begun:
                        continue
                if key := named.get(match["id"]):
                    found.setdefault(key, []).append(os.path.join(folder, name))
        return found

    def partial(self, ctx: RunContext, item: Item, state: JobState) -> str | None:
        """The file its progress says it's writing (``tmpfilename``: a format's ``.part``, say)."""
        on, writing = state.notes.get("writing") or ((), None)
        there = writing and safefs.is_file(Path(writing), ctx.download_dir)
        return writing if there and item.key in on else None

    def named(self, path: str, url: str, item: Item | None = None) -> str:
        """As it's written: a video is listed by its title."""
        return os.path.basename(path).removesuffix(".part")

    def previews(self, item: Item) -> bool:
        return True  # a video, or else what its extraction says

    def listed_as(self, item: Item, options: Mapping[str, Any]) -> tuple[str, str | None]:
        """A video is listed by its title. Its file's extension: as it was saved, once it's
        downloaded; with its sound alone saved, the format asked for, which yt-dlp converts it to
        (none: it's kept as it comes, not known till then); else as its lookup found."""
        audio = options["quality"] == "audio"
        kind = "audio" if audio else "video"
        if item.done and item.path and (suffix := os.path.splitext(item.path)[1][1:]):
            return kind, suffix.lower()
        if audio:
            given = options.get("audio_format")
            return kind, None if given in (None, IN_CONFIG) else given
        return kind, item.ext

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """The video's smallest format, from extracting it: None if it has no video (no
        format, or its sound alone); NoSourceNow if it has none of one file (streamed in parts
        alone, as its site has it for now), for its clips to be tried again later."""
        argv = [*self._shared(options, ctx, quality=False), "-f", _PREVIEW, "--print", _SOURCE]
        argv += _video(item, ctx, "preview")
        try:
            out = await run(argv)
        except UserError as exc:
            if "Requested format is not available" in str(exc):
                return None  # no format of a video, nor of its sound
            raise
        last = out.strip().split("\n")[-1]
        url, duration, protocol, vcodec, headers = [*last.split("\t", 4), "", "", "", ""][:5]
        if vcodec == "none":  # its sound alone: it has no video (else wv* had it)
            return None
        if not (protocol.startswith("http") and "dash" not in protocol):  # (as _PLAIN)
            raise NoSourceNow(f"no video of one file just now (streamed in parts: {protocol})")
        if not url.startswith(("http://", "https://")):
            return None
        try:
            length = float(duration)
        except ValueError:  # "NA"
            length = None
        try:
            return _media(url, json.loads(headers), ctx, length)
        except ValueError:
            return _media(url, None, ctx, length)

    async def stream_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> tuple[Media, str] | None:
        """The video's best single-file format with video and audio, as extracted by yt-dlp.
        Returns None if it has no video. Raises Unstreamable if its site serves it only in
        segments (HLS), or video and audio separately."""
        argv = [*self._shared(options, ctx, quality=False), "-f", _STREAM, "--print", _STREAMED]
        argv += _video(item, ctx, "stream")
        try:
            out = await run(argv)
        except UserError as exc:
            if "Requested format is not available" in str(exc):
                return None  # no video format
            raise
        last = out.strip().split("\n")[-1]
        url, protocol, vcodec, ext, headers = [*last.split("\t", 4), "", "", "", ""][:5]
        if "+" in protocol:
            raise Unstreamable("the site serves video and audio separately")
        if vcodec == "none":  # audio only
            return None
        if not (protocol.startswith("http") and "dash" not in protocol):  # the test of _PLAIN
            raise Unstreamable("the site serves this video in segments")
        if not url.startswith(("http://", "https://")):
            return None
        try:
            said = json.loads(headers)
        except ValueError:
            said = None
        return _media(url, said, ctx), ext.lower() if ext.isalnum() else ""

    async def as_downloaded(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> dict[str, int] | Media | None:
        """In the chosen quality, from extracting it: as its site says (some say how high it is
        alone, or nothing), else its file, unless it's streamed in parts."""
        if options["quality"] == "audio":
            return None
        argv = [*self._shared(options, ctx), "--print", _SIZED, *_video(item, ctx, "sized")]
        try:
            out = await run(argv)
        except UserError as exc:
            if "Requested format is not available" in str(exc):
                return None
            raise
        said, several, one = out.strip().split("\n")[-1].split("\t")
        if size := _sized(json.loads(said)):
            return size
        file = (json.loads(several) or [json.loads(one)])[0]  # (its picture's, then its sound's)
        if file.get("protocol") not in ("http", "https"):
            return None
        return _media(str(file.get("url")), file.get("http_headers"), ctx)

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """The file that the run on it is writing, where it has that from: one of its video's (its
        picture, say: ``.f137.mp4``) or its only one. None if it comes in parts."""
        on, writing = (state.notes.get("writing") if state else None) or ((), "")
        links = state.notes.get("links", []) if state and item.key in on else []
        name = os.path.basename(writing)
        its = [one for one in links if len(links) == 1 or f".f{one.get('format_id')}." in name]
        if not its or its[0].get("protocol") not in ("http", "https"):
            return None
        return _media(str(its[0].get("url")), its[0].get("http_headers"), ctx)

    def asks_with(
        self, item: Item, url: str, ctx: RunContext
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """The link's credentials, for a picture on its server (``credentials_on``)."""
        return credentials_on(url, ctx.url), {}

    def listed_source(self, item: Item, link: str = "") -> bool:
        # A playlist's video as its listing found it, its formats' links and all; not one listed
        # as a link to it (extracted anew each time). Nor the only one of a link, but of one with
        # a password (``_cleaned``)
        if item.data is None:
            return _login(link) is not None
        return item.data.get("_type", "video") == "video"

    def listed_link(self, item: Item, link: str = "") -> bool:
        # (that link too: its entry's what a run's given; of a link with a password, a single
        # video's too, its listing's copy: ``_cleaned``)
        return item.data is not None or _login(link) is not None

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith(mark := _mark(ctx)):
            finished = self._parse_progress(line[len(mark) :], state)
            if finished is not None:
                return f"[download] finished: {finished} bytes"
            return True
        if line.startswith(mark := _mark(ctx, "pp")):
            try:
                pp = json.loads(line[len(mark) :])
            except ValueError:
                return True
            name = pp.get("postprocessor") or ""
            if pp.get("status") == "started" and name != "Exec":  # (_formats_apart's, or last)
                state.step(_PP_STEPS.get(name, "Finishing"))
            return True
        if line.startswith((_APART, _BEGUN)):
            return True
        if line.startswith(mark := _mark(ctx, "size")):
            video, _, size = line[len(mark) :].rpartition(" ")
            if size.isdigit():  # else "NA"
                state.notes.setdefault("expected", {})[video] = int(size)
            return True
        if line.startswith(mark := _mark(ctx, "links")):
            several, _, one = line[len(mark) :].partition("\t")
            with contextlib.suppress(ValueError):
                state.notes["links"] = json.loads(several) or [json.loads(one)]
            return True
        if line.startswith("[download] Unable to resume"):  # all of the file sent again
            state.update(ranges=False)  # (paused, a file starts over: the card says so)
            return None
        if _LOOKING_UP.match(line):
            state.step(self.begins)
            return None
        if _SLEEPS.match(line):
            state.step("Waiting for site")
            return None
        if _RETRIES.match(line):
            state.step(SERVER_BUSY if "HTTP Error" in line else NO_ANSWER)
            return None
        state.left_out += self.left_out(ctx, [line])
        if line.startswith("dl-ui: FFmpeg would"):  # it stopped (see dlui.jail.ffmpeg)
            state.add_error(line.removeprefix("dl-ui: "))
            state.failed += 1
            return None
        if line.startswith("ERROR: "):
            error = _BOILERPLATE.sub("", line[len("ERROR: ") :])
            stopped = state.errors and state.errors[-1].startswith("FFmpeg would")
            if stopped and error.startswith("ffmpeg exited"):
                return None  # dl-ui's FFmpeg said why
            state.add_error(error)
            state.failed += 1
            video = _VIDEO_ERROR.match(error)
            if video and _is_gone(video["why"]):
                self.note_gone(state, ctx, _listed_key(video["id"], ctx), video["why"])
            elif key := _failed_video(video, state, ctx):  # this time: tried again
                self.note_failed(state, ctx, key, video["why"] if video else error)
        return None

    def _parse_progress(self, payload: str, state: JobState) -> int | None:
        """Update state; return the byte count when a file just finished."""
        try:
            progress, end = _decoder.raw_decode(payload)
            rest = payload[end:].lstrip()
            info = mended(_decoder.raw_decode(rest)[0]) if rest else {}
        except ValueError:
            return None
        done = progress.get("downloaded_bytes")
        total = progress.get("total_bytes") or progress.get("total_bytes_estimate")
        frag_i, frag_n = progress.get("fragment_index"), progress.get("fragment_count")
        # The file it is on: its formats add up (a video's, then its audio's), to the size
        # expected of them all if known; else its bar would start over at its audio.
        video, finished = info.get("id"), progress.get("status") == "finished"
        before = state.notes.get("formats", {}).get(video, 0)
        expected = state.notes.get("expected", {}).get(video)
        size = expected or (before + total if total else None)

        fraction = None
        if done is not None and size:
            fraction = min((before + done) / size, 1.0)
        elif frag_i and frag_n:
            fraction = min(frag_i / frag_n, 1.0)
        if finished and not expected:
            fraction = 1.0

        item = info.get("playlist_autonumber") or info.get("playlist_index")
        count = info.get("n_entries") or info.get("playlist_count")
        if fraction is not None:
            if item and count and count > 1:
                state.set_progress(100 * ((item - 1) + fraction) / count)
            else:
                state.set_progress(100 * fraction)

        playlist = bool(count and count > 1)
        # The job's title: in a playlist, the playlist's, never one of its videos' (one without
        # a title: its channel's, unless the job has one); a video on its own, its own.
        if info.get("playlist_index") is not None or count:
            state.set_title(info.get("playlist_title"))
            if not state.title:
                state.set_title(_channel(info))
        else:
            state.set_title(info.get("title"))
        on = [str(key) for key in (info.get("id"), info.get("original_url")) if key]
        if (writing := progress.get("tmpfilename")) and not finished:
            state.notes["writing"] = on, writing  # (where, for the file picker: partial)
        state.update(
            # The file it is on, as a listing knows it: by id, or else by URL.
            downloading=on,
            stage="downloading" if progress.get("status") == "downloading" else "downloaded",
            bytes_done=None if done is None else before + done,
            bytes_total=size,
            speed=round(progress["speed"]) if progress.get("speed") else None,
            eta=progress.get("eta"),
            item=item if playlist else None,
            items=count if playlist else None,
            current=info.get("title") if playlist else None,  # the video, in a playlist
            file_bytes=before + (done or 0),
            file_size=size,
        )
        if finished:
            state.notes["formats"] = {video: before + int(total or done or 0)}
            return int(total or done or 0)
        return None

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        for *_, path in _lines(ctx):
            state.add_file(path)
        return self.found_any(super().finish(returncode, state, ctx), state, ctx)

    def is_permanent(self, error: str) -> bool:
        """As every tool's; but not one that's for now, in words that others are for good in
        (YouTube's rate limit: "Video unavailable. … try again later")."""
        return not _LATER.search(error) and super().is_permanent(error)


def _picked(options: dict[str, Any]) -> list[str]:
    """The format that a download is to have by its own word, over what the config files say: in
    its listing and lookups too, so that what they find (a video's size, its picture's, its
    file's extension) is the download's."""
    its, quality = own(options), options["quality"]
    if not {"quality", "container"} & set(its):
        return []
    theirs = options.get("sort") or []  # (the config files' order)
    if quality == "audio":
        sound = ["-f", "ba/b", *(["--format-sort-reset"] if theirs else [])]
        return sound if "quality" in its else []
    # The size first: Best is the biggest there is (as 2160p is up to it), the format only between
    # those alike. Format first, Best in mp4 took a 1080p H.264 over a video's 2160p VP9, which
    # 2160p takes (and mp4 holds).
    sort = [] if quality == IN_CONFIG else ["res" if quality == "best" else f"res:{quality}"]
    sort += {"mp4": ["ext:mp4:m4a"], "webm": ["ext:webm:webm"]}.get(options["container"], [])
    argv = []
    if "quality" in its and options.get("format"):
        argv += ["-f", "bv*+ba/b"]  # (yt-dlp's own: over a config file's)
    if theirs:
        argv.append("--format-sort-reset")
        sort += [part for part in theirs if not _SIZE_OR_FORMAT.match(part)]
    if sort and sort != ["res"]:  # (Best in mkv: yt-dlp's own order, which is by size)
        argv += ["-S", ",".join(sort)]
    if "container" in its:
        argv += ["--merge-output-format", options["container"]]
    return argv


def _added(options: dict[str, Any]) -> list[str]:
    """What becomes of a download's files by its own word, over what the config files say."""
    its, argv = own(options), []

    def switch(name: str, *flags: str) -> None:
        if name in its:
            argv.extend(flags if options[name] else [f"--no-{flag[2:]}" for flag in flags])

    audio = options["quality"] == "audio"
    if audio:
        argv += ["-x"] if "quality" in its else []
        if "audio_format" in its:
            argv += ["--audio-format", options["audio_format"]]
    else:
        switch("subtitles", "--embed-subs", "--write-subs")
        if options["subtitles"]:
            theirs = options.get("langs")  # (the config files': others are added to them)
            if "sub_langs" in its or ("subtitles" in its and not theirs):
                langs = options["sub_langs"] or "en.*"
                argv += ["--sub-langs", f"-all,{langs}" if theirs else langs]
            if "subtitles" in its or "auto_subs" in its:
                argv.append("--write-auto-subs" if options["auto_subs"] else "--no-write-auto-subs")
        elif "subtitles" in its:
            argv.append("--no-write-auto-subs")
    switch("embed_metadata", "--embed-metadata")
    if options["embed_thumbnail"] and options["container"] == "webm" and not audio:
        argv.append("--no-embed-thumbnail")  # (webm can't hold one)
    else:
        switch("embed_thumbnail", "--embed-thumbnail")
    cuts = [f"cut_{category}" for category, *_ in _CUTS if f"cut_{category}" in its]
    if cuts := [f"{'' if options[cut] else '-'}{cut[4:]}" for cut in cuts]:
        argv += ["--sponsorblock-remove", ",".join(cuts)]
    return argv


# --- its config file ------------------------------------------------------------------------------


MANY = 1000  # options of a config, at most, to say which do nothing: with more, it takes seconds
_ALIAS = re.compile(r"--ali(as?)?(=|$)")  # (its parser takes the start of a name)


@functools.cache
def _parser() -> Any:
    from yt_dlp.options import create_parser

    return create_parser()


def _parsed(args: list[str], parser: Any = None) -> dict[str, Any]:
    """What yt-dlp makes of options, by its own parser."""
    if not parser:  # (one that's told of an alias has it from then on)
        parser = _parser.__wrapped__() if any(map(_ALIAS.match, args)) else _parser()
    try:
        return vars(parser.parse_args(args)[0])
    except (optparse.OptParseError, SystemExit) as exc:  # (SystemExit: --version, say)
        raise Refused(str(exc)) from None


def _args(text: str) -> list[str]:
    """A config file's options, as yt-dlp reads them."""
    return shlex.split(text, comments=True)


def _with_video(path: Path) -> Secret:
    """A config file without what has only the sound saved, which no other option undoes: ``-x``,
    or a preset that has it, however they're written."""
    kept: list[str] = []
    args, parser = _args(path.read_text("utf-8-sig", "replace")), _parser.__wrapped__()
    while args:
        for many in range(1, len(args) + 1):  # an option, with as many values as it takes
            with contextlib.suppress(Refused):
                kept += [] if _parsed(args[:many], parser)["extractaudio"] else args[:many]
                break
        else:  # (one that yt-dlp doesn't know)
            kept += args
        args = args[many:]
    return Secret(path.name, f"{shlex.join(kept)}\n")


def _choice(value: str | None, *choices: str) -> str | None:
    return value if value is None or value in choices else IN_CONFIG


def _mark(ctx: RunContext, of: str = "") -> str:
    """What starts a line of a download's that yt-dlp prints for dl-ui (its progress; ``of`` "pp":
    its postprocessing's, "size": a video's expected), among those it prints of a site's text (an
    error's, a format's name), which can't pose as one: they don't have the run's token."""
    return f"[dlui{f'-{of}' if of else ''} {ctx.token}] "


def plugin_entries(folder: Path) -> dict[str, Path]:
    """The packages in a yt-dlp plugins folder, as yt-dlp finds them there (``--plugin-dirs``): a
    folder holding ``yt_dlp_plugins``, or a .zip, .egg or .whl that does; by name."""
    found = {}
    with contextlib.suppress(OSError), os.scandir(folder) as entries:  # (none: not there)
        for entry in entries:
            with contextlib.suppress(OSError, zipfile.BadZipFile):
                name, ext = os.path.splitext(entry.name)
                if os.path.isdir(os.path.join(entry.path, _PLUGINS)):
                    found[entry.name] = folder / entry.name
                elif ext in (".zip", ".egg", ".whl") and entry.is_file():
                    with zipfile.ZipFile(entry.path) as packed:
                        held = packed.namelist()
                    if any(n.startswith(f"{_PLUGINS}/") for n in held):
                        found[name] = folder / entry.name
    return found


def _is_gone(why: str) -> bool:
    """Whether an error says that a video is gone for good: for everyone, however it's asked."""
    return bool(_GONE.search(why)) and not (_ELSEWHERE.search(why) or _LATER.search(why))


def _failed_video(video: re.Match[str] | None, state: JobState, ctx: RunContext) -> str | None:
    """The key of the video an error is about, as a listing has it (its id, or its link): the
    one it names, else the one it's on (a download's error names none). Of a job not listed,
    only the one it's on: another named may be the playlist's (its site's error), as may one
    no listed video has."""
    on = [str(key) for key in state.stats.get("downloading") or ()]
    keys = on if video is None or video["id"] in on else [_listed_key(video["id"], ctx)]
    if ctx.selection is not None:
        return next((item.key for item in ctx.selection if item.key in keys), None)
    return keys[0] if keys and keys[0] in on else None


def _listed_key(video: str, ctx: RunContext) -> str:
    """The key, as the run's chosen files have it, of the video an error names by its id: one
    chosen by its link (a feed's, say, listed without ids) by the id yt-dlp gives it then (its
    generic extractor's, as most sites' links end too). Else (of a run of everything) as named."""
    if ctx.selection is None or any(item.key == video for item in ctx.selection):
        return video
    for item in ctx.selection:
        if _generic_id((item.data or {}).get("url") or item.key) == video:
            return item.key
    return video


def _generic_id(link: str) -> str:
    """The id yt-dlp gives a video known only by its link: its last part, decoded, without
    its extension ("ep2" of ".../videos/ep2.mp4")."""
    name = urlparse(link).path.strip("/").split("/")[-1]
    return unquote(os.path.splitext(name)[0])


def _named_id(video: str) -> str:
    """A video's id as its files have it: cut to 40 bytes (``%(id).40B``)."""
    return video.encode()[:40].decode("utf-8", "ignore")


def _lines(ctx: RunContext) -> tuple[list[str], ...]:
    """The (id, webpage URL, path) lines that downloads have written."""
    return ctx.record(_FILES, _line)


def _line(line: bytes) -> list[str] | None:
    row = line.decode("utf-8", "replace").split("\t")
    return row if len(row) == 3 else None


def _playlist(ctx: RunContext) -> dict[str, Any] | None:
    """The playlist the job's listing found (without its entries); None if it found none (a
    single video), or it can't be read."""
    try:
        found = json.loads(safefs.read(ctx.job_dir / _PLAYLIST, ctx.job_dir) or "null")
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _link(*urls: str) -> list[str]:
    """yt-dlp's arguments for ``urls``: them, or, with credentials (``user:password@``) in any,
    a file of its own that has them (a command line is anyone's to read)."""
    if all(urlsplit(url).username is None for url in urls):
        return ["--", *urls]
    return ["--batch-file", Secret("link.txt", "".join(f"{url}\n" for url in urls))]


def _media(url: str, said: Any, ctx: RunContext, length: float | None = None) -> Media:
    """A file at ``url``, with the headers that yt-dlp asks for it with (``said``): what its site
    needs, not what yt-dlp says of itself, dl-ui's own asking for it; nor the link's password, which
    the page's link has as its Referer."""
    said = said if isinstance(said, dict) else {}
    sent = {str(k): str(v) for k, v in said.items() if not _ITS_OWN.match(f"{k}: {v}")}
    if login := _login(ctx.url):
        sent = _cleaned(sent, login)
    # (a link's credentials, which yt-dlp keeps in its videos' links: for its server, apart)
    return Media(without_credentials(url), sent, length, args=credentials_on(url, ctx.url))


def _login(url: str) -> str | None:
    """A link's ``user:password@``, as it's written (as yt-dlp keeps it in the links it finds
    there); None if it has none."""
    user = urlsplit(url).netloc.rpartition("@")[0]
    return f"{user}@" if user else None


def _cleaned(value: Any, login: str) -> Any:
    """What yt-dlp says of a link with a password (``login``: its ``user:password@``), with the
    password but where it signs in with it, in the links it fetches (``_FETCHED``). Its downloads
    go from that, never from the link: else what it finds on the link's page goes with the page's
    link as its Referer, password and all, to the server of each. (That's in a link to another
    site's player too, percent-encoded, for what asks for it.)"""
    said = re.compile(f"({_encoded('://')}){_encoded(login)}", re.I)

    def clean(value: Any, key: str | None = None) -> Any:
        if isinstance(value, dict):
            return {name: clean(each, name) for name, each in value.items()}
        if isinstance(value, list):
            return [clean(each, key) for each in value]
        if not isinstance(value, str):
            return value
        if key in _FETCHED:  # (but as it begins: who signs in)
            start = scheme.end() if (scheme := _SCHEME.match(value)) else 0
            return value[:start] + said.sub(r"\1", value[start:])
        value = said.sub(r"\1", value)  # (whatever is in it: an "@", say)
        if value.startswith(login):  # (its site's name: "user:password@host")
            value = value[len(login) :]
        return _CREDENTIALS.sub(r"\1", value)

    return clean(value)


def _encoded(text: str) -> str:
    """A pattern for ``text`` in a link: as it is, or percent-encoded, once or more (in a link
    that's in another's query, say)."""
    return "".join(
        f"(?:{re.escape(char)}|{''.join(f'%(?:25)*{byte:02X}' for byte in char.encode())})"
        for char in text
    )


def _without(info: dict[str, Any], login: str) -> dict[str, Any]:
    """What yt-dlp says of a page or a video, without the link's password if it's a link to one."""
    if info.get("_type") not in _ONWARD or f"://{login}" not in str(info.get("url")):
        return info
    return info | {"url": info["url"].replace(f"://{login}", "://")}


def _listed(ctx: RunContext) -> list[str]:
    """Options that load all of a link's listing, as it's kept for its downloads (``_LISTED``)."""
    path = ctx.job_dir / _LISTED
    if not safefs.is_file(path, ctx.job_dir):  # (listed by an older dl-ui: listed anew by Retry)
        raise UserError("The files were not listed")
    return [*_LOAD, str(path)]


def _playlist_of(items: list[Item], ctx: RunContext, name: str) -> list[str]:
    """Options that load the listed playlist, cut down to ``items`` (saved as ``name``);
    without the listed playlist (its file deleted), the items' own URLs."""
    if (playlist := _playlist(ctx)) is None:
        return _link(*(item.data.get("url") or item.key for item in items if item.data))
    playlist["entries"] = [item.data for item in items]
    if login := _login(ctx.url):  # (listed by an older dl-ui, maybe)
        playlist = _cleaned(playlist, login)
        playlist["entries"] = [_without(entry, login) for entry in playlist["entries"]]
    path = ctx.job_dir / name
    safefs.write(path, ctx.job_dir, json.dumps(playlist))
    return [*_LOAD, str(path)]


def _video(item: Item, ctx: RunContext, name: str) -> list[str]:
    """What yt-dlp is given of one listed video, to extract it (``name``: what for)."""
    if item.data is not None:
        return _playlist_of([item], ctx, f"{name}-{item.idx}.json")
    return _listed(ctx) if _login(ctx.url) else _link(ctx.url)  # the job's only one


def _thumb(info: dict[str, Any]) -> str | None:
    """A picture of the video: the smallest as big as pictures are kept, else the biggest
    of known size (yt-dlp makes up others, which may not be there), else the best."""
    thumbs = [t for t in info.get("thumbnails") or () if t.get("url")]
    sized = [(max(t.get("width") or 0, t.get("height") or 0), t["url"]) for t in thumbs]
    sized = [size for size in sized if size[0]]
    if big := [size for size in sized if size[0] >= _FIT]:
        return min(big)[1]
    if sized:
        return max(sized)[1]
    return thumbs[-1]["url"] if thumbs else info.get("thumbnail")  # best last


def _channel(info: dict[str, Any]) -> str | None:
    """A playlist's (or a video's) channel or uploader, as a title where it has none."""
    for key in ("playlist_channel", "playlist_uploader", "channel", "uploader"):
        if info.get(key):
            return str(info[key])
    return None


def _stand_in(info: dict[str, Any], key: str) -> str:
    """A name for a video listed without its title (some sites' playlists have only links):
    its id, else what follows its link's last "/" (but a trailing one), decoded, rather than
    all of it ("some-slug", "view.php?key=5f1b"). Its title comes later: with its size, or
    from its file (``names``)."""
    if info.get("id"):
        return key
    return unquote(key.rstrip("/").rsplit("/", 1)[-1]) or key


def _gone_name(key: str) -> str:
    """A name for a video its site no longer had, by its key: its id, or (one chosen by its
    link) its link's last part."""
    return _stand_in({}, key) if "://" in key else key


def _untitled(item: Item) -> bool:
    """Whether a video is named as it was listed without its title (by its link, before
    2.1: still, or as a migration named it since; or by a stand-in)."""
    data = item.data
    return (
        data is not None
        and not data.get("title")
        and (item.name == item.key or unquote(item.name) == _stand_in(data, item.key))
    )


def _title_of(video: str, path: str) -> str:
    """A video's title, as its file's name has it ("<title> [<id>].<ext>")."""
    stem = os.path.splitext(os.path.basename(path))[0]
    return stem.removesuffix(f" [{_named_id(video)}]") or stem  # (ids cut to 40 bytes)


def _sized(info: dict[str, Any]) -> dict[str, int]:
    """How big a video's picture is, in the format chosen, if its site says so both ways."""
    wide, high = info.get("width"), info.get("height")
    return {"width": int(wide), "height": int(high)} if wide and high else {}


def undone(download_dir: Path) -> Collection[str]:
    """The videos that yt-dlp has begun and not finished, as noted (``_formats_apart``): by their
    files' names, without what follows ("<title> [<id>]")."""
    with contextlib.suppress(OSError):
        return safefs.listed(download_dir / ".dl-ui" / FORMATS, download_dir) or ()
    return ()


def _formats_apart(download_dir: Path) -> list[str]:
    """Return options that note each video, from before anything of it is written till it's done
    (``undone``), and keep yt-dlp from continuing its partial file in another format. A video that
    comes as one file has the same name in every format, so it would end up as the start of one and
    the rest of another. The format is noted as the download begins, in dl-ui's own folder there
    (for 30 days, if it never ends), and a partial file of another one is deleted. (Formats to be
    merged are files of their own, named by them. The folder stays, empty: another video may be
    about to note its own there.)"""
    # (%% is a % once yt-dlp hands it to the shell: ${file%.*}, all but the file's last extension)
    notes = str(download_dir / ".dl-ui" / FORMATS).replace("%", "%%")
    folder = shlex.quote(notes)
    names = f'file=%(filepath,_filename)q; note={folder}/"$(basename "${{file%%.*}}")"'
    begins = (  # (no format in the note yet: an empty line, as the video was begun)
        f'{names}; was="$(cat "$note" 2>/dev/null)"; '
        '[ -z "$was" ] || [ "$was" = %(format_id)q ] || { rm -f "$file".part* "$file".ytdl; '
        "echo '[dl-ui] deleted the partial file, as it was of another format'; }; "
        f"mkdir -p {folder}; find {folder} -type f -mtime +30 -delete; "
        'printf %%s %(format_id)q >"$note"'
    )
    ends = f'{names}; rm -f "$note"; true'
    begun = ["--print-to-file", "video:", f"{notes}/{_NAMED}"]
    return [*begun, "--exec", f"before_dl:{begins}", "--exec", f"after_move:{ends}"]


def _item(info: dict[str, Any], data: dict[str, Any] | None = None, picture: bool = True) -> Item:
    """A listing item for a video (flat playlist entries lack most details); ``picture``: not of
    one whose sound alone is downloaded."""
    key = str(info.get("id") or info.get("url"))
    date = None
    if timestamp := info.get("timestamp") or info.get("release_timestamp"):
        date = datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")
    elif day := info.get("upload_date") or info.get("release_date"):
        date = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    size = info.get("filesize") or info.get("filesize_approx")
    thumb = _thumb(info)  # (a link's credentials, which yt-dlp keeps in links on its server: apart)
    # (a playlist's entry, listed by its link alone, says nothing of the format chosen)
    ext = info.get("ext") if picture and info.get("_type", "video") == "video" else None
    return Item(
        key=key,
        name=info.get("title") or _stand_in(info, key),
        titled=bool(info.get("title")),
        size=int(size) if size else None,
        duration=info.get("duration"),
        date=date,
        thumb=thumb and without_credentials(thumb),
        data=data,
        ext=ext if isinstance(ext, str) and ext.isalnum() else None,
        **(_sized(info) if picture else {}),
    )
