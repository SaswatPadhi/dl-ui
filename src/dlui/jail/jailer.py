"""Puts a process in dl-ui's jail, then becomes the tool: run, by dl-ui alone, as

    python -I jailer.py SPEC -- COMMAND [ARG...]

SPEC is JSON: ``{"read": [paths], "write": [paths], "net": "proxy" | "direct", "listens": bool,
"fd": N, "keep": [fds], "idle": bool}``. The standard library alone (``-I``): it runs before
anything of the tool's.

- **Files** (Landlock): ``read`` to read and run, ``write`` to read and write, nothing
  else. A jailed process can't trace (or read the memory or environment of) a process
  outside its jail, and from Linux 6.12 can't signal one. A path ``/proc/self/fd/N`` is one
  dl-ui opened itself (in a folder the tools write too: never through a link), whose rule
  is for what it opened.
- **Descriptors**: none crosses into the tool but stdio and ``keep`` (files in memory, and
  sockets to listen at, that its command line names): dl-ui's for rules, and any the jailer's
  Python opened (libffi's trampolines keep the Python binary open, in some builds), are closed
  as the tool starts.
- **Network** (seccomp): sockets for the Internet only as TCP, and no raw, packet or other
  kinds of socket; local (Unix) ones only as streams (a datagram goes where it says, without
  ``connect()``). Every ``connect()`` waits for dl-ui's broker (``sandbox.Broker``), to which
  the jail's listener goes over fd N: the broker connects a socket of its own where the jail
  may go and puts it in place of the tool's, or refuses. So nothing the tool does with its
  own memory can change where it goes. TCP Fast Open (a connection without ``connect()``) is
  refused, and from Linux 6.7, Landlock refuses connecting TCP sockets too: the broker alone
  connects. With ``"proxy"``, no UDP (so no DNS of its own): the job's proxy alone. With
  ``"direct"`` (Direct jobs), TCP to where ``sandbox.Direct`` says, and UDP for DNS, whose
  sockets the broker makes (so it knows them as it connects them, there alone too, and they
  hear nobody else).
- **No ports**: nobody connects to it either, around its proxy. ``listen()`` is refused, whatever
  the socket (a local one's too: nothing in a jail could connect to it): what dl-ui hands it to
  serve at (``keep``) listens already. ``bind()`` is let be: it opens nothing by itself, and
  tools do it to connect from there. (``listens``: dl-ui's browser's, which have no network.)
- Always: no io_uring (its connections go around seccomp), no ``ptrace`` or
  ``process_vm_*``, nor System V's shared memory, queues and semaphores (which any two jails
  would share: POSIX's are files, which Landlock has), and another architecture's system calls
  kill the process. Where Landlock can't stop ``truncate()`` (before 6.2), seccomp refuses it.
- **Priorities** (``idle``: viewing's work, such as a preview's FFmpeg): the lowest there are,
  for the CPU (``SCHED_IDLE``: only what nothing else wants) and the disk (the idle class), for
  all it starts too, so that downloads go as fast as they would without it. As far as they're
  had (a container's seccomp, say, may refuse them): it runs as it would anyway.

Anything that can't be put in place: the tool isn't run (exit code 126).
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import platform
import socket
import struct
import sys

# --- system calls ---------------------------------------------------------------------------

# (audit architecture, numbers, the x32 bit where there is one)
ARCHES = {
    "x86_64": (
        0xC000003E,
        {
            "socket": 41,
            "connect": 42,
            "listen": 50,
            "sendto": 44,
            "sendmsg": 46,
            "truncate": 76,
            "ptrace": 101,
            "sendmmsg": 307,
            "process_vm_readv": 310,
            "process_vm_writev": 311,
            "seccomp": 317,
            "sched_setscheduler": 144,
            "shmget": 29,
            "semget": 64,
            "msgget": 68,
            "ioprio_set": 251,
        },
        0x40000000,
    ),
    "aarch64": (
        0xC00000B7,
        {
            "socket": 198,
            "connect": 203,
            "listen": 201,
            "sendto": 206,
            "sendmsg": 211,
            "truncate": 45,
            "ptrace": 117,
            "sendmmsg": 269,
            "process_vm_readv": 270,
            "process_vm_writev": 271,
            "seccomp": 277,
            "sched_setscheduler": 119,
            "shmget": 194,
            "semget": 190,
            "msgget": 186,
            "ioprio_set": 30,
        },
        None,
    ),
}
COMMON = {  # the same on every architecture
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
    "pidfd_getfd": 438,
    "landlock_create_ruleset": 444,
    "landlock_add_rule": 445,
    "landlock_restrict_self": 446,
}

# seccomp
RET_KILL_PROCESS, RET_USER_NOTIF, RET_ALLOW = 0x80000000, 0x7FC00000, 0x7FFF0000
LD_ABS, JEQ, JGE, JSET, AND, RET = 0x20, 0x15, 0x35, 0x45, 0x54, 0x06
MSG_FASTOPEN = 0x20000000
SECCOMP_SET_MODE_FILTER, FILTER_FLAG_NEW_LISTENER = 1, 1 << 3
PR_SET_NO_NEW_PRIVS = 38

# Priorities: the CPU's lowest policy, and the disk's idle class (ioprio_set, as
# <linux/ioprio.h> has it)
SCHED_IDLE = 5
IOPRIO_WHO_PROCESS, IOPRIO_CLASS_IDLE, IOPRIO_CLASS_SHIFT = 1, 3, 13

# Landlock
FS_EXECUTE, FS_WRITE_FILE, FS_READ_FILE, FS_READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
FS_REMOVE_DIR, FS_REMOVE_FILE, FS_MAKE_CHAR, FS_MAKE_DIR = 1 << 4, 1 << 5, 1 << 6, 1 << 7
FS_MAKE_REG, FS_MAKE_SOCK, FS_MAKE_FIFO, FS_MAKE_BLOCK = 1 << 8, 1 << 9, 1 << 10, 1 << 11
FS_MAKE_SYM, FS_REFER, FS_TRUNCATE, FS_IOCTL_DEV = 1 << 12, 1 << 13, 1 << 14, 1 << 15
NET_CONNECT_TCP = 1 << 1
SCOPE_ABSTRACT_UNIX_SOCKET, SCOPE_SIGNAL = 1 << 0, 1 << 1
RULE_PATH_BENEATH, CREATE_RULESET_VERSION = 1, 1 << 0
FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE | FS_IOCTL_DEV
MIN_ABI = 2  # (Linux 5.19: renames across folders can be allowed)


def _errno(code: int) -> int:
    return 0x00050000 | code


def program(
    arch: str, net: str, truncate: bool = True, listens: bool = False
) -> list[tuple[int, int, int, int]]:
    """The seccomp filter, as BPF instructions ``(code, jt, jf, k)``, for ``net`` ("proxy"
    or "direct"); ``truncate``: whether ``truncate()`` is let be (Landlock stops it), and
    ``listens``, ``listen()``."""
    audit, nr, x32 = ARCHES[arch]
    nr = {**nr, **COMMON}
    proxy = net == "proxy"
    out: list[list] = []
    labels: dict[str, int] = {}

    def op(code: int, k: int = 0, jt: int | str = 0, jf: int | str = 0) -> None:
        out.append([code, jt, jf, k])

    def label(name: str) -> None:
        labels[name] = len(out)

    def arg(i: int) -> int:  # an argument's low 32 bits (little-endian): the int they are
        return 16 + 8 * i

    op(LD_ABS, 4)  # the architecture
    op(JEQ, audit, 0, "kill")
    op(LD_ABS, 0)  # the system call
    if x32 is not None:
        op(JGE, x32, "kill")
    op(JEQ, nr["socket"], "socket")
    op(JEQ, nr["connect"], "notify")
    op(JEQ, nr["sendto"], "flags3")
    op(JEQ, nr["sendmsg"], "flags2")
    op(JEQ, nr["sendmmsg"], "flags3")
    for name in ("io_uring_setup", "io_uring_enter", "io_uring_register"):
        op(JEQ, nr[name], "enosys")
    for name in ("ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd"):
        op(JEQ, nr[name], "eperm")
    for name in ("shmget", "semget", "msgget"):
        op(JEQ, nr[name], "eperm")
    if not listens:
        op(JEQ, nr["listen"], "eperm")
    if not truncate:
        op(JEQ, nr["truncate"], "eacces")
    op(RET, RET_ALLOW)

    label("socket")
    op(LD_ABS, arg(0))  # its family
    op(JEQ, socket.AF_UNIX, "unix")
    op(JEQ, socket.AF_NETLINK, "allow")
    op(JEQ, socket.AF_INET, "inet")
    op(JEQ, socket.AF_INET6, "inet")
    op(RET, _errno(errno.EAFNOSUPPORT))
    label("unix")  # streams alone (SOCK_RAW is a datagram one too, to Linux)
    op(LD_ABS, arg(1))
    op(AND, 0xF)
    op(JEQ, socket.SOCK_STREAM, "allow")
    op(JEQ, socket.SOCK_SEQPACKET, "allow")
    op(RET, _errno(errno.EAFNOSUPPORT))
    label("inet")
    op(LD_ABS, arg(1))  # its type, with its flags
    op(AND, 0xF)
    op(JEQ, socket.SOCK_STREAM, "stream")
    if not proxy:
        op(JEQ, socket.SOCK_DGRAM, "dgram")
    op(RET, _errno(errno.EAFNOSUPPORT))
    label("stream")
    op(LD_ABS, arg(2))  # its protocol: TCP's
    op(JEQ, 0, "allow")
    op(JEQ, socket.IPPROTO_TCP, "allow")
    op(RET, _errno(errno.EPROTONOSUPPORT))
    if not proxy:
        label("dgram")  # made by the broker
        op(LD_ABS, arg(2))
        op(JEQ, 0, "notify")
        op(JEQ, socket.IPPROTO_UDP, "notify")
        op(RET, _errno(errno.EPROTONOSUPPORT))
    label("flags3")
    op(LD_ABS, arg(3))
    op(JSET, MSG_FASTOPEN, "eopnotsupp", "allow")
    label("flags2")
    op(LD_ABS, arg(2))
    op(JSET, MSG_FASTOPEN, "eopnotsupp", "allow")
    label("notify")
    op(RET, RET_USER_NOTIF)
    label("eopnotsupp")
    op(RET, _errno(errno.EOPNOTSUPP))
    label("allow")
    op(RET, RET_ALLOW)
    label("enosys")
    op(RET, _errno(errno.ENOSYS))
    label("eperm")
    op(RET, _errno(errno.EPERM))
    if not truncate:
        label("eacces")
        op(RET, _errno(errno.EACCES))
    label("kill")
    op(RET, RET_KILL_PROCESS)

    for n, ins in enumerate(out):
        for j in (1, 2):
            if isinstance(ins[j], str):
                ins[j] = labels[ins[j]] - n - 1
                if not 0 <= ins[j] < 256:
                    raise ValueError("jump target out of range")
    return [tuple(ins) for ins in out]


# --- putting it in place ----------------------------------------------------------------------

_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long


def _call(name: str, nr: int, *args: object) -> int:
    result = _libc.syscall(nr, *args)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, f"{name}: {os.strerror(code)}")
    return result


def landlock_abi() -> int:
    """Landlock's version (ABI) in this kernel; 0 if it has none or it's off."""
    result = _libc.syscall(COMMON["landlock_create_ruleset"], None, 0, CREATE_RULESET_VERSION)
    return max(result, 0)


def handled(abi: int) -> int:
    """What Landlock can stop, in this kernel."""
    rights = (1 << 13) - 1  # (ABI 1)
    if abi >= 2:
        rights |= FS_REFER
    if abi >= 3:
        rights |= FS_TRUNCATE
    if abi >= 5:
        rights |= FS_IOCTL_DEV
    return rights


def landlock(read: list[str], write: list[str], abi: int) -> None:
    """Allow ``read`` and ``write`` alone, and (where the kernel can) neither TCP connections
    of the jail's own (the broker connects) nor signals out of it."""
    fs = handled(abi)
    net_rights = NET_CONNECT_TCP if abi >= 4 else 0
    scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if abi >= 6 else 0
    attr = struct.pack("=QQQ", fs, net_rights, scoped)[: 24 if abi >= 6 else 16 if abi >= 4 else 8]
    ruleset = _call("landlock", COMMON["landlock_create_ruleset"], attr, len(attr), 0)
    reading = FS_EXECUTE | FS_READ_FILE | FS_READ_DIR
    writing = fs & ~(FS_MAKE_CHAR | FS_MAKE_BLOCK | FS_IOCTL_DEV)
    try:
        for paths, rights in ((read, reading), (write, writing)):
            for path in paths:
                try:
                    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                try:
                    allowed = rights if os.path.isdir(path) else rights & FILE_RIGHTS
                    rule = struct.pack("=Qi", allowed & fs, fd)
                    _call(
                        "landlock", COMMON["landlock_add_rule"], ruleset, RULE_PATH_BENEATH, rule, 0
                    )
                finally:
                    os.close(fd)
        _call("landlock", COMMON["landlock_restrict_self"], ruleset, 0)
    finally:
        os.close(ruleset)


def seccomp(net: str, truncate: bool, listens: bool) -> int:
    """Install the filter; its listener, for the broker."""
    instructions = program(platform.machine(), net, truncate, listens)
    code = b"".join(struct.pack("=HBBI", *ins) for ins in instructions)
    buf = ctypes.create_string_buffer(code, len(code))
    prog = struct.pack("=HxxxxxxQ", len(instructions), ctypes.addressof(buf))
    nr = ARCHES[platform.machine()][1]["seccomp"]
    return _call("seccomp", nr, SECCOMP_SET_MODE_FILTER, FILTER_FLAG_NEW_LISTENER, prog)


def idle() -> None:
    """The lowest priorities there are, for the CPU and the disk: this process's, and all it
    starts (each thread's, as it's made). As far as they're had: else as they were (-1). By
    the system calls themselves: musl's sched_setscheduler() (the image's) is a stub, ENOSYS."""
    numbers = ARCHES[platform.machine()][1]
    lowest = ctypes.c_int(0)  # (its struct sched_param: the priority, none but 0 for SCHED_IDLE)
    _libc.syscall(numbers["sched_setscheduler"], 0, SCHED_IDLE, ctypes.byref(lowest))
    _libc.syscall(
        numbers["ioprio_set"], IOPRIO_WHO_PROCESS, 0, IOPRIO_CLASS_IDLE << IOPRIO_CLASS_SHIFT
    )


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "--":
        print("usage: jailer.py SPEC -- COMMAND [ARG...]", file=sys.stderr)
        return 126
    command = argv[2:]
    try:
        spec = json.loads(argv[0])
        if platform.machine() not in ARCHES:
            raise OSError(errno.ENOSYS, f"no jail for {platform.machine()}")
        if (abi := landlock_abi()) < MIN_ABI:
            raise OSError(errno.ENOSYS, "Landlock is disabled or older than Linux 5.19's")
        if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "no_new_privs")
        landlock(spec["read"], spec["write"], abi)
        listener = seccomp(spec["net"], truncate=abi >= 3, listens=spec["listens"])
        with socket.socket(fileno=spec["fd"]) as broker:
            socket.send_fds(broker, [b"J"], [listener])
        os.close(listener)
        keep = {0, 1, 2, *spec.get("keep", ())}
        for fd in map(int, os.listdir("/proc/self/fd")):
            if fd not in keep:
                with contextlib.suppress(OSError):  # (the listing's own, gone)
                    os.set_inheritable(fd, False)
    except Exception as exc:  # never run the tool outside the jail
        print(f"dl-ui: could not start {command[0]} in the jail: {exc}", file=sys.stderr)
        return 126
    if spec.get("idle"):
        idle()
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        print(f"dl-ui: {command[0]}: {exc.strerror}", file=sys.stderr)
        return 127
    return 0  # (never)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
