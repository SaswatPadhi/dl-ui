"""All the container runs: it connects to dl-ui, by a socket in the folder they share, says what it
is, and has a browser do each link it's handed (``run``). With no dl-ui there, it waits for one;
as dl-ui goes away, its browsers go too."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
from collections.abc import Coroutine
from pathlib import Path

from dlui.machine import usage
from dlui_browser import browser, health, jail, stun
from dlui_browser.protocol import (
    CONTROL,
    CURL,
    MOST,
    SHARED,
    VERSION,
    Wrong,
    clicks,
    key,
    link_of,
    name,
    order,
    screen,
)
from dlui_browser.run import Run

log = logging.getLogger("dlui_browser")

LINE = 2 << 20  # bytes dl-ui may say at once
BEHIND = 8 << 20  # bytes not yet read by dl-ui, from which on the captcha's pictures wait
MANY = 8  # browsers at once
EACH, REST = 750 << 20, 250 << 20  # bytes of memory for each, and for all else
# The container's memory limit (its cgroup's): in cgroups' version 2, and in version 1
LIMITS = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")


def room(limits: tuple[str, ...] = LIMITS) -> int:
    """How many browsers at once there's memory for: the container's, if it has a limit."""
    memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    for limit in limits:
        with contextlib.suppress(OSError, ValueError):  # ("max": none)
            memory = min(memory, int(Path(limit).read_text()))
    return max(1, min(MANY, (memory - REST) // EACH))


def line(message: dict) -> bytes | None:
    """A message as it's sent, never longer than dl-ui takes: one that is would end what's said, for
    every browser. Of a page that's given up on (``ended``, ``stuck``), its picture is left out
    then, or its source too; None, for any other."""
    given_up = message["say"] in ("ended", "stuck")
    for much in ((), ("picture",), ("picture", "html"))[: 3 if given_up else 1]:
        less = {key: None if key in much else value for key, value in message.items()}
        said = json.dumps(less, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        if len(said) <= MOST:
            return said
    return None


class Driver:
    def __init__(self, problem: str | None = None) -> None:
        self.problem = problem  # why no browser can be opened here
        self.runs: dict[str, Run] = {}
        self.writer: asyncio.StreamWriter | None = None
        self.room = room()
        self.hears: tuple[int, ...] = ()  # the address servers' ports (``stun.serve``)
        self._tasks: set[asyncio.Task] = set()

    def say(self, message: dict) -> bool:
        """Tell dl-ui; whether it's been told (a captcha's picture isn't, if it lags behind: it'll
        be told of a later one)."""
        if self.writer is None or self.writer.is_closing():
            return False
        behind = self.writer.transport.get_write_buffer_size() > BEHIND
        if behind and message["say"] == "captcha" and message["picture"]:
            return False
        if (said := line(message)) is None:
            return False
        self.writer.write(said)
        return True

    def seen(self, inode: int | None) -> stun.Seen | None:
        """What an address server sees of the browser that a UDP socket is of."""
        for run in self.runs.values():
            jailed = run.browser.jail
            if jailed and inode in jailed.datagrams and run.order.address:
                return stun.Seen(run.order.address, run.order.trip)
        return None

    # --- dl-ui ----------------------------------------------------------------------------------

    async def serve(self, hello: dict) -> None:
        """Do what dl-ui says, for as long as it's there; then connect again."""
        away = False
        while True:
            try:
                path = str(SHARED / CONTROL)
                reader, self.writer = await asyncio.open_unix_connection(path, limit=LINE)
            except OSError as exc:
                if not away:
                    log.info("Waiting for dl-ui (%s: %s)", path, exc.strerror)
                away = True
                await asyncio.sleep(0.5)
                continue
            away = False
            log.info("Connected to dl-ui")
            try:
                self.say(hello)
                while line := await reader.readline():
                    self.obey(line)
            except (ConnectionError, ValueError) as exc:  # (ValueError: too long a line)
                log.warning("dl-ui: %s", exc)
            finally:
                self.writer.close()
                await self.stop()
            log.info("Lost connection to dl-ui")

    def obey(self, line: bytes) -> None:
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise Wrong("not an object")
        except ValueError as exc:
            return log.warning("Invalid message from dl-ui: %s", exc)
        do = message.get("do")
        try:
            if do == "run":
                return self.start(message)
            if do == "usage":  # (the container's, not a run's)
                return self.report()
            run = self.runs.get(name(message))
            if run is None:  # (it has just ended)
                return None
            if do == "point":
                spot = message.get("x"), message.get("y")
                run.does(run.point(*spot, message.get("down") is True))
            elif do == "write":
                run.does(run.write(_typed(message.get("text"))))
            elif do == "mouse":
                spot = message.get("x"), message.get("y")
                run.does(run.mouse(*spot, message.get("down") is True))
            elif do == "wheel":
                spot = message.get("x"), message.get("y")
                turned = clicks(message.get("down")), clicks(message.get("right"))
                run.does(run.wheel(*spot, *turned))
            elif do == "key":
                run.does(run.key(*key(message)))
            elif do == "type":
                run.does(run.typed(_typed(message.get("text"))))
            elif do == "open":
                run.open(link_of(message))
            elif do == "read":
                run.read(message.get("x"), message.get("y"))
            elif do == "mark":
                run.mark(message.get("as"))
            elif do == "watch":
                run.watch(screen(message))
            elif do == "end":
                run.stop()
            else:
                log.warning("Unknown request from dl-ui: %r", do)
        except Wrong as exc:
            log.warning("Invalid request from dl-ui: %s", exc)
            if do == "run":
                failed = {"say": "ended", "how": "failed", "why": str(exc)}
                self.say({**failed, "run": str(message.get("run"))[:64]})
        return None

    def report(self) -> None:
        """Tell dl-ui how much CPU time and memory this container has used (null if unknown)."""
        used = usage()
        said = {"at": used.at, "cpu": used.cpu, "memory": used.memory} if used else {}
        self.say({"say": "usage", "at": None, "cpu": None, "memory": None, **said})

    def start(self, message: dict) -> None:
        asked = order(message)
        if asked.run in self.runs:
            raise Wrong("run already in progress")
        if len(self.runs) >= self.room:
            raise Wrong(f"no room for another browser (memory for {self.room})")
        slots = {run.browser.slot for run in self.runs.values()}
        slot = min(set(range(1, MANY + 1)) - slots)
        self.runs[asked.run] = Run(asked, slot, self.say, self.hears)
        self._later(self._go(asked.run))

    async def _go(self, run: str) -> None:
        try:
            await self.runs[run].go()
        finally:
            del self.runs[run]

    def _later(self, work: Coroutine) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def health(self, _: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer the image's HEALTHCHECK (``health.py``): that all's well, or what isn't."""
        there = self.writer is not None and not self.writer.is_closing()
        writer.write((self.problem or (health.OK if there else "Not connected to dl-ui")).encode())
        writer.close()

    async def stop(self) -> None:
        """Every browser gone."""
        for run in self.runs.values():
            run.stop()
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _typed(text: object) -> str:
    """What's typed for the user: what a keyboard has of ASCII, with Enter."""
    if not isinstance(text, str) or len(text) > 400:
        raise Wrong("text is too long")
    if not all(letter == "\n" or " " <= letter <= "~" for letter in text):
        raise Wrong("text has characters that cannot be typed")
    return text


async def main() -> None:
    problem = await jail.problem()
    if problem:
        log.error("%s", problem)
    browser.adopt()
    driver = Driver(problem)
    driver.hears = await stun.serve(driver.seen)
    asked = await asyncio.start_unix_server(driver.health, health.ASKED)
    hello = {"say": "hello", "version": VERSION, **browser.version()}
    hello |= {"protocol": int(VERSION.split(".")[0])}  # (what dl-ui up to 3.9 goes by)
    hello |= {"curl": CURL, "room": driver.room, "problem": problem}
    log.info("Firefox %s, capacity %d", hello["firefox"], driver.room)
    serving = asyncio.create_task(driver.serve(hello))
    for told in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(told, serving.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await serving
    asked.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
