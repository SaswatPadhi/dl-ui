"""The set of available downloaders, and Auto tool selection."""

from __future__ import annotations

import logging
from importlib.metadata import entry_points
from typing import Any

from dlui.downloaders.auto import TOOLS, Preference, best
from dlui.downloaders.base import Downloader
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

FOLDERS = "opendir"  # the tool that lists a folder's files (a page at a folder's link may be one)
APART = "cyberdl"  # a program of its own, which may not be installed
# How well a tool fits a link (``Downloader.score``), where it's the user's word that it has the
# link's site (``Preference.exceptions``): over any other, or, where it doesn't know the link
# itself, over those that only guess
GIVEN, GIVEN_UNKNOWN = 1000, 60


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

    def resolve(self, url: str) -> Downloader:
        """The best tool for ``url``."""
        return self._order(url)[0]

    def _order(self, url: str) -> list[Downloader]:
        """The tools that may have ``url``, the best for it first: the one that the user gives its
        site; then as they score it (ties: the earlier registered). Of those that know its site
        alike, one whose extractor for it works goes before one whose doesn't, then the one that's
        best there (``auto.BEST``), then by the user's order."""
        given, first = self.preference.exception(url), best(url)

        def fit(tool: Downloader) -> tuple[int, ...]:
            if tool.id == given and tool.refuses(url) is None:
                return (GIVEN if tool.takes(url) else GIVEN_UNKNOWN,)
            if tool.id not in TOOLS or not tool.knows_site(url):
                return (tool.score(url),)
            place = self.preference.priority.index(tool.id)
            return tool.score(url), tool.works(url), tool.id == first, -place

        fits = {tool: fit(tool) for tool in self._tools.values() if self._there(tool)}
        return sorted((t for t in fits if fits[t][0] > 0), key=fits.__getitem__, reverse=True)

    def _there(self, tool: Downloader) -> bool:
        """Whether a tool is installed (the others come with dl-ui, or say so as they run)."""
        if tool.id != APART:
            return True
        if tool.id in self.versions:
            return bool(self.versions[tool.id])
        return bool(tool.installed_in())  # (dl-ui starts: its version takes seconds)

    def _after(self, url: str, tool: Downloader) -> list[Downloader]:
        """The tools that may have ``url`` after ``tool``, in order: none where the user gives
        ``tool`` its site."""
        if self.preference.exception(url) == tool.id:
            return []
        order = self._order(url)
        at = next((n for n, other in enumerate(order) if other.id == tool.id), len(order))
        return order[at + 1 :]

    def fallback(
        self, url: str, tool: Downloader, given: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Where Auto picked ``tool``: the one to take the link over if it isn't ``tool``'s after
        all, or ``tool`` finds nothing there, with its options as ``given`` (by tool, as the link
        was added with them; its defaults where they aren't valid), and what comes after that one
        (``"next"``). It's the next that knows the link's site; or, where ``tool`` only guessed
        what the link is (``Downloader.on_a_hunch``), the next that doesn't guess, and beside it
        the one that lists folders, for a page at a folder's link (``"folder"``: open-dir, but for
        its own). None where there's none."""
        after, hunch = self._after(url, tool), tool.on_a_hunch(url)
        guess = hunch and not tool.knows_site(url)
        if guess:
            others = [t for t in after if not t.on_a_hunch(url)]
        elif hunch and not self._recognized(url):  # (by its host alone: it may be anything)
            others = after
        else:
            others = [t for t in after if t.knows_site(url)]
        if not others:
            return None
        other = others[0]
        found: dict[str, Any] = {"tool": other.id, "options": _options(other, given)}
        if then := self.fallback(url, other, given):
            found["next"] = then
        if guess and (folders := self._tools.get(FOLDERS)) and folders.id != tool.id:
            found["folder"] = {"tool": folders.id, "options": _options(folders, given)}
        return found

    def _recognized(self, url: str) -> bool:
        """Whether a tool has an extractor for a link, by what it looks like, not by its host
        alone (as cyberdrop-dl has)."""
        return any(t.knows_site(url) and not t.tentative for t in self._tools.values())

    def for_page(self, url: str, tool: Downloader) -> dict[str, Any] | None:
        """The tool for a link of ``tool``'s that's named as a file is, but led to a web page: the
        next with an extractor of its own for it, or that the user gives its site, with its
        options as by default. None if there's none (yt-dlp's generic one finds no file on a
        page)."""
        given = self.preference.exception(url)
        others = (t for t in self._after(url, tool) if t.id == given or t.extracts(url))
        other = next(others, None)
        return {"tool": other.id, "options": _options(other, None)} if other else None

    async def detect_versions(self) -> None:
        for downloader in self._tools.values():
            self.versions[downloader.id] = await downloader.version()


def given_after(fallback: dict[str, Any] | None) -> dict[str, Any]:
    """The options that a link's other tools were given, by tool (``Registry.fallback``)."""
    given: dict[str, Any] = {}
    while fallback:
        for after in filter(None, (fallback, fallback.get("folder"))):
            given[after["tool"]] = after["options"]
        fallback = fallback.get("next")
    return given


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
