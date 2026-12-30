"""Recipes learned from what the user did by hand in a file host's browser (``filehosts.learning``).
Each is kept in its job's folder, with the recording that it's from, till they've looked through it:
then it's merged into their plugins, or ignored. It's used for nothing before."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
from collections.abc import Collection, Iterator
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from dlui import __version__, safefs
from dlui.errors import JobError
from dlui.filehosts.hosts import KNOWN, PLUGINS, Host
from dlui.filehosts.learning import Learned, Step, learn
from dlui.filehosts.proposals import Proposal, extended, new
from dlui.filehosts.recording import Recording
from dlui.store import Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

RECIPE, HAR = "recipe.json", "recording.har.gz"  # in a job's folder
MEANINGS = "page_meanings"  # the setting: what the user said that hosts' pages mean, by domain


class Recipes:
    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.sites: dict[str, str] = {}  # the jobs that have one to look through: its host's domain
        self._said: dict[str, list[dict[str, Any]]] = {}  # MEANINGS

    async def start(self) -> None:
        with contextlib.suppress(ValueError):
            self._said = json.loads(await self.store.get_setting(MEANINGS) or "{}")
        self.sites = await asyncio.to_thread(lambda: dict(self._kept()))

    def _kept(self) -> Iterator[tuple[str, str]]:
        for path in self.settings.jobs_dir.glob(f"*/{RECIPE}"):
            if (kept := self._read(path.parent.name)) is not None:
                yield path.parent.name, str(kept.get("site"))

    def _read(self, job_id: str) -> dict[str, Any] | None:
        folder = self.settings.jobs_dir / job_id
        with contextlib.suppress(OSError, ValueError):
            kept = json.loads(safefs.text(folder / RECIPE, folder) or "null")
            return kept if isinstance(kept, dict) else None
        return None

    async def learned(
        self,
        job: Job,
        recording: Recording,
        file: str | None,
        said: Collection[Step],
        firefox: str,
        address: str | None,
    ) -> bool:
        """What the user did in a job's browser, now that it's closed: up to its ``file``, if they
        got there, and what they ``said`` that pages mean. Whether it makes a recipe, or adds to
        their host's, for them to look through. What was said of a host without one is kept for
        when there is one."""
        site = Host.unknown(job.url).id
        if said:
            known = self._said.setdefault(site, [])
            known += [step for one in said if (step := asdict(one)) not in known]
            await self.store.set_setting(MEANINGS, json.dumps(self._said))

        def work() -> bool:
            what = learn(recording, file) if file else None
            if self._proposed(job.url, site, what) is None:
                return False
            folder = self.settings.jobs_dir / job.id
            har = json.dumps(recording.har(__version__, firefox, address))
            safefs.write(folder / HAR, folder, gzip.compress(har.encode()))
            kept = {"site": site, "learned": what and asdict(what)}
            safefs.write(folder / RECIPE, folder, json.dumps(kept))
            return True

        try:
            made = await asyncio.to_thread(work)
        except Exception:  # (its file is there all the same)
            log.exception("Job %s: failed to learn a recipe", job.id)
            return False
        if made:
            self.sites[job.id] = site
        return made

    def _proposed(
        self, url: str, site: str, what: Learned | None
    ) -> tuple[str, bool, Proposal] | None:
        """The plugin for a link's host as it would be with what was learned: its file's name,
        whether it's a new one, and its text. None: there's nothing new in it."""
        said = [Step(**step) for step in self._said.get(site, ())]
        KNOWN.look(self.settings.config_dir)
        if (host := KNOWN.of(url)) is None:
            if what is None:
                return None
            name = _unused(site, KNOWN.plugins)
            return f"{name}.json", True, new(what, said)
        name, text = self._plugin(host.id)
        made = extended(text, what, said)
        return made and (f"{name}.json", False, made)

    def _plugin(self, name: str) -> tuple[str, str]:
        """The plugin that has a host's steps, and its text: its own, or the one that it's like."""
        folder = self.settings.config_dir / PLUGINS
        text = (folder / f"{name}.json").read_text("utf-8")
        given = json.loads(text)
        if "steps" not in given and isinstance(like := given.get("like"), str):
            return like, (folder / f"{like}.json").read_text("utf-8")
        return name, text

    # --- looked through -------------------------------------------------------------------------

    async def review(self, job_id: str) -> dict[str, Any]:
        """A job's recipe, as its plugin would be now, for the user to look through."""
        job = await self.manager.get_job(job_id)
        kept = await asyncio.to_thread(self._read, job_id) if job_id in self.sites else None
        if kept is None:
            raise JobError("No recipe to review for this download", 404)
        what = _learned(kept.get("learned"))
        site = self.sites[job_id]
        if (found := await asyncio.to_thread(self._proposed, job.url, site, what)) is None:
            await self.drop(job_id)  # (merged from another download's meanwhile, say)
            raise JobError("The recipe has all of it already")
        name, is_new, made = found
        left = {"ads": what.ads, "nowhere": what.nowhere} if what else {"ads": 0, "nowhere": 0}
        return {"plugin": name, "new": is_new, **asdict(made), **left}

    async def recording(self, job_id: str) -> bytes:
        """The recording that a job's recipe is from, a HAR."""
        await self.manager.get_job(job_id)
        folder = self.settings.jobs_dir / job_id
        packed = await asyncio.to_thread(safefs.read, folder / HAR, folder)
        if packed is None:
            raise JobError("No recording for this download", 404)
        return await asyncio.to_thread(gzip.decompress, packed)

    async def drop(self, job_id: str) -> None:
        """A job has none to look through any more."""
        self.sites.pop(job_id, None)
        folder = self.settings.jobs_dir / job_id
        for name in (RECIPE, HAR):
            await asyncio.to_thread(safefs.unlink, folder / name, folder)
        self.manager.publish(await self.manager.get_job(job_id))

    async def settled(self, job_id: str) -> None:
        """The user has merged a job's recipe, or ignored it: what they said of its host's pages
        went with it, and other downloads' that have nothing new now go too."""
        site = self.sites.get(job_id, "")
        if self._said.pop(site, None):
            await self.store.set_setting(MEANINGS, json.dumps(self._said))
        await self.drop(job_id)
        self.manager.solving.look_again()  # (those that wait for a recipe have one, maybe)
        for other in [other for other, its in self.sites.items() if its == site]:
            with contextlib.suppress(JobError):
                await self.review(other)

    def removed(self, job_id: str) -> None:
        self.sites.pop(job_id, None)


def _learned(kept: Any) -> Learned | None:
    if not isinstance(kept, dict):
        return None
    return Learned(**{**kept, "steps": [Step(**step) for step in kept["steps"]]})


def _unused(site: str, names: Collection[str]) -> str:
    """A new plugin's name, by its host's domain: "vault" of "vault.example"."""
    whole = site.replace(".", "-")
    for name in (site.split(".")[0], whole, *(f"{whole}-{n}" for n in range(2, 100))):
        if name not in names:
            return name
    raise JobError(f"Too many plugins for {site}")
