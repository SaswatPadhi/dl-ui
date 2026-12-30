"""MEGA's transfer quota, by proxy profile (Direct too): it counts against the address that requests
come from. While it's used up there, the profile's MEGA downloads and clips wait (its listings and
pictures don't count against it, nor wait)."""

from __future__ import annotations

import contextlib
import json
import logging
from typing import TYPE_CHECKING

from dlui.downloaders import mega
from dlui.errors import JobError, OverQuota, UserError
from dlui.media import previews
from dlui.store import QUEUED, TRY_NOW, WAIT_UNTIL, Job, now

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)


class Quotas:
    """Until when it's used up on each profile, as MEGA said: kept across restarts, and shown in
    Settings."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.store = manager.store
        self.registry = manager.registry
        self.commands = manager.commands
        self._until: dict[str, str] = {}  # by profile
        self._exits: dict[str, str] = {}  # each one's exit address, as its last check found it

    async def start(self) -> None:
        with contextlib.suppress(ValueError, TypeError):
            kept = json.loads(await self.store.get_setting("mega_quota") or "{}")
            self._until = {p: u for p, u in kept.items() if isinstance(u, str) and u > now()}

    def until(self, profile_id: str) -> str | None:
        """Until when it's used up on a profile, if that's to come."""
        until = self._until.get(profile_id)
        return until if until and until > now() else None

    def used_up(self) -> dict[str, str]:
        """The profiles it's used up on, and until when."""
        return {p: until for p in self._until if (until := self.until(p))}

    def holds(self, job: Job) -> str | None:
        """Until when a job in line waits for it, if it does (one tried all the same doesn't)."""
        waits = self.registry.get(job.tool).quota and job.status == QUEUED
        return self.until(job.proxy_id) if waits and TRY_NOW not in job.stats else None

    def waiting(self) -> tuple[list[str], list[str]]:
        """The jobs that wait for it: those of the tools it counts against (MEGA's), on the
        profiles it's used up on (as the store's ``claim_next`` takes them)."""
        tools = [tool.id for tool in self.registry.all() if tool.quota]
        return tools, list(self.used_up())

    async def note(self, profile_id: str, until: str) -> None:
        """It's used up on a profile, until then (as MEGA said): its MEGA downloads and clips wait
        (their cards say when)."""
        if self._until.get(profile_id) == until:
            return
        self._until = self.used_up() | {profile_id: until}
        await self.store.set_setting("mega_quota", json.dumps(self._until))
        log.info("MEGA transfer quota used up on profile %s until %s", profile_id, until)
        await self._republish(profile_id)

    async def check(self, profile_id: str) -> str | None:
        """Ask MEGA again whether it's used up on a profile, through it: about a file of one of its
        MEGA jobs (its download answer, then its first bytes). Until when, if so (as MEGA says
        now); else none, and what waited for it goes on now (with none of its files to ask about,
        nothing waits)."""
        tools = self.waiting()[0]
        for job in await self.manager.list_jobs():
            if job.proxy_id != profile_id or job.tool not in tools:
                continue
            files = [item for item in await self.store.list_items(job.id) if not item.gone]
            if not files:
                continue
            tool, (_, ctx) = self.registry.get(job.tool), await self.commands.context(job)
            try:
                media = await tool.quota_source(  # ty: ignore[missing-attribute]
                    files[0],
                    ctx,
                    lambda argv, job=job, ctx=ctx: self.commands.capture(
                        job.id, argv, ctx, "asking MEGA about its quota", quiet=True
                    ),
                )
                if media:  # (an empty file: nothing to tell)
                    await previews.probe(media, ctx)
            except OverQuota as exc:
                await self.note(profile_id, until := mega.quota_until(exc.wait))
                return until
            except (OSError, UserError) as exc:  # (it couldn't tell: as it was)
                raise JobError(f"Could not query MEGA: {exc}", 502) from exc
            break
        await self.clear(profile_id)
        return None

    async def exit_seen(self, profile_id: str, address: str) -> None:
        """A profile's exit address, as its check found it. If it's another than the last one, what
        was used up there says nothing of this one: forgotten (MEGA says so again if it's so)."""
        if self._exits.get(profile_id, address) != address:
            await self.clear(profile_id)
        self._exits[profile_id] = address

    async def clear(self, profile_id: str) -> None:
        """Forget that it's used up on a profile (its address changed, say): what waited for it
        goes on now, as a retry by hand would."""
        self._exits.pop(profile_id, None)
        if self._until.pop(profile_id, None) is None:
            return
        await self.store.set_setting("mega_quota", json.dumps(self.used_up()))
        waited = [
            job.id
            for job in await self.store.list_jobs()
            if job.proxy_id == profile_id and job.retry_at and job.stats.get(WAIT_UNTIL)
        ]
        await self.store.release(waited)
        await self._republish(profile_id)
        self.manager.dispatcher.wake()

    async def _republish(self, profile_id: str) -> None:
        """The queue's state, and the cards of a profile's MEGA jobs, shown as its quota changed."""
        self.manager.publish_queue()
        tools = self.waiting()[0]
        for job in await self.manager.list_jobs():
            if job.proxy_id == profile_id and job.tool in tools:
                self.manager.publish(job)
