"""How dl-ui's own requests look to a site: as Firefox's on Linux do, whole.

A name alone (a User-Agent) singles out who says it: a Firefox that greets a site as curl does is
no one else's. So its headers (here), its TLS and its HTTP/2 go together: curl_cffi's libcurl has
those (as ``TARGET``, with ``CURVES``), and ``scripts/firefox`` what it leaves out, in the image:
``curl-firefox`` is curl with them all, and curl_cffi has them by ``LD_PRELOAD`` (``LIBRARY``), for
a file host's download. Without them (dl-ui run from its source), the headers go alone.

The tools go as their authors ship them, each one more of its users, but where a site has just
turned one down: it's this Firefox too then (``Firefox``), the very one that dl-ui's browser is. And
an API is asked by curl as itself: a browser's page asking for it would be the odd one.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def agent(version: str) -> str:
    """The name of Firefox on Linux, of a version ("162.0")."""
    return f"Mozilla/5.0 (X11; Linux x86_64; rv:{version}) Gecko/20100101 Firefox/{version}"


# The newest one's, as the image was built. It asks as TARGET does with CURVES, as far as libcurl
# goes: each new Firefox is compared with those (tests/browser).
VERSION = os.environ.get("DLUI_FIREFOX") or "162.0"
AGENT = agent(VERSION)
LANGUAGES = "en-US,en;q=0.9"
TARGET = "firefox155"
CURVES = "X25519MLKEM768:X25519:P-256:P-384:P-521"

# What each kind of request says: what it's for (Sec-Fetch-Dest), how it's asked for (-Mode), what
# it takes (Accept), and how soon it's wanted (Priority)
_IMAGES = "image/avif,image/jxl,image/webp,image/png,image/svg+xml,image/*;q=0.8,*/*;q=0.5"
_VIDEOS = "video/webm,video/ogg,video/*;q=0.9,application/ogg;q=0.7,audio/*;q=0.6,*/*;q=0.5"
_AUDIO = (
    "audio/webm,audio/ogg,audio/wav,audio/*;q=0.9,application/ogg;q=0.7,video/*;q=0.6,*/*;q=0.5"
)
_PAGES = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
_KINDS = {
    "page": ("document", "navigate", _PAGES, "u=0, i"),  # a link opened: a page, or a file
    "script": ("empty", "cors", "*/*", ""),  # a page's script's
    "image": ("image", "no-cors", _IMAGES, "u=4, i"),
    "video": ("video", "no-cors", _VIDEOS, "u=4"),
    "audio": ("audio", "no-cors", _AUDIO, "u=4"),
}
# Said in their own places, or a browser's to say: not among an asker's others
_ITS = frozenset(
    "user-agent accept accept-language accept-encoding connection referer range content-type"
    " content-length origin cookie te priority upgrade-insecure-requests host dnt".split()
)
# Files that are compressed themselves: a server that says so of one (Content-Encoding: gzip, for a
# .tar.gz) doesn't mean it's to be undone (scripts/firefox has it so for curl)
_PACKED = frozenset("gz tgz z bz2 tbz2 xz txz zst br svgz zip 7z rar".split())
# Domains that are given out under these, of a country's (co.uk: bbc.co.uk is a site)
_SECOND = frozenset("ac co com edu go gob gov gr ltd ne net nom or org sch".split())


def bare_url(url: str) -> str:
    """``url`` as a browser sends it as a Referer: without credentials (``user:password@``,
    which a command line would show) or what's after its "#" (a key, say)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.split("#")[0]
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, parts.query, ""))


def origin(url: str) -> str:
    """A link's site, as a browser tells one from another: how it's reached, its host and port."""
    return "/".join(bare_url(url).split("/", 3)[:3])


def referer(url: str, links: Iterable[str]) -> str | None:
    """The page at ``url`` as a browser there says where it asks for ``links`` from: its address
    to its own site, but to another its site's alone, as the rest is none of that one's business
    (which page it is, a key in it). Nothing (None) from https:// to what isn't, as it'd be said in
    the clear."""
    site = origin(url)  # (its scheme in lower case)
    if site.startswith("https:") and not all(link.lower().startswith("https:") for link in links):
        return None
    return bare_url(url) if all(origin(link) == site for link in links) else f"{site}/"


def asked_from(own: Mapping[str, str] | None, page: str) -> tuple[dict[str, str], str]:
    """A file's ``own`` headers but for the page they say it's on (a Referer), and what sites are
    told of that page, or else of the one at ``page``: its site alone. Which page it is (a key in
    its address, say), no site's told, not its own, which may send what's asked for on to another:
    curl by itself says the same there."""
    own = dict(own or {})
    for name in [name for name in own if name.lower() == "referer"]:
        if (said := own.pop(name)).lower().startswith(("http://", "https://")):
            page = said
    return own, f"{origin(page)}/"


def is_packed(name: str) -> bool:
    """Whether a file's compressed itself, by its name (a link's: its path)."""
    return os.path.splitext(name)[1][1:].lower() in _PACKED


def _site(url: str) -> tuple[str, str]:
    """What a link's site is registered as ("i.example.co.uk": "example.co.uk"), and its scheme:
    those with the same are one site's. (By a rule of thumb: the full list is thousands long.)"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    labels = host.split(".")
    if ":" in host or labels[-1].isdigit():  # (an address)
        return parts.scheme, host
    under = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND
    return parts.scheme, ".".join(labels[-3 if under else -2 :])


def _from(page: str, links: Iterable[str]) -> str:
    """How far ``links`` are from the page that asks for them, as Sec-Fetch-Site says it."""
    if all(origin(link) == origin(page) for link in links):
        return "same-origin"
    return "same-site" if all(_site(link) == _site(page) for link in links) else "cross-site"


def headers(
    kind: str,
    *links: str,
    page: str | None = None,
    own: Mapping[str, str] | None = None,
    part: bool = False,
    agent: str | None = None,
) -> dict[str, str]:
    """Firefox's headers for a request of ``kind`` (``_KINDS``) for each of ``links``, in its
    order: from the page at ``page``, which it says as a browser does; None: typed in, or by a
    page that doesn't say where it is. ``own``: the asker's, which say what a browser's don't, or
    what's asked for (a form's content, a cookie), or say it another way (a User-Agent, a
    Referer, as they are). ``part``: for a part of it (its Range said by libcurl, or its own).
    ``agent``: another Firefox's name (``Firefox.agent``)."""
    dest, mode, accept, priority = _KINDS[kind]
    given = {name.lower(): value for name, value in (own or {}).items()}
    secure = all(link.lower().startswith("https:") for link in links)
    media = kind in ("video", "audio")
    cors = mode == "cors"
    at = given.get("referer") or page
    far = _from(at, links) if at else "none" if kind == "page" else "cross-site"
    if kind == "script" and given.get("accept"):
        accept = given["accept"]
    said = {"User-Agent": given.get("user-agent") or agent or AGENT, "Accept": accept}
    said["Accept-Language"] = LANGUAGES
    if not media:  # (a part of it is as it is: compressed, it would be of something else)
        packed = "gzip, deflate, br, zstd" if secure else "gzip, deflate"
        said["Accept-Encoding"] = "identity" if part or "range" in given else packed
    said |= {
        name: value
        for name, value in (own or {}).items()
        if name.lower() not in _ITS and not name.lower().startswith("sec-")
    }
    if secure and far == "cross-site" and dest in ("image", "video"):
        said["Sec-Fetch-Storage-Access"] = "none"
    said["Connection"] = "keep-alive"
    if given.get("referer"):
        said["Referer"] = given["referer"]
    elif page and (told := referer(page, links)):
        said["Referer"] = told
    for name in ("Range", "Content-Type", "Content-Length"):
        if name.lower() in given:
            said[name] = given[name.lower()]
    if given.get("origin") or (at and ("content-type" in given or (cors and far != "same-origin"))):
        said["Origin"] = given.get("origin") or origin(at or "")
    if given.get("cookie"):
        said["Cookie"] = given["cookie"]
    if kind == "page":
        said["Upgrade-Insecure-Requests"] = "1"
    if secure:
        said |= {"Sec-Fetch-Dest": dest, "Sec-Fetch-Mode": mode, "Sec-Fetch-Site": far}
        if kind == "page":
            said["Sec-Fetch-User"] = "?1"
    if media:
        said["Accept-Encoding"] = "identity"
    if priority:
        said["Priority"] = priority
    return said


def curl(
    kind: str,
    *links: str,
    page: str | None = None,
    own: Mapping[str, str] | None = None,
    part: bool = False,
    name: str = "",
    agent: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Firefox's request (``headers``), by curl: its command's start, and the headers it's to be
    given. ``curl-firefox`` undoes what comes compressed, as Firefox does, but a file that's
    compressed itself, as its link says (``is_packed``) or the ``name`` it's saved by; curl itself,
    which may not know how, doesn't ask for it."""
    said = headers(kind, *links, page=page, own=own, part=part, agent=agent)
    argv = [CURL or shutil.which("curl") or "curl", "-q"]
    argv += ["--user-agent", said["User-Agent"]]  # (to a proxy, asked for a way through)
    if not CURL:
        del said["Accept-Encoding"]
    elif said["Accept-Encoding"] != "identity" and not is_packed(name):
        argv.append("--compressed")
    return argv, said


def _built() -> tuple[str | None, str | None]:
    """What ``scripts/firefox`` builds, where it's there (beside this Python, or in PATH): curl
    with Firefox's TLS and HTTP/2 (``<prefix>/bin/curl-firefox``), and the library that gives
    curl_cffi all of Firefox's ways (``<prefix>/lib/firefox.so``)."""
    beside = Path(sys.executable).with_name("curl-firefox")
    curl = str(beside) if beside.is_file() else shutil.which("curl-firefox")
    library = Path(curl).parent.parent / "lib" / "firefox.so" if curl else None
    return curl, str(library) if library and library.is_file() else None


CURL, LIBRARY = _built()
# What a file host's download has in its environment, for curl_cffi to have them
ENVIRONMENT = {"LD_PRELOAD": LIBRARY} if LIBRARY else {}


@dataclass(frozen=True)
class Firefox:
    """The Firefox that a tool asks a site as, once that has turned the tool itself down: dl-ui's
    browser's, if there's one, so that a site that lets the browser in takes the tool for it. Each
    tool has its own way to ask by curl_cffi (``Downloader.as_firefox``), which is made all of
    Firefox by what's in its environment; dl-ui's own requests there go by its name too."""

    version: str = VERSION
    target: str = TARGET
    curves: str = CURVES

    @property
    def agent(self) -> str:
        return agent(self.version)

    def environment(self, link: str) -> dict[str, str]:
        """What all that's run for a job there has for it: the tools (``scripts/firefox``), curl
        (``curl-firefox``) and dl-ui's own runners (``VERSION``). What only a page asks for (its
        script, or a form) is from that of the job's ``link`` where its tool doesn't say: its site
        alone, as ``asked_from`` has it."""
        return ENVIRONMENT | {
            "CURL_FIREFOX_AGENT": self.agent,
            "CURL_FIREFOX_PAGE": f"{origin(link)}/",
            "CURL_FIREFOX_TARGET": self.target,
            "CURL_FIREFOX_CURVES": self.curves,
            "DLUI_FIREFOX": self.version,
        }
