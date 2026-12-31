"""Open directories for dl-ui: list a folder's files from its server's listings (its index
pages, an S3 bucket's listing, or an FTP server's), and download those chosen with curl.

Listing (``mode`` "list") starts at the link and goes a level of folders at a time, each level's
index pages fetched by curl runs of their own (a connection kept alive, a few at once). A page
counts as a listing by what it says it is (its title: "Index of /path", and the like), by
marks of the servers whose titles don't (Caddy's, miniserve's), or by its shape (its links to
its own files read as their names); an S3 bucket by its XML. Only a folder's own files and
folders are followed (not its parent, other folders, or a sort order's link), each URL once,
and a folder listed as one of the folders above it is a link back to it (a loop), not followed.
It prints a JSON line for each file as it's found, and stops at its limits (folders deep, files,
index pages), saying where. An FTP server's folders are listed so too, as it lists them (MLSD's
facts, else LIST's lines, as ``ls -l`` writes them).

Downloading (``mode`` "get") hands curl the chosen files, a few hundred a run, one after another,
each to a partial file of the job's link (``<name>.<tag>.part``: a download of the same link
carries on from it too), carried on where a run before left it; each is renamed once curl says
it's complete, never over a file. A file there already counts as downloaded (unless its listed
size is exact and differs: then it's saved beside it, numbered). On lines of its own (``[dlui]
{...}``) it says which file starts, is saved, was there already, failed or is gone, and it keeps
a record of those saved (or there); curl's progress comes between them, in order.

Run by dl-ui as ``python -I opendir_run.py SPEC CURL [OPTION...]``, SPEC being a JSON file of
what to do, CURL and its options the job's (its proxy, its cookies, the user's config). Each request
is as Firefox's for a link typed in, or followed from the folder's page (``look``), unless SPEC has
curl ask as ``itself``. dl-ui's plugin imports the checks of URLs and names from here.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import IO, Any
from urllib.parse import parse_qsl, quote_from_bytes, unquote, unquote_to_bytes, urljoin, urlsplit

from dlui import look

NOTE = "[dlui] "  # its own lines, in a download
_RESULT = "[dlui-result] "  # curl's word on each file, as it ends (--write-out)
PAGE_LIMIT = 64 << 20  # bytes of an index page, at most
_PAGES_AT_ONCE = 100  # index pages a curl run fetches
_FILES_AT_ONCE = 500  # files a curl run downloads
_DEFAULT_PORTS = {"http": 80, "https": 443, "ftp": 21, "ftps": 990}
# Kept as they are in a path's segments: RFC 3986's pchar, but "+" (which S3 takes for a space)
# and ";" (which Java's servers take for a parameter's start)
_PCHAR = "!$&'()*,=:@"
# What a file's or folder's name can't have: a slash or backslash (it would be a path), and
# control characters (C0, DEL and C1: a curl config is a line per option)
_REFUSED = re.compile(r"[/\\\x00-\x1f\x7f-\x9f]")
# A transfer that may work if tried again: no answer (000), a timeout, a busy server
_BUSY = frozenset({0, 408, 425, 429, 500, 502, 503, 504})
_AGAIN_CODES = frozenset({5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 92})  # curl's, of a connection
_GONE = frozenset({404, 410})
# An FTP server's replies that may come out otherwise if asked again: none (0), not available
# just now (421: too many users), no data connection (425, 426), a file busy (450), its error (451)
_FTP_BUSY = frozenset({0, 421, 425, 426, 450, 451})
_FTP_UNKNOWN = frozenset({500, 501, 502, 504})  # (a command it doesn't know: MLSD, say)
_FTP_GONE = frozenset({9, 78})  # curl's: no such folder (its CWD turned down), no such file
_FTP_AT_ONCE = 2  # an FTP server's listings at once, at most
# A web page that a server sends in a file's place (a sign-in, a preview of it, "link expired"):
# its type, how it starts, and names that may well be a page's
_PAGES = frozenset({"text/html", "application/xhtml+xml"})
_PAGE_STARTS = re.compile(
    rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml.*?\?>\s*)?(?:<!--.*?-->\s*)*"
    rb"<(?:!doctype\s+html|html|head|title|meta|body|script)\b",
    re.I | re.S,
)
_PAGE_NAMES = frozenset("html htm xhtml xht shtml php asp aspx jsp cgi cfm do".split())
PAGE_HEAD = 4096  # bytes of what came that say whether it's a page (``starts_page``)
A_PAGE = "A web page instead of the file (the link may have expired or need a sign-in)"

# A listing's title or first heading, and the folder it names (which the URL's path ends with:
# a reverse proxy may serve it under a prefix of its own). IIS: "host - /path/".
_TITLED = re.compile(
    r"^\s*(?:Index of|Directory listing (?:for|of)|Directory Listing For|Directory:|Listing of)"
    r"\s+\[?(/[^\]]*?)\]?\s*$|^\s*[^\s/]+ - (/.*?)\s*$",
    re.I | re.S,
)
# A size, as listings write them: "1500000", "6", "1.4M", "12K", "1.4 MiB", "1500000 B", "0.1K";
# not part of a date ("17-Jan-2024"), a time ("10:00") or a name
_SIZE = re.compile(
    r"(?<![\w.,:/+-])(\d+(?:[.,]\d+)?)[ \xa0]?"
    r"(?:([KMGTPE])(?:i?B)?|([kmgtpe])(?:i?B)?|(B|bytes?))?(?![\w.,:/-])"
)
_UNITS = "KMGTPE"
_MONTHS = {m: n for n, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
# Dates, as listings write them: Apache's "2024-01-17 10:00", nginx's "17-Jan-2024 10:00",
# lighttpd's "2024-Jan-17 10:00:00" (all UTC, but where a server is told otherwise)
_TIME = r" (?P<H>\d{2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?"
_DATES = tuple(
    re.compile(form + _TIME)
    for form in (
        r"\b(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})",  # (and "T" for " ": iso())
        r"\b(?P<d>\d{2})-(?P<b>[A-Z][a-z]{2})-(?P<y>\d{4})",
        r"\b(?P<y>\d{4})-(?P<b>[A-Z][a-z]{2})-(?P<d>\d{2})",
    )
)
# A link's text cut short, as nginx ("..>") and Apache ("..>") cut long names
_CUT = re.compile(r"(?:\.\.>|…)$")


# --- URLs and names -----------------------------------------------------------------------------


def canonical(url: str) -> str | None:
    """``url`` as the crawler knows URLs: its scheme and host in lower case, without the
    scheme's own port, credentials, a query or a fragment, and each segment of its path with
    its escapes undone once and made again one way, so that one file has one URL ("%7e", "~"
    and "%7E" are one; "%2F" stays an escape). None if it isn't an http(s) or ftp(s) URL."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = parts.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    where = host if port in (None, _DEFAULT_PORTS[scheme]) else f"{host}:{port}"
    path = parts.path or "/"
    if not path.startswith("/"):
        return None
    escaped = "/".join(quote_from_bytes(unquote_to_bytes(s), safe=_PCHAR) for s in path.split("/"))
    return f"{scheme}://{where}{escaped}"


def ftp(url: str) -> bool:
    """Whether a canonical URL is an FTP server's."""
    return url.startswith(("ftp://", "ftps://"))


def origin(url: str) -> str:
    """A canonical URL's scheme, host and port: "http://host:8080"."""
    scheme, rest = url.split("://", 1)
    return f"{scheme}://{rest.split('/', 1)[0]}"


def folder_of(url: str) -> str:
    """A canonical URL as a folder's: ending with "/"."""
    return url if url.endswith("/") else f"{url}/"


def child(folder: str, url: str) -> bool:
    """Whether ``url`` (canonical) is a file or folder in ``folder`` (canonical, ending with
    "/") itself: not the folder, its parent, a folder deeper down, or anywhere else."""
    if not url.startswith(folder):
        return False
    name = url[len(folder) :].removesuffix("/")
    return bool(name) and "/" not in name


def below(root: str, url: str) -> list[bytes] | None:
    """The segments of ``url``'s path below ``root``'s (both canonical, the root a folder's), each
    with its escapes undone; None if it isn't below it."""
    if not url.startswith(root) or len(url) == len(root):
        return None
    return [unquote_to_bytes(s) for s in url[len(root) :].removesuffix("/").split("/")]


def local(segment: bytes) -> str | None:
    """A segment of a URL's path (its escapes undone) as a file's or folder's name: as UTF-8,
    else as Latin-1 (an old server's), at most 200 bytes long (its extension kept); None if it
    can't be one: empty, "." or "..", with a slash or backslash in it, or a control character."""
    try:
        name = segment.decode("utf-8")
    except UnicodeDecodeError:
        name = segment.decode("latin-1")
    if name in ("", ".", "..") or _REFUSED.search(name):
        return None
    return fit(name)


def fit(name: str, limit: int = 200) -> str:
    """``name`` cut to ``limit`` bytes (file systems allow 255: room for ".<tag>.part"), keeping
    its extension."""
    if len(name.encode()) <= limit:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, ext = name, ""
    room = limit - len(ext.encode()) - (1 if ext else 0)
    cut = stem.encode()[:room].decode("utf-8", "ignore")
    return f"{cut}.{ext}" if ext else cut


def nameable(url: str) -> bool:
    """Whether a file at ``url`` (canonical) can be saved by its path: each part a name
    (``local``)."""
    segments = below(folder_of(origin(url)), url)
    return bool(segments) and all(local(segment) for segment in segments)  # type: ignore[union-attr]


def safe_path(path: str) -> bool:
    """Whether ``path`` (relative, "/" between its parts) is one a file can be saved at, in the
    folder it's relative to and nowhere else: each of its parts a name (``local``)."""
    return bool(path) and all(local(part.encode()) == part for part in path.split("/"))


def page_instead(name: str, kind: Any, disposition: str = "") -> bool:
    """Whether what a server sent, by its Content-Type, is a web page, though it's saved as
    ``name``, a file's: if it starts as one too (``starts_page``), as some servers call any file
    they don't know a page. Not one it says is to be saved (its Content-Disposition)."""
    ext = os.path.splitext(name)[1][1:].lower()
    if not ext or ext in _PAGE_NAMES or disposition.strip().lower().startswith("attachment"):
        return False
    return str(kind or "").partition(";")[0].strip().lower() in _PAGES


def starts_page(head: bytes) -> bool:
    """Whether a file that starts so (``PAGE_HEAD`` bytes of it) is a web page."""
    return bool(_PAGE_STARTS.match(head))


def _quoted(text: str) -> str:
    """``text`` as a curl config file has it, in quotes (it has no line end: ``local``)."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# --- index pages --------------------------------------------------------------------------------


@dataclass
class _Anchor:
    href: str
    classes: frozenset[str]
    text: list[str] = field(default_factory=list)
    after: list[str] = field(default_factory=list)  # its row's text after it, till the next link


@dataclass
class _Row:
    classes: frozenset[str] = frozenset()  # its <tr>'s (or <li>'s)
    anchors: list[_Anchor] = field(default_factory=list)
    size: str | None = None  # a data-size in it (Caddy's: exact)
    when: str | None = None  # a <time datetime> in it (Caddy's)


class Page(HTMLParser):
    """What a page of HTML says, as far as listings go: its title and first heading, its
    canonical link, marks of the servers whose listings need them (Caddy's logo, lighttpd's
    table), and its links, in rows: a table's rows, a list's items, a <pre>'s lines."""

    _ROWS = frozenset({"tr", "li"})
    _ENDS = frozenset({"tr", "li", "table", "tbody", "ul", "ol", "pre"})
    _BLOCKS = frozenset({"p", "div"})  # (rows too, but in a table's row or a list's item)

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.heading = ""
        self.canonical: str | None = None
        self.caddy = False
        self.lighttpd = False
        self.rows: list[_Row] = []
        self._row = _Row()
        self._anchor: _Anchor | None = None  # the link being read
        self._in: list[str] = []  # "title", "h1"
        self._headings = 0
        self._pre = 0
        self._rowed = 0  # in a table's row or a list's item
        self.feed(text)
        self.close()
        self._flush()

    @property
    def miniserve(self) -> bool:
        return any(c.startswith("entry-type-") for row in self.rows for c in row.classes)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        classes = frozenset(values.get("class", "").split())
        if self._anchor is None and self._row.anchors:
            self._row.anchors[-1].after.append(" ")  # (a cell's text apart from the last's)
        if "caddy-logo" in classes:
            self.caddy = True
        if tag == "title":
            self._in.append("title")
        elif tag == "h1":
            self._headings += 1
            if self._headings == 1:
                self._in.append("h1")
        elif tag == "link" and "canonical" in values.get("rel", "").lower().split():
            self.canonical = values.get("href")
        elif tag == "table" and values.get("summary") == "Directory Listing":
            self.lighttpd = True
        if tag in self._ROWS:
            self._flush()
            self._row.classes = classes
            self._rowed += 1
        elif tag in ("pre", "br"):
            self._flush()
            self._pre += tag == "pre"
        elif tag == "a" and "href" in values:
            self._anchor = _Anchor(values["href"], classes)
            self._row.anchors.append(self._anchor)
        if "data-size" in values:
            self._row.size = values["data-size"]
        if tag == "time" and values.get("datetime"):
            self._row.when = values["datetime"]

    def handle_endtag(self, tag: str) -> None:
        if tag in ("title", "h1") and tag in self._in:
            self._in.remove(tag)
        elif tag == "a":
            self._anchor = None
        if tag in self._ENDS or (tag in self._BLOCKS and not self._rowed):
            self._flush()
            if tag == "pre":
                self._pre = max(self._pre - 1, 0)
            elif tag in self._ROWS:
                self._rowed = max(self._rowed - 1, 0)
            elif tag in ("table", "ul", "ol"):
                self._rowed = 0  # (rows left open)

    def handle_data(self, data: str) -> None:
        if "title" in self._in:
            self.title += data
        if "h1" in self._in:
            self.heading += data
        lines = data.split("\n") if self._pre else [data]
        for n, line in enumerate(lines):
            if n:
                self._flush()  # (a <pre>'s line: a row)
            if self._anchor is not None:
                self._anchor.text.append(line)
            elif self._row.anchors:
                self._row.anchors[-1].after.append(line)

    def _flush(self) -> None:
        if self._row.anchors:
            self.rows.append(self._row)
        self._row = _Row()
        self._anchor = None


@dataclass
class Entry:
    """A file or folder a listing lists."""

    url: str  # canonical
    folder: bool
    size: int | None = None
    exact: bool = False  # its size is in bytes, not rounded (1.4M)
    date: str | None = None  # ISO 8601

    def facts(self) -> tuple[str, bool, int | None, str | None]:
        return self.url.rsplit("/", 2 if self.folder else 1)[-1], self.folder, self.size, self.date


def size_of(text: str) -> tuple[int, bool] | None:
    """The first size in ``text``, in bytes, and whether it's exact (not rounded: 1.4M)."""
    for match in _SIZE.finditer(text):
        number, big, small, plain = match.groups()
        unit = big or (small or "").upper()
        value = float(number.replace(",", "."))
        if not unit:
            exact = "." not in number and "," not in number
            return (int(value), exact) if exact or plain is None else (round(value), False)
        return round(value * 1024 ** (_UNITS.index(unit) + 1)), False
    return None


def date_of(text: str) -> str | None:
    """The first date in ``text``, in ISO 8601 (UTC: listings rarely say)."""
    for form in _DATES:
        if match := form.search(text):
            found = match.groupdict()
            month = _MONTHS.get(found.get("b") or "") or int(found.get("m") or 0)
            try:
                return time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00",
                    (
                        int(found["y"]),
                        month,
                        int(found["d"]),
                        int(found["H"]),
                        int(found["M"]),
                        int(found["S"] or 0),
                        0,
                        1,
                        0,
                    ),
                )
            except (ValueError, TypeError):
                return None
    return None


def iso(text: str | None) -> str | None:
    """A date written in ISO 8601 (Caddy's, S3's), as ``date_of`` writes them."""
    return date_of(text.replace("T", " ")) if text else None


def _named(text: str, name: str) -> bool:
    """Whether a link's text is the name it links to, or that name cut short (nginx's, Apache's)."""
    text = text.strip().removesuffix("/").removesuffix("@").strip()
    if cut := _CUT.search(text):
        return len(text) > 3 and name.startswith(text[: cut.start()])
    return text == name


def listed(page: Page, base: str, folder: str) -> list[Entry]:
    """The files and folders a listing page (at ``base``, as fetched) lists in ``folder`` (its
    canonical URL, a folder's), in its order, each once; anything else it links to left out."""
    entries: dict[str, Entry] = {}
    miniserve = page.miniserve
    for row in page.rows:
        for anchor in row.anchors:
            url = canonical(urljoin(base, anchor.href.strip()))
            if not url or not child(folder, url):
                continue
            is_folder = url.endswith("/")
            if page.lighttpd and row.classes:  # (its rows say: 1.4.74 links files with a slash)
                is_folder = "d" in row.classes
            elif page.lighttpd and not row.classes and is_folder:
                is_folder = False
            elif miniserve and (kind := row.classes & {"entry-type-file", "entry-type-directory"}):
                is_folder = "entry-type-directory" in kind  # (its links to folders lack a slash)
            if not is_folder:
                url = url.removesuffix("/")
            elif not url.endswith("/"):
                url += "/"
            if url in entries:
                continue
            after = "".join(anchor.after)
            entry = Entry(url, is_folder, date=iso(row.when) or date_of(after))
            if not is_folder:
                if row.size is not None and row.size.isdigit():
                    entry.size, entry.exact = int(row.size), True
                elif found := size_of(after):
                    entry.size, entry.exact = found
            entries[url] = entry
    return list(entries.values())


def listing(page: Page, folder: str, entries: list[Entry], base: str | None = None) -> bool:
    """Whether a page (of ``folder``, canonical; fetched at ``base``, if not there) is a
    listing: by its title or first heading, by its server's marks (Caddy's, miniserve's), or by
    its shape (its links to its own files and folders read as their names)."""
    path = unquote(urlsplit(folder).path, errors="replace").rstrip("/").casefold()
    for said in (page.title, page.heading):
        if match := _TITLED.match(" ".join(said.split())):
            named = (match[1] or match[2] or "").strip().rstrip("/").casefold()
            if path.endswith(named):
                return True
    if page.caddy and unquote(page.canonical or "").rstrip("/").casefold() == path:
        return True
    if page.miniserve:
        return True
    names = 0
    for anchor in (a for row in page.rows for a in row.anchors):
        url = canonical(urljoin(base or folder, anchor.href.strip()))
        text = "".join(anchor.text)
        if url and child(folder, url) and text.strip():  # (not an icon's link)
            name = below(folder, url)[-1].decode("utf-8", "replace")  # type: ignore[index]
            names += 1 if _named(text, name) else -9  # (nearly all of them)
    return names > 0 and bool(entries)


# --- S3 -----------------------------------------------------------------------------------------


def bucket(body: bytes) -> tuple[list[tuple[str, int | None, str | None]], bool] | None:
    """An S3 bucket's listing (``ListBucketResult``, as S3, GCS, MinIO and the like answer): its
    keys, each with its size and date, and whether there are more; None if it isn't one."""
    if b"<!ENTITY" in body or b"<!DOCTYPE" in body:
        return None
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return None
    if _tag(root) != "ListBucketResult":
        return None
    keys = []
    more = False
    for element in root:
        if _tag(element) == "IsTruncated":
            more = (element.text or "").strip().lower() == "true"
        elif _tag(element) == "Contents":
            found = {_tag(e): (e.text or "") for e in element}
            if key := found.get("Key"):
                size = found.get("Size", "").strip()
                keys.append(
                    (key, int(size) if size.isdigit() else None, iso(found.get("LastModified")))
                )
    return keys, more


def _tag(element: ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


# --- FTP --------------------------------------------------------------------------------------

# A line of LIST's, as ``ls -l`` writes them: its type (a file's "-", a folder's "d", a link's
# "l", a device's...), its size (a device's numbers), and when it was changed: "Jan 17 10:00" (this
# year's, or last year's), or "Jan 17  2024"
_LS = re.compile(
    rb"(?P<kind>[-dlbcps])[-rwxsStT]{9}\S*\s+\d+\s+\S+\s+(?:\S+\s+)?(?P<size>\d+(?:,\s*\d+)?)\s+"
    rb"(?P<b>[A-Z][a-z]{2})\s+(?P<d>\d{1,2})\s+(?:(?P<H>\d{1,2}):(?P<M>\d{2})|(?P<y>\d{4})) "
    rb"(?P<name>.+)"
)


def ftp_listed(
    folder: str, body: bytes, mlsd: bool, now: float | None = None
) -> tuple[list[Entry], int]:
    """The files and folders an FTP server's listing of ``folder`` (canonical, a folder's) has,
    each once: MLSD's (RFC 3659: "type=file;size=12;modify=20240117100000; name"), else LIST's
    (``_LS``, its dates' years as of ``now``). Its links, devices, the folder itself and its
    parent left out. And how many of its lines it couldn't read (a listing of another kind's)."""
    entries: dict[str, Entry] = {}
    unread = 0
    now = time.time() if now is None else now
    for line in body.splitlines():
        if mlsd:
            facts, _, name = line.partition(b" ")
            said = {
                key.strip().lower(): value
                for key, _, value in (fact.partition(b"=") for fact in facts.split(b";"))
            }
            kind = said.get(b"type", b"").lower()
            if not name or kind not in (b"file", b"dir"):  # (cdir, pdir, links: left out)
                unread += not name or kind == b""
                continue
            folder_ = kind == b"dir"
            size = said.get(b"size", b"")
            when = _mdtm(said.get(b"modify", b""))
        elif match := _LS.fullmatch(line):
            if match["kind"] not in (b"-", b"d"):  # (a link, a device)
                continue
            name, folder_, size = match["name"], match["kind"] == b"d", match["size"]
            when = _ls_date(match, now)
        else:
            unread += bool(line.strip()) and not line.startswith(b"total ")
            continue
        if name in (b".", b".."):
            continue
        url = canonical(folder + quote_from_bytes(name, safe=_PCHAR) + ("/" if folder_ else ""))
        if not url or not child(folder, url) or url in entries:
            continue
        entry = Entry(url, folder_, date=when)
        if not folder_ and size.isdigit():
            entry.size, entry.exact = int(size), True
        entries[url] = entry
    return list(entries.values()), unread


def _mdtm(text: bytes) -> str | None:
    """A time as MLSD's facts write them ("20240117100000", UTC), as ``date_of`` writes them."""
    if not re.fullmatch(rb"\d{14}(?:\.\d+)?", text):
        return None
    t = text.decode()
    return iso(f"{t[:4]}-{t[4:6]}-{t[6:8]} {t[8:10]}:{t[10:12]}:{t[12:14]}")


def _ls_date(match: re.Match[bytes], now: float) -> str | None:
    """When a line of LIST's says its file was changed (``_LS``): the year it says, else the last
    one (as of ``now``) in which it wasn't to come yet (a day ahead at most: its time zone)."""
    month, day = _MONTHS.get(match["b"].decode()), int(match["d"])
    if not month:
        return None
    hour, minute = (int(match["H"]), int(match["M"])) if match["H"] else (0, 0)
    year = int(match["y"]) if match["y"] else time.gmtime(now).tm_year
    if not match["y"] and (year, month, day) > time.gmtime(now + 86400)[:3]:
        year -= 1
    return date_of(f"{year}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}")


# --- fetching -----------------------------------------------------------------------------------


@dataclass
class Fetched:
    url: str  # as asked for
    status: int = 0  # 0: no answer
    code: int = -1  # curl's exit code (-1: it said nothing of it)
    error: str = ""
    kind: str = ""  # its content type
    effective: str = ""  # where it was, after redirects
    body: bytes | None = None

    @property
    def busy(self) -> bool:
        """Whether it may come if asked again: no answer, a timeout, or a busy server."""
        busy = _FTP_BUSY if ftp(self.url) else _BUSY
        return self.code in _AGAIN_CODES or (bool(self.code) and self.status in busy)

    def why(self) -> str:
        if self.status >= 400 and not ftp(self.url):
            return f"The requested URL returned error: {self.status}"
        return self.error or f"curl exited with code {self.code}"

    def text(self) -> str:
        """Its body as text: in its declared charset, else UTF-8, else Latin-1."""
        charset = re.search(r"charset=[\"']?([\w.:-]+)", self.kind, re.I)
        raw = self.body or b""
        for encoding in ([charset[1]] if charset else []) + ["utf-8"]:
            try:
                return raw.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
        return raw.decode("latin-1")


class Curl:
    """curl, as the job runs it (its argv: ``python -I opendir_run.py SPEC CURL...``), for its
    ``link``; ``itself``: it asks as curl does, not as Firefox."""

    def __init__(self, argv: list[str], spec: dict[str, Any]) -> None:
        self.argv = argv
        self.scratch: str = spec["dir"]  # (the job's folder: its configs and pages)
        self.link: str = spec["link"]
        # What the rest is asked for from, as sites are told (``base.fetch_args``)
        self.page = f"{look.origin(self.link)}/"
        self.itself: bool = spec["itself"]
        # Files dl-ui gave it in memory (its proxy's config), as /proc/self/fd/N: curl opens them
        self.fds = tuple(int(m[1]) for a in argv if (m := re.fullmatch(r"/proc/self/fd/(\d+)", a)))
        self.cookies: str | None = None  # a file of more of them, the files' own

    def asks(
        self,
        *urls: str,
        kind: str = "page",
        page: str | None = None,
        own: Mapping[str, str] | None = None,
        plain: bool = False,
        name: str = "",
    ) -> str:
        """A config file's lines, for how it asks for ``urls``: from the page at ``page``, with
        headers of the files' ``own`` (from the page that those name, if they do: its site's told,
        as ``look.asked_from`` has it). ``plain``: as they are, not compressed. ``name``: what a
        file alone is saved by."""
        given = {k: v for k, v in (own or {}).items() if not re.search(r"[\x00-\x1f\x7f]", k + v)}
        lines = []
        if page:
            given, page = look.asked_from(given, page)
        if not self.itself:
            argv, given = look.curl(kind, *urls, page=page, own=given, part=plain, name=name)
            lines += ["compressed"] if "--compressed" in argv else []
        elif own and page and (said := look.referer(page, urls)):
            given["Referer"] = said
        lines += [f"header = {_quoted(f'{name}: {value}')}" for name, value in given.items()]
        return "".join(f"{line}\n" for line in lines)

    def size(self, url: str, own: Mapping[str, str]) -> int | None:
        """How big its server says the file at ``url`` is; None if it doesn't (or sends a page)."""
        config = os.path.join(self.scratch, "size.curlrc")
        with open(config, "w", encoding="utf-8") as file:
            file.write(self.asks(url, kind="script", page=self.page, own=own))
            file.write(f'url = {_quoted(url)}\noutput = "/dev/null"\n')
        argv = [*self.argv, "-sS", "--fail", "--head", "--max-time", "60"]
        argv += ["--cookie", self.cookies] if self.cookies else []
        argv += ["--write-out", "%{content_type}\t%header{content-length}", "-K", config]
        done = subprocess.run(
            argv, capture_output=True, pass_fds=self.fds, stdin=subprocess.DEVNULL
        )
        os.unlink(config)
        kind, _, length = done.stdout.decode("latin-1").partition("\t")
        page = kind.partition(";")[0].strip().lower() in _PAGES
        return int(length) if done.returncode == 0 and length.isdigit() and not page else None

    def pages(self, urls: list[str], at_once: int, request: str | None = None) -> list[Fetched]:
        """Index pages (or FTP folders' listings, by ``request``: MLSD, else LIST), a few at once
        over connections kept alive, as they were asked for: the link typed in, the rest from it."""
        folder = os.path.join(self.scratch, "pages")
        os.makedirs(folder, exist_ok=True)
        config = os.path.join(folder, "pages.curlrc")
        with open(config, "w", encoding="utf-8") as file:
            file.write(self.asks(*urls, page=None if urls == [self.link] else self.page))
            for n, url in enumerate(urls):
                file.write(
                    f"url = {_quoted(url)}\noutput = {_quoted(os.path.join(folder, str(n)))}\n"
                )
        argv = [*self.argv, "-sS", "--fail", "--compressed", "--max-filesize", str(PAGE_LIMIT)]
        argv += ["--max-time", "300", "--parallel", "--parallel-max", str(max(at_once, 1))]
        argv += ["--request", request] if request else []
        argv += ["--write-out", f"{_RESULT}%{{json}}\n", "-K", config]
        done = subprocess.run(
            argv, capture_output=True, pass_fds=self.fds, stdin=subprocess.DEVNULL
        )
        results = [Fetched(url) for url in urls]
        for line in done.stdout.decode("utf-8", "replace").splitlines():
            if not line.startswith(_RESULT):
                continue
            try:
                info = json.loads(line[len(_RESULT) :])
                result = results[int(info["urlnum"])]
            except (ValueError, KeyError, IndexError, TypeError):
                continue
            result.status = int(info.get("http_code") or 0)
            result.code = int(info.get("exitcode") or 0)
            result.error = info.get("errormsg") or ""
            result.kind = info.get("content_type") or ""
            result.effective = info.get("url_effective") or result.url
        for n, result in enumerate(results):
            path = os.path.join(folder, str(n))
            try:
                with open(path, "rb") as file:
                    result.body = file.read(PAGE_LIMIT + 1) if result.code == 0 else None
                os.unlink(path)
            except FileNotFoundError:
                pass
        os.unlink(config)
        return results


# --- listing ------------------------------------------------------------------------------------


def say(**what: Any) -> None:
    print(json.dumps(what, ensure_ascii=False), flush=True)


def log(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class Crawl:
    """A listing, from the link down."""

    def __init__(self, spec: dict[str, Any], curl: Curl) -> None:
        self.url: str = spec["url"]
        self.depth: int = spec["depth"]  # folders below the link's, at most
        self.most: int = spec["files"]
        self.pages: int = spec["folders"]  # index pages, at most
        self.pages_left = self.pages
        self.at_once: int = spec.get("at_once") or 4
        self.curl = curl
        self.files = 0
        self.folders = 0
        self.seen: set[str] = set()  # folders, and files
        self.prints: dict[str, str] = {}  # each folder's listing, as a hash (for loops)
        self.cut: dict[str, int] = {}  # the limits that cut it short
        self.skipped: dict[str, int] = {}  # folders not listed, by why
        self.mlsd = True  # an FTP server's listings by MLSD, till it doesn't know that: LIST's

    def run(self) -> int:
        if (root := canonical(self.url)) and ftp(root):
            return self.ftp_listing(folder_of(root))
        first = self.curl.pages([self.url], 1)[0]
        self.pages_left -= 1
        if first.code or first.body is None:
            say(error=first.why(), status=first.status)
            return 4
        root = canonical(first.effective or self.url)
        if not root:
            say(error="The link redirected away from http(s)")
            return 4
        if bucket(first.body) is not None:
            return self.bucket(first, root)
        if not re.match(r"\s*(?:text/html|application/xhtml)", first.kind, re.I):
            say(not_listing=f"Not a folder listing: a file ({first.kind or 'unknown type'})")
            return 3
        root = folder_of(root)
        page = Page(first.text())
        entries = listed(page, first.effective or self.url, root)
        if not listing(page, root, entries, first.effective):
            say(not_listing="Not a folder listing: a web page")
            return 3
        say(root=root)
        self.seen.add(root)
        level = self.take(root, entries, 0)
        depth = 1
        while level and not self.cut.get("files"):
            level = self.level(level, depth)
            depth += 1
        self.done()
        return 0

    def ftp_listing(self, root: str) -> int:
        """An FTP server's folder (its link a folder's, whether it ends with "/" or not)."""
        first = self.fetch([root], 1)[0]
        self.pages_left -= 1
        if first.code or first.body is None:
            say(error=first.why(), status=first.status)
            return 4
        entries, unread = ftp_listed(root, first.body, self.mlsd)
        if unread and not entries:
            say(error="Unrecognized listing format (neither MLSD nor ls -l)")
            return 4
        say(root=root)
        self.seen.add(root)
        level = self.take(root, entries, 0)
        depth = 1
        while level and not self.cut.get("files"):
            level = self.level(level, depth)
            depth += 1
        self.done()
        return 0

    def fetch(self, urls: list[str], at_once: int) -> list[Fetched]:
        """Folders' listings: their index pages; an FTP server's, two at once at most (a login
        each: servers take few of one address's), by MLSD, else (it doesn't know that, as a
        listing says: curl's 19) by LIST, from then on."""
        if not ftp(urls[0]):
            return self.curl.pages(urls, at_once)
        at_once = min(at_once, _FTP_AT_ONCE)
        if not self.mlsd:
            return self.curl.pages(urls, at_once)
        results = self.curl.pages(urls, at_once, "MLSD")
        if not any(r.code == 19 and r.status in _FTP_UNKNOWN for r in results):
            return results
        self.mlsd = False
        log("The server does not support MLSD: listing with LIST")
        return self.curl.pages(urls, at_once)

    def take(self, folder: str, entries: list[Entry], depth: int) -> list[str]:
        """A folder's listing: its files said, its folders (those new, not too deep) returned."""
        facts = sorted(e.facts() for e in entries)
        if any(not e.folder for e in entries):
            mark = hashlib.sha256(json.dumps(facts).encode()).hexdigest()
            above = [f for f in self.prints if folder.startswith(f) and f != folder]
            if any(self.prints[f] == mark for f in above):
                self.skipped["listed as a parent folder (a link back)"] = (
                    self.skipped.get("listed as a parent folder (a link back)", 0) + 1
                )
                log(f"{folder}: links back to a parent folder: not followed")
                return []
            self.prints[folder] = mark
        folders = []
        for entry in entries:
            if entry.url in self.seen:
                continue
            if entry.folder:
                if depth >= self.depth:
                    self.cut["depth"] = self.depth
                    continue
                self.seen.add(entry.url)
                folders.append(entry.url)
                continue
            if self.files >= self.most:
                self.cut["files"] = self.most
                break
            self.seen.add(entry.url)
            if not nameable(entry.url):
                self.unnamed(entry.url)
                continue
            self.files += 1
            say(file=entry.url, size=entry.size, exact=entry.exact, date=entry.date)
        self.folders += 1
        return folders

    def level(self, folders: list[str], depth: int) -> list[str]:
        """A level's folders listed (those that fit the limit of index pages), their folders
        returned."""
        if len(folders) > max(self.pages_left, 0):
            self.cut["folders"] = self.pages
            folders = folders[: max(self.pages_left, 0)]
        found: list[str] = []
        for start in range(0, len(folders), _PAGES_AT_ONCE):
            part = folders[start : start + _PAGES_AT_ONCE]
            results = self.fetch(part, self.at_once)
            busy = [n for n, r in enumerate(results) if r.busy]
            if busy:  # (a busy server, or no answer: once more, a while later)
                time.sleep(3)
                again = self.fetch([part[n] for n in busy], 1)
                for n, result in zip(busy, again, strict=True):
                    results[n] = result
            self.pages_left -= len(part) + len(busy)
            for folder, result in zip(part, results, strict=True):
                if self.cut.get("files"):
                    return []
                found += self.folder(folder, result, depth)
        return found

    def folder(self, folder: str, result: Fetched, depth: int) -> list[str]:
        if result.code or result.body is None:
            self.skip(folder, result.why())
            return []
        if ftp(folder):
            entries, unread = ftp_listed(folder, result.body, self.mlsd)
            if unread and not entries:
                self.skip(folder, "unrecognized listing format")
                return []
            return self.take(folder, entries, depth)
        effective = canonical(result.effective) or folder
        if folder_of(effective) != folder:  # (redirected elsewhere)
            self.skip(folder, "redirected elsewhere", at=result.effective)
            return []
        if not re.match(r"\s*(?:text/html|application/xhtml)", result.kind, re.I):
            self.skip(folder, f"a file ({result.kind or 'unknown type'}), not a listing")
            return []
        page = Page(result.text())
        entries = listed(page, result.effective or folder, folder)
        if not listing(page, folder, entries, result.effective):
            self.skip(folder, "not a listing")
            return []
        return self.take(folder, entries, depth)

    def unnamed(self, url: str) -> None:
        """A file whose path has a part that can't be a name (``local``): left out."""
        self.skipped["file name cannot be saved"] = (
            self.skipped.get("file name cannot be saved", 0) + 1
        )
        say(left="file", why="file name cannot be saved")
        log(f"{url}: skipped: file name cannot be saved (a slash or a control character)")

    def skip(self, url: str, why: str, at: str = "", rest: bool = False) -> None:
        """A folder that isn't listed (``at``: where it led), or the ``rest`` of a bucket's
        files."""
        kind = why if len(why) < 60 else why[:57] + "..."
        self.skipped[kind] = self.skipped.get(kind, 0) + 1
        say(left="file" if rest else "folder", why=why, some=rest)
        log(f"{url}: not listed: {why}{at and f': {at}'}")

    def bucket(self, first: Fetched, root: str) -> int:
        """An S3 bucket's files under the link's prefix, a thousand at a time (by ``marker``)."""
        query = dict(parse_qsl(urlsplit(first.effective or self.url).query))
        prefix = query.get("prefix", "")
        top = folder_of(root)
        say(root=top, prefix=prefix)
        marker = ""
        while True:
            url = f"{top}?prefix={quote_from_bytes(prefix.encode(), safe='')}"
            if marker:
                url += f"&marker={quote_from_bytes(marker.encode(), safe='')}"
            if self.pages_left <= 0:
                self.cut["folders"] = self.pages
                break
            result = self.curl.pages([url], 1)[0]
            self.pages_left -= 1
            if result.busy:
                time.sleep(3)
                result = self.curl.pages([url], 1)[0]
                self.pages_left -= 1
            if result.code or result.body is None or (page := bucket(result.body)) is None:
                if not self.files:
                    say(error=result.why() if result.code else "Not a bucket listing")
                    return 4
                why = result.why() if result.code else "not a bucket's listing"
                self.skip(url, why, rest=True)
                break
            self.folders += 1
            keys, more = page
            for key, size, date in keys:
                if key.endswith("/") or not key.startswith(prefix):
                    continue  # (a folder's marker)
                url_of = canonical(top + quote_from_bytes(key.encode(), safe="/" + _PCHAR))
                if not url_of or url_of in self.seen:
                    continue
                if key[len(prefix) :].count("/") > self.depth:
                    self.cut["depth"] = self.depth
                    continue
                if self.files >= self.most:
                    self.cut["files"] = self.most
                    more = False
                    break
                self.seen.add(url_of)
                if not nameable(url_of):
                    self.unnamed(url_of)
                    continue
                self.files += 1
                say(file=url_of, size=size, exact=size is not None, date=date)
            if not more or not keys:
                break
            marker = keys[-1][0]
        self.done()
        return 0

    def done(self) -> None:
        if self.cut:
            say(cut=self.cut)
        skipped = "".join(
            f"; {n} not listed: {why}" for why, n in self.skipped.items()
        )  # (or left out)
        log(f"{self.files} files in {self.folders} folders listed{skipped}")


# --- downloading --------------------------------------------------------------------------------


_libc = ctypes.CDLL(None, use_errno=True)
_renameat2 = getattr(_libc, "renameat2", None)  # (glibc 2.28 on)
_NO_RENAMEAT2 = frozenset({errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})


def _rename_new(source: str, dest: str) -> None:
    """Rename ``source`` to ``dest``, never over anything there (FileExistsError): by the
    system's word (renameat2's RENAME_NOREPLACE), else looked for first (a file system that
    can't be asked that). As dl-ui's safefs does."""
    if _renameat2 is not None:
        done = _renameat2(
            ctypes.c_int(-100),  # (AT_FDCWD)
            ctypes.c_char_p(os.fsencode(source)),
            ctypes.c_int(-100),
            ctypes.c_char_p(os.fsencode(dest)),
            ctypes.c_uint(1),  # (RENAME_NOREPLACE)
        )
        if done == 0:
            return
        code = ctypes.get_errno()
        if code not in _NO_RENAMEAT2:
            raise OSError(code, os.strerror(code), dest)
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dest)
    os.rename(source, dest)


def numbered(path: str, n: int) -> str:
    """``path`` with " (n)" before its extension: "a (1).tar.gz" of "a.tar.gz"."""
    folder, name = os.path.split(path)
    match = re.search(r"\.tar\.[a-z0-9]{1,5}$", name, re.I) or re.search(
        r"(?<=.)\.[^.]{1,10}$", name
    )
    stem, ext = (name[: match.start()], match[0]) if match else (name, "")
    return os.path.join(folder, f"{stem} ({n}){ext}")


def _size(path: str) -> int | None:
    """The size of the regular file at ``path`` (not through a link); None if there's none."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_size if (info.st_mode & 0o170000) == 0o100000 else None


def _is_page(path: str) -> bool:
    """Whether the file at ``path`` starts as a web page does."""
    try:
        with open(path, "rb") as file:
            return starts_page(file.read(PAGE_HEAD))
    except OSError:
        return False


@dataclass
class _File:
    key: str
    url: str
    path: str  # where it goes, in the downloads
    part: str
    had: int = 0  # bytes of it its part had as the run began
    headers: dict[str, str] = field(default_factory=dict)  # it's asked for with (a run of its own)


class Get:
    """A download of the files asked for."""

    def __init__(self, spec: dict[str, Any], curl: Curl) -> None:
        self.root: str = spec["root"]  # the downloads
        self.tag: str = spec["tag"]
        self.record: str = spec["done"]
        self.asked: list[dict[str, Any]] = spec["files"]
        self.curl = curl
        self.troubles = 0
        self.ran: list[str] = []  # its last command, as noted

    def note(self, **what: Any) -> None:
        print(NOTE + json.dumps(what, ensure_ascii=False), flush=True)

    def run(self) -> int:
        self.note(files=len(self.asked))
        todo = []
        for asked in self.asked:
            if file := self.prepare(asked):
                todo.append(file)
        # Those begun before are carried on; then the rest; and those that didn't come so, once more
        again = self.batches([file for file in todo if file.had], resume=True)
        again += self.batches([file for file in todo if not file.had])
        self.batches(again, plain=True)
        return 1 if self.troubles else 0

    def batches(self, files: list[_File], **how: bool) -> list[_File]:
        """Some at a time, as ``batch`` has them."""
        parts = [files[at : at + _FILES_AT_ONCE] for at in range(0, len(files), _FILES_AT_ONCE)]
        return [again for part in parts for again in self.batch(part, **how)]

    def prepare(self, asked: dict[str, Any]) -> _File | None:
        """Where a file goes; None if it's there already, or can't be saved."""
        key, rel = asked["key"], asked.get("path") or ""
        if not safe_path(rel):
            self.failed(key, "Not a valid file name here")
            return None
        path = os.path.join(self.root, rel)
        tag = asked.get("tag") or self.tag
        for n in range(1000):
            candidate = numbered(path, n) if n else path
            part = f"{candidate}.{tag}.part"
            size = _size(candidate)
            if os.path.lexists(part) and _size(part) is None:
                continue  # (not a file its part could be: that name's taken)
            if size is None and not os.path.lexists(candidate):
                headers = asked.get("headers") or {}
                return _File(key, asked["url"], candidate, part, _size(part) or 0, headers)
            if size is not None and self.there(asked, candidate, size):
                if _size(part) is not None:  # (another download saved it meanwhile)
                    os.unlink(part)
                self.saved(key, candidate, there=True)
                return None
        self.failed(key, "No free file name")
        return None

    def there(self, asked: dict[str, Any], path: str, size: int) -> bool:
        """Whether the file at its place (``path``), of ``size`` bytes, is it: unless its listed
        size is exact, and another."""
        return not asked.get("exact") or asked.get("size") in (None, size)

    def batch(self, files: list[_File], resume: bool = False, plain: bool = False) -> list[_File]:
        """Download ``files`` in one run of curl; those to start over, ``plain`` (as they are: not
        asked for compressed): whose server couldn't carry them on (``resume``), or compressed them
        in a way curl doesn't know."""
        if not files:
            return []
        made = []
        for file in files:
            try:
                os.makedirs(os.path.dirname(file.path), exist_ok=True)
            except OSError as exc:  # (a file where a folder of its path goes, say)
                self.failed(file.key, f"Could not create the folder: {exc.strerror}")
                continue
            made.append(file)
        if not (files := made):
            return []
        config = os.path.join(self.curl.scratch, "get.curlrc")
        with open(config, "w", encoding="utf-8") as out:
            how: dict[str, Any] = {"page": self.curl.page, "plain": resume or plain}
            if len(files) == 1:  # (one that has headers, or a name that its link doesn't say, is)
                how |= {"own": files[0].headers, "name": files[0].path}
            out.write(self.curl.asks(*[file.url for file in files], **how))
            for file in files:
                out.write(f"url = {_quoted(file.url)}\noutput = {_quoted(file.part)}\n")
        argv = [*self.curl.argv, "--fail", *(["--continue-at", "-"] if resume else [])]
        argv += ["--retry", "3", "--speed-limit", "1", "--speed-time", "60"]
        argv += ["--cookie", self.curl.cookies] if self.curl.cookies else []
        said = "%{json}\t%header{content-range}\t%header{content-disposition}"
        argv += ["--write-out", f"%{{stderr}}{_RESULT}{said}\n"]
        argv += ["-K", config]
        if argv != self.ran:  # (a run for each file: once)
            self.note(run=argv)
            self.ran = argv
        again: list[_File] = []
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            pass_fds=self.curl.fds,
        ) as proc:
            assert proc.stderr is not None
            n = 0
            self.starts(files[0], resume)
            for line in _lines(proc.stderr):
                if not line.startswith(_RESULT):
                    if line.strip():  # (its progress, its errors: never one of its own notes)
                        print(f" {line}" if line.startswith(NOTE) else line, flush=True)
                    continue
                if n < len(files) and self.ended(files[n], line[len(_RESULT) :], not plain):
                    again.append(files[n])
                n += 1
                if n < len(files):
                    self.starts(files[n], resume)
            for file in files[n:]:  # (curl ended before them)
                self.failed(file.key, f"curl exited with code {proc.wait()}")
        os.unlink(config)
        return again

    def starts(self, file: _File, resume: bool) -> None:
        had = file.had if resume else 0
        self.note(file=file.key, had=had, path=os.path.relpath(file.path, self.root))

    def ended(self, file: _File, result: str, anew: bool) -> bool:
        """What curl says of a file, as it's done with it: whether to start it over (``anew``: if
        need be)."""
        info, ranged, disposition = [*result.split("\t", 2), "", ""][:3]
        try:
            said = json.loads(info)
        except ValueError:
            said = {}
        code, status = int(said.get("exitcode") or 0), int(said.get("http_code") or 0)
        have = _size(file.part)
        if code == 0 and status == 416:  # (asked for the rest of what it has: all of it?)
            whole = re.search(r"\*/(\d+)", ranged)
            if whole and have == int(whole[1]):
                self.complete(file)
                return False
            code = 33
        if page_instead(file.path, said.get("content_type"), disposition) and (
            (code == 33 and status == 200) or (code == 0 and _is_page(file.part))
        ):
            if code == 0:  # (else what it has of the file is kept: the page wasn't)
                os.unlink(file.part)
            self.refused(file, A_PAGE)
            return False
        if code == 0:
            self.complete(file)
            return False
        # Its server can't carry it on (FTP's: no REST, or a part bigger than its file), or it came
        # compressed as curl can't undo (61): it starts over
        if code in (31, 33, 36, 61) and anew:
            if have is not None:
                os.unlink(file.part)
            return True
        if have == 0 and not file.had:  # (an empty part of this run's: not kept)
            os.unlink(file.part)
        if (code == 22 and status in _GONE) or (ftp(file.url) and code in _FTP_GONE):
            why = f"{'FTP' if ftp(file.url) else 'HTTP'} {status}"
            self.refused(file, why, status, gone=True)
        else:
            why = said.get("errormsg") or f"curl exited with code {code}"
            self.refused(file, why, status if code == 22 else 0)
        return False

    def refused(self, file: _File, why: str, status: int = 0, gone: bool = False) -> None:
        """A file that didn't come: its server turned it down (``status``), has it no more
        (``gone``), or sent a page in its place; or its connection failed."""
        if gone:
            self.troubles += 1
            self.note(gone=file.key, why=why)
        else:
            self.failed(file.key, why)

    def complete(self, file: _File) -> bool:
        """A file curl has all of: renamed from its part (never over a file), recorded."""
        try:
            if _size(file.part) is None:  # (an empty file: curl wrote nothing)
                with open(file.part, "xb"):
                    pass
        except OSError as exc:
            self.failed(file.key, f"Could not save the file: {exc.strerror}")
            return False
        for n in range(1000):
            path = numbered(file.path, n) if n else file.path
            try:
                _rename_new(file.part, path)
            except FileExistsError:
                continue
            except OSError as exc:
                self.failed(file.key, f"Could not save the file: {exc.strerror}")
                return False
            self.saved(file.key, path)
            return True
        self.failed(file.key, "No free file name")
        return False

    def saved(self, key: str, path: str, there: bool = False) -> None:
        relative = os.path.relpath(path, self.root)
        with open(self.record, "a", encoding="utf-8") as record:
            record.write(json.dumps({"key": key, "path": relative}, ensure_ascii=False) + "\n")
        self.note(**{"present" if there else "done": key, "path": relative})

    def failed(self, key: str, why: str) -> None:
        self.troubles += 1
        self.note(failed=key, why=why)


def _lines(stream: IO[bytes]) -> Iterator[str]:
    """A stream's lines, ended by "\\n" or "\\r" (curl's progress meter), without their ends."""
    pending = b""
    while chunk := stream.read1(65536):  # ty: ignore[missing-attribute]
        pending += chunk
        *lines, pending = re.split(rb"\r\n|\r|\n", pending)
        for raw in lines:
            yield raw.decode("utf-8", "replace")
    if pending:
        yield pending.decode("utf-8", "replace")


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("usage: opendir_run.py SPEC CURL [OPTION...]", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # type: ignore[union-attr]
    with open(argv[1], encoding="utf-8") as file:
        spec = json.load(file)
    curl = Curl(argv[2:], spec)
    if spec["mode"] == "list":
        return Crawl(spec, curl).run()
    return Get(spec, curl).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
