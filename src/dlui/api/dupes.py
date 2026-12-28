"""A file's copies (``queue.dupes``): of a job's file, or of one in the downloads, each as its own
window lists it, with how alike it is to the file; and those chosen, gone (to the trash, or no
longer chosen) or said not to be copies. And every file that has copies, in sets of them
(``queue.dupes.sets``), and the extra ones of the sets chosen, gone."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any
from weakref import WeakKeyDictionary

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, model_validator

from dlui.alike import Print
from dlui.api.common import MOST_AT_ONCE, Route, Svc, Tagged
from dlui.api.items import Index, Seen, seen_of, shown_item
from dlui.disk import browse
from dlui.errors import JobError, UserError
from dlui.queue.dupes import folder
from dlui.queue.dupes.copies import Copies
from dlui.queue.dupes.prints import key_of
from dlui.services import Services

log = logging.getLogger(__name__)
router = APIRouter(route_class=Route)


class Ref(BaseModel):
    """Which file: a job's (``job`` and ``idx``, its number there), or one in the downloads
    (``path``, as their window has it: "site/gallery/a.jpg")."""

    job: str | None = Field(default=None, max_length=64)
    idx: Index | None = None
    path: str | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def _one(self) -> Ref:
        if (self.path is None) == (self.job is None or self.idx is None):
            raise ValueError("a file is a job's (job and idx), or one in the downloads (path)")
        return self


class DupesIn(BaseModel):
    file: Ref  # the one whose copies they are
    copies: list[Ref] = Field(min_length=1, max_length=MOST_AT_ONCE)


class SetsIn(BaseModel):
    sets: list[DupesIn] = Field(min_length=1, max_length=MOST_AT_ONCE)  # (``file``: one that stays)


async def _key(svc: Services, ref: Ref) -> str:
    """Which file ``ref`` is, as compared (a job's file downloaded is its path). 404 for a job's
    file that isn't there, or a path that leaves the downloads."""
    if ref.path is not None:
        parts = PurePosixPath(ref.path).parts
        if not parts or any(part in ("..", "/") for part in parts):
            raise HTTPException(404, "No such file")
        return "p:" + "/".join(parts)
    item = await svc.manager.store.get_item(ref.job, ref.idx)
    if item is None:
        raise HTTPException(404, "No such file")
    return key_of(ref.job, item)


class _Entries:
    """Files as their windows list them: a job's files, or those of a folder in the downloads (each
    job's pictures and each folder listed once)."""

    def __init__(self, svc: Services) -> None:
        self.svc = svc
        self.seen: dict[str, Seen] = {}
        self.folders: dict[str, dict[str, dict[str, Any]]] = {}

    async def of_job(self, job_id: str, idx: int) -> dict[str, Any] | None:
        return (await self.of_jobs(job_id, [idx])).get(idx)

    async def of_jobs(self, job_id: str, idxs: list[int]) -> dict[int, dict[str, Any]]:
        """A job's files, those that are there, by their numbers."""
        items = await self.svc.manager.store.get_items(job_id, idxs)
        if items and job_id not in self.seen:
            try:
                self.seen[job_id] = await seen_of(self.svc, job_id)
            except JobError:  # (removed meanwhile)
                return {}
        return {
            item.idx: shown_item(job_id, item, self.seen[job_id], self.svc) | {"job": job_id}
            for item in items
        }

    async def of_path(self, path: str) -> dict[str, Any] | None:
        folder, _, name = path.rpartition("/")
        if folder not in self.folders:
            base, finished = self.svc.settings.download_dir.resolve(), self.svc.totals.finished()
            listed = await asyncio.to_thread(browse.folder, base, folder, finished) or []
            self.folders[folder] = {e["name"]: e for e in listed if not e.get("folder")}
            await self.svc.peeks.known()
        if (entry := self.folders[folder].get(name)) is None:
            return None  # (gone meanwhile)
        return entry | self.svc.peeks.about(path, entry) | {"path": path}

    async def of(self, key: str) -> dict[str, Any] | None:
        """A file as its window lists it, by which it is as compared."""
        if key.startswith("p:"):
            return await self.of_path(key[2:])
        _, job_id, idx = key.split(":")
        return await self.of_job(job_id, int(idx))

    async def of_all(self, keys: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Files from all over as their windows list them, those that are there, by which each is
        as compared: each job's asked for at once, and the downloads' as they were when they were
        last walked (their folders aren't listed; so without when each was ``saved``)."""
        jobs: dict[str, list[int]] = {}
        paths = []
        for key in keys:
            if key.startswith("p:"):
                paths.append(key[2:])
            else:
                _, job_id, idx = key.split(":")
                jobs.setdefault(job_id, []).append(int(idx))
        found = {}
        for job_id, idxs in jobs.items():
            for idx, entry in (await self.of_jobs(job_id, idxs)).items():
                found[f"j:{job_id}:{idx}"] = entry
        about = {path: self.svc.manager.copies.folder.on_disk(path) for path in paths}
        if fresh := [path for path, known in about.items() if known is None]:  # (come since)
            about |= await asyncio.to_thread(self._looked_up, fresh)
        await self.svc.peeks.known()
        for path, known in about.items():
            if known is None:
                continue
            entry = {"name": (name := PurePosixPath(path).name), "size": known[0]}
            entry |= {"modified": known[1], "kind": browse.kind(name)}
            found[f"p:{path}"] = entry | self.svc.peeks.about(path, entry) | {"path": path}
        return found

    def _looked_up(self, paths: list[str]) -> dict[str, tuple[int, str] | None]:
        """Files of the downloads' sizes and times (None: it isn't there). (In a thread.)"""
        base = self.svc.settings.download_dir.resolve()
        found: dict[str, tuple[int, str] | None] = dict.fromkeys(paths)
        for path in paths:
            with contextlib.suppress(OSError):  # (gone meanwhile)
                info = os.stat(real) if (real := browse.resolve(base, path)) else None
                if info and stat.S_ISREG(info.st_mode):
                    found[path] = (info.st_size, browse.stamp(info))
        return found


def _sides(p: Print | None) -> dict[str, int | None]:
    """A picture's ``width`` and ``height`` where they're known: its own (not a thumbnail's)."""
    own = p if p and p.own else None
    return {"width": own.width if own else None, "height": own.height if own else None}


@router.get("/dupes")
async def get_dupes(
    request: Request,
    svc: Svc,
    job: Annotated[str | None, Query(max_length=64)] = None,
    idx: Annotated[int | None, Query(ge=0, lt=2**31)] = None,
    path: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> Response:
    """A file's copies: a job's (``job`` and ``idx``) or one in the downloads (``path``). The
    ``file`` and each of its ``copies`` as its own window lists it (``GET /jobs/{id}/items``,
    with ``job``; ``GET /files``, with ``path``), with its ``width`` and ``height`` where known
    (its own: not a thumbnail's, its site's picture of it) and the ``tool`` of the job that has it
    (null: none has), and each copy with how alike it is to the file, 0 to 1: ``visual`` (what
    they look like), ``named`` and ``overall`` (null while what one looks like isn't known yet),
    ``exact`` (the same bytes). ``comparing``: whether what some look like is on its way (their
    pictures, fetched first while the window asks: ``Copies.want``); ``thresholds``, over which
    they're alike. 404 for a file that's not compared (but a picture or a video, chosen or
    downloaded). It's tagged (``ETag``): asked again with that tag, 304 while it's the same."""
    try:
        ref = Ref(job=job, idx=idx, path=path)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    key = await _key(svc, ref)
    copies = svc.manager.copies
    if (own := copies.index.prints.get(key)) is None:
        raise HTTPException(404, "Not a picture or a video compared")
    entries = _Entries(svc)
    file = await (entries.of_path(key[2:]) if ref.path is not None else entries.of_job(job, idx))
    if file is None:
        raise HTTPException(404, "No such file")
    alike = copies.copies_of(key)
    whose = {k: copies.jobs_of(k) for k in (key, *alike)}
    tools = await svc.manager.store.tools_of({job for jobs in whose.values() for job in jobs})

    def tool(k: str) -> str | None:
        return next((name for job, name in tools.items() if job in whose[k]), None)

    found = []
    for other, likeness in alike.items():
        if (entry := await entries.of(other)) is None:
            continue
        found.append(
            entry
            | _sides(copies.index.prints.get(other))
            | {"tool": tool(other)}
            | {"exact": likeness.exact, "visual": likeness.visual, "named": likeness.named}
            | {"overall": likeness.overall}
        )
    lacking = [k for k in (key, *alike) if (p := copies.index.prints.get(k)) and not p.seen()]
    answer = {
        "file": file | _sides(own) | {"tool": tool(key)},
        "copies": found,
        "comparing": copies.want(lacking),  # (what they look like on its way, first)
        "thresholds": copies.rules.thresholds(),
    }
    return Tagged(answer).to(request)


@dataclass
class _Sets:
    """The sets of copies as they were last listed (since ``at``; it took ``took`` s), and how many
    there were."""

    answer: Tagged
    as_of: tuple[int, bool, int]
    at: float
    took: float
    count: int

    def same(self, copies: Copies) -> bool:
        """Whether they're the same still."""
        return self.as_of == _as_of(copies)

    def stale(self, copies: Copies) -> bool:
        """Whether they're to be listed anew: as they've changed, or for a window (their pictures
        may have) once RELISTED. But listing them takes a tenth of the time, at most: as tens of
        thousands of files are fingerprinted, they change all along."""
        age = time.monotonic() - self.at
        return age >= folder.RESTS * self.took and (age >= RELISTED or not self.same(copies))


def _as_of(copies: Copies) -> tuple[int, bool, int]:
    return copies.version, copies.comparing(), copies.acts


READY = 2.0  # s: how often it's seen to that they're ready (keep_ready)
RELISTED = 10.0  # s
_listed: WeakKeyDictionary[Copies, _Sets] = WeakKeyDictionary()
_listing: WeakKeyDictionary[Copies, asyncio.Task[_Sets]] = WeakKeyDictionary()  # (under way)


@router.get("/dupes/sets")
async def get_sets(request: Request, svc: Svc) -> Response:
    """Every file that has copies, in sets of them (``sets_of``): ``sets``, each the ``file`` to
    keep, the best of them, as ``GET /dupes`` has it (but when one in the downloads was
    ``saved``), and its ``copies``, the others, the best first: where each is (``path``, or
    ``job`` and ``idx``), its ``name`` and ``size`` (null while that isn't known), how alike it
    is to the file kept, 0 to 1 (``overall``: null while only their names are known to be), and
    its ``twin``, the first file of the set that's the same bytes, if one before it is (0: the
    file kept; 1: the first copy...): it's one too many, whatever else goes; and when the set was
    ``updated``: the last of its copies found. ``comparing``: whether there are files still to be
    compared. It answers at once, with the sets as they were last listed, and lists them again
    meanwhile if they may have changed (but what a window did shows at once). It's tagged
    (``ETag``): asked again with that tag, 304 while it's the same."""
    copies = svc.manager.copies
    copies.folder.walk_now()
    was = _listed.get(copies)
    while was is None or was.as_of[2] != copies.acts:  # (done as they were listed: once more)
        was = await asyncio.shield(_again(svc))
    if was.stale(copies):
        _again(svc)
    return was.answer.to(request)


async def keep_ready(svc: Services) -> None:
    """List the sets of copies as they change, whether or not a window asks for them: it has them
    at once as it opens, then. (As dl-ui starts, once those compared before are there, or all
    files have been found: asked for before that, they're listed as far as they're known.)"""
    copies = svc.manager.copies
    while True:
        await asyncio.sleep(READY)
        was = _listed.get(copies)
        ready = copies.recalled or copies.gathered
        if ready and (was is None or (not was.same(copies) and was.stale(copies))):
            try:
                await asyncio.shield(_again(svc))
            except Exception:  # (a bug: logged, and tried again)
                log.exception("couldn't list the duplicates")


def _again(svc: Services) -> asyncio.Task[_Sets]:
    """The sets of copies, being listed anew (each listing one at a time, whoever asks)."""
    copies = svc.manager.copies
    if (listing := _listing.get(copies)) is None or listing.done():
        listing = _listing[copies] = asyncio.create_task(_list(svc))
    return listing


async def _list(svc: Services) -> _Sets:
    copies = svc.manager.copies
    as_of, began = _as_of(copies), time.monotonic()
    sets = await _sets(svc)
    answer = await asyncio.to_thread(Tagged, {"sets": sets, "comparing": as_of[1]})
    now = time.monotonic()
    told = sets_count(svc)
    was = _listed[copies] = _Sets(answer, as_of, now, now - began, len(sets))
    if was.count != told:
        svc.bus.publish("sets", {"count": was.count})
    return was


def sets_count(svc: Services) -> int:
    """How many sets of copies there are, as they were last listed: the navbar's count (in the
    state that a page is sent first, then as it changes: "sets")."""
    was = _listed.get(svc.manager.copies)
    return was.count if was else 0


async def _sets(svc: Services) -> list[dict[str, Any]]:
    """The sets of copies, as ``GET /dupes/sets`` has them."""
    copies = svc.manager.copies
    sets = await copies.sets()
    files = await _Entries(svc).of_all(one.kept for one in sets)

    def listed(key: str) -> dict[str, Any]:
        if key.startswith("p:"):
            return {"path": key[2:], "name": PurePosixPath(key).name}
        _, job_id, idx = key.split(":")
        return {"job": job_id, "idx": int(idx), "name": copies.listed(key)[0]}

    return [
        {
            "file": file | _sides(copies.index.prints.get(one.kept)),
            "copies": [
                listed(extra.key)
                | {"size": extra.size, "overall": extra.overall, "twin": extra.twin}
                for extra in one.extras
            ],
            "updated": browse.stamp_at(at) if (at := copies.updated(one)) else None,
        }
        for one in sets
        if (file := files.get(one.kept)) is not None  # (else it went meanwhile)
    ]


async def _where(svc: Services, ref: Ref) -> tuple[str | None, str | None, int | None, str]:
    """Where a file is: its path, downloaded (else None), its job and number there (a job's), and
    its name."""
    if ref.path is not None:
        return "/".join(PurePosixPath(ref.path).parts), None, None, PurePosixPath(ref.path).name
    item = await svc.manager.store.get_item(ref.job, ref.idx)
    if item is None:
        raise UserError("This file isn't there anymore", 404)
    name = Path(item.name).name
    return (item.path if item.done and item.path else None), ref.job, ref.idx, name


@router.post("/dupes/trash")
async def trash_dupes(body: DupesIn, svc: Svc) -> dict[str, Any]:
    """A file's copies chosen (``copies``, the file itself among them, maybe) go: those downloaded
    to the trash, each an entry of its own there (``entries``: their ``id``s, to put them back),
    the others no longer chosen (``unchosen``: their ``job`` and ``idx``, to choose them again).
    ``failed``: those that couldn't (``name``, ``error``)."""
    return await _gone(svc, body.copies)


async def _gone(svc: Services, refs: Iterable[Ref]) -> dict[str, list[dict[str, Any]]]:
    """These files, gone, as ``POST /dupes/trash`` says."""
    entries: list[dict[str, Any]] = []
    unchosen: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    drop: dict[str, dict[int, str]] = {}
    went = []
    for ref in refs:
        try:
            path, job_id, idx, name = await _where(svc, ref)
            if path is not None:
                entries.append({"id": (await svc.trash.delete(path, whole=False))["id"]})
                went.append(f"p:{path}")
            elif job_id is not None and idx is not None:
                drop.setdefault(job_id, {})[idx] = name
        except UserError as exc:
            failed.append({"name": ref.path or f"{ref.job}:{ref.idx}", "error": str(exc)})
    for job_id, names in drop.items():
        try:
            dropped = await svc.manager.choosing.unchoose(job_id, list(names))
        except (UserError, JobError) as exc:
            failed += [{"name": name, "error": str(exc)} for name in names.values()]
            continue
        unchosen += [{"job": job_id, "idx": idx} for idx in dropped]
        went += [f"j:{job_id}:{idx}" for idx in dropped]
    if entries:
        svc.totals.changed()
    svc.manager.copies.went(went)
    return {"entries": entries, "unchosen": unchosen, "failed": failed}


async def _there(svc: Services, ref: Ref) -> tuple[str, bool] | None:
    """Which file it is, as compared, and whether it's downloaded; None if it isn't there: neither
    downloaded, nor to be (chosen, and not found to be gone)."""
    if (path := ref.path) is None:
        item = await svc.manager.store.get_item(ref.job, ref.idx)
        if item is None or item.gone or not (item.selected or item.done):
            return None
        if not (path := item.path if item.done else None):
            return key_of(ref.job, item), False
    parts = PurePosixPath(path).parts
    base = svc.settings.download_dir.resolve()
    real = await asyncio.to_thread(browse.resolve, base, "/".join(parts))
    if real is None or not await asyncio.to_thread(os.path.isfile, real):
        return None
    return "p:" + "/".join(parts), True


@router.post("/dupes/sets/trash")
async def trash_extras(body: SetsIn, svc: Svc) -> dict[str, Any]:
    """The extra files of sets of copies go, as ``POST /dupes/trash`` has them go, and it answers
    as that does. ``sets``: each a ``file`` that stays, and those of its ``copies`` that go. A
    file that stays in one of them never goes, whatever another says. And none goes that isn't
    left a copy: one that's downloaded, only while the file that stays is too; another, while
    that's to be, at least (else it's ``failed``)."""
    staying = [await _there(svc, one.file) for one in body.sets]
    stay = {found[0] for found in staying if found}
    going: dict[str, Ref] = {}  # (each once: a file may be in two sets)
    failed: dict[str, str] = {}  # (which, and why: unless it goes from another)
    for one, stays in zip(body.sets, staying, strict=True):
        for ref in one.copies:
            name = ref.path or f"{ref.job}:{ref.idx}"
            if (found := await _there(svc, ref)) is None:
                failed[name] = "This file isn't there anymore"
                continue
            key, here = found
            if key in stay:
                continue
            if stays is None:
                failed[name] = "The item that stays isn't there anymore"
            elif here and not stays[1]:
                failed[name] = "The item that stays isn't downloaded yet"
            else:
                going[key] = ref
    answer = await _gone(svc, going.values())
    went = {ref.path or f"{ref.job}:{ref.idx}" for ref in going.values()}
    answer["failed"] += [{"name": n, "error": why} for n, why in failed.items() if n not in went]
    return answer


async def _pairs(svc: Services, body: DupesIn) -> set[tuple[str, str]]:
    key = await _key(svc, body.file)
    others = [await _key(svc, ref) for ref in body.copies]
    return {(min(key, other), max(key, other)) for other in others if other != key}


@router.post("/dupes/ignore")
async def ignore_dupes(body: DupesIn, svc: Svc) -> dict[str, Any]:
    """A file's copies chosen aren't: no longer counted as its, nor it as theirs."""
    pairs = await _pairs(svc, body)
    await svc.manager.store.ignore(pairs)
    svc.manager.copies.ignore(pairs)
    return {"ignored": len(pairs)}


@router.post("/dupes/unignore")
async def unignore_dupes(body: DupesIn, svc: Svc) -> dict[str, Any]:
    """Said not to be a file's copies, they may be again (Ignore's Undo)."""
    pairs = await _pairs(svc, body)
    await svc.manager.store.unignore(pairs)
    svc.manager.copies.unignore(pairs)
    return {"unignored": len(pairs)}
