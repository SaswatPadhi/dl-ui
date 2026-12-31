"""Config editor API: a tool's config files, GLOBAL and each proxy profile's (``dlui.configs``).

They may have the user's own passwords in them, for sites: whoever is signed in reads them here, as
they do the plugins, which any of the tools' runs can read as well. A file is saved once its tool
takes it. Symbolic links, unreadable files, files that are not UTF-8 text and files over 1 MB are
listed but read-only.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from dlui.api.common import Route, Svc
from dlui.api.plugins import LIMIT, LINK_NOTE, decoded, linked, read_whole, writable
from dlui.api.system import publish_tools
from dlui.configs import GLOBAL
from dlui.downloaders.base import Downloader
from dlui.filehosts.hosts import BIGGEST
from dlui.proxies import DIRECT_ID
from dlui.services import Services

router = APIRouter(route_class=Route)


class ConfigText(BaseModel):
    text: str


class ConfigIn(ConfigText):
    use_global: bool = True  # a profile's: whether its downloads go by GLOBAL too, under it


async def _tool(svc: Services, tool_id: str, profile: str = GLOBAL) -> Downloader:
    tool = svc.registry.find(tool_id)
    if tool is None or tool.config is None:
        raise HTTPException(404, "Unknown tool, or tool does not support config files")
    if profile not in {GLOBAL, *await _profiles(svc)}:
        raise HTTPException(404, "Proxy profile not found")
    return tool


async def _profiles(svc: Services) -> list[str]:
    return [DIRECT_ID, *(profile.id for profile in await svc.store.list_proxies())]


def _fits(text: str) -> None:
    if len(text.encode()) > BIGGEST:
        raise HTTPException(422, f"File exceeds {LIMIT}")


def _unused(svc: Services, tool: Downloader, text: str) -> dict[str, list[str] | None]:
    """The lines of a config that do nothing, as they are, each once: those that dl-ui's own options
    go over (``beaten``), and those of settings that its tool doesn't know (``unknown``)."""
    lines = text.split("\n")
    beaten = tool.beaten(text, svc.manager.speed_limit)
    unknown = tool.unknown(text, svc.settings.config_dir)
    return {
        "beaten": sorted({lines[n - 1] for n in beaten}),
        "unknown": None if unknown is None else sorted({lines[n - 1] for n in unknown}),
    }


def _at(svc: Services, tool: Downloader, profile: str) -> tuple[Path, str]:
    """A config file by its path in /config, whose links are found on the way (``linked``)."""
    config = svc.settings.config_dir
    return config, svc.manager.configs.path(tool, profile).relative_to(config).as_posix()


def _config(svc: Services, tool: Downloader, profile: str) -> dict[str, Any]:
    configs, where = svc.manager.configs, _at(svc, tool, profile)
    path = configs.path(tool, profile)
    text, locked = "", LINK_NOTE if linked(*where) else None  # (none there yet, too)
    exists = path.exists() or path.is_symlink()
    if exists and not locked:
        try:
            text = decoded(read_whole(*where))
        except HTTPException as exc:
            locked = exc.detail
    return {
        "text": text,
        "exists": exists,
        "locked": locked,
        "use_global": configs.uses_global(tool, profile),
        "problem": configs.problems.get(tool.id, {}).get(profile),
        **_unused(svc, tool, text),
    }


async def _listed(svc: Services, tool: Downloader) -> dict[str, Any]:
    assert tool.config
    profiles = [GLOBAL, *await _profiles(svc)]

    def look() -> dict[str, Any]:
        return {profile: _config(svc, tool, profile) for profile in profiles}

    folder = svc.settings.config_dir / tool.config.folder
    return {
        "file": f"{tool.config.folder}/{tool.config.name}",
        "language": tool.config.language,
        "first": tool.config.first,
        "writable": await asyncio.to_thread(writable, folder),
        "configs": await asyncio.to_thread(look),
    }


@router.get("/tools/{tool_id}/configs")
async def list_configs(tool_id: str, svc: Svc) -> dict[str, Any]:
    """List a tool's config files: GLOBAL (``""``), and each proxy profile's by its id.

    Each has its ``text`` ("" if there's no such file: ``exists``), the reason it is ``locked``, if
    it can't be edited, whether a profile's downloads ``use_global`` too, under it, why its tool
    doesn't take it (``problem``; else null), and its lines that do nothing: those that dl-ui's own
    options go over (``beaten``), and those of settings that its tool doesn't know, but takes
    (``unknown``; null if that can't be told). ``file``: where GLOBAL is in /config (a profile's, by
    the same path in ``profiles/<its id>``); ``language``: ``flags``, ``json``, ``yaml`` or ``ini``;
    ``first``: the text that dl-ui wrote there first. 404 for a tool that has no config file."""
    return await _listed(svc, await _tool(svc, tool_id))


@router.post("/tools/{tool_id}/configs/check")
async def check_config(tool_id: str, body: ConfigText, svc: Svc) -> dict[str, list[str] | None]:
    """Return the lines of a config's ``text`` that do nothing, as it's typed: ``beaten`` and
    ``unknown``, as in the list. (Whether its tool takes it is asked as it's saved.) 422 if it's
    too large to be saved."""
    tool = await _tool(svc, tool_id)
    _fits(body.text)
    return await asyncio.to_thread(_unused, svc, tool, body.text)


@router.put("/tools/{tool_id}/config")
async def write_config(
    tool_id: str, body: ConfigIn, svc: Svc, profile: str = GLOBAL
) -> dict[str, Any]:
    """Create or replace GLOBAL, or a ``profile``'s config file, with ``text``, once its tool takes
    it: it's run on it, with no network.

    422 with what it says if it doesn't (e.g. "yt-dlp: no such option: --embed-all (line 4)").
    409 for a symlink, 403 if the folder can't be written to. Jobs that wait go by it from now on
    (their files are listed again if that changes them), running ones as they next start. Returns
    the updated listing and republishes the tools."""
    tool, configs = await _tool(svc, tool_id, profile), svc.manager.configs
    _fits(body.text)
    try:
        use = body.use_global
        why = await configs.refused(tool, profile, body.text, use) if body.text else None
    except TimeoutError:
        why = f"{tool.name}: timed out while checking the config"
    if why:
        raise HTTPException(422, why)

    def write() -> None:
        path = configs.path(tool, profile)
        if linked(*_at(svc, tool, profile)):
            raise HTTPException(409, LINK_NOTE)
        try:
            configs.write(path, body.text)
        except OSError as exc:  # (a read-only mount, say)
            raise HTTPException(403, f"Cannot write to config folder: {exc.strerror}") from None
        configs.took(tool, profile, None)

    before = await svc.manager.waiting_options(tool)
    await asyncio.to_thread(write)
    if profile != GLOBAL:
        await configs.use_global(tool, profile, body.use_global)
    return await _changed(svc, tool, before)


@router.delete("/tools/{tool_id}/config")
async def delete_config(tool_id: str, svc: Svc, profile: str = GLOBAL) -> dict[str, Any]:
    """Delete GLOBAL, or a ``profile``'s config file, whose downloads go by GLOBAL alone then.

    404 if there is none, 409 for a symlink, 403 if the folder can't be written to. Returns the
    updated listing and republishes the tools."""
    tool, configs = await _tool(svc, tool_id, profile), svc.manager.configs

    def delete() -> None:
        path = configs.path(tool, profile)
        if linked(*_at(svc, tool, profile)):
            raise HTTPException(409, "Cannot delete a symbolic link")
        try:
            path.unlink()
        except FileNotFoundError:
            raise HTTPException(404, "Config not found") from None
        except OSError as exc:
            raise HTTPException(403, f"Cannot write to config folder: {exc.strerror}") from None
        configs.took(tool, profile, None)

    before = await svc.manager.waiting_options(tool)
    await asyncio.to_thread(delete)
    if profile != GLOBAL:
        await configs.use_global(tool, profile, True)
    return await _changed(svc, tool, before)


async def _changed(svc: Services, tool: Downloader, before: dict[str, Any]) -> dict[str, Any]:
    await svc.manager.config_changed(tool, before)
    await publish_tools(svc)
    return await _listed(svc, tool)
