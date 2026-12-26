"""The set of available downloaders, and Auto tool selection."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any
from urllib.parse import urlsplit

from dlui.downloaders.base import Downloader, is_web_url
from dlui.downloaders.curl import Curl
from dlui.downloaders.cyberdl import Cyberdl
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.gallerydl import GalleryDl
from dlui.downloaders.megatools import Megatools
from dlui.downloaders.opendir import OpenDirectory
from dlui.downloaders.ytdlp import YtDlp
from dlui.errors import UserError

log = logging.getLogger(__name__)

AUTO = "auto"
ENTRY_POINT_GROUP = "dlui.downloaders"

# The two tools that both know many sites (X, Reddit, TikTok, …), each by an extractor of its
# own: Auto picks the one the settings prefer, but the other on the sites they name.
BOTH = ("gallerydl", "ytdlp")
FOLDERS = "opendir"  # the tool that lists a folder's files (a page at a folder's link may be one)
SHARES = "cyberdl"  # the tool that lists what's shared on the sites the settings give it
RECIPES = "filehost"  # the tool for hosts that the user has a recipe for: before any other there
PREFERRED = "gallerydl"  # (galleries' pictures as well as their videos, which it hands yt-dlp)
# yt-dlp's on video sites, by default (where gallery-dl knows one only by its posts, say)
EXCEPTIONS = (
    *("youtube.com", "youtu.be", "vimeo.com", "twitch.tv", "tiktok.com", "tiktokv.com"),
    *("dailymotion.com", "dai.ly", "soundcloud.com", "bandcamp.com", "nicovideo.jp", "nico.ms"),
    *("rumble.com", "odysee.com", "lbry.tv", "streamable.com", "kick.com", "mixcloud.com"),
    *("bitchute.com", "vk.com", "vk.ru", "vkvideo.ru", "ted.com"),
)
# cyberdrop-dl's, by default: sites that files are shared on, which the others don't know, or only
# for their videos
SHARING = (
    *("dropbox.com", "drive.google.com", "docs.google.com", "drive.usercontent.google.com"),
    *("photos.google.com", "photos.app.goo.gl", "1drv.ms", "onedrive.live.com", "box.com"),
    *("pcloud.com", "pcloud.link", "pc.cd", "disk.yandex.com", "disk.yandex.ru", "yadi.sk"),
    *("cloud.mail.ru", "mediafire.com", "1fichier.com", "buzzheavier.com", "bzzhr.co", "send.now"),
    *("transfer.it", "upload.ee", "rootz.so", "origrid.io", "iceyfile.com", "nova.storage"),
    *("picdrop.com", "apkmirror.com"),
)
MAX_EXCEPTIONS = 1000
_DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")


def domain(text: str) -> str:
    """A site's domain, as a line of the exceptions has it: in lower case and ASCII (IDNA),
    without a scheme, a path, a port, ``www.`` or ``*.``: "tiktok.com" of
    "https://www.TikTok.com/@someone". ValueError if it isn't one."""
    found = text.strip().lower()
    if "://" in found:
        try:
            found = urlsplit(found).hostname or ""
        except ValueError:
            found = ""
    found = found.split("/", 1)[0].rsplit(":", 1)[0] if found.count(":") <= 1 else ""
    found = found.strip(".").removeprefix("*.").removeprefix("www.")
    try:
        found = found.encode("idna").decode("ascii")
    except UnicodeError:
        found = ""
    if not _DOMAIN.fullmatch(found):
        raise ValueError(f"Not a site's domain: {text.strip()!r}")
    return found


def host(url: str) -> str:
    """The host of ``url`` as ``domain`` writes domains, or ""."""
    try:
        name = (urlsplit(url.strip()).hostname or "").rstrip(".")
        return name.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return ""


@dataclass(frozen=True)
class Preference:
    """What Auto picks by the settings' word. Where yt-dlp and gallery-dl both know a link's site:
    ``tool``, but the other on the sites of ``exceptions``. And cyberdrop-dl for the links of the
    sites of ``sharing``. (Domains, each with its subdomains.)"""

    tool: str = PREFERRED
    exceptions: tuple[str, ...] = EXCEPTIONS
    sharing: tuple[str, ...] = SHARING

    def pick(self, url: str) -> str:
        excepted = _among(url, self.exceptions)
        return next(t for t in BOTH if t != self.tool) if excepted else self.tool

    def shares(self, url: str) -> bool:
        return _among(url, self.sharing)

    @classmethod
    def made(
        cls,
        tool: str | None,
        exceptions: list[str] | None,
        sharing: list[str] | None = None,
    ) -> Preference:
        """One as given, its domains written as ``domain`` writes them (each once, in their
        order); None for any of it: the default. ValueError for a tool or a line that isn't one."""
        if tool is not None and tool not in BOTH:
            raise ValueError(f"Auto prefers one of {', '.join(BOTH)}, not {tool!r}")
        return cls(tool or PREFERRED, _sites(exceptions, EXCEPTIONS), _sites(sharing, SHARING))

    @classmethod
    def loaded(
        cls, tool: str | None, exceptions: str | None, sharing: str | None = None
    ) -> Preference:
        """One as the settings keep it; the default where they don't (or keep it wrong)."""
        try:
            return cls.made(tool, json.loads(exceptions or "null"), json.loads(sharing or "null"))
        except (ValueError, TypeError, AttributeError):
            log.warning("Auto's preference in the settings isn't one: the default instead")
            return cls()

    def kept(self) -> dict[str, str]:
        """It as the settings keep it, by their names: a list that's the default is kept as such,
        for that to be a newer dl-ui's."""
        exceptions = None if self.exceptions == EXCEPTIONS else self.exceptions
        sharing = None if self.sharing == SHARING else self.sharing
        lists = {"auto_except": json.dumps(exceptions), "auto_cyberdl": json.dumps(sharing)}
        return {"auto_prefer": self.tool, **lists}

    def public(self) -> dict[str, object]:
        lists = {"except": list(self.exceptions), "cyberdl": list(self.sharing)}
        return {"prefer": self.tool, **lists}


def _sites(lines: list[str] | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if lines is None:
        return default
    if len(lines) > MAX_EXCEPTIONS:
        raise ValueError(f"At most {MAX_EXCEPTIONS} sites")
    return tuple(dict.fromkeys(domain(line) for line in lines if line.strip()))


def _among(url: str, domains: tuple[str, ...]) -> bool:
    """Whether a link is on one of these sites, or a subdomain of one."""
    at = host(url)
    return any(at == d or at.endswith(f".{d}") for d in domains)


class Registry:
    def __init__(self, downloaders: list[Downloader]) -> None:
        self._tools: dict[str, Downloader] = {}
        self.versions: dict[str, str | None] = {}
        self.preference = Preference()
        for downloader in downloaders:
            self.add(downloader)

    def add(self, downloader: Downloader) -> None:
        if not downloader.id or downloader.id == AUTO:
            raise ValueError(f"invalid downloader id {downloader.id!r}")
        self._tools[downloader.id] = downloader

    def get(self, tool_id: str) -> Downloader:
        return self._tools[tool_id]

    def find(self, tool_id: str) -> Downloader | None:
        """The tool, or None if dl-ui has no such tool (a job's that's no longer here)."""
        return self._tools.get(tool_id)

    def __contains__(self, tool_id: str) -> bool:
        return tool_id in self._tools

    def all(self) -> list[Downloader]:
        return list(self._tools.values())

    def resolve(self, url: str, without: str = "") -> Downloader:
        """The best tool for ``url`` (but ``without``): the one that scores it highest (ties: the
        earlier registered), but where that's yt-dlp or gallery-dl and both know its site, the
        one the preference picks; and cyberdrop-dl, if it's installed, for the sites it's given
        there, but for a host that the user has a recipe for."""
        return self._best(url, [tool for tool in self._tools.values() if tool.id != without])

    def _best(self, url: str, tools: list[Downloader]) -> Downloader:
        best = max(tools, key=lambda downloader: downloader.score(url))
        shares = next((tool for tool in tools if tool.id == SHARES), None)
        if shares and best.id != RECIPES and self._shared(url):
            return shares
        pair = [self._tools.get(tool) for tool in BOTH]
        if best.id in BOTH and all(t is not None and t.knows_site(url) for t in pair):
            return self._tools[self.preference.pick(url)]
        return best

    def _shared(self, url: str) -> bool:
        """Whether Auto gives ``url`` to cyberdrop-dl: the site is one of its, and it's there."""
        if not (is_web_url(url) and self.preference.shares(url)):
            return False
        if SHARES in self.versions:
            return bool(self.versions[SHARES])
        return bool(self._tools[SHARES].installed_in())  # (dl-ui starts: its version takes seconds)

    def fallback(
        self, url: str, tool: Downloader, given: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Where Auto picked ``tool`` on a hunch (``Downloader.on_a_hunch``): the tool it would
        pick next, but none it would have on a hunch too (open-dir's next is yt-dlp, not curl),
        with its options as ``given`` (by tool, as the link was added with them; its
        defaults where they aren't valid), to take the link over if it isn't ``tool``'s kind
        after all; and the one that lists folders, for a page at a folder's link
        (``"folder"``: open-dir's, but its own). None otherwise."""
        if not tool.on_a_hunch(url):
            return None
        others = [t for t in self._tools.values() if t is not tool and not t.on_a_hunch(url)]
        if not others:
            return None
        other = self._best(url, others)
        found: dict[str, Any] = {"tool": other.id, "options": _options(other, given)}
        if (folders := self._tools.get(FOLDERS)) and folders is not tool:
            found["folder"] = {"tool": folders.id, "options": _options(folders, given)}
        return found

    def for_page(self, url: str, tool: Downloader) -> dict[str, Any] | None:
        """The tool for a link of ``tool``'s that's named as a file is, but led to a web page: one
        with an extractor of its own for it, with its options as by default. None if there's
        none (yt-dlp's generic one finds no file on a page)."""
        others = [t for t in self._tools.values() if t is not tool and t.extracts(url)]
        if not others:
            return None
        other = self._best(url, others)
        return {"tool": other.id, "options": _options(other, None)}

    async def detect_versions(self) -> None:
        for downloader in self._tools.values():
            self.versions[downloader.id] = await downloader.version()


def _options(tool: Downloader, given: dict[str, Any] | None) -> dict[str, Any]:
    """``tool``'s options as ``given`` (by tool); its defaults where they aren't valid."""
    raw = (given or {}).get(tool.id)
    try:
        return tool.validate(raw if isinstance(raw, dict) else None)
    except UserError:  # (as they'd be by default instead)
        return tool.validate(None)


def default_registry() -> Registry:
    tools = [YtDlp(), GalleryDl(), Cyberdl(), Megatools(), FileHost(), Curl(), OpenDirectory()]
    registry = Registry(tools)
    # Third-party plugins: expose a Downloader subclass under the
    # "dlui.downloaders" entry-point group in your package metadata.
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            registry.add(ep.load()())
        except Exception:
            log.exception("could not load downloader plugin %s", ep.name)
    return registry
