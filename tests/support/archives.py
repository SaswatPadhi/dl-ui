"""Archives for the tests: 7-Zip makes them (it's what dl-ui reads them with), but RARs, which it
only reads: those are made here, their files as they are, in volumes if asked for."""

from __future__ import annotations

import shutil
import struct
import subprocess
import zlib
from pathlib import Path


def pack(to: Path, files: dict[str, bytes], *options: str) -> Path:
    """An archive at ``to``, of the kind its name says, by 7-Zip: ``files`` by their names in it,
    ``options`` as 7-Zip takes them ("-mx0", "-psecret", "-v1m")."""
    folder = to.with_name(f".{to.name}.of")
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    command = ["7zz", "a", "-bso0", "-bsp0", *options, "--", str(to.absolute()), *files]
    subprocess.run(command, cwd=folder, check=True)
    shutil.rmtree(folder)
    return to


def rar(to: Path, files: dict[str, bytes], volume: int | None = None, old: bool = False) -> Path:
    """A RAR at ``to``, its files as they are, in volumes of ``volume`` bytes, if given
    ("x.part1.rar"); as RAR 5 has them, or RAR 4 (``old``). Its first file."""
    kind = _Rar4 if old else _Rar5
    volumes = [kind(bool(volume))]
    for name, data in files.items():
        at, over = 0, False
        while not over:
            one = volumes[-1]
            left = (volume or 1 << 40) - len(one.data) - kind.END - len(one.file(name, b"", 0))
            if left > 0:
                part = data[at : at + left]
                over = at + len(part) == len(data)
                crc = zlib.crc32(data if over else part)
                one.data += one.file(name, part, len(data), crc, at > 0, not over)
                at += len(part)
            if not over:
                one.end(more=True)
                volumes.append(kind(True, len(volumes)))
    volumes[-1].end(more=False)
    if not volume:
        to.write_bytes(volumes[0].data)
        return to
    for n, one in enumerate(volumes, 1):
        to.with_name(f"{to.stem}.part{n}.rar").write_bytes(one.data)
    return to.with_name(f"{to.stem}.part1.rar")


_WHEN = 1_767_225_600  # 2026-01-01


class _Rar5:
    END = 8  # (its last header's bytes)

    def __init__(self, volumes: bool, n: int = 0) -> None:
        about = _number(volumes | (2 if n else 0)) + (_number(n) if n else b"")
        self.data = b"Rar!\x1a\x07\x01\x00" + self._head(1, 0, about)

    def _head(self, kind: int, flags: int, about: bytes, packed: bytes = b"") -> bytes:
        size = _number(len(packed), 5) if flags & 2 else b""  # (as long, whatever it is)
        about = _number(kind) + _number(flags) + size + about
        about = _number(len(about)) + about
        return struct.pack("<I", zlib.crc32(about)) + about + packed

    def file(
        self, name: str, data: bytes, size: int, crc: int = 0, before: bool = False, after=False
    ) -> bytes:
        """A file, or a part of it, that goes on from the volume before, or in the one after."""
        named = name.encode()
        about = _number(6) + _number(size, 5) + _number(0o100644) + struct.pack("<II", _WHEN, crc)
        about += _number(0) + _number(1) + _number(len(named)) + named
        return self._head(2, 2 | 8 * before | 16 * after, about, data)

    def end(self, more: bool) -> None:
        self.data += self._head(5, 0, _number(more))


def _number(value: int, size: int = 1) -> bytes:
    said = b""
    while value > 0x7F or size > 1:
        said += bytes([value & 0x7F | 0x80])
        value, size = value >> 7, size - 1
    return said + bytes([value])


class _Rar4:
    END = 7

    def __init__(self, volumes: bool, n: int = 0) -> None:
        flags = volumes * (0x11 | (0 if n else 0x100))
        self.data = b"Rar!\x1a\x07\x00" + self._head(0x73, flags, bytes(6))

    def _head(self, kind: int, flags: int, about: bytes, packed: bytes = b"") -> bytes:
        head = struct.pack("<BHH", kind, flags, 7 + len(about)) + about
        return struct.pack("<H", zlib.crc32(head) & 0xFFFF) + head + packed

    def file(
        self, name: str, data: bytes, size: int, crc: int = 0, before: bool = False, after=False
    ) -> bytes:
        named, when = name.replace("/", "\\").encode(), 0x5C210000  # (2026-01-01)
        about = struct.pack("<IIBIIBBHI", len(data), size, 2, crc, when, 20, 0x30, len(named), 0x20)
        # (0x200: its name's in UTF-8)
        return self._head(0x74, 0x8200 | before | 2 * after, about + named, data)

    def end(self, more: bool) -> None:
        self.data += self._head(0x7B, 0x4000 | more, b"")
