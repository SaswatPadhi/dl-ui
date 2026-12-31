"""A plugin learned from the recording of a download that the user did by hand
(``filehosts.recording``).

It goes backwards. The file's request came from a page; there, something was pressed, a countdown
ended or a captcha was answered just before; the button was there since something else had been
done; and so on, up to the link. What isn't on that way did nothing for the file: ads, and presses
that led nowhere. The user may know better (``Tags``), and has the last word on each.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from dlui.filehosts.hosts import python_pattern
from dlui.filehosts.recording import Count, Recording
from dlui.filehosts.visits import (
    AT_ONCE,
    ENDS,
    FROM_THE_START,
    LATER,
    Counted,
    Did,
    Own,
    Solved,
    Visit,
    Visits,
    What,
    bare,
    pressed,
    site,
)

# What a page can mean: a plugin's steps that end a run, for the user to choose from
MEANINGS = {"limit": "Download limit", "gone": "File removed", "refused": "Premium only"}


# What the user says that something was, by its place among the recording's events (``Part.id``)
Tags = Mapping[int, str]
PRESSED = ("step", "captcha", "close", "out")  # what was pressed may be a step's, a captcha's
# button, something that only closes what's over the page, or nothing for the plugin
COUNTED = ("count", "out")  # and what counted down


@dataclass
class Step:
    """A step for a plugin, and where it's from."""

    does: dict[str, Any]  # as the plugin has it
    about: str  # "pressed", "closed", "counted" or "said"
    why: str  # in words, for the user


@dataclass
class Part:
    """Something of a recording, for the user to see what it was taken for, and say what it was."""

    id: int | None  # its place among the recording's events (None: the file)
    page: str  # its page's address
    kind: str  # "press", "count", "captcha" (one that's known by its frame) or "file"
    says: str  # what it was, in words
    tag: str  # what it's taken for (``PRESSED``, ``COUNTED``; "captcha", "file": these kinds' own)
    note: str | None = None  # why it's taken for that, where the user hasn't said so
    fixed: bool = False  # it can't be anything else


@dataclass
class Learned:
    """What a recording says of its host, for a plugin."""

    site: str  # the host's domain
    links: str  # the pattern of its links
    pages: list[str]  # the addresses of the pages on the way to the file
    file: str  # the file's address
    file_pattern: str | None  # None: nothing in it tells it from a page's
    title: str | None  # what has its name on the page
    captcha: str | None  # what the user did for a captcha, in words; None: there was none
    box: str | None  # what to show of it, if it's the host's own
    steps: list[Step]
    parts: list[Part]


# --- what led to the file -------------------------------------------------------------------------


def way(visits: Visits, file: str) -> list[tuple[Visit, list[What]]]:
    """The pages on the way to the file, from the link on, each with what was done there for it."""
    found: list[tuple[Visit, list[What]]] = []
    request = visits.request(file)
    page = (request and visits.origin(request)) or (visits.all[-1] if visits.all else None)
    last = max((did.t for did in page.did), default=page.t) if page else 0
    goal = request.asked.t if request else last  # (it's always told of, but where there's no room)
    while page and all(page is not other for other, _ in found):
        led = _led(page, goal)
        same = [other for other in visits.all if other.url == page.url and other.t <= page.t]
        closed = [did for visit in same for did in visit.did if did.put_away]
        until = max((pressed(what).t for what in led if isinstance(what, Did | Own)), default=0)
        found.insert(0, (page, [*(did for did in closed if did.t < until), *led]))
        # (come back to, after a wrong turn: what was pressed then was there the first time too)
        page = next((visit for visit in same if led and visit.had(led[0])), page)
        came = visits.brought(page)
        if not came or not came.asked.origin:
            break
        page, goal = visits.origin(came), came.asked.t
    return found


def _led(page: Visit, goal: int) -> list[What]:
    """What was done on a page for what happened at ``goal`` (it was left for the next one, or the
    file was asked for): each thing is what the one after it came of."""
    presses = [did for did in page.did if did.leads]
    left: list[tuple[int, What]] = [(did.t, did) for did in presses]
    left += [(count.ends, count) for count in page.counts]
    left += [(solved.answered, solved) for solved in page.solved()]
    led: list[What] = []
    at, most = goal, AT_ONCE
    while causes := [
        (min(t, at), what)
        for t, what in left
        if (abs(t - at) <= ENDS if isinstance(what, Counted) else -500 <= at - t <= most)
    ]:
        _, what = max(causes, key=lambda cause: cause[0])
        left = [one for one in left if one[1] is not what]
        most = LATER
        if isinstance(what, Counted):
            at = what.event.at
        elif isinstance(what, Solved):
            at = what.came
        elif isinstance(what, Did):
            at = page.since(what.event.n, what.t)
            before = max((did.t for did in presses if did.t < what.t), default=page.t)
            if own := page.own(what, before):
                parts = [(did.event.n, did.t) for did in own.pressed]
                parts += [(typed.n, typed.t) for typed in own.typed]
                at = min(at, *(page.since(n, t) for n, t in parts))
                what = own
        led.insert(0, what)
        if isinstance(what, Did | Own) and at <= page.t + FROM_THE_START:
            break
    return led


# --- the plugin's parts ---------------------------------------------------------------------------


def learn(recording: Recording, file: str, tags: Tags | None = None) -> Learned:
    """A plugin's parts, from a recording that led to a file at that address; but for what the
    user says that some of its presses and countdowns were."""
    tags, visits, mine = tags or {}, Visits(recording), recording.mine
    found = way(visits, file)
    done = {_place(what): what for _, led in found for what in led}
    away = {id_ for id_, what in done.items() if isinstance(what, Did) and what.put_away}
    for visit in visits.all:
        for what in (*visit.did, *visit.counts):
            if (tag := tags.get(what.id)) and what.id >= mine:
                away.discard(what.id)
                done[what.id] = what
                if tag == "out":
                    del done[what.id]
                elif tag == "close":
                    away.add(what.id)
                elif tag == "captcha" and isinstance(what, Did):
                    done[what.id] = visit.own(what, 0) or Own([], [], what)
    inside = {did.id for what in done.values() if isinstance(what, Own) for did in what.pressed}
    led = sorted(done.values(), key=_when)
    own = next((what for what in reversed(led) if isinstance(what, Own)), None)
    solved = next((what for what in led if isinstance(what, Solved)), None)
    pages = [page.url for page, _ in found]
    return Learned(
        site=site(recording.link),
        links=_links(recording.link),
        pages=pages or [recording.link],
        file=file,
        file_pattern=_file(recording, pages, file),
        title=_title(found[0][0], file_name(file)) if found else None,
        captcha=did_for(own) if own else solved and solved.kind,
        box=own and _box(own),
        steps=_steps(led, away, mine),
        parts=_parts(visits, done, away, inside, tags, file),
    )


def _place(what: What) -> int:
    return what.sent.id if isinstance(what, Own) else what.id


def _when(what: What) -> int:
    if isinstance(what, Counted):
        return what.event.at
    return what.answered if isinstance(what, Solved) else pressed(what).t


def _parts(
    visits: Visits,
    done: Mapping[int, What],
    away: Collection[int],
    inside: Collection[int],
    tags: Tags,
    file: str,
) -> list[Part]:
    """All that was pressed, counted down or was a captcha, in its order, with what each is taken
    for. ``away``: those that only close something; ``inside``: pressed for a captcha's sake."""
    parts: list[tuple[int, Part]] = []
    mine = visits.recording.mine
    for visit in visits.all:
        for did in visit.did:
            what = done.get(did.id)
            if did.id in inside or not (did.event.button or what):
                continue
            part = Part(did.id, visit.url, "press", did.says, "step")
            if what is None:
                part.tag, part.note = "out", _why_not(visits, visit, did)
            elif isinstance(what, Own):
                said = did_for(what)
                part.tag, part.says = "captcha", said[0].upper() + said[1:]
            elif did.id in away:
                part.tag, part.note = "close", "Took away what covered the page"
            if did.id < mine or did.event.known:
                note = "Done by the plugin" if did.id < mine else "In the plugin already"
                part.fixed, part.note = True, note if what else part.note
            elif did.id in tags:
                part.note = None
            parts.append((did.t, part))
        for count in visit.counts:
            says = f"Counted down from {count.event.start} s"
            part = Part(count.id, visit.url, "count", says, "count" if count.id in done else "out")
            part.fixed = count.id < mine
            parts.append((count.event.at, part))
        for solved in visit.solved():
            part = Part(solved.id, visit.url, "captcha", solved.kind, "captcha", fixed=True)
            parts.append((solved.came, part))
    parts.sort(key=lambda part: part[0])
    last = parts[-1][1].page if parts else visits.recording.link
    end = Part(None, last, "file", file_name(file) or "The file", "file", fixed=True)
    return [*(part for _, part in parts), end]


def _why_not(visits: Visits, visit: Visit, did: Did) -> str:
    """Why something pressed isn't in the plugin."""
    for _, by, other in visits.nexts(visit):
        if by is did:
            back = any(one.url == visit.url and one.t > other.t for one in visits.all)
            if bare(other.url) == bare(visit.url):
                return "Led back to this page"
            to = urlsplit(other.url).path or "/"
            return f"Led to {to}, and you came back" if back else f"Led to {to}"
    return "Only opened an ad" if did.ad else "Nothing came of it"


def _steps(done: list[What], away: Collection[int], mine: int) -> list[Step]:
    """The steps, in the order that a plugin needs: the first that applies is the one done. So what
    covers the page is closed first (``away``: those that only close something), and a button that
    came later goes before those that it came of, which may be there still. None of what a plugin
    did by itself, before it was the user's (``mine``), nor of what it has already."""
    presses = [what for what in done if isinstance(what, Did) and what.id not in away]
    asked = [n for n, what in enumerate(done) if isinstance(what, Own | Solved)]
    closed, counted, steps = [], [], []
    for n, what in enumerate(done):
        if _place(what) < mine:
            continue
        if isinstance(what, Counted):
            does = {"name": "countdown", "wait": _waits(what.event)}
            if asked and n > asked[-1]:
                does["alone"] = True
            why = f"The page counted down from {what.event.start} s"
            counted.append(Step(does, "counted", why))
        elif isinstance(what, Did) and not what.event.known:
            by = what.event.by[0].model_dump(exclude_none=True) if what.event.by else {}
            by = by or _by_words(what)
            name = _label(by.get("says", what.words)) or _label(by["press"]) or "press"
            if what.id in away:
                close = {"name": name, "close": by.pop("press"), **by}
                closed.append(Step(close, "closed", "It was over the page, and you closed it"))
            else:
                place = f"{presses.index(what) + 1}. " if len(presses) > 1 else ""
                why = f"{place}You pressed “{what.words[:40]}”"
                steps.insert(0, Step({"name": name, **by}, "pressed", why))
    unlike: dict[str, Step] = {}
    for step in (*closed, *counted, *steps):
        unlike.setdefault(str({key: v for key, v in step.does.items() if key != "name"}), step)
    return list(unlike.values())


def _by_words(did: Did) -> dict[str, str]:
    """How to find what was pressed, where nothing found it alone: by its tag, and its words."""
    el = did.event.el
    return {"press": el.tag, "says": f"^{escaped(el.words)}"} if el.says else {"press": el.tag}


def did_for(own: Own) -> str:
    """What was done for a captcha of the host's own, in words."""
    many = len(own.pressed)
    done = [f"pressed {f'{many} pictures' if many > 1 else 'a picture'}"] if many else []
    done += ["typed letters"] if own.typed else []
    sent = f"“{own.sent.words[:40]}”" if own.sent.words else "its button"
    return f"{' and '.join(done)}, then {sent}" if done else f"pressed {sent}"


def meaning(kind: str, sentence: str) -> Step:
    """The step for a sentence on a page, whose meaning the user said (``MEANINGS``)."""
    pattern = _time(sentence) if kind == "limit" else _plain(sentence)
    says = MEANINGS[kind]
    return Step({"name": says.lower(), kind: pattern}, "said", f"You said this means “{says}”")


def seconds(pattern: str, sentence: str) -> float | None:
    """How long a sentence says to wait, by its pattern (as extension/page.js counts it)."""
    found = re.search(python_pattern(pattern), sentence, re.I)
    each = {"days": 86400, "hours": 3600, "minutes": 60, "seconds": 1}
    groups = {unit: int(n) for unit, n in (found.groupdict() if found else {}).items() if n}
    if groups:
        return float(sum(each[unit] * number for unit, number in groups.items())) or None
    return float(found[1]) if found and found.groups() and found[1] else None


# --- patterns and selectors -----------------------------------------------------------------------


def _anywhere(urls: Iterable[str]) -> str:
    """The start of a pattern for all the addresses of these ones' domains."""
    sites = {site(url): urlsplit(url).netloc.rpartition("@")[2].partition(":")[2] for url in urls}
    names = "|".join(escaped(one) + (f":{port}" if port else "") for one, port in sites.items())
    return rf"^https?://([\w-]+\.)*{names if len(sites) == 1 else f'({names})'}"


def escaped(text: str) -> str:
    """A text, for a pattern (JavaScript's) to find it as it is."""
    return re.sub(r"[.*+?^${}()|\[\]\\]", r"\\\g<0>", text)


def _plain(text: str) -> str:
    """A sentence's pattern: its numbers may be others the next time."""
    return re.sub(r"\d+", r"\\d+", escaped(text))


_UNITS = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}  # by how they start
_AMOUNT = re.compile(r"(\d+)(\s*)(d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)\b", re.I)
_CLOCK = re.compile(r"(\d+:)?\d+:\d+")


def _time(text: str) -> str:
    """The pattern of a sentence that says how long to wait, with that in groups by their units.
    Of several ("1 hour, 5 minutes"), each may be missing the next time."""
    if clock := _CLOCK.search(text):
        hours = r"(?:(?<hours>\d+):)?" if clock[1] else ""
        time = rf"{hours}(?<minutes>\d+):(?<seconds>\d+)"
        return _plain(text[: clock.start()]) + time + _plain(text[clock.end() :])
    amounts = list(_AMOUNT.finditer(text))
    if not amounts:  # (a number alone is of seconds)
        return re.sub(r"\d+", r"(\\d+)", escaped(text), count=1)
    out, seen = [_plain(text[: amounts[0].start()])], set[str]()
    for one, after in pairwise([*amounts, None]):
        if one is None:
            break
        unit, word = _UNITS[one[3][0].lower()], one[3]
        number = r"\d+" if unit in seen else rf"(?<{unit}>\d+)"
        seen.add(unit)
        word = f"{word.removesuffix('s')}s?" if len(word) > 2 else word
        between = _plain(text[one.end() : after.start()]) if after else ""
        part = f"{number}{one[2]}{word}{between}"
        out.append(f"(?:{part})?" if len(amounts) > 1 else part)
    return "".join(out) + _plain(text[amounts[-1].end() :])


def _waits(count: Count) -> str:
    """The pattern of a countdown: its line's; or, if that has the number alone, its element's, in
    the page's source."""
    if count.id and count.line.isdigit():
        return rf'id="{escaped(count.id)}"[^>]*>\s*(\d+)'
    return _time(count.line)


def _given(name: str) -> bool:
    """Whether a part of an address was named by a person ("download"), not a program ("x7f2")."""
    odd = re.search(r"\d|[a-z][A-Z]", name) or not re.search(r"[aeiouy]", name, re.I)
    return not odd or len(name) < 4


def _links(link: str) -> str:
    """The pattern of the host's links: like this one, but for what tells its file from others."""
    url = urlsplit(link)
    host = _anywhere([link])
    parts = [part for part in unquote(url.path).split("/") if part]
    ids = [n for n, part in enumerate(parts) if re.fullmatch(r"[\w-]{4,}(\.html?)?", part)]
    query = [(name, v) for name, v in parse_qsl(url.query) if re.fullmatch(r"[\w-]{4,}", v)]
    at = next((n for n in ids if not _given(parts[n])), None)
    if at is None and not query:
        at = ids[-1] if ids else None
    path = "".join(f"/{escaped(part)}" for part in parts[:at])
    if at is not None:
        id_ = re.sub(r"\.html?$", "", parts[at])
        html = r"(\.html?)?" if id_ != parts[at] else ""
        return rf"{host}{path}/{_id(id_)}{html}(/(?<name>[^/?#]+?)(\.html?)?)?/?([?#]|$)"
    if query:
        name, value = query[0]
        return rf"{host}{path}/?\?([^#]*&)?{escaped(name)}={_id(value)}"
    return f"{host}{path}/"


def _id(text: str) -> str:
    letters = r"\w" if text.isalnum() else r"[\w-]"
    many = f"{{{len(text)}}}" if len(text) < 10 else "{10,}"
    return rf"(?<id>{letters}{many})"


def pages_pattern(pages: Iterable[str]) -> str:
    """The pattern of a host's pages, on the domains of these."""
    return f"{_anywhere(pages)}/"


def _file(recording: Recording, pages: list[str], file: str) -> str | None:
    """The pattern of the file's address: what it has that no page's had, its host, its folder or a
    word of its query. None if there's no such thing."""
    url, host = urlsplit(file), urlsplit(file).hostname or ""
    documents = [r.asked.url for r in recording.requests if r.asked.type in _DOCUMENTS]
    others = [other for other in (recording.link, *pages, *documents) if other != file]
    folders = [part for part in url.path.split("/") if part][:-1]
    tries = []
    if site(file) not in {site(page) for page in pages}:
        tries.append(f"{_anywhere([file])}/")
    elif host not in {urlsplit(page).hostname for page in pages}:
        tries.append(rf"^https?://{_plain(host)}/")
    if folders and _given(folders[0]):
        tries.append(rf"^https?://[^/]+/{escaped(folders[0])}/")
    tries += [rf"[?&]{escaped(name)}=" for name, _ in parse_qsl(url.query) if _given(name)]
    for pattern in tries:
        if not any(re.search(pattern, other, re.I) for other in others):
            return pattern
    return None


_DOCUMENTS = ("main_frame", "sub_frame", "other")  # requests that may be a file's


def file_name(file: str) -> str | None:
    """The file's name, where its address says it."""
    url = urlsplit(file)
    for name, value in parse_qsl(url.query):
        if re.fullmatch(r"(file_?|f)?name|file", name, re.I) and "." in value:
            return value
    last = unquote(url.path.rsplit("/", 1)[-1])
    return last if re.search(r"\.\w{2,5}$", last) else None


def _title(page: Visit, name: str | None) -> str | None:
    """What has the file's name on a page (which may cut it short, in its middle)."""
    start, end = (name or "")[:10].lower(), (name or "").rsplit(".", 1)[-1].lower()
    for one in page.names if name else ():
        said = one.text.lower()
        if said.startswith(start) and said.endswith(end) and len(said) < len(name or "") + 12:
            return one.by
    return None


def _box(own: Own) -> str:
    """What to show of a captcha: the smallest part of the page with a name of its own that has all
    of it; if that's bigger than a phone shows, the pictures, the fields and the button in it."""
    ups = [did.event.up for did in (own.sent, *own.pressed)] + [event.up for event in own.typed]
    for part in ups[0][1:]:
        if not part.by or not all(any(other.n == part.n for other in up) for up in ups[1:]):
            continue
        if part.size[0] <= 520 and part.size[1] <= 700:
            return part.by
        el = own.sent.event.el
        button = f'{el.tag}[type="{el.type}"]' if el.tag == "input" else el.tag
        inside = dict.fromkeys(["img", "canvas", *(event.by for event in own.typed), button])
        return ", ".join(f"{part.by} {one}" for one in inside)
    return "form"


def _label(text: str) -> str:
    """A step's name: a button's first words, or a selector's."""
    return " ".join(re.sub(r"[^a-z]+", " ", text.lower()).split()[:3])
