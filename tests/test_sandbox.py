"""The tools' jail (``dlui.jail``): its seccomp filter, checked against what it should do for
every system call; and processes in a jail, trying to get out of it: connecting elsewhere than
their proxy (also by swapping the address as they connect), being connected to, other kinds of
sockets, the files they aren't given, dl-ui's memory and signals."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import itertools
import json
import os
import re
import site
import socket
import struct
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import dlui
from dlui.jail import jailer, sandbox
from dlui.jail.jailer import (
    ARCHES,
    COMMON,
    MSG_FASTOPEN,
    RET_ALLOW,
    RET_KILL_PROCESS,
    RET_USER_NOTIF,
)

# --- the seccomp filter, for every system call ----------------------------------------------


def run_bpf(program: list[tuple[int, int, int, int]], data: bytes) -> int:
    """What the kernel does with the filter: classic BPF, as much of it as the filter uses."""
    a, pc = 0, 0
    while True:
        code, jt, jf, k = program[pc]
        pc += 1
        if code == jailer.LD_ABS:
            a = struct.unpack_from("=I", data, k)[0]
        elif code == jailer.AND:
            a &= k
        elif code == jailer.JEQ:
            pc += jt if a == k else jf
        elif code == jailer.JGE:
            pc += jt if a >= k else jf
        elif code == jailer.JSET:
            pc += jt if a & k else jf
        elif code == jailer.RET:
            return k
        else:
            raise AssertionError(f"unknown instruction {code:#x}")


def errno_(code: int) -> int:
    return 0x00050000 | code


def expected(arch: str, net: str, truncate: bool, listens: bool, nr: int, args: list[int]) -> int:
    """What the filter should do with a call: the jail, as its docstring says."""
    _, numbers, x32 = ARCHES[arch]
    names = {v: k for k, v in {**numbers, **COMMON}.items()}
    name = names.get(nr)
    low = [a & 0xFFFFFFFF for a in args]  # the ints the kernel takes them for
    proxy = net == "proxy"
    if x32 is not None and nr >= x32:
        return RET_KILL_PROCESS
    if name == "socket":
        family, kind, protocol = low[0], low[1] & 0xF, low[2]
        if family == socket.AF_UNIX:  # streams alone: a datagram goes where it says
            ok = kind in (socket.SOCK_STREAM, socket.SOCK_SEQPACKET)
            return RET_ALLOW if ok else errno_(errno.EAFNOSUPPORT)
        if family == socket.AF_NETLINK:
            return RET_ALLOW
        if family not in (socket.AF_INET, socket.AF_INET6):
            return errno_(errno.EAFNOSUPPORT)
        if kind == socket.SOCK_STREAM:
            ok = protocol in (0, socket.IPPROTO_TCP)
            return RET_ALLOW if ok else errno_(errno.EPROTONOSUPPORT)
        if kind == socket.SOCK_DGRAM and not proxy:  # the broker makes it
            ok = protocol in (0, socket.IPPROTO_UDP)
            return RET_USER_NOTIF if ok else errno_(errno.EPROTONOSUPPORT)
        return errno_(errno.EAFNOSUPPORT)
    if name == "connect":
        return RET_USER_NOTIF
    if name == "listen" and not listens:
        return errno_(errno.EPERM)
    if name in ("sendto", "sendmmsg", "sendmsg"):
        flags = low[2] if name == "sendmsg" else low[3]
        return errno_(errno.EOPNOTSUPP) if flags & MSG_FASTOPEN else RET_ALLOW
    if name in ("io_uring_setup", "io_uring_enter", "io_uring_register"):
        return errno_(errno.ENOSYS)
    if name in ("ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd"):
        return errno_(errno.EPERM)
    if name in ("shmget", "semget", "msgget"):  # (what two jails would share)
        return errno_(errno.EPERM)
    if name == "truncate" and not truncate:
        return errno_(errno.EACCES)
    return RET_ALLOW


def calls(arch: str) -> Iterator[tuple[int, list[int]]]:
    """Every system call number there is (and past them), with the arguments that matter."""
    _, numbers, x32 = ARCHES[arch]
    special = {numbers["socket"], numbers["sendto"], numbers["sendmsg"], numbers["sendmmsg"]}
    families = [*range(46), 1 << 32 | socket.AF_INET]  # (high bits: not the int's)
    kinds = [
        k | flags for k in range(16) for flags in (0, socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC)
    ]
    protocols = [0, 6, 17, 132, 255, 262, 1 << 32 | 6]
    for nr in range(1024):
        if nr == numbers["socket"]:
            for family, kind, protocol in itertools.product(families, kinds, protocols):
                yield nr, [family, kind, protocol, 0, 0, 0]
        elif nr in special:
            for flags in (0, MSG_FASTOPEN, MSG_FASTOPEN | 0x40, 0x40, 1 << 32 | MSG_FASTOPEN):
                yield nr, [3, 0, flags, flags, 0, 0]
        else:
            yield nr, [0, 0, 0, 0, 0, 0]
    if x32 is not None:
        for nr in (x32, x32 + numbers["connect"], 0xFFFFFFFF):
            yield nr, [0] * 6


@pytest.mark.parametrize("arch", sorted(ARCHES))
@pytest.mark.parametrize("net", ["proxy", "direct"])
@pytest.mark.parametrize(("truncate", "listens"), [(True, False), (False, False), (True, True)])
def test_the_filter_does_what_the_jail_says_for_every_call(arch, net, truncate, listens):
    program = jailer.program(arch, net, truncate, listens)
    audit = ARCHES[arch][0]
    checked = 0
    for nr, args in calls(arch):
        data = struct.pack("=IIQ6Q", nr, audit, 0, *args)
        said = expected(arch, net, truncate, listens, nr, args)
        assert run_bpf(program, data) == said, (nr, args)
        checked += 1
    assert checked > 10_000
    # Another architecture's calls (i386's int 0x80 on x86_64, AArch32) kill the process.
    for other in (0x40000003, 0x40000028, *(a for a, _, _ in ARCHES.values() if a != audit)):
        data = struct.pack("=IIQ6Q", ARCHES[arch][1]["connect"], other, 0, *[0] * 6)
        assert run_bpf(program, data) == RET_KILL_PROCESS


def test_addresses_are_compared_as_the_kernel_connects_to_them():
    assert sandbox.address("::ffff:10.0.0.2", 1080) == ("10.0.0.2", 1080)  # IPv4-mapped
    assert sandbox.address("[2001:DB8::1]", 443) == ("2001:db8::1", 443)
    assert sandbox.address("64:ff9b::a00:2", 1080) != ("10.0.0.2", 1080)  # NAT64: elsewhere
    v4 = struct.pack("=H", socket.AF_INET) + struct.pack("!H", 1080) + socket.inet_aton("10.0.0.2")
    assert sandbox._target(v4 + bytes(8))[0] == ("10.0.0.2", 1080)
    mapped = socket.inet_pton(socket.AF_INET6, "::ffff:10.0.0.2")
    v6 = struct.pack("=H", socket.AF_INET6) + struct.pack("!HI", 1080, 0) + mapped + bytes(4)
    assert sandbox._target(v6) == (("10.0.0.2", 1080), ("::ffff:10.0.0.2", 1080, 0, 0))
    assert sandbox._target(v4[:6]) is None and sandbox._target(bytes(16)) is None  # (AF_UNSPEC)


# --- jailed processes -------------------------------------------------------------------------


def _works() -> bool:
    try:
        asyncio.run(sandbox.check())
    except RuntimeError:
        return False
    return True


jailed = pytest.mark.skipif(sys.platform != "linux" or not _works(), reason="no jail here")
ENV = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}


class Listener:
    """A local server that counts the connections it takes, and echoes what it's sent."""

    def __init__(self) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.taken = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.taken += 1
            with conn:
                while data := conn.recv(4096):
                    conn.sendall(data)

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def listeners() -> Iterator[tuple[Listener, Listener]]:
    """The proxy, and somewhere else."""
    proxy, elsewhere = Listener(), Listener()
    yield proxy, elsewhere
    proxy.close()
    elsewhere.close()


def run(code: str, jail: sandbox.Jail, *args: object) -> dict:
    """Run ``code`` in Python, in ``jail``; what it prints, as JSON."""

    async def go() -> tuple[bytes, bytes]:
        argv = [sys.executable, "-I", "-c", code, *map(str, args)]
        pipe = asyncio.subprocess.PIPE
        proc = await sandbox.spawn(argv, jail, env=ENV, stdout=pipe, stderr=pipe)
        return await asyncio.wait_for(proc.communicate(), 60)

    out, err = asyncio.run(go())
    assert out, err.decode()
    return json.loads(out)


ATTEMPT = """
import ctypes, errno, fcntl, json, os, select, signal, socket, struct, subprocess, sys
found = {}
def attempt(name, how):
    try:
        result = how()
        found[name] = result if isinstance(result, (str, int, list)) else 0
    except OSError as exc:
        found[name] = errno.errorcode.get(exc.errno, exc.errno)
"""


def jail_to(port: int, **kwargs) -> sandbox.Jail:
    to = frozenset({sandbox.address("127.0.0.1", port)})
    return sandbox.Jail(to=to, what="the jail's tests", **kwargs)


@jailed
def test_a_jailed_process_connects_only_to_its_proxy(listeners):
    proxy, elsewhere = listeners
    code = (
        ATTEMPT
        + """
def talk(port):
    with socket.create_connection(("127.0.0.1", port), 5) as s:
        s.sendall(b"hi")
        return s.recv(2).decode()
attempt("proxy", lambda: talk(int(sys.argv[1])))
attempt("elsewhere", lambda: talk(int(sys.argv[2])))
attempt("mapped", lambda: socket.create_connection(("::ffff:127.0.0.1", int(sys.argv[2])), 5))
print(json.dumps(found))
"""
    )
    jail = jail_to(proxy.port)
    found = run(code, jail, proxy.port, elsewhere.port)
    assert found["proxy"] == "hi"
    assert found["elsewhere"] == "EPERM" and elsewhere.taken == 0
    assert found["mapped"] in ("EPERM", "EAFNOSUPPORT")  # (no IPv6 here: no such socket)
    assert jail.refusals[0] == f"a connection to 127.0.0.1:{elsewhere.port} (python)"


@jailed
def test_its_connection_is_the_brokers_with_its_socket_flags(listeners):
    """Non-blocking, as the tools' are: in progress, then connected; blocking: connected.
    TCP_NODELAY and keepalive, as the tools set them; its close-on-exec flag kept."""
    proxy, _ = listeners
    code = (
        ATTEMPT
        + """
port = int(sys.argv[1])
def nonblocking():
    s = socket.socket()
    s.setblocking(False)
    started = errno.errorcode.get(s.connect_ex(("127.0.0.1", port)), "0")
    select.select([], [s], [], 5)
    return [started, s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR),
            bool(fcntl.fcntl(s, fcntl.F_GETFL) & os.O_NONBLOCK),
            s.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY),
            s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE),
            bool(fcntl.fcntl(s, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)]
def blocking():
    s = socket.socket()
    s.set_inheritable(True)
    s.connect(("127.0.0.1", port))
    s.sendall(b"ok")
    return [s.recv(2).decode(), bool(fcntl.fcntl(s, fcntl.F_GETFL) & os.O_NONBLOCK),
            bool(fcntl.fcntl(s, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)]
attempt("nonblocking", nonblocking)
attempt("blocking", blocking)
null = os.open("/dev/null", os.O_RDONLY)
attempt("not a socket", lambda: socket.socket(fileno=null).connect(("127.0.0.1", port)))
print(json.dumps(found))
"""
    )
    found = run(code, jail_to(proxy.port), proxy.port)
    assert found["nonblocking"] == ["EINPROGRESS", 0, True, 1, 1, True]
    assert found["blocking"] == ["ok", False, False]
    assert found["not a socket"] in ("ENOTSOCK", "EBADF")


@jailed
def test_no_other_kind_of_socket_nor_way_out(listeners, tmp_path):
    proxy, elsewhere = listeners
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(tmp_path / "local.sock"))
    server.listen()
    code = (
        ATTEMPT
        + """
port, other = int(sys.argv[1]), int(sys.argv[2])
libc = ctypes.CDLL(None, use_errno=True)
def call(nr, *args):
    if libc.syscall(nr, *args) < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).close())
attempt("udp6", lambda: socket.socket(socket.AF_INET6, socket.SOCK_DGRAM).close())
attempt("raw", lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW, 1).close())
attempt("packet", lambda: socket.socket(socket.AF_PACKET, socket.SOCK_RAW).close())
attempt("sctp", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, 132).close())
attempt("mptcp", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, 262).close())
attempt("vsock", lambda: socket.socket(40, socket.SOCK_STREAM).close())
attempt("unix", lambda: socket.socket(socket.AF_UNIX).connect(sys.argv[3]))
attempt("unix datagram", lambda: socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM).close())
attempt("unix raw", lambda: socket.socket(socket.AF_UNIX, socket.SOCK_RAW).close())
attempt("fast open", lambda: socket.socket().sendto(b"x", 0x20000000, ("127.0.0.1", other)))
attempt("io_uring", lambda: call(425, 8, ctypes.create_string_buffer(120)))
attempt("ptrace", lambda: call(PTRACE, 0, 0, 0, 0))
attempt("shared memory", lambda: call(SHMGET, 1234, 4096, 0o1666))
def queue():
    if libc.mq_open(b"/dl-ui", os.O_CREAT | os.O_RDWR, 0o666, None) < 0:
        raise OSError(ctypes.get_errno(), "mq_open")
attempt("a queue", queue)
def child():
    code = f"import socket; socket.create_connection(('127.0.0.1', {other}), 5)"
    run = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True)
    return run.stderr.decode().strip().splitlines()[-1]
attempt("child", child)
print(json.dumps(found))
"""
    )
    for name in ("ptrace", "shmget"):
        code = code.replace(name.upper(), str(ARCHES[os.uname().machine][1][name]))
    found = run(code, jail_to(proxy.port), proxy.port, elsewhere.port, tmp_path / "local.sock")
    server.close()
    assert found == {
        "udp": "EAFNOSUPPORT",
        "udp6": "EAFNOSUPPORT",
        "raw": "EAFNOSUPPORT",
        "packet": "EAFNOSUPPORT",
        "sctp": "EPROTONOSUPPORT",
        "mptcp": "EPROTONOSUPPORT",
        "vsock": "EAFNOSUPPORT",
        "unix": "ENOENT",  # (as if there were none: musl looks for nscd's)
        "unix datagram": "EAFNOSUPPORT",  # (sent where it says, without connecting)
        "unix raw": "EAFNOSUPPORT",  # (a datagram one, to Linux)
        "fast open": errno.errorcode[errno.EOPNOTSUPP],
        "io_uring": "ENOSYS",
        "ptrace": "EPERM",
        "shared memory": "EPERM",
        "a queue": "EACCES",  # (POSIX's: a file that it may not write, to Landlock)
        "child": "PermissionError: [Errno 1] Operation not permitted",
    }
    assert elsewhere.taken == 0


@jailed
@pytest.mark.parametrize("to", [frozenset(), sandbox.Direct()], ids=["proxy", "direct"])
def test_nobody_connects_to_a_jailed_process(to):
    """It has no port that's open: what came in there would be around its proxy. Not one it takes
    (which it may: yt-dlp's ``--force-ipv4`` does, to connect from there), nor the one that it'd
    get by listening without."""
    code = (
        ATTEMPT
        + """
taken = socket.socket()
taken.bind(("0.0.0.0", 0))
attempt("port", lambda: taken.getsockname()[1])
attempt("taken", taken.listen)
attempt("none taken", socket.socket().listen)
print(json.dumps(found), flush=True)
sys.stdin.read()  # (till it's been tried)
"""
    )

    async def go() -> dict:
        pipe = asyncio.subprocess.PIPE
        jail = sandbox.Jail(to=to, what="the jail's tests")
        argv = [sys.executable, "-I", "-c", code]
        proc = await sandbox.spawn(argv, jail, env=ENV, stdin=pipe, stdout=pipe)
        try:
            found = json.loads(await asyncio.wait_for(proc.stdout.readline(), 60))
            with pytest.raises(ConnectionRefusedError):
                socket.create_connection(("127.0.0.1", found.pop("port")), 5)
        finally:
            proc.stdin.close()
            await proc.wait()
        return found

    assert asyncio.run(go()) == {"taken": "EPERM", "none taken": "EPERM"}


@jailed
def test_its_address_cant_be_swapped_as_it_connects(listeners):
    """The broker reads the address once and connects a socket of its own to it: another
    thread swapping it meanwhile (back and forth, as fast as it can) never gets elsewhere."""
    proxy, elsewhere = listeners
    code = (
        ATTEMPT
        + """
port, other = int(sys.argv[1]), int(sys.argv[2])
libc = ctypes.CDLL(None, use_errno=True)
def addr(p):
    family = struct.pack("=H", socket.AF_INET)
    return family + struct.pack("!H", p) + socket.inet_aton("127.0.0.1") + bytes(8)
good, bad = addr(port), addr(other)
buf = ctypes.create_string_buffer(good, 16)
stop = []
def swap():
    while not stop:
        ctypes.memmove(buf, bad, 16)
        ctypes.memmove(buf, good, 16)
import threading
threading.Thread(target=swap, daemon=True).start()
results = {}
for _ in range(400):
    s = socket.socket()
    code = 0 if libc.connect(s.fileno(), buf, 16) == 0 else ctypes.get_errno()
    results[errno.errorcode.get(code, "0")] = results.get(errno.errorcode.get(code, "0"), 0) + 1
    s.close()
stop.append(1)
print(json.dumps(results))
"""
    )
    jail = jail_to(proxy.port, quiet=True)
    found = run(code, jail, proxy.port, elsewhere.port)
    assert elsewhere.taken == 0, found
    assert sum(found.values()) == 400 and set(found) <= {"0", "EPERM"}
    assert found.get("0") and found.get("EPERM")  # it did race: some read each way


@jailed
def test_a_jailed_process_has_only_its_files(tmp_path):
    mine, other = tmp_path / "mine", tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    (other / "dlui.db").write_text("secret")
    code = (
        ATTEMPT
        + """
mine, other = sys.argv[1], sys.argv[2]
def write(path):
    with open(path, "w") as f:
        f.write("x")
attempt("write mine", lambda: write(os.path.join(mine, "f")))
attempt("rename in mine", lambda: os.rename(os.path.join(mine, "f"), os.path.join(mine, "g")))
attempt("read other", lambda: open(os.path.join(other, "dlui.db")).read())
attempt("list other", lambda: os.listdir(other))
attempt("write other", lambda: write(os.path.join(other, "f")))
attempt("truncate other", lambda: os.truncate(os.path.join(other, "dlui.db"), 0))
attempt("write tmp", lambda: write("/tmp/dl-ui-jail-test"))
attempt("dl-ui's environment", lambda: open(f"/proc/{os.getppid()}/environ", "rb").read())
attempt("dl-ui's memory", lambda: open(f"/proc/{os.getppid()}/mem", "rb").read(1))
attempt("signal dl-ui", lambda: os.kill(os.getppid(), 0))
print(json.dumps(found))
"""
    )
    found = run(code, jail_to(None, write=(mine,)), mine, other)
    assert (other / "dlui.db").read_text() == "secret"
    assert found["write mine"] == found["rename in mine"] == 0
    for what in ("read other", "list other", "write other", "truncate other", "write tmp"):
        assert found[what] == "EACCES", what
    if os.geteuid() != 0:  # (root reads any process's environment)
        assert found["dl-ui's environment"] == "EACCES"
    assert found["dl-ui's memory"] == "EACCES"
    if jailer.landlock_abi() >= 6:  # (Linux 6.12)
        assert found["signal dl-ui"] == "EPERM"


@jailed
def test_a_rule_is_on_what_dl_ui_opened(tmp_path):
    """A path in a folder the tools write too (``Beneath``) is opened by dl-ui as it spawns the
    jail, never through a link: the rule is on what it opened. A link put in that folder's
    place after reaches nothing more, and what dl-ui opened is closed as the tool starts. A
    link there already, or on its way, and no jail is made (a downloaded file's way may have
    links that stay in the folder)."""
    root, config = tmp_path / "downloads", tmp_path / "config"
    thumbs, moved = root / "site" / "thumbs", root / "site" / "moved"
    thumbs.mkdir(parents=True)
    config.mkdir()
    (config / "dlui.db").write_text("secret")
    code = (
        # What it has as it starts, before it opens anything (ctypes, say: libffi's trampolines
        # keep the Python binary open, in some builds): stdio alone, and the listing's own.
        'import os\nfds = sorted(int(fd) for fd in os.listdir("/proc/self/fd"))\n'
        + ATTEMPT
        + """
found["fds"] = fds
sys.stdin.readline()  # (once its folder's swapped for a link)
def write(path):
    with open(path, "w") as f:
        f.write("x")
attempt("through the link", lambda: write(sys.argv[1]))
attempt("where it went", lambda: write(sys.argv[2]))
print(json.dumps(found))
"""
    )

    async def go() -> dict:
        jail = jail_to(None, write=(sandbox.Beneath(root, thumbs),))
        argv = [sys.executable, "-I", "-c", code, str(thumbs / "a"), str(moved / "b")]
        pipe = asyncio.subprocess.PIPE
        proc = await sandbox.spawn(argv, jail, env=ENV, stdin=pipe, stdout=pipe, stderr=pipe)
        thumbs.rename(moved)
        thumbs.symlink_to(config, target_is_directory=True)
        out, err = await asyncio.wait_for(proc.communicate(b"go\n"), 60)
        assert out, err.decode()
        return json.loads(out)

    found = asyncio.run(go())
    assert found == {"through the link": "EACCES", "where it went": 0, "fds": [0, 1, 2, 3]}
    assert sorted(os.listdir(config)) == ["dlui.db"] and (moved / "b").read_text() == "x"

    def spawned(*rules: sandbox.Beneath) -> None:
        async def go() -> None:
            jail = jail_to(None, read=rules)
            proc = await sandbox.spawn([sys.executable, "-I", "-c", "pass"], jail, env=ENV)
            await proc.wait()

        asyncio.run(go())

    (root / "linked").symlink_to(root / "site", target_is_directory=True)  # (in the folder)
    for rule in (
        sandbox.Beneath(root, thumbs),  # a link there
        sandbox.Beneath(root, thumbs / "dlui.db", links=True),  # out of the folder
        sandbox.Beneath(root, root / "linked" / "moved"),  # one on the way
    ):
        with pytest.raises(OSError):
            spawned(rule)
    spawned(sandbox.Beneath(root, root / "linked" / "moved", links=True))


def test_direct_reaches_public_addresses_its_links_host_and_dns(tmp_path, monkeypatch):
    """Not dl-ui's own machine, the LAN, a cloud's metadata server, nor a VPN client's control
    server: where a page could send a tool (a redirect). Its link's host, if it's a local one,
    on any port; the DNS servers, on 53."""
    monkeypatch.setattr(sandbox, "EXTRA_REACH", set())
    direct = sandbox.Direct(frozenset({"192.168.1.10"}), frozenset({"127.0.0.11"}))
    assert direct.allows(("93.184.215.14", 443)) and direct.allows(("2606:4700::6810:84e5", 80))
    local = ["127.0.0.1", "127.1.2.3", "0.0.0.0", "10.0.0.2", "172.17.0.1", "192.168.1.11"]
    local += ["169.254.169.254", "100.64.0.1", "::1", "::", "fe80::1", "fd00::1"]
    # Of the kinds Python calls global: a local IPv4 one in IPv6's clothes, as a network with IPv6
    # alone (NAT64), a translator or an old kernel has it; site-local ones; and multicast
    local += ["64:ff9b::192.168.1.11", "64:ff9b::169.254.169.254", "::ffff:0:10.0.0.2"]
    local += ["::127.0.0.1", "fec0::1", "ff02::1", "224.0.0.1"]
    assert [ip for ip in local if direct.allows((ip, 8080))] == []
    assert direct.allows(("64:ff9b::93.184.215.14", 443))  # (a public one: NAT64 has to work)
    assert direct.allows(("192.168.1.10", 8080)) and direct.allows(("192.168.1.10", 443))
    assert direct.allows(("127.0.0.11", 53)) and not direct.allows(("127.0.0.11", 8080))

    def hosts(link: str) -> frozenset[str]:
        return asyncio.run(sandbox.pinned(None, link))[1].hosts

    assert hosts("http://192.168.1.10:8080/a.mp4") == {"192.168.1.10"}
    assert hosts("http://[::ffff:10.0.0.2]/a") == {"10.0.0.2"}
    assert hosts("http://[64:ff9b::10.0.0.2]/a") == {"64:ff9b::a00:2"}
    assert hosts("https://93.184.215.14/a") == hosts("https://example.com/a") == frozenset()
    assert hosts("http://localhost:8080/a") & {"127.0.0.1", "::1"}  # (looked up: a local name)
    assert hosts("not a link") == frozenset()
    conf = tmp_path / "resolv.conf"
    conf.write_text("search lan\nnameserver 127.0.0.11\nnameserver fe80::1%eth0\n")
    assert sandbox.resolvers(str(conf)) == {"127.0.0.11", "fe80::1"}
    conf.write_text("")
    assert sandbox.resolvers(str(conf)) == {"127.0.0.1", "::1"}  # (the C libraries' own)


class Echo:
    """A local UDP server that answers each datagram with itself."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                data, peer = self.sock.recvfrom(512)
                self.sock.sendto(data, peer)


@jailed
def test_a_direct_jail_reaches_neither_this_machine_nor_the_lan(listeners, tmp_path, monkeypatch):
    """But its link's host, if it's a local one, and DNS's servers, by UDP too, its sockets' flags
    as asked. Whether there's a way elsewhere it's told, by UDP, as libraries ask (musl finds no
    name at all where there's none to 127.0.0.1), but it isn't connected there."""
    _, elsewhere = listeners
    echo, there = Echo(), frozenset({"127.0.0.1"})
    code = (
        ATTEMPT
        + """
port, udp = int(sys.argv[1]), int(sys.argv[2])
attempt("local", lambda: socket.create_connection(("127.0.0.1", port), 5).close())
attempt("any", lambda: socket.create_connection(("0.0.0.0", port), 5).close())
def by_udp(*ports):
    kind = socket.SOCK_DGRAM | socket.SOCK_NONBLOCK | socket.SOCK_CLOEXEC
    s = socket.socket(socket.AF_INET, kind)
    flags = [bool(fcntl.fcntl(s, fcntl.F_GETFL) & os.O_NONBLOCK),
             bool(fcntl.fcntl(s, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)]
    s.setblocking(True)
    s.settimeout(5)
    for at in ports:
        s.connect(("127.0.0.1", at))
    s.send(b"hi")
    return [*flags, s.recv(2).decode(), s.getpeername()[1] == udp]
attempt("udp", lambda: by_udp(udp))
attempt("udp, then elsewhere", lambda: by_udp(udp, port))
attempt("raw", lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW, 1).close())
attempt("read", lambda: open(sys.argv[3]).read())
print(json.dumps(found))
"""
    )
    (tmp_path / "secret").write_text("x")

    def reached(to: sandbox.Direct) -> tuple[dict, list[str]]:
        jail = sandbox.Jail(to=to, what="the jail's tests")
        return run(code, jail, elsewhere.port, echo.port, tmp_path / "secret"), jail.refusals

    answered = [True, True, "hi", True]
    found, refusals = reached(sandbox.Direct(resolvers=there))  # (not on DNS's port: refused)
    assert found == {
        "local": "EPERM",
        "any": "EPERM",  # (0.0.0.0: this machine, to Linux)
        "udp": "EDESTADDRREQ",  # (as it's sent: not connected)
        "udp, then elsewhere": "EDESTADDRREQ",
        "raw": "EAFNOSUPPORT",
        "read": "EACCES",
    }
    to = (f"127.0.0.1:{elsewhere.port}", f"0.0.0.0:{elsewhere.port}")
    assert refusals == [f"a connection to {at} (python), not a public address" for at in to]
    assert elsewhere.taken == 0
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "DNS", echo.port)
        found, _ = reached(sandbox.Direct(resolvers=there))
        assert (found["local"], found["udp"]) == ("EPERM", answered)
        assert found["udp, then elsewhere"] == "EDESTADDRREQ"  # (not to whom it was before)
    found, _ = reached(sandbox.Direct(hosts=there))
    assert (found["local"], found["udp"]) == (0, answered)
    assert elsewhere.taken == 1
    echo.sock.close()


@jailed
def test_a_direct_jails_udp_hears_dns_servers_alone(monkeypatch):
    """What a socket of its own is sent by anyone else, it isn't given: else it'd be an open port.
    It can't take that off. (Connected to one, it hears that one: the test before.)"""
    server, stranger = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in "ab")
    server.bind(("127.0.0.1", 0))
    monkeypatch.setattr(sandbox, "DNS", server.getsockname()[1])
    code = (
        ATTEMPT
        + """
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
attempt("the filter off", lambda: sock.setsockopt(socket.SOL_SOCKET, 27, 0))  # SO_DETACH_FILTER
sock.bind(("0.0.0.0", 0))
print(sock.getsockname()[1], flush=True)
sys.stdin.readline()  # (once it's been sent both)
sock.setblocking(False)
for name in ("first", "then"):
    attempt(name, lambda: sock.recv(100).decode())
print(json.dumps(found))
"""
    )

    async def go() -> dict:
        pipe = asyncio.subprocess.PIPE
        jail = sandbox.Jail(to=sandbox.Direct(), what="the jail's tests")
        argv = [sys.executable, "-I", "-c", code]
        proc = await sandbox.spawn(argv, jail, env=ENV, stdin=pipe, stdout=pipe)
        port = int(await asyncio.wait_for(proc.stdout.readline(), 60))
        stranger.sendto(b"a stranger", ("127.0.0.1", port))
        server.sendto(b"a server", ("127.0.0.1", port))
        return json.loads((await asyncio.wait_for(proc.communicate(b"go\n"), 60))[0])

    found = asyncio.run(go())
    server.close()
    stranger.close()
    assert found == {"the filter off": "EPERM", "first": "a server", "then": "EAGAIN"}


@jailed
def test_a_blocking_connection_is_waited_for_a_while_only(monkeypatch):
    """Else a jail could hold the broker's workers up (and every other jail's connections)
    with connections that never come."""
    monkeypatch.setattr(sandbox, "CONNECT_TIMEOUT", 0.5)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(0)
    port = server.getsockname()[1]
    held = []
    for _ in range(4):  # its queue full: the next connection's SYNs are dropped
        held.append(socket.socket())
        held[-1].setblocking(False)
        held[-1].connect_ex(("127.0.0.1", port))
    code = (
        ATTEMPT
        + """
import time
started = time.monotonic()
attempt("blocking", lambda: socket.socket().connect(("127.0.0.1", int(sys.argv[1]))))
found["waited"] = time.monotonic() - started
print(json.dumps(found))
"""
    )
    found = run(code, jail_to(port), port)
    for sock in (*held, server):
        sock.close()
    assert found["blocking"] == "ETIMEDOUT" and found["waited"] < 10


@jailed
def test_without_its_broker_a_jail_connects_nowhere(listeners):
    """Fails closed: the broker gone (here, its listener closed), connecting fails."""
    proxy, _ = listeners
    code = (
        ATTEMPT
        + """
sys.stdin.read()  # (until its broker is gone)
attempt("proxy", lambda: socket.create_connection(("127.0.0.1", int(sys.argv[1])), 5).close())
print(json.dumps(found))
"""
    )
    jail = jail_to(proxy.port)

    async def go() -> bytes:
        argv = [sys.executable, "-I", "-c", code, str(proxy.port)]
        pipe = asyncio.subprocess.PIPE
        proc = await sandbox.spawn(argv, jail, env=ENV, stdin=pipe, stdout=pipe, stderr=pipe)
        for listener, watched in list(sandbox.broker._jails.items()):  # (watched once spawned)
            if watched is jail:
                sandbox.broker._forget(listener)
        out, err = await asyncio.wait_for(proc.communicate(), 60)  # (its input closed: it goes on)
        assert out, err.decode()
        return out

    assert json.loads(asyncio.run(go())) == {"proxy": "ENOSYS"}
    assert proxy.taken == 0


PRIORITIES = """
import ctypes, json, os, platform, threading
libc = ctypes.CDLL(None, use_errno=True)
policy, disk = {"x86_64": (145, 252), "aarch64": (120, 31)}[platform.machine()]
found = {}
def mine(who):  # its policy (5: SCHED_IDLE), and its disk's class (3: idle); by the system calls
    found[who] = [libc.syscall(policy, 0), libc.syscall(disk, 1, 0) >> 13]  # (musl: no wrapper)
mine("process")
thread = threading.Thread(target=mine, args=("thread",))
thread.start()
thread.join()
print(json.dumps(found))
"""


@jailed
def test_viewings_work_has_the_lowest_priorities(monkeypatch):
    """A jail for viewing's work (a preview's FFmpeg, a picture's decoder): it, and all it starts
    (each thread too), have only what CPU and disk nothing else wants; a download's, as it was."""
    monkeypatch.setattr(sandbox, "IDLE", True)  # (as dl-ui has it: the other tests, not)
    idle = run(PRIORITIES, sandbox.Jail(to=frozenset(), what="the jail's tests", idle=True))
    assert idle == {"process": [5, 3], "thread": [5, 3]}
    plain = run(PRIORITIES, sandbox.Jail(to=frozenset(), what="the jail's tests"))
    assert plain["process"][0] == plain["thread"][0] == 0  # (SCHED_OTHER)
    assert plain["process"][1] != 3 and plain["thread"][1] != 3


@jailed
def test_a_process_has_so_much_memory_and_a_file_thats_open():
    """What unpacks a stranger's archive: it has no more than it's given, and is the first to go
    where the machine has none left. It reads a file dl-ui has open, which has no name."""

    held = os.memfd_create("held")
    os.write(held, b"held ")

    async def run(memory: int | None) -> str:
        takes = "dd if=/dev/zero of=/dev/null bs=300M count=1 2>/dev/null && echo 300 MB"
        reads = 'cat "$1"; cat /proc/self/oom_score_adj'
        argv = ["/bin/sh", "-c", f"{reads}; {takes}", "sh", sandbox.Held(held)]
        jail, pipe = sandbox.Jail(to=frozenset(), what="the jail's tests"), asyncio.subprocess.PIPE
        proc = await sandbox.spawn(argv, jail, env=ENV, memory=memory, stdout=pipe)
        return (await proc.communicate())[0].decode()

    assert asyncio.run(run(200 << 20)) == "held 1000\n"
    assert asyncio.run(run(None)).endswith("\n300 MB\n")
    os.close(held)


@jailed
def test_a_secret_is_its_process_own_to_read():
    """A ``Secret`` (a proxy's password, in a tool's config file) is a file in memory, which
    its process reads as often as it likes, and those it starts if it passes them it: off
    its command line, which any process reads; sealed; and no other jail's to read. dl-ui
    keeps none open."""
    holder = (
        ATTEMPT
        + """
path = sys.argv[1]
fd = int(path.rsplit("/", 1)[1])
child = [sys.executable, "-I", "-c", "import sys; print(open(sys.argv[1]).read(), end='')", path]
attempt("path", lambda: path)
attempt("read", lambda: [open(path).read(), open(path).read()])
attempt("mode", lambda: oct(os.stat(path).st_mode & 0o777))
attempt("write", lambda: open(path, "w").close())
attempt("cmdline", lambda: open("/proc/self/cmdline", "rb").read().decode().split("\\0")[-2:])
attempt("child", lambda: subprocess.run(child, capture_output=True, pass_fds=[fd]).stdout.decode())
print(json.dumps(found), flush=True)
sys.stdin.read()  # (till the other jail has tried)
"""
    )
    other = ATTEMPT + "attempt('read', lambda: open(sys.argv[1]).read())\nprint(json.dumps(found))"

    async def go() -> tuple[dict, dict, list[str]]:
        pipe = asyncio.subprocess.PIPE
        argv = [sys.executable, "-I", "-c", holder, sandbox.Secret("test", "s3cret\n")]
        jail = sandbox.Jail(to=frozenset(), what="the jail's tests")
        proc = await sandbox.spawn(argv, jail, env=ENV, stdin=pipe, stdout=pipe)
        kept = []
        for fd in os.listdir("/proc/self/fd"):
            with contextlib.suppress(OSError):  # (listdir's own, closed)
                kept.append(os.readlink(f"/proc/self/fd/{fd}"))
        try:
            found = json.loads(await asyncio.wait_for(proc.stdout.readline(), 60))
            theirs = f"/proc/{proc.pid}/fd/{found['path'].rsplit('/', 1)[1]}"
            argv = [sys.executable, "-I", "-c", other, theirs]
            peer = await sandbox.spawn(argv, sandbox.Jail(to=frozenset()), env=ENV, stdout=pipe)
            tried = json.loads((await asyncio.wait_for(peer.communicate(), 60))[0])
        finally:
            proc.stdin.close()
            await proc.wait()
        return found, tried, kept

    found, tried, kept = asyncio.run(go())
    assert found.pop("path").startswith("/proc/self/fd/")
    assert found == {
        "read": ["s3cret\n", "s3cret\n"],
        "mode": "0o600",
        "write": "EPERM",  # (sealed)
        "cmdline": [found["cmdline"][0], ""],
        "child": "s3cret\n",
    }
    assert found["cmdline"][0].startswith("/proc/self/fd/")
    assert tried == {"read": "EACCES"}
    assert not any("dl-ui-test" in link for link in kept)


@jailed
def test_a_listener_is_its_own_jails_alone(listeners):
    """A ``Listener`` (where a tool's own HTTP proxy is served to it) is a socket on this machine
    that its process has from the start, which the processes of its jail can connect to: not
    another jail's, nor does it let its own anywhere else. dl-ui keeps none open."""
    holder = (
        ATTEMPT
        + """
sock = socket.socket(fileno=int(sys.argv[1]))
port = sock.getsockname()[1]
child = "import socket, sys; print(socket.create_connection(('127.0.0.1', int(sys.argv[1])), 5))"
child = [sys.executable, "-I", "-c", child]
attempt("port", lambda: port)
attempt("own", lambda: subprocess.run([*child, str(port)], stdout=subprocess.DEVNULL).returncode)
attempt("elsewhere", lambda: socket.create_connection(("127.0.0.1", int(sys.argv[2])), 5))
print(json.dumps(found), flush=True)
sys.stdin.read()  # (till the other jail has tried)
"""
    )
    other = ATTEMPT + (
        "attempt('port', lambda: socket.create_connection(('127.0.0.1', int(sys.argv[1])), 5))\n"
        "print(json.dumps(found))"
    )
    proxy, elsewhere = listeners

    async def go() -> tuple[dict, dict]:
        pipe = asyncio.subprocess.PIPE
        argv = [sys.executable, "-I", "-c", holder, sandbox.Listener("test"), str(elsewhere.port)]
        proc = await sandbox.spawn(argv, jail_to(proxy.port), env=ENV, stdin=pipe, stdout=pipe)
        try:
            found = json.loads(await asyncio.wait_for(proc.stdout.readline(), 60))
            argv = [sys.executable, "-I", "-c", other, str(found["port"])]
            peer = await sandbox.spawn(argv, jail_to(proxy.port), env=ENV, stdout=pipe)
            tried = json.loads((await asyncio.wait_for(peer.communicate(), 60))[0])
        finally:
            proc.stdin.close()
            await proc.wait()
        return found, tried

    found, tried = asyncio.run(go())
    port = found.pop("port")
    assert found == {"own": 0, "elsewhere": "EPERM"} and elsewhere.taken == 0
    assert tried == {"port": "EPERM"}
    with pytest.raises(ConnectionRefusedError):  # (it went with its process)
        socket.create_connection(("127.0.0.1", port), 5)


def test_dl_ui_starts_only_where_the_jail_works(monkeypatch):
    """Its check runs a probe in a jail: one that gets out of it stops dl-ui starting; so does
    a kernel (or a container's seccomp) without openat2, by which dl-ui opens what's in the
    folders the tools write."""
    monkeypatch.setattr(sandbox, "_checked", False)
    monkeypatch.setattr(sandbox, "JAILER", Path(__file__).with_name("no-such-jailer.py"))
    with pytest.raises(RuntimeError, match="jail does not work here"):
        asyncio.run(sandbox.check())
    monkeypatch.undo()
    monkeypatch.setattr(sandbox, "_checked", False)

    def no_openat2(*args, **kwargs):
        raise OSError(errno.ENOSYS, "Function not implemented")

    monkeypatch.setattr(sandbox.safefs, "openat2", no_openat2)
    with pytest.raises(RuntimeError, match="openat2"):
        asyncio.run(sandbox.check())


# Every way Python has to start a process, as dl-ui's code would write it
STARTS = re.compile(
    r"subprocess_(?:exec|shell)|\b(?:subprocess\.\w+\(|os\.(?:system|popen|exec\w*|spawn\w*"
    r"|posix_spawn\w*|fork\w*)\b|pty\.(?:spawn|fork)|multiprocessing|ProcessPoolExecutor)"
)


def test_a_jail_reads_pythons_packages_from_another_environment_too(monkeypatch):
    """Python's packages that a ``.pth`` file adds from another environment (as ``uv run --with``
    lays one over another) are read in a jail too, where Python imports them; not the user's own
    (Python's run isolated there), nor what else is on dl-ui's own path."""
    overlay, users = "/elsewhere/lib/python3.14/site-packages", site.getusersitepackages()
    monkeypatch.setattr(sys, "path", [*sys.path, overlay, users, "/home/me/project"])
    readable = sandbox.readable()
    assert Path(overlay) in readable
    assert Path(users) not in readable and Path("/home/me/project") not in readable


def test_dl_ui_starts_nothing_outside_the_jail():
    """Every process dl-ui starts, it starts through ``sandbox.spawn``: its code has no other
    way to start one but in what runs in a jail already (the jailer becoming the tool,
    megatools' driver, cyberdrop-dl's and open directories' runners, dl-ui's FFmpeg)."""
    src = Path(dlui.__file__).parent
    found = {
        str(path.relative_to(src)): sorted({m.group(0) for m in STARTS.finditer(path.read_text())})
        for path in src.rglob("*.py")
    }
    assert {name: starts for name, starts in found.items() if starts} == {
        "jail/sandbox.py": ["subprocess_exec"],  # (asyncio.create_subprocess_exec: spawn's)
        "jail/jailer.py": ["os.execvp"],
        "jail/ffmpeg.py": ["os.execv"],
        "downloaders/cyberdl_run.py": ["subprocess.Popen("],
        "downloaders/megatools_run.py": ["subprocess.Popen(", "subprocess.run("],
        "downloaders/opendir_run.py": ["subprocess.Popen(", "subprocess.run("],
    }


# --- the jail, as dl-ui runs the tools -------------------------------------------------------


def test_a_profile_is_pinned_to_its_proxys_address(monkeypatch):
    """The tools get it at its address (they can't look up names), and reach it alone; an
    https:// proxy keeps its name (its certificate's); one not found, its tools reach nowhere."""
    from dlui.proxies import ProxyProfile

    def pin(url: str):
        return asyncio.run(sandbox.pinned(ProxyProfile("p", "P", url)))

    proxy, reach = pin("socks5h://u:p%40ss@localhost:1080")
    assert proxy.url == "socks5h://u:p%40ss@127.0.0.1:1080" or proxy.url.startswith(
        "socks5h://u:p%40ss@[::1]"
    )
    assert ("127.0.0.1", 1080) in reach or ("::1", 1080) in reach
    assert pin("http://10.0.0.2:3128") == (
        ProxyProfile("p", "P", "http://10.0.0.2:3128"),
        frozenset({("10.0.0.2", 3128)}),
    )
    proxy, reach = pin("https://localhost:443")
    assert proxy.url == "https://localhost:443" and reach
    proxy, reach = pin("http://no-such-host.invalid:3128")
    assert proxy.url == "http://no-such-host.invalid:3128" and reach == frozenset()
    monkeypatch.setattr(sandbox, "EXTRA_REACH", set())
    direct = sandbox.Direct(frozenset(), sandbox.resolvers())  # (public addresses, and DNS)
    assert asyncio.run(sandbox.pinned(None)) == (None, direct)


def test_each_tool_reads_its_own_config_files(tmp_path):
    from dlui.downloaders import RunContext, ytdlp

    ctx = RunContext(
        url="https://a.b",
        download_dir=tmp_path / "downloads",
        config_dir=tmp_path / "config",
        job_dir=tmp_path / "config" / "jobs" / "j",
        proxy=None,
        cache_dir=tmp_path / "config" / "cache" / "profiles" / "direct",
        kept_dir=tmp_path / "cache",
        tool="megatools",
    )
    jail = sandbox.tools_jail(ctx, "a test")
    assert tmp_path / "config" / "megatools" in jail.read
    # (and no other profile's cache: Deno's is its own)
    assert set(jail.write) == {ctx.download_dir, ctx.job_dir, ctx.cache_dir}
    assert jail.to == frozenset()  # (nowhere, by default)
    ctx.tool = "ytdlp"
    jail = sandbox.tools_jail(ctx, "a test")
    assert not [p for p in jail.read if "megatools" in p.name]
    # (no archive; of the pictures and clips dl-ui keeps, nothing: its notes beside them alone)
    notes = ctx.kept_dir / ytdlp.FORMATS
    assert set(jail.write) == {ctx.download_dir, ctx.job_dir, ctx.cache_dir, notes}


@jailed
def test_a_tool_that_goes_around_its_proxy_is_stopped(client, monkeypatch):
    """Refused, said in its log, and failed for good (it would only be refused again).
    Direct, it reaches public addresses alone, but its link's own host if it's a local one."""
    from tests.conftest import wait_job

    monkeypatch.setattr(sandbox, "EXTRA_REACH", set())
    proxy, elsewhere = Listener(), Listener()
    res = client.post("/api/proxies", json={"name": "A", "url": f"http://127.0.0.1:{proxy.port}"})
    body = {
        "url": "https://a.b/x",
        "tool": "dummy",
        "options": {"connect": f"127.0.0.1:{elsewhere.port}"},
    }
    job = client.post("/api/jobs", json={**body, "proxy": res.json()["id"]}).json()[0]
    done = wait_job(client, job["id"])
    assert done["status"] == "failed" and done["attempts"] == 1
    refusal = f"a connection to 127.0.0.1:{elsewhere.port} (python"
    assert done["error"].startswith(f"Killswitch blocked {refusal}")
    assert f"[killswitch] blocked {refusal}" in client.get(f"/api/jobs/{job['id']}/log").text
    assert elsewhere.taken == 0
    direct = client.post("/api/jobs", json={**body, "url": "https://a.b/y", "proxy": "direct"})
    done = wait_job(client, direct.json()[0]["id"])
    assert done["status"] == "failed" and done["error"].endswith(", not a public address")
    assert elsewhere.taken == 0
    url = f"http://127.0.0.1:{elsewhere.port}/z"  # (the link's own host: a local server's)
    direct = client.post("/api/jobs", json={**body, "url": url, "proxy": "direct"})
    assert wait_job(client, direct.json()[0]["id"])["status"] == "completed"
    assert elsewhere.taken == 1
    proxy.close()
    elsewhere.close()


@jailed
def test_a_name_that_dns_blocks_is_a_server_thats_down(client):
    """It's at 0.0.0.0, which is refused too. A download that did without it is done; one that
    couldn't is tried again. Through a proxy, a tool can't ask DNS: there it's a way around that."""
    from tests.conftest import wait_until

    proxy = Listener()
    res = client.post("/api/proxies", json={"name": "A", "url": f"http://127.0.0.1:{proxy.port}"})

    def ended(connect: str, via: str = "direct") -> tuple[dict, str]:
        body = {"url": f"https://a.b/{connect}", "tool": "dummy", "options": {"connect": connect}}
        job = client.post("/api/jobs", json={**body, "proxy": via}).json()[0]
        link = f"/api/jobs/{job['id']}"

        def over() -> bool:
            job.update(client.get(link).json())
            return job["status"] in ("completed", "failed") or bool(job["retry_at"])

        wait_until(over)
        return job, client.get(f"{link}/log").text

    for at in ("[::]:443", "0.0.0.0:443"):  # (the first where there's IPv6 alone)
        job, log = ended(f"?{at}")
        assert job["status"] == "completed", log
    assert "[killswitch] blocked a connection to 0.0.0.0:443 (python" in log
    job, log = ended("0.0.0.0:443")
    assert (job["status"], job["attempts"]) == ("queued", 1), log
    job, log = ended("?0.0.0.0:443", via=res.json()["id"])
    assert (job["status"], job["why"]) == ("failed", "Blocked by killswitch"), log
    proxy.close()


def test_what_a_listing_was_refused_is_in_its_jobs_log(client, monkeypatch):
    """As what a run was: a tool may do all its connecting as it lists a link's files."""
    from dlui.downloaders import Item
    from tests.conftest import wait_listed
    from tests.support.dummy import Dummy

    proxy, elsewhere = Listener(), Listener()

    async def list_items(self, url, options, ctx, run, found=None):
        around = f"socket.create_connection(('127.0.0.1', {elsewhere.port}), 5)"
        await run([sys.executable, "-c", f"import socket\ntry: {around}\nexcept OSError: pass"])
        return [Item("a", "a.bin", size=1)]

    monkeypatch.setattr(Dummy, "list_items", list_items)
    res = client.post("/api/proxies", json={"name": "A", "url": f"http://127.0.0.1:{proxy.port}"})
    body = {"url": "https://a.b/x", "tool": "dummy", "proxy": res.json()["id"], "paused": True}
    job = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, job["id"])
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert f"[killswitch] blocked a connection to 127.0.0.1:{elsewhere.port} (python" in log
    assert elsewhere.taken == 0
    proxy.close()
    elsewhere.close()
