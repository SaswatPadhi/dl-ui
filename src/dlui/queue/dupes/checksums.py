"""Which downloaded files' checksums are made, and when: they tell files of the same bytes, exact
copies, from those that only look the same."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

from dlui.disk import peeks, sums
from dlui.queue.tasks import FOLDER

if TYPE_CHECKING:
    from dlui.queue.dupes.copies import Copies

log = logging.getLogger(__name__)


class Checksums:
    """The download folder's files' checksums (``disk.sums``), made in the background: partial ones
    of those of the same size as another, then whole ones of those whose partial ones are the same
    too. As many at once as Settings says (``Rules.checksums``)."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        # By path, as far as they're known: partial, then whole (those of files of the same size as
        # another's alone); those that couldn't be had (or were stopped), not again till dl-ui
        # starts again, or they change
        self.known: dict[str, tuple[str, str | None]] = {}
        self._twins: dict[int, list[str]] = {}  # (by size: those of the same size as others)
        self._unsummable: set[str] = set()
        self._summing: asyncio.Task[None] | None = None
        self._pass: list[tuple[str, bool]] = []  # (those to be had, as the pass began)
        self._next = 0  # (the first of them not under way yet, nor passed over)
        self.left = 0  # (how many from there are still to be had: ``recount``)

    def under_way(self) -> list[asyncio.Task[None] | None]:
        """What it does in the background, to be stopped with dl-ui."""
        return [self._summing]

    def walked(self, files: Mapping[str, tuple[int, str]]) -> None:
        """The download folder's files, as they are now (by path: their sizes and times): those of
        the same size as others."""
        sizes: dict[int, list[str]] = {}
        for path, (size, _) in files.items():
            if size:  # (nothing in it: nothing to tell)
                sizes.setdefault(size, []).append(path)
        self._twins = {size: paths for size, paths in sizes.items() if len(paths) > 1}

    def forget(self, path: str) -> None:
        """A file isn't what it was, or it's gone: its checksum's had again, as it is now."""
        self.known.pop(path, None)
        self._unsummable.discard(path)

    def stop_waiting(self) -> None:
        """Those waiting for theirs no longer do: not till dl-ui starts again, or they change."""
        self._unsummable.update(path for path, _ in self._todo())
        self.recount()

    def _todo(self) -> list[tuple[str, bool]]:
        """The download folder's files whose checksums are to be had, in order: of each file of the
        same size as another, its partial one; then of those whose partial ones are the same too,
        their whole ones (``True``)."""
        partly: list[tuple[str, bool]] = []
        alike: dict[tuple[int, str], list[str]] = {}
        for size, paths in self._twins.items():
            for path in paths:
                if path in self._unsummable:
                    continue
                if (known := self.known.get(path)) is None:
                    partly.append((path, False))
                else:
                    alike.setdefault((size, known[0]), []).append(path)
        wholly = [
            (path, True)
            for paths in alike.values()
            if len(paths) > 1
            for path in paths
            if self.known[path][1] is None
        ]
        return partly + wholly

    def later(self) -> None:
        """Have the download folder's files' checksums made, those to be (``_todo``), in the
        background (``_sum``)."""
        if self.copies.folder.peeks and not self._summing and self._todo():
            self._summing = asyncio.create_task(self._sum())

    def _due(self, path: str, wholly: bool) -> bool:
        """Whether a file's partial checksum is still to be had (or its whole one: ``wholly``), as
        ``_todo`` has them."""
        if path in self._unsummable or (about := self.copies.folder.files.get(path)) is None:
            return False
        if (twins := self._twins.get(about[0])) is None:
            return False
        known = self.known.get(path)
        if not wholly:
            return known is None
        return (
            known is not None
            and known[1] is None
            and any(
                other != path
                and other not in self._unsummable
                and (theirs := self.known.get(other)) is not None
                and theirs[0] == known[0]
                for other in twins
            )
        )

    async def _sum(self) -> None:
        """Make the download folder's files' checksums, as many at once as Settings says
        (``Rules.checksums``), and not while what a window shows is being made: those to be had
        (``_todo``), then those to be had then (the whole ones of files whose partial ones
        are the same: a pass's all made first), till there are none."""
        last = None  # (a pass that made none: the next one, the same, isn't gone through)
        try:
            async with self.copies.fingerprints.crew(lambda: self.copies.rules.checksums) as crew:
                while (todo := self._todo()) and todo != last:
                    self._pass, self._next, self.left, last = todo, 0, len(todo), todo
                    for path, wholly in todo:
                        if self._due(path, wholly):
                            await crew.room()
                            await self.manager.pictures.unviewed()
                        self._next += 1  # (under way, or passed over)
                        if self._due(path, wholly):  # (still: the folder walked meanwhile)
                            self.left -= 1
                            crew.go(self._sum_one(path, wholly))
                            last = None
                    await crew.idle()
        finally:
            self._summing, self._pass, self._next, self.left = None, [], 0, 0

    def recount(self) -> None:
        """Count again how many of the pass's checksums not under way yet are still to be had, as
        some may no longer be: their files changed or gone as the folder's walked, or stopped, or
        the only ones whose partial ones theirs were the same as stopped (a pass's partial ones
        all come before its whole ones: else nothing makes more of them due as it goes on)."""
        self.left = sum(self._due(p, w) for p, w in self._pass[self._next :])

    async def _sum_one(self, path: str, wholly: bool) -> None:
        """Make a file's partial checksum (or its whole one: ``wholly``, at the lowest
        priorities), shown among the download folder's running tasks as it's made, and keep it,
        if the file's as it was then (else it's had again, as it is now). One that can't be had
        (gone, say), or is stopped, isn't again till dl-ui starts again, or the file changes. A
        whole one's compared by at once: two files of the same bytes are exact copies."""
        assert self.copies.folder.peeks
        root, about = self.manager.settings.download_dir, self.copies.folder.files.get(path)
        if about is None:  # (gone since it was its turn)
            return
        if wholly:
            work = sums.whole(root, path)
        else:
            work = asyncio.to_thread(sums.partial, root, path, about[0])
        made = await self.copies.fingerprints.hashing(
            FOLDER, f"{path.rpartition('/')[2]} · Checksum", work
        )
        if self.copies.folder.files.get(path) != about:  # (changed meanwhile)
            return
        if made is None:
            self._unsummable.add(path)
            self.recount()
            return
        part, full = (self.known[path][0], made) if wholly else (made, None)
        self.known[path] = (part, full)
        self.copies.change(f"p:{path}")
        kept = self.copies.folder.peeks.folder / f"{peeks.key_of(path, *about)}.sum"
        try:
            await asyncio.to_thread(sums.keep, kept, self.manager.settings.cache_dir, part, full)
        except OSError as exc:  # (a full disk, say)
            log.debug("Could not save the checksum of %s: %s", path, exc)
            self._unsummable.add(path)
            self.recount()
            return
        if wholly:
            await self.copies.folder.read_now(path)
