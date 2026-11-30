"""Small pictures of listed files, to choose them from a grid.

Each picture is fetched once, the way the job fetches its files (through its
proxy), shrunk, and kept in the job's directory. Only pictures that Pillow
decodes are served, re-encoded, so a fetched file never reaches the browser as is.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
from pathlib import Path

from PIL import Image, ImageOps

from dlui.downloaders import RunContext
from dlui.downloaders.base import fetch_args
from dlui.proxies import scrubbed_env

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
    folder.mkdir(exist_ok=True)
    download = folder / f"{path.stem}-{secrets.token_hex(4)}.part"
    proc = await asyncio.create_subprocess_exec(
        *fetch_args(ctx),
        *("--fail", "--max-filesize", MAX_DOWNLOAD, "--output", str(download), "--", url),
        env=scrubbed_env(dict(os.environ)),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        ok = await proc.wait() == 0 and await asyncio.to_thread(_shrink, download, path)
    finally:
        if proc.returncode is None:
            proc.kill()
        download.unlink(missing_ok=True)
    if not ok:
        failed.touch()
    return path if ok else None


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
    small.save(part, "WEBP", quality=80)
    part.replace(dest)  # whole files only, even with two requests at once
    return True
