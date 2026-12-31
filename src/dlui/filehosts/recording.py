"""What happened in a run, as the browser's container tells it (docs/BROWSER.md, ``seen``): each
request with its answer, and what each page had to be pressed and what was done on it. A plugin is
learned from one that the user went through by hand (``filehosts.learning``), which is kept as a
HAR too; and plugins are tried on it (``filehosts.checking``).

It's a web page's word, more or less: what isn't as it should be is left out, and what's kept is
limited (``WORDS``, ``BODIES``).
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlsplit

from pydantic import (
    Base64Bytes,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from dlui.filehosts.anonymous import each, texts

WORDS = 10 << 20  # bytes of what's told, without the answers' bodies
BODIES = 30 << 20  # bytes of those
BLANK = "***"  # in place of what isn't kept
SHORT = 4  # characters: something shorter that the user typed isn't looked for everywhere
SECRET = re.compile("auth|cookie|token|key|secret|session|[cx]srf")  # in headers' names
DOCUMENTS = ("main_frame", "sub_frame", "other")  # requests that may be a file's (or a page's)

Text = Annotated[str, StringConstraints(max_length=500)]
Url = Annotated[str, StringConstraints(max_length=20_000)]
Headers = Annotated[
    list[tuple[Annotated[str, StringConstraints(max_length=200)], Url]], Field(max_length=200)
]


class _Said(BaseModel):
    model_config = ConfigDict(frozen=True, ser_json_bytes="base64")


class _Event(_Said):
    t: int  # when, in milliseconds since 1970


class Finder(_Said):
    """How a plugin's step finds what it presses."""

    press: Text
    says: Text | None = None


class Element(_Said):
    """Something that can be pressed."""

    tag: Text
    says: Text = ""  # its words
    label: Text | None = None  # or, an icon's, what describes it
    type: Text | None = None
    names: list[Text] = []  # CSS selectors it answers to, the most telling first
    leads: Url | None = None  # where its link goes ("": a script's)

    @property
    def words(self) -> str:
        """What it says, or stands for: its first line."""
        return " ".join((self.says.strip() or self.label or "").split("\n")[0].split())

    def says_as(self, other: Element) -> bool:
        """Whether it says the same as another, but for its numbers."""
        return re.sub(r"\d+", "0", self.words) == re.sub(r"\d+", "0", other.words)


class Around(_Said):
    """An element, or one that it's in."""

    n: int
    size: tuple[int, int]
    over: bool  # it's over the rest of the page, in the middle of the window
    by: Text | None = None  # a selector that finds it alone
    captcha: bool = False  # it's named for one


class Page(_Event):
    """A page came, or was gone back to (``again``)."""

    k: Literal["page", "again"]
    doc: Text  # its own name: what's told of it has that too
    tab: int
    url: Url


# An element's place in its page: its parent's number (0: none), its tag, and its attributes. Those
# of what's told of, and of all that they're in, come once, and again as their attributes change.
Node = tuple[int, Text, dict[Text, Text]]


class Look(_Event):
    """What there is to be pressed: ``on``, by numbers; and those that are new, or say something
    else now."""

    k: Literal["look"]
    doc: Text
    on: Annotated[list[int], Field(max_length=400)]
    fresh: dict[int, Element]
    nodes: dict[int, Node] = {}


class Pressed(_Event):
    """The user pressed something."""

    k: Literal["press"]
    doc: Text
    n: int
    el: Element
    button: bool  # it's a link or a button; else some other part of the page
    picture: bool  # it's a picture
    by: list[Finder]  # those that find it, and no other, the most telling first
    known: Text | None = None  # the step of the plugin that would
    under: Text | None = None  # it says nothing, and was over a button that says this (an ad's)
    up: list[Around]  # it, and what it's in
    nodes: dict[int, Node] = {}


class After(_Event):
    """What of it, and of what it's in, had left the page a moment later."""

    k: Literal["after"]
    doc: Text
    n: int
    gone: list[int]


class Typed(_Event):
    """The user typed something in a field (never what)."""

    k: Literal["typed"]
    doc: Text
    n: int
    name: Text | None = None
    type: Text
    by: Text
    up: list[Around]
    nodes: dict[int, Node] = {}


class Lines(_Event):
    """Lines of the page's text that are new, but for their numbers."""

    k: Literal["text"]
    doc: Text
    lines: list[Text]


class Count(_Event):
    """A line of the page counts down."""

    k: Literal["count"]
    doc: Text
    line: Text
    start: int = Field(alias="from")  # what it began with, in seconds
    at: int  # and when that was
    by: Text | None = None  # a selector for the element that says so
    says: Text | None = None  # and what that says by itself, as it's found
    marked: bool = False  # the user said that it's one
    id: Text | None = None  # (older recordings': of the element that has the line's number alone)

    @property
    def element(self) -> str | None:
        return self.by or (f"#{self.id}" if self.id and self.line.isdigit() else None)


class Marked(_Event):
    """The user said that a part of the page is its captcha."""

    k: Literal["mark"]
    doc: Text
    n: int
    up: Annotated[list[Around], Field(min_length=1)]  # it, and what it's in
    nodes: dict[int, Node] = {}


class Captcha(_Event):
    """A captcha that's known by its frame has come, is answered, or is gone (no ``kind``)."""

    k: Literal["captcha"]
    doc: Text
    kind: Text | None = None
    answered: bool = False


class Name(_Said):
    text: Text
    by: Text


class Names(_Event):
    """What there is that may be a file's name."""

    k: Literal["names"]
    doc: Text
    all: list[Name]


class Tab(_Event):
    """A page of the host's own opened in a new tab."""

    k: Literal["tab"]
    id: int
    opener: int = Field(alias="from")


class Ad(_Event):
    """Another site's page would have: closed."""

    k: Literal["ad"]
    url: Url


class Asked(_Event):
    """A request, from the page it came from (one that's sent on elsewhere is told again)."""

    k: Literal["ask"]
    id: Text
    tab: int
    type: Text
    method: Text
    url: Url
    origin: Url | None = Field(default=None, alias="from")
    form: dict[Text, list[str]] | None = None
    raw: str | None = None


class Sent(_Event):
    k: Literal["sent"]
    id: Text
    headers: Headers


class Answered(_Event):
    k: Literal["answer"]
    id: Text
    status: int
    headers: Headers


class Body(_Event):
    k: Literal["body"]
    id: Text
    body: Base64Bytes


class Over(_Event):
    k: Literal["done", "failed"]
    id: Text
    error: Text | None = None


Event = Annotated[
    Page | Look | Pressed | After | Typed | Lines | Count | Marked | Captcha | Names | Tab | Ad
    | Asked | Sent | Answered | Body | Over,
    Field(discriminator="k"),
]  # fmt: skip
_EVENT: TypeAdapter[Event] = TypeAdapter(Event)


@dataclass
class Request:
    """A request, with what came of it."""

    asked: Asked
    sent: Headers = field(default_factory=list)
    answered: Answered | None = None
    body: bytes | None = None
    over: Over | None = None


class Recording:
    """A run of a link's."""

    def __init__(self, link: str) -> None:
        self.link = link
        self.events: list[Event] = []  # what the pages told
        self.requests: list[Request] = []
        self.mine = 0  # where in ``events`` what the user did begins (before it: its plugin)
        self.typed: list[str] = [
            ""
        ]  # what the user typed, a field's at a time (never kept as such)
        self._last: dict[str, Request] = {}  # by their ids
        self._words, self._bodies = WORDS, BODIES

    def add(self, said: Any) -> Event | None:
        """Take what the container tells; None if it isn't taken."""
        try:
            event = _EVENT.validate_python(said)
        except ValidationError:
            return None
        if isinstance(event, Body):
            self._bodies -= len(event.body)
            if self._bodies >= 0 and (request := self._last.get(event.id)):
                request.body = event.body
            return event
        self._words -= len(json.dumps(said))
        if self._words < 0:
            return None
        if isinstance(event, Asked):
            self._last[event.id] = request = Request(event)
            self.requests.append(request)
        elif isinstance(event, Sent | Answered | Over):
            if request := self._last.get(event.id):
                if isinstance(event, Sent):
                    request.sent = event.headers
                elif isinstance(event, Answered):
                    request.answered = event
                else:
                    request.over = event
        else:
            self.events.append(event)
        return event

    def handed(self, html: str) -> None:
        """It's the user's from now on. ``html``: the source of the page that it's at, if its
        plugin got it there (answers have no bodies before)."""
        self.mine = len(self.events)
        pages = [request for request in self.requests if request.asked.type == "main_frame"]
        if html and pages:
            pages[-1].body = html.encode("utf-8", "replace")

    def hand(self, did: Iterable[tuple[Any, ...]]) -> None:
        """What the user's hand did, as it's sent to the browser (``queue.solving.Hands``)."""
        for kind, *what in did:
            if kind == "text":
                first, *more = what[0].split("\n")
                self.typed[-1] += first
                self.typed += more
            elif kind == "key" and what[1]:  # (with Ctrl: all of it is chosen, say, not typed)
                self.typed.append("")
            elif kind == "key" and what[0] == "Backspace":
                self.typed[-1] = self.typed[-1][:-1]
            elif kind == "key" and len(what[0]) == 1:
                self.typed[-1] += what[0]
            elif kind == "key" or (kind == "mouse" and what[2]):  # (another field, maybe)
                self.typed.append("")

    # --- kept -----------------------------------------------------------------------------------

    def kept(self) -> dict[str, Any]:
        """All of it that's learned from, or tried on: no headers, bodies or forms; and which of
        what's there the user had ``typed`` (their name, which a page greets them by, say)."""
        asked = [one.asked for one in self.requests if one.asked.type in DOCUMENTS]
        seen = [
            event.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"form", "raw"})
            for event in (*self.events, *asked)
        ]
        # (a "/": an address, in the browser's bar)
        typed = [text for text in self.typed if len(text) >= SHORT and "/" not in text]
        there = [text for text in typed if any(text.lower() in one.lower() for one in texts(seen))]
        return {"link": self.link, "mine": self.mine, "seen": seen, "typed": there}

    @classmethod
    def again(cls, kept: dict[str, Any]) -> Recording:
        """One that was kept."""
        one = cls(kept["link"])
        for said in kept["seen"]:
            one.add(said)
        one.mine, one.typed = kept["mine"], kept.get("typed", [])
        return one

    # --- as a HAR -------------------------------------------------------------------------------

    def har(self, made_by: str, firefox: str, address: str | None) -> dict[str, Any]:
        """All of it, as other tools read it. Without the cookies' values, the exit's ``address``
        and what the user typed."""
        blank = _Blanks([*self.typed, *([address] if address else [])], self._fields())
        entries = [_entry(request, blank) for request in self.requests]
        first = entries[0]["startedDateTime"] if entries else _when(0)
        events = [
            event.model_dump(mode="json", by_alias=True, exclude_none=True) for event in self.events
        ]
        page = {"id": "page_1", "title": self.link, "startedDateTime": first, "pageTimings": {}}
        return {
            "log": {
                "version": "1.2",
                "creator": {"name": "dl-ui", "version": made_by},
                "browser": {"name": "Firefox", "version": firefox},
                "pages": [page],
                "entries": entries,
                "_events": each(events, blank.text),
            }
        }

    def _fields(self) -> set[str]:
        """The names of the fields that the user typed in."""
        return {event.name for event in self.events if isinstance(event, Typed) and event.name}


class _Blanks:
    """What isn't kept, taken out: each of the ``secrets`` wherever it is, as it's written in an
    address and in JSON too; and all that's in the ``fields`` that the user typed in."""

    def __init__(self, secrets: Iterable[str], fields: set[str]) -> None:
        long = [secret for secret in secrets if len(secret) >= SHORT]
        written = {form for secret in long for form in (secret, quote(secret), quote_plus(secret))}
        written |= {json.dumps(s, ensure_ascii=a)[1:-1] for s in long for a in (True, False)}
        self.secrets = sorted(written, key=len, reverse=True)
        self.fields = fields
        forms = {form for name in fields for form in (name, quote(name), quote_plus(name))}
        names = "|".join(map(re.escape, forms))
        # What an address, or what was sent, has of those fields
        self._sent = re.compile(rf"((?:^|[?&])(?:{names})=)[^&#\s\"'<>]+") if names else None

    def text(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, BLANK)
        return self._sent.sub(rf"\g<1>{BLANK}", text) if self._sent else text

    def raw(self, text: str) -> str:
        """What a request sent, other than a form: JSON has the fields by their names too."""
        with contextlib.suppress(ValueError, RecursionError):
            sent = json.loads(text)
            if (without := self._without(sent)) != sent:
                text = json.dumps(without, ensure_ascii=False)
        return self.text(text)

    def _without(self, sent: Any) -> Any:
        if isinstance(sent, dict):
            fields = self.fields
            return {k: BLANK if k in fields else self._without(v) for k, v in sent.items()}
        return [self._without(one) for one in sent] if isinstance(sent, list) else sent

    def bytes(self, data: bytes) -> bytes:
        for secret in self.secrets:
            data = data.replace(secret.encode(), BLANK.encode())
        return data

    def value(self, name: str, value: str) -> str:
        return BLANK if name in self.fields else self.text(value)

    def headers(self, headers: Headers) -> list[dict[str, str]]:
        return [{"name": name, "value": self._header(name.lower(), text)} for name, text in headers]

    def _header(self, name: str, value: str) -> str:
        if name == "cookie":
            return "; ".join(f"{one.split('=', 1)[0]}={BLANK}" for one in value.split("; "))
        if name == "set-cookie":  # (several, a line each)
            return "\n".join(
                f"{line.split('=', 1)[0]}={BLANK}{''.join(line.partition(';')[1:])}"
                for line in value.split("\n")
            )
        return BLANK if SECRET.search(name) else self.text(value)


def _when(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, UTC).isoformat(timespec="milliseconds")


def _entry(request: Request, blank: _Blanks) -> dict[str, Any]:
    """A request, as a HAR has it."""
    asked, answered = request.asked, request.answered
    headers = {name.lower(): text for name, text in answered.headers} if answered else {}
    type_ = headers.get("content-type", "")
    came = answered.t if answered else request.over.t if request.over else asked.t
    ended = max(came, request.over.t) if request.over else came
    said: dict[str, Any] = {
        "method": asked.method,
        "url": blank.text(asked.url),
        "httpVersion": "HTTP/1.1",
        "cookies": [],
        "headers": blank.headers(request.sent),
        "queryString": [
            {"name": name, "value": blank.value(name, value)}
            for name, value in parse_qsl(urlsplit(asked.url).query, keep_blank_values=True)
        ],
        "headersSize": -1,
        "bodySize": -1,
    }
    if asked.form is not None:
        fields = [(name, blank.value(name, v)) for name, vs in asked.form.items() for v in vs]
        mime = "application/x-www-form-urlencoded"
        params = [{"name": name, "value": value} for name, value in fields]
        said["postData"] = {"mimeType": mime, "params": params, "text": urlencode(fields)}
    elif asked.raw is not None:
        sent = {name.lower(): text for name, text in request.sent}
        mime = sent.get("content-type", "")
        said["postData"] = {"mimeType": mime, "text": blank.raw(asked.raw)}
    content: dict[str, Any] = {"size": len(request.body or b""), "mimeType": type_}
    if request.body is not None:
        content |= _content(request.body, type_, blank)
    return {
        "pageref": "page_1",
        "startedDateTime": _when(asked.t),
        "time": ended - asked.t,
        "request": said,
        "response": {
            "status": answered.status if answered else 0,
            "statusText": "",
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": blank.headers(answered.headers) if answered else [],
            "content": content,
            "redirectURL": blank.text(headers.get("location", "")),
            "headersSize": -1,
            "bodySize": -1,
            **({"_error": request.over.error} if request.over and request.over.error else {}),
        },
        "cache": {},
        "timings": {"send": 0, "wait": came - asked.t, "receive": ended - came},
        "_type": asked.type,
        "_from": blank.text(asked.origin or ""),
    }


def _content(body: bytes, type_: str, blank: _Blanks) -> dict[str, str]:
    """An answer's body: as text, if it's text."""
    if not type_.startswith("image/") or type_.startswith("image/svg"):
        body = blank.bytes(body)
        with contextlib.suppress(UnicodeDecodeError):  # (it may be in another encoding)
            return {"text": body.decode()}
    return {"text": base64.b64encode(body).decode(), "encoding": "base64"}
