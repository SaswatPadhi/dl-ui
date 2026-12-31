"""Whether a plugin gets to the file on a recording's pages (``filehosts.recording``), as page.js
would go through them: the host isn't asked anything, and no browser's opened.

It goes from page to page as it was recorded. At each moment, the first of the plugin's steps that
applies has to press something that was pressed there (what would have come of anything else isn't
known); and that has to have been there without what isn't in the plugin. A press left out that
changed nothing to be seen can't be told from one that did nothing.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from dlui.filehosts.hosts import python_pattern
from dlui.filehosts.learning import MEANINGS, Tags, way
from dlui.filehosts.recording import DOCUMENTS, Element, Look, Node, Recording
from dlui.filehosts.selectors import Unknown, matches
from dlui.filehosts.visits import (
    ENDS,
    FROM_THE_START,
    LATER,
    Counted,
    Did,
    Own,
    Visit,
    Visits,
    What,
    bare,
)

PATIENCE = 45  # seconds without anything to do on a page, till a plugin's stuck (page.js's)
TIMES = 3  # that a step presses something on a page, at most (page.js's)
MOST = 100  # pages gone through


@dataclass
class Checked:
    """How a plugin does on a recording."""

    stop: int | None = None  # the event that it doesn't get past (its place in the recording)
    where: str | None = None  # what that is, in words
    why: str | None = None  # why it doesn't get to the file; None: it does
    unsure: bool = False  # (it can't be told whether it does)
    way: list[str] = field(default_factory=list)  # what it does: its steps and captchas, by name


class _Stop(Exception):
    def __init__(self, why: str, at: Did | Counted | None = None) -> None:
        super().__init__(why)
        self.why, self.at = why, at


def check(
    recording: Recording, plugin: Mapping[str, Any], file: str, tags: Tags | None = None
) -> Checked:
    """``tags``: what the user said that some of its presses were (a captcha's button, say)."""
    found = Checked()
    try:
        walk = _Walk(recording, plugin, file, tags or {}, found.way)
        try:
            walk.go()
        except _Stop as stop:
            found.why = stop.why
            if at := stop.at:
                captcha = any(own.sent is at for own in walk.own)
                called = "the countdown" if isinstance(at, Counted) else at.says
                found.stop, found.where = at.id, "the captcha" if captcha else called
    except (Unknown, RecursionError) as exc:
        found.why, found.unsure = f"Cannot check this selector: {exc}", True
    except re.error as exc:
        found.why, found.unsure = f"Cannot check this pattern: {exc.pattern}", True
    return found


class _Walk:
    def __init__(
        self,
        recording: Recording,
        plugin: Mapping[str, Any],
        file: str,
        tags: Tags,
        way_: list[str],
    ) -> None:
        self.recording, self.plugin, self.file, self.way = recording, plugin, file, way_
        self.steps = [step for step in _list(plugin.get("steps")) if isinstance(step, dict)]
        self.visits = Visits(recording)
        self.last: Did | None = None  # what it pressed last
        led = [what for _, all_ in way(self.visits, file) for what in all_]
        self.led = {what.id for what in led if isinstance(what, Did)}
        self.known = self.led | {id_ for id_, tag in tags.items() if tag == "step"}
        self.own = list(self._own(led, tags))
        # When each page was left, by which press (None: by itself), and for which (None: the file)
        self.left: dict[int, list[tuple[int, Did | None, Visit | None]]] = {
            id(visit): [*self.visits.nexts(visit)] for visit in self.visits.all
        }
        asked = self.visits.request(file)
        if asked and (visit := self.visits.origin(asked)):
            t = asked.asked.t
            self.left[id(visit)].append((t, visit.last(t), None))

    def _own(self, led: Collection[What], tags: Tags) -> Iterator[Own]:
        """The captchas of the host's own, if the plugin shows them: the user's to solve."""
        captcha = self.plugin.get("captcha")
        box = captcha.get("box") if isinstance(captcha, dict) else None
        if not isinstance(box, str):
            return
        for visit in self.visits.all:
            nodes = visit.nodes()
            try:
                shown = any(matches(box, n, nodes) for n in nodes)
            except Unknown:
                shown = True
            for did in visit.did if shown else ():
                own = next((one for one in led if isinstance(one, Own) and one.sent is did), None)
                if tags.get(did.id, "captcha" if own else None) == "captcha":
                    yield own or visit.own(did, 0) or Own([], [], did)

    def go(self) -> None:
        self._addresses()
        if not self.visits.all:
            raise _Stop("The recording is empty")
        to: Visit | None = self.visits.all[0]
        for _ in range(MOST):
            if (to := self._through(to)) is None:
                return
        raise _Stop("Endless loop", self.last)

    def _addresses(self) -> None:
        """What the plugin knows by its address: its links, and no page for the file."""
        if "links" in self.plugin and not _finds(self.plugin["links"], self.recording.link):
            raise _Stop("“links” does not match this link")
        file = self.visits.request(self.file)
        for request in self.recording.requests:
            asked = request.asked
            if asked.type not in DOCUMENTS or asked.url == self.file:
                continue
            if file and asked.id == file.asked.id:  # (sent on to it)
                continue
            if any(_finds(pattern, asked.url) for pattern in _list(self.plugin.get("file"))):
                raise _Stop(f"“file” also matches {_path(asked.url)}")

    # --- a page ---------------------------------------------------------------------------------

    def _through(self, visit: Visit) -> Visit | None:
        """Through a page, to the one that comes next; None: the file."""
        if not _finds(self.plugin.get("pages"), visit.url):
            raise _Stop(f"“pages” does not match {_path(visit.url)}", self.last)
        self._ends(visit)
        nodes: dict[int, Node] = {}
        there: dict[int, Element] = {}
        used: list[int] = []  # steps done on this page
        done: list[Did] = []
        now = visit.t
        for n, look in enumerate(visit.looks):
            nodes |= look.nodes
            there |= look.fresh
            until = visit.looks[n + 1].t if n + 1 < len(visit.looks) else None
            now = max(now, look.t)
            while until is None or now < until:
                busy = any(came <= now < sent for came, sent in self._captchas(visit))
                again = [did for did in visit.did if look.t <= did.t and did not in done]
                again = [did for did in again if until is None or did.t < until]
                if (found := self._applies(visit, look, nodes, there, used, again, busy)) is None:
                    break
                step, did, on = found
                used.append(step)
                if on is visit:
                    self._came_of(visit, did, done)
                if "close" not in self.steps[step]:
                    self.way.append(str(self.steps[step].get("name") or ""))
                self.last = did
                done.append(did)
                for _, by, to in self.left[id(on)]:
                    if by is did:
                        self._past(visit)
                        return to
                if on is not visit:
                    return on
                now = max(now, did.t + 1)
        return self._by_itself(visit, done)

    def _applies(
        self,
        visit: Visit,
        look: Look,
        nodes: Mapping[int, Node],
        there: Mapping[int, Element],
        used: Collection[int],
        again: Collection[Did],
        busy: bool,
    ) -> tuple[int, Did, Visit] | None:
        """The first step that presses something now, when that was pressed, and on which visit."""
        for n, step in enumerate(self.steps):
            if (busy and "close" not in step) or not _on(step, visit):
                continue
            for number in look.on:
                el = there.get(number)
                if el is None or not _names(step, number, el, nodes):
                    continue
                if n not in used:
                    return n, *self._pressed(visit, n, number, el)
                # (it presses the same again, or what's there now, as it's no further)
                did = next((did for did in again if _same(did, number, el)), None)
                if did and sum(one == n for one in used) < TIMES:
                    return n, did, visit
                break
        return None

    def _pressed(self, visit: Visit, step: int, n: int, el: Element) -> tuple[Did, Visit]:
        """When something was pressed, on this page (it, or what the page had put in its place by
        then); or on another visit to it, as after a wrong turn."""
        if did := next((did for did in visit.did if _same(did, n, el)), None):
            return did, visit
        for on in (visit, *(one for one in self.visits.all if self._one_page(one, visit))):
            for did in on.did:
                there = on is visit and n in visit.on(did.t)
                if not there and did.event.el.names == el.names and did.event.el.says_as(el):
                    return did, on
        whose, what = self._whose(step), f"“{el.words[:40]}”" if el.words else "an icon"
        where = _path(visit.url)
        if whose and where == _path(whose.page):
            where = "a later page" if whose.t < visit.t else "an earlier page"
            where = "this page" if whose in visit.did else where
        raise _Stop(f"Also clicks {what} on {where}", whose)

    def _whose(self, step: int) -> Did | None:
        """The first press that a step is for: one that's known to be a step's, if there's any."""
        those = []
        for visit in self.visits.all:
            nodes = visit.nodes()
            for did in visit.did:
                if _names(self.steps[step], did.event.n, did.event.el, nodes):
                    those.append(did)
        return next((did for did in those if did.id in self.known), those[0] if those else None)

    def _one_page(self, one: Visit, other: Visit) -> bool:
        """Whether two visits are to one page: gone back to, or asked for anew by its address."""
        came = [self.visits.brought(visit) for visit in (one, other)]
        asked = all(request and request.asked.method == "GET" for request in came)
        return one.doc == other.doc or (asked and bare(one.url) == bare(other.url))

    # --- what came of what ------------------------------------------------------------------------

    def _came_of(self, visit: Visit, did: Did, done: Collection[Did]) -> None:
        """What's to be pressed has to be there by itself, or by what's done; and not under
        something that the plugin leaves there."""
        since = visit.since(did.event.n, did.t)
        causes: list[tuple[int, Did | Counted | None]] = []
        if since > visit.t + FROM_THE_START:
            causes += [(d.t, d) for d in visit.did if d.leads and 0 <= since - d.t <= LATER]
            causes += [(c.ends, c) for c in visit.counts if abs(since - c.ends) <= ENDS]
            solved = [solved.answered for solved in visit.solved()]
            causes += [(t, None) for t in solved if 0 <= since - t <= LATER]
        _, cause = max(causes, key=lambda one: one[0], default=(0, None))
        if isinstance(cause, Counted):
            cause = self._waited(visit, cause)
        if cause and not self._is_done(cause, done):
            raise _Stop(f"Appears only after {_called(cause)}", did)
        for box in visit.did:
            if did.put_away or not box.put_away or box.t > did.t:
                continue
            if not self._step_of(visit, box):
                raise _Stop(f"Covered until {_called(box)} is clicked", did)

    def _waited(self, visit: Visit, count: Counted) -> Did | None:
        """A countdown's waited for: the press that it began with (None: it began by itself)."""
        if count.event.start >= PATIENCE and not any("wait" in step for step in self.steps):
            raise _Stop(f"Times out after {PATIENCE} s without this step", count)
        at = count.event.at
        if at <= visit.t + FROM_THE_START:
            return None
        before = [did for did in visit.did if did.leads and 0 <= at - did.t <= LATER]
        return max(before, key=lambda did: did.t, default=None)

    def _is_done(self, did: Did, done: Collection[Did]) -> bool:
        return did in done or any(did is own.sent or did in own.pressed for own in self.own)

    def _by_itself(self, visit: Visit, done: list[Did]) -> Visit | None:
        """With nothing more to press, a page goes on by itself: after a countdown, or once its
        captcha's sent. If it doesn't, the plugin's stuck there."""
        for t, by, to in self.left[id(visit)]:
            if by and not self._is_done(by, done):
                continue
            for count in visit.counts if by is None else ():
                began = self._waited(visit, count) if abs(count.ends - t) <= 2 * ENDS else None
                if began and not self._is_done(began, done):
                    raise _Stop(f"Starts only after {_called(began)}", count)
            self._past(visit)
            return to
        same = [one for one in self.visits.all if one is visit or self._one_page(one, visit)]
        left = [(one, by, to) for one in same for _, by, to in self.left[id(one)] if by]
        left = [one for one in left if one[1].id in self.led] or left  # (not a wrong turn's)
        if not left:
            raise _Stop(f"Leads to {_path(visit.url)}, with no next step", self.last)
        on, by, to = left[0]
        if on is not visit and (step := self._step_of(on, by)):  # (pressed again, it leads on)
            self._came_of(on, by, done)
            self.way.append(str(step.get("name") or ""))
            self._past(on)
            return to
        what = "the file" if to is None else "the next page"
        raise _Stop(f"Leads to {what}, but no step clicks it", by)

    def _step_of(self, visit: Visit, did: Did) -> dict[str, Any] | None:
        """The step that would press what was pressed."""
        nodes, el = visit.nodes(), did.event.el
        those = (step for step in self.steps if _on(step, visit))
        return next((step for step in those if _names(step, did.event.n, el, nodes)), None)

    def _past(self, visit: Visit) -> None:
        """A page's behind it, with its captchas."""
        self.way += [solved.kind for solved in visit.solved()]
        self.way += ["captcha" for own in self.own if own.sent in visit.did]

    def _captchas(self, visit: Visit) -> Iterator[tuple[int, int]]:
        """When there were captchas on a page: nothing's pressed meanwhile."""
        for solved in visit.solved():
            yield solved.came, solved.answered
        for own in self.own:
            if own.sent in visit.did:
                parts = [(did.event.n, did.t) for did in own.pressed]
                parts += [(typed.n, typed.t) for typed in own.typed]
                yield min((visit.since(n, t) for n, t in parts), default=own.sent.t), own.sent.t

    def _ends(self, visit: Visit) -> None:
        """A step that ends a run mustn't find its words on a page that led on."""
        for step in self.steps:
            for kind, means in MEANINGS.items():
                if "in" in step:  # (what was in an element isn't recorded)
                    continue
                if isinstance(pattern := step.get(kind), str) and _on(step, visit):
                    text = "\n".join(visit.lines)
                    if found := re.search(python_pattern(pattern), text, re.I):
                        said = " ".join(found[0].split())[:60]
                        raise _Stop(f"“{said}” matches “{means}”")


def _called(did: Did) -> str:
    """What was pressed, within a sentence."""
    return did.says if did.says.startswith("“") else f"an {did.says.lower()}"


def _list(value: Any) -> list:
    """What a plugin has where a list belongs (it may be one that's being written)."""
    return value if isinstance(value, list) else []


def _names(step: Mapping[str, Any], n: int, el: Element, nodes: Mapping[int, Node]) -> bool:
    """Whether a step presses an element."""
    selector = step.get("press") or step.get("close")
    if not isinstance(selector, str):
        return False
    says = step.get("says") is None or _finds(step["says"], el.says.strip())
    return says and matches(selector, n, nodes)


def _same(did: Did, n: int, el: Element) -> bool:
    """Whether that's what was pressed: an element, as it was then."""
    return did.event.n == n and did.event.el.says_as(el)


def _on(step: Mapping[str, Any], visit: Visit) -> bool:
    """Whether a step's for this page."""
    return step.get("on") is None or _finds(step["on"], visit.url)


def _finds(pattern: Any, text: str) -> bool:
    return isinstance(pattern, str) and bool(re.search(python_pattern(pattern), text, re.I))


def _path(url: str) -> str:
    """An address, for a person."""
    return (urlsplit(url).path or "/")[:60]
