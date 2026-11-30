"""Data access for jobs, proxy profiles and settings."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dlui.db import Database
from dlui.proxies import DIRECT_ID, ProxyProfile, slugify

QUEUED, RUNNING = "queued", "running"
COMPLETED, FAILED, CANCELLED = "completed", "failed", "cancelled"
FINISHED = (COMPLETED, FAILED, CANCELLED)
_JSON_FIELDS = ("options", "stats", "files")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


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
    title: str | None = None
    progress: float | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    file_count: int = 0
    error: str | None = None
    exit_code: int | None = None
    attempts: int = 0
    priority: int = 0
    created_at: str = field(default_factory=now)
    started_at: str | None = None
    finished_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> Job:
        data = dict(row)
        for key in _JSON_FIELDS:
            data[key] = json.loads(data[key]) if data.get(key) else ({} if key != "files" else [])
        return cls(**data)

    def to_api(self, download_dir: Path, max_files: int | None = 20) -> dict[str, Any]:
        data = asdict(self)
        data["proxy"] = data.pop("proxy_id")
        files = self.files if max_files is None else self.files[:max_files]
        data["files"] = [_relative(p, download_dir) for p in files]
        return data


def _relative(path: str, root: Path) -> str:
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return path
    return path if rel.startswith("..") else rel


def _encode(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: json.dumps(v) if k in _JSON_FIELDS else v for k, v in fields.items()}


class Store:
    def __init__(self, db: Database) -> None:
        self.db = db

    # --- jobs -------------------------------------------------------------

    async def add_job(self, job: Job) -> None:
        data = _encode(asdict(job))
        cols = ", ".join(data)
        marks = ", ".join(f":{k}" for k in data)
        await self.db.execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})", data)

    async def get_job(self, job_id: str) -> Job | None:
        row = await self.db.fetchone("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return Job.from_row(row) if row else None

    async def list_jobs(self) -> list[Job]:
        rows = await self.db.fetchall(
            """
            SELECT * FROM jobs ORDER BY
              CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
              CASE WHEN status IN ('running', 'queued') THEN -priority ELSE 0 END,
              CASE WHEN status IN ('running', 'queued') THEN created_at END ASC,
              finished_at DESC, created_at DESC
            """
        )
        return [Job.from_row(r) for r in rows]

    async def update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        data = _encode(fields)
        sets = ", ".join(f"{k} = :{k}" for k in data)
        await self.db.execute(f"UPDATE jobs SET {sets} WHERE id = :_id", {**data, "_id": job_id})

    async def claim_next(self) -> Job | None:
        """Atomically mark the next queued job as running and return it."""
        row = await self.db.fetchone(
            """
            UPDATE jobs
               SET status = 'running', started_at = :now, attempts = attempts + 1,
                   error = NULL, exit_code = NULL, finished_at = NULL
             WHERE id = (SELECT id FROM jobs WHERE status = 'queued'
                         ORDER BY priority DESC, created_at ASC LIMIT 1)
            RETURNING *
            """,
            {"now": now()},
        )
        return Job.from_row(row) if row else None

    async def requeue_interrupted(self) -> int:
        """Jobs left 'running' by a crash or restart go back in the queue."""
        return await self.db.execute("UPDATE jobs SET status = 'queued' WHERE status = 'running'")

    async def delete_job(self, job_id: str) -> bool:
        return await self.db.execute("DELETE FROM jobs WHERE id = ?", (job_id,)) > 0

    async def delete_jobs(self, statuses: tuple[str, ...]) -> list[str]:
        marks = ", ".join("?" for _ in statuses)
        rows = await self.db.fetchall(
            f"DELETE FROM jobs WHERE status IN ({marks}) RETURNING id", statuses
        )
        return [r[0] for r in rows]

    async def count_jobs(self, **where: Any) -> int:
        clause = " AND ".join(f"{k} = :{k}" for k in where) or "1"
        row = await self.db.fetchone(f"SELECT COUNT(*) FROM jobs WHERE {clause}", where)
        return row[0] if row else 0

    async def count_active_jobs_using(self, proxy_id: str) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) FROM jobs WHERE proxy_id = ? AND status IN ('queued', 'running')",
            (proxy_id,),
        )
        return row[0] if row else 0

    # --- proxy profiles -----------------------------------------------------

    async def list_proxies(self) -> list[ProxyProfile]:
        rows = await self.db.fetchall(
            "SELECT id, name, url FROM proxies ORDER BY name COLLATE NOCASE"
        )
        return [ProxyProfile(r["id"], r["name"], r["url"]) for r in rows]

    async def get_proxy(self, proxy_id: str) -> ProxyProfile | None:
        row = await self.db.fetchone("SELECT id, name, url FROM proxies WHERE id = ?", (proxy_id,))
        return ProxyProfile(row["id"], row["name"], row["url"]) if row else None

    async def proxy_name_taken(self, name: str, except_id: str | None = None) -> bool:
        row = await self.db.fetchone(
            "SELECT id FROM proxies WHERE name = ? COLLATE NOCASE AND id IS NOT ?",
            (name, except_id),
        )
        return row is not None or name.strip().lower() == "direct"

    async def add_proxy(self, name: str, url: str) -> ProxyProfile:
        base = slugify(name)
        candidate, n = base, 1
        while candidate == DIRECT_ID or await self.get_proxy(candidate):
            n += 1
            candidate = f"{base}-{n}"
        stamp = now()
        await self.db.execute(
            "INSERT INTO proxies (id, name, url, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (candidate, name, url, stamp, stamp),
        )
        return ProxyProfile(candidate, name, url)

    async def update_proxy(self, proxy_id: str, name: str, url: str) -> None:
        await self.db.execute(
            "UPDATE proxies SET name = ?, url = ?, updated_at = ? WHERE id = ?",
            (name, url, now(), proxy_id),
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
