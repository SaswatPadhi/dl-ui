"""The trash on disk: ``.trash`` in the downloads, each entry a folder of its own there (``trash``).
What's moved in, put back or purged, how big it is, and what's in it. Each a call that blocks,
for a thread; none knows of the jobs, nor of the database.

The tools write the downloads, ``.trash`` too: so dl-ui goes through no link there at all. Where
the explorer follows links (in the downloads, never out of them, nor into dl-ui's own folders),
what it names is moved: a link itself, never what it points to.
"""

from __future__ import annotations

import contextlib
import errno
import itertools
import os
import shutil
import stat
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from dlui import safefs
from dlui.disk import browse, storage
from dlui.downloaders import ids, ytdlp

TRASH = ".trash"  # in the downloads: one of dl-ui's own folders there (browse.OURS)
_READ = os.O_RDONLY | os.O_DIRECTORY  # a folder, to list
_PATH = os.O_PATH | os.O_DIRECTORY  # a folder, for the *at calls


@contextlib.contextmanager
def _closing(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        os.close(fd)


def cleaned(inner: str) -> str:
    """``inner`` (a part of an entry) as held_in names it ("sub/a.jpg": not "sub//a.jpg", nor
    "sub/"); as it is if it's not one (refused as it's used: split)."""
    try:
        return "/".join(split(inner))
    except ValueError:
        return inner


def split(rel: str) -> tuple[str, ...]:
    """The names on the way to ``rel`` (as the page names a file or folder of the downloads);
    ValueError for the downloads' top, dl-ui's own folders in them (``browse.OURS``), and what's
    out of them ("..")."""
    parts = PurePosixPath(rel).parts
    if not parts or "\0" in rel or rel.startswith("/") or ".." in parts or parts[0] in browse.OURS:
        raise ValueError(rel)
    return parts


def named(base: Path, rel: str) -> tuple[Path, str, bool]:
    """Where ``rel`` (a file or folder of the downloads, as the page names it) really is: the
    real path of the folder it's in (links on the way in the downloads followed, as the explorer
    does), its name, and whether it's a folder (not a link to one). ValueError for the top, and
    for dl-ui's own folders or what's out of the downloads (or a link on its way points there);
    FileNotFoundError if nothing is there."""
    parts = split(rel)
    try:
        fd = safefs.opened(base.joinpath(*parts[:-1]), base, _PATH, resolve=safefs.LINKS)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            raise FileNotFoundError(errno.ENOENT, "no such file or folder", rel) from None
        raise
    with _closing(fd):
        real = Path(os.readlink(f"/proc/self/fd/{fd}"))
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
    if browse.walled(real, base):
        raise ValueError(rel)
    if stat.S_ISLNK(info.st_mode) and browse.resolve(base, rel) is None:
        raise ValueError(rel)  # (a link the explorer doesn't show: out, walled, to nothing)
    return real, parts[-1], stat.S_ISDIR(info.st_mode)


def _holds_mount(path: Path) -> bool:
    """Whether a file system is mounted at ``path``, or in it."""
    return any(point.is_relative_to(path) for point in storage.mount_points())


def _beside(at: int, name: str) -> list[str]:
    """The files in the folder ``at`` that are there for the ID of ``name``, an archive of it
    (``ids.beside``): they go where it goes."""
    if not ids.archive(name):
        return []
    with _closing(os.open(".", _READ, dir_fd=at)) as here:
        return [each for each in os.listdir(here) if ids.whose(each) == name]


def _along(src: int, name: str, dst: int, went: str) -> None:
    """What's ``_beside`` a file moved from ``src`` to ``dst``, as ``went`` there, moved too."""
    with contextlib.suppress(OSError):  # (it's an ID alone, whatever went wrong)
        for each in _beside(src, name):
            safefs.rename_new(src, each, dst, went + each[len(name) :])


def move_in(base: Path, real: Path, name: str, trash_id: str) -> None:
    """``name`` in the folder at ``real`` (a real path: no link on its way) moved to a folder of
    its own in the trash, ``.trash/<trash_id>/<name>`` (an archive's ID with it: ``_along``): never
    from another file system, nor a folder holding one (EXDEV, EBUSY). Their folders' file systems
    are compared, not a file's: overlayfs (a container's own) says its files are on another (where
    it keeps them)."""
    entry = base / TRASH / trash_id
    safefs.makedirs(entry, base, own=True)  # (a link a tool put there: taken away)
    try:
        with safefs.folder(real, base) as src, safefs.folder(entry, base) as dst:
            info = os.stat(name, dir_fd=src, follow_symlinks=False)
            if os.fstat(src).st_dev != os.fstat(dst).st_dev:
                raise OSError(errno.EXDEV, "on another file system", name)
            if stat.S_ISDIR(info.st_mode) and _holds_mount(real / name):
                raise OSError(errno.EBUSY, "contains another file system", name)
            safefs.rename_new(src, name, dst, name)
            _along(src, name, dst, name)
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


def _staying(
    at: int, files: list[str], partial: bool, writing: set[str], undone: Collection[str]
) -> set[str]:
    """Of a folder's ``files`` (the folder ``at``), those that stay as it's deleted: what running
    tools are writing now (``writing``), and their partial files, as the explorer tells them
    (``browse.partials``, with yt-dlp's videos ``undone``: it hides them); where those are shown
    (``partial``), only those still being written (``browse.busy``), the others left over (a
    download's that stopped, failed, or was removed)."""
    own = browse.partials(files, undone)
    if partial and own:
        stamps = {}
        for each in own:
            with contextlib.suppress(OSError):  # (gone meanwhile)
                stamps[each] = os.stat(each, dir_fd=at, follow_symlinks=False).st_mtime
        own = browse.busy(stamps, writing, time.time())
    return own | writing


def still_written(
    base: Path,
    real: Path,
    name: str,
    folder: bool,
    writing: Collection[str],
    partial: bool = False,
    cache: Path | None = None,
) -> tuple[set[str], bool]:
    """What of ``name`` (a file or folder in the folder at ``real``: a real path) stays as it's
    deleted, all the way down (``_staying``: the tools' partial files, or where those are shown,
    ``partial``, those still being written; and ``writing``, those running tools are writing
    now: curl's goes by its finished file's name; a file chosen alone, as if they're shown: it
    was); as paths from ``real``, as ``writing`` is too ("name/a/b.jpg.part"; a file's own, its
    name). And whether anything else is there: a file, all the way down. Never through a link; a
    folder that can't be read, as it is (nothing of it kept: there's something). ``cache``: where
    yt-dlp's notes are (``ytdlp.undone``)."""
    kept: set[str] = set()
    other = False
    undone = ytdlp.undone(cache)
    if not folder and name not in writing and browse.finished(name, undone):
        return kept, True
    with _closing(safefs.opened(real, base, _READ)) as top:
        if not folder:
            files, _ = _listed(top)
            now = {each for each in files if each in writing}
            if name in _staying(top, files, True, now, undone):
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
                    now = {each for each in files if f"{path}/{each}" in writing}
                    own = _staying(here, files, partial, now, undone)
                    kept.update(f"{path}/{each}" for each in own)
                    other = other or len(own) < len(files)
                if left:
                    each = left.pop()  # ty: ignore[missing-attribute]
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


def _moved_but(
    src: int,
    dst: int,
    name: str,
    path: str,
    kept: set[str],
    ways: set[str],
    partial: bool,
    undone: Collection[str],
) -> None:
    """The folder ``name`` (in the folder ``src``; ``path``, its path, as ``kept`` and ``ways``
    have theirs) made again in ``dst``, and what's in it moved there, all the way down, but
    ``kept``, and what the tools started writing since beside it, which stay (``_staying``, as
    it's shown: ``partial``); and the folders on their way (``ways``), each made again there the
    same way. FileNotFoundError, nothing made, if it's gone."""
    with _closing(safefs.openat2(src, name, _READ)) as here:
        os.mkdir(name, dir_fd=dst)
        with _closing(safefs.openat2(dst, name, _PATH)) as there:
            files, folders = _listed(here)
            held = {each for each in files if f"{path}/{each}" in kept}
            staying = _staying(here, files, partial, held, undone)
            for each in files:
                if each not in staying:
                    with contextlib.suppress(FileNotFoundError):  # (gone meanwhile)
                        safefs.rename_new(here, each, there, each)
            for each in folders:
                with contextlib.suppress(FileNotFoundError):
                    if (inner := f"{path}/{each}") in ways:
                        _moved_but(here, there, each, inner, kept, ways, partial, undone)
                    else:
                        safefs.rename_new(here, each, there, each)


def move_except(
    base: Path,
    real: Path,
    name: str,
    trash_id: str,
    kept: Collection[str],
    path: str,
    partial: bool = False,
    cache: Path | None = None,
) -> None:
    """The folder ``name`` (in the folder at ``real``: a real path) moved to a folder of its own
    in the trash, ``.trash/<trash_id>/<name>``, as ``move_in`` moves one, but what of it is
    ``kept`` (as ``still_written`` has them: "name/a/b.jpg.part", as the tools' partial files
    are shown: ``partial``, ``cache``), which stays, with the folders on its way (each of those
    made again in the trash, what else is in it moved there). Something that couldn't be moved:
    what was, put back (``path``: the folder's, as the downloads name it), and the error."""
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
                raise OSError(errno.EBUSY, "contains another file system", name)
            _moved_but(src, dst, name, name, set(kept), ways, partial, ytdlp.undone(cache))
    except BaseException:
        with contextlib.suppress(Exception):  # (none of it moved: nothing to put back)
            put_back(base, trash_id, path)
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


def put_back(base: Path, trash_id: str, path: str) -> str:
    """What the trash's ``trash_id`` holds, moved back to ``path`` (where it was, in the
    downloads), the folders on its way made again where they're gone (never through a link):
    into a folder there of the same name, else beside what's there, named anew (see _merge).
    Where it went, as the downloads name it."""
    parts = split(path)
    entry, there = base / TRASH / trash_id, base.joinpath(*parts[:-1])
    with safefs.folder(entry, base) as src:
        os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
        safefs.makedirs(there, base)
        with safefs.folder(there, base) as dst:
            went = _merge(src, parts[-1], dst, parts[-1])
            _along(src, parts[-1], dst, went)
    with contextlib.suppress(OSError), safefs.folder(base / TRASH, base) as top:
        os.rmdir(trash_id, dir_fd=top)  # (emptied)
    return "/".join((*parts[:-1], went))


def put_one_back(base: Path, trash_id: str, deleted: str, path: str) -> bool:
    """A file at ``path`` (as the downloads named it) that went to the trash in ``deleted`` (its
    folder, or the file itself), moved back there, the folders on its way made again where
    they're gone; left in the trash if something is there now (a file downloaded again: it's
    there all the same). The folders it was in, in the trash, gone once that leaves them empty
    (_prune). Whether it's there now; False if it isn't in the trash anymore."""
    parts, top = split(path), split(deleted)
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
                _along(src, parts[-1], dst, parts[-1])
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


def is_file(base: Path, path: str) -> bool:
    """Whether a regular file (not a link) is at ``path``, as the downloads name it."""
    try:
        return safefs.exists(base.joinpath(*split(path)), base)
    except (OSError, ValueError):
        return False


def measure(base: Path, trash_id: str, name: str) -> tuple[int, int]:
    """How big what the trash's ``trash_id`` holds is (``name``), and how many files it has: its
    files', never through a link."""
    with safefs.folder(base / TRASH / trash_id, base) as at:
        info = os.stat(name, dir_fd=at, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            regular = stat.S_ISREG(info.st_mode)
            return (info.st_size, 1) if regular else (0, 0)
        return _measure_in(at, name)


def _measure_in(at: int, name: str) -> tuple[int, int]:
    """How big the folder ``name`` (in the folder ``at``) is, and how many files it has (what's
    there for an archive's ID isn't one): its files', all the way down, never through a link."""
    size = files = 0
    with _closing(safefs.openat2(at, name, _READ)) as top:
        for _, _, names, folder in os.fwalk(".", dir_fd=top):
            for each in names:
                with contextlib.suppress(OSError):  # (gone meanwhile)
                    info = os.stat(each, dir_fd=folder, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and not ids.whose(each):
                        size, files = size + info.st_size, files + 1
    return size, files


def held_in(
    base: Path, trash_id: str, name: str, parts: tuple[str, ...], sized: dict[str, tuple[int, int]]
) -> list[dict[str, Any]] | None:
    """What's in a folder that the trash's ``trash_id`` holds (``parts`` in what it holds,
    ``name``; none: that itself), through no link: each folder with how big it is and how many
    files it has (found once, then kept in ``sized``, by its ``parts``), each file with how big it
    is, when it last changed and what it is by its name (a link: a file of none, as it is), as
    ``GET /files`` says; hidden ones (``browse.hides``) left out, as the explorer leaves them.
    None if there's no such folder."""
    try:
        fd = safefs.opened((base / TRASH / trash_id / name).joinpath(*parts), base, _READ)
    except OSError as exc:
        if exc.errno in safefs.UNREACHABLE:
            return None
        raise
    found: list[dict[str, Any]] = []
    with _closing(fd):
        for each in os.listdir(fd):
            if browse.hides(each):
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


def held_file(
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


def opened_file(
    base: Path, trash_id: str, name: str, parts: tuple[str, ...]
) -> tuple[int, os.stat_result] | None:
    """A file that the trash's ``trash_id`` holds (at ``parts`` in what it holds, ``name``; none:
    that itself), opened to be shown (through no link): its descriptor (the caller's to close) and
    what it is; None if there's none there (or a link, a folder, a pipe or a device)."""
    target = (base / TRASH / trash_id).joinpath(name, *parts)
    try:
        fd = safefs.opened(target, base, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return None
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def held_as(
    base: Path, entries: Iterable[dict[str, Any]], files: Mapping[str, tuple[int, str]]
) -> set[str]:
    """Which of these files of the downloads (by path, each with its size and time as listings
    said them) the trash holds as they were (``entries``: its own, as the store has them): moved
    there by themselves, or with a folder they were in."""
    where: dict[str, list[str]] = {}  # (by where each was: the entries')
    for entry in entries:
        where.setdefault(entry["path"], []).append(entry["id"])
    held = set()
    for path, about in files.items():
        parts = PurePosixPath(path).parts
        for depth in range(len(parts), 0, -1):
            for trash_id in where.get("/".join(parts[:depth]), ()):
                with contextlib.suppress(OSError):
                    found = held_file(base, trash_id, parts[depth - 1], parts[depth:])
                    if found and (found[1].st_size, browse.stamp(found[1])) == about:
                        held.add(path)
    return held


def files_in(
    base: Path, trash_id: str, name: str, inner: str, keep: Callable[[str], bool]
) -> dict[str, tuple[int, str]]:
    """The files in what the trash's ``trash_id`` holds (``name``; ``inner`` in it: "" for all of
    it) whose names ``keep`` says yes to, by where each is in that ("" for that itself), with its
    size and time as listings say them; never through a link. None if it isn't there."""
    *way, last = (name, *(split(inner) if inner else ()))
    found: dict[str, tuple[int, str]] = {}
    try:
        with safefs.folder((base / TRASH / trash_id).joinpath(*way), base) as at:
            info = os.stat(last, dir_fd=at, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and keep(last):
                found[""] = (info.st_size, browse.stamp(info))
            if not stat.S_ISDIR(info.st_mode):
                return found
            with _closing(safefs.openat2(at, last, _READ)) as top:
                for there, _, names, folder in os.fwalk(".", dir_fd=top):
                    for each in filter(keep, names):
                        with contextlib.suppress(OSError):  # (gone meanwhile)
                            info = os.stat(each, dir_fd=folder, follow_symlinks=False)
                            if stat.S_ISREG(info.st_mode):
                                rel = os.path.normpath(os.path.join(there, each))
                                found[rel] = (info.st_size, browse.stamp(info))
    except OSError as exc:
        if exc.errno not in safefs.UNREACHABLE:
            raise
    return found


def held_files(
    base: Path, entries: Iterable[dict[str, Any]], keep: Callable[[str], bool]
) -> dict[str, tuple[int, str]]:
    """The files the trash holds whose names ``keep`` says yes to (``entries``: its own, as the
    store has them), by where they were in the downloads, each with its size and time as listings
    say them (``files_in``)."""
    found = {}
    for entry in entries:
        name = PurePosixPath(entry["path"]).name
        for inner, about in files_in(base, entry["id"], name, "", keep).items():
            found["/".join(filter(None, (entry["path"], inner)))] = about
    return found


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


def put_part_back(base: Path, trash_id: str, path: str, inner: str) -> str:
    """A file or folder in what the trash's ``trash_id`` holds (``inner`` in it), which was at
    ``path`` in the downloads, moved back where it was, as put_back moves all of it: the folders
    on its way made again where they're gone (never through a link), into a folder there of the
    same name, else beside what's there, named anew (see _merge). The folders it was in, in the
    trash, gone once that leaves them empty (_prune). Where it went, as the downloads name it."""
    top, parts = split(path), split(inner)
    held = (base / TRASH / trash_id / top[-1]).joinpath(*parts[:-1])
    there = base.joinpath(*top, *parts[:-1])
    with safefs.folder(held, base) as src:
        os.stat(parts[-1], dir_fd=src, follow_symlinks=False)  # (FileNotFoundError: none)
        safefs.makedirs(there, base)
        with safefs.folder(there, base) as dst:
            went = _merge(src, parts[-1], dst, parts[-1])
            _along(src, parts[-1], dst, went)
    _prune(base, trash_id, top[-1], parts[:-1])
    return "/".join((*top, *parts[:-1], went))


def destroy_part(base: Path, trash_id: str, name: str, inner: str) -> None:
    """A file or folder in what the trash's ``trash_id`` holds (``name``; ``inner`` in it),
    purged, as destroy purges all of it; the folders it was in gone once that leaves them empty
    (_prune)."""
    parts = split(inner)
    held = (base / TRASH / trash_id / name).joinpath(*parts[:-1])
    with safefs.folder(held, base) as at:
        info = os.stat(parts[-1], dir_fd=at, follow_symlinks=False)  # (FileNotFoundError: none)
        if not stat.S_ISDIR(info.st_mode):
            for each in (parts[-1], *_beside(at, parts[-1])):
                os.unlink(each, dir_fd=at)
        else:
            if _holds_mount(Path(os.readlink(f"/proc/self/fd/{at}")) / parts[-1]):
                raise OSError(errno.EBUSY, "contains another file system", parts[-1])
            shutil.rmtree(parts[-1], dir_fd=at)
    _prune(base, trash_id, name, parts[:-1])


def destroy(base: Path, name: str) -> None:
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
            raise OSError(errno.EBUSY, "contains another file system", name)
        shutil.rmtree(name, dir_fd=top)


def contents(base: Path) -> dict[str, float] | None:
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
