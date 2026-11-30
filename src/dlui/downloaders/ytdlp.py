"""yt-dlp: video and audio from YouTube and ~1800 other sites."""

from __future__ import annotations

import json
import re
from typing import Any

from dlui.downloaders.base import (
    Downloader,
    JobState,
    Outcome,
    RunContext,
    find_binary,
    host_folder,
    is_direct_file_url,
    safe_segment,
)
from dlui.downloaders.matchers import site_name
from dlui.options import OptionSpec

# Sites where yt-dlp beats gallery-dl even when both have an extractor.
VIDEO_SITES = frozenset(
    """
    youtube vimeo twitch tiktok dailymotion soundcloud bandcamp bilibili niconico
    rumble odysee lbry streamable kick mixcloud peertube bitchute vk ted
    """.split()
)

_VIDEO_QUALITIES = ("best", "2160", "1440", "1080", "720", "480")

_PROGRESS = (
    "download:[dlui] "
    "%(progress.{status,downloaded_bytes,total_bytes,total_bytes_estimate,"
    "speed,eta,fragment_index,fragment_count})j "
    "%(info.{id,title,playlist_index,playlist_autonumber,n_entries,playlist_count})j"
)
_POSTPROCESS = "postprocess:[dlui-pp] %(progress.{status,postprocessor})j"

_PP_STAGES = {
    "Merger": "merging",
    "ExtractAudio": "extracting audio",
    "EmbedThumbnail": "embedding thumbnail",
    "FFmpegMetadata": "writing metadata",
    "Metadata": "writing metadata",
    "EmbedSubtitle": "embedding subtitles",
    "SponsorBlock": "removing sponsors",
    "ModifyChapters": "removing sponsors",
    "MoveFiles": "moving files",
}

_decoder = json.JSONDecoder()
# yt-dlp appends bug-report instructions to many errors; they don't help here.
_BOILERPLATE = re.compile(r";?\s*please report this issue on https://github\.com/yt-dlp.*$", re.I)


class YtDlp(Downloader):
    id = "ytdlp"
    name = "yt-dlp"
    binary = "yt-dlp"
    homepage = "https://github.com/yt-dlp/yt-dlp"
    description = "Video and audio from YouTube and ~1800 other sites."
    permanent_errors = re.compile(
        r"Unsupported URL|not a valid URL|video unavailable|video is (?:private|unavailable)"
        r"|private video|has been removed|members[- ]only|copyright|terminated"
        r"|not available in your country|confirm your age|Requested format is not available",
        re.I,
    )
    options = (
        OptionSpec(
            "quality",
            "Quality",
            "select",
            "1080",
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
            "mp4",
            choices=(("mp4", "mp4"), ("mkv", "mkv"), ("webm", "webm")),
            show_if={"quality": _VIDEO_QUALITIES},
        ),
        OptionSpec(
            "audio_format",
            "Format",
            "select",
            "m4a",
            choices=(("m4a", "m4a"), ("mp3", "mp3"), ("opus", "opus"), ("flac", "flac")),
            show_if={"quality": ("audio",)},
        ),
        OptionSpec(
            "playlist",
            "Full playlist",
            "bool",
            False,
            help="For a video inside a playlist, download the whole playlist",
        ),
        OptionSpec(
            "subtitles",
            "Subtitles",
            "bool",
            False,
            help="Download and embed subtitles",
            show_if={"quality": _VIDEO_QUALITIES},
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
        OptionSpec("embed", "Embed metadata & thumbnail", "bool", True, advanced=True),
        OptionSpec(
            "sponsorblock",
            "Cut sponsor segments",
            "bool",
            False,
            advanced=True,
            help="YouTube only, using SponsorBlock",
        ),
        OptionSpec(
            "archive",
            "Skip if downloaded before",
            "bool",
            False,
            advanced=True,
            help="Remember downloaded IDs in /config/archive/yt-dlp.txt",
        ),
        OptionSpec(
            "rate_limit",
            "Max speed",
            "text",
            "",
            advanced=True,
            placeholder="e.g. 5M",
            pattern=r"\d+(\.\d+)?[KMG]?",
        ),
    )

    def score(self, url: str) -> int:
        if is_direct_file_url(url):
            return 5
        site = site_name(url)
        if site is None:
            return 10  # the generic extractor still finds embedded media
        return 90 if site in VIDEO_SITES else 70

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = [find_binary(self.binary), "--ignore-config"]
        user_config = ctx.config_dir / "yt-dlp" / "config"
        if user_config.is_file():
            argv += ["--config-locations", str(user_config)]

        argv += ["--newline", "--progress-delta", "0.5"]
        argv += ["--progress-template", _PROGRESS, "--progress-template", _POSTPROCESS]
        argv += ["--print-to-file", "after_move:filepath", str(ctx.job_dir / "files.txt")]
        argv.append("--yes-playlist" if options["playlist"] else "--no-playlist")

        quality = options["quality"]
        audio = quality == "audio"
        if audio:
            argv += ["-f", "ba/b", "-x", "--audio-format", options["audio_format"]]
        else:
            container = options["container"]
            sort = [] if quality == "best" else [f"res:{quality}"]
            if container == "mp4":
                sort.append("ext:mp4:m4a")
            elif container == "webm":
                sort.append("ext:webm:webm")
            if sort:
                argv += ["-S", ",".join(sort)]
            argv += ["--merge-output-format", container]
            if options["subtitles"]:
                langs = options["sub_langs"] or "en.*"
                argv += ["--write-subs", "--sub-langs", langs, "--embed-subs"]

        if options["embed"]:
            argv.append("--embed-metadata")
            # webm can't hold an embedded thumbnail
            if audio or options["container"] != "webm":
                argv.append("--embed-thumbnail")
        if options["sponsorblock"]:
            argv += ["--sponsorblock-remove", "sponsor"]
        if options["archive"]:
            argv += ["--download-archive", str(ctx.config_dir / "archive" / "yt-dlp.txt")]
        if options["rate_limit"]:
            argv += ["--limit-rate", options["rate_limit"]]
        if ctx.cookies:
            argv += ["--cookies", str(ctx.cookies)]

        if ctx.proxy is None:
            argv += ["--proxy", ""]  # explicit Direct beats any config file
        else:
            argv += ["--proxy", ctx.proxy.url]
            if ctx.proxy.is_socks:
                # ffmpeg can't speak SOCKS; keep HLS/DASH on yt-dlp's own downloader
                argv += ["--downloader", "dash,m3u8:native"]

        site = safe_segment(site_name(url) or host_folder(url))
        template = f"{site}/%(uploader,channel|Unknown)s/%(title)s [%(id)s].%(ext)s"
        argv += ["-P", str(ctx.download_dir), "-o", template, "--", url]
        return argv

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if line.startswith("[dlui] "):
            finished = self._parse_progress(line[len("[dlui] ") :], state)
            if finished is not None:
                return f"[download] finished: {finished} bytes"
            return True
        if line.startswith("[dlui-pp] "):
            try:
                pp = json.loads(line[len("[dlui-pp] ") :])
            except ValueError:
                return True
            name = pp.get("postprocessor") or ""
            if pp.get("status") == "started":
                state.update(stage=_PP_STAGES.get(name, "post-processing"))
            return True
        if line.startswith("ERROR: "):
            state.add_error(_BOILERPLATE.sub("", line[len("ERROR: ") :]))
        return None

    def _parse_progress(self, payload: str, state: JobState) -> int | None:
        """Update state; return the byte count when a file just finished."""
        try:
            progress, end = _decoder.raw_decode(payload)
            rest = payload[end:].lstrip()
            info = _decoder.raw_decode(rest)[0] if rest else {}
        except ValueError:
            return None
        done = progress.get("downloaded_bytes")
        total = progress.get("total_bytes") or progress.get("total_bytes_estimate")
        frag_i, frag_n = progress.get("fragment_index"), progress.get("fragment_count")

        fraction = None
        if done is not None and total:
            fraction = min(done / total, 1.0)
        elif frag_i and frag_n:
            fraction = min(frag_i / frag_n, 1.0)
        if progress.get("status") == "finished":
            fraction = 1.0

        item = info.get("playlist_autonumber") or info.get("playlist_index")
        count = info.get("n_entries") or info.get("playlist_count")
        if fraction is not None:
            if item and count and count > 1:
                state.set_progress(100 * ((item - 1) + fraction) / count)
            else:
                state.set_progress(100 * fraction)

        state.set_title(info.get("title"))
        state.update(
            stage="downloading" if progress.get("status") == "downloading" else "downloaded",
            bytes_done=done,
            bytes_total=total,
            speed=round(progress["speed"]) if progress.get("speed") else None,
            eta=progress.get("eta"),
            item=item if count and count > 1 else None,
            items=count if count and count > 1 else None,
        )
        if progress.get("status") == "finished":
            return int(total or done or 0)
        return None

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        listing = ctx.job_dir / "files.txt"
        if listing.is_file():
            for line in listing.read_text("utf-8", "replace").splitlines():
                if line.strip():
                    state.add_file(line.strip())
        return super().finish(returncode, state, ctx)
