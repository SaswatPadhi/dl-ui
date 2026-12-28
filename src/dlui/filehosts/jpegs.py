"""Makes JPEGs of a file host's browser's screen, as pages show it (``dlui.filehosts.screen``), in a
jail of its own: run as

    python -I jpegs.py

What a browser shows is a page's doing, so it's never encoded in dl-ui: a bug of the encoder's
(Pillow's, or a library's of its) gets no further than this jail, which connects nowhere and opens
no file. It reads parts of the screen from its input, each its width and height (two bytes each,
little-endian) and the quality of its JPEG (a byte: 1 to 95), then its pixels (as X has them: blue,
green, red and nothing, a byte each), and writes each as a JPEG to its output, its length (four
bytes) first, till its input ends. Exit code 1: a part cut short, or not as it should be.
"""

from __future__ import annotations

import io
import struct
import sys

from PIL import Image

_ASKED = struct.Struct("<HHB")
_LENGTH = struct.Struct("<I")


def main() -> int:
    given, said = sys.stdin.buffer, sys.stdout.buffer
    while head := given.read(_ASKED.size):
        width, height, quality = _ASKED.unpack(head) if len(head) == _ASKED.size else (0, 0, 0)
        raw = given.read(width * height * 4)
        if not width or not height or not 1 <= quality <= 95 or len(raw) < width * height * 4:
            return 1
        shown = Image.frombuffer("RGB", (width, height), raw, "raw", "BGRX", 0, 1)
        jpeg = io.BytesIO()
        shown.save(jpeg, "JPEG", quality=quality)
        said.write(_LENGTH.pack(jpeg.tell()))
        said.write(jpeg.getbuffer())
        said.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
