"""Where dl-ui keeps things, /downloads, /config and /cache: whether downloads can start (the folder
is there and can be written, and there's space), and what's mounted there (Docker's anonymous
volumes told apart)."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
from pathlib import Path

from dlui.config import Settings

log = logging.getLogger(__name__)

MIN_CONFIG_FREE = 50 * 1024**2  # bytes free in /config (database, logs), and /cache, to start jobs
# Where Docker (or Podman) keeps an anonymous volume: one it made for the image's VOLUME, as
# nothing was mounted there. The name is 64 hex digits; a named volume's is its name.
ANONYMOUS_VOLUME = re.compile(r"/volumes/[0-9a-f]{64}/_data$")
MOUNTINFO = Path("/proc/self/mountinfo")


def _unescaped(field: str) -> str:
    """A path from /proc/self/mountinfo, whose spaces and such are octal escapes (``\\040``)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def mount_points() -> list[Path]:
    """Where file systems are mounted, as /proc/self/mountinfo says; none where it can't be read
    (not Linux, say)."""
    try:
        lines = MOUNTINFO.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return [Path(_unescaped(fields[4])) for line in lines if len(fields := line.split()) >= 5]


def anonymous_volume(path: Path) -> tuple[str, str] | None:
    """Where ``path``'s mount is, and its source, if it's an anonymous volume (Docker's or
    Podman's); else None, also where that can't be told (not Linux, say)."""
    try:
        lines = MOUNTINFO.read_text(errors="replace").splitlines()
        target = path.resolve()
    except (OSError, RuntimeError):
        return None
    found = None  # the deepest mount that holds it; of those at one place, the last (on top)
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        point = Path(_unescaped(fields[4]))
        if (point == target or point in target.parents) and (
            found is None or len(point.parts) >= len(found[0].parts)
        ):
            found = point, _unescaped(fields[3])
    if found and ANONYMOUS_VOLUME.search(found[1]):
        return str(found[0]), found[1]
    return None


def anonymous_volumes(settings: Settings) -> list[str]:
    """The folders of dl-ui's (/config, /downloads, /cache) that are on anonymous volumes, by
    where they're mounted: Docker made them as nothing was mounted there, so they're
    hard to find and easy to lose (``docker volume prune`` deletes them once the
    container is gone, and ``docker run`` gives a new container new ones)."""
    found = {}
    for path in (settings.config_dir, settings.download_dir, settings.cache_dir):
        if (mount := anonymous_volume(path)) and mount[0] not in found:
            found[mount[0]] = mount[1]
            log.warning(
                "%s is on an anonymous volume (%s) because nothing is mounted there: mount a "
                "folder or a named volume there to keep its contents",
                mount[0],
                mount[1],
            )
    return sorted(found)


def problem(settings: Settings) -> str | None:
    """Why downloads can't start right now (or None if they can). The queue
    pauses for it, and resumes by itself once it's solved."""
    target, min_free = settings.download_dir, settings.min_free_gb
    for path in (target, settings.cache_dir):
        if not path.is_dir():
            return f"{path} does not exist. Is its volume mounted?"
        if not os.access(path, os.W_OK | os.X_OK):
            return (
                f"Cannot write to {path}. Check the folder's owner and permissions "
                "(or DOCKER_UID/DOCKER_GID)."
            )
    with contextlib.suppress(OSError):
        if min_free > 0 and shutil.disk_usage(target).free < min_free * 1024**3:
            return f"Less than {min_free:g} GB free in {target}. Free up some space."
        for path, what in (
            (settings.config_dir, "the database and logs"),
            (settings.cache_dir, "thumbnails and previews"),
        ):
            if shutil.disk_usage(path).free < MIN_CONFIG_FREE:
                return f"Less than 50 MB free in {path} ({what})."
    return None
