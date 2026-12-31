"""A tool's config file: where it is, what dl-ui writes there first, and where in its text a line
is. ``dlui.configs`` has those there are: GLOBAL, which each download gets, and proxy profiles'.

file-host and open-dir, dl-ui's own tools, have files of dl-ui's own kind: a ``name = value`` a
line, and ``#`` before a comment (``values_of``)."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

PROFILES = "profiles"  # in /config: each profile's, in a folder by its id

_PAIR = re.compile(r"[ \t]*([\w-]+)[ \t]*=[ \t]*(.*?)[ \t]*")
_KEY = re.compile(r'"((?:[^"\\]|\\.)*)"[ \t]*:')
_YAML_KEY = re.compile(r"""((?: |- )*)["']?([\w-]+)["']?[ \t]*:(?:[ \t]|$)""")


class Refused(ValueError):
    """A config file that its tool doesn't take: why, and the line of it ("... (line 3)")."""


@dataclass(frozen=True)
class ConfigFile:
    """A tool's config file. ``first``: the text that dl-ui writes as GLOBAL's where there's none;
    ``above``: over one that was there before 4.0 too, as its options' defaults weren't in it."""

    folder: str  # in /config, or in a profile's folder there
    name: str
    language: str  # as the editor colors it: "flags", "json", "yaml", "ini"
    first: str
    above: bool = False


def at_line(text: str, line: int | None) -> str:
    """Why a file isn't taken, with the line it's about, as the editor finds it there."""
    return f"{text} (line {line})" if line else text


def line_with(text: str, *words: str) -> int | None:
    """The first line of ``text``, comments aside, with one of ``words`` in it."""
    for number, line in enumerate(text.split("\n"), 1):
        if not line.lstrip().startswith("#") and any(word and word in line for word in words):
            return number
    return None


def values_of(text: str, names: Mapping[str, tuple[str, Mapping[str, Any]]]) -> dict[str, Any]:
    """What a file of dl-ui's own kind says: options by their keys. ``names``: for each name that
    it may have, the option it sets, and what the values it may be given are to that. Raises
    ``Refused`` for anything else."""
    found = {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not (pair := _PAIR.fullmatch(line.rstrip("\r"))):
            raise Refused(at_line("expected name = value", number))
        name, value = pair.groups()
        if name not in names:
            raise Refused(at_line(f"unknown setting: {name}", number))
        key, choices = names[name]
        if value not in choices:
            *most, last = choices
            raise Refused(at_line(f"{name} must be {', '.join(most)} or {last}", number))
        found[key] = choices[value]
    return found


def json_keys(text: str) -> Iterator[tuple[int, str]]:
    """The keys in a JSON text, each with its line."""
    for number, line in enumerate(text.split("\n"), 1):
        for key in _KEY.finditer(line):
            yield number, key[1]


def yaml_keys(text: str) -> Iterator[tuple[int, tuple[str, ...]]]:
    """The keys in a YAML text laid out in lines, each with its line and those it's under."""
    under: list[tuple[int, str]] = []
    for number, line in enumerate(text.split("\n"), 1):
        if key := _YAML_KEY.match(line):
            indent = len(key[1])
            under = [(at, name) for at, name in under if at < indent] + [(indent, key[2])]
            yield number, tuple(name for _, name in under)
