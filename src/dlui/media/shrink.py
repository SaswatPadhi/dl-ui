"""Shrinks a picture for dl-ui's thumbnails (``dlui.media.thumbs``), in a jail of its own: run as

    python -I shrink.py SOURCE DEST SIZE MAX_PIXELS

Pictures come from anywhere, so they're decoded here, never in dl-ui: a bug of a decoder's
(Pillow's, or a library's of its) gets no further than this jail, which connects nowhere,
reads SOURCE and writes DEST's folder alone. The longer side SIZE pixels at most, as WebP.
Exit code 0: DEST written, whole; 1: SOURCE isn't a picture that Pillow reads, or has more
than MAX_PIXELS; 2: DEST couldn't be written (a full disk: maybe next time).
"""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

from PIL import Image, ImageOps


def shrink(source: Path, dest: Path, size: int, max_pixels: int) -> int:
    try:
        with Image.open(source) as image:
            if image.width * image.height > max_pixels:
                return 1
            image.draft("RGB", (size, size))  # JPEG: decode at a fraction of the size
            image.thumbnail((size, size))
            small = ImageOps.exif_transpose(image).convert("RGBA")
    except Exception:  # anything Pillow can't read
        return 1
    part = dest.with_name(f"{dest.stem}-{secrets.token_hex(4)}.tmp")
    try:
        small.save(part, "WEBP", quality=80)
        part.replace(dest)  # whole files only, even with two requests at once
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 2
    finally:
        part.unlink(missing_ok=True)  # what's left of it on a full disk
    return 0


if __name__ == "__main__":
    source, dest, size, max_pixels = sys.argv[1:5]
    sys.exit(shrink(Path(source), Path(dest), int(size), int(max_pixels)))
