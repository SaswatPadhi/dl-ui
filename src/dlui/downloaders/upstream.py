"""Plugins' upstream bugs. A plugin of the user's names the bug of its tool that it works around
by a line of its source, ``# dl-ui: until <issue>``: an issue's link on GitHub or Codeberg, a line
for each if there are several. As dl-ui starts and then daily, it asks each issue's state, and the
date of the commit that the tool's installed release is tagged on, by curl in a jail (Direct):
an issue closed as completed by then is fixed in that release. A plugin whose issues all are is
no longer loaded (``given_plugins``: noted in /config/cache/plugins/skipped.json), nor listed by
Settings among those loaded. Whatever can't be told (offline, rate-limited, a release not tagged
there) leaves it loaded."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import zipfile
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dlui import proxies
from dlui.downloaders import Registry
from dlui.downloaders.base import PLUGINS, SKIPPED

log = logging.getLogger(__name__)

# A line of a plugin's source: "# dl-ui: until https://github.com/yt-dlp/yt-dlp/issues/17631"
UNTIL = re.compile(
    r"^[ \t]*#[ \t]*dl-ui:[ \t]*until[ \t]+"
    r"(https://(github\.com|codeberg\.org)/([\w.-]+)/([\w.-]+)/issues/(\d+))(?![\w/.-])",
    re.M,
)
API = {"github.com": "https://api.github.com", "codeberg.org": "https://codeberg.org/api/v1"}
CHECK_INTERVAL = 86400.0  # seconds between looks at the issues
FRESH = timedelta(hours=20)  # an issue looked at this recently isn't asked again
SETTING = "upstream"  # what was found, kept: issues' states, releases' dates
SOURCES = 100  # a plugin's sources read for its issues, at most (its first, by name)
SOURCE_LIMIT = 1 << 20  # bytes of each read, at most


def issues_in(entry: Path) -> list[str]:
    """The issues a plugin names (``UNTIL``), in the order it does: in its ``*.py`` files (a
    folder's, or an archive's: .zip, .egg, .whl), or the file it is."""
    found: dict[str, None] = {}
    for text in _sources(entry):
        found.update(dict.fromkeys(match[1] for match in UNTIL.finditer(text)))
    return list(found)


def _sources(entry: Path) -> Iterator[str]:
    with contextlib.suppress(OSError, zipfile.BadZipFile, RuntimeError):
        if entry.is_dir():
            files = sorted(p for p in entry.rglob("*.py") if p.is_file())[:SOURCES]
            for path in files:
                with path.open("rb") as file:
                    yield file.read(SOURCE_LIMIT).decode("utf-8", "replace")
        elif entry.suffix in (".zip", ".egg", ".whl"):
            with zipfile.ZipFile(entry) as packed:
                names = sorted(n for n in packed.namelist() if n.endswith(".py"))[:SOURCES]
                for name in names:
                    with packed.open(name) as file:
                        yield file.read(SOURCE_LIMIT).decode("utf-8", "replace")
        elif entry.suffix == ".py" and entry.is_file():
            with entry.open("rb") as file:
                yield file.read(SOURCE_LIMIT).decode("utf-8", "replace")


def _repo(issue: str) -> tuple[str, str]:
    """An issue's site and repository ("github.com", "yt-dlp/yt-dlp")."""
    match = UNTIL.match(f"# dl-ui: until {issue}")
    assert match
    return match[2], f"{match[3]}/{match[4]}"


def _number(issue: str) -> str:
    return issue.rsplit("/", 1)[-1]


class Upstream:
    """What's known of the plugins' issues (kept in the settings table), and what follows:
    which plugins aren't loaded. One look at a time."""

    def __init__(self, registry: Registry, store: Any, config_dir: Path) -> None:
        self.registry, self.store, self.config_dir = registry, store, config_dir
        self.issues: dict[str, dict[str, Any]] = {}  # by link: state, fixed_at, checked
        self.releases: dict[str, str | None] = {}  # "<site>/<repo>@<tag>": its commit's date
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None  # the daily look
        self._looking: asyncio.Task | None = None  # one asked for (look)
        # What's called once a look found something new (Settings is told: the tools again)
        self.changed: Callable[[], Awaitable[None]] | None = None

    async def start(self) -> None:
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            kept = json.loads(await self.store.get_setting(SETTING) or "{}")
            self.issues = {k: v for k, v in kept.get("issues", {}).items() if isinstance(v, dict)}
            self.releases = dict(kept.get("releases", {}))
        self._task = asyncio.create_task(self._daily())

    def look(self) -> None:
        """A look (``check``) now, in the background, unless one is under way."""
        if not self._lock.locked() and not (self._looking and not self._looking.done()):
            self._looking = asyncio.create_task(self._look())

    async def _look(self) -> None:
        try:
            await self.check()
        except Exception:
            log.exception("couldn't look at the plugins' upstream issues")

    async def stop(self) -> None:
        tasks = [task for task in (self._task, self._looking) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _daily(self) -> None:
        for _ in range(120):  # (the tools' versions are found as dl-ui starts)
            if len(self.registry.versions) >= len(self.registry.all()):
                break
            await asyncio.sleep(1)
        while True:
            try:
                await self.check()
            except Exception:  # a disk that's gone, say: tomorrow
                log.exception("couldn't look at the plugins' upstream issues")
            await asyncio.sleep(CHECK_INTERVAL)

    def plugins(self) -> dict[str, dict[str, list[str]]]:
        """The user's plugins that name issues, by tool and name: their issues (a look in
        /config: in a thread)."""
        found: dict[str, dict[str, list[str]]] = {}
        for tool in self.registry.all():
            for name, entry in tool.plugin_entries(self.config_dir).items():
                if issues := issues_in(entry):
                    found.setdefault(tool.id, {})[name] = issues
        return found

    def fixed(self, tool: str, issue: str) -> str | None:
        """The tool's installed version, if it has the issue fixed (closed as completed by the
        date of the commit it's tagged on); else None (not, or not known)."""
        version = self.registry.versions.get(tool)
        state = self.issues.get(issue) or {}
        if not version or not (fixed_at := state.get("fixed_at")):
            return None
        site, repo = _repo(issue)
        dates = [self.releases.get(f"{site}/{repo}@{tag}") for tag in _tags(version)]
        released = next(filter(None, dates), None)
        return version if released and fixed_at <= released else None

    def notes(self, found: dict[str, dict[str, list[str]]]) -> dict[str, dict[str, Any]]:
        """Of each tool's plugins that name issues (``plugins``), as Settings shows them: their
        issues, and the version that has them all fixed, if it's installed (not loaded then)."""
        notes: dict[str, dict[str, Any]] = {}
        for tool, plugins in found.items():
            for name, issues in plugins.items():
                versions = [self.fixed(tool, issue) for issue in issues]
                fixed = versions[0] if all(versions) else None
                notes.setdefault(tool, {})[name] = {
                    "issues": [{"url": issue, "number": _number(issue)} for issue in issues],
                    "fixed_in": fixed,
                }
        return notes

    def skipped(self, found: dict[str, dict[str, list[str]]]) -> dict[str, list[str]]:
        """The plugins not loaded, by tool: those with all their issues fixed."""
        notes = self.notes(found)
        skipped = {
            tool: sorted(name for name, note in plugins.items() if note["fixed_in"])
            for tool, plugins in notes.items()
        }
        return {tool: names for tool, names in skipped.items() if names}

    async def check(self, force: bool = False) -> None:
        """Ask the issues' states (those not asked lately, or all: ``force``) and the installed
        releases' dates that aren't known yet; then note the plugins not loaded."""
        async with self._lock:
            found = await asyncio.to_thread(self.plugins)
            now = datetime.now(UTC)
            asked = False
            for tool, plugins in found.items():
                version = self.registry.versions.get(tool)
                for issue in dict.fromkeys(i for issues in plugins.values() for i in issues):
                    checked = (self.issues.get(issue) or {}).get("checked")
                    stale = not checked or now - datetime.fromisoformat(checked) > FRESH
                    if (force or stale) and (state := await self._issue(issue)) is not None:
                        self.issues[issue] = {**state, "checked": now.isoformat()}
                        asked = True
                    if version and (self.issues.get(issue) or {}).get("fixed_at"):
                        asked |= await self._release(issue, version)
            if asked:
                kept = {"issues": self.issues, "releases": self.releases}
                await self.store.set_setting(SETTING, json.dumps(kept))
            changed = await asyncio.to_thread(self._note, self.skipped(found))
        if (asked or changed) and self.changed:
            await self.changed()

    def _note(self, skipped: dict[str, list[str]]) -> bool:
        """The plugins not loaded, for ``skipped_plugins`` (written whole, then moved in place;
        none, if none ever were): whether that changed."""
        folder = self.config_dir / "cache" / PLUGINS
        path = folder / SKIPPED
        try:
            if json.loads(path.read_text("utf-8")) == skipped:
                return False
        except FileNotFoundError:
            if not skipped:
                return False
        except (OSError, ValueError):
            pass
        folder.mkdir(parents=True, exist_ok=True)
        temp = folder / f".{SKIPPED}.{os.getpid()}"
        temp.write_text(json.dumps(skipped), "utf-8")
        os.replace(temp, path)
        log.info("plugins not loaded, their issues fixed upstream: %s", skipped or "none")
        return True

    async def _get(self, url: str) -> tuple[int | None, Any]:
        """GET an API's JSON: its HTTP status and what it says (None for no answer)."""
        result = await proxies.fetch(
            None,
            url,
            dict(os.environ),
            headers=("Accept: application/json",),
            what="a look at plugins' upstream issues",
        )
        try:
            return result["http_code"], json.loads(result["body"])
        except ValueError:
            return result["http_code"], None

    async def _issue(self, issue: str) -> dict[str, Any] | None:
        """An issue's state, and when it was closed as completed (``fixed_at``: else None); None
        if it can't be told."""
        site, repo = _repo(issue)
        status, found = await self._get(f"{API[site]}/repos/{repo}/issues/{_number(issue)}")
        if status != 200 or not isinstance(found, dict) or "state" not in found:
            log.info("couldn't look at %s (HTTP %s)", issue, status)
            return None
        closed = found["state"] == "closed" and isinstance(found.get("closed_at"), str)
        # (GitHub's reason: never "not_planned", "duplicate"; none for those closed before 2022)
        completed = found.get("state_reason") in (None, "completed")
        return {
            "state": found["state"],
            "fixed_at": _utc(found["closed_at"]) if closed and completed else None,
        }

    async def _release(self, issue: str, version: str) -> bool:
        """The date of the commit a release is tagged on, in the issue's repository (its tag the
        version, or "v" and it), found if it isn't known: whether it was asked."""
        site, repo = _repo(issue)
        keys = {tag: f"{site}/{repo}@{tag}" for tag in _tags(version)}
        if any(self.releases.get(key) for key in keys.values()):
            return False
        asked = False
        for tag, key in keys.items():
            if key in self.releases:  # (no such tag, as it was found)
                continue
            asked = True
            if site == "github.com":
                status, found = await self._get(f"{API[site]}/repos/{repo}/commits/{tag}")
                date = ((found or {}).get("commit") or {}).get("committer", {}).get("date")
            else:
                status, found = await self._get(f"{API[site]}/repos/{repo}/tags/{tag}")
                date = ((found or {}).get("commit") or {}).get("created")
            if status == 200 and isinstance(date, str):
                self.releases[key] = _utc(date)
                return True
            if status in (404, 422):  # no such tag
                self.releases[key] = None
        return asked


def _tags(version: str) -> tuple[str, str]:
    """A release's tags, as projects tag them: "2026.12.12" (yt-dlp), "v1.32.22" (gallery-dl)."""
    return version, f"v{version}"


def _utc(when: str) -> str:
    """A time as the APIs give it ("2026-12-12T22:41:07Z", or with its offset), in UTC: ISO 8601,
    sortable."""
    return datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(UTC).isoformat()
