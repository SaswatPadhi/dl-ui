"""CSS selectors, tried on what a recording has of a page: its buttons and links, and all that
they're in (``recording.Node``), but not what's beside those. So one that goes by an element's
place among others (``:nth-child()``, ``+``) can't be told: it's ``Unknown``, unless another of
those with commas between names the element.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from functools import lru_cache

from dlui.filehosts.recording import Node

Nodes = Mapping[int, Node]  # by their numbers
Test = Callable[[Node], bool]
Way = list[tuple[list[Test], str]]  # an element's tests, then those of what it's in, each with how
# it's in the next: anywhere (" ") or right (">")

_SPACE = " \t\n\r\f"  # CSS's: any other is a letter of a name
_S = rf"[{_SPACE}]*"
_NAME = r"(?:\\.|[A-Za-z0-9_-]|[^\x00-\x7f])+"  # (each letter in one way: no backtracking)
_SIMPLE = re.compile(
    rf"""(?P<tag>\*|{_NAME}) | \#(?P<id>{_NAME}) | \.(?P<cls>{_NAME})
    | \[{_S}(?P<attr>[\w-]+){_S}(?:(?P<how>[~|^$*]?=){_S}
        (?:"(?P<double>[^"]*)"|'(?P<single>[^']*)'|(?P<bare>{_NAME})){_S}(?:(?P<case>[isIS]){_S})?)?\]
    | :(?P<of>not|is|where)\(""",
    re.X,
)
_HOW: dict[str, Callable[[str, str], bool]] = {
    "=": lambda has, value: has == value,
    "~=": lambda has, value: value in has.split(),
    "|=": lambda has, value: has == value or has.startswith(f"{value}-"),
    "^=": lambda has, value: bool(value) and has.startswith(value),
    "$=": lambda has, value: bool(value) and has.endswith(value),
    "*=": lambda has, value: bool(value) and value in has,
}


class Unknown(ValueError):
    """A selector that a recording can't tell."""


def matches(selector: str, n: int, nodes: Nodes) -> bool:
    """Whether a selector names the element with that number."""
    try:
        ways, all_ = _parsed(selector)
        if any(_fits(way, n, nodes) for way in ways):
            return True
    except RecursionError:  # (hundreds in one another)
        all_ = False
    if not all_:
        raise Unknown(selector)
    return False


def _fits(way: Way, n: int, nodes: Nodes) -> bool:
    can = {n} & nodes.keys()  # what a part of it can be, from the last one on
    for m, (tests, _) in enumerate(way):
        can = _in(can, way[m - 1][1], nodes) if m else can
        can = {one for one in can if all(test(nodes[one]) for test in tests)}
    return bool(can)


def _in(those: Collection[int], how: str, nodes: Nodes) -> set[int]:
    """What elements are right in (">"), or in, however deep: each once, even if a recording says
    that they're in one another."""
    found: set[int] = set()
    for at in those:
        while (at := nodes[at][0]) in nodes and at not in found:
            found.add(at)
            if how == ">":
                break
    return found


@lru_cache(maxsize=2000)
def _parsed(selector: str) -> tuple[list[Way], bool]:
    """A selector's ways: of those with commas between, the ones that can be told, and whether
    that's all of them."""
    ways, all_ = [], True
    for one in _split(selector):
        if not one.strip():  # (none of it works, then)
            raise Unknown(selector)
        try:
            way, at = _way(one, 0)
            if at != len(one):
                raise Unknown(one)
            ways.append(way)
        except Unknown:
            all_ = False
    return ways, all_


def _split(text: str) -> list[str]:
    """A selector's parts between its commas, but for those in brackets or quotes."""
    parts, deep, quoted = [""], 0, ""
    for one in text:
        if quoted:
            quoted = "" if one == quoted else quoted
        elif one in "\"'":
            quoted = one
        else:
            deep += (one in "([") - (one in ")]")
        if one == "," and not deep and not quoted:
            parts.append("")
        else:
            parts[-1] += one
    return parts


def _way(text: str, at: int) -> tuple[Way, int]:
    """A selector up to a comma, a closing bracket or the end, and where that is."""
    parts, hows, at = [], [], _after(text, at)
    while True:
        tests, at = _compound(text, at)
        parts.append(tests)
        end = _after(text, at)
        if end == len(text) or text[end] in ",)":
            return [*zip(reversed(parts), [*reversed(hows), ""], strict=True)], end
        if text[end] == ">":
            hows.append(">")
            end = _after(text, end + 1)
        elif end > at:
            hows.append(" ")
        else:
            raise Unknown(text)
        at = end


def _compound(text: str, at: int) -> tuple[list[Test], int]:
    """What an element itself is to be: "a.free[href]"."""
    tests: list[Test] = []
    while (found := _SIMPLE.match(text, at)) and not (found["tag"] and tests):
        at = found.end()
        if found["of"]:
            ways, more = [], ","
            while more == ",":
                way, at = _way(text, at)
                more, at = text[at : at + 1], at + 1
                ways.append(way)
            if more != ")" or any(len(way) > 1 for way in ways):
                raise Unknown(text)
            tests.append(_any_of([way[0][0] for way in ways], found["of"] != "not"))
        else:
            tests.append(_simple(found))
    if not tests:
        raise Unknown(text)
    return tests, at


def _any_of(all_: list[list[Test]], wanted: bool) -> Test:
    return lambda node: any(all(test(node) for test in tests) for tests in all_) == wanted


def _simple(found: re.Match[str]) -> Test:
    if tag := found["tag"]:
        return lambda node: tag == "*" or node[1] == tag.lower()
    if id_ := found["id"]:
        return lambda node: node[2].get("id") == _bare(id_)
    if cls := found["cls"]:
        return lambda node: _bare(cls) in node[2].get("class", "").split()
    name, how = found["attr"].lower(), found["how"]
    if not how:
        return lambda node: name in node[2]
    given = (found["double"], found["single"], _bare(found["bare"] or ""))
    value = next(one for one in given if one is not None)
    fold = str.lower if (found["case"] or "").lower() == "i" else str
    return lambda node: name in node[2] and _HOW[how](fold(node[2][name]), fold(value))


def _bare(name: str) -> str:
    return re.sub(r"\\(.)", r"\1", name)


def _after(text: str, at: int) -> int:
    """Where what's after white space starts."""
    while at < len(text) and text[at] in _SPACE:
        at += 1
    return at
