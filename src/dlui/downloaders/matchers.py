"""Offline URL matching with yt-dlp's and gallery-dl's own extractor lists.

Both are regex-only (no network). The first call imports and compiles the
extractors (about a second), so ``warm_up`` runs at startup in a thread.
"""

from __future__ import annotations

import re
import threading
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from dlui.downloaders.megatools_run import link_id
from dlui.filehosts.hosts import KNOWN

# gallery-dl categories that match almost anything or need a URL prefix. These
# cases are handled by dl-ui's own rules instead (direct links go to curl).
_GDL_IGNORED = frozenset({"directlink", "generic", "ytdl", "recursive", "noop", "test", "oauth"})

# Sites as they write their names, where capitalizing the tools' names for them (or their
# domains') falls short.
_SITE_NAMES = {
    "artstation": "ArtStation",
    "dailymotion": "Dailymotion",  # (dai.ly)
    "deviantart": "DeviantArt",
    "espn": "ESPN",
    "imdb": "IMDb",
    "lbry": "Odysee",
    "linkedin": "LinkedIn",
    "mangadex": "MangaDex",
    "peertube": "PeerTube",
    "soundcloud": "SoundCloud",
    "telegram": "Telegram",  # (t.me)
    "tiktok": "TikTok",
    "twitter": "X",
    "youtube": "YouTube",
}
# Sites the tools have no name for (megatools isn't asked), by their domains.
_DOMAIN_NAMES = {"mega.nz": "MEGA", "mega.co.nz": "MEGA", "mega.app": "MEGA"}  # (as MEGA writes it)
# Second levels that country codes register sites under, as in "bbc.co.uk".
_SECOND_LEVELS = frozenset({"ac", "co", "com", "edu", "go", "gob", "gov", "ne", "net", "or", "org"})
# A name that's a host's, as a tool may name a site ("cloud.mail.ru", "Archive.org")
_HOST_NAME = re.compile(r"[\w-]+(\.[\w-]+)+")

# gallery-dl loads extractor modules lazily from one shared iterator, so two
# threads matching at once can each see only part of the list. Serialize.
_lock = threading.Lock()


@lru_cache(maxsize=1)
def _ytdlp_extractors() -> tuple:
    from yt_dlp.extractor import gen_extractor_classes

    return tuple(ie for ie in gen_extractor_classes() if ie.ie_key() != "Generic")


@lru_cache(maxsize=4096)
def _ytdlp_ie(url: str) -> Any:
    """yt-dlp's extractor for ``url``, or None."""
    with _lock:
        try:
            for ie in _ytdlp_extractors():
                if ie.suitable(url):
                    return ie
        except Exception:  # an odd extractor must never break Auto mode
            return None
    return None


def ytdlp_extractor(url: str) -> str | None:
    """yt-dlp extractor name (e.g. ``youtube:tab``) for ``url``, or None."""
    ie = _ytdlp_ie(url)
    return ie.IE_NAME if ie else None


def ytdlp_works(url: str) -> bool:
    """Whether yt-dlp's extractor for ``url`` works, by its own word: not one it has marked as
    broken, nor one that only says why it doesn't have the site (DRM, say)."""
    ie = _ytdlp_ie(url)
    module = getattr(ie, "_module", None) or getattr(ie, "__module__", "")
    return ie is None or (ie.working() and not module.endswith(".unsupported"))


# Query parameters that say where a link was shared from, not what it points to.
_TRACKING = re.compile(r"utm_\w+|fbclid|gclid|dclid|msclkid|igshid|igsh|mc_cid|mc_eid|si", re.I)


@lru_cache(maxsize=4096)
def _ytdlp_ids(url: str) -> tuple[str, ...]:
    """What yt-dlp's extractors take ``url`` for, if one of them takes it: each one's name
    for it and its id in it (``Youtube:ID``), of every extractor whose pattern matches it,
    not only the one that takes it. ``watch?v=ID&list=PL`` is taken for a playlist
    (YoutubeTab), but it's one video of it (Youtube) too, which is all that's downloaded
    unless the job gets the whole playlist: two of its videos are two links, not one."""
    if not _ytdlp_ie(url):
        return ()
    found = []
    with _lock:
        try:
            for ie in _ytdlp_extractors():
                match = ie._match_valid_url(url)
                if match and (id_ := match.groupdict().get("id")):
                    found.append(f"{ie.ie_key()}:{id_}")
        except Exception:  # an odd extractor must never break adding links
            return ()
    return tuple(found)


@lru_cache(maxsize=4096)
def same_key(url: str) -> str:
    """What links to the same thing have in common, however they're written: the site's own
    ids for it where yt-dlp's extractors name them (``youtu.be/ID``, ``youtube.com/watch?v=ID``
    and a share link's ``?si=`` are one video; two videos of one playlist aren't), else the
    link without what doesn't change where it points: its scheme, the host's case and
    ``www.``, a default port, the fragment, and parameters that only track where it was
    shared from. MEGA's links say what they're of after "#": the file or folder they name; file
    hosts', where their recipes say (some with the file's name after it, or not)."""
    if mega := link_id(url):
        return f"mega {mega}"
    if file := KNOWN.file(url):
        return file
    parts = urlsplit(url.strip())
    if ids := _ytdlp_ids(url):
        # What the link's path has after its ids (a channel's tab, a post's photo), if
        # anything: another part of the same thing may be another download
        values = [i.split(":", 1)[1] for i in ids]
        ends = [at + len(v) for v in values if (at := parts.path.rfind(v)) >= 0]
        rest = parts.path[max(ends) :].strip("/") if ends else ""
        return " ".join([*ids, *([f"/{rest}"] if rest else [])])
    host = (parts.hostname or "").lower().removeprefix("www.")
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and port != {"http": 80, "https": 443, "ftp": 21, "ftps": 990}.get(
        parts.scheme.lower()
    ):
        host = f"{host}:{port}"
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    query = urlencode([(k, v) for k, v in pairs if not _TRACKING.fullmatch(k)])
    return f"{host}{parts.path or '/'}" + (f"?{query}" if query else "")


@lru_cache(maxsize=4096)
def gallerydl_category(url: str) -> str | None:
    """gallery-dl extractor category (e.g. ``twitter``) for ``url``, or None."""
    with _lock:
        try:
            from gallery_dl import extractor

            found = extractor.find(url)
        except Exception:
            return None
    if found is None or found.category in _GDL_IGNORED:
        return None
    return found.category


@lru_cache(maxsize=256)
def ytdlp_returns_playlist(ie_key: str) -> bool:
    """Whether yt-dlp's extractor ``ie_key`` returns playlists (rather than videos)."""
    from yt_dlp.extractor import get_info_extractor

    try:
        return get_info_extractor(ie_key)._RETURN_TYPE == "playlist"
    except Exception:
        return False


def site_name(url: str) -> str | None:
    """Lower-case site name from yt-dlp's extractor, e.g. ``youtube``."""
    name = ytdlp_extractor(url)
    return name.split(":", 1)[0].lower() if name else None


def site_label(url: str) -> str:
    """The site ``url`` is on, as people call it ("YouTube", "Flickr", "CNN"): gallery-dl's
    name for it, else its domain's (``_ytdlp_site``); the domain itself for sites the tools
    don't know, such as direct links (but MEGA), and where its name says no more ("vid.ly")."""
    host = urlsplit(url).hostname or ""
    domain = _domain(host) or url
    name = gallerydl_category(url) or _ytdlp_site(url, host, domain)
    if not name or "." in name:  # unknown, or named by its host
        return _DOMAIN_NAMES.get(domain, domain)
    return _SITE_NAMES.get(name) or (name.upper() if len(name) <= 3 else name.capitalize())


def _ytdlp_site(url: str, host: str, domain: str) -> str | None:
    """The name of the site yt-dlp's extractor for ``url`` is for: its own where it's the
    site's ("youtube"; "espn" of espn.go.com), else its domain's, as most extractors are
    named for what they get there too ("rumble" for RumbleChannel, not "Rumblechannel");
    None (the domain, shown) where the domain's name says nothing ("t.me", "music.163.com")
    or the extractor is named by the domain ("vid.ly" for VidLy, "bbc.co.uk")."""
    name = site_name(url)
    if not (name and host) or name in _SITE_NAMES or name in host.split(".")[:-1]:
        return name  # (a search's, "ytsearch:…": its extractor's)
    if "." in name or name.startswith(domain.replace(".", "")):  # named by its domain
        return None
    label = domain.split(".")[0]
    return label if len(label) > 2 and not label.isdigit() else None


def site_shown(name: str) -> str:
    """A site as a tool names it, shown: by its domain where that's its host's ("mail.ru" of
    "cloud.mail.ru", "archive.org" of "Archive.org"), as a site the tools have no name for is;
    else as it's named."""
    return _domain(name.lower()) if _HOST_NAME.fullmatch(name) else name


def _domain(host: str) -> str:
    """The domain a host is part of, for display: "debian.org" of "cdimage.debian.org",
    "bbc.co.uk" of "www.bbc.co.uk". IP addresses stay as they are."""
    labels = host.split(".")
    if labels[-1].isdigit() or ":" in host:
        return host
    under_country = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVELS
    return ".".join(labels[-3:] if under_country else labels[-2:])


def host(url: str) -> str:
    """The host of ``url`` as ``auto.domain`` writes domains, or ""."""
    try:
        name = (urlsplit(url.strip()).hostname or "").rstrip(".")
        return name.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return ""


def on_site(url: str, domains: tuple[str, ...]) -> bool:
    """Whether a link is on one of these sites, or a subdomain of one."""
    at = host(url)
    return any(at == d or at.endswith(f".{d}") for d in domains)


def warm_up() -> None:
    ytdlp_extractor("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    gallerydl_category("https://x.com/user/status/1")
