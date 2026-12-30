"""Whether each proxy profile works now: asked again and again while a page wants to know (Settings'
Proxy profiles, or the link box's menu of them), each profile 5 s after its last answer, as its Test
asks (``check_proxy``: its exit's address, where that is, how long it took). Every page is told each
answer (``live`` events); nothing's kept once no page wants to know."""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING, Any

from dlui.proxies import DIRECT_ID, check_proxy

if TYPE_CHECKING:
    from dlui.queue import JobManager

AGAIN = 5.0  # seconds from a profile's answer to its next ask
WANTED = 15.0  # seconds a page's want lasts, unless it says it again (it does every 5 s)
LOOK = 0.5  # seconds between two looks at which profiles are due


class Liveness:
    def __init__(self, manager: JobManager) -> None:
        self.manager = manager
        self.found: dict[str, dict[str, Any]] = {}  # each profile's last answer, by its id
        self._asking: dict[tuple[str, str | None], asyncio.Task[None]] = {}  # (each, at its proxy)
        self._until = 0.0  # (time.monotonic) while a page wants to know
        self._task: asyncio.Task[None] | None = None

    def want(self) -> None:
        """A page wants to know, for a while more (``WANTED``)."""
        self._until = time.monotonic() + WANTED
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._keep())

    def moved(self, profile: str) -> None:
        """A profile goes to another proxy now: what the old one answered isn't its, nor what's on
        its way. Every page is told so (a ``live`` event with no answer), and the new one is asked
        at the next look."""
        for one in [one for one in self._asking if one[0] == profile]:
            self._asking.pop(one).cancel()
        if self.found.pop(profile, None):
            self.manager.bus.publish("live", {"profile": profile})

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _keep(self) -> None:
        """Each profile asked, again and again, while a page wants to know."""
        asking = self._asking
        due: dict[tuple[str, str | None], float] = {}
        try:
            while time.monotonic() < self._until:
                urls: dict[str, str | None] = {DIRECT_ID: None}
                urls |= {p.id: p.url for p in await self.manager.store.list_proxies()}
                for gone in self.found.keys() - urls.keys():
                    del self.found[gone]
                for one, task in list(asking.items()):
                    if task.done():
                        due[one] = time.monotonic() + AGAIN
                    if task.done() or one not in urls.items():  # (it's elsewhere now, or gone)
                        task.cancel()
                        del asking[one]
                for one in urls.items():
                    if one not in asking and due.get(one, 0) <= time.monotonic():
                        asking[one] = asyncio.create_task(self._ask(*one))
                await asyncio.sleep(LOOK)
        finally:
            for task in asking.values():
                task.cancel()
            await asyncio.gather(*asking.values(), return_exceptions=True)
            asking.clear()
            self.found.clear()

    async def _ask(self, profile_id: str, url: str | None) -> None:
        found = await check_proxy(url, self.manager.settings.proxy_test_url, dict(os.environ))
        self.found[profile_id] = found
        self.manager.bus.publish("live", {"profile": profile_id, **found})
        if found.get("ip"):  # (shielded: what waited for MEGA's quota goes on, whoever leaves)
            await asyncio.shield(self.manager.quotas.exit_seen(profile_id, found["ip"]))
