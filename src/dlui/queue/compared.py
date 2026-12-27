"""The files compared (``queue.copies``), as the database keeps them: what's known of each, and its
copies. As dl-ui starts again they're all there, and only what changed since is read again (each
picture's fingerprint is a small file of its own: thousands of them took a slow disk minutes) and
compared again."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from dlui.alike import Clip, Likeness, Print

# Goes up as what's kept of a file changes (what its name is compared as, say): what an older dl-ui
# kept isn't used then
VERSION = 1


@dataclass
class Compared:
    """The files compared, as they were kept, by which each is: what their jobs' listings say of
    them, and their names and sizes there; what the download folder does, and (by path) their
    sizes and times there, and their checksums; and the copies each has, and when it last got
    one."""

    from_jobs: dict[str, Print] = field(default_factory=dict)
    listed: dict[str, tuple[str, int | None]] = field(default_factory=dict)
    from_disk: dict[str, Print] = field(default_factory=dict)
    disk: dict[str, tuple[int, str]] = field(default_factory=dict)
    sums: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    pairs: dict[str, dict[str, Likeness]] = field(default_factory=dict)
    updated: dict[str, float] = field(default_factory=dict)


def packed(p: Print | None, *more: Any) -> str | None:
    """What's compared of a file, and ``more`` that's kept with it; None for nothing."""
    if p is None:
        return None
    clips = [[clip.at_start, *clip.frames] for clip in p.clips]
    said = [p.video, p.name, p.picture, clips, p.checksum, p.width, p.height, p.duration, p.own]
    return json.dumps([*said, *more], ensure_ascii=False, separators=(",", ":"))


def _unpacked(key: str, said: str) -> tuple[Print, list[Any]]:
    video, name, picture, clips, checksum, width, height, duration, own, *more = json.loads(said)
    clips = tuple(Clip(tuple(frames), at_start) for at_start, *frames in clips)
    return Print(key, video, name, picture, clips, checksum, width, height, duration, own), more


def unpacked(files: Iterable[Mapping[str, Any]], copies: Iterable[tuple[Any, ...]]) -> Compared:
    """The files compared, from the rows kept of them (``Store.compared``)."""
    kept = Compared()
    for key, job, disk, updated in files:
        if updated is not None:
            kept.updated[key] = updated
        if job is not None:
            kept.from_jobs[key], listed = _unpacked(key, job)
            if listed[0] is not None:
                kept.listed[key] = (listed[0], listed[1])
        if disk is not None:
            kept.from_disk[key], (size, modified, part, whole) = _unpacked(key, disk)
            kept.disk[key[2:]] = (size, modified)
            if part is not None:
                kept.sums[key[2:]] = (part, whole)
    for a, b, visual, named, overall, exact in copies:
        kept.pairs.setdefault(a, {})[b] = Likeness(visual, named, overall, bool(exact))
    return kept
