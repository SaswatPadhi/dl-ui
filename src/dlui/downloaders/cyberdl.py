"""cyberdrop-dl: files shared on cloud storage and file hosts, a share's folders and all. It only
lists what's behind a link, in the job's jail (``cyberdl_run``): it knows many such sites that no
other tool here does. curl downloads the files chosen by the links it found, as an open directory's
(``listed``), each saved as ``<host>/<the share's name> [<its ID>]/<its path in it>`` (``ids``).

It's a program of its own, with a Python of its own, which its plugins (the user's) are loaded in
too. A file that its link alone won't get (a stream, one that comes encrypted) isn't listed."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote_plus

from dlui import safefs
from dlui.downloaders import ids
from dlui.downloaders.auto import best
from dlui.downloaders.base import (
    CONFIG_RUN,
    Details,
    Item,
    JobState,
    LeftOut,
    Media,
    RunContext,
    Unsuited,
    common_folder,
    find_binary,
    given_plugins,
    host_folder,
    is_direct_file_url,
    is_web_url,
    url_basename,
    without_credentials,
)
from dlui.downloaders.configs import ConfigFile, yaml_keys
from dlui.downloaders.cyberdl_run import (
    ENDLESS,
    JAR,
    PASSWORD,
    PATHS,
    UNKNOWN,
    Lister,
    unlocked,
)
from dlui.downloaders.gallerydl import plugin_modules
from dlui.downloaders.listed import DONE, PICTURES, ListedFiles, part
from dlui.downloaders.matchers import host, on_site, same_key, site_shown
from dlui.downloaders.opendir_run import safe_path
from dlui.downloaders.options import OptionSpec
from dlui.errors import UserError
from dlui.jail import sandbox
from dlui.look import origin
from dlui.proxies import scrubbed_env

_START = Path(__file__).with_name("cyberdl_start.py")
_CONFIG = "cyberdrop-dl"  # the user's settings and plugins, in /config
_DEFAULTS = """\
# Default settings from dl-ui

# Requests per second (uncomment to change)
#network: {rate_limit: 25}
"""
_LOCKED = "The files are password-protected"
_WRONG = "Wrong password for these files"
# Sites whose links it asks another service about, which is told them so (FxTwitter, TikWM, Arctic
# Shift): only by the user's word, never as Auto's pick
_ELSEWHERE = ("x.com", "twitter.com", "t.co", "tiktok.com", "reddit.com")
_LINK = re.compile(r"https?://[^/\s][^\s\x00-\x1f\x7f]*")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~\w-]+: [^\x00-\x1f\x7f]*", re.ASCII)


class Cyberdl(ListedFiles):
    id = "cyberdl"
    name = "cyberdrop-dl"
    binary = "cyberdrop-dl"
    homepage = "https://github.com/Cyberdrop-DL/cyberdrop-dl"
    description = "Files and folders shared on cloud storage and file hosts."
    plugin_folder = (_CONFIG, "plugins")
    plugin_kind = "modules"
    runner = Path(__file__).with_name("cyberdl_run.py")
    own_server = False  # (its files are on its sites' servers: none gets its link's credentials)
    tentative = True  # (it's known by its links' hosts alone: it may have nothing for one)
    options = (
        OptionSpec(
            "password",
            "Password",
            "text",
            "",
            help="For password-protected files or folders",
            advanced=True,
            secret=True,
        ),
    )
    config = ConfigFile(_CONFIG, "config.yaml", "yaml", _DEFAULTS)
    lists_by = frozenset({"password"})
    # (what no retry changes: the link, its password, what's behind it, and what it can't do)
    permanent_errors = re.compile(
        rf"{UNKNOWN}|{_LOCKED}|{_WRONG}|No files|{re.escape(ENDLESS)}|A web page instead"
        r"|Flaresolverr"
    )

    def __init__(self) -> None:
        self.sites: dict[str, str] = {}  # those it knows: names, by a part of their hosts'

    def release_notes(self, version: str) -> str | None:
        return f"{self.homepage}/blob/main/CHANGELOG.md"

    # --- its config file --------------------------------------------------------------------------

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        if not (python := self._python()):
            return None
        file = sandbox.Secret("config.yaml", text)
        code, said = await self.asked([str(python), "-I", str(CONFIG_RUN), self.id, file], read)
        return said.splitlines()[-1] if code and said else None

    def beaten(self, text: str, limit: int | None = None) -> list[int]:
        """Those that name a setting of dl-ui's."""
        ours: Any = Lister({"dir": "."}, None).settings()

        def beats(names: tuple[str, ...]) -> bool:
            at = ours
            for name in names:
                if not isinstance(at, dict) or name not in at:
                    return False
                at = at[name]
            return not isinstance(at, dict)

        return [line for line, names in yaml_keys(text) if beats(names)]

    # --- the links it's for -----------------------------------------------------------------------

    def score(self, url: str) -> int:
        """Where it's best: 110, over curl for a link named as a file is (100), which is that
        file's page there; else, of a site that it knows, as the others that know one."""
        if not self.knows_site(url):
            return 0
        return 110 if best(url) == self.id else 80

    def knows_site(self, url: str) -> bool:
        """Whether it has a crawler for the link's host, which it goes by parts of the name for:
        here, by whole ones ("kick.com", not "kickstarter.com"). (Those that it's best at, though
        it isn't there to ask yet; not those it asks another service about.)"""
        if not is_web_url(url) or on_site(url, _ELSEWHERE):
            return False
        at = f".{host(url)}."
        return best(url) == self.id or any(f".{part.strip('.')}." in at for part in self.sites)

    def takes(self, url: str) -> bool:
        return True  # (a plugin's site isn't among those it says it knows)

    def refuses(self, url: str) -> str | None:
        return None if is_web_url(url) else "cyberdrop-dl only supports http(s) links"

    def taken(self, url: str, options: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """cyberdrop-dl takes a share's password in its link: here it's the option, which isn't
        shown, logged, or told to other sites that have the files."""
        if (given := PASSWORD.search(url)) and not options.get("password"):
            options = options | {"password": unquote_plus(given[2])}
        return unlocked(url), options

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        """The file's name, in a link that has it."""
        return url_basename(url) if is_direct_file_url(url) else None

    def site(self, url: str) -> str | None:
        """What it calls the site: by the longest part of its host's name that it knows, as it finds
        its crawler for it; by its domain where it names it by its host (``site_shown``)."""
        at = host(url)
        known = max((part for part in self.sites if part in at), key=len, default="")
        name = self.sites.get(known)
        return site_shown(name) if name else None

    # --- the program ------------------------------------------------------------------------------

    def _python(self) -> Path | None:
        """Its Python, beside it where it's installed (PATH may have a link to it)."""
        if not (found := shutil.which(find_binary(self.binary))):
            return None
        beside = [Path(found).resolve().with_name(name) for name in ("python", "python3")]
        return next(filter(Path.exists, beside), None)

    def installed_in(self) -> tuple[Path, ...]:
        """Its environment, and what its Python is of."""
        python = self._python()
        return (python.parent.parent, python.resolve().parent.parent) if python else ()

    async def version(self) -> str | None:
        """Its version, and meanwhile the sites it knows."""
        if not (python := self._python()):
            return None
        proc = None
        try:
            proc = await sandbox.spawn(
                [str(python), "-I", str(_START)],
                sandbox.Jail(to=frozenset(), read=self.installed_in(), what="its sites"),
                env=scrubbed_env(dict(os.environ)) | {"CDL_APPDATA_FOLDER": "/nonexistent"},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), 60)
            found = json.loads(out)
        except (OSError, TimeoutError, ValueError):
            return None
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
        self.sites = found["sites"]
        return found["version"]

    def plugin_entries(self, config_dir: Path) -> dict[str, Path]:
        return plugin_modules(config_dir.joinpath(*self.plugin_folder))

    def _run(self, options: dict[str, Any], ctx: RunContext, spec: dict[str, Any]) -> list[str]:
        """Its runner, which lists as it downloads too (``Fetch.again``): with what for."""
        if not (python := self._python()):
            raise UserError("cyberdrop-dl is not installed")
        # (its link's credentials go to no server of its: none of its sites asks for them)
        url, password = without_credentials(ctx.url), options.get("password")
        if password:  # (as it takes them: in the link)
            at, hash_, rest = url.partition("#")
            url = f"{at}{'&' if '?' in at else '?'}password={quote(password, safe='')}{hash_}{rest}"
        folder = ctx.config_dir / _CONFIG / "plugins"
        plugins = given_plugins(self.id, folder, plugin_modules, ctx.config_dir)
        spec["list"] = {
            "link": ctx.url,
            "dir": str(ctx.job_dir),
            "python": str(python),
            "configs": [str(path) for path in ctx.configs(self.config)],
            "plugins": str(plugins),
            "cookies": str(ctx.cookies) if ctx.cookies else None,
        }
        argv = super()._run(options, ctx, spec)
        proxy: list[str] = ["-", "-"]
        if ctx.proxy:
            proxy = [sandbox.Listener("http-proxy"), sandbox.Secret("profile", ctx.proxy.url)]
        at_ = argv.index(str(self.runner)) + 2  # (after its spec)
        own = [sandbox.Secret("link", url), str(ctx.scratch)]
        return [*argv[:at_], *proxy, *own, *argv[at_:]]

    # --- listing ----------------------------------------------------------------------------------

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item]:
        """The files behind the link, as cyberdrop-dl finds them. Raises ``Unsuited`` if it has
        nothing for such a link, UserError if they couldn't be listed."""
        items: list[Item] = []
        paths: dict[str, str] = {}  # by key: in the share, as it names them
        left_out: list[LeftOut] = []
        said: dict[str, Any] = {}

        async def each(line: str) -> None:
            with contextlib.suppress(ValueError):
                say = json.loads(line)
                if item := _item(say.get("file"), ctx):
                    items.append(item)
                    paths[item.key] = say["file"]["path"]
                    if found:
                        await found([item])
                elif "left" in say:
                    left_out.append(part(say))
                else:
                    said.update(say)

        await run(self._run(options, ctx, {"mode": "list"}), lines=each)
        self.fell_short(ctx, left_out)
        if why := said.get("not_listing"):
            raise Unsuited(why)
        if (why := said.get("error")) and "password" in why.lower():
            raise UserError(_WRONG if options.get("password") else _LOCKED)
        if why:
            raise UserError(f"Could not list the files: {why}")
        if not _top(items):  # (each named from the folder they share: these from none)
            for item in items:
                item.name = paths[item.key]
        return items

    def listing_title(self, items: list[Item], ctx: RunContext) -> str | None:
        """The share's name: the folder all of its files are in; or the only one's own."""
        if folder := _top(items):
            return ids.without(folder, ctx.its_id)
        return items[0].name if len(items) == 1 else None

    def details_command(
        self, options: dict[str, Any], ctx: RunContext, items: list[Item]
    ) -> Details:
        """HEAD requests for the files' sizes. Not for a link's only file: its link may be good for
        one use, and its size is known as it starts."""
        jar = ctx.job_dir / JAR
        own = ("--cookie", str(jar)) if safefs.is_file(jar, ctx.job_dir) else ()
        return self._sizes([item for item in items if item.key != ctx.url], ctx, *own)

    # --- downloading ------------------------------------------------------------------------------

    def _asked(self, item: Item, ctx: RunContext) -> dict[str, Any]:
        """With the headers its link is asked for with, and its partial file's own tag; and what a
        file at its place is told by: its link's ID, whether no other link has that, and whether
        it's ``beside`` it (a single archive's), not in its path."""
        data = item.data or {}
        asked = {"headers": data.get("headers") or {}, "tag": self._tag(item, ctx)}
        if its := ctx.its_id:
            name = (data.get("path") or "").partition("/")[2]  # (after its host)
            apart = "/" not in name and ids.archive(name)
            asked |= {"id": its, "sure": ids.known(ctx.url), "apart": apart}
        return super()._asked(item, ctx) | asked

    def _tag(self, item: Item, ctx: RunContext) -> str:
        """The file's own: it may not be the one that had its place before (another of its name)."""
        return hashlib.sha256(f"{same_key(ctx.url)} {item.key}".encode()).hexdigest()[:10]

    def listed_source(self, item: Item, link: str = "") -> bool:
        return True

    # --- the files, on disk -----------------------------------------------------------------------

    def folder(self, ctx: RunContext, items: list[Item], saved: list[str]) -> str | None:
        paths = [p for item in items if (p := (item.data or {}).get("path")) and safe_path(p)]
        return common_folder(paths or saved)

    def downloaded_items(self, ctx: RunContext) -> list[Item] | None:
        items = super().downloaded_items(ctx)
        for item in items or ():
            item.name = ids.without(item.name, ctx.its_id)
            item.url = None  # (its key isn't its link)
        return items

    def destination(self, ctx: RunContext, item: Item) -> Path | None:
        """Nowhere while a file's there: it may be another's, of the same name (its run tells)."""
        path = super().destination(ctx, item)
        return None if path and safefs.exists(path, ctx.download_dir, safefs.LINKS) else path

    def note_done(self, ctx: RunContext, keys: list[str]) -> None:
        try:
            paths = json.loads(safefs.text(ctx.job_dir / PATHS, ctx.job_dir) or "{}")
        except ValueError:
            return
        lines = "".join(
            json.dumps({"key": key, "path": _place(ctx, paths[key])}, ensure_ascii=False) + "\n"
            for key in keys
            if key in paths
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
        """The file itself, by its link."""
        if not item.url:
            return None
        cookies, headers = self.asks_with(item, item.url, ctx)
        return Media(item.url, headers, args=cookies)

    def asks_with(
        self, item: Item, url: str, ctx: RunContext
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """The cookies its listing had by its end, and the headers its link goes with (not to
        another site that has its picture: one may be a key)."""
        jar = safefs.text(ctx.job_dir / JAR, ctx.job_dir)
        cookies = ("--cookie", sandbox.Secret(JAR, jar)) if jar else ()
        headers = (item.data or {}).get("headers") or {}
        return cookies, headers if origin(url) == origin(item.url or "") else {}


# --- helpers ----------------------------------------------------------------------------------


def _place(ctx: RunContext, path: str) -> str:
    """Where a file goes, from the downloads: the link's ID in the name of the share's folder, or of
    a file that's in none."""
    top, slash, rest = path.partition("/")
    if its := ctx.its_id:
        top = ids.named(top, its, folder=bool(slash))
    return f"{host_folder(ctx.url)}/{top}{slash}{rest}"


def _item(said: Any, ctx: RunContext) -> Item | None:
    """A file, as the runner says it; None of anything else it says, or of one without a web link.
    Checked here: other programs ask for its size and pictures by what it says."""
    if not isinstance(said, dict) or not safe_path(path := str(said.get("path") or "")):
        return None
    if not _LINK.fullmatch(url := str(said.get("url"))):
        return None
    name = path.partition("/")[2] or path  # (from the share's own folder)
    picture = os.path.splitext(name)[1][1:].lower() in PICTURES
    thumb = str(said.get("thumb") or (url if picture else ""))
    headers = {
        k: v
        for k, v in (said.get("headers") or {}).items()
        if _HEADER.fullmatch(f"{k}: {v}")  # (curl reads "@file" as a file of them)
    }
    return Item(
        key=str(said["key"]),
        name=name,
        size=said.get("size"),
        date=said.get("date"),
        url=url,
        thumb=thumb if _LINK.fullmatch(thumb) else None,
        data={"path": _place(ctx, path), "headers": headers},
    )


def _top(items: list[Item]) -> str | None:
    """The folder that all of the files are in: the share's."""
    tops = {tuple(((i.data or {}).get("path") or "").split("/")[1:-1][:1]) for i in items}
    return next(iter(tops))[0] if len(tops) == 1 and () not in tops else None
