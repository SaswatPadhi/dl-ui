"""A plugin learned from the recording of a download that the user did by hand
(``filehosts.recording``).

It goes backwards. The file's request came from a page; there, something was pressed, a countdown
ended or a captcha was answered just before; the button was there since something else had been
done; and so on, up to the link. What isn't on that way did nothing for the file: ads, and presses
that led nowhere.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from dlui.domains import domain_of
from dlui.filehosts.hosts import python_pattern
from dlui.filehosts.recording import (
    Ad,
    After,
    Captcha,
    Count,
    Look,
    Name,
    Page,
    Pressed,
    Recording,
    Request,
    Tab,
    Typed,
)

# Milliseconds, at most, between what was done and what came of it
AT_ONCE = 5_000  # a page was left, or the file asked for
LATER = 20_000  # a button appeared
AN_AD = 900  # a pop-up opened
ENDS = 4_000  # between a countdown's end, as reckoned, and what it was for (sooner or later)
FROM_THE_START = 1_500  # after a page came, in which what's there is there by itself

# What a page can mean: a plugin's steps that end a run, for the user to choose from
MEANINGS = {"limit": "Download limit", "gone": "File removed", "refused": "Premium only"}


@dataclass
class Step:
    """A step for a plugin, and where it's from."""

    does: dict[str, Any]  # as the plugin has it
    about: str  # "pressed", "closed", "counted" or "said"
    why: str  # in words, for the user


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
    ads: int  # presses that only opened an ad
    nowhere: int  # and others that the file didn't come of


# --- the recording, page by page ------------------------------------------------------------------


@dataclass(eq=False)
class _Did:
    """Something the user pressed, and what came of it."""

    event: Pressed
    page: str  # its page's address
    ad: bool  # it opened a pop-up (closed at once)
    gone: set[int] = field(default_factory=set)  # what had left the page a moment later

    @property
    def t(self) -> int:
        return self.event.t

    @property
    def words(self) -> str:
        """What it says, its first line."""
        return " ".join(self.event.el.says.strip().split("\n")[0].split())

    @property
    def only_ad(self) -> bool:
        """It did nothing but open an ad: it's on something that says nothing, or leads there."""
        leads = self.event.el.leads
        return self.ad and (not self.words or (bool(leads) and _site(leads) != _site(self.page)))

    @property
    def put_away(self) -> bool:
        """It took away something that was over the page (a notice), whatever it opened besides."""
        over = any(part.over and part.n in self.gone for part in self.event.up)
        return over and bool(self.words) and not self.only_ad

    @property
    def picture(self) -> bool:
        """It's on a picture, or on something with no words that leads nowhere: a captcha's."""
        el = self.event.el
        if self.ad or el.leads or self.gone:
            return False
        ticked = el.type == "checkbox" and any(part.captcha for part in self.event.up)
        return self.event.picture or not self.words or ticked


@dataclass(eq=False)
class _Page:
    """A page, with what there was on it, and what was done there."""

    url: str
    tab: int
    t: int
    looks: list[Look] = field(default_factory=list)
    did: list[_Did] = field(default_factory=list)
    typed: list[Typed] = field(default_factory=list)
    counts: list[Count] = field(default_factory=list)
    captchas: list[Captcha] = field(default_factory=list)
    names: list[Name] = field(default_factory=list)

    def since(self, n: int, t: int) -> int:
        """Since when an element had been there to be pressed, as it was at ``t``."""
        since = t
        for look in reversed(self.looks):
            if look.t <= t:
                if n not in look.on:
                    break
                since = look.t
        return since

    def had(self, what: _What) -> bool:
        """Whether something that was pressed, here or on another visit, was there."""
        if not isinstance(what, _Did | _Own):
            return False
        el = _pressed(what).event.el
        return any(
            (other.names, other.says) == (el.names, el.says)
            for look in self.looks
            for other in look.fresh.values()
        )

    def solved(self) -> Iterator[_Solved]:
        """The known captchas: when each came, and when it was answered, or gone."""
        came: Captcha | None = None
        for event in self.captchas:
            if came and (event.answered or not event.kind):
                yield _Solved(came.kind or "", came.t, event.t)
                came = None
            elif event.kind and not event.answered and not came:
                came = event


@dataclass(frozen=True)
class _Solved:
    """A captcha that's known by its frame."""

    kind: str
    came: int
    answered: int


@dataclass(eq=False)
class _Own:
    """A captcha of the host's own: what was pressed and typed for it, then its button."""

    pressed: list[_Did]
    typed: list[Typed]
    sent: _Did


def _pages(recording: Recording) -> list[_Page]:
    pages: dict[str, _Page] = {}
    all_: list[_Page] = []
    ads = [event.t for event in recording.events if isinstance(event, Ad)]
    for event in recording.events:
        if isinstance(event, Page):
            all_.append(page := _Page(event.url, event.tab, event.t))
            pages[event.doc] = page
        elif isinstance(event, Tab | Ad) or (page := pages.get(event.doc)) is None:
            continue
        elif isinstance(event, Look):
            page.looks.append(event)
        elif isinstance(event, Pressed):
            page.did.append(_Did(event, page.url, any(0 <= t - event.t + 50 < AN_AD for t in ads)))
        elif isinstance(event, After):
            if did := next((d for d in reversed(page.did) if d.event.n == event.n), None):
                did.gone = set(event.gone)
        elif isinstance(event, Typed):
            page.typed.append(event)
        elif isinstance(event, Count):
            page.counts.append(event)
        elif isinstance(event, Captcha):
            page.captchas.append(event)
        else:
            page.names += event.all
    return all_


# --- what led to the file -------------------------------------------------------------------------

_What = _Did | Count | _Solved | _Own


def _way(recording: Recording, pages: list[_Page], file: str) -> list[tuple[_Page, list[_What]]]:
    """The pages on the way to the file, from the link on, each with what was done there for it."""
    tabs = {event.id: event.opener for event in recording.events if isinstance(event, Tab)}
    requests = recording.requests

    def origin(request: Request) -> _Page | None:
        """The page that a request came from."""
        asked = request.asked
        for page in reversed(pages):
            same = page.url.split("#")[0] == (asked.origin or "").split("#")[0]
            if same and page.t <= asked.t and page.tab in (asked.tab, tabs.get(asked.tab)):
                return page
        return None

    def brought(page: _Page) -> Request | None:
        """The request that a page came by: the first of those that it was sent on from."""
        mine = [
            request
            for request in requests
            if request.asked.type == "main_frame"
            and request.asked.tab == page.tab
            and request.asked.t <= page.t + 50
        ]
        return next((one for one in mine if one.asked.id == mine[-1].asked.id), None)

    way: list[tuple[_Page, list[_What]]] = []
    request = next((one for one in reversed(requests) if one.asked.url == file), None)
    page = (request and origin(request)) or (pages[-1] if pages else None)
    last = max((did.t for did in page.did), default=page.t) if page else 0
    goal = request.asked.t if request else last  # (it's always told of, but where there's no room)
    while page and all(page is not other for other, _ in way):
        led = _led(page, goal)
        visits = [other for other in pages if other.url == page.url and other.t <= page.t]
        closed = [did for visit in visits for did in visit.did if did.put_away]
        until = max((_pressed(what).t for what in led if isinstance(what, _Did | _Own)), default=0)
        way.insert(0, (page, [*(did for did in closed if did.t < until), *led]))
        # (come back to, after a wrong turn: what was pressed then was there the first time too)
        page = next((visit for visit in visits if led and visit.had(led[0])), page)
        came = brought(page)
        if not came or not came.asked.origin:
            break
        page, goal = origin(came), came.asked.t
    return way


def _led(page: _Page, goal: int) -> list[_What]:
    """What was done on a page for what happened at ``goal`` (it was left for the next one, or the
    file was asked for): each thing is what the one after it came of."""
    presses = [
        did
        for did in page.did
        if did.event.button and not (did.only_ad or did.put_away or did.picture)
    ]
    left: list[tuple[int, _What]] = [(did.t, did) for did in presses]
    left += [(count.at + 1000 * count.start, count) for count in page.counts]
    left += [(solved.answered, solved) for solved in page.solved()]
    led: list[_What] = []
    at, most = goal, AT_ONCE
    while causes := [
        (min(t, at), what)
        for t, what in left
        if (abs(t - at) <= ENDS if isinstance(what, Count) else -500 <= at - t <= most)
    ]:
        _, what = max(causes, key=lambda cause: cause[0])
        left = [one for one in left if one[1] is not what]
        most = LATER
        if isinstance(what, Count):
            at = what.at
        elif isinstance(what, _Solved):
            at = what.came
        elif isinstance(what, _Did):
            at = page.since(what.event.n, what.t)
            before = max((did.t for did in presses if did.t < what.t), default=page.t)
            if own := _own(page, what, before):
                parts = [(did.event.n, did.t) for did in own.pressed]
                parts += [(typed.n, typed.t) for typed in own.typed]
                at = min(at, *(page.since(n, t) for n, t in parts))
                what = own
        led.insert(0, what)
        if isinstance(what, _Did | _Own) and at <= page.t + FROM_THE_START:
            break
    return led


def _pressed(what: _Did | _Own) -> _Did:
    return what.sent if isinstance(what, _Own) else what


def _own(page: _Page, sent: _Did, before: int) -> _Own | None:
    """The captcha of the page's own that a button sent, if it did: pictures were pressed near it,
    or a field was typed in, since what was pressed ``before``."""
    around = {part.n for part in sent.event.up[1:]}

    def near(event: Pressed | Typed) -> bool:
        return before < event.t < sent.t and any(part.n in around for part in event.up[1:])

    typed = [event for event in page.typed if near(event)]
    fields = {event.n for event in typed}
    pressed = [d for d in page.did if d.picture and near(d.event) and d.event.n not in fields]
    return _Own(pressed, typed, sent) if pressed or typed else None


# --- the plugin's parts ---------------------------------------------------------------------------


def learn(recording: Recording, file: str) -> Learned:
    """A plugin's parts, from a recording that led to a file at that address."""
    pages = _pages(recording)
    way = _way(recording, pages, file)
    done = [what for _, led in way for what in led]
    used = {id(_pressed(what)) for what in done if isinstance(what, _Did | _Own)}
    used |= {id(did) for what in done if isinstance(what, _Own) for did in what.pressed}
    others = [did for page in pages for did in page.did if id(did) not in used and did.event.button]
    own = next((what for what in reversed(done) if isinstance(what, _Own)), None)
    solved = next((what for what in done if isinstance(what, _Solved)), None)
    return Learned(
        site=_site(recording.link),
        links=_links(recording.link),
        pages=[page.url for page, _ in way] or [recording.link],
        file=file,
        file_pattern=_file(recording, [page.url for page, _ in way], file),
        title=_title(way[0][0], _file_name(file)) if way else None,
        captcha=_did_for(own) if own else solved and solved.kind,
        box=own and _box(own),
        steps=_steps(done),
        ads=sum(did.ad for did in others),
        nowhere=sum(not did.ad for did in others),
    )


def _steps(done: list[_What]) -> list[Step]:
    """The steps, in the order that a plugin needs: the first that applies is the one done. So what
    covers the page is closed first, and a button that came later goes before those that it came
    of, which may be there still."""
    presses = [what for what in done if isinstance(what, _Did) and not what.put_away]
    asked = [n for n, what in enumerate(done) if isinstance(what, _Own | _Solved)]
    closed, counted, pressed = [], [], []
    for n, what in enumerate(done):
        if isinstance(what, Count):
            does = {"name": "countdown", "wait": _waits(what)}
            if asked and n > asked[-1]:
                does["alone"] = True
            counted.append(Step(does, "counted", f"The page counted down from {what.start} s"))
        elif isinstance(what, _Did) and not what.event.known:
            by = what.event.by[0].model_dump(exclude_none=True) if what.event.by else {}
            by = by or {"press": what.event.el.tag, "says": f"^{escaped(what.words)}"}
            name = _label(by.get("says", what.words)) or _label(by["press"]) or "press"
            if what.put_away:
                close = {"name": name, "close": by.pop("press"), **by}
                closed.append(Step(close, "closed", "It was over the page, and you closed it"))
            else:
                place = f"{presses.index(what) + 1}. " if len(presses) > 1 else ""
                why = f"{place}You pressed “{what.words[:40]}”"
                pressed.insert(0, Step({"name": name, **by}, "pressed", why))
    unlike: dict[str, Step] = {}
    for step in (*closed, *counted, *pressed):
        unlike.setdefault(str({key: v for key, v in step.does.items() if key != "name"}), step)
    return list(unlike.values())


def _did_for(own: _Own) -> str:
    """What was done for a captcha of the host's own, in words."""
    many = len(own.pressed)
    pictures = [f"{many} pictures" if many > 1 else "a picture"] if many else []
    letters = ["letters typed"] if own.typed else []
    sent = f"“{own.sent.words[:40]}”" if own.sent.words else "its button"
    return f"{' and '.join([*pictures, *letters])}, then {sent}"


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


def _site(url: str) -> str:
    return domain_of(urlsplit(url).hostname or "")


def _anywhere(urls: Iterable[str]) -> str:
    """The start of a pattern for all the addresses of these ones' domains."""
    sites = {_site(url): urlsplit(url).netloc.rpartition("@")[2].partition(":")[2] for url in urls}
    names = "|".join(escaped(site) + (f":{port}" if port else "") for site, port in sites.items())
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
    if _site(file) not in {_site(page) for page in pages}:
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


def _file_name(file: str) -> str | None:
    """The file's name, where its address says it."""
    url = urlsplit(file)
    for name, value in parse_qsl(url.query):
        if re.fullmatch(r"(file_?|f)?name|file", name, re.I) and "." in value:
            return value
    last = unquote(url.path.rsplit("/", 1)[-1])
    return last if re.search(r"\.\w{2,5}$", last) else None


def _title(page: _Page, name: str | None) -> str | None:
    """What has the file's name on a page (which may cut it short, in its middle)."""
    start, end = (name or "")[:10].lower(), (name or "").rsplit(".", 1)[-1].lower()
    for one in page.names if name else ():
        said = one.text.lower()
        if said.startswith(start) and said.endswith(end) and len(said) < len(name or "") + 12:
            return one.by
    return None


def _box(own: _Own) -> str:
    """What to show of a captcha: the smallest part of the page with a name of its own that has all
    of it; if that's bigger than a phone shows, the pictures, the fields and the button in it."""
    ups = [did.event.up for did in (own.sent, *own.pressed)] + [event.up for event in own.typed]
    for part in ups[0]:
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
