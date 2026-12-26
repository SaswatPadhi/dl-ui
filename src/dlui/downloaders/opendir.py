"""Open directories: a folder's files, as its web server lists them ("Index of /…": Apache's,
nginx's, lighttpd's, Caddy's, miniserve's, Python's and the like), as an S3 bucket lists them, or
as an FTP server does, each saved as ``<host>/<its path on the server>`` in the downloads. dl-ui's
own runner (``opendir_run``) lists them, in the job's jail, and downloads those chosen with curl,
one at a time."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import astuple, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from dlui import safefs
from dlui.downloaders.base import (
    RATE_LIMIT,
    Details,
    Item,
    LeftOut,
    Media,
    RunContext,
    Unsuited,
    common_folder,
    host_folder,
)
from dlui.downloaders.curl import FTP_TLS, Curl, credentials, ftp, protocols
from dlui.downloaders.listed import DONE, ListedFiles
from dlui.downloaders.opendir_run import below, canonical, folder_of, local, origin, safe_path
from dlui.downloaders.options import OptionSpec
from dlui.errors import UserError
from dlui.look import bare_url

# In the job's folder: where its last listing stopped, if it did, and what it couldn't list
_SHORT = "listing.json"
_LIMITS = ("depth", "files", "folders")  # (its options': a listing stops at them)
# Pictures a browser shows (and dl-ui's jail decodes): fetched whole, they're downloads.
_PICTURES = frozenset("jpg jpeg png gif webp avif bmp".split())


def _choices(*values: int) -> tuple[tuple[str, str], ...]:
    return tuple((str(value), f"{value:,}") for value in values)


class OpenDirectory(ListedFiles):
    id = "opendir"
    name = "open-dir"
    binary = "curl"
    # Its own version, not curl's or dl-ui's. Each release of dl-ui that changes what it does
    # raises the second number, once; the first is for what people rely on, such as where files
    # are saved.
    VERSION = "1.2"  # (a folder that doesn't open fails the download)
    homepage = "https://github.com/SaswatPadhi/dl-ui#open-directories"
    description = (
        "A folder's files, as its web server lists them (Index of /…), an S3 bucket's or an FTP "
        "server's."
    )
    # Runs the listing and the downloads (see there), with the standard library only: -I.
    runner = Path(__file__).with_name("opendir_run.py")
    tentative = True  # (Auto's, for a web link to a folder: yt-dlp's if it isn't a listing)
    # Not a listing, or not there, or web pages in its files' place: no retry changes that. (A 403
    # may: a server's rate limit.)
    permanent_errors = re.compile(r"Not an open directory|Not a bucket's listing|A web page came")
    options = (
        replace(RATE_LIMIT, follows=Curl.id),
        OptionSpec(
            "depth",
            "Depth",
            "select",
            "20",
            choices=_choices(5, 10, 20, 50),
            advanced=True,
            help="Folders below the link's that are listed, at most",
        ),
        OptionSpec(
            "files",
            "Files",
            "select",
            "100000",
            choices=_choices(10_000, 100_000, 250_000, 500_000),
            advanced=True,
            help="Files listed, at most",
        ),
        OptionSpec(
            "folders",
            "Folders",
            "select",
            "5000",
            choices=_choices(1000, 5000, 20_000, 50_000),
            advanced=True,
            help="Folders listed, at most: a page each",
        ),
        FTP_TLS,
    )
    lists_by = lists_alone = frozenset(_LIMITS)  # (how far its listing goes)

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

    def refuses(self, url: str) -> str | None:
        return None if canonical(url) else "An open directory is at an http(s) or ftp(s) link"

    async def version(self) -> str | None:
        """Its own, while curl is there to download its files (else it isn't installed)."""
        return self.VERSION if await super().version() else None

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
            raise UserError(f"Couldn't list the files: {listing.error}")
        short = {"cut": listing.cut, "left": [astuple(part) for part in listing.left_out]}
        safefs.write(ctx.job_dir / _SHORT, ctx.job_dir, json.dumps(short))
        return items

    def cut_short(self, ctx: RunContext) -> dict[str, int]:
        """Where its last listing stopped, by its limits: {"files": 100000}, say."""
        cut = _short(ctx).get("cut")
        if not isinstance(cut, dict):
            return {}
        return {k: v for k, v in cut.items() if k in _LIMITS and isinstance(v, int)}

    def left_out(self, ctx: RunContext, said: list[str]) -> list[LeftOut]:
        """The folders its server didn't list (all but links back to those above), and files whose
        names can't be saved."""
        return [LeftOut(*part) for part in _short(ctx).get("left", ())]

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
        """The file itself, at its link, part by part (a web server's, or an FTP server's: its
        protocols and TLS as the job's), with the job's link's credentials."""
        if not (self.previews(item) and (url := canonical(item.url or ""))):
            return None
        own = (*(protocols(url, options) if ftp(url) else ()), *credentials(ctx.url))
        return Media(url, args=own)


# --- helpers ----------------------------------------------------------------------------------


def _short(ctx: RunContext) -> dict[str, Any]:
    """What a job's last listing fell short by (``_SHORT``)."""
    try:
        short = json.loads(safefs.text(ctx.job_dir / _SHORT, ctx.job_dir) or "{}")
    except ValueError:
        return {}
    return short if isinstance(short, dict) else {}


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
            some = said.get("some") is True
            self.left_out.append(LeftOut(str(said["left"]), str(said.get("why")), some))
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
        picture = os.path.splitext(name)[1][1:].lower() in _PICTURES and not ftp(url)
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
