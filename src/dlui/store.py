"""Data access for jobs, proxy profiles and settings."""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

import aiosqlite

from dlui.db import Database
from dlui.downloaders import Item
from dlui.proxies import DIRECT_ID, RESERVED_IDS, ProxyProfile, slugify

QUEUED, RUNNING, PAUSED = "queued", "running", "paused"
COMPLETED, FAILED, CANCELLED = "completed", "failed", "cancelled"
FINISHED = (COMPLETED, FAILED, CANCELLED)
# In the stats of a job that waits for files of it that failed to be tried again (its run ended well
# but for them): it runs next for those alone
RETRY_FILES = "retry_files"
# In a paused job's stats: its listed files asked for now (Download now), by index: it runs for
# those alone, ahead of the jobs waiting, and is paused again once they're done (or failed)
GRAB = "grab"
# Such a job resumed as it waits for them: those first as it runs (still ahead of the jobs
# waiting), then the others
FIRST = "first"
# A run's stat: until when its site said to wait (MEGA's transfer quota, used up): the job, or its
# files that failed, are tried again then, not after the usual delays, and as often as it comes (the
# run isn't a failed try)
WAIT_UNTIL = "wait_until"
# In the stats of a job that waits for its profile's MEGA quota: tried all the same (Retry now)
TRY_NOW = "try_now"
_JSON_FIELDS = ("options", "stats", "files", "listing", "fallback")
# Set by themselves too (set_listing, set_options, set_fallback): a copy of a job saves them only
# if it changed them since it was read (see save_job)
_SET_ALONE = ("listing", "options", "fallback")
_PROXY_COLUMNS = "id, name, url, color, icon"
_ITEM_COLUMNS = (
    "idx, key, name, size, duration, date, url, thumb, data, selected, done, gone, failed, new, via"
    ", width, height, ext"
)
_SELECT_ITEMS = f"SELECT {_ITEM_COLUMNS}, path, deleted FROM items"
# A list given as JSON, one variable, however long (one each would be SQLite's limit: 32,766)
_EACH = "(SELECT value FROM json_each(?))"
MANY = 1000  # items: more are made of their rows in a thread (20,000 take 0.1 s)


MAX_REFRESH_HOURS = 24 * 365  # a job's files listed again a year apart, at most


def now(later: float = 0) -> str:
    """The time (``later`` seconds from now) as a sortable ISO 8601 string."""
    return (datetime.now(UTC) + timedelta(seconds=later)).isoformat(timespec="seconds")


def arrived() -> str:
    """When a job came in line, to the microsecond: waiting jobs start in the order they came, and
    their cards say where they are in it, from these alone (to the second, jobs added one by one
    within a second came at once: the server took them in the order they came, the cards newest
    first, as they're shown). Sorts with ``now()``'s, after its second's."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def new_job_id() -> str:
    return secrets.token_hex(5)


@dataclass
class Job:
    id: str
    url: str
    requested_tool: str
    tool: str
    options: dict[str, Any] = field(default_factory=dict)
    proxy_id: str = DIRECT_ID
    cookies: str | None = None
    status: str = QUEUED
    title: str | None = None  # the video's, playlist's, gallery's or file's
    site: str | None = None  # where the link points, as people call it: "YouTube"
    progress: float | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    file_count: int = 0
    error: str | None = None
    exit_code: int | None = None
    attempts: int = 0  # runs since the job was queued by hand
    retry_at: str | None = None  # when it's tried again: after a failure, or its failed files
    # The job's files, listed so that some can be skipped: {"state": "listing" |
    # "ready" | "error", "error", "total", "selected", "done", "size", "done_size",
    # "unsized", "size_all", ...} (see Store.item_counts), or None. (A copy read from the
    # database also has ``as_read``, not a field: its fields set alone, as they were read, or as
    # it last saved them: see Store.save_job.)
    listing: dict[str, Any] | None = None
    created_at: str = field(default_factory=arrived)  # when it came in line
    started_at: str | None = None
    finished_at: str | None = None
    position: int = 0  # in the queue, top first; sorting.Order keeps it (never save_job)
    # Its files listed again every so many hours, for new ones; 0: never (set_refresh; never
    # save_job, as a running job's saves would undo it)
    refresh_hours: float = 0
    hidden: bool = False  # from the queue, until it's shown again (set_hidden; never save_job)
    # When it was added (a retry doesn't change it): created_at's; of links added at once, the
    # first's (by when added, they tie: they stay in the order given)
    added_at: str | None = None
    # The tool Auto would pick next, if there's one: {"tool", "options"}, and what comes after it
    # ("next": Registry.fallback). It takes the job over if the link isn't for the one picked after
    # all, or that finds nothing there (queue.hunches); None: none.
    fallback: dict[str, Any] | None = None
    ids: bool = True  # its link's ID in the names of its files (RunContext.ids): not before 4.0

    def __post_init__(self) -> None:
        if self.added_at is None:
            self.added_at = self.created_at

    @property
    def ended_well(self) -> bool:
        """Whether its last run went through all of its files, though some failed, or its site no
        longer has them, or its tool couldn't get at some of its link: completed, failed for those
        alone (no error of its own), or waiting to try them again."""
        if self.status == QUEUED:
            return RETRY_FILES in self.stats
        return self.status == COMPLETED or (self.status == FAILED and self.error is None)

    @classmethod
    def from_row(cls, row: Any) -> Job:
        data = dict(row)
        data.pop("agent", None)  # (a browser to look like, chosen: till 3.9)
        read = {key: data[key] for key in _SET_ALONE}  # (as read: see save_job)
        for key in _JSON_FIELDS:
            data[key] = json.loads(data[key])
        data |= {key: bool(data[key]) for key in ("hidden", "ids")}
        job = cls(**data)
        job.as_read = read  # ty: ignore[missing-attribute]
        return job

    def to_api(self, download_dir: Path, max_files: int | None = 20) -> dict[str, Any]:
        data = asdict(self)
        data["proxy"] = data.pop("proxy_id")
        del data["fallback"], data["ids"]  # (dl-ui's own)
        data["files"] = [_relative(p, download_dir) for p in self.files[:max_files]]
        return data


def _relative(path: str, root: Path) -> str:
    rel = os.path.relpath(path, root)
    return path if rel.startswith("..") else rel


def _encode(job: Job) -> dict[str, Any]:
    return {k: json.dumps(v) if k in _JSON_FIELDS else v for k, v in asdict(job).items()}


def _items_of(rows: Iterable[aiosqlite.Row]) -> list[Item]:
    return [
        Item(
            **{
                **row,
                "data": json.loads(row["data"]) if row["data"] else None,
                "selected": bool(row["selected"]),
                "done": bool(row["done"]),
                "new": bool(row["new"]),
                # (an aiosqlite row: ``in`` looks through its values)
                **({"deleted": bool(row["deleted"])} if "deleted" in row.keys() else {}),  # noqa: SIM118
            }
        )
        for row in rows
    ]


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _writes(
    method: Callable[Concatenate[Store, str, _P], Awaitable[_R]],
) -> Callable[Concatenate[Store, str, _P], Coroutine[Any, Any, _R]]:
    """A method that writes a job's files, the job's id first: those who listen are told as
    they're written (``Store.listen``)."""

    @functools.wraps(method)
    async def writing(store: Store, job_id: str, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return await method(store, job_id, *args, **kwargs)
        finally:
            store._wrote([job_id])

    return writing


class Store:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._told: list[Callable[[str], None]] = []  # of each job whose files are written

    def listen(self, told: Callable[[str], None]) -> None:
        """Have ``told`` told of each job whose files are written from now on: as their copies are
        found by what they are, say (``queue.dupes``)."""
        self._told.append(told)

    def unlisten(self, told: Callable[[str], None]) -> None:
        """``told`` told no more."""
        self._told = [other for other in self._told if other != told]

    # --- jobs -------------------------------------------------------------

    async def add_job(self, job: Job) -> None:
        data = _encode(job)
        marks = ", ".join(f":{k}" for k in data)
        await self.db.execute(f"INSERT INTO jobs ({', '.join(data)}) VALUES ({marks})", data)

    async def save_job(self, job: Job) -> None:
        """Save a job: its listing, options and next tool (Auto's) only if this copy changed
        them since it was read (a copy read as its listing went, and saved once that ended,
        paused say, would undo it; or options set meanwhile)."""
        data = _encode(job)
        read = getattr(job, "as_read", {})
        kept = {"id", "position", "refresh_hours", "hidden"}
        # (as values: SQLite's json_patch writes them without spaces, json.dumps with)
        kept |= {k for k in _SET_ALONE if k in read and json.loads(read[k]) == getattr(job, k)}
        sets = ", ".join(
            "title = coalesce(:title, title)" if k == "title" else f"{k} = :{k}"
            for k in data
            if k not in kept
        )
        row = await self.db.fetchone(f"UPDATE jobs SET {sets} WHERE id = :id RETURNING title", data)
        # (saved, or as they were)
        job.as_read = {key: data[key] for key in _SET_ALONE}  # ty: ignore[missing-attribute]
        if row and job.title is None and row["title"]:
            job.title = row["title"]

    async def take_over(
        self,
        job: Job,
        tool: str,
        options: dict[str, Any],
        fallback: dict[str, Any] | None,
        title: str | None,
        was: str | None,
    ) -> bool:
        """Another tool takes a job's link over: its ``options``, Auto's next pick (``fallback``),
        its ``title`` (none: none) and its listing starting over, saved alone (not ``job``'s
        other fields: a copy read as it waited is older than the job, once claimed), where it
        still has tool ``was`` (if given: none took it over meanwhile); and ``job`` gets them.
        Whether it did."""
        took = replace(
            job, tool=tool, options=options, fallback=fallback, title=title, listing=None
        )
        data = _encode(took)
        params = {k: data[k] for k in ("id", "tool", "options", "fallback", "title", "listing")}
        guard = ""
        if was is not None:
            guard, params["was"] = " AND tool = :was", was
        row = await self.db.fetchone(
            "UPDATE jobs SET tool = :tool, options = :options, fallback = :fallback,"
            f" title = :title, listing = :listing WHERE id = :id{guard} RETURNING id",
            params,
        )
        if row is None:
            return False
        job.tool, job.options, job.fallback = tool, options, fallback
        job.title, job.listing = title, None
        # (as saved: see save_job)
        job.as_read = {key: data[key] for key in _SET_ALONE}  # ty: ignore[missing-attribute]
        return True

    async def set_title(self, job_id: str, title: str | None) -> None:
        await self.db.execute("UPDATE jobs SET title = ? WHERE id = ?", (title, job_id))

    async def set_fallback(self, job_id: str, fallback: dict[str, Any] | None) -> None:
        await self.db.execute(
            "UPDATE jobs SET fallback = ? WHERE id = ?", (json.dumps(fallback), job_id)
        )

    async def set_refresh(self, job_id: str, hours: float) -> None:
        await self.db.execute("UPDATE jobs SET refresh_hours = ? WHERE id = ?", (hours, job_id))

    async def set_hidden(self, job_id: str, hidden: bool) -> None:
        await self.db.execute("UPDATE jobs SET hidden = ? WHERE id = ?", (hidden, job_id))

    async def set_site(self, job_id: str, site: str) -> None:
        await self.db.execute("UPDATE jobs SET site = ? WHERE id = ?", (site, job_id))

    async def set_options(self, job_id: str, options: dict[str, Any]) -> None:
        await self.db.execute(
            "UPDATE jobs SET options = ? WHERE id = ?", (json.dumps(options), job_id)
        )

    async def get_job(self, job_id: str) -> Job | None:
        row = await self.db.fetchone("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return Job.from_row(row) if row else None

    async def titled(self, text: str) -> list[str]:
        """The jobs whose titles have ``text`` in them, whatever its case: as shown, their
        links (but the scheme and www.) until they have one."""
        rows = await self.db.fetchall("SELECT id, title, url FROM jobs")
        text = text.casefold()
        bare = re.compile(r"^https?://(www\.)?", re.I)
        return [r["id"] for r in rows if text in (r["title"] or bare.sub("", r["url"])).casefold()]

    async def list_jobs(self) -> list[Job]:
        """In the queue's order, top first."""
        rows = await self.db.fetchall("SELECT * FROM jobs ORDER BY position, created_at DESC")
        return [Job.from_row(r) for r in rows]

    async def job_heads(self) -> list[tuple[str, str, str, str | None, str | None]]:
        """Each job's id, status, proxy profile, when it's to be tried again and its site, in the
        queue's order, top first: all the running tasks need of each (every job, loaded whole with
        the paths it keeps, took long, as their window asks every second)."""
        rows = await self.db.fetchall(
            "SELECT id, status, proxy_id, retry_at, site FROM jobs"
            " ORDER BY position, created_at DESC"
        )
        return [(r["id"], r["status"], r["proxy_id"], r["retry_at"], r["site"]) for r in rows]

    async def newest(self) -> list[tuple[str, str, str, str | None]]:
        """Each job's id, status, proxy profile and site, the last added first."""
        rows = await self.db.fetchall(
            "SELECT id, status, proxy_id, site FROM jobs ORDER BY created_at DESC"
        )
        return [(r["id"], r["status"], r["proxy_id"], r["site"]) for r in rows]

    async def unfinished_links(self) -> dict[str, str]:
        """The link of each job that isn't finished, by its id."""
        rows = await self.db.fetchall(
            "SELECT id, url FROM jobs WHERE status NOT IN ('completed', 'failed', 'cancelled')"
        )
        return {r["id"]: r["url"] for r in rows}

    async def job_stamps(self) -> dict[str, tuple[Any, ...]]:
        """What tells whether each job's downloaded files are where they were: its state, and how
        many of its files are downloaded, of how many (every job loaded whole took long, for each
        of the thousands of files deleted at once)."""
        rows = await self.db.fetchall(
            "SELECT id, status, finished_at, listing ->> 'state', listing ->> 'done',"
            " listing ->> 'total', json_array_length(files) FROM jobs"
        )
        return {row[0]: tuple(row)[1:] for row in rows}

    async def tools_of(self, job_ids: Collection[str]) -> dict[str, str]:
        """With which tool each of these jobs downloads, once one's chosen; in the queue's order,
        top first."""
        rows = await self.db.fetchall(
            f"SELECT id, tool FROM jobs WHERE id IN {_EACH} AND tool IS NOT NULL"
            " ORDER BY position, created_at DESC",
            (json.dumps(list(job_ids)),),
        )
        return {r["id"]: r["tool"] for r in rows}

    async def set_positions(self, positions: dict[str, int]) -> None:
        await self.db.executemany(
            "UPDATE jobs SET position = ? WHERE id = ?", [(n, i) for i, n in positions.items()]
        )

    async def claim_next(
        self,
        full: Collection[str] = (),
        held: tuple[Collection[str], Collection[str]] = ((), ()),
        running: Collection[str] = (),
        solved: tuple[Collection[str], Collection[str]] = ((), ()),
    ) -> Job | None:
        """Atomically mark the next due queued job as running and return it, skipping the jobs
        of the proxy profiles that are ``full``, and those of ``held``'s tools on its profiles
        (MEGA's, on those whose transfer quota is used up; but one tried all the same:
        ``TRY_NOW``), and those whose runs aren't over (``running``: a run saves how it ended
        just before, and a copy of a job saved as it waited may say it waits still); and of
        ``solved``'s tools (file hosts'), all but its jobs
        (the user is needed for the others: ``claim``); one for files asked for now first
        (``grab``, or ``first``: resumed as it waited for them)."""
        tools, profiles = held
        each = [json.dumps(list(some)) for some in solved]
        row = await self.db.fetchone(
            f"""
            UPDATE jobs
               SET status = 'running', started_at = ?, attempts = attempts + 1,
                   retry_at = NULL, error = NULL, exit_code = NULL, finished_at = NULL
             WHERE id = (SELECT id FROM jobs
                          WHERE status = 'queued' AND (retry_at IS NULL OR retry_at <= ?)
                            AND id NOT IN ({", ".join("?" * len(running))})
                            AND proxy_id NOT IN ({", ".join("?" * len(full))})
                            AND NOT (tool IN ({", ".join("?" * len(tools))})
                                     AND proxy_id IN ({", ".join("?" * len(profiles))})
                                     AND json_extract(stats, '$.{TRY_NOW}') IS NULL)
                            AND (tool NOT IN {_EACH} OR id IN {_EACH})
                          ORDER BY json_extract(stats, '$.grab') IS NULL
                                   AND json_extract(stats, '$.first') IS NULL, created_at, rowid
                          LIMIT 1)
            RETURNING *
            """,
            (stamp := now(), stamp, *running, *full, *tools, *profiles, *each),
        )
        return Job.from_row(row) if row else None

    async def claim(self, job_id: str) -> Job | None:
        """Atomically mark this queued job as running and return it, whatever its place in line;
        None if it isn't queued (any more)."""
        row = await self.db.fetchone(
            "UPDATE jobs SET status = 'running', started_at = ?, attempts = attempts + 1,"
            " retry_at = NULL, error = NULL, exit_code = NULL, finished_at = NULL"
            " WHERE id = ? AND status = 'queued' RETURNING *",
            (now(), job_id),
        )
        return Job.from_row(row) if row else None

    async def unfinished_of(self, tools: Collection[str]) -> list[Job]:
        """The jobs of ``tools`` that wait or run, first in line first."""
        rows = await self.db.fetchall(
            f"SELECT * FROM jobs WHERE tool IN {_EACH} AND status IN ('queued', 'running')"
            " ORDER BY created_at, rowid",
            (json.dumps(list(tools)),),
        )
        return [Job.from_row(row) for row in rows]

    async def finish_waiting(self, job_id: str) -> Job | None:
        """Mark a job that waits or is paused, and never ran, finished: its files listed, nothing
        of its link left out, and all of those chosen downloaded (but unavailable ones: failed for
        those), any chosen. Atomically, so not one claimed meanwhile. Its stats as a run's end has
        them (``saved``; nothing asked for now). The job as it is then, or None if it isn't so."""
        row = await self.db.fetchone(
            """
            UPDATE jobs
               SET status = CASE WHEN EXISTS (SELECT 1 FROM items WHERE job_id = jobs.id
                                                 AND selected AND NOT done AND gone IS NOT NULL)
                                 THEN 'failed' ELSE 'completed' END,
                   progress = 100, retry_at = NULL, error = NULL,
                   finished_at = ?,
                   stats = json_remove(json_set(stats, '$.saved',
                                                coalesce(json_extract(listing, '$.done_size'), 0)),
                                       '$.grab', '$.first')
             WHERE id = ? AND status IN ('queued', 'paused') AND attempts = 0
               AND json_extract(listing, '$.state') = 'ready'
               AND json_extract(listing, '$.left_out') IS NULL
               AND EXISTS (SELECT 1 FROM items WHERE job_id = jobs.id AND selected AND gone IS NULL)
               AND NOT EXISTS (SELECT 1 FROM items WHERE job_id = jobs.id
                                  AND selected AND NOT done AND gone IS NULL)
            RETURNING *
            """,
            (now(), job_id),
        )
        return Job.from_row(row) if row else None

    async def next_retry(
        self,
        full: Collection[str] = (),
        held: tuple[Collection[str], Collection[str]] = ((), ()),
        solved: tuple[Collection[str], Collection[str]] = ((), ()),
    ) -> str | None:
        """When the next job waiting to be retried is due (but those of ``full`` profiles, those
        ``held``, and those not ``solved``, as claim_next has them)."""
        tools, profiles = held
        each = [json.dumps(list(some)) for some in solved]
        row = await self.db.fetchone(
            "SELECT MIN(retry_at) FROM jobs WHERE status = 'queued'"
            f" AND proxy_id NOT IN ({', '.join('?' * len(full))})"
            f" AND NOT (tool IN ({', '.join('?' * len(tools))})"
            f" AND proxy_id IN ({', '.join('?' * len(profiles))}))"
            f" AND (tool NOT IN {_EACH} OR id IN {_EACH})",
            (*full, *tools, *profiles, *each),
        )
        return row[0] if row else None

    async def release(self, job_ids: Collection[str]) -> None:
        """Jobs waiting to be retried, due now."""
        await self.db.execute(
            f"UPDATE jobs SET retry_at = ? WHERE retry_at IS NOT NULL AND id IN {_EACH}",
            (now(), json.dumps(list(job_ids))),
        )

    async def requeue_interrupted(self) -> int:
        """Jobs left 'running' by a crash or restart go back in the queue: an interrupted
        run isn't a failed try (one of its automatic retries)."""
        return await self.db.execute(
            "UPDATE jobs SET status = 'queued', attempts = MAX(attempts - 1, 0)"
            " WHERE status = 'running'"
        )

    async def delete_job(self, job_id: str) -> bool:
        return await self.db.execute("DELETE FROM jobs WHERE id = ?", (job_id,)) > 0

    async def delete_finished(self, ids: Collection[str]) -> list[str]:
        """Remove those of these jobs that are completed or cancelled (still: a retried one stays),
        but hidden ones (kept, out of sight)."""
        rows = await self.db.fetchall(
            "DELETE FROM jobs WHERE status IN ('completed', 'cancelled') AND NOT hidden"
            " AND id IN (SELECT value FROM json_each(?)) RETURNING id",
            (json.dumps(list(ids)),),
        )
        return [r[0] for r in rows]

    async def undone_keys(self, tool: str, keys: list[str]) -> set[str]:
        """Of ``keys``, those of files that a job of ``tool`` has listed and not downloaded."""
        rows = await self.db.fetchall(
            "SELECT DISTINCT items.key FROM items JOIN jobs ON jobs.id = items.job_id"
            " WHERE jobs.tool = ? AND NOT items.done"
            " AND items.key IN (SELECT value FROM json_each(?))",
            (tool, json.dumps(keys)),
        )
        return {row[0] for row in rows}

    async def wanted_before(self, job_id: str, keys: Collection[str]) -> list[tuple[str, str]]:
        """Return which files of ``keys`` a job of the same tool that was added earlier is to
        download too, each with that job's link. Completed and cancelled jobs do not count."""
        rows = await self.db.fetchall(
            "SELECT DISTINCT items.key, other.url FROM jobs AS job"
            " JOIN jobs AS other ON other.tool = job.tool AND other.rowid < job.rowid"
            " AND other.status NOT IN ('completed', 'cancelled')"
            " JOIN items ON items.job_id = other.id AND items.selected AND NOT items.done"
            f" AND items.gone IS NULL AND items.key IN {_EACH} WHERE job.id = ?",
            (json.dumps(list(keys)), job_id),
        )
        return [(row["key"], row["url"]) for row in rows]

    async def jobs_using_proxy(self, proxy_id: str) -> int:
        """How many unfinished jobs go through a profile."""
        row = await self.db.fetchone(
            "SELECT COUNT(*) FROM jobs WHERE proxy_id = ?"
            " AND status IN ('queued', 'running', 'paused')",
            (proxy_id,),
        )
        return row[0]

    # --- listed items -------------------------------------------------------

    async def set_listing(self, job_id: str, listing: dict[str, Any] | None) -> None:
        await self.db.execute(
            "UPDATE jobs SET listing = ? WHERE id = ?", (json.dumps(listing), job_id)
        )

    @_writes
    async def save_items(self, job_id: str, items: list[Item]) -> None:
        """Replace a job's listing."""
        async with self.db.transaction():
            await self.db.execute("DELETE FROM items WHERE job_id = ?", (job_id,))
            await self.db.executemany(
                f"INSERT INTO items (job_id, {_ITEM_COLUMNS}) VALUES ({', '.join('?' * 19)})",
                [
                    (
                        *(job_id, i, it.key, it.name, it.size, it.duration, it.date, it.url),
                        it.thumb,
                        json.dumps(it.data) if it.data is not None else None,
                        *(it.selected, it.done, it.gone, it.failed, it.new, it.via),
                        *(it.width, it.height, it.ext),
                    )
                    for i, it in enumerate(items)
                ],
            )

    @_writes
    async def merge_items(
        self, job_id: str, items: list[Item], chosen: bool | None = None, new: bool = True
    ) -> list[int]:
        """Add the files of a new listing that a job's lacks, at its end, ``chosen`` or not
        (None: if all of the job's are, as they are then, a choice made meanwhile too; those
        downloaded already, chosen), and marked ``new``; and take the others' names, links,
        pictures and such from it (sites' links expire; a picture found since stays where it
        has none). Of what another profile was told of them (``via``), neither the pictures' links
        stay, nor that they're gone. Return the new ones' idx (set on them too)."""
        async with self.db.transaction():  # (another listing's merge waits: idx stay unique)
            rows = await self.db.fetchall(
                "SELECT key, idx, selected, gone FROM items WHERE job_id = ?", (job_id,)
            )
            known = {row["key"]: row["idx"] for row in rows}
            if chosen is None:  # (as all_chosen has it)
                chosen = all(row["selected"] or row["gone"] is not None for row in rows)
            start = max(known.values(), default=-1) + 1
            data = [json.dumps(it.data) if it.data is not None else None for it in items]
            await self.db.executemany(
                # (a name that stands in for a title doesn't replace one found since)
                "UPDATE items SET name = CASE WHEN :titled THEN :name ELSE name END, url = :url,"
                " thumb = coalesce(:thumb, CASE WHEN via IS :via THEN thumb END), data = :data,"
                " gone = CASE WHEN via IS :via THEN gone ELSE :gone END, via = :via,"
                " duration = coalesce(:duration, duration),"
                " date = coalesce(:date, date),"
                " size = CASE WHEN done THEN size ELSE coalesce(:size, size) END,"
                " width = coalesce(:width, width), height = coalesce(:height, height),"
                " ext = coalesce(:ext, ext)"
                " WHERE job_id = :job_id AND key = :key",
                [
                    {"titled": it.titled, "name": it.name, "url": it.url, "thumb": it.thumb}
                    | {"data": data[i], "duration": it.duration, "date": it.date, "size": it.size}
                    | {"width": it.width, "height": it.height, "ext": it.ext}
                    | {"job_id": job_id, "key": it.key, "via": it.via, "gone": it.gone}
                    for i, it in enumerate(items)
                    if it.key in known
                ],
            )
            added = [(i, it) for i, it in enumerate(items) if it.key not in known]
            for n, (_, it) in enumerate(added):
                it.idx = start + n
            await self.db.executemany(
                f"INSERT INTO items (job_id, {_ITEM_COLUMNS}) VALUES ({', '.join('?' * 19)})",
                [
                    (
                        *(job_id, start + n, it.key, it.name, it.size, it.duration, it.date),
                        *(it.url, it.thumb, data[i], chosen or it.done, it.done, it.gone),
                        *(it.failed, new, it.via, it.width, it.height, it.ext),
                    )
                    for n, (i, it) in enumerate(added)
                ],
            )
        return [start + n for n in range(len(added))]

    async def patch_listing(self, job_id: str, changes: dict[str, Any]) -> None:
        """Add ``changes`` to a job's listing as it is, in one statement: whatever else changed
        it meanwhile (its state) stays; a job without one stays without."""
        await self.db.execute(
            "UPDATE jobs SET listing = json_patch(listing, ?)"
            " WHERE id = ? AND json_type(listing) = 'object'",
            (json.dumps(changes), job_id),
        )

    async def all_chosen(self, job_id: str) -> bool:
        """Whether a job gets all of its files: none left out (but those gone)."""
        row = await self.db.fetchone(
            "SELECT 1 FROM items WHERE job_id = ? AND NOT selected AND gone IS NULL LIMIT 1",
            (job_id,),
        )
        return row is None

    async def clear_new(self, job_id: str) -> None:
        """A job's files are all seen."""
        await self.db.execute("UPDATE items SET new = 0 WHERE job_id = ? AND new", (job_id,))

    async def list_items(self, job_id: str, pending: bool = False) -> list[Item]:
        """A job's listed items; ``pending``: only those chosen, not downloaded yet, and
        not gone."""
        where = " AND selected AND NOT done AND gone IS NULL" if pending else ""
        return await self._items(f"{_SELECT_ITEMS} WHERE job_id = ?{where} ORDER BY idx", (job_id,))

    async def _items(self, sql: str, params: tuple) -> list[Item]:
        """The items that ``sql`` returns, with all of their columns."""
        rows = await self.db.fetchall(sql, params)
        if len(rows) > MANY:
            return await asyncio.to_thread(_items_of, rows)
        return _items_of(rows)

    async def get_item(self, job_id: str, idx: int) -> Item | None:
        items = await self._items(f"{_SELECT_ITEMS} WHERE job_id = ? AND idx = ?", (job_id, idx))
        return items[0] if items else None

    async def get_items(self, job_id: str, idxs: Collection[int]) -> list[Item]:
        """A job's items of ``idxs`` (those it has), in their order."""
        return await self._items(
            f"{_SELECT_ITEMS} WHERE job_id = ? AND idx IN {_EACH} ORDER BY idx",
            (job_id, json.dumps(sorted(idxs))),
        )

    @_writes
    async def update_items(
        self, job_id: str, details: dict[int, dict[str, Any]], undone_only: bool = False
    ) -> None:
        """Fill in details found after listing: ``{idx: {"size": ...}}`` (a ``name`` and a
        ``thumb``, for one listed without them); with ``undone_only``, not of files downloaded
        meanwhile (theirs are as on disk)."""
        await self.db.executemany(
            "UPDATE items SET size = coalesce(:size, size), name = coalesce(:name, name),"
            " duration = coalesce(:duration, duration), date = coalesce(:date, date),"
            " thumb = coalesce(:thumb, thumb),"
            " width = coalesce(:width, width), height = coalesce(:height, height),"
            " ext = coalesce(:ext, ext)"
            f" WHERE job_id = :job_id AND idx = :idx{' AND NOT done' if undone_only else ''}",
            [
                {"size": None, "name": None, "duration": None, "date": None, "thumb": None}
                | {"width": None, "height": None, "ext": None}
                | info
                | {"job_id": job_id, "idx": idx}
                for idx, info in details.items()
            ],
        )

    async def forget_sizes(self, job_id: str) -> None:
        """Its files' sizes (and its videos' pictures and extensions) as not known, but those
        downloaded (theirs are as on disk): to be looked up again (by its new options)."""
        await self.db.execute(
            "UPDATE items SET size = NULL, width = NULL, height = NULL, ext = NULL"
            " WHERE job_id = ? AND NOT done",
            (job_id,),
        )

    @_writes
    async def choose_items(self, job_id: str, selected: set[int], last: int, rest: bool) -> None:
        """Choose which items to download: ``selected``, of those up to ``last`` (which the choice
        was made of), and those after it, found since, all of them or none (``rest``). Downloaded
        ones stay as they are. One deleted, chosen again, is to be downloaded again: no longer
        deleted."""
        chosen = f"CASE WHEN idx <= ? THEN idx IN {_EACH} ELSE ? END"
        given = (last, json.dumps(sorted(selected)), rest)
        await self.db.execute(
            f"UPDATE items SET selected = {chosen}, deleted = deleted AND NOT {chosen}"
            " WHERE job_id = ? AND NOT done",
            (*given, *given, job_id),
        )

    @_writes
    async def select_items(self, job_id: str, idxs: Collection[int]) -> None:
        """Those of ``idxs`` chosen as well (the others as they are; downloaded and deleted ones as
        ``choose_items`` has them)."""
        await self.db.execute(
            "UPDATE items SET selected = 1, deleted = 0"
            f" WHERE job_id = ? AND idx IN {_EACH} AND NOT done",
            (job_id, json.dumps(sorted(idxs))),
        )

    @_writes
    async def unselect_items(self, job_id: str, idxs: Collection[int]) -> None:
        """Those of ``idxs`` not chosen anymore (the others as they are); downloaded ones stay
        as they are."""
        await self.db.execute(
            f"UPDATE items SET selected = 0 WHERE job_id = ? AND idx IN {_EACH} AND NOT done",
            (job_id, json.dumps(sorted(idxs))),
        )

    @_writes
    async def mark_done(
        self, job_id: str, keys: set[str], moved: Collection[str] = ()
    ) -> list[Item]:
        """Mark the items of ``keys`` downloaded (and chosen, as downloaded ones are), those
        of ``moved`` as not where their tool saved them (never looked for on disk); return
        those that weren't yet, and those downloaded without a size known (by dl-ui 1.3 or
        older), to be measured. Not those deleted, nor those in the trash: their tool's record
        of them is older (they're downloaded again once chosen again, or back: mark_back)."""
        return await self._items(
            f"UPDATE items SET done = 1, selected = 1, failed = NULL, deleted = 0,"
            f" moved = CASE WHEN done THEN moved ELSE key IN {_EACH} END WHERE job_id = ?"
            f" AND (key IN {_EACH} AND NOT done AND NOT deleted"
            " AND idx NOT IN (SELECT idx FROM trashed_items WHERE job_id = items.job_id)"
            f" OR done AND size IS NULL) RETURNING {_ITEM_COLUMNS}",
            (json.dumps(list(moved)), job_id, json.dumps(list(keys))),
        )

    async def done_on_disk(self, job_id: str, unfound: bool = False) -> list[Item]:
        """The items marked downloaded that were where their tool saved them (not those its
        own post-processing moved away); ``unfound``: those alone whose path isn't known yet."""
        where = " AND path IS NULL" if unfound else ""
        return await self._items(
            f"{_SELECT_ITEMS} WHERE job_id = ? AND done AND NOT moved{where} ORDER BY idx",
            (job_id,),
        )

    async def paths(self, job_id: str) -> set[str]:
        """Where a job's files are in the downloads, and those deleted were, where that's known."""
        there = "(done AND NOT moved OR deleted) AND path IS NOT NULL"
        rows = await self.db.fetchall(
            f"SELECT path FROM items WHERE job_id = ? AND {there}", (job_id,)
        )
        return {row["path"] for row in rows}

    async def undone(self, job_id: str, keys: set[str]) -> list[Item]:
        """The items of ``keys`` that aren't marked downloaded, whatever else they are (in the
        trash, say)."""
        return await self._items(
            f"{_SELECT_ITEMS} WHERE job_id = ? AND key IN {_EACH} AND NOT done",
            (job_id, json.dumps(list(keys))),
        )

    async def not_done(self, job_id: str, keys: set[str]) -> list[Item]:
        """The items of ``keys`` that aren't marked downloaded yet: not those deleted, nor those
        in the trash (gone as their tool had them: until they're chosen again)."""
        return await self._items(
            f"{_SELECT_ITEMS} WHERE job_id = ? AND key IN {_EACH} AND NOT done AND NOT deleted"
            " AND idx NOT IN (SELECT idx FROM trashed_items WHERE job_id = ?)",
            (job_id, json.dumps(list(keys)), job_id),
        )

    @_writes
    async def found_at(self, job_id: str, paths: dict[int, str]) -> None:
        """Where downloaded items' files were found: ``{idx: path}`` (as the downloads name
        them)."""
        await self.db.executemany(
            "UPDATE items SET path = ? WHERE job_id = ? AND idx = ?",
            [(path, job_id, idx) for idx, path in paths.items()],
        )

    @_writes
    async def mark_deleted(self, job_id: str, idxs: Collection[int]) -> None:
        """Downloaded items whose files are no longer there: deleted, not downloaded, nor
        chosen, to be chosen again (their paths kept)."""
        await self.db.execute(
            "UPDATE items SET done = 0, selected = 0, moved = 0, new = 0, deleted = 1"
            f" WHERE job_id = ? AND done AND idx IN {_EACH}",
            (job_id, json.dumps(list(idxs))),
        )

    async def thumbs(self, job_id: str) -> dict[str, str]:
        """The links of a job's files' pictures, by key (those that have one)."""
        rows = await self.db.fetchall(
            "SELECT key, thumb FROM items WHERE job_id = ? AND thumb IS NOT NULL", (job_id,)
        )
        return {row["key"]: row["thumb"] for row in rows}

    async def deleted_items(self, job_id: str) -> list[Item]:
        """A job's items whose files were deleted, where they were known to be."""
        return await self._items(
            f"{_SELECT_ITEMS} WHERE job_id = ? AND deleted AND path IS NOT NULL ORDER BY idx",
            (job_id,),
        )

    @_writes
    async def mark_back(self, job_id: str, idxs: Collection[int]) -> None:
        """Deleted items whose files are back where they were: downloaded (and chosen) again."""
        await self.db.execute(
            "UPDATE items SET done = 1, selected = 1, deleted = 0, failed = NULL"
            f" WHERE job_id = ? AND deleted AND idx IN {_EACH}",
            (job_id, json.dumps(list(idxs))),
        )

    @_writes
    async def mark_gone(self, job_id: str, gone: dict[str, str]) -> None:
        """Mark the items that the site no longer has: ``{key: why}``."""
        await self.db.executemany(
            "UPDATE items SET gone = ? WHERE job_id = ? AND key = ? AND NOT done",
            [(why, job_id, key) for key, why in gone.items()],
        )

    async def name_via(self, profile: str, via: str) -> None:
        """Whom files' links were given to, where that's a profile by its id (as they were listed
        by a dl-ui before 3.8): it at its address (``RunContext.via``)."""
        await self.db.execute("UPDATE items SET via = ? WHERE via = ?", (via, profile))

    async def has_anothers(self, job_id: str, via: str) -> bool:
        """Whether a job has files to come (as pending ones are: ``list_items``) whose links were
        given to another profile than ``via``."""
        row = await self.db.fetchone(
            "SELECT 1 FROM items WHERE job_id = ? AND via != ? AND selected AND NOT done"
            " AND gone IS NULL LIMIT 1",
            (job_id, via),
        )
        return row is not None

    @_writes
    async def mark_unlisted(self, job_id: str, via: str, why: str) -> None:
        """Mark a job's files to come whose links were given to another profile than ``via``
        alone: gone, as far as that one is told (but those deleted, till they're chosen again).
        One that this one was given by the same name is the same, by a link of its own (as some
        sites make them, for each visit): chosen instead, if the other was."""
        others = (
            "job_id = :job AND via != :via AND gone IS NULL AND NOT done AND NOT deleted"
            " AND idx NOT IN (SELECT idx FROM trashed_items WHERE job_id = :job)"
        )
        given = {"job": job_id, "via": via, "why": why}
        async with self.db.transaction():
            await self.db.execute(
                "UPDATE items SET selected = 1 WHERE job_id = :job AND via = :via AND NOT selected"
                f" AND name IN (SELECT name FROM items WHERE {others} AND selected)",
                given,
            )
            await self.db.execute(
                "UPDATE items SET gone = :why, selected = selected AND name NOT IN"
                " (SELECT name FROM items WHERE job_id = :job AND via = :via)"
                f" WHERE {others}",
                given,
            )

    async def mark_failed(self, job_id: str, failed: dict[str, str]) -> None:
        """Mark the items that failed to download, not for good: ``{key: why}``; no others."""
        async with self.db.transaction():
            await self.db.execute(
                "UPDATE items SET failed = NULL"
                f" WHERE job_id = ? AND failed IS NOT NULL AND key NOT IN {_EACH}",
                (job_id, json.dumps(list(failed))),
            )
            await self.db.executemany(
                "UPDATE items SET failed = ? WHERE job_id = ? AND key = ? AND NOT done",
                [(why, job_id, key) for key, why in failed.items()],
            )

    @_writes
    async def clear_gone(self, job_id: str) -> None:
        await self.db.execute("UPDATE items SET gone = NULL WHERE job_id = ?", (job_id,))

    async def pictured_to_come(self, job_id: str) -> bool:
        """Whether any of a job's files that isn't downloaded, nor gone, has a picture there."""
        row = await self.db.fetchone(
            "SELECT EXISTS (SELECT 1 FROM items"
            " WHERE job_id = ? AND thumb IS NOT NULL AND NOT done AND gone IS NULL)",
            (job_id,),
        )
        return bool(row[0])

    async def item_counts(self, job_id: str) -> dict[str, int]:
        """Totals for the job's listing: items, those chosen (and still there), done and
        gone; the size of those chosen and of those done, how many chosen have none, how many
        are new, and how many chosen failed to download (to be tried again); the size of all of
        them still there, chosen or not, and how many of those have none; and how many chosen
        are gone (``missing``)."""
        chosen = "selected AND gone IS NULL"
        row = await self.db.fetchone(
            f"SELECT COUNT(*), TOTAL({chosen}), TOTAL(done), TOTAL(gone IS NOT NULL),"
            f" TOTAL(CASE WHEN {chosen} THEN size END), TOTAL(CASE WHEN done THEN size END),"
            f" TOTAL({chosen} AND size IS NULL), TOTAL(new),"
            f" TOTAL({chosen} AND NOT done AND failed IS NOT NULL),"
            " TOTAL(CASE WHEN gone IS NULL THEN size END), TOTAL(gone IS NULL AND size IS NULL),"
            " TOTAL(selected AND NOT done AND gone IS NOT NULL)"
            " FROM items WHERE job_id = ?",
            (job_id,),
        )
        keys = ("total", "selected", "done", "gone", "size", "done_size", "unsized", "new")
        keys += ("failed", "size_all", "unsized_all", "missing")
        return dict(zip(keys, map(int, row), strict=True))

    # --- the trash -------------------------------------------------------------

    async def add_trash(self, trash_id: str, path: str, folder: bool) -> dict[str, Any]:
        """A file or folder put in the trash (``path``: where it was in the downloads)."""
        row = await self.db.fetchone(
            "INSERT INTO trash (id, path, folder, deleted_at) VALUES (?, ?, ?, ?) RETURNING *",
            (trash_id, path, folder, now()),
        )
        return dict(row)

    async def trash_entries(self) -> list[dict[str, Any]]:
        """What's in the trash, as it was put there, the last first."""
        rows = await self.db.fetchall("SELECT * FROM trash ORDER BY deleted_at DESC, rowid DESC")
        return [dict(row) for row in rows]

    async def trash_summary(self) -> dict[str, int]:
        """How many things are in the trash, and how big they are (those counted so far)."""
        row = await self.db.fetchone("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM trash")
        return {"count": row[0], "size": row[1]}

    async def get_trash(self, trash_id: str) -> dict[str, Any] | None:
        row = await self.db.fetchone("SELECT * FROM trash WHERE id = ?", (trash_id,))
        return dict(row) if row else None

    async def set_trash_size(self, trash_id: str, size: int, files: int) -> None:
        await self.db.execute(
            "UPDATE trash SET size = ?, files = ? WHERE id = ?", (size, files, trash_id)
        )

    async def delete_trash(self, trash_id: str) -> None:
        """An entry gone from the trash (its files, if any, no longer marked as in it)."""
        await self.db.execute("DELETE FROM trash WHERE id = ?", (trash_id,))

    async def trash_items(self, trash_id: str, items: list[tuple[str, int, str]]) -> None:
        """Jobs' downloaded files put in the trash, ``(job_id, idx, path)``: no longer
        downloaded, nor chosen (no job downloads them again), each where it was. Those of a
        job removed meanwhile: none."""
        async with self.db.transaction():
            await self.db.executemany(
                "UPDATE items SET done = 0, selected = 0, moved = 0, new = 0, deleted = 0"
                " WHERE job_id = ? AND idx = ?",
                [(job_id, idx) for job_id, idx, _ in items],
            )
            await self.db.executemany(
                "INSERT OR REPLACE INTO trashed_items (job_id, idx, trash_id, path)"
                " SELECT :job, :idx, :trash, :path WHERE EXISTS"
                " (SELECT 1 FROM items WHERE job_id = :job AND idx = :idx)",
                [
                    {"job": job_id, "idx": idx, "trash": trash_id, "path": path}
                    for job_id, idx, path in items
                ],
            )
        self._wrote({job_id for job_id, *_ in items})

    async def trashed(self, job_id: str) -> dict[int, tuple[str, str]]:
        """A job's files in the trash: ``{idx: (trash_id, path)}``."""
        rows = await self.db.fetchall(
            "SELECT idx, trash_id, path FROM trashed_items WHERE job_id = ?", (job_id,)
        )
        return {row["idx"]: (row["trash_id"], row["path"]) for row in rows}

    async def in_trash(self, trash_id: str) -> list[tuple[str, int, str]]:
        """The jobs' files in an entry of the trash: ``(job_id, idx, path)``."""
        rows = await self.db.fetchall(
            "SELECT job_id, idx, path FROM trashed_items WHERE trash_id = ?", (trash_id,)
        )
        return [(row["job_id"], row["idx"], row["path"]) for row in rows]

    async def untrash_items(self, items: Collection[tuple[str, int]], done: bool) -> None:
        """Jobs' files out of the trash: put back (``done``: downloaded, and chosen), or not
        there anymore, to be downloaded again (not downloaded, as they are)."""
        async with self.db.transaction():
            if done:
                await self.db.executemany(
                    "UPDATE items SET done = 1, selected = 1, deleted = 0"
                    " WHERE job_id = ? AND idx = ?",
                    items,
                )
            await self.db.executemany(
                "DELETE FROM trashed_items WHERE job_id = ? AND idx = ?", items
            )
        self._wrote({job_id for job_id, _ in items})

    async def purged_items(self, items: Collection[tuple[str, int, str]]) -> None:
        """Jobs' files in the trash purged (or taken out of it, as dl-ui didn't): deleted,
        where they were (``(job_id, idx, path)``), but those chosen again meanwhile."""
        async with self.db.transaction():
            await self.db.executemany(
                "UPDATE items SET deleted = 1, path = ?"
                " WHERE job_id = ? AND idx = ? AND NOT done AND NOT selected",
                [(path, job_id, idx) for job_id, idx, path in items],
            )
            await self.db.executemany(
                "DELETE FROM trashed_items WHERE job_id = ? AND idx = ?",
                [(job_id, idx) for job_id, idx, _ in items],
            )
        self._wrote({job_id for job_id, *_ in items})

    def _wrote(self, jobs: Iterable[str]) -> None:
        """Tell of the files of ``jobs`` written."""
        for job_id in jobs:
            for told in self._told:
                told(job_id)

    # --- files said not to be copies of each other --------------------------------------

    async def ignored(self) -> set[tuple[str, str]]:
        """The pairs of files said not to be copies of each other, the lesser first."""
        rows = await self.db.fetchall("SELECT a, b FROM ignored")
        return {(row["a"], row["b"]) for row in rows}

    async def ignore(self, pairs: Collection[tuple[str, str]]) -> None:
        """Files said not to be copies of each other (each pair the lesser first)."""
        await self.db.executemany("INSERT OR IGNORE INTO ignored (a, b) VALUES (?, ?)", pairs)

    async def unignore(self, pairs: Collection[tuple[str, str]]) -> None:
        """Files no longer said not to be copies of each other."""
        await self.db.executemany("DELETE FROM ignored WHERE a = ? AND b = ?", pairs)

    async def forget_ignored(
        self, keys: Collection[str] = (), jobs: Collection[str] = ()
    ) -> set[tuple[str, str]]:
        """What these files (``keys``) were said not to be copies of, and what these jobs' files
        were (``jobs``: theirs as they're compared, not downloaded), forgotten: the pairs that
        were."""
        gone: set[tuple[str, str]] = set()
        async with self.db.transaction():
            if keys:
                listed = json.dumps(list(keys))
                rows = await self.db.fetchall(
                    f"DELETE FROM ignored WHERE a IN {_EACH} OR b IN {_EACH} RETURNING a, b",
                    (listed, listed),
                )
                gone |= {(row["a"], row["b"]) for row in rows}
            for job_id in jobs:
                mine = f"j:{job_id}:"
                rows = await self.db.fetchall(
                    "DELETE FROM ignored WHERE substr(a, 1, ?1) = ?2 OR substr(b, 1, ?1) = ?2"
                    " RETURNING a, b",
                    (len(mine), mine),
                )
                gone |= {(row["a"], row["b"]) for row in rows}
        return gone

    async def rekey_ignored(self, was: str, now: str) -> None:
        """A file known by another name as compared (``was``: a job's file; ``now``: its path, as
        it's downloaded): what it was said not to be a copy of, it still isn't."""
        async with self.db.transaction():
            rows = await self.db.fetchall(
                "DELETE FROM ignored WHERE a = ? OR b = ? RETURNING a, b", (was, was)
            )
            pairs = {
                tuple(sorted((now, row["b"] if row["a"] == was else row["a"]))) for row in rows
            }
            await self.db.executemany(
                "INSERT OR IGNORE INTO ignored (a, b) VALUES (?, ?)",
                [pair for pair in pairs if pair[0] != pair[1]],
            )

    # --- files compared, and their copies -----------------------------------------------

    async def compared(self) -> tuple[list[aiosqlite.Row], list[aiosqlite.Row]]:
        """The files compared, as they were kept (``keep_compared``): ``(key, job, disk, updated)``
        each, and the copies of each, ``(a, b, visual, named, overall, exact)``."""
        files = await self.db.fetchall("SELECT key, job, disk, updated FROM compared")
        copies = "SELECT a, b, visual, named, overall, exact FROM copies"
        return files, await self.db.fetchall(copies)

    async def keep_compared(
        self,
        files: Collection[tuple[str, str | None, str | None, float | None]],
        copies: Collection[tuple[Any, ...]],
        by: str,
    ) -> None:
        """Keep files as they're compared now (one with neither ``job`` nor ``disk`` no longer
        is), and when each last got a copy (``updated``), with their copies, in place of those they
        had; and what they're compared ``by`` ("" till they're all kept: what's there isn't
        whole)."""
        gone = [(key,) for key, job, disk, _ in files if job is None and disk is None]
        there = [row for row in files if row[1:3] != (None, None)]
        async with self.db.transaction():
            await self.set_setting("compared", by)
            await self.db.executemany("DELETE FROM copies WHERE a = ?", [(f[0],) for f in files])
            await self.db.executemany("DELETE FROM compared WHERE key = ?", gone)
            await self.db.executemany("INSERT OR REPLACE INTO compared VALUES (?, ?, ?, ?)", there)
            await self.db.executemany("INSERT INTO copies VALUES (?, ?, ?, ?, ?, ?)", copies)

    async def forget_compared(self) -> None:
        """Keep no files compared."""
        async with self.db.transaction():
            await self.set_setting("compared", "")
            await self.db.execute("DELETE FROM compared")
            await self.db.execute("DELETE FROM copies")

    # --- partial files held, and files saved -------------------------------

    async def hold(self, held: Iterable[tuple[str, str, str, str]]) -> None:
        """Partial files hidden beside where they were, ``(path, hidden, tool, link)``, from now:
        one held before at a path, its record replaced (the newer file's there)."""
        await self.db.executemany(
            "INSERT INTO held (path, hidden, tool, link, held_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (path) DO UPDATE SET hidden = excluded.hidden, tool = excluded.tool,"
            " link = excluded.link, held_at = excluded.held_at, size = NULL, mtime = NULL",
            [(*row, now()) for row in held],
        )

    async def held(self, paths: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """The partial files held, at ``paths`` (else all of them)."""
        if paths is None:
            return [dict(row) for row in await self.db.fetchall("SELECT * FROM held")]
        rows = await self.db.fetchall(
            f"SELECT * FROM held WHERE path IN {_EACH}",
            (json.dumps(list(paths)),),
        )
        return [dict(row) for row in rows]

    async def held_for(self, tool: str, link: str) -> list[dict[str, Any]]:
        """The partial files held of removed downloads of ``link`` with ``tool``: hidden now."""
        rows = await self.db.fetchall(
            "SELECT * FROM held WHERE tool = ? AND link = ? AND size IS NULL", (tool, link)
        )
        return [dict(row) for row in rows]

    async def held_out(self, path: str, size: int, mtime: int) -> None:
        """A held file put back for a run, with its size and time (in nanoseconds) then."""
        await self.db.execute(
            "UPDATE held SET size = ?, mtime = ? WHERE path = ?", (size, mtime, path)
        )

    async def held_in(self, path: str, hidden: str) -> None:
        """A held file hidden again (as it was put back: a run left it as it was)."""
        await self.db.execute(
            "UPDATE held SET hidden = ?, size = NULL, mtime = NULL WHERE path = ?", (hidden, path)
        )

    async def unhold(self, paths: Iterable[str]) -> None:
        """Held files no longer held: deleted, gone, or a job's own again."""
        await self.db.execute(
            f"DELETE FROM held WHERE path IN {_EACH}",
            (json.dumps(list(paths)),),
        )

    async def note_saved(self, tool: str, link: str, path: str, size: int, mtime: int) -> None:
        """The file ``tool`` saved for ``link``, with its size and time (in nanoseconds) now."""
        await self.db.execute(
            "INSERT OR REPLACE INTO saved (tool, link, path, size, mtime) VALUES (?, ?, ?, ?, ?)",
            (tool, link, path, size, mtime),
        )

    async def saved(self, tool: str, link: str) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            "SELECT * FROM saved WHERE tool = ? AND link = ?", (tool, link)
        )
        return dict(row) if row else None

    async def forget_saved(self, tool: str, link: str) -> None:
        await self.db.execute("DELETE FROM saved WHERE tool = ? AND link = ?", (tool, link))

    async def set_owner(self, tool: str, link: str, job_id: str) -> None:
        """Record the job that the files of ``link`` belong to, as ``tool`` saves them."""
        await self.db.execute(
            "INSERT OR REPLACE INTO owners (tool, link, job_id) VALUES (?, ?, ?)",
            (tool, link, job_id),
        )

    async def owner(self, tool: str, link: str) -> Job | None:
        """Return the job that ``set_owner`` recorded, unless it was removed since."""
        row = await self.db.fetchone(
            "SELECT jobs.* FROM owners JOIN jobs ON jobs.id = owners.job_id"
            " WHERE owners.tool = ? AND owners.link = ?",
            (tool, link),
        )
        return Job.from_row(row) if row else None

    # --- proxy profiles -----------------------------------------------------

    async def list_proxies(self) -> list[ProxyProfile]:
        rows = await self.db.fetchall(
            f"SELECT {_PROXY_COLUMNS} FROM proxies ORDER BY name COLLATE NOCASE"
        )
        return [ProxyProfile(**r) for r in rows]

    async def get_proxy(self, proxy_id: str) -> ProxyProfile | None:
        row = await self.db.fetchone(
            f"SELECT {_PROXY_COLUMNS} FROM proxies WHERE id = ?", (proxy_id,)
        )
        return ProxyProfile(**row) if row else None

    async def proxy_name_taken(self, name: str, except_id: str | None = None) -> bool:
        row = await self.db.fetchone(
            "SELECT id FROM proxies WHERE name = ? COLLATE NOCASE AND id IS NOT ?",
            (name, except_id),
        )
        return row is not None or name.lower() == DIRECT_ID

    async def add_proxy(self, profile: ProxyProfile) -> ProxyProfile:
        """Insert a new profile; its id is made from its name."""
        taken = {p.id for p in await self.list_proxies()} | RESERVED_IDS
        base = new_id = slugify(profile.name)
        n = 1
        while new_id in taken:
            n += 1
            new_id = f"{base}-{n}"
        profile = replace(profile, id=new_id)
        await self.db.execute(
            "INSERT INTO proxies (id, name, url, color, icon, created_at, updated_at)"
            " VALUES (:id, :name, :url, :color, :icon, :now, :now)",
            {**asdict(profile), "now": now()},
        )
        return profile

    async def update_proxy(self, profile: ProxyProfile) -> None:
        await self.db.execute(
            "UPDATE proxies SET name = :name, url = :url, color = :color, icon = :icon,"
            " updated_at = :now WHERE id = :id",
            {**asdict(profile), "now": now()},
        )

    async def delete_proxy(self, proxy_id: str) -> bool:
        return await self.db.execute("DELETE FROM proxies WHERE id = ?", (proxy_id,)) > 0

    # --- settings ------------------------------------------------------------

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = await self.db.fetchone("SELECT value FROM settings WHERE key = ?", (key,))
        return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
