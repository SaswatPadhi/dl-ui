"""dl-ui's own work in folders the tools write too: the downloads, a job's folder and a profile's
cache. In its own (/cache), where yt-dlp alone writes, and its notes alone, it goes by the same.

A tool can put a link anywhere in those (to dl-ui's database, say), and swap a folder for one
at any moment, whatever its jail: so dl-ui never goes through a link there. A path is opened
from a folder dl-ui trusts (``root``: one that no tool can replace, as its parent isn't the
tools' to write), by ``openat2`` with no link anywhere on the way nor at its end
(``RESOLVE_NO_SYMLINKS``), never out of that folder (``RESOLVE_BENEATH``), and then used by
its file descriptor alone. A file is checked for what it is once it's open: a regular file,
not a pipe (which would block) nor a device. What a tool wrote is read up to ``LIMIT`` (a file
of a tool's could be endless). A file is written whole, as a new one put in the old one's place:
a link there is replaced, never written through.

Where the tools can write everything in ``root`` (the downloads), a link that stays in it gives
them nothing they don't have: there links are followed (``LINKS``), a user's own (a folder linked
in from elsewhere in the downloads) as well, but never out of it. Not in dl-ui's own folders
(/cache, a job's, a profile's), which dl-ui deletes things in: there, none at all (``STRICT``).
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import secrets
import stat
import struct
from collections.abc import Iterable, Iterator
from pathlib import Path

RESOLVE_NO_MAGICLINKS, RESOLVE_NO_SYMLINKS, RESOLVE_BENEATH = 0x02, 0x04, 0x08
STRICT = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS  # no link at all
LINKS = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS  # links that stay in the folder
LIMIT = 256 << 20  # bytes of a file a tool wrote, read at most
# Errors that mean "not there, as far as dl-ui is concerned": a link on the way (or at the end,
# where it mustn't be followed), a file where a folder should be, or out of the folder.
UNREACHABLE = frozenset({errno.ENOENT, errno.ELOOP, errno.ENOTDIR, errno.EXDEV})

_SYS_OPENAT2 = 437  # (on x86_64 and aarch64 alike)
_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long
_READ = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY  # (a pipe doesn't block as it's opened)
_NO_HARD_LINKS = frozenset(
    {errno.EPERM, errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}
)


def openat2(dirfd: int, path: str, flags: int, mode: int = 0o666, resolve: int = STRICT) -> int:
    """``openat2(2)``: ``path`` opened from the folder ``dirfd`` (close-on-exec), as ``resolve``
    lets it be found."""
    tmpfile = getattr(os, "O_TMPFILE", 0)  # (its bits hold O_DIRECTORY's: all of them, or not it)
    creates = flags & os.O_CREAT or (tmpfile and flags & tmpfile == tmpfile)
    how = ctypes.create_string_buffer(
        struct.pack("=QQQ", flags | os.O_CLOEXEC, mode if creates else 0, resolve), 24
    )
    fd = _libc.syscall(
        ctypes.c_long(_SYS_OPENAT2),
        ctypes.c_int(dirfd),
        ctypes.c_char_p(os.fsencode(path)),
        how,
        ctypes.c_size_t(24),
    )
    if fd < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), path)
    return fd


def relative(path: Path, root: Path) -> str:
    """``path`` as it's opened from ``root`` (or from where ``root`` really is, for a path found
    there: a downloaded file's, say); ValueError if it isn't in it, as it's written."""
    try:
        rel = Path(path).relative_to(root)
    except ValueError:
        rel = Path(path).relative_to(os.path.realpath(root))
    return str(rel) if rel.parts else "."


@contextlib.contextmanager
def _closing(fd: int) -> Iterator[int]:
    try:
        yield fd
    finally:
        os.close(fd)


def _root(root: Path) -> int:
    return os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)


def _from(top: int, root: Path, rel: str, flags: int, mode: int, resolve: int) -> int:
    """``rel`` opened from ``top`` (``root``'s descriptor) as ``resolve`` lets it be found. Where
    links are let through, an absolute one too (as most are, which ``RESOLVE_BENEATH`` never
    goes through) if it leads to ``root``: the path where it leads is opened then, in ``root``
    still (whatever's there by then: never out of it)."""
    try:
        return openat2(top, rel, flags, mode, resolve)
    except OSError as exc:
        if exc.errno != errno.EXDEV or resolve & RESOLVE_NO_SYMLINKS:
            raise
        way = Path(root) / rel
        try:
            real = Path(os.path.realpath(way, strict=True))
        except OSError:
            try:  # (one to make: where its folder leads)
                real = Path(os.path.realpath(way.parent, strict=True)) / way.name
            except OSError:
                raise exc from None
        base = Path(os.path.realpath(root))
        if real == Path(root) / rel or not real.is_relative_to(base):
            raise
        return openat2(top, relative(real, base), flags, mode, resolve)


def opened(
    path: Path, root: Path, flags: int = _READ, mode: int = 0o666, resolve: int = STRICT
) -> int:
    """``path`` (in ``root``, which dl-ui trusts) opened as ``resolve`` lets it be found: by
    default, never through a link, nor out of ``root``."""
    with _closing(_root(root)) as top:
        return _from(top, root, relative(path, root), flags, mode, resolve)


@contextlib.contextmanager
def folder(path: Path, root: Path, resolve: int = STRICT) -> Iterator[int]:
    """The folder at ``path``, found as ``resolve`` lets it be: an ``O_PATH`` descriptor for the
    ``*at`` calls, closed after."""
    with _closing(opened(path, root, os.O_PATH | os.O_DIRECTORY, resolve=resolve)) as fd:
        yield fd


def makedirs(path: Path, root: Path, resolve: int = STRICT, own: bool = False) -> None:
    """``path`` and the folders on its way from ``root``, made where they aren't there, found as
    ``resolve`` lets them be: a link it doesn't let through is an error (``ELOOP``), or, in a
    folder of dl-ui's own (``own``), taken away (the link alone) and made a folder."""
    parts = Path(relative(path, root)).parts
    directory = os.O_PATH | os.O_DIRECTORY
    with _closing(_root(root)) as top:
        for n in range(1, len(parts) + 1):
            way, name = "/".join(parts[:n]), parts[n - 1]
            try:
                os.close(_from(top, root, way, directory, 0, resolve))
                continue
            except OSError as exc:
                if exc.errno != errno.ENOENT and not (own and exc.errno == errno.ELOOP):
                    raise
                broken = exc.errno == errno.ELOOP  # (the folders before it were let through)
            above = "/".join(parts[: n - 1]) or "."
            with _closing(_from(top, root, above, directory, 0, resolve)) as at:
                if broken:
                    os.unlink(name, dir_fd=at)  # (the link: never what it points to)
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, dir_fd=at)
            os.close(_from(top, root, way, directory, 0, resolve))


def _regular(fd: int, path: Path) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    return info


def read(path: Path, root: Path, limit: int = LIMIT, resolve: int = STRICT) -> bytes | None:
    """What the regular file at ``path`` holds; None if there's none there (or a link it can't
    go through, or not a regular file). Past ``limit`` bytes: an error (``EFBIG``)."""
    try:
        fd = opened(path, root, resolve=resolve)
    except OSError as exc:
        if exc.errno in UNREACHABLE:
            return None
        raise
    with _closing(fd):
        try:
            _regular(fd, path)
        except OSError:
            return None
        chunks, size = [], 0
        while chunk := os.read(fd, 1 << 20):
            size += len(chunk)
            if size > limit:
                raise OSError(errno.EFBIG, f"more than {limit} bytes", str(path))
            chunks.append(chunk)
    return b"".join(chunks)


def read_on(
    path: Path, root: Path, was: tuple[int, int] = (0, 0), limit: int = LIMIT
) -> tuple[bytes, tuple[int, int]]:
    """What the regular file at ``path``, one that's only ever added to, holds past where it was
    read to before (``was``: which file it was, and how far), and from where that is (as ``was``):
    from its start, if it's another file, or shorter now. Nothing for no file."""
    try:
        fd = opened(path, root)
    except OSError as exc:
        if exc.errno in UNREACHABLE:
            return b"", (0, 0)
        raise
    with _closing(fd):
        try:
            info = _regular(fd, path)
        except OSError:
            return b"", (0, 0)
        start = was[1] if was[0] == info.st_ino and was[1] <= info.st_size else 0
        if info.st_size > limit:
            raise OSError(errno.EFBIG, f"more than {limit} bytes", str(path))
        chunks, at = [], start
        while at < info.st_size and (chunk := os.pread(fd, info.st_size - at, at)):
            chunks.append(chunk)
            at += len(chunk)
    return b"".join(chunks), (info.st_ino, start)


def text(path: Path, root: Path, limit: int = LIMIT, resolve: int = STRICT) -> str:
    """``read``, as UTF-8 (what isn't, replaced); "" for no file."""
    data = read(path, root, limit, resolve)
    return data.decode("utf-8", "replace") if data else ""


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def write(path: Path, root: Path, data: bytes | str, resolve: int = STRICT) -> None:
    """``path`` made, or replaced whole, holding ``data`` (text: as UTF-8): a new file put in its
    place, so that a link there is replaced, never written through."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    with folder(path.parent, root, resolve) as at:
        temp = f".dlui-{secrets.token_hex(6)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            with _closing(os.open(temp, flags, 0o666, dir_fd=at)) as fd:
                _write_all(fd, data)
            os.rename(temp, path.name, src_dir_fd=at, dst_dir_fd=at)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=at)
            raise


def append(path: Path, root: Path, data: bytes | str, resolve: int = STRICT) -> None:
    """``data`` added at the end of the regular file at ``path`` (made if it isn't there)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | os.O_NOCTTY
    with _closing(opened(path, root, flags, resolve=resolve)) as fd:
        _regular(fd, path)
        _write_all(fd, data)


def create(path: Path, root: Path, resolve: int = STRICT) -> bool:
    """An empty file made at ``path`` if nothing is there (a link counts); whether it was."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOCTTY
    try:
        os.close(opened(path, root, flags, resolve=resolve))
    except FileExistsError:
        return False
    return True


def lstat(path: Path, root: Path, resolve: int = STRICT) -> os.stat_result | None:
    """What's at ``path`` (a link as a link), its folder found as ``resolve`` lets it be; None
    if nothing is, as far as dl-ui is concerned (``UNREACHABLE``)."""
    try:
        with folder(path.parent, root, resolve) as at:
            return os.stat(path.name, dir_fd=at, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in UNREACHABLE:
            return None
        raise


def exists(path: Path, root: Path, resolve: int = STRICT) -> bool:
    """Whether a regular file (not a link to one) is at ``path``."""
    info = lstat(path, root, resolve)
    return info is not None and stat.S_ISREG(info.st_mode)


def empty(root: Path) -> bool:
    """Whether a folder dl-ui trusts has nothing in it, or isn't there."""
    try:
        with os.scandir(root) as entries:
            return next(entries, None) is None
    except OSError:
        return True


def names(path: Path, root: Path) -> set[str]:
    """The names in the folder at ``path`` (none if it isn't one, as far as dl-ui is concerned)."""
    try:
        fd = opened(path, root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        if exc.errno in UNREACHABLE:
            return set()
        raise
    with _closing(fd):
        return set(os.listdir(fd))


def there(path: Path, root: Path, names: Iterable[str]) -> set[str]:
    """Which of ``names`` are in the folder at ``path`` (none if it isn't one): each looked for,
    rather than all that's there listed (hundreds of thousands, maybe)."""
    found = set()
    try:
        with folder(path, root) as at:
            for name in names:
                with contextlib.suppress(FileNotFoundError):
                    os.stat(name, dir_fd=at, follow_symlinks=False)
                    found.add(name)
    except OSError as exc:
        if exc.errno not in UNREACHABLE:
            raise
    return found


# What ``listed`` says is at a name, as its folder does (``d_type``)
FILE, FOLDER, LINK, OTHER = "file", "folder", "link", "other"


def listed(path: Path, root: Path, resolve: int = LINKS) -> dict[str, str] | None:
    """What's in the folder at ``path``, found as ``resolve`` lets it be (by default, through
    links that stay in ``root``): ``FILE``, ``FOLDER``, ``LINK`` or ``OTHER``, by name, as the
    folder has it. None if it isn't there, as far as dl-ui is concerned (out of ``root``, as
    its path is written or where a link leads); OSError if it can't be listed."""
    try:
        fd = opened(path, root, os.O_RDONLY | os.O_DIRECTORY, resolve=resolve)
    except ValueError:
        return None
    except OSError as exc:
        if exc.errno in UNREACHABLE:
            return None
        raise
    found = {}
    with _closing(fd), os.scandir(fd) as entries:  # (each as it's listed: fd is open)
        for entry in entries:
            try:
                if entry.is_symlink():
                    found[entry.name] = LINK
                elif entry.is_dir(follow_symlinks=False):
                    found[entry.name] = FOLDER
                else:
                    found[entry.name] = FILE if entry.is_file(follow_symlinks=False) else OTHER
            except OSError:
                found[entry.name] = OTHER
    return found


def is_file(path: Path, root: Path, resolve: int = LINKS) -> bool:
    """Whether a regular file is at ``path``, found as ``resolve`` lets it be: by default,
    ``os.path.isfile`` in ``root`` alone, through links that stay in it."""
    try:
        fd = opened(path, root, os.O_PATH, resolve=resolve)
    except (OSError, ValueError):
        return False
    with _closing(fd):
        return stat.S_ISREG(os.fstat(fd).st_mode)


def as_it_was(path: Path, root: Path, size: int, mtime: int, resolve: int = LINKS) -> bool:
    """Whether a regular file at ``path`` has that size and time (in nanoseconds) still."""
    try:
        info = lstat(path, root, resolve)
    except (OSError, ValueError):
        return False
    return (
        info is not None
        and stat.S_ISREG(info.st_mode)
        and (info.st_size, info.st_mtime_ns) == (size, mtime)
    )


def files(path: Path, root: Path, resolve: int = LINKS) -> dict[str, os.stat_result]:
    """The regular files in the folder at ``path``, found as ``resolve`` lets it be, by name,
    with what ``stat`` says of each: one a link leads to, as ``resolve`` lets it lead. None
    there, as far as dl-ui is concerned, or none it can list: none."""
    try:
        fd = opened(path, root, os.O_RDONLY | os.O_DIRECTORY, resolve=resolve)
    except (OSError, ValueError):
        return {}
    found = {}
    with _closing(fd), os.scandir(fd) as entries:
        for entry in entries:
            try:
                if entry.is_symlink():
                    with _closing(
                        opened(path / entry.name, root, os.O_PATH, resolve=resolve)
                    ) as at:
                        info = os.fstat(at)
                else:
                    info = entry.stat(follow_symlinks=False)
            except (OSError, ValueError):
                continue
            if stat.S_ISREG(info.st_mode):
                found[entry.name] = info
    return found


def unlink(path: Path, root: Path, resolve: int = STRICT) -> None:
    """What's at ``path`` taken away (a link itself), if anything is (and dl-ui can reach it);
    never a folder."""
    try:
        with folder(path.parent, root, resolve) as at:
            os.unlink(path.name, dir_fd=at)
    except OSError as exc:
        if exc.errno not in UNREACHABLE:
            raise


def rename(source: Path, dest: Path, root: Path, resolve: int = STRICT) -> None:
    """``source`` moved to ``dest`` (what's there replaced: a link itself), their folders found
    as ``resolve`` lets them be."""
    with folder(source.parent, root, resolve) as src, folder(dest.parent, root, resolve) as dst:
        os.rename(source.name, dest.name, src_dir_fd=src, dst_dir_fd=dst)


RENAME_NOREPLACE = 1
_renameat2 = getattr(_libc, "renameat2", None)  # (glibc 2.28 on)
_NO_RENAMEAT2 = frozenset({errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})


def rename_new(src_dir: int, src: str, dst_dir: int, dst: str) -> None:
    """``src`` (a name in the folder ``src_dir``, a link itself) moved to ``dst`` (in ``dst_dir``),
    never over anything there (a link counts): FileExistsError if anything is. Where the file
    system can't be asked for that (``renameat2``'s RENAME_NOREPLACE), it's looked for first."""
    if _renameat2 is not None:
        done = _renameat2(
            ctypes.c_int(src_dir),
            ctypes.c_char_p(os.fsencode(src)),
            ctypes.c_int(dst_dir),
            ctypes.c_char_p(os.fsencode(dst)),
            ctypes.c_uint(RENAME_NOREPLACE),
        )
        if done == 0:
            return
        code = ctypes.get_errno()
        if code not in _NO_RENAMEAT2:
            raise OSError(code, os.strerror(code), dst)
    try:
        os.stat(dst, dir_fd=dst_dir, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(src, dst, src_dir_fd=src_dir, dst_dir_fd=dst_dir)
        return
    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)


def link(source: Path, dest: Path, root: Path, resolve: int = STRICT) -> bool:
    """``source`` put at ``dest`` as well (a hard link), unless something is there already (a
    link counts), which stays; whether it was. Where the file system has no hard links (exFAT,
    some shares), moved there instead: over a file made there first for it, so never over
    another. ``source`` is taken away after, either way. Their folders are found as ``resolve``
    lets them be."""
    with folder(source.parent, root, resolve) as src, folder(dest.parent, root, resolve) as dst:
        try:
            try:
                os.link(
                    source.name, dest.name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False
                )
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in _NO_HARD_LINKS:
                    raise
            try:
                os.close(openat2(dst, dest.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                return False
            try:
                os.rename(source.name, dest.name, src_dir_fd=src, dst_dir_fd=dst)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(dest.name, dir_fd=dst)  # (the file made for it, as it was)
                raise
            return True
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(source.name, dir_fd=src)


def share(source: Path, dest: Path, root: Path) -> None:
    """A small file of dl-ui's (``source``) at ``dest`` as well, unless something is there: the same
    file (a hard link), or a copy of it where the file system has none (exFAT, some shares)."""
    with folder(source.parent, root) as src, folder(dest.parent, root) as dst:
        try:
            os.link(source.name, dest.name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
        except FileExistsError:
            pass
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINKS:
                raise
            if (data := read(source, root)) is not None:
                write(dest, root, data)


def served(path: Path, root: Path, resolve: int = LINKS) -> tuple[int, os.stat_result, str]:
    """A regular file to send as it is: its descriptor (``_READ``), what it is, and where it really
    is (``/proc/self/fd``'s word: after any links it went through, all in ``root``). Raises
    FileNotFoundError if there's none there, as far as dl-ui is concerned."""
    try:
        fd = opened(path, root, _READ, resolve=resolve)
    except OSError as exc:
        if exc.errno in UNREACHABLE:
            raise FileNotFoundError(errno.ENOENT, "no such file", str(path)) from None
        raise
    try:
        info = _regular(fd, path)
        real = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        os.close(fd)
        raise FileNotFoundError(errno.ENOENT, "no such file", str(path)) from None
    return fd, info, real
