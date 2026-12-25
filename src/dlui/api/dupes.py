"""A file's copies (``queue.copies``): of a job's file, or of one in the downloads, each as its own
window lists it, with how alike it is to the file; and those chosen, gone (to the trash, or no
longer chosen) or said not to be copies."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, model_validator

from dlui.alike import THRESHOLDS
from dlui.api.common import MOST_AT_ONCE, Route, Svc, names_tag
from dlui.api.items import Index, Seen, seen_of, shown_item
from dlui.disk import browse
from dlui.errors import JobError, UserError
from dlui.queue.copies import key_of
from dlui.services import Services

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
        item = await self.svc.manager.store.get_item(job_id, idx)
        if item is None:
            return None
        if job_id not in self.seen:
            try:
                self.seen[job_id] = await seen_of(self.svc, job_id)
            except JobError:  # (removed meanwhile)
                return None
        return shown_item(job_id, item, self.seen[job_id], self.svc) | {"job": job_id}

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
    (its own: not a thumbnail's, its site's picture of it), and each copy with how alike it is
    to the file, 0 to 1: ``visual`` (what they look like),
    ``named`` and ``overall`` (null while what one looks like isn't known yet), ``exact`` (the
    same bytes). ``comparing``: whether what some look like is on its way (their pictures,
    fetched first while the window asks: ``Copies.want``); ``thresholds``, over which they're
    alike. 404 for a file that's not compared (but a picture or a video, chosen or downloaded).
    It's tagged (``ETag``): asked again with that tag, 304 while it's the same."""
    try:
        ref = Ref(job=job, idx=idx, path=path)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    key = await _key(svc, ref)
    copies = svc.manager.copies
    if (own := copies.index.prints.get(key)) is None:
        raise HTTPException(404, "Not a picture or a video compared")
    entries = _Entries(svc)
    file = await (entries.of_path(ref.path) if ref.path is not None else entries.of_job(job, idx))
    if file is None:
        raise HTTPException(404, "No such file")
    alike = copies.copies_of(key)
    found = []
    for other, likeness in alike.items():
        if (entry := await entries.of(other)) is None:
            continue
        p = copies.index.prints.get(other)
        found.append(
            entry
            | {
                "width": p.width if p and p.own else None,
                "height": p.height if p and p.own else None,
            }
            | {"exact": likeness.exact, "visual": likeness.visual, "named": likeness.named}
            | {"overall": likeness.overall}
        )
    lacking = [k for k in (key, *alike) if (p := copies.index.prints.get(k)) and not p.seen()]
    answer = {
        "file": file
        | {"width": own.width if own.own else None, "height": own.height if own.own else None},
        "copies": found,
        "comparing": copies.want(lacking),  # (what they look like on its way, first)
        "thresholds": THRESHOLDS,
    }
    body = json.dumps(answer, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    tag = f'"{hashlib.blake2b(body, digest_size=12).hexdigest()}"'
    headers = {"ETag": tag, "Cache-Control": "no-store"}  # (the window asks every second)
    if names_tag(request.headers.get("if-none-match"), tag):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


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
    entries: list[dict[str, Any]] = []
    unchosen: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    drop: dict[str, dict[int, str]] = {}
    for ref in body.copies:
        try:
            path, job_id, idx, name = await _where(svc, ref)
            if path is not None:
                entries.append({"id": (await svc.trash.delete(path, whole=False))["id"]})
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
    if entries:
        svc.totals.changed()
    return {"entries": entries, "unchosen": unchosen, "failed": failed}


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
