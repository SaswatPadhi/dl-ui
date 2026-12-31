"""gallery-dl: image galleries and collections from ~300 sites."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dlui import safefs
from dlui.downloaders import ids
from dlui.downloaders.base import (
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
    basic_auth,
    common_folder,
    fetch_args,
    find_binary,
    given_plugins,
    is_web_url,
    limit_rate,
    mended,
    same_server,
    size_in,
    without_credentials,
)
from dlui.downloaders.configs import ConfigFile, at_line, json_keys
from dlui.downloaders.curl import credentials, credentials_on
from dlui.downloaders.matchers import gallerydl_category, gallerydl_extractor
from dlui.downloaders.options import OptionSpec, own
from dlui.downloaders.ytdlp import plugin_entries as ytdlp_plugins
from dlui.jail.sandbox import Secret

_LOG_LINE = re.compile(r"^\[(?P<source>[^\]]+)\]\[(?P<level>\w+)\] (?P<message>.*)$")
# The downloader warns why a file fails, try by try ("… (2/5)"); the error that
# follows only names the file.
_ATTEMPT = re.compile(r" \(\d+/\d+\)$")
# Album folders are named "<id> <title>", e.g. "72157720123456789 My photos" on Flickr.
_ID_PREFIX = re.compile(r"^\d{5,} (?=\S)")
_FAILED = "Failed to download"
# Printed at the error event: the site of the file that failed (gallery-dl's name of it), its key
_FAILED_KEY = "[dlui-failed] "
# Causes that make a file gone for good: the site answered 404 or 410, or sent something else
# instead of it ("Invalid response"), where that's what its site has for the files it removed
# (Imgur's "removed" picture, Kemono's "not found"). Elsewhere it's for now: a link that has
# expired (Sankaku's), a check for bots (8chan's).
_GONE = re.compile(r"'((?:404|410) [^']*)' for |(Invalid response)$")
_REMOVED = "Removed"
_SAY_REMOVED = frozenset({"imgur", "kemono", "coomer", "imagevenue", "ahottie"})
_ANOTHER_LINK = "Trying fallback URL"  # (of the same file: a smaller copy's, say)
# It waits, as its site asks: how long (cut to the minute, from a minute on), till when (to the
# second, in the local time) and why ("rate limit", "429 Too Many Requests", "CloudFront block")
_WAITS = re.compile(
    r"Waiting for (?:(?P<h>\d+)h )?(?:(?P<m>\d+) ?min(?:utes)?)?(?:(?P<s>\d+) seconds)?"
    r" until (?P<till>\d\d:\d\d:\d\d) \((?P<why>.*)\)$"
)
# The status of a cause that has one: why a file failed, without the link it failed at
_STATUS = re.compile(r"'(\d{3} [^']*)' for ")
# Why a file failed whose folder another run of gallery-dl made at the same moment: it gives up on
# the file then, as the folder's there (its PathFormat.open, as of 1.32)
_FOLDER_THERE = "FileExistsError: "
# Where a run that failed stopped, where its site's extractor can go on from there (X/Twitter,
# Instagram, Pixiv, Patreon, as of 1.32): its next run's start
_CURSOR = re.compile(r"Use '-o cursor=(.+?)' to continue downloading")
# What an extractor warns of that it leaves out: a post, or a file of one, that its site doesn't let
# it see, or that it couldn't read (and its errors, all of them); not what it does without, or
# another way, or that the user's own options leave out
_LEAVES_OUT = re.compile(
    r"\bnot allowed to \w+ post|\bskipping\b|\berror wh(?:en|ile) (?:extracting|processing)\b"
    r"|\b(?:un|not )able to (?:access|decode|download|extract|fetch|find|get|process)\b"
    r"|\bfailed to (?:extract|find|get|process)\b|\b(?:is|media) unavailable\b|\bnot available\b"
    r"|\bprivate\b|\blocked\b|\bhidden for\b|\bblocked article\b|\bdeleted$|\bis missing$"
    r"|\bmissing '?media|\bno (?:suitable |download |image |photo )?(?:format|media|URLs?|video)\b"
    r"|\busers can|\brequired (?:for|to (?:access|download))\b|\bneeded\b"
    r"|(?:^|\()(?:\w+(?:Error|Exception)|AuthRequired)\b|^\".*\"$|^.+: '.*'$",
    re.I,
)
_DOES_WITHOUT = re.compile(
    r"\bmetadata\b|'\w+' data\b|\bdata of user\b|\bcategories\b|\bavatar\b|'set_id'|content_json"
    r"|'creator not found'|\bhigher-resolution\b|\brequested format\b|\bfeeRequired\b"
    r"|\bunsupported\b|\bno longer supported\b|\b(?:attempting|retrying|falling back)\b"
    r"|^(?:cookies|netrc|xff): |^invalid ",
    re.I,
)
# (said once for all of them, however many)
_OF_SOME = re.compile(
    r"\b(?:posts|deviations|page|premium|required)\b|\busers can|^\w+(?:Error|Exc|Req)|^\"", re.I
)
_DEFAULTS = """\
{
  "#": "Default settings from dl-ui",

  "extractor": {
    "#": "Seconds between requests",
    "#": "(remove # to enable)",
    "#sleep-request": "0.5-1.5"
  }
}
"""
# In its code: strings, the names of its settings among them (or their halves: "file" + "-unique"),
# and those that its sites, their parts and its downloaders are called by
_STRING = re.compile(r"""["']([^"'\\\s]+)["']""")
_SITE = re.compile(r"""\b(?:(?:base|sub)?category|scheme) = ["']([^"']+)["']""")
_GROUPS = {"extractor", "downloader", "output", "cache"}  # its settings', at its config's top
_RAW = "raw-options"  # what it gives the yt-dlp it runs, over all else
# Its log's lines that aren't its sites' extractors', by who says them
_ITS_OWN = re.compile(
    r"(?:archive|cache|config|cookies|formatter|gallery-dl|nuxt|unsupported)$|download|postprocessor"
)
# A file is identified by where gallery-dl saves it, relative to the downloads folder
# and without the extension (which can change on download, when the content shows
# another file type). Different files with the same name land in different folders;
# files that land on the same path are one file to gallery-dl as well.
_KEY = (
    "std.os.path.splitext(_path.directory + _path.build_filename(locals()))[0]"
    "[len(_path.basedirectory):]"
)
# Its extractors of one file alone, and its name for a file that says nothing of where it's from
_ONE = frozenset({"file", "image", "media", "photo", "video"})
_PLAIN = "{filename}.{extension}"
# Metadata in which gallery-dl tells of a file's previews, whatever its site (see _preview).
_PREVIEW_KEYS = (
    *("display_url", "media_asset", "preview", "sample", "thumbs", "preview_url"),
    *("preview_width", "preview_height", "sample_url", "sample_width", "sample_height"),
    *("preview_file_url", "thumbnail_url", "thumbnail", "thumb", "poster"),
)
# A listing prints one JSON line per file instead of downloading it. (A file's size: a filesize
# with a filecount is the gallery's, ExHentai's, whose images have their own size.)
_LISTING = (
    r"\fE (lambda d, _path: std.json.dumps({'path': (_path.directory + _path.build_filename(d))"
    r"[len(_path.basedirectory):], 'url': d.get('_url'), 'size': (d.get('size') if"
    r" 'filecount' in d else d.get('filesize')) or d.get('file_size'),"
    r" 'date': d.get('date'), 'duration': d.get('duration'),"
    r" 'image': d['extension'].lower() in exts_image,"
    r" 'video': d['extension'].lower() in exts_video,"
    f" 'meta': {{k: d[k] for k in {_PREVIEW_KEYS!r} if k in d}}}},"
    r" default=str) + chr(10))(locals(), _path)"
)
_UNSAID = ("", False)  # why a link of a file failed (none said), and whether its site said so
_FIT = 720  # pixels on the longer side: as big as pictures are kept (thumbs.SIZE)
_DONE = "done.txt"  # in the job directory: the key of each file downloaded or found
_VIDEOS = frozenset("mp4 m4v mov webm mkv ogv flv avi wmv".split())  # gallery-dl's exts_video


# A server's answers to a lookup that mean "ask again later": none (000), or that it's busy
_BUSY = frozenset({"000", "408", "429", "500", "502", "503", "504"})


class GalleryDl(Downloader):
    id = "gallerydl"
    name = "gallery-dl"
    binary = "gallery-dl"
    homepage = "https://github.com/mikf/gallery-dl"
    description = "Image galleries and collections from X, Instagram, Reddit, Pixiv and more."
    can_list = True
    plugin_folder = ("gallery-dl", "plugins")
    plugin_kind = "modules"
    folders = True  # (by where it saves them: a host's folders, a manga's chapters, say)
    skips = True
    reads_again = True
    begins = "Finding files"
    details_chunk = 100  # files whose sizes a lookup asks for at once
    permanent_errors = re.compile(
        r"NotFoundError|Authentication|Authorization|AuthRequired|Unsupported URL"
        r"|FormatError|FilterError|File ?name too long"  # (glibc's words, then musl's)
    )
    options = (
        OptionSpec(
            "password",
            "Password",
            "text",
            "",
            help="For password-protected folders or albums (Gofile, Koofr, Filester, Chevereto "
            "sites)",
            advanced=True,
            secret=True,
        ),
        REFERER,
    )
    config = ConfigFile("gallery-dl", "config.json", "json", _DEFAULTS)
    # Which of its files: those chosen in its file picker (all, videos too, unless chosen
    # otherwise); a file already on disk isn't downloaded again (gallery-dl's own way).
    retired = {"range": (), "images_only": (), "archive": ()}
    lists_by = frozenset({"password", "referer"})  # (a protected folder's files: listed with it)

    def release_notes(self, version: str) -> str | None:
        return f"https://codeberg.org/mikf/gallery-dl/releases/tag/v{version}"

    # --- its config file --------------------------------------------------------------------------

    def configured(self, texts: Sequence[str]) -> dict[str, Any]:
        """Its Referer for every site: at the top level, which goes over any other, or among the
        extractors' (true, false: gallery-dl's own way)."""
        top = [json.loads(text) for text in texts]
        groups = [*(said.get("extractor") for said in top), *top]
        pages = [
            group["referer"] for group in groups if isinstance(group, dict) and "referer" in group
        ]
        return {"referer": pages[-1]} if pages and isinstance(pages[-1], str) else {}

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        file = Secret("config.json", text)
        argv = [self.binary, "--config-ignore", "-c", file, "--config-status"]
        code, said = await self.asked(argv, read)
        if not code:
            return None
        if where := re.search(r"when loading '/proc/[^']*': (.*?): line (\d+)", said):
            return at_line(where[1], int(where[2]))
        if other := re.match(r"\[config\]\[error\] (?:\[Errno \d+\] )?(.+)", said):
            return other[1]  # (of a file that this one names)
        return "top level must be an object"  # (it fails otherwise, with a trace of its own)

    def beaten(self, text: str, limit: int | None = None) -> list[int]:
        """Those that name a setting of dl-ui's: at the top level, over any site's."""
        nowhere = Path("/nonexistent")
        ctx = RunContext("https://a.example/", nowhere, nowhere, nowhere, None, limit=limit)
        argv = self._shared(self.over({}), ctx)
        ours = {"base-directory", *(["rate"] if limit else [])}  # (-d, --limit-rate)
        ours |= {arg.split("=")[0] for at, arg in enumerate(argv) if argv[at - 1] == "-o"}
        for arg in argv:
            if isinstance(arg, Secret):
                ours |= {key for key, it in json.loads(arg.text).items() if type(it) is not dict}
        return sorted({line for line, key in json_keys(text) if key in ours})

    def unknown(self, text: str, config_dir: Path) -> list[int] | None:
        """Those with a name that's nowhere in its code, nor in the user's plugins': no setting's,
        nor a site's. (Not in what a setting is given, a header's name, say; nor what the user calls
        an instance of a site.)"""
        try:
            said = json.loads(text or "{}")
        except (ValueError, RecursionError):
            return None
        names, sites = map(
            set.union, _its_names(), _names_in(self.plugin_entries(config_dir).values())
        )

        def known(name: str) -> bool:
            start, _, end = name.rpartition("-")
            return name in names or (start in names and f"-{end}" in names)

        def look(group: Any, of_a_site: bool) -> Iterator[str]:
            for name, value in group.items() if isinstance(group, dict) else ():
                inner = isinstance(value, dict)
                if name.startswith("#") or (of_a_site and inner and name not in sites):
                    continue
                parts = name.split(">")  # ("one>other": the links to one that another has)
                if not all(map(known, parts)):
                    yield name
                elif inner and (name in _GROUPS or sites.issuperset(parts)):
                    yield from look(value, name not in _GROUPS)

        bad = set(look(said, False))
        return sorted({line for line, key in json_keys(text) if key in bad})

    # --- the links it's for -----------------------------------------------------------------------

    def score(self, url: str) -> int:
        return 80 if gallerydl_category(url) else 0

    def refuses(self, url: str) -> str | None:
        return None if is_web_url(url) else "gallery-dl only supports http(s) links"

    def knows_site(self, url: str) -> bool:
        return gallerydl_category(url) is not None

    def save_root(self, url: str) -> str:
        return ""  # (a file's key is its whole path)

    def environment(self, ctx: RunContext) -> dict[str, str]:
        """yt-dlp's plugins for the yt-dlp that gallery-dl runs itself (it hands it videos), as
        yt-dlp's own runs have them: its default folder, ``$XDG_CONFIG_HOME/yt-dlp/plugins``.
        With some of them not loaded (fixed upstream), a home of links made once by dl-ui:
        ``yt-dlp/plugins`` to the others (``given_plugins``), ``yt-dlp/config`` to the user's."""
        folder = ctx.config_dir / "yt-dlp" / "plugins"
        if not folder.is_dir():
            return {}
        given = given_plugins("ytdlp", folder, ytdlp_plugins, ctx.config_dir)
        if given == folder:
            return {"XDG_CONFIG_HOME": str(ctx.config_dir)}
        home = given.parent / f"home-{given.name}"
        if not home.is_dir():
            made = given.parent / f".{home.name}-{secrets.token_hex(4)}"
            (made / "yt-dlp").mkdir(parents=True)
            os.symlink(given, made / "yt-dlp" / "plugins")
            if (config := ctx.config_dir / "yt-dlp" / "config").exists():
                os.symlink(config, made / "yt-dlp" / "config")
            try:
                os.rename(made, home)
            except OSError:  # (made meanwhile, for another run)
                shutil.rmtree(made, ignore_errors=True)
        return {"XDG_CONFIG_HOME": str(home)}

    def plugin_entries(self, config_dir: Path) -> dict[str, Path]:
        return plugin_modules(config_dir.joinpath(*self.plugin_folder))

    def _shared(self, options: dict[str, Any], ctx: RunContext) -> list[str]:
        """Options for both listing and downloading."""
        argv = [find_binary(self.binary), "--config-ignore"]
        # A single file's ID in its name, where it has none (before the user's: any "filename" of
        # theirs beats it, this being the least specific one)
        if ctx.ids and (its := _its_id(ctx.url)):
            names = {"extractor": {"filename": _named(its)}}
            argv += ["-c", Secret("filename.json", json.dumps(names))]
        for path in ctx.configs(self.config):
            argv += ["-c", _given(path)]
        # The user's extractors (each *.py there), tried before gallery-dl's own, but those fixed
        # upstream
        plugins = ctx.config_dir / "gallery-dl" / "plugins"
        if plugins.is_dir():
            argv += ["-X", str(given_plugins(self.id, plugins, plugin_modules, ctx.config_dir))]
        # gallery-dl keeps its own folder layout under /downloads
        argv += ["--no-colors", "-d", str(ctx.download_dir)]
        # gallery-dl's defaults, which the keys and the listing rely on
        argv += ["-o", "metadata-path=_path", "-o", "metadata-url=_url"]
        # A folder's subfolders too, always (Gofile's, Koofr's, Pixeldrain's, Cyberfile's: their
        # default, top-level here, which no config file nor plugin turns off)
        argv += ["-o", "recursive=true"]
        if ctx.cookies:
            argv += ["--cookies", str(ctx.cookies)]
        if ctx.cache_dir:
            argv += ["-o", f"cache.file={ctx.cache_dir / 'gallery-dl.sqlite3'}"]
        # The profile's proxy (null: Direct), in a config file of its own (a command line
        # is anyone's to read), after the user's: its top-level key beats any extractor's.
        # Some sites' videos go to yt-dlp, which gallery-dl gives its proxy; its geo checks
        # and its FFmpeg keep to it too, whatever the config file says: by options that it has as
        # gallery-dl's downloader, and as its extractor (of a video that a post links to), and
        # wherever that file has some, as those nearest to a site count alone.
        proxy = ctx.proxy.url if ctx.proxy else None
        raw: dict[str, Any] = {"proxy": proxy or "", "geo_verification_proxy": proxy or ""}
        if ctx.cache_dir:
            raw["cachedir"] = str(ctx.cache_dir / "yt-dlp")
        if ctx.ffmpeg:
            raw["ffmpeg_location"] = str(ctx.ffmpeg)
        if ctx.proxy and not ctx.proxy.ffmpeg_can_use:
            raw["external_downloader"] = {"dash": "native", "m3u8": "native"}
        theirs = [said for path in ctx.configs(self.config) for said in _said(path, ctx.job_dir)]
        settings: dict[str, Any] = {}
        for place in {("downloader",), ("extractor",), *(p for said in theirs for p in _raw(said))}:
            group = settings
            for name in place:
                group = group.setdefault(name, {})
            group[_RAW] = raw
        settings["proxy"] = proxy
        # A link's credentials, for its server alone: a direct link's request has them, and
        # requests drops them as it's sent to another (the link goes without them: ``_link``)
        direct: dict[str, Any] = {}
        if auth := basic_auth(ctx.url):
            direct["headers"] = {"Authorization": auth}
        if "referer" in own(options):  # (a direct link's file is asked for with one of its own)
            settings["referer"] = page = options["referer"] or True
            direct["http"] = {"headers": {"Referer": page}} if options["referer"] else {}
        if direct:
            settings["extractor"].setdefault("directlink", {}).update(direct)
        argv += ["-c", Secret("proxy.json", json.dumps(settings))]
        # A protected folder's password, as --password gives it (top-level: it beats any
        # extractor's), in a file of its own too
        if password := options.get("password"):
            argv += ["-c", Secret("password.json", json.dumps({"password": password}))]
        return argv

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        argv = self._shared(options, ctx)
        done, key = str(ctx.job_dir / _DONE), rf"\fE {_KEY} + chr(10)"
        argv += ["--Print-to-file", f"after:{key}", done, "--Print-to-file", f"skip:{key}", done]
        # The file it is on, and the link it has it from (a post's text, say, comes by none)
        link = "std.json.dumps(_url if _url[:4] == 'http' else None)"
        on = rf"\fE '[dlui] ' + {_KEY} + chr(9) + {link} + chr(10)"
        argv += ["--Print", f"prepare:{on}"]
        argv += ["--Print", rf"error:\fE '{_FAILED_KEY}' + category + chr(9) + {_KEY} + chr(10)"]
        if cursor := ctx.last.get("cursor"):  # (from where the last run stopped, its site failing)
            argv += ["-o", f"cursor={cursor}"]
        argv += limit_rate(ctx)
        conditions = []
        if ctx.selection is not None:
            conditions.append(f"{_KEY} in {_literal({item.key for item in ctx.selection})}")
        elif gone := self.gone_keys(ctx):  # (the chosen files leave them out already)
            conditions.append(f"{_KEY} not in {_literal(gone)}")
        if ctx.skip:  # (too slow: for now)
            conditions.append(f"{_KEY} not in {_literal(ctx.skip)}")
        if conditions:  # in a config file: the keys can be longer than a command line
            chosen = ctx.job_dir / "selection.json"
            safefs.write(
                chosen, ctx.job_dir, json.dumps({"image-filter": " and ".join(conditions)})
            )
            argv += ["-c", str(chosen)]
        return [*argv, *_link(url)]

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item]:
        """A line of JSON for each file, as gallery-dl comes to it: those it has to fetch a
        page of each for (FurAffinity's, ExHentai's) come a request apart, so they're
        ``found`` one at a time."""
        argv = [*self._shared(options, ctx), "--print", _LISTING, *_link(url)]
        files: dict[str, dict[str, Any]] = {}  # by key: the first of the files saved alike

        def add(line: str) -> str | None:
            """The key of the file a line of the listing tells of, if it's new to it."""
            try:
                info = mended(json.loads(line))
            except ValueError:
                return None
            key = os.path.splitext(info["path"])[0]
            if key in files:
                return None
            files[key] = info
            return key

        if found:
            so_far = _SoFar(ctx.download_dir)

            async def each(line: str) -> None:
                if key := add(line):
                    await found([await asyncio.to_thread(so_far.item, key, files[key])])

            output = await run(argv, lines=each)
        else:
            output = await run(argv)
        for line in output.splitlines():
            add(line)
        return await asyncio.to_thread(_items, files, ctx.download_dir)

    def left_out(self, ctx: RunContext, said: list[str]) -> list[LeftOut]:
        """The posts it skipped (its site doesn't let it see them, say), and those after the page
        that its site didn't send, if it broke off there."""
        return [part for line in said if (part := _left_out(_LOG_LINE.match(line)))]

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """HEAD requests for the sizes: one at a time, at most two a second (four with the job's
        other part), over a connection kept alive: few requests and connections for a server to
        count. A file whose server didn't answer (a connection refused or dropped, by a busy
        server or proxy; a timeout) or said it's busy (408, 429, 5xx) is to be asked about
        again. (Not by curl itself: its --retry can hang it in --parallel mode.) One it answered
        with a web page has none: that's no file of its (a viewer, or a sign-in or age check it
        was sent to, for curl's request rather than gallery-dl's), and gallery-dl downloads none
        but a page that is one."""
        files = [item for item in items if (item.url or "").startswith(("http://", "https://"))]
        if not files:
            return None
        # A config file holds any number of URLs. JSON's quotes are curl's as well.
        urls = "".join(
            f'url = {json.dumps(f.url, ensure_ascii=False)}\noutput = "/dev/null"\n' for f in files
        )
        config = ctx.job_dir / f"sizes-{files[0].idx}.curlrc"  # (a part's: others run too)
        safefs.write(config, ctx.job_dir, urls)
        argv = [*fetch_args(ctx, *(f.url for f in files))]  # type: ignore[misc]
        if all(same_server(f.url, ctx.url) for f in files):  # type: ignore[arg-type]
            argv += credentials(ctx.url)  # (a direct link's file: as it's downloaded)
        argv += ["--head", "--rate", "2/s", "--connect-timeout", "10"]
        argv += [
            "--write-out",
            "%{urlnum}\t%{http_code}\t%header{content-length}\t%{content_type}\n",
        ]

        def read(line: str) -> tuple[Item, dict[str, Any] | None] | None:
            num, status, length, kind = [*line.split("\t"), "", "", ""][:4]
            if not num.isdigit() or int(num) >= len(files):
                return None
            item = files[int(num)]
            if status in _BUSY:  # (000: no answer)
                return item, None
            page = kind.strip().lower().startswith("text/html")  # (as gallery-dl's validate-html)
            if page and os.path.splitext(item.name)[1].lower() not in (".html", ".htm"):
                return None
            if status[:1] == "2" and length.isdigit():
                return item, {"size": int(length)}
            return None

        return [*argv, "-K", str(config)], read

    quick_title = True

    async def find_title(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> str | None:
        argv = [*self._shared(options, ctx), "--range", "1", "--print", _LISTING, *_link(url)]
        for line in (await run(argv)).splitlines():
            try:
                path = mended(json.loads(line))["path"]
            except (ValueError, KeyError, TypeError):
                continue
            return _folder_title(os.path.dirname(path)) or os.path.basename(path)
        return None

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        folders = [os.path.dirname(item.key) for item in items]
        common = os.path.commonpath(folders) if all(folders) else ""
        return _folder_title(common) or (_titled(items[0].name, ctx) if len(items) == 1 else None)

    def done_keys(self, ctx: RunContext) -> set[str]:
        return set(_done(ctx))

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        """Those its record has (done.txt), found by their names sans extension in their
        folders, a folder listed once; named from the folder they share, as a listing does
        (those gone, and those that failed, by their keys: their extensions aren't known)."""
        if not (found := _on_disk(ctx.download_dir, _done(ctx))):
            return None
        gone = {key: why for key, why in self.gone_keys(ctx).items() if key not in found}
        failed = {
            key: why
            for key, (_, why) in self.failed_keys(ctx).items()
            if key not in found and key not in gone
        }
        folders = [os.path.dirname(path) for path, _ in found.values()]
        folders += [os.path.dirname(key) for key in (*gone, *failed)]
        common = os.path.commonpath(folders) if all(folders) else ""
        start = len(common) + 1 if common else 0
        done = [
            Item(key, path[start:], size=size, done=True) for key, (path, size) in found.items()
        ]
        done += [Item(key, key[start:], failed=why) for key, why in failed.items()]
        return done + [Item(key, key[start:], gone=why) for key, why in gone.items()]

    def paths(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        """Each by its listed name's extension, else by the one its content showed (gallery-dl
        changes it): one extension alone, never another file's ("<file>.1.jpg"), nor a
        file's metadata, nor one it's still writing."""
        paths = [f"{ctx.download_dir / item.key}{os.path.splitext(item.name)[1]}" for item in items]
        found, folders = {}, Folders(paths, ctx.download_dir)
        for item, path in zip(items, paths, strict=True):
            if not folders.is_file(path):
                folder, name = os.path.split(str(ctx.download_dir / item.key))
                own = re.compile(rf"{re.escape(name)}\.(?!(?:part|json|txt)$)[^.]+")
                saved = [n for n in folders.starting(folder, f"{name}.") if own.fullmatch(n)]
                path = next((p for n in saved if folders.is_file(p := os.path.join(folder, n))), "")
            if path:
                found[item.key] = path
        return found

    def partial(self, ctx: RunContext, item: Item, state: JobState) -> str | None:
        """``<file>.part``, by its listed name's extension (else by any)."""
        return _part(item.key, ctx, os.path.splitext(item.name)[1])

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """``<file>.<extension>.part``, by any extension (not another file's, ``<file>.x.jpg``):
        of the files listed, and of the one it was on."""
        on = [key for key in stats.get("downloading") or () if isinstance(key, str)]
        stems = {key: str(ctx.download_dir / key) for key in (*(i.key for i in items), *on)}
        folders, found = Folders(stems.values(), ctx.download_dir), {}
        for key, stem in stems.items():
            folder, name = os.path.split(stem)
            part = re.compile(rf"{re.escape(name)}\.[^.]+\.part")
            if parts := [n for n in folders.starting(folder, f"{name}.") if part.fullmatch(n)]:
                found[key] = [os.path.join(folder, n) for n in parts]
        return found

    def whole(self, item: Item) -> bool:
        """Its picture is the file itself where gallery-dl tells of no smaller one (Twitter's,
        Pixiv's, Kemono's, as of 1.32)."""
        return item.thumb is not None and item.thumb == item.url and _web(item.url)

    def destination(self, ctx: RunContext, item: Item) -> Path:
        return Path(f"{ctx.download_dir / item.key}{os.path.splitext(item.name)[1]}")

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        return common_folder([*(item.key for item in items), *_done(ctx), *saved])

    def note_done(self, ctx: RunContext, keys: list[str]) -> None:
        safefs.append(ctx.job_dir / _DONE, ctx.job_dir, "".join(f"{key}\n" for key in keys))

    def previews(self, item: Item) -> bool:
        video = os.path.splitext(item.name)[1][1:].lower() in _VIDEOS
        return video and (_web(item.url) or item.done)  # (downloaded: cut from the file)

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """The file itself, at its listed URL (none, of one listed from disk), with the link's
        credentials where it's on its server (``credentials_on``)."""
        if not (self.previews(item) and _web(item.url)):
            return None
        return Media(item.url, duration=item.duration, args=credentials_on(item.url, ctx.url))

    def asks_with(
        self, item: Item, url: str, ctx: RunContext
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """The link's credentials, for a picture on its server (``credentials_on``)."""
        return credentials_on(url, ctx.url), {}

    def listed_source(self, item: Item, link: str = "") -> bool:
        return True  # (its listed URL)

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """The file itself, with the link's credentials there: where the run on it has it from,
        or else at its listed link."""
        key, url = (state.notes.get("from") if state else None) or (None, None)
        if not _web(url := url if key == item.key else item.url):
            return None
        own, headers = self.asks_with(item, url, ctx)
        return Media(url, headers, args=own)

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if stream == "out" and line.startswith("[dlui] "):
            key, _, link = line[len("[dlui] ") :].partition("\t")
            state.update(downloading=[key], stage="downloading")
            with contextlib.suppress(ValueError):
                state.notes["from"] = key, json.loads(link or "null")
            # What a run before this one left of the file: less of it soon, and it started
            # over (see poll).
            if (had := size_in(_part_file(key, ctx)[0] or "", ctx.download_dir)) is not None:
                state.notes["had"] = key, had
            state.notes.pop("causes", None)  # (the last file's, which came by another link)
            if state.title is None and (title := _folder_title(os.path.dirname(key))):
                state.set_title(title)  # as soon as the first file starts
            return True
        if stream == "out" and line.startswith(_FAILED_KEY):
            site, _, key = line[len(_FAILED_KEY) :].partition("\t")
            state.notes.setdefault("failed", []).append((site, key))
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
            if not skipped and (size := size_in(path, ctx.download_dir)) is not None:
                state.update(bytes_done=state.stats.get("bytes_done", 0) + size)  # (see poll)
            if not skipped and ids.archive(path) and ctx.ids and (its := _its_id(ctx.url)):
                with contextlib.suppress(OSError, ValueError):  # (a name too long for it)
                    safefs.create(Path(ids.beside(path, its)), ctx.download_dir, safefs.LINKS)
            if ctx.selection:  # the number of files is known
                handled = state.stats["files_done"] + state.stats["files_skipped"]
                state.set_progress(100 * handled / len(ctx.selection))
            if state.title is None:
                try:
                    folder = os.path.relpath(os.path.dirname(path), ctx.download_dir)
                except ValueError:  # on another drive
                    folder = ""
                state.set_title(_folder_title(folder) or _titled(os.path.basename(path), ctx))
            return None
        match = _LOG_LINE.match(line)
        if match and match["level"] == "info":
            if cursor := _CURSOR.match(match["message"]):
                state.update(cursor=cursor[1])  # (kept, for the next run: see finish)
            elif match["message"].startswith(_ANOTHER_LINK):  # (why the one before failed: kept)
                state.notes.setdefault("causes", []).append(state.notes.pop("cause", _UNSAID))
            elif waits := _WAITS.match(match["message"]):
                blocked = "block" in waits["why"]
                what = "Blocked" if blocked else "Too many requests"
                state.step(f"{what}; retrying", _how_long(waits))
            elif match["message"].startswith("Logging in"):
                state.step("Signing in")
            return None
        if not match or match["level"] not in ("warning", "error"):
            return None
        if part := _left_out(match):
            state.left_out.append(part)
        message = _ATTEMPT.sub("", match["message"])
        downloader = match["source"].startswith("download")
        # A downloader's errors before "Failed to download" are why, try by try (yt-dlp's,
        # through gallery-dl): the file fails once, as that says.
        if match["level"] == "warning" or (downloader and not message.startswith(_FAILED)):
            if downloader:  # why a file fails, if it does
                state.add_error(message)
                if message != match["message"]:  # (a try of several: it goes on to the next)
                    state.step(SERVER_BUSY if _STATUS.search(message) else NO_ANSWER)
                # A placeholder sent instead of a file ("Invalid response") means that it was
                # removed, unless the site's extractor said why just before (maintenance).
                state.notes["cause"] = message, bool(state.notes.get("site_warned"))
            state.notes["site_warned"] = not downloader
            return None
        state.failed += 1
        if not message.startswith(_FAILED):
            state.add_error(message)
            return None
        # Why each of its links failed: gone if all say so, else why the last that doesn't did
        causes = [*state.notes.pop("causes", ()), state.notes.pop("cause", _UNSAID)]
        for_now = [c for c in causes if c[1] or not _GONE.match(c[0])]
        cause, _ = (for_now or causes)[-1]
        state.add_error(f"{message}: {cause}" if cause else message)  # "…: '404 Not Found' for …"
        gone = None if for_now else _GONE.match(cause)
        status = _STATUS.search(cause)
        why = status[1] if status else cause or "Failed to download"
        state.notes.setdefault("whys", []).append((gone and (gone[1] or _REMOVED), why))
        self._pair(state, ctx)
        return None

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        """As every tool's; a run that went through it all (its files that failed aside) has
        no cursor to go on from: the next starts at the start. A file it gave up on for its
        folder, just made by another run: once more."""
        outcome = self.found_any(super().finish(returncode, state, ctx), state, ctx)
        if outcome.ok or outcome.permanent:
            state.stats.pop("cursor", None)
        failed = state.failed_files
        if state.failed == len(state.gone) + len(failed):  # (through it all)
            outcome.once_more = frozenset(k for k in failed if failed[k].startswith(_FOLDER_THERE))
        return outcome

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
            if part[1] and (size := size_in(part[1], ctx.download_dir)) is not None:  # (begun)
                growing = size
                state.update(file_bytes=growing, file_size=part[2])
                # Less of it than it had: it started over, its server sending all of it
                # again (gallery-dl says so in its debug output only, not asked for). The
                # job can't resume, then (paused, a file starts over: the card says so).
                had = state.notes.get("had")
                if had and had[0] == key and growing < had[1]:
                    state.update(ranges=False)
                state.notes["had"] = key, growing
        # The speed: of the bytes done and coming, smoothed. A file done whose bytes don't
        # count yet (its line not read) counts from where it was, next time.
        now, moved = time.monotonic(), state.stats.get("bytes_done", 0) + growing
        last = state.notes.get("moved")
        if last and moved < last[1]:
            return
        state.notes["moved"] = now, moved
        if growing and last and moved > last[1]:  # (it comes, after a try that failed, say)
            state.update(stage="downloading")
        elif (until := state.stats.get("until")) and until < _now():  # (it goes on: see _WAITS)
            state.step(self.begins)
        if last and now > last[0]:
            rate, speed = (moved - last[1]) / (now - last[0]), state.stats.get("speed")
            state.update(speed=round(rate if speed is None else 0.7 * speed + 0.3 * rate))

    def _pair(self, state: JobState, ctx: RunContext) -> None:
        """Pair the files that failed (their sites and keys, printed at the error event) with why
        (from the log), in order: each failure has one of both, though on two streams. A file
        gone is gone for good; another, failed this time (tried again)."""
        keys, whys = state.notes.get("failed", []), state.notes.get("whys", [])
        while keys and whys:
            (site, key), (gone, why) = keys.pop(0), whys.pop(0)
            if gone and (gone != _REMOVED or site in _SAY_REMOVED):
                self.note_gone(state, ctx, key, gone)
            else:
                self.note_failed(state, ctx, key, why)


def _now() -> str:
    """The time, as a step's end has it (``JobState.step``)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _how_long(waits: re.Match[str]) -> float:
    """How long it says it waits (``_WAITS``), in seconds: by the time it says it does till."""
    said = sum(int(waits[k] or 0) * n for k, n in (("h", 3600), ("m", 60), ("s", 1)))
    hour, minute, second = map(int, waits["till"].split(":"))
    now = datetime.now()  # (the local time, as gallery-dl's)
    till = now.replace(hour=hour, minute=minute, second=second, microsecond=0)
    left = (till - now).total_seconds()
    left += 86400 * round((said - left) / 86400)  # (past midnight, or days on)
    return left if abs(left - said) < 90 else said  # (else its time zone is another)


def _left_out(said: re.Match[str] | None) -> LeftOut | None:
    """What a line of its log (``_LOG_LINE``) says that it leaves out, if it does."""
    if not said or said["level"] not in ("warning", "error") or _ITS_OWN.match(said["source"]):
        return None
    message = said["message"]
    one = _LEAVES_OUT.search(message)
    if not (one or said["level"] == "error") or _DOES_WITHOUT.search(message):
        return None
    return LeftOut("post", message, some=not one or bool(_OF_SOME.search(message)))


def _names_in(files: Iterable[Path]) -> tuple[set[str], set[str]]:
    """The strings in its code, or a plugin's, and the sites' names among them."""
    code = []
    for file in files:
        with contextlib.suppress(OSError):
            code.append(file.read_text("utf-8", "replace"))
    text = "\n".join(code)
    return set(_STRING.findall(text)), set(_SITE.findall(text))


@functools.cache
def _its_names() -> tuple[set[str], set[str]]:
    import gallery_dl

    return _names_in(Path(gallery_dl.__file__).parent.rglob("*.py"))


def plugin_modules(folder: Path) -> dict[str, Path]:
    """The modules in a gallery-dl plugins folder, as gallery-dl finds them there (``-X``): each
    ``*.py``, by name."""
    with contextlib.suppress(OSError), os.scandir(folder) as entries:  # (none, or not a folder)
        return {
            e.name[:-3]: folder / e.name for e in entries if e.name.endswith(".py") and e.is_file()
        }
    return {}


def _given(path: Path) -> str:
    """A config file as gallery-dl is given it: a copy without its byte order mark, if it has one,
    which gallery-dl takes for a mistake."""
    with contextlib.suppress(OSError):  # (gallery-dl says so)
        if (text := path.read_text("utf-8", "replace")).startswith("\ufeff"):
            return Secret(path.name, text[1:])
    return str(path)


def _said(path: Path, folder: Path, seen: Collection[Path] = ()) -> Iterator[dict[str, Any]]:
    """What a config file says, then those that it names (``subconfigs``), as gallery-dl finds them
    from ``folder``."""
    said = None
    if path not in seen and path.is_file():
        with contextlib.suppress(OSError, ValueError, RecursionError):  # (gallery-dl says so)
            said = json.loads(path.read_text("utf-8-sig", "replace"))
    if not isinstance(said, dict):
        return
    yield said
    more = said.get("subconfigs")
    for name in [more] if isinstance(more, str) else more if isinstance(more, list) else ():
        if isinstance(name, str):
            other = folder / os.path.expandvars(os.path.expanduser(name))
            yield from _said(other, folder, {*seen, path})


def _raw(said: dict[str, Any], place: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """The places in a config that have options for the yt-dlp that gallery-dl runs."""
    for name, value in said.items():
        if name == _RAW:
            yield place
        elif isinstance(value, dict) and (place or name in ("extractor", "downloader")):
            yield from _raw(value, (*place, name))


def _part_file(key: str, ctx: RunContext) -> tuple[str | None, int | None]:
    """Where gallery-dl writes a file while it downloads it, and the file's listed size."""
    for item in ctx.selection or ():
        if item.key == key:  # its name has the extension
            return f"{ctx.download_dir / key}{os.path.splitext(item.name)[1]}.part", item.size
    return _part(key, ctx), None


def _part(key: str, ctx: RunContext, extension: str = "") -> str | None:
    """``<file><extension>.part`` (in the downloads, through links that stay in them), else
    ``<file>.<any>.part`` (not another file's: ``<file>.x.jpg.part``)."""
    path = ctx.download_dir / f"{key}{extension}.part"
    if extension and safefs.is_file(path, ctx.download_dir):
        return str(path)
    folder, name = os.path.split(str(ctx.download_dir / key))
    own = re.compile(rf"{re.escape(name)}\.[^.]+\.part")
    with contextlib.suppress(OSError):
        listed = safefs.listed(Path(folder), ctx.download_dir) or {}
        for found in sorted(n for n in listed if own.fullmatch(n)):
            if safefs.is_file(Path(folder) / found, ctx.download_dir):
                return os.path.join(folder, found)
    return None


def _done(ctx: RunContext) -> list[str]:
    """The keys in the job's record of the files it downloaded or found, in the order they
    came, each once."""
    keys = ctx.record(_DONE, lambda line: line.decode("utf-8", "replace") or None)  # (a line each)
    return list(dict.fromkeys(keys))


def _in_downloads(key: str) -> bool:
    """Whether a key (where gallery-dl saves a file, from the downloads, as its listing says)
    stays in the downloads: a listing's keys are a site's to name (and a tool's to print)."""
    return not os.path.isabs(key) and not os.path.normpath(key).startswith(("..", "/"))


def _on_disk(download_dir: Path, keys: Iterable[str]) -> dict[str, tuple[str, int]]:
    """The files of ``keys`` in the downloads folder, by key: each one's path there (with
    its extension, which the key lacks) and its size. Each folder is listed once, in the
    downloads alone (``safefs.files``)."""
    folders: dict[str, dict[str, tuple[str, int]]] = {}
    found = {}
    for key in keys:
        folder, stem = os.path.split(key)
        if not _in_downloads(key):
            continue
        if folder not in folders:
            listed = safefs.files(download_dir / folder, download_dir)
            folders[folder] = {
                os.path.splitext(name)[0]: (name, info.st_size)
                for name, info in listed.items()
                if not name.endswith(".part")
            }
        if file := folders[folder].get(stem):
            found[key] = os.path.join(folder, file[0]), file[1]
    return found


def _link(url: str) -> list[str]:
    """gallery-dl's arguments for ``url``: it, without its credentials (``user:password@``),
    which a direct link's extractor sends on as its Referer, to the server and to any other one
    it's sent to (they're given apart: ``basic_auth``)."""
    return ["--", without_credentials(url)]


def _literal(keys: Iterable[str]) -> str:
    """A Python set literal of ``keys``, for filters: constant-time lookups."""
    return "{" + ", ".join(map(repr, sorted(keys))) + "}"


def _folder_title(folder: str) -> str | None:
    """A gallery's name from its folder: "someone" of "twitter/someone", "My photos" of
    "flickr/someone/Albums/72157720123456789 My photos". None for folders of the site
    alone (such as "directlink") or outside the downloads."""
    parts = Path(folder).parts
    return _ID_PREFIX.sub("", parts[-1]) if len(parts) >= 2 and parts[0] != ".." else None


def _its_id(url: str) -> str | None:
    """The ID of the one file that a link is to, where gallery-dl's name for that has none: as its
    pattern for such links has it (their last part that can be one: not the file's own name)."""
    found = gallerydl_extractor(url)
    if found is None or found.subcategory not in _ONE or found.filename_fmt != _PLAIN:
        return None
    if ids.known(url):
        return ids.of(url)
    said = [part for part in found.groups if part and ("/" in part or "." not in part)]
    parts = [re.split(r"[/.]", part)[-1] for part in reversed(said)]
    return next((p for p in parts if re.fullmatch(r"[A-Za-z0-9]{5,}", p) or ids.looks(p)), None)


def _titled(name: str, ctx: RunContext) -> str:
    """A single file's name as its job's title: without the ID it was given."""
    return ids.without(name, _its_id(ctx.url) if ctx.ids else None)


def _named(its: str) -> str:
    """gallery-dl's format for a file's name with an ID in it (``ids.named``)."""
    as_is = (
        f"{its.lower()!r} in filename.lower() or std.re.fullmatch({ids.ARCHIVE!r}, extension, 2)"
    )
    name = f"filename.encode()[:{200 - len(its)}].decode(errors='ignore') + ' [{its}]'"
    return f"\fF {{filename if {as_is} else {name}}}.{{extension}}"  # (2: re.I)


def _items(files: dict[str, dict[str, Any]], download_dir: Path) -> list[Item]:
    """The listed files (``files``: by key), named from the folder they all share, so that
    "001.jpg" of one chapter can be told from "001.jpg" of another."""
    if not files:
        return []
    folders = [os.path.dirname(info["path"]) for info in files.values()]
    common = os.path.commonpath(folders) if all(folders) else ""
    start = len(common) + 1 if common else 0
    saved = _saved(download_dir, files)
    previews = {key: _preview(info) for key, info in files.items()}
    owners: dict[str | None, set[str]] = {}
    for key, preview in previews.items():
        owners.setdefault(preview, set()).add(files[key]["url"])
    return [
        _item(key, info, info["path"][start:], previews[key], len(owners[previews[key]]), saved)
        for key, info in files.items()
    ]


class _SoFar:
    """Files as the listing comes to them, before it ends, as _items would have them from those
    so far: named from the folder they share, each with its preview while no other has it, and
    the download folder's folders looked in once. Once it ends, _items says how they are."""

    def __init__(self, download_dir: Path) -> None:
        self.download_dir = download_dir
        self.common: str | None = None  # the folder the files so far share
        self.owners: dict[str | None, set[str]] = {}  # each preview's files' URLs
        self.folders: dict[str, dict[str, int]] = {}  # (_saved's)

    def item(self, key: str, info: dict[str, Any]) -> Item:
        folder = os.path.dirname(info["path"])
        common = self.common
        self.common = (
            folder if common is None else common and folder and os.path.commonpath([common, folder])
        )
        start = len(self.common) + 1 if self.common else 0
        owners = self.owners.setdefault(preview := _preview(info), set())
        owners.add(info["url"])
        saved = _saved(self.download_dir, [key], self.folders)
        return _item(key, info, info["path"][start:], preview, len(owners), saved)


def _item(
    key: str, info: dict[str, Any], name: str, preview: str | None, sharing: int, saved: dict
) -> Item:
    """A listed file; its picture is its preview, unless ``sharing`` it with other files: a
    preview of several files is their post's, so the picture itself, then."""
    return Item(
        key,
        name,
        size=info["size"] if isinstance(info["size"], int) else saved.get(key),
        duration=info["duration"],
        date=_iso(info["date"]),
        url=info["url"],
        thumb=preview if sharing == 1 else _itself(info),
        done=key in saved,
    )


def _saved(
    download_dir: Path, keys: Iterable[str], folders: dict[str, dict[str, int]] | None = None
) -> dict[str, int]:
    """The files that are in the downloads folder already: their sizes by key. ``folders``:
    those looked in before (each one's files: sizes by name sans extension), added to."""
    folders = {} if folders is None else folders
    found = {}
    for key in keys:
        folder, name = os.path.split(key)
        if not _in_downloads(key):
            continue
        if folder not in folders:  # (in the downloads alone)
            listed = safefs.files(download_dir / folder, download_dir)
            folders[folder] = {os.path.splitext(n)[0]: info.st_size for n, info in listed.items()}
        if name in folders[folder]:
            found[key] = folders[folder][name]
    return found


def _preview(info: dict[str, Any]) -> str | None:
    """A picture of a listed file, from the previews gallery-dl tells of in its metadata,
    whatever its site: the smallest as big as pictures are kept, else the biggest (of those
    whose sizes are known), else one of unknown size; else the file itself, if it is a
    picture. No site's sizes or URLs are built in: sites change them, and gallery-dl keeps up."""
    meta = info.get("meta") or {}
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
    """gallery-dl's dates ("2026-11-02 10:00:00", UTC) in ISO 8601, saying they're UTC: a
    browser would take them for its own time."""
    try:
        moment = datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
    if moment and moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment and moment.isoformat(timespec="seconds")
