"""dl-ui's half, for the browser's image to be tried with (docs/BROWSER.md): the folder of
sockets they share, the messages, and each run's relay, which leads to servers of the tests'.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from tests.browser.hosts import AUTHORITY, HOSTS
from tests.support.servers import _ProxyState, _recv_exact, _Socks5Handler, _Threaded

ROOT = Path(__file__).parents[2]
EXIT = {"address": "203.0.113.9", "trip": 0.06, "timezone": "Europe/Amsterdam"}
# As the compose file in README.md has it (Adding the browser)
SEALED = """--network none --read-only --cap-drop ALL --security-opt no-new-privileges
    --tmpfs /tmp:noexec,nosuid,nodev,mode=1777,size=16m
    --tmpfs /runs:noexec,nosuid,nodev,mode=1777,size=2g
    --pids-limit 2048 --memory 3g""".split()
if Path("/proc/net/if_inet6").exists():  # (else the container doesn't start with it)
    SEALED += ["--sysctl", "net.ipv6.conf.all.disable_ipv6=1"]


def given_options() -> list[str]:
    """``docker run``'s, as the environment has them: this repository's driver, mounted over the
    image's, say (docs/DEVELOPMENT.md)."""
    return os.environ.get("DLUI_BROWSER_OPTIONS", "").split()


def docker(*args: str | Path) -> str:
    done = subprocess.run(["docker", *map(str, args)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 100
    state: _ProxyState


class Relay(_Threaded):
    """A run's way out: SOCKS5 on a local socket. It knows the hosts it's given, on the ports it's
    given, and no other; ``asked``: what was asked of it."""

    def __init__(self, path: Path, hosts: tuple[str, ...], ports: dict[int, int]) -> None:
        self._server = _UnixServer(str(path), _Socks5Handler)
        path.chmod(0o666)
        known = dict.fromkeys(hosts, "127.0.0.1")
        self._server.state = _ProxyState(known, ports)

    @property
    def asked(self) -> set[tuple[str, int]]:
        return {(host, port) for _, host, port in self._server.state.connections}


class Run:
    """One browser, as dl-ui sees it."""

    def __init__(self, half: Half, name: str, relay: Relay) -> None:
        self.half, self.name, self.relay = half, name, relay
        self.said: queue.Queue[dict] = queue.Queue()
        self.heard: list[str] = []  # each kind of message so far
        self.recorded: list[dict] = []  # what it said of what the user did (``seen``)

    def next(self, *kinds: str, timeout: float = 90) -> dict:
        """The next message of one of these kinds."""
        until = time.monotonic() + timeout
        while True:
            try:
                message = self.said.get(timeout=max(0, until - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"none of {kinds} came, after {self.heard}") from None
            self.heard.append(message["say"])
            if message["say"] == "seen":
                self.recorded.append(message["seen"])
            if message["say"] in kinds:
                return message
            assert message["say"] != "ended", message | {"picture": None, "html": None}

    def point(self, x: int, y: int, down: bool) -> None:
        self.half.say(do="point", run=self.name, x=x, y=y, down=down)
        time.sleep(0.05)

    def tap(self, x: int, y: int) -> None:
        self.point(x, y, True)
        self.point(x, y, False)

    def write(self, text: str) -> None:
        self.half.say(do="write", run=self.name, text=text)

    # (taken over: anywhere on its window)

    def mouse(self, x: int, y: int, down: bool) -> None:
        self.half.say(do="mouse", run=self.name, x=x, y=y, down=down)
        time.sleep(0.05)

    def click(self, x: int, y: int) -> None:
        self.mouse(x, y, True)
        self.mouse(x, y, False)

    def wheel(self, x: int, y: int, down: int) -> None:
        self.half.say(do="wheel", run=self.name, x=x, y=y, down=down, right=0)

    def key(self, key: str, **held: bool) -> None:
        self.half.say(do="key", run=self.name, key=key, **held)

    def type(self, text: str) -> None:
        self.half.say(do="type", run=self.name, text=text)

    def read(self, x: int, y: int) -> dict | None:
        """What's at a place on its window."""
        self.half.say(do="read", run=self.name, x=x, y=y)
        return self.next("read")["found"]

    def mark(self, kind: str) -> None:
        """Say what that was."""
        self.half.say(do="mark", run=self.name, **{"as": kind})

    def open(self, link: str) -> None:
        """A pop-up that it closed, after all."""
        self.half.say(do="open", run=self.name, link=link)

    def seen(self, *kinds: str, timeout: float = 30) -> dict:
        """The next thing recorded of one of these kinds (``recorded`` has all of them)."""
        until = time.monotonic() + timeout
        while True:
            seen = self.next("seen", timeout=until - time.monotonic())["seen"]
            if seen["k"] in kinds:
                return seen

    def end(self) -> None:
        self.half.say(do="end", run=self.name)

    @contextlib.contextmanager
    def watched(self) -> Iterator[Screen]:
        """Its screen, as dl-ui watches it (``watch``): sent to a socket of dl-ui's, till the
        block's over."""
        path = self.half.folder / f"{self.name}.screen.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(path))
        path.chmod(0o666)
        listener.listen(1)
        listener.settimeout(60)
        try:
            self.half.say(do="watch", run=self.name, screen=path.name)
            way, _ = listener.accept()
            with way:
                way.settimeout(60)
                yield Screen(way)
        finally:
            listener.close()
            path.unlink()


class Screen:
    """A run's screen, as its container sends it (docs/BROWSER.md, *Its screen*): kept whole."""

    def __init__(self, way: socket.socket) -> None:
        self.way = way
        self.size: tuple[int, int] | None = None
        self.pixels = bytearray()
        self.mouse: tuple[int, int, bool] | None = None

    def next(self) -> list[tuple[int, int, int, int]]:
        """The next frame, put on the screen, and said to be had: the parts it changed."""
        head = _recv_exact(self.way, 5)
        assert head[:1] == b"F", head
        body = _recv_exact(self.way, struct.unpack("<I", head[1:])[0])
        width, height, mx, my, down, count = struct.unpack_from("<HHHHBH", body)
        if self.size != (width, height):
            self.size, self.pixels = (width, height), bytearray(width * height * 4)
        at, parts = 11, []
        for _ in range(count):
            x, y, w, h = struct.unpack_from("<HHHH", body, at)
            at += 8
            for row in range(h):
                start = ((y + row) * width + x) * 4
                self.pixels[start : start + w * 4] = body[at : at + w * 4]
                at += w * 4
            parts.append((x, y, w, h))
        assert at == len(body), (at, len(body))
        self.mouse = None if mx == 0xFFFF else (mx, my, bool(down))
        self.way.sendall(b"\x01")
        return parts


class Half:
    """The browser's container, started, and dl-ui's end of it."""

    def __init__(self, image: str, *options: str) -> None:
        self.image, self.options = image, options
        self.runs: dict[str, Run] = {}
        self.greetings: queue.Queue[dict] = queue.Queue()
        self.usages: queue.Queue[dict] = queue.Queue()  # its container's usage reports

    def __enter__(self) -> Half:
        self.folder = Path(tempfile.mkdtemp(prefix="dl-ui-browser-"))
        self.folder.chmod(0o755)
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.folder / "control.sock"))
        (self.folder / "control.sock").chmod(0o666)
        self.listener.listen()
        threading.Thread(target=self._listen, daemon=True).start()
        shared = f"{self.folder}:/run/dl-ui-browser:ro"
        trusted = ["-v", f"{AUTHORITY}:/etc/firefox/tests.pem:ro"]
        trusted += ["-v", f"{self._policies()}:/etc/firefox/policies/policies.json:ro"]
        options = [*SEALED, "-v", shared, *trusted, *self.options]
        self.container = docker("run", "-d", *options, self.image)
        try:
            self.hello = self.greetings.get(timeout=60)
        except queue.Empty:
            logs = self.logs()
            self.__exit__()
            raise AssertionError(f"the browser's container said nothing: {logs}") from None
        return self

    def __exit__(self, *exc: object) -> None:
        docker("rm", "-f", self.container)
        self.listener.close()
        shutil.rmtree(self.folder)

    def _policies(self) -> Path:
        """The image's own, and the tests' certificates trusted."""
        policies = json.loads((ROOT / "docker/dlui_browser/policies.json").read_text())
        policies["policies"]["Certificates"] = {"Install": ["/etc/firefox/tests.pem"]}
        path = self.folder / "policies.json"
        path.write_text(json.dumps(policies))
        return path

    def _listen(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                self.conn, _ = self.listener.accept()
                with self.conn, self.conn.makefile("rb") as lines:
                    for line in lines:
                        message = json.loads(line)
                        if message["say"] == "hello":
                            self.greetings.put(message)
                        elif message["say"] == "usage":  # (its container's: no run's)
                            self.usages.put(message)
                        else:
                            self.runs[message["run"]].said.put(message)

    def hang_up(self) -> None:
        self.conn.shutdown(socket.SHUT_RDWR)

    def say(self, **message: object) -> None:
        self.conn.sendall(json.dumps(message).encode() + b"\n")

    @contextlib.contextmanager
    def run(self, link: str, plugin: dict | None, port: int, **more: object) -> Iterator[Run]:
        """A browser for a link; its relay knows the stand-in hosts, all on ``port``."""
        name = f"run{len(self.runs) + 1}"
        with Relay(self.folder / f"{name}.sock", HOSTS, {443: port, 80: port}) as relay:
            run = self.runs[name] = Run(self, name, relay)
            order = {"relay": f"{name}.sock", "link": link, "plugin": plugin, "exit": EXIT}
            self.say(do="run", run=name, **(order | more))
            try:
                yield run
            finally:
                if "ended" not in run.heard:
                    run.end()
                    with contextlib.suppress(AssertionError):
                        run.next("ended", timeout=30)
                os.unlink(self.folder / f"{name}.sock")

    # --- the container, from outside --------------------------------------------------------

    def logs(self) -> str:
        done = subprocess.run(["docker", "logs", self.container], capture_output=True, text=True)
        return done.stdout + done.stderr

    def python(self, code: str) -> str:
        """What a few lines of Python print, run in it."""
        return docker("exec", self.container, "python3", "-c", code)
