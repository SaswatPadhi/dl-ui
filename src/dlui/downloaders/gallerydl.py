"""gallery-dl: image galleries and collections from ~300 sites."""

from __future__ import annotations

import asyncio
import contextlib
import glob
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from dlui.downloaders.base import (
    Details,
    Downloader,
    Item,
    JobState,
    Media,
    RunContext,
    fetch_args,
    find_binary,
    limit_rate,
)
from dlui.downloaders.matchers import gallerydl_category
from dlui.options import OptionSpec

_LOG_LINE = re.compile(r"^\[(?P<source>[^\]]+)\]\[(?P<level>\w+)\] (?P<message>.*)$")
# The downloader warns why a file fails, try by try ("… (2/5)"); the error that
# follows only names the file.
_ATTEMPT = re.compile(r" \(\d+/\d+\)$")
# Album folders are named "<id> <title>", e.g. "72157720123456789 My photos" on Flickr.
_ID_PREFIX = re.compile(r"^\d{5,} (?=\S)")
_FAILED = "Failed to download"
_FAILED_KEY = "[dlui-failed] "  # printed at the error event: the key of the file that failed
# Causes that make a file gone for good: the site answered 404 or 410, or sent a placeholder
# instead of it ("Invalid response": Imgur's "removed" picture, Kemono's "not found", …).
_GONE = re.compile(r"'((?:404|410) [^']*)' for |(Invalid response)$")
# A file is identified by where gallery-dl saves it, relative to the downloads folder
# and without the extension (which can change on download, when the content shows
# another file type). Different files with the same name land in different folders;
# files that land on the same path are one file to gallery-dl as well.
_KEY = (
    "std.os.path.splitext(_path.directory + _path.build_filename(locals()))[0]"
    "[len(_path.basedirectory):]"
)
# Metadata in which sites give a file a small picture of its own (see _preview).
_PREVIEW_KEYS = (
    *("display_url", "media_asset", "preview", "sample", "thumbs", "preview_url"),
    *("preview_width", "preview_height", "sample_url", "sample_width", "sample_height"),
    *("preview_file_url", "thumbnail_url", "thumbnail", "thumb", "poster"),
    *("farm", "server", "secret", "id", "path"),
)
# A listing prints one JSON line per file instead of downloading it.
_LISTING = (
    r"\fE (lambda d, _path: std.json.dumps({'path': (_path.directory + _path.build_filename(d))"
    r"[len(_path.basedirectory):], 'url': d.get('_url'), 'size': d.get('filesize') or"
    r" d.get('file_size'), 'date': d.get('date'), 'duration': d.get('duration'),"
    r" 'image': d['extension'].lower() in exts_image,"
    r" 'video': d['extension'].lower() in exts_video,"
    f" 'meta': {{k: d[k] for k in {_PREVIEW_KEYS!r} if k in d}}}},"
    r" default=str) + chr(10))(locals(), _path)"
)
# Smaller sizes of a file at its own URL, on sites that serve them: about as big as pictures
# are kept (thumbs.SIZE) or the next size up, but 4chan's (250 px at most, all it has).
_SMALLER = (
    (r"^(https://pbs\.twimg\.com/media/[^?]+\?format=\w+&name=)\w+$", r"\1small"),
    (
        r"^https://i\.pximg\.net/img-original/(img/.+)\.\w+$",
        r"https://i.pximg.net/img-master/\1_master1200.jpg",
    ),
    (r"^(https://\d+\.media\.tumblr\.com/.+/)s\d+x\d+(/[^/]+)$", r"\1s640x960\2"),
    (r"^https://i\.imgur\.com/(\w{5,7})\.\w+$", r"https://i.imgur.com/\1l.jpg"),
    (r"^https://i\.4cdn\.org/(\w+)/(\d+)\.\w+$", r"https://i.4cdn.org/\1/\2s.jpg"),
)
_SMALLER = tuple((re.compile(pattern), size) for pattern, size in _SMALLER)
_BLOB = re.compile(r"/xrpc/com\.atproto\.sync\.getBlob\?did=([^&]+)&cid=(\w+)$")  # Bluesky
_FIT = 720  # pixels on the longer side: as big as pictures are kept (thumbs.SIZE)
_DONE = "done.txt"  # in the job directory: the key of each file downloaded or found
_VIDEOS = frozenset("mp4 m4v mov webm mkv ogv flv avi wmv".split())  # gallery-dl's exts_video


class GalleryDl(Downloader):
    id = "gallerydl"
    name = "gallery-dl"
    binary = "gallery-dl"
    homepage = "https://github.com/mikf/gallery-dl"
    description = "Image galleries and collections from X, Instagram, Reddit, Pixiv and more."
    can_list = True
    permanent_errors = re.compile(
        r"NotFoundError|Authentication|Authorization|AuthRequired|Unsupported URL"
        r"|FormatError|FilterError|File name too long"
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
            "rate_limit",
            "Max speed",
            "text",
            "",
            advanced=True,
            placeholder="e.g. 5M",
            pattern=r"\d+(\.\d+)?[KMGkmg]?",
        ),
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
        # gallery-dl's defaults, which the keys and the listing rely on
        argv += ["-o", "metadata-path=_path", "-o", "metadata-url=_url"]
        if options["range"]:
            argv += ["--range", options["range"].replace(" ", "")]
        if ctx.cookies:
            argv += ["--cookies", str(ctx.cookies)]
        if ctx.user_agent:
            argv += ["--user-agent", ctx.user_agent]
        if ctx.cache_dir:
            argv += ["-o", f"cache.file={ctx.cache_dir / 'gallery-dl.sqlite3'}"]
        if ctx.proxy is None:
            argv += ["-o", "proxy=null"]  # explicit Direct beats any config file
        else:
            argv += ["--proxy", ctx.proxy.url]
        # Some sites' videos go to yt-dlp, which gallery-dl gives its proxy; its geo checks
        # and its FFmpeg keep to it too, whatever the config file says.
        ytdl = {"geo_verification_proxy": ctx.proxy.url if ctx.proxy else ""}
        if ctx.ffmpeg:
            ytdl["ffmpeg_location"] = str(ctx.ffmpeg)
        if ctx.proxy and not ctx.proxy.ffmpeg_can_use:
            ytdl["external_downloader"] = '{"dash": "native", "m3u8": "native"}'
        for key, value in ytdl.items():
            argv += ["-o", f"downloader.ytdl.raw-options.{key}={value}"]
        return argv

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = self._shared(options, ctx)
        done, key = str(ctx.job_dir / _DONE), rf"\fE {_KEY} + chr(10)"
        argv += ["--Print-to-file", f"after:{key}", done, "--Print-to-file", f"skip:{key}", done]
        argv += ["--Print", rf"prepare:\fE '[dlui] ' + {_KEY} + chr(10)"]  # the file it is on
        argv += ["--Print", rf"error:\fE '{_FAILED_KEY}' + {_KEY} + chr(10)"]
        if options["archive"]:
            argv += ["--download-archive", str(ctx.config_dir / "archive" / "gallery-dl.sqlite3")]
        argv += limit_rate(options["rate_limit"])
        conditions = ["extension not in exts_video"] if options["images_only"] else []
        if ctx.selection is not None:
            conditions.append(f"{_KEY} in {_literal({item.key for item in ctx.selection})}")
        elif gone := self.gone_keys(ctx):  # (the chosen files leave them out already)
            conditions.append(f"{_KEY} not in {_literal(gone)}")
        if conditions:  # in a config file: the keys can be longer than a command line
            chosen = ctx.job_dir / "selection.json"
            chosen.write_text(json.dumps({"image-filter": " and ".join(conditions)}), "utf-8")
            argv += ["-c", str(chosen)]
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
            argv += ["--filter", "extension not in exts_video"]
        files: dict[str, dict[str, Any]] = {}  # by key: the first of the files saved alike
        for line in (await run([*argv, "--print", _LISTING, "--", url])).splitlines():
            try:
                info = json.loads(line)
            except ValueError:
                continue
            files.setdefault(os.path.splitext(info["path"])[0], info)
        # Names are shown from the folder that all files share, so that "001.jpg"
        # of one chapter can be told from "001.jpg" of another.
        folders = [os.path.dirname(info["path"]) for info in files.values()]
        common = os.path.commonpath(folders) if all(folders) else ""
        start = len(common) + 1 if common else 0
        saved = await asyncio.to_thread(_saved, ctx.download_dir, files)
        previews = {key: _preview(info, url) for key, info in files.items()}
        owners: dict[str | None, set[str]] = {}
        for key, preview in previews.items():
            owners.setdefault(preview, set()).add(files[key]["url"])
        return [
            Item(
                key,
                info["path"][start:],
                size=info["size"] if isinstance(info["size"], int) else saved.get(key),
                duration=info["duration"],
                date=_iso(info["date"]),
                url=info["url"],
                # A preview of several files is their post's: the picture itself, then.
                thumb=previews[key] if len(owners[previews[key]]) == 1 else _itself(info),
                done=key in saved,
            )
            for key, info in files.items()
        ]

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """HEAD requests for the sizes, a few at a time."""
        files = [item for item in items if (item.url or "").startswith(("http://", "https://"))]
        if not files:
            return None
        # A config file holds any number of URLs. JSON's quotes are curl's as well.
        urls = "".join(
            f'url = {json.dumps(f.url, ensure_ascii=False)}\noutput = "/dev/null"\n' for f in files
        )
        (ctx.job_dir / "sizes.curlrc").write_text(urls, "utf-8")
        argv = [*fetch_args(ctx), "--head", "--parallel", "--parallel-max", "4"]
        argv += ["--write-out", "%{urlnum}\t%{http_code}\t%header{content-length}\n"]

        def read(line: str) -> tuple[Item, dict[str, Any]] | None:
            num, status, length = [*line.split("\t"), "", ""][:3]
            if num.isdigit() and int(num) < len(files) and status[:1] == "2" and length.isdigit():
                return files[int(num)], {"size": int(length)}
            return None

        return [*argv, "-K", str(ctx.job_dir / "sizes.curlrc")], read

    async def find_title(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> str | None:
        argv = [*self._shared(options, ctx), "--range", "1", "--print", _LISTING, "--", url]
        for line in (await run(argv)).splitlines():
            try:
                path = json.loads(line)["path"]
            except (ValueError, KeyError, TypeError):
                continue
            return _folder_title(os.path.dirname(path)) or os.path.basename(path)
        return None

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        folders = [os.path.dirname(item.key) for item in items]
        common = os.path.commonpath(folders) if all(folders) else ""
        return _folder_title(common) or (items[0].name if len(items) == 1 else None)

    def done_keys(self, ctx: RunContext) -> set[str]:
        path = ctx.job_dir / _DONE  # one key a line: names can hold other line breaks
        lines = path.read_text("utf-8", "replace").split("\n") if path.is_file() else []
        return set(lines) - {""}

    def sizes(self, ctx: RunContext, items: list[Item]) -> dict[str, int]:
        found = {}
        for item in items:
            stem = str(ctx.download_dir / item.key)
            path = f"{stem}{os.path.splitext(item.name)[1]}"  # its name has the extension
            if not os.path.isfile(path):  # saved with another, as its content showed
                saved = glob.glob(f"{glob.escape(stem)}.*")
                path = next((p for p in saved if not p.endswith(".part")), "")
            with contextlib.suppress(OSError):
                found[item.key] = os.path.getsize(path)
        return found

    def previews(self, item: Item) -> bool:
        video = os.path.splitext(item.name)[1][1:].lower() in _VIDEOS
        return video and _web(item.url)

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """The file itself, at its listed URL."""
        return Media(item.url, duration=item.duration) if self.previews(item) else None

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if stream == "out" and line.startswith("[dlui] "):
            key = line[len("[dlui] ") :]
            state.update(downloading=[key])
            if state.title is None and (title := _folder_title(os.path.dirname(key))):
                state.set_title(title)  # as soon as the first file starts
            return True
        if stream == "out" and line.startswith(_FAILED_KEY):
            state.notes.setdefault("failed", []).append(line[len(_FAILED_KEY) :])
            self._pair(state, ctx)
            return True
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
            if not skipped:  # its bytes (see poll for the speed)
                with contextlib.suppress(OSError):
                    size = os.path.getsize(path)
                    state.update(bytes_done=state.stats.get("bytes_done", 0) + size)
            if ctx.selection:  # the number of files is known
                handled = state.stats["files_done"] + state.stats["files_skipped"]
                state.set_progress(100 * handled / len(ctx.selection))
            if state.title is None:
                try:
                    folder = os.path.relpath(os.path.dirname(path), ctx.download_dir)
                except ValueError:  # on another drive
                    folder = ""
                state.set_title(_folder_title(folder) or os.path.basename(path))
            return None
        match = _LOG_LINE.match(line)
        if not match or match["level"] not in ("warning", "error"):
            return None
        message = _ATTEMPT.sub("", match["message"])
        downloader = match["source"].startswith("download")
        if match["level"] == "warning":
            if downloader:  # why a file fails, if it does
                state.add_error(message)
                # A placeholder sent instead of a file ("Invalid response") means that it was
                # removed, unless the site's extractor said why just before (maintenance).
                state.notes["cause"] = message, bool(state.notes.get("site_warned"))
            state.notes["site_warned"] = not downloader
            return None
        state.failed += 1
        if not message.startswith(_FAILED):
            state.add_error(message)
            return None
        cause, explained = state.notes.pop("cause", ("", False))
        state.add_error(f"{message}: {cause}" if cause else message)  # "…: '404 Not Found' for …"
        gone = None if explained else _GONE.match(cause)
        state.notes.setdefault("whys", []).append(gone and (gone[1] or "Removed"))
        self._pair(state, ctx)
        return None

    def poll(self, state: JobState, ctx: RunContext) -> None:
        """How far it is with the file it is on, and how fast it goes. gallery-dl prints
        nothing until a file is done, but writes it to "<file>.part" meanwhile; its size is
        the listed one."""
        growing = 0  # bytes of the file it is on, so far
        if key := next(iter(state.stats.get("downloading") or ()), None):
            part = state.notes.get("part")
            if not part or part[0] != key:
                state.update(file_bytes=0, file_size=None)
            if not part or part[0] != key or part[1] is None:  # unlisted: until it shows up
                part = state.notes["part"] = (key, *_part_file(key, ctx))
            if part[1]:
                with contextlib.suppress(OSError):  # not begun, or done
                    growing = os.path.getsize(part[1])
                    state.update(file_bytes=growing, file_size=part[2])
        # The speed: of the bytes done and coming, smoothed. A file done whose bytes don't
        # count yet (its line not read) counts from where it was, next time.
        now, moved = time.monotonic(), state.stats.get("bytes_done", 0) + growing
        last = state.notes.get("moved")
        if last and moved < last[1]:
            return
        state.notes["moved"] = now, moved
        if last and now > last[0]:
            rate, speed = (moved - last[1]) / (now - last[0]), state.stats.get("speed")
            state.update(speed=round(rate if speed is None else 0.7 * speed + 0.3 * rate))

    def _pair(self, state: JobState, ctx: RunContext) -> None:
        """Pair the files that failed (their keys, printed at the error event) with why (from
        the log), in order: each failure has one of both, though on two streams."""
        keys, whys = state.notes.get("failed", []), state.notes.get("whys", [])
        while keys and whys:
            key, why = keys.pop(0), whys.pop(0)
            if why:
                self.note_gone(state, ctx, key, why)


def _part_file(key: str, ctx: RunContext) -> tuple[str | None, int | None]:
    """Where gallery-dl writes a file while it downloads it, and the file's listed size."""
    for item in ctx.selection or ():
        if item.key == key:  # its name has the extension
            return f"{ctx.download_dir / key}{os.path.splitext(item.name)[1]}.part", item.size
    found = glob.glob(f"{glob.escape(str(ctx.download_dir / key))}.*.part")
    return (found[0] if found else None), None


def _literal(keys: Iterable[str]) -> str:
    """A Python set literal of ``keys``, for filters: constant-time lookups."""
    return "{" + ", ".join(map(repr, sorted(keys))) + "}"


def _folder_title(folder: str) -> str | None:
    """A gallery's name from its folder: "someone" of "twitter/someone", "My photos" of
    "flickr/someone/Albums/72157720123456789 My photos". None for folders of the site
    alone (such as "directlink") or outside the downloads."""
    parts = Path(folder).parts
    return _ID_PREFIX.sub("", parts[-1]) if len(parts) >= 2 and parts[0] != ".." else None


def _saved(download_dir: Path, keys: Iterable[str]) -> dict[str, int]:
    """The files that are in the downloads folder already: their sizes by key."""
    folders: dict[str, dict[str, int]] = {}  # each one's files: sizes by name sans extension
    found = {}
    for key in keys:
        folder, name = os.path.split(key)
        if folder not in folders:
            try:
                with os.scandir(download_dir / folder) as files:
                    sizes = {
                        os.path.splitext(f.name)[0]: f.stat().st_size for f in files if f.is_file()
                    }
            except OSError:
                sizes = {}
            folders[folder] = sizes
        if name in folders[folder]:
            found[key] = folders[folder][name]
    return found


def _preview(info: dict[str, Any], page: str) -> str | None:
    """A small picture of a listed file, where its site offers one (a smaller size at its
    own URL, or a preview in its metadata); else the file itself, if it is a picture."""
    url, meta = info["url"] or "", info.get("meta") or {}
    for pattern, size in _SMALLER:
        if pattern.match(url):
            return pattern.sub(size, url)
    if match := _BLOB.search(url):  # Bluesky
        did, cid = match.groups()
        if info.get("video"):
            return f"https://video.bsky.app/watch/{quote(did, safe='')}/{cid}/thumbnail.jpg"
        return f"https://cdn.bsky.app/img/feed_thumbnail/plain/{did}/{cid}@jpeg"
    if {"farm", "server", "secret", "id"} <= meta.keys():  # Flickr
        return f"https://live.staticflickr.com/{meta['server']}/{meta['id']}_{meta['secret']}_z.jpg"
    if meta.get("thumbnail") is True and str(meta.get("path")).startswith("/"):  # Kemono
        host = (urlsplit(page).hostname or "").removeprefix("www.")
        return f"https://img.{host}/thumbnail/data{meta['path']}"
    if fitting := _fitting(_sizes(meta)):
        return fitting
    for key in ("display_url", "thumbnail_url", "thumbnail", "thumb", "poster", "preview_file_url"):
        if _web(meta.get(key)):
            return meta[key]
    return _itself(info)


def _sizes(meta: dict[str, Any]) -> Iterable[tuple[Any, Any, Any]]:
    """Previews in a file's metadata, with their sizes where known: Danbooru's variants,
    Reddit's resolutions, e621's and DeviantArt's previews, and the boorus' samples."""

    def dicts(value: Any) -> list[dict[str, Any]]:
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    asset = meta.get("media_asset")
    for variant in dicts(asset.get("variants") if isinstance(asset, dict) else None):
        if variant.get("type") != "original":
            yield variant.get("url"), variant.get("width"), variant.get("height")
    for key in ("preview", "sample"):
        if isinstance(data := meta.get(key), dict):
            for image in dicts(data.get("images")):
                for size in dicts(image.get("resolutions")):
                    yield size.get("url"), size.get("width"), size.get("height")
            yield data.get("url") or data.get("src"), data.get("width"), data.get("height")
        yield meta.get(f"{key}_url"), meta.get(f"{key}_width"), meta.get(f"{key}_height")
    for thumb in dicts(meta.get("thumbs")):
        yield thumb.get("src"), thumb.get("width"), thumb.get("height")


def _fitting(sizes: Iterable[tuple[Any, Any, Any]]) -> str | None:
    """The smallest preview that is big enough, else the biggest one (the first one, of
    those without sizes)."""
    known = [
        (_pixels(w) * _pixels(h), max(_pixels(w), _pixels(h)), url)
        for url, w, h in sizes
        if _web(url)
    ]
    if big := [size for size in known if size[1] >= _FIT]:
        return min(big)[2]
    return max(known, key=lambda size: size[0])[2] if known else None


def _pixels(value: Any) -> int:
    return value if isinstance(value, int) else int(value) if str(value).isdigit() else 0


def _web(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(("https://", "http://"))


def _itself(info: dict[str, Any]) -> str | None:
    """The file itself as its picture, if it is one (gallery-dl's file types)."""
    return info["url"] if info["image"] and _web(info["url"]) else None


def _iso(text: str | None) -> str | None:
    """gallery-dl's dates ("2026-11-02 10:00:00", UTC) in ISO 8601."""
    try:
        return datetime.fromisoformat(text).isoformat() if text else None
    except ValueError:
        return None
