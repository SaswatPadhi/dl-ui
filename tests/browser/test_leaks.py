"""What a run gives away, in the browser's image: what a page can read, against an untouched
Firefox; how it says hello; which hosts are asked for anything; and whether one browser gets to
another, or leaves anything behind."""

from __future__ import annotations

import hashlib
import json
import ssl
import time
from pathlib import Path

import curl_cffi
import pytest

from tests.browser.half import EXIT, SEALED, Relay, docker
from tests.browser.hello import Listener
from tests.browser.hosts import AUTHORITY, CERTIFICATE, HOSTS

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


def test_a_browser_gets_to_nothing_of_anothers(half, watched):
    """In a jail as its Firefox's: another's display, sound, driver and relay, and dl-ui's own
    socket, aren't there for it; another's folder can't be read; no address answers."""
    code = """
import asyncio, json, sys
from dlui_browser import browser, jail, protocol
order = protocol.Order("other", "https://media.test/", "/run/dl-ui-browser/other.sock", {})
other = browser.Browser(order, 8)
(other.folder / "home").mkdir(parents=True)
(other.folder / "extension").mkdir()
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
found["read"] = attempt(lambda: open("/runs/1/home/profile/user.js").read())
found["write"] = attempt(lambda: open("/runs/1/home/profile/new", "w"))
found["tcp"] = attempt(lambda: socket.create_connection(("127.0.0.1", 80), 5))
print(json.dumps(found))
'''.replace("RELAY", repr(sys.argv[1]))
async def main():
    pipe = asyncio.subprocess.PIPE
    argv = [sys.executable, "-I", "-c", probe]
    done = await jail.spawn(argv, other.firefox(), env={"PATH": "/usr/bin"}, stdout=pipe)
    print((await done.communicate())[0].decode())
asyncio.run(main())
"""
    relay = f"/run/dl-ui-browser/{watched.name}.sock"
    found = json.loads(docker("exec", half.container, "python3", "-c", code, relay))
    docker("exec", half.container, "python3", "-c", "import shutil; shutil.rmtree('/runs/8')")
    reached = {found.pop(name) for name in ("read", "write", "tcp")}
    assert reached == {"PermissionError"}
    assert len(found) == 6 and set(found.values()) == {"FileNotFoundError"}


def test_nothing_is_left_of_a_run(half, hosts, watched):
    """Its processes, its folder, its display: once it has ended, there's only the other's."""
    look = """
import json, os
from pathlib import Path
running = [Path(f"/proc/{p}/comm").read_text().strip() for p in os.listdir("/proc") if p.isdigit()]
files = [str(p) for f in ("/runs", "/tmp") for p in Path(f).glob("*") if p.name != ".X11-unix"]
print(json.dumps([sorted(running), sorted(files), sorted(os.listdir("/tmp/.X11-unix"))]))
"""
    before = json.loads(half.python(look))
    assert before[1:] == [["/runs/1", "/tmp/.X1-lock"], ["X1"]]
    with half.run("https://media.test/stay", STAY, hosts.port) as run:
        run.next("wait")
        during = json.loads(half.python(look))
        assert len(during[0]) >= len(before[0]) + 4 and len(during[1]) == 4
        run.end()
        assert run.next("ended")["how"] == "stopped"
    after = json.loads(half.python(look))
    assert after[1:] == before[1:]
    # (Firefox starts and ends helpers of its own meanwhile: the other's, no more than a few)
    assert abs(len(after[0]) - len(before[0])) <= 3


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
