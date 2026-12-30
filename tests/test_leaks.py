"""No leaks between proxy profiles.

Everything a job sends goes through its own profile and nowhere else: listing its files,
looking up their sizes, finding its title, fetching their pictures, downloading, retries,
and runs under a speed limit. Direct jobs go through no proxy. With socks5h, host names
are never resolved here. Neither the tools' config files nor the environment can route
around a profile, nor can FFmpeg, a profile's password only goes to its own proxy, and
what a site hands out through one profile (tokens, sessions) is never shown through another.

Each profile's jobs use a host name of their own (``a.test`` through A, ``b.test``
through B) that every test proxy can reach: a request that went the wrong way would
succeed, and show up in the other proxy's log.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import dlui.proxies
from dlui.jail import sandbox
from dlui.media import previews
from tests.conftest import wait_job, wait_listed
from tests.support.dummy import routes
from tests.support.servers import HttpProxy, LiveServer, Socks5Proxy

HOSTS = ("a.test", "b.test")
ALPHA, BRAVO, MOVED = (
    "socks5h://alpha.lan:1080",
    "socks5h://bravo.lan:1080",
    "socks5h://new.lan:1080",
)
HOOK = Path(__file__).parent / "support" / "nethook"
NO_EMBED = {
    "ytdlp": {"embed_metadata": False, "embed_thumbnail": False}
}  # our fake mp4 bytes can't be remuxed


def add_proxy(client: TestClient, name: str, url: str) -> str:
    res = client.post("/api/proxies", json={"name": name, "url": url})
    assert res.status_code == 201, res.text
    return res.json()["id"]


def queue(client: TestClient, url: str, tool: str, proxy: str, **extra: Any) -> dict:
    body = {"url": url, "tool": tool, "proxy": proxy, "options": NO_EMBED, **extra}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201, res.text
    return res.json()[0]


def dummy(client: TestClient, name: str, proxy: str, paused: bool = False, **options: str) -> dict:
    url = f"https://example.com/{name}"
    return queue(client, url, "dummy", proxy, paused=paused, options=options)


def log(client: TestClient, job: dict) -> str:
    return client.get(f"/api/jobs/{job['id']}/log").text


def eventually(check: Callable[[], Any], timeout: float = 30) -> Any:
    deadline = time.monotonic() + timeout
    while not (result := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return result


def through(proxy: Socks5Proxy) -> set[tuple[str, str]]:
    """What a proxy was asked to connect to: (address type, host)."""
    return {(kind, host) for kind, host, _ in proxy.connections}


@pytest.fixture
def proxies(file_server) -> Iterator[tuple[Socks5Proxy, Socks5Proxy]]:
    """Two proxies that both reach both hosts (on port 80: the file server)."""
    ports = {80: file_server.port}
    with Socks5Proxy(hosts=HOSTS, ports=ports) as a, Socks5Proxy(hosts=HOSTS, ports=ports) as b:
        yield a, b


@pytest.fixture
def netlog(tmp_path, monkeypatch) -> Callable[[], list[dict]]:
    """What the Python tools resolve and connect to, noted by a hook loaded into each."""
    path = tmp_path / "net.jsonl"
    path.touch()  # (the jail lets the tools write it)
    monkeypatch.setattr(sandbox, "EXTRA_READ", [*sandbox.EXTRA_READ, HOOK])
    monkeypatch.setattr(sandbox, "EXTRA_WRITE", [*sandbox.EXTRA_WRITE, path])
    monkeypatch.setenv("PYTHONPATH", str(HOOK))
    monkeypatch.setenv("DLUI_NETLOG", str(path))
    monkeypatch.setattr(dlui.proxies, "TOOL_ENV", dlui.proxies.TOOL_ENV | {"DLUI_NETLOG"})
    return lambda: (
        [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    )


# --- each step of a job, the way of its profile (the dummy tool notes them) ---------------


def test_each_step_goes_its_jobs_way(client, settings):
    ways = {add_proxy(client, "Alpha", ALPHA): ALPHA, add_proxy(client, "Bravo", BRAVO): BRAVO}
    ways["direct"] = "direct"
    jobs = {p: dummy(client, p, p, True, files="x,y", look_up="1") for p in ways}
    for job in jobs.values():
        assert wait_listed(client, job["id"])["listing"]["state"] == "ready"
        client.post(f"/api/jobs/{job['id']}/resume")
    caches = set()
    for proxy, job in jobs.items():
        assert wait_job(client, job["id"])["status"] == "completed"
        steps = routes(settings.jobs_dir / job["id"])
        assert [step for step, _, _ in steps] == ["list", "look up", "run"]
        assert {way for _, way, _ in steps} == {ways[proxy]}  # its own profile, each time
        caches |= {cache for _, _, cache in steps}
    assert len(caches) == 3  # a cache of the tools' own per profile, never shared


def test_retrying_through_another_profile_leaves_the_old_way(client, settings):
    alpha, bravo = add_proxy(client, "Alpha", ALPHA), add_proxy(client, "Bravo", BRAVO)
    job = dummy(client, "r", alpha, True, files="x,y", look_up="1", list_delay="1")
    eventually(lambda: routes(settings.jobs_dir / job["id"]))  # listed through Alpha, slowly
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert client.post(f"/api/jobs/{job['id']}/retry", json={"proxy": bravo}).status_code == 200
    assert wait_job(client, job["id"])["status"] == "completed"
    time.sleep(1.5)  # past the listing's end: left going, it would look up sizes via Alpha
    steps = [(step, way) for step, way, _ in routes(settings.jobs_dir / job["id"])]
    assert steps[0] == ("list", ALPHA)  # stopped by the retry
    assert sorted(steps[1:]) == [("list", BRAVO), ("look up", BRAVO), ("run", BRAVO)]

    # Nor does a listing for the old tool land after the job changed tools.
    job = dummy(client, "t", alpha, True, files="x,y", list_delay="1")
    eventually(lambda: routes(settings.jobs_dir / job["id"]))
    client.post(f"/api/jobs/{job['id']}/cancel")
    client.post("/api/queue/pause")
    assert client.post(f"/api/jobs/{job['id']}/retry", json={"tool": "curl"}).status_code == 200
    time.sleep(1.5)
    assert client.get(f"/api/jobs/{job['id']}").json()["listing"] is None
    assert client.get(f"/api/jobs/{job['id']}/items").json() == []


def test_a_profile_that_moves_takes_its_jobs_along(client, settings):
    alpha = add_proxy(client, "Alpha", ALPHA)
    running = dummy(client, "m1", alpha, steps="40", delay="0.05")
    wait_job(client, running["id"], until=("running",))
    paused = dummy(client, "m2", alpha, True, files="x", list_delay="1")
    eventually(lambda: routes(settings.jobs_dir / paused["id"]))  # its listing is under way
    eventually(lambda: routes(settings.jobs_dir / running["id"]))  # (running: its tool started)
    old_cache = Path(routes(settings.jobs_dir / running["id"])[0][2])
    res = client.put(f"/api/proxies/{alpha}", json={"name": "Alpha", "url": MOVED})
    assert res.status_code == 200
    assert wait_job(client, running["id"])["status"] == "completed"
    steps = routes(settings.jobs_dir / running["id"])
    assert [way for _, way, _ in steps] == [ALPHA, MOVED]  # started over the new way at once
    wait_listed(client, paused["id"])
    assert [way for _, way, _ in routes(settings.jobs_dir / paused["id"])] == [ALPHA, MOVED]
    # What the tools kept for the old address is gone; the new one has a cache of its own.
    assert not old_cache.exists() and Path(steps[-1][2]) != old_cache


def test_a_missing_profile_never_means_direct(client, settings, monkeypatch):
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # (pictures as asked for: any fetch shows below)
    alpha = add_proxy(client, "Alpha", ALPHA)
    client.put("/api/settings", json={"default_proxy": alpha})
    res = client.delete(f"/api/proxies/{alpha}")
    assert res.status_code == 409 and "default" in res.text  # new jobs would go Direct

    # Finished jobs whose profile was then deleted: a listed one's pictures aren't fetched,
    # nor is it run, and another isn't listed, some other way (one listed before dl-ui listed
    # them first: as an older one is).
    listed = dummy(client, "g", alpha, True, files="x", thumb="http://pics.lan/x.png")
    assert wait_listed(client, listed["id"])["listing"]["state"] == "ready"
    client.post(f"/api/jobs/{listed['id']}/cancel")
    plain = dummy(client, "h", alpha, files="x")
    assert wait_job(client, plain["id"])["status"] == "completed"
    store = client.app.state.services.store
    client.portal.call(store.set_listing, plain["id"], None)
    client.portal.call(store.save_items, plain["id"], [])
    client.put("/api/settings", json={"default_proxy": "direct"})
    assert client.delete(f"/api/proxies/{alpha}").status_code == 204
    res = client.get(f"/api/jobs/{listed['id']}/items/0/thumb")
    assert res.status_code >= 400 and "no longer exists" in res.text
    assert not (settings.previews_dir / listed["id"]).exists()
    client.post(f"/api/jobs/{listed['id']}/retry")
    failed = wait_job(client, listed["id"])
    assert failed["status"] == "failed" and "no longer exists" in failed["error"]
    client.post(f"/api/jobs/{plain['id']}/list")

    def listing() -> dict | None:
        found = client.get(f"/api/jobs/{plain['id']}").json()["listing"]
        return found if found and found["state"] != "listing" else None

    assert "no longer exists" in eventually(listing)["error"]
    for job, steps in ((listed, ["list"]), (plain, ["list", "run"])):  # nothing more, any way
        assert [step for step, _, _ in routes(settings.jobs_dir / job["id"])] == steps

    # A default profile gone behind dl-ui's back (an old database): new jobs are turned
    # down rather than sent Direct.
    bravo = add_proxy(client, "Bravo", BRAVO)
    client.put("/api/settings", json={"default_proxy": bravo})
    client.portal.call(client.app.state.services.store.delete_proxy, bravo)
    res = client.post("/api/jobs", json={"url": "https://example.com/d", "tool": "dummy"})
    assert res.status_code == 409 and "default" in res.text


def test_profile_ids_never_stand_for_something_else(client):
    # "Round robin" would be the round-robin choice, which can go Direct. (A name that long, of
    # a profile from before names were 8 characters at most.)
    store = client.app.state.services.store

    def older(name: str, url: str) -> str:
        return client.portal.call(
            store.add_proxy, dlui.proxies.ProxyProfile("", name, url, "teal")
        ).id

    assert older("Round robin", ALPHA) == "round-robin-2"
    assert older("Round robin proxied", BRAVO) == "round-robin-proxied-2"
    assert client.post("/api/proxies", json={"name": "direct", "url": ALPHA}).status_code == 409
    client.post("/api/queue/pause")
    jobs = client.post(
        "/api/jobs",
        json={
            "urls": ["https://a.lan/1", "https://a.lan/2"],
            "tool": "dummy",
            "proxy": "round-robin-2",
        },
    ).json()
    assert {job["proxy"] for job in jobs} == {"round-robin-2"}


# --- the real tools, through real proxies ---------------------------------------------------


def site(file_server: Any, host: str) -> str:
    """The file server: reached directly, or as ``host`` through a proxy."""
    return f"http://{host}:{file_server.port}" if host == "127.0.0.1" else f"http://{host}"


@pytest.mark.integration
def test_pictures_waiting_their_turn_move_with_their_profile(client, file_server, proxies):
    """Fetched ahead of time, pictures wait their turn. When their profile moves, none of
    them goes the old way any more (but those already on it): they come the new way."""
    a, b = proxies
    alpha = add_proxy(client, "Alpha", a.url())
    client.post("/api/queue/pause")
    names = ",".join(f"f{n}" for n in range(12))
    slow = f"{site(file_server, 'a.test')}/pics/red/{{name}}.png?delay=0.5"
    job = dummy(client, "pics", alpha, True, files=names, thumb=slow)
    wait_listed(client, job["id"], looked_up=False)
    time.sleep(0.2)  # four on the way, the others waiting
    before = len(a.connections)
    res = client.put(f"/api/proxies/{alpha}", json={"name": "Alpha", "url": b.url()})
    assert res.status_code == 200
    at_once = previews.chosen.pictures_at_once
    eventually(lambda: len(b.connections) >= 12 - at_once)  # the rest, the new way
    time.sleep(1)
    assert len(a.connections) - before <= at_once  # (any just setting out)
    assert through(b) == {("domain", "a.test")}


@pytest.mark.integration
def test_every_request_goes_through_its_own_profile(client, settings, file_server, proxies, netlog):
    a, b = proxies
    alpha, bravo = add_proxy(client, "Alpha", a.url()), add_proxy(client, "Bravo", b.url())
    config = settings.config_dir / "gallery-dl" / "config.json"  # galleries of any site
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    client.put("/api/settings", json={"previews": {"full_images": True}})
    # Listed, with sizes, pictures and their videos' clips (each picture the file itself, its
    # download), then downloaded:
    listed = [
        queue(
            client,
            f"{site(file_server, 'a.test')}/gallery.html?video=1",
            "gallerydl",
            alpha,
            paused=True,
        ),
        queue(
            client, f"{site(file_server, 'b.test')}/feed.xml?video=1", "ytdlp", bravo, paused=True
        ),
        queue(
            client,
            f"{site(file_server, '127.0.0.1')}/pics/red/d.png",
            "gallerydl",
            "direct",
            paused=True,
        ),
    ]
    pictures = clips = 0
    for job in listed:
        assert wait_listed(client, job["id"])["listing"]["state"] == "ready", log(client, job)
        for item in client.get(f"/api/jobs/{job['id']}/items").json():
            if item["thumb"]:
                res = client.get(f"/api/jobs/{job['id']}/items/{item['idx']}/thumb")
                assert res.status_code == 200, log(client, job)
                pictures += 1
            if item["preview"]:  # (FFmpeg reads the video from dl-ui's relay)
                res = client.get(f"/api/jobs/{job['id']}/items/{item['idx']}/preview/1")
                assert res.status_code == 200, log(client, job)
                clips += 1
    assert pictures == 6  # the 2 image files, plus grabbed frames of the 4 videos
    assert clips == 4  # the gallery's video, and the feed's three
    client.post("/api/queue/pause")
    # Waiting in line, so they look up their titles first:
    waiting = [
        queue(client, f"{site(file_server, 'a.test')}/files/clip.mp4?size=3000", "ytdlp", alpha),
        queue(client, f"{site(file_server, 'b.test')}/files/pic.jpg?size=3000", "gallerydl", bravo),
        queue(client, f"{site(file_server, 'b.test')}/files/b.bin?size=3000", "curl", bravo),
        queue(client, f"{site(file_server, '127.0.0.1')}/files/d.bin?size=3000", "curl", "direct"),
    ]
    for job in listed:
        client.post(f"/api/jobs/{job['id']}/resume")
    for job in waiting[:2]:  # curl's titles come from their links
        eventually(lambda job=job: client.get(f"/api/jobs/{job['id']}").json()["title"])
    client.post("/api/queue/resume")
    for job in listed + waiting:
        assert wait_job(client, job["id"], timeout=90)["status"] == "completed", log(client, job)

    # Each proxy carried its own profile's jobs, by name (resolved there), and nothing else.
    assert through(a) == {("domain", "a.test")}
    assert through(b) == {("domain", "b.test")}
    # The tools never resolved those names here, and spoke only to the proxies, or for
    # Direct jobs to the server itself.
    events = netlog()
    assert events and not {e["host"] for e in events if e["event"] == "resolve"} & set(HOSTS)
    reached = {(e["host"], e["port"]) for e in events if e["event"] == "connect"}
    assert reached <= {("127.0.0.1", port) for port in (a.port, b.port, file_server.port)}
    # Each profile has the tools' cache of its own.
    caches = settings.config_dir / "cache" / "profiles"
    assert {p.name.rsplit("-", 1)[0] for p in caches.iterdir()} == {"alpha", "bravo", "direct"}
    assert f"cache.file={caches / 'direct' / 'gallery-dl.sqlite3'}" in log(client, listed[2])


@pytest.mark.integration
def test_speed_limited_runs_keep_their_profiles(client, file_server, proxies, netlog):
    """Under a speed limit, which the tools keep, downloads go through their own profiles
    as ever."""
    a, b = proxies
    alpha, bravo = add_proxy(client, "Alpha", a.url()), add_proxy(client, "Bravo", b.url())
    client.put("/api/settings", json={"speed_limit": "50M", "max_active": 4})
    own = {"ytdlp": {**NO_EMBED["ytdlp"], "rate_limit": "20M"}}
    jobs = [
        queue(
            client,
            f"{site(file_server, 'a.test')}/files/a.mp4?size=300000",
            "ytdlp",
            alpha,
            options=own,
        ),
        queue(client, f"{site(file_server, 'b.test')}/files/b.jpg?size=300000", "gallerydl", bravo),
        queue(client, f"{site(file_server, 'b.test')}/files/b.bin?size=300000", "curl", bravo),
        queue(
            client, f"{site(file_server, '127.0.0.1')}/files/d.bin?size=300000", "curl", "direct"
        ),
    ]
    for job in jobs:
        assert wait_job(client, job["id"], timeout=90)["status"] == "completed", log(client, job)
        assert "--limit-rate" in log(client, job)
    assert through(a) == {("domain", "a.test")}
    assert through(b) == {("domain", "b.test")}
    events = netlog()
    assert events and not {e["host"] for e in events if e["event"] == "resolve"} & set(HOSTS)
    reached = {(e["host"], e["port"]) for e in events if e["event"] == "connect"}
    assert reached <= {("127.0.0.1", port) for port in (a.port, b.port, file_server.port)}


@pytest.mark.integration
def test_tool_config_files_cant_route_around_profiles(client, settings, file_server, proxies):
    """Each tool's own config file sends everything through B, or past any proxy."""
    a, b = proxies
    alpha = add_proxy(client, "Alpha", a.url())
    files = {
        "curl/curlrc": f'proxy = "{b.url()}"\npreproxy = "{b.url()}"\nnoproxy = "*"\n',
        "yt-dlp/config": f"--proxy {b.url()}\n--geo-verification-proxy {b.url()}\n",
        "gallery-dl/config.json": json.dumps(
            {
                "proxy": b.url(),
                "extractor": {"proxy": b.url(), "directlink": {"proxy": b.url()}},
                "downloader": {"proxy": b.url(), "http": {"proxy": b.url()}},
            }
        ),
    }
    for name, text in files.items():
        (settings.config_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (settings.config_dir / name).write_text(text)
    jobs = []
    for tool, ext in (("curl", "bin"), ("ytdlp", "mp4"), ("gallerydl", "jpg")):
        for host, proxy in (("a.test", alpha), ("127.0.0.1", "direct")):
            url = f"{site(file_server, host)}/files/{tool}-{proxy}.{ext}?size=3000"
            jobs.append(queue(client, url, tool, proxy))
    for job in jobs:
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(client, job)
    assert through(a) == {("domain", "a.test")}
    assert b.connections == []


@pytest.mark.integration
def test_the_environment_cant_route_around_profiles(client, file_server, proxies, monkeypatch):
    """dl-ui's environment names B as the proxy for everything, and no proxy for any host."""
    a, b = proxies
    alpha = add_proxy(client, "Alpha", a.url())
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, b.url())
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "*")
    jobs = []
    for tool, ext in (("curl", "bin"), ("ytdlp", "mp4"), ("gallerydl", "jpg")):
        for host, proxy in (("a.test", alpha), ("127.0.0.1", "direct")):
            url = f"{site(file_server, host)}/files/env-{tool}-{proxy}.{ext}?size=3000"
            jobs.append(queue(client, url, tool, proxy))
    for job in jobs:
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(client, job)
    assert through(a) == {("domain", "a.test")}
    assert b.connections == []


@pytest.mark.integration
def test_a_profiles_password_only_goes_to_its_own_proxy(client, settings, file_server):
    with (
        Socks5Proxy("alice", "a-secret", hosts=HOSTS, ports={80: file_server.port}) as a,
        Socks5Proxy("bob", "b-secret", hosts=HOSTS, ports={80: file_server.port}) as b,
    ):
        alpha, bravo = add_proxy(client, "Alpha", a.url()), add_proxy(client, "Bravo", b.url())
        jobs = []
        for tool, ext in (("curl", "bin"), ("ytdlp", "mp4"), ("gallerydl", "jpg")):
            for host, proxy in (("a.test", alpha), ("b.test", bravo)):
                url = f"{site(file_server, host)}/files/auth-{tool}-{proxy}.{ext}?size=3000"
                jobs.append(queue(client, url, tool, proxy))
        for job in jobs:
            assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(
                client, job
            )
        # So do the proxy tests, each through the profile tested.
        settings.proxy_test_url = f"{site(file_server, 'a.test')}/ip"
        for proxy in (alpha, bravo):
            assert client.post("/api/proxies/test", json={"id": proxy}).json()["ok"]
        assert set(a.logins) == {"alice"} and set(b.logins) == {"bob"}
        assert through(a) == {("domain", "a.test")}
        assert through(b) == {("domain", "b.test"), ("domain", "a.test")}  # the test's /ip


@pytest.mark.integration
def test_cookies_a_site_sets_never_reach_it_through_another_profile(
    client, settings, file_server, proxies
):
    """The tools add the cookies a site sets to the cookies file they're given: each profile
    has its own copy, and the file itself stays as it is."""
    a, b = proxies
    alpha, bravo = add_proxy(client, "Alpha", a.url()), add_proxy(client, "Bravo", b.url())
    jar = settings.cookies_dir / "site.txt"
    jar.write_text("# Netscape HTTP Cookie File\n")
    original = jar.read_bytes()
    for tool, ext in (("ytdlp", "mp4"), ("gallerydl", "jpg")):
        first = f"{site(file_server, 'a.test')}/files/one-{tool}.{ext}?size=2000&cookie=visitor=A1"
        job = queue(client, first, tool, alpha, cookies="site.txt")
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(client, job)
        sent = len(file_server.requests)
        second = f"{site(file_server, 'a.test')}/files/two-{tool}.{ext}?size=2000"
        job = queue(client, second, tool, bravo, cookies="site.txt")
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(client, job)
        cookies = [headers.get("Cookie") or "" for _, _, headers in file_server.requests[sent:]]
        assert cookies and not any("visitor" in c for c in cookies), (tool, cookies)
    assert jar.read_bytes() == original
    copies = list((settings.config_dir / "cache" / "profiles").glob("alpha-*/cookies/site.txt"))
    assert len(copies) == 1 and "visitor" in copies[0].read_text()  # kept for Alpha
    # A new version of the file: every profile starts over from it.
    jar.write_text("# Netscape HTTP Cookie File\na.test\tFALSE\t/\tFALSE\t2000000000\tfresh\tyes\n")
    sent = len(file_server.requests)
    third = f"{site(file_server, 'a.test')}/files/three.mp4?size=2000"
    job = queue(client, third, "ytdlp", alpha, cookies="site.txt")
    assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(client, job)
    cookies = [headers.get("Cookie") or "" for _, _, headers in file_server.requests[sent:]]
    assert any("fresh=yes" in c for c in cookies) and not any("visitor" in c for c in cookies)


@pytest.fixture
def live(tmp_path) -> Iterator[LiveServer]:
    """A live stream, of two one-second parts."""
    folder = tmp_path / "live"
    folder.mkdir()
    picture = ["-f", "lavfi", "-i", "testsrc=duration=2:size=64x48:rate=5", "-c:v", "mpeg2video"]
    hls = ["-f", "hls", "-hls_time", "1", "-hls_list_size", "0", str(folder / "live.m3u8")]
    subprocess.run(["ffmpeg", "-loglevel", "error", *picture, *hls], check=True)
    with LiveServer(folder) as server:
        yield server


@pytest.mark.integration
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs FFmpeg")
@pytest.mark.parametrize(
    ("way", "limited"), [("socks5h", False), ("http", False), ("http", True), ("direct", True)]
)
def test_ffmpeg_never_goes_around_a_profile(client, live, way, limited):
    """yt-dlp hands live streams to FFmpeg, which only goes through http:// proxies (and
    connects directly otherwise): through any other profile, it stops. A speed limit
    changes nothing."""
    ports = {80: live.port}
    with (
        Socks5Proxy(hosts=HOSTS, ports=ports) as socks,
        HttpProxy(hosts=HOSTS, ports=ports) as http,
    ):
        if limited:
            client.put("/api/settings", json={"speed_limit": "50M"})
        url = {"socks5h": socks.url(), "http": http.url()}.get(way)
        proxy = add_proxy(client, way, url) if url else "direct"
        host = "a.test" if url else f"127.0.0.1:{live.port}"
        job = queue(client, f"http://{host}/live.m3u8", "ytdlp", proxy)
        done, text = wait_job(client, job["id"], timeout=60), log(client, job)
        parts = [path for path in live.requests if path.endswith(".ts")]
        if way == "socks5h":
            assert done["status"] == "failed"
            assert "dl-ui: FFmpeg would fetch http://a.test bypassing the proxy profile" in text
            assert parts == []
        else:
            assert done["status"] == "completed", text
            assert parts  # FFmpeg's
        if way == "http":
            assert ("get", "a.test", 80) in http.connections  # FFmpeg's, through it
        if way != "socks5h":
            assert socks.connections == []
