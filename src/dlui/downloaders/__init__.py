"""Downloader plugins. See ``base.Downloader`` for the interface."""

from dlui.downloaders.base import Downloader, Item, JobState, Media, Outcome, RunContext
from dlui.downloaders.registry import AUTO, Registry, default_registry

__all__ = [
    "AUTO",
    "Downloader",
    "Item",
    "JobState",
    "Media",
    "Outcome",
    "Registry",
    "RunContext",
    "default_registry",
]
