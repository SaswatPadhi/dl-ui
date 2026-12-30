"""A stand-in for the browser's container (docs/BROWSER.md, *Communication protocol*): its end of
the line, and for each link, what a test has a browser do there."""

from __future__ import annotations

import base64
import contextlib
import json
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tests.support.servers import _recv_exact, picture

HELLO = {
    "protocol": 1,
    "firefox": "162.0.2",
    "built": None,
    "curl": {"impersonate": "firefox147", "curves": "X25519MLKEM768:X25519:P-256:P-384:P-521"},
    "room": 2,
    "problem": None,
    "watch": True,
    "browse": True,
    "take": True,
}
# The headers that Firefox has ready for a file, but the host's
HEADERS = [
    ["User-Agent", "Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0"],
    ["Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"],
    ["Accept-Language", "en-US,en;q=0.9"],
    ["Accept-Encoding", "gzip, deflate, br, zstd"],
    ["Cookie", "session=its-own"],
    ["Sec-Fetch-Dest", "document"],
    ["Priority", "u=0, i"],
]


class Over(Exception):
    """dl-ui has had enough of a browser."""


class Visit:
    """A browser, at one link."""

    def __init__(self, container: StandIn, order: dict[str, Any]) -> None:
        self.container, self.order, self.name = container, order, order["run"]
        self.told: queue.Queue[dict[str, Any]] = queue.Queue()  # the user's hand
        self.watched: queue.Queue[dict[str, Any]] = queue.Queue()  # dl-ui's asks for its screen

    def screen(self, timeout: float = 20) -> Shown:
        """Its screen, as dl-ui next asks for it (a page watches it): its socket, connected."""
        message = self.watched.get(timeout=timeout)
        return Shown(self.container.folder / message["screen"])

    def say(self, what: str, **more: Any) -> None:
        self.container.say(say=what, run=self.name, **more)

    def captcha(self, color: str | None = "white", **more: Any) -> None:
        """One comes, looks so now, or (None) is gone."""
        look = color and base64.b64encode(picture(color, (300, 80))).decode()
        size = {"width": 300, "height": 80} if color else {}
        self.say("captcha", picture=look, **size, **more)

    def heard(self, do: str, timeout: float = 20) -> dict[str, Any]:
        """The next thing the user does, as dl-ui says it."""
        message = self.told.get(timeout=timeout)
        if message["do"] == "end":
            raise Over
        assert message["do"] == do, message
        return message

    def dragged(self) -> list[tuple[float, float]]:
        """Where the finger went, from where it was put down to where it was lifted (a mouse goes
        about before)."""
        way = [self.heard("point")]
        while not way[-1]["down"]:
            way = [self.heard("point")]
        while way[-1]["down"]:
            way.append(self.heard("point"))
        return [(point["x"], point["y"]) for point in way]

    def tapped(self) -> tuple[float, float]:
        return self.dragged()[0]

    def leads_to(self, url: str, **more: Any) -> None:
        """It ends with the file's request."""
        headers = [["Host", url.split("/")[2]], *HEADERS]
        self.ends("link", link={"url": url, "method": "GET", "headers": headers, "asked": False})

    def ends(self, how: str, **more: Any) -> None:
        self.container.visits.pop(self.name, None)
        self.say("ended", how=how, **more)

    def connect(self, host: str, port: int) -> tuple[int, socket.socket]:
        """A connection of a page's, by its way out: SOCKS5's answer, and the socket."""
        way = socket.socket(socket.AF_UNIX)
        way.settimeout(20)
        way.connect(str(self.container.folder / self.order["relay"]))
        way.sendall(b"\x05\x01\x00")
        assert _recv_exact(way, 2) == b"\x05\x00"
        name = host.encode()
        ask = b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack("!H", port)
        way.sendall(ask)
        return _recv_exact(way, 10)[1], way

    def get(self, host: str, path: str, port: int = 80) -> bytes:
        """A page of ``host``'s, as Firefox would have it."""
        code, way = self.connect(host, port)
        assert code == 0
        with way:
            way.sendall(
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
            )
            return b"".join(iter(lambda: way.recv(65536), b""))


Part = tuple[tuple[int, int, int, int], tuple[int, int, int]]  # where, and its color (in RGB)


def framed(
    size: tuple[int, int], parts: list[Part], mouse: tuple[int, int, bool] | None = None
) -> bytes:
    """A frame of the screen, but its first 5 bytes: its size, the mouse, and its parts."""
    mx, my, down = mouse or (0xFFFF, 0xFFFF, False)
    body = [struct.pack("<HHHHBH", *size, mx, my, down, len(parts))]
    for (x, y, w, h), (red, green, blue) in parts:
        body += [struct.pack("<HHHH", x, y, w, h), bytes((blue, green, red, 0)) * (w * h)]
    return b"".join(body)


class Shown:
    """A browser's screen, as the container sends it to dl-ui (docs/BROWSER.md, *Its screen*): a
    frame at a time, each once dl-ui has had the one before."""

    def __init__(self, path: Path) -> None:
        self.way = socket.socket(socket.AF_UNIX)
        self.way.settimeout(20)
        self.way.connect(str(path))

    def send(
        self,
        size: tuple[int, int],
        parts: list[Part],
        mouse: tuple[int, int, bool] | None = None,
    ) -> bool:
        """A frame: parts of the screen, each of one color (red, green, blue), and where the
        mouse is. Whether dl-ui has had it (False: it has let go of the screen)."""
        said = framed(size, parts, mouse)
        return self.raw(b"F" + struct.pack("<I", len(said)) + said)

    def raw(self, said: bytes) -> bool:
        """What's sent, as it is: whether dl-ui has had it."""
        try:
            self.way.sendall(said)
            return self.way.recv(1) == b"\x01"
        except OSError:
            return False

    def closed(self, timeout: float = 20) -> bool:
        """Whether dl-ui closes it, before long."""
        self.way.settimeout(timeout)
        try:
            return self.way.recv(1) == b""
        except TimeoutError:
            return False
        except OSError:
            return True


class StandIn:
    """The container, while the block lasts. ``script`` is what each link's browser does, in a
    thread of its own; ``visits``: those there are."""

    def __init__(self, folder: Path, script: Callable[[Visit], None], **hello: Any) -> None:
        self.folder, self.script, self.hello = folder, script, {**HELLO, **hello}
        self.usage: Callable[[], dict[str, Any]] | None = None  # its answer to "usage", if any
        self.visits: dict[str, Visit] = {}
        self.seen: list[Visit] = []  # all there were
        self.wrong: list[BaseException] = []  # what went wrong in a script
        self.gone = False  # (the block's over)
        self._line = socket.socket(socket.AF_UNIX)
        self._saying = threading.Lock()

    def __enter__(self) -> StandIn:
        until = time.monotonic() + 10
        while True:  # (again and again until dl-ui's there)
            try:
                self._line.connect(str(self.folder / "control.sock"))
                break
            except OSError:
                assert time.monotonic() < until, "dl-ui doesn't listen"
                time.sleep(0.05)
        self.say(say="hello", **self.hello)
        threading.Thread(target=self._hear, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.gone = True
        with contextlib.suppress(OSError):
            self._line.shutdown(socket.SHUT_RDWR)
        self._line.close()
        for visit in list(self.visits.values()):
            visit.told.put({"do": "end"})
        if exc == (None, None, None):
            assert not self.wrong, self.wrong

    def say(self, **message: Any) -> None:
        with self._saying:
            self._line.sendall(json.dumps(message).encode() + b"\n")

    def _hear(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in self._line.makefile("r", encoding="utf-8"):
                message = json.loads(line)
                if message["do"] == "run":
                    visit = self.visits[message["run"]] = Visit(self, message)
                    self.seen.append(visit)
                    threading.Thread(target=self._go, args=(visit,), daemon=True).start()
                elif message["do"] == "usage":  # (its container's: no run's)
                    if self.usage:
                        self.say(say="usage", **self.usage())
                elif (visit := self.visits.get(message.get("run"))) and message["do"] == "watch":
                    visit.watched.put(message)
                elif visit:
                    visit.told.put(message)

    def _go(self, visit: Visit) -> None:
        try:
            visit.say("opened", desktop="ubuntu-24.04")
            self.script(visit)
        except Over:
            with contextlib.suppress(OSError):  # (the container's gone too, maybe)
                visit.ends("stopped")
        except (OSError, AssertionError, queue.Empty) as exc:
            if self.gone and isinstance(exc, OSError):
                return  # (it had more to say, as the container went)
            self.wrong.append(exc)
            with contextlib.suppress(OSError):
                visit.ends("failed", why=f"the test's script: {exc!r}")
