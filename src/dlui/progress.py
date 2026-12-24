"""How a running download gets on, by what its tool says: how far it is with all of its files, its
speed and ETA as its card shows them, and whether the file it's on is too slow to wait for."""

from __future__ import annotations

import math
import time
from typing import Any

from dlui.store import Job

ETA_PACE = 10.0  # seconds: a running download's ETA is of its speed over about this long
SPEED_HOLD = 5.0  # seconds a download's speed and ETA are shown as they were, its tool saying none
# A file a run has had for TRICKLE_TIME seconds at under TRICKLE_RATE bytes/s is too slow: skipped
# for now, tried again once the rest are in; too slow again, it failed (tried again by itself).
TRICKLE_RATE, TRICKLE_TIME = 10_000, 60.0
TOO_SLOW = "Too slow: under 10 KB/s for a minute"


def overall(
    job: Job, done: set[str], partly: dict[tuple[str, ...], tuple[int, int | None]]
) -> None:
    """How far a listed job is with all of its chosen files, over all of its runs: those
    downloaded, and as far as it got with each one it has been on and isn't done with
    (``partly``, by the file's keys: its bytes and size, kept up here): the one it is on, and
    one it left for a file asked for first, whose partial file waits for it. By their sizes
    when all are known (a job of one file listed without its size: as big as its tool says it
    is), else by their number."""
    listing, stats = job.listing, job.stats
    if not listing.get("selected"):
        return
    if keys := tuple(stats.get("downloading") or ()):
        partly[keys] = stats.get("file_bytes") or 0, stats.get("file_size")
    begun = [got for of, got in partly.items() if not done.intersection(of)]
    have = listing.get("done_size", 0) + sum(size for size, _ in begun)
    total = listing.get("size", 0)
    if listing["selected"] == listing.get("unsized") == len(begun) == 1 and begun[0][1]:
        total = begun[0][1]  # (as its tool says)
    elif listing.get("unsized") != 0:
        total = 0
    if total:
        job.progress = round(min(100 * have / total, 100), 1)
        speed = stats.get("speed")
        eta = round((total - have) / speed) if speed and total > have else None
        stats.update(bytes_done=have, bytes_total=total, eta=eta)
    else:
        part = sum(min(got / size, 1) for got, size in begun if size)
        done_part = listing.get("done", 0) + part
        job.progress = round(min(100 * done_part / listing["selected"], 100), 1)
        stats.update(bytes_done=have or None, bytes_total=None, eta=None)


class Pace:
    """How fast a run goes: its tool's speed and ETA, steadied for its card, and the file it's on
    watched, for one that trickles."""

    def __init__(self) -> None:
        self._pace: tuple[float, float] | None = None  # its speed, steadied (steady), and when
        # Its tool's last speed, ETA, and when (hold)
        self._said: tuple[float, float | None, float] | None = None
        # The file it's on, since when, and with how much then (trickling)
        self._watch: tuple[tuple[str, ...], float, int] | None = None

    def tool_starts(self) -> None:
        """Its tool runs (again): the file it's on is watched from there."""
        self._watch = None

    def hold(self, stats: dict[str, Any], now: float | None = None) -> None:
        """A running download's speed and ETA as its tool last said them, where it says none for a
        moment, for SPEED_HOLD s at most: a file of several starting (curl's meter, anew, at
        nothing: an open directory's, every second or so) left its card without either, now and
        again. Once that's past, none (a stall)."""
        now = time.monotonic() if now is None else now
        if speed := stats.get("speed"):
            self._said = speed, stats.get("eta"), now
        elif self._said is not None and now - self._said[2] < SPEED_HOLD:
            speed, eta, then = self._said
            stats["speed"] = speed
            if stats.get("eta") is None and eta is not None:
                stats["eta"] = max(round(eta - (now - then)), 0)

    def steady(self, stats: dict[str, Any]) -> None:
        """A running download's ETA by its speed over the last ETA_PACE seconds or so (an average
        that weighs the latest most), not the moment's: a stall or a slow patch takes that to
        nothing for a moment, and the ETA to years ("435633:08:37"). The tools' ETAs (and dl-ui's, a
        listed job's: what's left, over the speed) are of the moment's speed: scaled to the
        steadier one."""
        speed, eta = stats.get("speed"), stats.get("eta")
        if not speed:
            return
        now = time.monotonic()
        steady = speed
        if self._pace is not None:
            before, then = self._pace
            steady = before + (speed - before) * (1 - math.exp(-max(now - then, 0) / ETA_PACE))
        self._pace = steady, now
        if eta is not None and steady > 0:
            stats["eta"] = round(eta * speed / steady)

    def trickling(
        self, stats: dict[str, Any], limit: int | None, can_skip: bool
    ) -> tuple[str, ...] | None:
        """The keys of the file a run is on, if it has had it for TRICKLE_TIME at under
        TRICKLE_RATE: too slow. Not as it does anything else (yt-dlp's post-processing, a
        wait), with a speed limit (``limit``) near that, where its bytes aren't known, or none
        came yet (a silent connection: the tools' own timeouts), nor where leaving it out can't
        be done (``can_skip``)."""
        keys, got = tuple(stats.get("downloading") or ()), stats.get("file_bytes")
        held = limit is not None and limit < 2 * TRICKLE_RATE
        if not (keys and got is not None and can_skip) or held:
            self._watch = None
            return None
        if stats.get("stage") not in (None, "downloading"):  # (None: no step of its own)
            self._watch = None
            return None
        at = time.monotonic()
        if self._watch is None or self._watch[0] != keys or got < self._watch[2]:
            self._watch = keys, at, got  # (another file, or it started over)
            return None
        _, since, before = self._watch
        if at - since < TRICKLE_TIME:
            return None
        self._watch = keys, at, got
        return keys if got and (got - before) / (at - since) < TRICKLE_RATE else None
