"""The jail of a run's processes: dl-ui's own (``dlui.jail``, copied into the image as it is), with
two things more that a browser can't do without:

- ``Jail.sockets``: the local (Unix) sockets it may connect to, by their paths: its display's,
  its sound's, its way out. Any other isn't there, for it.
- ``Jail.hears``: it may make UDP sockets, as a page's WebRTC does, and one without any is rare.
  They hear nothing, for good, but an address server's answers (STUN) from these ports, which
  are this container's own (``stun``): so no two runs can talk to each other.

It connects nowhere else, whatever the address: the container has no network either.
"""

from __future__ import annotations

import ctypes
import errno
import os
import socket
import struct
import sys
from dataclasses import dataclass
from types import SimpleNamespace

from dlui.jail import jailer, sandbox

spawn = sandbox.spawn

_SO_ATTACH_FILTER, _SO_LOCK_FILTER = 26, 44  # (asm-generic/socket.h)
_LD_HALF = 0x28  # as jailer.LD_ABS, but two bytes
_STUN = 0x2112A442  # in every message of STUN's, from its 5th byte (RFC 5389)


@dataclass(frozen=True)
class Nowhere(sandbox.Direct):
    """Where a run's processes connect: nowhere. (A kind of ``Direct``, as those jails alone may
    make UDP sockets.)"""

    def allows(self, where: sandbox.Address) -> bool:
        return False


@dataclass(eq=False)
class Jail(sandbox.Jail):
    sockets: frozenset[str] = frozenset()
    hears: tuple[int, ...] | None = None  # (None: no UDP at all)


def deafen(sock: socket.socket, hears: tuple[int, ...]) -> None:
    """Have a UDP socket hear nothing, for good: a filter of the kernel's, locked, drops whatever
    it's sent but STUN's messages from the ports ``hears``."""
    ops = [(_LD_HALF, 0, 0, 0)]  # the sender's port (the first of UDP's header)
    ops += [(jailer.JEQ, len(hears) - i, 0, port) for i, port in enumerate(hears)]
    ops += [(jailer.RET, 0, 0, 0)]  # from none of them: nothing of it
    ops += [(jailer.LD_ABS, 0, 0, 8 + 4), (jailer.JEQ, 0, 1, _STUN)]
    ops += [(jailer.RET, 0, 0, 0xFFFFFFFF), (jailer.RET, 0, 0, 0)]
    code = ctypes.create_string_buffer(b"".join(struct.pack("=HBBI", *op) for op in ops))
    program = struct.pack("@HP", len(ops), ctypes.addressof(code))  # struct sock_fprog
    sock.setsockopt(socket.SOL_SOCKET, _SO_ATTACH_FILTER, program)
    sock.setsockopt(socket.SOL_SOCKET, _SO_LOCK_FILTER, 1)


class Broker(sandbox.Broker):
    """dl-ui's, which answers the jails' ``connect()`` calls, and makes their UDP sockets: here,
    ones that hear nothing; and it connects them to the local sockets they name."""

    def _socket(self, listener: int, jail: sandbox.Jail, nid: int, args: tuple) -> None:
        if not isinstance(jail, Jail):
            return super()._socket(listener, jail, nid, args)
        family, kind, protocol = (arg & 0xFFFFFFFF for arg in args[:3])
        if jail.hears is None or family not in (socket.AF_INET, socket.AF_INET6):
            return self._reply(listener, nid, errno.EAFNOSUPPORT)
        if kind & 0xF != socket.SOCK_DGRAM or protocol not in (0, socket.IPPROTO_UDP):
            return self._reply(listener, nid, errno.EPROTONOSUPPORT)
        made = socket.SOCK_DGRAM | (kind & socket.SOCK_NONBLOCK)
        with socket.socket(family, made, protocol) as sock:
            deafen(sock, jail.hears)
            jail.datagrams.add(os.fstat(sock.fileno()).st_ino)
            cloexec = os.O_CLOEXEC if kind & socket.SOCK_CLOEXEC else 0
            flags = sandbox._ADDFD_FLAG_SEND
            addfd = struct.pack("=QIIII", nid, flags, sock.fileno(), 0, cloexec)
            try:  # (its number, the call's answer)
                sandbox.fcntl.ioctl(listener, sandbox._ADDFD, addfd)
            except OSError as exc:  # (too many open, say; or the call given up meanwhile)
                self._reply(listener, nid, exc.errno or errno.EPERM)

    def _connect(self, listener: int, jail: sandbox.Jail, nid: int, pid: int, args: tuple) -> None:
        if not isinstance(jail, Jail):
            return super()._connect(listener, jail, nid, pid, args)
        raw = sandbox._memory(listener, nid, pid, args[1], min(args[2] & 0xFFFFFFFF, 128))
        if raw is None or len(raw) < 2:
            return super()._connect(listener, jail, nid, pid, args)
        family = struct.unpack_from("=H", raw)[0]
        tool_fd = ctypes.c_int(args[0] & 0xFFFFFFFF).value
        found = sandbox._socket_of(pid, tool_fd)
        if family == socket.AF_UNIX:
            path = os.fsdecode(raw[2:].split(b"\0", 1)[0])  # ("": an abstract one, without)
            if not path or path not in jail.sockets:
                return self._reply(listener, nid, errno.ENOENT)
            where, kind = path, socket.SOCK_STREAM
        elif found and found[0] in jail.datagrams and (target := sandbox._target(raw)):
            where, kind = target[1], socket.SOCK_DGRAM
        else:  # anything else: refused, as it goes nowhere
            return super()._connect(listener, jail, nid, pid, args)
        if found is None:
            return self._reply(listener, nid, errno.ENOTSOCK)
        _, flags = found
        with socket.socket(family, kind) as sock:
            if kind == socket.SOCK_DGRAM:
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                deafen(sock, jail.hears or ())
                jail.datagrams.add(os.fstat(sock.fileno()).st_ino)
            sock.setblocking(False)  # (connected at once, or a local one's queue is full: EAGAIN)
            error = sock.connect_ex(where)
            sock.setblocking(not flags & os.O_NONBLOCK)
            self._place(listener, nid, sock, tool_fd, flags, error)


sandbox.broker = Broker()  # (whom ``spawn`` hands its jails to; to dl-ui's own, it's as theirs)


async def problem() -> str | None:
    """Why the jail doesn't work here, if it doesn't: dl-ui's own check, as it starts."""
    try:
        from dlui.config import ConfigError  # what it raises
    except ImportError:  # (dl-ui's settings aren't in the image)
        ConfigError = RuntimeError
        sys.modules["dlui.config"] = SimpleNamespace(ConfigError=ConfigError)
    try:
        await sandbox.check()
    except ConfigError as exc:
        return str(exc)
    return None
