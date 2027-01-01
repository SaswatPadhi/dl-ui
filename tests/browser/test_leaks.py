"""What a run gives away, in the browser's image: what a page can read, against an untouched
Firefox; how it says hello; which hosts are asked for anything; and whether one browser gets to
another, or leaves anything behind."""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import subprocess
import sys
import time
from pathlib import Path

import curl_cffi
import pytest

from dlui import look
from dlui.downloaders import filehost_run
from tests.browser.half import EXIT, SEALED, Relay, docker
from tests.browser.hello import Listener
from tests.browser.hosts import AUTHORITY, CERTIFICATE, HOSTS
from tests.browser.two import Two
from tests.support.servers import Socks5Proxy

STAY = {"pages": "^https://media", "steps": [{"wait": "stays (\\d+) seconds"}]}  # (the page says)
QUIET = 150  # seconds a browser is watched for calls of its own (one came after a minute)


@pytest.fixture(scope="module", autouse=True)
def watched(half):
    """A browser left on a page, from before the first of these tests till after the last."""
    from tests.browser.hosts import Hosts

    with Hosts() as hosts, half.run("https://media.test/stay", STAY, hosts.port) as run:
        run.next("opened")
        run.since = time.monotonic()
        yield run


@pytest.fixture
def untouched(half, hosts):
    """What a page finds in an untouched Firefox, on a desktop like another's."""
    made = []

    def find(link: str, desktop: dict) -> dict:
        relay = Relay(half.folder / "untouched.sock", HOSTS, {443: hosts.port})
        made.append(relay.__enter__())
        pem = CERTIFICATE.read_text().partition("-----BEGIN PRIVATE KEY")[0]
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
        fingerprint = ":".join(digest[i : i + 2] for i in range(0, 64, 2))
        script = Path(__file__).with_name("untouched.py")
        options = ["-v", f"{half.folder}:/run/dl-ui-browser:ro", "-v", f"{script}:/untouched.py:ro"]
        options += ["--tmpfs", "/etc/firefox/policies:mode=755", *half.options]  # (none there)
        command = ["python3", "/untouched.py", "/run/dl-ui-browser/untouched.sock"]
        command += [link, json.dumps(desktop), fingerprint]
        made.append(docker("run", "-d", *SEALED, *options, half.image, *command))
        return hosts.found.get(timeout=90)

    yield find
    for container in made[1:]:
        docker("rm", "-f", container)
    for relay in made[:1]:
        relay.__exit__()


def test_a_page_reads_what_it_would_in_an_untouched_firefox(half, hosts, untouched):
    """Of some 13,000 values, those the desktop drawn is said to differ in, and no other: a
    setting or a policy that a page could tell shows here, as may a new Firefox's."""
    link = "https://media.test/walk"
    with half.run(link, STAY, hosts.port) as run:
        desktop = run.next("opened")["desktop"]
        ours = hosts.found.get(timeout=90)
    plain = untouched(link, desktop)
    assert len(ours) > 10_000
    # The disk's size shows, else: a tenth of it, or 10 GiB
    assert json.loads(ours.pop("ask storage")) == 10 << 30 and plain.pop("ask storage")
    # Software graphics (llvmpipe) is hidden by Firefox's own WebGLRenderInfo target
    for key in (
        "ask 3D RENDERER",
        "ask 3D renderer",
        "ask 3D unmasked vendor",
        "ask 3D unmasked renderer",
    ):
        assert json.loads(ours.pop(key)) == "Mozilla"
        assert json.loads(plain.pop(key)) not in ("", "Mozilla")
    extensions = json.loads(plain.pop("ask 3D extensions"))
    assert "WEBGL_debug_shaders" in extensions
    assert json.loads(ours.pop("ask 3D extensions")) == [
        ext for ext in extensions if ext != "WEBGL_debug_shaders"
    ]
    name = [ours[f"navigator.{key}"] for key in ("userAgent", "appVersion")]
    assert all(("Ubuntu" in part) == desktop["ubuntu"] for part in name)

    def said(value: str | None) -> str:
        return str(value).replace("X11; Ubuntu; ", "X11; ").replace("(X11; Ubuntu)", "(X11)")

    differ = {k: (ours.get(k), plain.get(k)) for k in ours.keys() | plain.keys()}
    assert {k: (a, b) for k, (a, b) in differ.items() if said(a) != said(b)} == {}
    assert json.loads(ours["ask focus"]) == [True, "visible"]
    assert ours["navigator.webdriver"] == "boolean: false"


def test_a_page_sees_its_desktop(half, hosts):
    """The one that was drawn, all of it; and the exit's time zone."""
    with half.run("https://media.test/desktop", STAY, hosts.port) as run:
        desktop = run.next("opened")["desktop"]
        found = hosts.found.get(timeout=90)
    width, height = desktop["screen"]
    across = width - desktop["left"] - desktop["right"]
    along = height - desktop["top"] - desktop["bottom"]
    assert found["screen"] == found["room"] == [width, height]  # (Firefox says so of any)
    assert found["window"] == [across, along]
    assert found["at"] == ([desktop["left"], desktop["top"]] if desktop["x11"] else [0, 0])
    accent = [int(desktop["accent"][i : i + 2], 16) for i in (1, 3, 5)]
    assert found["accent"] == "rgb({}, {}, {})".format(*accent)
    assert found["dark"] == desktop["dark"]
    assert found["processors"] == desktop["processors"]
    assert (found["voices"] > 10_000) if desktop["voices"] else found["voices"] == 0
    assert found["timezone"] == EXIT["timezone"]


def test_a_page_finds_the_exits_address(half, hosts):
    """By WebRTC, with an address server's help: the exit's, as in a browser behind a VPN; its own
    is masked; and no error, which no ordinary browser shows."""
    with half.run("https://media.test/address", STAY, hosts.port) as run:
        run.next("opened")
        found = hosts.found.get(timeout=90)
    assert found["errors"] == []
    over = [candidate for candidate in found["candidates"] if candidate["protocol"] == "udp"]
    assert [candidate["type"] for candidate in over] == ["host", "srflx"]
    own, outer = over
    assert own["address"].endswith(".local")
    assert outer["address"] == EXIT["address"]
    assert outer["relatedAddress"] == "0.0.0.0" and outer["after"] >= 1000 * EXIT["trip"]


def test_dl_uis_curl_says_hello_as_firefox_does(half):
    """With what the browser says it should: then the file is asked for by the same program, as
    far as its host can tell. One that fails means a newer Firefox says something new, which
    ``curl_cffi`` may not know yet (``dlui_browser.protocol.CURL``)."""
    with Listener() as firefox, half.run("https://media.test/", STAY, firefox.port) as run:
        run.next("opened")
        said = firefox.first()
    curl = half.hello["curl"]
    with Listener() as other:
        options = {
            curl_cffi.CurlOpt.SSL_EC_CURVES: curl["curves"],
            curl_cffi.CurlOpt.RESOLVE: [f"media.test:{other.port}:127.0.0.1"],
        }
        # (trust_env: else through a proxy of this machine's)
        with (
            curl_cffi.Session(trust_env=False, curl_options=options) as session,
            pytest.raises(curl_cffi.exceptions.RequestException),  # (it's hung up on)
        ):
            link, authority = f"https://media.test:{other.port}/", str(AUTHORITY)
            session.get(link, impersonate=curl["impersonate"], verify=authority, timeout=10)
    assert other.first() == said


def test_dl_uis_curl_asks_as_firefox_does(half, tmp_path, monkeypatch):
    """Over HTTP/2, which most hosts speak: the file's request, as Firefox made it, and as dl-ui
    makes it again: the same headers in the same order, as urgent, after the same frames, for its
    host to see. And as dl-ui asks for any link (``look``), which a newer Firefox may ask for
    otherwise."""
    assert look.LIBRARY, "sh scripts/firefox/build.sh .venv/bin/python .venv"
    plugin = {"pages": r"^https://media\.test/", "steps": []}
    with Two() as host:
        with half.run("https://media.test/a.rar", plugin, host.port) as run:
            link = run.next("ended")["link"]
        firefox = host.asked.get(timeout=5)
        with Socks5Proxy(hosts=("media.test",), ports={443: host.port}) as proxy:
            spec = {"url": link["url"], "headers": link["headers"], "body": None}
            spec |= {**half.hello["curl"], "proxy": proxy.url(), "folder": str(tmp_path / "a")}
            spec |= {"tag": "0", "name": None, "title": "a.rar", "resume": True, "limit": None}
            (tmp_path / "spec.json").write_text(json.dumps(spec))
            argv = [sys.executable, "-I", filehost_run.__file__, str(tmp_path / "spec.json")]
            env = {**os.environ, **look.ENVIRONMENT, "SSL_CERT_FILE": str(AUTHORITY)}
            done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.asked.get(timeout=5) == firefox
    assert ("te", "trailers") in firefox[1]  # (which no extension sees)
    said = {name: value for name, value in firefox[1] if not name.startswith(":")}
    mozillas = said["user-agent"].replace("Ubuntu; ", "")  # (some of its desktops have Ubuntu's)
    assert mozillas == look.agent(mozillas.rpartition("/")[2])
    monkeypatch.setattr(look, "AGENT", said["user-agent"])
    asked = {name.lower(): value for name, value in look.headers("page", link["url"]).items()}
    assert asked == {name: said[name] for name in said if name != "te"} | {
        "connection": "keep-alive"
    }


def test_a_browser_gets_to_nothing_of_anothers(half, watched):
    """In a jail as its Firefox's: another's display, sound, driver and relay, and dl-ui's own
    socket, aren't there for it, nor in the place of its own (as its sound, say, would lead it
    there, taken over); another's folder can't be read; no address answers."""
    code = """
import asyncio, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from dlui_browser import browser, jail, protocol
order = protocol.Order("other", "https://media.test/", "/run/dl-ui-browser/other.sock", {})
other = browser.Browser(order, 8)
for name in ("home", "extension", "sound"):
    (other.folder / name).mkdir(parents=True)
OWN = {"/tmp/.X11-unix/X8": "/tmp/.X11-unix/X1", "/runs/8/sound/socket": "/runs/1/sound/socket",
       "/runs/8/driver": "/run/dl-ui-browser/control.sock"}
for path, theirs in OWN.items():
    Path(path).symlink_to(theirs)
for what in ("its display", "its sound"):
    other._processes[what] = SimpleNamespace(pid=os.getpid())
probe = '''
import glob, json, socket
def attempt(how):
    try:
        how()
        return "got there"
    except OSError as exc:
        return type(exc).__name__
def connect(path):
    socket.socket(socket.AF_UNIX).connect(path)
found = {}
for path in ("/tmp/.X11-unix/X1", "/runs/1/sound/socket", "/runs/1/driver", "/runs/1/home/debugger",
             "/run/dl-ui-browser/control.sock", RELAY):
    found[path] = attempt(lambda: connect(path))
found["own"] = [attempt(lambda: connect(path)) for path in OWN]
found["read"] = attempt(lambda: open("/runs/1/home/profile/user.js").read())
found["write"] = attempt(lambda: open("/runs/1/home/profile/new", "w"))
found["tcp"] = attempt(lambda: socket.create_connection(("127.0.0.1", 80), 5))
print(json.dumps(found))
'''.replace("RELAY", repr(sys.argv[1])).replace("OWN", repr(list(OWN)))
async def main():
    pipe = asyncio.subprocess.PIPE
    argv = [sys.executable, "-I", "-c", probe]
    done = await jail.spawn(argv, other.firefox(), env={"PATH": "/usr/bin"}, stdout=pipe)
    print((await done.communicate())[0].decode())
    Path("/tmp/.X11-unix/X8").unlink()
asyncio.run(main())
"""
    relay = f"/run/dl-ui-browser/{watched.name}.sock"
    found = json.loads(docker("exec", half.container, "python3", "-c", code, relay))
    docker("exec", half.container, "python3", "-c", "import shutil; shutil.rmtree('/runs/8')")
    assert found.pop("own") == ["ConnectionRefusedError"] * 3
    reached = {found.pop(name) for name in ("read", "write", "tcp")}
    assert reached == {"PermissionError"}
    assert len(found) == 6 and set(found.values()) == {"FileNotFoundError"}


# In jails as two runs' Firefoxes have them: one listens, by all the ways there are, and the other
# has its say, from every port and address that it can
TWO = r"""
import asyncio, json, sys
from dlui_browser import browser, jail, protocol, stun
START = '''
import ctypes, json, os, socket, struct, sys
libc = ctypes.CDLL(None, use_errno=True)
found = {}
def attempt(name, how):
    try:
        found[name] = how()
    except OSError as exc:
        found[name] = type(exc).__name__
def shared():
    if libc.shmget(4321, 100, 0o1666) < 0:
        raise OSError(ctypes.get_errno(), "shmget")
def queue():
    if libc.mq_open(b"/both", os.O_CREAT | os.O_RDWR, 0o666, None) < 0:
        raise OSError(ctypes.get_errno(), "mq_open")
attempt("memory", shared)
attempt("queue", queue)
def udp(family, *where):
    sock = socket.socket(family, socket.SOCK_DGRAM)
    sock.bind(where)
    sock.settimeout(0.5)
    return sock
'''
HEARS = START + '''
ears = [udp(socket.AF_INET, "127.0.0.3", 5000), udp(socket.AF_INET, "0.0.0.0", 5001)]
if socket.has_dualstack_ipv6():
    ears.append(udp(socket.AF_INET6, "::", 5002))
print("ready", flush=True)
sys.stdin.readline()
for ear in ears:
    attempt(f"at {ear.getsockname()[1]}", lambda: ear.recv(100).decode("latin-1"))
print(json.dumps(found))
'''
SAYS = START + '''
STUN = struct.pack(">HHI", 0x0101, 0, 0x2112A442) + b"hello"
def say(family, host, port, to, source=None):
    more = struct.pack("i4s4s", 0, socket.inet_aton(source or "0.0.0.0"), bytes(4))  # IP_PKTINFO
    udp(family, host, port).sendmsg([STUN], [(0, 8, more)] if source else [], 0, to)
    return "said"
four, six = socket.AF_INET, socket.AF_INET6
for port in (*json.loads(sys.argv[1]), 0):
    for host in ("127.0.0.1", "127.0.0.2", "0.0.0.0"):
        attempt(f"{host} {port}", lambda: say(four, host, port, ("127.0.0.3", 5000)))
    to = ("127.0.0.1", 5001)
    attempt(f"as 127.0.0.1 {port}", lambda: say(four, "127.0.0.2", port, to, "127.0.0.1"))
    if socket.has_dualstack_ipv6():
        for host in ("::1", "::", "::ffff:127.0.0.4"):
            attempt(f"{host} {port}", lambda: say(six, host, port, ("::ffff:127.0.0.1", 5002)))
print(json.dumps(found))
'''
async def main():
    async def start(slot, code, *args):
        order = protocol.Order(str(slot), "https://media.test/", f"/run/{slot}.sock", {})
        one = browser.Browser(order, slot, stun.PORTS)
        for name in ("home", "extension"):
            (one.folder / name).mkdir(parents=True)
        pipe, env = asyncio.subprocess.PIPE, {"PATH": "/usr/bin"}
        argv = [sys.executable, "-I", "-c", code, *args]
        return await jail.spawn(argv, one.firefox(), env=env, stdin=pipe, stdout=pipe)
    hears = await start(7, HEARS)
    await hears.stdout.readline()
    said, _ = await (await start(8, SAYS, json.dumps(stun.PORTS))).communicate()
    heard, _ = await hears.communicate(b"well?\n")
    print(json.dumps([json.loads(said), json.loads(heard)]))
asyncio.run(main())
"""


def test_a_browser_isnt_heard_by_another(half):
    said, heard = json.loads(half.python(TWO))
    half.python("import shutil; [shutil.rmtree(f'/runs/{n}') for n in (7, 8)]")
    for name in ("memory", "queue"):
        assert said.pop(name) == heard.pop(name) == "PermissionError"
    ports = [name for name, how in said.items() if how == "said"]
    assert ports and all(name.endswith(" 0") for name in ports), said  # (not the servers' ports)
    assert len(heard) >= 2 and set(heard.values()) == {"TimeoutError"}, heard


def test_what_a_run_leaves_behind_is_ended(half):
    """What a page that took its Firefox over might start, to be there as the next one runs: away
    from what began it, which may be gone, and hiding whose it is."""
    code = r"""
import asyncio, json, sys
from pathlib import Path
from dlui_browser import browser, protocol
LEAVES = '''
import ctypes, os, time
prctl = ctypes.CDLL(None).prctl
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        prctl(15, b"left")  # PR_SET_NAME
        prctl(4, 0)  # PR_SET_DUMPABLE
        while os.fork():  # (another each time, as this one goes)
            time.sleep(0.05)
            os._exit(0)
        time.sleep(1000)
    os._exit(0)
time.sleep(STAYS)
'''
def left():
    names = [path.read_text().strip() for path in Path("/proc").glob("[0-9]*/comm")]
    return names.count("left")
async def main():
    browser.adopt()
    found = []
    for stays in (1000, 0):
        order = protocol.Order("8", "https://media.test/", "/run/8.sock", {})
        run = browser.Browser(order, 8)
        for name in ("home", "extension"):
            (run.folder / name).mkdir(parents=True)
        hexed = LEAVES.replace("STAYS", str(stays)).encode().hex()
        await run._spawn(f"{sys.executable} -I -c exec(bytes.fromhex('{hexed}'))", run.firefox())
        await asyncio.sleep(1)
        before = left()
        await run.wipe()
        found.append([before, left(), run.folder.exists()])
    print(json.dumps(found))
asyncio.run(main())
"""
    for before, after, folder in json.loads(half.python(code)):
        assert before and not after and not folder


def test_nothing_is_left_of_a_run(half, hosts, watched):
    """Its processes, its folder, its display: once it has ended, there's only the other's."""
    look = """
import contextlib, json, os
from pathlib import Path
parents = {}
for process in Path("/proc").glob("[0-9]*"):
    with contextlib.suppress(OSError):  # (gone meanwhile)
        said = (process / "stat").read_text().rpartition(")")[2].split()
        parents[int(process.name)] = int(said[1])
driver = next(pid for pid, parent in parents.items() if parent == 1)
started = [pid for pid, parent in parents.items() if parent == driver]
own = (".X11-unix", "health.sock")
files = [str(p) for f in ("/runs", "/tmp") for p in Path(f).glob("*") if p.name not in own]
print(json.dumps([sorted(started), sorted(files), sorted(os.listdir("/tmp/.X11-unix"))]))
"""
    before = json.loads(half.python(look))
    assert before[1:] == [["/runs/1", "/tmp/.X1-lock"], ["X1"]]
    with half.run("https://media.test/stay", STAY, hosts.port) as run:
        run.next("wait")
        during = json.loads(half.python(look))
        assert len(during[0]) >= len(before[0]) + 3 and len(during[1]) == 4
        run.end()
        assert run.next("ended")["how"] == "stopped"
    # (What those start stays under them, whatever becomes of its parents: ``browser.adopt``)
    assert json.loads(half.python(look)) == before


def test_what_is_in_the_image(half):
    """The programs named here and no other, nothing setuid, and no way to install more."""
    look = """
import json, os, stat
programs, special = [], []
for folder, _, names in os.walk("/"):
    if folder.split("/")[1] in ("proc", "sys", "dev", "run"):
        continue
    for name in names:
        path = os.path.join(folder, name)
        there = os.lstat(path)
        if not stat.S_ISREG(there.st_mode):
            continue
        if there.st_mode & 0o6000:
            special.append(path)
        library = name.endswith((".so", ".py")) or ".so." in name
        if there.st_mode & 0o111 and not library and path != "/.dockerenv":  # (Docker's)
            programs.append(path)
print(json.dumps([sorted(programs), special]))
"""
    programs, special = json.loads(half.python(look))
    assert special == []
    firefox = {name for name in programs if name.startswith("/opt/firefox/")}
    assert {name for name in programs if name not in firefox} == {
        "/usr/bin/Xvfb",
        "/usr/bin/dash",
        "/usr/bin/pulseaudio",
        "/usr/bin/python3.12",
        "/usr/bin/speech-dispatcher",
        "/usr/bin/tini",
        "/usr/bin/xkbcomp",
        "/usr/lib/speech-dispatcher-modules/sd_dummy",
        "/usr/lib/speech-dispatcher-modules/sd_espeak-ng",
        "/usr/lib/speech-dispatcher-modules/sd_generic",
        "/usr/lib/speech-dispatcher-modules/sd_openjtalk",
    }


def test_a_browser_asks_for_its_page_alone(watched):
    """Left open for minutes, its relay was asked for the page's host and nothing else: Firefox
    has nothing to say to Mozilla, nor to anyone."""
    time.sleep(max(0, QUIET - (time.monotonic() - watched.since)))
    assert watched.relay.asked == {("media.test", 443)}
