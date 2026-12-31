"""The ID that a link's site knows it by, for the names of what's downloaded from it, as yt-dlp's
and gallery-dl's have it: a shared folder's ("Photos [AbCdEfGh]"), or a single file's ("video
[AbCdEfGh].mp4"). So two shares of one name keep apart, a file that's there already is told by its
name alone, and where one came from can be found again. Never a link's key, or its password.

A single archive, or a part of one, keeps its name, as its other parts are found by it: its ID is in
the name of an empty file beside it ("film.part2.rar_AbCdEfGh.id").
"""

from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import unquote, urlsplit

from dlui.downloaders.megatools_run import link_id

# Where links to what's shared on these sites have it (in all of the groups, where it's in several
# parts), in their path and what's after "?"; and ``part``, in a link to something in a share that
# has no ID of its own. They're the sites that cyberdrop-dl is best at (``auto.BEST``).
_SITES = tuple(
    (tuple(f".{site}" for site in sites.split()), re.compile(where, re.ASCII))
    for sites, where in (
        ("dropbox.com", r"/(?:scl/f[io]|sh?)/(\w{8,})(?:/[\w-]+(?P<part>/[^?]+))?"),
        ("drive.google.com docs.google.com", r"/(?:d|folders)/([\w-]{10,})"),
        ("drive.google.com drive.usercontent.google.com", r"[?&]id=([\w-]{10,})"),
        ("photos.google.com", r".*/(?:share|album|photo)/([\w-]{10,})"),
        ("photos.app.goo.gl k00.fr buzzheavier.com bzzhr.co send.now", r"^/(\w{4,})"),
        ("1drv.ms", r"^/\w/(?:c/(\w+)/)?([\w!-]+)"),
        ("onedrive.live.com", r"[?&](?:res)?id=([\w!-]{4,})"),
        ("box.com", r"(?:/s/|[?&]sh=)(\w{8,})(?:/(?:file|folder)/(\d+))?"),
        ("pcloud.com pcloud.link pc.cd", r"[?&]code=(\w{8,})|^/(\w{4,})(?:\?|$)"),
        ("disk.yandex.com disk.yandex.ru yadi.sk", r"^/[di]/([\w-]{8,})(?P<part>/[^?]+)?"),
        ("cloud.mail.ru", r"^/public/(\w+)/(\w+)(?P<part>/[^?]+)?"),
        ("mediafire.com", r"^/(?:file|folder|view|download|file_premium)/(\w{8,})|\?(\w{8,})$"),
        ("1fichier.com", r"\?(\w{5,})|^/dir/(\w{4,})"),
        ("gofile.io", r"^/(?:d|download(?:/web|/direct)?)/([\w-]{4,})"),
        ("koofr.net koofr.eu", r"/links/([\w-]{8,})(?:.*[?&](?P<part>path=))?"),
        ("transfer.it", r"^/t/(\w{8,})"),
        ("upload.ee", r"^/(?:files|image)/(\d+)"),
        ("rootz.so origrid.io nova.storage", r"^/(?:d|file)/([\w-]{4,})(?P<part>/[^?]+)?"),
        ("iceyfile.com cyberfile.me", r"^/(?:folder/|shared/)?([\w-]{4,})"),
        ("picdrop.com", r"^/([\w-]+)/([\w-]+)(?:.*[?&](?P<part>file=))?"),
        ("filester.me filester.gg filester.sh filester.si", r"^/[df]/(\w{4,})"),
    )
)
_LONGEST = 100  # characters: a longer one leaves no room for a name
_ONE = re.compile(rf"[\w-]{{4,{_LONGEST}}}", re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
# What an ID is made of, by its looks: numbers, or letters mixed with them or of both cases; not a
# word (with a number after it, or not), nor a year
_CODE = re.compile(r"(?!(?:19|20)\d\d$)(?:\d{4,}|(?![A-Za-z]?[a-z]*\d*$)[A-Za-z0-9]{5,})")
_WORD = re.compile(r"[A-Za-z][a-z]{2,}")
# Archives' extensions, and their parts' ("film.r00", "film.7z.001"): as gallery-dl's settings have
# them too (``gallerydl._named``: no backslash, nor brace), and megatools (dl-ui's change to it)
ARCHIVE = (
    "zip|zipx|rar|7z|tar|gz|bz2|xz|zst|lz|lz4|lzma|tgz|tbz|tbz2|txz|tzst|cab|arj|ace|lzh|lha"
    "|[rsz][0-9][0-9]|[0-9][0-9][0-9]+"
)
_ARCHIVE = re.compile(rf"\.(?:{ARCHIVE})$", re.I)
_BESIDE = re.compile(rf"(.+\.(?:{ARCHIVE}))_[\w!-]+\.id", re.I | re.ASCII | re.S)
_EXTENSION = re.compile(r"(?<=.)\.[^.\s]{1,10}$")
_ROOM = 200  # bytes of a name (``opendir_run.fit``: file systems allow 255)


def looks(said: str) -> bool:
    """Whether a part of a link is an ID, by its looks ("Wtn2b3hC", "img-5acb6b9de4640": not
    "chapter-12", "my-holiday-2024")."""
    if _UUID.fullmatch(said):
        return True
    parts = re.split(r"[-_]", said) if _ONE.fullmatch(said) else []
    return any(map(_CODE.fullmatch, parts)) and sum(bool(_WORD.fullmatch(p)) for p in parts) < 2


@lru_cache(maxsize=256)
def _by_site(url: str) -> tuple[str, bool] | None:
    """The ID in a link, where its site is one known here; and whether it's of all that the link
    leads to (not of a share that it's a part of)."""
    if mega := link_id(url):  # ("folder <handle>", or "folder <handle> <its handle>")
        return mega.rsplit(" ", 1)[-1], True
    try:
        link = urlsplit(url.strip())
        at = f".{link.hostname or ''}"
    except ValueError:
        return None
    text = unquote(link.path) + (f"?{unquote(link.query)}" if link.query else "")
    for sites, where in _SITES:
        if at.endswith(sites) and (found := where.search(text)):
            part = found.groupdict().get("part")
            its = "_".join(said for said in found.groups() if said and said != part)
            return (its, not part) if len(its) <= _LONGEST else None
    return None


def known(url: str) -> bool:
    """Whether the ID in a link (``of``) is of all that it leads to, and of nothing else: as sites'
    whose links are known here."""
    found = _by_site(url)
    return found is not None and found[1]


@lru_cache(maxsize=256)  # (asked of each file of a share)
def of(url: str) -> str | None:
    """The ID in a link: its site's; or of one that's not known here, the last part of its path that
    looks like one. None if it has none (it's named in words)."""
    if found := _by_site(url):
        return found[0]
    try:
        path = unquote(urlsplit(url.strip()).path)
    except ValueError:
        return None
    parts = [re.sub(r"\.(?:html?|php)$", "", part) for part in reversed(path.split("/"))]
    return next(filter(looks, parts), None)


def archive(name: str) -> bool:
    """Whether a file is an archive, or a part of one, by its name: its ID goes ``beside`` it."""
    return _ARCHIVE.search(name) is not None


def beside(name: str, its: str) -> str:
    """The file beside an archive that has its ID in its name."""
    return f"{name}_{its}.id"


def whose(name: str) -> str | None:
    """The archive that a file is ``beside`` for its ID, by its name (or path); None: it's none."""
    found = _BESIDE.fullmatch(name) if name.endswith(".id") else None
    return found[1] if found else None


def named(name: str, its: str, folder: bool = False) -> str:
    """A file's name (or a ``folder``'s) with an ID in it: "name [ID].ext", cut short before the ID
    where that's too long. As it is where it has the ID already; and an ``archive``'s."""
    if its.casefold() in name.casefold() or (not folder and archive(name)):
        return name
    ext = found[0] if not folder and (found := _EXTENSION.search(name)) else ""
    tail = f" [{its}]{ext}"
    stem = name.removesuffix(ext).encode()[: _ROOM - len(tail.encode())]
    return stem.decode("utf-8", "ignore").rstrip() + tail


def without(name: str, its: str | None) -> str:
    """A name, or a path, as it was before it was ``named``."""
    return name.replace(f" [{its}]", "", 1) if its else name
