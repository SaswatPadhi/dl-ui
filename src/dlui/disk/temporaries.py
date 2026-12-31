"""How much room dl-ui's own files take, all of them for the Tasks window's Storage, and by kind for
Settings': files' pictures, clips, ends and fingerprints (``.dl-ui``), the partial files held of
removed downloads, and in /config, the jobs' folders, their logs, the tools' caches and file hosts'
recordings. Not the trash, nor what's downloaded or downloading. And for how long those that go by
themselves are kept (``Keep``)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from dlui.config import Settings
from dlui.store import Store

log = logging.getLogger(__name__)

FRESH = 60.0  # seconds: measured again so long after, at soonest
RESTS = 10  # times as long as it took, if that's longer
# The kinds that are purged here (the trash and the partial files, their own modules do)
KINDS = ("thumbnails", "clips", "ends", "logs", "recordings", "caches")
PARTIALS, FINGERPRINTS = "partials", "fingerprints"

Kind = tuple[str, str]  # a file's, and whose it is, where some are spared: a job, or a cache
Told = Callable[[tuple[str, ...], str], Kind | None]  # (its folder in the one walked, and its name)


@dataclass(frozen=True)
class Keep:
    """For how long what goes by itself is kept, as Settings has it: days in the trash (None: till
    it's purged), and days that removed downloads' partial files are held; and how many recordings
    of each file host are."""

    trash: int | None = 30
    partials: int = 7
    recordings: int = 20

    @classmethod
    def loaded(cls, saved: str | None) -> Keep:
        """As it was saved; what this dl-ui doesn't offer, as by default."""
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            given = json.loads(saved or "{}").items()
            return cls(**{key: value for key, value in given if value in CHOICES.get(key, ())})
        return cls()

    def changed(self, given: Mapping[str, Any]) -> Keep:
        """With what's ``given``. A ValueError for what isn't offered."""
        for key, value in given.items():
            if value not in CHOICES[key]:
                offered = ", ".join("null" if one is None else str(one) for one in CHOICES[key])
                raise ValueError(f"{key} must be one of {offered}")
        return Keep(**(asdict(self) | given))


CHOICES: dict[str, tuple[int | None, ...]] = {
    "trash": (7, 14, 30, 90, None),
    "partials": (1, 3, 7, 14, 30),
    "recordings": (5, 10, 20, 50),
}


def taken(
    folders: Mapping[Path, Told], files: Iterable[Path], over: threading.Event | None = None
) -> Counter[str]:
    """The bytes that these folders take on the disk, with all that's in them, by kind (``""``:
    none of those), and these files (PARTIALS), as ``du`` counts them: what's written of each, once
    however many names it has. Nothing's counted through a link, nor what can't be read. Cut short
    once it's ``over``."""
    sizes, seen = Counter[str](), set()

    def count(info: os.stat_result, kind: str) -> None:
        if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
            if (file := (info.st_dev, info.st_ino)) in seen:
                return
            seen.add(file)
        sizes[kind] += info.st_blocks * 512

    for file in files:
        with contextlib.suppress(OSError):  # (gone meanwhile, say)
            count(os.lstat(file), PARTIALS)
    for top, told in folders.items():
        with contextlib.suppress(OSError):  # (not there, say)
            for here, _, names, folder in os.fwalk(top):
                if over and over.is_set():
                    return sizes
                count(os.fstat(folder), "")
                inner = Path(here).relative_to(top).parts
                for name in names:
                    kind = told(inner, name)
                    with contextlib.suppress(OSError):
                        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                        count(info, kind[0] if kind else "")
    return sizes


def _of_files(inner: tuple[str, ...], name: str) -> Kind | None:
    """What there is of files, in ``.dl-ui``: each job's (``<job>/thumbs``, ``/previews``,
    ``/ends``), and the download folder's (``files``). Fingerprints: what copies are found by."""
    folder, ext = inner[-1] if inner else "", name.rpartition(".")[2]
    if ext == "webp" and folder in ("thumbs", "files"):
        return "thumbnails", ""
    if ext == "mp4" and folder in ("previews", "files"):
        return "clips", ""
    if ext in ("phash", "sum"):
        return FINGERPRINTS, ""
    return ("ends", "") if folder == "ends" else None


def _of_caches(inner: tuple[str, ...], name: str) -> Kind | None:
    """The tools' caches of each profile (``profiles/<profile>/…``), but the cookies there: the
    user's own, as sites changed them since."""
    if inner[:1] == ("profiles",) and len(inner) > 1 and "cookies" not in inner[2:3]:
        return "caches", inner[1]
    return None


class Temporaries:
    """What they take, measured in a thread as it's asked for, and kept a while: asked for, it's
    what was measured last, at once (None until it was first)."""

    def __init__(self, settings: Settings, store: Store) -> None:
        self.store = store
        self.folders: dict[Path, Told] = {
            settings.previews_dir: _of_files,
            settings.jobs_dir: lambda inner, name: None,
            settings.logs_dir: lambda inner, name: ("logs", name.removesuffix(".log")),
            settings.config_dir / "cache": _of_caches,
            settings.recordings_dir: lambda inner, name: ("recordings", ""),
        }
        self.sizes: Counter[str] | None = None  # as they were measured last, by kind
        self._next = 0.0  # when they're to be measured again (monotonic)
        self._task: asyncio.Task[None] | None = None
        self._over = threading.Event()  # (dl-ui stops: it doesn't wait for a slow disk)

    def get(self) -> int | None:
        """What they all take."""
        if self._task is None and time.monotonic() >= self._next:
            self._task = asyncio.create_task(self._measured())
        return None if self.sizes is None else self.sizes.total()

    async def now(self) -> Counter[str]:
        """What each kind takes, measured now."""
        if self._task:  # (begun before what it's asked for, maybe)
            await asyncio.wait({self._task})
        self._next = 0.0
        self.get()
        await asyncio.wait({self._task} if self._task else set())
        return self.sizes or Counter()

    async def purge(self, kind: str, spared: Collection[str] = ()) -> set[str]:
        """Delete all of a kind (of KINDS), but that of those ``spared``. Those that had some."""

        def work() -> set[str]:
            left = set()
            for top, told in self.folders.items():
                with contextlib.suppress(OSError):  # (not there, say)
                    for here, _, names, folder in os.fwalk(top):  # (never through a link)
                        inner = Path(here).relative_to(top).parts
                        for name in names:
                            of, whose = told(inner, name) or ("", "")
                            if of == kind and whose in spared:
                                left.add(whose)
                            elif of == kind:
                                with contextlib.suppress(OSError):  # (gone meanwhile)
                                    os.unlink(name, dir_fd=folder)
            return left

        return await asyncio.to_thread(work)

    async def _measured(self) -> None:
        began = time.monotonic()
        try:
            held = [Path(row["hidden"]) for row in await self.store.held() if row["size"] is None]
            self.sizes = await asyncio.to_thread(taken, self.folders, held, self._over)
        except Exception:  # (a bug: logged; the last one meanwhile)
            log.exception("Failed to measure dl-ui's temporary files")
        finally:
            self._next = time.monotonic() + max(FRESH, RESTS * (time.monotonic() - began))
            self._task = None

    async def stop(self) -> None:
        self._over.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
