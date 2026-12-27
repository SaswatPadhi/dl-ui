"""The queue's order: where each job is in it, and its sorts (the Sort menu of each profile's tab):
by status, by when jobs were added or saved, by name, by size or by tool, either way round, by what
their cards show."""

from __future__ import annotations

import contextlib
import json
import re
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from dlui.store import CANCELLED, COMPLETED, FAILED, PAUSED, QUEUED, RUNNING, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

# Each sort, the way it's first done: downloading, the newest, the latest saved or the largest
# first ("desc"); by name or by tool, A to Z ("asc")
SORTS = {
    "status": "desc",
    "added": "desc",
    "saved": "desc",
    "name": "asc",
    "size": "desc",
    "tool": "asc",
}
STATUSES = (RUNNING, QUEUED, PAUSED, FAILED, CANCELLED, COMPLETED)  # downloading first
_DIGITS = re.compile(r"(\d+)")


def kept_sort(sort: Any) -> dict[str, Any]:
    """A sort of the queue's ({"by", "order"}, by tool with its "then": the sort within each) as
    kept: its order the way it's first done where none is given; "finished" as "saved" (3.3's),
    and by "profile" (3.8's), as within each. ValueError for none (or by tool within by tool)."""
    if not isinstance(sort, dict):
        raise ValueError("no sort")
    if sort.get("by") == "profile":
        sort = sort.get("then") or {"by": "name"}
    by = "saved" if sort.get("by") == "finished" else sort.get("by")
    if by not in SORTS:
        raise ValueError(f"no sort by {by!r}")
    order = sort.get("order") if sort.get("order") in ("desc", "asc") else SORTS[by]
    kept: dict[str, Any] = {"by": by, "order": order}
    if by == "tool":
        kept["then"] = kept_sort(sort.get("then") or {"by": "name"})
        if kept["then"]["by"] == "tool":
            raise ValueError("a sort by tool within one by tool")
    return kept


def natural(text: str) -> tuple[list[tuple[Any, ...]], str]:
    """A name's sort key: by its letters, whatever their case or accents, and its numbers by
    value ("Part 2" before "Part 10", however long); ties as written."""
    bare = unicodedata.normalize("NFKD", text)
    bare = "".join(c for c in bare if not unicodedata.combining(c)).casefold().strip()
    parts: list[tuple[Any, ...]] = []
    for i, part in enumerate(_DIGITS.split(bare)):
        if i % 2:  # a number: by how many digits it has, then by them (in any script)
            value = "".join(str(unicodedata.decimal(c)) for c in part).lstrip("0")
            parts.append((True, len(value), value))
        else:
            parts.append((False, part))
    return parts, text


def shown_size(job: Job, one_file: bool) -> int | None:
    """How big a job is, as its card says: what it's to download all told (a completed one's
    that lacks some files: all of them), or at least what it has where that's all that's known;
    what its files take, once its run ended well. None where its card says nothing of it. (As
    queue.js's numbers; ``one_file``: its tool's listing is its one file, of which its card says
    nothing.)"""
    s = job.stats or {}
    listing = job.listing or {}
    waiting = job.status in (QUEUED, PAUSED)
    listed = listing.get("state") == "ready" or (waiting and listing.get("state") == "listing")
    shown = listing if listed and not one_file else None
    if job.status == RUNNING:
        done = s.get("bytes_done")
        total = s.get("bytes_total") or (shown or {}).get("size")
    elif shown is not None:
        has = (shown.get("total") or 0) - (shown.get("gone") or 0)
        short = (
            job.status == COMPLETED
            and shown.get("state") != "listing"
            and (shown.get("selected") or 0) > 0
            and (shown.get("done") or 0) < has
            and shown.get("size_all") is not None
        )
        done, total = shown.get("done_size"), shown.get("size_all" if short else "size")
    elif job.ended_well:
        done, total = None, s.get("saved")  # (what its files take, over all of its runs)
        if total is None and job.file_count <= 1:  # (done before dl-ui kept that: its last run's)
            total = s.get("bytes_total") or s.get("bytes_done")
    else:
        return None
    return total or done or None


def sort_jobs(
    jobs: list[Job],
    sort: dict[str, Any],
    tool_name: Callable[[Job], str],
    one_file: Callable[[Job], bool],
) -> list[Job]:
    """``jobs`` in the order of ``sort`` ({"by": a SORTS key, "order": "desc" or "asc"}; by
    "tool", its "then": the sort within each), those that tie as they were:

    - "status": downloading, waiting, paused, failed, cancelled, then completed ("asc": the
      other way round);
    - "added": by when they were added (links added at once tie: as they were); "saved": by
      when they finished (those that haven't: as if just now), the newest first;
    - "name": by title, A to Z; "size": as its card says (``shown_size``), the largest first;
      those with none last, either way;
    - "tool": by its tool's name (``tool_name``), A to Z, then by "then".
    """
    by, desc = sort["by"], sort["order"] == "desc"
    if by == "tool":
        within = sort_jobs(jobs, sort["then"], tool_name, one_file)
        return sorted(within, key=lambda job: natural(tool_name(job)), reverse=desc)
    if by == "status":
        return sorted(jobs, key=lambda job: STATUSES.index(job.status), reverse=not desc)
    if by == "added":
        return sorted(jobs, key=lambda job: job.added_at, reverse=desc)
    if by == "saved":
        return sorted(
            jobs, key=lambda job: (not job.finished_at, job.finished_at or ""), reverse=desc
        )
    if by == "name":
        keys = {job.id: natural(job.title) for job in jobs if job.title and job.title.strip()}
    else:
        keys = {job.id: size for job in jobs if (size := shown_size(job, one_file(job)))}
    known = sorted(
        (job for job in jobs if job.id in keys), key=lambda job: keys[job.id], reverse=desc
    )
    return known + [job for job in jobs if job.id not in keys]  # (as they were)


class Order:
    """The queue's order: where each job is in it, top first, and the sorts last chosen."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.registry = manager.registry
        self.bus = manager.bus
        self.positions: dict[str, int] = {}  # by job
        # The sorts, as last chosen ({"by", "order"}, by tool with its "then"), which the Sort
        # menus mark: every profile's (None until one is), and by profile, those sorted by
        # themselves since; kept across restarts
        self.sorted_by: dict[str, Any] | None = None
        self.sorts: dict[str, dict[str, Any]] = {}

    async def start(self) -> None:
        self.positions = {job.id: job.position for job in await self.store.list_jobs()}
        with contextlib.suppress(ValueError, TypeError):  # (none chosen yet; or not one now)
            self.sorted_by = kept_sort(json.loads(await self.store.get_setting("sort") or "null"))
        with contextlib.suppress(ValueError, TypeError):
            own = json.loads(await self.store.get_setting("sorts") or "{}")
            self.sorts = {profile_id: kept_sort(sort) for profile_id, sort in own.items()}

    def of(self, job: Job) -> int:
        """Where a job is now (a copy of it may be older)."""
        return self.positions.get(job.id, job.position)

    def put_on_top(self, jobs: list[Job]) -> None:
        """New jobs' places: on top, in the order given."""
        top = min(self.positions.values(), default=1)
        for n, job in enumerate(jobs):
            job.position = self.positions[job.id] = top - len(jobs) + n

    async def sort(
        self,
        by: str = "status",
        order: str | None = None,
        then: dict[str, Any] | None = None,
        profile_id: str | None = None,
    ) -> tuple[dict[str, int], dict[str, Any]]:
        """Order a profile's jobs (None: every job) by ``by`` (a SORTS key; "finished": "saved",
        as it was called before 3.4), ``order`` "desc" or "asc" (None: the way that one is first
        done), as ``sort_jobs`` does, those that tie as they were, the other profiles' where they
        are. By tool, within each by ``then`` ({"by", "order"}), else by the sort chosen before
        (as it was within each, if that was by tool too), else by name. It's the profile's sort
        now (every one's), which its Sort menu marks; nothing else moves a job: new ones go on
        top. Where each job is, and the sort."""
        chosen = kept_sort({"by": by, "order": order})
        if chosen["by"] == "tool":
            was = self.sorts.get(profile_id or "", self.sorted_by)
            within = then or (was and was.get("then", was))
            chosen["then"] = kept_sort(within or {"by": "name"})
        jobs = await self.manager.list_jobs()
        theirs = [job for job in jobs if profile_id in (None, job.proxy_id)]
        ordered = iter(sort_jobs(theirs, chosen, self._tool_name, self.manager.one_file))
        jobs = [next(ordered) if profile_id in (None, job.proxy_id) else job for job in jobs]
        order_of = {job.id: n for n, job in enumerate(jobs, start=1)}
        await self.store.set_positions(order_of)
        self.positions.update(order_of)
        if profile_id is None:
            self.sorted_by, self.sorts = chosen, {}
        else:  # (kept for those that have jobs)
            there = {job.proxy_id for job in jobs}
            sorts = self.sorts | {profile_id: chosen}
            self.sorts = {each: sort for each, sort in sorts.items() if each in there}
        await self.store.set_setting("sort", json.dumps(self.sorted_by))
        await self.store.set_setting("sorts", json.dumps(self.sorts))
        self.bus.publish("order", {"positions": order_of})
        self.manager.publish_queue()
        return order_of, chosen

    def _tool_name(self, job: Job) -> str:
        """A job's tool's name, as its card's badge shows it (its id, of a tool not here now)."""
        return tool.name if (tool := self.registry.find(job.tool)) else job.tool
