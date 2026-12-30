"""Fingerprints of what's kept without one, made in the background. (Else they're made with what
they're of: a picture's as it's kept, a clip's frames' as it's cut.)"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from dlui import safefs
from dlui.media import thumbs
from dlui.queue.tasks import FOLDER, HASHING

if TYPE_CHECKING:
    from dlui.queue.dupes.copies import Copies

log = logging.getLogger(__name__)
_T = TypeVar("_T")


class Crew:
    """Up to ``size()`` jobs at once (Settings', as it is as each starts), each a task; those under
    way as it's left (stopped) stopped too."""

    def __init__(self, size: Callable[[], int]) -> None:
        self._size = size
        self._doing: set[asyncio.Task[Any]] = set()
        self._done = asyncio.Event()  # (one done, or woken: there may be more to start)

    @property
    def busy(self) -> bool:
        return bool(self._doing)

    def wake(self) -> None:
        """There may be more to start now: more to do, or more at once (Settings changed)."""
        self._done.set()

    async def wait(self) -> None:
        """Till one is done, or it's woken."""
        self._done.clear()
        await self._done.wait()

    async def room(self) -> None:
        """Till fewer are under way than there may be."""
        while len(self._doing) >= self._size():
            await self.wait()

    def go(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(work)
        self._doing.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[Any]) -> None:
        self._doing.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.warning("Could not fingerprint or checksum a file: %s", exc, exc_info=exc)
        self._done.set()

    async def idle(self) -> None:
        """Till none is under way."""
        while self._doing:
            await self.wait()

    async def __aenter__(self) -> Crew:
        return self

    async def __aexit__(self, *_: object) -> None:
        for task in self._doing:
            task.cancel()
        await asyncio.gather(*self._doing, return_exceptions=True)


class Fingerprints:
    """Fingerprints made in the background, of what's kept without one: pictures from before there
    were any, and clips cut without their frames'. As many at once as Settings says
    (``Rules.fingerprints``), each shown among the running tasks of its job (or the download
    folder's: FOLDER) as it is, and told as it's done (``Copies.fingerprinted``)."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        self.unread: dict[Path, str] = {}  # pictures kept from before fingerprints (their files)
        # Clips without their frames' fingerprints (an older dl-ui's, or their fingerprinting
        # stopped): what each is, and where it starts in its video; those FFmpeg couldn't read
        self.unframed: dict[Path, tuple[str, float]] = {}
        self.unframeable: set[Path] = set()
        # Pictures and clips whose fingerprinting was stopped from the running tasks: not looked
        # at again till dl-ui starts again (as a job's files are gathered, say: stopping saves it)
        self.stopped: set[Path] = set()
        self._fixing: asyncio.Task[None] | None = None  # (fingerprints the pictures)
        self._reframing: asyncio.Task[None] | None = None  # (and the clips)
        self._crews: set[Crew] = set()  # (fingerprinting, checksumming: as many as Settings says)

    def under_way(self) -> list[asyncio.Task[None] | None]:
        """What it does in the background, to be stopped with dl-ui."""
        return [self._fixing, self._reframing]

    def wake(self) -> None:
        """There may be more to start now (more to do, or more at once): crews waiting see."""
        for crew in self._crews:
            crew.wake()

    def crew(self, size: Callable[[], int]) -> contextlib.AbstractAsyncContextManager[Crew]:
        """A crew of so many at once (``size``), woken as Settings change."""

        @contextlib.asynccontextmanager
        async def crewed() -> Any:
            crew = Crew(size)
            self._crews.add(crew)
            try:
                async with crew:
                    yield crew
            finally:
                self._crews.discard(crew)

        return crewed()

    async def hashing(
        self,
        job_id: str,
        what: str,
        work: Coroutine[Any, Any, _T],
        kept: Path | None = None,
        kind: str = HASHING,
    ) -> _T | None:
        """``work``, fingerprinting a file (``what``) of a job's (or the download folder's:
        FOLDER; or making its picture, or a clip of it: ``kind``), shown among its running tasks
        while it's under way: None if it's stopped there, and then what it was of (``kept``: a
        picture, or a clip) isn't again till dl-ui starts again."""
        task = asyncio.create_task(work)
        with self.manager.tasks.doing(job_id, kind, what, task.cancel) as shown:
            shown.began = time.time()
            try:
                return await task
            except asyncio.CancelledError:
                if (me := asyncio.current_task()) and me.cancelling():
                    task.cancel()
                    raise
                if kept is not None:
                    self.stopped.add(kept)
                return None

    def refingerprint_later(self, unread: dict[Path, str]) -> None:
        """Fingerprint these pictures, kept from before fingerprints, in the background
        (``_refingerprint``)."""
        self.unread.update(unread)
        if self.unread and not self._fixing:
            self._fixing = asyncio.create_task(self._refingerprint())

    async def _refingerprint(self) -> None:
        """Fingerprint the pictures kept from before fingerprints, as many at once as Settings
        says (``Rules.fingerprints``), those of the files compared alone, each shown among its
        job's running tasks as it is; each tells as it's done (``Copies.fingerprinted``)."""
        try:
            async with self.crew(lambda: self.copies.rules.fingerprints) as crew:
                while self.unread or crew.busy:
                    if not self.unread:
                        await crew.wait()  # (more may come meanwhile)
                        continue
                    await crew.room()
                    if self.unread:
                        picture = next(iter(self.unread))
                        crew.go(self._refingerprint_one(picture, self.unread.pop(picture)))
        finally:
            self._fixing = None

    async def _refingerprint_one(self, picture: Path, name: str) -> None:
        with contextlib.suppress(OSError):
            work = thumbs.refingerprint(picture, self.manager.settings.download_dir)
            await self.hashing(picture.parent.parent.name, name, work, picture)

    def reframe_later(self, unframed: dict[Path, tuple[str, float]]) -> None:
        """Fingerprint the frames of these clips cut without, from the clips themselves, in the
        background (``_reframe``)."""
        self.unframed.update(unframed)
        if self.unframed and not self._reframing:
            self._reframing = asyncio.create_task(self._reframe())

    async def _reframe(self) -> None:
        """Fingerprint the frames of the clips cut without them (an older dl-ui's, or their
        fingerprinting stopped) from the clips themselves, as many at once as Settings says
        (``Rules.fingerprints``), at the lowest priorities, and not while what a window shows is
        being made; each shown among the running tasks of its job (or the download folder's) as it
        is, and told as it's done (``Copies.fingerprinted``)."""
        try:
            async with self.crew(lambda: self.copies.rules.fingerprints) as crew:
                while self.unframed or crew.busy:
                    if not self.unframed:
                        await crew.wait()  # (more may come meanwhile)
                        continue
                    await crew.room()
                    await self.manager.pictures.unviewed()
                    if self.unframed:
                        clip = next(iter(self.unframed))
                        crew.go(self._reframe_one(clip, *self.unframed.pop(clip)))
        finally:
            self._reframing = None

    async def _reframe_one(self, clip: Path, what: str, start: float) -> None:
        root = self.manager.settings.download_dir
        if clip in thumbs.framing() or await asyncio.to_thread(
            safefs.exists, clip.with_suffix(".phash"), root
        ):  # (as it's cut, those it was cut with: or done since)
            return
        try:
            work = thumbs.frames_from(clip, root, start)
            await self.hashing(self.owner(clip), what, work, clip)
        except TimeoutError:  # (no CPU to spare, as downloads run: as it's read again)
            return
        except OSError as exc:  # (not one FFmpeg reads: not again, till dl-ui starts again)
            log.debug("Could not fingerprint the frames of %s: %s", clip.name, exc)
            self.unframeable.add(clip)

    def waiting(self) -> list[Path]:
        """The pictures and clips that wait to be fingerprinted."""
        return [*self.unread, *self.unframed]

    def stop_waiting(self, job_id: str) -> None:
        """A job's (or the download folder's: FOLDER) waiting to be fingerprinted no longer wait:
        not till dl-ui starts again."""
        self.hold_back([kept for kept in self.waiting() if self.owner(kept) == job_id])

    def hold_back(self, kept: Iterable[Path]) -> None:
        """These pictures and clips aren't fingerprinted again till dl-ui starts again (theirs was
        stopped from the running tasks: a clip's as it's cut, say, not to be redone from it)."""
        for one in kept:
            self.stopped.add(one)
            self.unread.pop(one, None)
            self.unframed.pop(one, None)

    def owner(self, kept: Path) -> str:
        """Whose a picture or clip kept is: its job's, or the download folder's (FOLDER)."""
        return FOLDER if self.copies.folder.keeps(kept) else kept.parent.parent.name
