"""dl-ui's own image as it's built, run as anyone runs it, but on a network that leads nowhere:
what it takes for the Internet is on this machine (``world``), and all that leaves it is noted
(``packets``). Its tests need Docker, on this machine, and the image's name in ``DLUI_IMAGE``:
without it they're skipped (CI's Docker workflow has it)."""

from __future__ import annotations

import contextlib
import os
import platform
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tests.image.world import EXIT, MEGA, SITES, World, password
from tests.support.browser import StandIn
from tests.support.shares import CRAWLER

IMAGE = os.environ.get("DLUI_IMAGE", "")
# Addresses that are nobody's (6to4's relays' once), but the Internet's as far as dl-ui can tell:
# Direct goes to no others. This machine's there, and dl-ui's.
SUBNET, HERE, THERE = "192.88.99.0/24", "192.88.99.1", "192.88.99.3"
NAME = "dl-ui-tests"  # the network's, and dl-ui's container's
PACKETS = f"{NAME}-packets"  # the container's that notes them
FILES = Path(__file__).parent
HAS_BROWSER = platform.machine() == "x86_64"  # (dl-ui's, for file hosts, isn't for ARM)
# What a log isn't to say (a key in a link, it does: links are said as they are, but for passwords)
UNSAID = re.compile(r"planted-(?!key-)[\w.-]+")
# Sends a packet that ends those noted so far (``DlUi.packets``)
MARKER = f"import socket; socket.socket(type=socket.SOCK_DGRAM).sendto(b'', ('{HERE}', 9))"
MARKED = f"udp {HERE} 9"


def docker(*args: str | Path, check: bool = True) -> str:
    argv = ["docker", *map(str, args)]
    done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert done.returncode == 0 or not check, done.stdout
    return done.stdout.strip()


def until(check: Callable[[], Any], what: str, timeout: float = 60) -> Any:
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, what
        time.sleep(0.1)
    return found


class DlUi:
    """The image, running: its API, signed in to (``api``), and what leaked (``leaks``). The
    network it's on is another container's, which notes its packets from before it starts."""

    def __init__(self, world: World, folder: Path) -> None:
        self.world, self.folder = world, folder
        self.downloads = folder / "downloads"
        # Those that Direct goes to: a profile's own, only its proxy knows
        self.direct = [site for site in SITES if site.removesuffix(".test") not in world.proxies]
        self.api = httpx2.Client(base_url=f"http://{THERE}:8080", trust_env=False, timeout=90)
        self._read = 0  # of its log, so far

    def __enter__(self) -> DlUi:
        shutil.copytree(FILES / "config", self.folder / "config")
        plugin = self.folder / "config/cyberdrop-dl/plugins/shares.py"
        plugin.parent.mkdir(parents=True)
        plugin.write_text(CRAWLER)
        for name in ("downloads", "browser"):
            (self.folder / name).mkdir()
        (self.folder / "resolv.conf").write_text(f"nameserver {HERE}\n")  # (which doesn't answer)
        resolver = ["-v", f"{self.folder}/resolv.conf:/etc/resolv.conf:ro"]
        network = ["--network", NAME, "--ip", THERE, "--hostname", "planted-name-of-its-machine"]
        for site in self.direct:
            network += ["--add-host", f"{site}:{HERE}"]
        network += ["--cap-add", "NET_ADMIN", *resolver, "-v", f"{FILES}/packets.py:/packets.py:ro"]
        # The sites' CA is the one that the image trusts: its system's list, and Python's tools' own
        trusted = ["/etc/ssl/certs/ca-certificates.crt"]
        for python in ("python3", "/opt/cyberdrop-dl/bin/python"):
            whose = ["--entrypoint", python, IMAGE, "-c", "import certifi; print(certifi.where())"]
            trusted.append(docker("run", "--rm", *whose))
        notes = ["--entrypoint", "python3", IMAGE, "-I", "/packets.py", HERE]
        docker("run", "-d", "--name", PACKETS, *network, *notes)
        until(lambda: self._noted()[:1] == ["ready"], "packets aren't noted")
        user = os.getuid() or 1000
        settings = {
            "DOCKER_UID": user,
            "DOCKER_GID": user,
            "DLUI_PASSWORD": password("dl-ui"),
            "DLUI_PROXY_TEST_URL": f"https://{EXIT}:{self.world.secure}/ip",
            "DLUI_MIN_FREE_GB": 0,
            # (http://: by https://, megatools goes to MEGA's own key alone)
            "MEGATOOLS_API_URL": f"http://{MEGA}:{self.world.port}/",
        }
        options = [part for key, value in settings.items() for part in ("-e", f"{key}={value}")]
        for name, there in (("config",) * 2, ("downloads",) * 2, ("browser", "run/dl-ui-browser")):
            options += ["-v", f"{self.folder}/{name}:/{there}"]
        for there in trusted:
            options += ["-v", f"{self.world.ca}:{there}:ro"]
        docker(
            "run",
            "-d",
            "--name",
            NAME,
            "--network",
            f"container:{PACKETS}",
            *resolver,
            *options,
            IMAGE,
        )
        until(self._up, "dl-ui didn't start")
        signed_in = {"username": "admin", "password": password("dl-ui")}
        assert self.api.post("/api/auth/login", json=signed_in).status_code == 200
        self.tools = {tool["id"]: tool for tool in self.api.get("/api/tools").json()}
        return self

    def __exit__(self, *exc: object) -> None:
        self.api.close()

    def _up(self) -> bool:
        try:
            return self.api.get("/api/health").status_code == 200
        except httpx2.TransportError:
            return False

    def job(self, job: dict[str, Any]) -> dict[str, Any]:
        """A download as it is now."""
        return self.api.get(f"/api/jobs/{job['id']}").json()

    def log(self, job: dict[str, Any]) -> str:
        return self.api.get(f"/api/jobs/{job['id']}/log").text

    @contextlib.contextmanager
    def without_leaks(self, *ways: str) -> Iterator[None]:
        """The block's downloads go through ``ways``, and nothing leaks: which is looked at, and
        said, of a block that fails otherwise too."""
        try:
            yield
        except AssertionError as exc:
            exc.add_note("\n".join(["And what leaked:", *(self.leaks(*ways) or ["nothing"])]))
            raise
        leaked = self.leaks(*ways)
        assert not leaked, "\n".join(["What leaked:", *leaked])

    def leaks(self, *ways: str) -> list[str]:
        """What leaked since this was last asked, of downloads through ``ways``: packets to
        anywhere but where those lead (for Direct, its sites' names are looked up too), tries that
        dl-ui's jail stopped, secrets in its log, and what the world was told that it shouldn't
        have been."""
        ports = {way: [proxy.port] for way, proxy in self.world.proxies.items()}
        ports["direct"] = [self.world.port, self.world.secure]
        stray = self.packets() - {("tcp", HERE, port) for way in ways for port in ports[way]}
        if "direct" in ways:  # (their addresses, and how they speak https://: curl asks)
            how = [f"_{self.world.secure}._https.{site}" for site in self.direct]
            stray -= {("lookup", name, 53) for name in (*self.direct, *how)}
        log = docker("logs", NAME)[self._read :]
        self._read += len(log)
        found = [f"a packet to {to}:{port} ({kind})" for kind, to, port in sorted(stray)]
        found += [line for line in log.splitlines() if "killswitch" in line.lower()]
        found += [f"in its log: {secret}" for secret in {*UNSAID.findall(log)}]
        return found + self.world.told()

    def packets(self) -> set[tuple[str, str, int]]:
        """Where packets went since this was last asked: of what kind, to which address (or name,
        looked up) and port."""
        before = self._noted().count(MARKED)
        docker("exec", PACKETS, "python3", "-c", MARKER)
        noted = until(lambda: (now := self._noted()).count(MARKED) > before and now, "no marker")
        *_, start, end = (n for n, line in enumerate(noted) if line in ("ready", MARKED))
        return {
            (kind, to, int(port))
            for kind, to, port in (line.split() for line in noted[start + 1 : end])
        }

    @staticmethod
    def _noted() -> list[str]:
        return docker("logs", PACKETS).splitlines()


@pytest.fixture(scope="session")
def world() -> Iterator[World]:
    if not IMAGE:
        pytest.skip("needs dl-ui's image: DLUI_IMAGE=... pytest tests/image")

    def clear() -> None:
        docker("rm", "-fv", NAME, PACKETS, check=False)
        docker("network", "rm", NAME, check=False)

    clear()  # (what a run that was cut short left)
    docker("network", "create", "--internal", "--subnet", SUBNET, NAME)
    try:
        with World(HERE) as started:
            yield started
    finally:
        clear()


@pytest.fixture(scope="session")
def dlui(world, tmp_path_factory) -> Iterator[DlUi]:
    with DlUi(world, tmp_path_factory.mktemp("dl-ui")) as started:
        shared = started.folder / "browser"
        with StandIn(shared, world.visit) if HAS_BROWSER else contextlib.nullcontext():
            yield started
