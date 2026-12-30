"""FTP and FTPS: open-dir lists an FTP server's folders (MLSD, else LIST) and downloads their
files; curl downloads one file (on a hunch where its link doesn't name one: else a folder,
open-dir's); TLS as chosen; through a profile's proxy; against the tests' own FTP server."""

from __future__ import annotations

import calendar
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dlui.downloaders import JobState, RunContext, default_registry
from dlui.downloaders import opendir_run as run
from dlui.downloaders.listed import tag
from dlui.jail import sandbox
from dlui.media import previews
from tests.conftest import refresh_listing, wait_job, wait_listed
from tests.support.servers import FAKE_HOST, FTPS_PEM, FtpServer, HttpProxy, make_payload, video

TREE = {  # what the server has, by path
    "pub/a b.txt": b"hello",
    "pub/big.bin": make_payload("big.bin", 300_000),
    "pub/README": b"read me",
    "pub/ünï.txt": b"utf-8",
    "pub/sub/c.bin": make_payload("c.bin", 1000),
    "pub/sub/deep/d.bin": b"d" * 10,
}
PUB = {path.removeprefix("pub/"): data for path, data in TREE.items()}


@pytest.fixture
def served(tmp_path: Path) -> Path:
    root = tmp_path / "served"
    for path, data in TREE.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return root


def add(client: TestClient, url: str, tool: str = "auto", **body) -> dict:
    res = client.post("/api/jobs", json={"url": url, "tool": tool, "proxy": "direct", **body})
    assert res.status_code == 201, res.text
    return res.json()[0]


def saved(settings, host: str = "127.0.0.1") -> dict[str, bytes]:
    top = settings.download_dir / host / "pub"
    return {str(p.relative_to(top)): p.read_bytes() for p in top.rglob("*") if p.is_file()}


def log(client: TestClient, job: dict) -> str:
    return client.get(f"/api/jobs/{job['id']}/log").text


def test_listings_as_ftp_servers_write_them():
    """MLSD's facts (exact sizes, UTC times), else LIST's lines as ``ls -l`` writes them (with or
    without a group; a time this year, or the last, or a year): files and folders, each once, their
    names as they are; links, devices, the folder and its parent left out; a line of another
    kind's, unread."""
    folder = "ftp://h/pub/"
    mlsd = (
        b"type=cdir;modify=20240101000000; .\r\n"
        b"type=pdir; ..\r\n"
        b"Type=file;Size=12;Modify=20240117100000.123; a b;c.txt\r\n"
        b"type=dir;modify=20240117100000; sub\r\n"
        b"type=OS.unix=slink:/x;size=3; link\r\n"
        b"type=file;size=5;modify=20240117100000; \xe9t\xe9.txt\r\n"  # (Latin-1's)
    )
    when = "2024-01-17T10:00:00+00:00"
    assert run.ftp_listed(folder, mlsd, mlsd=True) == (
        [
            run.Entry("ftp://h/pub/a%20b%3Bc.txt", False, 12, True, when),
            run.Entry("ftp://h/pub/sub/", True, None, False, when),
            run.Entry("ftp://h/pub/%E9t%E9.txt", False, 5, True, when),
        ],
        0,
    )
    ls = (
        b"total 12\r\n"
        b"drwxr-xr-x    2 ftp      ftp          4096 Jan 17  2024 sub\r\n"
        b"-rw-r--r--    1 1000     1000           12 Jan 17 10:00 a b.txt\r\n"
        b"-rw-r--r--    1 1000     1000            7 Jan 09 10:00 new.txt\r\n"
        b"-rw-r--r--    1 owner                    5 Mar  3  2023 two  spaces\r\n"
        b"lrwxrwxrwx    1 ftp      ftp             3 Jan 17  2024 latest -> sub\r\n"
        b"crw-rw-rw-    1 root     root       1,   3 Jan 17  2024 null\r\n"
        b"01-17-24  10:00AM       <DIR>          dos\r\n"
    )
    now = calendar.timegm((2026, 1, 10, 12, 0, 0))  # (Jan 17: last year's, Jan 9: this year's)
    assert run.ftp_listed(folder, ls, mlsd=False, now=now) == (
        [
            run.Entry("ftp://h/pub/sub/", True, None, False, "2024-01-17T00:00:00+00:00"),
            run.Entry("ftp://h/pub/a%20b.txt", False, 12, True, "2025-01-17T10:00:00+00:00"),
            run.Entry("ftp://h/pub/new.txt", False, 7, True, "2026-01-09T10:00:00+00:00"),
            run.Entry("ftp://h/pub/two%20%20spaces", False, 5, True, "2023-03-03T00:00:00+00:00"),
        ],
        1,
    )


def test_auto_takes_ftp_links(client):
    """An FTP folder's link (its slash, or no path): open-dir's, surely; a file's by its name:
    curl's; another: curl's on a hunch, its server asked whether it's a file, else a folder
    (open-dir's). The web's tools turn FTP links down; another scheme isn't a link."""
    reg = default_registry()
    for url, tool, fallback in (
        ("ftp://h/pub/", "opendir", None),
        ("ftps://h", "opendir", None),
        ("ftp://h/pub/a.zip", "curl", None),
        ("ftps://h/pub/README", "curl", "opendir"),
        ("ftp://h/pub/v6.x", "curl", "opendir"),
    ):
        picked = reg.resolve(url)
        found = reg.fallback(url, picked)
        assert (picked.id, found and found["tool"], found and found["folder"]["tool"]) == (
            tool,
            fallback,
            fallback,
        ), url
    for tool in ("ytdlp", "gallerydl"):
        assert reg.get(tool).refuses("ftp://h/pub/x") and not reg.get(tool).score("ftp://h/x")
    res = client.post("/api/jobs", json={"url": "sftp://h/x", "paused": True})
    assert res.status_code == 422 and "Not an http(s) or ftp(s) URL" in res.text


def test_curl_reads_an_ftp_servers_replies(tmp_path):
    """Its replies say where a resumed file starts (350: the bar's of all of it) and that the file
    is coming (150: it can resume); its REST turned down (31), the next try starts over."""
    c = RunContext("ftp://h/f.bin", tmp_path, tmp_path, tmp_path, None)
    state, curl = JobState(), default_registry().get("curl")
    for line in ("350 Restart position accepted (600).", "150 Opening BINARY mode"):
        assert curl.parse_line(line, "out", state, c) is True
    meter = " 25   400   25   100    0     0    100      0  0:00:04  0:00:01  0:00:03    100"
    curl.parse_line(meter, "err", state, c)
    stats = state.stats
    assert (state.progress, stats["bytes_done"], stats["ranges"]) == (70, 700, True)
    curl.parse_line("curl: (31) Couldn't use REST", "err", state, c)
    assert stats["ranges"] is False


@pytest.mark.parametrize("mlsd", [True, False])
def test_an_ftp_servers_folder(client, settings, served, mlsd):
    """Listed (by MLSD, or by LIST where the server doesn't know it), a level at a time, as the
    link's credentials log in; each file by its path, as big as it is; downloaded where it is on
    the server; listed again, nothing new."""
    with FtpServer(served, user="me", password="s3cret", anonymous=False, mlsd=mlsd) as ftp:
        url = ftp.url("/pub/").replace("://", "://me:s3cret@")
        job = add(client, url, paused=True)
        listed = wait_listed(client, job["id"], looked_up=False)
        assert (listed["tool"], listed["title"], listed["listing"]["state"]) == (
            "opendir",
            "pub",
            "ready",
        )
        items = client.get(f"/api/jobs/{job['id']}/items").json()
        assert {i["name"]: i["size"] for i in items} == {n: len(d) for n, d in PUB.items()}
        assert all(i["date"] for i in items)
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", log(client, job)
        assert saved(settings) == PUB
        again = refresh_listing(client, job["id"], done["listing"])
        assert (again["total"], again["done"]) == (len(PUB), len(PUB))
        assert "PASS ***" in ftp.commands and "s3cret" not in log(client, job)
        assert ("LIST" in ftp.commands) != mlsd


@pytest.mark.parametrize("rest", [True, False])
def test_an_ftp_download_carries_on(client, settings, served, rest):
    """A file's part is carried on (REST), or started over where the server can't (curl's 31)."""
    with FtpServer(served, rest=rest) as ftp:
        url = ftp.url("/pub/")
        job = add(client, url, paused=True)
        wait_listed(client, job["id"], looked_up=False)
        part = settings.download_dir / "127.0.0.1" / "pub" / f"big.bin.{tag(url)}.part"
        part.parent.mkdir(parents=True)
        part.write_bytes(PUB["big.bin"][:100_000])
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", log(client, job)
        assert saved(settings) == PUB and "REST 100000" in ftp.commands


def test_a_file_an_ftp_server_no_longer_has(client, settings, served):
    """It's unavailable, and the rest are downloaded."""
    with FtpServer(served) as ftp:
        job = add(client, ftp.url("/pub/sub/"), paused=True)
        wait_listed(client, job["id"], looked_up=False)
        (served / "pub" / "sub" / "c.bin").unlink()
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "failed" and done["error"] is None, log(client, job)
        marks = {
            i["name"]: (i["done"], i["gone"])
            for i in client.get(f"/api/jobs/{job['id']}/items").json()
        }
        why = "Removed or not accessible (FTP 550)"
        assert marks == {"c.bin": (False, why), "deep/d.bin": (True, None)}


@pytest.mark.parametrize("rest", [True, False])
def test_an_ftp_servers_videos_clips_and_frames(client, settings, served, rest, monkeypatch):
    """A listed video's clips, and a frame of it for its picture, come from the server a part at
    a time (REST), as the job's link logs in: nothing of it is downloaded. A server that sends no
    part has none, for good (FFmpeg couldn't seek in it)."""
    # (its index last: FFmpeg goes back for the part it wants, which it asks for anew; a part
    # ahead it may read on to instead, as far as the machine's TCP window, which grows as it reads.
    # And nothing kept of it: else so small a video may all have come with its first part)
    monkeypatch.setattr(previews._Part, "add", lambda *_: None)
    (served / "pub" / "v.mp4").write_bytes(video(20, index_last=True))
    with FtpServer(served, user="me", password="s3cret", anonymous=False, rest=rest) as ftp:
        job = add(client, ftp.url("/pub/").replace("://", "://me:s3cret@"), paused=True)
        wait_listed(client, job["id"], looked_up=False)
        files = client.get(f"/api/jobs/{job['id']}/items").json()
        item = next(file for file in files if file["name"] == "v.mp4")
        assert item["preview"]
        at = f"/api/jobs/{job['id']}/items/{item['idx']}"
        clip = client.get(f"{at}/preview/2")  # (from halfway)
        if not rest:
            assert clip.status_code == 404, clip.text
            return
        assert (clip.status_code, clip.headers["content-type"]) == (200, "video/mp4")
        assert client.get(f"{at}/thumb").status_code == 200
        assert any(c.startswith("REST ") and c != "REST 0" for c in ftp.commands)
        assert not (settings.download_dir / "127.0.0.1" / "pub" / "v.mp4").exists()


def test_curl_takes_an_ftp_servers_file(client, settings, served):
    """A link to a file by its name: curl's; one without its name's extension: curl's on a hunch,
    a file as its server says, or a folder, which open-dir takes over."""
    with FtpServer(served) as ftp:
        jobs = [add(client, ftp.url(f"/pub/{path}")) for path in ("sub/c.bin", "README", "sub")]
        done = [wait_job(client, job["id"], timeout=60) for job in jobs]
        assert [(d["status"], d["tool"], d["title"]) for d in done] == [
            ("completed", "curl", "c.bin"),
            ("completed", "curl", "README"),
            ("completed", "opendir", "sub"),
        ], [log(client, job) for job in jobs]
        top = settings.download_dir / "127.0.0.1"
        assert (top / "c.bin").read_bytes() == PUB["sub/c.bin"]
        assert (top / "README").read_bytes() == PUB["README"]
        assert (top / "pub" / "sub" / "deep" / "d.bin").read_bytes() == PUB["sub/deep/d.bin"]
        assert [d["resumable"] for d in done[:2]] == [True, True]  # (by their names)
        assert "A file" in log(client, jobs[1])
        assert "A folder, not a file: handing over to open-dir" in log(client, jobs[2])


def test_ftp_data_comes_passive_whatever_curls_config_says(client, settings, served):
    """Passive, its data's connections to the server's own address (not another its PASV says),
    though the user's config file asks for active mode (the server would connect to this one:
    around a proxy), or for that address."""
    rc = settings.config_dir / "curl" / "curlrc"
    rc.parent.mkdir(parents=True)
    rc.write_text("ftp-port = -\nno-ftp-skip-pasv-ip\n")
    with FtpServer(served, epsv=False, pasv_ip="10.255.255.1") as ftp:
        jobs = [add(client, ftp.url(path)) for path in ("/pub/sub/", "/pub/README")]
        for job in jobs:
            assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(
                client, job
            )
        assert not [c for c in ftp.commands if c.startswith(("PORT", "EPRT"))]


def test_ftp_tls_as_chosen(client, settings, served, monkeypatch):
    """ftp://: TLS if the server offers it (any certificate), or required (its certificate
    checked, or any); ftps://: TLS from the start (checked, or any). Where it isn't as chosen,
    nothing's downloaded."""
    monkeypatch.setattr(sandbox, "EXTRA_READ", [*sandbox.EXTRA_READ, Path(FTPS_PEM)])
    cases = {  # server, link's scheme, choice: downloaded, over TLS
        True: [  # (its certificate trusted)
            ({}, "ftp", "offered", (True, False)),
            ({"tls": True}, "ftp", "offered", (True, True)),
            ({"tls": True}, "ftp", "required", (True, True)),
            ({}, "ftp", "required", (False, False)),
            ({"implicit": True}, "ftps", "offered", (True, True)),
        ],
        False: [
            ({"tls": True}, "ftp", "offered", (True, True)),
            ({"tls": True}, "ftp", "required", (False, False)),
            ({"tls": True}, "ftp", "any", (True, True)),
            ({"implicit": True}, "ftps", "offered", (False, False)),
            ({"implicit": True}, "ftps", "any", (True, True)),
        ],
    }
    # Open till the end: one on an earlier one's port would have its link, downloaded already.
    every: list[FtpServer] = []
    try:
        for trusted, kinds in cases.items():
            for name in ("CURL_CA_BUNDLE", "SSL_CERT_FILE"):
                if trusted:
                    monkeypatch.setenv(name, FTPS_PEM)
                else:
                    monkeypatch.delenv(name, raising=False)
            servers = [FtpServer(served, **server).__enter__() for server, *_ in kinds]
            every += servers
            jobs = [
                add(client, ftp.url("/pub/README", scheme=scheme), "curl", options={"ftp_tls": tls})
                for ftp, (_, scheme, tls, _) in zip(servers, kinds, strict=True)
            ]
            for ftp, job, (*case, expected) in zip(servers, jobs, kinds, strict=True):
                for _ in range(300):
                    now = client.get(f"/api/jobs/{job['id']}").json()
                    if now["status"] == "completed" or now["error"]:
                        break
                    time.sleep(0.05)
                assert (now["status"] == "completed", "PROT P" in ftp.commands) == expected, (
                    trusted,
                    case,
                    now["error"],
                )
                client.post(f"/api/jobs/{job['id']}/cancel")
    finally:
        for ftp in every:
            ftp.__exit__(None, None, None)


def test_an_ftps_servers_folder(client, settings, served, monkeypatch):
    """open-dir's listings and downloads too take TLS as chosen: ftps://, checked."""
    monkeypatch.setattr(sandbox, "EXTRA_READ", [*sandbox.EXTRA_READ, Path(FTPS_PEM)])
    monkeypatch.setenv("CURL_CA_BUNDLE", FTPS_PEM)
    with FtpServer(served, implicit=True) as ftp:
        job = add(client, ftp.url("/pub/sub/", scheme="ftps"))
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", log(client, job)
        assert (settings.download_dir / "127.0.0.1" / "pub" / "sub" / "c.bin").is_file()


@pytest.mark.parametrize("kind", ["socks5h", "http"])
def test_ftp_through_a_profile(client, settings, served, socks_proxy, kind):
    """Through the job's proxy, its host's name resolved there (its data's connections too: an
    HTTP proxy's tunnels), a folder listed and downloaded, a file asked about and downloaded."""
    with FtpServer(served) as ftp, HttpProxy() as http:
        proxy = socks_proxy if kind == "socks5h" else http
        url = proxy.url("socks5h") if kind == "socks5h" else proxy.url()
        profile = client.post("/api/proxies", json={"name": kind[:4], "url": url}).json()["id"]
        jobs = [
            add(client, ftp.url(path, host=FAKE_HOST), proxy=profile)
            for path in ("/pub/sub/", "/pub/README")
        ]
        for job in jobs:
            assert wait_job(client, job["id"], timeout=60)["status"] == "completed", log(
                client, job
            )
        assert saved(settings, FAKE_HOST) == {
            "sub/c.bin": PUB["sub/c.bin"],
            "sub/deep/d.bin": b"d" * 10,
        }
        assert (settings.download_dir / FAKE_HOST / "README").read_bytes() == PUB["README"]
        ports = {port for _, host, port in proxy.connections if host == FAKE_HOST}
        assert ftp.port in ports and len(ports) > 1  # (its data's too)
