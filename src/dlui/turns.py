"""Turns: so many at once, the others waiting for theirs, by rank. A few listings, a job's pictures
and clips, and a proxy profile's lookups each take theirs."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
from collections.abc import AsyncIterator, Callable, Iterator

from dlui.store import Store

AHEAD = -1  # pictures' and clips' ahead of time place among lookups waiting: first (Shared)


class Turns:
    """At most ``limit`` at once, the others waiting their turn: as one is done, the next is the
    waiting one ranked first at that moment (``rank()``, lowest first), else the first to wait.
    So a running job's listing or lookup goes before a paused one's, also one that started
    running while it waited. Its limit can change (``resize``)."""

    def __init__(self, n: int) -> None:
        self.limit = n
        self._busy = 0
        self._waiting: list[tuple[Callable[[], int], int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    @contextlib.asynccontextmanager
    async def __call__(self, rank: Callable[[], int]) -> AsyncIterator[None]:
        if self._busy < self.limit and not self._waiting:
            self._busy += 1
        else:
            turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            waiting = (rank, next(self._order), turn)
            self._waiting.append(waiting)
            try:
                await turn
            except asyncio.CancelledError:
                if waiting in self._waiting:
                    self._waiting.remove(waiting)
                elif turn.done() and not turn.cancelled():  # its turn came as it was stopped
                    self._done()
                raise
        try:
            yield
        finally:
            self._done()

    def resize(self, n: int) -> None:
        """At most ``n`` at once from now on: those waiting go now, if that's more (if it's
        fewer, those under way end as they would)."""
        self.limit = n
        self._hand()

    def _done(self) -> None:
        """A turn is over: the next one waiting gets it, else it's free."""
        self._busy -= 1
        self._hand()

    def _hand(self) -> None:
        while self._waiting and self._busy < self.limit:
            waiting = min(self._waiting, key=lambda w: (w[0](), w[1]))
            self._waiting.remove(waiting)
            if not waiting[2].done():  # (not one stopped as it waited)
                self._busy += 1
                waiting[2].set_result(None)


class Shared(Turns):
    """A profile's turns for its lookups of sizes, which its pictures and clips fetched ahead of
    time take too (``ahead``): before lookups waiting (among themselves, by ``order``: the jobs
    whose came first), but no more of them at once than ``ahead_limit``: one while files or sizes
    are being found through the profile (``find``; none if it has a single turn), the lookups
    keeping the rest, else as many as there are. Those under way when that changes end as they
    would."""

    def __init__(self, n: int) -> None:
        super().__init__(n)
        self._waiting: list[tuple[Callable[[], int], int, asyncio.Future[None], bool]] = []
        self.finding = False
        self._ahead = 0  # turns that pictures and clips ahead of time have

    @property
    def ahead_limit(self) -> int:
        return min(1, self.limit - 1) if self.finding else self.limit

    def find(self, finding: bool) -> None:
        """Files or sizes are being found through the profile (or wait their turn), or not."""
        self.finding = finding
        self._hand()

    @contextlib.asynccontextmanager
    async def __call__(
        self, rank: Callable[[], int], ahead: bool = False, order: int | None = None
    ) -> AsyncIterator[None]:
        turn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiting = (rank, next(self._order) if order is None else order, turn, ahead)
        self._waiting.append(waiting)
        self._hand()  # (its turn at once, if there's one for it)
        try:
            await turn
        except asyncio.CancelledError:
            if waiting in self._waiting:
                self._waiting.remove(waiting)
            elif turn.done() and not turn.cancelled():  # its turn came as it was stopped
                self._release(ahead)
            raise
        try:
            yield
        finally:
            self._release(ahead)

    def _release(self, ahead: bool) -> None:
        self._ahead -= ahead
        self._done()

    def _hand(self) -> None:
        while self._busy < self.limit:
            more = self._ahead < self.ahead_limit  # (pictures and clips ahead of time)
            ready = [w for w in self._waiting if more or not w[3]]
            if not ready:
                return
            waiting = min(ready, key=lambda w: (w[0](), w[1]))
            self._waiting.remove(waiting)
            if not waiting[2].done():  # (not one stopped as it waited)
                self._busy += 1
                self._ahead += waiting[3]
                waiting[2].set_result(None)


# Through each proxy profile, unless Settings says otherwise: lookups that run at the same time
# (every download's sizes, as they take turns, and its pictures and clips ahead of time: Shared),
# and the videos a yt-dlp lookup extracts in a run
LOOKUPS, LOOKUP_VIDEOS = 4, 10


class ProfileTurns:
    """Each proxy profile's turns for lookups of sizes, and pictures and clips ahead of time: as
    many at once as it has (``at_once``), and as many videos in a yt-dlp lookup (``videos_of``)."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.lookups: dict[str, int] = {}  # at once, by profile, where set
        self.videos: dict[str, int] = {}  # in a yt-dlp lookup, by profile, where set
        self._turns: dict[str, Shared] = {}
        self._finding: dict[str, int] = {}  # by profile: files or sizes being found

    async def start(self) -> None:
        self.lookups = json.loads(await self.store.get_setting("profile_lookups") or "{}")
        self.videos = json.loads(await self.store.get_setting("profile_lookup_videos") or "{}")

    def at_once(self, profile: str) -> int:
        """How many lookups run at once through a profile: of sizes, and pictures and clips
        fetched ahead of time (Shared)."""
        return self.lookups.get(profile, LOOKUPS)

    def videos_of(self, profile: str) -> int:
        """How many videos a yt-dlp lookup through a profile extracts in a run."""
        return self.videos.get(profile, LOOKUP_VIDEOS)

    async def set(self, lookups: dict[str, int | None], videos: dict[str, int | None]) -> None:
        """Set how many lookups run at once through proxy profiles (of sizes, and pictures and
        clips ahead of time), and how many videos a yt-dlp lookup through them extracts in a
        run; None: as by default. Those waiting go now, if that's more (those under way end as
        they would); a lookup's parts not split yet are as many videos."""
        for name, kept, given in (
            ("profile_lookups", self.lookups, lookups),
            ("profile_lookup_videos", self.videos, videos),
        ):
            if not given:
                continue
            merged = {**kept, **given}
            kept.clear()
            kept.update({key: count for key, count in merged.items() if count})
            await self.store.set_setting(name, json.dumps(kept))
        for profile in lookups:
            if turns := self._turns.get(profile):
                turns.resize(self.at_once(profile))

    def of(self, profile: str) -> Shared:
        if not (turns := self._turns.get(profile)):
            turns = self._turns[profile] = Shared(self.at_once(profile))
        return turns

    @contextlib.contextmanager
    def finding(self, profile: str) -> Iterator[None]:
        """A job's files or sizes are being found through ``profile`` (or wait their turn):
        pictures and clips ahead of time through it go one at a time meanwhile (Shared)."""
        self._finding[profile] = self._finding.get(profile, 0) + 1
        self.of(profile).find(True)
        try:
            yield
        finally:
            self._finding[profile] -= 1
            if not self._finding[profile]:
                self.of(profile).find(False)
