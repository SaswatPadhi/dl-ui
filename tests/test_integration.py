"""The real yt-dlp, gallery-dl and curl, against local servers.

``media.test`` only resolves inside the test SOCKS5 proxy, so a download from
it succeeds only if the tool really went through the proxy with remote DNS.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import gzip
import io
import json
import os
import random
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote

import httpx2
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from dlui import look, proxies, safefs
from dlui.app import create_app
from dlui.disk import peeks
from dlui.downloaders import RunContext
from dlui.downloaders.gallerydl import GalleryDl
from dlui.downloaders.ytdlp import YtDlp
from dlui.errors import UserError
from dlui.jail import runner, sandbox
from dlui.media import previews
from dlui.queue import manager, partials, progress, runs, writing
from dlui.queue.dupes import folder as dupes_folder
from tests.conftest import (
    refresh_listing,
    wait_job,
    wait_listed,
    wait_retry,
    wait_tasks,
    wait_until,
)
from tests.support.servers import (
    FAKE_HOST,
    GEO,
    PROXY_ENV,
    Socks5Proxy,
    make_payload,
    picture,
    video,
)

pytestmark = pytest.mark.integration

NO_EMBED = {
    "ytdlp": {"embed_metadata": False, "embed_thumbnail": False}
}  # our fake mp4 bytes can't be remuxed


def add_proxy(client: TestClient, proxy: Socks5Proxy, name: str = "Test") -> str:
    res = client.post("/api/proxies", json={"name": name, "url": proxy.url("socks5h")})
    assert res.status_code == 201, res.text
    return res.json()["id"]


def queue(client: TestClient, url: str, tool: str, proxy: str = "direct", **extra) -> dict:
    body = {"url": url, "tool": tool, "proxy": proxy, "options": NO_EMBED, **extra}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201, res.text
    return res.json()[0]


@pytest.mark.parametrize(
    ("tool", "path", "expected"),
    [
        ("ytdlp", "/files/clip.mp4?size=200000", "Unknown/clip [clip].mp4"),
        ("gallerydl", "/files/pic.jpg?size=30000", "pic.jpg"),
        ("curl", "/files/data.bin?size=100000", "data.bin"),
    ],
)
def test_each_tool_through_socks5h(
    client, settings, file_server, socks_proxy, tool, path, expected
):
    proxy_id = add_proxy(client, socks_proxy)
    job = queue(client, file_server.url(path, host=FAKE_HOST), tool, proxy=proxy_id)
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert done["file_count"] == 1
    saved = settings.download_dir / done["files"][0]
    assert saved.name.endswith(expected.rsplit("/", 1)[-1])
    name = path.split("/")[-1].split("?")[0]
    assert saved.read_bytes() == make_payload(name, len(saved.read_bytes()))
    # the proxy saw the hostname: DNS was resolved remotely, nothing leaked
    assert ("domain", FAKE_HOST, file_server.port) in socks_proxy.connections


def test_socks_with_credentials(settings, registry, file_server):
    with Socks5Proxy("alice", "s3cret") as proxy, TestClient(create_app(settings, registry)) as c:
        res = c.post("/api/proxies", json={"name": "Auth", "url": proxy.url("socks5h")})
        proxy_id = res.json()["id"]
        for tool in ("curl", "ytdlp", "gallerydl"):
            ext = {"curl": "bin", "ytdlp": "mp4", "gallerydl": "jpg"}[tool]
            url = file_server.url(f"/files/auth-{tool}.{ext}?size=5000", host=FAKE_HOST)
            done = wait_job(c, queue(c, url, tool, proxy=proxy_id)["id"], timeout=60)
            assert done["status"] == "completed", c.get(f"/api/jobs/{done['id']}/log").text
            log = c.get(f"/api/jobs/{done['id']}/log").text
            assert "s3cret" not in log  # credentials are redacted


@pytest.mark.parametrize("tool", ["curl", "ytdlp", "gallerydl"])
def test_a_links_credentials_go_to_its_server_alone(
    client, file_server, socks_proxy, monkeypatch, tool
):
    """A link's ``user:password@``: its server gets them, whichever tool has the link (Auto's
    pick for a file's, curl, or another picked by hand); no other one it sends the file on to,
    by any header (a Referer, say), nor its own server in a Referer; no command line has them,
    nor the saved file's name (gallery-dl's, of a direct link)."""
    seen, ran, spawn = [], [], sandbox.spawn

    async def spawned(argv, *args, kept=seen, **kwargs):
        kept.append(" ".join(map(str, argv)))
        return await spawn(argv, *args, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spawned)
    monkeypatch.setattr(runner, "spawn", functools.partial(spawned, kept=ran))  # (downloads')
    proxy_id = add_proxy(client, socks_proxy)
    ext = {"curl": "bin", "ytdlp": "mp4", "gallerydl": "jpg"}[tool]
    file = f"/files/auth-{tool}.{ext}"
    there = file_server.url(f"{file}?size=5000")  # (127.0.0.1: another server than the link's)
    url = file_server.url(f"{file}?redirect={quote(there, safe='')}", host=FAKE_HOST)
    job = queue(client, url.replace("://", "://me:s3cret@"), tool, proxy=proxy_id)
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert ran and not [argv for argv in seen + ran if "s3cret" in argv]
    assert "s3cret" not in done["files"][0] + (done["title"] or ""), done["files"]
    token = "Basic " + base64.b64encode(b"me:s3cret").decode()
    asked = [(at, h) for _, at, h in file_server.requests if at.startswith(file)]
    first = [h for at, h in asked if "redirect=" in at]
    sent_on = [h for at, h in asked if "redirect=" not in at]
    assert first and sent_on, asked
    assert {h.get("Authorization") for h in first} == {token}
    for h in first + sent_on:
        assert not [v for v in h.values() if "s3cret" in v], h
    assert not [v for h in sent_on for v in h.values() if token.split()[1] in v], sent_on


def test_ytdlps_video_of_a_link_with_a_password_doesnt_say_it(
    client, settings, file_server, monkeypatch
):
    """A link's ``user:password@``, to a video on its server itself: yt-dlp keeps them in the
    video's link, but dl-ui's fetch of its clip has them apart (in a file: not on curl's command
    line), and its file says where it's from without them."""
    seen, spawn = [], sandbox.spawn

    async def spawned(argv, *args, **kwargs):
        seen.append(" ".join(map(str, argv)))
        return await spawn(argv, *args, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spawned)
    url = file_server.url("/videos/auth.mp4?seconds=2").replace("://", "://me:s3cret@")
    body = {"url": url, "tool": "ytdlp", "paused": True}
    body["options"] = {"ytdlp": {"embed_thumbnail": False}}  # (its metadata: embedded)
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    log = f"/api/jobs/{job['id']}/log"
    res = client.get(f"/api/jobs/{job['id']}/items/0/preview/0")
    assert res.status_code == 200, client.get(log).text
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(log).text
    saved = (settings.download_dir / done["files"][0]).read_bytes()
    assert b"/videos/auth.mp4" in saved and b"s3cret" not in saved  # (its comment)
    assert seen and not [argv for argv in seen if "s3cret" in argv]
    token = "Basic " + base64.b64encode(b"me:s3cret").decode()
    asked = [h for _, at, h in file_server.requests if at.startswith("/videos/auth.mp4")]
    assert asked and {h.get("Authorization") for h in asked} == {token}


def test_ytdlps_videos_of_a_page_with_a_password_dont_say_it(
    client, settings, file_server, monkeypatch
):
    """A link's ``user:password@``, to a page of two videos on its server, then of two on
    another: yt-dlp downloads them by its listing, where it's that server's alone. No request
    says it but in its Authorization to that server (not as a video's Referer: the page's link),
    nor do the files (what they say they're from), nor a command line."""
    seen, spawn = [], sandbox.spawn

    async def spawned(argv, *args, **kwargs):
        seen.append(" ".join(map(str, argv)))
        return await spawn(argv, *args, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spawned)
    monkeypatch.setattr(runner, "spawn", spawned)  # (downloads')
    token, port = "Basic " + base64.b64encode(b"me:s3cret").decode(), file_server.port
    for host, videos in (("127.0.0.1", ""), ("localhost", f"&at=http://127.0.0.1:{port}")):
        file_server.requests.clear()
        page = f"http://me:s3cret@{host}:{port}/gallery.html?video=2{videos}"
        body = {"url": page, "tool": "ytdlp", "options": {"ytdlp": {"embed_thumbnail": False}}}
        job = client.post("/api/jobs", json=body).json()[0]
        done = wait_job(client, job["id"], timeout=90)
        assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
        asked = [{k.lower(): v for k, v in h.items()} for *_, h in file_server.requests]
        its = [h for h in asked if h["host"] == f"{host}:{port}"]
        elsewhere = [h for h in asked if h["host"] != f"{host}:{port}"]
        assert its and {h.get("authorization") for h in its} == {token}
        assert bool(elsewhere) == bool(videos)
        assert not [h for h in elsewhere if "authorization" in h]
        assert not [h for h in asked if "s3cret" in json.dumps(h)]
        assert len(done["files"]) == 2
        for name in done["files"]:
            saved = (settings.download_dir / name).read_bytes()
            assert b"/gallery.html" in saved and b"s3cret" not in saved  # (its comment)
    assert seen and not [argv for argv in seen if "s3cret" in argv]


@pytest.mark.parametrize("players", [1, 2])
def test_a_player_in_a_page_with_a_password_isnt_told_it(client, file_server, players):
    """A link's ``user:password@``, to a page whose videos play in another site's player (one of
    them, which yt-dlp asks for as it lists the page; or two, asked for as they're downloaded):
    that site's told which page it's in, as browsers do (some play nowhere else), without the
    password, as they're listed, shown and downloaded."""
    port = file_server.port
    page = f"127.0.0.1:{port}/player.html?players={players}&at=http://localhost:{port}"
    body = {"url": f"http://me:s3cret@{page}", "tool": "ytdlp", "paused": True}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    log = f"/api/jobs/{job['id']}/log"
    assert job["listing"]["state"] == "ready", client.get(log).text
    res = client.get(f"/api/jobs/{job['id']}/items/0/preview/0")
    assert res.status_code == 200, client.get(log).text
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=90)
    assert done["status"] == "completed", client.get(log).text
    assert len(done["files"]) == players
    asked = [
        (at, {k.lower(): v for k, v in h.items()})
        for _, at, h in file_server.requests
        if h.get("Host") == f"localhost:{port}"
    ]
    told = [json.loads(h["body"])["getPlayerOptionsRequest"] for _, h in asked if "body" in h]
    assert {it["UrlReferrer"] for it in told} == {f"http://{page}"}
    assert len({it["ResourceId"] for it in told}) == players
    assert "s3cret" not in unquote(json.dumps(asked))
    assert not [h for _, h in asked if "authorization" in h]


def test_direct_ignores_proxy_environment(client, settings, file_server, monkeypatch):
    # A bogus proxy in the environment must not affect Direct downloads.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(var, "socks5h://127.0.0.1:9")
    for tool, name in (("curl", "env.bin"), ("ytdlp", "env.mp4"), ("gallerydl", "env.jpg")):
        job = queue(client, file_server.url(f"/files/{name}?size=4000"), tool)
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text


def test_proxy_test_endpoint(client, file_server, socks_proxy, settings, monkeypatch):
    settings.proxy_test_url = file_server.url("/ip", host=FAKE_HOST)
    proxy_id = add_proxy(client, socks_proxy)
    ok = client.post("/api/proxies/test", json={"id": proxy_id}).json()
    assert (ok["ok"], ok["http_code"], ok["ip"]) == (True, 200, GEO["ip"]), ok
    assert (ok["place"], ok["country_code"]) == ("Frankfurt am Main, Germany", "DE")
    # media.test only exists behind the proxy, so a direct test must fail
    direct = client.post("/api/proxies/test", json={"id": "direct"}).json()
    assert direct["ok"] is False
    unsaved = client.post("/api/proxies/test", json={"url": socks_proxy.url("socks5h")}).json()
    assert unsaved["ok"] is True
    # Any test URL: the exit IP is then looked up separately, through the same proxy.
    settings.proxy_test_url = file_server.url("/page", host=FAKE_HOST)
    monkeypatch.setattr(proxies, "GEO_URL", file_server.url("/ip", host=FAKE_HOST))
    page = client.post("/api/proxies/test", json={"id": proxy_id}).json()
    assert (page["ok"], page["ip"], page["org"]) == (True, GEO["ip"], "Example Hosting")
    # So is the location, when the test URL replies with the IP alone.
    settings.proxy_test_url = file_server.url("/ip.txt", host=FAKE_HOST)
    bare = client.post("/api/proxies/test", json={"id": proxy_id}).json()
    assert (bare["ip"], bare["place"]) == (GEO["ip"], "Frankfurt am Main, Germany")


def flag(log: str, name: str) -> str | None:
    """The value after ``name`` on the command line of a job's first run, in its log."""
    runs = log.split("=== Attempt")[1:2]
    words = runs[0].split("\n$ ", 1)[1].split("\n", 1)[0].split() if runs else []
    return words[words.index(name) + 1] if name in words else None


def timed(client: TestClient, url: str, tool: str, proxy: str, **extra) -> tuple[float, str]:
    """How long a download took, and its log."""
    started = time.monotonic()
    job = queue(client, url, tool, proxy=proxy, **extra)
    done = wait_job(client, job["id"], timeout=60)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert done["status"] == "completed", log
    return time.monotonic() - started, log


def test_speed_limits(client, file_server, socks_proxy):
    """Each download keeps to the speed limit by its tool's own option, through its profile. A
    running one takes a new limit as it starts over, if it can resume; else it keeps its speed."""
    proxy_id = add_proxy(client, socks_proxy)

    def url(name: str, size: int, more: str = "") -> str:
        return file_server.url(f"/files/{name}.bin?size={size}{more}", host=FAKE_HOST)

    def limit(rate: str) -> dict:
        return client.put("/api/settings", json={"speed_limit": rate}).json()

    assert client.put("/api/settings", json={"speed_limit": "fast"}).status_code == 422
    assert limit("150K")["speed_limit"] == 153600
    limited, log = timed(client, url("overall", 600_000), "curl", proxy_id)
    # 600 KB at 150 KB/s: 4 s, less the first part, which curl lets through at once
    assert limited > 2 and flag(log, "--limit-rate") == "153600"
    assert "· At most 150KB/s" in log
    assert ("domain", FAKE_HOST, file_server.port) in socks_proxy.connections  # remote DNS still

    # A running download takes a new limit at once, resuming: 1 MB at 100 KB/s, then 10 MB/s.
    limit("100K")
    job = queue(client, url("faster", 1_000_000), "curl", proxy_id)
    wait_job(client, job["id"], until=("running",))
    receiving(client, job["id"])  # its server is found to send parts of files
    assert limit("10M")["restarting"] == 1  # (the page says so)
    assert wait_job(client, job["id"])["status"] == "completed"
    log = client.get(f"/api/jobs/{job['id']}/log").text
    commands = [line for line in log.splitlines() if line.startswith("$ ")]
    assert len(commands) == 2 and " -C - " in commands[1]  # resumed
    # One that can't resume keeps its speed, rather than start over
    limit("100K")
    job = queue(client, url("whole", 400_000, "&noranges=1"), "curl", proxy_id)
    wait_job(client, job["id"], until=("running",))
    receiving(client, job["id"])
    assert limit("1M")["restarting"] == 0
    assert wait_job(client, job["id"])["status"] == "completed"
    assert client.get(f"/api/jobs/{job['id']}/log").text.count("$ ") == 1


def receiving(client, job_id: str) -> None:
    """Wait until a running download's file is coming (its server has said whether it sends
    parts of files)."""
    for _ in range(100):
        if client.get(f"/api/jobs/{job_id}").json()["stats"].get("bytes_done"):
            return
        time.sleep(0.1)
    raise AssertionError("no bytes came")


def test_each_tool_keeps_the_speed_limit(client, file_server):
    """Given in bytes per second: curl can't read "1.5M"."""
    client.put("/api/settings", json={"speed_limit": "1.5M"})
    for tool, ext in (("curl", "bin"), ("ytdlp", "mp4"), ("gallerydl", "jpg")):
        options = NO_EMBED if tool == "ytdlp" else {}
        url = file_server.url(f"/files/limited-{tool}.{ext}?size=20000")
        _, log = timed(client, url, tool, "direct", options=options)
        assert flag(log, "--limit-rate") == str(3 << 19), log


def test_curl_failure_reports_http_error(client, file_server):
    job = queue(client, file_server.url("/missing/file.zip"), "curl")
    done = wait_job(client, job["id"])
    assert done["status"] == "failed"
    assert "404" in done["error"]


@pytest.mark.parametrize("tool", ["curl", "ytdlp", "gallerydl"])
def test_a_removed_downloads_partial_file_is_carried_on_by_its_link(
    client, settings, file_server, tool
):
    """What a cancelled download left of its file (curl's file itself, yt-dlp's and gallery-dl's
    .part) is held as the job is removed, hidden beside where it was: a download of the same link
    with the same tool carries on from it."""
    name = {"curl": "left.bin", "ytdlp": "left.mp4", "gallerydl": "left.jpg"}[tool]
    url = file_server.url(f"/files/{name}?size=3000000&rate=600000")
    job = queue(client, url, tool)
    for _ in range(100):
        found = client.get(f"/api/jobs/{job['id']}").json()
        if (found["stats"].get("file_bytes") or found["stats"].get("bytes_done") or 0) > 500_000:
            break
        time.sleep(0.1)
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_job(client, job["id"])["status"] == "cancelled"
    left = files(settings)
    assert left and all(size < 3_000_000 for size in left.values()), left
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    held = files(settings)
    assert all(p.name.startswith(".dl-ui-held-") for p in held), held
    assert sorted(held.values()) == sorted(left.values())
    again = queue(client, url, tool)
    done = wait_job(client, again["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{again['id']}/log").text
    saved = settings.download_dir / done["files"][0]
    assert saved.read_bytes() == make_payload(name, 3_000_000)
    assert list(files(settings)) == [saved]
    ranges = [h.get("Range") for _, p, h in file_server.requests if name in p]
    assert any(r and r != "bytes=0-" for r in ranges), ranges


@pytest.mark.parametrize("tool", ["curl", "ytdlp", "gallerydl"])
def test_a_links_files_belong_to_one_download(client, settings, file_server, tool, monkeypatch):
    """A second download of a link fails at once, for good, while a failed one has a partial file:
    its tool never runs, and the file stays as it was. Once the first is removed, a retry carries
    on from it."""
    name = {"curl": "mine.bin", "ytdlp": "mine.mp4", "gallerydl": "mine.jpg"}[tool]
    url = file_server.url(f"/files/{name}?size=3000000&pause=600000&drop=900000")
    monkeypatch.setattr(runs, "RETRIES", (0, 1))
    first = queue(client, url, tool)
    received(client, settings, first["id"])
    file_server.refused[f"/files/{name}"] = 404
    file_server.held.set()  # (it breaks off a little further on)
    assert wait_job(client, first["id"], timeout=60)["status"] == "failed"
    file_server.refused.clear()
    monkeypatch.setattr(runs, "RETRIES", (3, 1))
    left = files(settings)
    second = wait_job(client, queue(client, url, tool)["id"])
    assert (second["status"], second["attempts"]) == ("failed", 1)
    assert second["why"] == "Another download has this link"
    assert "=== Attempt" not in client.get(f"/api/jobs/{second['id']}/log").text
    assert files(settings) == left
    assert client.delete(f"/api/jobs/{first['id']}").status_code == 204
    client.post(f"/api/jobs/{second['id']}/retry")
    done = wait_job(client, second["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{second['id']}/log").text
    [saved] = files(settings)
    assert saved.read_bytes() == make_payload(name, 3_000_000)
    ranges = [h.get("Range") for _, p, h in file_server.requests if name in p]
    assert any(r and r != "bytes=0-" for r in ranges), ranges


@pytest.mark.parametrize("tool", ["curl", "ytdlp", "gallerydl"])
def test_a_cancelled_downloads_files_go_to_the_next(client, settings, file_server, tool):
    """A second download of its link carries on from its partial file, which is the second one's
    from then on: the cancelled one cannot be retried meanwhile, and removing it later leaves the
    file alone."""
    name = {"curl": "next.bin", "ytdlp": "next.mp4", "gallerydl": "next.jpg"}[tool]
    url = file_server.url(f"/files/{name}?size=3000000&pause=600000")
    first = queue(client, url, tool)
    received(client, settings, first["id"])
    client.post(f"/api/jobs/{first['id']}/cancel")
    assert wait_job(client, first["id"])["status"] == "cancelled"
    [(part, left)] = files(settings).items()
    second = queue(client, url, tool)
    received(client, settings, second["id"], left + 150_000)
    assert list(files(settings)) == [part]
    refused = client.post(f"/api/jobs/{first['id']}/retry")
    assert refused.status_code == 409 and "already in the queue" in refused.text
    file_server.held.set()
    done = wait_job(client, second["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{second['id']}/log").text
    for job in (second, first):
        assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    saved = settings.download_dir / done["files"][0]
    assert list(files(settings)) == [saved]
    assert saved.read_bytes() == make_payload(name, 3_000_000)


@pytest.mark.parametrize("tool", ["ytdlp", "gallerydl"])
def test_a_file_of_two_links_belongs_to_the_download_added_first(
    client, settings, file_server, tool
):
    """Two links that share files, as a video's and its playlist's do. While the first download is
    in the queue with such a file to get, the later one fails on that file, for good, and gets its
    others: one that the first has downloaded, and one that it is not to get. With no other file
    chosen, it fails, and its tool never runs. Once the first is cancelled, a retry gets the
    file."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    page = {"ytdlp": "feed.xml?video=1", "gallerydl": "gallery.html?video=2"}[tool]
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        proxy_id, jobs = add_proxy(client, proxy), []
        for n, chosen in enumerate(([1], [0, 1, 2], [0])):
            job = queue(client, f"http://{FAKE_HOST}/{page}&n={n}", tool, proxy_id, paused=True)
            jobs.append(wait_listed(client, job["id"])["id"])
            client.put(f"/api/jobs/{job['id']}/items", json={"selected": chosen})
        first, second, third = jobs
        client.post(f"/api/jobs/{first}/resume")
        assert wait_job(client, first, timeout=60)["status"] == "completed"
        client.put(f"/api/jobs/{first}/items", json={"selected": [0, 1]})
        assert client.get(f"/api/jobs/{first}").json()["status"] == "paused"
        client.post(f"/api/jobs/{second}/resume")
        client.post(f"/api/jobs/{third}/resume")
        done = wait_job(client, second, timeout=60)
        assert (done["status"], done["error"], done["retry_at"]) == ("failed", None, None)
        why = "Another download in the queue has this file: remove that one first"
        items = client.get(f"/api/jobs/{second}/items").json()
        assert [i["failed"] for i in items] == [why, None, None]
        assert ([i["done"] for i in items], len(files(settings))) == ([False, True, True], 2)
        alone = wait_job(client, third)
        assert (alone["status"], alone["attempts"]) == ("failed", 1)
        assert (alone["error"], alone["why"]) == (why, "Another download has this file")
        assert client.get(f"/api/jobs/{third}/items").json()[0]["failed"] == why
        assert "=== Attempt" not in client.get(f"/api/jobs/{third}/log").text

        client.post(f"/api/jobs/{first}/cancel")
        client.post(f"/api/jobs/{second}/retry", json={})
        done = wait_job(client, second, timeout=60)
        assert (done["status"], done["listing"]["done"]) == ("completed", 3)
        assert len(files(settings)) == 3


def test_a_file_that_a_later_download_is_on_is_left_to_it(client, settings, file_server):
    """The first one was not to get it as the later one started: chosen now, it fails there, while
    the later one goes on."""
    url = file_server.url("/feed.xml?held=1")
    first, second = (
        wait_listed(client, queue(client, f"{url}&n={n}", "ytdlp", paused=True)["id"])
        for n in (1, 2)
    )
    client.put(f"/api/jobs/{first['id']}/items", json={"selected": [1]})
    client.put(f"/api/jobs/{second['id']}/items", json={"selected": [0]})
    client.post(f"/api/jobs/{second['id']}/resume")
    received(client, settings, second["id"], 1_000)
    client.put(f"/api/jobs/{first['id']}/items", json={"selected": [0, 1]})
    client.post(f"/api/jobs/{first['id']}/resume")
    done = wait_job(client, first["id"], timeout=60)
    items = client.get(f"/api/jobs/{first['id']}/items").json()
    assert (done["status"], done["error"]) == ("failed", None)
    assert [(i["done"], bool(i["failed"])) for i in items[:2]] == [(False, True), (True, False)]
    file_server.held.set()
    assert wait_job(client, second["id"], timeout=60)["status"] == "completed"


def test_a_video_with_the_same_id_on_another_site_is_another_file(client, file_server):
    """It goes to another folder: only a second link to the same video, on its site, fails."""
    url = file_server.url("/files/same.mp4?size=40000")
    wait_listed(client, queue(client, url, "ytdlp", paused=True)["id"])
    elsewhere = queue(client, url.replace("127.0.0.1", "localhost"), "ytdlp")
    assert wait_job(client, elsewhere["id"], timeout=60)["status"] == "completed"
    again = wait_job(client, queue(client, f"{url}&again=1", "ytdlp")["id"], timeout=60)
    assert (again["status"], again["why"]) == ("failed", "Another download has this file")


def received(client, settings, job_id: str, size: int = 150_000) -> None:
    """Wait until a running download knows which file it's on, and that has ``size`` bytes on the
    disk. (What yt-dlp says of it can be far behind: it says so twice a second, at most.)"""

    def there() -> bool:
        on = client.get(f"/api/jobs/{job_id}").json()["stats"].get("downloading")
        return bool(on) and max(files(settings).values(), default=0) > size

    wait_until(there, timeout=30)


def files(settings) -> dict[Path, int]:
    """Return the files in the download folder, with their sizes."""
    return {p: p.stat().st_size for p in settings.download_dir.rglob("*") if p.is_file()}


def test_two_downloads_of_a_link_never_run_at_once(client, file_server, monkeypatch):
    """Both were added before dl-ui knew that their links are the same, as a file host's plugin can
    tell it: the second one to start fails, though the first has written nothing yet."""
    url = file_server.url("/files/both.bin?size=40000&hold=1")
    first, second = (queue(client, f"{url}&n={n}", "curl", paused=True) for n in (1, 2))
    monkeypatch.setattr(manager, "same_key", lambda url: "the same")
    monkeypatch.setattr(partials, "same_key", lambda url: "the same")
    client.post(f"/api/jobs/{first['id']}/resume")
    wait_until(lambda: any("n=1" in path for _, path, _ in file_server.requests))
    client.post(f"/api/jobs/{second['id']}/resume")
    done = wait_job(client, second["id"])
    assert (done["status"], done["why"]) == ("failed", "Another download has this link")
    file_server.held.set()
    assert wait_job(client, first["id"])["status"] == "completed"


def test_a_download_with_no_files_does_not_keep_its_link(client, file_server):
    """The first one failed before it wrote anything: a second one runs."""
    url = file_server.url("/files/late.bin?size=40000")
    file_server.refused["/files/late.bin"] = 404
    assert wait_job(client, queue(client, url, "curl")["id"])["status"] == "failed"
    del file_server.refused["/files/late.bin"]
    assert wait_job(client, queue(client, url, "curl")["id"])["status"] == "completed"


def test_a_download_started_before_the_upgrade_keeps_its_link(
    settings, registry, file_server, monkeypatch
):
    """Its files are its own too, from when dl-ui first starts with the rule (4.0) on."""
    monkeypatch.setattr(runs, "RETRIES", (0, 1))
    url = file_server.url("/files/old.bin?size=3000000&pause=600000&drop=900000")
    with TestClient(create_app(settings, registry)) as client:
        first = queue(client, url, "curl")
        received(client, settings, first["id"])
        file_server.held.set()  # (it breaks off a little further on)
        assert wait_job(client, first["id"])["status"] == "failed"
    with contextlib.closing(sqlite3.connect(settings.db_path)) as db, db:
        assert db.execute("DELETE FROM owners").rowcount == 1
    with TestClient(create_app(settings, registry)) as client:
        second = wait_job(client, queue(client, url, "curl")["id"])
        assert (second["status"], second["why"]) == ("failed", "Another download has this link")


def test_curl_has_its_links_file_saved_before(client, settings, file_server):
    """curl knows no file it saved before: dl-ui notes each link's, and a download of the link
    again (its job removed, say) has it, as long as it's as it was: nothing fetched. Changed,
    it's another file: the link's is downloaded again, beside it."""
    url = file_server.url("/files/once.bin?size=40000")
    job = queue(client, url, "curl")
    assert wait_job(client, job["id"], timeout=30)["status"] == "completed"
    saved = settings.download_dir / "127.0.0.1" / "once.bin"
    assert saved.read_bytes() == make_payload("once.bin", 40000)
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    asked = len([p for _, p, _ in file_server.requests if "once.bin" in p])
    again = queue(client, url, "curl")
    done = wait_job(client, again["id"], timeout=30)
    assert (done["status"], done["files"], done["title"]) == (
        "completed",
        ["127.0.0.1/once.bin"],
        "once.bin",
    )
    assert done["stats"]["saved"] == 40000
    assert len([p for _, p, _ in file_server.requests if "once.bin" in p]) == asked
    log = client.get(f"/api/jobs/{again['id']}/log").text
    assert "already saved from this link and unchanged: nothing downloaded" in log
    assert sorted(p.name for p in saved.parent.iterdir()) == ["once.bin"]
    with saved.open("ab") as file:  # (changed: not the link's file anymore)
        file.write(b"!")
    third = queue(client, url, "curl")  # (the other finished: the link isn't in the queue)
    done = wait_job(client, third["id"], timeout=30)
    assert done["files"] == ["127.0.0.1/once (1).bin"]
    assert (saved.parent / "once (1).bin").read_bytes() == make_payload("once.bin", 40000)


@pytest.mark.parametrize("how", ["changed", "cancelled", "removed"])
def test_a_video_goes_on_in_its_quality_alone(client, settings, file_server, how):
    """Its partial file has the same name in every quality, on a site whose videos are one file
    each. In the same quality, it's carried on from; in another, it starts over: as the quality is
    changed while it downloads, or its link is added again once it is cancelled, or removed."""
    low, high = (random.Random(size).randbytes(size) for size in (3_000_000, 4_000_000))
    file_server.given |= {"/given/360.mp4": low, "/given/720.mp4": high}

    def add(quality: str) -> str:
        url, options = file_server.url("/sizes.html?pause=600000"), {"quality": quality}
        body = {"url": url, "tool": "ytdlp", "options": NO_EMBED["ytdlp"] | options}
        return client.post("/api/jobs", json=body).json()[0]["id"]

    def again(quality: str) -> str:
        """The download, carried on in this quality."""
        if how == "changed":
            body = {"options": NO_EMBED["ytdlp"] | {"quality": quality}}
            assert client.patch(f"/api/jobs/{job}", json=body).status_code == 200
            return job
        client.post(f"/api/jobs/{job}/cancel")
        wait_job(client, job)
        if how == "removed":
            client.delete(f"/api/jobs/{job}")
        return add(quality)

    job = add("480")
    received(client, settings, job)
    if how != "changed":  # (the same: no new run)
        [left] = files(settings).values()
        job = again("480")
        received(client, settings, job, left + 150_000)
        assert "Resuming download at byte" in client.get(f"/api/jobs/{job}/log").text
    job = again("best")
    wait_until(lambda: any("720.mp4" in path for _, path, _ in file_server.requests), timeout=30)
    file_server.held.set()  # (not sooner: the first size must not come whole)
    done = wait_job(client, job, timeout=60)
    log = client.get(f"/api/jobs/{job}/log").text
    assert done["status"] == "completed", log
    assert list(files(settings)) == [saved := settings.download_dir / done["files"][0]]
    assert saved.read_bytes() == high
    assert "deleted the partial file, as it was of another format" in log and "[Exec]" not in log
    # (its note's gone; not the folder, where another video may be about to note its own)
    assert not list((settings.cache_dir / "formats").iterdir())


def test_a_videos_picture_goes_with_it(client, settings, file_server, monkeypatch):
    """Its picture, written first, to be embedded, isn't listed till the video's done (as noted
    before it comes): not even alone, as a video that's refused leaves it. It's held as the
    download is removed."""
    monkeypatch.setattr(runs, "RETRIES", (0, 1))
    url = file_server.url("/episode.html?n=1&late=1")
    notes = settings.cache_dir / "formats"

    def ended() -> dict:
        job = client.post("/api/jobs", json={"url": url, "tool": "ytdlp"}).json()[0]
        wait_until(lambda: any("ep1.png" in path for _, path, _ in file_server.requests))
        if not file_server.held.is_set():
            assert len(list(notes.iterdir())) == 1
            file_server.held.set()
        return wait_job(client, job["id"], timeout=60)

    def listed(**eyes) -> list[str]:
        found = client.get("/api/files", params={"search": "Episode", **eyes}).json()
        return [Path(entry["name"]).suffix for entry in found["entries"]]

    file_server.refused["/videos/ep1.mp4"] = 403
    job = ended()
    assert job["status"] == "failed" and listed() == [] and listed(partial=True) == [".png"]
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "\n[dl-ui] deleted" not in log and "Writing ''" not in log
    client.delete(f"/api/jobs/{job['id']}")
    assert [path.name.startswith(".dl-ui-held-") for path in files(settings)] == [True]
    file_server.refused.clear()
    job = ended()
    assert job["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert listed(partial=True) == [".mp4"] and len(files(settings)) == 1


def test_restart_resumes_download(settings, registry, file_server):
    url = file_server.url("/files/resume.bin?size=3000000&rate=600000")
    with TestClient(create_app(settings, registry)) as c:
        job = queue(c, url, "curl")
        wait_job(c, job["id"], until=("running",))
        time.sleep(1.5)  # let some bytes arrive, then "restart" the app
    with TestClient(create_app(settings, registry)) as c:
        done = wait_job(c, job["id"], timeout=60)
        assert done["status"] == "completed"
        assert done["attempts"] == 1  # interrupted: not a failed try
        # Of the whole file, not of the rest (curl's meter is in rounded kilobytes)
        assert done["stats"]["bytes_total"] > 2_990_000
        assert done["stats"]["saved"] == 3_000_000
    saved = Path(settings.download_dir, "127.0.0.1", "resume.bin")
    assert saved.read_bytes() == make_payload("resume.bin", 3_000_000)
    ranges = [h.get("Range") for (_, p, h) in file_server.requests if "resume.bin" in p]
    assert any(r and r != "bytes=0-" for r in ranges), "second attempt should resume"
    assert os.path.exists(settings.logs_dir / f"{job['id']}.log")


def test_a_download_that_cant_resume_starts_over(client, file_server, settings):
    """From a server that can't send part of a file, a paused download starts over when it
    resumes, rather than fail; the job says so as soon as the file comes."""
    url = file_server.url("/files/whole.bin?size=3000000&rate=600000&noranges=1")
    job = queue(client, url, "curl")
    for _ in range(100):
        if (found := client.get(f"/api/jobs/{job['id']}").json())["resumable"] is not None:
            break
        time.sleep(0.1)
    assert found["resumable"] is False
    client.post(f"/api/jobs/{job['id']}/pause")
    paused = wait_job(client, job["id"], until=("paused",))
    assert paused["resumable"] is False  # still known
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert (done["status"], done["error"]) == ("completed", None)
    saved = settings.download_dir / "127.0.0.1" / "whole.bin"
    assert saved.read_bytes() == make_payload("whole.bin", 3_000_000)
    assert [h.get("Range") for (_, p, h) in file_server.requests if "whole.bin" in p] == [None] * 2
    # A name that the server gives can't resume either, which is known up front
    named = queue(client, file_server.url("/cd/served?size=1000"), "curl", paused=True)
    assert named["resumable"] is False


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_a_file_started_over_makes_its_job_say_it_cant_resume(client, file_server, tool):
    """yt-dlp and gallery-dl carry on a paused download's file where its server sends the rest
    of it: one whose server sends all of it again, they start over, and from then on its job
    says it can't resume, as a curl download does."""
    name = "pic.jpg" if tool == "gallerydl" else "clip.mp4"
    url = file_server.url(f"/files/{name}?size=6000000&rate=600000&noranges=1")
    job = queue(client, url, tool)
    for _ in range(100):
        found = client.get(f"/api/jobs/{job['id']}").json()
        if (found["stats"].get("file_bytes") or found["stats"].get("bytes_done") or 0) > 500_000:
            break
        time.sleep(0.1)
    assert found["resumable"] is True  # (not known to start over yet)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_job(client, job["id"], until=("paused",))
    client.post(f"/api/jobs/{job['id']}/resume")
    for _ in range(150):
        if (found := client.get(f"/api/jobs/{job['id']}").json())["resumable"] is False:
            break
        time.sleep(0.1)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert found["resumable"] is False, log
    client.post(f"/api/jobs/{job['id']}/pause")
    assert wait_job(client, job["id"], until=("paused",))["resumable"] is False  # (kept)


def test_files_with_the_same_name_keep_apart(client, file_server, settings):
    """Two links to different files of the same name: each gets a file of its own, whole, rather
    than resume another's. A link added again once its file is there has that, nothing fetched."""
    small = file_server.url("/videos/clip.mp4?seconds=3")
    first = wait_job(client, queue(client, small, "curl")["id"], timeout=60)
    big = wait_job(client, queue(client, small.replace("=3", "=12"), "curl")["id"], timeout=60)
    asked = len(file_server.requests)
    again = wait_job(client, queue(client, small, "curl")["id"], timeout=60)
    assert [job["status"] for job in (first, big, again)] == ["completed"] * 3
    folder = settings.download_dir / "127.0.0.1"
    assert (folder / "clip.mp4").read_bytes() == video(3)
    assert (folder / "clip (1).mp4").read_bytes() == video(12)
    assert sorted(p.name for p in folder.iterdir()) == ["clip (1).mp4", "clip.mp4"]
    assert len(file_server.requests) == asked
    assert [job["files"] for job in (first, big, again)] == [
        ["127.0.0.1/clip.mp4"],
        ["127.0.0.1/clip (1).mp4"],
        ["127.0.0.1/clip.mp4"],
    ]
    assert big["title"] == "clip (1).mp4"
    # Retried, a job finds its own file whole, and keeps it
    client.post(f"/api/jobs/{first['id']}/retry")
    assert wait_job(client, first["id"], timeout=60)["status"] == "completed"
    assert (folder / "clip.mp4").read_bytes() == video(3)
    assert len(list(folder.iterdir())) == 2


def test_files_the_server_names_alike_are_kept_apart(client, file_server, settings):
    """Two downloads at once that the server names alike (curl numbers the second one's):
    each knows its own file, as its process has it open, so that one starting over keeps
    what it had under a name of its own, leaving the other's alone."""
    # (the first written to more often: as the second starts, the file last written to is
    # the first's)
    sizes = {1: (8_000_000, 1_000_000), 2: (600_000, 60_000)}
    urls = [
        file_server.url(f"/cd/big?size={size}&rate={rate}&n={n}")
        for n, (size, rate) in sizes.items()
    ]
    first, second = jobs = [queue(client, url, "curl") for url in urls]
    partials: dict[str, str] = {}
    for _ in range(300):
        for job in jobs:
            if partial := client.get(f"/api/jobs/{job['id']}").json()["stats"].get("partial"):
                partials[job["id"]] = partial
        if len(partials) == 2:
            break
        time.sleep(0.05)
    assert len(set(partials.values())) == 2, partials
    client.post(f"/api/jobs/{first['id']}/pause")
    wait_job(client, first["id"], until=("paused",))
    done = wait_job(client, second["id"], timeout=60)
    assert done["status"] == "completed"
    assert done["files"] == [f"127.0.0.1/{os.path.basename(partials[second['id']])}"]
    assert (settings.download_dir / done["files"][0]).read_bytes() == make_payload("big", 600_000)
    client.post(f"/api/jobs/{first['id']}/resume")
    done = wait_job(client, first["id"], timeout=60)
    assert done["status"] == "completed"
    assert (settings.download_dir / done["files"][0]).read_bytes() == make_payload("big", 8_000_000)
    kept = [
        p.name for p in (settings.download_dir / "127.0.0.1").iterdir() if ".partial." in p.name
    ]
    assert len(kept) == 1 and kept[0].startswith(
        os.path.basename(partials[first["id"]]) + ".partial."
    )
    named = sorted(os.path.basename(partial) for partial in partials.values())
    assert sorted(p.name for p in (settings.download_dir / "127.0.0.1").iterdir()) == sorted(
        [*named, kept[0]]
    )  # (nothing else: the two files, and what the first had)


# --- Auto's hunch: curl, for a link that no site claims ------------------------------------------


def auto(client: TestClient, url: str, **extra) -> dict:
    body = {"url": url, "tool": "auto", "proxy": "direct", "options": NO_EMBED, **extra}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201, res.text
    return res.json()[0]


def test_auto_keeps_a_file_no_site_claims_with_curl(client, settings, file_server):
    """A download link without a file's name: curl's on a hunch. As it waits, its server says it's
    a file to save: curl keeps it, titled as the server names it, and isn't asked again."""
    client.post("/api/queue/pause")
    job = auto(client, file_server.url("/cd/download?size=5000"))
    assert (job["tool"], job["title"]) == ("curl", "download") and "fallback" not in job
    for _ in range(300):
        if (found := client.get(f"/api/jobs/{job['id']}").json())["title"] == "served-download":
            break
        time.sleep(0.1)
    assert (found["status"], found["tool"], found["title"]) == ("queued", "curl", "served-download")
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "=== Asking its site what it is" in log and "[dl-ui] A file: served-download" in log
    client.post("/api/queue/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    saved = settings.download_dir / "127.0.0.1" / "served-download"
    assert saved.read_bytes() == make_payload("download", 5000)
    assert client.get(f"/api/jobs/{job['id']}/log").text.count("=== Asking its site") == 1


def test_a_runs_question_to_its_site_goes_as_the_run_goes(client, file_server):
    """A run's question to its link's site (curl's, on a hunch) goes as the run does: asked again
    as it's to go on another way (its options changed, say: its profile to another proxy), and
    stopped with it (paused), rather than once its site answers."""
    client.post("/api/queue/pause")
    job = auto(client, file_server.url("/cd/download?hold=1"))
    url = f"/api/jobs/{job['id']}"

    def asked(n: int) -> None:  # (as it waits; as it runs; again)
        for _ in range(200):
            if sum(c == "HEAD" for c, path, _ in file_server.requests if "hold" in path) >= n:
                return
            time.sleep(0.05)
        raise AssertionError(file_server.requests)

    asked(1)
    client.post("/api/queue/resume")
    asked(2)
    options = {**job["options"], "referer": "https://example.com/"}
    assert client.patch(url, json={"options": options}).status_code == 200
    asked(3)
    client.post(f"{url}/pause")
    assert wait_job(client, job["id"], until=("paused",), timeout=5)["status"] == "paused"


def test_auto_gives_a_web_page_no_site_claims_to_yt_dlp(client, settings, file_server):
    """Its server says it's a web page: yt-dlp takes it over at once, with the options given for
    it, and downloads the video the page has; that isn't one of its tries."""
    job = auto(client, file_server.url("/episode.html?n=1"))
    assert job["tool"] == "curl"
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert (done["tool"], done["options"]["embed_metadata"], done["attempts"]) == (
        "ytdlp",
        False,
        1,
    )
    assert list(settings.download_dir.rglob("*.mp4")), list(settings.download_dir.rglob("*"))
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "[dl-ui] A web page, not a file: handing over to yt-dlp" in log


@pytest.mark.parametrize("picture", [False, True])
def test_a_video_at_a_link_ending_in_a_version_is_an_mp4(client, settings, file_server, picture):
    """A video whose link ends in a version (".v1694136009"), as some sites' do: yt-dlp saves no
    file of an extension it doesn't know (it failed the video), so it's saved as an MP4, its
    picture in it. Its picture's link ending so too, the video downloads without it."""
    url = file_server.url("/versioned.html" + ("?picture=1" if picture else ""))
    options = {"ytdlp": {"embed_metadata": False, "embed_thumbnail": True}}
    job = queue(client, url, "ytdlp", options=options)
    done = wait_job(client, job["id"], timeout=60)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert done["status"] == "completed", log
    saved = [p.name for p in settings.download_dir.rglob("*") if p.is_file()]
    assert saved == ["Versioned (1) [versioned-1].mp4"], saved  # (no picture left beside it)
    assert "Parsed ext from '%(ext)s mp4': 'mp4'" in log
    assert ("Parsed thumbnails from" in log) == picture
    assert ("Adding thumbnail to" in log) != picture, log


def test_auto_gives_a_paused_feed_to_yt_dlp_to_list(client, file_server):
    """Added paused, its server is asked at once: a feed, yt-dlp's, which lists its episodes."""
    job = auto(client, file_server.url("/feed.xml"), paused=True)
    listed = wait_listed(client, job["id"], looked_up=False)
    assert (listed["tool"], listed["listing"]["state"]) == ("ytdlp", "ready"), listed
    assert (listed["listing"]["total"], listed["title"]) == (3, "Test feed")


def test_auto_gives_a_folders_page_no_site_claims_to_open_dir(client, file_server):
    """A link that leads to a folder's page (the server adds its slash): open-dir takes it over,
    and lists it."""
    job = auto(client, file_server.url("/od/nginx/pics"), paused=True)
    listed = wait_listed(client, job["id"], looked_up=False)
    assert (listed["tool"], listed["listing"]["state"]) == ("opendir", "ready"), listed
    assert listed["listing"]["total"] == 2  # (its two pictures)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "A web page at a folder link, not a file: handing over to open-dir" in log


def test_auto_gives_a_folders_page_that_isnt_a_listing_to_yt_dlp(client, settings, file_server):
    """Open-dir takes a folder's page over from curl; it's no listing: yt-dlp takes it then, as
    Auto would have picked it next, and downloads the video the page has."""
    job = auto(client, file_server.url("/blog?redirect=/blog/"))
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert (done["tool"], done["attempts"]) == ("ytdlp", 1)
    assert list(settings.download_dir.rglob("*.mp4")), list(settings.download_dir.rglob("*"))
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "A web page at a folder link, not a file: handing over to open-dir" in log
    assert "handing over to yt-dlp" in log


def test_a_web_page_whose_next_tool_has_its_link_already_fails(client, settings, file_server):
    """A web page that yt-dlp has in another download already isn't saved as a file: it fails,
    saying why."""
    url = file_server.url("/episode.html?n=1")
    first = auto(client, url, paused=True)
    for _ in range(300):
        if client.get(f"/api/jobs/{first['id']}").json()["tool"] == "ytdlp":
            break
        time.sleep(0.1)
    second = auto(client, url)
    assert second["tool"] == "curl"
    done = wait_job(client, second["id"], timeout=60)
    assert (done["status"], done["tool"], done["attempts"]) == ("failed", "curl", 1), done
    why = "A web page, not a file; another download of this link already uses the fallback tool"
    assert done["error"] == why
    assert not (settings.download_dir / "127.0.0.1").exists()  # (nothing saved)


def test_auto_asks_with_a_get_where_head_is_turned_down(client, settings, file_server):
    """A server that turns down HEAD requests is asked with a GET of the file's first byte: a
    file, curl's."""
    job = auto(client, file_server.url("/files/data?nohead=1&size=3000"))
    done = wait_job(client, job["id"], timeout=60)
    assert (done["status"], done["tool"]) == ("completed", "curl"), done
    asked = [(method, headers.get("Range")) for method, path, headers in file_server.requests]
    assert asked[:3] == [("HEAD", None), ("GET", "bytes=0-0"), ("GET", None)], asked
    saved = settings.download_dir / "127.0.0.1" / "data"
    assert saved.read_bytes() == make_payload("data", 3000)


# --- a web page in a file's place -----------------------------------------------------------------


@pytest.mark.parametrize("tool", ["auto", "curl"])
def test_a_web_page_isnt_saved_as_a_file(client, settings, file_server, tool):
    """A link to a PDF, by its name, whose server sends a web page (a sign-in, say): it fails at
    once, saying so, with nothing left in the downloads, whoever picked curl. (yt-dlp's generic
    extractor, which would find a video on that page, isn't tried: a PDF was asked for.)"""
    url = file_server.url("/files/report.pdf?page=video")
    job = auto(client, url) if tool == "auto" else queue(client, url, "curl")
    done = wait_job(client, job["id"], timeout=30)
    assert (done["status"], done["tool"], done["attempts"], done["error"]) == (
        *("failed", "curl", 1),
        "A web page instead of the file (the link may have expired or need a sign-in)",
    )
    assert not list((settings.download_dir / "127.0.0.1").iterdir()) and not done["files"]


@pytest.mark.parametrize("tool", ["auto", "curl"])
@pytest.mark.parametrize("path", ["/files/a.zip", "/cd/a.zip/download"])
def test_a_site_that_shows_browsers_a_page_gives_curl_the_file(
    client, settings, file_server, path, tool
):
    """Some do (a download page: "it starts in a moment"): asked as Firefox, then once more as curl
    itself, where the link names a file; that isn't one of its tries."""
    url = file_server.url(f"{path}?size=9000&page=browser")
    job = auto(client, url) if tool == "auto" else queue(client, url, "curl")
    done = wait_job(client, job["id"], timeout=30)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert (done["status"], done["tool"], done["attempts"]) == ("completed", "curl", 1), log
    name = "served-a.zip" if path.startswith("/cd/") else "a.zip"
    folder = settings.download_dir / "127.0.0.1"
    assert [path.name for path in folder.iterdir()] == [name]
    assert (folder / name).read_bytes() == make_payload("a.zip", 9000)
    agents = [headers["User-Agent"] for _, _, headers in file_server.requests]
    assert agents[0] == look.AGENT and agents[-1].startswith("curl/"), agents


def test_a_web_page_is_asked_for_as_a_browser_alone(client, file_server):
    """Not as curl too: a link that names no file, and leads to a page, is one."""
    wait_job(client, auto(client, file_server.url("/page?of=nothing"))["id"], timeout=60)
    assert not [h for _, _, h in file_server.requests if h["User-Agent"].startswith("curl/")]


@pytest.mark.skipif(not look.CURL, reason="scripts/firefox isn't built here")
@pytest.mark.parametrize(
    ("name", "packed", "led", "given", "asks"),
    [
        ("notes.txt", "gzip", "", "", 1),
        ("logs.tar.gz", "gzip,said", "", "", 1),
        ("logs.tar.gz", "gzip,said", "/files/7?redirect=", "", 2),
        ("7", "gzip,said", "", "logs #1.tar.gz", 1),
        ("7", "gzip", "", "zip", 1),
        ("notes.txt", "aws-chunked,said", "", "", 2),
    ],
)
def test_what_its_server_compresses_is_saved_as_it_was(
    client, settings, file_server, name, packed, led, given, asks
):
    """Firefox takes files compressed: what's compressed as it's sent is undone. But a file that's
    compressed itself, whose server says so, is saved as it is, whether its link says what it is,
    the name it's given, or (asked for once more, by curl itself) the link that one led to; as is
    one whose server names a way nobody knows."""
    url = file_server.url(f"/files/{name}?size=30000&packed={packed}")
    url = file_server.url(led + quote(url, safe="")) if led else url
    options = {"curl": {"filename": given}}
    done = wait_job(client, queue(client, url, "curl", options=options)["id"], timeout=30)
    log = client.get(f"/api/jobs/{done['id']}/log").text
    assert (done["status"], done["attempts"]) == ("completed", 1), log
    sent = make_payload(name, 30_000)
    sent = gzip.compress(sent, mtime=0) if packed == "gzip,said" else sent
    assert (settings.download_dir / done["files"][0]).read_bytes() == sent, log
    path = f"/files/{name}?size"
    assert sum(path in at for how, at, _ in file_server.requests if how == "GET") == asks, log


@pytest.mark.parametrize(
    "query", ["typed=text/html", "typed=text/html&page=", "typed=text/html&noranges=1"]
)
def test_a_file_that_its_server_calls_a_web_page_is_saved(client, settings, file_server, query):
    """Some servers call every file they don't know a web page: it's a file by how it starts."""
    job = auto(client, file_server.url(f"/files/disk.iso?size=9000&{query}"))
    done = wait_job(client, job["id"], timeout=30)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    saved = settings.download_dir / "127.0.0.1" / "disk.iso"
    assert saved.read_bytes() == make_payload("disk.iso", 9000)


def test_a_web_page_leaves_what_there_is_of_a_file(client, settings, file_server):
    """A download that broke off, its link expired by the time it goes on: the page that comes
    isn't written over what there is of the file, for a retry with a link that works."""
    url = file_server.url("/files/big.zip?size=300000&drop=100000&page=later")
    job = queue(client, url, "curl")
    for _ in range(300):
        if client.get(f"/api/jobs/{job['id']}").json()["retry_at"]:  # (it broke off: later again)
            break
        time.sleep(0.1)
    client.post(f"/api/jobs/{job['id']}/retry")
    done = wait_job(client, job["id"])
    failed = ("failed", "A web page instead of the file")
    assert (done["status"], done["error"][:30]) == failed, done
    kept = settings.download_dir / "127.0.0.1" / "big.zip"
    assert kept.read_bytes() == make_payload("big.zip", 300_000)[: kept.stat().st_size]
    assert kept.stat().st_size >= 60_000


def test_a_web_page_goes_to_the_tool_that_knows_its_site(
    client, settings, file_server, monkeypatch
):
    """A site whose links are named as files but lead to their pages: the tool with an extractor
    for it takes the link over, where Auto picked curl; that isn't one of its tries."""
    monkeypatch.setattr(YtDlp, "extracts", lambda self, url: "/files/clip.mp4" in url)
    url = file_server.url("/files/clip.mp4?page=video")
    done = wait_job(client, auto(client, url)["id"], timeout=60)
    log = client.get(f"/api/jobs/{done['id']}/log").text
    assert (done["status"], done["tool"], done["attempts"]) == ("completed", "ytdlp", 1), log
    assert "or need a sign-in): handing over to yt-dlp" in log
    assert [p.suffix for p in settings.download_dir.rglob("*") if p.is_file()] == [".mp4"]
    done = wait_job(client, queue(client, url + "&n=2", "curl")["id"], timeout=30)
    assert (done["status"], done["tool"]) == ("failed", "curl"), done  # (picked by hand)


def test_waiting_jobs_find_their_titles(client, file_server):
    client.post("/api/queue/pause")
    job = queue(client, file_server.url("/feed.xml"), "ytdlp")
    for _ in range(300):
        if (found := client.get(f"/api/jobs/{job['id']}").json())["title"]:
            break
        time.sleep(0.1)
    assert (found["status"], found["title"]) == ("queued", "Test feed")


def test_videos_listed_without_pictures_get_them_with_their_sizes(client, file_server):
    """A playlist whose videos are listed without their pictures (as some sites' are): each gets
    its own as its size is found, from extracting it."""
    job = queue(client, file_server.url("/feed.xml?pages=1"), "ytdlp", paused=True)
    job = wait_listed(client, job["id"])
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert [bool(i["thumb"]) for i in items] == [True, True], log
    for item in items:
        res = client.get(f"/api/jobs/{job['id']}/items/{item['idx']}/thumb")
        assert (res.status_code, res.headers["content-type"]) == (200, "image/webp")


def test_videos_listed_by_their_titles_say_what_they_are_once_looked_up(client, file_server):
    """Videos, by their titles: each's file's extension as its lookup finds it, as its download is
    to save it."""
    job = queue(client, file_server.url("/feed.xml?pages=1"), "ytdlp", paused=True)
    job = wait_listed(client, job["id"])
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert [(item["kind"], item["ext"]) for item in items] == [("video", "mp4")] * 2, log


def test_a_feed_without_titles(client, settings, file_server):
    """A playlist without a title, that lists its videos by their links alone (as some sites'
    do): they're named by what follows their links' last "/" till their titles are found, and
    by those then (those named by their links before 2.1, by their files); the job is never
    named after the video it's on."""
    body = {
        "url": file_server.url("/feed.xml?video=1&notitles=1"),
        "tool": "ytdlp",
        "paused": True,
        "options": NO_EMBED,
    }
    job = client.post("/api/jobs", json=body).json()[0]
    listed = wait_listed(client, job["id"], looked_up=False)
    assert listed["listing"]["state"] == "ready", client.get(f"/api/jobs/{job['id']}/log").text
    items = f"/api/jobs/{job['id']}/items"
    assert all(i["name"].startswith("ep") for i in client.get(items).json())  # not their links
    wait_listed(client, job["id"])
    assert [i["name"] for i in client.get(items).json()] == ["ep1", "ep2", "ep3"]  # as found
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert done["title"] is None  # (not "ep3")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE items SET name = key WHERE job_id = ?", (job["id"],))  # as by 2.0
    db.commit()
    db.close()
    assert client.get(items).json()[0]["name"].startswith("http")
    assert [i["name"] for i in client.get(f"{items}?check=true").json()] == ["ep1", "ep2", "ep3"]


def test_choose_episodes_of_a_feed(client, settings, file_server):
    body = {
        "url": file_server.url("/feed.xml"),
        "tool": "ytdlp",
        "paused": True,
        "options": NO_EMBED,
    }
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    assert job["listing"]["state"] == "ready", client.get(f"/api/jobs/{job['id']}/log").text
    assert (job["site"], job["title"]) == ("127.0.0.1", "Test feed")  # the feed's, as listed
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["name"], i["duration"], i["date"]) for i in items] == [
        (f"Episode {n}", n * 60, f"2026-11-0{n}T10:00:00+00:00") for n in (1, 2, 3)
    ]
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 2]})
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert done["listing"]["done"] == 2
    assert items[2]["key"] in done["stats"]["downloading"]  # the file it was on
    assert (done["title"], done["stats"]["current"]) == ("Test feed", "Episode 3")
    saved = sorted(p.name for p in settings.download_dir.rglob("*.mp4"))
    assert saved == ["Episode 1 [ep1].mp4", "Episode 3 [ep3].mp4"]


# A site only a plugin of each tool knows: yt-dlp's, a video (the file server's file)...
YTDLP_PLUGIN = """
from yt_dlp.extractor.common import InfoExtractor


class PluggedVideoIE(InfoExtractor):
    _VALID_URL = r"(?P<root>https?://[^/]+)/plugged-video/(?P<id>\\w+)"

    def _real_extract(self, url):
        root, video_id = self._match_valid_url(url).group("root", "id")
        url = f"{root}/files/{video_id}.mp4?size=6000"
        return {"id": video_id, "title": "Plugged in", "url": url, "ext": "mp4"}
"""
# ... and gallery-dl's, a gallery of a picture, and a video of that site, which it hands yt-dlp
GALLERYDL_PLUGIN = """
from gallery_dl.extractor.common import Extractor, Message


class PluggedGalleryExtractor(Extractor):
    category = "plugged"
    subcategory = "gallery"
    pattern = r"(https?://[^/]+)/plugged-gallery/(\\w+)"
    directory_fmt = ("{category}",)
    filename_fmt = "{name}.{extension}"
    archive_fmt = "{name}"

    def items(self):
        root, name = self.groups
        yield Message.Directory, "", {"name": name}
        yield Message.Url, f"{root}/files/{name}.jpg?size=3000", {"name": name, "extension": "jpg"}
        video = f"ytdl:{root}/plugged-video/{name}v"
        yield Message.Url, video, {"name": f"{name}v", "extension": "mp4"}
"""


# A gallery of four posts, a page of two at a time: it's not let see one of them ("locked" beside
# it), and its second page may be turned down
POSTS_PLUGIN = """
import os

from gallery_dl.extractor.common import Extractor, Message


class PostsExtractor(Extractor):
    category = "posts"
    subcategory = "user"
    pattern = r"(https?://[^/]+)/posts"
    directory_fmt = ("{category}",)
    filename_fmt = "{name}.{extension}"
    archive_fmt = "{name}"

    def items(self):
        root = self.groups[0]
        for n in range(1, 5):
            if n == 3:
                self.request(f"{root}/files/page2?size=10", retries=0)
            if n == 2 and os.path.exists(os.path.join(os.path.dirname(__file__), "locked")):
                self.log.warning("Not allowed to view post %s", n)
                continue
            yield Message.Directory, "", {"name": n}
            yield Message.Url, f"{root}/files/{n}.jpg?size=3000", {"name": n, "extension": "jpg"}
"""


@pytest.fixture
def posts(settings, file_server):
    """Such a gallery's link, and the file that locks its second post."""
    folder = settings.config_dir / "gallery-dl" / "plugins"
    folder.mkdir(parents=True)
    (folder / "posts.py").write_text(POSTS_PLUGIN)
    return file_server.url("/posts"), folder / "locked"


@pytest.mark.parametrize("listed", [True, False])
def test_a_gallerys_posts_that_it_isnt_let_see_fail_it(client, monkeypatch, posts, listed):
    """The others downloaded (or there from before), it's failed for them, and says why: by its
    listing, or by its run, if that failed. Let see them by now, a retry gets them: its files
    are listed again first, listed from disk as they may be."""

    async def cant(*_: object, **__: object) -> None:
        raise UserError("Not now")

    url, locked = posts
    locked.touch()
    with monkeypatch.context() as patch:
        if not listed:
            patch.setattr(GalleryDl, "list_items", cant)
        for paused in (False, True):  # (then with the others there: not done as it's listed)
            job = queue(client, url, "gallerydl", paused=paused)
            if paused:
                assert wait_listed(client, job["id"])["status"] == "paused"
                client.post(f"/api/jobs/{job['id']}/resume")
            done = wait_job(client, job["id"])
            assert (done["status"], done["error"], done["retry_at"]) == ("failed", None, None), done
            left_out = [{"what": "post", "count": 1, "why": "Access denied"}]
            assert done["stats"]["left_out"] == left_out
            if not paused:  # (its link is free for the next one then)
                client.delete(f"/api/jobs/{job['id']}")
    client.post(f"/api/jobs/{job['id']}/list")
    listing = wait_listed(client, job["id"])["listing"]
    assert (listing["done"], listing["left_out"]) == (3, left_out)

    locked.unlink()
    client.post(f"/api/jobs/{job['id']}/retry", json={})
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["done"]) == ("completed", 4), done


def test_a_gallery_whose_site_broke_off_is_listed_again(client, file_server, posts):
    """Its site turned down a page of it as it was listed: with the files found before that
    downloaded, it waits to be listed again, and gets the rest then."""
    file_server.refused["/files/page2"] = 503
    job = queue(client, posts[0], "gallerydl", paused=True)
    assert wait_listed(client, job["id"])["listing"]["total"] == 2
    file_server.refused.clear()
    client.post(f"/api/jobs/{job['id']}/resume")
    waits = wait_retry(client, job["id"])
    assert waits["stats"]["left_out"] == [{"what": "post", "count": None, "why": "Server error"}]
    assert (waits["status"], waits["listing"]["done"]) == ("queued", 2)
    client.post(f"/api/jobs/{job['id']}/retry", json={})
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["done"]) == ("completed", 4), done


def test_the_users_plugins(client, settings, file_server):
    """yt-dlp's plugins in /config/yt-dlp/plugins, gallery-dl's in /config/gallery-dl/plugins,
    each tool in its jail: a site only a plugin knows, downloaded by its tool. gallery-dl hands
    yt-dlp the gallery's video, which yt-dlp gets with its plugins too, as the job's browser
    (as gallery-dl gets the picture)."""
    found = settings.config_dir / "yt-dlp" / "plugins" / "mine" / "yt_dlp_plugins" / "extractor"
    found.mkdir(parents=True)
    (found / "plugged_video.py").write_text(YTDLP_PLUGIN)
    (settings.config_dir / "gallery-dl" / "plugins").mkdir(parents=True)
    (settings.config_dir / "gallery-dl" / "plugins" / "plugged_gallery.py").write_text(
        GALLERYDL_PLUGIN
    )

    job = queue(client, file_server.url("/plugged-video/solo"), "ytdlp")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    saved = settings.download_dir / done["files"][0]
    assert saved.name == "Plugged in [solo].mp4" and saved.read_bytes() == make_payload(
        "solo.mp4", 6000
    )

    job = queue(client, file_server.url("/plugged-gallery/pics"), "gallerydl")
    done = wait_job(client, job["id"], timeout=90)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert done["status"] == "completed", log
    assert sorted(done["files"]) == ["plugged/pics.jpg", "plugged/picsv.mp4"], log
    for name, size in (("pics.jpg", 3000), ("picsv.mp4", 6000)):
        assert (settings.download_dir / "plugged" / name).read_bytes() == make_payload(name, size)


# Titles their site cut short in the middle of an emoji: yt-dlp's plugin's, a playlist...
CUT_PLAYLIST = r"""
from yt_dlp.extractor.common import InfoExtractor


class CutVideoIE(InfoExtractor):
    _VALID_URL = r"(?P<root>https?://[^/]+)/cut-video/(?P<id>\w+)"

    def _real_extract(self, url):
        root, video_id = self._match_valid_url(url).group("root", "id")
        url = f"{root}/files/{video_id}.mp4?size=6000"
        return {"id": video_id, "title": "Its page's", "url": url, "ext": "mp4"}


class CutListIE(InfoExtractor):
    _VALID_URL = r"(?P<root>https?://[^/]+)/cut-list"

    def _real_extract(self, url):
        root = self._match_valid_url(url)["root"]
        videos = [
            self.url_result(f"{root}/cut-video/{video_id}", CutVideoIE, video_id, title)
            for video_id, title in (("one", "Whole \U0001f600"), ("two", "Cut \ud83d"))
        ]
        return self.playlist_result(videos, "list", "Videos \ud83d")
"""
# ... and gallery-dl's, an album
CUT_ALBUM = r"""
from gallery_dl.extractor.common import Extractor, Message


class CutAlbumExtractor(Extractor):
    category = "cut"
    subcategory = "album"
    pattern = r"(https?://[^/]+)/cut-album"
    directory_fmt = ("{category}", "{album}")
    filename_fmt = "{name}.{extension}"
    archive_fmt = "{name}"

    def items(self):
        root = self.groups[0]
        yield Message.Directory, "", {"album": "Pictures \ud83d"}
        for name in ("Whole \U0001f600", "Cut \ud83d"):
            info = {"album": "Pictures \ud83d", "name": name, "extension": "jpg"}
            yield Message.Url, f"{root}/files/{len(name)}.jpg?size=3000", info
"""


# An image host's page of one picture, in place of gallery-dl's own for that host: of its links,
# and named the same way, but the picture is here
PICTURE_PLUGIN = r"""
from gallery_dl.extractor.imagehosts import ImgclickImageExtractor, Message


class HereExtractor(ImgclickImageExtractor):
    def items(self):
        info = {"filename": "IMG_0001", "extension": "jpg", "token": self.token}
        yield Message.Directory, "", info
        yield Message.Url, "HERE/files/1.jpg?size=3000", info
"""


@pytest.mark.parametrize(
    ("config", "name"),
    [
        ({}, "IMG_0001 [4tbrre1oxew9].jpg"),
        ({"extractor": {"imgclick": {"filename": "{token}.{extension}"}}}, "4tbrre1oxew9.jpg"),
        ({"extractor": {"filename": "{token}.{extension}"}}, "4tbrre1oxew9.jpg"),
    ],
)
def test_a_picture_of_an_image_host_has_its_links_id_in_its_name(
    client, settings, file_server, config, name
):
    """gallery-dl calls it what its site does alone, which says nothing of where it's from. Not
    where the user's own settings name it."""
    folder = settings.config_dir / "gallery-dl" / "plugins"
    folder.mkdir(parents=True)
    (folder / "here.py").write_text(PICTURE_PLUGIN.replace("HERE", file_server.url("")))
    (folder.parent / "config.json").write_text(json.dumps(config))
    link = "http://imgclick.net/4tbrre1oxew9/IMG_0001.jpg.html"
    job = queue(client, link, "gallerydl", paused=True)
    listed = wait_listed(client, job["id"])
    log = client.get(f"/api/jobs/{job['id']}/log").text
    [item] = client.get(f"/api/jobs/{job['id']}/items").json()
    assert item["name"] == name, log
    assert listed["title"] == name.replace(" [4tbrre1oxew9]", ""), log
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert (done["status"], done["files"]) == ("completed", [f"imgclick/{name}"])


def test_an_archive_of_one_has_its_links_id_beside_it(client, settings, file_server):
    """Its name is as it was: what unpacks it finds its other parts by it."""
    folder = settings.config_dir / "gallery-dl" / "plugins"
    folder.mkdir(parents=True)
    plugin = PICTURE_PLUGIN.replace("HERE", file_server.url("")).replace("jpg", "zip")
    (folder / "here.py").write_text(plugin)
    job = queue(client, "http://imgclick.net/4tbrre1oxew9/IMG_0001.zip.html", "gallerydl")
    done = wait_job(client, job["id"])
    assert (done["status"], done["files"]) == ("completed", ["imgclick/IMG_0001.zip"])
    there = {p.name for p in (settings.download_dir / "imgclick").iterdir()}
    assert there == {"IMG_0001.zip", "IMG_0001.zip_4tbrre1oxew9.id"}


@pytest.fixture
def cut_titles(settings) -> None:
    videos = settings.config_dir / "yt-dlp" / "plugins" / "cut" / "yt_dlp_plugins" / "extractor"
    pictures = settings.config_dir / "gallery-dl" / "plugins"
    for folder, plugin in ((videos, CUT_PLAYLIST), (pictures, CUT_ALBUM)):
        folder.mkdir(parents=True)
        (folder / "cut.py").write_text(plugin)


@pytest.mark.parametrize(
    ("tool", "path", "title", "names"),
    [
        ("ytdlp", "/cut-list", "Videos ?", ["Whole \U0001f600", "Cut ?"]),
        ("gallerydl", "/cut-album", "Pictures ?", ["Whole \U0001f600.jpg", "Cut ?.jpg"]),
    ],
)
def test_half_an_emoji_in_a_title_hides_no_listing(
    client, file_server, cut_titles, tool, path, title, names
):
    """The tools tell of one as its site has it, and Python's json reads it, but the database takes
    no such text, nor does a log: it's a question mark."""
    job = wait_listed(client, queue(client, file_server.url(path), tool, paused=True)["id"])
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert (job["listing"]["state"], job["title"]) == ("ready", title), log
    assert [i["name"] for i in client.get(f"/api/jobs/{job['id']}/items").json()] == names


@pytest.mark.parametrize("tool", ["curl", "ytdlp"])
def test_a_videos_picture_and_clips_are_made_as_its_downloaded(
    settings, registry, file_server, monkeypatch, tool
):
    """A video has its picture and its clips, made from its file, as it's downloaded, whether its
    job lists its files or not (curl's)."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    kept = settings.cache_dir / peeks.FILES

    def made() -> tuple[int, int]:
        names = safefs.names(kept, settings.cache_dir)
        return tuple(sum(name.endswith(end) for name in names) for end in (".webp", ".mp4"))

    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: client.app.state.services.manager.copies.gathered)
        job = queue(client, file_server.url("/videos/film.mp4?seconds=20"), tool)
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed"
        wait_until(lambda: made() == (1, 2), timeout=60)


def test_half_an_emoji_in_a_playlists_title_leaves_no_job_running(client, file_server, cut_titles):
    """yt-dlp tells its title with its progress too, which couldn't be saved then, nor that the job
    ended. (yt-dlp can't name a file by one, but gets a playlist from its listing, as dl-ui has
    it.)"""
    job = queue(client, file_server.url("/cut-list"), "ytdlp")
    done = wait_job(client, job["id"], timeout=60)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert (done["status"], done["title"], done["file_count"]) == ("completed", "Videos ?", 2), log


def test_choose_gallery_files_with_the_same_name(client, settings, file_server, monkeypatch):
    # Both pictures on the page are "pic.png"; saved as 1_pic.png and 2_pic.png, they
    # are two files to choose from, each with its size and picture, via the proxy. Each
    # picture is the whole file: the chosen one's, fetched, is its download.
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0, full_images=True)
    )  # (pictures as they're asked for: not ahead)
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    generic = {"enabled": True, "filename": "{num}_{filename}.{extension}"}
    config.write_text(json.dumps({"extractor": {"generic": generic}}))
    # gallery-dl's generic extractor drops the port: the proxy puts it back.
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = f"http://{FAKE_HOST}/gallery.html"
        job = queue(client, page, "gallerydl", proxy=add_proxy(client, proxy), paused=True)
        job = wait_listed(client, job["id"])
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert job["listing"]["state"] == "ready", log
        assert (job["site"], job["title"]) == (FAKE_HOST, "gallery.html")  # the page's folder
        items = client.get(f"/api/jobs/{job['id']}/items").json()
        assert [(i["name"], i["size"]) for i in items] == [
            ("1_pic.png", len(picture("red"))),
            ("2_pic.png", len(picture("blue"))),
        ]
        res = client.get(f"/api/jobs/{job['id']}/items/1/thumb?v={items[1]['thumb']}")
        assert res.status_code == 200, log
        with Image.open(io.BytesIO(res.content)) as image:
            assert image.convert("RGB").getpixel((5, 5))[2] > 200  # blue
        assert sorted(p.name for p in settings.download_dir.rglob("*.png")) == ["2_pic.png"]
        assert client.get(f"/api/jobs/{job['id']}").json()["listing"]["done"] == 1
        blue = [m for m, path, _ in file_server.requests if path == "/pics/blue/pic.png"]

        # The other one, chosen, is gallery-dl's to download; the first isn't fetched again.
        client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1]})
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
        assert sorted(p.name for p in settings.download_dir.rglob("*.png")) == [
            "1_pic.png",
            "2_pic.png",
        ]
        assert done["listing"]["done"] == 2
        assert done["stats"]["downloading"] == [items[0]["key"]]  # the file it was on
        assert [m for m, path, _ in file_server.requests if path == "/pics/blue/pic.png"] == blue
        assert ("domain", FAKE_HOST, 80) in proxy.connections


def test_a_downloaded_file_deleted_from_disk_can_be_had_again(client, settings, file_server):
    """A file deleted (or moved away) since it was downloaded isn't downloaded anymore once
    the file picker looks: it can be chosen, and comes again; others stay as they were."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    generic = {"enabled": True, "filename": "{num}_{filename}.{extension}"}
    config.write_text(json.dumps({"extractor": {"generic": generic}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = f"http://{FAKE_HOST}/gallery.html"
        job = queue(client, page, "gallerydl", proxy=add_proxy(client, proxy), paused=True)
        wait_listed(client, job["id"])
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert done["listing"]["done"] == 2, client.get(f"/api/jobs/{job['id']}/log").text
        first = next(settings.download_dir.rglob("1_pic.png"))
        first.unlink()
        items = client.get(f"/api/jobs/{job['id']}/items?check=true").json()
        assert [(i["done"], i["selected"]) for i in items] == [(False, False), (True, True)]
        assert client.get(f"/api/jobs/{job['id']}").json()["listing"]["done"] == 1
        res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0]})
        assert res.json()["status"] == "paused"  # re-opened for it
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert first.read_bytes() == picture("red")
        assert done["listing"]["done"] == 2
        # A share that isn't mounted (an empty folder) has every file seem gone: none is taken so
        away = settings.download_dir.with_name("away")
        settings.download_dir.rename(away)
        settings.download_dir.mkdir()
        items = client.get(f"/api/jobs/{job['id']}/items?check=true").json()
        assert [i["done"] for i in items] == [True, True]


def test_files_moved_by_post_processing_stay_downloaded(client, settings, file_server, monkeypatch):
    """Files a tool's own post-processing moves away (--exec in its config) are downloaded,
    as it said, though not where it said: never downloaded again, nor taken for deleted, however
    long the move takes (to another drive, say), and however late what it says is read (on a busy
    machine: its record of each file, which it writes itself, comes first). (Within the
    downloads: the tools' jail writes nowhere else.)"""
    real = runs.run_process

    async def late(*args, on_line, **kwargs):  # (each line read a while after it's said)
        async def read(line: str, stream: str) -> None:
            await asyncio.sleep(0.05)
            await on_line(line, stream)

        return await real(*args, on_line=read, **kwargs)

    monkeypatch.setattr(runs, "run_process", late)
    elsewhere = settings.download_dir / "library"
    elsewhere.mkdir()
    config = settings.config_dir / "yt-dlp" / "config"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'--exec "sleep 1; mv -t {elsewhere}"\n')
    body = {"url": file_server.url("/feed.xml"), "tool": "ytdlp", "paused": True}
    job = wait_listed(
        client, client.post("/api/jobs", json={**body, "options": NO_EMBED}).json()[0]["id"]
    )
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1]})
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert sorted(p.name for p in elsewhere.iterdir()) == [
        "Episode 1 [ep1].mp4",
        "Episode 2 [ep2].mp4",
    ]
    assert [p.parent for p in settings.download_dir.rglob("*.mp4")] == [elsewhere] * 2
    assert done["listing"]["done"] == 2
    items = client.get(f"/api/jobs/{job['id']}/items?check=true").json()
    assert [i["done"] for i in items] == [True, True, False]  # (not taken for deleted)
    # Chosen as well, the third comes alone: the others aren't downloaded again
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1, 2]})
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["listing"]["done"] == 3
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert log.count("[download] Destination:") == 3, log


def test_a_file_is_counted_done_as_its_tool_goes_on_to_the_next(client, file_server):
    """Once it's said to be on the next file, before that one's saved."""
    body = {"url": file_server.url("/feed.xml?held=2"), "tool": "ytdlp", "paused": True}
    job = wait_listed(
        client, client.post("/api/jobs", json={**body, "options": NO_EMBED}).json()[0]["id"]
    )
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1]})
    client.post(f"/api/jobs/{job['id']}/resume")
    wait_until(lambda: client.get(f"/api/jobs/{job['id']}").json()["listing"]["done"] == 1)
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "running"  # (the next, held)
    file_server.held.set()
    done = wait_job(client, job["id"], timeout=60)
    assert (done["status"], done["listing"]["done"]) == ("completed", 2)


def test_a_gallery_with_a_removed_picture(client, settings, file_server):
    """The other picture is downloaded, and the job failed, for the removed one alone; listed, it
    shows as gone, and isn't tried again."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    generic = {"enabled": True, "filename": "{num}_{filename}.{extension}"}
    config.write_text(json.dumps({"extractor": {"generic": generic}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = f"http://{FAKE_HOST}/gallery.html?gone=1"
        job = queue(client, page, "gallerydl", proxy=add_proxy(client, proxy))
        done = wait_job(client, job["id"], timeout=60)
        failed = ("failed", None, None)  # (no error of its own, nor a retry to come)
        assert (done["status"], done["error"], done["retry_at"]) == failed, done
        assert done["stats"]["files_gone"] == 1
        assert [p.name for p in settings.download_dir.rglob("*.png")] == ["1_pic.png"]
        client.post(f"/api/jobs/{job['id']}/list")
        assert wait_listed(client, job["id"], looked_up=False)["listing"]["gone"] == 1
        items = client.get(f"/api/jobs/{job['id']}/items").json()
        assert [(i["name"], i["done"], i["gone"]) for i in items] == [
            ("1_pic.png", True, None),
            ("2_pic.png", False, "404 Not Found"),  # (listed first, as its site has it)
        ]


def test_how_far_a_gallery_file_is(client, settings, file_server):
    """gallery-dl prints nothing while it downloads a file: its partial file is measured."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = f"http://{FAKE_HOST}/gallery.html?slow=1"
        job = queue(client, page, "gallerydl", proxy=add_proxy(client, proxy), paused=True)
        job = wait_listed(client, job["id"])
        sizes = [i["size"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
        assert sizes == [1_000_000, 1_000_000], client.get(f"/api/jobs/{job['id']}/log").text
        client.post(f"/api/jobs/{job['id']}/resume")

        def now() -> dict:
            return client.get(f"/api/jobs/{job['id']}").json()

        deadline = time.monotonic() + 20
        while not 0 < (running := now())["stats"].get("file_bytes", 0) < 1_000_000:  # under way
            assert time.monotonic() < deadline, running
            time.sleep(0.2)
        stats = running["stats"]
        assert stats["file_size"] == 1_000_000  # as listed
        # And so the job, of both files, though gallery-dl says nothing until one is done
        assert (stats["bytes_done"], stats["bytes_total"]) == (stats["file_bytes"], 2_000_000)
        assert running["progress"] == round(100 * stats["file_bytes"] / 2_000_000, 1)
        client.post(f"/api/jobs/{job['id']}/cancel")
        wait_job(client, job["id"])


def probe(clip: bytes, tmp_path: Path) -> dict:
    """A clip's codec, height and length, as ffprobe reads them."""
    path = tmp_path / "clip.mp4"
    path.write_bytes(clip)
    entries = ["-show_entries", "stream=codec_name,height:format=duration"]
    out = subprocess.run(
        ["ffprobe", "-v", "error", *entries, "-of", "json", str(path)],
        capture_output=True,
        check=True,
    )
    info = json.loads(out.stdout)
    stream = info["streams"][0]
    return {
        "codec": stream["codec_name"],
        "height": stream["height"],
        "seconds": round(float(info["format"]["duration"])),
    }


def test_previews_of_a_gallerys_video(client, settings, file_server, tmp_path):
    """A listed video's clips are cut from across it, as its job fetches files: through its
    proxy (FFmpeg reads the video from dl-ui's relay). The first files' first clips are there
    before they're asked for (not the gallery's picture, the file itself: that would download
    it)."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = f"http://{FAKE_HOST}/gallery.html?video=1"
        job = queue(client, page, "gallerydl", proxy=add_proxy(client, proxy), paused=True)
        job = wait_listed(client, job["id"])
        files = client.get(f"/api/jobs/{job['id']}/items").json()
        video = next(item for item in files if item["name"].endswith(".mp4"))
        assert video["preview"] and not any(i["preview"] for i in files if i is not video)
        folder = settings.cache_dir / job["id"]  # with the downloads, hidden
        for _ in range(300):  # fetched as it was listed
            if (folder / "previews" / f"{video['preview']}-0.mp4").exists():
                break
            time.sleep(0.1)
        log = client.get(f"/api/jobs/{job['id']}/log").text
        # The video's frame thumbnail is prefetched; the image (whole file) is not downloaded.
        assert [p.name for p in (folder / "thumbs").glob("*.webp")] == [f"{video['thumb']}.webp"], (
            log
        )
        assert (folder / "previews" / f"{video['preview']}-0.mp4").exists(), log

        items = f"/api/jobs/{job['id']}/items"

        def cut() -> list[list[int]]:  # each file's clips cut so far
            return [item["clips"] for item in client.get(items).json()]

        assert cut() == [[0] if item is video else [] for item in files]  # (the first, ahead)
        clips = [client.get(f"{items}/{video['idx']}/preview/{n}") for n in range(5)]
        assert [res.headers["content-type"] for res in clips] == ["video/mp4"] * 5
        assert len({res.content for res in clips}) == 5  # from five places in it
        assert cut() == [[0, 1, 2, 3, 4] if item is video else [] for item in files]
        sized = [r for r in file_server.requests if r[2].get("Range") == "bytes=0-0"]
        assert len(sized) == 1  # how big it is: asked once, for all of its clips
        # The rest as a page's video is played: from a place in it, on and on
        parts = [h for *_, h in file_server.requests if h.get("Range", "bytes=0-0") != "bytes=0-0"]
        # (its start for its picture, maybe, and once for all of its clips)
        assert 1 <= [h["Range"] for h in parts].count("bytes=0-") <= 2
        assert all(re.fullmatch(r"bytes=\d+-", h["Range"]) for h in parts)
        assert all(h["Accept"].startswith("video/") for h in parts)
        assert probe(clips[1].content, tmp_path) == {"codec": "h264", "height": 240, "seconds": 2}
        assert client.get(f"{items}/{video['idx']}/preview/5").status_code == 422  # five
        picture = next(i for i in files if i is not video)
        assert client.get(f"{items}/{picture['idx']}/preview/0").status_code == 404
        assert ("domain", FAKE_HOST, 80) in proxy.connections


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_a_downloaded_videos_clips_are_cut_from_the_file(client, settings, file_server, tool):
    """Once a video is downloaded, its clips are cut from the file: nothing is fetched."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = "gallery.html?video=1" if tool == "gallerydl" else "feed.xml?video=1"
        url, proxy_id = f"http://{FAKE_HOST}/{page}", add_proxy(client, proxy)
        job = wait_listed(client, queue(client, url, tool, proxy=proxy_id, paused=True)["id"])
        items = f"/api/jobs/{job['id']}/items"
        video = next(item for item in client.get(items).json() if item["preview"])
        client.put(items, json={"selected": [video["idx"]]})
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed"
        wait_tasks(client)  # (those cut ahead of time, under way, finish)
        for clip in (settings.cache_dir / job["id"]).glob("previews/*"):
            clip.unlink()  # any cut ahead of time: cut again now
        sent = len(file_server.requests)
        clips = [client.get(f"{items}/{video['idx']}/preview/{n}") for n in range(5)]
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert [res.status_code for res in clips] == [200] * 5, log
        assert len({res.content for res in clips}) == 5  # from across it
        assert file_server.requests[sent:] == []


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_a_downloaded_files_picture_is_made_from_the_file(client, settings, file_server, tool):
    """Once a file is downloaded, its picture is made from the file itself (a picture's from
    it, a video's from a frame of it): nothing is fetched, whatever its site has."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = "gallery.html?video=1" if tool == "gallerydl" else "feed.xml?video=1"
        url, proxy_id = f"http://{FAKE_HOST}/{page}", add_proxy(client, proxy)
        job = wait_listed(client, queue(client, url, tool, proxy=proxy_id, paused=True)["id"])
        items = f"/api/jobs/{job['id']}/items"
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed"
        wait_tasks(client)  # (those fetched ahead of time, under way, finish)
        for kept in (settings.cache_dir / job["id"]).glob("thumbs/*"):
            kept.unlink()  # any fetched ahead of time: made now
        files = client.get(items).json()
        assert files and all(f["done"] and f["thumb"] and not f["pictured"] for f in files)
        sent = len(file_server.requests)
        pictures = [client.get(f"{items}/{f['idx']}/thumb?v={f['thumb']}") for f in files]
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert [res.status_code for res in pictures] == [200] * len(files), log
        assert file_server.requests[sent:] == []
        assert all(f["pictured"] for f in client.get(items).json())


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_downloaded_files_play_from_disk(client, settings, file_server, tool):
    """Once downloaded, a gallery's pictures and video, and a feed's episodes, play as they are
    on disk (a video in parts, as they're asked for): nothing is fetched."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"extractor": {"generic": {"enabled": True}}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = "gallery.html?video=1" if tool == "gallerydl" else "feed.xml?video=1"
        url, proxy_id = f"http://{FAKE_HOST}/{page}", add_proxy(client, proxy)
        job = wait_listed(client, queue(client, url, tool, proxy=proxy_id, paused=True)["id"])
        items = f"/api/jobs/{job['id']}/items"
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed"
        wait_tasks(client)  # (pictures and clips fetched ahead of time, under way, finish)
        files = client.get(items).json()
        sent = len(file_server.requests)
        played = [client.get(f"{items}/{f['idx']}/file") for f in files]
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert [res.status_code for res in played] == [200] * len(files), log
        assert [len(res.content) for res in played] == [f["size"] for f in files]
        kinds = {res.headers["content-type"] for res in played}
        assert kinds == ({"image/png", "video/mp4"} if tool == "gallerydl" else {"video/mp4"})
        video = [
            f
            for f, res in zip(files, played, strict=True)
            if "video" in res.headers["content-type"]
        ]
        part = client.get(f"{items}/{video[0]['idx']}/file", headers={"Range": "bytes=0-9"})
        assert (part.status_code, len(part.content)) == (206, 10)
        assert file_server.requests[sent:] == []


def forget_listing(client: TestClient, job_id: str) -> None:
    """A job's listing gone, as an older dl-ui's jobs have none (its files weren't listed first),
    with nothing under way for it, as when dl-ui starts (its sizes found after its run, its
    pictures and clips would be fetched ahead of time meanwhile)."""
    services = client.app.state.services
    client.portal.call(services.manager.listings.stop, job_id)
    client.portal.call(services.store.set_listing, job_id, None)
    client.portal.call(services.store.save_items, job_id, [])


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_a_finished_download_lists_its_files_from_disk(client, settings, file_server, tool):
    """A finished download not listed (one from before dl-ui listed files first, or whose
    listing failed: here, one forgotten) has its files listed from disk, at once: nothing is
    fetched, nor is its profile needed (deleted since). Those downloaded are as big as they are,
    and the one the site no longer had is unavailable. Listed from the site again (⟳), they're
    the same files: none new (a feed's episodes, known by their links), those downloaded named
    as they were."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    generic = {"enabled": True, "filename": "{num}_{filename}.{extension}"}  # (pics alike)
    config.write_text(json.dumps({"extractor": {"generic": generic}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page = "gallery.html?video=1&gone=1" if tool == "gallerydl" else "feed.xml?video=1"
        url, proxy_id = f"http://{FAKE_HOST}/{page}", add_proxy(client, proxy)
        job = queue(client, url, tool, proxy=proxy_id)
        done = wait_job(client, job["id"], timeout=60)
        log = client.get(f"/api/jobs/{job['id']}/log").text
        gone = 1 if tool == "gallerydl" else 0
        assert done["status"] == ("failed" if gone else "completed"), log
        assert done["stats"].get("files_gone", 0) == gone, log
        forget_listing(client, job["id"])
        assert client.delete(f"/api/proxies/{proxy_id}").status_code == 204
        sent, items = len(file_server.requests), f"/api/jobs/{job['id']}/items"
        client.post(f"/api/jobs/{job['id']}/list")
        listing = wait_listed(client, job["id"])["listing"]
        assert file_server.requests[sent:] == []
        assert (listing["total"], listing["done"], listing["gone"]) == (3, 3 - gone, gone), listing
        files = client.get(items).json()
        downloaded = {f["key"]: f["name"] for f in files if f["done"]}
        for f in files:
            if f["done"]:
                res = client.get(f"{items}/{f['idx']}/file")
                assert res.status_code == 200 and len(res.content) == f["size"], f
            else:
                assert f["gone"], f
        assert listing["size"] == listing["done_size"] == sum(f["size"] for f in files if f["done"])
        add_proxy(client, proxy)  # (the same name: its id again)
        again = refresh_listing(client, job["id"], listing)
        log = client.get(f"/api/jobs/{job['id']}/log").text
        keys = [(f["key"], f["name"], f["done"], f["gone"]) for f in client.get(items).json()]
        assert (again["total"], again["new"]) == (3, 0), f"{keys}"
        files = client.get(items).json()
        assert {f["key"]: f["name"] for f in files if f["done"]} == downloaded


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_a_job_listed_from_disk_retries_its_unavailable_files(client, settings, file_server, tool):
    """Listed from disk, a job has its unavailable file too: a retry tries it again (still gone,
    it's unavailable again)."""
    config = settings.config_dir / "gallery-dl" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    generic = {"enabled": True, "filename": "{num}_{filename}.{extension}"}  # (pics alike)
    config.write_text(json.dumps({"extractor": {"generic": generic}}))
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        page, gone = ("gallery.html?gone=1", "/pics/blue/pic.png")
        if tool == "ytdlp":
            page, gone = ("feed.xml?video=1&gone=2", "/videos/ep2.mp4")
        url, proxy_id = f"http://{FAKE_HOST}/{page}", add_proxy(client, proxy)
        job = queue(client, url, tool, proxy=proxy_id)
        done = wait_job(client, job["id"], timeout=60)
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert done["status"] == "failed", log
        assert done["listing"]["gone"] == 1, log  # (listed first: a feed's videos by their links)
        forget_listing(client, job["id"])  # (listed from disk, then)
        client.post(f"/api/jobs/{job['id']}/list")
        listing = wait_listed(client, job["id"])["listing"]
        assert (listing["total"] - listing["done"], listing["gone"]) == (1, 1), listing
        sent = len(file_server.requests)
        assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
        done = wait_job(client, job["id"], timeout=60)
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert done["status"] == "failed", log
        assert any(path.startswith(gone) for _, path, _ in file_server.requests[sent:]), log
        assert (done["listing"]["gone"], done["stats"]["files_gone"]) == (1, 1), log


def test_a_curl_download_is_listed_as_it_comes(client, settings, file_server, monkeypatch):
    """A curl download's one file is listed as it comes (nothing is run), and plays as far as it's
    there; saved, it's the same file, downloaded, as big as it is, and plays as it is. However
    slow it came (here, every file is too slow), it's all there is to it: nothing's left out for
    now. There's nothing to look for again. Added paused, it isn't listed (nothing's there yet);
    retried, its listing goes, to come again with its file, its picture and clips made from it."""
    monkeypatch.setattr(progress, "TRICKLE_TIME", 1.0)
    monkeypatch.setattr(progress, "TRICKLE_RATE", 10**9)
    look = writing.Writing.look

    async def looking(self) -> None:  # (curl says where it saves it just then: it's on it after)
        await look(self)
        run = self.run
        await asyncio.to_thread(
            wait_until, lambda: run.state.stats.get("partial") or not run.tool_running
        )

    monkeypatch.setattr(writing.Writing, "look", looking)
    link = "/videos/clip.mp4?seconds=4&rate=20000&pause=60000"  # (its end comes once it's let)
    whole, job = video(4), queue(client, file_server.url(link), "curl", paused=True)
    assert job["listing"] is None  # (not as other tools' are, added paused)
    client.post(f"/api/jobs/{job['id']}/resume")
    coming = wait_listed(client, job["id"], looked_up=False)
    assert coming["status"] == "running" and coming["stats"]["downloading"] == [job["url"]]
    items = f"/api/jobs/{job['id']}/items"
    [item] = client.get(items).json()
    assert (item["name"], item["done"]) == ("clip.mp4", False)
    half = client.get(f"{items}/{item['idx']}/file")
    assert (half.status_code, half.headers["cache-control"]) == (200, "no-store")
    assert 0 < len(half.content) < len(whole) and whole.startswith(half.content)
    in_folder = client.head("/api/files/127.0.0.1/clip.mp4")  # (there's more to come)
    assert in_folder.headers["cache-control"] == "no-store"
    file_server.held.set()
    done = wait_job(client, job["id"])
    assert (done["status"], done["attempts"], done["listing"]["done"]) == ("completed", 1, 1), done
    assert "under 10 KB/s" not in client.get(f"/api/jobs/{job['id']}/log").text
    [saved] = client.get(items).json()  # (the same: a file picker playing it goes on with it)
    assert (saved["idx"], saved["done"], saved["size"]) == (item["idx"], True, len(whole))
    res = client.get(f"{items}/{item['idx']}/file")
    assert (res.status_code, res.headers["content-type"], res.content) == (200, "video/mp4", whole)
    in_folder = client.head("/api/files/127.0.0.1/clip.mp4")
    assert in_folder.headers["cache-control"] == "private, no-cache"
    assert client.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": 6}).status_code == 409
    assert client.post(f"/api/jobs/{job['id']}/refresh").status_code == 409
    retried = client.post(f"/api/jobs/{job['id']}/retry").json()
    assert retried["listing"] is None and client.get(items).json() == []
    assert wait_job(client, job["id"])["status"] == "completed"
    client.post(f"/api/jobs/{job['id']}/list")
    assert wait_listed(client, job["id"])["listing"]["done"] == 1
    [item] = client.get(items).json()
    assert item["thumb"] and item["preview"]  # made from the file, a video's
    assert client.get(f"{items}/{item['idx']}/thumb?v={item['thumb']}").status_code == 200


def test_a_download_of_one_file_deleted_as_it_comes_is_cancelled(client, settings, file_server):
    """Its file deleted from its file picker as it comes: in the trash, and the download is
    cancelled, as there's nothing else for it to download."""
    job = queue(client, file_server.url("/files/big.bin?size=400000&rate=40000"), "curl")
    wait_listed(client, job["id"], looked_up=False)
    [item] = client.get(f"/api/jobs/{job['id']}/items").json()
    assert client.delete(f"/api/jobs/{job['id']}/items/{item['idx']}/file").status_code == 200
    assert wait_job(client, job["id"])["status"] == "cancelled"
    assert client.get("/api/trash").json()["count"] == 1


async def test_a_clip_from_past_a_videos_end_is_none(file_server, tmp_path):
    """A video can be shorter than its site says: past its end, there's no clip."""
    url = file_server.url("/videos/short.mp4?seconds=4")
    assert await previews.cut(url, 1, tmp_path / "in.mp4", tmp_path, tmp_path)
    assert not await previews.cut(url, 9, tmp_path / "past.mp4", tmp_path, tmp_path)
    assert not (tmp_path / "past.mp4").exists()


async def test_what_a_clip_needs_is_fetched_once_before_its_cut(file_server, tmp_path, monkeypatch):
    """What a clip needs of a video is fetched before FFmpeg works on it (as it works, it reads on:
    on a fast line, several times as much), each part asked for once; and the video's start, which
    FFmpeg reads whichever the clip, once for all of its clips, till another video's are cut."""
    # (each part it seeks to asked for, as below)
    monkeypatch.setattr(previews, "_ONLY", [*previews._ONLY, "-short_seek_size", "1"])
    relay = previews.Relay()
    local = sandbox.Direct(frozenset({"127.0.0.1"}))
    ctx = RunContext("https://a.b/c", tmp_path, tmp_path, tmp_path, proxy=None, reach=local)
    link = file_server.url("/videos/v.mp4?seconds=60&rate=2000000")
    one, another = previews.Media(link, duration=60), previews.Media(link, duration=60)

    def parts(since: int) -> list[str]:
        ranges = [headers.get("Range") for *_, headers in file_server.requests[since:]]
        return [part for part in ranges if part != "bytes=0-0"]  # (but how big it is)

    async def clip(media: previews.Media, n: int) -> list[str]:
        """The parts asked for, for a clip."""
        asked = len(file_server.requests)
        at = previews.starts(60)[n]
        async with relay.serving(media, ctx) as url:
            await relay.fetched(url, at, tmp_path)
            needed, fetched = parts(asked), len(file_server.requests)
            ends = {f"bytes={part.stop}-" for part in relay._files[url.rpartition("/")[2]].parts}
            assert await previews.cut(url, at, tmp_path / f"{n}.mp4", tmp_path, tmp_path)
            # (nothing again; at most on: FFmpeg reads on to what's a few KB ahead, or asks for it)
            assert set(parts(fetched)) <= ends
        return needed

    await relay.start()
    try:
        first = await clip(one, 0)
        assert first[0] == "bytes=0-" and len(first) <= 2
        for n in range(1, 5):
            assert "bytes=0-" not in (asked := await clip(one, n)) and len(asked) <= 1
        assert (await clip(another, 0))[0] == "bytes=0-"
        assert (await clip(one, 0))[0] == "bytes=0-"  # (the last video's alone is kept)
    finally:
        relay.stop()


async def test_the_relay_says_what_the_videos_server_answered(file_server, tmp_path, monkeypatch):
    """When a video's server turns the relay down, the error says what it answered, not what
    FFmpeg made of the relay's answer (a "5XX"): asked how big the video is, or later, for a
    part FFmpeg seeks to (which isn't taken for a clip from past its end, for none). One
    that sends all of a video when asked for a part isn't downloaded to find out."""
    # FFmpeg asks for the part it seeks to, rather than reading on to it, as it does by default
    # when the part is within the connection's TCP window (whose size depends on the machine)
    monkeypatch.setattr(previews, "_ONLY", [*previews._ONLY, "-short_seek_size", "1"])
    monkeypatch.setattr(previews._Part, "add", lambda *_: None)  # (nor any of it kept)
    relay = previews.Relay()
    local = sandbox.Direct(frozenset({"127.0.0.1"}))  # (its server: a site, standing in)
    ctx = RunContext("https://a.b/c", tmp_path, tmp_path, tmp_path, proxy=None, reach=local)
    await relay.start()
    try:
        refused = previews.Media(file_server.url("/videos/v.mp4?status=429"))
        with pytest.raises(OSError, match=r"^the video server returned 429 Too Many Requests$"):
            async with relay.serving(refused, ctx):
                pass
        expired = previews.Media(file_server.url("/videos/v.mp4?status=403"))
        with pytest.raises(previews.Refused, match=r"returned 403 Forbidden$") as answered:
            async with relay.serving(expired, ctx):
                pass
        assert answered.value.stale  # (its link may have expired: not so for a 429)
        quarter = len(video(20)) // 4  # the index is before it, 10 s past it
        seeking = previews.Media(file_server.url(f"/videos/v.mp4?seconds=20&refuse={quarter}"))
        with pytest.raises(OSError, match=r"^the video server returned 429 Too Many Requests$"):
            async with relay.serving(seeking, ctx) as url:
                await previews.cut(url, 10, tmp_path / "clip.mp4", tmp_path, tmp_path)
        assert seeking.size == len(video(20))  # (it said how big the video is)
        # FFmpeg making nothing of a part that didn't come, and saying nothing (as if the video
        # ended there): the relay says what came of it, rather than none
        with pytest.raises(previews.Refused, match=r"returned 429 Too Many Requests$") as later:
            async with relay.serving(seeking, ctx) as url:
                with contextlib.suppress(OSError):  # (as if FFmpeg said nothing)
                    await previews.cut(url, 10, tmp_path / "clip.mp4", tmp_path, tmp_path)
                relay.check(url)
        assert later.value.status == 429 and not later.value.stale  # (for now alone)
        # A page for the video (an error's, a check's), not the video sent whole: for now
        page = previews.Media(file_server.url("/page"))
        with pytest.raises(
            previews.Refused, match=r"a page \(text/html\) instead of the video$"
        ) as it:
            async with relay.serving(page, ctx):
                pass
        assert it.value.stale  # (its link may lead to the video, found again)
        big = "/files/v.mp4?noranges=1&size=50000000&rate=2000000"
        whole, began = previews.Media(file_server.url(big)), time.monotonic()
        with pytest.raises(OSError, match="does not support partial requests"):
            async with relay.serving(whole, ctx):
                pass
        assert time.monotonic() - began < 5  # (all of it would take 25 s)
    finally:
        relay.stop()


async def test_a_part_of_a_video_is_read_till_it_is_enough(file_server, tmp_path):
    """A site's video is asked for from a place in it on, as a page's player does; once the part
    that FFmpeg wants has come, curl is stopped, however much more comes: that's no failure."""
    relay = previews.Relay()
    local = sandbox.Direct(frozenset({"127.0.0.1"}))  # (its server: a site, standing in)
    ctx = RunContext("https://a.b/c", tmp_path, tmp_path, tmp_path, proxy=None, reach=local)
    size = 50_000_000  # (at 4 MB a second)
    media = previews.Media(file_server.url(f"/files/v.mp4?size={size}&rate=4000000"))
    await relay.start()
    try:
        async with relay.serving(media, ctx) as url:
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
            token, began = url.rsplit("/", 1)[1], time.monotonic()
            writer.write(f"GET /{token} HTTP/1.1\r\nRange: bytes=1000-300999\r\n\r\n".encode())
            answer = await asyncio.wait_for(reader.read(), 10)
            head, _, part = answer.partition(b"\r\n\r\n")
            writer.close()
            assert time.monotonic() - began < 5 and b" 206 " in head
            assert part == make_payload("v.mp4", size)[1000:301_000]
            relay.check(url)
    finally:
        relay.stop()
    assert [h["Range"] for *_, h in file_server.requests] == ["bytes=0-0", "bytes=1000-"]


async def test_a_videos_headers_stay_off_curls_command_line(file_server, tmp_path, monkeypatch):
    """Its fetches send the headers the video needs from a file in memory of their own: a
    command line is any process's to read (another job's tools' too)."""
    started = []
    spawn = sandbox.spawn

    async def spawned(argv, jail, **kwargs):
        started.append([str(arg) for arg in argv])
        return await spawn(argv, jail, **kwargs)

    monkeypatch.setattr(sandbox, "spawn", spawned)
    relay = previews.Relay()
    local = sandbox.Direct(frozenset({"127.0.0.1"}))  # (its server: a site, standing in)
    ctx = RunContext("https://a.b/c", tmp_path, tmp_path, tmp_path, proxy=None, reach=local)
    token = 'a "s3cret" \\ token'
    media = previews.Media(file_server.url("/videos/v.mp4?seconds=4"), headers={"X-Token": token})
    await relay.start()
    try:
        async with relay.serving(media, ctx):
            pass
    finally:
        relay.stop()
    assert started and not [argv for argv in started if any("s3cret" in arg for arg in argv)]
    sent = [headers for _, path, headers in file_server.requests if path.startswith("/videos/")]
    assert sent and sent[0]["X-Token"] == token


def test_previews_of_a_feeds_videos(client, file_server, tmp_path):
    """yt-dlp finds an episode's video for its clips, then the relay fetches it."""
    body = {"url": file_server.url("/feed.xml?video=1"), "tool": "ytdlp", "paused": True}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    episode = client.get(f"/api/jobs/{job['id']}/items").json()[1]
    res = client.get(f"/api/jobs/{job['id']}/items/{episode['idx']}/preview/3")
    assert res.status_code == 200, client.get(f"/api/jobs/{job['id']}/log").text
    assert probe(res.content, tmp_path)["seconds"] == 2


def test_a_video_streamed_in_parts_alone_has_its_clips_later(client, file_server):
    """yt-dlp finding a video streamed in parts alone (HLS), as its site may have it for now:
    its clips are for later (503, asked again after a while), not none, and it's listed with
    them; one of its sound alone has none, for good."""
    for page, status in (("/streamed.html", 503), ("/streamed.html?sound=1", 404)):
        body = {"url": file_server.url(page), "tool": "ytdlp", "paused": True}
        job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
        items = f"/api/jobs/{job['id']}/items"
        res = client.get(f"{items}/0/preview/0")
        assert res.status_code == status, client.get(f"/api/jobs/{job['id']}/log").text
        if status == 503:
            assert 0 < int(res.headers["Retry-After"]) <= 600
        assert bool(client.get(items).json()[0]["preview"]) == (status == 503)


def test_a_video_whose_server_cant_send_a_part_has_no_clips(client, file_server):
    """FFmpeg can't seek in it: it has no clips, for good (not tried again and again)."""
    body = {"url": file_server.url("/feed.xml?video=1&noranges=1"), "tool": "ytdlp"}
    job = wait_listed(
        client, client.post("/api/jobs", json={**body, "paused": True}).json()[0]["id"]
    )
    items = f"/api/jobs/{job['id']}/items"
    episode = client.get(items).json()[1]
    assert episode["preview"]
    res = client.get(f"{items}/{episode['idx']}/preview/0")
    assert res.status_code == 404, client.get(f"/api/jobs/{job['id']}/log").text
    # Its first clip, cut ahead of time, may have asked how big the video is meanwhile: once
    # that's done too, nothing more is asked.
    deadline = time.monotonic() + 30
    while client.get("/api/tasks").json() and time.monotonic() < deadline:
        time.sleep(0.1)
    sent = len(file_server.requests)
    assert client.get(f"{items}/{episode['idx']}/preview/1").status_code == 404
    assert file_server.requests[sent:] == []  # not asked again
    assert client.get(items).json()[1]["preview"] is None


def test_a_feed_with_a_missing_episode(client, file_server):
    body = {
        "url": file_server.url("/feed.xml?gone=2"),
        "tool": "ytdlp",
        "paused": True,
        "options": NO_EMBED,
    }
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "failed", client.get(f"/api/jobs/{job['id']}/log").text
    assert (done["listing"]["done"], done["stats"]["files_gone"]) == (2, 1)
    assert done["listing"]["gone"] == 1  # (listed by its link: yt-dlp names it by an id)


def test_gallery_file_gone_fails_for_good(client, file_server):
    job = queue(client, file_server.url("/files/gone.jpg?status=404"), "gallerydl")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "failed", done  # not retried: gallery-dl's cause is kept
    assert done["error"].endswith(
        f"'404 Not Found' for '{file_server.url('/files/gone.jpg')}?status=404'"
    )


@pytest.mark.parametrize("made", [True, False])
def test_a_folder_made_by_another_run_at_once(client, settings, file_server, monkeypatch, made):
    """gallery-dl gives up on a file whose folder another run of it makes as it's about to (here, a
    link to nowhere has its name: the folder it is by the next run, or never): the file is tried
    again at once, but once, then in a minute, as any."""
    folder, finish = settings.download_dir / "directlink", GalleryDl.finish

    def finished(*args):
        if made and folder.is_symlink():
            folder.unlink()
            folder.mkdir()
        return finish(*args)

    monkeypatch.setattr(GalleryDl, "finish", finished)
    folder.symlink_to("nowhere")
    job = queue(client, file_server.url("/files/pic.jpg?size=3000"), "gallerydl")
    for _ in range(300):
        done = client.get(f"/api/jobs/{job['id']}").json()
        if done["status"] == "completed" or done["retry_at"]:
            break
        time.sleep(0.1)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert done["status"] == ("completed" if made else "queued"), log
    assert done["attempts"] == 1 and log.count("=== Attempt 1 ") == 2, log


@pytest.mark.parametrize("tool", ["curl", "ytdlp", "gallerydl"])
def test_connection_breaks_off(client, settings, file_server, tool):
    name = {"curl": "cut.bin", "ytdlp": "cut.mp4", "gallerydl": "cut.jpg"}[tool]
    job = queue(client, file_server.url(f"/files/{name}?size=3000000&drop=1000000"), tool)
    for _ in range(600):
        done = client.get(f"/api/jobs/{job['id']}").json()
        if done["status"] == "completed" or done["retry_at"]:
            break
        time.sleep(0.1)
    if done["retry_at"]:  # curl gives up on a broken transfer; retried, it resumes
        assert tool == "curl"
        client.post(f"/api/jobs/{job['id']}/retry")
        done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    saved = [p for p in settings.download_dir.rglob("*cut*") if p.is_file()]
    assert len(saved) == 1 and saved[0].read_bytes() == make_payload(name, 3_000_000)


@pytest.mark.parametrize("tool", ["curl", "ytdlp", "gallerydl"])
def test_names_too_long_for_the_file_system(client, settings, file_server, tool):
    stem = "日本語のとても長いタイトル" * 12  # 468 bytes; file systems allow 255
    ext = {"curl": "bin", "ytdlp": "mp4", "gallerydl": "jpg"}[tool]
    job = queue(client, file_server.url(f"/files/{quote(stem)}.{ext}?size=1000"), tool)
    done = wait_job(client, job["id"], timeout=60)
    if tool == "gallerydl":  # it can't shorten names: this fails for good, with the cause
        assert done["status"] == "failed" and re.search("File ?name too long", done["error"])
        return
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    (saved,) = settings.download_dir.rglob(f"*.{ext}")
    assert stem.startswith(saved.name.split(" [")[0].removesuffix(f".{ext}"))


def test_chosen_entries_without_their_listing_file(client, settings, file_server):
    body = {"url": file_server.url("/feed.xml"), "tool": "ytdlp", "paused": True}
    job = wait_listed(
        client, client.post("/api/jobs", json=body | {"options": NO_EMBED}).json()[0]["id"]
    )
    (settings.jobs_dir / job["id"] / "playlist.json").unlink()  # e.g. /config/jobs cleaned up
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1]})
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert [p.name for p in settings.download_dir.rglob("*.mp4")] == ["ep2 [ep2].mp4"]
    assert done["listing"]["done"] == 1


def test_crash_mid_download_resumes(settings, file_server):
    """Like a container that is killed: the server and its tools die at once."""
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k.lower() not in PROXY_ENV}
    env |= {
        "DLUI_CONFIG_DIR": str(settings.config_dir),
        "DLUI_CACHE_DIR": str(settings.cache_dir),
        "DLUI_DOWNLOAD_DIR": str(settings.download_dir),
        "DLUI_AUTH": "none",
        "DLUI_HOST": "127.0.0.1",
        "DLUI_PORT": str(port),
        "DLUI_MIN_FREE_GB": "0",
    }
    base = f"http://127.0.0.1:{port}/api"
    slow = 30  # seconds an answer may take (a server just started, on a busy machine)

    def serve() -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-m", "dlui"], env=env)
        for _ in range(150):
            with contextlib.suppress(httpx2.TransportError):
                if httpx2.get(f"{base}/health", timeout=slow).status_code == 200:
                    return proc
            time.sleep(0.1)
        raise AssertionError("dl-ui did not start")

    url = file_server.url("/files/crash.bin?size=4000000&rate=1000000")
    server = serve()
    try:
        added = httpx2.post(f"{base}/jobs", json={"url": url, "tool": "curl"}, timeout=slow)
        job = added.json()[0]
        for _ in range(100):
            stats = httpx2.get(f"{base}/jobs/{job['id']}", timeout=slow).json()["stats"]
            if stats.get("bytes_done"):
                break
            time.sleep(0.1)
        for pid in [server.pid, *descendants(server.pid)]:
            os.kill(pid, signal.SIGKILL)
        server.wait()
        server = serve()
        for _ in range(300):
            done = httpx2.get(f"{base}/jobs/{job['id']}", timeout=slow).json()
            if done["status"] in ("completed", "failed"):
                break
            time.sleep(0.1)
        assert (done["status"], done["attempts"]) == ("completed", 1)  # not a failed try
    finally:
        server.terminate()
        server.wait(30)
    saved = settings.download_dir / "127.0.0.1" / "crash.bin"
    assert saved.read_bytes() == make_payload("crash.bin", 4_000_000)
    ranges = [h.get("Range") for (_, p, h) in file_server.requests if "crash.bin" in p]
    assert any(r and r != "bytes=0-" for r in ranges), "the second run should resume"


def test_the_server_stops_at_once_with_pages_open(settings):
    """A page's live updates don't hold up stopping (as `docker stop` does): the stream
    ends as stopping begins, with nothing cut off. Reading requests that went well stay out
    of the access log; the others are in it."""
    port = free_port()
    env = {k: v for k, v in os.environ.items() if k.lower() not in PROXY_ENV}
    env |= {
        "DLUI_CONFIG_DIR": str(settings.config_dir),
        "DLUI_CACHE_DIR": str(settings.cache_dir),
        "DLUI_DOWNLOAD_DIR": str(settings.download_dir),
        "DLUI_AUTH": "none",
        "DLUI_HOST": "127.0.0.1",
        "DLUI_PORT": str(port),
    }
    base = f"http://127.0.0.1:{port}/api"
    proc = subprocess.Popen(
        [sys.executable, "-m", "dlui"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # (the access log is on stdout)
        text=True,
    )
    try:
        for _ in range(150):
            with contextlib.suppress(httpx2.TransportError):
                if httpx2.get(f"{base}/health").status_code == 200:
                    break
            time.sleep(0.1)
        httpx2.post(f"{base}/queue/pause")
        with httpx2.stream("GET", f"{base}/events", timeout=10) as stream:
            lines = stream.iter_lines()
            assert next(lines) == "event: state"
            proc.send_signal(signal.SIGTERM)
            list(lines)  # until the stream ends
        proc.wait(10)
    finally:
        proc.kill()
        out = proc.stdout.read()
    # (held up, the server says that its "timeout graceful shutdown" is over)
    assert "Traceback" not in out and "timeout graceful shutdown" not in out, out
    assert '"POST /api/queue/pause' in out
    assert "GET /api/health" not in out and "GET /api/events" not in out, out


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def descendants(pid: int) -> list[int]:
    """The processes under ``pid`` (Linux)."""
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        with contextlib.suppress(OSError, IndexError, ValueError):
            ppid = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
            children.setdefault(ppid, []).append(int(entry.name))
    found, todo = [], [pid]
    while todo:
        kids = children.get(todo.pop(), [])
        found += kids
        todo += kids
    return found
