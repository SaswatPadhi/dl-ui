"""What happened in a run that the user went through by hand, as the browser's container tells it
(docs/BROWSER.md, ``seen``): each request with its answer, and what each page had to be pressed and
what was done on it. A recipe is learned from it (``filehosts.learning``), and it's kept as a HAR.

It's a web page's word, more or less: what isn't as it should be is left out, and what's kept is
limited (``WORDS``, ``BODIES``).
"""

from __future__ import annotations

import base64
import contextlib
import json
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

WORDS = 10 << 20  # bytes of what's told, without the answers' bodies
BODIES = 30 << 20  # bytes of those
BLANK = "***"  # in place of what isn't kept
SHORT = 4  # characters: something shorter that the user typed isn't looked for everywhere
SECRET = ("cookie", "set-cookie", "authorization", "proxy-authorization")  # headers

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
    """How a recipe's step finds what it presses."""

    press: Text
    says: Text | None = None


class Element(_Said):
    """Something that can be pressed."""

    tag: Text
    says: Text = ""  # its words
    type: Text | None = None
    names: list[Text] = []  # CSS selectors it answers to, the most telling first
    leads: Url | None = None  # where its link goes ("": a script's)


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


class Look(_Event):
    """What there is to be pressed: ``on``, by numbers; and those that are new, or say something
    else now."""

    k: Literal["look"]
    doc: Text
    on: Annotated[list[int], Field(max_length=400)]
    fresh: dict[int, Element]


class Pressed(_Event):
    """The user pressed something."""

    k: Literal["press"]
    doc: Text
    n: int
    el: Element
    button: bool  # it's a link or a button; else some other part of the page
    picture: bool  # it's a picture
    by: list[Finder]  # those that find it, and no other, the most telling first
    known: Text | None = None  # the step of the recipe that would
    up: list[Around]  # it, and what it's in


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


class Count(_Event):
    """A line of the page counts down."""

    k: Literal["count"]
    doc: Text
    line: Text
    start: int = Field(alias="from")  # what it began with, in seconds
    at: int  # and when that was
    id: Text | None = None  # of the element that has the number alone


class Captcha(_Event):
    """A captcha that's known by its frame has come, is answered, or is gone (no ``kind``)."""

    k: Literal["captcha"]
    doc: Text
    kind: Text | None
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
    Page | Look | Pressed | After | Typed | Count | Captcha | Names | Tab | Ad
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
    """A run of a link's, from when it was the user's. ``html``: the source of the page it was at,
    if its recipe got it there."""

    def __init__(self, link: str, page: dict[str, Any] | None = None, html: str = "") -> None:
        self.link, self.page, self.html = link, page or {}, html
        self.events: list[Event] = []  # what the pages told
        self.requests: list[Request] = []
        self.typed: list[str] = [""]  # what the user typed, a field's at a time: none of it is kept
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

    def hand(self, did: Iterable[tuple[Any, ...]]) -> None:
        """What the user's hand did, as it's sent to the browser (``queue.solving.played``)."""
        for kind, *what in did:
            if kind == "text":
                first, *more = what[0].split("\n")
                self.typed[-1] += first
                self.typed += more
            elif kind == "key" and what[0] == "Backspace":
                self.typed[-1] = self.typed[-1][:-1]
            elif kind == "key" and len(what[0]) == 1:
                self.typed[-1] += what[0]
            elif kind == "key" or (kind == "mouse" and what[2]):  # (another field, maybe)
                self.typed.append("")

    # --- as a HAR -------------------------------------------------------------------------------

    def har(self, made_by: str, firefox: str, address: str | None) -> dict[str, Any]:
        """All of it, as other tools read it. Without the cookies' values, the exit's ``address``
        and what the user typed."""
        blank = _Blanks([*self.typed, *([address] if address else [])], self._fields())
        entries = [_entry(request, blank) for request in self.requests]
        if self.html:
            entries.insert(0, self._stuck_page(blank))
        first = entries[0]["startedDateTime"] if entries else _when(0)
        events = [event.model_dump(by_alias=True, exclude_none=True) for event in self.events]
        page = {"id": "page_1", "title": self.link, "startedDateTime": first, "pageTimings": {}}
        return {
            "log": {
                "version": "1.2",
                "creator": {"name": "dl-ui", "version": made_by},
                "browser": {"name": "Firefox", "version": firefox},
                "pages": [page],
                "entries": entries,
                "_events": json.loads(blank.text(json.dumps(events))),
            }
        }

    def _fields(self) -> set[str]:
        """The names of the fields that the user typed in."""
        return {event.name for event in self.events if isinstance(event, Typed) and event.name}

    def _stuck_page(self, blank: _Blanks) -> dict[str, Any]:
        """The page that it was at, which was asked for before the recording began."""
        t = self.events[0].t if self.events else 0
        url = str(self.page.get("address") or self.link)
        asked = Asked.model_validate(
            {"k": "ask", "t": t, "id": "", "tab": 0, "type": "main_frame", "method": "GET"}
            | {"url": url[:20_000]}
        )
        headers = [("Content-Type", "text/html; charset=utf-8")]
        status = self.page.get("status")
        answered = Answered(
            k="answer", t=t, id="", status=status if type(status) is int else 200, headers=headers
        )
        body = self.html.encode("utf-8", "replace")
        return _entry(Request(asked, answered=answered, body=body), blank)


class _Blanks:
    """What isn't kept, taken out: each of the ``secrets`` wherever it is, as it's written in an
    address too; and all that's in the ``fields`` that the user typed in."""

    def __init__(self, secrets: Iterable[str], fields: set[str]) -> None:
        long = {secret for secret in secrets if len(secret) >= SHORT}
        written = {form for secret in long for form in (secret, quote(secret), quote_plus(secret))}
        self.secrets = sorted(written, key=len, reverse=True)
        self.fields = fields

    def text(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, BLANK)
        return text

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
        return BLANK if name in SECRET else self.text(value)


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
        said["postData"] = {"mimeType": mime, "text": blank.text(asked.raw)}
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
