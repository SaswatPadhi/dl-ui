"""Open directories: listings as servers write them, what's followed and what isn't, names that
can't be saved, and downloads through the queue (``opendir`` and its runner)."""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from dlui import look
from dlui.downloaders import JobState, RunContext
from dlui.downloaders import opendir_run as run
from dlui.downloaders.curl import Curl
from dlui.downloaders.listed import tag
from dlui.downloaders.opendir import OpenDirectory
from tests.conftest import refresh_listing, wait_job, wait_listed, wait_retry, wait_tasks
from tests.support import listings
from tests.support.servers import FAKE_HOST, make_payload

CAPTURED = Path(__file__).parent / "support" / "captured"
# The test tree's files, by their paths from a flavor's top (as listings.TREE has them)
FILES = [
    "100%.bin",
    "a b.txt",
    "big.bin",
    "empty.txt",
    "q?.txt",
    "ünï.txt",
    "pics/blue.png",
    "pics/red.png",
    "sub/gone.bin",
    "sub/v.mp4",
    "sub/deep/x.bin",
    "sub/deep/d3/d4/d5/d6/leaf.bin",  # (6 folders deep)
]


def queue(client: TestClient, url: str, tool: str = "opendir", **extra) -> dict:
    body = {"url": url, "tool": tool, "proxy": "direct", **extra}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201, res.text
    return res.json()[0]


def items(client: TestClient, job_id: str) -> list[dict]:
    return client.get(f"/api/jobs/{job_id}/items").json()


@pytest.mark.parametrize("flavor", listings.FLAVORS)
def test_each_servers_listing_lists_the_same_files(client, file_server, flavor):
    """Whatever the server's listings look like, the folder's files are listed, each once, by
    their paths in it: not its parent, its sort order's links, nor a link back to a folder above
    (``sub/loop``); the files of folders that are empty, none."""
    job = queue(client, file_server.url(f"/od/{flavor}/"), paused=True)
    listed = wait_listed(client, job["id"], looked_up=False)
    assert listed["listing"]["state"] == "ready", listed["listing"]
    names = [item["name"] for item in items(client, job["id"])]
    assert sorted(names) == sorted(FILES)
    assert job["title"] == flavor


def all_but_gone(done: dict) -> bool:
    """Whether a download of the tree has all of it but ``gone.bin``, for which alone it failed."""
    left = done["listing"]["selected"] - done["listing"]["done"], done["listing"]["missing"]
    return (done["status"], done["error"], left) == ("failed", None, (0, 1))


def test_an_open_directory_downloads_to_its_path(client, settings, file_server):
    """Each file goes where it is on the server, under its host: ``127.0.0.1/od/nginx/a b.txt``;
    one the server no longer has is unavailable, and the download failed for it, with the rest."""
    job = queue(client, file_server.url("/od/nginx/"))
    done = wait_job(client, job["id"], timeout=60)
    assert all_but_gone(done), done
    top = settings.download_dir / "127.0.0.1" / "od" / "nginx"
    for name in FILES:
        path = top / name
        if name == "sub/gone.bin":
            assert not path.exists()
            continue
        assert path.is_file(), name
        what = _what(name)
        expected = listings.content(what)
        if expected is None:
            expected = make_payload(path.name, what)
        assert path.read_bytes() == expected, name
    assert not list(top.rglob("*.part"))
    marks = {item["name"]: item for item in items(client, job["id"])}
    assert marks["sub/gone.bin"]["gone"]
    assert all(marks[name]["done"] for name in FILES if name != "sub/gone.bin")


def _what(name: str):
    node = listings.TREE
    *folders, file = name.split("/")
    for folder in folders:
        node = node[f"{folder}/"]
    return node[file]


@pytest.mark.parametrize(
    ("page", "folder", "expected"),
    [
        ("nginx.html", "http://h/", 14),
        ("nginx-human.html", "http://h/", 14),
        ("apache-table.html", "http://h/", 15),
        ("apache-pre-sub.html", "http://h/sub/", 3),
        ("apache-list-sub.html", "http://h/sub/", 3),
        ("lighttpd.html", "http://h/", 14),
        ("python.html", "http://h/", 15),
    ],
)
def test_real_servers_listings(page, folder, expected):
    """Pages as real servers wrote them (nginx 1.24, Apache 2.4, lighttpd 1.4.74, Python 3.13)
    are listings, of their own files and folders alone."""
    text = (CAPTURED / page).read_text("utf-8")
    parsed = run.Page(text)
    entries = run.listed(parsed, folder, folder)
    assert run.listing(parsed, folder, entries)
    assert len(entries) == expected
    names = {e.url.removeprefix(folder) for e in entries}
    assert ("sub/" in names) == (folder == "http://h/")
    assert not any(e.url.endswith("/") != e.folder for e in entries)


def test_lighttpd_1_4_74s_files_are_files():
    """lighttpd 1.4.74 links its files with a slash, as its folders: its rows say which is which."""
    page = run.Page((CAPTURED / "lighttpd.html").read_text("utf-8"))
    entries = {e.url: e for e in run.listed(page, "http://h/", "http://h/")}
    assert entries["http://h/big.bin"].folder is False
    assert entries["http://h/big.bin"].size == round(1.4 * 1024**2)
    assert entries["http://h/sub/"].folder is True


def test_its_version_is_its_own():
    """Not dl-ui's; and that of the curl which downloads its files is there too, if it is."""
    tool, curl = OpenDirectory(), asyncio.run(Curl().version())
    assert curl and asyncio.run(tool.version()) == OpenDirectory.VERSION
    part = {"name": "curl", "version": curl, "url": f"https://curl.se/ch/{curl}.html"}
    assert tool.status() == {"parts": [part | {"wrong": False}], "wrong": False, "problem": None}
    tool.binary = "no-such-curl"
    asyncio.run(tool.version())
    part |= {"version": None, "url": "https://curl.se", "wrong": True}
    assert tool.status() == {"parts": [part], "wrong": False, "problem": "curl is not installed"}


def test_sizes_as_listed():
    """nginx's exact sizes are exact; its rounded ones (and Apache's) are about."""
    exact = {
        e.url: e
        for e in run.listed(
            run.Page((CAPTURED / "nginx.html").read_text()), "http://h/", "http://h/"
        )
    }
    rounded = {
        e.url: e
        for e in run.listed(
            run.Page((CAPTURED / "nginx-human.html").read_text()), "http://h/", "http://h/"
        )
    }
    assert (exact["http://h/big.bin"].size, exact["http://h/big.bin"].exact) == (1500000, True)
    assert (rounded["http://h/big.bin"].size, rounded["http://h/big.bin"].exact) == (1024**2, False)
    assert exact["http://h/big.bin"].date == "2024-01-17T10:00:00+00:00"


def test_a_web_page_isnt_a_listing():
    """A page whose links to its own folders don't read as their names (a blog's) is no listing."""
    page = run.Page(
        '<title>My blog</title><a href="post-1/">Hello world</a><a href="about/">About me</a>'
    )
    folder = "http://h/blog/"
    assert not run.listing(page, folder, run.listed(page, folder, folder))


def test_auto_tries_a_link_to_a_folder_as_an_open_directory(client, file_server):
    """A link to a folder that no site's tool claims goes to Open directory; one to a known site's
    page, or to a file, doesn't; nor one without its folder's slash: curl's, on a hunch (where
    its server sends it on to the folder's page, Open directory takes it)."""
    urls = [
        file_server.url("/od/nginx/"),
        "https://www.youtube.com/@someone/",
        file_server.url("/files/a.zip"),
        file_server.url("/od/nginx"),
    ]
    found = client.post("/api/resolve", json={"urls": urls}).json()
    assert [r["tool"] for r in found] == ["opendir", "ytdlp", "curl", "curl"]
    assert [r.get("fallback") for r in found] == ["ytdlp", None, None, "ytdlp"]


def test_a_web_page_at_a_folders_link_goes_to_yt_dlp(client, settings, file_server):
    """Auto's hunch was wrong: a page that isn't a listing goes to the tool Auto would pick next,
    yt-dlp, with the options given for it, at once; and that isn't one of its tries."""
    body = {
        "url": file_server.url("/blog/"),
        "tool": "auto",
        "proxy": "direct",
        "options": {
            "ytdlp": {"embed_metadata": False, "embed_thumbnail": False},
            "opendir": {"depth": "5"},
        },
    }
    job = client.post("/api/jobs", json=body).json()[0]
    assert job["tool"] == "opendir"
    assert "fallback" not in job
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", done
    assert (done["tool"], done["options"]["embed_metadata"], done["attempts"]) == (
        "ytdlp",
        False,
        1,
    )
    assert list(settings.download_dir.rglob("*.mp4")), list(settings.download_dir.rglob("*"))
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "Not an open directory: Not a folder listing: a web page: handing over to yt-dlp" in log


def test_a_paused_web_page_at_a_folders_link_is_listed_by_yt_dlp(client, file_server):
    """Added paused, it's listed by yt-dlp once Open directory finds it isn't a listing."""
    body = {"url": file_server.url("/blog/"), "tool": "auto", "proxy": "direct", "paused": True}
    job = client.post("/api/jobs", json=body).json()[0]
    listed = wait_listed(client, job["id"], looked_up=False)
    assert (listed["tool"], listed["listing"]["state"]) == ("ytdlp", "ready")
    assert [item["name"] for item in items(client, job["id"])] == ["A post (1)"]  # (its video)


def test_a_web_page_picked_by_hand_isnt_an_open_directory(client, file_server):
    """Picked by hand, a page that isn't a listing fails, for good: not tried again."""
    job = queue(client, file_server.url("/blog/"))
    done = wait_job(client, job["id"], timeout=30)
    assert (done["status"], done["tool"], done["retry_at"]) == ("failed", "opendir", None)
    assert done["error"] == "Not an open directory: Not a folder listing: a web page"


def test_an_open_directory_through_a_proxy(client, settings, file_server, socks_proxy):
    """Listed and downloaded through the job's proxy (its host's name resolved there): saved
    under that name."""
    proxy = client.post("/api/proxies", json={"name": "P", "url": socks_proxy.url("socks5h")})
    url = file_server.url("/od/caddy/sub/", host=FAKE_HOST)
    job = queue(client, url, proxy=proxy.json()["id"])
    done = wait_job(client, job["id"], timeout=60)
    assert all_but_gone(done), client.get(f"/api/jobs/{job['id']}/log").text
    saved = settings.download_dir / FAKE_HOST / "od" / "caddy" / "sub" / "deep" / "x.bin"
    assert saved.read_bytes() == make_payload("x.bin", 1000)
    assert ("domain", FAKE_HOST, file_server.port) in socks_proxy.connections


def test_a_download_paused_carries_on_where_it_was(client, settings, file_server):
    """Its file's part (its link's: ``<name>.<tag>.part``) is carried on, not started over."""
    url = file_server.url("/od/nginx+slow/")
    job = queue(client, url)
    part = settings.download_dir / "127.0.0.1" / "od" / "nginx+slow" / f"big.bin.{tag(url)}.part"
    for _ in range(300):
        if part.is_file() and part.stat().st_size > 60_000:
            break
        time.sleep(0.05)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_job(client, job["id"], until=("paused",))
    had = part.stat().st_size
    assert 0 < had < 300_000
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert all_but_gone(done)
    saved = part.parent / "big.bin"
    assert saved.read_bytes() == make_payload("big.bin", 300_000)
    asked = [h.get("Range") for _, path, h in file_server.requests if path.endswith("/big.bin")]
    assert f"bytes={had}-" in asked


def test_a_server_that_cant_resume_sends_the_file_again(client, settings, file_server):
    """A part carried on from a server that sends all of a file every time: started over."""
    top = settings.download_dir / "127.0.0.1" / "od" / "python+noranges"
    url = file_server.url("/od/python+noranges/sub/deep/")
    job = queue(client, url, paused=True)
    wait_listed(client, job["id"])
    top.joinpath("sub", "deep").mkdir(parents=True)
    top.joinpath("sub", "deep", f"x.bin.{tag(url)}.part").write_bytes(b"x" * 100)
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    assert (top / "sub" / "deep" / "x.bin").read_bytes() == make_payload("x.bin", 1000)
    assert not list(top.rglob("*.part"))


@pytest.mark.parametrize("packed", ["gzip", "aws-chunked,said"])
def test_files_that_a_server_compresses_are_saved_as_they_were(
    client, settings, file_server, packed
):
    """What's compressed as it's sent is undone; what's said to be, in a way nobody knows, is asked
    for once more, as it is."""
    job = queue(client, file_server.url(f"/od/nginx+packed={packed}/sub/deep/"))
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
    top = settings.download_dir / "127.0.0.1" / "od" / f"nginx+packed={packed}"
    assert (top / "sub" / "deep" / "x.bin").read_bytes() == make_payload("x.bin", 1000)
    assert not list(top.rglob("*.part"))


@pytest.mark.skipif(not look.CURL, reason="scripts/firefox isn't built here")
def test_a_file_thats_compressed_itself_by_its_name_alone(file_server, tmp_path):
    """Saved as it's sent, though its server says that it's compressed as it is: a file that its
    link says nothing of (cyberdrop-dl's, say)."""
    sent = file_server.url("/files/logs.tar.gz?size=9000&packed=gzip,said")
    link = file_server.url("/files/7?redirect=" + quote(sent, safe=""))
    file = {"key": "k", "url": link, "path": "logs.tar.gz"}
    spec = {"dir": str(tmp_path), "link": link, "itself": False}
    curl = run.Curl([look.CURL, "-q", "--location", "-sS"], spec)
    record = str(tmp_path / "done")
    assert (
        run.Get({"root": str(tmp_path), "tag": "t", "done": record, "files": [file]}, curl).run()
        == 0
    )
    saved = (tmp_path / "logs.tar.gz").read_bytes()
    assert saved == gzip.compress(make_payload("logs.tar.gz", 9000), mtime=0)


@pytest.mark.parametrize("itself", [False, True])
def test_no_site_is_told_which_page_a_file_is_on(tmp_path, itself):
    """Where a listed file has headers of its own (cyberdrop-dl's do): its page's site alone is
    told. Not even that one is told more, as it may send it on to another; and nothing is in the
    clear, from https://."""
    spec = {"dir": str(tmp_path), "link": "https://h.test/s/a", "itself": itself}
    curl, told = run.Curl(["curl"], spec), {}
    own = {"referer": "https://page.test/f/SeCrEt", "X-Its-Own": "said"}
    for link in ("https://page.test/1", "https://cdn.test/1", "http://cdn.test/1"):
        lines = curl.asks(link, page=curl.page, own=own)
        assert "SeCrEt" not in lines and 'header = "X-Its-Own: said"\n' in lines
        told[link] = [line for line in lines.splitlines() if "Referer" in line]
    site = ['header = "Referer: https://page.test/"']
    assert [*told.values()] == [site, site, []]


def test_a_download_whose_files_all_fail_says_why(client, file_server):
    """Its files fail, each for a while (its server refuses them): it's tried again later, and says
    what its last one failed of, not only that it did."""
    job = queue(client, file_server.url("/od/nginx+refuse/sub/deep/"))
    waits = wait_retry(client, job["id"])
    assert (waits["status"], waits["error"]) == ("queued", "The requested URL returned error: 403")


def test_a_web_page_isnt_saved_as_a_listed_file(client, settings, file_server):
    """A server that sends a web page for each file it lists (a sign-in, say): none is saved,
    each says why, and what there is of one from before stays."""
    top = settings.download_dir / "127.0.0.1" / "od" / "nginx+page"
    url = file_server.url("/od/nginx+page/sub/deep/")
    job = queue(client, url, paused=True)
    wait_listed(client, job["id"])
    top.joinpath("sub", "deep").mkdir(parents=True)
    part = top / "sub" / "deep" / f"x.bin.{tag(url)}.part"
    part.write_bytes(b"x" * 100)
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert (done["status"], done["error"], done["attempts"]) == ("failed", run.A_PAGE, 1), done
    assert {item["failed"] for item in items(client, job["id"])} == {run.A_PAGE}
    assert part.read_bytes() == b"x" * 100
    assert [p for p in top.rglob("*") if p.is_file()] == [part]


def test_files_there_already(client, settings, file_server):
    """A file at its path counts as downloaded (it isn't fetched); one whose exact listed size
    differs is another, kept: the download is saved beside it, numbered."""
    top = settings.download_dir / "127.0.0.1" / "od" / "nginx"
    top.mkdir(parents=True)
    (top / "a b.txt").write_bytes(b"mine!!")  # (6 bytes, as listed)
    (top / "big.bin").write_bytes(b"something else")
    job = queue(client, file_server.url("/od/nginx/"))
    done = wait_job(client, job["id"], timeout=60)
    assert all_but_gone(done)
    assert (top / "a b.txt").read_bytes() == b"mine!!"
    assert (top / "big.bin").read_bytes() == b"something else"
    assert (top / "big (1).bin").read_bytes() == make_payload("big.bin", 300_000)
    fetched = {path for _, path, _ in file_server.requests}
    assert "/od/nginx/a%20b.txt" not in fetched
    assert done["stats"]["files_skipped"] == 1
    marks = {item["name"]: item["done"] for item in items(client, job["id"])}
    assert marks["a b.txt"] and marks["big.bin"]


def test_a_removed_downloads_part_is_carried_on_by_its_link(client, settings, file_server):
    """Removed, a download's part is held, hidden beside where it was: a download of the same
    link carries on from it."""
    url = file_server.url("/od/apache+slow/")
    job = queue(client, url)
    folder = settings.download_dir / "127.0.0.1" / "od" / "apache+slow"
    part = folder / f"big.bin.{tag(url)}.part"
    for _ in range(300):
        if part.is_file() and part.stat().st_size:
            break
        time.sleep(0.05)
    client.post(f"/api/jobs/{job['id']}/cancel")
    wait_job(client, job["id"], until=("cancelled",))
    had = part.stat().st_size
    assert client.delete(f"/api/jobs/{job['id']}").status_code < 300
    held = list(folder.glob(".dl-ui-held-*"))
    assert not list(folder.rglob("*.part")) and [p.stat().st_size for p in held] == [had]
    again = queue(client, url)
    done = wait_job(client, again["id"], timeout=60)
    assert all_but_gone(done), client.get(f"/api/jobs/{again['id']}/log").text
    assert (folder / "big.bin").read_bytes() == make_payload("big.bin", 300_000)
    assert not list(folder.glob(".dl-ui-held-*")) and not list(folder.rglob("*.part"))
    asked = [h.get("Range") for _, path, h in file_server.requests if path.endswith("/big.bin")]
    assert f"bytes={had}-" in asked


def test_an_s3_bucket(client, settings, file_server):
    """A bucket's keys, a page at a time, but its folders' markers, each saved where it is:
    ``127.0.0.1/s3/<key>``; a key that can't be a path is left out, and the download failed for
    it."""
    job = queue(client, file_server.url("/s3/"))
    done = wait_job(client, job["id"], timeout=60)
    left_out = [{"what": "file", "count": 1, "why": "Name can't be saved"}]
    assert (done["status"], done["stats"]["left_out"]) == ("failed", left_out), done
    names = [item["name"] for item in items(client, job["id"])]
    assert names == ["docs/c d.txt", "photos/2024/b.bin", "photos/a.png", "top.txt"]
    top = settings.download_dir / "127.0.0.1" / "s3"
    assert (top / "docs" / "c d.txt").read_bytes() == make_payload("c d.txt", 5)
    assert (top / "photos" / "a.png").read_bytes() == listings.content("picture:green")
    assert not list(settings.download_dir.rglob("evil.txt"))
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert "/s3/x/../evil.txt: skipped: file name cannot be saved" in log


@pytest.mark.parametrize(
    ("status", "why", "waits"), [(403, "Access denied", False), (503, "Server error", True)]
)
def test_a_folder_that_isnt_opened_fails_the_download(client, file_server, status, why, waits):
    """The rest of it downloaded, it's failed for the folder, and says why; or it waits to ask for
    it again, if its server was busy; and it stays so, its choice saved again as it was. Its next
    run lists its files again first, and gets those of the folder, opened meanwhile; listed again
    by hand before that, they come chosen."""
    file_server.refused["/od/nginx/sub/deep/d3/"] = status
    job = queue(client, file_server.url("/od/nginx/sub/deep/"))
    ended = (wait_retry if waits else wait_job)(client, job["id"])
    assert (ended["status"], ended["error"]) == ("queued" if waits else "failed", None)
    left_out = [{"what": "folder", "count": 1, "why": why}]
    assert ended["stats"]["left_out"] == ended["listing"]["left_out"] == left_out
    assert [(i["name"], i["done"]) for i in items(client, job["id"])] == [("x.bin", True)]
    saved = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0]}).json()
    assert (saved["status"], saved["retry_at"]) == (ended["status"], ended["retry_at"])

    file_server.refused.clear()
    if not waits:
        refresh_listing(client, job["id"], ended["listing"])
    client.post(f"/api/jobs/{job['id']}/retry", json={})
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["done"]) == ("completed", 2), done
    assert "left_out" not in done["stats"]


def test_a_folder_of_which_nothing_is_opened_says_why(client, file_server):
    """No files to list: the folder in it that its server doesn't open is why."""
    file_server.refused["/od/nginx/sub/deep/d3/d4/"] = 403
    job = queue(client, file_server.url("/od/nginx/sub/deep/d3/"))
    assert wait_retry(client, job["id"])["why"] == "Access denied"


def test_a_choice_of_files_isnt_after_a_folder_that_isnt_opened(client, file_server):
    """With files of the listing left out by choice, the download has all it's after."""
    file_server.refused["/od/nginx/sub/"] = 403
    job = queue(client, file_server.url("/od/nginx/"), paused=True)
    assert wait_listed(client, job["id"])["listing"]["left_out"]
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0]})
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["done"]) == ("completed", 1), done


def test_an_s3_buckets_folder(client, file_server):
    """Its link's prefix: the files under it, named from it."""
    job = queue(client, file_server.url("/s3/?prefix=photos/"), paused=True)
    assert job["title"] == "photos"
    wait_listed(client, job["id"])
    assert [item["name"] for item in items(client, job["id"])] == ["2024/b.bin", "a.png"]


def test_a_pictures_picture_is_its_download(client, settings, file_server):
    """A chosen picture's picture is the file itself: fetching it, if Settings has full images
    fetched, downloads it."""
    client.put("/api/settings", json={"previews": {"prefetch": 0, "full_images": True}})
    job = queue(client, file_server.url("/od/nginx/pics/"), paused=True)
    wait_listed(client, job["id"])
    red = next(item for item in items(client, job["id"]) if item["name"] == "red.png")
    assert client.get(f"/api/jobs/{job['id']}/items/{red['idx']}/thumb").status_code == 200
    saved = settings.download_dir / "127.0.0.1" / "od" / "nginx" / "pics" / "red.png"
    assert saved.read_bytes() == listings.content("picture:red")
    red = next(item for item in items(client, job["id"]) if item["name"] == "red.png")
    assert red["done"]


def test_only_a_downloaded_pictures_or_videos_picture_is_made(
    client, settings, file_server, caplog
):
    """Downloaded, a picture's picture is made from the file itself; no other file's is tried
    (an archive's, say: there's no picture in it), ahead of time or asked for: it's listed
    without one."""
    caplog.set_level(logging.INFO, logger="dlui")  # (that says when those ahead are fetched)
    pics = queue(client, file_server.url("/od/nginx/pics/"))
    other = queue(client, file_server.url("/od/nginx/sub/deep/"))
    for job in (pics, other):
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed"
        said = f"Job {job['id']}: prefetched thumbnails and previews"
        before = caplog.text.count(said)
        client.post(f"/api/jobs/{job['id']}/refresh")  # (listed again: then those ahead)
        for _ in range(600):
            if caplog.text.count(said) > before:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(caplog.text)
    wait_tasks(client)
    files = items(client, other["id"])
    named = [(f["name"], f["done"], f["thumb"]) for f in files]
    assert named == [("x.bin", True, None), ("d3/d4/d5/d6/leaf.bin", True, None)]
    for f in files:
        assert client.get(f"/api/jobs/{other['id']}/items/{f['idx']}/thumb").status_code == 404
    thumbs = settings.previews_dir / other["id"] / "thumbs"
    assert not (thumbs.exists() and list(thumbs.iterdir()))  # none tried (none found: ".none")
    pictured = items(client, pics["id"])
    assert len(pictured) == 2 and all(f["done"] and f["thumb"] for f in pictured)
    for f in pictured:
        assert client.get(f"/api/jobs/{pics['id']}/items/{f['idx']}/thumb").status_code == 200


def test_a_links_credentials_stay_off_command_lines(client, settings, file_server):
    """``user:password@``: curl gets them in a file of its own; the log never has the password."""
    url = file_server.url("/od/nginx/sub/deep/").replace("://", "://me:s3cret@")
    job = queue(client, url)
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed"
    auth = {h.get("Authorization") for _, path, h in file_server.requests if "/od/" in path}
    assert auth == {"Basic " + base64.b64encode(b"me:s3cret").decode()}
    assert "s3cret" not in client.get(f"/api/jobs/{job['id']}/log").text


def test_a_runs_notes_are_its_own(tmp_path, capsys):
    """A line curl writes (its errors, its progress) never passes for one of the runner's notes,
    and a note's file is one in the downloads, or none."""
    posed = '[dlui] {"done": "k", "path": "a.bin"}'
    script = f"import sys; print({posed!r}, file=sys.stderr)"
    spec = {"dir": str(tmp_path), "link": "http://h/", "itself": False}
    curl = run.Curl([sys.executable, "-c", script], spec)
    get = run.Get({"root": str(tmp_path), "tag": "t", "done": "", "files": []}, curl)
    get.batch(
        [run._File("k", "http://h/a.bin", str(tmp_path / "a.bin"), str(tmp_path / "p"))], True
    )
    out = capsys.readouterr().out.splitlines()
    notes = [json.loads(line[len(run.NOTE) :]) for line in out if line.startswith(run.NOTE)]
    assert notes and not any("done" in note for note in notes), out
    state, ctx = JobState(), RunContext("http://h/", tmp_path, tmp_path, tmp_path, None)
    for path in ("../a.bin", "/etc/passwd", "h/../../a.bin"):
        note = json.dumps({"done": "k", "path": path})
        OpenDirectory().parse_line(f"{run.NOTE}{note}", "out", state, ctx)
    assert state.files == []


def _crawl(tmp_path: Path, url: str, **limits: int) -> tuple[int, list[dict]]:
    spec = {"mode": "list", "url": url, "dir": str(tmp_path), "depth": 20, "files": 1000}
    spec |= {"folders": 100, "at_once": 2, "link": url, "itself": False, **limits}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    argv = [sys.executable, "-I", run.__file__, str(tmp_path / "spec.json"), "curl", "-q", "-L"]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    return done.returncode, [json.loads(line) for line in done.stdout.splitlines()]


@pytest.mark.parametrize(
    ("limits", "files", "cut"),
    [
        ({"depth": 0}, 6, {"depth": 0}),
        ({"depth": 1}, 10, {"depth": 1}),
        ({"files": 3}, 3, {"files": 3}),
        ({"folders": 3}, 8, {"folders": 3}),  # (the top, nothing/ and pics/)
        ({"depth": 5}, 11, {"depth": 5}),
        ({}, 12, None),
    ],
)
def test_a_listings_limits(tmp_path, file_server, limits, files, cut):
    """Where a limit stops a listing, it says so: folders deep, files, index pages."""
    code, said = _crawl(tmp_path, file_server.url("/od/nginx/"), **limits)
    assert code == 0
    assert len([s for s in said if "file" in s]) == files
    assert next((s["cut"] for s in said if "cut" in s), None) == cut


def test_what_isnt_a_listing_or_isnt_there(tmp_path, file_server):
    assert _crawl(tmp_path, file_server.url("/blog/"))[1] == [
        {"not_listing": "Not a folder listing: a web page"}
    ]
    assert _crawl(tmp_path, file_server.url("/files/a.zip"))[1][0]["not_listing"].startswith(
        "Not a folder listing: a file"
    )
    code, said = _crawl(tmp_path, file_server.url("/od/nginx/missing/"))
    assert (code, said) == (4, [{"error": "The requested URL returned error: 404", "status": 404}])


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTP://Host:80/a%7e/b%2F/c%2b/d;e/", "http://host/a~/b%2F/c%2B/d%3Be/"),
        ("https://h/x?y=1#z", "https://h/x"),
        ("https://u:p@h:8443/", "https://h:8443/"),
        ("FTP://h:21/a%7e/", "ftp://h/a~/"),
        ("ftps://h:990/", "ftps://h/"),
        ("sftp://h/", None),
        ("https:///nohost", None),
    ],
)
def test_one_url_for_one_file(url, expected):
    assert run.canonical(url) == expected


@pytest.mark.parametrize(
    ("segment", "name"),
    [
        (b"a b.txt", "a b.txt"),
        ("ünï".encode(), "ünï"),
        (b"caf\xe9", "café"),  # (an old server's Latin-1)
        (b"..", None),
        (b".", None),
        (b"", None),
        (b"a/b", None),
        (b"a\\b", None),
        (b"line\nbreak", None),
        (b"nul\x00", None),
        (("x" * 300 + ".mkv").encode(), "x" * 196 + ".mkv"),
    ],
)
def test_names_a_file_can_have(segment, name):
    assert run.local(segment) == name


def test_sizes_and_dates_as_listings_write_them():
    assert run.size_of("17-Jan-2024 10:00     1500000") == (1500000, True)
    assert run.size_of("2024-01-17 10:00  1.4M") == (round(1.4 * 1024**2), False)
    assert run.size_of(" 2024-Jan-17 10:00:00  0.1K  text/plain") == (102, False)
    assert run.size_of("1.4 MiB") == (round(1.4 * 1024**2), False)
    assert run.size_of("1500000 B") == (1500000, True)
    assert run.size_of("  -  ") is None
    assert run.date_of("17-Jan-2024 10:00") == "2024-01-17T10:00:00+00:00"
    assert run.date_of("2024-Jan-17 10:00:05") == "2024-01-17T10:00:05+00:00"
    assert run.iso("2024-01-17T10:00:00.000Z") == "2024-01-17T10:00:00+00:00"


def test_a_buckets_listing():
    keys, more = run.bucket(listings.bucket_page("photos/", ""))
    assert [key for key, _, _ in keys] == ["photos/2024/b.bin", "photos/a.png"] and not more
    assert run.bucket(b"<!DOCTYPE x [<!ENTITY a 'b'>]><ListBucketResult/>") is None
    assert run.bucket(b"<rss/>") is None


def test_a_listed_videos_clips(client, settings, file_server):
    """A listed video's clips come from the file at its link, a part at a time, with the link's
    credentials."""
    url = file_server.url("/od/miniserve/sub/").replace("://", "://me:s3cret@")
    job = queue(client, url, paused=True)
    wait_listed(client, job["id"])
    video = next(item for item in items(client, job["id"]) if item["name"] == "v.mp4")
    assert video["preview"]
    clip = client.get(f"/api/jobs/{job['id']}/items/{video['idx']}/preview/0")
    assert (clip.status_code, clip.headers["content-type"]) == (200, "video/mp4")
    assert not (settings.download_dir / "127.0.0.1" / "od" / "miniserve" / "sub" / "v.mp4").exists()
    auth = {
        h.get("Authorization") for _, path, h in file_server.requests if path.endswith("/v.mp4")
    }
    assert auth == {"Basic " + base64.b64encode(b"me:s3cret").decode()}


def test_sizes_a_listing_lacks_are_looked_up(client, file_server):
    """Python's listings have no sizes: each file's is asked for (HEAD)."""
    job = queue(client, file_server.url("/od/python/sub/deep/"), paused=True)
    wait_listed(client, job["id"], looked_up=True)
    sizes = [(i["name"], i["size"]) for i in items(client, job["id"])]
    assert sizes == [("x.bin", 1000), ("d3/d4/d5/d6/leaf.bin", 10)]
    assert ("HEAD", "/od/python/sub/deep/x.bin") in [(m, p) for m, p, _ in file_server.requests]


def test_listed_again_a_completed_download_has_nothing_new(client, file_server):
    """Listed again from the server (⟳), its files are the same, none new, still downloaded."""
    job = queue(client, file_server.url("/od/nginx/pics/"))
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed"
    again = refresh_listing(client, job["id"], done["listing"])
    assert (again["total"], again["new"], again["done"]) == (2, 0, 2), again


def test_a_link_back_above_the_folder_is_followed_once(client, file_server):
    """``sub/loop`` links to the folder above ``sub``: listed once under ``sub/loop/`` (the
    server has its files there too), till it comes back round to ``sub``."""
    job = queue(client, file_server.url("/od/nginx/sub/"), paused=True)
    wait_listed(client, job["id"])
    names = sorted(item["name"] for item in items(client, job["id"]))
    assert names == sorted(
        ["v.mp4", "gone.bin", "deep/x.bin", "deep/d3/d4/d5/d6/leaf.bin"]
        + [f"loop/{name}" for name in FILES[:8]]
    )


def test_a_listing_its_limits_stopped_says_so(client, file_server):
    """Its listing says which limit stopped it (the card's count has a "+", the picker a note);
    listed again without that limit (by Retry), it doesn't."""
    body = {"options": {"depth": "5"}, "paused": True}
    job = queue(client, file_server.url("/od/nginx/"), **body)
    listing = wait_listed(client, job["id"])["listing"]
    assert listing["cut"] == {"depth": 5}
    assert "sub/deep/d3/d4/d5/d6/leaf.bin" not in [i["name"] for i in items(client, job["id"])]
    tools = {tool["id"]: tool["name"] for tool in client.get("/api/tools").json()}
    assert tools["opendir"] == "open-dir"


def test_a_rows_cells_are_its_own():
    """A <div> in a table's row (Caddy's size bar) doesn't end the row: its date is the file's."""
    page = run.Page(listings.page("caddy", "/od/caddy/", "sub/deep/", {"x.bin": 1000}).decode())
    folder = "http://h/od/caddy/sub/deep/"
    (entry,) = run.listed(page, folder, folder)
    assert (entry.size, entry.exact) == (1000, True)
    assert entry.date == "2024-01-17T10:00:00+00:00"
    assert run.listing(page, folder, [entry])


def test_a_file_where_a_folder_goes(client, settings, file_server):
    """A folder of the server's that can't be made (a file of that name is there): its files
    fail (the download waits to try them again), the rest are downloaded."""
    top = settings.download_dir / "127.0.0.1" / "od" / "nginx"
    top.mkdir(parents=True)
    (top / "pics").write_bytes(b"not a folder")
    job = queue(client, file_server.url("/od/nginx/"))
    waits = wait_retry(client, job["id"], timeout=60)
    assert waits["status"] == "queued" and waits["error"] is None, waits
    marks = {item["name"]: item for item in items(client, job["id"])}
    assert marks["pics/red.png"]["failed"].startswith("Could not create the folder")
    assert marks["a b.txt"]["done"] and marks["sub/v.mp4"]["done"]
    assert (top / "pics").read_bytes() == b"not a folder"
