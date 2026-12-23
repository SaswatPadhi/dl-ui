"""The queue's sorts (its Sort menu): by status, by when jobs were added or saved, by name, by
size, by tool or by proxy profile, either way round, by what their cards show."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from typing import Any

from dlui.store import CANCELLED, COMPLETED, FAILED, PAUSED, QUEUED, RUNNING, Job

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
