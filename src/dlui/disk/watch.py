"""The downloads as they change, so that the downloads' files are as they are on disk: Linux's
inotify says at once what's deleted, moved or put back in a folder it watches, by anything (dl-ui,
a shell, a file manager, Samba sharing the folder), and the jobs whose files that may be are
checked against the disk (``Files.reconcile``): a downloaded file deleted is no longer
downloaded, nor chosen; one put back is again.

Each folder that downloaded files are in (or deleted ones were) is watched, and those on the
way to it from the downloads (a folder above, moved away, takes them along): a watch each, as
inotify watches a folder alone, not what's below it. A change of a name that's one of the files
(or a folder's: what was in it, or is now) has their jobs checked a moment later (``SETTLE``: a
folder deleted is a change for each file in it). A job's files downloaded since are found where
they are, and watched, as it marks them (``learn``).

What inotify can't see is looked for every ``SWEEP`` seconds (a tenth of the time, at most: a
look at 60,000 files takes 9 s): on a network share (NFS, SMB: what another machine changes
there), once its watches run out (``max_user_watches``), or once the downloads' drive went away
(unmounted); and once at start, as what changed while dl-ui was stopped, and after its queue
overflowed.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import logging
import os
import re
import struct
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from dlui import safefs
from dlui.disk.browse import within

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

SETTLE = 0.3  # s: changes come in bursts (a folder deleted): checked once they've settled so long
LEARN_EVERY = 2.0  # s: a running job's files downloaded since, found at most so often
SWEEP = 60.0  # s: between looks at all of the files, where inotify doesn't see every change

# inotify (linux/inotify.h)
IN_CLOSE_WRITE = 0x8
IN_MOVED_FROM = 0x40
IN_MOVED_TO = 0x80
IN_CREATE = 0x100
IN_DELETE = 0x200
IN_DELETE_SELF = 0x400
IN_MOVE_SELF = 0x800
IN_UNMOUNT = 0x2000
IN_Q_OVERFLOW = 0x4000
IN_IGNORED = 0x8000
IN_ONLYDIR = 0x1000000
IN_ISDIR = 0x40000000
MASK = IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE
MASK |= IN_DELETE_SELF | IN_MOVE_SELF | IN_ONLYDIR
_EVENT = struct.Struct("iIII")  # wd, mask, cookie, len; then its name (NUL-padded to len)

# File systems where another machine changes what's there, unseen by inotify here (as
# /proc/self/mountinfo names them)
REMOTE = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "9p", "ceph", "glusterfs", "afs", "lustre"}
REMOTE |= {"gpfs", "davfs", "virtiofs", "beegfs", "ocfs2", "gfs2"}
REMOTE |= {f"fuse.{name}" for name in ("sshfs", "rclone", "s3fs", "gcsfuse", "davfs2", "juicefs")}
REMOTE |= {"fuse.curlftpfs", "fuse.glusterfs", "fuse.goofys", "fuse.ceph-fuse", "fuseblk.sshfs"}

_libc = ctypes.CDLL(None, use_errno=True)
_libc.inotify_init1.argtypes = [ctypes.c_int]
_libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
_libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]


def _checked(result: int) -> int:
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def _remote(root: Path) -> str | None:
    """What the downloads are on, if it's a network share's file system (another machine may
    change what's there); else None."""
    real, found, kind = os.path.realpath(root), "", None
    with contextlib.suppress(OSError), open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        for line in mounts:
            fields = line.split()
            if " - " not in line or len(fields) < 5:
                continue
            point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])  # (\040: " ")
            holds = point == "/" or within(real, point.rstrip("/"))
            if holds and len(point) >= len(found):  # (the last of those mounted there: on top)
                found, kind = point, line.split(" - ", 1)[1].split()[0]
    return kind if kind in REMOTE else None


class Watcher:
    """The downloads, watched (see the module's doc): ``start`` and ``stop`` with dl-ui."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.root = manager.settings.download_dir
        self._fd: int | None = None
        self._wds: dict[int, str] = {}  # each watch's folder (as the downloads name it: "" theirs)
        self._wd_of: dict[str, int] = {}
        self._uses: dict[str, int] = {}  # folders, by how many files are in each (or below it)
        self._at: dict[str, set[str]] = {}  # files (or where deleted ones were), by job
        self._of: dict[str, set[str]] = {}  # each job's files
        self._due: set[str] = set()  # jobs to check
        self._learning: set[str] = set()  # jobs to find the files of, where they are now
        self._learned: dict[str, float] = {}  # when each was last (monotonic)
        self._everything = False  # all jobs, to check
        self._took = 0.0  # how long that took the last time, s
        self._full = False  # inotify's watches ran out
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._sweeper: asyncio.Task | None = None
        self.blind: str | None = None  # why some changes go unseen (looked for every SWEEP s)

    async def start(self) -> None:
        self.manager.files.on_change = self.learn
        try:
            self._fd = _checked(_libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC))
            asyncio.get_running_loop().add_reader(self._fd, self._readable)
        except OSError as exc:
            self._fd = None
            self._blind(f"inotify is unavailable ({exc.strerror})")
        if kind := await asyncio.to_thread(_remote, self.root):
            self._blind(f"Downloads is on {kind}, which other machines may change")
        self._everything = True  # (what changed while dl-ui was stopped)
        self._wake.set()
        self._task = asyncio.create_task(self._work())

    async def stop(self) -> None:
        self.manager.files.on_change = lambda job_id: None
        tasks = [task for task in (self._task, self._sweeper) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._fd is not None:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(self._fd)
            os.close(self._fd)
            self._fd = None

    def learn(self, job_id: str) -> None:
        """A job whose files may be elsewhere now (some downloaded, or the job removed): where
        they are found again (not checked), and watched."""
        self._learning.add(job_id)
        self._wake.set()

    def _blind(self, why: str) -> None:
        """Some changes go unseen: all of the files looked at every SWEEP s from now on."""
        if self._sweeper is None:
            log.info("Checking Downloads for changes every %d s: %s", SWEEP, why)
            self.blind = why
            self._sweeper = asyncio.create_task(self._sweep())

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(max(SWEEP, 10 * self._took))
            self._everything = True
            self._wake.set()

    async def _work(self) -> None:
        """The jobs due, checked (or their files found again, alone), a moment after they're
        due, one at a time."""
        while True:
            await self._wake.wait()
            await asyncio.sleep(SETTLE)
            self._wake.clear()
            began = time.monotonic()
            if everything := self._everything:
                self._everything = False
                try:
                    jobs = {job.id for job in await self.manager.list_jobs()}
                except Exception:
                    log.exception("Failed to list jobs for checking their files")
                    jobs = set()
                self._due |= jobs | (self._of.keys() - jobs)  # (those gone: forgotten)
                self._watch(list(self._uses))  # (those that weren't there: back now?)
            due, self._due = self._due, set()
            # (each found at most every LEARN_EVERY s: the others later)
            clock = time.monotonic()
            soon = {
                j for j in self._learning - due if clock - self._learned.get(j, 0) < LEARN_EVERY
            }
            learning, self._learning = self._learning - due - soon, soon
            if soon:
                asyncio.get_running_loop().call_later(LEARN_EVERY, self._wake.set)
            for job_id in (*due, *learning):
                self._learned[job_id] = clock
            for job_id, check in [*((j, True) for j in due), *((j, False) for j in learning)]:
                try:
                    paths = await self.manager.files.reconcile(job_id, check=check)
                except Exception:
                    log.exception("Failed to check the files of job %s", job_id)
                    continue
                self._set(job_id, paths or set())
                if paths is None:
                    self._learned.pop(job_id, None)
            if everything:
                self._took = time.monotonic() - began

    # --- what's watched --------------------------------------------------------------

    def _set(self, job_id: str, paths: set[str]) -> None:
        """A job's files, as they are now: watched where they are (and on the way there)."""
        old = self._of.pop(job_id, set())
        if paths:
            self._of[job_id] = paths
        new: list[str] = []
        for path in old - paths:
            if (jobs := self._at.get(path)) is not None:
                jobs.discard(job_id)
                if not jobs:
                    del self._at[path]
                    self._use(path, -1)
        for path in paths - old:
            jobs = self._at.setdefault(path, set())
            if not jobs:
                new += self._use(path, 1)
            jobs.add(job_id)
        self._watch(new)

    def _use(self, path: str, by: int) -> list[str]:
        """A file counted (``by``: 1, or -1) in the folders on its way, its own up to the
        downloads': those no longer used, unwatched; those newly used, returned."""
        new, folder = [], os.path.dirname(path)
        while True:
            count = self._uses.get(folder, 0) + by
            if count > 0:
                if folder not in self._uses:
                    new.append(folder)
                self._uses[folder] = count
            else:
                self._uses.pop(folder, None)
                self._unwatch(folder)
            if not folder:
                return new
            folder = os.path.dirname(folder)

    def _watch(self, folders: Iterable[str]) -> None:
        """Watch those of ``folders`` that are used and there, and aren't watched yet (a folder
        that isn't there is, once it's back: the one it's in says so)."""
        if self._fd is None or self._full:
            return
        for folder in folders:
            if folder in self._wd_of or folder not in self._uses:
                continue
            try:
                with safefs.folder(self.root / folder, self.root, safefs.LINKS) as at:
                    where = f"/proc/self/fd/{at}".encode()
                    wd = _checked(_libc.inotify_add_watch(self._fd, where, MASK))
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    self._full = True
                    self._blind("out of inotify watches (fs.inotify.max_user_watches)")
                    return
                continue  # (not there now)
            self._wd_of[folder] = wd
            self._wds.setdefault(wd, folder)  # (the same folder another way, through a link: one)

    def _unwatch_in(self, folder: str) -> None:
        """No folder in ``folder`` (moved away: their watches with it) watched, nor it."""
        for there in [f for f in self._wd_of if not folder or within(f, folder)]:
            self._unwatch(there)

    def _unwatch(self, folder: str) -> None:
        if (wd := self._wd_of.pop(folder, None)) is None:
            return
        if self._wds.get(wd) == folder:
            del self._wds[wd]
            if self._fd is not None:
                with contextlib.suppress(OSError):
                    _checked(_libc.inotify_rm_watch(self._fd, wd))

    # --- what changed ------------------------------------------------------------------

    def _readable(self) -> None:
        """inotify's events, as many as there are now."""
        while self._fd is not None:
            try:
                data = os.read(self._fd, 65536)
            except BlockingIOError:
                return
            except OSError:
                log.exception("Failed to read changes in Downloads")
                return
            at = 0
            while at + _EVENT.size <= len(data):
                wd, mask, _, size = _EVENT.unpack_from(data, at)
                raw = data[at + _EVENT.size : at + _EVENT.size + size].split(b"\0", 1)[0]
                at += _EVENT.size + size
                self._changed(wd, mask, os.fsdecode(raw))

    def _changed(self, wd: int, mask: int, name: str) -> None:
        if mask & IN_Q_OVERFLOW:  # (changes were lost: all of them, checked)
            self._everything = True
            self._wake.set()
            return
        if (folder := self._wds.get(wd)) is None:
            return
        if mask & IN_IGNORED:  # its watch is gone: the folder deleted, or its drive unmounted
            del self._wds[wd]
            if self._wd_of.get(folder) == wd:
                del self._wd_of[folder]
            if not folder and folder in self._uses:  # (the downloads' own: watched again, once
                self._blind("the Downloads folder disappeared")  # they're back)
            return
        if mask & (IN_DELETE_SELF | IN_MOVE_SELF | IN_UNMOUNT):
            if mask & IN_MOVE_SELF:  # (its watches went with it: no longer this folder's)
                self._unwatch_in(folder)
            if mask & IN_UNMOUNT:
                self._blind("a drive inside Downloads was unmounted")
            elif not folder:  # (the downloads' own: watched again once they're back)
                self._blind("the Downloads folder disappeared")
            self._check_in(folder)
            return
        path = f"{folder}/{name}" if folder else name
        if mask & IN_ISDIR:  # a folder deleted or moved away, made or moved in: what's in it
            self._check_in(path)
            if mask & IN_MOVED_FROM:  # (the watches in it went with it)
                self._unwatch_in(path)
            if mask & (IN_CREATE | IN_MOVED_TO):
                self._watch([f for f in self._uses if within(f, path)])
        elif jobs := self._at.get(path):
            self._due |= jobs
            self._wake.set()

    def _check_in(self, folder: str) -> None:
        """The jobs with files in ``folder``, or below it, checked."""
        jobs = set()
        for path, held in self._at.items():
            if not folder or within(path, folder):
                jobs |= held
        if jobs:
            self._due |= jobs
            self._wake.set()
