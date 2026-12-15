"""The tools' jail: every process dl-ui starts runs in one (``jailer``), which the kernel
keeps, whatever the tool does. This is dl-ui's side of it:

- ``Jail``: what a process may read and write, and where it may connect (its proxy;
  ``None``: anywhere, for Direct).
- ``spawn``: start a process in its jail.
- ``Secret``: an argument that names a file in memory, for what a command line mustn't say
  (any process can read one).
- ``Broker``: answers the jails' ``connect()`` calls. To the jail's proxy, it connects a
  socket of its own (``TCP_NODELAY`` and keepalive, as the tools set them; the tool's
  socket's non-blocking and close-on-exec flags) and puts it in place of the tool's
  (``SECCOMP_IOCTL_NOTIF_ADDFD``): so the address the tool passed is read once, and
  nothing it does with its memory after can change where it goes. Anywhere else: refused
  (``EPERM``), and said in the job's log. A local (Unix) socket: none there (``ENOENT``,
  which musl takes for no nscd).
- ``check``: dl-ui starts only where the jail works.
- ``Beneath``: a path in a folder the tools write too, which dl-ui opens itself, never through
  a link (``safefs``), for a jail's rule to be on what it opened.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import fcntl
import ipaddress
import json
import logging
import os
import select
import shutil
import socket
import struct
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from dlui import safefs

if TYPE_CHECKING:
    from dlui.downloaders.base import RunContext
    from dlui.proxies import ProxyProfile

log = logging.getLogger(__name__)

JAILER = Path(__file__).with_name("jailer.py")
# More for every jail to read, and to write (the tests': their tools, their hooks' logs).
EXTRA_READ: list[Path] = []
EXTRA_WRITE: list[Path] = []

# memfd's seals (linux/fcntl.h): its size and contents as they are
_F_ADD_SEALS = 1033
_SEALED = 0x1 | 0x2 | 0x4 | 0x8  # F_SEAL_SEAL, _SHRINK, _GROW, _WRITE

# seccomp's listener (linux/seccomp.h)
_RECV, _SEND, _ID_VALID, _ADDFD = 0xC0502100, 0xC0182101, 0x40082102, 0x40182103
_ADDFD_FLAG_SETFD = 1
_KEEPALIVE = 60  # seconds, curl's


Address = tuple[str, int]


def address(host: str, port: int) -> Address:
    """An address as the broker compares them: an IPv4-mapped IPv6 one as its IPv4 one."""
    ip = ipaddress.ip_address(host.strip("[]"))
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip), port


@dataclass(frozen=True)
class Beneath:
    """A path in a folder the tools write too (the downloads, say: a tool could swap a folder on
    its way for a link, to dl-ui's database), for a jail's rule: dl-ui opens it from ``root``
    as it spawns the jail, never through a link (``links``: but those that stay in ``root``, a
    downloaded file's), and the rule is on what it opened, whatever the path is by then."""

    root: Path
    path: Path
    links: bool = False


@dataclass(eq=False)
class Jail:
    """What a process (and all it starts) may reach. ``to``: where it may connect, by IP
    address; ``None``: anywhere (Direct)."""

    to: frozenset[Address] | None
    write: tuple[Path | Beneath, ...] = ()
    read: tuple[Path | Beneath, ...] = ()
    what: str = "a tool"  # for the server log
    refused: Callable[[str], None] | None = None  # told of each refusal, in the loop's thread
    quiet: bool = False  # refusals not logged (expected ones)
    refusals: list[str] = field(default_factory=list)
    loop: asyncio.AbstractEventLoop | None = None

    def refuse(self, text: str) -> None:
        """(In the broker's thread.)"""
        self.refusals.append(text)
        if not self.quiet:
            log.warning("killswitch: refused %s, from %s", text, self.what)
        if self.refused and self.loop and not self.loop.is_closed():
            with contextlib.suppress(RuntimeError):  # (a loop shutting down)
                self.loop.call_soon_threadsafe(self.refused, text)


async def pinned(
    proxy: ProxyProfile | None,
) -> tuple[ProxyProfile | None, frozenset[Address] | None]:
    """A profile as the tools get it, at its proxy's address, and where its tools may
    connect: there alone (``None`` for Direct: anywhere). Its host name is looked up here:
    the tools can't look up names. One that can't be found is left as it is, for its tools
    to fail to find too, saying so (they can't connect anywhere). An ``https://`` proxy
    keeps its name, which its certificate is for: the tools find it in /etc/hosts
    (Docker's ``extra_hosts``), or not at all."""
    if proxy is None:
        return None, None
    parts = urlsplit(proxy.url)
    host, port = parts.hostname or "", parts.port or 0
    try:
        found = [str(ipaddress.ip_address(host))]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            return proxy, frozenset()
        found = list(dict.fromkeys(str(info[4][0]) for info in infos))
        if parts.scheme != "https":
            ip = found[0]
            auth = parts.netloc.rpartition("@")[0]
            netloc = f"{auth}@" if auth else ""
            netloc += f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
            proxy = replace(proxy, url=f"{parts.scheme}://{netloc}")
    return proxy, frozenset(address(ip, port) for ip in found)


def tools_jail(ctx: RunContext, what: str, **kwargs) -> Jail:
    """The jail of a job's tools: they write the downloads, the job's own folder and its
    profile's cache, read their own config files, and connect only to its proxy."""
    config = {
        "ytdlp": ("yt-dlp",),
        "gallerydl": ("gallery-dl", "yt-dlp"),  # (it can hand videos to yt-dlp)
        "curl": ("curl",),
        "megatools": ("megatools",),
    }
    read = [ctx.config_dir / name for name in config.get(ctx.tool, ())]
    # Their plugins, which may be links to folders elsewhere (see the tools' _shared)
    plugins = [name for name in config.get(ctx.tool, ()) if name in ("yt-dlp", "gallery-dl")]
    read += [ctx.config_dir / name / "plugins" for name in plugins]
    write = [ctx.download_dir, ctx.job_dir, ctx.config_dir / "archive", _deno_dir()]
    if ctx.cache_dir:
        write.append(ctx.cache_dir)
    if ctx.ffmpeg:
        read.append(ctx.ffmpeg)
    return Jail(to=ctx.reach, write=tuple(write), read=tuple(read), what=what, **kwargs)


def _deno_dir() -> Path:
    """Where Deno (yt-dlp's, for YouTube) keeps its caches."""
    if deno := os.environ.get("DENO_DIR"):
        return Path(deno)
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache) / "deno"


def readable() -> list[Path]:
    """What every jail may read and run: the system, Python, dl-ui, and the tools (PATH)."""
    paths = ["/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/etc", "/proc", "/sys", "/dev"]
    paths += [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
    paths += [str(Path(__file__).resolve().parent.parent)]  # dl-ui's own, in any install
    paths += [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    return [Path(p) for p in dict.fromkeys(paths)] + EXTRA_READ


def writable(paths: Iterable[Path | Beneath]) -> list[Path | Beneath]:
    return [*paths, Path("/dev/null"), *EXTRA_WRITE]


# --- the broker -------------------------------------------------------------------------------


class Broker:
    """Answers every jail's ``connect()`` calls, in a thread of its own; blocking ones (the
    tool's socket is), in a few more. If it stops, every listener closes, and every
    connection the jails try fails (``ENOSYS``)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._epoll: select.epoll | None = None
        self._jails: dict[int, Jail] = {}
        self._broken = False
        self._workers = ThreadPoolExecutor(8, thread_name_prefix="dl-ui-connect")

    def watch(self, listener: int, jail: Jail) -> None:
        with self._lock:
            if self._broken:
                os.close(listener)
                raise RuntimeError("the tools' connection broker stopped")
            if self._epoll is None:
                self._epoll = select.epoll()
                threading.Thread(target=self._serve, name="dl-ui-broker", daemon=True).start()
            self._jails[listener] = jail
            self._epoll.register(listener, select.EPOLLIN)

    def _forget(self, listener: int) -> None:
        with self._lock:
            if self._jails.pop(listener, None) is not None:
                with contextlib.suppress(OSError):
                    self._epoll.unregister(listener)
                os.close(listener)

    def _serve(self) -> None:
        try:
            while True:
                for listener, events in self._epoll.poll():
                    if events & select.EPOLLIN:
                        self._answer(listener)
                    elif events & (select.EPOLLHUP | select.EPOLLERR):  # nothing left in it
                        self._forget(listener)
        except BaseException:
            log.exception("The tools' connection broker stopped: their connections fail")
            with self._lock:
                self._broken = True
            for listener in list(self._jails):
                self._forget(listener)
            raise

    def _answer(self, listener: int) -> None:
        jail = self._jails.get(listener)
        notif = bytearray(80)  # struct seccomp_notif
        try:
            fcntl.ioctl(listener, _RECV, notif)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.EINTR):  # (a call given up meanwhile)
                self._forget(listener)
            return
        nid, pid = struct.unpack_from("=QI", notif)
        args = struct.unpack_from("=6Q", notif, 32)
        if jail is None:
            return self._reply(listener, nid, errno.EPERM)
        try:
            self._connect(listener, jail, nid, pid, args)
        except Exception:
            log.exception("killswitch: couldn't answer %s", jail.what)
            self._reply(listener, nid, errno.EPERM)

    def _connect(self, listener: int, jail: Jail, nid: int, pid: int, args: tuple) -> None:
        tool_fd = ctypes.c_int(args[0] & 0xFFFFFFFF).value
        raw = _memory(listener, nid, pid, args[1], min(args[2] & 0xFFFFFFFF, 128))
        if raw is None:  # (gone, or its memory out of reach: refused, as it can't be asked)
            if _valid(listener, nid):
                jail.refuse(f"a connection it couldn't be asked about ({_name(pid)})")
            return self._reply(listener, nid, errno.EPERM)
        family = struct.unpack_from("=H", raw)[0] if len(raw) >= 2 else -1
        if family == socket.AF_UNIX:
            return self._reply(listener, nid, errno.ENOENT)
        target = _target(raw)
        if target is None:
            return self._reply(listener, nid, errno.EAFNOSUPPORT)
        where, connect_to = target
        if jail.to is not None and where not in jail.to:
            jail.refuse(f"a connection to {_text(where)} ({_name(pid)})")
            return self._reply(listener, nid, errno.EPERM)
        flags = _flags(pid, tool_fd)
        if flags is None:
            return self._reply(listener, nid, errno.ENOTSOCK)
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, _KEEPALIVE)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _KEEPALIVE)
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            if flags & os.O_NONBLOCK:  # as the kernel would: in progress, for it to wait on
                sock.setblocking(False)
                self._place(listener, nid, sock, tool_fd, flags, sock.connect_ex(connect_to))
            else:  # it waits until connected: not the broker
                self._workers.submit(
                    self._blocking, listener, nid, sock, tool_fd, flags, connect_to
                )
                sock = None
        finally:
            if sock is not None:
                sock.close()

    def _blocking(self, listener, nid, sock, tool_fd, flags, connect_to) -> None:
        with sock:
            try:
                self._place(listener, nid, sock, tool_fd, flags, sock.connect_ex(connect_to))
            except Exception:
                log.exception("killswitch: a blocking connection failed")
                self._reply(listener, nid, errno.EPERM)

    def _place(self, listener, nid, sock, tool_fd, flags, error: int) -> None:
        """The connected (or connecting) socket in place of the tool's, then the answer."""
        if error not in (0, errno.EINPROGRESS):
            return self._reply(listener, nid, error)
        cloexec = os.O_CLOEXEC if flags & os.O_CLOEXEC else 0
        addfd = struct.pack("=QIIII", nid, _ADDFD_FLAG_SETFD, sock.fileno(), tool_fd, cloexec)
        try:
            fcntl.ioctl(listener, _ADDFD, addfd)
        except OSError:  # (the call given up meanwhile)
            return
        self._reply(listener, nid, error)

    @staticmethod
    def _reply(listener: int, nid: int, error: int) -> None:
        with contextlib.suppress(OSError):  # (the call given up meanwhile)
            fcntl.ioctl(listener, _SEND, struct.pack("=QqiI", nid, 0, -error, 0))


def _valid(listener: int, nid: int) -> bool:
    try:
        fcntl.ioctl(listener, _ID_VALID, struct.pack("=Q", nid))
    except OSError:
        return False
    return True


def _memory(listener: int, nid: int, pid: int, where: int, size: int) -> bytes | None:
    """``size`` bytes of a jailed thread's memory, while it's still in its call."""
    try:
        fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not _valid(listener, nid):  # (its pid is still that thread's)
            return None
        data = os.pread(fd, size, where)
        return data if _valid(listener, nid) else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _flags(pid: int, fd: int) -> int | None:
    """A jailed process's descriptor's flags, if it's a socket."""
    try:
        if not os.readlink(f"/proc/{pid}/fd/{fd}").startswith("socket:"):
            return None
        with open(f"/proc/{pid}/fdinfo/{fd}", encoding="ascii") as info:
            for line in info:
                if line.startswith("flags:"):
                    return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return None


def _target(raw: bytes) -> tuple[Address, tuple] | None:
    """Where a ``sockaddr`` goes, as the broker compares it, and as Python connects to it."""
    family = struct.unpack_from("=H", raw)[0]
    if family == socket.AF_INET and len(raw) >= 8:
        port = struct.unpack_from("!H", raw, 2)[0]
        ip = socket.inet_ntop(socket.AF_INET, raw[4:8])
        return address(ip, port), (ip, port)
    if family == socket.AF_INET6 and len(raw) >= 24:
        port, flowinfo = struct.unpack_from("!HI", raw, 2)
        scope = struct.unpack_from("=I", raw, 24)[0] if len(raw) >= 28 else 0
        ip = socket.inet_ntop(socket.AF_INET6, raw[8:24])
        return address(ip, port), (ip, port, flowinfo, scope)
    return None


def _text(where: Address) -> str:
    ip, port = where
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


def _name(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as comm:
            return comm.read().strip()
    except OSError:
        return f"pid {pid}"


broker = Broker()


# --- starting a jailed process ----------------------------------------------------------------


class Secret(str):
    """An argument that names a file of its own, for what a command line mustn't say (a
    proxy's password: any process can read a command line, /proc/PID/cmdline): ``spawn``
    puts ``text`` in a file in memory alone (memfd), sealed and the process's own to read,
    and names it as /proc/self/fd/N, which the processes it starts can read too, while
    they have it open (megatools_run passes it on). Till then, and in logs, it reads
    ``<name>``."""

    text: str

    def __new__(cls, name: str, text: str) -> Secret:
        secret = super().__new__(cls, f"<{name}>")
        secret.text = text
        return secret


def _memfd(secret: Secret) -> int:
    fd = os.memfd_create(f"dl-ui-{secret[1:-1]}", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        data = memoryview(secret.text.encode())
        while data:
            data = data[os.write(fd, data) :]
        os.fchmod(fd, 0o600)  # (megatools warns of a password others could read)
        fcntl.fcntl(fd, _F_ADD_SEALS, _SEALED)
    except BaseException:
        os.close(fd)
        raise
    return fd


async def spawn(
    argv: list[str], jail: Jail, *, env: dict[str, str], **kwargs
) -> asyncio.subprocess.Process:
    """``asyncio.create_subprocess_exec(*argv, env=env, **kwargs)``, in ``jail``. A tool
    that isn't installed raises ``FileNotFoundError``, as it does. Each ``Secret`` in
    ``argv`` becomes a file of the process's own."""
    if not shutil.which(argv[0], path=env.get("PATH")):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), argv[0])
    jail.loop = asyncio.get_running_loop()
    with contextlib.ExitStack() as stack:
        secrets: list[int] = []
        named = []
        for arg in argv:
            if isinstance(arg, Secret):
                secrets.append(fd := _memfd(arg))
                stack.callback(os.close, fd)
                arg = f"/proc/self/fd/{fd}"
            named.append(arg)
        held: list[int] = []

        def rule(path: Path | Beneath) -> str:
            """A path as the jailer finds it: one opened here, as ``/proc/self/fd/N``."""
            if not isinstance(path, Beneath):
                return str(path)
            resolve = safefs.LINKS if path.links else safefs.STRICT
            held.append(fd := safefs.opened(path.path, path.root, os.O_PATH, resolve=resolve))
            stack.callback(os.close, fd)
            return f"/proc/self/fd/{fd}"

        spec = {
            "read": [rule(p) for p in [*readable(), *jail.read]],
            "write": [rule(p) for p in writable(jail.write)],
            "net": "direct" if jail.to is None else "proxy",
        }
        ours, theirs = socket.socketpair()
        stack.enter_context(ours)
        spec["fd"] = theirs.fileno()
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-S",  # (the standard library alone: no site packages)
                str(JAILER),
                json.dumps(spec),
                "--",
                *named,
                env=env,
                pass_fds=(theirs.fileno(), *secrets, *held),
                **kwargs,
            )
        finally:
            theirs.close()
        for listener in await _listener(ours):
            broker.watch(listener, jail)
    return proc


async def _listener(sock: socket.socket) -> list[int]:
    """The jail's listener, once it's in place; none for Direct, or if it failed (it says
    why). Waited for by the loop: a thread of its own each would hold the others up."""
    loop = asyncio.get_running_loop()
    sock.setblocking(False)
    ready = loop.create_future()
    loop.add_reader(sock, lambda: ready.done() or ready.set_result(None))
    try:
        await asyncio.wait_for(ready, 60)
        _, fds, _, _ = socket.recv_fds(sock, 1, 1)
    except (OSError, TimeoutError):
        return []
    finally:
        loop.remove_reader(sock)
    return fds


# --- the check as dl-ui starts ----------------------------------------------------------------

# A process in a jail that lets it reach one address, and write one folder, tries more.
_PROBE = """
import json, os, socket, sys
ok, other, secret, folder = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
found = {}
def attempt(name, how):
    try:
        how()
        found[name] = 0
    except OSError as exc:
        found[name] = exc.errno
attempt("connect", lambda: socket.create_connection(("127.0.0.1", ok), 10).close())
attempt("elsewhere", lambda: socket.create_connection(("127.0.0.1", other), 10).close())
attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).close())
attempt("read", lambda: open(secret).read())
attempt("write", lambda: open(os.path.join(folder, "w"), "w").close())
print(json.dumps(found))
"""
_EXPECTED = {
    "connect": 0,
    "elsewhere": errno.EPERM,
    "udp": errno.EAFNOSUPPORT,
    "read": errno.EACCES,
    "write": 0,
}
_checked = False


async def check() -> None:
    """dl-ui starts only where the jail works: a process in one connects where it's let
    (and only there), can't make a UDP socket, and reads and writes only what it's let (a
    folder it's let write as dl-ui opens those in folders the tools write: ``openat2``)."""
    from dlui.config import ConfigError  # (which needs dlui.proxies, which needs this)

    global _checked
    if _checked:
        return
    with contextlib.ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="dl-ui-check-")))
        (folder / "secret").write_text("x")
        (folder / "jail").mkdir()
        listeners = [stack.enter_context(socket.create_server(("127.0.0.1", 0))) for _ in "ab"]
        ok, other = (s.getsockname()[1] for s in listeners)
        jail = Jail(
            to=frozenset({address("127.0.0.1", ok)}),
            write=(Beneath(folder, folder / "jail"),),
            what="dl-ui's start-up check",
            quiet=True,
        )
        argv = [sys.executable, "-I", "-c", _PROBE, str(ok), str(other), str(folder / "secret")]
        argv.append(str(folder / "jail"))
        env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
        found: dict = {}
        try:
            proc = await spawn(
                argv, jail, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            out, err = await asyncio.wait_for(proc.communicate(), 60)
            found = json.loads(out or b"{}")
        except (OSError, ValueError, TimeoutError, RuntimeError) as exc:
            err = str(exc).encode()
        if found != _EXPECTED:
            wrong = [name for name in _EXPECTED if found.get(name) != _EXPECTED[name]]
            why = err.decode("utf-8", "replace").strip() or f"its probe {', '.join(wrong)}"
            raise ConfigError(
                f"The tools' jail doesn't work here ({why}). dl-ui needs Linux 6.0 or later, "
                "with Landlock turned on (it's in most distributions' kernels; else the boot "
                "option lsm=landlock,…), seccomp, and openat2 (Docker 20.10 or later lets "
                "containers use it)."
            )
    _checked = True
