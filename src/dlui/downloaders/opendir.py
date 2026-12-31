"""Open directories: a folder's files, as its web server lists them ("Index of /…": Apache's,
nginx's, lighttpd's, Caddy's, miniserve's, Python's and the like), as an S3 bucket lists them, or
as an FTP server does, each saved as ``<host>/<its path on the server>`` in the downloads. dl-ui's
own runner (``opendir_run``) lists them, in the job's jail, and downloads those chosen with curl,
one at a time."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from dlui import RELEASES, safefs
from dlui.downloaders.base import (
    Details,
    Item,
    JobState,
    LeftOut,
    Media,
    RunContext,
    Unsuited,
    common_folder,
    host_folder,
    is_direct_file_url,
)
from dlui.downloaders.configs import ConfigFile, Refused, values_of
from dlui.downloaders.curl import FTP_TLS, Curl, credentials, ftp, protocols
from dlui.downloaders.listed import DONE, PICTURES, ListedFiles, part, short
from dlui.downloaders.opendir_run import below, canonical, folder_of, local, origin, safe_path
from dlui.downloaders.options import OptionSpec
from dlui.errors import UserError
from dlui.look import bare_url

_LIMITS = ("depth", "files", "folders")  # (its options': a listing stops at them)
_DEFAULTS = """\
# Default settings from dl-ui

# Maximum folder depth below the link:
# 5, 10, 20 or 50
depth = 20

# Maximum number of files to list:
# 10000, 100000, 250000 or 500000
files = 100000

# Maximum number of folders to list:
# 1000, 5000, 20000 or 50000
folders = 5000

# TLS for FTP links: offered, required, or
# any (required, with any certificate)
ftp-tls = offered
"""


def _choices(*values: int) -> tuple[tuple[str, str], ...]:
    return tuple((str(value), f"{value:,}") for value in values)


class OpenDirectory(ListedFiles):
    id = "opendir"
    name = "open-dir"
    binary = "curl"
    # Its own version, not curl's or dl-ui's. Each release of dl-ui that changes what it does
    # raises the second number, once; the first is for what people rely on, such as where files
    # are saved.
    VERSION = "1.3"  # (its pictures come from behind its link's password)
    curl: str | None = None  # its curl's (``version``)
    homepage = "https://github.com/SaswatPadhi/dl-ui#open-directories"
    description = "Open directories (Index of /…), S3 buckets and FTP servers."
    # Runs the listing and the downloads (see there), with the standard library only: -I.
    runner = Path(__file__).with_name("opendir_run.py")
    tentative = True  # (Auto's, for a web link to a folder: yt-dlp's if it isn't a listing)
    # Not a listing, or not there, or web pages in its files' place: no retry changes that. (A 403
    # may: a server's rate limit.)
    permanent_errors = re.compile(r"Not an open directory|Not a bucket listing|A web page instead")
    options = (
        OptionSpec(
            "depth",
            "Depth",
            "select",
            "20",
            choices=_choices(5, 10, 20, 50),
            advanced=True,
            help="Max. folder depth below the link",
        ),
        OptionSpec(
            "files",
            "Files",
            "select",
            "100000",
            choices=_choices(10_000, 100_000, 250_000, 500_000),
            advanced=True,
            help="Max. files to list",
        ),
        OptionSpec(
            "folders",
            "Folders",
            "select",
            "5000",
            choices=_choices(1000, 5000, 20_000, 50_000),
            advanced=True,
            help="Max. folders to list (one page each)",
        ),
        FTP_TLS,
    )
    lists_by = lists_alone = frozenset(_LIMITS)  # (how far its listing goes)
    config = ConfigFile("open-dir", "config", "ini", _DEFAULTS)

    def release_notes(self, version: str) -> str | None:
        return RELEASES

    # --- its config file (its curl has curl's) ----------------------------------------------------

    def configured(self, texts: Sequence[str]) -> dict[str, Any]:
        names = {
            spec.key.replace("_", "-"): (spec.key, {value: value for value, _ in spec.choices})
            for spec in self.options
        }
        return {key: value for text in texts for key, value in values_of(text, names).items()}

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        try:
            self.configured([text])
        except Refused as exc:
            return str(exc)
        return None

    # --- the links it's for -----------------------------------------------------------------------

    def score(self, url: str) -> int:
        """A link to a folder (its path ends with "/", or it has none) that no site's tool
        claims: tried as an open directory before yt-dlp's generic extractor (10), which
        takes it over if it isn't one (``Unsuited``); an FTP server's, surely one. Another FTP
        link: 2, under curl's (15), whose server says whether it's a file or a folder."""
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return 0
        if not canonical(url):
            return 0
        if (parts.path or "/").endswith("/"):
            return 20
        return 2 if ftp(url) else 0

    def on_a_hunch(self, url: str) -> bool:
        return not ftp(url)

    def takes(self, url: str) -> bool:
        return not is_direct_file_url(url)

    def refuses(self, url: str) -> str | None:
        return None if canonical(url) else "Open directories need an http(s) or ftp(s) link"

    async def version(self) -> str | None:
        """Its own; and meanwhile that of the curl which downloads its files."""
        self.curl = await super().version()
        return self.VERSION

    parse_version = Curl.parse_version

    def status(self) -> dict[str, Any] | None:
        curl, problem = self.curl, None if self.curl else "curl is not installed"
        url = f"https://curl.se/ch/{curl}.html" if curl else Curl.homepage
        part = {"name": "curl", "version": curl, "url": url, "wrong": not curl}
        return {"parts": [part], "wrong": False, "problem": problem}

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        """The folder's name ("movies" of ".../pub/movies/"), or its host's at the top."""
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return None
        prefix = dict(parse_qsl(parts.query)).get("prefix", "")  # (an S3 bucket's folder)
        for path in (prefix, unquote(parts.path)):
            if name := next((p for p in reversed(path.split("/")) if p), ""):
                return name
        return parts.hostname

    # --- listing --------------------------------------------------------------------------

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item]:
        """The folder's files, as its listings have them, a level of folders at a time: shown as
        they're found. Raises ``Unsuited`` if the link isn't a listing (a web page, a file), and
        UserError if it couldn't be read."""
        spec = {
            "mode": "list",
            "url": bare_url(url),  # (its credentials: curl's apart)
            "dir": str(ctx.job_dir),
            "depth": int(options.get("depth") or 20),
            "files": int(options.get("files") or 100_000),
            "folders": int(options.get("folders") or 5000),
            "at_once": ctx.lookups,
        }
        listing = _Listing()
        items: list[Item] = []
        argv = self._run(options, ctx, spec)
        if found:

            async def each(line: str) -> None:
                if item := listing.read(line):
                    items.append(item)
                    await found([item])

            await run(argv, lines=each)
        else:
            for line in (await run(argv)).splitlines():
                if item := listing.read(line):
                    items.append(item)
        if listing.unsuited:
            raise Unsuited(f"Not an open directory: {listing.unsuited}")
        if listing.error:
            raise UserError(f"Could not list the files: {listing.error}")
        self.fell_short(ctx, listing.left_out, cut=listing.cut)
        return items

    def cut_short(self, ctx: RunContext) -> dict[str, int]:
        """Where its last listing stopped, by its limits: {"files": 100000}, say."""
        cut = short(ctx).get("cut")
        if not isinstance(cut, dict):
            return {}
        return {k: v for k, v in cut.items() if k in _LIMITS and isinstance(v, int)}

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """HEAD requests for the sizes a listing lacked (Python's). (An FTP server's say them
        all.)"""
        links = [(item, item.url or "") for item in items]
        return self._sizes([item for item, url in links if canonical(url) and not ftp(url)], ctx)

    # --- pictures and clips ---------------------------------------------------------------

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        all_paths = [
            p for item in items if (p := (item.data or {}).get("path")) and safe_path(p)
        ] or saved
        root = canonical(ctx.url)
        if root:
            prefix = dict(parse_qsl(urlsplit(ctx.url.strip()).query)).get("prefix", "")
            if prefix:
                sub = quote(prefix[: prefix.rfind("/") + 1], safe="/")
                root = canonical(folder_of(root) + sub) or root
            base = local_path(root) or host_folder(root)
            if all_paths and base and all(p == base or p.startswith(f"{base}/") for p in all_paths):
                return base
        bases = {
            p[: -len(item.name) - 1]
            for item in items
            if (p := (item.data or {}).get("path"))
            and safe_path(p)
            and item.name
            and p.endswith(f"/{item.name}")
        }
        if len(bases) == 1 and (found := next(iter(bases))) and safe_path(found):
            return found
        return common_folder(all_paths)

    def note_done(self, ctx: RunContext, keys: list[str]) -> None:
        lines = "".join(
            json.dumps({"key": key, "path": path}, ensure_ascii=False) + "\n"
            for key in keys
            if (path := local_path(key))
        )
        safefs.append(ctx.job_dir / DONE, ctx.job_dir, lines)

    async def preview_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Media | None:
        """Its video's file (``file_source``)."""
        return await self.file_source(item, options, ctx, run) if self.previews(item) else None

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """The file itself, at its link, part by part (a web server's, or an FTP server's: its
        protocols and TLS as the job's), with the job's link's credentials."""
        if not (url := canonical(item.url or "")):
            return None
        own = (*(protocols(url, options) if ftp(url) else ()), *credentials(ctx.url))
        return Media(url, args=own)


# --- helpers ----------------------------------------------------------------------------------


class _Listing:
    """The runner's listing, read a line at a time."""

    def __init__(self) -> None:
        self.base: str | None = None  # names are paths from here (the link's folder)
        self.unsuited: str | None = None
        self.error: str | None = None
        self.cut: dict[str, int] = {}
        self.left_out: list[LeftOut] = []
        self.refused = 0  # files whose names can't be saved

    def read(self, line: str) -> Item | None:
        try:
            said = json.loads(line)
        except ValueError:
            return None
        if not isinstance(said, dict):
            return None
        if "root" in said:
            root = canonical(said["root"] or "")
            prefix = said.get("prefix") or ""
            folder = quote(prefix[: prefix.rfind("/") + 1], safe="/")  # (a bucket's prefix's)
            self.base = canonical(folder_of(root) + folder) if root else None
        elif "not_listing" in said:
            self.unsuited = str(said["not_listing"])
        elif "error" in said:
            self.error = str(said["error"])
        elif "cut" in said and isinstance(said["cut"], dict):
            self.cut = {str(k): int(v) for k, v in said["cut"].items()}
        elif "left" in said:
            self.left_out.append(part(said))
        elif "file" in said and self.base:
            return self.item(said)
        return None

    def item(self, said: dict[str, Any]) -> Item | None:
        url = canonical(said["file"] or "")
        path = local_path(url) if url else None
        segments = below(folder_of(self.base or ""), url) if url and path else None
        names = [local(s) for s in segments or ()]
        if not url or not path or not segments or None in names:
            self.refused += 1
            return None
        name = "/".join(names)  # type: ignore[arg-type]
        size = said.get("size") if isinstance(said.get("size"), int) else None
        # (a picture's, fetched whole from a web server: an FTP server's, once it's downloaded)
        picture = os.path.splitext(name)[1][1:].lower() in PICTURES and not ftp(url)
        return Item(
            key=url,
            name=name,
            size=size,
            date=said.get("date") if isinstance(said.get("date"), str) else None,
            url=url,
            thumb=url if picture else None,
            data={"path": path, "exact": bool(said.get("exact")) and size is not None},
        )


def local_path(url: str) -> str | None:
    """Where a file at ``url`` (canonical) is saved, from the downloads: ``<host>/<its path>``,
    each part of its path a name (``local``); None if one can't be."""
    names = [local(s) for s in below(folder_of(origin(url)), url) or ()]
    if not names or None in names:
        return None
    return "/".join([host_folder(url), *names])  # type: ignore[list-item]
