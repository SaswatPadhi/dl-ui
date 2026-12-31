"""A recording that's saved for good (``filehosts.recording``), without what tells whose it is and
what of: the file's name and link, other codes in its addresses, and people's own addresses. Made-up
ones of the same shape are in their place, so that a plugin does on it as it did."""

from __future__ import annotations

import contextlib
import functools
import random
import re
from collections.abc import Callable, Collection, Iterable, Iterator
from ipaddress import IPv6Address
from string import ascii_lowercase, digits
from typing import Any
from urllib.parse import SplitResult, quote, quote_plus, unquote, unquote_plus, urlsplit

SHORTEST = 6  # characters of a code in an address
KNOWN = 4  # and of what's known to be one: if it's shorter than SHORTEST, where it's by itself
START = 10  # characters of a file's name that tell it, where a page has only a part of it
DEEP = 5  # addresses in one another, at most: what's in the last is taken for parts of its
_ADDRESS = re.compile(r"^(https?:/)?/\S*$")
_PEOPLES = re.compile(
    r"(?<![\w:])(?P<v6>(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4})(?![\w:]|\.\d)|"
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
    re.I,
)
_CREDENTIALS = re.compile(r"(?<=//)[^\s/?#]*@")
_ENDING = re.compile(r"(?<=.)(\.\w{2,5})?(\.(html?|php|aspx?))?$", re.I)  # a file's
# A name given by a person ("download2", "free-user"), as record.js has it: words, each with a
# number of one or two digits after it, if any
_GIVEN = re.compile(r"(?:[a-z]*\d{0,2}(?:[_.-]|$))+", re.I)
_ONE = re.compile(r"%(?:25)*[0-9a-f]{2}|(?P<digit>\d)|(?P<letter>[^\W_])", re.I)  # (escapes stay)
# How a text is written in an address: by servers, and by pages' scripts (encodeURIComponent, and
# encodeURI, of an address whole)
_WAYS: tuple[Callable[[str], str], ...] = (
    quote,
    quote_plus,
    *(functools.partial(quote, safe=safe) for safe in ("", "!'()*", "!'()*;,/?:@&=+$#")),
)


def anonymous(kept: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
    """A recording as it's saved (``Recording.kept``), and its ``file``; ``names``: its link's code,
    and its file's name, as far as they're known."""
    names = [*names, *kept.get("typed", ())]
    known, hosts = {form for name in names for form in _forms(name)}, set[str | None]()
    typed = {event.get("name") for event in kept["seen"] if event["k"] == "typed"}  # in fields
    for text in texts(kept):
        known |= {*_codes(text, typed), *_peoples(text)}
        if url := _address(text):
            hosts.add(url.hostname)
    known -= hosts
    made = {name: _like(name) for name in known}
    folded = {name.lower(): like for name, like in made.items()}
    find = _any_of(known)

    def other(found: re.Match[str]) -> str:  # (as it's written there, or else in another case)
        return made.get(one := found[0]) or folded.get(one.lower()) or _like(one)

    starts = {name[:START].lower() for name in names if len(name) > START}
    seen = []  # (as many as there were: they're known by their places)
    for event in kept["seen"]:
        if event["k"] == "names":
            event = {**event, "all": []}
        elif event["k"] == "text":
            lines = [one for one in event["lines"] if not any(s in one.lower() for s in starts)]
            event = {**event, "lines": lines}
        seen.append(event)
    return each({**kept, "seen": seen, "typed": []}, lambda text: find.sub(other, text))


def _any_of(known: Collection[str]) -> re.Pattern[str]:
    """The pattern of what's to be another, the longest there: anywhere, or by itself if it's short
    (but credentials, which are before a host). (By how they start: a page may have thousands.)"""
    those: dict[str, list[str]] = {}
    for name in sorted(filter(None, known), key=len, reverse=True):
        pattern = re.escape(name)
        if len(name) < SHORTEST and not name.endswith(("@", "%40")):
            pattern = rf"(?<![\w-]){pattern}(?![\w-])"
        those.setdefault(name[0].lower(), []).append(pattern)
    parts = (f"(?={re.escape(start)})(?:{'|'.join(all_)})" for start, all_ in those.items())
    return re.compile("|".join(parts) or "(?!)", re.I)


def _forms(name: str) -> Iterator[str]:
    """A name as it may be written: in an address, with spaces, without its ending."""
    for one, least in ((name, KNOWN), (_ENDING.sub("", name), START)):
        if len(one) >= least:
            yield from (*_written(one), re.sub(r"[._]+", " ", one))


def _written(text: str, times: int = 1) -> set[str]:
    """A text as an address may have it, or one that's so many deep in others: written once more at
    each."""
    found = {text}
    for write in _WAYS:
        its = text
        for _ in range(times):
            found.add(its := write(its))
    return found


def _peoples(text: str) -> Iterator[str]:
    """People's addresses in a text (not credentials in another's, which look like one)."""
    for found in _PEOPLES.finditer(_CREDENTIALS.sub("", text)):
        with contextlib.suppress(ValueError):  # (a time of day, say)
            if not (one := found["v6"]) or int(IPv6Address(one)):
                yield found[0]


def _address(text: str) -> SplitResult | None:
    """A text as an address, if it's one."""
    with contextlib.suppress(ValueError):
        return urlsplit(text) if _ADDRESS.match(text) else None
    return None


def _codes(text: str, typed: Collection[str | None] = (), deep: int = 0) -> Iterator[str]:
    """The parts of an address that nobody named: a file's code, a key; what the user typed, in the
    fields that they ``typed`` in; and its credentials, whatever they are. Each as it's written
    there (in others, if it's ``deep`` in those), and as it may be elsewhere."""
    if not (url := _address(text)):
        return
    credentials, at, _ = url.netloc.rpartition("@")
    yield from _written(credentials + at, deep + 1)
    parts = [*url.path.split("/"), url.username or "", url.password or ""]
    parts += re.split(r"[/&=?!]", url.fragment)
    values = []
    for pair in re.split(r"[&;]", url.query):
        name, has_value, value = pair.partition("=")
        values.append(value if has_value else name)
        if unquote_plus(name) in typed and len(value) >= KNOWN:
            yield from (*_written(value, deep), *_written(unquote_plus(value), deep + 1))
    for part, read in [*((part, unquote) for part in parts), *((v, unquote_plus) for v in values)]:
        if deep < DEEP and _address(said := unquote_plus(part)):  # (an address in one)
            yield from _codes(said, typed, deep + 1)
            continue
        for piece in re.split(r"/|%2f", part, flags=re.I):
            said = read(piece)
            words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+", said)
            given = _GIVEN.fullmatch(said) and any(len(word) > 2 for word in words)
            if len(said) >= SHORTEST and not (given and all(map(_said, words))):
                yield from (*_written(piece, deep), *_written(said, deep + 1))


def _said(word: str) -> bool:
    return len(word) < 4 or bool(re.search(r"[aeiouy]", word, re.I))


def _like(name: str) -> str:
    """A made-up name of the same shape and ending."""
    ending = _ENDING.search(name)
    start = name[: ending.start()] if ending else name
    letters = ascii_lowercase if re.search(r"[g-z]", start, re.I) else "abcdef"  # (a number's)

    def other(one: re.Match[str]) -> str:
        if one["digit"]:
            return random.choice(digits)
        made = random.choice(letters)
        return (made.upper() if one["letter"].isupper() else made) if one["letter"] else one[0]

    made = start
    while made == start and any(one.lastgroup for one in _ONE.finditer(start)):
        made = _ONE.sub(other, start)
    return made + name[len(start) :]


def texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        for one in value.values() if isinstance(value, dict) else value:
            yield from texts(one)


def each(value: Any, text: Callable[[str], str]) -> Any:
    """The same, with each text in it (but for its keys) another."""
    if isinstance(value, str):
        return text(value)
    if isinstance(value, dict):
        return {key: each(one, text) for key, one in value.items()}
    return [each(one, text) for one in value] if isinstance(value, list) else value
