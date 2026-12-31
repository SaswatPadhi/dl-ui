"""A plugin's file as it would be with what was learned of its host (``filehosts.learning``), for
the user to look through before it's used: a new one; or one that got stuck, with lines added and
none taken out.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from dlui.filehosts.hosts import LONGEST_NAME, python_pattern
from dlui.filehosts.learning import Learned, Step, pages_pattern

_SPACE = re.compile(r"\s*")
Span = tuple[int, int]  # where something starts and ends in a file's text
Put = tuple[int, str]  # where something goes in there, and that


@dataclass
class Proposal:
    text: str  # the file's
    notes: list[dict[str, Any]]  # where its lines are from: ``line`` (from 1), ``about``, ``text``
    added: list[int]  # the lines that are new in a plugin there was


def new(learned: Learned, said: Collection[Step] = ()) -> Proposal:
    """A plugin for a host that has none. ``said``: steps of what the user said that pages mean."""
    name = learned.site.split(".")[0].capitalize()[:LONGEST_NAME]
    parts: dict[str, Any] = {"name": name, "links": learned.links}
    if learned.captcha is None:
        parts["alone"] = True
    parts["pages"] = pages_pattern(learned.pages)
    if learned.file_pattern:
        parts["file"] = [learned.file_pattern]
    if learned.title:
        parts["title"] = learned.title
    if learned.box:
        parts["captcha"] = {"box": learned.box}
    lines = [f"  {_json(key)}: {_json(value)}," for key, value in parts.items()]
    steps = [*said, *learned.steps]
    told = ",\n".join(f"    {_json(step.does)}" for step in steps)
    text = "\n".join(["{", *lines, f'  "steps": [\n{told}\n  ]' if steps else '  "steps": []', "}"])
    return Proposal(text + "\n", _notes(text, learned, steps), [])


def extended(text: str, learned: Learned | None, said: Collection[Step] = ()) -> Proposal | None:
    """A host's plugin (its file's ``text``) with what it lacked. None if it lacks nothing of it, or
    isn't one that anything can be added to."""
    try:
        given, at = json.loads(text), _members(text)
        steps = [step for step in given["steps"] if isinstance(step, dict)]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    has = [{key: v for key, v in step.items() if key not in ("name", "alone")} for step in steps]

    def lacks(step: Step) -> bool:
        return {k: v for k, v in step.does.items() if k not in ("name", "alone")} not in has

    more = [step for step in said if lacks(step)]
    last = []
    if learned:
        more += [step for step in learned.steps if step.about == "closed" and lacks(step)]
        last = [step for step in learned.steps if step.about != "closed" and lacks(step)]
    puts = _put(text, at["steps"], [_json(s.does) for s in more], [_json(s.does) for s in last])
    if learned:
        puts += _others(text, given, at, learned)
    out = text
    for place, words in sorted(puts, reverse=True):
        out = out[:place] + words + out[place:]
    if out == text:
        return None
    before = [line.rstrip(",") for line in text.split("\n")]  # (one may have a comma more)
    added = [n for n, line in enumerate(out.split("\n"), 1) if line.rstrip(",") not in before]
    return Proposal(out, _notes(out, learned, [*more, *last], only=added), added)


def _others(text: str, given: dict, at: dict[str, Span], learned: Learned) -> list[Put]:
    """What a plugin lacks but its steps: a page's domain, the file's address, a captcha's box."""
    puts: list[Put] = []
    strange = [page for page in learned.pages if not _finds(given.get("pages"), page)]
    if strange and isinstance(given.get("pages"), str):
        more = "|" + pages_pattern(strange)
        puts.append((at["pages"][1] - 1, _json(more)[1:-1]))
    files = given.get("file")
    known = isinstance(files, list) and any(_finds(pattern, learned.file) for pattern in files)
    if learned.file_pattern and isinstance(files, list) and not known:
        puts += _put(text, at["file"], [], [_json(learned.file_pattern)])
    captcha = given.get("captcha", {})
    if learned.box and isinstance(captcha, dict) and "box" not in captcha:
        box = f'"box": {_json(learned.box)}'
        if "captcha" in given:
            puts.append((at["captcha"][0] + 1, box + (", " if captcha else "")))
        else:
            place = text.rindex('"steps"', 0, at["steps"][0])
            indent = text[text.rfind("\n", 0, place) + 1 : place]
            after = " " if indent.strip() else f"\n{indent}"
            puts.append((place, f'"captcha": {{{box}}},{after}'))
    return puts


def _finds(pattern: Any, address: str) -> bool:
    try:
        return bool(re.search(python_pattern(pattern), address, re.I))
    except (re.error, TypeError):  # (Python can't tell)
        return True


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# --- a file's text --------------------------------------------------------------------------------


def _members(text: str) -> dict[str, Span]:
    """Where the values of a JSON object start and end in its text."""
    decode, found = json.JSONDecoder().raw_decode, {}
    at = _after(text, text.index("{") + 1)
    while text[at] == '"':
        key, at = decode(text, at)
        start = _after(text, _after(text, at) + 1)
        _, end = decode(text, start)
        found[key] = (start, end)
        at = _after(text, end)
        if text[at] != ",":
            break
        at = _after(text, at + 1)
    return found


def _after(text: str, at: int) -> int:
    """Where what's after white space starts."""
    space = _SPACE.match(text, at)
    return space.end() if space else at


def _put(text: str, where: Span, first: list[str], last: list[str]) -> list[Put]:
    """More items for a JSON array that's at a place in a text, before those there and after them,
    each on a line of its own if those are."""
    decode, at = json.JSONDecoder().raw_decode, _after(text, where[0] + 1)
    if text[at] == "]":
        return [(at, ", ".join([*first, *last]))] if first or last else []
    start = end = at
    while text[at] != "]":
        _, end = decode(text, at)
        at = _after(text, end)
        if text[at] == ",":
            at = _after(text, at + 1)
    indent = text[text.rfind("\n", 0, start) + 1 : start]
    between = f",\n{indent}" if not indent.strip() else ", "
    puts = [(start, "".join(item + between for item in first))] if first else []
    return puts + ([(end, "".join(between + item for item in last))] if last else [])


def _notes(
    text: str, learned: Learned | None, steps: list[Step], only: list[int] | None = None
) -> list[dict[str, Any]]:
    """Where a plugin's lines are from, for those that say something of it."""
    lines, notes = text.split("\n"), []

    def note(words: str, about: str, why: str) -> None:
        line = next((n for n, line in enumerate(lines, 1) if words in line), None)
        if line and (only is None or line in only):
            notes.append({"line": line, "about": about, "text": why})

    if learned:
        note('"links":', "link", "From the link you added")
        note('"alone": true,', "captcha", "There was no captcha, so downloads start by themselves")
        note('"file":', "file", f"Where the file came from: {urlsplit(learned.file).hostname}")
        note('"captcha":', "captcha", f"The captcha you solved: {learned.captcha}")
    for step in steps:
        note(_json(step.does), step.about, step.why)
    return sorted(notes, key=lambda one: one["line"])
