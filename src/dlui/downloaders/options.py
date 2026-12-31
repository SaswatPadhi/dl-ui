"""Declarative per-tool options.

A downloader lists its options as ``OptionSpec`` objects. The same specs drive
the page's controls (a link's sheet, a download's; via ``GET /api/tools``) and
server-side validation, so adding an option never needs frontend changes.

A download has those set for it alone (its own); the rest are as its tool's config files say, as
its tool starts (``Options``).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from dlui.errors import UserError
from dlui.proxies import MASK

_BOOLS = {"true": True, "1": True, "yes": True, "on": True}
_BOOLS |= {"false": False, "0": False, "no": False, "off": False, "": False}


class OptionError(UserError):
    """Submitted options don't match a tool's specs."""


@dataclass(frozen=True)
class OptionSpec:
    key: str
    label: str
    type: Literal["bool", "select", "text"]
    default: Any = None  # as its tool has it, by itself; None: nothing the option can be
    choices: tuple[tuple[str, str], ...] = ()  # (value, label)
    help: str = ""
    advanced: bool = False  # after the essential ones in the UI
    placeholder: str = ""
    pattern: str | None = None  # regex for non-empty text values
    max_length: int = 200
    # Shown (and applied) only while other options have these values,
    # e.g. {"quality": ("audio",)}.
    show_if: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    # Shown on a line of its own with the others of its group, after the group's name: toggles
    # one after another ("Embed: Subtitles, Metadata, Thumbnail")
    group: str = ""
    # A password: typed unseen (and never filled in by the browser); its tool takes it in a
    # file of its own, never on its command line (any process can read that) nor in its log
    secret: bool = False
    # Of links of these schemes alone (FTP's TLS): shown only for those
    schemes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        choices = [{"value": value, "label": label} for value, label in self.choices]
        return {**asdict(self), "choices": choices}


class Options(dict[str, Any]):
    """A download's options, all of them: its ``own``, over what its tool's config files say,
    over the tool's defaults. Its tool reads the config files itself: its command line has only
    what's the download's own (``own``)."""

    def __init__(self, own: Mapping[str, Any], rest: Mapping[str, Any]) -> None:
        super().__init__({**rest, **own})
        self.own = frozenset(own)

    def set_for_it(self) -> dict[str, Any]:
        """Its own alone, as they're saved."""
        return {key: value for key, value in self.items() if key in self.own}


def own(options: Mapping[str, Any]) -> Collection[str]:
    """The names of those of ``options`` that are the download's own."""
    return options.own if isinstance(options, Options) else options.keys()


def _coerce(spec: OptionSpec, value: Any) -> Any:
    if spec.type == "bool":
        if isinstance(value, bool):
            return value
        if (flag := _BOOLS.get(str(value).strip().lower())) is None:
            raise OptionError("expected true or false")
        return flag
    text = "" if value is None else str(value).strip()
    if spec.type == "select":
        allowed = [choice for choice, _ in spec.choices]
        if text not in allowed:
            raise OptionError(f"must be one of {', '.join(allowed)}")
    elif len(text) > spec.max_length:
        raise OptionError(f"too long (max {spec.max_length} characters)")
    elif any(ord(c) < 32 for c in text):
        raise OptionError("control characters are not allowed")
    elif text and spec.pattern and not re.fullmatch(spec.pattern, text):
        raise OptionError(f"invalid value {text!r}")
    return text


def masked(specs: tuple[OptionSpec, ...], values: dict[str, Any]) -> dict[str, Any]:
    """``values`` as dl-ui shows them: each secret that's set (a password) as its mask."""
    secret = {spec.key for spec in specs if spec.secret}
    return {key: MASK if key in secret and value else value for key, value in values.items()}


def unmasked(
    specs: tuple[OptionSpec, ...], values: dict[str, Any], kept: dict[str, Any]
) -> dict[str, Any]:
    """``values`` as shown (``masked``), given back: each secret's mask the one it stands for
    (``kept``'s)."""
    secret = {spec.key for spec in specs if spec.secret}
    return {k: kept.get(k, "") if k in secret and v == MASK else v for k, v in values.items()}


def validate_options(
    specs: tuple[OptionSpec, ...], raw: dict[str, Any] | None, owner: str = ""
) -> dict[str, Any]:
    """The options given, type-checked.

    Error messages name the option, after ``owner`` (the tool's name) if given.
    """
    prefix = f"{owner}: " if owner else ""
    raw = raw or {}
    if unknown := sorted(set(raw) - {spec.key for spec in specs}):
        raise OptionError(f"{prefix}unknown option(s): {', '.join(unknown)}")
    values = {}
    for spec in (spec for spec in specs if spec.key in raw):
        try:
            values[spec.key] = _coerce(spec, raw[spec.key])
        except OptionError as exc:
            raise OptionError(f"{prefix}{spec.label}: {exc}") from None
    return values
