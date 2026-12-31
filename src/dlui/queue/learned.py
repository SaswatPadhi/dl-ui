"""Plugins learned from what the user did by hand in a file host's browser (``filehosts.learning``).
Each is kept in its job's folder, with the recording that it's from, till they've looked through it:
then it's merged into their plugins, or ignored. It's used for nothing before. So is what a run
that a host's plugin did by itself showed to be better in it (``improve``).

And recordings, saved for good (anonymous: ``filehosts.anonymous``), for a host's plugin to be tried
on whenever it's edited (``filehosts.checking``): the one that each change of it came from; and that
of a run which it got through by another route than in any saved before. The last ``MOST`` of each
host's are.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import re
import zlib
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dlui import __version__, safefs
from dlui.errors import JobError
from dlui.filehosts.anonymous import anonymous
from dlui.filehosts.checking import Checked, check
from dlui.filehosts.hosts import KNOWN, PLUGINS, Host
from dlui.filehosts.learning import COUNTED, PRESSED, Learned, Step, file_name, learn
from dlui.filehosts.proposals import Ended, Proposal, extended, improved, new
from dlui.filehosts.recording import WORDS, Recording
from dlui.store import Job

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

# In a job's folder: what it's of and what the user said of its parts, its recording, and that as
# other tools read it
PLUGIN, RECORDING, HAR = "plugin.json", "recording.json.gz", "recording.har.gz"
ENDING = ".json.gz"
BIGGEST = 4 * WORDS  # bytes of a recording, at most: what was told, with what's left out as usual
TRIES = 20  # to make up codes that are ones for the host's links too ("[a-z2-7]{16}", say)
MEANINGS = "page_marks"  # the setting: what the user said that hosts' pages mean, by domain
IGNORED = "plugin_ignored"  # and what's better in their plugins, but not for the user


class LearnedPlugins:
    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.settings = manager.settings
        self.store = manager.store
        self.sites: dict[str, str] = {}  # the jobs that have one to look through: its host's domain
        self.better: set[str] = (
            set()
        )  # those of them whose host's plugin works, but could be better
        self._said: dict[str, list[dict[str, Any]]] = {}  # MEANINGS
        self._ignored: dict[str, list[str]] = {}  # IGNORED, by plugins' names
        self._turn = asyncio.Lock()  # one thing after another: what's learned, said, or settled

    async def start(self) -> None:
        with contextlib.suppress(ValueError):
            self._said = json.loads(await self.store.get_setting(MEANINGS) or "{}")
            self._ignored = json.loads(await self.store.get_setting(IGNORED) or "{}")
        kept = await asyncio.to_thread(lambda: dict(self._kept()))
        self.sites = {job_id: str(one.get("site")) for job_id, one in kept.items()}
        self.better = {job_id for job_id, one in kept.items() if one.get("improves")}

    def _kept(self) -> Iterator[tuple[str, dict[str, Any]]]:
        for path in self.settings.jobs_dir.glob(f"*/{PLUGIN}"):
            if (kept := self._read(path.parent.name)) is not None:
                yield path.parent.name, kept

    def _read(self, job_id: str) -> dict[str, Any] | None:
        folder = self.settings.jobs_dir / job_id
        with contextlib.suppress(OSError, ValueError):
            kept = json.loads(safefs.text(folder / PLUGIN, folder) or "null")
            return kept if isinstance(kept, dict) else None
        return None

    async def by_hand(
        self,
        job: Job,
        recording: Recording,
        file: str | None,
        said: Collection[Step],
        firefox: str,
        address: str | None,
    ) -> bool:
        """What the user did in a job's browser, now that it's closed: up to its ``file``, if they
        got there, and what they ``said`` that pages mean. Whether it makes a plugin, or adds to
        their host's, for them to look through. What was said of a host without one is kept for
        when there is one."""
        site = Host.unknown(job.url).id

        def work() -> bool:
            what = learn(recording, file) if file else None
            if self._proposed(job.url, site, what) is None:
                return False
            folder = self._keep(job.id, recording, firefox, address)
            kept = {"site": site, "file": file, "tags": {}}
            safefs.write(folder / PLUGIN, folder, json.dumps(kept))
            return True

        async with self._turn:
            if said:
                known = self._said.setdefault(site, [])
                known += [step for one in said if (step := asdict(one)) not in known]
                await self.store.set_setting(MEANINGS, json.dumps(self._said))
            try:
                made = await asyncio.to_thread(work)
            except Exception:  # (its file is there all the same)
                log.exception("Job %s: failed to learn a plugin", job.id)
                return False
            if made:
                self.sites[job.id] = site
                self.better.discard(job.id)
        return made

    def _keep(self, job_id: str, recording: Recording, firefox: str, address: str | None) -> Path:
        """Keep a recording in its job's folder, as it's learned from, and as a HAR."""
        folder = self.settings.jobs_dir / job_id
        har = json.dumps(recording.har(__version__, firefox, address))
        safefs.write(folder / HAR, folder, gzip.compress(har.encode()))
        safefs.write(folder / RECORDING, folder, _packed(recording.kept()))
        return folder

    async def improve(
        self,
        job: Job,
        recording: Recording | None = None,
        file: str | None = None,
        ended: Ended | None = None,
        firefox: str = "",
        address: str | None = None,
        whole: bool = False,
    ) -> bool:
        """A host's plugin did a run by itself: up to its ``file``, or to how it ``ended``; or no
        part of the file could be had (``whole``). Whether that showed what's better in it, for the
        user to look through. One download of a host's has that at a time."""
        site = Host.unknown(job.url).id

        def work() -> bool:
            kept = self._read(job.id) if job.id in self.better else None
            what = learn(recording, file) if recording and file else None
            if what is None and kept and kept["file"]:
                what = learn(self._recording(job.id), kept["file"])
            old = kept or {"site": site, "file": None, "tags": {}, "ended": None, "whole": False}
            now = {**old, "file": file or old["file"], "ended": ended or old["ended"]}
            now |= {"whole": whole or old["whole"], "improves": True}
            if self._improved(job.url, now, what) is None:
                return False
            if recording and (file or not old["file"]):
                self._keep(job.id, recording, firefox, address)
            folder = self.settings.jobs_dir / job.id
            safefs.write(folder / PLUGIN, folder, json.dumps(now))
            return True

        async with self._turn:
            others = {its for other, its in self.sites.items() if other != job.id}
            if site in others or (job.id in self.sites and job.id not in self.better):
                return False
            try:
                made = await asyncio.to_thread(work)
            except Exception:  # (its file is there all the same)
                log.exception("Job %s: failed to improve a plugin", job.id)
                return False
            if made:
                self.sites[job.id] = site
                self.better.add(job.id)
        return made

    def _improved(
        self, url: str, kept: dict[str, Any], what: Learned | None
    ) -> tuple[str, bool, Proposal] | None:
        """The plugin for a link's host with what a run of its showed to be better."""
        KNOWN.look(self.settings.config_dir)
        if (host := KNOWN.of(url)) is None or not host.plugin:
            return None
        name, text = self._plugin(host.id)
        ended, ignored = kept["ended"], self._ignored.get(name, ())
        made = improved(text, host, what, ended and tuple(ended), kept["whole"], ignored)
        return made and (name, False, made)

    def _recording(self, job_id: str) -> Recording:
        """The recording kept in a job's folder; a JobError if it can't be read."""
        folder = self.settings.jobs_dir / job_id
        try:
            return Recording.again(_unpacked(safefs.read(folder / RECORDING, folder)))
        except ValueError as exc:
            raise JobError(f"Cannot read the recording: {exc}") from None

    def _proposed(
        self, url: str, site: str, what: Learned | None
    ) -> tuple[str, bool, Proposal] | None:
        """The plugin for a link's host as it would be with what was learned: its name, whether
        it's a new one, and its text. None: there's nothing new in it."""
        said = [Step(**step) for step in self._said.get(site, ())]
        KNOWN.look(self.settings.config_dir)
        if (host := KNOWN.of(url)) is None:
            return what and (_unused(site, KNOWN.plugins), True, new(what, said))
        name, text = self._plugin(host.id)
        made = extended(text, what, said)
        return made and (name, False, made)

    def _plugin(self, name: str) -> tuple[str, str]:
        """The plugin that has a host's steps, and its text: its own, or the one that it's like."""
        folder = self.settings.config_dir / PLUGINS
        text = (folder / f"{name}.json").read_text("utf-8")
        given = json.loads(text)
        if "steps" not in given and isinstance(like := given.get("like"), str):
            return like, (folder / f"{like}.json").read_text("utf-8")
        return name, text

    # --- looked through -------------------------------------------------------------------------

    async def review(self, job_id: str, said: tuple[int, str] | None = None) -> dict[str, Any]:
        """A job's plugin, as it would be now, for the user to look through, with its
        recording's parts, and how it does on that one and those saved. ``said``: what they say now
        that a part is (its ``id``, and its tag)."""
        async with self._turn:
            return await self._review(await self.manager.get_job(job_id), said)

    async def _review(self, job: Job, said: tuple[int, str] | None = None) -> dict[str, Any]:
        site = self.sites.get(job.id)
        kept = await asyncio.to_thread(self._read, job.id) if site else None
        if site is None or kept is None:
            raise JobError("No plugin to review for this download", 404)
        made = await asyncio.to_thread(self._reviewed, job, site, kept, said)
        if made is None:
            await self._drop(job.id)  # (merged from another download's meanwhile, say)
            raise JobError("The plugin is already up to date")
        return made

    def _reviewed(
        self, job: Job, site: str, kept: dict[str, Any], said: tuple[int, str] | None
    ) -> dict[str, Any] | None:
        folder, file = self.settings.jobs_dir / job.id, kept["file"]
        better = bool(kept.get("improves"))
        recording = self._recording(job.id) if file or not better else None
        tags = _tags(kept)
        if said:
            tags = _tagged(tags, said, learn(recording, file) if recording and file else None)
            safefs.write(folder / PLUGIN, folder, json.dumps({**kept, "tags": tags}))
        what = learn(recording, file, tags) if recording and file else None
        found = (
            self._improved(job.url, kept, what) if better else self._proposed(job.url, site, what)
        )
        if found is None:
            if not tags:
                return None
            host = KNOWN.of(job.url)  # (the user has left out all that's new)
            assert host
            name, text = self._plugin(host.id)
            found = name, False, Proposal(text, [], [])
        name, is_new, made = found
        host = next((h for h in KNOWN.edited(name, made.text).values() if h.of(job.url)), None)
        done = check(recording, _plugin(host), file, tags) if host and recording and file else None
        return {
            "plugin": f"{name}.json",
            "new": is_new,
            "improves": better,
            **asdict(made),
            "parts": [asdict(part) for part in what.parts] if what else [],
            "check": done and _result(done),
            "saved": self._tried(name, made.text),
        }

    async def recording(self, job_id: str) -> bytes:
        """The recording that a job's plugin is from, a HAR."""
        await self.manager.get_job(job_id)
        folder = self.settings.jobs_dir / job_id
        packed = await asyncio.to_thread(safefs.read, folder / HAR, folder)
        if packed is None:
            raise JobError("No recording for this download", 404)
        try:
            return await asyncio.to_thread(_unzipped, packed, safefs.LIMIT)
        except ValueError as exc:
            raise JobError(f"Cannot read the recording: {exc}") from None

    async def _drop(self, job_id: str) -> None:
        """A job has none to look through any more."""
        self.removed(job_id)
        folder = self.settings.jobs_dir / job_id
        for name in (PLUGIN, RECORDING, HAR):
            await asyncio.to_thread(safefs.unlink, folder / name, folder)
        self.manager.publish(await self.manager.get_job(job_id))

    async def settled(self, job_id: str, merged: bool) -> None:
        """The user has ``merged`` a job's plugin, or ignored it: what they said of its host's pages
        went with it, and other downloads' that have nothing new now go too. What was merged has
        its recording saved; what's better in one that works isn't said again, once ignored."""
        async with self._turn:
            site = self.sites.get(job_id, "")
            if merged and site:
                await self._merged(await self.manager.get_job(job_id))
            elif job_id in self.better:
                with contextlib.suppress(JobError):
                    made = await self._review(await self.manager.get_job(job_id))
                    known = self._ignored.setdefault(made["plugin"].removesuffix(".json"), [])
                    known += [why for why in made["better"] if why not in known]
                    await self.store.set_setting(IGNORED, json.dumps(self._ignored))
            if job_id not in self.better and self._said.pop(site, None):
                await self.store.set_setting(MEANINGS, json.dumps(self._said))
            await self._drop(job_id)
            self.manager.solving.look_again()  # (those that wait for a plugin have one, maybe)
            for other in [other for other, its in self.sites.items() if its == site]:
                with contextlib.suppress(JobError):
                    await self._review(await self.manager.get_job(other))

    def removed(self, job_id: str) -> None:
        self.sites.pop(job_id, None)
        self.better.discard(job_id)

    # --- saved recordings -----------------------------------------------------------------------

    async def _merged(self, job: Job) -> None:
        """Save the recording that a job's plugin is from, now that it's merged."""

        def work() -> None:
            KNOWN.look(self.settings.config_dir)
            kept = self._read(job.id)
            host = KNOWN.of(job.url)
            if host and kept and kept["file"]:
                self._save(host, job, self._recording(job.id), kept["file"], _tags(kept))

        try:
            await asyncio.to_thread(work)
        except Exception:  # (its plugin's merged all the same)
            log.exception("Job %s: failed to save its recording", job.id)

    async def by_itself(self, job: Job, host_id: str, recording: Recording, file: str) -> bool:
        """A host's plugin got to a file by itself: the recording's saved, if none of those that
        are has that route, as far as the plugin tells now. Whether it has been."""

        def work() -> bool:
            KNOWN.look(self.settings.config_dir)
            host = KNOWN.of(job.url)
            if not host or host.id != host_id or not host.plugin:  # (edited meanwhile)
                return False
            took = check(recording, plugin := _plugin(host), file)
            if took.why is not None:
                return False
            for _, kept in self._saved(host.id):
                done = check(Recording.again(kept), plugin, kept["file"], _tags(kept))
                if done.why is None and done.way == took.way:
                    return False
            return self._save(host, job, recording, file, {})

        try:
            async with self._turn:
                return await asyncio.to_thread(work)
        except Exception:
            log.exception("Job %s: failed to save its recording", job.id)
            return False

    def _save(
        self, host: Host, job: Job, recording: Recording, file: str, tags: Mapping[int, str]
    ) -> bool:
        """Save a recording as a host's, unless a plugin does otherwise on it once it's anonymous.
        Whether it has been."""
        title = job.title if re.search(r"\.\w{2,5}$", job.title or "") else None
        link = host.of(job.url) or {}
        names = [link.get("id"), link.get("name"), file_name(file), title]
        plugin = _plugin(host)
        did = check(recording, plugin, file, tags)
        for _ in range(TRIES):
            kept = anonymous({**recording.kept(), "file": file}, [name for name in names if name])
            does = check(Recording.again(kept), plugin, kept["file"], tags)
            if (did.stop, did.way) == (does.stop, does.way):
                break
        else:
            log.warning("Job %s: its recording was not saved: it cannot be anonymized", job.id)
            return False
        folder, at = self.settings.recordings_dir / host.id, datetime.now(UTC)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{at:%Y%m%d-%H%M%S-%f}{ENDING}"
        kept |= {"at": at.isoformat(timespec="seconds"), "tags": tags}
        safefs.write(path, folder, _packed(kept))
        self._prune(folder)
        return True

    def _prune(self, folder: Path) -> None:
        """Delete a host's oldest, but for as many as Settings has kept."""
        for old in sorted(folder.glob(f"*{ENDING}"), reverse=True)[self.manager.keep.recordings :]:
            safefs.unlink(old, folder)

    async def prune(self) -> None:
        """Settings may have fewer kept now."""
        folders = self.settings.recordings_dir.glob("*")
        await asyncio.to_thread(lambda: [self._prune(folder) for folder in folders])

    def _saved(self, host: str) -> Iterator[tuple[str, dict[str, Any]]]:
        """A host's, the newest first, by their names."""
        top = self.settings.recordings_dir
        for path in sorted((top / host).glob(f"*{ENDING}"), reverse=True):
            with contextlib.suppress(OSError, ValueError):
                yield path.name.removesuffix(ENDING), _unpacked(safefs.read(path, top))

    def _tried(self, plugin: str, text: str) -> list[dict[str, Any]]:
        """A plugin with that text, tried on each of the recordings saved of the hosts that go by
        it: when each is from, and how it did."""
        found = []
        for host in KNOWN.edited(plugin, text).values():
            for name, kept in self._saved(host.id):
                recording, tags = Recording.again(kept), _tags(kept)
                done = check(recording, _plugin(host), kept["file"], tags)
                found.append({"host": host.id, "name": name, "at": kept["at"], **_result(done)})
        return sorted(found, key=lambda one: one["name"], reverse=True)

    async def tried(self, plugin: str, text: str) -> list[dict[str, Any]]:
        """The same, as the user edits it. A NotOne if it's no plugin."""
        await asyncio.to_thread(KNOWN.look, self.settings.config_dir)
        return await asyncio.to_thread(self._tried, plugin, text)

    async def forget(self, host: str, name: str) -> None:
        """Delete one of a host's."""
        top = self.settings.recordings_dir
        path = top / host / f"{name}{ENDING}"
        if path not in top.glob(f"*/*{ENDING}"):
            raise JobError("Recording not found", 404)
        await asyncio.to_thread(safefs.unlink, path, top)


def _plugin(host: Host) -> dict[str, Any]:
    """A host's plugin, as it's tried: the browser's part, and which links are its."""
    return {**(host.plugin or {}), "links": host.links.pattern}


def _result(done: Checked) -> dict[str, Any]:
    """How a plugin did on a recording, for the page."""
    return {key: getattr(done, key) for key in ("stop", "where", "why", "unsure")}


def _tagged(tags: dict[int, str], said: tuple[int, str], what: Learned | None) -> dict[int, str]:
    """The user's tags with one more; or less, if it's what the recording says by itself. A
    JobError if there's no such part, or it can't be that."""
    id_, tag = said
    part = next((part for part in what.parts if part.id == id_), None) if what else None
    if not part or part.fixed or tag not in (COUNTED if part.kind == "count" else PRESSED):
        raise JobError("Recording part not found", 422)
    others = {other: was for other, was in tags.items() if other != id_}
    return others if part.tag == tag else {**others, id_: tag}


def _tags(kept: dict[str, Any]) -> dict[int, str]:
    return {int(id_): tag for id_, tag in kept["tags"].items()}


def _packed(what: dict[str, Any]) -> bytes:
    return gzip.compress(json.dumps(what, ensure_ascii=False).encode())


def _unpacked(packed: bytes | None) -> dict[str, Any]:
    if packed is None:
        raise ValueError("no recording")
    return json.loads(_unzipped(packed, BIGGEST))


def _unzipped(packed: bytes, most: int) -> bytes:
    """What was packed; a ValueError if it's over ``most`` bytes (a job's folder is its tool's to
    write in too), or not all there."""
    unpack = zlib.decompressobj(wbits=31)  # (gzip's)
    try:
        data = unpack.decompress(packed, most)
    except zlib.error as exc:
        raise ValueError(f"invalid data: {exc}") from None
    if not unpack.eof:
        raise ValueError(f"larger than {most >> 20} MB, or incomplete")
    return data


def _unused(site: str, names: Collection[str]) -> str:
    """A new plugin's name, by its host's domain: "vault" of "vault.example"."""
    whole = site.replace(".", "-")
    for name in (site.split(".")[0], whole, *(f"{whole}-{n}" for n in range(2, 100))):
        if name not in names:
            return name
    raise JobError(f"Too many plugins for {site}")
