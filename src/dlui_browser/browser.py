"""A Firefox with a desktop of its own, from an empty folder till there's nothing left of it.

Its processes are its display (Xvfb), its sound (PulseAudio, into nothing), its voices
(speech-dispatcher, where its desktop has some) and Firefox, each in a jail of its own (``jail``).
All they write is in one folder, in memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import random
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import NoReturn

from dlui_browser import debugger, desktops, extension, jail, protocol, settings
from dlui_browser.screen import Screen

log = logging.getLogger(__name__)

FOLDERS = Path("/runs")  # (a tmpfs)
FIREFOX = Path("/opt/firefox")
DISPLAYS = Path("/tmp/.X11-unix")
START = 90  # seconds each thing may take to start
GONE = 10  # seconds that what's killed may take to go

# The processes that the driver has started, of every run, by their pids. One is started, or they're
# counted, at a time: one that's just been started is no stray
_started: set[int] = set()
_counting = asyncio.Lock()


def version() -> dict[str, str]:
    """Firefox's version (162.0.2), and the day it was built (2026-12-15)."""
    lines = (FIREFOX / "application.ini").read_text().splitlines()
    said = dict(line.split("=", 1) for line in lines if "=" in line)
    day = said["BuildID"][:8]
    return {"firefox": said["Version"], "built": f"{day[:4]}-{day[4:6]}-{day[6:]}"}


def adopt() -> None:
    """Have what this program's processes leave behind stay under it (else it goes to the
    container's first process, where nobody could tell whose it was): what no run started
    itself, but is right under the driver, is a stray, which ``Browser.wipe`` ends."""
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1):  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")


class Browser:
    def __init__(self, order: protocol.Order, slot: int, hears: tuple[int, ...] = ()) -> None:
        self.order = order
        self.slot = slot  # its display's number, and its folder's name
        self.hears = hears  # the ports of the container's address servers (``stun.serve``)
        self.desktop = desktops.draw(len(os.sched_getaffinity(0)))
        self.folder = FOLDERS / str(slot)
        self.heard: asyncio.Queue[dict] = asyncio.Queue(1000)  # what its extension says
        self.asks: asyncio.Queue[dict] = asyncio.Queue()  # and what it's to do
        self.jail: jail.Jail | None = None  # Firefox's
        self.screen: Screen | None = None
        self.bar: list[int] | None = None  # where its address bar is, on its window (``browse``)
        self._debugging = self.folder / "home/debugger"
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._extension: asyncio.Server | None = None

    async def start(self) -> None:
        """Up to an empty Firefox, with the extension in it."""
        desktop, folder = self.desktop, self.folder
        self._write()

        display, seen = f":{self.slot}", DISPLAYS / f"X{self.slot}"
        width, height = desktop.screen
        await self._spawn(  # (-r: a key that's down for long isn't typed again and again)
            f"Xvfb {display} -screen 0 {width}x{height}x24 -nolisten tcp -ac -r",
            self._jail("its display", write="/tmp"),
        )
        await self._there(seen)
        self.screen = Screen(display)
        if jail.whose(self.screen.x.display.socket) != self._processes["its display"].pid:
            raise RuntimeError("the display is in use by another process")

        sound = folder / "sound/socket"
        await self._spawn(
            f"pulseaudio -n -F {folder}/sound/config --daemonize=no --exit-idle-time=-1"
            " --use-pid-file=no --disable-shm=yes",
            self._jail("its sound", write=sound.parent),
            HOME=str(sound.parent),
            XDG_RUNTIME_DIR=str(sound.parent),
        )
        await self._there(sound)
        heard = {"PULSE_SERVER": f"unix:{sound}"}

        voices = folder / "voices/socket"  # (named to Firefox even if there are none: it looks)
        if desktop.voices:
            await self._spawn(
                f"speech-dispatcher -s -t 0 -c unix_socket -S {voices}"
                f" -L {voices.parent} -P {voices.parent}/pid",
                self._jail(
                    "its voices",
                    write=voices.parent,
                    sockets={sound: self._processes["its sound"].pid},
                ),
                HOME=str(voices.parent),
                XDG_RUNTIME_DIR=str(voices.parent),
                **heard,
            )
            await self._there(voices)

        driver = folder / "driver"
        self._extension = await extension.listen(str(driver), self.heard.put_nowait, self.asks)
        cores = random.sample(sorted(os.sched_getaffinity(0)), desktop.processors)
        _, _, wide, high = desktop.window
        debugging = self._debugging
        self.jail = self.firefox()
        await self._spawn(
            f"{sys.executable} -I -S {Path(__file__).with_name('hold.py')}"
            f" {','.join(map(str, cores))} {FIREFOX}/firefox --no-remote"
            f" --profile {folder}/home/profile -width {wide} -height {high}"
            f" --start-debugger-server {debugging} about:blank",
            self.jail,
            DISPLAY=display,
            FONTCONFIG_FILE=str(desktops.FONTS / f"{desktop.fonts}.conf"),
            MOZ_ASSUME_USER_NS="0",  # (its own sandbox can't have namespaces in the jail)
            MOZ_CRASHREPORTER_DISABLE="1",
            SPEECHD_ADDRESS=f"unix_socket:{voices}",
            TZ=self.order.timezone,
            **heard,
        )
        await self.screen.window(desktop, START)
        await debugger.install(str(debugging), folder / "extension", START)
        if not self.order.taken:  # (else the user's at it, who answers what a page asks)
            await asyncio.wait_for(debugger.agree(str(debugging)), START)
        if self.order.browse:  # (where a link is typed, for a phone's keyboard)
            found = await asyncio.wait_for(debugger.bar(str(debugging)), START)
            self.bar = protocol.within(found, desktop.window)
        said = await asyncio.wait_for(self.heard.get(), START)  # (its first word)
        if "broken" in said:
            raise protocol.Wrong(protocol.words(said["broken"]) or "the plugin is invalid")

    async def open(self) -> None:
        """Its link, if there's one: typed into the address bar; or, if it's said to come from a
        page, as one that was clicked there."""
        assert self.screen
        link, referer = self.order.link, self.order.referer
        if link and referer:
            await asyncio.wait_for(debugger.follow(str(self._debugging), link, referer), START)
        self._debugging.unlink(missing_ok=True)  # (nobody finds it any more)
        if link and not referer:
            await self.screen.open(link)

    def firefox(self) -> jail.Jail:
        """Firefox's jail: it reaches its display, its sound, its voices, if it has some, the driver
        and its relay."""
        there = {
            "its display": DISPLAYS / f"X{self.slot}",
            "its sound": self.folder / "sound/socket",
            "its voices": self.folder / "voices/socket",
        }
        sockets: dict[str | Path, int | None] = {
            path: self._processes[what].pid
            for what, path in there.items()
            if what in self._processes
        }
        sockets |= {self.folder / "driver": os.getpid(), self.order.relay: None}
        return self._jail("Firefox", self.folder / "home", sockets, hears=self.hears)

    def _write(self) -> None:
        """Its folder, with what its processes read as they start."""
        folder = self.folder
        shutil.rmtree(folder, ignore_errors=True)
        for name in ("sound", "voices", "home/profile/chrome", "home/.config/gtk-3.0"):
            (folder / name).mkdir(parents=True)
        DISPLAYS.mkdir(mode=0o1777, exist_ok=True)
        (folder / "sound/config").write_text(
            "load-module module-null-sink sink_name=out rate=48000 channels=2\n"
            "load-module module-native-protocol-unix auth-anonymous=1"
            f" socket={folder}/sound/socket\n"
        )
        (folder / "home/.config/gtk-3.0/settings.ini").write_text(self.desktop.gtk)
        told = self.desktop.settings(version()["firefox"])
        if not self.order.browse:  # (what's asked in a profile's browser is the user's to answer)
            told = {**told, **settings.UNASKED}
            (folder / "home/profile/chrome/userChrome.css").write_text(settings.CHROME)
        (folder / "home/profile/user.js").write_text(settings.user_js(told))
        extension.write(folder / "extension", self.order, f"{folder}/driver")

    def _jail(
        self,
        what: str,
        write: str | Path,
        sockets: dict[str | Path, int | None] | None = None,
        hears: tuple[int, ...] | None = None,
    ) -> jail.Jail:
        return jail.Jail(
            to=jail.Nowhere(),
            write=(Path(write),),
            read=(FIREFOX, desktops.FONTS, self.folder / "extension"),
            sockets={str(path): pid for path, pid in (sockets or {}).items()},
            hears=hears,
            what=what,
            quiet=True,  # (pages do try this machine's ports: refused, and that's that)
        )

    async def _spawn(self, command: str, within: jail.Jail, **env: str) -> None:
        home = f"{self.folder}/home"
        usual = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "HOME": home, "TMPDIR": home}
        nothing = asyncio.subprocess.DEVNULL
        async with _counting:
            process = await jail.spawn(
                command.split(),
                within,
                env={**usual, **env},
                stdin=nothing,
                stdout=nothing,
                stderr=nothing,
                start_new_session=True,
            )
            _started.add(process.pid)
            self._processes[within.what] = process

    async def _there(self, socket: Path) -> None:
        """Once the process started last listens on a socket."""
        what, process = list(self._processes.items())[-1]
        until = time.monotonic() + START
        while not _exists(socket):
            if process.returncode is not None or time.monotonic() > until:
                raise RuntimeError(f"{what} did not start ({process.returncode})")
            await asyncio.sleep(0.02)

    async def broken(self) -> NoReturn:
        """Wait until something of it ends by itself, which it shouldn't."""
        ends = {asyncio.create_task(p.wait()): what for what, p in self._processes.items()}
        try:
            done, _ = await asyncio.wait(ends, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in ends:
                task.cancel()
        raise RuntimeError(f"{ends[done.pop()]} exited unexpectedly")

    async def wipe(self) -> None:
        """Nothing left of it: its processes, all they started, and its folder. What can't be
        ended takes the container along, which starts anew: a page that took a Firefox over could
        else be there still as the next one runs."""
        screen, self.screen = self.screen, None  # (what's still to be typed or pressed isn't)
        until = time.monotonic() + GONE
        while await self._kill():
            if time.monotonic() > until:
                log.critical(
                    "Run %s has processes that do not exit: stopping the container", self.slot
                )
                os._exit(1)
            await asyncio.sleep(0.02)
        for process in self._processes.values():
            await process.wait()
            _started.discard(process.pid)
        if self._extension:
            self._extension.close()
        if screen:
            with contextlib.suppress(Exception):  # (its display went first)
                screen.close()
        self._delete()

    async def _kill(self) -> bool:
        """Kill what's left of it: whether there was any."""
        async with _counting:
            mine = {process.pid for process in self._processes.values()}
            left, unsure = _under(mine, _started)
            for pid in left:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        return bool(left) or unsure

    def _delete(self) -> None:
        for path in (Path(f"/tmp/.X{self.slot}-lock"), DISPLAYS / f"X{self.slot}"):
            path.unlink(missing_ok=True)
        shutil.rmtree(self.folder, ignore_errors=True)
        if self.folder.exists():
            log.error("Run %s left files in %s", self.order.run, self.folder)


def _exists(path: Path) -> bool:
    return path.exists()


def _under(mine: set[int], started: set[int]) -> tuple[list[int], bool]:
    """The processes under those in ``mine``, themselves too, and the strays, with theirs: right
    under this one, but not ``started`` by it. By their parents alone, which a process can't
    change, as it can its session, say, or what it says of itself. And whether to look again: one
    went as they were looked through, which may have left another behind, or its end is still its
    parent's to hear of."""
    me, parents, dead, unsure = os.getpid(), {}, set(), False
    for process in Path("/proc").glob("[0-9]*"):
        try:
            state, parent = (process / "stat").read_text().rpartition(")")[2].split()[:2]
        except OSError:
            unsure = True
            continue
        parents[pid := int(process.name)] = int(parent)
        if state == "Z":
            dead.add(pid)
    found = []
    for pid in parents:
        top = pid
        while parents.get(top, me) != me:
            top = parents[top]
        if parents.get(top) != me or (top in started and top not in mine):
            continue
        if pid not in dead:
            found.append(pid)
        elif pid != top:
            unsure = True
        elif pid not in started:  # (a stray's end is this one's to hear of)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
    return found, unsure
