"""A proxy profile's own browser (Settings' window button): one of dl-ui's browsers, through that
profile, the user's from a blank page (``browse``: no link, no plugin), to see whether a site
answers there and what a page can tell of the browser and its way out, till they close it, nothing
of it kept. One at a time, in one of the downloads' browsers' places; one that no window has shown
for a while is closed."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from dlui.errors import JobError, UserError
from dlui.filehosts.browser import Session, boxes, new_name, words
from dlui.filehosts.relay import way_out
from dlui.jail import sandbox
from dlui.proxies import DIRECT_ID, ProxyProfile, check_proxy
from dlui.queue.solving import Hands

if TYPE_CHECKING:
    from dlui.queue import JobManager

log = logging.getLogger(__name__)

UNSEEN = 300.0  # seconds it's kept while no window shows it (a phone locked, say)
LOOK = 1.0  # seconds between two looks at whether one does


class Browsing:
    """The proxy profile's browser there is, if any."""

    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.profile: str | None = None  # whose it is
        self.session: Session | None = None  # once its container's been told of it
        self._task: asyncio.Task[None] | None = None
        self._told = asyncio.Event()  # (set once it has a session, or it's over)
        self._turn = asyncio.Lock()  # (it's opened, or closed, for one at a time)
        self._hands: Hands | None = None  # what the user does on its session's screen

    async def open(self, profile_id: str) -> None:
        """A profile's browser, for a page to show: the one that's open, if it's that profile's;
        else a new one, another profile's closed first."""
        async with self._turn:
            if self.profile == profile_id and self._task and not self._task.done():
                return
            browser = self.manager.solving.browser
            if browser.problem:
                raise JobError(browser.problem, 503)
            direct = profile_id == DIRECT_ID
            proxy = None if direct else await self.manager.store.get_proxy(profile_id)
            if not direct and proxy is None:
                raise JobError(f"Proxy profile {profile_id!r} no longer exists", 404)
            await self._close()
            if len(browser.sessions) >= browser.room:
                raise JobError("All of dl-ui's browsers are in use: try again when one closes")
            self.profile, self._told = profile_id, asyncio.Event()
            self._task = asyncio.create_task(self._run(proxy))

    async def close(self, profile_id: str | None = None) -> None:
        """Its browser closed (if it's ``profile_id``'s, where that's given), nothing of it left."""
        async with self._turn:
            if profile_id in (None, self.profile):
                await self._close()

    async def _close(self) -> None:
        task, self._task, self.profile = self._task, None, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.manager.solving.freed()

    async def screen(self, profile_id: str) -> Session:
        """A profile's browser, for a page to watch its screen: once its container's been told of
        it (its way out looked up first)."""
        told = self._told
        if self.profile != profile_id or self._task is None:
            raise JobError("The browser is not open", 404)
        await told.wait()
        if self.profile != profile_id or not (session := self.session) or session.ended.is_set():
            raise JobError("The browser has closed", 404)
        return session

    async def hand(self, profile_id: str, did: Sequence[tuple[Any, ...]]) -> None:
        """The user's input on its screen, played after what they did before it (``Hands``)."""
        session, hands = self.session, self._hands
        if self.profile != profile_id or session is None or hands is None or session.ended.is_set():
            raise JobError("The browser is not open", 409)
        hands.add(did)

    async def _run(self, given: ProxyProfile | None) -> None:
        """Its browser, till that ends or is closed, or no window has shown it for a while."""
        settings, via = self.manager.settings, given.name if given else "Direct"
        try:
            proxy, reach = await sandbox.pinned(given)
            url, env = proxy and proxy.url, dict(os.environ)
            exit_ = await check_proxy(url, settings.proxy_test_url, env)
            name = new_name()
            relay = settings.browser_dir / f"{name}.sock"
            order = {
                "relay": relay.name,
                "browse": True,
                "exit": {k: exit_.get(v) for k, v in (("address", "ip"), ("timezone", "timezone"))}
                | {"trip": exit_.get("trip")},
            }
            async with (
                way_out(relay, proxy, reach, lambda said: None, f"{via}'s own browser") as way,
                self.manager.solving.browser.open(name, **order) as session,
            ):
                self.session = session
                self._hands = Hands(
                    lambda: None if session.ended.is_set() else session, f"Browser via {via}"
                )
                self._told.set()
                log.info("Browser via %s opened", via)
                seen = time.monotonic()
                while True:
                    said = asyncio.create_task(session.next())
                    try:
                        await asyncio.wait(
                            [said, way], timeout=LOOK, return_when=asyncio.FIRST_COMPLETED
                        )
                    finally:
                        if not said.done():
                            said.cancel()
                    if said.done() and not said.cancelled():
                        message = said.result()
                        if message.get("say") == "ended":
                            why = words(message.get("why")) or message.get("how")
                            log.warning("Browser via %s exited unexpectedly: %s", via, why)
                            return
                        if message.get("say") == "fields":
                            session.type_at(boxes(message.get("boxes")))
                    if way.done():
                        log.warning("Browser via %s closed: its relay ended", via)
                        return
                    if session.screen is not None:
                        seen = time.monotonic()
                    elif time.monotonic() - seen > UNSEEN:
                        log.info("Browser via %s closed: no window is showing it", via)
                        return
        except asyncio.CancelledError:
            log.info("Browser via %s closed", via)
            raise
        except (OSError, UserError) as exc:
            log.warning("Could not open a browser via %s: %s", via, exc)
        finally:
            self.session, self._hands = None, None
            self._told.set()
            if self._task is asyncio.current_task():  # (over by itself: not closed)
                self._task = self.profile = None
                self.manager.solving.freed()
