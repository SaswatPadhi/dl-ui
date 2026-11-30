"""Offline URL matching with yt-dlp's and gallery-dl's own extractor lists.

Both are regex-only (no network). The first call imports and compiles the
extractors (about a second), so ``warm_up`` runs at startup in a thread.
"""

from __future__ import annotations

import threading
from functools import lru_cache
from urllib.parse import urlsplit

# gallery-dl categories that match almost anything or need a URL prefix. These
# cases are handled by dl-ui's own rules instead (direct links go to curl).
_GDL_IGNORED = frozenset({"directlink", "generic", "ytdl", "recursive", "noop", "test", "oauth"})

# Sites as they write their names, where capitalizing the tools' names for them falls short.
_SITE_NAMES = {
    "artstation": "ArtStation",
    "deviantart": "DeviantArt",
    "imdb": "IMDb",
    "lbry": "Odysee",
    "linkedin": "LinkedIn",
    "mangadex": "MangaDex",
    "peertube": "PeerTube",
    "soundcloud": "SoundCloud",
    "tiktok": "TikTok",
    "twitter": "X",
    "youtube": "YouTube",
}
# Second levels that country codes register sites under, as in "bbc.co.uk".
_SECOND_LEVELS = frozenset({"ac", "co", "com", "edu", "go", "gob", "gov", "ne", "net", "or", "org"})

# gallery-dl loads extractor modules lazily from one shared iterator, so two
# threads matching at once can each see only part of the list. Serialize.
_lock = threading.Lock()


@lru_cache(maxsize=1)
def _ytdlp_extractors() -> tuple:
    from yt_dlp.extractor import gen_extractor_classes

    return tuple(ie for ie in gen_extractor_classes() if ie.ie_key() != "Generic")


@lru_cache(maxsize=4096)
def ytdlp_extractor(url: str) -> str | None:
    """yt-dlp extractor name (e.g. ``youtube:tab``) for ``url``, or None."""
    with _lock:
        try:
            for ie in _ytdlp_extractors():
                if ie.suitable(url):
                    return ie.IE_NAME
        except Exception:  # an odd extractor must never break Auto mode
            return None
    return None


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
    """The site ``url`` is on, as people call it ("YouTube", "Flickr", "CNN"), from the
    tools' names for it; the host's domain for sites they don't know, such as direct links."""
    name = gallerydl_category(url) or site_name(url)
    if not name or "." in name:  # unknown, or named by its host
        return _domain(urlsplit(url).hostname or "") or url
    return _SITE_NAMES.get(name) or (name.upper() if len(name) <= 3 else name.capitalize())


def _domain(host: str) -> str:
    """The domain a host is part of, for display: "debian.org" of "cdimage.debian.org",
    "bbc.co.uk" of "www.bbc.co.uk". IP addresses stay as they are."""
    labels = host.split(".")
    if labels[-1].isdigit() or ":" in host:
        return host
    under_country = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVELS
    return ".".join(labels[-3:] if under_country else labels[-2:])


def warm_up() -> None:
    ytdlp_extractor("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    gallerydl_category("https://x.com/user/status/1")
