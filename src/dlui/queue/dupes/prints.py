"""What's compared of each file, read from what's there already: of a job's file, from its listing
and what's kept of its picture and clips; of one in the download folder, from what's kept of it
there. Nothing's fetched for it, or made."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from dlui import alike, safefs
from dlui.alike import Clip, Print
from dlui.disk import browse, peeks, sums
from dlui.media import previews, thumbs
from dlui.media.previews import MOST_CLIPS, preview_id
from dlui.media.thumbs import thumb_id
from dlui.queue.tasks import CLIPS, PICTURES

if TYPE_CHECKING:
    from dlui.downloaders import Downloader, Item
    from dlui.queue.dupes.copies import Copies

FEW = 100  # files of the download folder's: so many at most are just downloaded, or looked for


def video(name: str, tool: Downloader | None = None, item: Item | None = None) -> bool | None:
    """Whether a file is a video (True) or a picture (False) by its name, as the Downloads window
    has them (``browse.kind``: whatever Python's types say there); None for neither. A job's file
    of a name that says nothing (yt-dlp's, named by their titles: "x.zip" too), a video if its
    tool says it may be (as its picture's made of it: ``pictures.pictured``)."""
    kind = browse.kind(name)
    if kind in (None, "archive") and tool and item and tool.previews(item):
        return True
    return True if kind == "video" else False if kind == "image" else None


def key_of(job_id: str, item: Item) -> str:
    """Which file a job's file is, as compared: downloaded, where it is (the same file, whichever
    jobs have it); else its job and its number."""
    return f"p:{item.path}" if item.done and item.path else f"j:{job_id}:{item.idx}"


def merged(job: Print | None, disk: Print | None) -> Print | None:
    """What's compared of a file: what its job's listing says, with the fingerprint the download
    folder's kept of it (the file's own) if that has none but a thumbnail's, or none at all, a
    video's clips', if its job's has none, and its checksum; the folder's alone, if no job has
    it."""
    if job is None or disk is None:
        return job or disk
    if disk.picture is not None and (job.picture is None or not job.own):
        job = replace(job, picture=disk.picture, width=disk.width, height=disk.height, own=True)
    if job.video and not job.clips and disk.clips:
        job = replace(job, clips=disk.clips)
    if disk.checksum and not job.checksum:
        job = replace(job, checksum=disk.checksum)
    return job


def _fingerprint(p: Print | None) -> thumbs.Fingerprint | None:
    """A file's picture's fingerprint, as it's known."""
    if p is None or p.picture is None:
        return None
    return thumbs.Fingerprint(p.picture, p.width, p.height)


def _names_of(path: str, size: int, modified: str) -> Iterator[str]:
    """The names that what's kept of a file of the download folder's may have (``peeks``)."""
    name = peeks.key_of(path, size, modified)
    yield from (f"{name}.{ext}" for ext in ("webp", "phash", "none", "sum", "len"))
    if video(path):
        clips = previews.clips_id(name)
        yield from (f"{clips}-{n}.{ext}" for n in range(MOST_CLIPS) for ext in ("mp4", "phash"))


class Reader:
    """What's compared of files, read from what's kept of each: its picture's fingerprint, its
    clips' frames', its checksum. In threads: it changes nothing, and whoever asks keeps what was
    read anew (``pictures``, ``frames``)."""

    def __init__(self, copies: Copies) -> None:
        self.copies = copies
        self.manager = copies.manager
        self.pictures: dict[Path, thumbs.Fingerprint] = {}  # pictures' fingerprints, read once
        self.frames: dict[Path, previews.Frames | None] = {}  # clips' frames', read once

    def of_job(
        self,
        job_id: str,
        items: list[Item],
        folder: Path,
        tool: Downloader | None,
        known: Mapping[str, Print],
    ) -> tuple[
        dict[str, Print],
        dict[Path, thumbs.Fingerprint],
        dict[Path, previews.Frames | None],
        dict[Path, str],
        dict[Path, tuple[str, float]],
    ]:
        """What's compared of a job's files (its folder of pictures and clips: ``folder``): those
        chosen or downloaded, pictures and videos, with what their pictures kept look like (one of
        the file itself first, downloaded), and videos' clips' frames; the fingerprints read anew,
        and the frames'; the pictures kept from before fingerprints (their files' names); and the
        clips without their frames' (``_clips``). Of those ``known`` already, a fingerprint isn't
        read again. (In a thread: it reads, and changes nothing.)"""
        root = self.manager.settings.download_dir
        clips = folder / "previews"
        folder /= "thumbs"
        kept, cut = (self._names(f, root) for f in (folder, clips))
        prints, read, framed, unread, unframed = {}, {}, {}, {}, {}
        for item in items:
            if (
                item.gone
                or not (item.selected or item.done)
                or (moving := video(item.name, tool, item)) is None
            ):
                continue
            was = known.get(key := key_of(job_id, item))
            found, mine = None, f"file:{item.key}"  # (its picture made from the file itself)
            for url in (mine, item.thumb, f"video:{item.key}"):
                if not url:
                    continue
                picture = folder / f"{thumb_id(url)}.webp"
                if found := self.pictures.get(picture):
                    break
                if f"{picture.stem}.phash" in kept:
                    same = was is not None and was.own == (url == mine)
                    if found := (_fingerprint(was) if same else None) or thumbs.fingerprint(
                        picture, root
                    ):
                        read[picture] = found
                        break
                if picture.name in kept and picture not in self.copies.fingerprints.stopped:
                    unread[picture] = item.name
            own = found is None or url == mine  # (else a thumbnail's: a site's picture of it)
            prints[key] = Print(
                key,
                moving,
                alike.name_of(item.name),
                picture=found.looks if found else None,
                clips=self._clips(
                    clips,
                    cut,
                    preview_id(item),
                    framed,
                    unframed,
                    item.name,
                    lambda d=item.duration: d,
                    was.clips if was else (),
                )
                if moving
                else (),
                width=found.width if found and not moving else None,  # (a video's: of no shape)
                height=found.height if found and not moving else None,
                duration=item.duration,
                own=own,
            )
        return prints, read, framed, unread, unframed

    def of_folder(
        self, files: dict[str, tuple[int, str]], known: Collection[str]
    ) -> tuple[
        dict[str, Print],
        dict[str, str],
        dict[str, tuple[str, str]],
        dict[Path, previews.Frames | None],
        dict[Path, tuple[str, float]],
        dict[str, tuple[str, str | None]],
    ]:
        """What's compared of these files of the download folder (by path: their sizes and
        times): their names, and their pictures' fingerprints, videos' clips' frames' and their
        checksums, if they're kept with their pictures and clips; the names their pictures are
        kept under there (by name: their paths), and those whose pictures or clips are still to be
        made (by path: their names, and what they lack: ``_lacks``); the frames read anew; the
        clips without their frames' (``_clips``); and their checksums kept (by path). What's
        ``known`` of some (as dl-ui starts), as they still are, isn't read again. (In a thread: it
        reads, and changes nothing.)"""
        assert self.copies.folder.peeks
        folder, root = self.copies.folder.peeks.folder, self.manager.settings.download_dir
        if len(files) > FEW:
            kept = self._names(folder, root)
        else:
            wanted = (name for path, about in files.items() for name in _names_of(path, *about))
            kept = safefs.there(folder, root, wanted)
        prints, names, unmade, framed, unframed, summed = {}, {}, {}, {}, {}, {}
        for path, (size, modified) in files.items():
            name, moving = path.rpartition("/")[2], video(path) is True
            names[kept_as := peeks.key_of(path, size, modified)] = path
            was = self.copies.folder.prints.get(f"p:{path}") if path in known else None
            found = None
            if f"{kept_as}.phash" in kept:
                found = _fingerprint(was) or thumbs.fingerprint(folder / f"{kept_as}.webp", root)
            if lacks := self._lacks(kept_as, moving, kept):
                unmade[path] = kept_as, lacks
            if f"{kept_as}.sum" in kept and (
                summed_ := (self.copies.checksums.known.get(path) if path in known else None)
                or sums.kept(folder / f"{kept_as}.sum", root)
            ):
                summed[path] = summed_
            prints[f"p:{path}"] = Print(
                f"p:{path}",
                moving,
                alike.name_of(name),
                picture=found.looks if found else None,
                clips=self._clips(
                    folder,
                    kept,
                    previews.clips_id(kept_as),
                    framed,
                    unframed,
                    name,
                    lambda key=kept_as: self._length(folder, kept, key),
                    was.clips if was else (),
                )
                if moving
                else (),
                checksum=summed[path][1] if path in summed else None,
                width=found.width if found and not moving else None,  # (a video's: of no shape)
                height=found.height if found and not moving else None,
            )
        return prints, names, unmade, framed, unframed, summed

    @staticmethod
    def _names(folder: Path, root: Path) -> set[str]:
        """The names in one of dl-ui's folders (none: it isn't there yet)."""
        try:
            return safefs.names(folder, root)
        except OSError:
            return set()

    def _clips(
        self,
        folder: Path,
        kept: set[str],
        clips: str,
        framed: dict[Path, previews.Frames | None],
        unframed: dict[Path, tuple[str, float]],
        name: str,
        duration: Callable[[], float | None],
        known: tuple[Clip, ...],
    ) -> tuple[Clip, ...]:
        """A video's clips, as they were cut (``clips``: their name, ``previews.clips_id``'s), in
        ``folder`` (its names: ``kept``), those whose frames' fingerprints are kept, with them;
        those read anew, in ``framed``; those cut without, in ``unframed``: what each is (a clip
        of the file ``name``), and where it starts in it (as far as its ``duration`` tells). If
        it's ``known`` to have as many, they're those (with something in them, each)."""
        root, cutting = self.manager.settings.download_dir, thumbs.framing()
        there = [at for n in range(MOST_CLIPS) if (at := f"{clips}-{n}.phash") in kept]
        if known and len(there) == len(known):
            for at, clip in zip(there, known, strict=True):
                framed[folder / at] = (clip.at_start, clip.frames)
        found = []
        for n in range(MOST_CLIPS):
            hashed, clip = folder / f"{clips}-{n}.phash", folder / f"{clips}-{n}.mp4"
            if hashed.name not in kept:
                left = (
                    clip not in self.copies.fingerprints.unframeable
                    and clip not in self.copies.fingerprints.stopped
                )
                if clip.name in kept and left and clip not in cutting:  # (cut without)
                    at = previews.starts(duration())  # (as it was cut, as far as it's known)
                    unframed[clip] = (f"{name} · Clip {n + 1}", at[n] if n < len(at) else 1.0)
                continue
            if hashed not in self.frames and hashed not in framed:
                framed[hashed] = previews.frames_of(hashed, root)
            if frames := self.frames.get(hashed, framed.get(hashed)):
                at_start, looks = frames
                found.append(Clip(looks, at_start))
        return tuple(found)

    def _lacks(self, name: str, moving: bool, kept: set[str]) -> str | None:
        """What's still to be made of a file of the download folder's (``name``: its pictures' name
        there, among those ``kept``; ``moving``: a video): its picture (PICTURES), what it looks
        like with it; then a video's clips (CLIPS), if Settings has them ahead of time. None if
        there's nothing, or no picture to be had of it. What was purged (``Temporaries.purge``)
        has its fingerprint still, and isn't made again till a window asks for it."""
        if f"{name}.none" in kept:
            return None
        if f"{name}.phash" not in kept and not (moving and f"{name}.webp" in kept):
            return PICTURES
        if not (moving and previews.chosen.clips_ahead):
            return None
        clips, most = previews.clips_id(name), len(previews.chosen.clip_places)
        there = sum(bool({f"{clips}-{n}.mp4", f"{clips}-{n}.phash"} & kept) for n in range(most))
        if there == most:
            return None
        if there:  # (a short one has one alone)
            assert self.copies.folder.peeks
            most = len(previews.starts(self._length(self.copies.folder.peeks.folder, kept, name)))
        return CLIPS if there < most else None

    def _length(self, folder: Path, kept: set[str], key: str) -> float | None:
        """A video of the download folder's length, as the Downloads window keeps it (``key``: its
        name there, among ``kept``, in ``folder``); None if it's not known."""
        with contextlib.suppress(OSError, ValueError):
            if f"{key}.len" in kept and (
                said := safefs.read(
                    folder / f"{key}.len", self.manager.settings.download_dir, limit=64
                )
            ):
                return float(said)
        return None
