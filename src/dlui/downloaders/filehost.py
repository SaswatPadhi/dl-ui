"""File hosts: their free downloads, each of one file, whose captcha the user solves. dl-ui's
browser goes through the host's pages, by its plugin, one of the user's
(``filehosts.hosts``), up to the request for the file (``queue.solving``); then dl-ui's own runner
(``filehost_run``) makes that request, in the job's jail, and saves the file as ``<host>/<name>``.

The link the browser leads to is kept in the job's folder till its file is in, for the job to carry
on with it (after a pause, say): it's its host's word to one browser, at one address, so it's never
used through another profile's.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from dlui import RELEASES, look, safefs
from dlui.downloaders import ids
from dlui.downloaders.base import (
    REFERER,
    Item,
    JobState,
    Media,
    Outcome,
    RunContext,
    fit_name,
    host_folder,
    is_web_url,
)
from dlui.downloaders.configs import ConfigFile, Refused, values_of
from dlui.downloaders.curl import Curl, OneFile
from dlui.downloaders.matchers import same_key
from dlui.downloaders.options import OptionSpec
from dlui.errors import UserError
from dlui.filehosts.browser import VERSION, Browser
from dlui.filehosts.hosts import KNOWN, PLUGINS, Host
from dlui.jail.sandbox import Secret

_RUN = Path(__file__).with_name("filehost_run.py")
_NOTE = "[dlui-filehost] "  # (the runner's)
_LINK = "link.json"  # in the job's folder
_ID = re.compile(r"[\w!-]{1,100}", re.ASCII)  # (as ids._BESIDE allows too)
# Seconds: how long a stuck browser waits for the user (0: not at all), and how long it is till a
# download is tried again after a limit that gives no time
_STUCK = {"0": "Off", "120": "2 min", "300": "5 min", "600": "10 min"}
_LIMITED = {
    "900": "15 min",
    "1800": "30 min",
    "3600": "1 h",
    "7200": "2 h",
    "10800": "3 h",
    "21600": "6 h",
}
_DEFAULTS = """\
# Default settings from dl-ui

# How long a stuck browser waits to be
# taken over: 0, 2m, 5m or 10m
wait-if-stuck = 5m

# How long to wait after a download limit
# with no stated time: 15m, 30m, 1h, 2h, 3h
# or 6h
wait-if-limited = 1h
"""


def _times(choices: Mapping[str, str]) -> dict[str, str]:
    """Those times as a config file has them ("5m"), each with the option's value."""
    said = {re.sub(r" (m|h).*", r"\1", label): value for value, label in choices.items()}
    return {"0" if text == "Off" else text: value for text, value in said.items()}


_NAMES = {
    "wait-if-stuck": ("take_over", _times(_STUCK)),
    "wait-if-limited": ("limit_wait", _times(_LIMITED)),
}


class FileHost(OneFile):
    id = "filehost"
    name = "file-host"
    homepage = "https://github.com/SaswatPadhi/dl-ui#file-hosts"
    description = "File hosts' free downloads, whose captchas you solve."
    plugin_folder = PLUGINS.parts
    plugin_kind = "hosts"
    options = (
        next(option for option in Curl.options if option.key == "filename"),
        REFERER,
        OptionSpec(
            "take_over",
            "Wait if stuck",
            "select",
            "300",
            choices=tuple(_STUCK.items()),
            help="How long a stuck browser waits for you to take it over",
        ),
        OptionSpec(
            "limit_wait",
            "Wait if limited",
            "select",
            "3600",
            choices=tuple(_LIMITED.items()),
            help="How long to wait after a download limit with no stated time",
        ),
    )
    # Its runs go on as these change, and get them the next time: a link may work but once (a
    # stuck browser's wait, the next time it's stuck; a limit's, the next time there's one)
    lists_alone = frozenset({"filename", "referer", "take_over", "limit_wait"})
    config = ConfigFile("file-host", "config", "ini", _DEFAULTS)
    needs_solving = True
    one_connection = True

    def __init__(self) -> None:
        self.browser: Browser | None = None  # dl-ui's, once it has started

    def release_notes(self, version: str) -> str | None:
        return RELEASES

    # --- its config file --------------------------------------------------------------------------

    def configured(self, texts: Sequence[str]) -> dict[str, Any]:
        return {key: value for text in texts for key, value in values_of(text, _NAMES).items()}

    async def refuses_config(self, text: str, read: Sequence[Path] = ()) -> str | None:
        try:
            self.configured([text])
        except Refused as exc:
            return str(exc)
        return None

    # --- the links it's for -----------------------------------------------------------------------

    def score(self, url: str) -> int:
        """A link of a host there's a plugin for: over a file's by its name (curl's, 100), which
        many of theirs look like."""
        KNOWN.look()  # (one just put there)
        return 120 if KNOWN.of(url) else 0

    def refuses(self, url: str) -> str | None:
        by_hand = self.browser and not self.browser.problem and is_web_url(url)
        if not KNOWN.of(url) and not by_hand:
            return "No plugin for this host"
        off = self.browser and self.browser.off
        return f"{off} (README: File hosts)" if off else None

    def site(self, url: str) -> str | None:
        host = KNOWN.of(url)
        return host.name if host else None

    def initial_title(self, url: str, options: dict[str, Any]) -> str | None:
        host = KNOWN.of(url) or Host.unknown(url)
        return options.get("filename") or host.file_name(url)

    def named(self, path: str, url: str, item: Item | None = None) -> str:
        """Its ``<name>.<tag>.part``'s name, once it's whole: ``<name>``, without its link's ID."""
        name = os.path.basename(path).removesuffix(f".{_tag(url)}.part")
        return ids.without(name, _file_id(url))

    def plugins(self, config_dir: Path) -> list[str]:
        """The plugins, those that are invalid too (``plugin_problems``)."""
        KNOWN.look(config_dir)
        return KNOWN.plugins

    def plugin_problems(self, config_dir: Path) -> dict[str, str]:
        """Return each invalid plugin with the reason it is rejected (e.g. 'missing "name"')."""
        KNOWN.look(config_dir)
        return dict(KNOWN.wrong)

    async def version(self) -> str | None:
        """Its own (its browser's image has another: ``status``)."""
        return VERSION

    def status(self) -> dict[str, Any] | None:
        """What there is of the browser, as it is now."""
        return self.browser and self.browser.public()

    # --- its link ---------------------------------------------------------------------------------

    @staticmethod
    def keep_link(ctx: RunContext, link: dict[str, Any], curl: dict[str, str]) -> None:
        """The file's request, as the browser handed it over (``filehosts.browser.link``), with
        how to say hello as that one did (``curl``)."""
        kept = {**link, "curl": curl, "via": ctx.via, "used": False}
        safefs.write(ctx.job_dir / _LINK, ctx.job_dir, json.dumps(kept))

    @staticmethod
    def kept_link(ctx: RunContext) -> dict[str, Any] | None:
        """The one it has, through its profile as that is now."""
        return _kept(ctx.job_dir, ctx.via)

    @staticmethod
    def drop_link(job_dir: Path) -> None:
        safefs.unlink(job_dir / _LINK, job_dir)

    @staticmethod
    def has_link(job_dir: Path, via: str | None) -> bool:
        """Whether a job has one, by its profile's address (``proxies.cache_key``)."""
        return safefs.is_file(job_dir / _LINK, job_dir) and _kept(job_dir, via) is not None

    # --- downloading ------------------------------------------------------------------------------

    async def file_source(
        self,
        item: Item,
        options: dict[str, Any],
        ctx: RunContext,
        run: Callable[[list[str]], Awaitable[str]],
        state: JobState | None = None,
    ) -> Media | None:
        """Its file, as its run downloads it alone (its link may not do for more): at that link,
        asked for as the browser had it ready, by a form too."""
        if state is None or item.key != ctx.url or not (link := self.kept_link(ctx)):
            return None
        return Media(link["url"], dict(link["headers"]), kind="page", form=link["body"])

    def environment(self, ctx: RunContext) -> dict[str, str]:
        return look.ENVIRONMENT

    def build_command(self, url: str, options: dict[str, Any], ctx: RunContext) -> list[str]:
        if not (link := self.kept_link(ctx)):
            raise UserError("Solve the captcha first to get the file's link")
        name = options.get("filename")
        spec = {
            "url": link["url"],
            "headers": link["headers"],
            "body": link["body"],
            **link["curl"],
            "proxy": ctx.proxy and ctx.proxy.url,
            "folder": str(ctx.download_dir / host_folder(url)),
            "tag": _tag(url),
            "name": fit_name(name) if name else None,
            "title": self.initial_title(url, {}),
            "id": _file_id(url, ctx),
            "resume": ctx.last.get("ranges") is not False and not _no_resume(url),
            "limit": ctx.limit,
        }
        python = sys.executable or "python3"
        return [python, "-I", str(_RUN), Secret("its-link.json", json.dumps(spec))]

    def parse_line(
        self, line: str, stream: str, state: JobState, ctx: RunContext
    ) -> bool | str | None:
        if stream != "out" or not line.startswith(_NOTE):
            return None
        try:
            said = json.loads(line[len(_NOTE) :])
        except ValueError:
            return None
        if "got" in said:
            self._how_far(state, said["got"], said.get("speed"))
            return True
        if "file" in said:
            return self._begins(said, state, ctx)
        if checked := said.get("checked") or said.get("mismatch"):
            what = f"checked the last {checked:,} bytes already downloaded"
            return f"[file-host] {what}: {_found(said)}"
        if "anew" in said:  # (its next runs too, if this one doesn't get it)
            state.update(ranges=False)
            return "[file-host] the host sent a different part than requested: restarting"
        if "done" in said:
            path = os.path.normpath(said["done"])
            if os.path.dirname(path) != os.path.normpath(ctx.download_dir / host_folder(ctx.url)):
                return f"[file-host] not the download's file: {path}"  # (not in its folder)
            state.update(partial=None, output=os.path.basename(path))
            state.add_file(path)
            state.set_title(self.named(path, ctx.url))
            self._how_far(state, state.notes.get("size") or 0, None)
            return f"[file-host] saved {path}"
        if why := said.get("dead"):
            state.notes["dead"] = True
            state.add_error(why)
            return f"[file-host] the link does not lead to the file: {why}"
        state.add_error(why := str(said.get("failed") or "failed"))
        return f"[file-host] {why}"

    def _begins(self, said: dict[str, Any], state: JobState, ctx: RunContext) -> str:
        """The file comes: its link works."""
        part, had, size = str(said["file"]), said.get("had") or 0, said.get("size")
        ranges = bool(said.get("ranges")) and not _no_resume(ctx.url)
        state.notes["size"] = size
        state.update(ranges=ranges, partial=part, bytes_total=size)
        if said.get("refused"):
            state.update(refused=True)
        state.set_title(self.named(part, ctx.url))
        self._how_far(state, had, None)
        if link := self.kept_link(ctx):
            safefs.write(ctx.job_dir / _LINK, ctx.job_dir, json.dumps({**link, "used": True}))
        after = f", after the {had:,} already downloaded" if had else ""
        whole = f"{size:,} bytes" if size is not None else "to the end"
        note = "" if ranges else " (the host cannot resume)"
        return f"[file-host] receiving the file: {whole}{after}{note}"

    @staticmethod
    def _how_far(state: JobState, got: int, speed: int | None) -> None:
        size = state.notes.get("size")
        eta = round((size - got) / speed) if size and speed and got <= size else None
        state.update(stage="downloading", bytes_done=got, speed=speed, eta=eta)
        state.set_progress(100 * got / size if size else None)

    def finish(self, returncode: int, state: JobState, ctx: RunContext) -> Outcome:
        """Its link goes once its file's in, or it leads to none. One that never led to it:
        failed, as another would. One that did before (it had been paused, say): it takes
        another, and that's no failed try."""
        outcome = super().finish(returncode, state, ctx)
        if outcome.ok or state.notes.get("dead"):
            link = self.kept_link(ctx)
            self.drop_link(ctx.job_dir)
            if not outcome.ok:
                once = bool(link and link.get("used"))
                return Outcome(ok=False, error=outcome.error, permanent=not once, again=once)
        return outcome

    def resumable(self, url: str, options: dict[str, Any], stats: dict[str, Any]) -> bool | None:
        return False if _no_resume(url) else stats.get("ranges")

    def leftovers(
        self, ctx: RunContext, items: list[Item], stats: dict[str, Any]
    ) -> dict[str, list[str]]:
        """Its partial file: named by its link, so that a download of the same one finds it."""
        folder, end = ctx.download_dir / host_folder(ctx.url), f".{_tag(ctx.url)}.part"
        try:
            names = safefs.listed(folder, ctx.download_dir) or {}
        except OSError:
            return {}
        found = [str(folder / n) for n in sorted(names) if n.endswith(end)]
        return {ctx.url: found} if found else {}


def _no_resume(url: str) -> bool:
    """Whether the host's plugin says that it never sends part of a file. Its server can say that it
    does (Accept-Ranges), and then refuse it."""
    host = KNOWN.of(url)
    return host is not None and host.no_resume


def _kept(job_dir: Path, via: str | None) -> dict[str, Any] | None:
    """The link kept in a job's folder, if it's for that address."""
    try:
        kept = json.loads(safefs.text(job_dir / _LINK, job_dir) or "null")
    except ValueError:
        return None
    return kept if isinstance(kept, dict) and kept.get("via") == via else None


def _found(said: dict[str, Any]) -> str:
    """What the runner found when it compared the end of the partial file (``filehost_run``)."""
    if "mismatch" in said:
        return f"none match, {'restarting' if said['restart'] else 'downloading them again'}"
    wrong = []
    if said["ignored"]:
        wrong.append(f"ignored {said['ignored']:,} wrong bytes from the host")
    if said["replaced"]:
        wrong.append(f"replaced {said['replaced']:,} wrong bytes")
    return ", ".join(wrong) or "all match"


def _tag(url: str) -> str:
    """What a link's partial file is named by, however the link's written."""
    return hashlib.sha256(same_key(url).encode()).hexdigest()[:10]


def _file_id(url: str, ctx: RunContext | None = None) -> str | None:
    """The file's ID in ``url``: its host plugin's ``(?<id>...)`` group if present and safe for a
    file name, else ``ids.of(url)``; None if IDs are disabled on ``ctx`` or none is found."""
    if ctx is not None and not getattr(ctx, "ids", True):
        return None
    if (host := KNOWN.of(url)) and (raw := (host.of(url) or {}).get("id")):
        clean = unquote(raw).strip()
        if _ID.fullmatch(clean):
            return clean
    return ids.of(url)
