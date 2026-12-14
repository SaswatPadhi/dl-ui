"""The set of available downloaders, and Auto tool selection."""

from __future__ import annotations

import logging
from importlib.metadata import entry_points

from dlui.downloaders.base import Downloader
from dlui.downloaders.curl import Curl
from dlui.downloaders.gallerydl import GalleryDl
from dlui.downloaders.megatools import Megatools
from dlui.downloaders.ytdlp import YtDlp

log = logging.getLogger(__name__)

AUTO = "auto"
ENTRY_POINT_GROUP = "dlui.downloaders"


class Registry:
    def __init__(self, downloaders: list[Downloader]) -> None:
        self._tools: dict[str, Downloader] = {}
        self.versions: dict[str, str | None] = {}
        for downloader in downloaders:
            self.add(downloader)

    def add(self, downloader: Downloader) -> None:
        if not downloader.id or downloader.id == AUTO:
            raise ValueError(f"invalid downloader id {downloader.id!r}")
        self._tools[downloader.id] = downloader

    def get(self, tool_id: str) -> Downloader:
        return self._tools[tool_id]

    def __contains__(self, tool_id: str) -> bool:
        return tool_id in self._tools

    def all(self) -> list[Downloader]:
        return list(self._tools.values())

    def resolve(self, url: str) -> Downloader:
        """The best tool for ``url``. Ties go to the earlier-registered tool."""
        return max(self._tools.values(), key=lambda downloader: downloader.score(url))

    async def detect_versions(self) -> None:
        for downloader in self._tools.values():
            self.versions[downloader.id] = await downloader.version()


def default_registry() -> Registry:
    registry = Registry([YtDlp(), GalleryDl(), Megatools(), Curl()])
    # Third-party plugins: expose a Downloader subclass under the
    # "dlui.downloaders" entry-point group in your package metadata.
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            registry.add(ep.load()())
        except Exception:
            log.exception("could not load downloader plugin %s", ep.name)
    return registry
