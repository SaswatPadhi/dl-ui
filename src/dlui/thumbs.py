"""Small pictures of listed files, to choose them from a grid.

Each picture is fetched once, the way the job fetches its files (through its
proxy), shrunk, and kept in the job's directory. A file is given up on only when
it's too big, or when the server calls it a picture that Pillow can't read (such
as HEIC); anything else (the network, the server, the disk, or an error page in
place of the picture) is tried again next time. Only pictures that Pillow decodes
are served, re-encoded, so a fetched file never reaches the browser as is.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
from pathlib import Path

from PIL import Image, ImageOps

from dlui.downloaders import RunContext
from dlui.downloaders.base import fetch_args
from dlui.proxies import scrubbed_env

log = logging.getLogger(__name__)

SIZE = 360  # pixels, the longer side
MAX_PIXELS = 50_000_000  # bigger pictures aren't decoded
MAX_DOWNLOAD = "25M"


def thumb_id(url: str) -> str:
    """The name a picture is kept under; it changes with the picture's URL."""
    return hashlib.sha256(url.encode()).hexdigest()[:16]


async def thumbnail(url: str, ctx: RunContext) -> Path | None:
    """The kept picture of ``url``, fetched first if need be; None if there is none."""
    folder = ctx.job_dir / "thumbs"
    path = folder / f"{thumb_id(url)}.webp"
    failed = path.with_suffix(".none")  # tried before: no picture
    if path.exists() or failed.exists():
        return path if path.exists() else None
    if not url.startswith(("http://", "https://")):  # never a local file, say
        return None
    try:
        folder.mkdir(exist_ok=True)
        if await _fetch(url, ctx, path):
            return path
        failed.touch()
    except OSError as exc:  # the network, the server or the disk: maybe next time
        log.info("no picture in %s for now: %s", folder, exc)
    return None


async def _fetch(url: str, ctx: RunContext, path: Path) -> bool:
    """Keep a small copy of the picture at ``url`` in ``path``; False if it isn't one."""
    download = path.with_name(f"{path.stem}-{secrets.token_hex(4)}.part")
    proc = await asyncio.create_subprocess_exec(
        *fetch_args(ctx),
        *("--fail", "--max-filesize", MAX_DOWNLOAD, "--output", str(download)),
        *("--write-out", "%{content_type}", "--", url),
        env=scrubbed_env(dict(os.environ)),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await proc.communicate()
        if proc.returncode == 63:  # bigger than MAX_DOWNLOAD
            return False
        if proc.returncode:
            raise OSError(err.decode(errors="replace").strip() or f"curl: {proc.returncode}")
        if await asyncio.to_thread(_shrink, download, path):
            return True
        kind = out.decode(errors="replace").strip()
        if not kind.startswith("image/"):  # e.g. an error page: maybe next time
            raise OSError(f"got {kind or 'something'} instead of a picture")
        return False
    finally:
        if proc.returncode is None:
            proc.kill()
        download.unlink(missing_ok=True)


def _shrink(source: Path, dest: Path) -> bool:
    """Save a small copy of the picture in ``source``; False if it isn't one."""
    try:
        with Image.open(source) as image:
            if image.width * image.height > MAX_PIXELS:
                return False
            image.draft("RGB", (SIZE, SIZE))  # JPEG: decode at a fraction of the size
            image.thumbnail((SIZE, SIZE))
            small = ImageOps.exif_transpose(image).convert("RGBA")
    except Exception:  # anything Pillow can't read
        return False
    part = dest.with_name(f"{dest.stem}-{secrets.token_hex(4)}.tmp")
    try:
        small.save(part, "WEBP", quality=80)
        part.replace(dest)  # whole files only, even with two requests at once
    finally:
        part.unlink(missing_ok=True)  # what's left of it on a full disk
    return True
