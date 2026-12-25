"""A Firefox with a desktop of its own, from an empty folder till there's nothing left of it.

Its processes are its display (Xvfb), its sound (PulseAudio, into nothing), its voices
(speech-dispatcher, where its desktop has some) and Firefox, each in a jail of its own (``jail``).
All they write is in one folder, in memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import NoReturn

from dlui_browser import debugger, desktops, extension, jail, protocol, settings, stun
from dlui_browser.screen import Screen

log = logging.getLogger(__name__)

FOLDERS = Path("/runs")  # (a tmpfs)
FIREFOX = Path("/opt/firefox")
DISPLAYS = Path("/tmp/.X11-unix")
START = 90  # seconds each thing may take to start


def version() -> dict[str, str]:
    """Firefox's version (162.0.2), and the day it was built (2026-12-15)."""
    lines = (FIREFOX / "application.ini").read_text().splitlines()
    said = dict(line.split("=", 1) for line in lines if "=" in line)
    day = said["BuildID"][:8]
    return {"firefox": said["Version"], "built": f"{day[:4]}-{day[4:6]}-{day[6:]}"}


class Browser:
    def __init__(self, order: protocol.Order, slot: int) -> None:
        self.order = order
        self.slot = slot  # its display's number, and its folder's name
        self.desktop = desktops.draw(len(os.sched_getaffinity(0)))
        self.folder = FOLDERS / str(slot)
        self.heard: asyncio.Queue[dict] = asyncio.Queue(1000)  # what its extension says
        self.jail: jail.Jail | None = None  # Firefox's
        self.screen: Screen | None = None
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._extension: asyncio.Server | None = None

    async def start(self) -> None:
        """Up to an empty Firefox, with the extension in it."""
        desktop, folder = self.desktop, self.folder
        self._write()

        display, seen = f":{self.slot}", DISPLAYS / f"X{self.slot}"
        width, height = desktop.screen
        await self._spawn(
            f"Xvfb {display} -screen 0 {width}x{height}x24 -nolisten tcp -ac",
            self._jail("its display", write="/tmp"),
        )
        await self._there(seen)
        self.screen = Screen(display)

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
                self._jail("its voices", write=voices.parent, sockets={sound}),
                HOME=str(voices.parent),
                XDG_RUNTIME_DIR=str(voices.parent),
                **heard,
            )
            await self._there(voices)

        driver = folder / "driver"
        self._extension = await extension.listen(str(driver), self.heard.put_nowait)
        cores = random.sample(sorted(os.sched_getaffinity(0)), desktop.processors)
        _, _, wide, high = desktop.window
        debugging = folder / "home/debugger"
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
        said = await asyncio.wait_for(self.heard.get(), START)  # (its first word)
        if "broken" in said:
            raise protocol.Wrong(protocol.words(said["broken"]) or "the recipe is broken")

    def firefox(self) -> jail.Jail:
        """Firefox's jail: it reaches its display, its sound, the driver and its relay."""
        own = {self.folder / name for name in ("sound/socket", "voices/socket", "driver")}
        display = DISPLAYS / f"X{self.slot}"
        sockets = {display, *own, self.order.relay}
        return self._jail("Firefox", self.folder / "home", sockets, hears=stun.PORTS)

    def _write(self) -> None:
        """Its folder, with what its processes read as they start."""
        folder, order = self.folder, self.order
        shutil.rmtree(folder, ignore_errors=True)
        for name in ("sound", "voices", "home/profile", "home/.config/gtk-3.0"):
            (folder / name).mkdir(parents=True)
        DISPLAYS.mkdir(mode=0o1777, exist_ok=True)
        (folder / "sound/config").write_text(
            "load-module module-null-sink sink_name=out rate=48000 channels=2\n"
            "load-module module-native-protocol-unix auth-anonymous=1"
            f" socket={folder}/sound/socket\n"
        )
        (folder / "home/.config/gtk-3.0/settings.ini").write_text(self.desktop.gtk)
        told = self.desktop.settings(version()["firefox"])
        (folder / "home/profile/user.js").write_text(settings.user_js(told))
        sockets = {"relay": order.relay, "driver": f"{folder}/driver"}
        extension.write(folder / "extension", recipe=order.recipe, **sockets)

    def _jail(
        self,
        what: str,
        write: str | Path,
        sockets: set[str | Path] | None = None,
        hears: tuple[int, ...] | None = None,
    ) -> jail.Jail:
        return jail.Jail(
            to=jail.Nowhere(),
            write=(Path(write),),
            read=(FIREFOX, desktops.FONTS, self.folder / "extension"),
            sockets=frozenset(map(str, sockets or ())),
            hears=hears,
            what=what,
            quiet=True,  # (pages do try this machine's ports: refused, and that's that)
        )

    async def _spawn(self, command: str, within: jail.Jail, **env: str) -> None:
        home = f"{self.folder}/home"
        usual = {"PATH": "/usr/bin", "LANG": "C.UTF-8", "HOME": home, "TMPDIR": home}
        nothing = asyncio.subprocess.DEVNULL
        self._processes[within.what] = await jail.spawn(
            command.split(),
            within,
            env={**usual, **env},
            stdin=nothing,
            stdout=nothing,
            stderr=nothing,
            start_new_session=True,
        )

    async def _there(self, socket: Path) -> None:
        """Once the process started last listens on a socket."""
        what, process = list(self._processes.items())[-1]
        until = time.monotonic() + START
        while not _exists(socket):
            if process.returncode is not None or time.monotonic() > until:
                raise RuntimeError(f"{what} didn't start ({process.returncode})")
            await asyncio.sleep(0.02)

    async def broken(self) -> NoReturn:
        """Wait until something of it ends by itself, which it shouldn't."""
        ends = {asyncio.create_task(p.wait()): what for what, p in self._processes.items()}
        try:
            done, _ = await asyncio.wait(ends, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in ends:
                task.cancel()
        raise RuntimeError(f"{ends[done.pop()]} ended by itself")

    async def wipe(self) -> None:
        """Nothing left of it: its processes, all they started, and its folder."""
        until = time.monotonic() + 10
        while (left := self._left()) and time.monotonic() < until:
            for pid in left:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            await asyncio.sleep(0.02)
        for process in self._processes.values():
            await process.wait()
        if self._extension:
            self._extension.close()
        if self.screen:
            with contextlib.suppress(Exception):  # (its display went first)
                self.screen.close()
        self._delete()

    def _left(self) -> list[int]:
        """Its processes: those in the sessions that the ones started here began, and any whose
        home is in its folder (one that was just being started, say)."""
        sessions = {process.pid for process in self._processes.values()}
        home = f"\0HOME={self.folder}/".encode()
        found = []
        for process in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError, ValueError):  # (gone meanwhile)
                stat = (process / "stat").read_text().rpartition(")")[2].split()
                state, session = stat[0], int(stat[3])
                if state == "Z":
                    continue
                if session in sessions or home in b"\0" + _environment(process):
                    found.append(int(process.name))
        return found

    def _delete(self) -> None:
        for path in (Path(f"/tmp/.X{self.slot}-lock"), DISPLAYS / f"X{self.slot}"):
            path.unlink(missing_ok=True)
        shutil.rmtree(self.folder, ignore_errors=True)
        if self.folder.exists():
            log.error("something of run %s is left in %s", self.order.run, self.folder)


def _exists(path: Path) -> bool:
    return path.exists()


def _environment(process: Path) -> bytes:
    try:
        return (process / "environ").read_bytes()
    except OSError:  # (one that hides it, as Firefox's do)
        return b""
