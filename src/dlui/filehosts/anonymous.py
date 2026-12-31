"""A recording that's saved for good (``filehosts.recording``), without what tells whose it is and
what of: the file's name and link, other codes in its addresses, and people's own addresses. Made-up
ones of the same shape are in their place, so that a plugin does on it as it did."""

from __future__ import annotations

import contextlib
import random
import re
from collections.abc import Callable, Iterable, Iterator
from string import ascii_lowercase, digits
from typing import Any
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlsplit

SHORTEST = 6  # characters of a code in an address
START = 10  # characters of a file's name that tell it, where a page has only a part of it
_ADDRESS = re.compile(r"^(https?:/)?/\S*$")
_PEOPLES = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){4,7}\b|"
                      r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.I)  # fmt: skip
_ENDING = re.compile(r"(?<=.)(\.\w{2,5})?(\.(html?|php|aspx?))?$", re.I)  # a file's
# A name given by a person ("download2", "free-user"), as record.js has it: words, each with a
# number of one or two digits after it, if any
_GIVEN = re.compile(r"(?:[a-z]*\d{0,2}(?:[_.-]|$))+", re.I)


def anonymous(kept: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
    """A recording as it's saved (``Recording.kept``), and its ``file``; ``names``: its link's code,
    and its file's name, as far as they're known."""
    known, hosts = {form for name in names for form in _forms(name)}, set[str | None]()
    for text in _texts(kept):
        known |= {*_codes(text), *_PEOPLES.findall(text)}
        if url := _address(text):
            hosts.add(url.hostname)
    known -= hosts
    made = {name: _like(name) for name in known}
    find = re.compile("|".join(map(re.escape, sorted(known, key=len, reverse=True))) or r"(?!)")
    starts = {name[:START].lower() for name in names if len(name) > START}
    seen = []  # (as many as there were: they're known by their places)
    for event in kept["seen"]:
        if event["k"] == "names":
            event = {**event, "all": []}
        elif event["k"] == "text":
            lines = [one for one in event["lines"] if not any(s in one.lower() for s in starts)]
            event = {**event, "lines": lines}
        seen.append(event)
    return _each({**kept, "seen": seen}, lambda text: find.sub(lambda one: made[one[0]], text))


def _forms(name: str) -> Iterator[str]:
    """A name as it may be written: in an address, with spaces, without its ending."""
    for one, least in ((name, SHORTEST), (_ENDING.sub("", name), START)):
        if len(one) >= least:
            yield from (one, quote(one), re.sub(r"[._]+", " ", one))


def _address(text: str) -> SplitResult | None:
    """A text as an address, if it's one."""
    with contextlib.suppress(ValueError):
        return urlsplit(text) if _ADDRESS.match(text) else None
    return None


def _codes(text: str) -> Iterator[str]:
    """The parts of an address that nobody named: a file's code, a key."""
    if not (url := _address(text)):
        return
    for part in (*unquote(url.path).split("/"), *(value for _, value in parse_qsl(url.query))):
        if "/" in part:  # (an address in one)
            yield from _codes(part)
            continue
        words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+", part)
        given = _GIVEN.fullmatch(part) and any(len(word) > 2 for word in words)
        if len(part) >= SHORTEST and not (given and all(map(_said, words))):
            yield from (part, quote(part))


def _said(word: str) -> bool:
    return len(word) < 4 or bool(re.search(r"[aeiouy]", word, re.I))


def _like(name: str) -> str:
    """A made-up name of the same shape and ending."""
    ending = _ENDING.search(name)
    start = name[: ending.start()] if ending else name
    letters = ascii_lowercase if re.search(r"[g-z]", start, re.I) else "abcdef"  # (a number's)

    def other(one: str) -> str:
        if one.isalpha():
            made = random.choice(letters)
            return made.upper() if one.isupper() else made
        return random.choice(digits) if one.isdigit() else one

    made = start
    while made == start and re.search(r"[^\W_]", start):
        made = "".join(map(other, start))
    return made + name[len(start) :]


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        for one in value.values() if isinstance(value, dict) else value:
            yield from _texts(one)


def _each(value: Any, text: Callable[[str], str]) -> Any:
    """The same, with each text in it (but for its keys) another."""
    if isinstance(value, str):
        return text(value)
    if isinstance(value, dict):
        return {key: _each(one, text) for key, one in value.items()}
    return [_each(one, text) for one in value] if isinstance(value, list) else value
