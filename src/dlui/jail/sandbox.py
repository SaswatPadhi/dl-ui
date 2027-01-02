"""The tools' jail: every process dl-ui starts runs in one (``jailer``), which the kernel
keeps, whatever the tool does. This is dl-ui's side of it:

- ``Jail``: what a process may read and write, and where it may connect: its proxy, or for
  Direct, where ``Direct`` says (public addresses).
- ``spawn``: start a process in its jail.
- ``Secret``: an argument that names a file in memory, for what a command line mustn't say
  (any process can read one).
- ``Held``: an argument that names a file dl-ui has open already (one in memory, say).
- ``Listener``: an argument that names a socket on 127.0.0.1, for a process to serve what's in its
  own jail (``downloaders.httpproxy``).
- ``Broker``: answers the jails' ``connect()`` calls. Where the jail may go, it connects a
  socket of its own (``TCP_NODELAY`` and keepalive, as the tools set them; the tool's
  socket's non-blocking and close-on-exec flags) and puts it in place of the tool's
  (``SECCOMP_IOCTL_NOTIF_ADDFD``): so the address the tool passed is read once, and
  nothing it does with its memory after can change where it goes. Anywhere else: refused
  (``EPERM``), and said in the job's log. A local (Unix) socket: none there (``ENOENT``,
  which musl takes for no nscd). A Direct jail's UDP sockets (DNS's) are the broker's too,
  made as the tool asks for one: so it knows them, connecting one, which it does where TCP
  may go. (Elsewhere, it says whether there's a way there, which is all that libraries connect
  one for, and leaves it unconnected.) They hear DNS's servers alone, or the one they're
  connected to. What's sent by one that isn't goes where the tool says.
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
import platform
import resource
import select
import shutil
import site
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
from dlui.jail import jailer

if TYPE_CHECKING:
    from dlui.downloaders.base import RunContext
    from dlui.proxies import ProxyProfile

log = logging.getLogger(__name__)

JAILER = Path(__file__).with_name("jailer.py")
# More for every jail to read, and to write (the tests': their tools, their hooks' logs), and
# addresses every Direct job may reach too (the tests': their servers stand in for sites).
EXTRA_READ: list[Path] = []
EXTRA_WRITE: list[Path] = []
EXTRA_REACH: set[str] = set()
# Viewing's work at the lowest priorities (Jail.idle); not the tests', many run at once: with the
# CPU that busy, theirs would wait for it (test_viewings_work_has_the_lowest_priorities has them)
IDLE = True

# memfd's seals (linux/fcntl.h): its size and contents as they are
_F_ADD_SEALS = 1033
_SEALED = 0x1 | 0x2 | 0x4 | 0x8  # F_SEAL_SEAL, _SHRINK, _GROW, _WRITE

# A socket's own filter, and that it stays (asm-generic/socket.h); and an instruction of its, which
# loads two bytes of what's come (jailer.LD_ABS: four)
_SO_ATTACH_FILTER, _SO_LOCK_FILTER = 26, 44
LD_HALF = 0x28

# seccomp's listener (linux/seccomp.h)
_RECV, _SEND, _ID_VALID, _ADDFD = 0xC0502100, 0xC0182101, 0x40082102, 0x40182103
_ADDFD_FLAG_SETFD, _ADDFD_FLAG_SEND = 1, 2
DNS = 53  # its servers' port (the tests': theirs)
_KEEPALIVE = 60  # seconds, curl's
CONNECT_TIMEOUT = 60  # seconds a blocking connection is waited for (the kernel's: ~130)
_SOCKET = jailer.ARCHES.get(platform.machine(), (0, {"socket": -1}, None))[1]["socket"]

# Names only a local network answers for (with "localhost", and names without a dot)
LOCAL_SUFFIXES = (".lan", ".local", ".home.arpa", ".internal", ".localhost")


Address = tuple[str, int]

# IPv6's public addresses, as far as they're given out; and IPv4's in its clothes, as a network
# with IPv6 alone reaches them (NAT64)
_INTERNET, _NAT64 = ipaddress.ip_network("2000::/3"), ipaddress.ip_network("64:ff9b::/96")


def address(host: str, port: int) -> Address:
    """An address as the broker compares them: an IPv4-mapped IPv6 one as its IPv4 one."""
    ip = ipaddress.ip_address(host.strip("[]"))
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip), port


def public(text: str) -> bool:
    """Whether an IP address is the Internet's. Not all that Python calls global is: multicast,
    IPv6's site-local ones, and a LAN's IPv4 one in IPv6's clothes, which NAT64 would undo."""
    ip = ipaddress.ip_address(text)
    if ip in _NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast and (ip.version == 4 or ip in _INTERNET)


def local_name(host: str) -> bool:
    """Whether a host name is one only a local network answers for: ``localhost``, one
    without a dot (``nas``), or one of LOCAL_SUFFIXES. A site's own name could be said to be
    anywhere (127.0.0.1 too), and somewhere else the next time it's looked up."""
    host = host.lower().rstrip(".")
    return host == "localhost" or "." not in host or host.endswith(LOCAL_SUFFIXES)


def resolvers(path: str = "/etc/resolv.conf") -> frozenset[str]:
    """The DNS servers the tools ask: resolv.conf's (the C libraries' own: 127.0.0.1 if it
    names none)."""
    found = []
    with contextlib.suppress(OSError), open(path, encoding="utf-8", errors="replace") as conf:
        for line in conf:
            words = line.split()
            if len(words) >= 2 and words[0] == "nameserver":
                with contextlib.suppress(ValueError):
                    found.append(address(words[1].split("%")[0], 53)[0])
    return frozenset(found or ("127.0.0.1", "::1"))


@dataclass(frozen=True)
class Direct:
    """Where a Direct job's tools connect: public addresses (the Internet's); their link's own
    host, if it's a local one (a LAN server's, its link pasted: ``hosts``, on any port); and the
    DNS servers (``resolvers``, on port 53). Not dl-ui, nor the machine's other services (a
    VPN client's control server), nor the LAN, where a page could send them (a redirect)."""

    hosts: frozenset[str] = frozenset()
    resolvers: frozenset[str] = frozenset()

    def allows(self, where: Address) -> bool:
        ip, port = where
        if ip in self.hosts or (port == DNS and ip in self.resolvers):
            return True
        return public(ip)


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
    """What a process (and all it starts) may reach. ``to``: where it may connect: there
    alone, by IP address (its proxy's), or where ``Direct`` says."""

    to: frozenset[Address] | Direct
    write: tuple[Path | Beneath, ...] = ()
    read: tuple[Path | Beneath, ...] = ()
    what: str = "a tool"  # for the server log
    refused: Callable[[str], None] | None = None  # told of each refusal, in the loop's thread
    quiet: bool = False  # refusals not logged (expected ones)
    # Viewing's work (a preview's FFmpeg, a picture's decoder): the lowest priorities, for the
    # CPU and the disk (jailer.idle), so that downloads have what they would without it
    idle: bool = False
    listens: bool = False  # it may listen: where there's no network (dl-ui's browser's)
    refusals: list[str] = field(default_factory=list)
    # Those that were a way out of it: not a name that DNS blocks (which is at 0.0.0.0, nobody's
    # address), a server that's down as far as a tool goes, which it may do without
    ways_out: list[str] = field(default_factory=list)
    loop: asyncio.AbstractEventLoop | None = None
    datagrams: set[int] = field(default_factory=set)  # its UDP sockets (the broker's): inodes

    def allows(self, where: Address) -> bool:
        return self.to.allows(where) if isinstance(self.to, Direct) else where in self.to

    def refuse(self, text: str, blocked: bool = False) -> None:
        """(In the broker's thread.) ``blocked``: by DNS."""
        self.refusals.append(text)
        if not blocked:
            self.ways_out.append(text)
        if not self.quiet:
            log.warning("Killswitch: blocked %s from %s", text, self.what)
        if self.refused and self.loop and not self.loop.is_closed():
            with contextlib.suppress(RuntimeError):  # (a loop shutting down)
                self.loop.call_soon_threadsafe(self.refused, text)


async def pinned(
    proxy: ProxyProfile | None, link: str | None = None
) -> tuple[ProxyProfile | None, frozenset[Address] | Direct]:
    """A profile as the tools get it, at its proxy's address, and where its tools may
    connect: there alone (Direct: where ``Direct`` says, for ``link``). Its host name is
    looked up here: the tools can't look up names. One that can't be found is left as it
    is, for its tools to fail to find too, saying so (they can't connect anywhere). An
    ``https://`` proxy keeps its name, which its certificate is for: the tools find it in
    /etc/hosts (Docker's ``extra_hosts``), or not at all."""
    if proxy is None:
        return None, Direct(await _local_host(link) | frozenset(EXTRA_REACH), resolvers())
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


async def _local_host(link: str | None) -> frozenset[str]:
    """The addresses of a link's host, if it's a local one (a LAN server's): an IP address
    that isn't public, or a name only a local network answers for (``local_name``)."""
    host = (link and urlsplit(link).hostname) or ""
    try:
        ip = address(host, 0)[0]
    except ValueError:
        if not (host and local_name(host)):
            return frozenset()
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        except OSError:
            return frozenset()
        return frozenset(address(str(info[4][0]), 0)[0] for info in infos)
    return frozenset() if public(ip) else frozenset({ip})


def tools_jail(ctx: RunContext, what: str, **kwargs) -> Jail:
    """The jail of a job's tools: they write the downloads, the job's own folder and its
    profile's cache (Deno's too: ``Commands.env``), and yt-dlp its notes (``ytdlp.FORMATS``); read
    their own config files (that profile's and GLOBAL's: not another's); and connect where the
    job's profile lets them (``pinned``)."""
    config = {
        "ytdlp": ("yt-dlp",),
        "gallerydl": ("gallery-dl", "yt-dlp"),  # (it can hand videos to yt-dlp)
        "curl": ("curl",),
        "megatools": ("megatools",),
        "opendir": ("curl",),  # (curl's, which it runs)
        "cyberdl": ("cyberdrop-dl", "curl"),
    }
    read = [folder for name in config.get(ctx.tool, ()) for folder in ctx.config_dirs(name)]
    # Their plugins, which may be links to folders elsewhere (see the tools' _shared), and dl-ui's
    # folders of links to those it gives them, while some aren't loaded (given_plugins)
    pluggable = ("yt-dlp", "gallery-dl", "cyberdrop-dl")
    plugins = [name for name in config.get(ctx.tool, ()) if name in pluggable]
    read += [ctx.config_dir / name / "plugins" for name in plugins]
    if plugins:
        read.append(ctx.config_dir / "cache" / "plugins")
    read += ctx.installed
    write = [ctx.download_dir, ctx.job_dir]
    if ctx.cache_dir:
        write.append(ctx.cache_dir)
    if ctx.tool == "ytdlp":
        write.append(ctx.kept_dir / "formats")
    if ctx.ffmpeg:
        read.append(ctx.ffmpeg)
    return Jail(to=ctx.reach, write=tuple(write), read=tuple(read), what=what, **kwargs)


def readable() -> list[Path]:
    """What every jail may read and run: the system, Python, dl-ui, and the tools (PATH)."""
    paths = ["/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/etc", "/proc", "/sys", "/dev"]
    paths += [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
    paths += _packages()  # (in another environment too)
    paths += [str(Path(__file__).resolve().parents[2])]  # dl-ui's own, in any install
    paths += [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    return [Path(p) for p in dict.fromkeys(paths)] + EXTRA_READ


def _packages() -> list[str]:
    """Python's folders of packages, as it imports from them: its environment's, and those its
    ``.pth`` files add, which may be another environment's (``uv run --with`` lays one over
    another: Pillow, say, is only there). Not the user's own, which Python run as dl-ui runs it
    in a jail (isolated: ``-I``) leaves out."""
    users = site.getusersitepackages()
    return [
        p for p in sys.path if Path(p).name in ("site-packages", "dist-packages") and p != users
    ]


def writable(paths: Iterable[Path | Beneath]) -> list[Path | Beneath]:
    return [*paths, Path("/dev/null"), *EXTRA_WRITE]


# --- the broker -------------------------------------------------------------------------------


class Broker:
    """Answers every jail's ``connect()`` calls (and a Direct jail's asking for a UDP socket),
    in a thread of its own; blocking ones (the tool's socket is), in a few more, each waited
    for CONNECT_TIMEOUT at most. If it stops, every listener closes, and every connection the
    jails try fails (``ENOSYS``)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._epoll: select.epoll | None = None
        self._jails: dict[int, Jail] = {}
        self._broken = False
        self._workers = ThreadPoolExecutor(16, thread_name_prefix="dl-ui-connect")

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
            log.exception("The tools' connection broker stopped: tool connections will fail")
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
        call = struct.unpack_from("=i", notif, 16)[0]
        args = struct.unpack_from("=6Q", notif, 32)
        if jail is None:
            return self._reply(listener, nid, errno.EPERM)
        try:
            if call == _SOCKET:
                self._socket(listener, jail, nid, args)
            else:
                self._connect(listener, jail, nid, pid, args)
        except Exception:
            log.exception("Killswitch: failed to answer %s", jail.what)
            self._reply(listener, nid, errno.EPERM)

    def _socket(self, listener: int, jail: Jail, nid: int, args: tuple) -> None:
        """A UDP socket of a Direct jail's (DNS's), made here: so the broker knows it as one,
        connecting it."""
        family, kind, protocol = (arg & 0xFFFFFFFF for arg in args[:3])
        if not isinstance(jail.to, Direct) or family not in (socket.AF_INET, socket.AF_INET6):
            return self._reply(listener, nid, errno.EAFNOSUPPORT)
        if kind & 0xF != socket.SOCK_DGRAM or protocol not in (0, socket.IPPROTO_UDP):
            return self._reply(listener, nid, errno.EPROTONOSUPPORT)
        try:
            sock = self._datagram(jail, family, protocol)
        except OSError as exc:  # (a system without IPv6, say)
            return self._reply(listener, nid, exc.errno or errno.EPERM)
        with sock:
            sock.setblocking(not kind & socket.SOCK_NONBLOCK)
            jail.datagrams.add(os.fstat(sock.fileno()).st_ino)
            cloexec = os.O_CLOEXEC if kind & socket.SOCK_CLOEXEC else 0
            addfd = struct.pack("=QIIII", nid, _ADDFD_FLAG_SEND, sock.fileno(), 0, cloexec)
            try:  # (its number, the call's answer)
                fcntl.ioctl(listener, _ADDFD, addfd)
            except OSError as exc:  # (too many open, say; or the call given up meanwhile)
                self._reply(listener, nid, exc.errno or errno.EPERM)

    def _datagram(self, jail: Jail, family: int, protocol: int = 0) -> socket.socket:
        """A UDP socket for a jail, which hears what's sent from DNS's port alone: it'd be an open
        port else, for anyone who found it."""
        sock = socket.socket(family, socket.SOCK_DGRAM, protocol)
        whose = [(LD_HALF, 0, 0, 0), (jailer.JEQ, 0, 1, DNS)]  # (the first of UDP's header)
        hears_only(sock, [*whose, (jailer.RET, 0, 0, 0xFFFFFFFF), (jailer.RET, 0, 0, 0)])
        return sock

    def _connect(self, listener: int, jail: Jail, nid: int, pid: int, args: tuple) -> None:
        tool_fd = ctypes.c_int(args[0] & 0xFFFFFFFF).value
        raw = _memory(listener, nid, pid, args[1], min(args[2] & 0xFFFFFFFF, 128))
        if raw is None:  # (gone, or its memory out of reach: refused, as it can't be asked)
            if _valid(listener, nid):
                jail.refuse(f"a connection that could not be checked ({_name(pid)})")
            return self._reply(listener, nid, errno.EPERM)
        family = struct.unpack_from("=H", raw)[0] if len(raw) >= 2 else -1
        if family == socket.AF_UNIX:
            return self._reply(listener, nid, errno.ENOENT)
        target = _target(raw)
        if target is None:
            return self._reply(listener, nid, errno.EAFNOSUPPORT)
        where, connect_to = target
        found = _socket_of(pid, tool_fd)
        if found is None:
            return self._reply(listener, nid, errno.ENOTSOCK)
        inode, flags = found
        # One of its UDP sockets (DNS's) is put in place of the tool's as a TCP one is: a TCP one
        # swapped in at its number meanwhile is replaced too.
        datagram = inode in jail.datagrams
        allowed = jail.allows(where)
        if not allowed and not datagram:
            direct = isinstance(jail.to, Direct)  # (the others' tools can't ask DNS)
            blocked = direct and ipaddress.ip_address(where[0]).is_unspecified
            public = ", not a public address" if direct else ""
            jail.refuse(f"a connection to {_text(where)} ({_name(pid)}){public}", blocked)
            return self._reply(listener, nid, errno.EPERM)
        sock = socket.socket(family, socket.SOCK_DGRAM if datagram else socket.SOCK_STREAM)
        try:
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            if datagram:  # (connected at once: it hears whom it's connected to, no one else)
                error = sock.connect_ex(connect_to)
                if not allowed:
                    # Libraries ask so whether there's a way there, and send nothing: musl of
                    # 127.0.0.1, for whether there's IPv4 at all (AI_ADDRCONFIG: no name is found
                    # without), and of each of a name's addresses, to sort them. They're told, and
                    # it's one that isn't connected.
                    sock.close()
                    sock = self._datagram(jail, family)
                sock.setblocking(not flags & os.O_NONBLOCK)
                jail.datagrams.add(os.fstat(sock.fileno()).st_ino)
                return self._place(listener, nid, sock, tool_fd, flags, error)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, _KEEPALIVE)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _KEEPALIVE)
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
                sock.settimeout(CONNECT_TIMEOUT)
                error = sock.connect_ex(connect_to)
                sock.setblocking(True)  # (as the tool's was)
                if error == errno.EAGAIN:  # (Python's word for its timeout)
                    error = errno.ETIMEDOUT
                self._place(listener, nid, sock, tool_fd, flags, error)
            except Exception:
                log.exception("Killswitch: a blocking connection failed")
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


def _socket_of(pid: int, fd: int) -> tuple[int, int] | None:
    """A jailed process's descriptor's inode and flags, if it's a socket."""
    try:
        link = os.readlink(f"/proc/{pid}/fd/{fd}")  # "socket:[<inode>]"
        if not (link.startswith("socket:[") and link.endswith("]")):
            return None
        inode = int(link[8:-1])
        with open(f"/proc/{pid}/fdinfo/{fd}", encoding="ascii") as info:
            for line in info:
                if line.startswith("flags:"):
                    return inode, int(line.split()[1], 8)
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


def hears_only(sock: socket.socket, program: list[tuple[int, int, int, int]]) -> None:
    """Have a UDP socket be given what ``program`` (BPF, as the jailer's) lets through, and nothing
    else, for good: it's locked, so its process can't take it off."""
    code = ctypes.create_string_buffer(b"".join(struct.pack("=HBBI", *op) for op in program))
    given = struct.pack("@HP", len(program), ctypes.addressof(code))  # struct sock_fprog
    sock.setsockopt(socket.SOL_SOCKET, _SO_ATTACH_FILTER, given)
    sock.setsockopt(socket.SOL_SOCKET, _SO_LOCK_FILTER, 1)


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


class Held(str):
    """An argument that names a file dl-ui has open already (``fd``, dl-ui's to close), after
    ``option``, if it's one's; or, of a folder, what's in it (``rest``). The process has it open
    too, as /proc/self/fd/N."""

    fd: int

    def __new__(cls, fd: int, option: str = "", rest: str = "") -> Held:
        held = super().__new__(cls, f"{option}/proc/self/fd/{fd}{rest}")
        held.fd = fd
        return held


class Listener(str):
    """An argument that names a socket (its descriptor) on 127.0.0.1, listening, for the process
    to serve another it starts in its jail (an HTTP proxy, for a tool that can't use SOCKS):
    ``spawn`` opens it, as a jail can't, and lets the jail connect there too. Another job's jail
    can't. Till then, and in logs, it reads ``<name>``."""

    def __new__(cls, name: str) -> Listener:
        return super().__new__(cls, f"<{name}>")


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
    argv: list[str], jail: Jail, *, env: dict[str, str], memory: int | None = None, **kwargs
) -> asyncio.subprocess.Process:
    """``asyncio.create_subprocess_exec(*argv, env=env, **kwargs)``, in ``jail``. A tool
    that isn't installed raises ``FileNotFoundError``, as it does. Each ``Secret`` in
    ``argv`` becomes a file of the process's own, each ``Listener`` a socket it listens at, and
    each ``Held`` stays open in it. ``memory``: the bytes it may have, at most; where the machine
    has none left all the same, it's the first to go."""
    if not shutil.which(argv[0], path=env.get("PATH")):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), argv[0])
    jail.loop = asyncio.get_running_loop()
    with contextlib.ExitStack() as stack:
        given: list[int] = []
        named = []
        for arg in argv:
            if isinstance(arg, Secret):
                given.append(fd := _memfd(arg))
                stack.callback(os.close, fd)
                arg = f"/proc/self/fd/{fd}"
            elif isinstance(arg, Held):
                given.append(arg.fd)
            elif isinstance(arg, Listener):
                listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
                given.append(listener.fileno())
                arg = str(listener.fileno())
                if not isinstance(jail.to, Direct):
                    jail.to |= {address(*listener.getsockname())}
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
            "net": "direct" if isinstance(jail.to, Direct) else "proxy",
            "listens": jail.listens,
            "keep": given,  # (all else the jailer has is closed as the tool starts)
            "idle": jail.idle and IDLE,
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
                pass_fds=(theirs.fileno(), *given, *held),
                **kwargs,
            )
            if memory is not None:
                _bounded(proc.pid, memory)
        finally:
            theirs.close()
        for listener in await _listener(ours):
            broker.watch(listener, jail)
    return proc


def close_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close ``proc``'s pipe transports so a paused ``StreamReader`` (filled past 2x its limit
    while the caller stopped reading) cannot block ``BaseSubprocessTransport._try_finish()`` and
    hang ``await proc.wait()`` forever."""
    if transport := getattr(proc, "_transport", None):
        for fd in (0, 1, 2):
            if pipe := transport.get_pipe_transport(fd):
                if fd == 0 and not pipe.is_closing():
                    pipe.abort()
                else:
                    pipe.close()


async def kill(proc: asyncio.subprocess.Process) -> None:
    """Kill ``proc`` if still running, close its pipes so ``wait()`` cannot hang, and reap it."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    close_pipes(proc)
    await proc.wait()


def _bounded(pid: int, memory: int) -> None:
    """A process's memory (its own from here on, the tool's too), as ``spawn`` has it."""
    with contextlib.suppress(OSError):  # (gone already)
        resource.prlimit(pid, resource.RLIMIT_AS, (memory, memory))
        Path(f"/proc/{pid}/oom_score_adj").write_text("1000")


async def _listener(sock: socket.socket) -> list[int]:
    """The jail's listener, once it's in place; none if it failed (it says why). Waited for
    by the loop: a thread of its own each would hold the others up."""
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
attempt("listen", lambda: socket.socket().listen())
attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).close())
attempt("read", lambda: open(secret).read())
attempt("write", lambda: open(os.path.join(folder, "w"), "w").close())
print(json.dumps(found))
"""
_EXPECTED = {
    "connect": 0,
    "elsewhere": errno.EPERM,
    "listen": errno.EPERM,
    "udp": errno.EAFNOSUPPORT,
    "read": errno.EACCES,
    "write": 0,
}
# A Direct one: DNS's UDP, but not dl-ui's own machine
_DIRECT_PROBE = """
import json, socket, sys
found = {}
def attempt(name, how):
    try:
        how()
        found[name] = 0
    except OSError as exc:
        found[name] = exc.errno
port = int(sys.argv[1])
def by_udp(port):
    def how():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("127.0.0.1", port))
        sock.getpeername()  # (whether it is connected)
    return how
attempt("dns", by_udp(53))
attempt("local by udp", by_udp(port))
attempt("local", lambda: socket.create_connection(("127.0.0.1", port), 10).close())
print(json.dumps(found))
"""
_DIRECT_EXPECTED = {"dns": 0, "local by udp": errno.ENOTCONN, "local": errno.EPERM}
_checked = False


async def check() -> None:
    """dl-ui starts only where the jail works: a process in one connects where it's let
    (and only there), can't listen nor make a UDP socket, and reads and writes only what it's
    let (a folder it's let write as dl-ui opens those in folders the tools write: ``openat2``);
    a Direct one reaches DNS's servers by UDP, but not dl-ui's own machine."""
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
        to = Direct(resolvers=frozenset({"127.0.0.1"}))  # (as if DNS's server were here)
        direct = Jail(to=to, what="dl-ui's start-up check", quiet=True)
        probes = [(argv, jail), ([sys.executable, "-I", "-c", _DIRECT_PROBE, str(ok)], direct)]
        env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
        found: dict = {}
        expected = {**_EXPECTED, **_DIRECT_EXPECTED}
        err = b""
        try:
            for command, where in probes:
                pipe = asyncio.subprocess.PIPE
                proc = await spawn(command, where, env=env, stdout=pipe, stderr=pipe)
                out, err = await asyncio.wait_for(proc.communicate(), 60)
                found |= json.loads(out or b"{}")
        except (OSError, ValueError, TimeoutError, RuntimeError) as exc:
            err = str(exc).encode()
        if found != expected:
            wrong = [name for name in expected if found.get(name) != expected[name]]
            why = err.decode("utf-8", "replace").strip() or f"its probe {', '.join(wrong)}"
            raise RuntimeError(
                f"The tools' jail does not work here ({why}). dl-ui needs Linux 6.0 or later "
                "with Landlock enabled (most distributions' kernels have it; otherwise add the "
                "boot option lsm=landlock,…), seccomp, and openat2 (available to containers "
                "from Docker 20.10)."
            )
    _checked = True
