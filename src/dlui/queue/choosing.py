"""Which of a job's files are to be downloaded: chosen, or not, in its file picker; no longer, or
again, as they go to the trash and come back; and now, before the others."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from dlui.downloaders.base import forget_failed
from dlui.errors import JobError
from dlui.media.thumbs import stop_fetching, thumb_id
from dlui.store import (
    COMPLETED,
    FAILED,
    FINISHED,
    FIRST,
    GRAB,
    PAUSED,
    QUEUED,
    RETRY_FILES,
    Job,
    now,
)

if TYPE_CHECKING:
    from dlui.queue import JobManager


class Choosing:
    """What's chosen of jobs' listed files, and what that makes of the job: a running one goes on
    with the new choice, a finished one re-opens for files it lacks."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store

    async def select(self, job_id: str, selected: set[int], seen: int | None = None) -> Job:
        """Choose which listed items to download (downloaded ones can't change); while they're
        being listed, of those found so far. Those after the first ``seen`` (the files the
        choice was made from, if given: others came meanwhile) are chosen if all of those are,
        as those found later will be. Those its site no longer has can't change either. A
        running job carries on with the new choice; a finished one re-opens, paused, if the
        choice has files it hasn't downloaded; and one that waits to try those that failed
        again runs next, if it has more."""
        async with self.manager.as_it_is(job_id) as run:
            job = await self.manager.get_job(job_id)
            items = await self.store.list_items(job_id)
            if not (items and job.listing and job.listing["state"] in ("ready", "listing")):
                raise JobError("The job's files are not listed yet")
            undone = {item.idx for item in items if not (item.done or item.gone)}
            if seen is not None and {i for i in undone if i < seen} <= selected:
                selected |= {i for i in undone if i >= seen}
            gone = {item.idx: item.selected for item in items if item.gone}  # (as they are)
            selected = (selected - gone.keys()) | {idx for idx, chosen in gone.items() if chosen}
            reopen = job.status in FINISHED and bool(undone & selected)
            more = any(it.idx in undone & selected and not it.selected for it in items)
            if reopen:
                await self.manager.check_unfinished(job)
            if run:  # (files chosen before where it stopped: from the start)
                run.from_the_start()
            elif job.stats.pop("cursor", None):
                await self.manager.save(job)
            # (a file its listing found since they were read: as those found later are)
            await self.store.choose_items(job_id, selected, items[-1].idx, undone <= selected)
            await self.store.clear_new(job_id)  # seen, and chosen or not
            thumbs = self.manager.pictures.folder(job_id) / "thumbs"
            for item in items:  # a picture that's the file itself, fetched as it's chosen: no more
                if item.thumb and item.selected and item.idx not in selected:
                    stop_fetching(thumbs, thumbs / f"{thumb_id(item.thumb)}.webp", wholes=True)
            if reopen:
                job = await self.manager.get_job(job_id)  # (its listing may have come on meanwhile)
                job.status, job.progress, job.retry_at, job.finished_at = PAUSED, None, None, None
                job.stats.pop(RETRY_FILES, None)
                forget_failed(self.settings.jobs_dir / job_id)  # chosen again: from the first
                await self.store.mark_failed(job_id, {})
                await self.manager.save(job)
            elif job.status == QUEUED and job.ended_well and more:
                job = await self.manager.get_job(job_id)
                job.retry_at = None
                job.stats.pop(RETRY_FILES, None)
                await self.manager.save(job)
                self.manager.dispatcher.wake()
            elif job.ended_well:
                await self._failed_no_more(job_id)
            if run:
                run.leave_out(undone - selected)
        return await self.manager.listings.recount(job_id)

    async def unchoose(self, job_id: str, idxs: Collection[int]) -> list[int]:
        """Files of a job no longer chosen (a folder of it put in the trash), the job as it is
        (a finished one isn't re-opened, as ``select`` re-opens it): those of them that were
        (downloaded ones are as they are). A running job's tool runs again without them, if it
        was to get them; a picture that's one of them, fetched as it's chosen, no longer is."""
        async with self.manager.as_it_is(job_id) as run:
            items = await self.store.get_items(job_id, set(idxs))
            was = [item for item in items if item.selected and not item.done]
            if not was:
                return []
            dropped = {item.idx for item in was}
            await self.store.unselect_items(job_id, dropped)
            thumbs = self.manager.pictures.folder(job_id) / "thumbs"
            for item in was:
                if item.thumb:
                    stop_fetching(thumbs, thumbs / f"{thumb_id(item.thumb)}.webp", wholes=True)
            if run:
                run.leave_out(dropped)
            await self._failed_no_more(job_id)
        await self.manager.listings.recount(job_id)
        return sorted(dropped)

    async def rechoose(self, job_id: str, idxs: Collection[int]) -> Job:
        """Files of a job chosen again (a folder of it put back from the trash: Undo), the job as
        it is (a finished one isn't re-opened, as ``select`` re-opens it): a running one gets
        them once it's done with those it's on. Downloaded ones are as they are."""
        async with self.manager.as_it_is(job_id) as run:
            await self.store.select_items(job_id, idxs)
            if run:  # (files chosen before where it stopped: from the start)
                run.from_the_start()
            else:
                job = await self.manager.get_job(job_id)
                if job.stats.pop("cursor", None):
                    await self.manager.save(job)
        return await self.manager.listings.recount(job_id)

    async def download_now(self, job_id: str, idxs: Collection[int]) -> Job:
        """Download listed files now (a folder's, say): a running job's next, at once, then the
        others as before; a paused job's (and one waiting for files asked for so) alone, once a
        download may start, ahead of the jobs waiting, the job paused again once they're done
        (``GRAB``), its other files chosen as they were; a completed job's (those it has, not
        chosen till now), or one's whose run went through all of its files but some failed,
        chosen, as it runs again for them (and those that failed, after them), ahead of the jobs
        waiting (``FIRST``). Those downloaded already, or that the site no longer has, aren't
        asked for (JobError: if none is left, or one alone was)."""
        asked = set(idxs)
        async with self.manager.as_it_is(job_id) as run:
            found = await self.store.get_items(job_id, asked)
            if not asked or len(found) < len(asked):
                raise JobError("File not found", 404)
            items = [item for item in found if not (item.done or item.gone)]
            if len(found) == 1 and not items:
                raise JobError(
                    "That file is already downloaded"
                    if found[0].done
                    else "The site no longer has that file"
                )
            if not items:
                raise JobError("Those files are already downloaded, or the site no longer has them")
            now = {item.idx for item in items}
            if run:
                await self.store.select_items(job_id, now)
                run.get_first(items)
                return await self.manager.listings.recount(job_id)
            job = await self.manager.get_job(job_id)
            job.stats.pop("cursor", None)  # (files before where it last stopped: from the start)
            if job.status == QUEUED and (first := job.stats.get(FIRST)):  # (these first too)
                await self.store.select_items(job_id, now)
                job.stats[FIRST] = sorted({*first, *now})
                await self.manager.save(job)
                return await self.manager.listings.recount(job_id)
            if job.ended_well:  # it runs again (as a new choice re-opens it: select)
                await self.manager.check_unfinished(job)
                await self.store.select_items(job_id, now)
                job.status, job.progress, job.error, job.attempts = QUEUED, None, None, 0
                job.retry_at = job.finished_at = None
                job.stats.pop(RETRY_FILES, None)
                job.stats[FIRST] = sorted(now)
            else:
                grab = job.stats.get(GRAB)
                if not (job.status == PAUSED or (job.status == QUEUED and grab)):
                    raise JobError(
                        "Only running, paused or completed downloads can download a file now"
                    )
                await self.store.select_items(job_id, now)
                job.stats[GRAB] = sorted({*(grab or ()), *now})
                job.status, job.error = QUEUED, None
            await self.manager.save(job)
        self.manager.dispatcher.wake()
        return await self.manager.listings.recount(job_id)

    async def _failed_no_more(self, job_id: str) -> None:
        """A job whose files that failed aren't chosen any more, none of them: ended, with the
        rest, completed (or failed, for those its site no longer has), if it was failed for them
        or waits to try them again (unless it's running them meanwhile, or it's so for a part of
        its link that was left out). Held as it is (``JobManager.as_it_is``), by the caller."""
        counts = await self.store.item_counts(job_id)
        job = await self.manager.get_job(job_id)
        if counts["failed"] or not job.ended_well or job_id in self.manager.active:
            return
        if job.stats.get("left_out"):
            return
        if job.status == QUEUED:
            if await self.store.list_items(job_id, pending=True):  # (put back from the trash, say)
                return
            job.finished_at = now()
        elif job.status == COMPLETED or counts["missing"]:  # (as it is)
            return
        job.status = FAILED if counts["missing"] else COMPLETED
        job.progress, job.retry_at = 100.0, None
        job.stats.pop(RETRY_FILES, None)
        job.stats |= {"files_failed": 0, "files_gone": counts["missing"]}
        await self.manager.save(job)
