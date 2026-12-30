"""Proxy profiles: URL validation, masking and testing.

A profile is a name and a proxy URL such as ``socks5h://host.docker.internal:1080``,
plus a color and an icon for the UI. ``None`` stands for the built-in *Direct*
profile (no proxy). Each downloader maps a profile to its own proxy option
(see ``build_command`` in the plugins).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from dlui.errors import UserError
from dlui.jail import sandbox

DIRECT_ID = "direct"
# Choices that spread downloads over the profiles in turn (with Direct, or without it).
ROUND_ROBIN = ("round-robin", "round-robin-proxied")
RESERVED_IDS = frozenset({DIRECT_ID, *ROUND_ROBIN})  # never a profile's id
SCHEMES = ("socks5h", "http", "https")  # never socks5://, which looks up names here
MASK = "••••"
# Colors (defined in app.css) and Bootstrap Icons that a profile can use.
COLORS = ("cyan", "brown", "fuchsia", "pink", "orange", "olive", "teal", "slate")
# Colors renamed in 4.0, by their old names. A migration renames saved profiles' colors (db.py),
# and the API still accepts the old names.
RENAMED = {"blue": "cyan", "violet": "brown", "green": "olive"}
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
# Direct is gray, a color no profile can have: no proxy, your own address.
DIRECT = {"id": DIRECT_ID, "name": "Direct", "url": None, "color": "gray", "icon": "globe2"}
# Looked up through a proxy for its exit IP and location (no API key needed).
GEO_URL = "https://get.geojs.io/v1/ip/geo.json"

# All that the tools get of dl-ui's environment: never dl-ui's own settings (DLUI_PASSWORD),
# nor anything else the container was given.
TOOL_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TZ",
        "TMPDIR",
        "LD_LIBRARY_PATH",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)
TOOL_ENV_PREFIXES = ("XDG_", "DENO_", "PYTHON", "MEGATOOLS_")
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
        *rest, last = (f"{name}://" for name in SCHEMES)
        raise ProxyError(f"Unsupported scheme {scheme!r}: use {', '.join(rest)} or {last}")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProxyError("A proxy URL cannot have a path, query or fragment")
    if not (host := parts.hostname):
        raise ProxyError("The proxy URL is missing a host")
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


def remote_dns(url: str) -> str:
    """A ``socks5://`` URL, which an older dl-ui saved (the tools looked up names here,
    around the proxy), as ``socks5h://``: the proxy looks them up. Any other as it is."""
    return f"socks5h{url[len('socks5') :]}" if url.lower().startswith("socks5://") else url


def submitted_url(url: str, saved_url: str | None = None) -> str:
    """Validate a proxy URL from the UI, where a masked password stands for the password
    of the saved profile (the UI never sees it), as long as it goes to the same proxy as
    the same user: a password is never sent anywhere else."""
    if MASK in url:
        if saved_url is None:
            raise ProxyError("Enter the full proxy URL, including any password")
        new, old = urlsplit(url.strip()), urlsplit(saved_url)
        try:
            where = new.scheme.lower(), new.hostname, new.port, unquote(new.username or "")
        except ValueError:
            return normalize_proxy_url(url)  # it says what's wrong
        if where != (old.scheme.lower(), old.hostname, old.port, unquote(old.username or "")):
            raise ProxyError(
                "Enter the password again: a saved password is only sent to its original proxy"
            )
        password = quote(unquote(old.password or ""), safe="")
        url = url.replace(MASK, password, 1)
    return normalize_proxy_url(url)


def curl_proxy_args(url: str | None) -> list[str]:
    """curl's options for a proxy (None: Direct), in a config file of their own (a command
    line is anyone's to read), for after any other. They also clear a config file's
    no-proxy list, which would route around the proxy (curl can't clear a pre-proxy: see
    curl.py)."""
    if url is None:
        return ["-K", sandbox.Secret("proxy.curlrc", 'noproxy = "*"\n')]
    return ["-K", sandbox.Secret("proxy.curlrc", f'proxy = {curl_quoted(url)}\nnoproxy = ""\n')]


def curl_quoted(text: str) -> str:
    """``text`` as a curl config file has it, in quotes."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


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

    @property
    def ffmpeg_can_use(self) -> bool:
        """FFmpeg goes through http:// proxies only (see dlui.jail.ffmpeg)."""
        return self.url.startswith("http://")

    def public(self) -> dict[str, Any]:
        return {**asdict(self), "url": redact(self.url)}


def cache_key(proxy: ProxyProfile | None) -> str:
    """The name of the tools' cache for a profile: its own, and a new one when it goes
    to another proxy, so that what a site hands out (tokens, sessions) through one
    profile is never shown through another."""
    if proxy is None:
        return DIRECT_ID
    return f"{proxy.id}-{hashlib.sha256(proxy.url.encode()).hexdigest()[:12]}"


def scrubbed_env(base: dict[str, str], proxy: str | None = None) -> dict[str, str]:
    """What the tools get of ``base`` (``TOOL_ENV``), with every proxy variable ``proxy``,
    or none, so that profiles are authoritative: whatever falls back to them keeps to the
    profile too."""
    env = {k: v for k, v in base.items() if k in TOOL_ENV or k.startswith(TOOL_ENV_PREFIXES)}
    if proxy:
        for var in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy"):
            env[var] = env[var.upper()] = proxy
    env.update(PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", LANG="C.UTF-8", LC_ALL="C.UTF-8")
    # Nothing that calls home: Deno (yt-dlp's, for YouTube) looks for a newer Deno otherwise.
    # The tools themselves send nothing of the kind.
    env["DENO_NO_UPDATE_CHECK"] = "1"
    return env


def exit_info(body: str) -> dict[str, Any] | None:
    """Exit IP, place, time zone and network from a geo-IP reply (GeoJS, or ipinfo-style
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
        "timezone": data.get("timezone"),  # ("Europe/Berlin")
        "org": None if org == "Unknown" else org,
    }


async def fetch(
    proxy_url: str | None,
    url: str,
    env: dict[str, str],
    headers: tuple[str, ...] = (),
    what: str = "a proxy test",
) -> dict[str, Any]:
    """GET ``url`` with curl (sending ``headers``, "Name: value"), through the proxy (``None``:
    directly), in a jail that reaches the proxy alone (``what``: what it's for, as its log and
    refusals say). ``trip``: the seconds there and back, once connected."""
    failed = {"ok": False, "http_code": None, "seconds": None, "trip": None, "body": ""}
    proxy, reach = await sandbox.pinned(proxy_url and ProxyProfile("", "", proxy_url))
    argv = ["curl", "-q", "-sS", "--max-time", "20", "--proto", "=http,https"]
    argv += curl_proxy_args(proxy and proxy.url)
    argv += [arg for header in headers for arg in ("-H", header)]
    argv += ["--write-out", "\n%{json}", "--", url]
    proc = None
    try:
        proc = await sandbox.spawn(
            argv,
            sandbox.Jail(to=reach, what=what),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=scrubbed_env(env),
        )
        out, err = await asyncio.wait_for(proc.communicate(), 25)
    except (OSError, TimeoutError) as exc:
        return {**failed, "error": redact(str(exc))}
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
    body, _, meta = out.decode("utf-8", "replace").rpartition("\n")
    try:
        info = json.loads(meta)
    except ValueError:
        info = {}
    code = info.get("http_code") or 0
    ok = proc.returncode == 0 and 200 <= code < 400
    error = None if ok else redact(err.decode("utf-8", "replace").strip() or f"HTTP {code}")
    seconds = round(info["time_total"], 3) if "time_total" in info else None
    trip = info.get("time_starttransfer", 0) - info.get("time_pretransfer", 0)
    return {
        "ok": ok,
        "http_code": code or None,
        "seconds": seconds,
        "trip": round(trip, 3) if trip > 0 else None,
        "error": error,
        "body": body,
    }


async def check_proxy(proxy_url: str | None, test_url: str, env: dict[str, str]) -> dict[str, Any]:
    """Fetch ``test_url`` through a proxy and report the exit IP and location.

    When ``test_url`` doesn't tell where the exit is (an ordinary web page, or
    only the IP, as api.ipify.org replies), GeoJS is asked, through the same proxy.
    """
    result = await fetch(proxy_url, test_url, env)
    found = exit_info(result.pop("body"))
    if result["ok"] and not (found and found["place"]) and test_url != GEO_URL:
        lookup = await fetch(proxy_url, GEO_URL, env)
        found = (exit_info(lookup["body"]) if lookup["ok"] else None) or found
    return {**result, **(found or {"ip": None})}
