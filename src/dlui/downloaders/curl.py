"""curl: plain HTTP(S) and FTP(S) file downloads."""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from dlui import look, safefs
from dlui.downloaders.base import (
    DIRECT_EXTENSIONS,
    NO_ANSWER,
    REFERER,
    SERVER_BUSY,
    Downloader,
    Item,
    JobState,
    Media,
    Outcome,
    Probed,
    RunContext,
    Unsuited,
    find_binary,
    firefox,
    fit_name,
    host_folder,
    is_direct_file_url,
    is_web_url,
    limit_rate,
    same_server,
    size_in,
    url_basename,
)
from dlui.downloaders.configs import ConfigFile, at_line
from dlui.downloaders.opendir_run import A_PAGE, PAGE_HEAD, page_instead, starts_page
from dlui.downloaders.options import OptionSpec, own
from dlui.jail.sandbox import Secret
from dlui.look import bare_url, is_packed
from dlui.proxies import curl_proxy_args, curl_quoted

_RESULT = "[dlui-result] "
# curl's progress meter, e.g.
# " 65  585k   65  384k    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
_METER = re.compile(
    r"^\s*(?P<pct>\d{1,3})\s+(?P<total>[\d.]+[kMGTP]?)\s+(?P<pct_recv>\d{1,3})\s+"
    r"(?P<recv>[\d.]+[kMGTP]?)\s+\d{1,3}\s+[\d.]+[kMGTP]?\s+(?P<avg>[\d.]+[kMGTP]?)\s+"
    r"[\d.]+[kMGTP]?\s+(?P<t_total>[\d:\-]+|--:--:--)\s+(?P<t_spent>[\d:\-]+|--:--:--)\s+"
    r"(?P<t_left>[\d:\-]+|--:--:--)\s+(?P<speed>[\d.]+[kMGTP]?)\s*$"
)
# As a newer libcurl draws it (curl_cffi's, which curl-firefox runs on): each time 7 letters wide
# ("  01:05", "1:00:05", "12h 05m", " 3d 05h"), and blank where it isn't known, as a time left
# is while nothing comes
_SIZE = r"[\d.]+[kMGTPE]?"
_METER_NOW = re.compile(
    rf"^\s*(?P<pct>\d{{1,3}})\s+(?P<total>{_SIZE})\s+(?P<pct_recv>\d{{1,3}})\s+(?P<recv>{_SIZE})"
    rf"\s+\d{{1,3}}\s+{_SIZE}\s+(?P<avg>{_SIZE})\s+{_SIZE} (?P<t_total>.{{7}}) (?P<t_spent>.{{7}}) "
    rf"(?P<t_left>.{{7}}) +(?P<speed>{_SIZE})$"
)
_UNITS = {"": 1, "k": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5, "E": 1024**6}
# curl may print its error right after a meter update, on the same line
_CURL_ERROR = re.compile(r"curl: \((\d+)\) (.*)$")
# The response headers (-D -): a status line, then "Name: value" lines.
_STATUS = re.compile(r"HTTP/[\d.]+ (\d{3})")
# An FTP server's replies (-D -): its file's coming (125, 150); resumed, where it starts (350,
# "Restarting at 6000", "Restart position accepted (6000)": the first number it says)
_FTP_COMING = re.compile(r"(?:125|150)[ -]")
_FTP_RESUMED = re.compile(r"350[ -]\D*(\d+)")
# What curl says of FTP's TLS if the server offers it (--ssl), as asked (FTP_TLS): no news
SSL_WARNING = "Warning: --ssl is an insecure option"
# curl --retry, about to try again: "Warning: Problem : HTTP error. Will retry in 1 seconds."
_RETRYING = re.compile(r"Will retry in (\d+) seconds?", re.I)
_RANGES = re.compile(r"accept-ranges:\s*bytes\b", re.I)
_PART = re.compile(r"content-range:\s*bytes\s+(\d+)-", re.I)  # where the part sent starts
_ENCODED = re.compile(r"content-encoding:\s*\S", re.I)
_TYPE = re.compile(r"content-type:\s*(\S.*)", re.I)
_DISPOSED = re.compile(r"content-disposition:\s*(\S.*)", re.I)
# The name a server gives a file, as curl -J takes it: filename= (not filename*=), its last part
_DISPOSITION = re.compile(
    r"content-disposition:.*?;\s*filename=(?:\"([^\"]*)|'([^']*)|([^;]*))", re.I
)
# A server's name for a file, of its Content-Disposition, as -J takes it (see _DISPOSITION)
_FILENAME = re.compile(r";\s*filename=(?:\"([^\"]*)|'([^']*)|([^;]*))", re.I)
# What a link no site claims may be instead of a file: a web page, at a folder's link a listing
# perhaps; a feed (a podcast's episodes, RSS or Atom), a stream's manifest (DASH's, HDS's) or
# its playlist (HLS's): yt-dlp's, which downloads what they're of
_PAGES = frozenset({"text/html", "application/xhtml+xml"})
_PLAYLISTS = frozenset(
    {"application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"}
)
_XML = frozenset({"text/xml", "application/xml"})
# A link that names a file it's to lead to: in its path (".../dl-ui-1.0.zip/download"), or so
_NAMES_ONE = re.compile(rf"\.(?:{'|'.join(DIRECT_EXTENSIONS)})/|/download/?$", re.I)
# In the job's folder, once its site gave Firefox a page in the file's place, or the file as Firefox
# alone can take it: it's asked as curl itself from then on (``Curl._once_more``)
_ITSELF = "as-itself"
_DEFAULTS = """\
# Default settings from dl-ui

# TLS for FTP links (uncomment to require)
#ssl-reqd
"""
CONFIG = ConfigFile("curl", "curlrc", "flags", _DEFAULTS)
# In there: the page it's to say it comes from (its Referer), and whether FTP is to have TLS
_AT = r"^[ \t\f\v\r]*"  # (what curl takes for space there)
_PAGE = re.compile(
    rf'{_AT}(?:(?:--)?referer\b[ \t]*[=:]?|-e)[ \t]*(?:"((?:[^"\\\n]|\\.)*)"|(\S*))', re.M
)
_SSL_REQD = re.compile(rf"{_AT}(?:--)?(no-)?ssl-reqd\b", re.M)
# A line of it that curl can't take, as it says (its older versions only warn of it)
_TURNED_DOWN = re.compile(r":(\d+):? (?:warning: |config file )?(.+)")
# A pre-proxy in curl's config file, which a profile's proxy would be reached through.
_PREPROXY = re.compile(rf"{_AT}(?:--)?preproxy\b.*\n?", re.M)
# Whom it's to say it is, in there ("user-agent = ...", "-A ...")
_AGENT = re.compile(rf"{_AT}(?:(?:--)?user-agent\b|-A)", re.M)
# A file's extensions that say it may be a video, which clips of can preview (gallery-dl's).
_VIDEOS = frozenset("mp4 m4v mov webm mkv ogv flv avi wmv".split())


def _size(text: str) -> int:
    unit = text[-1] if text[-1] in _UNITS and not text[-1].isdigit() else ""
    number = text[:-1] if unit else text
    return int(float(number) * _UNITS[unit])


def _meter(line: str) -> re.Match[str] | None:
    """A line of curl's meter, as its libcurl draws it."""
    return _METER.match(line) or _METER_NOW.match(line)


def _seconds(text: str) -> int | None:
    """A time on curl's meter, in seconds: None where it isn't known ("--:--:--", blank), or is
    months or years ("5m", "2y")."""
    text = text.strip()
    if re.fullmatch(r"\d+(?::\d\d)+", text):
        total = 0
        for part in text.split(":"):
            total = total * 60 + int(part)
        return total
    if match := re.fullmatch(r"(\d+)h (\d\d)m", text):
        return int(match[1]) * 3600 + int(match[2]) * 60
    if match := re.fullmatch(r"(\d+)d(?: (\d\d)h)?", text):
        return int(match[1]) * 86400 + int(match[2] or 0) * 3600
    return None


def _open_in(pid: int, folder: Path) -> str | None:
    """The file that process ``pid`` has open in ``folder``: "" if none, None if its open
    files can't be seen (not Linux, or it has ended)."""
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
        real = os.path.realpath(folder)
    except OSError:
        return None
    for fd in fds:
        with contextlib.suppress(OSError):
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
            if os.path.dirname(target) == real and os.path.isfile(target):
                return os.path.join(folder, os.path.basename(target))
    return ""


# Extensions of two parts, kept whole when a name is numbered: "a (1).tar.gz".
_DOUBLE = re.compile(r"\.tar\.[a-z0-9]{1,5}$", re.I)


def _numbered(name: str, n: int) -> str:
    """``name`` with `` (n)`` before its extension, as browsers number a name that's taken."""
    match = _DOUBLE.search(name) or re.search(r"(?<=.)\.[^.]{1,10}$", name)
    stem, ext = (name[: match.start()], match[0]) if match else (name, "")
    return f"{stem} ({n}){ext}"


def _named(own: str, name: str) -> bool:
    """Whether ``own`` is ``name``, or ``name`` numbered (``a (2).zip`` for ``a.zip``)."""
    return own == name or any(
        _numbered(name, int(n[1])) == own for n in re.finditer(r" \((\d{1,3})\)", own)
    )


def _aside(name: str, other: str) -> bool:
    """Whether ``other`` is ``name`` set aside as a download started over (``build_command``)."""
    return other.startswith(f"{name}.partial.") and bool(
        re.fullmatch(r"\d{8}-\d{6}", other[len(name) + 9 :])
    )


def _unlink_empty(path: Path, root: Path) -> bool:
    """Delete ``path`` (in the downloads, ``root``) if it's an empty file; whether it's gone
    (or wasn't there)."""
    with contextlib.suppress(OSError):
        info = safefs.lstat(path, root, safefs.LINKS)
        if info is None:
            return True
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            return False
        safefs.unlink(path, root, safefs.LINKS)
    return safefs.lstat(path, root, safefs.LINKS) is None


def _claim(folder: Path, name: str, root: Path) -> str:
    """A name in ``folder`` that no file has yet: ``name``, else ``name (1)``, ``(2)``...
    It's created there, empty, so that the job's file is its own from the start: another
    job takes the next name rather than write to the same file. ``folder`` is made in the
    download folder (``root``), which isn't (a volume that may not be mounted)."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder)  # (where it's there, a link to a folder elsewhere in it, say: as it is)
    for n in range(1000):
        candidate = name if n == 0 else _numbered(name, n)
        if safefs.create(folder / candidate, root, safefs.LINKS):
            return candidate
    raise OSError(f"no free name for {name} in {folder}")


def ftp(url: str) -> bool:
    """Whether ``url`` is an FTP (ftp or ftps) link."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in FTP_SCHEMES and bool(parts.hostname)


def _folder(url: str) -> bool:
    """Whether a link is a folder's by its path: it ends with "/", or it has none."""
    return (urlsplit(url.strip()).path or "/").endswith("/")


# How curl and open-dir take an FTP link's TLS: ftp:// tries it if the server offers it (with any
# certificate: no worse than none), or requires it (its certificate checked, or not: a server's
# own); an ftps:// link has it from the start (checked, but for any certificate)
FTP_SCHEMES = ("ftp", "ftps")
FTP_TLS = OptionSpec(
    "ftp_tls",
    "FTP TLS",
    "select",
    "offered",
    choices=(
        ("offered", "If offered"),
        ("required", "Required"),
        ("any", "Required, any certificate"),
    ),
    help="TLS for FTP links: if the server offers it, or required (certificate verified, or any "
    "certificate)",
    advanced=True,
    schemes=FTP_SCHEMES,
)


def protocols(url: str, options: dict[str, Any]) -> list[str]:
    """curl's options for the protocols of a link (and of where it's sent): a web link's, or an
    FTP link's: its data's connections passive, to the server's own address, whatever a config
    file says (active, the server would connect to this one: around a proxy); with TLS as chosen
    (``FTP_TLS``); and through an HTTP proxy, tunneled (CONNECT: the proxy passes FTP on as it
    is, its data's connections too)."""
    if not ftp(url):
        return ["--proto", "=http,https", "--proto-redir", "=http,https"]
    tls = options.get("ftp_tls") or FTP_TLS.default
    argv = ["--proto", "=ftp,ftps", "--proto-redir", "=ftp,ftps", "--ftp-pasv"]
    argv += ["--ftp-skip-pasv-ip", "--proxytunnel"]
    if urlsplit(url.strip()).scheme.lower() == "ftp":
        offered = ["--no-ssl-reqd", "--ssl", "--insecure"]  # (whatever a config file requires)
        argv += offered if tls == "offered" else ["--ssl-reqd"]
    return argv + (["--insecure"] if tls == "any" else [])


def _served(disposition: str) -> str | None:
    """The name a Content-Disposition gives its file, as -J takes it: ``filename=`` (not
    ``filename*=``), without any folders; None if it gives none."""
    if not (match := _FILENAME.search(disposition)):
        return None
    return re.split(r"[/\\]", next(filter(None, match.groups()), ""))[-1].strip() or None


def _answer(out: str) -> tuple[dict[str, Any], str] | None:
    """What a probe's server answered (``Curl.probe``): its transfer's info (``%{json}``) and
    its Content-Disposition; None if it printed none."""
    said = [line[len(_RESULT) :] for line in out.splitlines() if line.startswith(_RESULT)]
    try:
        info = json.loads(said[0]) if len(said) == 2 else None
    except ValueError:
        return None
    return (info, said[1]) if isinstance(info, dict) else None


def credentials(url: str) -> list[str]:
    """curl's options for the credentials in ``url`` (``user:password@``), if it has any: in a
    config file of its own (a command line is anyone's to read), the link going without them
    (``bare_url``). curl sends them to its host alone, not on to another one it's sent to."""
    parts = urlsplit(url.strip())
    if parts.username is None:
        return []
    user = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
    if re.search(r"[\x00-\x1f\x7f]", user):
        return []
    return ["-K", Secret("user.curlrc", f"user = {curl_quoted(user)}\n")]


def credentials_on(url: str, link: str) -> tuple[str, ...]:
    """curl's options for ``link``'s credentials (``credentials``), to ask for what's at ``url``
    on its server, as a tool that has it does; none for another server."""
    return tuple(credentials(link)) if same_server(url, link) else ()


def as_itself(ctx: RunContext) -> bool:
    """Whether curl asks as itself, not as Firefox: FTP servers (which browsers don't speak to),
    where the user's config file says whom it is, and a site that Firefox didn't get the file from
    (``_ITSELF``)."""
    if ftp(ctx.url) or safefs.is_file(ctx.job_dir / _ITSELF, ctx.job_dir):
        return True
    return any(_AGENT.search(text) for _, text in _configs(ctx))


def _start(
    options: dict[str, Any], ctx: RunContext, part: bool = False, name: str = ""
) -> list[str]:
    """How the job's requests start, its download's and its server's questions alike, with the
    user's config file: as Firefox asks for a link typed in, or followed from the page that the
    server is to be told (its Referer); else as curl itself (``as_itself``). ``part``: for the rest
    of a file; ``name``: it's saved by."""
    page, told = options.get("referer"), "referer" in own(options)
    if as_itself(ctx):
        argv = [find_binary("curl"), "-q", *user_config(ctx)]  # (-q first: no ~/.curlrc)
    else:
        said = {"Referer": page} if page else None  # (its header goes over a config file's)
        argv = [*firefox("page", ctx.url, own=said, part=part, name=name), *user_config(ctx)]
        told = told and not page
    return [*argv, *(["--referer", page or ""] if told else [])]


def _asked_as(ctx: RunContext) -> list[str]:
    """How they go: with the job's cookies, and through its proxy (after any config file)."""
    argv = []
    if ctx.cookies:
        argv += ["--cookie", str(ctx.cookies)]
    return argv + curl_proxy_args(ctx.proxy and ctx.proxy.url)


def _said(ctx: RunContext) -> str:
    """What starts a download's result line (its ``--write-out``), among the server's headers that
    it passes on (``-D -``), which can't pose as one: they don't have the run's token."""
    return f"[dlui-result {ctx.token}] "


def _head(path: str, ctx: RunContext) -> bytes:
    """How a file in the downloads starts."""
    try:
        fd = safefs.opened(Path(path), ctx.download_dir, resolve=safefs.LINKS)
    except (OSError, ValueError):
        return b""
    try:
        return os.read(fd, PAGE_HEAD)
    except OSError:
        return b""
    finally:
        os.close(fd)


def _status(answer: tuple[dict[str, Any], str] | None) -> int:
    """The HTTP status of an ``_answer`` (its last response's); 0 if there was none."""
    try:
        return int(answer[0].get("http_code") or 0) if answer else 0
    except (TypeError, ValueError):
        return 0


def _configs(ctx: RunContext) -> list[tuple[str, str]]:
    """The user's config files for the run, as curl is given them, each with its text: a copy
    without the byte order mark of one that has it, which curl takes for a part of its first
    option."""
    found = []
    for path in ctx.configs(CONFIG):
        with contextlib.suppress(OSError):
            text = path.read_text("utf-8", "replace")
            bare = text.removeprefix("\ufeff")
            found.append((str(path) if bare == text else Secret("curlrc", bare), bare))
    return found


def user_config(ctx: RunContext) -> list[str]:
    """curl's options for the user's config files (``curl/curlrc``); a copy of one without a
    pre-proxy where the job has a proxy, which it would be reached through."""
    argv: list[str] = []
    for given, text in _configs(ctx):
        if ctx.proxy and _PREPROXY.search(text):  # (curl turns down an empty --preproxy)
            given = Secret("curlrc", _PREPROXY.sub("", text))
        argv += ["-K", given]
    return argv


class OneFile(Downloader):
    """A tool whose downloads are of one file each (curl's, a file host's): listed as a run writes
    it, and once it's saved, to see and play in the file picker (keyed by the link)."""

    can_list = True
    one_file = True
    remembers_saved = True

    @staticmethod
    def _saved(ctx: RunContext) -> str | None:
        """The file the job's runs saved last, if one did."""
        return ctx.files[-1] if ctx.files else None

    @staticmethod
    def _coming(stats: dict[str, Any]) -> str | None:
        """The file a run is writing (``stats.partial``: where), if one is."""
        path = stats.get("partial")
        return path if isinstance(path, str) and os.path.isabs(path) else None

    async def list_items(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[..., Awaitable[str]],
        found: Callable[[list[Item]], Awaitable[None]] | None = None,
    ) -> list[Item] | None:
        """Its one file, once a run has saved it, or is writing it (``ctx.last``: its job's
        stats, as its run has them), by the name it has then (nothing is run): none before."""
        path = self._saved(ctx) or self._coming(ctx.last)
        return [Item(key=url, name=self.named(path, url), url=url)] if path else None

    def done_keys(self, ctx: RunContext) -> set[str]:
        return {ctx.url} if self._saved(ctx) else set()

    def paths(self, ctx: RunContext, items: list[Item]) -> dict[str, str]:
        path = self._saved(ctx)
        if not (path and safefs.is_file(Path(path), ctx.download_dir)):
            return {}
        return {item.key: path for item in items if item.key == ctx.url}

    def partial(self, ctx: RunContext, item: Item, state: JobState) -> str | None:
        """Its file, as far as its run has it, where that's writing it."""
        path = self._coming(state.stats) if item.key == ctx.url else None
        return path if path and safefs.is_file(Path(path), ctx.download_dir) else None

    def poll(self, state: JobState, ctx: RunContext) -> None:
        """The file it's on, as its run writes it, and how far that is (``parse_line``'s
        contract), for its file picker."""
        coming = self._coming(state.stats)
        state.update(
            downloading=[ctx.url] if coming else [],
            file_bytes=state.stats.get("bytes_done") if coming else None,
            file_size=state.stats.get("bytes_total") if coming else None,
        )

    def previews(self, item: Item) -> bool:
        """Its file's, downloaded (cut from it): none, it's not (in the trash, say), as there's
        nowhere else to cut them from (and none, taken for good, would stay after)."""
        return item.done and os.path.splitext(item.name)[1][1:].lower() in _VIDEOS

    def saved_stats(self, path: str) -> dict[str, Any]:
        return {"output": os.path.basename(path), "partial": None}


class Curl(OneFile):
    id = "curl"
    name = "curl"
    binary = "curl"
    homepage = "https://curl.se"
    description = "Plain file downloads over HTTP(S) and FTP(S)."
    # (FTP's: no such file, or no such folder of it)
    permanent_errors = re.compile(
        r"not supported|URL rejected|illegal format|The file does not exist"
        r"|denied you to change to the given directory"
    )
    # Auto's for a link no site claims, on a hunch: its server says whether it's a file
    probes = True
    options = (
        OptionSpec(
            "filename",
            "Filename",
            "text",
            "",
            placeholder="auto",
            # Not a path, and not "-" (curl's standard output)
            pattern=r"(?!\.{1,2}$|-$)[^/\\]+",
            help="Save under this name (lets interrupted downloads resume)",
            max_length=255,
        ),
        REFERER,
        FTP_TLS,
    )
    config = CONFIG
    retired = {"user_agent": ()}

    def release_notes(self, version: str) -> str | None:
        return f"https://curl.se/ch/{version}.html"

    # --- its config file --------------------------------------------------------------------------

    def configured(self, texts: Sequence[str]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for text in texts:
            for page in _PAGE.finditer(text):
                quoted = page[1] is not None
                found["referer"] = re.sub(r"\\(.)", r"\1", page[1]) if quoted else page[2]
            for required in _SSL_REQD.finditer(text):
                found["ftp_tls"] = "offered" if required[1] else "required"
        return found

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        # (dl-ui's curl, which goes as Firefox, and the system's: either may read it)
        for curl in filter(None, (look.CURL, find_binary(self.binary))):
            file = Secret("curlrc", text)
            code, said = await self.asked([curl, "-q", "-K", file, "--version"], read)
            if line := _TURNED_DOWN.search(said):
                return at_line(line[2], int(line[1]))
            if code:
                return said.splitlines()[0].removeprefix("curl: ")
        # A link of its own would be asked for with each download's; and what's before a "next", a
        # link too, without dl-ui's options, which come after it (its proxy, say). It has a link if
        # another "next" can follow it; and a "next" if none can, though a link came before it.
        for name, first, can in (
            ("url", (), True),
            ("next", ("--url", "http://a.example/"), False),
        ):
            argv = [curl, "-q", *first, "-K", Secret("curlrc", text), "--next", "--version"]
            if ((await self.asked(argv, read))[0] == 0) is can:
                lines = enumerate(text.split("\n"), 1)
                its = (n for n, line in lines if re.match(rf"[ \t]*(--)?{name}\b(?!-)", line))
                return at_line(f"option not supported in a config file: {name}", next(its, None))
        return None

    def beaten(self, text: str, limit: int | None = None) -> list[int]:
        """Those that name an option which comes again after it."""
        nowhere = Path("/nonexistent")
        ctx = RunContext("https://a.example/d?1", nowhere, nowhere, nowhere, None, limit=limit)
        argv, options = self.build_command(ctx.url, self.over({}), ctx), self.over({})
        ours = {arg[2:] for arg in argv[len(_start(options, ctx)) :] if arg.startswith("--")}
        names = [re.match(r"[ \t]*(?:--)?([\w-]+)", line) for line in text.split("\n")]
        return [n for n, name in enumerate(names, 1) if name and name[1] in {*ours, "proxy"}]

    # --- the links it's for -----------------------------------------------------------------------

    def score(self, url: str) -> int:
        """A link to a file (by its name): 100. Another web link no site's tool claims, or an FTP
        link but a folder's: 15, over yt-dlp's generic extractor (10), under open-dir for a
        folder's (20), on a hunch: its server says whether it's a file (``probe``)."""
        if is_direct_file_url(url):
            return 100
        return 15 if is_web_url(url) or (ftp(url) and not _folder(url)) else 1

    def on_a_hunch(self, url: str) -> bool:
        return self.score(url) == 15

    def takes(self, url: str) -> bool:
        return True

    async def probe(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Probed | None:
        """Whether a link no site claims is a file, as its server answers a HEAD request as the
        download would send it (where it turns that down, a GET of its first byte, cut short
        there: the answer's headers alone): a file if it says it's one to save
        (Content-Disposition), or if it isn't a web page, a feed or a stream's manifest or
        playlist; those are ``Unsuited`` (a page at a folder's link a "folder": open-dir lists it,
        if it's a listing). None if the server didn't say (no answer, an error). An FTP server,
        whether it has a file there (``_ftp_probe``)."""
        if ftp(url):
            return await self._ftp_probe(url, options, ctx, run)
        answer = _answer(await run(self._probe_command(url, options, ctx, get=False)))
        if _status(answer) >= 400:  # HEAD turned down (as some servers do): a GET, then
            answer = _answer(await run(self._probe_command(url, options, ctx, get=True)))
        if not answer or not 200 <= _status(answer) < 300:
            return None
        info, disposition = answer
        name = _served(disposition)
        if name or disposition.strip().lower().startswith("attachment"):
            return Probed(name)  # to be saved, whatever it is
        kind = str(info.get("content_type") or "").split(";")[0].strip().lower()
        if kind in _PAGES and _NAMES_ONE.search(urlsplit(url).path) and self._once_more(ctx):
            return await self.probe(url, options, ctx, run)
        if kind in _PAGES:
            try:
                at = urlsplit(str(info.get("url_effective") or url)).path or "/"
            except ValueError:
                at = ""
            if at.endswith("/"):
                raise Unsuited("A web page at a folder link, not a file", "folder")
            raise Unsuited("A web page, not a file")
        if kind in _XML or kind.endswith("+xml"):
            raise Unsuited("A feed or a manifest, not a file")
        if kind in _PLAYLISTS:
            raise Unsuited("A stream playlist, not a file")
        return Probed()

    async def _ftp_probe(
        self,
        url: str,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
    ) -> Probed | None:
        """Whether an FTP server has a file at a link: it says its size (``SIZE``); else if it
        has a folder there (it can go to it: ``CWD``), that's ``Unsuited`` ("folder": open-dir
        lists it). None if it has neither (it's not there), or didn't say."""
        for folder in (False, True):
            argv = [*_start(options, ctx), "-sS", "--head"]
            argv += ["--globoff", "--connect-timeout", "30", "--max-time", "60"]
            argv += [*protocols(url, options), "--write-out", f"{_RESULT}%{{json}}\n"]
            link = bare_url(url).rstrip("/") + ("/" if folder else "")
            out = await run([*argv, *credentials(url), *_asked_as(ctx), "--", link])
            said = [line[len(_RESULT) :] for line in out.splitlines() if line.startswith(_RESULT)]
            try:
                done = len(said) == 1 and json.loads(said[0]).get("exitcode") == 0
            except (ValueError, AttributeError):
                done = False
            if done and folder:
                raise Unsuited("A folder, not a file", "folder")
            if done and re.search(r"^Content-Length: \d+", out, re.M):
                return Probed()
        return None

    def _probe_command(
        self, url: str, options: dict[str, Any], ctx: RunContext, get: bool
    ) -> list[str]:
        """curl, asking the server of ``url`` what it is as the download would (``probe``):
        the headers of its answer, with no file written; ``get``: a GET of its first byte, cut
        short once the answer says there's more (exit code 63, its write-out written all the
        same)."""
        argv = [*_start(options, ctx, part=get), "-sS", "--location"]
        argv += ["--globoff", "--max-redirs", "10", "--connect-timeout", "30", "--max-time", "60"]
        argv += ["--proto", "=http,https", "--proto-redir", "=http,https", "-o", "/dev/null"]
        argv += ["--range", "0-0", "--max-filesize", "1"] if get else ["--head"]
        argv += ["--write-out", f"{_RESULT}%{{json}}\n{_RESULT}%header{{content-disposition}}\n"]
        return [*argv, *credentials(url), *_asked_as(ctx), "--", bare_url(url)]

    def parse_version(self, first_line: str) -> str:
        parts = first_line.split()  # "curl 8.14.1 (x86_64-pc-linux-gnu) libcurl/..."
        return parts[1] if len(parts) > 1 else first_line

    def output_name(self, url: str, options: dict[str, Any]) -> str | None:
        """The filename we pick up front, or None to let the server name it.

        A known name lets curl resume (``-C -``). curl can't combine resuming
        with ``-J`` (server-chosen names), so URLs without a file-like name
        are left to the server and restart from scratch on retry.
        """
        if options.get("filename"):
            return fit_name(options["filename"])
        name = url_basename(url)
        if name and (is_direct_file_url(url) or ftp(url)) and name not in (".", ".."):
            return fit_name(name)  # (an FTP server's names are its links')
        if not name:
            return "index.html"
        return None

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        return self.output_name(url, options) or url_basename(url) or None

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        folder = ctx.download_dir / host_folder(url)
        part = False
        name = self.output_name(url, options)
        if name:
            # The job's own file: a name no other file had when it first ran, kept (stats.output),
            # so that it never writes to another's (or a file already there) as if its own.
            # A job that wrote its file before names were kept (it knows whether its server
            # resumes) has the name as it was.
            own = ctx.last.get("output")
            if not (own and _named(own, name)):  # (none yet, or another name given on a retry)
                if own:
                    _unlink_empty(folder / own, ctx.download_dir)  # the old name's, if none came
                legacy = "ranges" in ctx.last and not own
                own = name if legacy else _claim(folder, name, ctx.download_dir)
                ctx.last["output"] = own  # kept for its next runs
            # Resume what's there, unless the server can't: then start over.
            resume = ctx.last.get("ranges") is not False
            part = resume and bool(size_in(str(folder / own), ctx.download_dir))
            saved = ["-o", own, *(["-C", "-"] if resume else [])]
        else:
            # Starting over: what the last run left keeps its own name, so that the file gets
            # the server's again (--no-clobber would add ".1").
            left = ctx.last.get("partial")
            if left and safefs.exists(Path(left), ctx.download_dir, safefs.LINKS):
                aside = Path(f"{left}.partial.{time.strftime('%Y%m%d-%H%M%S')}")
                safefs.rename(Path(left), aside, ctx.download_dir, safefs.LINKS)
            saved = ["-O", "-J", "--no-clobber", "--remove-on-error"]
        argv = _start(options, ctx, part, name or "")
        argv += "--fail --location --max-redirs 10 --retry 3 --connect-timeout 30".split()
        # A stalled transfer (no data for a minute) fails rather than hangs, and retries.
        argv += ["--speed-limit", "1", "--speed-time", "60"]
        argv += [*protocols(url, options), "--create-dirs", "--output-dir", str(folder)]
        argv += ["--write-out", f"\n{_said(ctx)}%{{json}}\n"]
        argv += ["-D", "-", "--suppress-connect-headers"]  # whether the server can resume
        argv += [*saved, *limit_rate(ctx)]
        return [*argv, *credentials(url), *_asked_as(ctx), "--", bare_url(url)]

    @staticmethod
    def _writing(state: JobState, ctx: RunContext) -> str | None:
        """The file curl is writing as -J names it (the server's name, else the link's, as
        it is), with --no-clobber's number if any: the one its process has open in the folder
        (another job's of the same name may be written to at the same time); where that can't
        be seen (no /proc), of those, the one written to just now."""
        name = state.notes.get("served") or urlsplit(ctx.url).path.rsplit("/", 1)[-1]
        folder = ctx.download_dir / host_folder(ctx.url)
        if state.pid and (open_ := _open_in(state.pid, folder)) is not None:
            return open_ or None
        paths = [folder / name, *(folder / f"{name}.{n}" for n in range(1, 101))] if name else []
        fresh = [(path.stat().st_mtime, path) for path in paths if path.is_file()]
        fresh = [(when, path) for when, path in fresh if time.time() - when < 5]
        return str(max(fresh)[1]) if fresh else None

    def resumable(self, url: str, options: dict[str, Any], stats: dict[str, Any]) -> bool | None:
        # A name the server gives can't resume (-J); one known up front, if the server can.
        return stats.get("ranges") if self.output_name(url, options) else False

    def streams(self, item: Item) -> bool:
        """A video that is not downloaded, streamed from the job's link (``file_source``)."""
        return not item.done and os.path.splitext(item.name)[1][1:].lower() in _VIDEOS

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """Its file, at its link, part by part: from the page its run names (its Referer),
        through the protocols it takes, with the link's credentials."""
        if item.key != ctx.url:
            return None
        page, url = options.get("referer"), ctx.url
        own = (*(protocols(url, options) if ftp(url) else ()), *credentials(url))
        return Media(bare_url(url), {"Referer": page} if page else {}, args=own)

    @staticmethod
    def _page_instead(name: str, state: JobState, ctx: RunContext) -> bool:
        """Whether what its server sent (its last answer) is a web page by its word, where the
        file it's saved as is none (``opendir_run.page_instead``), nor what its link names, as far
        as Firefox was told."""
        if _NAMES_ONE.search(urlsplit(ctx.url).path) and not as_itself(ctx):
            name = "a.file"
        return page_instead(name, state.notes.get("type"), state.notes.get("disposed", ""))

    @staticmethod
    def _undone(path: str, at: str, state: JobState, ctx: RunContext) -> bool:
        """Whether the file saved at ``path`` was compressed itself, and curl undid that: its
        server says such are compressed as they're sent, and neither the link nor a name given to
        it told curl what it is (``look.curl``); the link it led to does (``at``), or the server's
        name for it."""
        packed = is_packed(path)
        given = packed and os.path.basename(path) == ctx.last.get("output")
        if as_itself(ctx) or is_packed(urlsplit(ctx.url).path) or given:
            return False
        return bool(state.notes.get("encoded")) and (packed or is_packed(urlsplit(at).path))

    def _got_a_page(self, state: JobState, ctx: RunContext) -> bool:
        """Whether the run got a web page in its file's place: what it saved of it goes, and what
        there is of the file from before stays as it was."""
        if page := state.notes.get("page"):
            with contextlib.suppress(OSError):
                safefs.unlink(Path(page), ctx.download_dir, safefs.LINKS)
            state.update(output=None, partial=None)
            return True
        # Its rest was asked for, but the server sent a page, from its start: curl gave up
        own = ctx.last.get("output")
        if (
            own
            and state.notes.get("cut")
            and state.notes.get("status") == 200
            and self._page_instead(own, state, ctx)
        ):
            state.update(ranges=ctx.last.get("ranges"))
            return True
        return False

    @staticmethod
    def _once_more(ctx: RunContext) -> bool:
        """Whether a site that Firefox didn't get its file from is asked for it once more, as curl
        itself: some give a browser a page (its download, in a moment), and curl the file."""
        if as_itself(ctx):
            return False
        safefs.write(ctx.job_dir / _ITSELF, ctx.job_dir, "")
        return True

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        if self._got_a_page(state, ctx):
            if self._once_more(ctx):
                return Outcome(ok=False, error=A_PAGE, again=True)
            return Outcome(ok=False, error=A_PAGE, permanent=True, page=True)
        if state.notes.get("packed") and self._once_more(ctx):
            state.update(partial=None)
            return Outcome(ok=False, again=True)
        outcome = super().finish(returncode, state, ctx)
        # The run's own file (ctx.last's, as it began): kept for its next runs, empty or
        # not, but a download that fails for good with none of the file gives it up.
        own = ctx.last.get("output")
        folder = ctx.download_dir / host_folder(ctx.url)
        if (
            not outcome.ok
            and outcome.permanent
            and own
            and _unlink_empty(folder / own, ctx.download_dir)
        ):
            state.update(output=None)
        return outcome

    def adopt(
        self, url: str, options: dict[str, Any], paths: list[str], stats: dict[str, Any]
    ) -> dict[str, Any]:
        """Its file of a removed download of the link, unfinished: its own, carried on (``-C
        -``), as a name it would have (numbered or not), in the folder it saves to; unless it has
        one of its own already."""
        name = self.output_name(url, options)
        if not name or stats.get("output"):
            return {}
        for path in paths:
            folder, own = os.path.split(path)
            if os.path.basename(folder) == host_folder(url) and _named(own, name):
                return {"output": own, "partial": path}
        return {}

    def removed(self, url: str, stats: dict[str, Any], download_dir: Path) -> None:
        if own := stats.get("output"):  # the name it claimed, if none of the file came
            _unlink_empty(download_dir / host_folder(url) / own, download_dir)

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """The file it was writing, unfinished (``partial``, none once it's saved), and those
        that starting over set aside (``<file>.partial.<when>``)."""
        if not isinstance(left := stats.get("partial"), str) or not os.path.isabs(left):
            return {}
        if left in ctx.files:  # (saved: never held as unfinished)
            return {}
        folder, name = os.path.split(left)  # (in the downloads alone)
        found = [left] if safefs.is_file(Path(left), ctx.download_dir) else []
        with contextlib.suppress(OSError):
            listed = safefs.listed(Path(folder), ctx.download_dir) or {}
            found += [os.path.join(folder, n) for n in sorted(listed) if _aside(name, n)]
        return {ctx.url: found} if found else {}

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if stream == "out" and line.startswith(said := _said(ctx)):
            try:
                info = json.loads(line[len(said) :])
            except ValueError:
                return True
            path = info.get("filename_effective")
            code = info.get("http_code")
            state.update(http_code=code)
            by = "FTP" if ftp(ctx.url) else "HTTP"  # (an FTP server's reply's code)
            folder = os.path.normpath(ctx.download_dir / host_folder(ctx.url))
            if isinstance(path, str) and path and info.get("exitcode", 0) == 0:
                # curl reports -J names relative to --output-dir
                path = os.path.normpath(os.path.join(folder, path))
                if os.path.dirname(path) != folder:  # (its file is in its folder, or none is)
                    return f"[curl] not the download's file: {path}"
                if self._page_instead(path, state, ctx) and starts_page(_head(path, ctx)):
                    state.notes["page"] = path
                    return f"[curl] a web page, not the file: {path} discarded"
                if self._undone(path, str(info.get("url_effective") or ""), state, ctx):
                    state.notes["packed"] = True
                    safefs.unlink(Path(path), ctx.download_dir, safefs.LINKS)
                    return (
                        f"[curl] {path} arrived decompressed: downloading it again without "
                        "decompression"
                    )
                # Finished: the meter's last line may come after this (its own stream), and
                # takes it for the file being written no more
                if "ranges" in state.notes:
                    state.update(ranges=state.notes.pop("ranges"))
                state.update(partial=None)
                state.add_file(path)
                state.set_title(os.path.basename(path))
                size = info.get("size_download", 0)
                return f"[curl] saved {path} · {by} {code} · {size} bytes this attempt"
            return f"[curl] {by} {code}"
        if stream == "out":  # the response headers (-D -), an FTP server's replies
            if match := _STATUS.match(line):  # each response's: a redirect's, then the file's
                state.notes["ranges"] = match[1] == "206"  # a part, as asked: it resumes
                state.notes["offset"] = 0
                state.notes["status"] = int(match[1])
                state.notes |= {"type": "", "disposed": "", "encoded": False}
            elif _RANGES.match(line):
                state.notes["ranges"] = True
            elif _ENCODED.match(line):  # compressed as it's sent: its parts are, or aren't, sent
                state.notes["ranges"] = state.notes.get("ranges") or None
                state.notes["encoded"] = True
            elif match := _PART.match(line):  # resumed: the file has what comes before
                state.notes["offset"] = int(match[1])
            elif match := _TYPE.match(line):
                state.notes["type"] = match[1]
            elif match := _DISPOSED.match(line):
                state.notes["disposed"] = match[1]
                if named := _DISPOSITION.match(line):  # the first names it
                    served = re.split(r"[/\\]", next(filter(None, named.groups()), ""))[-1]
                    state.notes.setdefault("served", served.strip())
            elif ftp(ctx.url) and (match := _FTP_RESUMED.match(line)):  # (REST: the rest of it)
                state.notes["offset"] = int(match[1])
            elif ftp(ctx.url) and _FTP_COMING.match(line):  # (it resumes, unless it can't: 31)
                state.notes["ranges"] = True
                state.notes.setdefault("offset", 0)
            return True
        if match := _meter(line):
            if state.notes.get("status", 200) >= 400:  # an error's page, not the file
                return True
            # Of this transfer, which a resumed download's file adds to: of all of the file.
            total, done = _size(match["total"]), _size(match["recv"])
            offset = state.notes.get("offset", 0)
            # The file is coming: its response said whether the server sends a part.
            told = done and "ranges" in state.notes
            if told:
                state.update(ranges=state.notes.pop("ranges"), partial=self._writing(state, ctx))
            if total:
                state.set_progress(100 * (offset + done) / (offset + total))
            state.update(
                stage="downloading",
                bytes_done=offset + done,
                bytes_total=offset + total if total else None,
                speed=_size(match["speed"]),
                eta=_seconds(match["t_left"]),
            )
            if told and state.stats["ranges"] is False:
                return "[curl] the server cannot resume downloads: pausing restarts this one"
            return True
        if "% Total" in line or line.lstrip().startswith("Dload") or line.startswith(SSL_WARNING):
            return True  # meter header (or TLS as asked)
        if match := _RETRYING.search(line):  # its server is busy, say: curl tries again
            busy = (state.notes.get("status") or 0) >= 400
            state.step(SERVER_BUSY if busy else NO_ANSWER, int(match[1]))
            return None
        if match := _CURL_ERROR.search(line):
            state.add_error(match[2])
            # It can't resume after all (FTP's REST: 31; a part bigger than its file: 36): the
            # next try starts over
            if match[1] in ("31", "33", "36"):
                state.notes["cut"] = True
                state.update(ranges=False)
            # Compressed in a way it doesn't know (a server's mistake: "aws-chunked", say)
            state.notes["packed"] = match[1] == "61"
        return None
