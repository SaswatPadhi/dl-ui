"""A recording (``filehosts.recording``), page by page: what there was on each, what was done there,
and how each came of another. What a plugin is learned from (``filehosts.learning``), and tried on
(``filehosts.checking``).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from dlui.domains import domain_of
from dlui.filehosts.recording import (
    Ad,
    After,
    Captcha,
    Count,
    Lines,
    Look,
    Marked,
    Name,
    Node,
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
EMPTY = 40_000  # square pixels: something without words that's bigger isn't an icon


def site(url: str) -> str:
    return domain_of(urlsplit(url).hostname or "")


def bare(url: str | None) -> str:
    return (url or "").split("#")[0]


@dataclass(eq=False)
class Did:
    """Something pressed, and what came of it."""

    id: int  # its place among the recording's events
    event: Pressed
    page: str  # its page's address
    ad: bool  # it opened a pop-up (closed at once)
    gone: set[int] = field(default_factory=set)  # what had left the page a moment later

    @property
    def t(self) -> int:
        return self.event.t

    @property
    def words(self) -> str:
        return self.event.el.words

    @property
    def says(self) -> str:
        """What it was, for the user: its words, or of what they meant to press."""
        if says := self.words or (self.event.under or "").split("\n")[0].strip():
            return f"“{says[:80]}”"
        wide, high = self.event.up[0].size if self.event.up else (0, 0)
        return "Empty area" if wide * high > EMPTY else "Icon"

    @property
    def only_ad(self) -> bool:
        """It did nothing but open an ad: it's on something that says nothing, or leads there."""
        leads = self.event.el.leads
        return self.ad and (not self.words or (bool(leads) and site(leads) != site(self.page)))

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

    @property
    def leads(self) -> bool:
        """Whether something may have come of it, as far as can be told by itself."""
        return self.event.button and not (self.only_ad or self.put_away or self.picture)


@dataclass(frozen=True)
class Solved:
    """A captcha that's known by its frame."""

    id: int
    kind: str
    came: int
    answered: int


@dataclass(eq=False)
class Own:
    """A captcha of the host's own: what was pressed and typed for it, then its button."""

    pressed: list[Did]
    typed: list[Typed]
    sent: Did


@dataclass(eq=False)
class Counted:
    """A countdown: of a line of the page's text."""

    id: int
    event: Count
    marked: bool = False  # the user said that it's one

    @property
    def ends(self) -> int:
        """When it was over, as reckoned."""
        return self.event.at + 1000 * self.event.start


What = Did | Counted | Solved | Own  # something done, or that happened, and led on


@dataclass(eq=False)
class Visit:
    """A page, with what there was on it, and what was done there."""

    url: str
    doc: str
    tab: int
    t: int
    looks: list[Look] = field(default_factory=list)
    did: list[Did] = field(default_factory=list)
    typed: list[Typed] = field(default_factory=list)
    counts: list[Counted] = field(default_factory=list)
    captchas: list[tuple[int, Captcha]] = field(default_factory=list)
    marks: list[tuple[int, Marked]] = field(default_factory=list)
    names: list[Name] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)

    def on(self, t: int) -> list[int]:
        """What there was to be pressed at ``t``, by its numbers."""
        return next((look.on for look in reversed(self.looks) if look.t <= t), [])

    def last(self, t: int) -> Did | None:
        """What was pressed just before something that happened at ``t``, if anything was."""
        before = [did for did in self.did if -50 <= t - did.t <= AT_ONCE]
        return max(before, key=lambda did: did.t, default=None)

    @property
    def marked(self) -> tuple[int, Marked] | None:
        """The captcha that the user marked last, unless one was solved that's known by itself."""
        return self.marks[-1] if self.marks and not any(self.solved()) else None

    def nodes(self) -> dict[int, Node]:
        """The places of all that there was."""
        marks = (mark for _, mark in self.marks)
        all_ = (*self.looks, *(did.event for did in self.did), *self.typed, *marks)
        return {n: node for event in all_ for n, node in event.nodes.items()}

    def since(self, n: int, t: int) -> int:
        """Since when an element had been there to be pressed, as it was at ``t``."""
        since = t
        for look in reversed(self.looks):
            if look.t <= t:
                if n not in look.on:
                    break
                since = look.t
        return since

    def had(self, what: What) -> bool:
        """Whether something that was pressed, here or on another visit, was there."""
        if not isinstance(what, Did | Own):
            return False
        el = pressed(what).event.el
        return any(
            other.names == el.names and other.says_as(el)
            for look in self.looks
            for other in look.fresh.values()
        )

    def solved(self) -> Iterator[Solved]:
        """The known captchas: when each came, and when it was answered, or gone."""
        came: tuple[int, Captcha] | None = None
        for id_, event in self.captchas:
            if came and (event.answered or not event.kind):
                yield Solved(came[0], came[1].kind or "", came[1].t, event.t)
                came = None
            elif event.kind and not event.answered and not came:
                came = (id_, event)

    def own(self, sent: Did, before: int) -> Own | None:
        """The captcha of the page's own that a button sent, if it did: pictures were pressed near
        it, or a field was typed in, since what was pressed ``before``."""
        around = {part.n for part in sent.event.up[1:]}

        def near(event: Pressed | Typed) -> bool:
            return before < event.t < sent.t and any(part.n in around for part in event.up[1:])

        typed = [event for event in self.typed if near(event)]
        fields = {event.n for event in typed}
        some = [d for d in self.did if d.picture and near(d.event) and d.event.n not in fields]
        return Own(some, typed, sent) if some or typed else None


def pressed(what: Did | Own) -> Did:
    return what.sent if isinstance(what, Own) else what


class Visits:
    """All of them, in their order."""

    def __init__(self, recording: Recording) -> None:
        self.recording = recording
        self.all: list[Visit] = []
        self._openers: dict[int, int] = {}  # tabs, by those that they opened
        visits: dict[str, Visit] = {}
        ads = [event.t for event in recording.events if isinstance(event, Ad)]
        for id_, event in enumerate(recording.events):
            if isinstance(event, Tab):
                self._openers[event.id] = event.opener
            elif isinstance(event, Page):
                self.all.append(visit := Visit(event.url, event.doc, event.tab, event.t))
                visits[event.doc] = visit
            elif isinstance(event, Ad) or (visit := visits.get(event.doc)) is None:
                continue
            elif isinstance(event, Look):
                visit.looks.append(event)
            elif isinstance(event, Pressed):
                ad = any(0 <= t - event.t + 50 < AN_AD for t in ads)
                visit.did.append(Did(id_, event, visit.url, ad))
            elif isinstance(event, After):
                if did := next((d for d in reversed(visit.did) if d.event.n == event.n), None):
                    did.gone = set(event.gone)
            elif isinstance(event, Typed):
                visit.typed.append(event)
            elif isinstance(event, Count):
                told = (one for one in visit.counts if one.event.element == event.element)
                if event.marked and (same := next(told, None)):
                    same.marked = True
                else:
                    visit.counts.append(Counted(id_, event, event.marked))
            elif isinstance(event, Captcha):
                visit.captchas.append((id_, event))
            elif isinstance(event, Marked):
                visit.marks.append((id_, event))
            elif isinstance(event, Lines):
                visit.lines += event.lines
            else:
                visit.names += event.all

    def request(self, url: str) -> Request | None:
        """The last request for an address."""
        return next((r for r in reversed(self.recording.requests) if r.asked.url == url), None)

    def origin(self, request: Request) -> Visit | None:
        """The page that a request came from."""
        asked = request.asked
        tabs = (asked.tab, self._openers.get(asked.tab))
        for visit in reversed(self.all):
            if bare(visit.url) == bare(asked.origin) and visit.t <= asked.t and visit.tab in tabs:
                return visit
        return None

    def brought(self, visit: Visit) -> Request | None:
        """The request that a page came by: the first of those that it was sent on from."""
        mine = [
            request
            for request in self.recording.requests
            if request.asked.type == "main_frame"
            and request.asked.tab == visit.tab
            and request.asked.t <= visit.t + 50
        ]
        return next((one for one in mine if one.asked.id == mine[-1].asked.id), None)

    def nexts(self, visit: Visit) -> list[tuple[int, Did | None, Visit]]:
        """The pages that came from one: when it was left for each, and what was pressed for it
        (None: it went on by itself)."""
        came = [(self.brought(other), other) for other in self.all]
        return [
            (request.asked.t, visit.last(request.asked.t), other)
            for request, other in came
            if request and request.asked.origin and self.origin(request) is visit
        ]
