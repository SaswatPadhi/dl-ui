"""gallery-dl: image galleries and collections from ~300 sites."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from dlui.downloaders.base import Downloader, Item, JobState, RunContext, find_binary
from dlui.downloaders.matchers import gallerydl_category
from dlui.options import OptionSpec

_LOG_LINE = re.compile(r"^\[(?P<source>[^\]]+)\]\[(?P<level>\w+)\] (?P<message>.*)$")
_VIDEO_EXTS = "('mp4', 'webm', 'mkv', 'mov', 'm4v', 'avi', 'flv', 'wmv')"
# Items are matched by gallery-dl's "filename" (the name in the file's URL): the
# extension can change on download, when the content shows another file type.
# A listing prints one JSON line per file instead of downloading it.
_LISTING = (
    r"\fE (lambda d: std.json.dumps({'key': d['filename'], 'name': d['filename'] + '.'"
    r" + d['extension'], 'size': d.get('filesize') or d.get('file_size'), 'date': d.get('date'),"
    r" 'duration': d.get('duration')}, default=str) + chr(10))(locals())"
)
_DONE = "done.txt"  # in the job directory: the filename of each file downloaded or found


class GalleryDl(Downloader):
    id = "gallerydl"
    name = "gallery-dl"
    binary = "gallery-dl"
    homepage = "https://github.com/mikf/gallery-dl"
    description = "Image galleries and collections from X, Instagram, Reddit, Pixiv and more."
    can_list = True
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

    def _shared(self, options: dict[str, Any], ctx: RunContext) -> list[str]:
        """Options for both listing and downloading."""
        argv = [find_binary(self.binary), "--config-ignore"]
        user_config = ctx.config_dir / "gallery-dl" / "config.json"
        if user_config.is_file():
            argv += ["-c", str(user_config)]
        # gallery-dl keeps its own folder layout under /downloads
        argv += ["--no-colors", "-d", str(ctx.download_dir)]
        if options["range"]:
            argv += ["--range", options["range"].replace(" ", "")]
        if ctx.cookies:
            argv += ["--cookies", str(ctx.cookies)]
        if ctx.proxy is None:
            argv += ["-o", "proxy=null"]  # explicit Direct beats any config file
        else:
            argv += ["--proxy", ctx.proxy.url]
        return argv

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = self._shared(options, ctx)
        done = str(ctx.job_dir / _DONE)
        argv += [
            "--Print-to-file",
            "after:{filename}",
            done,
            "--Print-to-file",
            "skip:{filename}",
            done,
        ]
        if options["archive"]:
            argv += ["--download-archive", str(ctx.config_dir / "archive" / "gallery-dl.sqlite3")]
        conditions = [f"extension not in {_VIDEO_EXTS}"] if options["images_only"] else []
        if ctx.selection is not None:
            # In a config file: the chosen names can be longer than a command-line argument.
            names = ", ".join(map(repr, sorted({item.key for item in ctx.selection})))
            conditions.append(f"filename in {{{names}}}")  # a set literal: constant-time lookups
            chosen = ctx.job_dir / "selection.json"
            chosen.write_text(json.dumps({"image-filter": " and ".join(conditions)}), "utf-8")
            argv += ["-c", str(chosen)]
        elif conditions:
            argv += ["--filter", conditions[0]]
        return [*argv, "--", url]

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> list[Item]:
        argv = self._shared(options, ctx)
        if options["images_only"]:
            argv += ["--filter", f"extension not in {_VIDEO_EXTS}"]
        items = []
        for line in (await run([*argv, "--print", _LISTING, "--", url])).splitlines():
            try:
                info = json.loads(line)
            except ValueError:
                continue
            size = info["size"] if isinstance(info["size"], int) else None
            items.append(
                Item(info["key"], info["name"], size, info["duration"], _iso(info["date"]))
            )
        return items

    def done_keys(self, ctx: RunContext) -> set[str]:
        path = ctx.job_dir / _DONE
        return set(path.read_text("utf-8", "replace").splitlines()) if path.is_file() else set()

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
            if ctx.selection:  # the number of files is known
                handled = state.stats["files_done"] + state.stats["files_skipped"]
                state.set_progress(100 * handled / len(ctx.selection))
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


def _iso(text: str | None) -> str | None:
    """gallery-dl's dates ("2026-11-02 10:00:00", UTC) in ISO 8601."""
    try:
        return datetime.fromisoformat(text).isoformat() if text else None
    except ValueError:
        return None
