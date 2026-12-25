"""Speeds as the tools and the API write them: "5M", "500K", "1.5G" or bytes per second."""

from __future__ import annotations

import re

_RATE = re.compile(r"(\d+(?:\.\d+)?)([KMG]?)", re.IGNORECASE)
MOST = 1024**4  # bytes per second: "1024G", more than any download gets (and the tools take)


def parse_rate(value: str | int | None) -> int | None:
    """Bytes per second from "5M", "500K" or "1.5G" (powers of 1024, as the tools read
    them) or a number, up to MOST; None for none. Raises ValueError for anything else."""
    if value in (None, "", 0):
        return None
    if isinstance(value, int):
        if value < 0:
            raise ValueError("A speed limit can't be negative")
        rate = value
    elif match := _RATE.fullmatch(str(value).strip()):
        number, unit = match.groups()
        rate = float(number) * 1024 ** " KMG".index(unit.upper() or " ")
    else:
        raise ValueError(f"Not a speed: {value!r} (e.g. 5M, 500K)")
    if rate > MOST:  # (a number too big for the tools; inf, for a float)
        raise ValueError(f"A speed limit can't be more than {format_rate(MOST)}")
    return round(rate) or None


def kept_rate(value: str | int | None) -> int | None:
    """A speed limit saved before, as parse_rate reads it; none for one it doesn't take (an
    older dl-ui took any: past MOST, as good as none)."""
    try:
        return parse_rate(value)
    except ValueError:
        return None


def format_rate(rate: int) -> str:
    """A speed as parse_rate reads it, and the tools: "5M", "409.6K", "300"."""
    for unit, size in (("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if rate >= size:
            return f"{rate / size:.4g}{unit}"
    return str(rate)
