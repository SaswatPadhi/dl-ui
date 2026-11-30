"""Declarative per-tool options.

A downloader lists its options as ``OptionSpec`` objects. The same specs drive
the web form (via ``GET /api/tools``) and server-side validation, so adding an
option never needs frontend changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

OptionType = Literal["bool", "select", "text", "int"]


class OptionError(ValueError):
    """Raised when submitted options don't match a tool's specs."""


@dataclass(frozen=True)
class OptionSpec:
    key: str
    label: str
    type: OptionType
    default: Any = None
    choices: tuple[tuple[str, str], ...] = ()  # (value, label)
    help: str = ""
    # Advanced options sit behind one "More" tap in the UI.
    advanced: bool = False
    placeholder: str = ""
    pattern: str | None = None  # regex for non-empty text values
    max_length: int = 200
    min: int | None = None
    max: int | None = None
    # Only show (and apply) this option when other options have these values,
    # e.g. {"quality": ("audio",)}.
    show_if: dict[str, tuple[Any, ...]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "default": self.default,
            "choices": [{"value": v, "label": label} for v, label in self.choices],
            "help": self.help,
            "advanced": self.advanced,
            "placeholder": self.placeholder,
            "pattern": self.pattern,
            "max_length": self.max_length,
            "min": self.min,
            "max": self.max,
            "show_if": {k: list(v) for k, v in self.show_if.items()},
        }


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def _coerce(spec: OptionSpec, value: Any) -> Any:
    if spec.type == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, str)) and str(value).strip().lower() in _TRUE | _FALSE:
            return str(value).strip().lower() in _TRUE
        raise OptionError(f"{spec.label}: expected true or false")

    if spec.type == "select":
        value = "" if value is None else str(value)
        allowed = [v for v, _ in spec.choices]
        if value not in allowed:
            raise OptionError(f"{spec.label}: must be one of {', '.join(allowed)}")
        return value

    if spec.type == "int":
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise OptionError(f"{spec.label}: expected a whole number") from None
        if spec.min is not None and number < spec.min:
            raise OptionError(f"{spec.label}: must be at least {spec.min}")
        if spec.max is not None and number > spec.max:
            raise OptionError(f"{spec.label}: must be at most {spec.max}")
        return number

    # text
    text = "" if value is None else str(value).strip()
    if len(text) > spec.max_length:
        raise OptionError(f"{spec.label}: too long (max {spec.max_length} characters)")
    if any(ord(c) < 32 for c in text):
        raise OptionError(f"{spec.label}: control characters are not allowed")
    if text and spec.pattern and not re.fullmatch(spec.pattern, text):
        raise OptionError(f"{spec.label}: invalid value {text!r}")
    return text


def validate_options(specs: tuple[OptionSpec, ...], raw: dict[str, Any] | None) -> dict[str, Any]:
    """Return a complete, type-checked option dict (defaults filled in)."""
    raw = dict(raw or {})
    known = {s.key for s in specs}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise OptionError(f"unknown option(s): {', '.join(unknown)}")
    return {s.key: _coerce(s, raw.get(s.key, s.default)) for s in specs}
