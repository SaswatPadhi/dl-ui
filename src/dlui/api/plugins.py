"""Plugin editor API: list, read, write and delete a tool's plugin files.

Plugins live in the tool's folder under /config (``Downloader.plugin_folder``). The editor lists
them as the tool itself discovers them (``Downloader.plugin_entries``, or file hosts'
loader), so the list always matches the plugins that Settings counts. Writes are validated first
(Python must compile, a file host's must match the plugin schema) and replace the file atomically.

Symbolic links, packaged yt-dlp plugins (.zip, .egg, .whl), unreadable files, files that are not
UTF-8 text and files over 1 MB are listed but read-only. A UTF-8 byte order mark is stripped when a
file is read, so the file is saved without one.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from dlui.api.common import Route, Svc
from dlui.api.system import publish_tools
from dlui.downloaders.base import Downloader
from dlui.filehosts.hosts import BIGGEST, KNOWN, NotOne
from dlui.services import Services

router = APIRouter(route_class=Route)

LANGUAGES = {"modules": "python", "packages": "python", "hosts": "json"}
_ID = r"[A-Za-z_][A-Za-z0-9_]*"
# Allowed paths for a new plugin file, relative to the tool's plugin folder. Existing files keep
# whatever name the tool found them under (see _files).
NAMED = {
    "modules": re.compile(rf"{_ID}\.py"),
    "packages": re.compile(rf"{_ID}/yt_dlp_plugins/(?:{_ID}/)*{_ID}\.py"),
    "hosts": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json"),
}
LINK_NOTE = "Read-only: symbolic link"
LIMIT = f"{BIGGEST >> 20} MB"


class PluginIn(BaseModel):
    text: str


class _Invalid(ValueError):
    """The text to be written is not a valid plugin; the message says why."""


def _tool(svc: Services, tool_id: str) -> Downloader:
    tool = svc.registry.find(tool_id)
    if tool is None or tool.plugin_kind is None:
        raise HTTPException(404, "Unknown tool, or tool does not support plugins")
    return tool


def _folder(svc: Services, tool: Downloader) -> Path:
    return svc.settings.config_dir.joinpath(*tool.plugin_folder)


def linked(folder: Path, path: str) -> bool:
    """Return whether any existing component of ``path`` (relative to ``folder``) is a symlink."""
    at = folder
    for part in path.split("/"):
        at = at / part
        try:
            if stat.S_ISLNK(at.lstat().st_mode):
                return True
        except (FileNotFoundError, NotADirectoryError):
            return False
    return False


def _files(svc: Services, tool: Downloader) -> dict[str, tuple[str, str | None]]:
    """Map each plugin file's path (relative to the plugin folder) to the plugin it belongs to and
    the reason it is read-only, if that follows from its type (a packaged plugin), else None.

    Files are found the way the tool finds plugins, so the list matches Settings: modules for
    gallery-dl and cyberdrop-dl, the modules inside each yt-dlp package folder (a packaged one is
    listed as a single file), and the file host's plugins."""
    config, found = svc.settings.config_dir, {}
    folder = _folder(svc, tool)
    if tool.plugin_kind == "hosts":
        KNOWN.look(config)
        return {f"{plugin}.json": (plugin, None) for plugin in KNOWN.plugins}
    entries = sorted(tool.plugin_entries(config).items(), key=lambda it: it[0].casefold())
    for plugin, entry in entries:
        if tool.plugin_kind == "modules":
            found[entry.name] = (plugin, None)
        elif entry.is_dir():
            modules = entry.joinpath("yt_dlp_plugins").rglob("*.py")
            for module in sorted(modules, key=lambda path: str(path).casefold()):
                if module.is_file():
                    found[module.relative_to(folder).as_posix()] = (plugin, None)
        else:
            found[entry.name] = (plugin, f"Read-only: packaged plugin ({entry.suffix})")
    return found


def _python(data: bytes) -> None:
    """Raise ``_Invalid`` unless ``data`` compiles as Python.

    The source is compiled from bytes, as an import reads it, so a coding declaration and a byte
    order mark are honored."""
    try:
        compile(data, "plugin", "exec", dont_inherit=True)
    except SyntaxError as exc:  # A null byte has no line number; an unknown encoding has line 0.
        where = f" (line {exc.lineno})" if exc.lineno else ""
        raise _Invalid(f"SyntaxError: {exc.msg}{where}") from None
    except (ValueError, RecursionError, MemoryError) as exc:  # E.g. nesting too deep.
        raise _Invalid(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__) from None


def _checked(svc: Services, kind: str, path: str, text: str) -> None:
    """Raise ``_Invalid`` unless ``text`` is a valid plugin for ``kind``: within the size limit,
    then Python that compiles, or a file-host plugin whose JSON and schema are valid."""
    data = text.encode()  # The request body's JSON already rejects lone surrogates.
    if len(data) > BIGGEST:
        raise _Invalid(f"File exceeds {LIMIT}")
    if kind != "hosts":
        _python(data)
        return
    try:
        KNOWN.edited(Path(path).stem, text, svc.settings.config_dir)
    except NotOne as exc:
        detail = str(exc)
        if not detail.startswith("Invalid JSON:"):
            detail = f"Invalid plugin: {detail}"
        raise _Invalid(detail) from None


def read_whole(folder: Path, path: str) -> bytes:
    """Return a plugin or config file's bytes, never following a symlink.

    Raises 404 if the file does not exist, 409 for a symlink, 403 if it can't be read and 422 if
    it is not a regular file, or too large to edit."""
    if linked(folder, path):
        raise HTTPException(409, LINK_NOTE)
    try:
        # (O_NONBLOCK: opening a named pipe would wait for a writer.)
        fd = os.open(folder / path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise HTTPException(422, "Read-only: not a file")
        with os.fdopen(fd, "rb") as file:
            data = file.read(BIGGEST + 1)
    except (FileNotFoundError, NotADirectoryError):
        raise HTTPException(404, "Plugin not found") from None
    except OSError as exc:  # E.g. owned by another user.
        raise HTTPException(403, f"Cannot read file: {exc.strerror}") from None
    if len(data) > BIGGEST:
        raise HTTPException(422, f"Read-only: file exceeds {LIMIT}")
    return data


def decoded(data: bytes) -> str:
    """Decode such a file as UTF-8, dropping a byte order mark (it carries no meaning in UTF-8,
    so the file is saved without it). Raises 422 if the file is not UTF-8."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(422, "Read-only: not a UTF-8 text file") from None


def write(folder: Path, path: str, text: str) -> None:
    """Write ``text`` to a plugin file atomically: to a temporary file next to it, then renamed
    over it, so a tool that loads it reads either the old or the new version. Missing folders are
    created. Neither the file nor any folder on its path may be a symlink."""
    target = folder / path
    if linked(folder, path):
        raise HTTPException(409, LINK_NOTE)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if linked(folder, path):  # A symlink created in the meantime.
            raise HTTPException(409, LINK_NOTE)
        fd, temp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
                file.write(text)
            os.replace(temp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
    except PermissionError:
        raise HTTPException(403, "Cannot write to plugin folder") from None
    except OSError as exc:  # E.g. a read-only mount.
        raise HTTPException(403, f"Cannot write to plugin folder: {exc.strerror}") from None


def writable(folder: Path) -> bool:
    """Return whether a file can be written in ``folder``, or in the nearest existing parent
    that the folder would be created in."""
    at = folder
    while not at.exists() and at.parent != at:
        at = at.parent
    return os.access(at, os.W_OK)


def _listed(svc: Services, tool: Downloader) -> dict[str, Any]:
    """Describe a tool's plugin files for the editor (see ``list_plugins``).

    A file is read-only (``locked``) if it is a symlink, a packaged plugin, not UTF-8 text, over
    the size limit or unreadable. ``why`` says why the tool does not load a plugin: its upstream
    bugs are fixed in the installed version (``Upstream.notes``), the plugin is invalid, the
    Python doesn't compile, or the file can't be read."""
    folder, kind = _folder(svc, tool), str(tool.plugin_kind)
    notes = svc.upstream.notes(svc.upstream.plugins()).get(tool.id, {})
    files = []
    for path, (plugin, locked) in _files(svc, tool).items():
        data = unread = why = None
        if locked is None:
            try:
                data = read_whole(folder, path)
                decoded(data)
            except HTTPException as exc:  # Bytes that aren't UTF-8 are still compiled below.
                locked = exc.detail
                unread = exc.detail if exc.status_code == 403 else None
        if fixed := notes.get(plugin, {}).get("fixed_in"):
            why = f"Not loaded: fixed upstream in {tool.name} {fixed}"
        elif kind == "hosts" and plugin in KNOWN.wrong:
            why = f"Not loaded: {KNOWN.wrong[plugin]}"
        elif unread:  # The tool can't read it either.
            why = f"Not loaded: {unread}"
        elif data is not None and LANGUAGES[kind] == "python":
            try:
                _python(data)
            except _Invalid as exc:
                why = f"Not loaded: {exc}"
        editable = locked is None
        files.append(
            {"path": path, "plugin": plugin, "editable": editable, "locked": locked, "why": why}
        )
    return {
        "folder": "/".join(tool.plugin_folder),
        "writable": writable(folder),
        "language": LANGUAGES[kind],
        "files": files,
    }


@router.get("/tools/{tool_id}/plugins")
async def list_plugins(tool_id: str, svc: Svc) -> dict[str, Any]:
    """List a tool's plugin files in its folder under /config (``folder``).

    Each file has its ``path`` in that folder, the ``plugin`` it belongs to, whether it is
    ``editable``, the reason it is ``locked`` if not, and ``why`` the tool doesn't load it, if it
    doesn't (else null). Also returns whether the folder is ``writable`` and the files'
    ``language`` (``python`` or ``json``). 404 for a tool that does not support plugins."""
    return await asyncio.to_thread(_listed, svc, _tool(svc, tool_id))


@router.post("/tools/{tool_id}/plugins/check", status_code=204)
async def check_plugin(tool_id: str, body: PluginIn, svc: Svc) -> None:
    """Validate a Python plugin's ``text`` as it's typed (max size, then Python compile).
    422 with the reason if it's invalid."""
    tool = _tool(svc, tool_id)
    kind = str(tool.plugin_kind)
    if kind == "hosts":
        raise HTTPException(404, "Use /plugins/{plugin}/check for file-host plugins")
    try:
        await asyncio.to_thread(_checked, svc, kind, "", body.text)
    except _Invalid as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/tools/{tool_id}/plugins/{path:path}")
async def read_plugin(tool_id: str, path: str, svc: Svc) -> dict[str, str]:
    """Return a plugin file's ``text``, without a byte order mark.

    404 if it is not one of the tool's plugin files, 409 for a symlink, 403 if it can't be read,
    422 if it can't be edited as text (a packaged plugin, not UTF-8, over 1 MB)."""
    tool = _tool(svc, tool_id)
    plugin, locked = (await asyncio.to_thread(_files, svc, tool)).get(path, (None, None))
    if plugin is None:
        raise HTTPException(404, "Plugin not found")
    if locked:
        raise HTTPException(422, locked)
    data = await asyncio.to_thread(read_whole, _folder(svc, tool), path)
    return {"text": decoded(data)}


@router.put("/tools/{tool_id}/plugins/{path:path}")
async def write_plugin(tool_id: str, path: str, body: PluginIn, svc: Svc) -> dict[str, Any]:
    """Create or replace a plugin file with ``text``, once it validates.

    422 with the reason if it doesn't (e.g. "SyntaxError: invalid syntax (line 4)"), or if a new
    file's name isn't a valid plugin name. Missing folders are created. 409 for a symlink, 403 if
    the folder can't be written to. Returns the updated listing and republishes the tools."""
    tool = _tool(svc, tool_id)
    kind = str(tool.plugin_kind)
    plugin, locked = (await asyncio.to_thread(_files, svc, tool)).get(path, (None, None))
    if locked:
        raise HTTPException(422, locked)
    if plugin is None and not NAMED[kind].fullmatch(path):
        raise HTTPException(422, "Invalid plugin name")
    try:
        await asyncio.to_thread(_checked, svc, kind, path, body.text)
    except _Invalid as exc:
        raise HTTPException(422, str(exc)) from None
    await asyncio.to_thread(write, _folder(svc, tool), path, body.text)
    await publish_tools(svc)
    return await asyncio.to_thread(_listed, svc, tool)


@router.delete("/tools/{tool_id}/plugins/{path:path}")
async def delete_plugin(tool_id: str, path: str, svc: Svc) -> dict[str, Any]:
    """Delete a plugin file, and any folders of its package that it leaves empty.

    404 if it is not one of the tool's plugin files, 409 for a symlink, 422 for a packaged plugin,
    403 if the folder can't be written to. Returns the updated listing and republishes the
    tools."""
    tool = _tool(svc, tool_id)
    folder = _folder(svc, tool)
    plugin, locked = (await asyncio.to_thread(_files, svc, tool)).get(path, (None, None))
    if plugin is None:
        raise HTTPException(404, "Plugin not found")
    if locked:
        raise HTTPException(422, locked)

    def delete() -> None:
        if linked(folder, path):
            raise HTTPException(409, "Cannot delete a symbolic link")
        target = folder / path
        try:
            target.unlink()
        except FileNotFoundError:
            raise HTTPException(404, "Plugin not found") from None
        except PermissionError:
            raise HTTPException(403, "Cannot write to plugin folder") from None
        except OSError as exc:  # E.g. a read-only mount.
            raise HTTPException(403, f"Cannot write to plugin folder: {exc.strerror}") from None
        for empty in target.relative_to(folder).parents[:-1]:  # Up to the package's own folder.
            try:
                (folder / empty).rmdir()
            except OSError:  # Not empty: keep it.
                break

    await asyncio.to_thread(delete)
    await publish_tools(svc)
    return await asyncio.to_thread(_listed, svc, tool)
