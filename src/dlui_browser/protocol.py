"""What dl-ui and this container say to each other, as docs/BROWSER.md has it: JSON, a line each, on
a socket of dl-ui's in the folder they share. What dl-ui sends is checked here, as its half may be
of another version: anything that isn't as it should be ends that run, saying what.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

# This image's own version: a release that changes what's in it raises the second number, once (not
# Firefox's, which has its own). The first is the same as in dl-ui's half of file hosts, or the two
# don't work together (``dlui.filehosts.browser``).
VERSION = "2.0"
MOST = 16 << 20  # bytes of a line, as dl-ui takes them
SHARED = Path("/run/dl-ui-browser")
CONTROL = "control.sock"

# How dl-ui's curl (curl_cffi) says hello as this Firefox does: what it calls it, and the curves it
# has to offer besides (SSL_EC_CURVES). They go with Firefox's version, not with dl-ui's: the
# image's tests compare the two.
CURL = {
    "impersonate": "firefox155",
    "curves": "X25519MLKEM768:X25519:P-256:P-384:P-521",
}

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_LINK = re.compile(r"https?://[!-~]{1,8000}")


class Wrong(ValueError):
    """What dl-ui sent isn't as docs/BROWSER.md says."""


@dataclass(frozen=True)
class Order:
    """A run dl-ui asks for."""

    run: str
    link: str | None  # None: a blank page (``browse``)
    relay: str  # its way out, a socket of dl-ui's
    plugin: dict
    address: str | None = None  # its exit's, IPv4 (None: not known, or IPv6 alone)
    trip: float = 0.1  # seconds there and back
    timezone: str = "UTC"
    hold: bool = False  # stuck, it waits for the user (Take over), till dl-ui ends it
    taken: bool = False  # no plugin: the user's from the start
    browse: bool = False  # nor a link: a profile's browser
    referer: str | None = None  # the page that the link is said to come from; None: it's typed


def order(message: dict, shared: Path = SHARED) -> Order:
    relay = message.get("relay")
    if not isinstance(relay, str) or not _NAME.fullmatch(relay) or relay == CONTROL:
        raise Wrong(f"relay isn't a run's socket: {relay!r}")
    browse = message.get("browse") is True
    link = None if browse else link_of(message)
    exit_ = message.get("exit") or {}
    if not isinstance(exit_, dict):
        raise Wrong("exit must be an object")
    try:
        address = str(ipaddress.IPv4Address(exit_["address"])) if exit_.get("address") else None
    except ValueError:
        address = None  # (IPv6: address servers are asked over IPv4)
    trip = exit_.get("trip")
    trip = number(trip, 5) if isinstance(trip, int | float) else 0.1
    taken = browse or message.get("plugin") is None
    return Order(
        run=name(message),
        link=link,
        relay=str(shared / relay),
        plugin=NONE if taken else plugin(message["plugin"]),
        address=address,
        trip=trip,
        timezone=_zone(exit_.get("timezone")),
        hold=message.get("hold") is True,
        taken=taken,
        browse=browse,
        referer=link_of(message, "referer") if message.get("referer") else None,
    )


def link_of(message: dict, key: str = "link") -> str:
    """The link that a message has (``open``)."""
    link = message.get(key)
    if not isinstance(link, str) or not _LINK.fullmatch(link):
        raise Wrong(f"{key} must be an ASCII http(s) URL")
    return link


def screen(message: dict, shared: Path = SHARED) -> str:
    """Where dl-ui wants a run's screen sent (``watch``): a socket of its, in the shared folder."""
    sent = message.get("screen")
    if not isinstance(sent, str) or not _NAME.fullmatch(sent) or sent == CONTROL:
        raise Wrong(f"screen isn't a socket for it: {sent!r}")
    return str(shared / sent)


# Keys the user may press in a run they've taken over, by their names in a page's
# KeyboardEvent.key, as X names them; a letter, a digit or any other of ASCII's is its own
KEYS = {
    "Enter": "Return",
    "Backspace": "BackSpace",
    "Tab": "Tab",
    "Delete": "Delete",
    "ArrowLeft": "Left",
    "ArrowRight": "Right",
    "ArrowUp": "Up",
    "ArrowDown": "Down",
    "Home": "Home",
    "End": "End",
    "PageUp": "Prior",
    "PageDown": "Next",
    "F5": "F5",
}
# With Ctrl: what edits (all of a field marked, undone, cut, copied and put back), and none that
# closes the browser or opens another (Ctrl+W, Ctrl+Q, Ctrl+N…)
WITH_CTRL = {*"acvxyz", "Backspace", "Delete", "ArrowLeft", "ArrowRight", "Home", "End"}
CLICKS = 20  # of a wheel's, at once


def key(message: dict) -> tuple[str, bool, bool]:
    """A key the user pressed (``key``): its name, as KeyboardEvent.key has it, and whether Ctrl
    and Shift were down. One that isn't known here is refused, and so is one that Ctrl makes
    another (that closes the browser, say)."""
    name, ctrl = message.get("key"), message.get("ctrl") is True
    single = isinstance(name, str) and len(name) == 1 and " " <= name <= "~"
    if not isinstance(name, str) or not (single or name in KEYS):
        raise Wrong(f"unsupported key: {str(name)[:20]!r}")
    if ctrl and name not in WITH_CTRL:  # (a capital is Shift's too: Ctrl+Shift+A opens add-ons)
        raise Wrong(f"unsupported shortcut: Ctrl+{name}")
    return name, ctrl, message.get("shift") is True


def clicks(given: object) -> int:
    """A wheel's turn, in its clicks: down or right, else up or left (as many as ``CLICKS``)."""
    if isinstance(given, bool) or not isinstance(given, int | float) or given != given:
        return 0
    return int(max(-CLICKS, min(CLICKS, given)))


def name(message: dict) -> str:
    """The run a message is about."""
    run = message.get("run")
    if not isinstance(run, str) or not _NAME.fullmatch(run):
        raise Wrong(f"run isn't a run's name: {run!r}")
    return run


def _zone(given: object) -> str:
    """A time zone there is (UTC, else)."""
    try:
        return ZoneInfo(given).key if isinstance(given, str) and given else "UTC"
    except (KeyError, ValueError, OSError):  # (not one, or a path out of the zones' folder)
        return "UTC"


# --- a host's plugin --------------------------------------------------------------------------

DEEDS = ("press", "close", "limit", "gone", "refused")
ENDS = ("limit", "gone", "refused")
PATTERNS = ("on", "says", "wait", "limit", "gone", "refused")  # (the others name elements: CSS)
WORDS = ("wait", "limit", "gone", "refused")  # looked for in one element (``in``), or on the page
MARKS = ("press", "close", "captcha", "count", "limit", "gone", "refused")  # what's outlined on it


# Of a run without one (``taken``): no page is known, and nothing's done on any
NONE = {
    "pages": "(?!)",
    "file": [],
    "title": None,
    "captcha": {"box": None, "within": None, "typing": False},
    "steps": [],
}


def plugin(given: object) -> dict:
    """A host's steps, as the extension takes them (extension/page.js): each field there, and no
    other. Its patterns are JavaScript's, so they're compiled there."""
    if not isinstance(given, dict):
        raise Wrong("plugin must be an object")
    _known(given, "plugin", ("pages", "file", "title", "captcha", "steps"))
    captcha = given.get("captcha")
    if captcha is None:
        captcha = {}
    elif not isinstance(captcha, dict):
        raise Wrong("plugin: captcha must be an object")
    _known(captcha, "captcha", ("box", "within", "typing"))
    typing = captcha.get("typing")
    if typing is not None and not isinstance(typing, bool):
        raise Wrong("captcha: typing must be true or false")
    files = given.get("file")
    steps = given.get("steps")
    if files is None:
        files = []
    if steps is None:
        steps = []
    if not isinstance(files, list) or not isinstance(steps, list) or len(steps) > 100:
        raise Wrong("plugin: file and steps must be lists")
    return {
        "pages": _text(given.get("pages"), "plugin: pages"),
        "file": [_text(pattern, "plugin: file") for pattern in files],
        "title": _text(given["title"], "plugin: title") if given.get("title") is not None else None,
        "captcha": {
            "box": _text(captcha["box"], "captcha: box")
            if captcha.get("box") is not None
            else None,
            "within": _seconds(captcha.get("within"), "captcha: within"),
            "typing": typing is True,
        },
        "steps": [_step(step, f"step {i}") for i, step in enumerate(steps, 1)],
    }


def _step(given: object, where: str) -> dict:
    if not isinstance(given, dict):
        raise Wrong(f"{where} must be an object")
    where = f"{where} ({given['name']})" if isinstance(given.get("name"), str) else where
    _known(given, where, ("name", "on", "says", "wait", "in", "alone", "seconds", *DEEDS))
    deeds = [deed for deed in DEEDS if deed in given]
    if len(deeds) > 1 or not (deeds or "wait" in given):
        raise Wrong(f"{where} must have exactly one action: {', '.join(DEEDS)} or wait")
    ends = [kind for kind in ENDS if kind in given]
    if "in" in given and not any(key in given for key in WORDS):
        raise Wrong(f"{where}: in requires one of {', '.join(WORDS)}")
    if "says" in given and not any(key in given for key in ("press", "close")):
        raise Wrong(f"{where}: says requires press or close")
    if "seconds" in given and "limit" not in given:
        raise Wrong(f"{where}: seconds requires limit")
    if "wait" in given and ends:
        raise Wrong(f"{where}: wait cannot be combined with {', '.join(ends)}")
    if "alone" in given and ends:
        raise Wrong(f"{where}: alone cannot be combined with {', '.join(ends)}")
    if "alone" in given and not isinstance(given["alone"], bool):
        raise Wrong(f"{where}: alone must be true or false")
    texts = [key for key in given if key not in ("seconds", "alone")]
    step = {key: _text(given[key], f"{where}: {key}") for key in texts}
    step.setdefault("name", deeds[0] if deeds else "wait")
    step["alone"] = given.get("alone") is True
    if (seconds := _seconds(given.get("seconds"), f"{where}: seconds")) is not None:
        step["seconds"] = seconds
    return step


def _known(given: dict, where: str, fields: tuple[str, ...]) -> None:
    if more := [str(key) for key in given if key not in fields]:
        raise Wrong(f"{where} has unknown keys: {', '.join(more)}")


def _text(given: object, where: str) -> str:
    if not isinstance(given, str) or not 0 < len(given) <= 4000:
        raise Wrong(f"{where} must be a string")
    return given


def _seconds(given: object, where: str) -> float | None:
    if given is None:
        return None
    if isinstance(given, bool) or not isinstance(given, int | float) or not 0 < given <= 604_800:
        raise Wrong(f"{where} must be a number of seconds")
    return float(given)


# --- what the extension says --------------------------------------------------------------------

# It's a page's word, more or less: a page that broke out of Firefox's own sandbox could say
# anything. So only what's known of it is taken, as small as it should be.


def link(given: object) -> dict:
    """The file's request, as Firefox had it ready."""
    if not isinstance(given, dict) or not _LINK.fullmatch(str(given.get("url"))):
        raise Wrong("the file's link is invalid")
    headers = given.get("headers")
    if not isinstance(headers, list) or not 0 < len(headers) <= 100:
        raise Wrong("the file's request has no headers")
    if not all(map(_header, headers)):
        raise Wrong("the file's request has invalid headers")
    method, body = given.get("method"), given.get("body")
    if method not in ("GET", "POST") or not (body is None or method == "POST"):
        raise Wrong(f"unsupported request method for the file ({method})")
    if method == "POST" and not (isinstance(body, str) and _FORM.fullmatch(body)):
        raise Wrong("unsupported request body for the file (only form fields)")
    asked = {"url": given["url"], "method": method, "headers": headers}
    return {**asked, **({"body": body} if body else {}), "asked": given.get("asked") is True}


_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,200}")  # (RFC 9110's, a header's name)
_VALUE = re.compile(r"[^\x00-\x08\x0a-\x1f\x7f]{0,16000}")
_FORM = re.compile(r"[!-~]{0,100000}")  # (a form's fields, as they're sent: urlencoded)


def _header(given: object) -> bool:
    """Whether it's one: its name, and its value."""
    if not isinstance(given, list) or len(given) != 2:
        return False
    name, value = given
    if not isinstance(name, str) or not isinstance(value, str):
        return False
    return bool(_TOKEN.fullmatch(name) and _VALUE.fullmatch(value))


def box(given: object, screen: tuple[int, int]) -> tuple[int, int, int, int] | None:
    """A part of the display, no more than there is of it (None: nothing of it)."""
    if not isinstance(given, dict):
        return None
    x, y, width, height = (number(given.get(k), 1e5) for k in ("x", "y", "width", "height"))
    x, y = int(x), int(y)
    width, height = min(int(width), screen[0] - x), min(int(height), screen[1] - y)
    return (x, y, width, height) if width > 0 and height > 0 else None


def boxes(given: object, window: tuple[int, int, int, int], most: int = 32) -> list[list[int]]:
    """Where a page's text fields are, as the extension says (on the display: x, y, width and
    height each), on its window as it's sent (``watch``): no more of them than ``most``, nor of
    each than there is of the window."""
    if not isinstance(given, list):
        return []
    left, top, width, height = window
    found = []
    for one in given[:most]:
        if not isinstance(one, list) or len(one) != 4:
            continue
        x, y, w, h = (int(number(side, 1e5)) for side in one)
        x0, y0 = max(x - left, 0), max(y - top, 0)
        x1, y1 = min(x + w - left, width), min(y + h - top, height)
        if x1 > x0 and y1 > y0:
            found.append([x0, y0, x1 - x0, y1 - y0])
    return found


def within(given: list[int], window: tuple[int, int, int, int]) -> list[int] | None:
    """A part of its window (x, y, width and height, on it), no more than there is of the window
    (None: nothing of it)."""
    x, y, width, height = given
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + width, window[2]), min(y + height, window[3])
    return [x0, y0, x1 - x0, y1 - y0] if x1 > x0 and y1 > y0 else None


def element(given: object, window: tuple[int, int, int, int]) -> dict:
    """A part of a page, as the extension says it (record.js): where it is on its window (None: out
    of view), what it says, how long that says to wait, and a CSS selector for it."""
    given = given if isinstance(given, dict) else {}
    return {
        "box": next(iter(boxes([given.get("box")], window)), None),
        "text": words(given.get("text")),
        "seconds": number(given.get("seconds"), 604_800) or None,
        "by": words(given.get("by")),
    }


def marks(given: object, window: tuple[int, int, int, int]) -> list[dict]:
    """What's to be outlined on a page (``MARKS``)."""
    some = [one for one in given[:2] if isinstance(one, dict)] if isinstance(given, list) else []
    some = [one for one in some if one.get("as") in MARKS]
    return [{"as": one["as"], **element(one, window)} for one in some]


def number(given: object, most: float) -> float:
    """One from 0 to ``most`` (0, if it isn't one)."""
    if isinstance(given, bool) or not isinstance(given, int | float) or given != given:
        return 0
    return max(0, min(most, given))


def words(given: object, most: int = 500) -> str | None:
    """A text, no longer than that. (Half an emoji, which a page's script may leave of one, isn't in
    UTF-8: "?".)"""
    if not isinstance(given, str) or not given:
        return None
    return given[:most].encode("utf-8", "replace").decode()
