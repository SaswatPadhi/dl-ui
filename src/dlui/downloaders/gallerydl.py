"""gallery-dl: image galleries and collections from ~300 sites."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from dlui.downloaders.base import Downloader, JobState, RunContext, find_binary
from dlui.downloaders.matchers import gallerydl_category
from dlui.options import OptionSpec

_LOG_LINE = re.compile(r"^\[(?P<source>[^\]]+)\]\[(?P<level>\w+)\] (?P<message>.*)$")
_VIDEO_EXTS = "('mp4', 'webm', 'mkv', 'mov', 'm4v', 'avi', 'flv', 'wmv')"


class GalleryDl(Downloader):
    id = "gallerydl"
    name = "gallery-dl"
    binary = "gallery-dl"
    homepage = "https://github.com/mikf/gallery-dl"
    description = "Image galleries and collections from X, Instagram, Reddit, Pixiv and more."
    permanent_errors = re.compile(
        r"NotFoundError|Authentication|Authorization|AuthRequired|Unsupported URL"
        r"|FormatError|FilterError"
    )
    options = (
        OptionSpec(
            "range",
            "Range",
            "text",
            "",
            placeholder="all files",
            pattern=r"[\d\s,:\-]+",
            help="Which files to get, e.g. 1-50 or 5,10-20",
            max_length=60,
        ),
        OptionSpec("images_only", "Skip videos", "bool", False, advanced=True),
        OptionSpec(
            "archive",
            "Skip if downloaded before",
            "bool",
            False,
            advanced=True,
            help="Remember downloaded files in /config/archive/gallery-dl.sqlite3",
        ),
    )

    def score(self, url: str) -> int:
        return 80 if gallerydl_category(url) else 0

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = [find_binary(self.binary), "--config-ignore"]
        user_config = ctx.config_dir / "gallery-dl" / "config.json"
        if user_config.is_file():
            argv += ["-c", str(user_config)]
        # gallery-dl keeps its own folder layout under /downloads
        argv += ["--no-colors", "-d", str(ctx.download_dir)]
        if options["range"]:
            argv += ["--range", options["range"].replace(" ", "")]
        if options["images_only"]:
            argv += ["--filter", f"extension not in {_VIDEO_EXTS}"]
        if options["archive"]:
            argv += ["--download-archive", str(ctx.config_dir / "archive" / "gallery-dl.sqlite3")]
        if ctx.cookies:
            argv += ["--cookies", str(ctx.cookies)]
        if ctx.proxy is None:
            argv += ["-o", "proxy=null"]  # explicit Direct beats any config file
        else:
            argv += ["--proxy", ctx.proxy.url]
        argv += ["--", url]
        return argv

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if stream == "out":
            skipped = line.startswith("# ")
            path = line[2:] if skipped else line
            if not os.path.isabs(path):
                return None
            state.add_file(path)
            state.update(
                files_done=state.stats.get("files_done", 0) + (0 if skipped else 1),
                files_skipped=state.stats.get("files_skipped", 0) + (1 if skipped else 0),
                current=os.path.basename(path),
            )
            if state.title is None:
                # galleries: "<site>/<user>"; single files (e.g. directlink): the name
                try:
                    rel = os.path.relpath(os.path.dirname(path), ctx.download_dir)
                except ValueError:
                    rel = ""
                deep = rel and not rel.startswith("..") and len(Path(rel).parts) >= 2
                state.set_title(rel if deep else os.path.basename(path))
            return None
        match = _LOG_LINE.match(line)
        if match and match["level"] == "error":
            state.add_error(match["message"])
        return None
