"""Shrinks a picture for dl-ui's thumbnails (``dlui.media.thumbs``), in a jail of its own: run as

    python -I shrink.py SOURCE DEST SIZE MAX_PIXELS

Pictures come from anywhere, so they're decoded here, never in dl-ui: a bug of a decoder's
(Pillow's, or a library's of its) gets no further than this jail, which connects nowhere,
reads SOURCE and writes DEST's folder alone. The longer side SIZE pixels at most, as WebP.
Exit code 0: DEST written, whole, and its fingerprint printed (``phash``: 16 hex digits), then
its own width and height (as it's shown: turned as its EXIF says); 1:
SOURCE isn't a picture that Pillow reads, or has more than MAX_PIXELS; 2: DEST couldn't be
written (a full disk: maybe next time). Run as

    python -I shrink.py --hash SOURCE

it prints SOURCE's fingerprint alone (a picture kept before pictures had them), and writes
nothing.
"""

from __future__ import annotations

import math
import secrets
import sys
from pathlib import Path

from PIL import Image, ImageOps

# The 8 lowest frequencies of a 32-point DCT (type II), at each of its points
_COS = [[math.cos(math.pi * k * (2 * n + 1) / 64) for n in range(32)] for k in range(8)]


def phash(image: Image.Image) -> int:
    """A picture's fingerprint, 64 bits: alike for pictures that look alike (shrunk, saved
    again, a little brighter), unlike for others, half of them apart at random. The 8 x 8
    lowest frequencies of its 32 x 32 gray copy, each over their median or not (as imagehash's
    phash)."""
    pixels = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS).tobytes()
    rows = [pixels[n * 32 : n * 32 + 32] for n in range(32)]
    across = [[sum(c * p for c, p in zip(cos, row, strict=True)) for cos in _COS] for row in rows]
    low = [
        sum(c * a[k] for c, a in zip(cos, across, strict=True)) for cos in _COS for k in range(8)
    ]
    middle = sorted(low)
    median = (middle[31] + middle[32]) / 2
    return sum(1 << (63 - n) for n, value in enumerate(low) if value > median)


def shrink(source: Path, dest: Path, size: int, max_pixels: int) -> int:
    try:
        with Image.open(source) as image:
            if image.width * image.height > max_pixels:
                return 1
            width, height = image.size  # (as it's shown: turned, below)
            if image.getexif().get(0x0112) in (5, 6, 7, 8):  # (a quarter turn)
                width, height = height, width
            image.draft("RGB", (size, size))  # JPEG: decode at a fraction of the size
            image.thumbnail((size, size))
            small = ImageOps.exif_transpose(image).convert("RGBA")
        hashed = phash(small)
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
    print(f"{hashed:016x} {width} {height}")
    return 0


def fingerprint(source: Path, max_pixels: int) -> int:
    """Print the fingerprint of the picture in ``source`` alone (one dl-ui kept)."""
    try:
        with Image.open(source) as image:
            if image.width * image.height > max_pixels:
                return 1
            hashed = phash(ImageOps.exif_transpose(image))
    except Exception:  # anything Pillow can't read
        return 1
    print(f"{hashed:016x}")
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "--hash":
        sys.exit(fingerprint(Path(sys.argv[2]), int(sys.argv[3])))
    source, dest, size, max_pixels = sys.argv[1:5]
    sys.exit(shrink(Path(source), Path(dest), int(size), int(max_pixels)))
