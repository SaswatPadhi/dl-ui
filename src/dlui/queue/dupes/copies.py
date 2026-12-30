"""Each file's copies: the files of every job, chosen or downloaded, and those in the download
folder, pictures and videos alone, compared as what they look like comes to be known
(``dlui.alike``), and how many copies each has.

What's compared of a file is what's there already: its job's listing, the fingerprint kept beside
its picture (``media.thumbs``) as that's made, and a video's clips' frames', as they're cut
(``media.previews``); nothing is fetched for it. A job's files are gathered again as they change
(the store tells as it writes them: listed, chosen, downloaded, trashed), as a picture or a clip
of one is fingerprinted, or as Settings' clips change (cut at other places: a video's frames are
those of its clips cut since). A picture kept from before fingerprints is fingerprinted as it's
found.

The files compared, and their copies, are kept in the database as they change (``compared``),
and are all there as dl-ui starts. Every job's files are gathered then, a job at a time, in the
background: only what changed since is read, and compared, again.

A downloaded file is one file compared, whichever jobs have it, the download folder too: what its
jobs' listings say of it, with what the folder's kept of it if they have none.

What's known of a file is read by ``prints``. The download folder's files are found, and their
pictures and clips made, by ``folder``; fingerprints that aren't there yet, by ``fingerprints``,
and checksums, for copies that are the same bytes, by ``checksums``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from dlui import alike
from dlui.alike import Index, Likeness, Print, Rules
from dlui.disk import browse, peeks
from dlui.media import previews, thumbs
from dlui.queue.dupes import compared, folder
from dlui.queue.dupes.checksums import Checksums
from dlui.queue.dupes.fingerprints import Fingerprints
from dlui.queue.dupes.prints import FEW, Reader, key_of, merged
from dlui.queue.dupes.sets import CopySet, File, sets_of
from dlui.queue.tasks import COMPARING, DUPLICATES, FOLDER, HASHING, Task

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)
NONE: Mapping[str, Print] = MappingProxyType({})

LEASE = 10.0  # s: what an open copies window lacks is fetched first, while it asks within this
RESTING = 300.0  # s: a file whose picture couldn't be had isn't asked for again before this
SLICE = 0.02  # s: compared at once at most, then as long a rest (``_rested``)
KEPT_AFTER = 5.0  # s: files compared are kept so long after they change (with those since)
KEPT_AT_ONCE = 500  # (so many in a transaction)
STOPPING = 3.0  # s: kept as dl-ui stops, at most


async def _rested(began: float) -> float:
    """Once files have been compared for SLICE s (since ``began``, by the loop's time), as long a
    rest, for all else to have its turn: as a big library's were compared, whatever was asked of
    dl-ui waited for a second or two. When they're compared since, then."""
    loop = asyncio.get_running_loop()
    if (took := loop.time() - began) <= SLICE:
        return began
    await asyncio.sleep(took)
    return loop.time()


class Copies:
    """The files compared (``index``), their copies (``pairs``, both ways), and whose they are."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.reader = Reader(self)
        self.folder = folder.Folder(self)
        self.fingerprints = Fingerprints(self)
        self.checksums = Checksums(self)
        self.rules = alike.DEFAULT  # (Settings': ``choose``)
        self.index = Index(self.rules)
        self.pairs: dict[str, dict[str, Likeness]] = {}  # by file: its copies, how alike each is
        # By file: when it last got a copy (or became one of a group: ``Index.group``). And as
        # jobs' files are downloaded, the copies each has, by its path, till it's compared by that
        self._updated: dict[str, float] = {}
        self._renamed: dict[str, dict[str, Likeness]] = {}
        self.ignored: set[tuple[str, str]] = set()  # pairs said not to be copies (the lesser first)
        self._told: set[str] = set()  # (the files in them)
        # As of which version: how many of a group's files are downloaded (``counts``)
        self._grouped: tuple[int, dict[int, int]] = (0, {})
        # Goes up as any of that changes, or a file's name or size: what's made of them all (the
        # sets of copies) is made again then alone
        self.version = 0
        self.acts = 0  # (and this, as it's by what a window did: to be seen at once)
        self._owners: dict[str, set[str]] = {}  # by file: the jobs that have it
        self._files: dict[str, set[str]] = {}  # by job: its files compared
        self._keys: dict[str, dict[int, str]] = {}  # by job: which file each of its files is
        self._removed: set[str] = set()  # jobs (as a gathering under way may end after)
        self._due: dict[str, asyncio.Task[None]] = {}  # jobs to gather again, soon
        self._took: dict[str, float] = {}  # how long that took each the last time, s
        self._work: asyncio.Task[None] | None = None
        self._wanted: dict[str, float] = {}  # by file: till when an open window lacks its picture
        self._getting: dict[str, asyncio.Task[None]] = {}  # (fetching it)
        self._unseen: dict[str, float] = {}  # by file: till when its picture isn't asked for
        self.lock = asyncio.Lock()  # (gathered one at a time: a job's files, or the folder's)
        self._from_jobs: dict[str, Print] = {}  # by file: what's compared of it, from its job's
        self._listed: dict[str, tuple[str, int | None]] = {}  # (its name and size there)
        self._tasks: set[asyncio.Task[None]] = set()  # (others, under way)
        self._rematching: asyncio.Task[None] | None = None
        self._indexing: Index | None = None  # (being made, as Settings' changed: ``_rematch``)
        # Files changed since they were kept (``_keep``); what those kept are compared by, once all
        # are; and whether there were some, as dl-ui started
        self._unkept: set[str] = set()
        self._changed = asyncio.Event()
        self._kept_by = ""
        self._keeping: asyncio.Task[None] | None = None
        self.recalled = False

    def start(self) -> None:
        """Gather every job's files, in the background, and those of each as it changes (the
        store tells as it writes them); and the download folder's, if they're compared."""
        self.manager.store.listen(self.written)
        thumbs.listen(self.fingerprinted)
        self._work = asyncio.create_task(self._gather_all())
        self.folder.start()

    async def stop(self) -> None:
        """Compare nothing more, and keep what's been compared."""
        self.manager.store.unlisten(self.written)
        thumbs.unlisten(self.fingerprinted)
        tasks = [self._work, *self._due.values(), *self._getting.values()]
        tasks += [self._rematching, self._keeping]
        tasks += self._tasks
        for part in (self.folder, self.fingerprints, self.checksums):
            tasks += part.under_way()
        tasks = [task for task in tasks if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._keeping:  # (else what was kept isn't all there yet)
            try:
                await asyncio.wait_for(self._keep(), STOPPING)
            except Exception as exc:  # (compared again, then, as dl-ui starts)
                log.warning("Could not save the comparison results: %s", exc or "timed out")

    def _comparing(self) -> contextlib.AbstractContextManager[Task]:
        """All files compared: among the running tasks, if that takes long."""
        return self.manager.tasks.lasting(DUPLICATES, COMPARING)

    async def _gather_all(self) -> None:
        """Every job's files, as dl-ui starts, over those kept as it stopped."""
        async with self.lock:  # (at once: nothing's gathered, nor walked, before those are there)
            self._ignoring(await self.manager.store.ignored())
            await self._recall()
        self._keeping = asyncio.create_task(self._keep_as_they_change())
        with self._comparing() as task:
            for n, (job_id, *_) in enumerate(heads := await self.manager.store.job_heads()):
                task.far(n, len(heads), "download")
                with contextlib.suppress(Exception):  # (gone meanwhile, say: as it changes)
                    await self._gather(job_id, self._from_jobs)
        for key in self._from_jobs.keys() - self._owners.keys():  # (no job's anymore)
            self._disown(key, "")
            self._show(key)

    # --- kept from one start to the next ---------------------------------------------------------

    def _compared_by(self) -> str:
        """What the files are compared by, as far as what's kept of them goes: another dl-ui's, or
        clips cut otherwise (Settings'), aren't as these are; copies by other rules aren't."""
        return json.dumps(
            [compared.VERSION, previews.clips_id(""), alike.MANY, *self.rules.matching()]
        )

    async def _recall(self) -> None:
        """The files compared as they were kept, and their copies; if they were compared by other
        rules, or not all kept (dl-ui didn't stop, it was killed), their copies anew."""
        store, by = self.manager.store, self._compared_by()
        was = await store.get_setting("compared")
        known = json.loads(was) if was else []
        if was and known[:2] != json.loads(by)[:2]:
            await store.forget_compared()
            return
        kept = await asyncio.to_thread(compared.unpacked, *await store.compared())
        self._from_jobs, self._listed = kept.from_jobs, kept.listed
        self.folder.prints, self.folder.files = kept.from_disk, kept.disk
        self.checksums.known = kept.sums
        self._updated = kept.updated
        began = asyncio.get_running_loop().time()
        for key in kept.from_jobs.keys() | kept.from_disk.keys():
            if p := merged(self._from_jobs.get(key), self.folder.prints.get(key)):
                self.index.add(p)
            began = await _rested(began)
        there = self.index.prints
        if was == by:
            for key, copies in kept.pairs.items():
                if key in there:
                    self.pairs[key] = {
                        other: how for other, how in copies.items() if other in there
                    }
            self._pair_again(
                [key for key in self._unkept if key in there]
            )  # (gone meanwhile, some)
            self._kept_by = by
        else:
            with self._comparing() as task:
                for n, key in enumerate(keys := list(there)):
                    task.far(n, len(keys), "file")
                    self._pair(there[key], kept.pairs.get(key, {}))
                    began = await _rested(began)
        await self._date()
        self.version += 1
        self.recalled = bool(there)

    async def _date(self) -> None:
        """When those with copies last got one, where that wasn't kept (3.8 didn't): as the last of
        them was saved, as far as it's known."""
        old = {
            key: [key, *self.pairs.get(key, ())]
            for key, p in self.index.prints.items()
            if key not in self._updated and (self.pairs.get(key) or self.index.group(p))
        }
        if not old:
            return
        saved = await asyncio.to_thread(self._saved, {k for keys in old.values() for k in keys})
        for key, keys in old.items():
            times = [saved[k] for k in keys if k in saved]
            self._updated.setdefault(key, max(times, default=time.time()))
        self.change(*old)

    def _saved(self, keys: Iterable[str]) -> dict[str, float]:
        """When those of these files that are downloaded were saved. (In a thread.)"""
        base, saved = self.manager.settings.download_dir.resolve(), {}
        for key in keys:
            with contextlib.suppress(OSError):  # (gone meanwhile)
                if key.startswith("p:") and (real := browse.resolve(base, key[2:])):
                    saved[key] = os.stat(real).st_ctime
        return saved

    def change(self, *keys: str) -> None:
        """Files to be kept again: they, or their copies, changed."""
        self._unkept.update(keys)
        self._changed.set()

    async def _keep_as_they_change(self) -> None:
        while True:
            await self._changed.wait()
            await asyncio.sleep(KEPT_AFTER)
            self._changed.clear()
            try:
                await self._keep()
            except Exception:  # (a full disk, say)
                log.exception("Could not save the comparison results")

    async def _keep(self) -> None:
        """Keep the files changed since they were kept, a part at a time: till all are, what's kept
        isn't whole, and says so."""
        waiting = set()  # (still to be compared, as they are now: kept once they are)
        while True:
            part = [self._unkept.pop() for _ in range(min(KEPT_AT_ONCE, len(self._unkept)))]
            files, copies = [], []
            for key in part:
                job, disk = self._from_jobs.get(key), self.folder.prints.get(key)
                if self.index.prints.get(key) != merged(job, disk):
                    waiting.add(key)
                    continue
                files.append(
                    (
                        key,
                        compared.packed(job, *self._listed.get(key, (None, None))),
                        compared.packed(
                            disk,
                            *self.folder.files.get(key[2:], (None, None)),
                            *self.checksums.known.get(key[2:], (None, None)),
                        ),
                        self._updated.get(key),
                    )
                )
                copies += [
                    (key, other, how.visual, how.named, how.overall, how.exact)
                    for other, how in self.pairs.get(key, {}).items()
                ]
            whole = not (self._unkept or waiting or self._rematching)
            by = self._compared_by() if whole else ""
            if files or by != self._kept_by:
                try:
                    await self.manager.store.keep_compared(files, copies, by)
                except BaseException:
                    self._unkept.update(part)
                    raise
                self._kept_by = by
            if not self._unkept:
                break
        self._unkept |= waiting

    def choose(self, rules: Rules) -> None:
        """Settings' duplicates from now on: files compared anew if what tells copies changed (in
        the background: ``_rematch``), and as many fingerprinted, and checksummed, at once as they
        say (those under way finish first, if that's fewer)."""
        was, self.rules = self.rules, rules
        self.fingerprints.wake()
        if rules.matching() == was.matching():
            return
        if self._rematching:  # (and the index it was making, if it was)
            self._rematching.cancel()
            self._indexing = None
        if self.index.prints:
            self._rematching = asyncio.create_task(self._rematch(rules))
        else:  # (none to compare anew: as dl-ui starts, say)
            self._rematching, self.index = None, Index(rules)

    async def _rematch(self, rules: Rules) -> None:
        """Every file's copies anew, as ``rules`` say: their fingerprints in other parts first, if
        those change (a new index, made from the old one, which it follows meanwhile: ``_put``);
        a while at a time (``_rested``)."""
        began = asyncio.get_running_loop().time()
        try:
            with self._comparing() as task:
                task.far(0, len(self.index.prints), "file")
                now = self.index.rules
                if Index.made_for(rules) != Index.made_for(now):
                    self._indexing = Index(rules)
                    for key in list(self.index.prints):
                        if (p := self.index.prints.get(key)) is not None:  # (still: gone meanwhile)
                            self._indexing.add(p)
                        began = await _rested(began)
                    self.index, self._indexing = self._indexing, None
                    self.version += 1
                self.index.rules = rules
                for n, key in enumerate(keys := list(self.index.prints)):
                    task.far(n, len(keys), "file")
                    if (p := self.index.prints.get(key)) is not None:
                        self._pair(p, self._unpair(key))
                    began = await _rested(began)
        finally:
            if self._rematching is asyncio.current_task():
                self._rematching, self._indexing = None, None
                self.change()  # (whole again, once those are kept)

    # --- as things change ----------------------------------------------------------------------

    def written(self, job_id: str) -> None:
        """A job's files were written: gathered again soon."""
        self._soon(job_id)

    def fingerprinted(self, picture: Path) -> None:
        """A picture's fingerprint was kept: its job's files are gathered again soon (or the file
        of the download folder's it's of, read again)."""
        self.reader.pictures.pop(picture, None)
        self.reader.frames.pop(picture.with_suffix(".phash"), None)
        if picture.parent.name in ("thumbs", "previews"):  # (a job's picture, or clip)
            self._soon(picture.parent.parent.name)
        elif self.folder.keeps(picture):
            self.folder.fingerprinted(picture)

    def reclipped(self) -> None:
        """Settings' clips changed: their places, or how long they are (videos' clips are cut
        again, of other moments, and clips of other moments share nothing, copies or not: every
        video's are read again, those cut before no longer); or they're cut ahead of time now
        (downloaded videos' that aren't, to be made)."""
        for job_id in self._files:
            self._soon(job_id)
        self.folder.reclipped()

    def removed(self, job_id: str) -> None:
        """A job removed: its files are no longer compared (but those another job has too, or
        the download folder: what that says of them is compared, in a moment)."""
        self._removed.add(job_id)
        if task := self._due.pop(job_id, None):
            task.cancel()
        self._took.pop(job_id, None)
        self._keys.pop(job_id, None)
        later = []
        for key in self._files.pop(job_id, set()):
            self._disown(key, job_id)
            if key in self.folder.prints:
                later.append(key)
            else:
                self._show(key)
        if later:
            self._tasks.add(task := asyncio.create_task(self._show_later(later)))
            task.add_done_callback(self._tasks.discard)

    async def _show_later(self, keys: list[str]) -> None:
        async with self.lock:
            await self.shown(keys)

    def _soon(self, job_id: str) -> None:
        if job_id not in self._due and job_id not in self._removed:
            self._due[job_id] = asyncio.create_task(self._later(job_id))

    async def _later(self, job_id: str) -> None:
        # (a tenth of the time, at most: one that downloads thousands of files changes all along)
        await asyncio.sleep(max(folder.AGAIN_AFTER, folder.RESTS * self._took.get(job_id, 0)))
        self._due.pop(job_id, None)
        try:
            await self._gather(job_id)
        except Exception:  # (gone meanwhile, say: removed)
            log.debug("Failed to collect the files of job %s for comparison", job_id, exc_info=True)

    # --- gathering -----------------------------------------------------------------------------

    async def _gather(self, job_id: str, known: Mapping[str, Print] = NONE) -> None:
        """A job's files, as they are now, compared (``known``: what was known of them as dl-ui
        started, not read again from their small files, as far as it is what those say)."""
        async with self.lock:
            began = asyncio.get_running_loop().time()
            job = await self.manager.store.get_job(job_id)
            tool = self.manager.registry.find(job.tool) if job else None
            items = await self.manager.store.list_items(job_id)
            prints, read, framed, unread, unframed = await asyncio.to_thread(
                self.reader.of_job, job_id, items, self.manager.pictures.folder(job_id), tool, known
            )
            if job_id in self._removed:  # (meanwhile)
                return
            self.reader.pictures.update(read)
            self.reader.frames.update(framed)
            self.fingerprints.refingerprint_later(unread)
            self.fingerprints.reframe_later(unframed)
            self.fingerprints.wake()  # (more to do: those under way go on, and there may be room)
            by_idx = {item.idx: key for item in items if (key := key_of(job_id, item)) in prints}
            come = {  # (downloaded since: by their paths now)
                key: now
                for idx, key in self._keys.get(job_id, {}).items()
                if key.startswith("j:") and (now := by_idx.get(idx)) and now.startswith("p:")
            }
            for key, now in come.items():
                await self._rekey(key, now)
                had = self.pairs.get(key, {})
                self._renamed[now] = {come.get(other, other): how for other, how in had.items()}
                if (at := self._updated.get(key)) is not None:
                    self._updated.setdefault(now, at)
            if job_id in self._removed:  # (as what was ignored was carried over)
                return
            self._keys[job_id] = by_idx
            had = self._files.get(job_id)
            new = {key[2:] for key in prints.keys() - (had or set()) if key.startswith("p:")}
            if had is None:  # (its files there from before it was added: as walked)
                new -= self.folder.files.keys()
            gone = (had or set()) - prints.keys()
            for key in gone:
                self._disown(key, job_id)
            listed = {key: (i.name, i.size) for i in items if (key := by_idx.get(i.idx))}
            if anew := [key for key, about in listed.items() if self._listed.get(key) != about]:
                self._listed.update(listed)
                self.version += 1
            anew += [key for key, p in prints.items() if self._from_jobs.get(key) != p]
            self.change(*anew)
            for key, p in prints.items():
                self._owners.setdefault(key, set()).add(job_id)
                self._from_jobs[key] = p
            self._files[job_id] = set(prints)
            await self.shown([*gone, *prints])
            self._renamed.clear()
            # (else as it's walked: the first time; and hundreds at once, there from before)
            if 0 < len(new) <= FEW and self.folder.since is not None:
                await self.folder.come(new)
            self._took[job_id] = asyncio.get_running_loop().time() - began

    def waiting(self) -> dict[tuple[str, str], int]:
        """How many files wait to be fingerprinted, by job (FOLDER: the download folder's: its
        checksums too, and by kind, its pictures and clips to be made), as the running tasks
        show them."""
        prints = self.fingerprints
        waiting = Counter((prints.owner(kept), HASHING) for kept in prints.waiting())
        waiting[FOLDER, HASHING] += max(0, self.checksums.left)
        waiting.update((FOLDER, kind) for _, kind in self.folder.unmade.values())
        return {what: n for what, n in waiting.items() if n}

    def stop_hashing(self, job_id: str) -> None:
        """A job's files (or the download folder's: FOLDER) waiting to be fingerprinted no longer
        wait, as the running tasks ask: not till dl-ui starts again."""
        if job_id == FOLDER:
            self.checksums.stop_waiting()
        self.fingerprints.stop_waiting(job_id)

    # --- the copies ----------------------------------------------------------------------------

    async def shown(self, keys: Iterable[str]) -> None:
        """Each of these files compared as it is now (``_show``): a while at a time (``_rested``:
        they're a gallery's thousands, or the download folder's)."""
        began = asyncio.get_running_loop().time()
        for key in keys:
            self._show(key)
            began = await _rested(began)

    def _show(self, key: str) -> None:
        """A file compared as its jobs' listings and the download folder say it is now (its
        copies anew, if that changed); no longer compared, if neither has it."""
        if (p := merged(self._from_jobs.get(key), self.folder.prints.get(key))) is None:
            if key in self.index.prints:
                self._unpair(key)
                self._updated.pop(key, None)
                others = self.index.remove(key)
                if self._indexing is not None:
                    self._indexing.remove(key)
                self.version += 1
                self._pair_again(others)
        elif self.index.prints.get(key) != p:
            self._put(p)

    def _put(self, p: Print) -> None:
        """A file compared as it is now: its copies anew."""
        had = {**self._unpair(p.key), **self._renamed.pop(p.key, {})}
        others = self.index.add(p)
        if self._indexing is not None:
            self._indexing.add(p)
        self._pair(p, had)
        self._pair_again(others)

    def _pair_again(self, keys: Iterable[str]) -> None:
        """These files' copies anew, as another came or went (their name: ``Index.add``)."""
        for key in keys:
            self._unpair(key)
            self._pair(self.index.prints[key])

    def _pair(self, p: Print, had: Mapping[str, Likeness] | None = None) -> None:
        """A file's copies, as the index finds them, both ways. Found now: those it hadn't
        (``had``), or that only may have been, by their names. (None: no file is another than it
        was. Then, those that had none yet.)"""
        self.version += 1
        copies = self.index.copies(p)
        self.pairs[p.key] = copies
        for other, likeness in copies.items():
            self.pairs.setdefault(other, {})[p.key] = likeness
        if had is None:
            found = [other for other in copies if other not in self._updated]
        else:
            found = [
                other
                for other, how in copies.items()
                if other not in had or (had[other].overall is None and how.overall is not None)
            ]
        if found or (p.key not in self._updated and (copies or self.index.group(p))):
            self._updated |= dict.fromkeys((p.key, *found), time.time())
        self.change(p.key, *copies)

    def _unpair(self, key: str) -> dict[str, Likeness]:
        """A file's copies, no longer: those it had."""
        copies = self.pairs.pop(key, {})
        for other in copies:
            if (theirs := self.pairs.get(other)) is not None:
                theirs.pop(key, None)
        self.change(key, *copies)
        return copies

    def _disown(self, key: str, job_id: str) -> None:
        """A file no longer a job's: what's compared of it, no longer its listing's, if it's no
        other job's (to be shown: ``_show``)."""
        self.change(key)
        owners = self._owners.get(key, set())
        owners.discard(job_id)
        if not owners:
            self._owners.pop(key, None)
            self._from_jobs.pop(key, None)
            self._listed.pop(key, None)

    async def _rekey(self, was: str, now: str) -> None:
        """A job's file downloaded, known by its path now: what it was said not to be a copy of,
        it still isn't."""
        if not any(was in pair for pair in self.ignored):
            return
        await self.manager.store.rekey_ignored(was, now)
        self._ignoring(await self.manager.store.ignored())

    def _ignoring(self, pairs: set[tuple[str, str]]) -> None:
        self.ignored, self._told = pairs, {key for pair in pairs for key in pair}
        self.version += 1

    def ignore(self, pairs: set[tuple[str, str]]) -> None:
        """Files said not to be copies of each other (each pair the lesser first)."""
        self._ignoring(self.ignored | pairs)
        self.acts += 1

    def unignore(self, pairs: set[tuple[str, str]]) -> None:
        """Files no longer said not to be."""
        self._ignoring(self.ignored - pairs)
        self.acts += 1

    async def forget_ignored(self, keys: Collection[str] = (), jobs: Collection[str] = ()) -> None:
        """What files gone for good (``keys``, as they're compared; and ``jobs``' files) were said
        not to be copies of: forgotten, as nothing else is kept of them."""
        if (keys or jobs) and (gone := await self.manager.store.forget_ignored(keys, jobs)):
            self._ignoring(self.ignored - gone)

    def went(self, keys: Iterable[str]) -> None:
        """Files just moved to the trash, or no longer chosen: copies of none from now on, not only
        once their jobs' are gathered again and the download folder's walked. (Both are soon, as
        they change: a file put back meanwhile is compared again then.)"""
        for key in keys:
            if key.startswith("p:") and (about := self.folder.files.pop(path := key[2:], None)):
                self.folder.forget(path, about, gone=True)
            self._from_jobs.pop(key, None)
            self.change(key)
            self._show(key)
        self.acts += 1

    def copies_of(self, key: str) -> dict[str, Likeness]:
        """A file's copies (or files that may well be), and how alike each is, but those it was
        said not to be a copy of."""
        there = self.index.prints
        group = self.index.group(there[key]) if key in there else {}
        same = {k: alike.compare(there[key], there[k], self.rules) for k in group if k != key}
        return {
            k: how for k, how in {**self.pairs.get(key, {}), **same}.items() if self._is(key, k)
        }

    def _is(self, key: str, other: str) -> bool:
        """Whether two files weren't said not to be copies."""
        return not self.ignored or (min(key, other), max(key, other)) not in self.ignored

    # --- the sets they make --------------------------------------------------------------------

    async def sets(self) -> list[CopySet]:
        """Every file that has copies, in sets: one to keep, and its copies (``sets_of``)."""
        pairs = {
            key: found
            for key, them in self.pairs.items()
            if (found := {k: how for k, how in them.items() if self._is(key, k)})
        }
        there = dict(self.index.prints)  # (as they are now: they change meanwhile)
        groups: dict[str, Collection[str]] = {}
        for key, p in there.items():
            if key not in groups and (group := self.index.group(p)):
                whole = tuple(group)
                groups |= {k: whole for k in whole if self.index.group(there[k]) is group}
        files = {key: self._known(key) for key in pairs.keys() | groups.keys()}

        def overall(a: str, b: str) -> float:
            return alike.compare(there[a], there[b], self.rules).overall

        return await asyncio.to_thread(sets_of, pairs, files, groups, self.ignored, overall)

    def updated(self, one: CopySet) -> float | None:
        """When a set last got a copy, or one that only may have been was found to be one (a POSIX
        time; None: not known yet)."""
        p = self.index.prints.get(one.kept)  # (each of the others is a copy of it, or of its group)
        files = (one.kept, *(self.index.group(p) if p else ()))
        return max((self._updated[k] for k in files if k in self._updated), default=None)

    def _known(self, key: str) -> File:
        """What tells how good a file is, as far as it's known."""
        p, here = self.index.prints[key], key.startswith("p:")
        name, size = self.listed(key)
        if here:
            name, size = (
                key,
                self.folder.files[key[2:]][0] if key[2:] in self.folder.files else size,
            )
        pixels = p.width * p.height if p.own and p.width and p.height else None
        return File(size, pixels, here, name.rpartition("/")[2], p.checksum)

    def listed(self, key: str) -> tuple[str, int | None]:
        """A job's file's name and size, as its job lists it ("" for one that no job has)."""
        return self._listed.get(key, ("", None))

    @property
    def gathered(self) -> bool:
        """Whether all files have been found once, since dl-ui started: every job's, and the
        download folder's, if they're compared."""
        return bool(self._work and self._work.done()) and (
            not self.folder.peeks or self.folder.walked
        )

    def comparing(self) -> bool:
        """Whether some files are still to be compared: till they're all found, as dl-ui starts; all
        of them again, as Settings' duplicates change; and those still to be fingerprinted."""
        if not self.gathered or self._rematching or self.folder.making:
            return True
        return (
            bool(self.fingerprints.unread or self.fingerprints.unframed or self.folder.unmade)
            or self.checksums.left > 0
        )

    # --- what an open window lacks --------------------------------------------------------------

    def want(self, keys: list[str]) -> bool:
        """An open copies window lacks what these files look like: their pictures are fetched first
        (before those the file picker asks for), as long as it asks again within LEASE; then those
        waiting their turn aren't, and those under way finish. Whether any is on its way. (Not a
        video's: what it looks like is its clips', cut as the file picker or the Downloads window
        asks for them, which its picture tells little of.)"""
        now = time.monotonic()
        for key in keys:
            if (p := self.index.prints.get(key)) is None or p.video:
                continue
            if self._unseen.get(key, 0) > now:
                continue
            if (where := self._where(key)) is not None:
                job_id, idx = where
                fetch = functools.partial(self.manager.pictures.thumbnail, job_id, idx, rank=-1)
                then = functools.partial(self._gather, job_id)
            elif key.startswith("p:") and (about := self.folder.files.get(path := key[2:])):
                fetch = functools.partial(self.folder.looked_at, path, peeks.key_of(path, *about))
                then = functools.partial(self.folder.read_now, path)
            else:
                continue
            self._wanted[key] = now + LEASE
            if key not in self._getting:
                self._getting[key] = asyncio.create_task(self._get(key, fetch, then))
        return any(key in self._getting for key in keys)

    def _where(self, key: str) -> tuple[str, int] | None:
        """A job's file a file compared is (downloaded: any job's that has it)."""
        for job_id in self._owners.get(key, ()):
            for idx, of in self._keys.get(job_id, {}).items():
                if of == key:
                    return job_id, idx
        return None

    async def _get(
        self, key: str, fetch: Callable[[], Awaitable[Any]], then: Callable[[], Awaitable[None]]
    ) -> None:
        """What a file looks like, fetched (or made), then known (``then``)."""
        fetching = asyncio.create_task(fetch())
        try:
            while not fetching.done():
                if self._wanted.get(key, 0) < time.monotonic():  # (no window asks: none more)
                    fetching.cancel()
                    break
                await asyncio.wait({fetching}, timeout=min(1.0, LEASE))
            try:
                got = await fetching
            except asyncio.CancelledError:
                if (me := asyncio.current_task()) and me.cancelling():
                    raise
                return
            except Exception:  # (it has none, or it failed: not asked for again for a while)
                got = None
            if got is None:
                self._unseen[key] = time.monotonic() + RESTING
                return
            await then()  # (what it looks like: known as the window asks next)
        finally:
            self._getting.pop(key, None)
            self._wanted.pop(key, None)

    def jobs_of(self, key: str) -> Collection[str]:
        """The jobs that have a file (none: it's in the download folder alone)."""
        return self._owners.get(key, ())

    def counts(self, key: str) -> list[int] | None:
        """How many copies a file has, itself among them, and how many of those are downloaded;
        None if it has no other."""
        p = self.index.prints.get(key)
        group = self.index.group(p) if p else ()
        if group and key in self._told:  # (some of them aren't, maybe)
            copies = {key, *self.copies_of(key)}
            return [len(copies), _here(copies)] if len(copies) > 1 else None
        copies = [key, *(k for k in self.pairs.get(key, ()) if self._is(key, k))]
        if group:
            if self._grouped[0] != self.version:
                self._grouped = (self.version, {})
            if (here := self._grouped[1].get(id(group))) is None:
                here = self._grouped[1][id(group)] = _here(group)
            return [len(copies) - 1 + len(group), _here(copies[1:]) + here]
        return [len(copies), _here(copies)] if len(copies) > 1 else None


def _here(keys: Iterable[str]) -> int:
    """How many of these files are downloaded."""
    return sum(key.startswith("p:") for key in keys)
