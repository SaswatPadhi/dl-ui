"""The trash: files and folders deleted from the downloads, kept in their ``.trash`` (hidden, as
``.dl-ui`` is) for 30 days, until they're put back or purged.

Each deletion is a folder of its own there, ``.trash/<id>/<name>``: what was deleted, moved
whole under its own name (a rename on the same file system: at once, nothing copied), so that
two of the same name never meet. The database says where each was, and which of the jobs'
downloaded files are in it: those are no longer downloaded, nor chosen, so that no job
downloads them again; chosen again, each is put back.

Anything shown can be deleted, downloads' files too (``Trash._taken``): those in it are no
longer downloaded, nor chosen, as their downloads have them (in the trash). The download
folder's Delete takes what's downloaded alone: what the tools are still writing, or working on
(their partial files, which it hides), stays where it is, their downloads going on, nothing of
them unchosen (``_still_written``). A download's own (its files', a folder of its listing's)
takes all of it: a file its tool is writing is no longer chosen, its tool running again without
it, before it goes (``Files.stop_writing``). Nothing is moved from another file system (a
folder mounted in the downloads), nor a folder holding one: it would be copied, and the files of
a mount in the trash would be deleted with it.

The tools write the downloads, ``.trash`` too: so dl-ui goes through no link there at all. Where
the explorer follows links (in the downloads, never out of them, nor into what's hidden), what
it names is moved: a link itself, never what it points to.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import itertools
import logging
import os
import secrets
import shutil
import stat
import time
from collections.abc import Collection, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from dlui import browse, safefs, storage
from dlui.errors import JobError, UserError
from dlui.files import downloads_path
from dlui.queue import JobManager
from dlui.store import Job

log = logging.getLogger(__name__)

TRASH = ".trash"  # in the downloads: hidden, as .dl-ui is
KEEP = timedelta(days=30)  # how long what's in the trash stays there
PURGE_INTERVAL = 3600.0  # seconds between looks for what's been there that long
# Seconds at least between looks for where jobs' files are, ahead of a deletion: the download
# folder's window lists its folder every second or so, and each look loads every job (and finds
# where a running one's files are anew, as it has more)
WARM_EVERY = 60.0
_READ = os.O_RDONLY | os.O_DIRECTORY  # a folder, to list
_PATH = os.O_PATH | os.O_DIRECTORY  # a folder, for the *at calls


@contextlib.contextmanager
def _closing(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        os.close(fd)


def _within(path: str, folder: str) -> bool:
    """Whether ``path`` is ``folder`` or in it (both as the downloads name them: "a/b")."""
    return path == folder or path.startswith(f"{folder}/")


def _folder_of(folder: str, files: dict[str, str]) -> str | None:
    """The folder of the downloads that a job's listing's ``folder`` ("Album/Disc 1") is, as
    its downloaded files there say (``{name: path}``: as the listing names each, and as the
    downloads do): the one they're all in, as the listing has them in it ("…/Album/Disc 1");
    None if there's none such (their tool doesn't keep the listing's folders), or it would be
    the downloads' own."""
    found = set()
    for name, path in files.items():
        rel = name[len(folder) + 1 :]
        if not (name.startswith(f"{folder}/") and rel and path.endswith(f"/{rel}")):
            return None
        found.add(path[: -len(rel) - 1])
    if len(found) != 1:
        return None
    (at,) = found
    return at if at == folder or at.endswith(f"/{folder}") else None


def _cleaned(inner: str) -> str:
    """``inner`` (a part of an entry) as held_in names it ("sub/a.jpg": not "sub//a.jpg", nor
    "sub/"); as it is if it's not one (refused as it's used: _parts)."""
    try:
        return "/".join(_parts(inner))
    except ValueError:
        return inner


def _parts(rel: str) -> tuple[str, ...]:
    """The names on the way to ``rel`` (as the page names a file or folder of the downloads);
    ValueError for the downloads' top, or what's hidden in them (a name that starts with ".",
    ".." among them) or out of them."""
    parts = PurePosixPath(rel).parts
    if not parts or "\0" in rel or rel.startswith("/") or any(p.startswith(".") for p in parts):
        raise ValueError(rel)
    return parts


def _named(base: Path, rel: str) -> tuple[Path, str, bool]:
    """Where ``rel`` (a file or folder of the downloads, as the page names it) really is: the
    real path of the folder it's in (links on the way in the downloads followed, as the explorer
    does), its name, and whether it's a folder (not a link to one). ValueError for the top, and
    for what's hidden or out of the downloads (or a link on its way points there);
    FileNotFoundError if nothing is there."""
    parts = _parts(rel)
    try:
        fd = safefs.opened(base.joinpath(*parts[:-1]), base, _PATH, resolve=safefs.LINKS)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            raise FileNotFoundError(errno.ENOENT, "no such file or folder", rel) from None
        raise
    with _closing(fd):
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
    if browse.hidden(real, base):
        raise ValueError(rel)
    if stat.S_ISLNK(info.st_mode) and browse.resolve(base, rel) is None:
        raise ValueError(rel)  # (a link the explorer doesn't show: out, hidden, to nothing)
    return real, parts[-1], stat.S_ISDIR(info.st_mode)


def _holds_mount(path: Path) -> bool:
    """Whether a file system is mounted at ``path``, or in it."""
    return any(point.is_relative_to(path) for point in storage.mount_points())


def _move_in(base: Path, real: Path, name: str, trash_id: str) -> None:
    """``name`` in the folder at ``real`` (a real path: no link on its way) moved to a folder of
    its own in the trash, ``.trash/<trash_id>/<name>``: never from another file system, nor a
    folder holding one (EXDEV, EBUSY). Their folders' file systems are compared, not a file's:
    overlayfs (a container's own) says its files are on another (where it keeps them)."""
    entry = base / TRASH / trash_id
    safefs.makedirs(entry, base, own=True)  # (a link a tool put there: taken away)
    try:
        with safefs.folder(real, base) as src, safefs.folder(entry, base) as dst:
            info = os.stat(name, dir_fd=src, follow_symlinks=False)
            if os.fstat(src).st_dev != os.fstat(dst).st_dev:
                raise OSError(errno.EXDEV, "on another file system", name)
            if stat.S_ISDIR(info.st_mode) and _holds_mount(real / name):
                raise OSError(errno.EBUSY, "holds another file system", name)
            safefs.rename_new(src, name, dst, name)
    except BaseException:
        with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
            os.rmdir(trash_id, dir_fd=top)
        raise


def _listed(fd: int) -> tuple[list[str], list[str]]:
    """What's in a folder (``fd``, opened to be read): its files (links, and whatever else
    isn't a folder, too) and its folders, by name."""
    files: list[str] = []
    folders: list[str] = []
    with os.scandir(fd) as found:
        for entry in found:
            with contextlib.suppress(OSError):  # (gone meanwhile)
                (folders if entry.is_dir(follow_symlinks=False) else files).append(entry.name)
    return files, folders


def _still_written(
    base: Path, real: Path, name: str, folder: bool, writing: Collection[str]
) -> tuple[set[str], bool]:
    """What of ``name`` (a file or folder in the folder at ``real``: a real path) the tools are
    still writing, or working on, all the way down: their partial files, as the explorer tells
    them (``browse.partials``: it hides them), and ``writing`` (those running tools are writing
    now: curl's goes by its finished file's name); as paths from ``real``, as ``writing`` is
    too ("name/a/b.jpg.part"; a file's own, its name). And whether anything else is there: a
    file, all the way down. Never through a link; a folder that can't be read, as it is (nothing
    of it kept: there's something)."""
    kept: set[str] = set()
    other = False
    with _closing(safefs.opened(real, base, _READ)) as top:
        if not folder:
            files, _ = _listed(top)
            if name in writing or name in browse.partials(files):
                return {name}, False
            return kept, True
        levels = [[safefs.openat2(top, name, _READ), name, None]]  # (each: a folder open, its
        try:  # path, and its folders left to look in, once it's looked through)
            while levels:
                level = levels[-1]
                here, path, left = level
                if left is None:
                    files, level[2] = _listed(here)
                    left = level[2]
                    own = browse.partials(files)
                    own |= {each for each in files if f"{path}/{each}" in writing}
                    kept.update(f"{path}/{each}" for each in own)
                    other = other or len(own) < len(files)
                if left:
                    each = left.pop()
                    try:
                        inner = safefs.openat2(here, each, _READ)
                    except OSError:  # (gone meanwhile; or not to be read: moved as it is)
                        other = True
                        continue
                    levels.append([inner, f"{path}/{each}", None])
                else:
                    os.close(levels.pop()[0])
        finally:
            for level in levels:
                os.close(level[0])
    return kept, other


def _moved_but(src: int, dst: int, name: str, path: str, kept: set[str], ways: set[str]) -> None:
    """The folder ``name`` (in the folder ``src``; ``path``, its path, as ``kept`` and ``ways``
    have theirs) made again in ``dst``, and what's in it moved there, all the way down, but
    ``kept``, and what the tools started writing since beside it (``browse.partials``), which
    stay; and the folders on their way (``ways``), each made again there the same way.
    FileNotFoundError, nothing made, if it's gone."""
    with _closing(safefs.openat2(src, name, _READ)) as here:
        os.mkdir(name, dir_fd=dst)
        with _closing(safefs.openat2(dst, name, _PATH)) as there:
            files, folders = _listed(here)
            started = browse.partials(files)
            for each in files:
                if each not in started and f"{path}/{each}" not in kept:
                    with contextlib.suppress(FileNotFoundError):  # (gone meanwhile)
                        safefs.rename_new(here, each, there, each)
            for each in folders:
                with contextlib.suppress(FileNotFoundError):
                    if (inner := f"{path}/{each}") in ways:
                        _moved_but(here, there, each, inner, kept, ways)
                    else:
                        safefs.rename_new(here, each, there, each)


def _move_except(
    base: Path, real: Path, name: str, trash_id: str, kept: Collection[str], path: str
) -> None:
    """The folder ``name`` (in the folder at ``real``: a real path) moved to a folder of its own
    in the trash, ``.trash/<trash_id>/<name>``, as ``_move_in`` moves one, but what of it is
    ``kept`` (as ``_still_written`` has them: "name/a/b.jpg.part"), which stays, with the
    folders on its way (each of those made again in the trash, what else is in it moved there).
    Something that couldn't be moved: what was, put back (``path``: the folder's, as the
    downloads name it), and the error."""
    ways = set()  # (the folders on the way to what's kept: "name", "name/a"…)
    for each in kept:
        parts = each.split("/")
        ways.update("/".join(parts[:n]) for n in range(1, len(parts)))
    entry = base / TRASH / trash_id
    safefs.makedirs(entry, base, own=True)  # (a link a tool put there: taken away)
    try:
        with safefs.folder(real, base) as src, safefs.folder(entry, base) as dst:
            if os.fstat(src).st_dev != os.fstat(dst).st_dev:
                raise OSError(errno.EXDEV, "on another file system", name)
            if _holds_mount(real / name):
                raise OSError(errno.EBUSY, "holds another file system", name)
            _moved_but(src, dst, name, name, set(kept), ways)
    except BaseException:
        with contextlib.suppress(Exception):  # (none of it moved: nothing to put back)
            _put_back(base, trash_id, path)
        with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
            os.rmdir(trash_id, dir_fd=top)
        raise


def _free(at: int, name: str, folder: bool) -> str:
    """A name like ``name`` that nothing in the folder ``at`` has: "a (2).jpg", "a (3).jpg"…"""
    stem, ext = (name, "") if folder else os.path.splitext(name)
    for n in itertools.count(2):
        new = f"{stem} ({n}){ext}"
        try:
            os.stat(new, dir_fd=at, follow_symlinks=False)
        except FileNotFoundError:
            return new
    raise AssertionError  # (never: the count goes on)


def _merge(src: int, name: str, dst: int, dest: str) -> str:
    """``name`` (in the folder ``src``) moved to ``dest`` (in ``dst``), never over anything: into
    a folder there (where both are folders: what's in it, each the same way), else beside what's
    there, named anew ("a (2).jpg"). The name it went by."""
    try:
        safefs.rename_new(src, name, dst, dest)
        return dest
    except FileExistsError:
        pass
    mine = os.stat(name, dir_fd=src, follow_symlinks=False)
    theirs = os.stat(dest, dir_fd=dst, follow_symlinks=False)
    if stat.S_ISDIR(mine.st_mode) and stat.S_ISDIR(theirs.st_mode):
        with (
            _closing(safefs.openat2(src, name, _READ)) as inner,
            _closing(safefs.openat2(dst, dest, _PATH)) as there,
        ):
            for child in os.listdir(inner):
                _merge(inner, child, there, child)
        with contextlib.suppress(OSError):  # (emptied, unless something stayed)
            os.rmdir(name, dir_fd=src)
        return dest
    new = _free(dst, dest, stat.S_ISDIR(mine.st_mode))
    safefs.rename_new(src, name, dst, new)
    return new


def _put_back(base: Path, trash_id: str, path: str) -> str:
    """What the trash's ``trash_id`` holds, moved back to ``path`` (where it was, in the
    downloads), the folders on its way made again where they're gone (never through a link):
    into a folder there of the same name, else beside what's there, named anew (see _merge).
    Where it went, as the downloads name it."""
    parts = _parts(path)
    entry, there = base / TRASH / trash_id, base.joinpath(*parts[:-1])
    with safefs.folder(entry, base) as src:
        os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
        safefs.makedirs(there, base)
        with safefs.folder(there, base) as dst:
            went = _merge(src, parts[-1], dst, parts[-1])
    with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
        os.rmdir(trash_id, dir_fd=top)  # (emptied)
    return "/".join((*parts[:-1], went))


def _put_one_back(base: Path, trash_id: str, deleted: str, path: str) -> bool:
    """A file at ``path`` (as the downloads named it) that went to the trash in ``deleted`` (its
    folder, or the file itself), moved back there, the folders on its way made again where
    they're gone; left in the trash if something is there now (a file downloaded again: it's
    there all the same). The folders it was in, in the trash, gone once that leaves them empty
    (_prune). Whether it's there now; False if it isn't in the trash anymore."""
    parts, top = _parts(path), _parts(deleted)
    inside = parts[len(top) - 1 :]  # (in the entry's folder: its name on)
    held = (base / TRASH / trash_id).joinpath(*inside[:-1])
    there = base.joinpath(*parts[:-1])
    try:
        with safefs.folder(held, base) as src:
            os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
            safefs.makedirs(there, base)
            with safefs.folder(there, base) as dst:
                try:
                    safefs.rename_new(src, parts[-1], dst, parts[-1])
                except FileExistsError:
                    mode = os.stat(parts[-1], dir_fd=dst, follow_symlinks=False).st_mode
                    return stat.S_ISREG(mode)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return False
        raise
    if deleted == path:  # (the entry was this file alone)
        with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as at:
            os.rmdir(trash_id, dir_fd=at)
    else:
        _prune(base, trash_id, inside[0], inside[1:-1])
    return True


def _is_file(base: Path, path: str) -> bool:
    """Whether a regular file (not a link) is at ``path``, as the downloads name it."""
    try:
        return safefs.exists(base.joinpath(*_parts(path)), base)
    except (OSError, ValueError):
        return False


def _measure(base: Path, trash_id: str, name: str) -> tuple[int, int]:
    """How big what the trash's ``trash_id`` holds is (``name``), and how many files it has: its
    files', never through a link."""
    with safefs.folder(base / TRASH / trash_id, base) as at:
        info = os.stat(name, dir_fd=at, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            regular = stat.S_ISREG(info.st_mode)
            return (info.st_size, 1) if regular else (0, 0)
        return _measure_in(at, name)


def _measure_in(at: int, name: str) -> tuple[int, int]:
    """How big the folder ``name`` (in the folder ``at``) is, and how many files it has: its
    files', all the way down, never through a link."""
    size = files = 0
    with _closing(safefs.openat2(at, name, _READ)) as top:
        for _, _, names, folder in os.fwalk(".", dir_fd=top):
            for each in names:
                with contextlib.suppress(OSError):  # (gone meanwhile)
                    info = os.stat(each, dir_fd=folder, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        size, files = size + info.st_size, files + 1
    return size, files


def _held_in(
    base: Path, trash_id: str, name: str, parts: tuple[str, ...], sized: dict[str, tuple[int, int]]
) -> list[dict[str, Any]] | None:
    """What's in a folder that the trash's ``trash_id`` holds (``parts`` in what it holds,
    ``name``; none: that itself), through no link: each folder with how big it is and how many
    files it has (found once, then kept in ``sized``, by its ``parts``), each file with how big it
    is, when it last changed and what it is by its name (a link: a file of none, as it is), as
    ``GET /files`` says; hidden ones (a name that starts with ".") left out, as the explorer
    leaves them. None if there's no such folder."""
    try:
        fd = safefs.opened((base / TRASH / trash_id / name).joinpath(*parts), base, _READ)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return None
        raise
    found: list[dict[str, Any]] = []
    with _closing(fd):
        for each in os.listdir(fd):
            if each.startswith("."):
                continue
            try:
                info = os.stat(each, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if (counted := sized.get(at := "/".join((*parts, each)))) is None:
                        counted = sized[at] = _measure_in(fd, each)
                    size, files = counted
                    entry = {"name": each, "folder": True, "size": size, "files": files}
                else:
                    regular = stat.S_ISREG(info.st_mode)
                    entry = {"name": each, "folder": False, "size": info.st_size if regular else 0}
                    entry["kind"] = browse.kind(each) if regular else None
            except OSError:  # (gone meanwhile)
                continue
            found.append(entry | {"modified": browse.stamp(info)})
    return sorted(found, key=lambda entry: (not entry["folder"], entry["name"]))


def _held_file(
    base: Path, trash_id: str, name: str, parts: tuple[str, ...]
) -> tuple[Path, os.stat_result] | None:
    """A file that the trash's ``trash_id`` holds (at ``parts`` in what it holds, ``name``; none:
    that itself), where it really is (through no link), and what it is; None if there's none
    there (or a link, a folder)."""
    *way, last = (name, *parts)
    try:
        with safefs.folder((base / TRASH / trash_id).joinpath(*way), base) as at:
            info = os.stat(last, dir_fd=at, follow_symlinks=False)
            real = Path(os.readlink(f"/proc/self/fd/{at}")) / last
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return None
        raise
    return (real, info) if stat.S_ISREG(info.st_mode) else None


def _prune(base: Path, trash_id: str, name: str, parts: tuple[str, ...]) -> None:
    """The folders on the way to ``parts`` in what the trash's ``trash_id`` holds (``name``),
    emptied (what was in them put back, or purged): gone, the deepest first, as far as they're
    empty; the entry's own folder too, if that was all of it."""
    entry, way = base / TRASH / trash_id, (name, *parts)
    for depth in range(len(way), 0, -1):
        try:
            with safefs.folder(entry.joinpath(*way[: depth - 1]), base) as at:
                os.rmdir(way[depth - 1], dir_fd=at)
        except OSError:  # (not emptied: nor are those it's in)
            return
    with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
        os.rmdir(trash_id, dir_fd=top)


def _put_part_back(base: Path, trash_id: str, path: str, inner: str) -> str:
    """A file or folder in what the trash's ``trash_id`` holds (``inner`` in it), which was at
    ``path`` in the downloads, moved back where it was, as _put_back moves all of it: the folders
    on its way made again where they're gone (never through a link), into a folder there of the
    same name, else beside what's there, named anew (see _merge). The folders it was in, in the
    trash, gone once that leaves them empty (_prune). Where it went, as the downloads name it."""
    top, parts = _parts(path), _parts(inner)
    held = (base / TRASH / trash_id / top[-1]).joinpath(*parts[:-1])
    there = base.joinpath(*top, *parts[:-1])
    with safefs.folder(held, base) as src:
        os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
        safefs.makedirs(there, base)
        with safefs.folder(there, base) as dst:
            went = _merge(src, parts[-1], dst, parts[-1])
    _prune(base, trash_id, top[-1], parts[:-1])
    return "/".join((*top, *parts[:-1], went))


def _destroy_part(base: Path, trash_id: str, name: str, inner: str) -> None:
    """A file or folder in what the trash's ``trash_id`` holds (``name``; ``inner`` in it),
    purged, as _destroy purges all of it; the folders it was in gone once that leaves them empty
    (_prune)."""
    parts = _parts(inner)
    held = (base / TRASH / trash_id / name).joinpath(*parts[:-1])
    with safefs.folder(held, base) as at:
        info = os.stat(parts[-1], dir_fd=at, follow_symlinks=False)  # (FileNotFoundError: none)
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(parts[-1], dir_fd=at)
        else:
            if _holds_mount(Path(os.readlink(f"/proc/self/fd/{at}")) / parts[-1]):
                raise OSError(errno.EBUSY, "holds another file system", parts[-1])
            shutil.rmtree(parts[-1], dir_fd=at)
    _prune(base, trash_id, name, parts[:-1])


def _destroy(base: Path, name: str) -> None:
    """What the trash's ``name`` holds, purged: never through a link (one there: the
    link alone), nor a file system mounted in it (never moved there)."""
    with safefs.folder(base / TRASH, base) as top:
        try:
            info = os.stat(name, dir_fd=top, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=top)
            return
        if _holds_mount(Path(os.readlink(f"/proc/self/fd/{top}")) / name):
            raise OSError(errno.EBUSY, "holds another file system", name)
        shutil.rmtree(name, dir_fd=top)


def _held(base: Path) -> dict[str, float] | None:
    """What's in the trash, by name, each with when it last changed; None if it isn't there."""
    try:
        fd = safefs.opened(base / TRASH, base, _READ)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return None
        raise
    with _closing(fd):
        found = {}
        for name in os.listdir(fd):
            with contextlib.suppress(OSError):
                found[name] = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime
        return found


def _refused(exc: OSError) -> UserError:
    """Why a file or folder couldn't be moved, in the words the page shows."""
    reasons = {
        errno.EXDEV: (409, "It's on another drive than the trash (in the downloads' top)"),
        errno.EBUSY: (409, "Another drive is mounted in it: it can't go to the trash"),
        errno.ENOENT: (404, "It isn't there anymore"),
        errno.ELOOP: (409, "A link is on its way: dl-ui goes through none there"),
        errno.EACCES: (403, "dl-ui isn't allowed to move it: check its folder's permissions"),
        errno.EPERM: (403, "dl-ui isn't allowed to move it: check its folder's permissions"),
        errno.ENOSPC: (507, "No space is left to note where it goes"),
    }
    status, message = reasons.get(exc.errno or 0, (500, f"Couldn't move it: {exc.strerror}"))
    return UserError(message, status)


class Trash:
    """The trash, for the API: deleting, putting back, purging, and what's there. One change
    at a time; what's been there for KEEP is purged every hour."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.bus = manager.bus
        self._lock = asyncio.Lock()
        self._purger: asyncio.Task | None = None
        self._counting: set[asyncio.Task] = set()  # sizes being counted
        # Where each job's downloaded files are (as the downloads name them), as of what the
        # job was then: found once, as they rarely move (a library's thousands, found for every
        # deletion, took seconds)
        self._where: dict[str, tuple[tuple[Any, ...], dict[str, list[int]]]] = {}
        self._warming: asyncio.Task | None = None
        self._warmed = -WARM_EVERY  # (monotonic) when the last look began
        # How big the folders in each entry are, and how many files they have, by where they are
        # in it ("sub/dir"): found as they're first listed (``held_in``), forgotten as it changes
        self._sized: dict[str, dict[str, tuple[int, int]]] = {}

    @property
    def base(self) -> Path:
        """The downloads, where they really are."""
        return self.settings.download_dir.resolve()

    async def start(self) -> None:
        self._purger = asyncio.create_task(self._purge_hourly())

    async def stop(self) -> None:
        tasks = [*filter(None, [self._purger, self._warming]), *self._counting]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- what's there --------------------------------------------------------

    @staticmethod
    def _api(entry: dict[str, Any]) -> dict[str, Any]:
        name = PurePosixPath(entry["path"]).name
        expires = datetime.fromisoformat(entry["deleted_at"]) + KEEP
        return {
            "id": entry["id"],
            "name": name,
            "path": entry["path"],  # where it was
            "folder": bool(entry["folder"]),
            "kind": None if entry["folder"] else browse.kind(name),
            "size": entry["size"],  # once counted
            "files": entry["files"],
            "deleted_at": entry["deleted_at"],
            "expires_at": expires.isoformat(timespec="seconds"),
        }

    async def entries(self) -> list[dict[str, Any]]:
        """What's in the trash, the last deleted first."""
        return [self._api(entry) for entry in await self.store.trash_entries()]

    async def held_in(self, trash_id: str, inner: str) -> tuple[str, list[dict[str, Any]]]:
        """What's in a folder in the trash (``inner`` in the entry ``trash_id``, a folder: "" for
        that itself; see _held_in), and where it was in the downloads."""
        entry = await self.store.get_trash(trash_id)
        if not entry or not entry["folder"]:
            raise UserError("No such folder in the trash", 404)
        try:
            parts = _parts(inner) if inner else ()
        except ValueError:
            raise UserError("No such folder in the trash", 404) from None
        name = PurePosixPath(entry["path"]).name
        sized = self._sized.setdefault(trash_id, {})
        found = await asyncio.to_thread(_held_in, self.base, trash_id, name, parts, sized)
        if found is None:
            raise UserError("No such folder in the trash", 404)
        return "/".join((entry["path"], *parts)), found

    async def held_file(self, trash_id: str, inner: str) -> tuple[Path, str, os.stat_result] | None:
        """A file in the trash (``inner`` in the entry ``trash_id``: "" for that itself): where it
        really is (through no link), where it was in the downloads, and what it is; None if
        there's none such."""
        if not (entry := await self.store.get_trash(trash_id)):
            return None
        try:
            parts = _parts(inner) if inner else ()
        except ValueError:
            return None
        name = PurePosixPath(entry["path"]).name
        if not (found := await asyncio.to_thread(_held_file, self.base, trash_id, name, parts)):
            return None
        return found[0], "/".join((entry["path"], *parts)), found[1]

    async def files_of(self, entries: list[dict[str, Any]]) -> dict[str, os.stat_result]:
        """What each of ``entries`` (as ``entries`` lists them) that's a file is, by id, through
        no link: those that are files still (not a link, nor gone)."""

        def found() -> dict[str, os.stat_result]:
            held = {}
            for entry in entries:
                if not entry["folder"]:
                    with contextlib.suppress(OSError):  # (a folder in the way, say: none)
                        if got := _held_file(self.base, entry["id"], entry["name"], ()):
                            held[entry["id"]] = got[1]
            return held

        return await asyncio.to_thread(found)

    async def summary(self) -> dict[str, Any]:
        """How many things are in the trash, and how big they are (those counted so far)."""
        entries = await self.store.trash_entries()
        return {"count": len(entries), "size": sum(e["size"] or 0 for e in entries)}

    async def _publish(self) -> None:
        self.bus.publish("trash", await self.summary())

    async def trashed(self, job_id: str) -> set[int]:
        """The items of a job whose files are in the trash."""
        return set(await self.store.trashed(job_id))

    # --- deleting --------------------------------------------------------------

    def _rel(self, path: str) -> str | None:
        """A tool's word for where a file is, as the downloads name it ("a/b.jpg"), if it's in
        them (as it's written); else None."""
        for root in (os.path.normpath(self.settings.download_dir), str(self.base)):
            full = os.path.normpath(os.path.join(root, path))
            if full.startswith(os.path.join(root, "")):
                return os.path.relpath(full, root)
        return None

    async def _files_of(self, job: Job) -> dict[str, list[int]]:
        """Where a job's downloaded files are, as the downloads name them: ``{path:
        [idx]}``. As found before, while the job is as it was then (its state, and how many of
        its files are downloaded, of how many); the trash forgets those of a job whose files
        it takes or puts back (``_changed``)."""
        listing = job.listing or {}
        stamp = (job.status, job.finished_at, listing.get("state"), listing.get("done"))
        stamp += (listing.get("total"), len(job.files))
        if (kept := self._where.get(job.id)) and kept[0] == stamp:
            return kept[1]
        found: dict[str, list[int]] = {}
        for where, idxs in (await self.manager.files.where(job)).items():
            if idxs and (at := self._rel(where)):
                found.setdefault(at, []).extend(idxs)
        self._where[job.id] = (stamp, found)
        return found

    def warm(self) -> None:
        """Find where jobs' files are ahead of a deletion, in the background (as the downloads
        are looked through): the first one then takes no longer than the others. At most every
        WARM_EVERY s (a deletion finds those of jobs changed since)."""
        if self._warming and not self._warming.done():
            return
        if time.monotonic() - self._warmed < WARM_EVERY:
            return
        self._warmed = time.monotonic()
        self._warming = asyncio.create_task(self._warm())

    async def _warm(self) -> None:
        for job in await self.manager.list_jobs():
            with contextlib.suppress(Exception):  # (removed meanwhile, say: as it's deleted)
                await self._files_of(job)

    def _changed(self, job_ids: Iterable[str]) -> None:
        """Jobs whose files went to the trash, or came back: where they are, found again."""
        for job_id in job_ids:
            self._where.pop(job_id, None)

    async def _taken(self, path: str) -> list[tuple[str, int, str]]:
        """The jobs' downloaded files that deleting ``path`` takes away, ``(job_id, idx,
        where)``: any job's that has a file there (one that two jobs downloaded is both's)."""
        jobs = await self.manager.list_jobs()
        known = {job.id for job in jobs}
        self._where = {key: kept for key, kept in self._where.items() if key in known}
        taken = []
        for job in jobs:
            for at, idxs in (await self._files_of(job)).items():
                if _within(at, path):
                    taken += [(job.id, idx, at) for idx in idxs]
        return taken

    async def delete(self, rel: str, whole: bool = True) -> dict[str, Any]:
        """Move a file or folder of the downloads (``rel``, as the page names it: "a/b.jpg") to
        the trash, as an entry of its own: the jobs' downloaded files in it aren't downloaded
        anymore, nor chosen. ``whole`` (a download's own deletions): all of it, a file a running
        download is writing in it too, no longer chosen, its tool stopped first
        (``Files.stop_writing``). Else (the download folder's Delete), what's downloaded of
        it alone: what the tools are still writing, or working on (``_still_written``), stays
        where it is, with the folders on its way, their downloads going on (409 if that's all
        of it)."""
        base = self.base
        try:
            real, name, folder = await asyncio.to_thread(_named, base, rel)
        except (ValueError, FileNotFoundError):
            raise UserError("No such file or folder", 404) from None
        except OSError as exc:
            raise _refused(exc) from exc
        path = (real / name).relative_to(base).as_posix()
        up = path.rpartition("/")[0]  # (the folder it's in, as the downloads name it)
        async with self._lock:
            kept: set[str] = set()
            if whole:
                await self.manager.files.stop_writing(path)
            else:
                writing = {
                    at.removeprefix(f"{up}/") for at in await self.manager.files.writing_in(path)
                }
                try:
                    kept, other = await asyncio.to_thread(
                        _still_written, base, real, name, folder, writing
                    )
                except OSError as exc:
                    raise _refused(exc) from exc
                if kept and not other:
                    raise UserError("It's still being downloaded", 409)
            taken = await self._taken(path)
            if kept:  # (a file a job has downloaded, being written again: it stays theirs too)
                there = {f"{up}/{each}" if up else each for each in kept}
                taken = [each for each in taken if each[2] not in there]
            trash_id = secrets.token_hex(6)
            entry = await self.store.add_trash(trash_id, path, folder)
            try:
                if kept:
                    await asyncio.to_thread(_move_except, base, real, name, trash_id, kept, path)
                else:
                    await asyncio.to_thread(_move_in, base, real, name, trash_id)
            except BaseException as exc:
                await self.store.delete_trash(trash_id)
                if isinstance(exc, OSError):
                    raise _refused(exc) from exc
                raise
            await self.store.trash_items(trash_id, taken)
            self._changed(job_id for job_id, _, _ in taken)
        log.info("moved %s to the trash (%s)", path, trash_id)
        for job_id in {job_id for job_id, _, _ in taken}:
            await self.manager.files.changed(job_id)
        self._count(trash_id, name)
        await self._publish()
        return self._api(entry)

    async def delete_item(self, job_id: str, idx: int) -> dict[str, Any]:
        """Move a job's downloaded file to the trash; or the one it's downloading, as far as it
        has it (no longer chosen: its tool runs again without it)."""
        try:
            found = await self.manager.files.downloaded(job_id, idx)
        except JobError:  # (404, unless it's downloading it)
            if not (writing := await self.manager.files.downloading(job_id, idx)):
                raise
            found = writing[0]
        if (at := downloads_path(str(found), self.settings.download_dir)) is None:
            raise UserError("This file isn't in the downloads", 404)
        return await self.delete(at)

    async def delete_folder(self, job_id: str, folder: str) -> dict[str, Any]:
        """Move a job's folder (as its listing names it: "Album/Disc 1") to the trash, all of it
        (``delete``'s ``whole``): the folder its downloaded files are in, as an entry of its own
        (its partial files too), none of its files chosen anymore (those that were first, so
        that its tool writes none of them there meanwhile). Where its downloaded
        files aren't in a folder of their own (their tool doesn't keep the listing's folders),
        each of them, as ``delete_item`` moves one. The entries (``entries``; ``failed``: those
        that couldn't be moved, ``path``, ``status`` and ``error``), and those of its files that
        were chosen (not downloaded: ``unchosen``), to choose again as it's put back (Undo).
        Nothing moved: as it was, its files chosen again (a UserError, as the first said)."""
        job = await self.manager.get_job(job_id)
        items = [i for i in await self.store.list_items(job_id) if i.name.startswith(f"{folder}/")]
        if not items:
            raise UserError("No such folder", 404)
        done = {item.idx: item for item in items if item.done}
        paths = {
            idx: at
            for at, idxs in (await self._files_of(job)).items()
            for idx in idxs
            if idx in done
        }
        if not paths:
            raise UserError("Nothing of it is in the downloads", 404)
        at = _folder_of(folder, {done[idx].name: path for idx, path in paths.items()})
        unchosen = await self.manager.choosing.unchoose(job_id, [item.idx for item in items])
        entries: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for path in [at] if at is not None else sorted(set(paths.values())):
            try:
                entries.append(await self.delete(path))
            except UserError as exc:
                failed.append({"path": path, "status": exc.status, "error": str(exc)})
        if not entries:
            with contextlib.suppress(UserError):  # (removed meanwhile)
                await self.manager.choosing.rechoose(job_id, unchosen)
            raise UserError(failed[0]["error"], failed[0]["status"])
        return {"entries": entries, "unchosen": unchosen, "failed": failed}

    def _count(self, trash_id: str, name: str) -> None:
        """Count how big an entry is, and its files, in the background (a folder's thousands)."""
        task = asyncio.create_task(self._counted(trash_id, name))
        self._counting.add(task)
        task.add_done_callback(self._counting.discard)

    async def _counted(self, trash_id: str, name: str) -> None:
        try:
            size, files = await asyncio.to_thread(_measure, self.base, trash_id, name)
        except OSError:
            return  # (gone meanwhile)
        await self.store.set_trash_size(trash_id, size, files)
        await self._publish()

    # --- putting back ------------------------------------------------------------

    async def restore(self, trash_id: str) -> dict[str, Any]:
        """Put an entry back where it was (see _put_back); the jobs' files in it are downloaded
        again, and chosen, where they're back. Where it went."""
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)):
                raise UserError("It isn't in the trash", 404)
            try:
                went = await asyncio.to_thread(_put_back, self.base, trash_id, entry["path"])
            except (ValueError, FileNotFoundError):
                await self.store.delete_trash(trash_id)  # (deleted by hand)
                await self._publish()
                raise UserError("It isn't in the trash anymore", 404) from None
            except OSError as exc:
                raise _refused(exc) from exc
            items = await self.store.in_trash(trash_id)
            back = [
                (job_id, idx)
                for job_id, idx, path in items
                if await asyncio.to_thread(_is_file, self.base, path)
            ]
            await self.store.untrash_items(back, done=True)
            kept = set(back)  # (the rest: deleted, as they're not where they were, put beside)
            await self.store.purged_items([i for i in items if (i[0], i[1]) not in kept])
            await self.store.delete_trash(trash_id)
            self._sized.pop(trash_id, None)
            self._changed(job_id for job_id, _, _ in items)
        log.info("put %s back from the trash, as %s", entry["path"], went)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        await self._publish()
        return {"path": went}

    async def restore_parts(self, trash_id: str, paths: Collection[str]) -> dict[str, Any]:
        """Put files or folders in an entry (``paths`` in it, as ``held_in`` names them:
        "sub/a.jpg") back where they were (see _put_part_back), the rest staying; the jobs' files
        in them are downloaded again, and chosen, where they're back. The entry goes once
        nothing's left of it. ``restored``, where each went (``path``), and ``failed``
        (``path``, ``status``, ``error``: why)."""
        restored: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)) or not entry["folder"]:
                raise UserError("No such folder in the trash", 404)
            back: list[str] = []
            for inner in dict.fromkeys(map(_cleaned, paths)):
                try:
                    went = await asyncio.to_thread(
                        _put_part_back, self.base, trash_id, entry["path"], inner
                    )
                except (ValueError, FileNotFoundError):
                    failed.append({"path": inner, "status": 404, "error": "It isn't in the trash"})
                except OSError as exc:
                    why = _refused(exc)
                    failed.append({"path": inner, "status": why.status, "error": str(why)})
                else:
                    restored.append({"path": went})
                    back.append("/".join((entry["path"], inner)))
            items = [
                i
                for i in await self.store.in_trash(trash_id)
                if any(_within(i[2], at) for at in back)
            ]
            there = [
                (job_id, idx)
                for job_id, idx, path in items
                if await asyncio.to_thread(_is_file, self.base, path)
            ]
            await self.store.untrash_items(there, done=True)
            kept = set(there)  # (the rest: deleted, as they're not where they were, put beside)
            await self.store.purged_items([i for i in items if (i[0], i[1]) not in kept])
            await self._changed_entry(trash_id, entry)
            self._changed(job_id for job_id, _, _ in items)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        if restored:
            log.info("put %d of %s back from the trash", len(restored), entry["path"])
        await self._publish()
        return {"restored": restored, "failed": failed}

    async def purge_parts(self, trash_id: str, paths: Collection[str]) -> dict[str, Any]:
        """Purge files or folders in an entry (``paths`` in it, as ``held_in`` names them), the
        rest staying; the jobs' files in them are deleted (not downloaded, nor chosen). The
        entry goes once nothing's left of it. How many were (``purged``), and ``failed``
        (``path``, ``status``, ``error``: why)."""
        purged = 0
        failed: list[dict[str, Any]] = []
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)) or not entry["folder"]:
                raise UserError("No such folder in the trash", 404)
            name, gone = PurePosixPath(entry["path"]).name, []
            for inner in dict.fromkeys(map(_cleaned, paths)):
                try:
                    await asyncio.to_thread(_destroy_part, self.base, trash_id, name, inner)
                except (ValueError, FileNotFoundError):
                    failed.append({"path": inner, "status": 404, "error": "It isn't in the trash"})
                except OSError as exc:
                    why = _refused(exc)
                    failed.append({"path": inner, "status": why.status, "error": str(why)})
                else:
                    purged += 1
                    gone.append("/".join((entry["path"], inner)))
            items = [
                i
                for i in await self.store.in_trash(trash_id)
                if any(_within(i[2], at) for at in gone)
            ]
            await self.store.purged_items(items)
            await self._changed_entry(trash_id, entry)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        if purged:
            log.info("purged %d of %s (%s)", purged, entry["path"], trash_id)
        await self._publish()
        return {"purged": purged, "failed": failed}

    async def _changed_entry(self, trash_id: str, entry: dict[str, Any]) -> None:
        """An entry that parts of went: forgotten if nothing's left of it, else counted again."""
        self._sized.pop(trash_id, None)
        held = await asyncio.to_thread(_held, self.base) or {}
        if trash_id not in held:
            await self.store.delete_trash(trash_id)
        else:
            self._count(trash_id, PurePosixPath(entry["path"]).name)

    async def bring_back(self, job_id: str, chosen: Collection[int]) -> set[int]:
        """Files of a job in the trash that are chosen again: put back where they were (see
        _put_one_back), downloaded (and chosen) again; those no longer there (purged
        meanwhile) are left to be downloaded again, as chosen. Those put back (by idx)."""
        trashed = await self.store.trashed(job_id)
        if not (wanted := {idx: trashed[idx] for idx in chosen if idx in trashed}):
            return set()
        touched: dict[str, dict[str, Any]] = {}
        async with self._lock:
            back, gone = [], []
            for idx, (trash_id, path) in wanted.items():
                entry = await self.store.get_trash(trash_id)
                try:
                    there = entry is not None and await asyncio.to_thread(
                        _put_one_back, self.base, trash_id, entry["path"], path
                    )
                except (OSError, ValueError) as exc:
                    log.warning("couldn't put %s back from the trash: %s", path, exc)
                    there = False
                (back if there else gone).append((job_id, idx))
                if entry:
                    touched[trash_id] = entry
            await self.store.untrash_items(back, done=True)
            await self.store.untrash_items(gone, done=False)
            self._changed([job_id])
            for trash_id, entry in touched.items():  # (emptied, the file all it held: gone)
                await self._changed_entry(trash_id, entry)
        await self._publish()
        return {idx for _, idx in back}

    # --- purging ------------------------------------------------------------------

    async def remove(self, trash_id: str) -> None:
        """Purge an entry; the jobs' files in it are deleted (not downloaded, nor chosen)."""
        async with self._lock:
            if not (entry := await self.store.get_trash(trash_id)):
                raise UserError("It isn't in the trash", 404)
            items = await self._destroy(entry)
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        await self._publish()

    async def _destroy(self, entry: dict[str, Any]) -> list[tuple[str, int, str]]:
        try:
            await asyncio.to_thread(_destroy, self.base, entry["id"])
        except OSError as exc:
            raise _refused(exc) from exc
        items = await self.store.in_trash(entry["id"])
        await self.store.purged_items(items)
        await self.store.delete_trash(entry["id"])
        self._sized.pop(entry["id"], None)
        log.info("purged %s (%s)", entry["path"], entry["id"])
        return items

    async def empty(self) -> None:
        """Purge everything in the trash: what dl-ui put there, and anything else."""
        async with self._lock:
            items = []
            for entry in await self.store.trash_entries():
                items += await self._destroy(entry)
            for name in await asyncio.to_thread(_held, self.base) or {}:
                try:
                    await asyncio.to_thread(_destroy, self.base, name)
                except OSError as exc:
                    raise _refused(exc) from exc
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        await self._publish()

    async def purge(self) -> None:
        """What's been in the trash for KEEP, purged; and what was taken out of it
        by hand, forgotten. Not while the trash isn't there (the downloads' drive isn't
        mounted, say: everything would seem gone). What's there that dl-ui didn't put there (or
        didn't note, stopped as it did), deleted KEEP after it last changed."""
        long_ago = datetime.now(UTC) - KEEP
        async with self._lock:
            if (held := await asyncio.to_thread(_held, self.base)) is None:
                return
            items, known = [], set()
            for entry in await self.store.trash_entries():
                known.add(entry["id"])
                if entry["id"] not in held:  # (taken out of it, as dl-ui didn't: deleted)
                    gone = await self.store.in_trash(entry["id"])
                    await self.store.purged_items(gone)
                    await self.store.delete_trash(entry["id"])
                    items += gone
                elif datetime.fromisoformat(entry["deleted_at"]) <= long_ago:
                    try:
                        items += await self._destroy(entry)
                    except UserError as exc:
                        log.warning("couldn't empty %s from the trash: %s", entry["path"], exc)
            for name, changed in held.items():
                if name not in known and changed <= long_ago.timestamp():
                    try:
                        await asyncio.to_thread(_destroy, self.base, name)
                    except OSError as exc:
                        log.warning("couldn't empty %s from the trash: %s", name, exc)
            unsized = [e for e in await self.store.trash_entries() if e["size"] is None]
        for job_id in {job_id for job_id, _, _ in items}:
            await self.manager.files.changed(job_id)
        for entry in unsized:  # (dl-ui stopped as they were counted)
            self._count(entry["id"], PurePosixPath(entry["path"]).name)
        await self._publish()

    async def _purge_hourly(self) -> None:
        while True:
            try:
                await self.purge()
            except Exception:  # a disk that's gone, say: next time
                log.exception("couldn't empty the trash of what's been there long enough")
            await asyncio.sleep(PURGE_INTERVAL)
