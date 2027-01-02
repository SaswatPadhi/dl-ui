"""A file host's file, downloaded once dl-ui's browser has got as far as the request for it: as that
Firefox would have, by curl_cffi, which is curl saying hello as Firefox does, with the headers that
Firefox had ready (and what goes with them over HTTP/2: ``look``). So the host sees the same browser
go on.

    python filehost_run.py SPEC

dl-ui runs it in the job's jail, for ``filehost``. SPEC is JSON, in memory alone (the link's cookies
are in it, and the profile's password):

- ``url``, ``headers`` (in their order) and ``body``: the request; a form's fields, which it sends
  (null: a plain one)
- ``impersonate`` and ``curves``: how that Firefox says hello
- ``proxy``: the profile's; null for Direct
- ``folder``: where the file goes, as ``<name>``; ``<name>.<tag>.part`` till it's whole
- ``name``: what to call it; null: what its host does, or else what ``title`` says
- ``id``: its link's ID, added as ``[ID]`` before the extension (or ``<name>_<ID>.id`` beside an
  archive); null for none
- ``resume``: whether to carry on from what's there; ``limit``: bytes per second, at most (or null)

A line that starts with NOTE is its own, JSON after it:

- ``{"file": path, "had": 0, "size": 1000, "ranges": true}``: the file comes, to that part
- ``{"got": 500, "speed": 100}``: twice a second
- ``{"checked": 1048576, "ignored": 0, "replaced": 65483}``: the end of the partial file, compared
  with the same bytes sent again: how many wrong ones the host sent first (ignored), and how many
  the partial file ended with (replaced)
- ``{"mismatch": 1048576, "restart": false}``: none of the bytes compared match. They are dropped,
  and those before them are compared next (``restart``: the whole file is requested instead)
- ``{"anew": true}``: its host sent another part of it than the rest: all of it is asked for
- ``{"done": path}``
- ``{"dead": why}``: the link isn't one of a file (any more); it takes another
- ``{"failed": why}``: anything else; the link may do yet
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import html
import json
import os
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, unquote, unquote_to_bytes, urljoin, urlsplit

from curl_cffi import Curl, CurlError, CurlHttpVersion, CurlOpt

from dlui.downloaders import ids
from dlui.filehosts.relay_run import known, local

NOTE = "[dlui-filehost] "
DONE, FAILED, DEAD = 0, 1, 3  # exit codes

_STOP = 0xFFFFFFFF  # what a callback answers for curl to stop (CURL_WRITEFUNC_ERROR)
_HOPS = 10  # redirects, at most
_BUSY = frozenset({408, 425, 429, 500, 502, 503, 504})  # answers that may be others in a while
_PAGES = frozenset({"text/html", "application/xhtml+xml", "application/json"})
_SAID = 1 << 16  # bytes of a page that comes instead of the file, to say what it says
_READING = 15  # seconds that such a page is read for, at most
_SHORT = 4096  # a plain text no longer than that is a word of the host's, not a file
_OVERLAP = 1 << 20  # bytes requested again when resuming, to compare with the partial file's end
_CHECKS = 3  # overlaps compared, each further back, before the download restarts from byte 0
_MATCH = 1 << 16  # consecutive equal bytes that count as a match
_PORTS = {"http": ":80", "https": ":443"}  # that go without saying
# What Firefox says over https alone
_SECURE = frozenset({"sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user"})


class Dead(Exception):
    """The link isn't a file's, or not any more."""


class Failed(Exception):
    """It couldn't be downloaded, this time."""


class Mismatch(Exception):
    """The end of the partial file does not match what the host sends."""


class Answer:
    """What the host answers, as its headers say."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.headers: dict[str, str] = {}

    def add(self, line: bytes) -> None:
        name, _, value = line.partition(b":")
        name, value = name.strip().lower(), value.strip()
        if name == b"location":  # (a space, say, is taken for what it should be, as by Firefox)
            value = re.sub(rb"[^!-~]", lambda found: b"%%%02X" % ord(found[0]), value)
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            text = value.decode("latin-1")
        self.headers.setdefault(name.decode("latin-1"), text)

    @property
    def onward(self) -> str | None:
        """Where it sends one on to."""
        moved = self.status in (301, 302, 303, 307, 308)
        return self.headers.get("location") if moved else None

    @property
    def length(self) -> int | None:
        """How much comes, where what's written is as long as what's sent."""
        text = self.headers.get("content-length", "")
        return int(text) if text.isdigit() and not self.headers.get("content-encoding") else None

    @property
    def from_(self) -> int | None:
        """Where the part sent starts (206), and its last byte, and the whole's size (416:
        ``*/1000``)."""
        found = re.match(r"bytes\s+(\d+)-", self.headers.get("content-range", ""))
        return int(found[1]) if found else None

    @property
    def to(self) -> int | None:
        found = re.match(r"bytes\s+\d+-(\d+)", self.headers.get("content-range", ""))
        return int(found[1]) if found else None

    @property
    def whole(self) -> int | None:
        found = re.search(r"/(\d+)\s*$", self.headers.get("content-range", ""))
        return int(found[1]) if found else None

    @property
    def is_file(self) -> bool:
        """Whether it's a file, not a page (or a word) that comes instead."""
        if self.headers.get("content-disposition", "").lower().startswith("attachment"):
            return True
        kind = self.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind == "text/plain" and self.length is not None and self.length <= _SHORT:
            return False
        return kind not in _PAGES

    @property
    def name(self) -> str | None:
        """What the host calls the file."""
        said = self.headers.get("content-disposition", "")
        if found := re.search(r";\s*filename\*\s*=\s*([\w-]+)'[^']*'([^;]+)", said, re.I):
            try:
                return unquote_to_bytes(found[2].strip().strip('"')).decode(found[1])
            except (LookupError, UnicodeDecodeError):
                pass
        found = re.search(r";\s*filename\s*=\s*(?:\"((?:[^\"\\]|\\.)*)\"|([^;]+))", said, re.I)
        if not found:
            return None
        return re.sub(r"\\(.)", r"\1", found[1]) if found[1] is not None else found[2].strip()


def safe_name(text: str | None) -> str | None:
    """A file's name out of what a host, or a link, calls it: never a path, nor hidden, and short
    enough for a disk; None if there's nothing of it."""
    name = re.split(r"[/\\]", text or "")[-1]
    name = re.sub(r"^[\s.]+|\s+$", "", re.sub(r"[\x00-\x1f\x7f]", "", name))
    if len(name.encode()) <= 200:
        return name or None
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, ext = name, ""
    end = f".{ext}" if ext else ""
    return stem.encode()[: 200 - len(end.encode())].decode("utf-8", "ignore") + end


def numbered(name: str, n: int) -> str:
    """``name`` with " (n)" before its extension: "a (1).tar.gz" of "a.tar.gz"."""
    found = re.search(r"\.tar\.[a-z0-9]{1,5}$", name, re.I) or re.search(
        r"(?<=.)\.[^.]{1,10}$", name
    )
    stem, ext = (name[: found.start()], found[0]) if found else (name, "")
    return f"{stem} ({n}){ext}"


def _in_short(said: str) -> str:
    """What curl_cffi says went wrong, as curl does: "curl: (18) …"."""
    return re.sub(r"^Failed to perform, |\s*See https?://\S+.*", "", said, flags=re.S)


def says(page: bytes, status: int) -> str:
    """What a page that came instead of the file says, in short."""
    text = page.decode("utf-8", "replace")
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    unseen = r"<(script|style)\b.*?</\1>|<[^>]*>"
    words = title[1] if title else re.sub(unseen, " ", text, flags=re.I | re.S)
    said = " ".join(html.unescape(words).split())[:200]
    answered = "" if status == 200 else f"HTTP {status}"
    return ": ".join(filter(None, (answered, said))) or "an empty page"


_noting = threading.Lock()


def note(**what: Any) -> None:
    line = f"{NOTE}{json.dumps(what, ensure_ascii=False)}\n"
    with _noting:  # (two threads have something to say)
        sys.stdout.write(line)
        sys.stdout.flush()


class Download:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.folder = Path(spec["folder"])
        self.end = f".{spec['tag']}.part"
        self.part = self._there()
        self.mismatches = 0
        self._resume_at(self._size() if spec["resume"] else 0)
        self.resumes = True  # its host sends the rest of a file, asked for that
        self.refused = 0  # the first byte of a part that it didn't send
        self.out: int | None = None  # the part, open
        self.body: bytes | None = None  # what's sent
        self.curl: Curl | None = None  # as it asks
        self.answer: Answer | None = None
        self.page = b""  # what came instead of the file
        self.heard = 0.0  # when the answer began
        self.enough = False  # its head has said all there is to it
        self.trouble: Exception | None = None  # as a callback found it
        self.told = threading.Event()  # (no more to tell of how far it is)

    def _there(self) -> Path | None:
        """What a run before left of the file: the most of it, if more than one did."""
        try:
            left = [p for p in self.folder.iterdir() if p.name.endswith(self.end)]
        except OSError:
            return None
        files = [p for p in left if p.is_file() and not p.is_symlink()]
        return max(files, key=lambda p: p.stat().st_size, default=None)

    def _size(self) -> int:
        return self.part.stat().st_size if self.part else 0

    def _resume_at(self, had: int) -> None:
        """Keep the first ``had`` bytes of the partial file, and request the file from ``_OVERLAP``
        bytes before their end (from its start, if there are fewer; so of too few to compare, none
        is kept)."""
        had = had if had >= _MATCH else 0
        self.start = max(had - _OVERLAP, 0)  # the first byte requested
        self.had = had  # bytes of the partial file kept
        self.overlap = bytearray()  # bytes received again, from ``start`` up to ``had``
        self.got = 0  # bytes received, from ``start`` on

    def _step_back(self) -> None:
        """Drop the bytes that do not match the host's, to compare those before them next. After
        ``_CHECKS`` mismatches, drop them all."""
        assert self.part
        self.mismatches += 1
        compared = self.had - self.start
        self._resume_at(self.start if self.mismatches < _CHECKS else 0)
        note(mismatch=compared, restart=not self.had)
        if self.out is not None:
            os.close(self.out)
            self.out = None
        os.truncate(self.part, self.had)

    def run(self) -> int:
        teller = threading.Thread(target=self._tell, daemon=True)
        teller.start()
        try:
            code, last = DONE, {"done": str(self._get())}
        except Dead as exc:
            code, last = DEAD, {"dead": str(exc)}
        except (Failed, OSError) as exc:
            code, last = FAILED, {"failed": getattr(exc, "strerror", None) or str(exc)}
        finally:
            self.told.set()
            teller.join()
            if self.out is not None:
                os.close(self.out)
        note(**last)
        return code

    def _get(self) -> Path:
        url, headers = self.spec["url"], self.spec["headers"]
        if self.spec["body"] is not None:
            self.body = self.spec["body"].encode()
        for _ in range(_HOPS):
            place(url, out=self.spec["proxy"] is not None)
            try:
                answer = self._ask(url, headers)
            except Mismatch:
                self._step_back()
                continue
            if onward := answer.onward:
                if self.body is not None and answer.status not in (307, 308):
                    self.body, headers = None, plain(headers)  # (a form's answer: looked at)
                url, headers = sent_on(url, headers, onward)
            elif self._not_the_rest(answer):
                self.resumes, self.refused = False, self.start
                note(anew=True)
                self._resume_at(0)
            else:
                return self._finish()
        raise Dead("redirect loop")

    # --- a request --------------------------------------------------------------------------------

    def _ask(self, url: str, headers: list[list[str]]) -> Answer:
        self.answer, self.page, self.trouble, self.enough = None, b"", None, False
        lines = [(name, value) for name, value in headers if name.lower() != "range"]
        if self.start:  # (before Firefox's own last one)
            lines.insert(-1, ("Range", f"bytes={self.start}-"))
        curl = self.curl = Curl()
        try:
            self._set(curl, url, lines)
            curl.perform()
        except CurlError as exc:
            if self.trouble is None and not self.page and not self.enough:
                raise Failed(_in_short(str(exc))) from None
        finally:
            self.curl = None
            curl.close()
        if self.trouble:
            raise self.trouble
        if (answer := self.answer) is None:
            raise Failed("no response")
        if (
            self.start and answer.status == 416
        ):  # (the partial file is longer than the file; or not)
            self.refused = self.start
            raise Mismatch
        if answer.onward or self._not_the_rest(answer):
            return answer
        if self.out is None and (self.page or not self._file_comes(answer)):
            why = says(self.page, answer.status)
            raise (Failed if answer.status in _BUSY else Dead)(f"no file came: {why}")
        if self.out is None:  # (an empty one)
            self._begin(answer)
        if answer.whole and self.start + self.got < answer.whole:
            raise Failed("the host sent only part of the rest of the file")
        if len(self.overlap) < self.had - self.start:  # (the file ends before the partial one)
            self._compare()
        return answer

    def _not_the_rest(self, answer: Answer) -> bool:
        """Whether the rest of what's there was asked for, and it's neither that nor all of the
        file: there's no more (416), or a part from elsewhere, or that doesn't say from where, or
        with nothing of the rest in it."""
        to, whole = answer.to, answer.whole
        nothing = to is not None and whole is not None and to < self.had and to + 1 < whole
        elsewhere = answer.status == 206 and (answer.from_ != self.start or nothing)
        return bool(self.start) and (elsewhere or answer.status == 416)

    @staticmethod
    def _file_comes(answer: Answer) -> bool:
        return answer.status in (200, 206) and answer.is_file

    def _set(self, curl: Curl, url: str, lines: list[tuple[str, str]]) -> None:
        spec = self.spec
        if curl.impersonate(spec["impersonate"], default_headers=False):
            raise Failed(f"curl_cffi does not support {spec['impersonate']!r}: update dl-ui")
        if spec["curves"]:
            curl.setopt(CurlOpt.SSL_EC_CURVES, spec["curves"].encode())
        curl.setopt(CurlOpt.URL, url.encode())
        curl.setopt(CurlOpt.PATH_AS_IS, 1)
        curl.setopt(CurlOpt.PROTOCOLS_STR, b"http,https")
        curl.setopt(CurlOpt.FOLLOWLOCATION, 0)  # (``sent_on``)
        sent = [f"{name}: {value}" if value else f"{name};" for name, value in lines]
        curl.setopt(CurlOpt.HTTPHEADER, [line.encode() for line in sent])
        curl.setopt(CurlOpt.HTTPHEADER_ORDER, ",".join(name for name, _ in lines).encode())
        if self.body is not None:
            curl.setopt(CurlOpt.POSTFIELDS, self.body)
            curl.setopt(CurlOpt.POSTFIELDSIZE, len(self.body))
        # What's packed comes unpacked, as in a browser (the header itself is the one given)
        asked = next((v for n, v in lines if n.lower() == "accept-encoding"), "")
        curl.setopt(CurlOpt.ACCEPT_ENCODING, asked.encode())
        if urlsplit(url).scheme.lower() == "http":  # (else it offers HTTP/2, as Firefox doesn't)
            curl.setopt(CurlOpt.HTTP_VERSION, int(CurlHttpVersion.V1_1))
        proxy = spec["proxy"] or ""  # (none: nor one out of the environment)
        curl.setopt(CurlOpt.PROXY, proxy.encode())
        curl.setopt(CurlOpt.NOPROXY, b"")
        if proxy.startswith("http"):  # (always through a tunnel, as the browser's: ``relay_run``)
            curl.setopt(CurlOpt.HTTPPROXYTUNNEL, 1)
            curl.setopt(CurlOpt.SUPPRESS_CONNECT_HEADERS, 1)
        curl.setopt(CurlOpt.CONNECTTIMEOUT, 30)
        # Nothing for a minute: given up on, not waited for
        curl.setopt(CurlOpt.LOW_SPEED_LIMIT, 1)
        curl.setopt(CurlOpt.LOW_SPEED_TIME, 60)
        if spec["limit"]:
            curl.setopt(CurlOpt.MAX_RECV_SPEED_LARGE, int(spec["limit"]))
        curl.setopt(CurlOpt.BUFFERSIZE, 1 << 18)
        curl.setopt(CurlOpt.HEADERFUNCTION, self._header)
        curl.setopt(CurlOpt.WRITEFUNCTION, self._body)

    def _header(self, line: bytes) -> int:
        """A line of the answer's head."""
        text = line.strip()
        if text.startswith(b"HTTP/") and (found := re.match(rb"HTTP/\S+\s+(\d{3})", text)):
            self.answer, self.heard = Answer(int(found[1])), time.monotonic()
        elif text and self.answer:
            self.answer.add(text)
        return len(line)

    def _body(self, data: bytes) -> int:
        """Some of what comes: the file, or else a page, or nothing that matters (which isn't waited
        for: a host needn't ever come to its end)."""
        came = len(data)
        try:
            assert self.answer
            if self.out is None:
                if self.answer.onward or self._not_the_rest(self.answer):
                    self.enough = True
                    return _STOP
                if not self._file_comes(self.answer):
                    self.page += data[:_SAID]
                    late = time.monotonic() - self.heard > _READING
                    return _STOP if late or len(self.page) >= _SAID else len(data)
                self._begin(self.answer)
            self.got += len(data)
            if missing := self.had - self.start - len(self.overlap):
                self.overlap += data[:missing]
                data = data[missing:]
                if len(self.overlap) == self.had - self.start:
                    self._compare()
            self._write(data)
        except (Dead, Failed, Mismatch, OSError) as exc:
            self.trouble = exc
            return _STOP
        return came  # (all of it: less is an error to curl)

    # --- the file ---------------------------------------------------------------------------------

    def _begin(self, answer: Answer) -> None:
        """The file comes: to a part of its own, after what's there of it or anew."""
        if self.curl:
            self.curl.setopt(CurlOpt.VERBOSE, 0)  # (it'd say each piece of it)
        ranges = answer.status == 206 or answer.headers.get("accept-ranges", "").lower() == "bytes"
        if self.start and answer.status != 206:  # (all of it is sent again)
            self.refused = self.start
            self._resume_at(0)
            ranges = False
        if self.part is None:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.part = self._named(answer)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        self.out = os.open(self.part, flags, 0o666)
        os.ftruncate(self.out, self.had)
        size = None if answer.length is None else self.start + answer.length
        # (it wouldn't send a part that the file has: so none, whatever its server says)
        refused = not self.start and 0 < self.refused < (size or 0)
        ranges = ranges and self.resumes and not refused
        note(file=str(self.part), had=self.had, size=size, ranges=ranges, refused=refused)

    def _write(self, data: bytes) -> None:
        assert self.out is not None
        view = memoryview(data)
        while view:
            view = view[os.write(self.out, view) :]

    def _compare(self) -> None:
        """Compare the end of the partial file with the same bytes as the host sends them now, and
        correct it. Where a download breaks off, the host may send a block from another place in
        the file: as the last one of the old connection, or as the first one of the new. From the
        first ``_MATCH`` equal bytes on, what the host sends is right."""
        assert self.out is not None
        new, old = bytes(self.overlap), os.pread(self.out, self.had - self.start, self.start)
        places = range(0, len(new) - _MATCH + 1, 4096)
        match = next((n for n in places if new[n : n + _MATCH] == old[n : n + _MATCH]), None)
        if match is None:
            raise Mismatch
        same = next((n for n in range(match, len(new)) if new[n] != old[n]), len(new))
        if same < len(old):
            os.ftruncate(self.out, self.start + same)
            self._write(new[same:])
        ignored = match if new[:match] != old[:match] else 0
        note(checked=len(old), ignored=ignored, replaced=len(old) - same)

    def _named(self, answer: Answer) -> Path:
        spec = self.spec
        link = unquote(urlsplit(spec["url"]).path)
        names = (spec["name"], answer.name, spec["title"], link)
        name = next(filter(None, map(safe_name, names)), "download")
        if its := spec.get("id"):
            name = ids.named(name, its)
        return self.folder / f"{name}{self.end}"

    def _finish(self) -> Path:
        """The whole file, named as it should be, never over another."""
        assert self.part
        name = self.part.name.removesuffix(self.end)
        for n in range(1000):
            path = self.folder / (numbered(name, n) if n else name)
            try:
                rename_new(self.part, path)
            except FileExistsError:
                continue
            if (its := self.spec.get("id")) and ids.archive(path.name):
                with contextlib.suppress(OSError), open(ids.beside(str(path), its), "ab"):
                    pass
            return path
        raise Failed(f"no free file name for {name}")

    def _tell(self) -> None:
        """How far it is, twice a second, and how fast over the last few."""
        seen: deque[tuple[float, int]] = deque(maxlen=10)
        while not self.told.wait(0.5):
            if self.out is None:
                continue
            seen.append((time.monotonic(), self.got))
            (since, before), (now, got) = seen[0], seen[-1]
            speed = round((got - before) / (now - since)) if now > since else 0
            note(got=max(self.had, self.start + got), speed=max(speed, 0))


def plain(headers: list[list[str]]) -> list[list[str]]:
    """A form's headers without those of what it sends."""
    form = ("content-type", "content-length", "origin")
    return [pair for pair in headers if pair[0].lower() not in form]


def place(url: str, out: bool = False) -> SplitResult:
    """Where a link leads. Nowhere, and it's dead; and so it is (``out``) if that's a local network,
    which would be the proxy's (with none, a jail keeps it off this one's)."""
    try:
        parts = urlsplit(url)
        host = known(parts.hostname or "") if parts.scheme in _PORTS else None
    except ValueError:  # ("http://[", say)
        host = None
    if host is None:
        raise Dead("the link does not lead to a file")
    if out and local(host):
        raise Dead("the link leads to a local address")
    return parts


def named(parts: SplitResult) -> str:
    """A link's host, as a request for it says it."""
    return parts.netloc.rpartition("@")[2].lower().removesuffix(_PORTS[parts.scheme])


def sent_on(url: str, headers: list[list[str]], onward: str) -> tuple[str, list[list[str]]]:
    """A request sent on, as Firefox goes there. Another host gets no cookies of the first's, and
    of the page it comes from, no more than its host. Over http, nothing's said that was for https
    alone: the cookies among it, as only Firefox knows which of them may be."""
    try:
        to = urljoin(url, onward)
    except ValueError:
        to = ""
    here, there = place(url), place(to)
    if (here.scheme, named(here)) == (there.scheme, named(there)):
        return to, headers
    said = {name.lower(): value for name, value in headers}
    try:
        page = urlsplit(said.get("referer", ""))
    except ValueError:  # (not one: said no further)
        page = urlsplit("")
    changed = {"host": named(there), "referer": f"{page.scheme}://{page.netloc}/"}
    left = {"authorization"} | ({"referer"} if page.scheme not in _PORTS else set())
    if here.hostname != there.hostname or (here.scheme, there.scheme) == ("https", "http"):
        left.add("cookie")
    if there.scheme == "http":
        changed["accept-encoding"] = "gzip, deflate"
        left |= _SECURE
        if page.scheme == "https":
            left.add("referer")
    if said.get("sec-fetch-site") in ("same-origin", "same-site"):  # (else it stays what it was)
        sites = [(at.scheme, str(at.hostname).split(".")[-2:]) for at in (here, there)]
        changed["sec-fetch-site"] = "same-site" if sites[0] == sites[1] else "cross-site"
    kept = [pair for pair in headers if pair[0].lower() not in left]
    return to, [[name, changed.get(name.lower(), value)] for name, value in kept]


# --- a rename that never replaces ---------------------------------------------------------------

_renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
_CANT = frozenset({errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})


def rename_new(source: Path, dest: Path) -> None:
    """Rename a file, never over one there (FileExistsError): by the system's word (renameat2's
    RENAME_NOREPLACE), else looked for first (a file system that can't be asked that)."""
    if _renameat2 is not None:
        here = ctypes.c_int(-100)  # (AT_FDCWD: the paths are whole)
        old, new = (ctypes.c_char_p(os.fsencode(path)) for path in (source, dest))
        if _renameat2(here, old, here, new, ctypes.c_uint(1)) == 0:
            return
        code = ctypes.get_errno()
        if code not in _CANT:
            raise OSError(code, os.strerror(code), str(dest))
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dest))
    source.rename(dest)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    with open(sys.argv[1], encoding="utf-8") as given:
        order = json.load(given)
    sys.exit(Download(order).run())
