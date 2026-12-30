"""What Auto goes by where more than one tool knows a link's site: which of them is best there, and
the user's word (Settings): the others' order, and the sites that have one tool, before all else."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from dlui.downloaders.matchers import host, on_site

log = logging.getLogger(__name__)

# The tools that know many sites, each by extractors of its own, in Auto's order (by default)
TOOLS = ("gallerydl", "ytdlp", "cyberdl")
# The sites that one of them is best at, whatever their order: by their domains, each with its
# subdomains. (Others know most of these too, or may in their next versions.)
BEST = {
    # Of videos and sound: in the quality chosen, and with their titles in them. (gallery-dl saves
    # Facebook's without their sound, and finds only pictures on the BBC's pages.)
    "ytdlp": (
        *("youtube.com", "youtu.be", "vimeo.com", "twitch.tv", "tiktok.com", "tiktokv.com"),
        *("dailymotion.com", "dai.ly", "soundcloud.com", "bandcamp.com", "nicovideo.jp"),
        *("nico.ms", "rumble.com", "odysee.com", "lbry.tv", "streamable.com", "kick.com"),
        *("mixcloud.com", "bitchute.com", "vk.com", "vk.ru", "vkvideo.ru", "ted.com"),
        *("facebook.com", "bbc.co.uk", "archive.org", "arte.tv", "ok.ru", "rutube.ru"),
        *("acast.com", "soundgasm.net", "whyp.it"),
    ),
    # That files are shared on: all that a share has, by their own names, in its folders.
    # (gallery-dl stops at Gofile's first 1000, leaves out Filester's subfolders, puts CyberFile's
    # beside each other, and renames Koofr's.)
    "cyberdl": (
        *("dropbox.com", "drive.google.com", "docs.google.com", "drive.usercontent.google.com"),
        *("photos.google.com", "photos.app.goo.gl", "1drv.ms", "onedrive.live.com", "box.com"),
        *("pcloud.com", "pcloud.link", "pc.cd", "disk.yandex.com", "disk.yandex.ru", "yadi.sk"),
        *("cloud.mail.ru", "mediafire.com", "1fichier.com", "gofile.io", "koofr.net", "koofr.eu"),
        *("k00.fr", "buzzheavier.com", "bzzhr.co", "send.now", "transfer.it", "upload.ee"),
        *("rootz.so", "origrid.io", "iceyfile.com", "nova.storage", "picdrop.com", "cyberfile.me"),
        *("filester.me", "filester.gg", "filester.sh", "filester.si", "apkmirror.com"),
    ),
}
# Those an exception may name: each takes any web link
ANY = (*TOOLS, "curl", "opendir")
MAX_EXCEPTIONS = 1000
_DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")


def best(url: str) -> str | None:
    """The tool that's best at the site of ``url``, if one of them is."""
    return next((tool for tool, sites in BEST.items() if on_site(url, sites)), None)


def domain(text: str) -> str:
    """A site's domain, as an exception has it: in lower case and ASCII (IDNA), without a scheme, a
    path, a port, ``www.`` or ``*.``: "tiktok.com" of "https://www.TikTok.com/@someone". ValueError
    if it isn't one."""
    found = text.strip().lower()
    if "://" in found:
        try:
            found = urlsplit(found).hostname or ""
        except ValueError:
            found = ""
    found = found.split("/", 1)[0].rsplit(":", 1)[0] if found.count(":") <= 1 else ""
    found = found.strip(".").removeprefix("*.").removeprefix("www.")
    try:
        found = found.encode("idna").decode("ascii")
    except UnicodeError:
        found = ""
    if not _DOMAIN.fullmatch(found):
        raise ValueError(f"Not a domain: {text.strip()!r}")
    return found


@dataclass(frozen=True)
class Preference:
    """The user's word on what Auto picks: the tools' order where more than one knows a link's site
    and none is best there (``BEST``), and the sites that have one tool before all else (by their
    domains, each with its subdomains)."""

    priority: tuple[str, ...] = TOOLS
    exceptions: Mapping[str, str] = field(default_factory=dict)

    def exception(self, url: str) -> str | None:
        """The tool that the site of ``url`` has, if it's an exception: "vm.tiktok.com"'s own
        before "tiktok.com"'s."""
        at = host(url) if self.exceptions else ""
        while at and at not in self.exceptions:
            at = at.partition(".")[2]
        return self.exceptions.get(at)

    @classmethod
    def made(
        cls, priority: Sequence[str] | None, exceptions: Mapping[str, str] | None
    ) -> Preference:
        """One as given, its domains written as ``domain`` writes them; None for either: the
        default. ValueError for a tool, or a site, that isn't one."""
        order = tuple(dict.fromkeys(TOOLS if priority is None else priority))
        if wrong := [tool for tool in order if tool not in TOOLS]:
            raise ValueError(f"Priority must list only {', '.join(TOOLS)}, not {wrong[0]!r}")
        if len(sites := exceptions or {}) > MAX_EXCEPTIONS:
            raise ValueError(f"At most {MAX_EXCEPTIONS} exceptions")
        if wrong := [tool for tool in sites.values() if tool not in ANY]:
            raise ValueError(
                f"An exception's tool must be one of {', '.join(ANY)}, not {wrong[0]!r}"
            )
        rest = (tool for tool in TOOLS if tool not in order)
        return cls((*order, *rest), {domain(site): tool for site, tool in sites.items()})

    @classmethod
    def loaded(cls, priority: str | None, exceptions: str | None) -> Preference:
        """One as the settings keep it; the default where they don't (or keep it wrong)."""
        try:
            return cls.made(json.loads(priority or "null"), json.loads(exceptions or "null"))
        except (ValueError, TypeError, AttributeError):
            log.warning("Invalid Auto settings: using the defaults")
            return cls()

    def kept(self) -> dict[str, str]:
        """It as the settings keep it, by their names: an order that's the default is kept as such,
        for that to be a newer dl-ui's."""
        priority = None if self.priority == TOOLS else self.priority
        exceptions = json.dumps(dict(self.exceptions))
        return {"auto_priority": json.dumps(priority), "auto_exceptions": exceptions}

    def public(self) -> dict[str, object]:
        return {"priority": list(self.priority), "exceptions": dict(self.exceptions)}
