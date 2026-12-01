"""Browsers that downloads can present themselves as: the three most used on Windows,
Linux and Android. Their versions date the strings, so update them now and then
(Chrome 157 and Firefox 161 were current in November 2026)."""

from __future__ import annotations

_CHROME = "157.0.0.0"  # Chrome and Edge send the major version alone
_FIREFOX = "161.0"
_WINDOWS = "Windows NT 10.0; Win64; x64"
_LINUX = "X11; Linux x86_64"
_ANDROID = "Linux; Android 10; K"  # what Chrome-based browsers send on any Android
_WEBKIT = "AppleWebKit/537.36 (KHTML, like Gecko)"

AGENTS: dict[str, tuple[str, str]] = {  # id: (name, User-Agent)
    "chrome-windows": (
        "Chrome on Windows",
        f"Mozilla/5.0 ({_WINDOWS}) {_WEBKIT} Chrome/{_CHROME} Safari/537.36",
    ),
    "edge-windows": (
        "Edge on Windows",
        f"Mozilla/5.0 ({_WINDOWS}) {_WEBKIT} Chrome/{_CHROME} Safari/537.36 Edg/{_CHROME}",
    ),
    "firefox-windows": (
        "Firefox on Windows",
        f"Mozilla/5.0 ({_WINDOWS}; rv:{_FIREFOX}) Gecko/20100101 Firefox/{_FIREFOX}",
    ),
    "chrome-linux": (
        "Chrome on Linux",
        f"Mozilla/5.0 ({_LINUX}) {_WEBKIT} Chrome/{_CHROME} Safari/537.36",
    ),
    "firefox-linux": (
        "Firefox on Linux",
        f"Mozilla/5.0 ({_LINUX}; rv:{_FIREFOX}) Gecko/20100101 Firefox/{_FIREFOX}",
    ),
    "edge-linux": (
        "Edge on Linux",
        f"Mozilla/5.0 ({_LINUX}) {_WEBKIT} Chrome/{_CHROME} Safari/537.36 Edg/{_CHROME}",
    ),
    "chrome-android": (
        "Chrome on Android",
        f"Mozilla/5.0 ({_ANDROID}) {_WEBKIT} Chrome/{_CHROME} Mobile Safari/537.36",
    ),
    "samsung-android": (
        "Samsung Browser on Android",
        f"Mozilla/5.0 ({_ANDROID}) {_WEBKIT} SamsungBrowser/30.0 Chrome/143.0.0.0"
        " Mobile Safari/537.36",
    ),
    "firefox-android": (
        "Firefox on Android",
        f"Mozilla/5.0 (Android 16; Mobile; rv:{_FIREFOX}) Gecko/{_FIREFOX} Firefox/{_FIREFOX}",
    ),
}


def user_agent(agent: str | None) -> str | None:
    """The User-Agent of a browser in AGENTS; None for the tools' own."""
    return AGENTS[agent][1] if agent in AGENTS else None
