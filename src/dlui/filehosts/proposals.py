"""A plugin's file as it would be with what was learned of its host (``filehosts.learning``), for
the user to look through before it's used: a new one; one that got stuck, with lines added and none
taken out; or one that works, with what could be better (``improved``).
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from dlui.filehosts.hosts import LONGEST_NAME, Host, python_pattern
from dlui.filehosts.learning import Learned, Step, meaning, pages_pattern

_SPACE = re.compile(r"\s*")
Span = tuple[int, int]  # where something starts and ends in a file's text
Put = tuple[int, str]  # where something goes in there, and that
Ended = tuple[str, str, str]  # how a run ended (``learning.MEANINGS``), by which words, and where

# What a run can show to be better in a plugin that works, and why
_OWN = "from its own element, not the whole page"
WHY = {
    "wait": f"Reads the countdown {_OWN}",
    "limit": f"Reads the limit {_OWN}",
    "gone": f"Reads the message {_OWN}",
    "refused": f"Reads the message {_OWN}",
    "file": "Recognizes the file by its address: it is requested once, not twice",
    "pages": "Another site's page on the way to the file",
    "alone": "No captcha: downloads start automatically",
    "no_resume": "The host does not resume downloads",
}


@dataclass
class Proposal:
    text: str  # the file's
    notes: list[dict[str, Any]]  # where its lines are from: ``line`` (from 1), ``about``, ``text``
    added: list[int]  # the lines that are new in a plugin there was
    removed: dict[int, str] = field(default_factory=dict)  # and by these, those they're in place of
    better: list[str] = field(default_factory=list)  # what's better in one that works (``WHY``)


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
            puts.append(_member(text, at, "captcha", f"{{{box}}}"))
    return puts


def _member(text: str, at: dict[str, Span], name: str, value: str) -> Put:
    """One more thing that a plugin says, before its steps, on a line of its own if those are."""
    place = text.rindex('"steps"', 0, at["steps"][0])
    indent = text[text.rfind("\n", 0, place) + 1 : place]
    after = " " if indent.strip() else f"\n{indent}"
    return place, f'"{name}": {value},{after}'


def _finds(pattern: Any, address: str) -> bool:
    try:
        return bool(re.search(python_pattern(pattern), address, re.I))
    except (re.error, TypeError):  # (Python can't tell)
        return True


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def improved(
    text: str,
    host: Host,
    learned: Learned | None,
    ended: Ended | None = None,
    whole: bool = False,
    ignored: Collection[str] = (),
) -> Proposal | None:
    """A plugin that works (its file's ``text``; its ``host`` has what it takes from another too),
    with what's better by what a run of its showed: what led to the file, or how it ``ended``, and
    that no part of the file could be had (``whole``). Its buttons stay as they are. None if there's
    nothing but what the user has ``ignored`` (by ``WHY``'s names)."""
    try:
        at = _members(text)
        steps = [(json.loads(text[a:b]), (a, b)) for a, b in _items(text, at["steps"])]
        better = {
            why: (place, words)
            for why, place, words in _better(text, at, steps, host, learned, ended, whole)
            if why not in ignored
        }
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    out = text
    for (start, end), words in sorted(better.values(), reverse=True):
        out = out[:start] + words + out[end:]
    added, removed = _changed(text, out)
    lines, notes = out.split("\n"), []
    for why, (_, words) in better.items():
        first = words.strip(", \n").split("\n")[0].rstrip(",")
        line = next((n for n in added if first in lines[n - 1]), added[0])
        notes.append({"line": line, "about": why, "text": WHY[why]})
    notes.sort(key=lambda one: one["line"])
    return Proposal(out, notes, added, removed, [*better]) if better else None


def _better(
    text: str,
    at: dict[str, Span],
    steps: list[tuple[dict[str, Any], Span]],
    host: Host,
    learned: Learned | None,
    ended: Ended | None,
    whole: bool,
) -> Iterator[tuple[str, Span, str]]:
    """What's better, by ``WHY``'s names: each with the part of the text that it's in place of (or
    a place alone), and what goes there."""

    def everywhere(kind: str) -> list[tuple[dict[str, Any], Span]]:
        """The steps that look for such words on the whole page."""
        return [one for one in steps if kind in one[0] and "in" not in one[0]]

    counted = [step.does for step in learned.steps if step.about == "counted"] if learned else []
    own = next((does for does in counted if does["in"] != "body"), None)
    if own and len(those := everywhere("wait")) == 1:
        step, span = those[0]
        if step.keys() & {"press", "close"}:  # (it isn't there before that: a step by itself then)
            rest = {key: value for key, value in step.items() if key != "wait"}
            yield "wait", span, _json(own) + _between(text, span[0]) + _json(rest)
        else:
            yield "wait", span, _json({**step, "wait": own["wait"], "in": own["in"]})
    if ended and ended[2] != "body":
        kind, words, by = ended
        own = meaning(kind, words, by).does
        found = next((one for one in everywhere(kind) if _finds(one[0][kind], words)), None)
        if found and "|" in found[0][kind]:  # (it's for other words too: it stays, after this one)
            place = found[1][0]
            yield kind, (place, place), _json(own) + _between(text, place)
        elif found:
            yield kind, found[1], _json({**found[0], kind: own[kind], "in": own["in"]})
    more: list[tuple[str, Put]] = []
    if learned:
        plugin = host.plugin or {}
        known = any(_finds(pattern, learned.file) for pattern in plugin.get("file") or [])
        if learned.file_pattern and not known:
            pattern = _json(learned.file_pattern)
            put = _put(text, at["file"], [], [pattern])[0] if "file" in at else None
            more.append(("file", put or _member(text, at, "file", f"[{pattern}]")))
        strange = [page for page in learned.pages if not _finds(plugin.get("pages"), page)]
        if strange and "pages" in at:
            words = _json("|" + pages_pattern(strange))[1:-1]
            more.append(("pages", (at["pages"][1] - 1, words)))
        if learned.captcha is None and not host.alone and not plugin.get("captcha"):
            more.append(("alone", _member(text, at, "alone", "true")))
    if whole and not host.no_resume:
        more.append(("no_resume", _member(text, at, "no_resume", "true")))
    for why, (place, words) in more:
        yield why, (place, place), words


def _changed(before: str, after: str) -> tuple[list[int], dict[int, str]]:
    """The lines of a text that are new, from 1; and by the first of those that are in place of
    others, these."""
    was, now = before.split("\n"), after.split("\n")
    same = [[line.rstrip(",") for line in text] for text in (was, now)]  # (one more's after it)
    added, removed = [], {}
    for what, i, j, m, n in difflib.SequenceMatcher(None, *same, autojunk=False).get_opcodes():
        if what != "equal":
            added += range(m + 1, n + 1)
            if i < j:
                removed[m + 1] = "\n".join(was[i:j])
    return added, removed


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


def _items(text: str, where: Span) -> list[Span]:
    """Where the items of a JSON array that's at a place in a text start and end."""
    decode, found = json.JSONDecoder().raw_decode, []
    at = _after(text, where[0] + 1)
    while text[at] != "]":
        _, end = decode(text, at)
        found.append((at, end))
        at = _after(text, end)
        if text[at] == ",":
            at = _after(text, at + 1)
    return found


def _between(text: str, place: int) -> str:
    """What goes between two items of an array, one of which is at that place: a new line too, if
    that's on one of its own."""
    indent = text[text.rfind("\n", 0, place) + 1 : place]
    return ", " if indent.strip() else f",\n{indent}"


def _put(text: str, where: Span, first: list[str], last: list[str]) -> list[Put]:
    """More items for a JSON array that's at a place in a text, before those there and after them,
    each on a line of its own if those are."""
    if not (items := _items(text, where)):
        return [(where[1] - 1, ", ".join([*first, *last]))] if first or last else []
    start, end = items[0][0], items[-1][1]
    between = _between(text, start)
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
        note('"links":', "link", "From the added link")
        note('"alone": true,', "captcha", "No captcha: downloads start automatically")
        note('"file":', "file", f"File server: {urlsplit(learned.file).hostname}")
        note('"captcha":', "captcha", f"Captcha: {learned.captcha}")
    for step in steps:
        note(_json(step.does), step.about, step.why)
    return sorted(notes, key=lambda one: one["line"])
