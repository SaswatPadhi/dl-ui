"""Proxy profiles: parsing, masking and testing.

A profile is a name plus a proxy URL such as ``socks5h://host.docker.internal:1080``.
``None`` stands for the built-in *Direct* profile (no proxy). Each downloader
maps a profile to its own proxy flag (see ``build_command`` in the plugins).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

DIRECT_ID = "direct"
SCHEMES = ("socks5h", "socks5", "http", "https")
SOCKS_SCHEMES = ("socks5h", "socks5")
MASK = "••••"

# Environment variables that would silently route a tool through a proxy.
PROXY_ENV_VARS = frozenset(
    {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy", "socks_proxy"}
)


class ProxyError(ValueError):
    """Raised for an invalid proxy URL or profile."""


def normalize_proxy_url(url: str) -> str:
    """Validate a proxy URL and return it in a canonical form.

    The port is required: tools disagree on default proxy ports (curl assumes
    1080 even for HTTP proxies), so an explicit port avoids surprises.
    """
    url = (url or "").strip()
    if not url:
        raise ProxyError("Enter a proxy URL, e.g. socks5h://host.docker.internal:1080")
    if "://" not in url:
        raise ProxyError("Include the scheme, e.g. socks5h://host:1080")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in SCHEMES:
        raise ProxyError(f"Unsupported scheme {scheme!r}; use one of: {', '.join(SCHEMES)}")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProxyError("A proxy URL can't have a path, query or fragment")
    host = parts.hostname
    if not host:
        raise ProxyError("The proxy URL needs a host")
    try:
        port = parts.port
    except ValueError:
        raise ProxyError("Invalid port") from None
    if port is None:
        raise ProxyError("Add a port, e.g. socks5h://host.docker.internal:1080")

    try:
        is_v6 = ipaddress.ip_address(host).version == 6
    except ValueError:
        is_v6 = False
        if not re.fullmatch(r"[A-Za-z0-9.\-_]+", host):
            raise ProxyError(f"Invalid host {host!r}") from None
    host_part = f"[{host}]" if is_v6 else host.lower()

    auth = ""
    if parts.username is not None:
        user = quote(unquote(parts.username), safe="")
        pwd = quote(unquote(parts.password or ""), safe="")
        auth = f"{user}:{pwd}@" if parts.password is not None else f"{user}@"
    return f"{scheme}://{auth}{host_part}:{port}"


def mask_url(url: str) -> str:
    """Hide the password part of a proxy URL."""
    return re.sub(r"^([a-z0-9+.\-]+://[^:@/]*:)[^@/]*@", rf"\1{MASK}@", url, flags=re.I)


_CRED_RE = re.compile(r"\b([a-z][a-z0-9+.\-]*://[^\s:@/'\"]+:)[^\s@/'\"]+@", re.I)


def redact(text: str) -> str:
    """Hide credentials in any ``scheme://user:pass@`` URL inside ``text``."""
    return _CRED_RE.sub(rf"\1{MASK}@", text)


def merge_masked(new_url: str, old_url: str) -> str:
    """Keep the stored password when the client sends back the masked URL."""
    if MASK not in new_url:
        return new_url
    old = urlsplit(old_url)
    return new_url.replace(MASK, quote(unquote(old.password or ""), safe=""), 1)


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:40] or "proxy"


@dataclass(frozen=True)
class ProxyProfile:
    id: str
    name: str
    url: str

    @property
    def scheme(self) -> str:
        return self.url.split("://", 1)[0]

    @property
    def is_socks(self) -> bool:
        return self.scheme in SOCKS_SCHEMES

    def public(self) -> dict[str, Any]:
        parts = urlsplit(self.url)
        return {
            "id": self.id,
            "name": self.name,
            "url": mask_url(self.url),
            "scheme": self.scheme,
            "host": parts.hostname,
            "port": parts.port,
            "has_auth": parts.username is not None,
        }


def direct_profile_public() -> dict[str, Any]:
    return {
        "id": DIRECT_ID,
        "name": "Direct",
        "url": None,
        "scheme": None,
        "host": None,
        "port": None,
        "has_auth": False,
    }


def scrubbed_env(base: dict[str, str]) -> dict[str, str]:
    """Copy of ``base`` without proxy variables, so profiles are authoritative."""
    env = {k: v for k, v in base.items() if k.lower() not in PROXY_ENV_VARS}
    env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", LANG="C.UTF-8", LC_ALL="C.UTF-8")
    return env


async def check_proxy(proxy_url: str | None, test_url: str, env: dict[str, str], timeout: int = 20):
    """Fetch ``test_url`` through the proxy (or directly) with curl.

    Returns ``{"ok", "ip", "http_code", "seconds", "error"}``. With the default
    test URL (api.ipify.org) the body is the exit IP address.
    """
    argv = ["curl", "-q", "-sS", "--max-time", str(timeout), "--proto", "=http,https"]
    argv += ["--noproxy", "*"] if proxy_url is None else ["--proxy", proxy_url]
    argv += ["--write-out", "\n[dlui-result] %{json}", "--", test_url]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=scrubbed_env(env),
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout + 5)
    except (OSError, TimeoutError) as exc:
        return {"ok": False, "ip": None, "http_code": None, "seconds": None, "error": str(exc)}

    text = out.decode("utf-8", "replace")
    body, _, meta = text.rpartition("\n[dlui-result] ")
    try:
        info = json.loads(meta)
    except ValueError:
        info = {}
    code = info.get("http_code") or 0
    ok = proc.returncode == 0 and 200 <= code < 400
    error = None
    if not ok:
        error = redact(err.decode("utf-8", "replace").strip() or f"HTTP {code}")
    ip = None
    if ok:
        try:
            ip = str(ipaddress.ip_address(body.strip()))
        except ValueError:
            ip = None  # the test URL didn't return a bare IP address
    return {
        "ok": ok,
        "ip": ip,
        "http_code": code or None,
        "seconds": round(info.get("time_total", 0.0), 3) if info else None,
        "error": error,
    }
