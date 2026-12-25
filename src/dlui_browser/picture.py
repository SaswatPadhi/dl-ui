"""Pictures of a part of the display, for dl-ui to show."""

from __future__ import annotations

import struct
import zlib


def png(pixels: bytes, width: int, height: int) -> bytes:
    """Pixels as X has them (blue, green, red and nothing, a byte each), as a PNG."""
    rows = bytearray()
    for start in range(0, 4 * width * height, 4 * width):
        row = pixels[start : start + 4 * width]
        colors = bytearray(3 * width)
        colors[0::3], colors[1::3], colors[2::3] = row[2::4], row[1::4], row[0::4]
        rows += b"\0" + colors

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    body = chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body
