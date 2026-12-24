"""The queue's order: where each job is in it, and its sorts (its Sort menu): by status, by when
jobs were added or saved, by name, by size, by tool or by proxy profile, either way round, by what
their cards show."""

from __future__ import annotations

import contextlib
import json
import re
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from dlui.proxies import DIRECT, DIRECT_ID
from dlui.store import CANCELLED, COMPLETED, FAILED, PAUSED, QUEUED, RUNNING, Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

# Each sort, the way it's first done: downloading, the newest, the latest saved or the largest
# first ("desc"); by name, by tool or by profile, A to Z ("asc")
SORTS = {
    "status": "desc",
    "added": "desc",
    "saved": "desc",
    "name": "asc",
    "size": "desc",
    "tool": "asc",
    "profile": "asc",
}
# The sorts that group jobs (by tool, by profile): within each group, as another sort has them
GROUPS = ("tool", "profile")
STATUSES = (RUNNING, QUEUED, PAUSED, FAILED, CANCELLED, COMPLETED)  # downloading first
_DIGITS = re.compile(r"(\d+)")


def kept_sort(sort: Any) -> dict[str, Any]:
    """A sort of the queue's ({"by", "order"}, by tool or profile with its "then") as kept: its
    order the way it's first done where none is given; "finished" as "saved" (3.3's).
    ValueError for none (or one by tool or profile within a sort by either)."""
    if not isinstance(sort, dict):
        raise ValueError("no sort")
    by = "saved" if sort.get("by") == "finished" else sort.get("by")
    if by not in SORTS:
        raise ValueError(f"no sort by {by!r}")
    order = sort.get("order") if sort.get("order") in ("desc", "asc") else SORTS[by]
    kept: dict[str, Any] = {"by": by, "order": order}
    if by in GROUPS:
        within = kept_sort(sort.get("then") or {"by": "name"})
        if within["by"] in GROUPS:
            raise ValueError(f"a sort by {within['by']} within one by {by}")
        kept["then"] = within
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
    what its files take, once completed. None where its card says nothing of it. (As queue.js's
    statsHtml; ``one_file``: its tool's listing is its one file, of which its card says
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
    elif job.status == COMPLETED:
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
    profile_name: Callable[[Job], str] = lambda job: job.proxy_id,
) -> list[Job]:
    """``jobs`` in the order of ``sort`` ({"by": a SORTS key, "order": "desc" or "asc"}; by
    "tool" or "profile", its "then": the sort within each), those that tie as they were:

    - "status": downloading, waiting, paused, failed, cancelled, then completed ("asc": the
      other way round);
    - "added": by when they were added (links added at once tie: as they were); "saved": by
      when they finished (those that haven't: as if just now), the newest first;
    - "name": by title, A to Z; "size": as its card says (``shown_size``), the largest first;
      those with none last, either way;
    - "tool": by its tool's name (``tool_name``), A to Z, then by "then";
    - "profile": by its proxy profile's name (``profile_name``), A to Z, then by "then".
    """
    by, desc = sort["by"], sort["order"] == "desc"
    if by in GROUPS:
        within = sort_jobs(jobs, sort["then"], tool_name, one_file, profile_name)
        name = tool_name if by == "tool" else profile_name
        return sorted(within, key=lambda job: natural(name(job)), reverse=desc)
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
    """The queue's order: where each job is in it, top first, and the sort last chosen."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.registry = manager.registry
        self.bus = manager.bus
        self.positions: dict[str, int] = {}  # by job
        # The sort, as last chosen ({"by", "order"}, by tool with its "then"): None until one is
        # (its Sort menu marks it); kept across restarts
        self.sorted_by: dict[str, Any] | None = None

    async def start(self) -> None:
        self.positions = {job.id: job.position for job in await self.store.list_jobs()}
        with contextlib.suppress(ValueError, TypeError):  # (none chosen yet; or not one now)
            self.sorted_by = kept_sort(json.loads(await self.store.get_setting("sort") or "null"))

    def of(self, job: Job) -> int:
        """Where a job is now (a copy of it may be older)."""
        return self.positions.get(job.id, job.position)

    def put_on_top(self, jobs: list[Job]) -> None:
        """New jobs' places: on top, in the order given."""
        top = min(self.positions.values(), default=1)
        for n, job in enumerate(jobs):
            job.position = self.positions[job.id] = top - len(jobs) + n

    async def sort(
        self, by: str = "status", order: str | None = None, then: dict[str, Any] | None = None
    ) -> dict[str, int]:
        """Order the queue by ``by`` (a SORTS key; "finished": "saved", as it was called before
        3.4), ``order`` "desc" or "asc" (None: the way that one is first done), as
        ``sort_jobs`` does, those that tie as they were. By tool or by profile, within
        each by ``then`` ({"by", "order"}), else by the sort chosen before (as it was within each
        group, if that was by tool or profile too), else by name. It's the queue's sort now
        (``sorted_by``), which its Sort menu marks; nothing else moves a job: new ones go on
        top."""
        chosen = kept_sort({"by": by, "order": order})
        if chosen["by"] in GROUPS:
            was = self.sorted_by
            within = then or (was and (was["then"] if was["by"] in GROUPS else was))
            chosen["then"] = kept_sort(within or {"by": "name"})
        names = {
            DIRECT_ID: DIRECT["name"],
            **{p.id: p.name for p in await self.store.list_proxies()},
        }
        jobs = sort_jobs(
            await self.manager.list_jobs(),
            chosen,
            self._tool_name,
            self.manager.one_file,
            lambda job: names.get(job.proxy_id, job.proxy_id),  # (as its card's badge has it)
        )
        order_of = {job.id: n for n, job in enumerate(jobs, start=1)}
        await self.store.set_positions(order_of)
        self.positions.update(order_of)
        self.sorted_by = chosen
        await self.store.set_setting("sort", json.dumps(chosen))
        self.bus.publish("order", {"positions": order_of})
        self.manager.publish_queue()
        return order_of

    def _tool_name(self, job: Job) -> str:
        """A job's tool's name, as its card's badge shows it (its id, of a tool not here now)."""
        return tool.name if (tool := self.registry.find(job.tool)) else job.tool
