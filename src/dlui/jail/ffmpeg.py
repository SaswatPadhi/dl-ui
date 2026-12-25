"""FFmpeg and ffprobe as the tools run them: through ``dlui-ffmpeg``, from a folder at the
front of their PATH.

yt-dlp hands FFmpeg what it can't download itself, such as live streams, with its proxy as
``http_proxy``. FFmpeg goes through ``http://`` proxies only, and only over http(s): any
other URL, or through any other proxy, it fetches directly. So in a download through a
proxy profile (dl-ui names its proxy in ``ALL_PROXY``), FFmpeg fetches nothing that it
would fetch around the profile: it stops instead.
"""

from __future__ import annotations

import atexit
import os
import re
import shutil
import sys
import sysconfig
import tempfile
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

_URL = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)
_LOCAL = ("file:", "pipe:", "fd:", "data:", "/")


def around(args: list[str], proxy: str) -> str | None:
    """The first URL in FFmpeg's ``args`` that it would fetch around ``proxy``: an input
    (``-i``) that isn't a local file, or any other argument that is a URL."""
    for i, arg in enumerate(args):
        if arg == "-" or arg.startswith(_LOCAL):
            continue
        remote = ":" in arg if i and args[i - 1] == "-i" else bool(_URL.match(arg))
        if remote and not (proxy.startswith("http://") and arg.startswith(("http://", "https://"))):
            return arg
    return None


@cache
def folder() -> Path:
    """A folder with this as ``ffmpeg`` and ``ffprobe``, for the tools."""
    script = Path(sysconfig.get_path("scripts")) / "dlui-ffmpeg"
    path = Path(tempfile.mkdtemp(prefix="dl-ui-ffmpeg-"))
    atexit.register(shutil.rmtree, path, True)
    for name in ("ffmpeg", "ffprobe"):
        if shutil.which(name):
            (path / name).symlink_to(script)
    return path


def main() -> None:
    name = "ffprobe" if "ffprobe" in os.path.basename(sys.argv[0]) else "ffmpeg"
    args = sys.argv[1:]
    proxy = os.environ.get("http_proxy", "")  # FFmpeg goes by this one, which yt-dlp sets
    if os.environ.get("ALL_PROXY") and (url := around(args, proxy)):
        where = urlsplit(url)
        sys.exit(
            f"dl-ui: FFmpeg would fetch {where.scheme}://{where.hostname or '…'} around "
            "the proxy profile, so it doesn't"
        )
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    path = os.environ.get("PATH", "").split(os.pathsep)
    real = shutil.which(name, path=os.pathsep.join(p for p in path if os.path.abspath(p) != here))
    if not real:
        sys.exit(f"dl-ui: {name} not found")
    os.execv(real, [real, *args])
