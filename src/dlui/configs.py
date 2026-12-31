"""The tools' config files: GLOBAL, which each download gets, and each proxy profile's, which its
downloads get over it.

    /config/<tool>/<file>                        GLOBAL
    /config/profiles/<profile>/<tool>/<file>     a profile's

A download goes by GLOBAL, then by its profile's, then by its own options. The tools read the files
themselves; dl-ui reads from them what its pages show (``options``). The files are the user's, who
may edit them on disk too: each is read again once it's another.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import shutil
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from dlui import safefs
from dlui.downloaders import Downloader, Registry
from dlui.downloaders.configs import PROFILES
from dlui.downloaders.options import Options
from dlui.store import Store

log = logging.getLogger(__name__)

GLOBAL = ""  # in a profile's place
_SETTING = "configs"
# What starts the rest of a config file that was there before dl-ui wrote its defaults above it
_BEFORE = "# Previous settings (override the above)\n"


class Configs:
    def __init__(self, config_dir: Path, registry: Registry, store: Store) -> None:
        self.config_dir, self.registry, self.store = config_dir, registry, store
        # By profile: the tools (their folders in /config) whose GLOBAL it goes without
        self.apart: dict[str, set[str]] = {}
        # Why a tool doesn't take one, by tool and profile, and which one that's of (``_seen``);
        # ``changed`` is awaited as there's another of those, or one less
        self.problems: dict[str, dict[str, str]] = {}
        self.changed: Callable[[], Awaitable[Any]] | None = None
        self._checked: dict[tuple[str, str], tuple[int, int] | None] = {}
        self._checking = asyncio.Lock()  # (by one asker at a time: others may ask of the same)
        self._texts: dict[Path, tuple[tuple[int, int], str]] = {}
        self._looking: asyncio.Task | None = None

    async def start(self) -> None:
        """Write each tool's first GLOBAL, where there's none; at dl-ui's own first start with
        config files, above what the user has there already too (``ConfigFile.above``)."""
        saved = json.loads(await self.store.get_setting(_SETTING) or "{}")
        self.apart = {profile: set(tools) for profile, tools in saved.get("apart", {}).items()}
        await asyncio.to_thread(self._write_first, add=not saved)
        await self._save()

    def _write_first(self, add: bool) -> None:
        for tool in self._tools():
            assert tool.config
            path, first = self.path(tool, GLOBAL), tool.config.first
            if os.path.lexists(path) and not (add and tool.config.above):
                continue
            try:
                had = safefs.read(path, self.config_dir)
                if had is None and os.path.lexists(path):
                    raise OSError("symbolic link")
                self.write(path, first + (f"\n{_BEFORE}{had.decode('utf-8-sig')}" if had else ""))
                if not had:
                    self.took(tool, GLOBAL, None)  # (its tool isn't asked)
            except (OSError, ValueError) as exc:
                log.warning("Cannot add dl-ui's defaults to %s: %s", path, exc)

    def write(self, path: Path, text: str) -> None:
        """Write a config file whole, making its folder; never through a link."""
        safefs.makedirs(path.parent, self.config_dir)
        safefs.write(path, self.config_dir, text)

    async def _save(self) -> None:
        apart = {profile: sorted(tools) for profile, tools in self.apart.items() if tools}
        await self.store.set_setting(_SETTING, json.dumps({"apart": apart}))

    def _tools(self) -> list[Downloader]:
        return [tool for tool in self.registry.all() if tool.config]

    # --- the files --------------------------------------------------------------------------------

    def path(self, tool: Downloader, profile: str) -> Path:
        file = tool.config
        assert file
        base = self.config_dir / PROFILES / profile if profile else self.config_dir
        return base / file.folder / file.name

    def uses_global(self, tool: Downloader, profile: str) -> bool:
        assert tool.config
        return tool.config.folder not in self.apart.get(profile, ())

    async def use_global(self, tool: Downloader, profile: str, use: bool) -> None:
        assert tool.config
        tools = self.apart.setdefault(profile, set())
        (tools.discard if use else tools.add)(tool.config.folder)
        await self._save()

    def _text(self, path: Path) -> str | None:
        """What a file says; None if there's none, or it can't be read."""
        if (stamp := _seen(path)) is None:
            return None
        if (kept := self._texts.get(path)) and kept[0] == stamp:
            return kept[1]
        try:
            text = path.read_text("utf-8-sig", "replace")
        except OSError:
            return None
        self._texts[path] = stamp, text
        return text

    # --- what they say ----------------------------------------------------------------------------

    def said(self, tool: Downloader, profile: str) -> dict[str, Any]:
        """What the config files of a profile's downloads say (``Downloader.configured``)."""
        paths = [self.path(tool, GLOBAL)] if self.uses_global(tool, profile) else []
        paths += [self.path(tool, profile)] if profile else []
        return _configured(tool, tuple(text for path in paths if (text := self._text(path))))

    def options(self, tool: Downloader, profile: str, own: dict[str, Any]) -> Options:
        """A download's options, all of them: its ``own``, over what those say."""
        return tool.over(own, self.said(tool, profile) if tool.config else None)

    def defaults(self, tool: Downloader, profiles: list[str]) -> dict[str, dict[str, Any]]:
        """A tool's options for a download with none of its own, by GLOBAL (""), and by each profile
        that goes by more, or less, than that."""
        keys = {spec.key for spec in tool.options}
        its = [p for p in profiles if tool.config and self._differs(tool, p)]
        return {
            profile: {k: v for k, v in self.options(tool, profile, {}).items() if k in keys}
            for profile in [GLOBAL, *its]
        }

    def _differs(self, tool: Downloader, profile: str) -> bool:
        return self.path(tool, profile).is_file() or not self.uses_global(tool, profile)

    # --- whether their tools take them ------------------------------------------------------------

    async def refused(
        self, tool: Downloader, profile: str, text: str, use_global: bool
    ) -> str | None:
        """Why a tool doesn't take a profile's config file of this text, as it's run on it; None: it
        does. ``use_global``: its downloads go by GLOBAL too, and can read what's beside that.
        Raises TimeoutError if it doesn't say in time."""
        whose = dict.fromkeys((GLOBAL, profile) if use_global else (profile,))
        read = [self.path(tool, its).parent for its in whose]
        try:
            why = await tool.refuses_config(text, read)
        except TimeoutError:  # (an OSError too)
            raise
        except OSError:  # (it isn't installed)
            return None
        return why and f"{tool.name}: {why}"

    def look(self, profiles: list[str]) -> None:
        """Have the tools check the files that are new to dl-ui, or others by now, edited on disk
        (after another look, if there's one)."""
        before = self._looking

        async def look() -> None:
            if before:
                await asyncio.wait([before])
            for tool in self._tools():
                for profile in [GLOBAL, *profiles]:
                    await self._check(tool, profile)

        self._looking = asyncio.create_task(look())

    async def refusal(self, tool: Downloader, profile: str, name: str) -> str | None:
        """Why a profile's (``name``) next download with a tool can't start: a config file that it
        goes by isn't taken, as it is now."""
        for one in (tool, *map(self.registry.get, tool.also)):
            its = [GLOBAL] if one.config and self.uses_global(one, profile) else []
            for of in [*its, profile] if one.config else []:
                await self._check(one, of)
                if why := self.problems.get(one.id, {}).get(of):
                    return f"{name if of else 'GLOBAL'} config rejected by {why}"
        return None

    async def _check(self, tool: Downloader, profile: str) -> None:
        path, key = self.path(tool, profile), (tool.id, profile)
        async with self._checking:
            stamp = await asyncio.to_thread(_seen, path)
            if key in self._checked and self._checked[key] == stamp:
                return
            was = self.problems.get(tool.id, {}).get(profile)
            text = await asyncio.to_thread(self._text, path)
            try:
                also = self.uses_global(tool, profile)
                why = await self.refused(tool, profile, text, also) if text else None
            except TimeoutError:  # (asked again the next time)
                log.warning("Could not check %s: %s timed out", path, tool.name)
                return
            self.took(tool, profile, why, stamp)
        if why != was:
            if why:
                log.warning("Config %s rejected by %s", path, why)
            if self.changed:
                await self.changed()

    def took(
        self, tool: Downloader, profile: str, why: str | None, stamp: tuple[int, int] | None = None
    ) -> None:
        """Note whether a tool took a file as it is now (``stamp``: as it was then)."""
        self._checked[tool.id, profile] = stamp or _seen(self.path(tool, profile))
        said = self.problems.setdefault(tool.id, {})
        said.pop(profile, None)
        if why:
            said[profile] = why

    async def forget(self, profile: str) -> None:
        """A profile was deleted: its config files go too."""
        await asyncio.to_thread(shutil.rmtree, self.config_dir / PROFILES / profile, True)
        if self.apart.pop(profile, None):
            await self._save()
        for said in self.problems.values():
            said.pop(profile, None)
        if self.changed:  # (a new one of its name has its id: the pages have what this one's said)
            await self.changed()

    async def stop(self) -> None:
        if self._looking:
            self._looking.cancel()
            await asyncio.wait([self._looking])


def _seen(path: Path) -> tuple[int, int] | None:
    """Which version of a file is there; None: none (nor something else than a file)."""
    with contextlib.suppress(OSError):
        if stat.S_ISREG((info := path.stat()).st_mode):
            return info.st_mtime_ns, info.st_size
    return None


@functools.lru_cache(maxsize=256)
def _configured(tool: Downloader, texts: tuple[str, ...]) -> dict[str, Any]:
    try:
        return tool.configured(texts)
    except (ValueError, AttributeError, TypeError, LookupError, RecursionError):
        return {}  # (not what it should be: if its tool doesn't take it, ``_check`` says so)
