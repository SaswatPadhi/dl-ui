"""Proxy profiles: URL validation, masking and testing.

A profile is a name and a proxy URL such as ``socks5h://host.docker.internal:1080``,
plus a color and an icon for the UI. ``None`` stands for the built-in *Direct*
profile (no proxy). Each downloader maps a profile to its own proxy option
(see ``build_command`` in the plugins).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from dlui.errors import UserError

DIRECT_ID = "direct"
SCHEMES = ("socks5h", "socks5", "http", "https")
MASK = "••••"
# Badge colors (defined in app.css) and Bootstrap Icons that a profile can use.
COLORS = ("blue", "violet", "fuchsia", "pink", "orange", "green", "teal", "slate")
ICONS = (
    "shield-lock",
    "house-door",
    "building",
    "cloud",
    "router",
    "incognito",
    "geo-alt",
    "airplane",
)
DIRECT = {"id": DIRECT_ID, "name": "Direct", "url": None, "color": "gray", "icon": "globe2"}
# Looked up through a proxy for its exit IP and location (no API key needed).
GEO_URL = "https://get.geojs.io/v1/ip/geo.json"

# Environment variables that would silently route a tool through a proxy.
PROXY_ENV_VARS = frozenset(
    {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy", "socks_proxy"}
)
_CREDENTIALS = re.compile(r"\b([a-z][a-z0-9+.\-]*://[^\s:@/'\"]*:)[^\s@/'\"]+@", re.I)


class ProxyError(UserError):
    """An invalid proxy URL."""


def normalize_proxy_url(url: str) -> str:
    """Validate a proxy URL and return it in a canonical form.

    The port is required: tools disagree on default proxy ports (curl assumes
    1080 even for HTTP proxies), so an explicit port avoids surprises.
    """
    url = url.strip()
    if "://" not in url:
        raise ProxyError("Enter a proxy URL with a scheme, e.g. socks5h://host:1080")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in SCHEMES:
        raise ProxyError(f"Unsupported scheme {scheme!r}; use one of: {', '.join(SCHEMES)}")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProxyError("A proxy URL can't have a path, query or fragment")
    if not (host := parts.hostname):
        raise ProxyError("The proxy URL needs a host")
    try:
        port = parts.port
    except ValueError:
        raise ProxyError("Invalid port") from None
    if port is None:
        raise ProxyError("Add a port, e.g. socks5h://host.docker.internal:1080")
    try:
        if ipaddress.ip_address(host).version == 6:
            host = f"[{host}]"
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9.\-_]+", host):
            raise ProxyError(f"Invalid host {host!r}") from None
    auth = ""
    if parts.username is not None:
        auth = quote(unquote(parts.username), safe="")
        if parts.password is not None:
            auth += ":" + quote(unquote(parts.password), safe="")
        auth += "@"
    return f"{scheme}://{auth}{host.lower()}:{port}"


def submitted_url(url: str, saved_url: str | None = None) -> str:
    """Validate a proxy URL from the UI, where a masked password stands for the
    password of the saved profile (the UI never sees it)."""
    if MASK in url:
        if saved_url is None:
            raise ProxyError("Enter the full proxy URL, including any password")
        password = quote(unquote(urlsplit(saved_url).password or ""), safe="")
        url = url.replace(MASK, password, 1)
    return normalize_proxy_url(url)


def redact(text: str) -> str:
    """Hide the password of every ``scheme://user:password@`` URL in ``text``."""
    return _CREDENTIALS.sub(rf"\1{MASK}@", text)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "proxy"


@dataclass(frozen=True)
class ProxyProfile:
    id: str
    name: str
    url: str
    color: str = COLORS[0]
    icon: str = ICONS[0]
    speed_limit: int | None = None  # bytes/s that the profile's downloads share

    @property
    def is_socks(self) -> bool:
        return self.url.startswith("socks")

    def public(self) -> dict[str, Any]:
        return {**asdict(self), "url": redact(self.url)}


def scrubbed_env(base: dict[str, str]) -> dict[str, str]:
    """Copy of ``base`` without proxy variables, so profiles are authoritative."""
    env = {k: v for k, v in base.items() if k.lower() not in PROXY_ENV_VARS}
    env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", LANG="C.UTF-8", LC_ALL="C.UTF-8")
    return env


def exit_info(body: str) -> dict[str, Any] | None:
    """Exit IP, place and network from a geo-IP reply (GeoJS, or ipinfo-style
    JSON) or a bare IP address; None if ``body`` has no IP address."""
    try:
        data = json.loads(body)
    except ValueError:
        data = {"ip": body.strip()}
    if not isinstance(data, dict):
        return None
    try:
        ip = str(ipaddress.ip_address(str(data.get("ip")).strip()))
    except ValueError:
        return None
    org = data.get("organization_name") or data.get("org")
    place = filter(None, map(data.get, ("city", "region", "country")))
    return {
        "ip": ip,
        "place": ", ".join(dict.fromkeys(place)),
        "country_code": data.get("country_code"),
        "org": None if org == "Unknown" else org,
    }


async def _fetch(proxy_url: str | None, url: str, env: dict[str, str]) -> dict[str, Any]:
    """GET ``url`` with curl, through the proxy (``None``: directly)."""
    argv = ["curl", "-q", "-sS", "--max-time", "20", "--proto", "=http,https"]
    argv += ["--noproxy", "*"] if proxy_url is None else ["--proxy", proxy_url]
    argv += ["--write-out", "\n%{json}", "--", url]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=scrubbed_env(env),
        )
        out, err = await asyncio.wait_for(proc.communicate(), 25)
    except (OSError, TimeoutError) as exc:
        return {"ok": False, "http_code": None, "seconds": None, "error": str(exc), "body": ""}
    body, _, meta = out.decode("utf-8", "replace").rpartition("\n")
    try:
        info = json.loads(meta)
    except ValueError:
        info = {}
    code = info.get("http_code") or 0
    ok = proc.returncode == 0 and 200 <= code < 400
    error = None if ok else redact(err.decode("utf-8", "replace").strip() or f"HTTP {code}")
    seconds = round(info["time_total"], 3) if "time_total" in info else None
    return {"ok": ok, "http_code": code or None, "seconds": seconds, "error": error, "body": body}


async def check_proxy(proxy_url: str | None, test_url: str, env: dict[str, str]) -> dict[str, Any]:
    """Fetch ``test_url`` through a proxy and report the exit IP and location.

    When ``test_url`` doesn't tell where the exit is (an ordinary web page, or
    only the IP, as api.ipify.org replies), GeoJS is asked, through the same proxy.
    """
    result = await _fetch(proxy_url, test_url, env)
    found = exit_info(result.pop("body"))
    if result["ok"] and not (found and found["place"]) and test_url != GEO_URL:
        lookup = await _fetch(proxy_url, GEO_URL, env)
        found = (exit_info(lookup["body"]) if lookup["ok"] else None) or found
    return {**result, **(found or {"ip": None})}
