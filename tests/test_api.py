"""API behaviour: validation, retries, proxy profiles, queue control, request guards."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import io
import itertools
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote, urljoin

import httpx2
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from dlui import alike, safefs
from dlui.api import dupes
from dlui.app import create_app, host_allowed
from dlui.db import MIGRATIONS
from dlui.disk import browse, peeks, sums
from dlui.downloaders import Item, Media, default_registry
from dlui.downloaders.auto import Preference
from dlui.downloaders.options import OptionSpec
from dlui.errors import JobError, NoSourceNow, UserError
from dlui.jail import sandbox
from dlui.media import previews, thumbs
from dlui.proxies import MASK, ProxyProfile
from dlui.queue import copies, listings, partials, pictures, progress, runs, tasks
from dlui.queue.tasks import Tasks
from dlui.store import Job, now
from tests.conftest import refresh_listing, wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy, routes
from tests.support.servers import FAKE_HOST, Socks5Proxy, picture, scene, serve_app, video

JSON = {"content-type": "application/json"}


def add(client: TestClient, url: str = "https://a.b/c", tool: str = "dummy", **options) -> dict:
    res = client.post("/api/jobs", json={"url": url, "tool": tool, "options": options})
    assert res.status_code == 201, res.text
    return res.json()[0]


def before(migration: str) -> int:
    """The database's version before the migration that has ``migration`` in it."""
    return next(n for n, script in enumerate(MIGRATIONS) if migration in script)


def rewind(db: sqlite3.Connection, version: int) -> None:
    """The database as at ``version``, as far as the migrations after it go: what they add
    (columns, tables, indexes) taken away where it's there, and its version; its data as it is.
    Then dl-ui migrates it again as it starts."""
    for script in reversed(MIGRATIONS[version:]):
        for table, column in re.findall(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", script):
            if column in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        for index in re.findall(r"CREATE INDEX (\w+)", script):
            db.execute(f"DROP INDEX IF EXISTS {index}")
        for table in reversed(re.findall(r"CREATE TABLE (\w+)", script)):
            db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute(f"PRAGMA user_version = {version}")
    db.commit()


def test_jobs_name_their_site(settings, registry):
    with TestClient(create_app(settings, registry)) as c:
        assert add(c, "https://youtu.be/dQw4w9WgXcQ")["site"] == "YouTube"
        assert add(c, "https://www.example.org/a.zip")["site"] == "example.org"
    db = sqlite3.connect(settings.db_path)
    rewind(db, 5)  # as before schema 6, with a gallery-dl job titled by its folder's path
    db.execute(
        "UPDATE jobs SET tool = 'gallerydl', title = 'flickr/someone' WHERE url LIKE '%.org%'"
    )
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        jobs = c.get("/api/jobs").json()
        assert {job["site"] for job in jobs} == {"YouTube", "example.org"}
        assert [job["title"] for job in jobs if job["tool"] == "gallerydl"] == ["someone"]
        assert not any(job["refresh_hours"] for job in jobs)  # (all were listed again, before)


def test_socks5_profiles_become_socks5h(settings, registry, caplog):
    """socks5:// is turned down (the tools would look up names here, around the proxy), and
    those an older dl-ui saved are socks5h:// once it starts, saying so."""
    with TestClient(create_app(settings, registry)) as c:
        body = {"name": "Old", "url": "socks5://u:p@10.0.0.2:9050"}
        res = c.post("/api/proxies", json=body)
        assert res.status_code == 422 and "use socks5h://" in res.json()["detail"]
        assert c.post(
            "/api/proxies", json={**body, "url": "socks5h://u:p@10.0.0.2:9050"}
        ).is_success
        c.post("/api/proxies", json={"name": "Web", "url": "http://10.0.0.3:3128"})
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE proxies SET url = 'socks5://u:p@10.0.0.2:9050' WHERE name = 'Old'")
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        profiles = c.get("/api/proxies").json()["profiles"]
    urls = {p["name"]: p["url"] for p in profiles if p["id"] != "direct"}
    assert urls == {"Old": "socks5h://u:••••@10.0.0.2:9050", "Web": "http://10.0.0.3:3128"}
    assert "'Old' is socks5h:// now" in caplog.text


def test_sites_named_by_yt_dlp_are_named_again(settings, registry):
    """Before 2.1, yt-dlp's sites were named after its extractors ("Rumblechannel"): by their
    domains now."""
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, "https://rumble.com/c/Styxhexenhammer666")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET site = 'Rumblechannel' WHERE id = ?", (job["id"],))
    rewind(db, before("UPDATE jobs SET site = NULL"))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert c.get(f"/api/jobs/{job['id']}").json()["site"] == "Rumble"


def test_megas_links_are_named_again(settings, registry):
    """MEGA's links were named "MEGA" at first, then "Mega" (2.x to 3.0): "MEGA" now, as MEGA
    writes it. Other sites are as they were."""
    with TestClient(create_app(settings, registry)) as c:
        mega = add(c, "https://mega.nz/file/AbCdEfGh#0123456789abcdefghijklmnopqrstuvwxyzABCDEFG")
        other = add(c, "https://www.example.org/a.zip")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET site = 'Mega' WHERE id = ?", (mega["id"],))
    db.execute("UPDATE jobs SET site = 'Example' WHERE id = ?", (other["id"],))
    rewind(db, before("WHERE site = 'Mega'"))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        sites = {job["id"]: job["site"] for job in c.get("/api/jobs").json()}
        assert (sites[mega["id"]], sites[other["id"]]) == ("MEGA", "Example")


def test_videos_named_by_their_links_are_named_again(settings, registry):
    """Before 2.1, yt-dlp's videos listed by their links alone (no titles or ids) were named
    by them: by what follows the links' last "/" now."""
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, "https://s.test/someone")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET tool = 'ytdlp' WHERE id = ?", (job["id"],))
    links = ["https://s.test/videos/first/", "https://s.test/view.php?key=a%20b", "https://s.test"]
    names = [*links, "v4", "A title"]
    rows = [*links, "v4", "https://s.test/titled"]
    db.executemany(
        "INSERT INTO items (job_id, idx, key, name) VALUES (?, ?, ?, ?)",
        [(job["id"], n, key, name) for n, (key, name) in enumerate(zip(rows, names, strict=True))],
    )
    rewind(db, before("named by them: by"))
    db.close()
    with TestClient(create_app(settings, registry)):
        pass
    db = sqlite3.connect(settings.db_path)
    found = db.execute("SELECT name FROM items WHERE job_id = ? ORDER BY idx", (job["id"],))
    assert [name for (name,) in found] == ["first", "view.php?key=a%20b", "s.test", "v4", "A title"]
    db.close()


def test_listings_counted_before_38_are_counted_again(settings, registry):
    """An older dl-ui didn't count which of a job's chosen files its site no longer has (nor, 3.0,
    the size of all of them, chosen or not): counted as it starts."""
    with TestClient(create_app(settings, registry)) as c:
        body = {
            "url": "https://a.b/g",
            "tool": "dummy",
            "paused": True,
            "options": {"files": "a,b"},
        }
        job = wait_listed(c, c.post("/api/jobs", json=body).json()[0]["id"])
    db = sqlite3.connect(settings.db_path)
    since = ("size_all", "unsized_all", "missing")
    listing = {k: v for k, v in job["listing"].items() if k not in since}
    db.execute("UPDATE jobs SET listing = ? WHERE id = ?", (json.dumps(listing), job["id"]))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        again = c.get(f"/api/jobs/{job['id']}").json()["listing"]
        assert [again[key] for key in since] == [300, 0, 0]
        assert again | listing == again  # (the rest as it was)


def test_files_listed_before_38_are_their_jobs_profiles(settings, registry):
    """Whom their links were given to: the profile their job has as dl-ui is updated, at its
    address (``RunContext.via``), so that they aren't used through another."""
    with TestClient(create_app(settings, registry)) as c:
        body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": {"files": "a"}}
        one = {"name": "One", "url": "http://127.0.0.1:9001"}
        for way in (c.post("/api/proxies", json=one).json()["id"], "direct"):
            wait_listed(c, c.post("/api/jobs", json={**body, "proxy": way}).json()[0]["id"])
            body["url"] += "g"
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET tool = 'ytdlp'")
    rewind(db, before("items ADD COLUMN via"))
    db.close()
    with TestClient(create_app(settings, registry)):
        pass
    db = sqlite3.connect(settings.db_path)
    caches = sorted(path.name for path in (settings.config_dir / "cache" / "profiles").iterdir())
    assert sorted(via for (via,) in db.execute("SELECT via FROM items")) == caches
    assert caches[0] == "direct" and caches[1].startswith("one-")
    db.close()


def test_a_profiles_mega_quota_is_kept_across_restarts(settings, registry):
    """Until when MEGA's transfer quota is used up on each profile: kept, as long as it's to come;
    in the queue's state; forgotten as it's checked again and isn't, or its profile is deleted."""
    later = now(3600)
    with TestClient(create_app(settings, registry)) as c:
        manager = c.app.state.services.manager
        c.portal.call(manager.quotas.note, "direct", later)
        c.portal.call(manager.quotas.note, "gone-by", now(-60))
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {"direct": later}
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {"direct": later}
        # Checked again with none of its MEGA files to ask about: nothing waits for it
        assert c.post("/api/proxies/direct/mega-quota/check").json() == {"until": None}
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {}
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {}


class Titled(Dummy):
    """Finds its title with a command, as yt-dlp and gallery-dl do; ``fail`` fails it."""

    id = name = "titled"
    quick_title = True

    async def find_title(self, url, options, ctx, run):  # type: ignore[no-untyped-def]
        script = "import sys; sys.exit(sys.argv[1]) if sys.argv[1] else print('My channel')"
        return (await run([sys.executable, "-c", script, options["fail"]])).strip()


class Cursored(Dummy):
    """Says where it stopped as its site fails (as gallery-dl's extractors do), and notes where
    each of its runs started."""

    id = name = "cursored"

    def build_command(self, url, options, ctx):  # type: ignore[no-untyped-def]
        with (ctx.job_dir / "starts.txt").open("a") as starts:
            starts.write(f"{ctx.last.get('cursor', '-')}\n")
        return super().build_command(url, options, ctx)

    def parse_line(self, line, stream, state, ctx):  # type: ignore[no-untyped-def]
        if line.startswith("ERROR: "):
            state.update(cursor="page-2")
        return super().parse_line(line, stream, state, ctx)


def test_a_run_its_site_failed_goes_on_from_where_it_stopped(
    settings, registry, monkeypatch, tmp_path
):
    """Its next run alone starts there (retried by itself, or by hand), and once the job is
    completed, its runs start at the start again."""
    monkeypatch.setattr(runs, "RETRIES", (2, 0))
    registry.add(Cursored())
    fail = tmp_path / "fail.txt"
    fail.write_text("HTTP Error 429: Too Many Requests")
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, tool="cursored", fail=f"@{fail}")
        failed = wait_job(c, job["id"], until=("failed",))
        assert failed["stats"]["cursor"] == "page-2" and failed["attempts"] == 3
        fail.write_text("")
        c.post(f"/api/jobs/{job['id']}/retry")
        done = wait_job(c, job["id"])
        assert done["status"] == "completed" and "cursor" not in done["stats"]
        starts = (settings.jobs_dir / job["id"] / "starts.txt").read_text().split()
        assert starts == ["-", "page-2", "page-2", "page-2"]


def test_waiting_jobs_find_their_titles(settings, registry):
    registry.add(Titled())
    with TestClient(create_app(settings, registry)) as c:
        c.post("/api/queue/pause")
        titled = add(c, tool="titled")
        failing = add(c, "https://a.b/d", tool="titled", fail="Not Found")
        for _ in range(100):
            if (job := c.get(f"/api/jobs/{titled['id']}").json())["title"]:
                break
            time.sleep(0.05)
        assert job["title"] == "My channel"
        logged = c.get(f"/api/jobs/{titled['id']}/log").text
        assert "=== finding the title" in logged and "\nMy channel\n" in logged  # (whole)
        assert "\n[dl-ui] title: My channel\n=== exit code 0 · " in logged
        for _ in range(100):  # then the other one's turn: it fails, and keeps showing its link
            if "Not Found" in c.get(f"/api/jobs/{failing['id']}/log").text:
                break
            time.sleep(0.05)
        assert c.get(f"/api/jobs/{failing['id']}").json()["title"] is None


def test_a_download_finds_its_title_before_its_files_paused_or_not(settings, registry):
    """Added, paused or not, a download's title is looked up at once, as its files are listed:
    it doesn't wait for its list (which names it too, and can take long), nor behind other
    downloads' lists."""
    registry.add(Titled())
    with TestClient(create_app(settings, registry)) as c:
        c.post("/api/queue/pause")  # (those not paused: waiting)
        body = {"urls": [f"https://a.b/{n}" for n in range(6)], "tool": "titled"}
        options = {"titled": {"files": "a,b", "list_delay": "4"}}
        waiting = c.post("/api/jobs", json=body | {"options": options}).json()
        body = {"urls": [f"https://a.b/p{n}" for n in range(6)], "tool": "titled"}
        paused = c.post("/api/jobs", json=body | {"options": options, "paused": True}).json()
        for _ in range(60):
            jobs = [c.get(f"/api/jobs/{job['id']}").json() for job in waiting + paused]
            if all(job["title"] for job in jobs):
                break
            time.sleep(0.05)
        assert [job["title"] for job in jobs] == ["My channel"] * 12
        assert all(job["listing"]["state"] == "listing" for job in jobs)  # (their lists: on)
        for job in jobs:
            c.delete(f"/api/jobs/{job['id']}")


def test_job_validation(client):
    assert client.post("/api/jobs", json={"urls": []}).status_code == 422
    assert client.post("/api/jobs", json={"urls": ["sftp://x/y"]}).status_code == 422
    res = client.post("/api/jobs", json={"url": "https://a.b/c", "tool": "nope"})
    assert res.status_code == 422
    res = client.post(
        "/api/jobs", json={"url": "https://a.b", "tool": "dummy", "options": {"steps": "0"}}
    )
    assert res.status_code == 422
    assert res.json()["detail"] == "dummy: Steps: invalid value '0'"
    assert (
        client.post("/api/jobs", json={"url": "https://a.b/c", "proxy": "missing"}).status_code
        == 422
    )


def test_links_without_their_scheme(client):
    """A host and a path, or a host beginning with www., is a link without its scheme: https://, but
    http:// for an IP address or localhost; its own options, given by it as written, are its. A
    file's name, or a host alone, isn't one. Auto's picks are for them too, answered as asked."""
    urls = ["a.b/x y.bin\nwww.a.b", "192.168.1.5:8080/files/", "localhost/x"]
    own = {"a.b/x y.bin": {"tool": "curl"}}
    jobs = client.post("/api/jobs", json={"urls": urls, "tool": "dummy", "own": own}).json()
    assert [(j["url"], j["tool"]) for j in jobs] == [
        ("https://a.b/x%20y.bin", "curl"),
        ("https://www.a.b", "dummy"),
        ("http://192.168.1.5:8080/files/", "dummy"),
        ("http://localhost/x", "dummy"),
    ]
    for bare in ("file.txt", "a.b", "v1.2/x"):
        assert client.post("/api/jobs", json={"url": bare, "tool": "dummy"}).status_code == 422
    picks = client.post("/api/resolve", json={"urls": ["a.b/c.zip", "file.txt"]}).json()
    assert [(p["url"], p["tool"]) for p in picks] == [("a.b/c.zip", "curl"), ("file.txt", None)]


def test_dummy_job_lifecycle(client):
    res = client.post(
        "/api/jobs",
        json={"urls": ["https://a.b/1\nhttps://a.b/2", "https://a.b/1"], "tool": "dummy"},
    )
    assert res.status_code == 201
    jobs = res.json()
    assert len(jobs) == 2  # split on newlines, de-duplicated
    for job in jobs:
        done = wait_job(client, job["id"])
        assert (done["status"], done["progress"], done["attempts"]) == ("completed", 100.0, 1)
    log = client.get(f"/api/jobs/{jobs[0]['id']}/log").text
    assert "DONE" in log
    assert "PROGRESS 1 3" not in log  # progress lines stay out of the log


def test_permanent_failure_manual_retry_and_remove(client):
    job = add(client, fail="HTTP Error 404: Not Found")
    done = wait_job(client, job["id"])
    assert (done["status"], done["error"], done["exit_code"]) == (
        "failed",
        "HTTP Error 404: Not Found",
        1,
    )
    res = client.post(f"/api/jobs/{job['id']}/retry", json={"options": {"fail": ""}})
    assert res.status_code == 200
    done = wait_job(client, job["id"])
    assert (done["status"], done["attempts"]) == ("completed", 1)
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404


def test_a_removed_jobs_partial_files_are_held(client, settings):
    """Removing a job holds the partial files it left (as its tool names them), hidden beside
    where they were: not a file downloaded, nor one of a file that another job has listed and
    not downloaded, and none while another job of the same link and tool may resume them; Clear
    done, those of the jobs it removes. A job of the same link and tool has them put back for its
    run: hidden again after, if it left them as they were (else they're its own). Held for 30
    days, they're deleted."""
    folder = settings.download_dir / "dummy"
    folder.mkdir(parents=True)
    manager, db = client.app.state.services.manager, client.app.state.services.store.db

    def job(url: str, files: str = "", **options: str) -> str:
        body = {"url": url, "tool": "dummy", "paused": True, "options": {"files": files, **options}}
        job_id = client.post("/api/jobs", json=body).json()[0]["id"]
        return wait_listed(client, job_id)["id"] if files else job_id

    def shown() -> list[str]:
        return sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))

    def held() -> list[str]:
        return sorted(p.name for p in folder.iterdir() if p.name.startswith(".dl-ui-held-"))

    first, second = job("https://a.b/1", "a,b,c"), job("https://a.b/2", "c,d")
    for name in ("a.bin.part", "b.bin.part", "c.bin.part", "d.bin.part", "a.bin"):
        (folder / name).write_bytes(b"x")
    assert client.delete(f"/api/jobs/{first}").status_code == 204
    assert shown() == ["a.bin", "c.bin.part", "d.bin.part"] and len(held()) == 2
    client.post(f"/api/jobs/{second}/cancel")
    again = job("https://a.b/2")  # (the same link, with the same tool: it resumes them)
    assert client.delete(f"/api/jobs/{second}").status_code == 204
    assert shown() == ["a.bin", "c.bin.part", "d.bin.part"] and len(held()) == 2
    client.delete(f"/api/jobs/{again}")
    last = job("https://a.b/3", "c,d")
    client.post(f"/api/jobs/{last}/cancel")
    assert client.post("/api/jobs/clear").json() == {"removed": [last]}
    assert shown() == ["a.bin"] and len(held()) == 4
    # The first link again: a's and b's put back as it runs; a's carried on (written to), its own
    back = job("https://a.b/1", "a,b,c", delay="1")
    client.post(f"/api/jobs/{back}/resume")
    for _ in range(200):
        if shown() == ["a.bin", "a.bin.part", "b.bin.part"]:
            break
        time.sleep(0.02)
    assert shown() == ["a.bin", "a.bin.part", "b.bin.part"] and len(held()) == 2
    with (folder / "a.bin.part").open("ab") as part:
        part.write(b"more")
    assert wait_job(client, back, timeout=10)["status"] == "completed"
    assert shown() == ["a.bin", "a.bin.part"] and len(held()) == 3
    assert (folder / "a.bin.part").read_bytes() == b"xmore"
    # 30 days on, those held are deleted
    rows = client.portal.call(db.fetchall, "SELECT path FROM held")
    assert sorted(Path(row[0]).name for row in rows) == ["b.bin.part", "c.bin.part", "d.bin.part"]
    client.portal.call(db.execute, "UPDATE held SET held_at = ?", (now(-partials.HOLD),))
    client.portal.call(manager.partials.purge)
    assert shown() == ["a.bin", "a.bin.part"] and held() == []
    assert client.portal.call(db.fetchall, "SELECT path FROM held") == []


def test_held_files_put_back_as_dl_ui_stopped_are_hidden_again(settings, registry):
    """Held files that a run had put back as dl-ui stopped (killed, say): hidden again as it
    starts, if they're as they were; the others are their job's own."""
    folder = settings.download_dir / "dummy"
    folder.mkdir(parents=True)
    sql = (
        "INSERT INTO held (path, hidden, tool, link, held_at, size, mtime)"
        " VALUES (?, ?, 'dummy', 'a.b/1', ?, ?, ?)"
    )
    with TestClient(create_app(settings, registry)) as c:
        db = c.app.state.services.store.db
        for name in ("a.bin.part", "b.bin.part"):
            (folder / name).write_bytes(b"x")
            info = (folder / name).stat()
            row = (str(folder / name), str(folder / f".dl-ui-held-{name}"), now())
            c.portal.call(db.execute, sql, (*row, info.st_size, info.st_mtime_ns))
    (folder / "b.bin.part").write_bytes(b"xmore")  # (its job carried on from it)
    with TestClient(create_app(settings, registry)) as c:
        db = c.app.state.services.store.db
        rows = c.portal.call(db.fetchall, "SELECT path, hidden, size FROM held")
    assert [(Path(p).name, Path(h).name, size) for p, h, size in rows] == [
        ("a.bin.part", ".dl-ui-held-a.bin.part", None)
    ]
    assert sorted(p.name for p in folder.iterdir()) == [".dl-ui-held-a.bin.part", "b.bin.part"]


def test_transient_failures_are_retried(client, monkeypatch):
    monkeypatch.setattr(runs, "RETRIES", (2, 0))
    job = add(client, fail="HTTP Error 503: Service Unavailable")
    done = wait_job(client, job["id"], until=("failed",))
    assert done["attempts"] == 3  # the first run and two retries
    assert done["retry_at"] is None


@pytest.mark.parametrize(
    ("retries", "tries", "wait"),
    [
        ((3, 300), 3, 300),
        ((3, 300), 4, None),
        ((0, 60), 1, None),
        ((None, 60), 99, 60),
        (None, 3, 300),
    ],
)
def test_a_download_that_fails_is_tried_again_as_settings_say(retries, tries, wait):
    """So many times (or with no end), so far apart; as by default (3, 5 min) till they're set."""
    assert runs.retry_in(retries, tries) == wait


def test_retries_are_set_in_settings_and_kept(settings, registry):
    """Settings' Retries: how many times a download that fails is tried again by itself (null: no
    end), and how far apart, one of those offered; what's given changes alone, and they're kept
    as dl-ui starts again. None: it fails at once."""
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["retries"] == {"max": 3, "every": 300}

        def put(body: dict) -> httpx2.Response:
            return c.put("/api/settings", json={"retries": body})

        assert put({"max": None}).json()["retries"] == {"max": None, "every": 300}
        assert put({"max": 0}).json()["retries"] == {"max": 0, "every": 300}
        assert put({"every": 7200}).json()["retries"] == {"max": 0, "every": 7200}
        for wrong in ({"max": 11}, {"max": -1}, {"every": 61}, {"every": None}):
            assert put(wrong).status_code == 422, wrong
        job = add(c, fail="HTTP Error 503: Service Unavailable")
        done = wait_job(c, job["id"], until=("failed",))
        assert (done["attempts"], done["retry_at"]) == (1, None)
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["retries"] == {"max": 0, "every": 7200}


def finished(client, job_id: str, **expect) -> dict:
    """The job once it's finished as expected (completed, say, with nothing more to retry)."""
    for _ in range(400):
        job = client.get(f"/api/jobs/{job_id}").json()
        if all(job.get(key) == value for key, value in expect.items()):
            return job
        time.sleep(0.05)
    raise AssertionError(f"not {expect}: {job}")


def test_a_file_that_fails_leaves_the_others_done(client, monkeypatch, tmp_path):
    """A file that fails, not for good, leaves its download's others done: the file's marked with
    why, and is tried again by itself (as Settings' Retries say); the download waits for that, as
    one to be tried again whole does (no error of its own), and is completed once it's in."""
    monkeypatch.setattr(runs, "RETRIES", (1, 2))
    broken = tmp_path / "broken.txt"
    broken.write_text("b")
    job = add_paused(client, files="a,b,c", broken=f"@{broken}")
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    waits = finished(client, job["id"], status="queued", attempts=1)
    assert (waits["listing"]["done"], waits["listing"]["failed"]) == (2, 1)
    assert waits["stats"]["files_failed"] == 1 and waits["error"] is None
    assert waits["retry_at"] > now() and waits["finished_at"] is None  # (in 2 s)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["key"], i["done"], i["selected"], i["failed"]) for i in items] == [
        ("a", True, True, None),
        ("b", False, True, "503 Service Unavailable"),
        ("c", True, True, None),
    ]
    broken.write_text("")  # (the site has it again)
    done = finished(client, job["id"], status="completed", retry_at=None)
    assert (done["listing"]["done"], done["listing"]["failed"]) == (3, 0)
    assert done["stats"]["files_failed"] == 0
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["key"], i["done"], i["failed"]) for i in items][1] == ("b", True, None)


def test_files_that_keep_failing_wait_for_a_retry_by_hand(client, monkeypatch, tmp_path):
    """Tried again by themselves as often as Settings' Retries say, files that keep failing are
    left as they are, and the job is failed, for them, until it's retried by hand. A job not
    listed too."""
    monkeypatch.setattr(runs, "RETRIES", (2, 0))
    broken = tmp_path / "broken.txt"
    broken.write_text("b")
    job = add(client, files="a,b", broken=f"@{broken}")
    done = finished(client, job["id"], status="failed", retry_at=None, attempts=3)
    assert done["stats"]["files_failed"] == 1 and "retry_files" not in done["stats"]
    broken.write_text("")
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    done = finished(client, job["id"], status="completed", attempts=1)
    assert done["stats"].get("files_failed", 0) == 0 and done["retry_at"] is None


def test_a_download_whose_files_are_there_already_is_finished(client, settings, monkeypatch):
    """A download whose chosen files are all downloaded as it's listed (its link added again,
    its files there from before), unavailable ones aside: finished, paused or waiting, with no
    run of its tool (failed, for those that are unavailable). One with a file to fetch still
    waits, as it was."""
    monkeypatch.setattr(Dummy, "done_keys", lambda self, ctx: {"a", "b"})
    monkeypatch.setattr(Dummy, "gone_keys", lambda self, ctx: {"c": "Removed by its site"})
    client.post("/api/queue/pause")  # (held: one that waits isn't run)

    def added(url: str, files: str, paused: bool) -> dict:
        body = {"url": url, "tool": "dummy", "options": {"files": files}, "paused": paused}
        res = client.post("/api/jobs", json=body)
        assert res.status_code == 201, res.text
        return res.json()[0]

    paused = added("https://a.b/paused", "a,b,c", paused=True)
    waiting = added("https://a.b/waiting", "a,b", paused=False)
    left = added("https://a.b/left", "a,b,x", paused=True)
    for job, gone in ((paused, 1), (waiting, 0)):
        done = wait_job(client, job["id"], until={"failed" if gone else "completed"})
        assert done["progress"] == 100 and done["finished_at"] and done["error"] is None
        assert done["retry_at"] is None
        assert (done["listing"]["done"], done["listing"]["gone"]) == (2, gone)
        assert done["stats"]["saved"] == done["listing"]["done_size"]
        assert "run" not in [step for step, *_ in routes(settings.jobs_dir / job["id"])]
    assert wait_listed(client, left["id"])["status"] == "paused"  # (x isn't there: to fetch)


def test_a_download_left_paused_with_all_its_files_is_finished_as_dl_ui_starts(settings, registry):
    """One an older dl-ui left paused or waiting, all of its chosen files downloaded (at 100%):
    finished as dl-ui starts again."""
    with TestClient(create_app(settings, registry)) as c:
        body = {"url": "https://a.b/c", "tool": "dummy", "options": {"files": "a,b"}}
        job = c.post("/api/jobs", json={**body, "paused": True}).json()[0]
        assert wait_listed(c, job["id"])["status"] == "paused"
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE items SET done = 1 WHERE job_id = ?", (job["id"],))  # (as it was)
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert wait_job(c, job["id"], until={"completed"})["progress"] == 100


def test_a_download_failed_for_its_files_is_kept_till_theyre_in(client, monkeypatch, tmp_path):
    """Failed for its files alone, a download stays as Clear done goes by (it clears completed
    and cancelled ones); none of those files chosen any more, it's completed, with the rest."""
    monkeypatch.setattr(runs, "RETRIES", (0, 0))  # (tried again by hand alone)
    broken = tmp_path / "broken.txt"
    broken.write_text("b")
    job = add_paused(client, files="a,b,c", broken=f"@{broken}")
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    done = finished(client, job["id"], status="failed")
    assert (done["error"], done["retry_at"], done["listing"]["failed"]) == (None, None, 1)
    client.post("/api/jobs/clear")
    assert client.get(f"/api/jobs/{job['id']}").status_code == 200  # (kept)
    assert client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 2]}).status_code == 200
    done = client.get(f"/api/jobs/{job['id']}").json()
    assert (done["status"], done["progress"], done["listing"]["failed"]) == ("completed", 100.0, 0)
    assert done["stats"]["files_failed"] == 0 and done["retry_at"] is None
    client.post("/api/jobs/clear")
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404


def test_choosing_as_a_download_waits_to_try_files_again(client, monkeypatch, tmp_path):
    """As it waits to try a file of it that failed again, one chosen besides has it run at once,
    for both; so does one asked for now. The one that failed no longer chosen, there's nothing to
    wait for: it's completed, with the rest."""
    monkeypatch.setattr(runs, "RETRIES", (9, 3600))
    broken = tmp_path / "broken.txt"
    broken.write_text("b")
    job = add_paused(client, files="a,b,c,d", broken=f"@{broken}")
    wait_listed(client, job["id"])
    items = f"/api/jobs/{job['id']}/items"
    for asked, (selected, attempts, done) in {
        "resume": ([0, 1], 1, 1),
        "": ([0, 1, 2], 2, 2),
        "items/3/now": (None, 1, 3),  # (asked for by hand: its tries count from the first)
    }.items():
        if selected:
            assert client.put(items, json={"selected": selected}).status_code == 200
        if asked:
            assert client.post(f"/api/jobs/{job['id']}/{asked}").status_code == 200
        waits = finished(client, job["id"], status="queued", attempts=attempts)
        assert (waits["listing"]["done"], waits["listing"]["failed"]) == (done, 1)
        assert waits["retry_at"] > now(3000) and waits["error"] is None
    assert client.put(items, json={"selected": [0, 2, 3]}).status_code == 200
    ended = client.get(f"/api/jobs/{job['id']}").json()
    assert (ended["status"], ended["retry_at"], ended["listing"]["done"]) == ("completed", None, 3)
    assert ended["finished_at"] and ended["stats"]["files_failed"] == 0


def test_downloads_completed_with_failed_files_before_are_failed(settings, registry):
    """Those that completed with files that failed, before (3.4), are failed as dl-ui starts:
    a listed one by its chosen files', counted; one not listed, by its run's."""
    with TestClient(create_app(settings, registry)) as c:
        listed, unlisted, fine = (
            add(c, f"https://a.b/{n}") for n in ("listed", "unlisted", "fine")
        )
        for job in (listed, unlisted, fine):
            wait_job(c, job["id"])
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("SET status = 'failed'"))
    ready = json.dumps({"state": "ready", "failed": 2, "total": 5})
    db.execute("UPDATE jobs SET listing = ? WHERE id = ?", (ready, listed["id"]))
    stats = json.dumps({"files_failed": 1})
    db.execute("UPDATE jobs SET listing = 'null', stats = ? WHERE id = ?", (stats, unlisted["id"]))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        status = {j["id"]: j["status"] for j in c.get("/api/jobs").json()}
    assert [status[j["id"]] for j in (listed, unlisted, fine)] == ["failed", "failed", "completed"]


def test_downloads_completed_without_some_files_before_are_failed(settings, registry):
    """Those that completed though their site no longer had some of their files, before (3.8), are
    failed as dl-ui starts, for those chosen; one not listed, for those its run found so. One that
    was failed while files of it were to be tried again waits for that."""
    names = ("listed", "left-out", "un", "fine", "waits")
    with TestClient(create_app(settings, registry)) as c:
        added = [add(c, f"https://a.b/{name}", files="a,b") for name in names]
        for job in added:
            assert wait_job(c, job["id"])["listing"]["done"] == 2
    listed, left_out, unlisted, _, waits = added
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("site no longer had some of its files"))
    gone = "UPDATE items SET gone = '404', done = 0, selected = ? WHERE job_id = ? AND key = 'b'"
    db.execute(gone, (1, listed["id"]))
    db.execute(gone, (0, left_out["id"]))
    stats = json.dumps({"files_gone": 1})
    db.execute("UPDATE jobs SET listing = json_remove(listing, '$.missing')")  # (not counted then)
    again = "UPDATE jobs SET status = 'failed', retry_at = ? WHERE id = ?"
    db.execute(again, (now(3600), waits["id"]))
    db.execute("UPDATE jobs SET listing = 'null', stats = ? WHERE id = ?", (stats, unlisted["id"]))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        jobs = {j["id"]: j for j in c.get("/api/jobs").json()}
    status = [jobs[job["id"]]["status"] for job in added]
    assert status == ["failed", "completed", "failed", "completed", "queued"]
    assert jobs[listed["id"]]["listing"]["missing"] == 1
    assert jobs[waits["id"]]["retry_at"] and jobs[waits["id"]]["finished_at"] is None


def test_failed_files_tried_again_meet_a_site_error(client, monkeypatch, tmp_path):
    """A job's files that failed, tried again by themselves, as its site fails before them (a
    429, say): each failed again, why that is; the job waits for them again, then is failed for
    them, no error of its own."""
    # (the first, long enough to see it waiting and make its site fail, before they're tried
    # again: a second was missed on a slow machine, whose GETs took longer; the next, at once)
    monkeypatch.setattr(runs, "RETRIES", (2, 5))
    broken, fail = tmp_path / "broken.txt", tmp_path / "fail.txt"
    broken.write_text("b")
    fail.write_text("")
    job = add_paused(client, files="a,b,c", broken=f"@{broken}", fail=f"@{fail}")
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    waits = finished(client, job["id"], status="queued", attempts=1)
    assert waits["listing"]["failed"] == 1 and waits["retry_at"]
    fail.write_text("!HTTP Error 429: Too Many Requests")
    monkeypatch.setattr(runs, "RETRIES", (2, 0))
    done = finished(client, job["id"], status="failed", retry_at=None, attempts=3)
    assert done["error"] is None and done["listing"]["failed"] == 1
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert items[1]["failed"] == "HTTP Error 429: Too Many Requests"
    assert (settings_dir := client.app.state.services.settings.jobs_dir / job["id"]).is_dir()
    assert (settings_dir / "failed.tsv").read_text().split("\t")[1] == "3"  # (its third run)


def test_a_file_too_slow_is_skipped_for_now(client, settings, monkeypatch, tmp_path):
    """A file under 10 KB/s for a minute (here, a second) is skipped for now: the others come,
    then it's tried again; too slow again, it failed (tried again by itself, later: the job
    waits for it, the others done). Its log says so."""
    monkeypatch.setattr(progress, "TRICKLE_TIME", 1.0)
    slow = tmp_path / "slow.txt"
    slow.write_text("b")
    job = add_paused(client, files="a,b,c", slow=f"@{slow}")
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    waits = finished(client, job["id"], status="queued", attempts=1)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["key"], i["done"], i["failed"]) for i in items] == [
        ("a", True, None),
        ("b", False, progress.TOO_SLOW),
        ("c", True, None),
    ]
    assert waits["retry_at"]  # (by itself, in a minute)
    logged = client.get(f"/api/jobs/{job['id']}/log").text
    assert "b: under 10 KB/s for a minute: skipped for now" in logged
    assert "b: under 10 KB/s for a minute: too slow again" in logged
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["a", "c"]


def test_a_file_too_slow_in_a_run_of_everything(client, settings, monkeypatch):
    """A job whose site lists nothing (a run of everything): the tool leaves the file out
    (gallery-dl's filter), then gets it alone."""
    monkeypatch.setattr(progress, "TRICKLE_TIME", 1.0)
    job = add(client, files="a,b,c", slow="b", unlisted=True)
    waits = finished(client, job["id"], status="queued", attempts=1)
    assert waits["stats"]["files_failed"] == 1 and waits["error"] is None and waits["retry_at"]
    # (each run of everything gets a and c again: the dummy doesn't skip what's there)
    assert set((settings.jobs_dir / job["id"] / "done.txt").read_text().split()) == {"a", "c"}
    alone = add(client, "https://a.b/one", files="b", slow="b", unlisted=True)  # it failed
    waits = finished(client, alone["id"], status="queued", error=progress.TOO_SLOW)
    assert waits["retry_at"]
    client.post(f"/api/jobs/{alone['id']}/cancel")


class Passing(Dummy):
    """Gets none of a run's files but its first (a tool that passes files by, saying nothing)."""

    id = name = "passing"

    def build_command(self, url, options, ctx):  # type: ignore[no-untyped-def]
        if ctx.selection:
            ctx.selection = ctx.selection[:1]
        return super().build_command(url, options, ctx)


def test_chosen_files_a_tool_passed_by_count_as_failed(settings, registry):
    """A job's chosen files that its tool passed by, saying nothing of them, aren't left out
    unsaid: they failed (not downloaded), and are tried again by themselves."""
    registry.add(Passing())
    with TestClient(create_app(settings, registry)) as c:
        job = c.post(
            "/api/jobs",
            json={
                "url": "https://a.b/p",
                "tool": "passing",
                "paused": True,
                "options": {"files": "a,b,c"},
            },
        ).json()[0]
        wait_listed(c, job["id"])
        c.post(f"/api/jobs/{job['id']}/resume")
        waits = finished(c, job["id"], status="queued", attempts=1)
        assert (waits["listing"]["done"], waits["listing"]["failed"]) == (1, 2)
        assert waits["retry_at"]
        items = c.get(f"/api/jobs/{job['id']}/items").json()
        assert [i["failed"] for i in items] == [None, runs.NOT_DOWNLOADED, runs.NOT_DOWNLOADED]


def test_retry_waits_until_due(client, monkeypatch):
    monkeypatch.setattr(runs, "RETRIES", (1, 3600))
    job = add(client, fail="connection reset")
    for _ in range(100):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["retry_at"]:
            break
        time.sleep(0.05)
    assert (job["status"], job["error"], job["attempts"]) == ("queued", "connection reset", 1)
    assert job["retry_at"] > job["created_at"]
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["status"] == "cancelled"


def test_add_paused_choose_files_and_resume(client, settings):
    body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": {"files": "a,b,c"}}
    job = client.post("/api/jobs", json=body).json()[0]
    assert job["status"] == "paused"
    job = wait_listed(client, job["id"])
    assert job["listing"].pop("listed_at") <= now()  # (when to list them again)
    assert job["listing"] == {
        "state": "ready",
        "total": 3,
        "selected": 3,
        "done": 0,
        "gone": 0,
        "size": 600,
        "done_size": 0,
        "unsized": 0,
        "new": 0,
        "failed": 0,
        "size_all": 600,
        "unsized_all": 0,
        "missing": 0,
        "looked_up": True,
    }
    log = client.get(f"/api/jobs/{job['id']}/log").text  # what its listing found
    assert re.search(r"\n\[dl-ui\] 3 files listed\n=== exit code 0 · ", log)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["idx"], i["name"], i["selected"], i["done"]) for i in items] == [
        (0, "a.bin", True, False),
        (1, "b.bin", True, False),
        (2, "c.bin", True, False),
    ]
    assert "listing files" in client.get(f"/api/jobs/{job['id']}/log").text

    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 2]})
    assert res.json()["listing"]["selected"] == 2
    assert client.post(f"/api/jobs/{job['id']}/resume").json()["status"] == "queued"
    done = wait_job(client, job["id"])
    assert done["status"] == "completed"
    assert done["listing"] | {"state": "ready"} == done["listing"]
    assert (done["listing"]["done"], done["listing"]["selected"]) == (2, 2)
    assert (done["listing"]["done_size"], done["stats"]["saved"]) == (400, 400)  # a and c
    # Of all of its files, chosen or not (its card: "2 / 3 files · 400 B / 600 B")
    assert (done["listing"]["total"], done["listing"]["size_all"]) == (3, 600)
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["a", "c"]

    # Downloaded files can't be deselected; choosing the other one re-opens the job.
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1]})
    assert (res.json()["status"], res.json()["progress"]) == ("paused", None)  # not done now
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["selected"], i["done"]) for i in items] == [
        (True, True),
        (True, False),
        (True, True),
    ]
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert (done["listing"]["done"], done["stats"]["saved"]) == (3, 600)  # of all its runs


def test_a_job_goes_on_from_what_it_has(client):
    """Re-opened for another file, a job shows how far it is with all of its chosen files,
    from the start: not 100% (as it was), nor nothing (as its new run is)."""
    options = {"files": "a,b,c", "delay": "0.5"}  # 100, 200 and 300 bytes
    body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": options}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 2]})
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"], timeout=10)["stats"]["saved"] == 400
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1]})
    client.post(f"/api/jobs/{job['id']}/resume")
    for _ in range(100):
        running = client.get(f"/api/jobs/{job['id']}").json()
        if running["status"] == "running" and running["progress"] is not None:
            break
        time.sleep(0.02)
    stats = running["stats"]
    assert (running["progress"], stats["bytes_done"], stats["bytes_total"]) == (66.7, 400, 600)
    assert wait_job(client, job["id"], timeout=10)["stats"]["saved"] == 600


def test_files_downloaded_by_an_older_dl_ui_count_as_big_as_they_are(client, monkeypatch):
    """dl-ui 1.3 didn't keep the sizes of the files it downloaded: re-opened, a job measures
    them on disk, so that it says how much all of its files take."""
    monkeypatch.setattr(Dummy, "sizes", lambda self, ctx, items: {i.key: 1000 for i in items})
    body = {"url": "https://a.b/o", "tool": "dummy", "paused": True, "options": {"files": "a,b"}}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    db = client.app.state.services.store.db
    sql = "UPDATE items SET done = 1, size = NULL WHERE job_id = ? AND key = 'a'"  # as 1.3 left it
    client.portal.call(db.execute, sql, (job["id"],))
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"], timeout=10)["stats"]["saved"] == 2000


def test_pause_a_running_job(client):
    options = {"files": "a,b,c,d,e,f,g,h", "delay": "0.3"}
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/p", "tool": "dummy", "options": options}
    ).json()[0]
    wait_job(client, job["id"], until=("running",))
    for _ in range(200):  # (its files listed first: then the first of them in)
        if (client.get(f"/api/jobs/{job['id']}").json()["listing"] or {}).get("done"):
            break
        time.sleep(0.05)
    client.post(f"/api/jobs/{job['id']}/pause")
    job = wait_job(client, job["id"], until=("paused",))
    job = wait_listed(client, job["id"])
    assert 0 < job["listing"]["done"] < 8  # stopped partway; done files can't be deselected
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [7]})
    pending = res.json()["listing"]["selected"] - res.json()["listing"]["done"]
    assert pending == (0 if job["listing"]["done"] == 8 else 1)
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["selected"]) == ("completed", done["listing"]["done"])


def test_pause_rules(client):
    client.post("/api/queue/pause")
    job = add(client)  # the dummy lists nothing without "files": no listing
    assert client.post(f"/api/jobs/{job['id']}/pause").json()["status"] == "paused"
    assert client.post(f"/api/jobs/{job['id']}/resume").json()["status"] == "queued"
    assert client.post(f"/api/jobs/{job['id']}/resume").status_code == 409
    client.post(f"/api/jobs/{job['id']}/pause")
    assert client.put(f"/api/jobs/{job['id']}/items", json={"selected": []}).status_code == 409
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["status"] == "cancelled"
    job = client.post(f"/api/jobs/{job['id']}/pause").json()  # finished jobs re-open
    assert (job["status"], job["finished_at"]) == ("paused", None)


def test_reopen_a_finished_job(client):
    # It failed after two files (its third too): re-opened, its files are those two done.
    job = add(client, files="a,b,c", broken="c", fail="HTTP Error 404: Not Found")
    assert wait_job(client, job["id"])["status"] == "failed"
    assert client.post(f"/api/jobs/{job['id']}/pause").json()["status"] == "paused"
    job = wait_listed(client, job["id"])
    assert (job["listing"]["total"], job["listing"]["done"]) == (3, 2)
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": []})
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])  # nothing left to download
    assert (done["status"], done["error"]) == ("completed", None)


def test_choose_files_of_a_queued_job(client, settings):
    client.post("/api/queue/pause")
    job = add(client, files="a,b,c")
    assert client.post(f"/api/jobs/{job['id']}/list").json()["status"] == "queued"  # not held
    wait_listed(client, job["id"])
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1]})
    client.post("/api/queue/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b"]
    # Its files can be seen once it's finished, and it stays finished...
    res = client.post(f"/api/jobs/{job['id']}/list").json()
    assert (res["status"], res["listing"]["done"]) == ("completed", 1)
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1]}).json()
    assert res["status"] == "completed"
    # ...until a file it doesn't have is chosen: then it re-opens, paused.
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1]}).json()
    assert (res["status"], res["finished_at"]) == ("paused", None)


def test_choose_files_while_running(client, settings):
    job = add(client, files="a,b,c,d,e,f,g,h", delay="0.5")
    wait_job(client, job["id"], until=("running",))
    wait_listed(client, job["id"], looked_up=False)  # (first, as it was added)
    for _ in range(100):  # files done, and the one it is on, as it goes
        running = client.get(f"/api/jobs/{job['id']}").json()
        if running["listing"]["done"] >= 1:
            break
        time.sleep(0.05)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert items[0]["done"] and items[0]["key"] == "a"
    assert running["stats"]["downloading"][0] in "abcdef"

    # Dropping files from the choice: the tool carries on without them.
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1, 2, 3, 4, 5]})
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["done"]) == ("completed", 6)
    saved = (settings.jobs_dir / job["id"] / "done.txt").read_text().split()
    assert sorted(saved) == list("abcdef")  # each once: an interrupted file resumes


def add_paused(client: TestClient, **options) -> dict:
    body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": options}
    return client.post("/api/jobs", json=body).json()[0]


def test_downloaded_files_play_as_they_are(client, settings, monkeypatch):
    """A downloaded file plays (or shows) as it is: a picture, a video or music, text, with its
    type, in parts as they're asked for (seeking), and opened by itself, a page of no site's (a
    script in it can't run as dl-ui). Files browsers don't show aren't (415), nor one not
    downloaded or no longer on disk, nor one its tool says is outside the download folder
    (404)."""
    data = bytes(range(256)) * 4
    folder = settings.download_dir / "site"
    folder.mkdir(parents=True)
    names = {"pic": "pic.png", "clip": "clip.mp4", "song": "song.m4a", "notes": "notes.txt"}
    names["blob"] = "blob.bin"
    paths = {key: folder / name for key, name in names.items()}
    paths["away"] = settings.config_dir / "away.png"  # (outside the download folder)
    for path in paths.values():
        path.write_bytes(data)

    def where(self, ctx, items):
        return {item.key: str(paths[item.key]) for item in items if item.key in paths}

    monkeypatch.setattr(Dummy, "paths", where)
    job = add_paused(client, files="pic,clip,song,notes,blob,away,later")
    wait_listed(client, job["id"])
    idx = {i["key"]: i["idx"] for i in client.get(f"/api/jobs/{job['id']}/items").json()}
    chosen = [n for key, n in idx.items() if key != "later"]
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": chosen})
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"

    def file(key: str) -> str:
        return f"/api/jobs/{job['id']}/items/{idx[key]}/file"

    res = client.get(file("pic"))
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, data, "image/png")
    assert res.headers["content-disposition"] == 'inline; filename="pic.png"'
    assert res.headers["content-security-policy"].startswith("sandbox;")
    assert res.headers["x-content-type-options"] == "nosniff"
    part = client.get(file("clip"), headers={"Range": "bytes=100-199"})
    assert (part.status_code, part.content) == (206, data[100:200])
    assert (part.headers["content-range"], part.headers["content-type"]) == (
        "bytes 100-199/1024",
        "video/mp4",
    )
    head = client.head(file("song"))
    assert (head.status_code, head.content, head.headers["content-type"]) == (200, b"", "audio/mp4")
    assert head.headers["content-length"] == "1024"
    notes = client.get(file("notes"))  # text by its name (its bytes aren't UTF-8)
    assert notes.headers["content-type"] == "text/plain; charset=windows-1252"
    assert client.get(file("blob")).status_code == 415  # nothing browsers show
    assert client.get(file("away")).status_code == 404  # where dl-ui doesn't serve from
    assert client.get(file("later")).status_code == 404  # not downloaded
    paths["pic"].unlink()
    assert client.get(file("pic")).status_code == 404  # no longer on disk


def test_the_file_being_downloaded_plays_as_far_as_it_has_it(client, settings, monkeypatch):
    """The file a running job is on plays from its file picker: its tool's partial file, as far
    as it has it, as what it's to be (its name says), never kept; no other file not downloaded.
    A player asks for it a part at a time, and gives up if it's another size from one to the next:
    asked for by its size, it's as it was with so many bytes, however many have come since.
    In the download folder too, a partial file is what the name before ``.part`` says."""
    part = settings.download_dir / "dummy" / "a.bin.part"
    monkeypatch.setattr(Dummy, "partial", lambda self, ctx, item, state: str(part))
    job = add_paused(client, files="a,b", delay="3")  # (on each for 3 s)
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    for _ in range(200):
        on = client.get(f"/api/jobs/{job['id']}").json()
        if on["status"] == "running" and on["stats"].get("downloading") == ["a"]:
            break
        time.sleep(0.05)

    def file(idx: int, **kwargs) -> httpx2.Response:
        return client.get(f"/api/jobs/{job['id']}/items/{idx}/file", **kwargs)

    assert file(0).status_code == 404  # (nothing of it yet)
    part.parent.mkdir(parents=True)
    part.write_text("half of a")
    res = file(0)
    assert (res.status_code, res.text) == (200, "half of a")
    assert res.headers["cache-control"] == "no-store"  # (it grows)
    assert res.headers["content-type"] == "text/plain; charset=utf-8"  # (by its start: a.bin's)
    assert file(0, params={"size": 10}).status_code == 409  # (never that big)
    tags = set()
    for more in ("", " and", " the rest"):
        part.write_text(part.read_text() + more)
        a_part = file(0, params={"size": 9}, headers={"Range": "bytes=5-"})
        assert (a_part.status_code, a_part.text) == (206, "of a")
        assert a_part.headers["content-range"] == "bytes 5-8/9"
        half = file(0, params={"size": 9})
        assert (half.status_code, half.text) == (200, "half of a")
        assert half.headers["content-length"] == "9" and "content-range" not in half.headers
        tags |= {a_part.headers["etag"], half.headers["etag"]}
    assert len(tags) == 1  # (the same file, to a player)
    assert file(1).status_code == 404  # not the one it's on
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert browse.kind("A video [a].f137.mp4.part") == "video" and browse.kind("x.part") is None
    assert browse.media_type("1.jpg.part", -1) == "image/jpeg"


def test_the_download_folder_looked_through(client, settings):
    """The download folder is listed a folder at a time: its folders, then its files, by name,
    each file with its size, when it changed and what it is; and each file is shown as browsers
    show it (as a job's files are). Nothing hidden is listed but when asked for (a hidden file's
    shown all the same), nor dl-ui's own folder ever, nor reached, nor anything out of the
    download folder, by ".." or by a link."""
    root = settings.download_dir
    site, gallery = root / "site", root / "site" / "gallery"
    gallery.mkdir(parents=True)
    picture = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(picture, "PNG")
    (gallery / "b.png").write_bytes(picture.getvalue())
    (gallery / "A.mp4").write_bytes(bytes(range(256)) * 4)
    (site / "notes").write_text("h\u00e9llo\n", encoding="utf-8")  # text by what's in it
    (site / "old.srt").write_bytes("caf\u00e9\n".encode("cp1252"))
    (site / "blob").write_bytes(bytes(range(256)))
    (site / "page.html").write_text("<script>alert(1)</script><p>Hi")
    (site / "pic.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (site / "doc.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")
    (site / ".hidden.txt").write_text("hidden")
    (root / ".dl-ui").mkdir(exist_ok=True)
    (root / ".dl-ui" / "own.txt").write_text("dl-ui's own")
    outside = settings.config_dir / "outside.txt"
    outside.write_text("outside")
    (site / "out.txt").symlink_to(outside)  # a link out of the download folder
    (site / "own").symlink_to(root / ".dl-ui")  # into a hidden folder
    (site / "same.txt").symlink_to(site / "notes")  # within it: as any file
    os.mkfifo(site / "pipe")

    top = client.get("/api/files").json()
    assert top == {
        "path": "", "entries": [top["entries"][0]], "counts": {"all": 1, "hidden": 0, "partial": 0}
    }  # fmt: skip
    assert (top["entries"][0]["name"], top["entries"][0]["folder"]) == ("site", True)
    listing = client.get("/api/files", params={"path": "site"}).json()
    assert listing["path"] == "site"
    entries = {entry["name"]: entry for entry in listing["entries"]}
    assert list(entries) == [
        "gallery", "blob", "doc.pdf", "notes", "old.srt", "page.html", "pic.svg", "same.txt"
    ]  # fmt: skip
    assert {name: entry.get("kind") for name, entry in entries.items()} == {
        "gallery": None, "blob": None, "doc.pdf": "pdf", "notes": None, "old.srt": "text",
        "page.html": "page", "pic.svg": "image", "same.txt": "text",
    }  # fmt: skip
    assert entries["notes"]["size"] == 7 and {"size", "files"} <= entries["gallery"].keys()
    assert entries["notes"]["modified"].endswith("+00:00")
    inner = client.get("/api/files", params={"path": "site//gallery/"}).json()
    assert inner["path"] == "site/gallery"
    kinds = [(entry["name"], entry["kind"]) for entry in inner["entries"]]
    assert kinds == [("A.mp4", "video"), ("b.png", "image")]
    for path in (".dl-ui", "site/own", "site/notes", "nope", "site/..", "..", "/etc"):
        assert client.get("/api/files", params={"path": path}).status_code == 404, path
    base = root.resolve()
    assert browse.resolve(base, "site/notes") == base / "site" / "notes"
    for rel in ("site/../site/notes", "../config/outside.txt", "/etc/hostname", "site/\0"):
        assert browse.resolve(base, rel) is None, rel

    def shown(path: str, **kwargs) -> httpx2.Response:
        return client.get(f"/api/files/{path}", **kwargs)

    res = shown("site/gallery/b.png")
    assert (res.status_code, res.content) == (200, picture.getvalue())
    assert res.headers["content-type"] == "image/png"
    assert res.headers["cache-control"] == "private, no-cache"  # (as it is now)
    assert res.headers["content-security-policy"].startswith("sandbox;")
    assert res.headers["x-content-type-options"] == "nosniff"
    part = shown("site/gallery/A.mp4", headers={"Range": "bytes=10-19"})
    assert (part.status_code, part.content) == (206, bytes(range(10, 20)))
    # One that was partial as the page listed it, and is whole by now (it may be playing)
    part = shown("site/gallery/A.mp4.part", headers={"Range": "bytes=10-19"})
    assert (part.status_code, part.content) == (206, bytes(range(10, 20)))
    (root / "site" / "empty.txt").write_bytes(b"")  # a part of it asked for: all of it (none)
    part = shown("site/empty.txt", headers={"Range": "bytes=0-1048575"})
    assert (part.status_code, part.content) == (200, b"")
    head = client.head("/api/files/site/gallery/A.mp4")
    assert (head.headers["content-type"], head.headers["content-length"]) == ("video/mp4", "1024")
    assert shown("site/notes").headers["content-type"] == "text/plain; charset=utf-8"
    assert shown("site/same.txt").text == "h\u00e9llo\n"
    assert shown("site/old.srt").headers["content-type"] == "text/plain; charset=windows-1252"
    # A page, as its text: never a page (Chrome would fetch what its links name to prerender,
    # whatever its policy says); nor is an SVG, but where it's a picture alone (an <img>'s)
    page = shown("site/page.html", headers={"Sec-Fetch-Dest": "document"})
    assert page.headers["content-type"] == "text/plain; charset=utf-8"
    assert page.headers["content-security-policy"].startswith("sandbox;")  # (no scripts)
    assert page.headers["x-page"] == "1" and "x-page" not in shown("site/notes").headers
    for dest, svg in (("image", "image/svg+xml"), ("empty", "image/svg+xml"), ("iframe", None)):
        res = shown("site/pic.svg", headers={"Sec-Fetch-Dest": dest})
        assert res.headers["content-type"] == (svg or "text/plain; charset=utf-8"), dest
        assert res.headers["vary"] == "Sec-Fetch-Dest"
    for opened in ({"Sec-Fetch-Dest": "document"}, {}):  # (in a tab; a browser that doesn't say)
        assert shown("site/pic.svg", headers=opened).headers["content-type"].startswith("text/")
    head = client.head("/api/files/site/pic.svg", headers={"Sec-Fetch-Dest": "empty"})
    assert head.headers["content-type"] == "image/svg+xml"  # (the viewer, asking: an <img>)
    pdf = shown("site/doc.pdf")  # (Safari shows no PDF that's sandboxed)
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-security-policy"] == browse.INERT
    assert shown("site/blob").status_code == 415
    assert shown("site/.hidden.txt").text == "hidden"
    for path in (
        ".dl-ui/own.txt", "site/own/own.txt", "site/out.txt", "site/pipe", "site/gallery",
        "site/%2e%2e/site/notes", "site/nope.txt", "%2fetc/hostname",
    ):  # fmt: skip
        assert shown(path).status_code == 404, path


def held_last(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Where a listing that comes a file at a time (``list_last``) has its last file once it's
    there: till then, it's under way."""
    monkeypatch.setattr(sandbox, "EXTRA_READ", [*sandbox.EXTRA_READ, tmp_path])
    return tmp_path / "last"


def found(client: TestClient, job_id: str, at_least: int) -> list[dict]:
    """A job's files found so far, once there are ``at_least`` that many, while it's listed."""
    for _ in range(200):
        listing = client.get(f"/api/jobs/{job_id}").json()["listing"]
        if listing.get("found", 0) >= at_least:
            break
        time.sleep(0.05)
    assert listing["state"] == "listing", listing
    return client.get(f"/api/jobs/{job_id}/items").json()


@pytest.mark.parametrize("pick", ["one", "all"])
def test_files_are_shown_and_chosen_as_they_are_found(client, monkeypatch, tmp_path, pick):
    """A listing that comes a file at a time is shown as it comes, with how many files there
    are so far (its task too). Chosen meanwhile, the files found after the choice, and those
    the file picker hadn't, come chosen if all those it had are; else unchosen."""
    monkeypatch.setattr(listings, "LISTING_SHOW_INTERVAL", 0.1)
    last = held_last(monkeypatch, tmp_path)
    job = add_paused(client, files="a,b,c,d,e,f", list_each="0.1", list_last=str(last))
    items = found(client, job["id"], 2)
    assert 2 <= len(items) < 6 and all(i["selected"] for i in items)
    assert [i["key"] for i in items] == list("abcdef")[: len(items)]
    tasks = json.dumps(client.get("/api/tasks").json(), ensure_ascii=False)
    assert re.search(r"Listing with dummy · \d found", tasks)
    seen = len(items) - 1  # (one more came, after the file picker last looked)
    chosen = [1] if pick == "one" else list(range(seen))
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": chosen, "seen": seen})
    assert res.json()["listing"]["state"] == "listing"
    last.touch()
    listed = wait_listed(client, job["id"])
    assert listed["listing"]["total"] == 6
    keys = [i["key"] for i in client.get(f"/api/jobs/{job['id']}/items").json() if i["selected"]]
    assert keys == (["b"] if pick == "one" else list("abcdef"))


@pytest.mark.parametrize("pick", ["all", "one"])
def test_a_file_found_as_a_choice_is_saved(client, monkeypatch, pick):
    """One that a job's listing finds as a choice of its files is being saved is as those found
    later are: chosen if all of the others are, else not."""
    job = wait_listed(client, add_paused(client, files="a,b")["id"])
    store = client.app.state.services.store
    save = store.choose_items

    async def as_one_is_found(job_id, *choice):
        await store.merge_items(job_id, [Item("c", "c.bin")])
        await save(job_id, *choice)

    monkeypatch.setattr(store, "choose_items", as_one_is_found)
    url = f"/api/jobs/{job['id']}/items"
    client.put(url, json={"selected": [0, 1] if pick == "all" else [1]})
    keys = [i["key"] for i in client.get(url).json() if i["selected"]]
    assert keys == (["a", "b", "c"] if pick == "all" else ["b"])


def test_sizes_are_looked_up_as_files_are_found(client, monkeypatch, tmp_path):
    """A listing that comes a file at a time has its files' sizes looked up meanwhile, those
    found close together in a part, and shown with them; the rest once it's done."""
    monkeypatch.setattr(listings, "LISTING_SHOW_INTERVAL", 0.1)
    monkeypatch.setattr(listings, "LOOKUP_GATHER", 0.3)
    monkeypatch.setattr(listings, "LOOKUP_SAVE_INTERVAL", 0)  # (each size saved as it's found)
    last = held_last(monkeypatch, tmp_path)
    options = {"list_each": "0.1", "list_last": str(last), "look_up": True}
    job = add_paused(client, files="a,b,c,d,e,f,g,h", **options)
    for _ in range(600):
        listing = client.get(f"/api/jobs/{job['id']}").json()["listing"]
        if listing.get("state") == "listing" and listing.get("size"):
            break
        time.sleep(0.05)
    assert listing["state"] == "listing" and listing["size"] >= 1000, listing  # (counting)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert len(items) < 8 and any(i["size"] for i in items)
    last.touch()
    listing = wait_listed(client, job["id"])["listing"]
    assert (listing["total"], listing["size"], listing["unsized"]) == (8, 8000, 0)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert log.count("looking up sizes") >= 2  # a part at a time, as they came


def test_sizes_go_by_options_changed_as_files_are_found(client, monkeypatch, tmp_path):
    """A listing that comes a file at a time, an option its files' sizes go by changed as
    they're found: those found already are looked up again too, by it."""
    monkeypatch.setattr(listings, "LOOKUP_GATHER", 0.1)
    monkeypatch.setattr(listings, "LOOKUP_SAVE_INTERVAL", 0)
    last = held_last(monkeypatch, tmp_path)
    options = {"list_each": "0.05", "list_last": str(last), "look_up": True}
    job = add_paused(client, files="a,bb,ccc", **options)
    url = f"/api/jobs/{job['id']}"
    wait_until(lambda: any(i["size"] for i in client.get(f"{url}/items").json()))
    resized = client.patch(url, json={"options": {**job["options"], "per_letter": "10"}})
    assert resized.json()["listing"]["state"] == "listing"
    last.touch()
    wait_listed(client, job["id"])
    assert [i["size"] for i in client.get(f"{url}/items").json()] == [10, 20, 30]


def test_a_job_lists_its_files_before_it_downloads(client, settings):
    """A job added (not paused) has its files listed at once: its run waits for them, not
    for their sizes (looked up meanwhile), then downloads them. Paused as it waits, its tool
    never runs, and its files are listed still."""
    for paused in (False, True):
        slowly = "" if paused else "2"  # (its sizes: long after its files are in)
        options = {"files": "a,b,c,d", "list_delay": "1", "look_up": True, "look_delay": slowly}
        job = add(client, f"https://a.b/{paused}", **options)
        assert job["listing"]["state"] == "listing"
        for _ in range(400):
            waiting = client.get(f"/api/jobs/{job['id']}").json()
            if waiting["stats"].get("stage") == "Listing files":
                break
            time.sleep(0.01)
        assert (waiting["status"], waiting["listing"]["state"]) == ("running", "listing")
        if paused:
            client.post(f"/api/jobs/{job['id']}/pause")
            assert wait_job(client, job["id"], until=("paused",))["stats"].get("stage") is None
            listing = wait_listed(client, job["id"])["listing"]
            assert (listing["total"], listing["size"], listing["done"]) == (4, 4000, 0)
            assert "run" not in [step for step, *_ in routes(settings.jobs_dir / job["id"])]
            continue
        done = wait_job(client, job["id"])
        assert done["status"] == "completed" and not done["listing"].get("looked_up")
        assert (done["listing"]["total"], done["listing"]["done"]) == (4, 4)
        steps = [step for step, *_ in routes(settings.jobs_dir / job["id"])]
        assert steps.index("list") < steps.index("look up") and steps.index("list") < steps.index(
            "run"
        )


def test_a_run_waiting_for_its_file_list_is_that_alone_in_the_tasks(client, monkeypatch, tmp_path):
    """In the running tasks, a run waiting for its files to be listed shows as their listing, not
    as a download too (which hasn't begun); once its tool runs, as its download."""
    last = held_last(monkeypatch, tmp_path)
    job = add(client, files="a,b", list_each="0.1", list_last=str(last), delay="0.5")
    url = f"/api/jobs/{job['id']}"

    def kinds() -> list[str]:
        tree = client.get("/api/tasks").json()
        return [
            g["kind"] for p in tree for j in p["jobs"] if j["id"] == job["id"] for g in j["groups"]
        ]

    wait_until(lambda: client.get(url).json()["stats"].get("stage") == "Listing files")
    assert "files" in kinds() and "download" not in kinds()
    last.touch()
    wait_until(lambda: client.get(url).json()["stats"].get("downloading"))
    assert "download" in kinds()
    assert wait_job(client, job["id"])["status"] == "completed"


def test_a_listing_that_failed_is_shown_so(client, tmp_path):
    """Its files couldn't be listed: open pages are told so, not that they're being listed (as
    they are, till then, for a run waiting on them)."""
    bus = client.app.state.services.bus
    events = client.portal.call(bus.subscribe)
    none = tmp_path / "none.txt"
    none.write_text("")
    body = {
        "url": "https://a.b/none",
        "tool": "dummy",
        "paused": True,
        "options": {"files": f"@{none}"},
    }
    job = client.post("/api/jobs", json=body).json()[0]
    assert wait_listed(client, job["id"])["listing"]["state"] == "error"
    seen: list = []

    def drain() -> None:
        while not events.empty():
            name, data = events.get_nowait()
            if name == "job" and data["id"] == job["id"]:
                seen.append(data["listing"])

    try:
        for _ in range(100):
            client.portal.call(drain)
            if seen and seen[-1]["state"] == "error":
                break
            time.sleep(0.05)
    finally:
        client.portal.call(bus.unsubscribe, events)
    assert seen[0]["state"] == "listing"
    assert seen[-1] == {"state": "error", "error": "No files found"}, seen


def test_a_downloads_own_options(client, tmp_path):
    """Changed (from its file picker), they're its runs' from now on, as its tool checks them:
    its files' sizes looked up again if they go by them, its files listed again if its listing
    does (those it had, chosen as they were). A running one's tool runs again with them."""
    job = add_paused(client, files="a,bb", look_up=True)
    assert wait_listed(client, job["id"])["listing"]["size"] == 3000  # (1000 bytes a letter)
    url = f"/api/jobs/{job['id']}"

    def wait_for(test):
        for _ in range(300):
            if test(listing := client.get(url).json()["listing"]):
                return listing
            time.sleep(0.05)
        return listing

    res = client.patch(url, json={"options": {**job["options"], "per_letter": "10"}})
    assert (res.status_code, res.json()["options"]["per_letter"]) == (200, "10")
    listing = wait_for(lambda listing: listing.get("looked_up") and listing["size"] == 30)
    assert (listing["size"], listing["unsized"]) == (30, 0)
    client.put(f"{url}/items", json={"selected": [1]})
    options = {**job["options"], "per_letter": "10", "files": "a,bb,ccc"}
    saved = client.patch(url, json={"options": options})
    assert (saved.status_code, saved.json()["options"]["files"]) == (200, "a,bb,ccc")
    listing = wait_for(lambda listing: listing["total"] == 3 and listing.get("looked_up"))
    items = client.get(f"{url}/items").json()
    assert [(i["name"], i["selected"], i["size"]) for i in items] == [
        ("a.bin", False, 10),
        ("bb.bin", True, 20),
        ("ccc.bin", False, 30),  # (new: not chosen, as not all of them were)
    ]
    # Not as its tool takes them: nothing changes
    bad = client.patch(url, json={"options": {**options, "steps": "x"}})
    assert bad.status_code == 422 and "Steps" in bad.text
    unknown = client.patch(url, json={"options": {**options, "nope": True}})
    assert unknown.status_code == 422 and "unknown option" in unknown.text
    assert client.get(url).json()["options"] == saved.json()["options"]

    # Being listed by the old ones: listed again, by these
    body = {"url": "https://a.b/slow", "tool": "dummy", "paused": True}
    slow = client.post("/api/jobs", json=body | {"options": {"files": "a,b", "list_delay": "1"}})
    slow = slow.json()[0]
    url = f"/api/jobs/{slow['id']}"
    assert client.get(url).json()["listing"]["state"] == "listing"
    assert client.patch(url, json={"options": {**slow["options"], "files": "x,y,z"}}).is_success
    assert wait_listed(client, slow["id"])["listing"]["total"] == 3
    assert [i["name"] for i in client.get(f"{url}/items").json()] == ["x.bin", "y.bin", "z.bin"]

    # Its listing failed: listed again if those it goes by changed (not for its sizes alone)
    none, two = tmp_path / "none.txt", tmp_path / "two.txt"
    none.write_text("")
    two.write_text("a,b")
    body = {"url": "https://a.b/none", "tool": "dummy", "paused": True}
    failed = client.post("/api/jobs", json=body | {"options": {"files": f"@{none}"}}).json()[0]
    url = f"/api/jobs/{failed['id']}"
    assert wait_listed(client, failed["id"])["listing"]["state"] == "error"
    resized = {**failed["options"], "per_letter": "1"}
    assert client.patch(url, json={"options": resized}).json()["listing"]["state"] == "error"
    again = client.patch(url, json={"options": {**resized, "files": f"@{two}"}})
    assert again.json()["listing"] == {"state": "listing"}
    assert wait_listed(client, failed["id"])["listing"]["total"] == 2

    # Running, its tool runs again with them (keeping what it has); but with those its listing
    # alone goes by (its files listed again: the same ones), it goes on
    running = add(client, "https://a.b/run", files="a,b,c,d", delay="2")  # (not done meanwhile)
    url = f"/api/jobs/{running['id']}"
    wait_until(lambda: client.get(url).json()["stats"].get("downloading"))
    listed = {**running["options"], "files": "d,c,b,a"}
    assert client.patch(url, json={"options": listed}).status_code == 200
    wait_until(lambda: "4 files listed again" in client.get(f"{url}/log").text)
    time.sleep(0.5)  # (by now, a tool stopped to run again would have)
    assert client.get(f"{url}/log").text.count("=== attempt") == 1
    faster = client.patch(url, json={"options": {**listed, "delay": "0.01"}})
    assert (faster.status_code, faster.json()["options"]["delay"]) == (200, "0.01")
    assert wait_job(client, running["id"])["status"] == "completed"
    assert client.get(f"{url}/log").text.count("=== attempt") == 2


class _Secretive(Dummy):
    """The dummy, with a password (as gallery-dl has: a folder's)."""

    id = "secretive"
    options = (*Dummy.options, OptionSpec("password", "Password", "text", "", secret=True))


def test_a_downloads_secret_is_never_shown(settings, registry):
    """A download's secret (a folder's password) is never shown as it is, but as its mask; given
    back so (its options, from its sheet; as it's retried), it stands for the one it has, kept;
    another one is set, and none is none."""
    registry.add(_Secretive())
    with TestClient(create_app(settings, registry)) as client:
        body = {"url": "https://a.b/s", "tool": "secretive", "options": {"password": "hunter2"}}
        added = client.post("/api/jobs", json=body)
        job = added.json()[0]
        manager = client.app.state.services.manager

        def kept() -> str:
            return client.portal.call(manager.get_job, job["id"]).options["password"]

        url = f"/api/jobs/{job['id']}"
        done = wait_job(client, job["id"])
        for res in (added, client.get(url), client.get("/api/jobs"), client.get("/api/state")):
            assert "hunter2" not in res.text and MASK in res.text, res.url
        retried = client.post(f"{url}/retry", json={"options": done["options"]}).json()
        assert (retried["options"]["password"], kept()) == (MASK, "hunter2")
        shown = client.patch(url, json={"options": {**done["options"], "steps": "2"}}).json()
        assert (shown["options"]["password"], kept()) == (MASK, "hunter2")
        client.patch(url, json={"options": {**done["options"], "password": "swordfish"}})
        assert kept() == "swordfish"
        cleared = client.patch(url, json={"options": {**done["options"], "password": ""}}).json()
        assert (cleared["options"]["password"], kept()) == ("", "")


def test_a_job_resumed_while_its_files_are_found_gets_those_chosen(
    client, settings, monkeypatch, tmp_path
):
    monkeypatch.setattr(listings, "LISTING_SHOW_INTERVAL", 0.1)
    last = held_last(monkeypatch, tmp_path)
    job = add_paused(client, files="a,b,c,d,e,f", list_each="0.1", list_last=str(last))
    found(client, job["id"], 2)
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1], "seen": 2})
    client.post(f"/api/jobs/{job['id']}/resume")
    last.touch()
    done = wait_job(client, job["id"])
    assert done["status"] == "completed"
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b"]
    wait_listed(client, job["id"])  # (on, after it)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["key"], i["selected"], i["done"]) for i in items] == [
        (k, k == "b", k == "b") for k in "abcdef"
    ]


def test_a_choice_made_as_a_run_waits_for_its_files_doesnt_end_it(
    client, settings, monkeypatch, tmp_path
):
    """A file left out as its job's run waits for the others to be found: the run waits on, then
    gets those chosen (rather than end there, to be tried again a minute later)."""
    monkeypatch.setattr(listings, "LISTING_SHOW_INTERVAL", 0)  # (each one shown as it's found)
    last = held_last(monkeypatch, tmp_path)
    job = add(client, files="a,b,c", list_each="0.1", list_last=str(last))
    found(client, job["id"], 2)
    wait_job(client, job["id"], until=("running",))
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [1], "seen": 2})
    last.touch()
    assert wait_job(client, job["id"])["status"] == "completed"
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b"]


@pytest.mark.parametrize("listed", ["as found", "at its end", "again"])
def test_a_file_found_as_others_are_chosen_comes_as_the_choice_has_it(
    client, monkeypatch, tmp_path, listed
):
    """A file found just as a choice that leaves some out is made comes unchosen, as those
    found after it do (shown as its job's files are found, or as they're all in, or listed
    again): whether all are chosen is asked as it's added, not before (as they were)."""
    monkeypatch.setattr(listings, "LISTING_SHOW_INTERVAL", 0)  # (each one shown as it's found)
    store, chose = client.app.state.services.manager.store, []
    merge = store.merge_items

    async def chosen_meanwhile(job_id, items, *args, **kwargs):  # (as c is found)
        keys = [item.key for item in items]
        if keys == ["b"] and listed == "at its end":  # (c shown once all are in)
            monkeypatch.setattr(listings, "LISTING_SHOW_INTERVAL", 60)
        if "c" in keys and not chose:
            chose.append(await store.choose_items(job_id, {1}, last=1, rest=False))
        return await merge(job_id, items, *args, **kwargs)

    monkeypatch.setattr(store, "merge_items", chosen_meanwhile)
    names = tmp_path / "names"
    names.write_text("a,b" if listed == "again" else "a,b,c")
    job = add_paused(client, files=f"@{names}", list_each="" if listed == "again" else "0.1")
    done = wait_listed(client, job["id"], looked_up=False)
    if listed == "again":
        names.write_text("a,b,c")
        refresh_listing(client, job["id"], done["listing"])
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["key"], i["selected"]) for i in items] == [("a", False), ("b", True), ("c", False)]


def test_a_file_asked_for_now_starts_the_next_run_at_the_start(client):
    """A file asked for now (⚡) may come before where the last run stopped (gallery-dl's cursor,
    kept for the next run): the next one starts at the start."""
    job = add_paused(client, files="a,b")
    wait_listed(client, job["id"])
    store = client.app.state.services.manager.store
    stored = client.portal.call(store.get_job, job["id"])
    stored.stats["cursor"] = "after-b"
    client.portal.call(store.save_job, stored)
    client.post("/api/queue/pause")  # (held: nothing starts meanwhile)
    assert client.post(f"/api/jobs/{job['id']}/items/0/now").status_code == 200
    assert "cursor" not in client.portal.call(store.get_job, job["id"]).stats


def test_a_job_whose_tool_is_gone_shows_none_of_its_options(client):
    """A download whose tool is gone (a plugin's, removed): which of its options are secret isn't
    known, so none is shown; nor is it retried with options (409)."""
    options = {"password": "hunter2", "note": "", "n": 0}
    gone = Job("g1", "https://a.b/g", "gone", "gone", options=options, status="failed")
    client.portal.call(client.app.state.services.manager.store.add_job, gone)
    assert client.get("/api/jobs/g1").json()["options"] == {"password": MASK, "note": "", "n": 0}
    assert client.post("/api/jobs/g1/retry", json={"options": {"note": "x"}}).status_code == 409


def test_download_a_file_now(client, settings):
    unlisted = add(client, "https://a.b/u", files="a,b", delay="0.8", unlisted=True)
    wait_job(client, unlisted["id"], until=("running",))
    assert client.post(f"/api/jobs/{unlisted['id']}/items/1/now").status_code == 404
    client.post(f"/api/jobs/{unlisted['id']}/cancel")
    # Chosen while it's paused, so that it's on its first files as one is asked for (as it ran,
    # it was past them all on a slow runner).
    job = add_paused(client, files="a,b,c,d,e,f,g,h", delay="0.8")
    wait_listed(client, job["id"], looked_up=False)
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1, 2, 3, 4, 5, 6]})
    client.post(f"/api/jobs/{job['id']}/resume")
    wait_job(client, job["id"], until=("running",))
    res = client.post(f"/api/jobs/{job['id']}/items/7/now")  # also chooses it again
    assert res.json()["listing"]["selected"] == 8
    done = wait_job(client, job["id"])
    saved = (settings.jobs_dir / job["id"] / "done.txt").read_text().split()
    assert sorted(saved) == list("abcdefgh")
    assert saved.index("h") < saved.index("g")  # next, then the others in their order
    assert client.post(f"/api/jobs/{job['id']}/items/7/now").status_code == 409  # finished
    assert done["status"] == "completed"


def test_download_a_paused_jobs_file_now(client, settings):
    """A paused job's file asked for now is downloaded by itself (with another asked for meanwhile),
    and the job is paused again, its other files chosen as they were."""
    job = add_paused(client, files="a,b,c,d", delay="0.3")
    wait_listed(client, job["id"], looked_up=False)
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0, 1]})  # (c and d: not chosen)
    res = client.post(f"/api/jobs/{job['id']}/items/2/now")
    assert res.status_code == 200, res.text
    assert res.json()["status"] in ("queued", "running")  # (as a download may start)
    assert res.json()["listing"]["selected"] == 3  # (chosen too)
    assert (
        client.post(f"/api/jobs/{job['id']}/items/3/now").status_code == 200
    )  # (as it waits or runs)
    done = wait_job(client, job["id"], until=("paused",))
    assert sorted((settings.jobs_dir / job["id"] / "done.txt").read_text().split()) == ["c", "d"]
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["key"], i["selected"], i["done"]) for i in items] == [
        ("a", True, False),
        ("b", True, False),
        ("c", True, True),
        ("d", True, True),
    ]
    assert "grab" not in done["stats"] and done["error"] is None
    assert client.post(f"/api/jobs/{job['id']}/items/2/now").status_code == 409  # (downloaded)
    client.post(f"/api/jobs/{job['id']}/resume")  # the rest, as chosen
    assert wait_job(client, job["id"])["status"] == "completed"
    saved = (settings.jobs_dir / job["id"] / "done.txt").read_text().split()
    assert sorted(saved) == ["a", "b", "c", "d"]


def test_a_paused_jobs_files_asked_for_now_at_once(client, settings):
    """A folder's files asked for now (at once): those alone, in one run, then it's paused again,
    its other files chosen as they were. Those downloaded already (or gone) aren't asked for."""
    job = add_paused(client, files="a,b,c,d,e", delay="0.2")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"], looked_up=False)
    client.put(f"{jobs}/items", json={"selected": [0]})  # (b to e: not chosen)
    assert client.post(f"{jobs}/now", json={"items": []}).status_code == 422
    assert client.post(f"{jobs}/now", json={"items": [1, 9]}).status_code == 404  # (no 9)
    res = client.post(f"{jobs}/now", json={"items": [3, 1, 2]})
    assert res.status_code == 200, res.text
    assert res.json()["stats"]["grab"] == [1, 2, 3] and res.json()["listing"]["selected"] == 4
    done = wait_job(client, job["id"], until=("paused",))
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b", "c", "d"]
    assert "grab" not in done["stats"] and done["attempts"] == 1  # (one run)
    items = client.get(f"{jobs}/items").json()
    assert [(i["key"], i["selected"], i["done"]) for i in items] == [
        ("a", True, False),
        ("b", True, True),
        ("c", True, True),
        ("d", True, True),
        ("e", False, False),
    ]
    # Downloaded already: none left to ask for (one alone: as it says)
    res = client.post(f"{jobs}/now", json={"items": [1, 2]})
    assert res.status_code == 409 and "downloaded already" in res.json()["detail"]
    assert client.post(f"{jobs}/now", json={"items": [1]}).json()["detail"] == (
        "That file is downloaded already"
    )
    # Those that are left of a folder's: e alone
    client.post(f"{jobs}/now", json={"items": [3, 4]})
    wait_job(client, job["id"], until=("paused",))
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b", "c", "d", "e"]


def test_a_running_jobs_files_asked_for_now_go_next_at_once(client, settings):
    """A running job's files asked for now (a folder's) are next, in their order, then the
    others in theirs."""
    job = add_paused(client, files="a,b,c,d,e,f", delay="0.4")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"], looked_up=False)
    client.post(f"{jobs}/resume")
    wait_job(client, job["id"], until=("running",))
    assert client.post(f"{jobs}/now", json={"items": [5, 4]}).status_code == 200
    assert wait_job(client, job["id"])["status"] == "completed"
    saved = (settings.jobs_dir / job["id"] / "done.txt").read_text().split()
    assert sorted(saved) == list("abcdef")
    first = saved.index("e")
    assert saved[first : first + 2] == ["e", "f"]  # next, at once
    assert saved[first + 2 :] == [k for k in "abcd" if k not in saved[:first]]  # then the rest


@pytest.mark.parametrize(
    ("then", "saved", "status"),
    [
        ("a new speed limit", "cabd", "completed"),
        ("another asked for", "dabc", "completed"),
        ("too slow", "abd", "queued"),  # (c: tried again later)
        ("one fails", "dab", "queued"),  # (c, of c and d)
    ],
)
def test_a_file_asked_for_now_is_next_till_its_in(
    client, settings, monkeypatch, tmp_path, then, saved, status
):
    """A running job's file asked for now (c) is the next, though its tool starts over before it's
    in: asked for just as the tool's files were read (so that it starts only to be stopped), or for
    a new speed limit. Not once another is asked for, nor once it's skipped as too slow, or failed:
    the others go on."""
    manager = client.app.state.services.manager
    c, list_items, asked = tmp_path / "c", manager.store.list_items, []
    c.write_text("c")

    async def as_theyre_read(job_id, pending=False):  # type: ignore[no-untyped-def]
        if pending and not asked:
            now = [2, 3] if then == "one fails" else [2]
            asked.append(await manager.choosing.download_now(job_id, now))
        return await list_items(job_id, pending)

    if then == "too slow":
        monkeypatch.setattr(progress, "TRICKLE_TIME", 1.0)
    # (c trickles in till it's stopped, or fails, while the file says so)
    job = add_paused(client, files="a,b,c,d", **{"broken" if "fails" in then else "slow": f"@{c}"})
    wait_listed(client, job["id"])
    monkeypatch.setattr(manager.store, "list_items", as_theyre_read)
    client.post(f"/api/jobs/{job['id']}/resume")
    if status == "completed":
        for _ in range(100):  # (its tool on it)
            if client.get(f"/api/jobs/{job['id']}").json()["stats"].get("file_bytes"):
                break
            time.sleep(0.05)
        c.write_text("")
        if then == "another asked for":
            client.post(f"/api/jobs/{job['id']}/items/3/now")
        else:
            assert client.put("/api/settings", json={"speed_limit": "5M"}).status_code == 200
    finished(client, job["id"], status=status, attempts=1)
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == list(saved)


def test_a_paused_jobs_file_asked_for_now_goes_before_those_waiting(client, settings):
    """It waits for a download to end, as the others do, but goes first."""
    assert client.put("/api/settings", json={"max_active": 1}).status_code == 200
    busy = add(client, url="https://a.b/1", files="x", delay="30")
    wait_job(client, busy["id"], until=("running",))
    waiting = add(client, url="https://a.b/2", files="y", delay="5")  # (not done in a moment)
    job = add_paused(client, files="a,b")
    wait_listed(client, job["id"], looked_up=False)
    client.post(f"/api/jobs/{job['id']}/items/1/now")
    assert client.get(f"/api/jobs/{waiting['id']}").json()["status"] == "queued"
    client.post(f"/api/jobs/{busy['id']}/cancel")
    wait_job(client, job["id"], until=("paused",))
    after = client.get(f"/api/jobs/{waiting['id']}").json()
    assert after["status"] in ("queued", "running"), after  # (it'd be done, had it gone first)
    client.post(f"/api/jobs/{waiting['id']}/cancel")
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b"]


@pytest.mark.parametrize("given", [True, False])
def test_a_paused_job_getting_files_now_resumed_goes_on(client, settings, monkeypatch, given):
    """Resumed as it gets files asked for now (its ⚡), a paused job goes on with the others once
    they're in, as it runs: nothing stops, it isn't paused after them. They're first, whether its
    tool was given them already or not yet (resumed as its run began)."""
    if not given:  # (its tool given its files a moment late, so that it's resumed before)
        batch = runs.Run._batch

        async def late(self, tried):  # type: ignore[no-untyped-def]
            await asyncio.sleep(0.5)
            return await batch(self, tried)

        monkeypatch.setattr(runs.Run, "_batch", late)
    job = add_paused(client, files="a,b,c,d", delay="0.6")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"], looked_up=False)
    client.post(f"{jobs}/now", json={"items": [2, 3]})
    running = wait_job(client, job["id"], until=("running",))
    assert running["stats"]["grab"] == [2, 3]
    for _ in range(100 if given else 0):  # (its tool on the first of them)
        if client.get(jobs).json()["stats"].get("downloading"):
            break
        time.sleep(0.05)
    resumed = client.post(f"{jobs}/resume")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "running" and "grab" not in resumed.json()["stats"]
    assert wait_job(client, job["id"])["status"] == "completed"
    saved = (settings.jobs_dir / job["id"] / "done.txt").read_text().split()
    assert saved[:2] == ["c", "d"] and sorted(saved) == list("abcd")  # (those first, then the rest)
    assert client.get(jobs).json()["attempts"] == 1  # (one run: nothing stopped)


def test_a_paused_job_waiting_to_get_files_now_resumed(client, settings):
    """Resumed as it waits to get files asked for now: those first as it runs (still ahead of
    the jobs waiting), then the others; another asked for meanwhile, first too. Paused by hand
    before it runs, it's as it was: no files first."""
    assert client.put("/api/settings", json={"max_active": 1}).status_code == 200
    busy = add(client, url="https://a.b/1", files="x", delay="30")
    wait_job(client, busy["id"], until=("running",))
    waiting = add(client, url="https://a.b/2", files="y", delay="5")  # (not done in a moment)
    job = add_paused(client, files="a,b,c,d")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"], looked_up=False)
    assert client.post(f"{jobs}/now", json={"items": [3]}).json()["status"] == "queued"
    resumed = client.post(f"{jobs}/resume").json()
    assert (resumed["status"], resumed["stats"].get("grab"), resumed["stats"]["first"]) == (
        "queued",
        None,
        [3],
    )
    assert client.post(f"{jobs}/now", json={"items": [2]}).json()["stats"]["first"] == [2, 3]
    client.post(f"/api/jobs/{busy['id']}/cancel")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert client.get(f"/api/jobs/{waiting['id']}").json()["status"] in ("queued", "running")
    saved = (settings.jobs_dir / job["id"] / "done.txt").read_text().split()
    assert saved[:2] == ["c", "d"] and sorted(saved) == list("abcd")
    # Paused before it runs: as it was (resumed, its chosen files in their order)
    body = {"url": "https://a.b/3", "tool": "dummy", "paused": True, "options": {"files": "e,f"}}
    other = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, other["id"], looked_up=False)
    client.post("/api/queue/pause")
    client.post(f"/api/jobs/{other['id']}/now", json={"items": [1]})
    client.post(f"/api/jobs/{other['id']}/resume")
    paused = client.post(f"/api/jobs/{other['id']}/pause").json()
    assert paused["status"] == "paused" and not {"grab", "first"} & set(paused["stats"])
    client.post(f"/api/jobs/{waiting['id']}/cancel")


def test_the_queues_pause_and_resume(client, settings):
    """The queue's Pause: every download waiting or running pauses, as each one's own pause does
    (those waiting first, so that none starts as the others stop), but those hidden, and one
    getting files asked for now (counted as paused: it goes on); or those named. Resume: every
    paused one (one getting files now too, the rest with them), and the queue, if it was held."""
    assert client.put("/api/settings", json={"max_active": 1}).status_code == 200

    def queued(url: str, **body) -> str:  # (ten seconds long)
        body = {"url": url, "tool": "dummy", "options": {"steps": "200", "delay": "0.05"}} | body
        res = client.post("/api/jobs", json=body)
        assert res.status_code == 201, res.text
        return res.json()[0]["id"]

    def status(job_id: str) -> str:
        return client.get(f"/api/jobs/{job_id}").json()["status"]

    first = queued("https://a.b/first")
    wait_until(lambda: status(first) == "running")
    second, hidden = queued("https://a.b/second"), queued("https://a.b/hidden")
    client.patch(f"/api/jobs/{hidden}", json={"hidden": True})
    added = queued("https://a.b/added", paused=True)
    grab = queued("https://a.b/grab", paused=True, options={"files": "a,b", "delay": "0.3"})
    wait_listed(client, grab, looked_up=False)
    client.post(f"/api/jobs/{grab}/items/1/now")  # (waiting its turn, to get b now)
    res = client.post("/api/jobs/pause")
    assert res.status_code == 200 and res.json() == {"paused": [second, first]}  # (waiting first)
    wait_until(lambda: status(first) == "paused")
    assert (status(second), status(added)) == ("paused", "paused")
    assert status(hidden) in ("queued", "running")  # (not shown: as it was)
    assert client.get(f"/api/jobs/{grab}").json()["stats"]["grab"] == [1]  # (as it was)
    assert client.post("/api/jobs/pause", json={"ids": [hidden]}).json() == {"paused": [hidden]}
    wait_until(lambda: status(hidden) == "paused")

    client.post("/api/queue/pause")  # (held, as before 3.4 by hand, or as the disk filled)
    resumed = client.post("/api/jobs/resume").json()["resumed"]
    assert sorted(resumed) == sorted([first, second, added, grab])
    assert client.get("/api/state").json()["queue"]["paused"] is False
    assert {status(j) for j in (first, second, added)} <= {"queued", "running"}
    assert status(hidden) == "paused"
    assert client.post("/api/jobs/resume", json={"ids": []}).json() == {"resumed": []}
    for job_id in (first, second, hidden, added, grab):
        client.post(f"/api/jobs/{job_id}/cancel")


def test_the_queues_pause_leaves_whats_cancelled_meanwhile(client, monkeypatch):
    """A download that's cancelled (or done) as the queue's Pause goes through those before it isn't
    opened again, paused, as its own pause would."""
    client.post("/api/queue/pause")
    ids = [add(client, f"https://a.b/{n}")["id"] for n in range(3)]
    manager = client.app.state.services.manager
    pause, left = manager.pause_job, set(ids)

    async def pausing(job_id: str, **how: bool) -> Job:
        job = await pause(job_id, **how)
        left.discard(job_id)
        if len(left) == 2:
            await manager.cancel(max(left))
        return job

    monkeypatch.setattr(manager, "pause_job", pausing)
    assert len(client.post("/api/jobs/pause").json()["paused"]) == 2
    said = [client.get(f"/api/jobs/{job_id}").json()["status"] for job_id in ids]
    assert sorted(said) == ["cancelled", "paused", "paused"]


def test_a_paused_jobs_file_asked_for_now_waits_out_the_queue_held(client, settings):
    """Held with the queue as it runs, it's back in line for those files alone; and paused again
    by hand before it runs, it's as it was: resumed, it gets all of its chosen files."""
    job = add_paused(client, files="a,b,c", delay="0.5")
    wait_listed(client, job["id"], looked_up=False)
    client.post(f"/api/jobs/{job['id']}/items/1/now")
    wait_job(client, job["id"], until=("running",))
    client.post("/api/queue/pause")
    held = wait_job(client, job["id"], until=("queued",))
    assert held["stats"]["grab"] == [1]
    client.post("/api/queue/resume")
    wait_job(client, job["id"], until=("paused",))
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["b"]
    client.post("/api/queue/pause")
    assert client.post(f"/api/jobs/{job['id']}/items/0/now").json()["status"] == "queued"
    client.post(f"/api/jobs/{job['id']}/pause")
    paused = client.get(f"/api/jobs/{job['id']}").json()
    assert paused["status"] == "paused" and "grab" not in paused["stats"]
    client.post(f"/api/jobs/{job['id']}/resume")
    client.post("/api/queue/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert sorted((settings.jobs_dir / job["id"] / "done.txt").read_text().split()) == list("abc")


def test_a_file_asked_for_now_as_a_paused_jobs_run_ends_is_downloaded_too(
    client, settings, monkeypatch
):
    """Asked for as the run for another ends (too late for its tool), it's downloaded all the same,
    by a run of its own; then the job is paused again."""
    hide_again = partials.Partials.hide_again

    async def slowly(self, back):  # (the run's end, held open a while)
        await asyncio.sleep(1.0)
        await hide_again(self, back)

    monkeypatch.setattr(partials.Partials, "hide_again", slowly)
    job = add_paused(client, files="a,b,c")
    wait_listed(client, job["id"], looked_up=False)
    client.post(f"/api/jobs/{job['id']}/items/0/now")
    done = settings.jobs_dir / job["id"] / "done.txt"
    for _ in range(100):
        if done.exists() and "a" in done.read_text().split():
            break
        time.sleep(0.05)
    assert client.post(f"/api/jobs/{job['id']}/items/2/now").json()["status"] == "running"
    assert wait_job(client, job["id"], until=("paused",))["status"] == "paused"
    assert sorted(done.read_text().split()) == ["a", "c"]


def test_only_a_running_paused_or_completed_jobs_file_can_be_downloaded_now(client):
    client.post("/api/queue/pause")
    job = add_paused(client, files="a,b")
    wait_listed(client, job["id"], looked_up=False)
    client.post(f"/api/jobs/{job['id']}/resume")  # (waiting in line for all of its files)
    assert client.post(f"/api/jobs/{job['id']}/items/1/now").status_code == 409
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert client.post(f"/api/jobs/{job['id']}/items/1/now").status_code == 409  # (cancelled)
    assert client.post(f"/api/jobs/{job['id']}/items/9/now").status_code == 404


def test_a_completed_jobs_file_not_chosen_downloaded_now(client, settings):
    """A completed job's file not chosen till then, asked for now: chosen, the job runs again for
    it, as a running one (not as a paused one getting files now), ahead of the jobs waiting, and
    it's completed again."""
    job = add_paused(client, files="a,b,c")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"], looked_up=False)
    client.put(f"{jobs}/items", json={"selected": [0]})
    client.post(f"{jobs}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert client.put("/api/settings", json={"max_active": 1}).status_code == 200
    busy = add(client, url="https://a.b/1", files="x", delay="30")
    wait_job(client, busy["id"], until=("running",))
    waiting = add(client, url="https://a.b/2", files="y", delay="5")  # (not done in a moment)
    again = client.post(f"{jobs}/items/2/now").json()
    assert (again["status"], again["stats"]["first"], again["listing"]["selected"]) == (
        "queued",
        [2],
        2,
    )
    assert "grab" not in again["stats"]
    client.post(f"/api/jobs/{busy['id']}/cancel")
    done = wait_job(client, job["id"])
    assert done["status"] == "completed" and "first" not in done["stats"]
    assert client.get(f"/api/jobs/{waiting['id']}").json()["status"] in ("queued", "running")
    client.post(f"/api/jobs/{waiting['id']}/cancel")
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["a", "c"]


def test_a_file_asked_for_first_waits_until_it_is_chosen(client):
    """Asked for while the files for the tool's next run were being read (just after a new
    choice, say), a file comes first in the run after, rather than last."""
    manager = client.app.state.services.manager
    body = {"url": "https://a.b/f", "tool": "dummy", "paused": True, "options": {"files": "a,b,c"}}
    job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
    client.put(f"/api/jobs/{job_id}/items", json={"selected": [0, 1]})
    job = client.portal.call(manager.get_job, job_id)
    run = runs.Run(manager, job)
    run.first = {2}  # "c", not chosen yet as files are read
    assert [i.key for i in client.portal.call(run._batch, set())] == ["a", "b"]
    client.put(f"/api/jobs/{job_id}/items", json={"selected": [0, 1, 2]})
    assert [i.key for i in client.portal.call(run._batch, set())] == ["c"]
    # Several asked for first (a folder's): those chosen, at once, in their order
    client.put(f"/api/jobs/{job_id}/items", json={"selected": [0, 1]})
    run.first = {2, 1, 0}
    assert [i.key for i in client.portal.call(run._batch, set())] == ["a", "b"]


def test_each_profile_has_its_own_deno_cache(client):
    """What a job's tools leave in Deno's cache (npm packages it would run, say) never reaches
    a job of another profile: each has its own, in its profile's cache."""
    manager = client.app.state.services.manager
    body = {"url": "https://a.b/f", "tool": "dummy", "paused": True}
    job = client.portal.call(manager.get_job, client.post("/api/jobs", json=body).json()[0]["id"])
    _, ctx = client.portal.call(manager.commands.context, job)
    profiles = client.app.state.services.settings.config_dir / "cache" / "profiles"
    assert ctx.cache_dir.parent == profiles
    assert manager.commands.env(ctx)["DENO_DIR"] == str(ctx.cache_dir / "deno")


def test_sizes_are_looked_up_after_listing(client):
    body = {"files": "a,bb,ccc", "look_up": True, "delay": "0.01"}
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/s", "tool": "dummy", "paused": True, "options": body}
    ).json()[0]
    job = wait_listed(client, job["id"])
    assert job["listing"]["size"] == 6000
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [i["size"] for i in items] == [1000, 2000, 3000]
    assert "looking up sizes" in client.get(f"/api/jobs/{job['id']}/log").text


def test_sizes_a_busy_server_didnt_give_are_asked_for_again(client, monkeypatch):
    """Files whose server was busy (it didn't answer, or said so) are asked about again, in a
    run of their own after a pause, rather than left without sizes."""
    monkeypatch.setattr(listings, "LOOKUP_PAUSE", (0.1, 0.2))
    body = {"files": "a,bb,ccc", "look_up": True, "busy": "bb,ccc", "delay": "0.01"}
    job = client.post(
        "/api/jobs",
        json={"url": "https://a.b/busy", "tool": "dummy", "paused": True, "options": body},
    ).json()[0]
    job = wait_listed(client, job["id"])
    sizes = [item["size"] for item in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert sizes == [1000, 2000, 3000]
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert log.count("=== looking up sizes · ") == 1  # all three, then the busy ones again
    again = log.split("=== looking up sizes again")[1]
    assert re.search(r" bb,ccc bb ccc\n\[dl-ui\] sizes found: 2 of 2\n=== exit code 0", again)
    assert "[dl-ui] sizes found: 1 of 3, 2 to ask again later" in log


def test_sizes_a_server_never_gives_are_left_after_a_few_tries(client, monkeypatch, caplog):
    """A server that stops answering stops the run (the rest of its files are asked about
    later), and its job's lookup pauses; files it never answers about are left without sizes
    after a few tries, which the server log says."""
    caplog.set_level(logging.INFO, logger="dlui")
    monkeypatch.setattr(listings, "LOOKUP_PAUSE", (0.1, 0.2))
    monkeypatch.setattr(listings, "LOOKUP_STREAK", 2)
    body = {"files": "a,bb,ccc,dddd,eeeee", "look_up": True, "delay": "0.05"}
    body["busy"] = "!bb,!ccc,!dddd,!eeeee"
    job = client.post(
        "/api/jobs",
        json={"url": "https://a.b/never", "tool": "dummy", "paused": True, "options": body},
    ).json()[0]
    job = wait_listed(client, job["id"])
    sizes = [item["size"] for item in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert sizes == [1000, None, None, None, None]
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert log.count("=== looking up sizes again") == listings.LOOKUP_TRIES - 1
    # (2 in a row stop it; a slow machine reads a line or two more before its tool stops)
    stopped = re.findall(r"· no answer for (\d+) files in a row: the rest later", log)
    assert len(stopped) == listings.LOOKUP_TRIES and all(int(n) >= 2 for n in stopped)
    again = log.split("=== looking up sizes again")[1]
    assert re.search(r" bb ccc dddd eeeee\n\[dl-ui\] sizes found: 0 of 4, 4 to ask ", again)
    said = client.get("/api/logs", params={"level": "INFO", "text": job["id"]}).json()["lines"]
    assert [line["message"].split(": ", 1)[1] for line in said if "answer" in line["message"]] == [
        "no answer about 4 of 5 files: asking again in 0 s (its lookup pauses for 0 s)",
        "no answer about 4 of 4 files: asking again in 0 s (its lookup pauses for 0 s)",
        "no answer about 4 files, asked 3 times: left without sizes",
    ]


def test_a_running_jobs_sizes_are_still_looked_up(client):
    """A job resumed while its sizes are looked up goes on looking them up as it runs (its
    sizes, as its files, come before paused jobs')."""
    body = {"files": "a,b,c,d", "look_up": True, "delay": "1", "look_delay": "0.1"}
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/r", "tool": "dummy", "paused": True, "options": body}
    ).json()[0]
    wait_listed(client, job["id"], looked_up=False)  # sizes still being looked up
    client.post(f"/api/jobs/{job['id']}/resume")
    for _ in range(200):
        now = client.get(f"/api/jobs/{job['id']}").json()
        if now["status"] == "running" and now["listing"].get("looked_up"):
            break  # all found as it runs
        time.sleep(0.02)
    else:
        raise AssertionError(f"its sizes weren't all found as it ran: {now}")
    sizes = [i["size"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert sizes[1:] == [1000] * 3  # (the first may be downloaded already: its size on disk)


def test_a_job_whose_listing_starts_is_shown_before_thats_saved(client):
    """A job in line to be listed, looked up or listed again, whose copy has no listing yet
    (it's saved just after): shown as it is, not an error."""
    manager = client.app.state.services.manager
    body = {"url": "https://a.b/s.zip", "tool": "curl", "paused": True}  # (never listed)
    job_id = client.post("/api/jobs", json=body).json()[0]["id"]
    for marks in (manager.listings._in_line, manager.listings._refreshing):
        marks.add(job_id)
    manager.listings._looking_up[job_id] = object()
    try:
        res = client.get(f"/api/jobs/{job_id}")
    finally:
        for marks in (manager.listings._in_line, manager.listings._refreshing):
            marks.discard(job_id)
        manager.listings._looking_up.pop(job_id)
    assert (res.status_code, res.json()["listing"]) == (200, None)


def test_a_running_jobs_counts_keep_what_its_listing_got_meanwhile(client, monkeypatch):
    """A running job's files counted as they're downloaded don't drop what its listing got
    while they were counted (that its sizes were all found: the lookup, ending then)."""
    manager = client.app.state.services.manager
    body = {"url": "https://a.b/m", "tool": "dummy", "paused": True, "options": {"files": "a,b"}}
    job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
    job = client.portal.call(manager.get_job, job_id)
    job.listing.pop("looked_up", None)
    counts = manager.store.item_counts

    async def meanwhile(job_id: str) -> dict:
        found = await counts(job_id)
        await manager.listings._patch(job_id, {"looked_up": True})
        return found

    monkeypatch.setattr(manager.store, "item_counts", meanwhile)
    run = manager.active[job_id] = runs.Run(manager, job)  # running: its live copy
    try:
        run.tool, run.ctx = client.portal.call(manager.commands.context, job)
        client.portal.call(run._mark)
    finally:
        del manager.active[job_id]
    assert job.listing["looked_up"] is True


def test_a_finished_jobs_lookup_stops(client):
    """A job that finishes while its sizes are looked up stops looking them up, as one that
    waits would: the rest are looked up once its files are shown."""
    body = {"files": "a,b,c,d,e,f,g,h", "look_up": True, "delay": "0.3"}
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/f", "tool": "dummy", "paused": True, "options": body}
    ).json()[0]
    wait_listed(client, job["id"], looked_up=False)
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": [0]})  # done before the sizes
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert done["status"] == "completed"
    assert "looked_up" not in done["listing"] and "looking_up" not in done["listing"]
    sizes = [i["size"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert None in sizes
    client.post(f"/api/jobs/{job['id']}/list")  # its files shown: the rest looked up
    wait_listed(client, job["id"])
    sizes = [i["size"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert None not in sizes[1:]  # (the downloaded one's is what's on disk)


def test_pictures_of_listed_files(client, file_server):
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    pic = add(client, files="a,b", thumb=file_server.url("/pics/red/a.png"))
    # A picture, the server says, but not one that can be read: given up on.
    none = add(client, "https://a.b/d", files="c", thumb=file_server.url("/files/c.jpg"))
    for job in (pic, none):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    items = client.get(f"/api/jobs/{pic['id']}/items").json()
    assert items[0]["thumb"] == items[1]["thumb"] and len(items[0]["thumb"]) == 16
    assert "url" not in items[0] and items[0]["key"] == "a"

    res = client.get(f"/api/jobs/{pic['id']}/items/0/thumb?v={items[0]['thumb']}")
    assert res.status_code == 200 and res.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(res.content)) as image:
        assert image.size == (720, 540) and image.convert("RGB").getpixel((5, 5))[0] > 200
    assert client.get(f"/api/jobs/{pic['id']}/items/1/thumb").status_code == 200
    assert client.get(f"/api/jobs/{none['id']}/items/0/thumb").status_code == 404  # no picture
    assert client.get(f"/api/jobs/{none['id']}/items/0/thumb").status_code == 404
    assert client.get(f"/api/jobs/{pic['id']}/items/7/thumb").status_code == 404
    # Each fetched once, before they were asked for (listed, the first files' pictures are),
    # or as they were: the two files' one picture is kept, and the one that isn't, given up on.
    fetched = Counter(path for _, path, _ in file_server.requests)
    assert fetched == {"/pics/red/a.png": 1, "/files/c.jpg": 1}


def test_a_picture_thats_the_whole_file_is_its_download(client, file_server, settings, monkeypatch):
    """Where a file's picture is the file itself (no smaller one known), it has none, unless
    Settings has full images fetched. Fetching it is downloading it: a chosen file's is kept as
    its download, never fetched again, at the speed limit; a file there already stays. Another
    file's isn't kept as its download. None is fetched while there's no room for downloads."""
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # as they're asked for only
    argvs: list[list[str]] = []
    spawn = thumbs.sandbox.spawn

    async def spawned(argv, *args, **kwargs):
        argvs.append(argv)
        return await spawn(argv, *args, **kwargs)

    monkeypatch.setattr(thumbs.sandbox, "spawn", spawned)
    options = {"files": "a,b,c,d", "thumb": file_server.url("/pics/red/{name}.png"), "whole": True}
    body = {"url": "https://a.b/w", "tool": "dummy", "paused": True, "options": options}
    job = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, job["id"])
    url = f"/api/jobs/{job['id']}"
    idx = {item["key"]: item["idx"] for item in client.get(f"{url}/items").json()}
    client.put(f"{url}/items", json={"selected": [idx["a"], idx["c"]]})
    assert [item["thumb"] for item in client.get(f"{url}/items").json()] == [None] * 4
    assert client.get(f"{url}/items/{idx['a']}/thumb").status_code == 404
    assert not file_server.requests
    client.put("/api/settings", json={"previews": {"full_images": True}})
    saved = settings.download_dir / "dummy"
    saved.mkdir(parents=True)
    (saved / "c.bin").write_bytes(b"mine")  # there already: it stays
    client.put("/api/settings", json={"speed_limit": "1M"})

    assert all(item["thumb"] for item in client.get(f"{url}/items").json())
    assert client.get(f"{url}/items/{idx['a']}/thumb").status_code == 200
    assert (saved / "a.bin").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    fetch = next(argv for argv in argvs if "--output" in argv and "--limit-rate" in argv)
    assert "--remote-time" in fetch and fetch[fetch.index("--limit-rate") + 1] == "1048576"
    assert client.get(f"{url}/items/{idx['b']}/thumb").status_code == 200
    assert not (saved / "b.bin").exists()
    assert client.get(f"{url}/items/{idx['c']}/thumb").status_code == 200
    assert (saved / "c.bin").read_bytes() == b"mine"
    items = {item["key"]: item for item in client.get(f"{url}/items").json()}
    assert (items["a"]["done"], items["b"]["done"], items["c"]["done"]) == (True, False, True)
    assert items["a"]["size"] == (saved / "a.bin").stat().st_size
    assert client.get(url).json()["listing"]["done"] == 2
    assert (settings.jobs_dir / job["id"] / "done.txt").read_text().split() == ["a", "c"]

    client.put(f"{url}/items", json={"selected": [idx["a"], idx["c"], idx["d"]]})
    dispatcher = client.app.state.services.manager.dispatcher
    monkeypatch.setattr(dispatcher, "reason", "Less than 2 GB free")
    assert client.get(f"{url}/items/{idx['d']}/thumb").status_code == 404  # for now
    monkeypatch.setattr(dispatcher, "reason", None)
    client.post("/api/queue/pause")  # (by hand: no job starts; a window's still shown)
    assert client.get(f"{url}/items/{idx['d']}/thumb").status_code == 200
    assert (saved / "d.bin").is_file() and client.get(url).json()["listing"]["done"] == 3
    fetched = Counter(path for _, path, _ in file_server.requests)
    assert fetched == {f"/pics/red/{name}.png": 1 for name in "abcd"}
    assert not list(saved.glob(".dlui-*"))  # nothing left of the fetches


def test_a_picture_thats_the_whole_file_stops_with_its_download(client, file_server, settings):
    """Being fetched, a picture that's the file itself (its download) stops as the queue holds
    downloads, or as its file is no longer chosen: nothing of it is kept."""
    client.put("/api/settings", json={"previews": {"prefetch": 0, "full_images": True}})
    slow = file_server.url("/pics/red/{name}.png?delay=2")
    options = {"files": "a,b", "thumb": slow, "whole": True}
    body = {"url": "https://a.b/w", "tool": "dummy", "paused": True, "options": options}
    job = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, job["id"])
    url = f"/api/jobs/{job['id']}"
    idx = {item["key"]: item["idx"] for item in client.get(f"{url}/items").json()}
    client.put(f"{url}/items", json={"selected": list(idx.values())})
    stops = {
        "a": lambda: client.post("/api/queue/pause"),
        "b": lambda: client.put(f"{url}/items", json={"selected": [idx["a"]]}),
    }
    with concurrent.futures.ThreadPoolExecutor() as pool:
        for key, stop in stops.items():
            asked = pool.submit(client.get, f"{url}/items/{idx[key]}/thumb")
            for _ in range(100):  # its fetch under way
                if any(
                    path.startswith(f"/pics/red/{key}.png") for _, path, _ in file_server.requests
                ):
                    break
                time.sleep(0.05)
            stop()
            assert asked.result(timeout=10).status_code == 404
            client.post("/api/queue/resume")
    time.sleep(2.5)  # (the server's answers, too late)
    saved = settings.download_dir / "dummy"
    assert not saved.exists() or not list(saved.iterdir())  # nothing of either fetch
    assert not [item for item in client.get(f"{url}/items").json() if item["done"]]


def test_pictures_that_fail_for_now(client, file_server, monkeypatch):
    """A failing server, an error page or a full disk isn't the picture's fault: it's
    tried again."""
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # as they're asked for only, to count them
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    down = add(client, files="a", thumb=file_server.url("/pics/red/a.png?status=503"))
    page = add(client, "https://a.b/e", files="a", thumb=file_server.url("/page"))
    full = add(client, "https://a.b/d", files="a", thumb=file_server.url("/pics/red/a.png"))
    for job in (down, page, full):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    fetched = len(file_server.requests)
    for _ in range(2):
        assert client.get(f"/api/jobs/{down['id']}/items/0/thumb").status_code == 404
        assert client.get(f"/api/jobs/{page['id']}/items/0/thumb").status_code == 404
    assert len(file_server.requests) == fetched + 4

    async def no_space(*_: object, **__: object) -> bool:
        raise OSError(28, "No space left on device")

    shrink = thumbs._shrink
    monkeypatch.setattr(thumbs, "_shrink", no_space)
    assert client.get(f"/api/jobs/{full['id']}/items/0/thumb").status_code == 404
    monkeypatch.setattr(thumbs, "_shrink", shrink)  # space again
    assert client.get(f"/api/jobs/{full['id']}/items/0/thumb").status_code == 200


def test_files_with_no_picture_or_clips_are_listed_without(client, file_server, monkeypatch):
    """A picture given up on, and a file its tool finds no video in, are listed without one
    (``thumb``, ``preview``: null), so that the file picker counts them before it asks; a
    picture that couldn't be had for now is listed with it, not fetched yet (``pictured``), as
    one is until it's fetched."""

    async def source(self, item, options, ctx, run):
        return None  # no video in it after all

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    # c.jpg: a picture, the server says, but not one that can be read
    none = add(client, files="a,b", thumb=file_server.url("/files/c.jpg"))
    down = file_server.url("/pics/red/a.png?status=503")
    down = add(client, "https://a.b/d", files="a", thumb=down)
    pic = add(client, "https://a.b/e", files="a", thumb=file_server.url("/pics/red/a.png"))
    for job in (none, down, pic):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    items = f"/api/jobs/{none['id']}/items"
    assert all(i["thumb"] and i["preview"] for i in client.get(items).json())
    assert not any(i["pictured"] for i in client.get(items).json())
    assert client.get(f"{items}/0/thumb").status_code == 404  # given up on (a and b share it)
    assert client.get(f"{items}/1/preview/0").status_code == 404  # no video in it
    listed = client.get(items).json()
    assert [(i["thumb"], bool(i["preview"])) for i in listed] == [(None, True), (None, False)]
    assert client.get(f"/api/jobs/{down['id']}/items/0/thumb").status_code == 404  # for now
    down = client.get(f"/api/jobs/{down['id']}/items").json()[0]
    assert down["thumb"] and not down["pictured"]
    assert not client.get(f"/api/jobs/{pic['id']}/items").json()[0]["pictured"]
    assert client.get(f"/api/jobs/{pic['id']}/items/0/thumb").status_code == 200
    assert client.get(f"/api/jobs/{pic['id']}/items").json()[0]["pictured"]


def test_video_frame_thumbnail_fallback(client, file_server, settings, monkeypatch, caplog):
    """Videos without thumbnails (e.g. open directories) or whose remote thumbnail fails
    permanently (404) fall back to grabbing a single frame via the relay at clip_places[0] *
    duration (reusing clip 0 locally if already cut). Transient 503 thumbnail errors stay
    transient without pulling video bytes, unseekable servers are marked .none, and quota tools
    skip video-frame prefetch unless prefetch_quota is enabled (an ask answered meanwhile by such
    a fetch ahead of time grabs the frame itself)."""
    from dlui.media.previews import preview_id

    caplog.set_level(logging.INFO, logger="dlui")  # (that says when pictures ahead of time are in)
    frames: list[tuple[str, float]] = []
    sources: list[str] = []

    async def source(self, item, options, ctx, run):
        sources.append(item.key)
        if item.key == "unseekable.mp4":
            return previews.Media("http://127.0.0.1:9/unseekable.mp4")
        return previews.Media(f"http://127.0.0.1:9/{item.key}")

    @contextlib.asynccontextmanager
    async def serving(self, media, ctx):
        if media.url.endswith("/unseekable.mp4"):
            raise previews.Unseekable("no range support")
        yield media.url

    async def fake_length(url, root):
        return 100.0

    async def fake_frame(url, at, path, size, root):
        frames.append((url, at))
        path.write_bytes(picture("blue"))
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: item.key.endswith(".mp4"))
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", serving)
    monkeypatch.setattr(pictures, "length", fake_length)
    monkeypatch.setattr(thumbs, "frame", fake_frame)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))

    client.post("/api/queue/pause")

    # 1. Open-dir-like job: video (no thumb) gets synthetic thumb & frame at 10% (10.0s);
    #    non-video (notes.txt) stays without thumb.
    no_thumb = add(client, "https://a.b/v1", files="clip.mp4,notes.txt,unseekable.mp4")
    # 2. Video whose remote thumbnail returns 404 -> falls back to video frame
    gone_thumb = add(
        client,
        "https://a.b/v2",
        files="vid404.mp4",
        thumb=file_server.url("/pics/red/missing.png?status=404"),
    )
    # 3. Video whose remote thumbnail returns 503 -> transient, must NOT pull video frame
    busy_thumb = add(
        client,
        "https://a.b/v3",
        files="vid503.mp4",
        thumb=file_server.url("/pics/red/busy.png?status=503"),
    )
    # 4. Video with clip 0 already on disk -> extracts frame locally, zero preview_source calls
    cached_clip = add(client, "https://a.b/v4", files="already.mp4")

    for job in (no_thumb, gone_thumb, busy_thumb, cached_clip):
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])

    # Case 1: video without remote thumb vs non-video
    listed = client.get(f"/api/jobs/{no_thumb['id']}/items").json()
    assert listed[0]["thumb"] and not listed[0]["pictured"]
    assert listed[1]["thumb"] is None  # notes.txt: not a video
    assert listed[2]["thumb"] and not listed[2]["pictured"]

    res = client.get(f"/api/jobs/{no_thumb['id']}/items/0/thumb")
    assert res.status_code == 200 and res.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(res.content)) as img:
        assert img.convert("RGB").getpixel((5, 5))[2] > 200  # blue frame
    assert frames[-1] == ("http://127.0.0.1:9/clip.mp4", 10.0)  # 10% of 100s
    assert client.get(f"/api/jobs/{no_thumb['id']}/items").json()[0]["pictured"] is True
    assert client.get(f"/api/jobs/{no_thumb['id']}/items/1/thumb").status_code == 404

    # Unseekable server -> 404 + marked .none (thumb becomes None, not retried)
    assert client.get(f"/api/jobs/{no_thumb['id']}/items/2/thumb").status_code == 404
    assert client.get(f"/api/jobs/{no_thumb['id']}/items").json()[2]["thumb"] is None

    # Case 2: 404 remote thumbnail falls back to video frame
    res404 = client.get(f"/api/jobs/{gone_thumb['id']}/items/0/thumb")
    assert res404.status_code == 200 and res404.headers["content-type"] == "image/webp"
    assert frames[-1] == ("http://127.0.0.1:9/vid404.mp4", 10.0)

    # Case 3: 503 remote thumbnail stays transient and does NOT invoke video frame fallback
    before_frames = len(frames)
    assert client.get(f"/api/jobs/{busy_thumb['id']}/items/0/thumb").status_code == 404
    assert len(frames) == before_frames
    assert client.get(f"/api/jobs/{busy_thumb['id']}/items").json()[0]["thumb"] is not None

    # Case 4: clip 0 already on disk -> extracted locally with zero preview_source calls
    clip_item = client.get(f"/api/jobs/{cached_clip['id']}/items").json()[0]
    pdir = settings.previews_dir / cached_clip["id"] / "previews"
    pdir.mkdir(parents=True, exist_ok=True)
    clip0 = pdir / f"{preview_id(previews.Item(clip_item['key'], clip_item['name']))}-0.mp4"
    clip0.write_bytes(b"fake-clip")
    before_sources = len(sources)
    res_local = client.get(f"/api/jobs/{cached_clip['id']}/items/0/thumb")
    assert res_local.status_code == 200
    assert len(sources) == before_sources  # never called preview_source
    assert frames[-1] == (f"file:{clip0}", 0.0)

    # Case 5: quota tool with prefetch_quota=False defers video-frame during prefetch,
    #         never writes .none, and still succeeds on demand
    monkeypatch.setattr(Dummy, "quota", True)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=4, prefetch_quota=False))
    quota_job = add(
        client,
        "https://a.b/v5",
        files="mega.mp4",
        thumb=file_server.url("/pics/red/mega404.png?status=404"),
    )
    client.post(f"/api/jobs/{quota_job['id']}/pause")
    wait_listed(client, quota_job["id"])
    # Its pictures fetched ahead of time, done: not just not begun yet (an ask while that one's
    # fetch is under way is answered by it, which grabs no frame over the quota)
    wait_until(lambda: f"job {quota_job['id']}: pictures and previews" in caplog.text)
    assert "mega.mp4" not in sources  # prefetch did NOT pull video frame over quota
    assert client.get(f"/api/jobs/{quota_job['id']}/items").json()[0]["thumb"] is not None
    # On-demand request DOES grab the frame
    assert client.get(f"/api/jobs/{quota_job['id']}/items/0/thumb").status_code == 200
    assert "mega.mp4" in sources

    # Case 6: asked for as such a fetch ahead of time is under way, the ask is answered by it
    #         (which grabs no frame over the quota), and asks again itself: it grabs the frame
    held, go, keep = [], threading.Event(), thumbs._keep
    joined, thumbnail = [], pictures.thumbnail

    async def holding(url, ctx, path, slots, *args):
        if "late404" in url and args[5] is thumbs.frame_later:  # (ahead of time: held)
            held.append(path)
            await asyncio.to_thread(go.wait, 30)
        return await keep(url, ctx, path, slots, *args)

    async def asking(url, *args, fallback=None, **kwargs):
        answer = asyncio.ensure_future(thumbnail(url, *args, fallback=fallback, **kwargs))
        await asyncio.sleep(0)  # (the fetch under way, joined)
        if "late404" in url and fallback is not thumbs.frame_later:
            joined.append(url)
        return await answer

    monkeypatch.setattr(thumbs, "_keep", holding)
    monkeypatch.setattr(pictures, "thumbnail", asking)
    thumb = file_server.url("/pics/red/late404.png?status=404")
    late = add(client, "https://a.b/v7", files="late.mp4", thumb=thumb)
    client.post(f"/api/jobs/{late['id']}/pause")
    wait_listed(client, late["id"])
    try:
        wait_until(lambda: held)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            answer = pool.submit(client.get, f"/api/jobs/{late['id']}/items/0/thumb")
            wait_until(lambda: joined)
            go.set()
            assert answer.result(timeout=30).status_code == 200
    finally:
        go.set()
    assert "late.mp4" in sources
    monkeypatch.setattr(thumbs, "_keep", keep)
    monkeypatch.setattr(pictures, "thumbnail", thumbnail)

    # Case 7: Settings' clips without "MEGA too": none of a quota tool's videos not downloaded,
    #         nor a frame of one, on demand either (prefetching them on: as off); those made
    #         before are still shown
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=4, prefetch_quota=True, clips_quota=False)
    )
    spared = add(client, "https://a.b/v6", files="spared.mp4")
    client.post(f"/api/jobs/{spared['id']}/pause")
    wait_listed(client, spared["id"])
    wait_until(lambda: spared["id"] not in client.app.state.services.manager.pictures.prefetching)
    listed = client.get(f"/api/jobs/{spared['id']}/items").json()[0]
    assert (listed["thumb"], listed["preview"]) == (None, None)
    assert client.get(f"/api/jobs/{spared['id']}/items/0/thumb").status_code == 404
    assert client.get(f"/api/jobs/{spared['id']}/items/0/preview/0").status_code == 404
    assert "spared.mp4" not in sources
    grabbed = client.get(f"/api/jobs/{quota_job['id']}/items").json()[0]
    assert grabbed["thumb"] and grabbed["pictured"] and grabbed["preview"] is None


def test_pictures_only_ever_come_from_the_web_and_whole(client, file_server, tmp_path, monkeypatch):
    """Whatever a site says a file's picture is, it's only fetched over http(s); pictures too
    big, or too big once decoded, are given up on, unread."""
    monkeypatch.setattr(
        previews, "chosen", previews.Choice(prefetch=0)
    )  # as they're asked for only, to count them
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    local = tmp_path / "local.png"
    local.write_bytes(picture("red"))
    cases = {
        "file": f"file://{local}",  # a file here
        "sent": file_server.url(f"/page?redirect=file://{local}"),  # sent to one
        "big": file_server.url("/files/big.png?size=30000000"),  # over 25 MB
        "bomb": file_server.url("/bomb.png"),  # 900 million pixels
    }
    jobs = {
        name: add(client, f"https://a.b/{name}", files="a", thumb=url)
        for name, url in cases.items()
    }
    for job in jobs.values():
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(client, job["id"])
    fetched = len(file_server.requests)
    for _ in range(2):
        for name, job in jobs.items():
            assert client.get(f"/api/jobs/{job['id']}/items/0/thumb").status_code == 404, name
    paths = [path.split("?")[0] for _, path, _ in file_server.requests[fetched:]]
    assert sorted(paths) == ["/bomb.png", "/files/big.png", "/page", "/page"]  # given up, or not

    # A job removed while its picture is on the way: nothing breaks, nothing is left.
    slow = add(
        client, "https://a.b/slow", files="a", thumb=file_server.url("/pics/red/a.png?delay=1")
    )
    client.post(f"/api/jobs/{slow['id']}/pause")
    wait_listed(client, slow["id"])
    with concurrent.futures.ThreadPoolExecutor() as pool:
        picture_of = pool.submit(client.get, f"/api/jobs/{slow['id']}/items/0/thumb")
        time.sleep(0.3)
        assert client.delete(f"/api/jobs/{slow['id']}").status_code == 204
        assert picture_of.result().status_code == 404
    settings = client.app.state.services.settings
    assert not (settings.jobs_dir / slow["id"]).exists()
    assert not (settings.previews_dir / slow["id"]).exists()


def test_hidden_jobs(client):
    """A job hidden from the queue goes on as it was, and stays hidden as it runs (its own saves
    don't undo that); Clear leaves it, kept out of sight. Shown again, it's cleared as others."""
    slow = add(client, "https://a.b/1", steps="4", delay="0.2")
    quick = add(client, "https://a.b/2")
    assert slow["hidden"] is False
    assert client.patch(f"/api/jobs/{slow['id']}", json={"hidden": True}).json()["hidden"] is True
    done = wait_job(client, slow["id"])
    assert (done["status"], done["hidden"]) == ("completed", True)
    wait_job(client, quick["id"])
    assert client.post("/api/jobs/clear").json()["removed"] == [quick["id"]]
    assert [(j["id"], j["hidden"]) for j in client.get("/api/jobs").json()] == [(slow["id"], True)]
    assert client.patch(f"/api/jobs/{slow['id']}", json={"hidden": False}).json()["hidden"] is False
    assert client.post("/api/jobs/clear").json()["removed"] == [slow["id"]]
    assert client.patch("/api/jobs/nope", json={"hidden": True}).status_code == 404
    assert client.patch(f"/api/jobs/{quick['id']}", json={"hidden": "maybe"}).status_code == 422


def test_a_jobs_pictures_stop_with_it(client, file_server):
    """Fetched ahead of time, a job's pictures wait their turn: removed, or cleared with
    others, the job fetches no more of them, and leaves nothing behind."""
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    names = ",".join(f"f{n}" for n in range(12))
    slow = file_server.url("/pics/red/{name}.png?delay=0.5")  # each file's own
    jobs = [add(client, f"https://a.b/{n}", files=names, thumb=slow) for n in range(2)]
    for job in jobs:
        client.post(f"/api/jobs/{job['id']}/pause")
    for job in jobs:
        wait_listed(client, job["id"], looked_up=False)
    time.sleep(0.2)  # four on the way, the others waiting
    client.post(f"/api/jobs/{jobs[1]['id']}/cancel")
    assert client.delete(f"/api/jobs/{jobs[0]['id']}").status_code == 204
    assert client.post("/api/jobs/clear").json()["removed"] == [jobs[1]["id"]]
    time.sleep(3.5)  # time enough for all 24, four at a time
    fetched = [path for _, path, _ in file_server.requests if path.startswith("/pics/")]
    assert len(fetched) <= 2 * previews.chosen.pictures_at_once, fetched  # (on the way)
    settings = client.app.state.services.settings
    for job in jobs:
        assert not (settings.previews_dir / job["id"]).exists()
    assert not settings.previews_dir.exists()


@pytest.mark.parametrize("then", ["cancel", "resume"])
def test_pictures_under_way_finish(client, file_server, then):
    """Pictures on their way are kept as they come, though their job is cancelled or starts
    downloading meanwhile: no more are fetched ahead of time, but those under way aren't thrown
    away (only removing the job stops them)."""
    client.post("/api/queue/pause")  # the job waits, paused, its pictures fetched ahead of time
    names = ",".join(f"f{n}" for n in range(12))
    slow = file_server.url("/pics/red/{name}.png?delay=1")
    job = add(client, files=names, thumb=slow, delay="0")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"], looked_up=False)
    at_once = previews.chosen.pictures_at_once

    def until(check: Callable[[], bool], timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while not check():
            assert time.monotonic() < deadline, "timed out"
            time.sleep(0.05)

    def asked() -> list[str]:
        return [path for _, path, _ in file_server.requests if path.startswith("/pics/")]

    until(lambda: len(asked()) == at_once)  # four under way
    if then == "resume":
        client.post("/api/queue/resume")  # (it downloads at once)
    client.post(f"/api/jobs/{job['id']}/{then}")
    kept = client.app.state.services.settings.previews_dir / job["id"] / "thumbs"
    until(lambda: len(list(kept.glob("*.webp"))) == at_once)
    time.sleep(1.5)  # none more ahead of time (it's cancelled, or downloading)
    assert len(asked()) == at_once
    if then == "resume":
        assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"


def test_a_jobs_files_then_their_sizes_then_pictures(client, file_server):
    """A stage at a time: a job's files are listed, then their sizes found (shown as they
    come), and only then are pictures fetched ahead of time."""
    client.post("/api/queue/pause")  # the job is paused before it could run and finish
    pic = file_server.url("/pics/red/{name}.png")
    job = add(client, files="a,b,c,d", look_up=True, delay="0.3", thumb=pic)
    client.post(f"/api/jobs/{job['id']}/pause")
    assert wait_listed(client, job["id"], looked_up=False)["listing"]["state"] == "ready"
    time.sleep(0.5)  # its sizes are being found, 0.3 s each
    assert not client.get(f"/api/jobs/{job['id']}").json()["listing"].get("looked_up")
    assert not [path for _, path, _ in file_server.requests if path.startswith("/pics/")]
    wait_listed(client, job["id"])  # sizes found: then the pictures
    for _ in range(100):
        if len([path for _, path, _ in file_server.requests if path.startswith("/pics/")]) == 4:
            break
        time.sleep(0.05)
    else:
        raise AssertionError(file_server.requests)


def test_a_job_waiting_to_download_gets_no_pictures_ahead_of_time(client, file_server):
    """Its files are listed, but it downloads them: no pictures are fetched ahead of time (its
    file picker, opened, asks for those it shows). Paused, they are."""
    client.post("/api/queue/pause")  # (it waits in line)
    job = add(client, files="a,b", thumb=file_server.url("/pics/red/{name}.png"))
    wait_listed(client, job["id"])
    time.sleep(1)

    def pictures() -> list[str]:
        return [path for _, path, _ in file_server.requests if path.startswith("/pics/")]

    assert pictures() == []
    client.post(f"/api/jobs/{job['id']}/pause")
    for _ in range(200):
        if len(pictures()) == 2:
            break
        time.sleep(0.05)
    assert sorted(pictures()) == ["/pics/red/a.png", "/pics/red/b.png"]


def test_pictures_ahead_of_time_arent_whole_files(client, file_server, settings, caplog):
    """Pictures fetched ahead of time leave out those that are the files themselves (whole), as
    fetching one would download its file, a paused job's too, till Settings has full images
    fetched: then a paused job's chosen files' come as well, and are their downloads."""
    caplog.set_level(logging.INFO, logger="dlui")  # (that says when they're done)
    ids = {}
    for name, color, whole in (("whole", "red", True), ("previews", "blue", False)):
        options = {"files": "a,b", "thumb": file_server.url(f"/pics/{color}/{{name}}.png")}
        body = {"url": f"https://a.b/{name}", "tool": "dummy", "paused": True}
        body["options"] = {**options, "whole": whole}
        ids[name] = client.post("/api/jobs", json=body).json()[0]["id"]
    for _ in range(200):
        if all(f"job {id}: pictures and previews" in caplog.text for id in ids.values()):
            break
        time.sleep(0.05)
    else:
        raise AssertionError(caplog.text)
    fetched = [path for _, path, _ in file_server.requests if path.startswith("/pics/")]
    assert sorted(fetched) == ["/pics/blue/a.png", "/pics/blue/b.png"]
    assert not (settings.download_dir / "dummy").exists()
    url = f"/api/jobs/{ids['whole']}"
    client.put(f"{url}/items", json={"selected": [0]})
    client.put("/api/settings", json={"previews": {"full_images": True}})
    wait_until(lambda: client.get(url).json()["listing"]["done"] == 1)
    assert [p.name for p in (settings.download_dir / "dummy").iterdir()] == ["a.bin"]


def test_pictures_ahead_of_time_wait_for_whats_shown_through_their_profile(client, file_server):
    """While a window's clip is fetched through a profile, no pictures ahead of time are; what's
    fetched for one through another, or made here of downloaded files, holds none up."""
    pictures = client.app.state.services.manager.pictures
    shown = {through: pictures.viewing(through) for through in ("direct", "another", None)}
    for viewing in shown.values():
        client.portal.call(viewing.__enter__)
    thumb = file_server.url("/pics/red/{name}.png")
    wait_listed(client, paused_job(client, "https://a.b/c", files="a,b", thumb=thumb)["id"])
    time.sleep(0.3)
    assert not file_server.requests
    client.portal.call(shown["direct"].__exit__, None, None, None)
    wait_until(lambda: len(file_server.requests) == 2)


def test_a_jobs_sizes_dont_wait_for_other_jobs_files(client):
    """A job's sizes are found once its files are listed, as other jobs' files are listed
    (as in 1.2). A job whose files wait their turn (four jobs' at a time) says so."""
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    quick = add(client, "https://a.b/quick", files="a,b", look_up=True)
    slow = [add(client, f"https://a.b/slow{n}", files="c,d", list_delay="3") for n in range(5)]
    for job in [quick, *slow]:
        client.post(f"/api/jobs/{job['id']}/pause")
    assert wait_listed(client, quick["id"])["listing"]["looked_up"]  # its sizes too
    listings = [client.get(f"/api/jobs/{job['id']}").json()["listing"] for job in slow]
    assert [listing["state"] for listing in listings] == ["listing"] * 5  # still
    assert sum(bool(listing.get("in_line")) for listing in listings) >= 1  # four at a time


def paused_job(client: TestClient, url: str, proxy: str | None = None, **options) -> dict:
    body = {"url": url, "tool": "dummy", "paused": True, "proxy": proxy, "options": options}
    return client.post("/api/jobs", json=body).json()[0]


def test_pictures_ahead_of_time_go_one_at_a_time_as_their_profiles_files_are_found(
    client, file_server, monkeypatch, tmp_path
):
    """Pictures and clips ahead of time take turns with their profile's lookups: one at a time
    while files or sizes are being found through it (another job's files, here), then as many
    at once as it has lookups (4 at first; and the job's own turns, 4)."""
    client.post("/api/queue/pause")  # (nothing downloads)
    last = held_last(monkeypatch, tmp_path)
    slow = paused_job(client, "https://a.b/slow", files="c,d", list_each="0.1", list_last=str(last))
    held = file_server.url("/pics/red/{name}.png?hold=1")  # (answered once let go: held)
    quick = paused_job(client, "https://a.b/quick", files="a,b,c,d,e", thumb=held)
    wait_listed(client, quick["id"])
    pictures = lambda: [path for _, path, _ in file_server.requests if path.startswith("/pics/")]  # noqa: E731
    wait_until(lambda: len(pictures()) == 1)
    time.sleep(0.5)  # (more would have been asked for by now)
    assert len(pictures()) == 1
    assert client.get(f"/api/jobs/{slow['id']}").json()["listing"]["state"] == "listing"
    last.touch()  # its files listed: as many at once as there are turns
    wait_until(lambda: len(pictures()) == 4)  # (the first one still held)
    file_server.held.set()
    wait_until(lambda: len(pictures()) == 5)


def test_a_profiles_pictures_ahead_of_time_take_its_turns_as_anothers_files_are_found(
    client, file_server
):
    """Files being found through another profile leave a profile's pictures ahead of time as
    many at once as it has lookups: a profile's work holds up no other's."""
    client.post("/api/queue/pause")  # (nothing downloads)
    assert client.post(
        "/api/proxies", json={"name": "Far", "url": "socks5h://127.0.0.1:9"}
    ).is_success
    slow = paused_job(client, "https://a.b/slow", "far", files="c", list_delay="30")
    held = file_server.url("/pics/red/{name}.png?hold=1")
    quick = paused_job(client, "https://a.b/quick", files="a,b,c,d", thumb=held)
    wait_listed(client, quick["id"])
    pictures = lambda: [path for _, path, _ in file_server.requests if path.startswith("/pics/")]  # noqa: E731
    wait_until(lambda: len(pictures()) == 4)  # (all at once, as the other's are listed)
    assert client.get(f"/api/jobs/{slow['id']}").json()["listing"]["state"] == "listing"
    file_server.held.set()
    client.delete(f"/api/jobs/{slow['id']}")


def test_a_profiles_pictures_ahead_of_time_dont_wait_for_anothers(client, file_server):
    """Each profile's pictures ahead of time take its own turns: one profile's, slow to come,
    hold up no other's."""
    client.post("/api/queue/pause")  # (nothing downloads)
    with Socks5Proxy(ports={80: file_server.port}) as proxy:
        res = client.post("/api/proxies", json={"name": "Far", "url": proxy.url("socks5h")})
        far = res.json()["id"]

        def paused(url: str, proxy: str, thumb: str) -> dict:
            body = {"url": url, "tool": "dummy", "paused": True, "proxy": proxy}
            body["options"] = {"files": ",".join("abcdefgh"), "thumb": thumb}
            return client.post("/api/jobs", json=body).json()[0]

        slowly = f"http://{FAKE_HOST}/pics/red/{{name}}.png?delay=10"  # (8, 4 at once: 20 s)
        slow = paused("https://a.b/slow", far, slowly)
        wait_listed(client, slow["id"])
        wait_until(lambda: any("delay=10" in path for _, path, _ in file_server.requests))
        quick = paused("https://a.b/quick", "direct", file_server.url("/pics/blue/{name}.png"))
        wait_listed(client, quick["id"])
        blue = lambda: [path for _, path, _ in file_server.requests if "/pics/blue/" in path]  # noqa: E731
        wait_until(lambda: len(blue()) == 8, timeout=15)  # (as the other's still come)
        client.delete(f"/api/jobs/{slow['id']}")


def test_the_file_asked_for_last_has_its_clips_cut_first(settings, registry, monkeypatch):
    """The file picker's clips are cut a few at a time (here one): those of the file it asked
    for last first, before those of files asked for before (a swipe goes across many)."""
    cut = []

    async def cutting(url, start, path, root):  # FFmpeg, slowly
        cut.append(path.name)
        await asyncio.sleep(0.3)
        path.write_bytes(b"clip")
        return True

    async def source(self, item, options, ctx, run):
        return Media("http://example.invalid/video.mp4", duration=60.0)

    monkeypatch.setattr(pictures, "cut", cutting)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    with TestClient(create_app(settings, registry)) as client:
        one = {"clips_at_once": 1, "prefetch_clips": False}  # (none ahead)
        assert client.put("/api/settings", json={"previews": one}).status_code == 200
        body = {"url": "https://a.b/v", "tool": "dummy", "paused": True}
        body["options"] = {"files": "a,b"}
        job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
        items = f"/api/jobs/{job_id}/items"
        a, b = (item["preview"] for item in client.get(items).json())
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            first = [pool.submit(client.get, f"{items}/0/preview/{n}") for n in (1, 2, 3)]
            time.sleep(0.15)  # one of a's being cut, the others waiting
            then = pool.submit(client.get, f"{items}/1/preview/1")  # b, hovered next
            assert [res.result().status_code for res in [*first, then]] == [200] * 4
    assert cut[1] == f"{b}-1.mp4"  # before a's that waited
    assert sorted(cut) == sorted([f"{a}-1.mp4", f"{a}-2.mp4", f"{a}-3.mp4", f"{b}-1.mp4"])


def test_sizes_are_looked_up_a_part_at_a_time(client, monkeypatch):
    """A lookup goes a part of a job's files at a time (two parts at once), each part waiting
    its turn: another job's sizes go between a big job's parts, not after all of them."""
    monkeypatch.setattr(Dummy, "details_chunk", 2)
    client.post("/api/queue/pause")  # the jobs are paused before they could run and finish
    many = ",".join(f"f{n:02}" for n in range(20))
    big = [
        add(client, f"https://a.b/{n}", files=many, look_up=True, look_delay="0.2") for n in "xyz"
    ]
    for job in big:
        client.post(f"/api/jobs/{job['id']}/pause")
    for _ in range(100):  # all of the lookups' turns are taken
        listings = [client.get(f"/api/jobs/{job['id']}").json()["listing"] or {} for job in big]
        if all(listing.get("looking_up") for listing in listings):
            break
        time.sleep(0.05)
    small = add(client, "https://a.b/small", files="a,b", look_up=True, look_delay="0.05")
    client.post(f"/api/jobs/{small['id']}/pause")
    assert wait_listed(client, small["id"])["listing"]["looked_up"]
    listings = [client.get(f"/api/jobs/{job['id']}").json()["listing"] for job in big]
    assert not any(listing.get("looked_up") for listing in listings)  # still going
    for job in big:
        assert wait_listed(client, job["id"])["listing"]["size"] == 20 * 3000


def test_the_server_log_shows_what_dl_ui_says_but_no_requests(client, caplog):
    """The server log window: the last lines at a level or above, after a line, or with some
    text in them (whatever its case), and how many of each level are kept; never a line for a
    request made to dl-ui."""
    caplog.set_level(logging.DEBUG, logger="dlui")
    said = logging.getLogger("dlui.test")
    said.debug("probing v001.mp4")
    said.info("job x: 3 files listed")
    said.warning("no clip 1 of job x's v001.mp4 for now: ffmpeg: Invalid data found")
    logging.getLogger("uvicorn.access").warning('127.0.0.1:5 - "GET /api/jobs HTTP/1.1" 200')
    try:
        raise OSError("No space left on device")
    except OSError:
        said.exception("looking up sizes for job x failed")

    def lines(**query):
        res = client.get("/api/logs", params=query)
        assert res.status_code == 200, res.text
        found = res.json()
        return found, [line for line in found["lines"] if line["source"] == "dlui.test"]

    found, mine = lines(level="DEBUG")
    assert [line["message"].splitlines()[0] for line in mine] == [
        "probing v001.mp4",
        "job x: 3 files listed",
        "no clip 1 of job x's v001.mp4 for now: ffmpeg: Invalid data found",
        "looking up sizes for job x failed",
    ]
    assert [line["level"] for line in mine] == ["DEBUG", "INFO", "WARNING", "ERROR"]
    assert "OSError: No space left on device" in mine[-1]["message"]  # (its traceback)
    assert not [line for line in found["lines"] if "GET /api/jobs" in line["message"]]
    assert found["logged"] == "DEBUG" and found["counts"]["ERROR"] >= 1
    assert found["last"] == found["lines"][-1]["n"]
    assert [line["level"] for line in lines(level="WARNING")[1]] == ["WARNING", "ERROR"]
    assert lines(level="DEBUG", after=mine[1]["n"])[1] == mine[2:]
    assert lines(level="DEBUG", text="FFMPEG")[1] == [mine[2]]
    assert lines(level="DEBUG", limit=1)[0]["lines"] == found["lines"][-1:]
    assert client.get("/api/logs", params={"level": "LOUD"}).status_code == 422
    assert client.get("/api/logs", params={"limit": 0}).status_code == 422


def test_the_server_log_finds_jobs_by_their_titles(client, caplog):
    """The log window shows a job's title after its id: its filter finds a job's lines by its
    title too (or by its link, until it has one)."""
    caplog.set_level(logging.INFO, logger="dlui")
    named = client.post(
        "/api/jobs", json={"url": "https://a.b/one", "tool": "dummy", "paused": True}
    ).json()[0]
    unnamed = client.post(
        "/api/jobs", json={"url": "https://www.a.b/two", "tool": "dummy", "paused": True}
    ).json()[0]
    manager = client.app.state.services.manager
    client.portal.call(manager.set_title, named["id"], "Holiday Videos")  # (as its tool names it)
    said = logging.getLogger("dlui.test")
    said.info("job %s: 3 files listed", named["id"])
    said.info("job %s: 4 files listed", unnamed["id"])
    said.info("nothing about a job here, holiday or not")

    def found(text):
        res = client.get("/api/logs", params={"text": text})
        return [line["message"] for line in res.json()["lines"] if line["source"] == "dlui.test"]

    assert found("holiday videos") == [f"job {named['id']}: 3 files listed"]
    assert found("a.b/two") == [f"job {unnamed['id']}: 4 files listed"]
    assert found("holiday") == [
        f"job {named['id']}: 3 files listed",
        "nothing about a job here, holiday or not",
    ]


def test_running_tasks_by_profile_job_and_kind_each_stopped_alone(client, monkeypatch):
    """The running tasks window: jobs' background work by the proxy profile it goes through,
    by job (in the queue's order), then by kind, each task (when it began), and how many more
    wait to start. Any of it stops: one task (the next goes on), all of a kind (the rest of
    the job's work goes on), all of a job's, all that goes through a profile, or all of a kind
    that does; and what's stopped is done again when it's needed."""
    monkeypatch.setattr(Dummy, "details_chunk", 2)
    client.post("/api/queue/pause")  # (nothing downloads)
    far = client.post("/api/proxies", json={"name": "Far", "url": "socks5h://127.0.0.1:9"})
    assert far.status_code == 201

    def paused(url: str, proxy: str | None = None, **options) -> str:
        body = {"url": url, "tool": "dummy", "paused": True, "proxy": proxy, "options": options}
        res = client.post("/api/jobs", json=body)
        assert res.status_code == 201, res.text
        return res.json()[0]["id"]

    sizes = paused("https://a.b/sizes", files="a,b,c,d,e,f,g,h,i,j", look_up=True, look_delay="1")
    slow = [paused(f"https://a.b/slow{n}", "far", files="a", list_delay="30") for n in range(2)]

    def jobs() -> dict[str, list[dict]]:
        tree = client.get("/api/tasks").json()
        return {job["id"]: job["groups"] for profile in tree for job in profile["jobs"]}

    def begun() -> dict[tuple[str, str], int]:  # each kind's tasks under way, by job
        return {
            (job, group["kind"]): sum(bool(task["began"]) for task in group["tasks"])
            for job, groups in jobs().items()
            for group in groups
        }

    under_way = {(sizes, "sizes"): 2, (slow[0], "files"): 1, (slow[1], "files"): 1}
    wait_until(lambda: begun() == under_way)
    tree = client.get("/api/tasks").json()
    order = [job["id"] for job in client.get("/api/jobs").json()]  # the queue's, top first
    assert [(profile["profile"], [job["id"] for job in profile["jobs"]]) for profile in tree] == [
        ("direct", [sizes]),
        ("far", [job for job in order if job in slow]),
    ]
    [looking] = tree[0]["jobs"][0]["groups"]
    assert looking["kind"] == "sizes" and looking["waiting"] == 3  # parts
    assert [task["what"] for task in looking["tasks"]] == ["Files 1–2 of 10", "Files 3–4 of 10"]
    [listing] = tree[1]["jobs"][0]["groups"]
    assert listing["kind"] == "files" and listing["tasks"][0]["what"] == "Listing with dummy"

    stop = client.post("/api/tasks/stop", json={"job": sizes, "task": looking["tasks"][0]["id"]})
    assert stop.status_code == 200
    wait_until(lambda: [t["what"] for t in jobs()[sizes][0]["tasks"]][-1] == "Files 5–6 of 10")
    assert begun()[sizes, "sizes"] == 2 and jobs()[sizes][0]["waiting"] == 2  # the next went on
    client.post("/api/tasks/stop", json={"job": sizes, "kind": "sizes"})
    wait_until(lambda: sizes not in jobs())
    listing = client.get(f"/api/jobs/{sizes}").json()["listing"]
    assert listing["state"] == "ready" and not {"looked_up", "looking_up"} & listing.keys()
    assert None in [item["size"] for item in client.get(f"/api/jobs/{sizes}/items").json()]

    client.post("/api/tasks/stop", json={"job": slow[0]})  # all of a job's
    wait_until(lambda: list(jobs()) == [slow[1]])
    assert client.get(f"/api/jobs/{slow[0]}").json()["listing"] is None  # listed when needed
    for what in ({}, {"kind": "files"}):  # all of a profile's, or all of a kind
        client.post("/api/tasks/stop", json={"profile": "far", "kind": "sizes"})
        assert list(jobs()) == [slow[1]]  # (it has none of that)
        assert client.post("/api/tasks/stop", json={"profile": "far", **what}).status_code == 200
        wait_until(lambda: client.get("/api/tasks").json() == [])
        assert client.get(f"/api/jobs/{slow[1]}").json()["listing"] is None
        client.post(f"/api/jobs/{slow[1]}/list")  # its files asked for: listed again
        wait_until(lambda: list(jobs()) == [slow[1]])
    assert client.post("/api/tasks/stop", json={}).status_code == 422


def test_running_tasks_downloads_pause_alone_or_by_profile(client):
    """Downloads are running tasks too: one under way (how far it is, and when it began), and
    those in line, waiting their turn. Stopped, a download pauses, keeping what it has, and
    nothing the pause would set off goes through its profile (its files aren't listed);
    stopped with its profile, those in line pause first, so that none starts as the others
    stop."""
    far = client.post("/api/proxies", json={"name": "Far", "url": "socks5h://127.0.0.1:9"})
    assert far.status_code == 201
    client.put("/api/settings", json={"max_active": 1})

    def queued(url: str, proxy: str | None = None) -> str:  # ten seconds long
        options = {"steps": "200", "delay": "0.05"}
        res = client.post(
            "/api/jobs", json={"url": url, "tool": "dummy", "proxy": proxy, "options": options}
        )
        assert res.status_code == 201, res.text
        return res.json()[0]["id"]

    first = queued("https://a.b/first")
    wait_until(lambda: client.get(f"/api/jobs/{first}").json()["status"] == "running")
    second, far = queued("https://a.b/second"), queued("https://a.b/far", "far")

    def downloads() -> dict[str, tuple[str, dict]]:  # each job's, and its profile
        return {
            job["id"]: (profile["profile"], group["tasks"][0])
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            for group in job["groups"]
            if group["kind"] == "download"
        }

    wait_until(lambda: first in (now := downloads()) and "%" in now[first][1]["what"])
    tasks = downloads()
    assert {job: (profile, bool(task["began"])) for job, (profile, task) in tasks.items()} == {
        first: ("direct", True),
        second: ("direct", False),
        far: ("far", False),
    }
    assert tasks[second][1]["what"] == "In line"
    stop = client.post("/api/tasks/stop", json={"job": far, "task": tasks[far][1]["id"]})
    assert stop.status_code == 200
    assert client.get(f"/api/jobs/{far}").json()["status"] == "paused"
    assert client.post("/api/tasks/stop", json={"profile": "direct"}).status_code == 200
    wait_job(client, first, until=("paused",))
    assert client.get("/api/tasks").json() == []
    for job_id in (first, second, far):
        job = client.get(f"/api/jobs/{job_id}").json()
        assert job["status"] == "paused" and job["listing"] is None  # nothing set off
        assert job["attempts"] == (job_id == first)  # the others never started
    client.post(f"/api/jobs/{first}/resume")
    wait_until(lambda: first in downloads())  # done again when it's resumed


def test_running_tasks_pictures_stop_one_or_all(client, file_server):
    """Pictures fetched ahead of time are running tasks too, each named for its file (as many
    at once as Settings has it, here two): one stopped, the next is fetched; all stopped, no
    more are."""
    client.put("/api/settings", json={"previews": {"pictures_at_once": 2}})
    client.post("/api/queue/pause")  # the job is paused before it could run and finish
    job = add(client, files="a,b,c,d,e", thumb=file_server.url("/pics/red/{name}.png?delay=3"))
    client.post(f"/api/jobs/{job['id']}/pause")

    def pictures() -> dict | None:
        tree = client.get("/api/tasks").json()
        kinds = {group["kind"]: group for p in tree for j in p["jobs"] for group in j["groups"]}
        return kinds.get("pictures")

    wait_until(lambda: (now := pictures()) is not None and len(now["tasks"]) == 2)
    group = pictures()
    assert group["waiting"] == 3 and all(task["began"] for task in group["tasks"])
    assert {task["what"] for task in group["tasks"]} < {f"{name}.bin" for name in "abcde"}
    one = group["tasks"][0]
    client.post("/api/tasks/stop", json={"job": job["id"], "task": one["id"]})
    wait_until(lambda: (now := pictures()) is not None and now["waiting"] == 2)
    assert one["id"] not in [task["id"] for task in pictures()["tasks"]]  # the next one instead
    assert len(pictures()["tasks"]) == 2
    client.post("/api/tasks/stop", json={"job": job["id"], "kind": "pictures"})
    wait_until(lambda: pictures() is None)
    time.sleep(0.5)
    assert pictures() is None  # (none started again)


def test_refresh_adds_new_files(client, tmp_path):
    """Listed again, a job keeps its files as they were and adds new ones at the end, marked
    new: chosen if all of a waiting job's are, and their sizes looked up. Saving a choice
    marks them seen. A finished job's new files aren't chosen: it stays finished."""
    site = tmp_path / "site.txt"
    site.write_text("a,b")
    body = {"url": "https://a.b/r", "tool": "dummy", "paused": True}
    body["options"] = {"files": f"@{site}", "look_up": True}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    items = f"/api/jobs/{job['id']}/items"
    client.put(items, json={"selected": [0, 1]})
    site.write_text("a,b,c,d")
    assert client.post(f"/api/jobs/{job['id']}/refresh").json()["listing"]["refreshing"]
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["listing"]["total"] == 4 and job["listing"].get("looked_up"):
            break
        time.sleep(0.05)
    assert "refreshing" not in job["listing"] and job["listing"]["new"] == 2
    found = [
        (i["idx"], i["key"], i["selected"], i["new"], i["size"]) for i in client.get(items).json()
    ]
    assert found == [
        (0, "a", True, False, 1000),
        (1, "b", True, False, 1000),
        (2, "c", True, True, 1000),  # all of a waiting job's files are chosen: these too
        (3, "d", True, True, 1000),
    ]
    assert client.put(items, json={"selected": [0, 1, 2]}).json()["listing"]["new"] == 0  # seen
    assert not any(i["new"] for i in client.get(items).json())

    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    site.write_text("a,b,c,d,e")
    client.post(f"/api/jobs/{job['id']}/refresh")
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["listing"]["total"] == 5 and "refreshing" not in job["listing"]:
            break
        time.sleep(0.05)
    assert job["status"] == "completed" and job["listing"]["new"] == 1
    assert [(i["key"], i["selected"], i["new"]) for i in client.get(items).json()][3:] == [
        ("d", False, False),  # left out before
        ("e", False, True),  # a finished job's: not chosen, so that it stays finished
    ]

    client.post(f"/api/jobs/{job['id']}/refresh")  # nothing new: the new one stays new
    for _ in range(100):
        if "refreshing" not in (job := client.get(f"/api/jobs/{job['id']}").json())["listing"]:
            break
        time.sleep(0.05)
    assert job["listing"]["total"] == 5 and job["listing"]["new"] == 1

    site.unlink()  # listed again, it can't be: its listing stays as it was
    client.post(f"/api/jobs/{job['id']}/refresh")
    for _ in range(100):
        if "refreshing" not in (job := client.get(f"/api/jobs/{job['id']}").json())["listing"]:
            break
        time.sleep(0.05)
    assert job["listing"]["state"] == "ready" and job["listing"]["total"] == 5


def test_listed_again_files_are_shown_then_new_ones_sizes_found(client, tmp_path):
    """Listed again, a job's files are shown at once, new ones and all (the refresh is done),
    then the new ones' sizes are looked up: those alone, not again those of files whose sizes
    couldn't be found before."""
    site = tmp_path / "site.txt"
    site.write_text("a,b")
    body = {"url": "https://a.b/n", "tool": "dummy", "paused": True}
    body["options"] = {"files": f"@{site}", "look_up": True, "look_delay": "0.5"}
    job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
    sql = "UPDATE items SET size = NULL WHERE job_id = ? AND key = 'b'"  # as if not found
    client.portal.call(client.app.state.services.store.db.execute, sql, (job_id,))
    site.write_text("a,b,c")
    client.post(f"/api/jobs/{job_id}/refresh")
    for _ in range(100):
        listing = client.get(f"/api/jobs/{job_id}").json()["listing"]
        if listing["total"] == 3:
            break
        time.sleep(0.05)
    assert "refreshing" not in listing and not listing.get("looked_up")  # c's size: next
    wait_listed(client, job_id)
    sizes = {item["key"]: item["size"] for item in client.get(f"/api/jobs/{job_id}/items").json()}
    assert sizes == {"a": 1000, "b": None, "c": 1000}
    lookup = client.get(f"/api/jobs/{job_id}/log").text.split("=== looking up sizes")[-1]
    assert "' 0.5 '' c\n[dl-ui] sizes found: 1 of 1\n=== exit code 0 · " in lookup  # c's alone


def test_listed_again_while_its_sizes_are_looked_up(client, tmp_path):
    """Listing a job's files again doesn't wait for their sizes to be looked up: that stops (the
    log says so), and goes on after, the new files' first."""
    site = tmp_path / "site.txt"
    site.write_text("a,b,c,d,e,f")
    body = {"url": "https://a.b/w", "tool": "dummy", "paused": True}
    body["options"] = {"files": f"@{site}", "look_up": True, "look_delay": "0.3"}
    job_id = client.post("/api/jobs", json=body).json()[0]["id"]
    for _ in range(100):
        if (client.get(f"/api/jobs/{job_id}").json()["listing"] or {}).get("looking_up"):
            break
        time.sleep(0.05)
    site.write_text("a,b,c,d,e,f,g")
    assert client.post(f"/api/jobs/{job_id}/refresh").json()["listing"]["refreshing"]
    listing = wait_listed(client, job_id)["listing"]
    assert (listing["total"], listing["size"]) == (7, 7000)
    log = client.get(f"/api/jobs/{job_id}/log").text
    assert re.search(r"\n=== ended · \S+ · stopped by dl-ui\n", log)
    assert re.search(r"' 0\.3 '' g ", log.split("=== looking up sizes")[-1])  # g first


def test_a_run_is_looked_at_no_longer_than_its_tool_runs(client, monkeypatch):
    """What a run's tool does is looked at till it ends, no longer: a job is then as it ended, not
    shown again as it ran."""
    looks = []
    monkeypatch.setattr(runs, "EMIT_INTERVAL", 0.05)
    monkeypatch.setattr(Dummy, "poll", lambda self, state, ctx: looks.append(state))
    assert wait_job(client, add(client, delay="0.1")["id"])["status"] == "completed"
    looked = len(looks)
    time.sleep(0.3)
    assert len(looks) == looked > 0


def test_each_run_in_the_log_says_when_it_began_and_ended(client, monkeypatch):
    """Each run in a job's log says when it began, then when it ended and its exit code: its
    listing, each part of its lookup (two at once, each written whole as it ends) and its
    download."""
    monkeypatch.setattr(Dummy, "details_chunk", 2)
    body = {"url": "https://a.b/log", "tool": "dummy", "paused": True}
    body["options"] = {"files": "a,b,c,d,e,f", "look_up": True, "look_delay": "0.1"}
    job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
    client.post(f"/api/jobs/{job_id}/resume")
    wait_job(client, job_id)
    runs = []
    text = client.get(f"/api/jobs/{job_id}/log").text
    assert not re.search(r"^(time\.sleep|print\(|delay, busy)", text, re.M)  # (one line each)
    for line in text.splitlines():
        if line.startswith("=== ") and not re.match("=== (exit code|ended) ", line):
            runs.append([line])
        elif line.strip():
            runs[-1].append(line)
    heads = ["listing files"] + ["looking up sizes"] * 3 + ["attempt 1"]
    assert [run[0].split(" · ")[0].removeprefix("=== ") for run in runs] == heads
    at = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00"
    for run in runs:
        assert re.match(rf"=== [a-z1 ]+ · {at}", run[0]) and run[1].startswith("$ ")
        assert re.fullmatch(rf"=== exit code 0 · {at}", run[-1])
        assert sum(line.startswith("=== ") for line in run) == 2  # (its own lines alone)


def test_listed_jobs_are_listed_again_now_and_then(settings, registry, monkeypatch, tmp_path):
    """Jobs that look for new files, listed longer ago than their own interval, are listed
    again in the background; the others never are."""
    monkeypatch.setattr(listings, "REFRESH_CHECK", 0.1)
    site = tmp_path / "site.txt"
    site.write_text("a")
    with TestClient(create_app(settings, registry)) as c:
        c.post("/api/queue/pause")
        job = add(c, files=f"@{site}", look_up=True)
        other = add(c, "https://a.b/other", files=f"@{site}", look_up=True)
        for each in (job, other):
            c.post(f"/api/jobs/{each['id']}/pause")
            wait_listed(c, each["id"])
        half = 0.5 / 3600  # half a second
        res = c.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": half})
        assert res.status_code == 200 and res.json()["refresh_hours"] == half
        site.write_text("a,b")
        for _ in range(100):
            if c.get(f"/api/jobs/{job['id']}").json()["listing"]["total"] == 2:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("not listed again")
        assert [i["new"] for i in c.get(f"/api/jobs/{job['id']}/items").json()] == [False, True]
        time.sleep(0.5)  # (due as long ago: it would have been listed again by now)
        assert c.get(f"/api/jobs/{other['id']}").json()["listing"]["total"] == 1


def test_a_job_that_looks_for_new_files_ages_apart_holds_up_no_other(
    settings, registry, monkeypatch, tmp_path
):
    """Another job's interval, longer than dl-ui takes (an older one took any), is a year: the
    jobs due are still listed again."""
    monkeypatch.setattr(listings, "REFRESH_CHECK", 0.1)
    site = tmp_path / "site.txt"
    site.write_text("a")
    with TestClient(create_app(settings, registry)) as c:
        c.post("/api/queue/pause")
        job, other = add(c, files=f"@{site}"), add(c, "https://a.b/other", files=f"@{site}")
        for each in (job, other):
            c.post(f"/api/jobs/{each['id']}/pause")
            wait_listed(c, each["id"])
    db = sqlite3.connect(settings.db_path)
    with db:
        db.execute("UPDATE jobs SET refresh_hours = 1e300 WHERE id = ?", (other["id"],))
        db.execute("UPDATE jobs SET refresh_hours = ? WHERE id = ?", (0.5 / 3600, job["id"]))
    db.close()
    site.write_text("a,b")
    with TestClient(create_app(settings, registry)) as c:
        for _ in range(100):
            if c.get(f"/api/jobs/{job['id']}").json()["listing"]["total"] == 2:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("not listed again")
        assert c.get(f"/api/jobs/{other['id']}").json()["listing"]["total"] == 1


def test_a_job_listed_again_in_vain_waits_its_time(settings, registry, monkeypatch, tmp_path):
    """A job whose files can't be listed again (its site is gone, say) is tried again as long
    after as it would be once listed: its site isn't asked every minute. It keeps its listing."""
    monkeypatch.setattr(listings, "REFRESH_CHECK", 0.1)
    site = tmp_path / "site.txt"
    site.write_text("a")
    with TestClient(create_app(settings, registry)) as c:
        c.post("/api/queue/pause")
        job = add(c, files=f"@{site}")
        c.post(f"/api/jobs/{job['id']}/pause")
        wait_listed(c, job["id"])
        site.unlink()  # gone
        c.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": 1 / 3600})  # every second
        time.sleep(2.6)
        tries = [step for step, _, _ in routes(settings.jobs_dir / job["id"]) if step == "list"]
        assert 2 <= len(tries) <= 4, tries  # the first listing, then one a second (not ten)
        assert c.get(f"/api/jobs/{job['id']}").json()["listing"]["total"] == 1


def test_jobs_look_for_new_files_only_when_told_to(client):
    """Never at first; every so many hours as chosen, a job's own setting, kept as it runs and is
    retried; any job may be added with one."""
    job = add(client, files="a,b")
    assert job["refresh_hours"] == 0
    seen = client.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": 12}).json()
    assert seen["refresh_hours"] == 12
    wait_job(client, job["id"])  # it ran, saving itself as it went
    assert client.get(f"/api/jobs/{job['id']}").json()["refresh_hours"] == 12
    client.post(f"/api/jobs/{job['id']}/retry")
    wait_job(client, job["id"])
    assert client.get(f"/api/jobs/{job['id']}").json()["refresh_hours"] == 12
    assert client.patch(f"/api/jobs/{job['id']}", json={}).json()["refresh_hours"] == 12
    weekly = client.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": 168}).json()
    assert weekly["refresh_hours"] == 168
    off = client.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": 0}).json()
    assert off["refresh_hours"] == 0
    assert client.patch("/api/jobs/nope", json={"refresh_hours": 6}).status_code == 404
    for bad in (-1, "x", None, 24 * 365 + 1):
        res = client.patch(f"/api/jobs/{job['id']}", json={"refresh_hours": bad})
        assert res.status_code == (200 if bad is None else 422)  # (None: left as it is)
    for bad in (b"Infinity", b"NaN", b"1e300"):  # (as Python's json writes them)
        body = b'{"refresh_hours": %s}' % bad
        res = client.patch(f"/api/jobs/{job['id']}", content=body, headers=JSON)
        assert res.status_code == 422 and res.json()["detail"][0]["msg"]
        body = b'{"url": "https://a.b/e", "tool": "dummy", "refresh_hours": %s}' % bad
        assert client.post("/api/jobs", content=body, headers=JSON).status_code == 422
    res = client.post(
        "/api/jobs", json={"url": "https://a.b/d", "tool": "dummy", "refresh_hours": 24}
    )
    assert res.status_code == 201 and res.json()[0]["refresh_hours"] == 24


def test_jobs_that_looked_for_new_files_do_so_every_6_hours(settings, registry):
    """Turned on before each job had its own interval (on main, never released): every 6 hours,
    as DLUI_REFRESH_HOURS said by default."""
    with TestClient(create_app(settings, registry)) as c:
        on, off = add(c, "https://a.b/on"), add(c, "https://a.b/off")
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("ADD COLUMN refresh_hours"))
    db.executescript(
        f"""
        ALTER TABLE jobs ADD COLUMN auto_refresh INTEGER NOT NULL DEFAULT 0;
        UPDATE jobs SET auto_refresh = 1 WHERE id = '{on["id"]}';
        """
    )
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert c.get(f"/api/jobs/{on['id']}").json()["refresh_hours"] == 6
        assert c.get(f"/api/jobs/{off['id']}").json()["refresh_hours"] == 0


def test_pictures_asked_for_come_first(client, file_server):
    """Pictures fetched ahead of time never hold up one the file picker asks for: it's the next
    to be fetched, as many at once as Settings has it (for each download, theirs and its)."""
    client.put("/api/settings", json={"previews": {"pictures_at_once": 2}})
    client.post("/api/queue/pause")  # the job is paused before it could run and finish
    names = ",".join(f"f{n}" for n in range(20))
    slow = file_server.url("/pics/red/{name}.png?delay=0.5")
    job = add(client, files=names, thumb=slow)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"], looked_up=False)
    time.sleep(0.2)  # ahead of time, two at a time: five seconds' worth
    assert client.get(f"/api/jobs/{job['id']}/items/19/thumb").status_code == 200
    # Its picture asked for right after those under way (a few more, on a busy machine), not
    # behind the 18 others (by when each was asked: a busy machine takes longer, not otherwise)
    asked = [path for _, path, _ in file_server.requests if path.startswith("/pics/red/")]
    assert next(n for n, path in enumerate(asked) if path.startswith("/pics/red/f19.")) < 6


def test_clips_that_cant_be_cut_keep_out_of_the_way(client, monkeypatch):
    """A clip that can't be cut (here, there's no FFmpeg) is tried again when it's next asked
    for (503, not 404, which would say it's none), and the job's sizes are looked up all the
    same."""

    async def source(self, item, options, ctx, run):
        return previews.Media("http://127.0.0.1:9/v.mp4", duration=30.0)

    async def no_ffmpeg(*_: object) -> bool:
        raise FileNotFoundError(2, "No such file or directory", "ffmpeg")

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", no_ffmpeg)
    client.post("/api/queue/pause")
    job = add(client, files="a,b", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    for _ in range(100):  # listed, then sizes found, after the clips were tried
        if (client.get(f"/api/jobs/{job['id']}").json()["listing"] or {}).get("looked_up"):
            break
        time.sleep(0.05)
    sizes = [i["size"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert sizes == [1000, 1000]
    assert client.get(f"/api/jobs/{job['id']}/items/0/preview/0").status_code == 503


def test_a_clip_that_couldnt_be_cut_just_now_isnt_taken_for_none(client, monkeypatch):
    """The file picker takes a 404 for one past a video's last clip, so a clip that couldn't
    be cut just now is 503; nor is a length that couldn't be read taken for unknown (one
    clip, from the start): once the site answers, the video has its five clips."""
    lengths = {"a": [OSError("ffprobe couldn't read the video: Connection refused"), 30.0]}
    lengths["b"] = [5.0]  # short: one clip

    async def source(self, item, options, ctx, run):
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4")  # its length not given

    async def length(url, root):
        found = lengths[url.rsplit("/", 1)[1].removesuffix(".mp4")].pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    async def cut(url, start, path, root):
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "length", length)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a,b", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/{{}}/preview/{{}}"
    assert client.get(clip.format(0, 1)).status_code == 503  # its site didn't answer
    assert [client.get(clip.format(0, n)).status_code for n in range(5)] == [200] * 5
    assert [client.get(clip.format(1, n)).status_code for n in range(2)] == [200, 404]


def test_a_video_with_no_source_of_one_file_just_now_is_asked_again(client, monkeypatch):
    """Its tool finding no source of one file for it just now (NoSourceNow: streamed in parts,
    or its site's answer for now), its clips are for later (503, after a while), not none (its
    video stays one): asked again then, they're cut."""
    found = [NoSourceNow("no video of one file just now")]
    asked = []

    async def source(self, item, options, ctx, run):
        asked.append(item.key)
        if isinstance(answer := found[0], Exception):
            raise answer
        return answer

    async def cut(url, start, path, root):
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/0"
    later = client.get(clip)
    assert later.status_code == 503 and 590 <= int(later.headers["Retry-After"]) <= 600
    assert client.get(clip).status_code == 503 and asked == ["a"]  # (not asked again till then)
    assert client.get(f"/api/jobs/{job['id']}/items").json()[0]["preview"]  # (a video still)
    found[0] = previews.Media("http://127.0.0.1:9/a.mp4", duration=30.0)
    monkeypatch.setattr(pictures, "NO_SOURCE_TTL", 0.0)
    assert client.get(clip).status_code == 200 and asked == ["a", "a"]


def test_a_clip_whose_part_didnt_come_is_for_later(client, monkeypatch):
    """A part of a video that didn't come, which FFmpeg made nothing of and said nothing of,
    as if the video ended there: its clip is for later (503), not none. Its link is found again
    if it may have expired (a 403), not for an answer for now alone (too many requests)."""
    failed = [  # (the last first)
        previews.Refused("the video's server answered 403 Forbidden", 403),
        previews.Refused("the video's server answered 429 Too Many Requests", 429),
    ]
    asked = []

    async def source(self, item, options, ctx, run):
        asked.append(item.key)
        return previews.Media(f"http://127.0.0.1:9/{item.key}-{len(asked)}.mp4", duration=30.0)

    async def cut(url, start, path, root):
        if failed:
            return False  # (nothing, and nothing said)
        path.write_bytes(b"clip")
        return True

    def check(self, url):
        if failed:
            raise failed.pop()

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews.Relay, "check", check)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/0"
    assert client.get(clip).status_code == 503 and asked == ["a"]  # (not 404: none)
    assert client.get(clip).status_code == 503 and asked == ["a"]  # (its link, as it was)
    assert client.get(clip).status_code == 200 and asked == ["a", "a"]  # (its link again)


def test_a_video_whose_listed_link_expired_has_its_files_listed_again(client, monkeypatch):
    """A video whose clips come from the link its listing found (a gallery's file's): that link
    turned down as if it had expired (a 403), the job's files are listed again, first in line,
    if they were listed a while ago, and its clips come from its link as it is now. Not if they
    were listed lately: so fresh, it hadn't expired (the video's gone, say); nor once more as
    they were just listed again, their listing not saved yet (a clip asked for meanwhile)."""
    listed, expired, turned = [], {"listing=1"}, []
    real = listings.Listings.save

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        return [Item("a", "a.mp4", url=f"http://127.0.0.1:9/a.mp4?listing={len(listed)}")]

    async def source(self, item, options, ctx, run):
        return previews.Media(item.url, duration=30.0)

    async def cut(url, start, path, root):
        if url.rsplit("?", 1)[1] in expired:
            return False  # (nothing, and nothing said)
        path.write_bytes(b"clip")
        return True

    def check(self, url):
        if url.rsplit("?", 1)[1] in expired:
            raise previews.Refused("the video's server answered 403 Forbidden", 403)

    async def set_listing(self, job_id, listing):
        if len(listed) == 2 and not turned:  # (listed again, not saved yet: its old link,
            turned.append(job_id)  # turned down meanwhile)
            await self.relist(job_id)
        return await real(self, job_id, listing)

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(Dummy, "listed_source", lambda self, item, link: bool(link))
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews.Relay, "check", check)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    monkeypatch.setattr(listings.Listings, "save", set_listing)
    db = client.app.state.services.store.db
    sql = "UPDATE jobs SET listing = json_set(listing, '$.listed_at', ?) WHERE id = ?"
    client.post("/api/queue/pause")
    job = add(client, files="a")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/{{}}"
    assert client.get(clip.format(0)).status_code == 503  # (its link, turned down)
    time.sleep(0.5)  # (a listing it set off would have begun)
    assert len(listed) == 1  # (listed just now)
    client.portal.call(db.execute, sql, (now(-listings.RELIST_AFTER - 1), job["id"]))  # a while ago
    assert client.get(clip.format(0)).status_code == 503
    wait_until(lambda: client.get(clip.format(0)).status_code == 200)  # (listed again)
    wait_until(lambda: turned)  # (its listing is saved a moment after its files are)
    assert len(listed) == 2
    expired.add("listing=2")
    assert client.get(clip.format(1)).status_code == 503
    time.sleep(0.5)
    assert len(listed) == 2  # (listed again just now)


def test_a_videos_source_ahead_of_time_is_found_at_the_lowest_priorities(client, monkeypatch):
    """Where a video is (its tool run to find it) for its clips or its picture (a frame) ahead of
    time is found at the lowest priorities there are, as FFmpeg cuts them: it takes the CPU no
    window, nor download, wants; for one the file picker asks for, as any of the job's runs."""
    jails = []
    real = sandbox.spawn

    async def spawn(argv, jail, **kwargs):
        jails.append((jail.what, jail.idle))
        return await real(argv, jail, **kwargs)

    async def source(self, item, options, ctx, run):
        await run([sys.executable, "-c", "print('found')"])
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4", duration=30.0)

    async def cut(url, start, path, root):
        path.write_bytes(b"clip")
        return True

    def finding(job):
        return [idle for what, idle in jails if what == f"job {job['id']}, finding a preview"]

    monkeypatch.setattr(sandbox, "spawn", spawn)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(
        pictures, "firsts", lambda items, count=None: [i for i in items if i.key == "a"]
    )
    client.post("/api/queue/pause")

    async def no_frame(self, job, tool, ctx, item, path, idle=False):
        return False  # (none: a's clips alone find it)

    with monkeypatch.context() as clipped:
        clipped.setattr(pictures.Pictures, "_video_frame", no_frame)
        job = add(client, "https://a.b/clips", files="a,b")
        client.post(f"/api/jobs/{job['id']}/pause")
        wait_until(lambda: finding(job))  # (a's clip, ahead of time)
        assert client.get(f"/api/jobs/{job['id']}/items/1/preview/0").status_code == 200  # (b's)
        assert finding(job) == [True, False]
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch_clips=False))
    job = add(client, "https://a.b/pictures", files="a")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_until(lambda: finding(job))  # (a's picture, a frame of it, ahead of time)
    assert finding(job) == [True]


def test_a_picture_whose_listed_link_expired_has_its_files_listed_again(
    client, file_server, monkeypatch
):
    """A file's picture from the link its listing found, turned down as if it had expired (a
    410, as a site answers for its signed links once they're stale): the job's files are listed
    again if they were listed a while ago, and its picture comes from its link as it is now. Not
    if they were listed lately: that picture is given up on."""
    listed = []

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        stale = "?status=410" if len(listed) == 1 else ""
        thumb = f"/pics/red/{{}}{len(listed)}.png{stale}"
        return [
            Item(
                key,
                f"{key}.jpg",
                url=f"http://127.0.0.1:9/{key}.jpg",
                thumb=file_server.url(thumb.format(key)),
            )
            for key in "ab"
        ]

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "listed_source", lambda self, item, link: bool(link))
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))  # (asked for alone)
    db = client.app.state.services.store.db
    sql = "UPDATE jobs SET listing = json_set(listing, '$.listed_at', ?) WHERE id = ?"
    client.post("/api/queue/pause")
    job = add(client, files="a,b")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    items = f"/api/jobs/{job['id']}/items"
    assert client.get(f"{items}/0/thumb").status_code == 404  # (turned down)
    time.sleep(0.5)  # (a listing it set off would have begun)
    assert len(listed) == 1  # (listed just now)
    client.portal.call(db.execute, sql, (now(-listings.RELIST_AFTER - 1), job["id"]))  # a while ago
    assert client.get(f"{items}/1/thumb").status_code == 404
    wait_until(lambda: client.get(f"{items}/1/thumb").status_code == 200)  # (listed again)
    assert len(listed) == 2 and client.get(f"{items}/0/thumb").status_code == 200


def test_pictures_fetched_stay_as_their_files_links_change(client, file_server, monkeypatch):
    """Pictures fetched of a job's files listed again with other links to them (sites sign
    theirs anew) are those of their new links, not fetched again; but one whose link another
    file still has stays its, the file whose link changed getting its own."""
    listed = []

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        n = len(listed)
        thumbs = {"a": f"/pics/red/a.png?n={n}", "b": f"/pics/blue/s.png?n={n}"}
        thumbs["c"] = "/pics/blue/s.png?n=1"  # (b's first: still)
        return [
            Item(
                key, f"{key}.jpg", url=f"http://127.0.0.1:9/{key}.jpg", thumb=file_server.url(thumb)
            )
            for key, thumb in thumbs.items()
        ]

    def fetched():
        return sum("/pics/" in path for _, path, _ in file_server.requests)

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))  # (asked for alone)
    client.post("/api/queue/pause")
    job = add(client, files="a,b,c")
    client.post(f"/api/jobs/{job['id']}/pause")
    listing = wait_listed(client, job["id"])["listing"]
    items = f"/api/jobs/{job['id']}/items"
    for idx in range(3):
        assert client.get(f"{items}/{idx}/thumb").status_code == 200
    before = fetched()
    assert before == 2  # (b's and c's the same)
    folder = client.app.state.services.settings.previews_dir / job["id"] / "thumbs"
    was, now = (thumbs.thumb_id(file_server.url(f"/pics/red/a.png?n={n}")) for n in (1, 2))
    fingerprint = (folder / f"{was}.phash").read_text()
    refresh_listing(client, job["id"], listing)
    pictured = [item["pictured"] for item in client.get(items).json()]
    assert pictured == [True, False, True]  # (a's carried over; b's its own, to fetch)
    assert (folder / f"{now}.phash").read_text() == fingerprint  # (its fingerprint too)
    for idx in range(3):
        assert client.get(f"{items}/{idx}/thumb").status_code == 200
    assert fetched() == before + 1  # (b's alone)


# Files of two jobs, and the pictures each has (``/scenes/``): a picture and its copy, of
# another name; the same picture, other names; the same name, other pictures
_LISTED = {
    "a": [("sunset.jpg", 1), ("cat.jpg", 2), ("beach.jpg", 4)],
    "b": [("Sunset (1).jpg", 1), ("dog.jpg", 2), ("beach.jpg", 5)],
}


def _pictured(
    client, file_server, monkeypatch, paths: bool = False, fetched: bool = True
) -> dict[str, str]:
    """Two jobs whose files are _LISTED, waiting, their pictures fetched (or not): their ids.
    ``paths``: their tool says where their files are, downloaded (for the trash)."""
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))  # (asked for alone)

    async def list_items(self, url, options, ctx, run, found=None):
        return [
            Item(
                f"k{n}",
                name,
                url=f"http://127.0.0.1:9/{name}",
                thumb=file_server.url(f"/scenes/{seed}.png"),
            )
            for n, (name, seed) in enumerate(_LISTED[url.rpartition("/")[2]])
        ]

    def found(self, ctx, items):
        return {item.key: str(ctx.download_dir / item.path) for item in items if item.path}

    monkeypatch.setattr(Dummy, "list_items", list_items)
    if paths:
        monkeypatch.setattr(Dummy, "paths", found)
    jobs = {}
    for name in _LISTED:
        body = {"url": f"https://a.b/{name}", "tool": "dummy", "paused": True}
        jobs[name] = client.post("/api/jobs", json=body).json()[0]["id"]
        wait_listed(client, jobs[name])
        for idx in range(len(_LISTED[name]) if fetched else 0):
            assert client.get(f"/api/jobs/{jobs[name]}/items/{idx}/thumb").status_code == 200
    return jobs


def _dupes(client, job_id: str) -> list:
    """How many copies each of a job's files has (and how many are downloaded)."""
    return [item["dupes"] for item in client.get(f"/api/jobs/{job_id}/items").json()]


def test_a_files_copies_are_counted_among_the_jobs_files(client, file_server, monkeypatch):
    """A picture's copies among every job's files, chosen or downloaded: found by what they look
    like as their pictures are fingerprinted (the same picture, whatever their names), and by
    their names (the same name, till both pictures are there: then, unlike, no copy); counted on
    each, with how many are downloaded. A file unchosen is no copy, nor is one of a job removed."""
    jobs = _pictured(client, file_server, monkeypatch, paths=True)

    def dupes(name: str) -> list:
        return _dupes(client, jobs[name])

    wait_until(lambda: dupes("a") == dupes("b") == [[2, 0], [2, 0], None])
    client.put(f"/api/jobs/{jobs['b']}/items", json={"selected": [1, 2]})
    wait_until(lambda: dupes("a") == [None, [2, 0], None])
    client.put(f"/api/jobs/{jobs['b']}/items", json={"selected": [0, 1, 2]})
    wait_until(lambda: dupes("a") == [[2, 0], [2, 0], None])
    services = client.app.state.services
    (services.settings.download_dir / "b").mkdir()
    (services.settings.download_dir / "b" / "Sunset (1).jpg").write_bytes(b"its bytes")
    client.portal.call(services.store.mark_done, jobs["b"], {"k0"})
    client.portal.call(services.store.found_at, jobs["b"], {0: "b/Sunset (1).jpg"})
    wait_until(lambda: dupes("a") == dupes("b") == [[2, 1], [2, 0], None])
    trashed = client.delete(f"/api/jobs/{jobs['b']}/items/0/file")
    assert trashed.status_code == 200, trashed.text
    wait_until(lambda: dupes("a") == [None, [2, 0], None])  # (in the trash: neither now)
    assert client.post("/api/trash/restore", json={"ids": [trashed.json()["id"]]}).json()[
        "restored"
    ]
    wait_until(lambda: dupes("a") == [[2, 1], [2, 0], None])
    client.delete(f"/api/jobs/{jobs['b']}")
    wait_until(lambda: dupes("a") == [None, None, None])


def test_a_files_copies_as_their_windows_list_them(client, file_server, monkeypatch):
    """A file's copies, each as its own window lists it, with how alike it is to the file, tagged
    (304 while they're the same). Ignored, a copy isn't one (nor once downloaded), till it's
    unignored. Those chosen go: downloaded ones to the trash, the others no longer chosen; and
    they're put back, chosen again."""
    jobs = _pictured(client, file_server, monkeypatch, paths=True)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
    asked = client.get(f"/api/dupes?job={jobs['a']}&idx=0")
    answer = asked.json()
    file, [copy] = answer["file"], answer["copies"]
    assert (file["job"], file["idx"], file["name"], file["width"], file["height"]) == (
        jobs["a"],
        0,
        "sunset.jpg",
        None,  # (its site's picture's size isn't its own)
        None,
    )
    assert (copy["job"], copy["idx"], copy["name"], copy["pictured"]) == (
        jobs["b"],
        0,
        "Sunset (1).jpg",
        True,
    )
    likeness = {k: copy[k] for k in ("exact", "visual", "named", "overall")}
    assert likeness == {"exact": False, "visual": 1, "named": 1, "overall": 1}
    assert (copy["width"], copy["height"]) == (None, None)  # (nor its)
    assert (file["tool"], copy["tool"]) == ("dummy", "dummy")
    assert answer["comparing"] is False and answer["thresholds"]["overall"] == 0.7
    again = {"If-None-Match": asked.headers["ETag"]}
    assert client.get(f"/api/dupes?job={jobs['a']}&idx=0", headers=again).status_code == 304
    assert client.get(f"/api/dupes?job={jobs['a']}&idx=9").status_code == 404
    assert client.get(f"/api/dupes?job={jobs['a']}&idx=2").json()["copies"] == []  # (beach's)

    cats = {"file": {"job": jobs["a"], "idx": 1}, "copies": [{"job": jobs["b"], "idx": 1}]}
    assert client.post("/api/dupes/ignore", json=cats).json() == {"ignored": 1}
    assert _dupes(client, jobs["a"]) == [[2, 0], None, None]
    services = client.app.state.services
    (services.settings.download_dir / "b").mkdir()
    for name in ("Sunset (1).jpg", "dog.jpg"):
        (services.settings.download_dir / "b" / name).write_bytes(b"its bytes")
    client.portal.call(services.store.mark_done, jobs["b"], {"k0", "k1"})
    client.portal.call(services.store.found_at, jobs["b"], {0: "b/Sunset (1).jpg", 1: "b/dog.jpg"})
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], None, None])  # (dog's, downloaded too)
    assert client.post("/api/dupes/unignore", json=cats).json() == {"unignored": 1}  # (its path)
    assert _dupes(client, jobs["a"]) == [[2, 1], [2, 1], None]

    sunsets = {"file": {"job": jobs["a"], "idx": 0}, "copies": [{"path": "b/Sunset (1).jpg"}]}
    gone = client.post("/api/dupes/trash", json=sunsets).json()
    assert (len(gone["entries"]), gone["unchosen"], gone["failed"]) == (1, [], [])
    wait_until(lambda: _dupes(client, jobs["a"]) == [None, [2, 1], None])
    client.post("/api/trash/restore", json={"ids": [gone["entries"][0]["id"]]})
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], [2, 1], None])
    beach = {"file": {"job": jobs["b"], "idx": 1}, "copies": [{"job": jobs["a"], "idx": 1}]}
    gone = client.post("/api/dupes/trash", json=beach).json()
    assert gone == {"entries": [], "unchosen": [{"job": jobs["a"], "idx": 1}], "failed": []}
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], None, None])
    client.post(f"/api/jobs/{jobs['a']}/items/choose", json={"items": [1]})
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1], [2, 1], None])


def test_all_files_compared_anew_show_as_dl_uis_own(client, file_server, monkeypatch):
    """Files compared with each other anew, as Settings' thresholds change, show among the running
    tasks once that takes long, not before: as dl-ui's own, after the jobs', how far it is and with
    no way to stop it; and no longer once they are."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
    wait_until(lambda: client.get("/api/tasks").json() == [])
    go, rested, mine = asyncio.Event(), copies._rested, client.app.state.services.manager.copies

    async def resting(began: float) -> float:
        await go.wait()
        return await rested(began)

    def choose(overall: float) -> None:
        client.portal.call(go.clear)
        changes = {"duplicates": {"overall": overall}}
        assert client.put("/api/settings", json=changes).status_code == 200
        assert mine._rematching is not None

    monkeypatch.setattr(copies, "_rested", resting)
    monkeypatch.setattr(tasks, "LASTING", 60)
    choose(0.8)
    assert client.get("/api/tasks").json() == []
    client.portal.call(go.set)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, None])  # (the cat, the dog: 75%)
    wait_until(lambda: mine._rematching is None)

    monkeypatch.setattr(tasks, "LASTING", 0)
    choose(0.7)
    wait_until(lambda: client.get("/api/tasks").json())
    for body in ({"profile": ":server"}, {"job": "duplicates"}):  # (nothing of it stops)
        assert client.post("/api/tasks/stop", json=body).status_code == 200
        [own] = client.get("/api/tasks").json()
        [job] = own["jobs"]
        [group] = job["groups"]
        [task] = group["tasks"]
        assert (own["profile"], job["id"], group["kind"]) == (":server", "duplicates", "comparing")
        assert (task["what"], task["stops"], group["waiting"]) == ("6 files · 0%", False, 0)
        assert task["began"]
    client.portal.call(go.set)
    wait_until(lambda: client.get("/api/tasks").json() == [])
    assert _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None]


def _sets(client) -> dict[str, list[dict]]:
    """The sets of copies there are: by where the file kept in each is, its copies."""
    return {_at(one["file"]): one["copies"] for one in client.get("/api/dupes/sets").json()["sets"]}


def _at(file: dict) -> str:
    """Where a file is, as the sets have it."""
    return file.get("path") or f"{file['job']}:{file['idx']}"


def test_every_file_that_has_copies_is_in_a_set(client, file_server, monkeypatch):
    """The files that have copies, in sets of them, chosen or downloaded: the one to keep as its
    window lists it, the others by where they are, with how alike they are to it and how big they
    are, if that's known; and when it was last updated: as a copy was found, whatever became of its
    files since. One that's downloaded is kept unless another's clearly bigger."""

    def updated() -> list[str]:
        """When the sunsets' set was, and the cat's and the dog's."""
        sets = client.get("/api/dupes/sets").json()["sets"]
        return [one["updated"] for one in sorted(sets, key=lambda one: one["file"]["idx"])]

    began = browse.stamp_at(time.time())
    jobs = _pictured(client, file_server, monkeypatch, paths=True)
    a, b = jobs["a"], jobs["b"]
    wait_until(lambda: len(_sets(client)) == 2)  # (the sunsets, the cat and the dog)
    first = updated()
    assert min(first) > began
    asked = client.get("/api/dupes/sets")
    assert asked.json()["comparing"] in (True, False)
    again = {"If-None-Match": asked.headers["ETag"]}
    wait_until(lambda: client.get("/api/dupes/sets", headers=again).status_code == 304)
    sunset = next(one for one in asked.json()["sets"] if one["file"]["name"] == "sunset.jpg")
    assert (_at(sunset["file"]), sunset["file"]["thumb"] is not None) == (f"{a}:0", True)
    assert (sunset["file"]["dupes"], sunset["file"]["selected"]) == ([2, 0], True)
    assert sunset["copies"] == [
        {"job": b, "idx": 0, "name": "Sunset (1).jpg", "size": None, "overall": 1, "twin": None}
    ]

    services = client.app.state.services
    client.portal.call(services.store.update_items, a, {0: {"size": 5000}})
    (services.settings.download_dir / "b").mkdir()
    (services.settings.download_dir / "b" / "Sunset (1).jpg").write_bytes(b"x" * 4900)
    client.portal.call(services.store.mark_done, b, {"k0"})
    client.portal.call(services.store.update_items, b, {0: {"size": 4900}})
    client.portal.call(services.store.found_at, b, {0: "b/Sunset (1).jpg"})
    wait_until(lambda: "b/Sunset (1).jpg" in _sets(client))  # (not much smaller: it's kept)
    kept = next(
        one["file"]
        for one in client.get("/api/dupes/sets").json()["sets"]
        if one["file"].get("path") == "b/Sunset (1).jpg"
    )
    assert (kept["name"], kept["size"], kept["kind"]) == ("Sunset (1).jpg", 4900, "image")
    assert client.get("/api/thumbs/b/Sunset (1).jpg", params={"v": kept["thumb"]}).status_code in (
        200,
        404,  # (these bytes are no picture)
    )

    def copies() -> list[tuple]:
        of = _sets(client).get("b/Sunset (1).jpg", ())
        return [(_at(copy), copy["size"], copy["overall"]) for copy in of]

    wait_until(lambda: copies() == [(f"{a}:0", 5000, 1)])  # (its size, once that's gathered too)
    client.portal.call(services.store.update_items, a, {0: {"size": 9000}})
    wait_until(lambda: f"{a}:0" in _sets(client))  # (clearly bigger: that one is)
    assert updated() == first

    cats = {"file": {"job": a, "idx": 1}, "copies": [{"job": b, "idx": 1}]}
    client.post("/api/dupes/ignore", json=cats)
    assert list(_sets(client)) == [f"{a}:0"]
    client.post("/api/dupes/unignore", json=cats)
    assert len(_sets(client)) == 2
    client.put("/api/settings", json={"duplicates": {"overall": 0.8}})  # (the cat and the dog: 75%)
    wait_until(lambda: list(_sets(client)) == [f"{a}:0"])
    client.put("/api/settings", json={"duplicates": {"overall": 0.7}})
    wait_until(lambda: len(_sets(client)) == 2)
    assert (updated()[0], updated()[1] > first[1]) == (first[0], True)  # (found again)
    client.delete(f"/api/jobs/{b}")  # (its file's still in the downloads, till that goes too)
    wait_until(lambda: {_at(c) for c in _sets(client)[f"{a}:0"]} == {"b/Sunset (1).jpg"})
    client.delete("/api/files/b/Sunset (1).jpg")
    wait_until(lambda: _sets(client) == {})


def test_a_set_isnt_updated_as_its_files_are_downloaded(client, file_server, monkeypatch):
    """Copies found as they were listed are none found anew as they're downloaded, and known by
    their paths from then on: two of a set at once, too."""
    monkeypatch.setitem(_LISTED, "a", [("sunset.jpg", 1)])
    monkeypatch.setitem(_LISTED, "b", [("Sunset (1).jpg", 1), ("Sunset (2).jpg", 1)])
    jobs = _pictured(client, file_server, monkeypatch, paths=True)

    def copies() -> dict[str, float | None]:
        """The set's, but the one kept: how alike each is to it."""
        return {_at(copy): copy["overall"] for them in _sets(client).values() for copy in them}

    wait_until(lambda: [*copies().values()] == [1, 1])  # (by what they look like)
    [was] = client.get("/api/dupes/sets").json()["sets"]
    services = client.app.state.services
    paths = {0: "b/Sunset (1).jpg", 1: "b/Sunset (2).jpg"}
    (services.settings.download_dir / "b").mkdir()
    for path in paths.values():
        (services.settings.download_dir / path).write_bytes(b"its bytes")
    client.portal.call(services.store.update_items, jobs["b"], {0: {"size": 9}})
    client.portal.call(services.store.mark_done, jobs["b"], {"k0", "k1"})
    client.portal.call(services.store.found_at, jobs["b"], paths)
    wait_until(lambda: copies().keys() == {f"{jobs['a']}:0", paths[1]})
    [now] = client.get("/api/dupes/sets").json()["sets"]
    assert (_at(now["file"]), now["updated"]) == (paths[0], was["updated"])


def test_the_sets_of_copies_are_there_before_theyre_asked_for(client, file_server, monkeypatch):
    """They're listed as they change, whether or not a window asks: it has them at once as it
    opens, however long listing them again takes; what a window did alone is waited for."""
    monkeypatch.setattr(dupes, "READY", 0.02)
    services = client.app.state.services
    mine = services.manager.copies
    client.portal.call(mine._walk_first.set)  # (the download folder's files, found now)
    jobs = _pictured(client, file_server, monkeypatch)

    def listed() -> list:
        return json.loads(was.answer.body)["sets"] if (was := dupes._listed.get(mine)) else []

    wait_until(lambda: len(listed()) == 2)  # (none has asked for them)
    held, sets = [], mine.sets

    async def slow():
        held.append(asyncio.Event())
        await held[-1].wait()
        return await sets()

    monkeypatch.setattr(mine, "sets", slow)
    client.delete(f"/api/jobs/{jobs['b']}")
    wait_until(lambda: held)  # (being listed anew: the last ones meanwhile)
    assert len(_sets(client)) == 2
    monkeypatch.setattr(mine, "sets", sets)
    client.portal.call(held[0].set)
    wait_until(lambda: _sets(client) == {})


def test_a_sets_extra_copies_go_and_come_back(settings, registry, file_server, monkeypatch):
    """What's extra in sets of copies goes, as copies chosen do: downloaded, to the trash; to be,
    no longer chosen; at once no copies of what stays. A file that stays in a set never goes, nor
    does one that wouldn't leave a copy behind: what stays must be there, and downloaded if what
    goes is."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    data = random.Random(3).randbytes(1 << 16)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name in ("sunset.jpg", "sunset (1).jpg", "copy of it.jpg"):
        (folder / name).write_bytes(data)  # (no picture: the same bytes)

    def trash(*sets: tuple[dict, list[dict]]) -> dict:
        body = {"sets": [{"file": file, "copies": copies} for file, copies in sets]}
        answer = client.post("/api/dupes/sets/trash", json=body)
        assert answer.status_code == 200, answer.text
        return answer.json()

    def path(name: str) -> dict:
        return {"path": f"x/{name}"}

    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: [c["twin"] for c in _sets(client).get("x/sunset.jpg", [])] == [0, 0])
        jobs = _pictured(client, file_server, monkeypatch, paths=True)
        a, b = jobs["a"], jobs["b"]
        # (the jobs' sunsets, sure of each other, are a set; and by their names may be in this one)
        wait_until(lambda: len(_sets(client)) == 3)
        assert {_at(c) for c in _sets(client)["x/sunset.jpg"]} == {
            "x/sunset (1).jpg",
            "x/copy of it.jpg",
            f"{a}:0",
            f"{b}:0",
        }
        # a file that stays never goes; one goes once, though it's in two sets
        gone = trash(
            (path("sunset.jpg"), [path("sunset (1).jpg"), path("copy of it.jpg")]),
            (path("copy of it.jpg"), [path("sunset.jpg"), path("sunset (1).jpg")]),
        )
        assert (len(gone["entries"]), gone["unchosen"], gone["failed"]) == (1, [], [])
        assert sorted(p.name for p in folder.iterdir()) == ["copy of it.jpg", "sunset.jpg"]
        assert "x/sunset (1).jpg" not in {_at(c) for c in _sets(client)["x/sunset.jpg"]}  # (now)
        ids = [entry["id"] for entry in gone["entries"]]
        client.post("/api/trash/restore", json={"ids": ids})
        wait_until(
            lambda: (
                {_at(c) for c in _sets(client)["x/sunset.jpg"]}
                >= {"x/sunset (1).jpg", "x/copy of it.jpg"}
            )
        )
        # those to be: no longer chosen, and chosen again
        gone = trash((path("sunset.jpg"), [{"job": a, "idx": 0}, {"job": b, "idx": 0}]))
        assert gone["entries"] == gone["failed"] == []
        assert gone["unchosen"] == [{"job": a, "idx": 0}, {"job": b, "idx": 0}]
        assert all("path" in c for c in _sets(client)["x/sunset.jpg"])
        client.post(f"/api/jobs/{a}/items/choose", json={"items": [0]})
        wait_until(lambda: f"{a}:0" in {_at(c) for c in _sets(client)["x/sunset.jpg"]})
        # nothing that's here goes for one that isn't yet, nor for one that's gone
        gone = trash(({"job": a, "idx": 0}, [path("sunset.jpg"), {"job": b, "idx": 1}]))
        assert (gone["entries"], gone["unchosen"]) == ([], [{"job": b, "idx": 1}])
        why = "The item that stays isn't downloaded yet"
        assert gone["failed"] == [{"name": "x/sunset.jpg", "error": why}]
        (folder / "copy of it.jpg").unlink()
        outside = [{"path": "../x/sunset.jpg"}, {"path": "/etc/passwd"}, {"job": "none", "idx": 0}]
        for stays in (path("copy of it.jpg"), *outside):
            gone = trash((stays, [path("sunset.jpg")]))
            why = "The item that stays isn't there anymore"
            assert gone["failed"] == [{"name": "x/sunset.jpg", "error": why}]
        gone = trash((path("sunset.jpg"), [path("copy of it.jpg"), *outside]))
        assert [f["error"] for f in gone["failed"]] == ["This file isn't there anymore"] * 4
        assert sorted(p.name for p in folder.iterdir()) == ["sunset (1).jpg", "sunset.jpg"]
        assert client.post("/api/dupes/sets/trash", json={"sets": []}).status_code == 422


def test_what_an_open_copies_window_lacks_is_fetched(client, file_server, monkeypatch):
    """Only what's there is compared: files of the same name are copies till their pictures say,
    and those of other names aren't. A copies window opened fetches what it lacks (those of the
    file and its copies alone), and they're compared as they come."""
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, [2, 0]])  # (by their names)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 60)  # (as one is fetched, gathered again at once)

    def asked(idx: int) -> dict:
        return client.get(f"/api/dupes?job={jobs['a']}&idx={idx}").json()

    first = asked(0)  # (once: asked again, what it lacked may have come)
    assert first["comparing"] and first["copies"][0]["visual"] is None
    wait_until(lambda: not asked(0)["comparing"])
    assert asked(0)["copies"][0]["visual"] == 1
    assert asked(2)["comparing"]
    wait_until(lambda: not asked(2)["comparing"])
    assert asked(2)["copies"] == []  # (unlike)
    assert _dupes(client, jobs["a"]) == [[2, 0], None, None]  # (cat's and dog's: never fetched)


def test_a_videos_copies_window_fetches_nothing_of_it_yet(client, file_server, monkeypatch):
    """What a video looks like is its frames' (to come): its copies window doesn't fetch its
    picture (again each time it asks, as that tells nothing more), nor says it's comparing."""
    monkeypatch.setitem(_LISTED, "a", [("clip.mp4", 1)])
    monkeypatch.setitem(_LISTED, "b", [("clip (1).mp4", 1)])
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0]])  # (by their names)
    asked, thumbnail = [], pictures.Pictures.thumbnail

    async def counted(self, job_id, idx, rank=0):
        asked.append((job_id, idx))
        return await thumbnail(self, job_id, idx, rank)

    monkeypatch.setattr(pictures.Pictures, "thumbnail", counted)
    for _ in range(3):
        assert not client.get(f"/api/dupes?job={jobs['a']}&idx=0").json()["comparing"]
    assert asked == []


def test_an_open_windows_lack_is_fetched_first_while_it_asks(client, file_server, monkeypatch):
    """What an open copies window lacks is fetched first, before what the file picker asks for,
    as long as it asks again within LEASE: then, a fetch still waiting its turn isn't."""
    monkeypatch.setattr(copies, "LEASE", 0.1)  # (and as often, it's looked at)
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    wait_until(lambda: _dupes(client, jobs["a"])[0] == [2, 0])
    now = [time.monotonic()]  # (the lease's clock: the test's, that moves as it says alone)
    monkeypatch.setattr(copies, "time", SimpleNamespace(monotonic=lambda: now[0]))
    waited, gone = [], []

    async def waiting(self, job_id, idx, rank=0):  # (its turn never comes)
        waited.append((job_id, idx, rank))
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            gone.append((job_id, idx))
            raise

    monkeypatch.setattr(pictures.Pictures, "thumbnail", waiting)
    for _ in range(4):  # (asked again within LEASE, twice that in all, looked at meanwhile: kept)
        assert client.get(f"/api/dupes?job={jobs['a']}&idx=0").json()["comparing"]
        now[0] += 0.05
        time.sleep(0.15)
    assert sorted(waited) == sorted([(jobs["a"], 0, -1), (jobs["b"], 0, -1)]) and not gone
    now[0] += 0.2  # (asked no more)
    wait_until(lambda: len(gone) == 2)
    failed = []

    async def failing(self, job_id, idx, rank=0):  # (there's none)
        failed.append(idx)
        raise JobError("Couldn't get a picture of this file", 404)

    monkeypatch.setattr(pictures.Pictures, "thumbnail", failing)
    client.get(f"/api/dupes?job={jobs['a']}&idx=2")
    wait_until(lambda: len(failed) == 2)  # (beach's, both)
    for _ in range(3):
        assert not client.get(f"/api/dupes?job={jobs['a']}&idx=2").json()["comparing"]
    assert len(failed) == 2  # (not asked for again, for a while)


def test_pictures_kept_before_fingerprints_get_theirs(settings, registry, file_server, monkeypatch):
    """Pictures an older dl-ui kept have no fingerprints: as dl-ui starts, they're fingerprinted,
    from themselves, one at a time, and their files' copies are found by them."""
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
    kept = list(settings.previews_dir.rglob("*.phash"))
    assert len(kept) == 6
    for fingerprint in kept:
        fingerprint.unlink()
    with contextlib.closing(sqlite3.connect(settings.db_path)) as db, db:
        for table in ("compared", "copies"):  # (nor did it keep what's compared)
            db.execute(f"DELETE FROM {table}")
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
        assert sorted(settings.previews_dir.rglob("*.phash")) == sorted(kept)


def test_pictures_and_videos_are_told_as_the_downloads_window_tells_them(
    client, file_server, monkeypatch
):
    """Pictures and videos are told by their names as the Downloads window tells them, whatever
    Python's types say; a job's file of a name that says nothing, or that it's an archive, a video
    if its tool says it may be (yt-dlp's, named by their titles); music not, whatever its tool
    says."""
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    names = ("My clip{}", "song{}.mp3", "a{}.jxl", "What's in my{}.zip")
    for album, more in (("a", ""), ("b", " (1)")):
        monkeypatch.setitem(_LISTED, album, [(name.format(more), 1) for name in names])
    jobs = _pictured(client, file_server, monkeypatch, fetched=False)
    dupes = [[2, 0], None, [2, 0], [2, 0]]  # (by their names)
    wait_until(lambda: _dupes(client, jobs["a"]) == dupes)
    listed = client.get(f"/api/jobs/{jobs['a']}/items").json()
    assert not any(item.get("archive") for item in listed)


def test_a_clip_is_shown_before_its_frames_are_fingerprinted(
    client, settings, file_server, monkeypatch
):
    """A clip goes to the window that asks for it as soon as it's cut, a job's or the download
    folder's: its frames are fingerprinted after that, in a thread (nothing waits for them), and
    that's told."""
    order, go, told = [], threading.Event(), []
    keep = previews.keep_frames

    def keep_frames(clip, root, start):
        go.wait(10)  # (till it's shown; if it's waited for instead, in a while: before)
        order.append("fingerprinted")
        return keep(clip, root, start)

    async def source(self, item, options, ctx, run):
        return Media(file_server.url(f"/videos/{item.key}.mp4?seconds=20"), duration=20.0)

    monkeypatch.setattr(previews, "keep_frames", keep_frames)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))
    client.post("/api/queue/pause")
    job = add(client, files="a.mp4")
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    (settings.download_dir / "x").mkdir()
    (settings.download_dir / "x" / "v.mp4").write_bytes(video(20))
    thumbs.listen(told.append)
    try:
        for n, clip in enumerate(
            (f"/api/jobs/{job['id']}/items/0/preview/0", "/api/clips/0/x/v.mp4")
        ):
            assert client.get(clip).status_code == 200
            order.append("shown")
            go.set()
            wait_until(lambda n=n: len(told) == n + 1)
            go.clear()
    finally:
        thumbs.unlisten(told.append)
    assert order == ["shown", "fingerprinted"] * 2
    assert all(
        clip.suffix == ".mp4"
        and previews.frames_of(clip.with_suffix(".phash"), settings.download_dir)
        for clip in told
    )


def test_hashing_shows_among_the_running_tasks(settings, registry, file_server, monkeypatch):
    """Hashing shows among the running tasks while it's under way: a job's clips' frames under the
    job, the download folder's (of its files no job lists) under a job of its own, through no
    proxy, and there its files' pictures being made too, with how many wait their turn; and it
    stops from there, one at a time or all of it, those waiting too: not again till dl-ui starts
    again (as the job's files are gathered again, say)."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    go, held = threading.Event(), asyncio.Event()  # (the pool's threads, as few as can be)
    keep, make = previews.keep_frames, thumbs.from_file

    def keep_frames(clip, root, start):  # (in a thread: as they are)
        go.wait(30)
        return keep(clip, root, start)

    async def making(file, *args):
        await held.wait()
        return await make(file, *args)

    async def source(self, item, options, ctx, run):
        return Media(file_server.url(f"/videos/{item.key}.mp4?seconds=20"), duration=20.0)

    monkeypatch.setattr(previews, "keep_frames", keep_frames)
    monkeypatch.setattr(thumbs, "from_file", making)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    (folder / "v.mp4").write_bytes(video(20))
    for n in range(3):
        scene(n).save(folder / f"{n}.jpg")

    def shown(kind: str) -> dict[tuple[str, str], tuple[list[str], int]]:
        return {
            (p["profile"], job["id"]): ([t["what"] for t in group["tasks"]], group["waiting"])
            for p in client.get("/api/tasks").json()
            for job in p["jobs"]
            for group in job["groups"]
            if group["kind"] == kind
        }

    hashing = functools.partial(shown, "hashing")

    def making_now() -> tuple[list[str], int]:  # (the download folder's pictures)
        return shown("pictures").get((":server", "downloads"), ([], 0))

    def stop(**what) -> None:
        assert client.post("/api/tasks/stop", json=what).status_code == 200

    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(go.set)  # (before dl-ui stops: its threads, done)
        later.callback(client.portal.call, held.set)
        client.post("/api/queue/pause")
        job = add(client, files="a.mp4")["id"]
        client.post(f"/api/jobs/{job}/pause")
        wait_listed(client, job)
        for n in range(2):
            assert client.get(f"/api/jobs/{job}/items/0/preview/{n}").status_code == 200
        assert client.get("/api/clips/0/x/v.mp4").status_code == 200
        mine, folder, clip = ("direct", job), (":server", "downloads"), "v.mp4 · clip 1"
        name = client.get(f"/api/jobs/{job}/items").json()[0]["name"]
        wait_until(lambda: len(making_now()[0]) == 1)
        [made] = making_now()[0]
        assert made in {"0.jpg", "1.jpg", "2.jpg"}  # (then the others, and then the video)
        assert making_now()[1] == 3
        clips = [f"{name} · clip {n}" for n in (1, 2)]
        assert hashing() == {mine: (clips, 0), folder: ([clip], 0)}
        assert list(hashing()) == [folder, mine]  # (dl-ui's own first)

        def tasks(job_id: str, kind: str) -> list[dict]:
            return next(
                group["tasks"]
                for profile in client.get("/api/tasks").json()
                for shown in profile["jobs"]
                if shown["id"] == job_id
                for group in shown["groups"]
                if group["kind"] == kind
            )

        copies_ = client.app.state.services.manager.copies
        stop(job=job, task=tasks(job, "hashing")[0]["id"])
        wait_until(lambda: hashing()[mine] == (clips[1:], 0))
        client.portal.call(copies_._gather, job)  # (its clip without, not fingerprinted from it)
        assert hashing()[mine] == (clips[1:], 0)
        stop(job="downloads", task=tasks("downloads", "pictures")[0]["id"])  # (the next one's turn)
        wait_until(lambda: making_now()[0] not in ([], [made]) and making_now()[1] == 2)
        stop(job="downloads", kind="pictures")  # (all of those: not its hashing)
        wait_until(lambda: making_now() == ([], 0))
        assert folder in hashing()
        client.portal.call(copies_._read_now, "x/0.jpg")  # (not made as it's read again, either)
        assert making_now() == ([], 0)
        stop(profile=":server")  # (all of it)
        wait_until(lambda: folder not in hashing())
        assert mine in hashing()
        stop(job=job)
        wait_until(lambda: hashing() == {})
        client.portal.call(copies_._gather, job)
        assert hashing() == {}


def test_videos_are_compared_by_the_clips_they_share(client, file_server, monkeypatch):
    """A video is compared by what it looks like as its clips are cut (from the file, downloaded;
    else through the relay), told as each is: the same video under another name is a copy;
    another of its name isn't, once their clips are cut. Their pictures count for them: two of
    unlike names, of the same picture (their sites' covers), are copies. Settings' clips changed,
    those cut before are of other moments than those cut since: no longer compared. (The clip of
    one downloaded gets to its job after its frames are fingerprinted: they count all the same.)"""
    patterns = {"trip.mp4": "testsrc", "Trip (1).mp4": "testsrc"}
    patterns |= {"clip.mp4": "testsrc2", "holiday.mp4": "testsrc", "IMG_77.mp4": "testsrc2"}

    async def source(self, item, options, ctx, run):
        video = f"/videos/{item.key}.mp4?seconds=20&source={patterns[item.name]}"
        return Media(file_server.url(video), duration=20.0)

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    share = safefs.share

    def late(source: Path, dest: Path, root: Path) -> None:
        if source.suffix == ".mp4":
            wait_until(lambda: source not in thumbs.framing())
        share(source, dest, root)

    monkeypatch.setattr(safefs, "share", late)
    monkeypatch.setitem(_LISTED, "a", [("trip.mp4", 1), ("clip.mp4", 2), ("holiday.mp4", 3)])
    monkeypatch.setitem(_LISTED, "b", [("Trip (1).mp4", 1), ("clip (1).mp4", 2), ("IMG_77.mp4", 3)])
    jobs = _pictured(client, file_server, monkeypatch, paths=True, fetched=False)
    services = client.app.state.services
    (services.settings.download_dir / "b").mkdir()
    (services.settings.download_dir / "b" / "clip (1).mp4").write_bytes(
        video(20, source="smptebars")
    )
    client.portal.call(services.store.mark_done, jobs["b"], {"k1"})
    client.portal.call(services.store.found_at, jobs["b"], {1: "b/clip (1).mp4"})
    clips = previews.Choice(prefetch=0, prefetch_clips=False, clip_places=(0.25, 0.75))
    monkeypatch.setattr(previews, "chosen", clips)
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 1], None])  # (by their names)
    for job in jobs.values():
        assert client.get(f"/api/jobs/{job}/items/2/thumb").status_code == 200
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 1], [2, 0]])  # (by covers)
    for job, idx, n in itertools.product(jobs.values(), range(2), range(2)):
        assert client.get(f"/api/jobs/{job}/items/{idx}/preview/{n}").status_code == 200
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, [2, 0]])  # (another video)
    index = services.manager.copies.index  # (each clip's frames read)
    wait_until(lambda: sorted(len(p.clips) for p in index.prints.values()) == [0, 0, 2, 2, 2, 2])
    assert client.put("/api/settings", json={"previews": {"clip_count": 3}}).status_code == 200
    wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 1], [2, 0]])  # (names again)


def test_the_download_folders_videos_are_compared_by_the_clips_they_share(
    settings, registry, monkeypatch
):
    """The download folder's videos are compared by their clips too, as the Downloads window
    cuts them (named for Settings' clips then, whatever they were), and by their pictures: the
    same video by a name unlike its own is a copy. A short video's clip, from its start, shares
    nothing with a long one's, from other moments: their names tell. Settings' clips changed,
    they're no longer compared by them, till they're cut again."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(pictures.Pictures, "unviewed", _never)  # (cut as they're asked for alone)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    sources = {"trip.mp4": "testsrc", "IMG_9.mp4": "testsrc", "spin.mp4": "testsrc2"}
    sources |= {"whirl.mp4": "testsrc2", "bars.mp4": "smptebars", "tv.mp4": "smptebars"}
    for name, source in sources.items():  # (the same videos, not the same bytes: by their looks)
        last = name in ("IMG_9.mp4", "whirl.mp4", "tv.mp4")
        (folder / name).write_bytes(video(20, index_last=last, source=source))
    (folder / "Spin (1).mp4").write_bytes(video(5, source="testsrc2"))
    named = dict.fromkeys(sources) | {"spin.mp4": [2, 2], "Spin (1).mp4": [2, 2]}
    pictured = {"bars.mp4": [2, 2], "tv.mp4": [2, 2]}

    def clipped(*names: str, clips: int = 2) -> None:
        for name, n in itertools.product(names, range(clips)):
            assert client.get(f"/api/clips/{n}/x/{name}").status_code == 200

    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: _counted(client, "x") == named)
        clipped("trip.mp4", "IMG_9.mp4", clips=1)  # (as Settings has clips first)
        trips = {"trip.mp4": [2, 2], "IMG_9.mp4": [2, 2]}
        wait_until(lambda: _counted(client, "x") == named | trips)
        monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
        clipped("spin.mp4", "whirl.mp4")
        clipped("Spin (1).mp4", clips=1)
        for name in pictured:
            assert client.get(f"/api/thumbs/x/{name}").status_code == 200
        spins = {"spin.mp4": [3, 3], "whirl.mp4": [2, 2]}  # (whirl's: by its clips alone)
        wait_until(lambda: _counted(client, "x") == named | trips | spins | pictured)
        index = client.app.state.services.manager.copies.index  # (each clip's frames read)
        wait_until(
            lambda: sorted(len(p.clips) for p in index.prints.values()) == [0, 0, 1, 1, 1, 2, 2]
        )
        assert client.put("/api/settings", json={"previews": {"clip_count": 3}}).status_code == 200
        wait_until(lambda: _counted(client, "x") == named | pictured)


async def _never(self) -> None:
    """(What windows show is never done: what's made in the background never gets its turn.)"""
    await asyncio.Event().wait()


def test_a_downloaded_videos_clips_count_whichever_window_cut_them(
    settings, registry, file_server, monkeypatch
):
    """A job's downloaded video is one video compared, the download folder's too: the clips the
    Downloads window cut of it count, though its job's file picker cut none."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(sys.modules[__name__], "_LISTED", {"a": [("trip.mp4", 1)]})
    for folder, name in (("x", "IMG_9.mp4"), ("b", "trip.mp4")):
        (settings.download_dir / folder).mkdir(parents=True)
        last = name == "IMG_9.mp4"  # (the same video, not the same bytes: by its looks)
        (settings.download_dir / folder / name).write_bytes(video(20, index_last=last))
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch, fetched=False)
        services = client.app.state.services
        client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
        client.portal.call(services.store.found_at, jobs["a"], {0: "b/trip.mp4"})
        for path, n in itertools.product(("b/trip.mp4", "x/IMG_9.mp4"), range(2)):
            assert client.get(f"/api/clips/{n}/{path}").status_code == 200
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 2]])
        assert _counted(client, "x") == {"IMG_9.mp4": [2, 2]}


def test_clips_cut_without_hashes_get_them_from_themselves(
    settings, registry, file_server, monkeypatch
):
    """Clips cut without their frames' fingerprints (by an older dl-ui, or their fingerprinting
    stopped) get them from the clips themselves, in the background, one at a time, a job's and
    the download folder's alike, shown among the running tasks: compared by them as they come."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies.Copies, "_lacks", lambda *args: None)  # (none made but as asked)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(sys.modules[__name__], "_LISTED", {"a": [("trip.mp4", 1)]})

    async def source(self, item, options, ctx, run):
        return Media(file_server.url(f"/videos/{item.key}.mp4?seconds=20"), duration=20.0)

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    (settings.download_dir / "x").mkdir(parents=True)
    (settings.download_dir / "x" / "IMG_9.mp4").write_bytes(video(20))
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch, fetched=False)
        for n in range(2):
            assert client.get(f"/api/jobs/{jobs['a']}/items/0/preview/{n}").status_code == 200
            assert client.get(f"/api/clips/{n}/x/IMG_9.mp4").status_code == 200
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1]])  # (by their clips)
    hashes = sorted(settings.previews_dir.rglob("*.phash"))
    assert len(hashes) == 4
    for kept in hashes:  # (as an older dl-ui cut them)
        kept.unlink()
    go, grays = threading.Event(), previews.grays

    async def held(clip, root):
        await asyncio.to_thread(go.wait, 30)
        return await grays(clip, root)

    monkeypatch.setattr(previews, "grays", held)
    with TestClient(create_app(settings, registry)) as client:  # (dl-ui started again)
        with contextlib.ExitStack() as later:
            later.callback(go.set)

            def hashing() -> list[tuple[str, int, int]]:  # (whose, under way, waiting)
                return sorted(
                    (job["id"], len(group["tasks"]), group["waiting"])
                    for profile in client.get("/api/tasks").json()
                    for job in profile["jobs"]
                    for group in job["groups"]
                    if group["kind"] == "hashing"
                )

            wait_until(lambda: sum(n for _, _, n in hashing()) == 3)  # (one under way)
            assert [(job, sum(n)) for job, *n in hashing()] == sorted(
                [(jobs["a"], 2), ("downloads", 2)]
            )
        wait_until(lambda: sorted(settings.previews_dir.rglob("*.phash")) == hashes)
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 1]])  # (by their clips, again)


def test_the_download_folders_pictures_stopped_stay_stopped_as_its_files_are_read_again(
    settings, registry, monkeypatch
):
    """The download folder's files whose pictures were stopped from the running tasks, one being
    made and one waiting, don't have them made as they're read again (their whole checksums had,
    say), till dl-ui starts again or they change."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for n in range(2):
        scene(n).save(folder / f"{n}.png")
    go, made, make = threading.Event(), [], thumbs.from_file

    async def holding(*args):
        made.append(args[0].name)
        await asyncio.to_thread(go.wait, 30)
        return await make(*args)

    monkeypatch.setattr(thumbs, "from_file", holding)
    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(go.set)
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: made and len(copies_._unmade) == 1)  # (one being made, one waiting)
        stop = {"job": "downloads", "kind": "pictures"}
        assert client.post("/api/tasks/stop", json=stop).status_code == 200
        wait_until(lambda: copies_._makes is None)
        for n in range(2):
            client.portal.call(copies_._read_now, f"x/{n}.png")
        assert (copies_._makes, len(made)) == (None, 1)


def _flipped(data: bytes, *at: int) -> bytes:
    """``data`` with a bit of each of these bytes changed."""
    changed = bytearray(data)
    for n in at:
        changed[n] ^= 1
    return bytes(changed)


def _holding(monkeypatch) -> tuple[list[str], list[threading.Event]]:
    """Each whole checksum held till the last of the events given is set; the files they're of,
    as they're held."""
    gates, held, whole = [threading.Event()], [], sums.whole

    async def holding(root, rel):
        held.append(rel)
        await asyncio.to_thread(gates[-1].wait, 30)
        return await whole(root, rel)

    monkeypatch.setattr(sums, "whole", holding)
    return held, gates


def _sums_kept(settings) -> list[int]:
    """How many checksums are kept of each file (partial, and whole), in order."""
    kept = settings.previews_dir / peeks.FILES
    return sorted(len(p.read_text().split()) for p in kept.glob("*.sum"))


def test_the_download_folders_files_of_the_same_bytes_are_exact_copies(
    settings, registry, monkeypatch
):
    """Files of the download folder that are the same bytes are exact copies, whatever their names:
    of those of the same size as another, a partial checksum is made (of their start, middle and
    end), and of those whose partial ones are the same too, the whole one: in the background,
    once what windows show is made, shown among the running tasks, and kept (not made again as
    dl-ui starts again). One of another size isn't read at all, nor an empty one."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    waiting, idle = [], threading.Event()

    async def unviewed(self):  # (what windows show, made: once it's set)
        waiting.append(asyncio.current_task())
        await asyncio.to_thread(idle.wait, 30)

    monkeypatch.setattr(pictures.Pictures, "unviewed", unviewed)
    data = random.Random(5).randbytes(1 << 20)
    alike = {"trip.mp4": data, "IMG_9.mp4": data, "x.mp4": _flipped(data, 100_000)}  # (unread)
    unlike = {f"{n}.mp4": _flipped(data, at) for n, at in enumerate([10, 1 << 19, (1 << 20) - 9])}
    others = {"y.mp4": data[:-1], "a.mp4": b"", "b.mp4": b""}
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name, content in (alike | unlike | others).items():
        (folder / name).write_bytes(content)
    held, gates = _holding(monkeypatch)
    counted = dict.fromkeys([*alike, *unlike, *others]) | {"trip.mp4": [2, 2], "IMG_9.mp4": [2, 2]}
    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(gates[-1].set)
        later.callback(idle.set)
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: copies_._summing in waiting)
        assert _sums_kept(settings) == []  # (none made meanwhile)
        idle.set()
        wait_until(lambda: held)  # (the first whole one, of three)
        [folder_shown] = [
            group
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            if job["id"] == "downloads"
            for group in job["groups"]
            if group["kind"] == "hashing"
        ]
        name = held[0].rpartition("/")[2]
        assert ([t["what"] for t in folder_shown["tasks"]], folder_shown["waiting"]) == (
            [f"{name} · checksum"],
            2,
        )
        gates[-1].set()
        wait_until(lambda: _counted(client, "x") == counted)
        [copy] = client.get("/api/dupes", params={"path": "x/trip.mp4"}).json()["copies"]
        assert (copy["path"], copy["exact"], copy["overall"]) == ("x/IMG_9.mp4", True, 1)
        wait_until(lambda: _sums_kept(settings) == [1, 1, 1, 2, 2, 2])  # (none of y, a, b)
    assert sorted(held) == ["x/IMG_9.mp4", "x/trip.mp4", "x/x.mp4"]
    with TestClient(create_app(settings, registry)) as client:
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: copies_.gathered)  # (walked again: what's to be had is known)
        assert (client.portal.call(copies_._sum_todo), len(held)) == ([], 3)
        assert _counted(client, "x") == counted


def test_a_jobs_downloaded_file_is_an_exact_copy_of_one_of_the_same_bytes(
    settings, registry, file_server, monkeypatch
):
    """A job's downloaded file and a file of the download folder of the same bytes, by unlike
    names, are exact copies: of the job's file, as its job has it too."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(sys.modules[__name__], "_LISTED", {"a": [("trip.mp4", 1)]})
    data = random.Random(7).randbytes(1 << 16)
    for folder, name in (("x", "IMG_9.mp4"), ("b", "trip.mp4")):
        (settings.download_dir / folder).mkdir(parents=True)
        (settings.download_dir / folder / name).write_bytes(data)
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch, fetched=False)
        services = client.app.state.services
        client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
        client.portal.call(services.store.found_at, jobs["a"], {0: "b/trip.mp4"})
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 2]])
        asked = client.get("/api/dupes", params={"job": jobs["a"], "idx": 0}).json()
        assert [(c["path"], c["exact"]) for c in asked["copies"]] == [("x/IMG_9.mp4", True)]


def test_checksums_stopped_from_the_running_tasks_stay_stopped(settings, registry, monkeypatch):
    """Checksums stopped from the running tasks aren't made again (till dl-ui starts again, or
    their files change): one, and then the whole ones of those its partial one was the same as,
    if none other's is (those of others still are); or all of the download folder's, those
    waiting their turn too, no longer shown waiting (nor those of files gone meanwhile) though
    what windows show is being made."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    data, other = (random.Random(n).randbytes(1 << 16) for n in (8, 9))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name, content in (("p.mp4", data), ("q.mp4", data), ("u.mp4", other), ("v.mp4", other)):
        (folder / name).write_bytes(content)
    held, gates = _holding(monkeypatch)
    partly, partial, idle = [], sums.partial, threading.Event()
    idle.set()

    def counting(root, rel, size):  # (in a thread)
        partly.append(rel)
        return partial(root, rel, size)

    async def unviewed(self):  # (what windows show, made: while it's set)
        await asyncio.to_thread(idle.wait, 30)

    monkeypatch.setattr(sums, "partial", counting)
    monkeypatch.setattr(pictures.Pictures, "unviewed", unviewed)

    def stop(**what) -> None:
        assert client.post("/api/tasks/stop", json={"job": "downloads", **what}).status_code == 200

    def hashing() -> list[tuple[list[str], int]]:  # (the download folder's: under way, waiting)
        return [
            ([task["id"] for task in group["tasks"]], group["waiting"])
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            if job["id"] == "downloads"
            for group in job["groups"]
            if group["kind"] == "hashing"
        ]

    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(idle.set)
        later.callback(lambda: gates[-1].set())
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: held)
        [([task], _)] = hashing()
        stop(task=task)
        wait_until(lambda: len(held) == 2)  # (the other two's first: neither of its pair's)
        assert [waiting for _, waiting in hashing()] == [1]
        gates[-1].set()
        wait_until(lambda: copies_._summing is None)
        assert (len(held), _sums_kept(settings)) == (3, [1, 1, 2, 2])
        idle.clear()
        for name in ("r.mp4", "s.mp4", "t.mp4"):
            (folder / name).write_bytes(data + b"!")
        client.portal.call(copies_.walk_soon)
        wait_until(lambda: hashing() == [([], 3)])  # (their partial ones, after the windows')
        (folder / "r.mp4").unlink()
        client.portal.call(copies_.walk_soon)
        wait_until(lambda: hashing() == [([], 2)])  # (r's no longer: it's gone)
        stop(kind="hashing")
        assert hashing() == []
        idle.set()
        wait_until(lambda: copies_._summing is None)
        assert (len(partly), len(held), _sums_kept(settings)) == (4, 3, [1, 1, 2, 2])
        names = ["p.mp4", "q.mp4", "u.mp4", "v.mp4", "s.mp4", "t.mp4"]
        pair = names[2:4] if held[0].rpartition("/")[2] in names[:2] else names[:2]  # (not stopped)
        assert _counted(client, "x") == dict.fromkeys(names) | {name: [2, 2] for name in pair}
        (changed := settings.download_dir / held[0]).write_bytes(_flipped(data, 0))  # (stopped)
        os.utime(changed, (when := changed.stat().st_mtime + 5, when))
        client.portal.call(copies_.walk_soon)
        wait_until(lambda: _sums_kept(settings) == [1, 1, 1, 2, 2])  # (as it is now, too)


def test_a_file_changed_as_its_checksum_is_made_is_had_again(settings, registry, monkeypatch):
    """A file of the download folder that changes as its whole checksum is made (seen to, as the
    folder's walked meanwhile): what's made of it isn't kept, and its checksums are had again,
    as it is now."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    data = random.Random(6).randbytes(1 << 18)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for name in ("p.mp4", "q.mp4"):
        (folder / name).write_bytes(data)
    held, gates = _holding(monkeypatch)
    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(gates[-1].set)
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: held)
        changed = settings.download_dir / held[0]
        changed.write_bytes(_flipped(data, 0))  # (its partial checksum is another now)
        os.utime(changed, (when := changed.stat().st_mtime + 5, when))
        client.portal.call(copies_.walk_soon)
        wait_until(lambda: copies_._disk[held[0]][1] == browse.stamp(changed.stat()))
        gates[-1].set()
        wait_until(lambda: _sums_kept(settings) == [1, 1, 1])  # (as they were, and as they are)
        assert _counted(client, "x") == {"p.mp4": None, "q.mp4": None}
    assert len(held) == 1


def test_a_job_removed_as_its_files_are_gathered_is_no_longer_compared(
    client, file_server, monkeypatch
):
    """A job removed while its files are being gathered (what was said not to be a copy of one,
    carried over as it's downloaded) isn't compared once that's done: nothing of it put back."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["b"]) == [[2, 0], [2, 0], None])
    sunsets = {"file": {"job": jobs["a"], "idx": 0}, "copies": [{"job": jobs["b"], "idx": 0}]}
    assert client.post("/api/dupes/ignore", json=sunsets).json() == {"ignored": 1}
    rekey, gather, gathered = copies.Copies._rekey, copies.Copies._gather, threading.Event()

    async def removing(self, was, now):  # (as its ignore's carried over)
        self.removed(jobs["a"])
        await rekey(self, was, now)

    async def told(self, job_id):
        await gather(self, job_id)
        if job_id == jobs["a"]:
            gathered.set()

    monkeypatch.setattr(copies.Copies, "_rekey", removing)
    monkeypatch.setattr(copies.Copies, "_gather", told)
    services = client.app.state.services
    client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
    client.portal.call(services.store.found_at, jobs["a"], {0: "a/sunset.jpg"})
    assert gathered.wait(10)
    assert _dupes(client, jobs["b"]) == [None, None, None]


def test_a_job_whose_files_take_long_to_gather_is_gathered_less_often(
    client, file_server, monkeypatch
):
    """A job's files are gathered again soon after they're written, but for a tenth of the time at
    most: one that downloads thousands of them writes one all along."""
    jobs = _pictured(client, file_server, monkeypatch)
    wait_until(lambda: _dupes(client, jobs["b"]) == [[2, 0], [2, 0], None])
    services = client.app.state.services
    copies_, gathered = services.manager.copies, []
    wait_until(lambda: not copies_._due)
    gather = copies_._gather

    async def told(job_id):
        gathered.append(job_id)
        await gather(job_id)

    monkeypatch.setattr(copies_, "_gather", told)
    assert 0 < copies_._took[jobs["a"]] < 5
    copies_._took[jobs["a"]] = 60.0
    for job in (jobs["a"], jobs["b"]):
        client.portal.call(services.store.update_items, job, {0: {"size": 5}})
    wait_until(lambda: jobs["b"] in gathered)
    time.sleep(0.2)
    assert jobs["a"] not in gathered and jobs["a"] in copies_._due


def _counted(client, path: str) -> dict:
    """How many copies each file of a folder of the download folder has (by its name)."""
    entries = client.get("/api/files", params={"path": path}).json()["entries"]
    return {e["name"]: e.get("dupes") for e in entries if not e.get("folder")}


def test_the_download_folders_files_are_compared_too(settings, registry, monkeypatch):
    """The download folder's pictures and videos are compared too, from FIRST_WALK on: a picture
    by what it looks like, a video by its name; not a file of another kind, nor a hidden one.
    Counted on the folder's listing. One moved to the trash is no longer compared, and one put
    back is again."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    scene(1).save(folder / "sunset.jpg")
    scene(1).save(folder / "IMG_0001.png")  # (the same picture, another name)
    scene(2).save(folder / "lake.jpg")
    for name in ("clip.mp4", "Clip (1).mp4", "sunset.txt"):
        (folder / name).write_bytes(name.encode())  # (not the same bytes: by their names)
    (settings.download_dir / ".kept").mkdir()
    scene(1).save(settings.download_dir / ".kept" / "sunset.jpg")
    sunsets, clips = {"sunset.jpg": [2, 2], "IMG_0001.png": [2, 2]}, [2, 2]
    with TestClient(create_app(settings, registry)) as client:
        wait_until(
            lambda: (
                _counted(client, "x")
                == {
                    **sunsets,
                    "lake.jpg": None,
                    "clip.mp4": clips,
                    "Clip (1).mp4": clips,
                    "sunset.txt": None,
                }
            )
        )
        gone = client.delete("/api/files/x/IMG_0001.png").json()
        wait_until(lambda: _counted(client, "x")["sunset.jpg"] is None)
        client.post("/api/trash/restore", json={"ids": [gone["id"]]})
        wait_until(lambda: _counted(client, "x")["sunset.jpg"] == [2, 2])


def test_a_files_picture_and_clips_are_made_as_its_downloaded(settings, registry, monkeypatch):
    """As a job's files are downloaded, their pictures and videos' clips are made from them, with
    what they look like, before any window asks, and once for every window: a copy of one is
    found, and its job's window has them too, its picture still there once it's in the trash."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    files = {"trip.mp4": video(20), "beach.png": picture("red")}

    async def list_items(self, url, options, ctx, run, found=None):
        beach = "http://127.0.0.1:9/beach.png"  # (as an open directory's: its picture is itself)
        return [
            Item("trip.mp4", "trip.mp4"),
            Item("beach.png", "beach.png", url=beach, thumb=beach),
        ]

    def found(self, ctx, items):
        return {item.key: str(ctx.download_dir / "b" / item.key) for item in items}

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "paths", found)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: item.name.endswith(".mp4"))
    (settings.download_dir / "x").mkdir(parents=True)
    (settings.download_dir / "x" / "IMG_9.mp4").write_bytes(video(20, index_last=True))
    with TestClient(create_app(settings, registry)) as client:
        manager = client.app.state.services.manager
        wait_until(lambda: manager.copies.gathered and not manager.copies.comparing(), timeout=60)
        body = {"url": "https://a.b/c", "tool": "dummy", "paused": True}
        job = client.post("/api/jobs", json=body).json()[0]["id"]
        wait_listed(client, job)
        (settings.download_dir / "b").mkdir()
        for name, content in files.items():
            (settings.download_dir / "b" / name).write_bytes(content)
        client.portal.call(manager.store.mark_done, job, {*files})
        client.portal.call(manager.store.found_at, job, {n: f"b/{f}" for n, f in enumerate(files)})
        # (by its clips, or its picture)
        wait_until(lambda: _dupes(client, job) == [[2, 2], None], timeout=60)
        wait_until(lambda: not (manager.copies.comparing() or manager.copies._makes), timeout=60)

        async def never(*args) -> bool:
            raise AssertionError("made again")

        for module, made in ((thumbs, "from_file"), (thumbs, "_make"), (previews, "cut")):
            monkeypatch.setattr(module, made, never)
        monkeypatch.setattr(pictures, "cut", never)
        items = f"/api/jobs/{job}/items"
        for path in (
            f"{items}/0/thumb",
            f"{items}/1/thumb",
            *(f"{items}/0/preview/{n}" for n in (0, 1)),
        ):
            assert client.get(path).status_code == 200, path
        client.delete("/api/files/b/beach.png")
        beach = client.get(items).json()[1]
        assert (beach["done"], beach["pictured"]) == (False, True)
        assert client.get(f"{items}/1/thumb").status_code == 200


def test_what_was_there_has_its_pictures_made_after_whats_just_come(
    settings, registry, monkeypatch
):
    """The download folder's files that were there have their pictures made too, the photos
    first, from the newest, then the videos; a file downloaded meanwhile goes before them (one
    that comes just after the folder's walked past it, too: it's known from then on)."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    (folder := settings.download_dir).mkdir(parents=True)
    for age, name in enumerate(["v.mp4", "c.jpg", "b.jpg", "a.jpg"]):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (1e9 - age * 60, 1e9 - age * 60))
    made, first = [], asyncio.Event()

    async def making(real, *args) -> bool:
        made.append(real.name)
        await first.wait()
        return False

    def come(name: str) -> None:
        (folder / name).write_bytes(b"x")
        client.portal.call(client.app.state.services.manager.copies.came, [str(folder / name)])

    walked, totals = threading.Event(), browse.totals

    def walking(*args):
        found = totals(*args)
        walked.wait(30)
        return found

    monkeypatch.setattr(browse, "totals", walking)
    monkeypatch.setattr(thumbs, "from_file", making)
    with TestClient(create_app(settings, registry)) as client:
        copies_ = client.app.state.services.manager.copies
        wait_until(lambda: copies_._since is not None)
        come("early.jpg")
        wait_until(lambda: made)
        walked.set()
        wait_until(lambda: len(copies_._unmade) == 4)
        come("new.jpg")
        wait_until(lambda: "new.jpg" in copies_._unmade)
        client.portal.call(first.set)
        wait_until(lambda: len(made) == 6)
        assert made == ["early.jpg", "new.jpg", "c.jpg", "b.jpg", "a.jpg", "v.mp4"]
        assert "early.jpg" in copies_._disk


def test_pictures_and_clips_last_as_long_as_their_file(settings, registry, monkeypatch):
    """A month on, the pictures and clips of files that are still there stay (not made again),
    and those of files gone go, as does what was left half made."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    scene(1).save(folder / "photo.png")
    scene(2).save(folder / "gone.png")
    (folder / "clip.mp4").write_bytes(video(20))
    kept = settings.previews_dir / peeks.FILES
    with TestClient(create_app(settings, registry)) as client:
        copies_ = client.app.state.services.manager.copies
        # (each picture with its fingerprint; the video's length, and its clips with theirs)
        names = functools.partial(safefs.names, kept, settings.download_dir)
        wait_until(lambda: len(names()) == 3 * 2 + 1 + 2 * 2 and not copies_._makes, timeout=60)
        keys = {path: key for key, path in copies_._kept_as.items()}
    there = {path.name for path in kept.iterdir() if keys["x/gone.png"] not in path.name}
    (kept / f"{keys['x/photo.png']}-0123abcd.part").touch()
    for path in kept.iterdir():
        os.utime(path, (time.time() - 40 * 86400,) * 2)
    (folder / "gone.png").unlink()
    made = []

    async def making(real, *args) -> bool:
        made.append(real.name)
        return False

    monkeypatch.setattr(thumbs, "from_file", making)
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: {path.name for path in kept.iterdir()} == there)
        assert made == []


def test_what_an_open_copies_window_of_the_download_folders_lacks_is_made_first(
    settings, registry, monkeypatch
):
    """What an open copies window of the download folder's files lacks is made first, from the
    files (their small copies, as it shows them), the background's fingerprinting waiting its
    turn; and they're compared as they come."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(pictures.Pictures, "unviewed", _never)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    for name, seed in (("sunset.jpg", 1), ("Sunset (1).jpg", 1), ("sunset (2).jpg", 3)):
        scene(seed).save(folder / name)
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: list(_counted(client, "x").values()) == [[3, 3]] * 3)  # (by name)

        def asked() -> dict:
            return client.get("/api/dupes", params={"path": "x/sunset.jpg"}).json()

        first = asked()  # (once: asked again, what it lacked may have come)
        assert first["comparing"] and [c["visual"] for c in first["copies"]] == [None, None]
        wait_until(lambda: not asked()["comparing"])
        assert [(c["path"], c["visual"]) for c in asked()["copies"]] == [("x/Sunset (1).jpg", 1)]
        assert (asked()["file"]["width"], asked()["file"]["height"]) == (800, 600)  # (its own)
        roundabout = client.get("/api/dupes", params={"path": "x//./sunset.jpg"}).json()
        assert roundabout["file"] == asked()["file"]  # (as its path is said plainly)
        assert _counted(client, "x")["sunset (2).jpg"] is None  # (unlike)
        assert len(list((settings.previews_dir / peeks.FILES).glob("*.webp"))) == 3


def test_the_download_folders_pictures_are_fingerprinted_once_windows_are_shown(
    settings, registry, monkeypatch
):
    """The download folder's pictures are fingerprinted in the background once what a window
    shows is made, not meanwhile."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    walk, totals = threading.Event(), browse.totals

    def walked(*args):  # (once the window's under way)
        walk.wait(10)
        return totals(*args)

    monkeypatch.setattr(browse, "totals", walked)
    folder = settings.download_dir / "x"
    folder.mkdir(parents=True)
    scene(1).save(folder / "sunset.jpg")
    scene(2).save(folder / "Sunset (1).jpg")
    with TestClient(create_app(settings, registry)) as client:
        viewing = client.app.state.services.manager.pictures.viewing()
        client.portal.call(viewing.__enter__)
        walk.set()
        both = {"sunset.jpg": [2, 2], "Sunset (1).jpg": [2, 2]}  # (by their names)
        wait_until(lambda: _counted(client, "x") == both)
        time.sleep(0.3)  # (no fingerprint meanwhile)
        assert not list((settings.previews_dir / peeks.FILES).glob("*.phash"))
        client.portal.call(viewing.__exit__, None, None, None)
        wait_until(lambda: _counted(client, "x") == {"sunset.jpg": None, "Sunset (1).jpg": None})


def test_a_downloaded_file_is_one_file_compared_its_jobs_and_the_folders(
    settings, registry, file_server, monkeypatch
):
    """A job's downloaded file is one file compared, the download folder's too: the fingerprint
    the folder tells of it (made from the file) where its job's listing has a thumbnail's (its
    site's picture of it, unlike it). Its job removed, it's still compared, as the folder's."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(sys.modules[__name__], "_LISTED", {"a": [("beach.jpg", 5)]})
    (settings.download_dir / "x").mkdir(parents=True)
    scene(4).save(settings.download_dir / "x" / "IMG_7.png")
    (settings.download_dir / "x" / "notes.txt").write_text("x")
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)
        (settings.download_dir / "b").mkdir()
        scene(4).save(settings.download_dir / "b" / "beach.jpg")  # (not its site's picture)
        services = client.app.state.services
        client.portal.call(services.store.mark_done, jobs["a"], {"k0"})
        client.portal.call(services.store.found_at, jobs["a"], {0: "b/beach.jpg"})
        asked = f"/api/dupes?job={jobs['a']}&idx=0"
        wait_until(lambda: client.get(asked).status_code == 200)  # (by its path)
        client.delete("/api/files/x/notes.txt")  # (walked again, its job's thumbnail known)
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 2]])
        assert _counted(client, "b") == {"beach.jpg": [2, 2]}
        file = client.get(asked).json()["file"]
        assert (file["width"], file["height"]) == (800, 600)  # (the file's own)
        assert client.delete(f"/api/jobs/{jobs['a']}").status_code == 204
        assert _counted(client, "x") == {"IMG_7.png": [2, 2]}


def test_the_download_folder_is_walked_again_now_and_then(settings, registry, monkeypatch):
    """The download folder is walked again every WALK_EVERY: a file put there by something else
    is compared then."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(copies, "WALK_EVERY", 0.05)
    (settings.download_dir / "x").mkdir(parents=True)
    scene(4).save(settings.download_dir / "x" / "IMG_7.png")
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: list((settings.previews_dir / peeks.FILES).glob("*.phash")))
        scene(4).save(settings.download_dir / "x" / "IMG_8.png")
        wait_until(lambda: _counted(client, "x") == {"IMG_7.png": [2, 2], "IMG_8.png": [2, 2]})


def test_a_run_from_links_listed_a_while_ago_lists_them_again_first(client, monkeypatch):
    """A job whose tool downloads its files from the links its listing found (a yt-dlp
    playlist's videos listed with their formats), listed a while ago: its files are listed
    again before its tool runs (their links may have expired). Not if they were listed lately,
    nor where its tool reads its files' page again as it runs (gallery-dl)."""
    listed = []
    real = Dummy.list_items

    async def list_items(self, url, options, ctx, run, found=None):
        listed.append(url)
        return await real(self, url, options, ctx, run, found)

    db = client.app.state.services.store.db
    sql = "UPDATE jobs SET listing = json_set(listing, '$.listed_at', ?) WHERE id = ?"

    def run(n, old):
        options = {"files": "a,b"}
        body = {"url": f"https://a.b/{n}", "tool": "dummy", "paused": True, "options": options}
        job = client.post("/api/jobs", json=body).json()[0]
        wait_listed(client, job["id"], looked_up=False)
        if old:
            client.portal.call(db.execute, sql, (now(-listings.RELIST_AFTER - 1), job["id"]))
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"])["status"] == "completed"
        log = client.get(f"/api/jobs/{job['id']}/log").text
        assert log.rindex("=== listing files") < log.index("=== attempt 1")
        return listed.count(body["url"])

    monkeypatch.setattr(Dummy, "list_items", list_items)
    assert run(1, old=True) == 1  # (its tool reads them again)
    monkeypatch.setattr(Dummy, "downloads_listed", lambda self, item, link: bool(link))
    assert run(2, old=False) == 1
    assert run(3, old=True) == 2


def test_a_run_by_links_listed_through_another_profile_lists_them_again_first(
    client, settings, monkeypatch, tmp_path
):
    """The links a job's tool downloads its files from, as its listing found them (their pages'
    too), may be made for the profile it was listed through: one that goes through another by then
    (or its own, at another address) has its files listed again before its tool runs, and those
    that this one's list lacks aren't had through it; and it doesn't run if they can't be. Where
    each has links of its own for the same files, those chosen are, by their names."""
    fails, apart = [], []
    real = Dummy.list_items

    async def list_items(self, url, options, ctx, run, found=None):
        if fails:
            raise UserError("no answer")
        items = await real(self, url, options, ctx, run, found)
        for item in items if apart else ():
            item.key += ctx.proxy.url[-1]
        return items

    monkeypatch.setattr(Dummy, "list_items", list_items)
    monkeypatch.setattr(Dummy, "listed_link", lambda self, item, link="": True)

    def profile(name, port, how="POST", at=""):
        body = {"name": name, "url": f"http://127.0.0.1:{port}"}
        return client.request(how, f"/api/proxies{at}", json=body).json()["id"]

    def listed(n, files="a,b"):
        body = {"url": f"https://a.b/{n}", "tool": "dummy", "options": {"files": files}}
        job = client.post("/api/jobs", json={**body, "proxy": one, "paused": True}).json()[0]
        wait_listed(client, job["id"], looked_up=False)
        return job["id"]

    def ways(job):
        return [f"{step} {way[-4:]}" for step, way, _ in routes(settings.jobs_dir / job)]

    one, two = profile("One", 9001), profile("Two", 9002)
    job = listed(1)
    client.post(f"/api/jobs/{job}/cancel")
    client.post(f"/api/jobs/{job}/retry", json={"proxy": two})
    assert wait_job(client, job)["status"] == "completed"
    assert ways(job) == ["list 9001", "list 9002", "run 9002"]
    job = listed(2)
    client.post(f"/api/jobs/{job}/resume")
    assert wait_job(client, job)["status"] == "completed"
    assert ways(job) == ["list 9001", "run 9001"]  # (its own profile's: as they are)
    job = listed(3)
    profile("One", 9003, "PUT", f"/{one}")
    client.post(f"/api/jobs/{job}/resume")
    assert wait_job(client, job)["status"] == "completed"
    assert ways(job) == ["list 9001", "list 9003", "run 9003"]

    (names := tmp_path / "names").write_text("a,b")
    job = listed(4, f"@{names}")
    names.write_text("b,c")
    client.post(f"/api/jobs/{job}/cancel")
    client.post(f"/api/jobs/{job}/retry", json={"proxy": two})
    assert wait_job(client, job)["status"] == "failed"  # (for a, which it doesn't get)
    a, *others = client.get(f"/api/jobs/{job}/items").json()
    assert "Not in its list" in a["gone"] and all(item["done"] for item in others)
    client.post(f"/api/jobs/{job}/retry", json={"proxy": one})  # (whose link it is)
    assert wait_job(client, job)["status"] == "completed"
    assert ways(job) == ["list 9003", "list 9002", "run 9002", "run 9003"]
    assert (settings.jobs_dir / job / "done.txt").read_text() == "b\nc\na\n"

    apart.append(True)
    job = listed(6, "a,b,c")
    assert client.put(f"/api/jobs/{job}/items", json={"selected": [0, 2]}).status_code == 200
    client.post(f"/api/jobs/{job}/cancel")
    client.post(f"/api/jobs/{job}/retry", json={"proxy": two})
    assert wait_job(client, job)["status"] == "completed"
    assert (settings.jobs_dir / job / "done.txt").read_text() == "a2\nc2\n"
    apart.clear()

    job = listed(5)
    fails.append(True)
    client.post(f"/api/jobs/{job}/cancel")
    client.post(f"/api/jobs/{job}/retry", json={"proxy": two})
    wait_until(lambda: client.get(f"/api/jobs/{job}").json()["retry_at"])
    assert "through its profile" in client.get(f"/api/jobs/{job}").json()["error"]
    assert ways(job) == ["list 9003"]


def test_nothing_is_asked_for_by_links_listed_through_another_profile(
    client, settings, file_server, monkeypatch
):
    """Nor are a job's pictures, clips and sizes, where they're asked for by its listing's links
    (gallery-dl's, whose runs read its pages again): not till its files are listed again through
    its profile as it is, as their window opens."""
    cuts = []

    async def source(self, item, options, ctx, run):
        return previews.Media(item.thumb, duration=30.0)

    async def cut(url, start, path, root):
        cuts.append(url)
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "listed_source", lambda self, item, link: bool(link))
    monkeypatch.setattr(Dummy, "reads_again", True)
    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    profile = {"name": "One", "url": "http://127.0.0.1:9001"}
    one = client.post("/api/proxies", json=profile).json()["id"]
    client.post("/api/queue/pause")
    options = {"files": "a", "thumb": file_server.url("/pics/red/{name}.png")}
    options |= {"look_up": True, "busy": "!a"}  # (its size: not to be had yet)

    def steps(job, by):
        return [step for step, way, _ in routes(settings.jobs_dir / job) if way == by]

    def moved(url):
        body = {"url": url, "tool": "dummy", "options": options, "proxy": one}
        job = client.post("/api/jobs", json=body).json()[0]["id"]
        wait_until(lambda: "look up" in steps(job, profile["url"]))
        client.post(f"/api/jobs/{job}/cancel")
        client.post(f"/api/jobs/{job}/retry", json={"proxy": "direct"})
        return job

    job, other = moved("https://a.b/c"), moved("https://a.b/d")
    asked, item = file_server.requests, f"/api/jobs/{job}/items/0"
    assert client.get(f"{item}/thumb").status_code == 404
    assert client.get(f"{item}/preview/0").status_code == 503
    assert not asked and not cuts
    client.post(f"/api/jobs/{job}/list")
    wait_until(lambda: not client.get(f"/api/jobs/{job}").json()["listing"].get("refreshing"))
    assert client.get(f"{item}/thumb").status_code == 200
    assert client.get(f"{item}/preview/0").status_code == 200
    assert steps(job, "direct")[0] == "list"
    client.post("/api/queue/resume")
    assert wait_job(client, other)["status"] == "completed"
    assert steps(other, "direct") == ["run"]


def test_a_clip_whose_cut_was_stopped_is_for_later(client, monkeypatch):
    """A cut stopped as the file picker waits for it (from the running tasks, or its job's
    route changed) is for later (503), not none: cut when it's asked for again."""
    cuts = []

    async def source(self, item, options, ctx, run):
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4", duration=30.0)

    async def cut(url, start, path, root):
        cuts.append(start)
        if len(cuts) == 1:
            await asyncio.sleep(30)  # (till it's stopped)
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    clip = f"/api/jobs/{job['id']}/items/0/preview/0"
    thread, done = _meanwhile(lambda: client.get(clip))
    wait_until(lambda: cuts)
    client.post("/api/tasks/stop", json={"job": job["id"], "kind": "clips"})
    thread.join(15)
    assert done and done[0].status_code == 503  # (not 404: none)
    assert client.get(clip).status_code == 200 and len(cuts) == 2


def test_clips_an_older_dl_ui_gave_up_on_are_asked_again(client, settings, monkeypatch):
    """A video an older dl-ui gave its clips up on (``.none``), maybe for a failure for now, is
    listed with them, and asked again; one given up on now (``.noclips``) is listed without."""
    asked = []

    async def source(self, item, options, ctx, run):
        asked.append(item.key)
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4", duration=30.0)

    async def cut(url, start, path, root):
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a,b", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    items = f"/api/jobs/{job['id']}/items"
    kept = settings.previews_dir / job["id"] / "previews"
    kept.mkdir(parents=True, exist_ok=True)
    for i, marker in zip(client.get(items).json(), (".none", ".noclips"), strict=True):
        (kept / f"{i['preview']}{marker}").touch()
    assert [bool(i["preview"]) for i in client.get(items).json()] == [True, False]
    assert client.get(f"{items}/0/preview/0").status_code == 200 and asked == ["a"]
    assert client.get(f"{items}/1/preview/0").status_code == 404 and asked == ["a"]


@contextlib.asynccontextmanager
async def _serving(self, media, ctx):
    """The relay's URL of a video: here, the video's own."""
    yield media.url


def test_a_retry_with_another_tool_in_use_changes_nothing(client):
    """Turned down (another download has its link with that tool) before anything changes: its
    files, listed, stay, and its tool."""
    body = {"url": "https://a.b/r", "tool": "dummy", "paused": True, "options": {"files": "a,b,c"}}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert len(client.get(f"/api/jobs/{job['id']}/items").json()) == 3
    other = {"url": "https://a.b/r", "tool": "curl", "paused": True}
    assert client.post("/api/jobs", json=other).status_code == 201
    res = client.post(f"/api/jobs/{job['id']}/retry", json={"tool": "curl"})
    assert res.status_code == 409
    assert len(client.get(f"/api/jobs/{job['id']}/items").json()) == 3
    assert client.get(f"/api/jobs/{job['id']}").json()["tool"] == "dummy"
    res = client.post(f"/api/jobs/{job['id']}/retry", json={"options": {"delay": "x"}})
    assert res.status_code == 422 and len(client.get(f"/api/jobs/{job['id']}/items").json()) == 3


@pytest.fixture
def ending(client, monkeypatch):
    """A job's run held as it ends, till it's let go: its end being saved."""
    entered, release = threading.Event(), threading.Event()
    save = runs.Run._save_firmly

    async def held(self):
        if not entered.is_set():
            entered.set()
            await asyncio.to_thread(release.wait, 10)
        return await save(self)

    monkeypatch.setattr(runs.Run, "_save_firmly", held)
    return entered, release


def _meanwhile(call):
    """``call`` in a thread of its own: its answer, once it's done."""
    done: list = []
    thread = threading.Thread(target=lambda: done.append(call()), daemon=True)
    thread.start()
    return thread, done


def test_what_comes_as_a_run_ends_goes_by_how_it_ended(client, ending):
    """A cancel waits for it to be saved: a retry to come, cancelled (it wasn't turned down, as
    if it weren't running anymore). A removal waits too: its card never comes back."""
    entered, release = ending
    job = add(client, fail="HTTP Error 500: Internal Server Error")  # (tried again later)
    assert entered.wait(15)
    thread, done = _meanwhile(lambda: client.post(f"/api/jobs/{job['id']}/cancel"))
    thread.join(0.5)
    assert not done  # (waiting)
    release.set()
    thread.join(15)
    assert done[0].status_code == 200 and done[0].json()["status"] == "cancelled"
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "cancelled"


def test_a_job_removed_as_its_run_ends_stays_gone(client, ending, monkeypatch):
    entered, release = ending
    bus, events = client.app.state.services.bus, []
    publish = bus.publish
    monkeypatch.setattr(bus, "publish", lambda e, d: events.append((e, d)) or publish(e, d))
    job = add(client, fail="HTTP Error 500: Internal Server Error")
    assert entered.wait(15)
    thread, done = _meanwhile(lambda: client.delete(f"/api/jobs/{job['id']}"))
    thread.join(0.5)
    assert not done
    release.set()
    thread.join(15)
    assert done[0].status_code == 204
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404
    about = [e for e, d in events if isinstance(d, dict) and d.get("id") == job["id"]]
    assert about[-1] == "job_removed"


def test_cancel_queued_and_running(client):
    client.post("/api/queue/pause")
    job = add(client)
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["status"] == "cancelled"
    client.post("/api/queue/resume")

    job = add(client, "https://a.b/d", steps="1000", delay="0.05")
    wait_job(client, job["id"], until=("running",))
    client.post(f"/api/jobs/{job['id']}/cancel")
    done = wait_job(client, job["id"], timeout=15)
    assert (done["status"], done["error"]) == ("cancelled", None)
    assert client.post("/api/jobs/clear").json()["removed"]


def test_pause_holds_queue(client):
    assert client.post("/api/queue/pause").json()["paused"] is True
    job = add(client)
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "queued"
    client.post("/api/queue/resume")
    assert wait_job(client, job["id"])["status"] == "completed"


def test_the_queue_held_holds_running_downloads(client):
    job = add(client, steps="1000", delay="0.05")
    wait_job(client, job["id"], until=("running",))
    client.post("/api/queue/pause")
    held = wait_job(client, job["id"], until=("queued",), timeout=15)
    assert (held["error"], held["attempts"]) == (None, 0)  # back in line, not a failed try
    time.sleep(0.3)
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "queued"  # (till it resumes)
    client.post("/api/queue/resume")
    wait_job(client, job["id"], until=("running",))
    client.post(f"/api/jobs/{job['id']}/cancel")


def names(client) -> list[str]:
    """The queue's jobs, top first, by the last part of their link."""
    return [job["url"].rsplit("/", 1)[1] for job in client.get("/api/jobs").json()]


def test_queue_order(client):
    """New jobs go on top, paused or not, and in the order given; then they stay where they
    are, whatever happens to them, until Sort: downloading, waiting, paused, failed,
    cancelled, then completed jobs, each kind in the order it was in."""
    wait_job(client, add(client, "https://a.b/done")["id"])
    wait_job(client, add(client, "https://a.b/failed", fail="HTTP Error 404: Not Found")["id"])
    client.put("/api/settings", json={"max_active": 1})
    running = add(client, "https://a.b/running", steps="600", delay="0.05")
    wait_job(client, running["id"], until=("running",))
    add(client, "https://a.b/waiting", steps="600", delay="0.05")
    cancelled = add(client, "https://a.b/cancelled")
    client.post(f"/api/jobs/{cancelled['id']}/cancel")
    body = {"urls": ["https://a.b/p1", "https://a.b/p2"], "tool": "dummy", "paused": True}
    assert client.post("/api/jobs", json=body).status_code == 201
    shown = ["p1", "p2", "cancelled", "waiting", "running", "failed", "done"]
    assert names(client) == shown

    positions = client.post("/api/jobs/sort").json()["positions"]
    in_order = ["running", "waiting", "p1", "p2", "failed", "cancelled", "done"]
    assert names(client) == in_order
    assert sorted(positions.values()) == list(range(1, 8))
    add(client, "https://a.b/new", steps="600", delay="0.05")
    assert names(client) == ["new", *in_order]
    client.post(f"/api/jobs/{running['id']}/cancel")
    wait_job(client, running["id"])
    assert names(client) == ["new", *in_order]  # finished, it stays where it was
    # By when they were added: the newest first, or the oldest (links added at once, p1 and p2,
    # as they were: in the order given, either way); a retry doesn't change that
    added = ["new", "p1", "p2", "cancelled", "waiting", "running", "failed", "done"]
    assert client.post("/api/jobs/sort", json={"by": "added"}).status_code == 200
    assert names(client) == added
    at = {j["url"].rsplit("/", 1)[1]: j["added_at"] for j in client.get("/api/jobs").json()}
    assert at["p1"] == at["p2"] < at["new"]
    failed = next(j for j in client.get("/api/jobs").json() if j["url"].endswith("/failed"))
    client.post(f"/api/jobs/{failed['id']}/retry")  # (in line anew: created_at, not added_at)
    retried = client.get(f"/api/jobs/{failed['id']}").json()
    assert retried["created_at"] > retried["added_at"] == failed["added_at"]
    client.post("/api/jobs/sort", json={"by": "added", "order": "asc"})
    assert names(client) == ["done", "failed", "running", "waiting", "cancelled", "p1", "p2", "new"]
    # By when they finished (those that haven't: as if now), and by status the other way round
    # (finished_at is to the second: those that finished in one, as they were)
    # ("finished": "saved", as it was called before 3.4)
    finished = {"running", "cancelled", "done"}  # (running: cancelled)
    sorted_by = client.post("/api/jobs/sort", json={"by": "finished"}).json()["sort"]
    assert sorted_by == {"by": "saved", "order": "desc"}
    unfinished = ["failed", "waiting", "p1", "p2", "new"]  # (as they were: stable)
    assert names(client)[:5] == unfinished and set(names(client)[5:]) == finished
    client.post("/api/jobs/sort", json={"by": "saved", "order": "asc"})
    assert set(names(client)[:3]) == finished and names(client)[3:] == unfinished
    client.post("/api/jobs/sort", json={"order": "asc"})  # completed first, downloading last
    assert names(client)[0] == "done" and set(names(client)[1:3]) == {"cancelled", "running"}
    assert names(client)[3:] == ["p1", "p2", "failed", "new", "waiting"]
    for job in client.get("/api/jobs").json():
        client.post(f"/api/jobs/{job['id']}/cancel")


class Named(Dummy):
    """Titled as its link's last part says (none for "-"), as a file's link is."""

    id = name = "named"

    def initial_title(self, url, options):  # type: ignore[no-untyped-def]
        last = unquote(url.rsplit("/", 1)[1])
        return None if last == "-" else last


class Another(Named):
    id, name = "another", "another"


def test_sort_by_name_size_or_tool(settings):
    """By name (A to Z first: numbers by value, accents and case aside, those with none last), by
    size as each card says (the largest first: none last), by tool (A to Z first; within each,
    the sort chosen before, by name if none was, or as given). The sort is the queue's, kept
    across restarts; those that tie as they were."""
    registry = default_registry()
    for tool in (Dummy(), Named(), Another()):
        registry.add(tool)
    with TestClient(create_app(settings, registry)) as c:

        def put(title: str, tool: str, files: str = "") -> str:
            body = {"url": f"https://a.b/{quote(title)}", "tool": tool, "paused": True}
            res = c.post("/api/jobs", json=body | {"options": {"files": files}})
            assert res.status_code == 201, res.text
            return res.json()[0]["id"]

        ids = {
            "j1": put("Part 10", "named", "a,b,c"),  # 600 B
            "j2": put("part 2", "another", "a"),  # 100 B
            "j3": put("Éclair", "named", "a,b"),  # 300 B
            "j4": put("-", "another"),  # no title, no files: no size
            "j5": put("five", "dummy", "a,b,c,d"),  # (dummy: no title) 1 kB
            "j6": put("banana", "another", "a,b"),  # 300 B
        }
        for key, job_id in ids.items():
            if key != "j4":
                wait_listed(c, job_id, looked_up=False)
        names = {job_id: key for key, job_id in ids.items()}

        def shown() -> list[str]:
            return [names[job["id"]] for job in c.get("/api/jobs").json()]

        def sort(**body) -> dict:
            res = c.post("/api/jobs/sort", json=body)
            assert res.status_code == 200, res.text
            assert c.get("/api/state").json()["queue"]["sort"] == res.json()["sort"]
            return res.json()["sort"]

        assert c.get("/api/state").json()["queue"]["sort"] is None  # (none chosen yet)
        assert shown() == ["j6", "j5", "j4", "j3", "j2", "j1"]  # (new ones on top)
        # By tool, none chosen before: each by name
        within_names = {"by": "name", "order": "asc"}
        assert sort(by="tool") == {"by": "tool", "order": "asc", "then": within_names}
        assert shown() == ["j6", "j2", "j4", "j5", "j3", "j1"]
        assert sort(by="name") == within_names
        assert shown() == ["j6", "j3", "j2", "j1", "j4", "j5"]
        assert sort(by="name", order="desc") == {"by": "name", "order": "desc"}
        assert shown() == ["j1", "j2", "j3", "j6", "j4", "j5"]
        by_size = {"by": "size", "order": "desc"}
        assert sort(by="size") == by_size
        assert shown() == ["j5", "j1", "j3", "j6", "j2", "j4"]
        # By tool after by size: each tool's the largest first; again, the other way round
        assert sort(by="tool") == {"by": "tool", "order": "asc", "then": by_size}
        assert shown() == ["j6", "j2", "j4", "j5", "j1", "j3"]
        assert sort(by="tool", order="desc") == {"by": "tool", "order": "desc", "then": by_size}
        assert shown() == ["j1", "j3", "j5", "j6", "j2", "j4"]
        assert sort(by="tool", then={"by": "name"})["then"] == within_names
        assert shown() == ["j6", "j2", "j4", "j5", "j3", "j1"]
        assert sort(by="added") == {"by": "added", "order": "desc"}
        assert shown() == ["j6", "j5", "j4", "j3", "j2", "j1"]
        assert sort(by="tool")["then"] == {"by": "added", "order": "desc"}
        assert shown() == ["j6", "j4", "j2", "j5", "j3", "j1"]
        for wrong in (
            {"by": "name", "then": {"by": "size"}},  # (only by tool)
            {"by": "tool", "then": {"by": "tool"}},
            {"by": "colour"},
            {"by": "name", "order": "up"},
        ):
            assert c.post("/api/jobs/sort", json=wrong).status_code == 422, wrong
        assert shown() == ["j6", "j4", "j2", "j5", "j3", "j1"]  # (as it was)
    with TestClient(create_app(settings, registry)) as c:
        kept = {"by": "tool", "order": "asc", "then": {"by": "added", "order": "desc"}}
        assert c.get("/api/state").json()["queue"]["sort"] == kept
        assert shown() == ["j6", "j4", "j2", "j5", "j3", "j1"]


def test_each_profile_has_a_sort_and_a_clear_of_its_own(settings):
    """A profile's jobs are sorted among themselves, the others' where they were, and its sort is
    its own (by tool, within each as its own was before), kept across restarts, till all are
    sorted; of the jobs given alone, those done are cleared."""
    registry = default_registry()
    registry.add(Named())
    with TestClient(create_app(settings, registry)) as c:
        res = c.post("/api/proxies", json={"name": "Home", "url": "socks5h://127.0.0.1:9"})
        home = res.json()["id"]

        def put(title: str, proxy: str) -> str:
            body = {"url": f"https://a.b/{title}", "tool": "named", "paused": True}
            return c.post("/api/jobs", json=body | {"proxy": proxy}).json()[0]["id"]

        ids = {t: put(t, home if t[0] == "h" else "direct") for t in ("h1", "d1", "h2", "d2", "h3")}

        def shown() -> list[str]:
            return [job["title"] for job in c.get("/api/jobs").json()]

        def sort(**body) -> dict:
            res = c.post("/api/jobs/sort", json=body)
            assert res.status_code == 200, res.text
            return res.json()["sort"]

        def kept() -> tuple:
            queue = c.get("/api/state").json()["queue"]
            return queue["sort"], queue["sorts"]

        by_name, by_added = {"by": "name", "order": "asc"}, {"by": "added", "order": "desc"}
        assert shown() == ["h3", "d2", "h2", "d1", "h1"] and kept() == (None, {})
        assert sort(by="name", proxy=home) == by_name
        assert shown() == ["h1", "d2", "h2", "d1", "h3"] and kept() == (None, {home: by_name})
        assert sort(by="tool", proxy=home)["then"] == by_name  # (its own, before)
        assert sort(by="added", proxy="direct") == by_added
        assert sort(by="tool", proxy="direct")["then"] == by_added
        assert sort(by="name", proxy="direct", order="desc")["order"] == "desc"
        assert shown() == ["h1", "d2", "h2", "d1", "h3"]
        own = kept()[1]
        assert set(own) == {home, "direct"}
        sort(by="name", proxy="gone")  # (a profile without jobs: nothing to sort, nor to keep)
        assert kept() == (None, own)
        # Sorted all together: each as all are
        assert sort(by="added") == by_added
        assert shown() == ["h3", "d2", "h2", "d1", "h1"] and kept() == (by_added, {})
        sort(by="name", proxy=home)
        # Cleared: those done of the jobs given, no others'
        for title in ("h1", "d1", "d2"):
            c.post(f"/api/jobs/{ids[title]}/cancel")
        given = [ids[title] for title in ("h1", "h2", "h3")]
        assert c.post("/api/jobs/clear", json={"ids": given}).json() == {"removed": [ids["h1"]]}
        assert shown() == ["d2", "h2", "d1", "h3"]
    with TestClient(create_app(settings, registry)) as c:
        assert kept() == (by_added, {home: by_name})
        assert shown() == ["d2", "h2", "d1", "h3"]
        assert c.post("/api/jobs/sort", json={"by": "profile"}).status_code == 422


def test_queue_order_survives_restarts_and_upgrades(settings, registry):
    with TestClient(create_app(settings, registry)) as c:
        for name in ("a", "b"):
            wait_job(c, add(c, f"https://a.b/{name}")["id"])
        c.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy", "paused": True})
        c.post("/api/jobs", json={"url": "https://a.b/d", "tool": "dummy"})
        assert names(c) == ["d", "c", "b", "a"]
        wait_job(c, c.get("/api/jobs").json()[0]["id"])
    with TestClient(create_app(settings, registry)) as c:
        assert names(c) == ["d", "c", "b", "a"]
    db = sqlite3.connect(settings.db_path)  # as before positions: jobs are shown as they were
    rewind(db, 8)
    db.execute(
        "UPDATE jobs SET finished_at = '2026-11-30T00:00:0' || (instr('abd', substr(url, -1)))"
        " WHERE status = 'completed'"
    )
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert names(c) == ["c", "d", "b", "a"]  # paused, then finished (newest first)


def test_downloads_options_from_before_as_they_are_now(settings, registry):
    """Saved by an older dl-ui, a download's options (and its next tool's) are as its tool has
    them now, once dl-ui starts: those it no longer has as those that took their place, new
    ones as by default; a value it doesn't take now, as it was."""
    with TestClient(create_app(settings, registry)) as c:
        job = wait_job(c, add(c)["id"])
    older = {"quality": "720", "embed": False, "playlist": True, "archive": True}
    older |= {"sponsorblock": True, "rate_limit": "99999999999999G"}  # (as 3.3 took it)
    fallback = {"tool": "gallerydl", "options": {"range": "1-5", "images_only": True}}
    db = sqlite3.connect(settings.db_path)
    db.execute(
        "UPDATE jobs SET tool = 'ytdlp', options = ?, fallback = ? WHERE id = ?",
        (json.dumps(older), json.dumps(fallback), job["id"]),
    )
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        options = c.get(f"/api/jobs/{job['id']}").json()["options"]
    db = sqlite3.connect(settings.db_path)
    saved, next_tool = db.execute(
        "SELECT options, fallback FROM jobs WHERE id = ?", (job["id"],)
    ).fetchone()
    db.close()
    assert json.loads(saved) == options
    assert {k: options[k] for k in ("quality", "embed_metadata", "embed_thumbnail")} == {
        "quality": "720",
        "embed_metadata": False,
        "embed_thumbnail": False,
    }
    assert (options["cut_sponsor"], options["cut_selfpromo"], options["subtitles"]) == (
        True,
        False,
        False,
    )
    assert options["rate_limit"] == "99999999999999G"  # (its runs: no limit, as before)
    assert not {"embed", "playlist", "archive", "sponsorblock"} & set(options)
    gallery = registry.get("gallerydl").validate({})
    assert json.loads(next_tool) == {"tool": "gallerydl", "options": gallery}


def test_free_space(client, settings):
    queue = client.get("/api/state").json()["queue"]
    usage = shutil.disk_usage(settings.download_dir)
    assert 0 < queue["free"] <= queue["total"] == usage.total


def test_flat_options_for_explicit_tool(client):
    res = client.post(
        "/api/jobs", json={"url": "https://a.b", "tool": "dummy", "options": {"steps": 2}}
    )
    assert res.json()[0]["options"]["steps"] == "2"


def test_a_links_own_tool_and_options(client):
    """Each link with its own tool and options (the add form's, from its sheet): over the
    request's, option by option; the rest as the request has them, in one request, in order."""
    client.post("/api/queue/pause")
    a, b, c = "https://a.b/1", "https://a.b/2", "https://a.b/3"
    body = {"urls": [a, b, c], "tool": "dummy", "options": {"dummy": {"steps": "2"}}}
    own = {
        a: {"options": {"dummy": {"delay": "0.5"}}},  # its tool as the request's
        f"  {c}  ": {"tool": "curl", "options": {"curl": {"filename": "c.bin"}}},  # (cleaned)
    }
    jobs = client.post("/api/jobs", json={**body, "own": own}).json()
    assert [j["url"] for j in jobs] == [a, b, c]
    assert [(j["tool"], j["requested_tool"]) for j in jobs] == [
        ("dummy", "dummy"),
        ("dummy", "dummy"),
        ("curl", "curl"),
    ]
    assert [(j["options"]["steps"], j["options"]["delay"]) for j in jobs[:2]] == [
        ("2", "0.5"),
        ("2", "0.01"),
    ]
    assert jobs[2]["options"]["filename"] == "c.bin"
    # Flat, for its own tool; Auto's pick for one, the request's tool given; one not added: none.
    d, e = "https://a.b/4", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    own = {
        d: {"tool": "dummy", "options": {"steps": "7"}},
        e: {"tool": "auto"},
        "https://a.b/none": {"tool": "curl"},
    }
    jobs = client.post("/api/jobs", json={"urls": [d, e], "tool": "curl", "own": own}).json()
    assert [(j["tool"], j["requested_tool"]) for j in jobs] == [
        ("dummy", "dummy"),
        ("ytdlp", "auto"),
    ]
    assert jobs[0]["options"]["steps"] == "7"

    def refused(own: dict) -> str:
        res = client.post("/api/jobs", json={"urls": ["https://a.b/5"], "own": own})
        assert res.status_code == 422
        return res.text

    assert "Unknown tool 'nope'" in refused({"https://a.b/5": {"tool": "nope"}})
    assert "Not an http(s) or ftp(s) URL" in refused({"not a link": {"tool": "curl"}})
    assert "options.dummy must be an object" in refused(
        {"https://a.b/5": {"tool": "dummy", "options": {"dummy": 1}}}
    )
    # A file name: each link its own, but not one for several.
    named = {"tool": "curl", "options": {"filename": "x.bin"}}
    res = client.post(
        "/api/jobs",
        json={
            "urls": ["https://a.b/6", "https://a.b/7"],
            "own": dict.fromkeys(("https://a.b/6", "https://a.b/7"), named),
        },
    )
    assert res.status_code == 422 and "single link" in res.text
    own = {"https://a.b/6": named, "https://a.b/7": {**named, "options": {"filename": "y.bin"}}}
    res = client.post("/api/jobs", json={"urls": list(own), "own": own})
    assert [j["options"]["filename"] for j in res.json()] == ["x.bin", "y.bin"]


def test_round_robin(client):
    def spread(proxy, *urls):
        res = client.post("/api/jobs", json={"urls": urls, "tool": "dummy", "proxy": proxy})
        return [job["proxy"] for job in res.json()] if res.status_code == 201 else res.status_code

    assert spread("round-robin-proxied", "https://a.b/1") == 422  # no profiles yet
    for name in ("B", "A"):
        client.post("/api/proxies", json={"name": name, "url": f"socks5h://{name}:1080"})
    # In the order they're listed (Direct first, then by name), carrying on each time.
    assert spread("round-robin", "https://a.b/2", "https://a.b/3", "https://a.b/4") == [
        "direct",
        "a",
        "b",
    ]
    assert spread("round-robin", "https://a.b/5") == ["direct"]
    assert spread("round-robin-proxied", "https://a.b/6", "https://a.b/7") == ["a", "b"]


def test_a_browser_chosen_as_before_is_let_be(client):
    """An app or a script that still names one (till 3.9, a download could look like another)."""
    body = {"url": "https://a.b/c", "tool": "dummy", "agent": "edge-linux"}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201 and "agent" not in res.json()[0], res.text


def running(client: TestClient) -> list[dict]:
    return [job for job in client.get("/api/jobs").json() if job["status"] == "running"]


def test_downloads_at_once(client):
    """As many as set overall, and on each profile at most as many as set for it."""
    client.post("/api/proxies", json={"name": "A", "url": "http://p.lan:3128"})
    assert client.put("/api/settings", json={"max_active": 0}).status_code == 422
    assert client.put("/api/settings", json={"profile_max_active": {"b": 1}}).status_code == 422
    res = client.put("/api/settings", json={"max_active": 3, "profile_max_active": {"a": 1}})
    assert (res.json()["max_active"], res.json()["profile_max_active"]) == (3, {"a": 1})
    assert [p["max_active"] for p in client.get("/api/proxies").json()["profiles"]] == [None, 1]

    slow = {"steps": "15", "delay": "0.1"}
    for n, proxy in enumerate(("a", "a", "direct", "direct")):
        body = {"url": f"https://a.b/{n}", "tool": "dummy", "proxy": proxy, "options": slow}
        assert client.post("/api/jobs", json=body).status_code == 201
    peak, via_a = 0, 0
    while jobs := [job for job in client.get("/api/jobs").json() if job["status"] != "completed"]:
        now = [job["proxy"] for job in jobs if job["status"] == "running"]
        peak, via_a = max(peak, len(now)), max(via_a, now.count("a"))
        time.sleep(0.03)
    assert (peak, via_a) == (3, 1)

    # Changes apply at once: a free slot starts the next job.
    client.put("/api/settings", json={"max_active": 1})
    for n in (5, 6):
        add(client, f"https://a.b/{n}", steps="100", delay="0.05")
    wait_until(lambda: len(running(client)) == 1)
    time.sleep(0.3)
    assert len(running(client)) == 1
    client.put("/api/settings", json={"max_active": 2})
    wait_until(lambda: len(running(client)) == 2)
    assert client.app.state.services.manager.queue_state()["max_active"] == 2
    client.put("/api/settings", json={"profile_max_active": {"a": None}})  # as many as overall
    assert client.app.state.services.manager.dispatcher.profile_max_active == {}


def test_each_profile_has_its_own_lookups(client, monkeypatch):
    """Through each profile, lookups of sizes at once (4) and the videos a yt-dlp lookup
    extracts in a run (10), as Settings has them: a yt-dlp lookup's parts are as many videos, as
    many at once as its profile has (changed, at once); deleting the profile forgets them."""
    manager = client.app.state.services.manager
    client.post("/api/proxies", json={"name": "A", "url": "http://p.lan:3128"})

    def limits() -> list[tuple[int, int]]:
        profiles = client.get("/api/proxies").json()["profiles"]
        return [(p["lookups"], p["lookup_videos"]) for p in profiles]

    assert limits() == [(4, 10), (4, 10)]
    for bad in ({"a": 0}, {"a": 33}, {"b": 2}):
        assert client.put("/api/settings", json={"profile_lookups": bad}).status_code == 422
    assert (
        client.put("/api/settings", json={"profile_lookup_videos": {"a": 101}}).status_code == 422
    )
    body = {"profile_lookups": {"direct": 1}, "profile_lookup_videos": {"direct": 2}}
    res = client.put("/api/settings", json=body).json()
    assert (res["profile_lookups"], res["profile_lookup_videos"]) == ({"direct": 1}, {"direct": 2})
    assert limits() == [(1, 2), (4, 10)]

    # A lookup whose parts are videos (yt-dlp's), through Direct: runs of 2, one at a time
    monkeypatch.setattr(Dummy, "lookup_videos", True)
    monkeypatch.setattr(Dummy, "details_at_once", None)
    options = {"files": "a,b,c,d,e", "look_up": True, "look_delay": "0.05"}
    body = {"url": "https://a.b/l", "tool": "dummy", "paused": True, "options": options}
    job_id = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]
    assert client.get(f"/api/jobs/{job_id}/log").text.count("=== looking up sizes") == 3
    assert manager.lookup_turns.of("direct").limit == 1
    client.put("/api/settings", json={"profile_lookups": {"direct": 3}})
    assert manager.lookup_turns.of("direct").limit == 3

    # null: as by default; a profile deleted, its own forgotten
    body = {"profile_lookups": {"direct": None}, "profile_lookup_videos": {"a": 50}}
    client.put("/api/settings", json=body)
    assert (manager.lookup_turns.lookups, manager.lookup_turns.videos) == (
        {},
        {"direct": 2, "a": 50},
    )
    assert client.delete("/api/proxies/a").status_code == 204
    assert manager.lookup_turns.videos == {"direct": 2}


def test_files_that_are_gone(client):
    """Files the site no longer has fail a job, once it has its others, and aren't tried again:
    until it's retried by hand. It stays as finished ones are cleared, and its files are listed
    from disk as theirs are."""
    files = {"files": "a,b,c", "gone": "b"}
    body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": files}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    failed = ("failed", None, None)
    assert (done["status"], done["error"], done["retry_at"]) == failed, done
    assert (done["listing"]["done"], done["listing"]["gone"]) == (2, 1)
    assert done["stats"]["files_gone"] == done["listing"]["missing"] == 1
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["done"], i["gone"]) for i in items] == [
        (True, None),
        (False, "404 Not Found"),
        (True, None),
    ]
    # Chosen or not, it's as it is: it can't be had now.
    for selected in ([1], []):
        same = client.put(f"/api/jobs/{job['id']}/items", json={"selected": selected}).json()
        assert (same["status"], same["listing"]["missing"]) == ("failed", 1)
    client.post("/api/jobs/clear")
    # Retried by hand, it is tried again.
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    done = wait_job(client, job["id"])
    assert (done["status"], done["listing"]["gone"]) == ("failed", 1)
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert log.count("=== attempt") == 2

    # Without a listing as well: listed later, the picker knows.
    job = add(client, "https://a.b/h", files="x,y", gone="x")
    assert wait_job(client, job["id"])["stats"]["files_gone"] == 1
    listed = client.post(f"/api/jobs/{job['id']}/list").json()
    listed = wait_listed(client, listed["id"], looked_up=False)
    gone = [i["gone"] for i in client.get(f"/api/jobs/{job['id']}/items").json()]
    assert (listed["status"], gone) == ("failed", ["404 Not Found", None])
    # All of a job's files gone: it fails.
    job = add(client, "https://a.b/i", files="z", gone="z")
    assert wait_job(client, job["id"])["status"] == "failed"


def test_a_new_speed_limit_restarts_running_downloads(client, tmp_path):
    """The tools keep speed limits as they start: a running download that can resume
    starts over to take a new one, once."""
    slow = tmp_path / "slow.txt"  # (b trickles in till its tool is stopped: not so once it starts
    slow.write_text("b")  # over, the new limit taken)
    job = add(client, files="a,b,c", slow=f"@{slow}")
    url = f"/api/jobs/{job['id']}"
    wait_until(lambda: client.get(url).json()["stats"].get("downloading") == ["b"])
    slow.write_text("")
    client.put("/api/settings", json={"speed_limit": "50M"})
    assert wait_job(client, job["id"])["status"] == "completed"
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert (log.count("=== attempt"), log.count("· at most 50MB/s")) == (2, 1)


def test_proxy_profiles_crud(client):
    res = client.post(
        "/api/proxies", json={"name": "Home SSH", "url": "socks5h://me:secret@host:1080"}
    )
    assert res.status_code == 201
    assert res.json() == {
        "id": "home-ssh",
        "name": "Home SSH",
        "url": "socks5h://me:••••@host:1080",
        "color": "blue",  # the first color not in use
        "icon": "shield-lock",
        "max_active": None,
        "lookups": 4,  # (as by default)
        "lookup_videos": 10,
    }
    assert "secret" not in client.get("/api/proxies").text
    second = {"name": "VPS", "url": "http://p.lan:3128", "icon": "cloud"}
    assert client.post("/api/proxies", json=second).json()["color"] == "violet"

    assert (
        client.post("/api/proxies", json={"name": "home ssh", "url": "socks5h://h:1"}).status_code
        == 409
    )
    assert (
        client.post("/api/proxies", json={"name": "X", "url": "socks5h://nohost"}).status_code
        == 422
    )
    assert (
        client.post("/api/proxies", json={**second, "name": "Y", "color": "beige"}).status_code
        == 422
    )
    blank = client.post("/api/proxies", json={"name": "   ", "url": "socks5h://h:1"})
    assert blank.status_code == 422  # spaces alone are no name
    padded = client.post("/api/proxies", json={"name": "  Padded ", "url": "socks5h://h:2"})
    assert padded.json()["name"] == "Padded"
    # 8 characters at most, that its chip fits on a card: one named longer before is kept, but
    # it's saved again only with a name as short
    long = client.post("/api/proxies", json={"name": "Frankfurt", "url": "socks5h://h:3"})
    assert long.status_code == 422 and "8 characters" in long.text
    store = client.app.state.services.store
    older = client.portal.call(
        store.add_proxy, ProxyProfile("", "VPS (Frankfurt)", "socks5h://h:4")
    )
    assert client.get("/api/proxies").json()["profiles"][-1]["name"] == "VPS (Frankfurt)"
    again = {"name": "VPS (Frankfurt)", "url": "socks5h://h:4"}
    assert client.put(f"/api/proxies/{older.id}", json=again).status_code == 422
    renamed = client.put(f"/api/proxies/{older.id}", json={**again, "name": "VPS FRA"})
    assert (renamed.status_code, renamed.json()["name"]) == (200, "VPS FRA")

    # editing with the masked URL keeps the stored password, for the same proxy and user
    edit = {"name": "Home", "url": "socks5h://me:••••@host:1080", "color": "teal"}
    res = client.put("/api/proxies/home-ssh", json={**edit, "make_default": True})
    assert (res.status_code, res.json()["color"]) == (200, "teal")
    assert client.get("/api/proxies").json()["default"] == "home-ssh"
    stored = client.portal.call(client.app.state.services.store.get_proxy, "home-ssh")
    assert stored.url == "socks5h://me:secret@host:1080"
    # but it never goes to another proxy, port or user
    for elsewhere in (
        "socks5h://me:••••@evil:1080",
        "socks5h://me:••••@host:1081",
        "socks5h://you:••••@host:1080",
    ):
        for res in (
            client.put("/api/proxies/home-ssh", json={**edit, "url": elsewhere}),
            client.post("/api/proxies/test", json={"id": "home-ssh", "url": elsewhere}),
        ):
            assert res.status_code == 422 and "password again" in res.text, (elsewhere, res.text)
    res = client.put("/api/proxies/home-ssh", json={**edit, "url": "socks5h://me:new@host:1081"})
    assert res.status_code == 200
    stored = client.portal.call(client.app.state.services.store.get_proxy, "home-ssh")
    assert stored.url == "socks5h://me:new@host:1081"

    # jobs pick up the default profile; in-use profiles, and the default, can't be deleted
    client.post("/api/queue/pause")
    job = add(client)
    assert job["proxy"] == "home-ssh"
    res = client.delete("/api/proxies/home-ssh")
    assert res.status_code == 409 and "default" in res.text  # new jobs would go Direct
    client.put("/api/settings", json={"default_proxy": "direct"})
    res = client.delete("/api/proxies/home-ssh")
    assert (res.status_code, res.json()["detail"]) == (
        409,
        "1 unfinished job uses this profile: cancel or remove it first",
    )
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert client.delete("/api/proxies/home-ssh").status_code == 204
    assert client.get("/api/proxies").json()["default"] == "direct"


def test_previews_settings(settings, registry):
    """How previews are fetched, as Settings has it: changed one by one, refused if it isn't one
    Settings offers, kept across restarts; the clips a video has, as many as it says."""
    with TestClient(create_app(settings, registry)) as client:

        def put(**changes):
            return client.put("/api/settings", json={"previews": changes})

        assert put(clip_count=3).json()["previews"]["clip_places"] == [0.167, 0.5, 0.833]
        res = put(
            prefetch=0, pictures_at_once=1, prefetch_quota=True, clips_quota=False, sleep=0.25
        )
        assert res.status_code == 200, res.text
        assert put(ends_most=20, ends_archives=False, ends_quota=True).status_code == 200
        assert (
            res.json()["previews"] | {"ends_most": 20, "ends_archives": False, "ends_quota": True}
            == client.get("/api/state").json()["queue"]["previews"]
            == previews.Choice(
                prefetch=0,
                pictures_at_once=1,
                prefetch_quota=True,
                clips_quota=False,
                sleep=0.25,
                clip_places=(0.167, 0.5, 0.833),
                ends_most=20,
                ends_archives=False,
                ends_quota=True,
            ).public()
        )
        for wrong in (
            {"clip_places": [0.9, 0.1]},
            {"clips_at_once": 0},
            {"sleep": "x"},
            {"ends_most": 51},
        ):
            res = client.put("/api/settings", json={"previews": wrong})
            assert res.status_code == 422, (wrong, res.text)
        job = add_paused(client, files="a")
        wait_listed(client, job["id"])
        items = f"/api/jobs/{job['id']}/items"
        assert client.get(f"{items}/0/preview/3").status_code == 422  # (three clips: 0 to 2)
    previews.choose(previews.Choice())  # (as a new dl-ui's would be)
    with TestClient(create_app(settings, registry)) as again:  # (a restart)
        choice = again.put("/api/settings", json={}).json()["previews"]
        assert choice["sleep"] == 0.25 and len(choice["clip_places"]) == 3
        assert choice["clips_quota"] is False
        assert [choice[f"ends_{n}"] for n in ("most", "archives", "quota")] == [20, False, True]


def test_duplicates_settings(settings, registry, file_server, monkeypatch):
    """When files are copies, as Settings has it: changed one by one (or all as by default first:
    reset), files compared anew as it changes, refused if it isn't one Settings offers (nothing
    else of the same request changed then), kept across restarts."""
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)

        def put(**changes):
            return client.put("/api/settings", json={"duplicates": changes})

        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
        res = put(weight=0.5)  # (the cat and the dog look alike, by unlike names: 75%, then 50%)
        assert res.json()["duplicates"] == alike.Rules(weight=0.5).public()
        assert client.get("/api/state").json()["queue"]["duplicates"] == res.json()["duplicates"]
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, None])
        assert put(picture_apart=10, visual=0.95).status_code == 200  # (looked for further)
        asked = client.get(f"/api/dupes?job={jobs['a']}&idx=0").json()
        assert asked["thresholds"] == {"overall": 0.7, "visual": 0.95, "named": 0.85}
        assert _dupes(client, jobs["a"]) == [[2, 0], None, None]
        sleep = previews.chosen.sleep
        for wrong in ({"overall": 0.4}, {"fingerprints": 0}, {"shapes": None}):
            body = {"duplicates": wrong, "previews": {"sleep": sleep + 1}}
            res = client.put("/api/settings", json=body)
            assert res.status_code == 422, (wrong, res.text)
        assert previews.chosen.sleep == sleep
    with TestClient(create_app(settings, registry)) as again:  # (a restart)
        rules = alike.Rules(weight=0.5, picture_apart=10, visual=0.95)
        assert again.put("/api/settings", json={}).json()["duplicates"] == rules.public()
        wait_until(lambda: _dupes(again, jobs["a"]) == [[2, 0], None, None])
        res = again.put("/api/settings", json={"duplicates": {"reset": True, "checksums": 2}})
        assert res.json()["duplicates"] == alike.Rules(checksums=2).public()
        wait_until(lambda: _dupes(again, jobs["a"]) == [[2, 0], [2, 0], None])


def test_files_are_fingerprinted_and_checksummed_as_many_at_once_as_settings_say(
    settings, registry, monkeypatch
):
    """The download folder's files have their pictures made, what they look like with them, and
    their checksums, as many at once as Settings says: one of each, by default; more as soon as it
    says so, or as more come. The photos' come first."""
    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for n in range(3):
        (folder / f"{n}.mp4").write_bytes(b"the same bytes" * 1000)
    for n in range(2):
        scene(n).save(folder / f"{n}.jpg")
    held, gates = _holding(monkeypatch)  # (whole checksums)
    making, make, gate = [], thumbs.from_file, asyncio.Event()  # (few threads in the pool)

    async def holding(real, *args):
        making.append(real.name)
        await gate.wait()
        return await make(real, *args)

    monkeypatch.setattr(thumbs, "from_file", holding)

    def shown() -> dict[str, tuple[int, int]]:  # (the download folder's: under way, waiting)
        return {
            group["kind"]: (len(group["tasks"]), group["waiting"])
            for profile in client.get("/api/tasks").json()
            for job in profile["jobs"]
            if job["id"] == "downloads"
            for group in job["groups"]
        }

    def at_once(**changes) -> None:
        assert client.put("/api/settings", json={"duplicates": changes}).status_code == 200

    with TestClient(create_app(settings, registry)) as client, contextlib.ExitStack() as later:
        later.callback(client.portal.call, gate.set)
        later.callback(lambda: gates[-1].set())
        wait_until(lambda: making and held)
        assert making[0].endswith(".jpg")
        assert shown() == {"pictures": (1, 4), "hashing": (1, 2)}
        at_once(fingerprints=6)
        wait_until(lambda: len(making) == 5)
        scene(2).save(folder / "2.jpg")
        client.portal.call(client.app.state.services.manager.copies.walk_soon)
        wait_until(lambda: len(making) == 6)  # (as it's found: there's room)
        assert (len(held), shown()) == (1, {"pictures": (6, 0), "hashing": (1, 2)})
        at_once(checksums=3)
        wait_until(lambda: len(held) == 3)
        client.portal.call(gate.set)
        gates[-1].set()
        mp4s = {f"{n}.mp4": [3, 3] for n in range(3)}  # (exact copies: three, downloaded)
        jpgs = dict.fromkeys(f"{n}.jpg" for n in range(3))
        wait_until(lambda: _counted(client, "x") == jpgs | mp4s and shown() == {})


def test_a_sites_requests_rest(client, file_server, monkeypatch):
    """Before each request to a site for a picture (prefetched, or asked for), a while at
    random up to Settings' sleep (previews.rest); none for a picture kept already."""
    rests = []

    async def rest():
        rests.append(previews.chosen.sleep)

    monkeypatch.setattr(previews, "rest", rest)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0, sleep=0.3))
    client.post("/api/queue/pause")  # the job is paused before it could run and finish
    job = add(client, files="a,b", thumb=file_server.url("/pics/red/{name}.png"))
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    for idx in (0, 1, 0):
        assert client.get(f"/api/jobs/{job['id']}/items/{idx}/thumb").status_code == 200
    assert rests == [0.3, 0.3]  # (the third: kept)


def test_settings_default_proxy(client):
    assert client.put("/api/settings", json={"default_proxy": "nope"}).status_code == 422
    client.post("/api/proxies", json={"name": "A", "url": "http://p.lan:3128"})
    assert client.put("/api/settings", json={"default_proxy": "a"}).json() == {
        "default_proxy": "a",
        "speed_limit": None,
        "max_active": 2,
        "profile_max_active": {},
        "profile_lookups": {},
        "profile_lookup_videos": {},
        "auto": Preference().public(),
        "previews": previews.Choice().public(),
        "duplicates": alike.Rules().public(),
        "retries": {"max": 3, "every": 300},
        "restarting": 0,  # (no new speed limit)
    }


def test_text_that_isnt_unicode_is_turned_down(client):
    """A lone surrogate, which Python's json reads but nothing can write (the database, a log):
    turned down as JSON that doesn't parse is, wherever it is and by each part of the API, with
    nothing saved; a pair (an emoji) is text as any."""
    lone, pair = "\\ud800", "\\ud83d\\ude00"
    for method, url, body in (
        ("post", "/api/jobs", '{"urls": ["https://a.b/c", "https://a.b/%s"], "tool": "dummy"}'),
        ("post", "/api/jobs", '{"url": "https://a.b/c", "tool": "dummy", "options": {"%s": 1}}'),
        ("put", "/api/jobs/x/items", '{"selected": [], "%s": 1}'),
        ("post", "/api/files/delete", '{"paths": ["a%s"]}'),
        ("post", "/api/trash/restore", '{"ids": ["%s"]}'),
        ("post", "/api/resolve", '{"urls": ["https://a.b/%s"]}'),
        ("post", "/api/proxies", '{"name": "a%s", "url": "http://p.lan:3128"}'),
        ("post", "/api/auth/tokens", '{"name": "a%s"}'),
        ("put", "/api/settings", '{"auto": {"exceptions": {"a%s.com": "curl"}}}'),
    ):
        res = client.request(method, url, content=(body % lone).encode(), headers=JSON)
        assert res.status_code == 422 and res.json()["detail"][0]["type"] == "json_invalid"
    assert client.get("/api/jobs").json() == []
    assert len(client.get("/api/proxies").json()["profiles"]) == 1  # (Direct)
    body = '{"url": "https://a.b/' + pair + '", "tool": "dummy", "paused": true}'
    res = client.post("/api/jobs", content=body.encode(), headers=JSON)
    assert res.status_code == 201 and res.json()[0]["url"] == "https://a.b/\U0001f600"


def test_speed_limits_the_tools_take(settings, registry):
    """A speed limit of 1024G at most, overall or a job's own; one more an older dl-ui took
    (any) is as good as none: dl-ui starts, its jobs run, and moving the overall limit works."""
    with TestClient(create_app(settings, registry)) as c:
        c.post("/api/queue/pause")
        for limit in ("1025G", 1024**4 + 1, "9" * 400 + "G"):
            assert c.put("/api/settings", json={"speed_limit": limit}).status_code == 422
            body = {"url": "https://a.b/c", "tool": "curl", "options": {"rate_limit": "1025G"}}
            assert c.post("/api/jobs", json=body).status_code == 422
        job = add(c, files="a")
    db = sqlite3.connect(settings.db_path)
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('speed_limit', ?)", ("1" * 40,))
        own = json.dumps({**job["options"], "rate_limit": "99999999999999G"})
        db.execute("UPDATE jobs SET options = ? WHERE id = ?", (own, job["id"]))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["speed_limit"] is None
        assert c.put("/api/settings", json={"speed_limit": "1M"}).status_code == 200
        assert c.put("/api/settings", json={"speed_limit": "2M"}).status_code == 200
        c.post("/api/queue/resume")
        assert wait_job(c, job["id"])["status"] == "completed"


def test_auto_picks_as_set(settings, registry):
    """Where more than one tool knows a site: the first in the order set, but a site's own tool, as
    set (either alone; null: its default), told to every page, kept."""
    x, reddit = "https://x.com/u/status/1", "https://www.reddit.com/r/pics/comments/ab1/t/"

    def picks(client: TestClient) -> list[str]:
        res = client.post("/api/resolve", json={"urls": [x, reddit]})
        return [found["tool"] for found in res.json()]

    def auto(client: TestClient, **body) -> httpx2.Response:
        return client.put("/api/settings", json={"auto": body})

    defaults = {"priority": ["gallerydl", "ytdlp", "cyberdl"], "exceptions": {}}
    with TestClient(create_app(settings, registry)) as client:
        state = client.get("/api/state").json()
        assert state["auto"] == state["auto_defaults"] == defaults
        assert picks(client) == ["gallerydl", "gallerydl"]
        bus = client.app.state.services.bus
        events = bus.subscribe()
        first = {**defaults, "priority": ["ytdlp", "gallerydl", "cyberdl"]}
        assert auto(client, priority=["ytdlp"]).json()["auto"] == first
        assert picks(client) == ["ytdlp", "ytdlp"]
        res = auto(client, exceptions={" https://www.X.com/someone ": "gallerydl"})
        mine = {**first, "exceptions": {"x.com": "gallerydl"}}
        assert res.json()["auto"] == mine
        assert picks(client) == ["gallerydl", "ytdlp"]
        sent = [events.get_nowait() for _ in range(events.qsize())]
        bus.unsubscribe(events)
        assert [data for name, data in sent if name == "auto"] == [first, mine]
        client.post("/api/queue/pause")  # (as queued: Auto's pick, for each)
        jobs = client.post("/api/jobs", json={"url": f"{x}\n{reddit}", "tool": "auto"}).json()
        assert [job["tool"] for job in jobs] == ["gallerydl", "ytdlp"]
        for body, why in (
            ({"priority": ["curl"]}, "Input should be"),
            ({"priority": "ytdlp"}, "valid list"),
            ({"exceptions": {"x.com": "auto"}}, "Input should be"),
            (
                {"exceptions": {"x.com": "curl", "nowhere": "curl"}},
                "Not a site's domain: 'nowhere'",
            ),
            ({"exceptions": {f"{n}.com": "curl" for n in range(1001)}}, "at most 1000"),
            ({"exceptions": ["x.com"]}, "valid dictionary"),
            ({"exceptions": {"x" * 301: "curl"}}, "at most 300"),
        ):
            res = auto(client, **body)
            assert res.status_code == 422 and why in res.text, (body, res.text)
        assert client.get("/api/state").json()["auto"] == mine
    with TestClient(create_app(settings, registry)) as client:  # kept
        assert client.get("/api/state").json()["auto"] == mine
        assert auto(client, exceptions=None).json()["auto"] == first
        assert auto(client, priority=None, exceptions=None).json()["auto"] == defaults
    with TestClient(create_app(settings, registry)) as client:
        assert client.get("/api/state").json()["auto"] == defaults


@pytest.mark.parametrize(
    ("prefer", "added", "away", "priority", "exceptions"),
    [
        (None, None, None, "gallerydl", {}),  # (never changed)
        ("gallerydl", [], [], "gallerydl", {}),
        ("ytdlp", None, None, "ytdlp", {}),
        # Sites added had the tool that wasn't preferred; those taken away, the one that was: said
        # so where it would be another now
        ("gallerydl", ["reddit.com"], [], "gallerydl", {"reddit.com": "ytdlp"}),
        ("ytdlp", ["pixiv.net"], ["ted.com"], "ytdlp", {"pixiv.net": "gallerydl"}),
        ("gallerydl", [], ["tiktok.com", "ted.com"], "gallerydl", {"tiktok.com": "gallerydl"}),
    ],
)
def test_autos_old_lists_are_carried_over(
    settings, registry, prefer, added, away, priority, exceptions
):
    """What an older dl-ui's Auto was set to: the one of yt-dlp and gallery-dl preferred, and the
    sites where it picked the other (yt-dlp's video sites, unless changed)."""
    with TestClient(create_app(settings, registry)):
        pass
    db = sqlite3.connect(settings.db_path)
    version = before("'auto_exceptions'")
    old = re.findall(r"'([a-z]+\.[a-z]+)'", MIGRATIONS[version].partition("NOT IN (")[2])
    sites = None if added is None else [site for site in old if site not in away] + added
    if prefer:
        kept = [("auto_prefer", prefer), ("auto_except", json.dumps(sites))]
        db.executemany("INSERT INTO settings VALUES (?, ?)", kept)
    rewind(db, version)
    db.close()
    with TestClient(create_app(settings, registry)) as client:
        auto = client.get("/api/state").json()["auto"]
        assert (auto["priority"][0], auto["exceptions"]) == (priority, exceptions)


def test_state_and_resolve(client, settings):
    (settings.cookies_dir / "site.txt").write_text("# Netscape HTTP Cookie File\n")
    state = client.get("/api/state").json()
    assert {t["id"] for t in state["tools"]} >= {"ytdlp", "gallerydl", "curl"}
    assert all(t["plugins"] == [] for t in state["tools"])
    (settings.config_dir / "gallery-dl" / "plugins").mkdir(parents=True)
    (settings.config_dir / "gallery-dl" / "plugins" / "mine.py").write_text("")
    plugins = {t["id"]: t["plugins"] for t in client.get("/api/tools").json()}  # (as they're now)
    assert plugins["gallerydl"] == ["mine"] and plugins["ytdlp"] == plugins["curl"] == []
    # Those whose files are named by their folders (the file picker's headings): not yt-dlp's
    # titles, which may have slashes
    folders = {t["id"]: t["folders"] for t in state["tools"]}
    assert [folders[t] for t in ("ytdlp", "gallerydl", "curl", "megatools")] == [
        False,
        True,
        False,
        True,
    ]
    assert state["proxies"]["profiles"][0]["id"] == "direct"
    assert state["cookies"] == ["site.txt"]
    urls = ["https://example.com/a.zip", "https://example.com/get?id=7", "https://x.y/", "nonsense"]
    picks = client.post("/api/resolve", json={"urls": urls}).json()
    assert [pick["url"] for pick in picks] == urls
    assert [(pick["tool"], pick.get("fallback")) for pick in picks] == [
        ("curl", None),
        # Auto's hunches: the tool that takes the link over if it's a web page
        ("curl", "ytdlp"),
        ("opendir", "ytdlp"),
        (None, None),
    ]
    bad = client.post("/api/jobs", json={"url": "https://a.b", "cookies": "../dlui.db"})
    assert bad.status_code == 422


def test_host_guard():
    for host in ("192.168.1.5:8080", "[::1]:8080", "nas:8080", "dl.home.arpa"):
        assert host_allowed(host, [])
    assert not host_allowed("evil.example.com", [])
    assert host_allowed("dl.example.com", ["*.example.com"])
    assert host_allowed("anything.com", ["*"])


def test_other_sites_never_learn_where_dl_ui_is(client):
    for path in ("/", "/api/state", "/docs"):
        assert client.get(path).headers["referrer-policy"] == "same-origin", path


class _Loads(HTMLParser):
    """What a page loads (scripts, style sheets, pictures, icons), and its inline scripts."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.base, self.urls, self.inline, self._script = "/", [], 0, False
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "base":
            self.base = a["href"] or "/"
        elif url := a.get("href" if tag == "link" else "src"):
            self.urls.append(url)
        self._script = tag == "script" and "src" not in a

    def handle_data(self, data: str) -> None:
        if self._script and data.strip():
            self.inline += 1


@pytest.mark.parametrize("prefix", ["", "/dl-ui"])
def test_pages_load_only_dl_uis_own_files(settings, registry, prefix):
    """The UI and the API docs need no other site: every script, style sheet, font and
    picture is dl-ui's own, and browsers are told to load nothing else."""
    settings.base_path = prefix
    with TestClient(create_app(settings, registry)) as c:
        for page in ("/", "/docs"):
            res = c.get(prefix + page)
            policy = res.headers["content-security-policy"]
            assert policy.startswith("default-src 'self';") and not re.search(r"//|\*", policy)
            loads = _Loads(res.text)
            assert loads.base == f"{prefix}/" and loads.inline == 0, page  # the policy bans them
            urls = [urljoin(loads.base, url) for url in loads.urls]
            assert len(urls) >= 3 and all(url.startswith(loads.base) for url in urls), urls
            for url in urls:
                file = c.get(url)
                assert file.status_code == 200, url
                if url.endswith(".css"):  # and what it loads: fonts, pictures
                    assert "@import" not in file.text, url
                    for ref in re.findall(r"""url\(\s*['"]?([^'")]+)""", file.text):
                        if not ref.startswith("data:"):
                            assert urljoin(url, ref).startswith(loads.base), ref
                            assert c.get(urljoin(url, ref)).status_code == 200, ref


def test_cookie_files_added_since_are_listed(client, settings):
    assert client.get("/api/cookies").json() == []
    (settings.cookies_dir / "site.txt").write_text("# Netscape HTTP Cookie File\n")
    (settings.cookies_dir / ".hidden.txt").write_text("")
    (settings.cookies_dir / "notes.md").write_text("")
    assert client.get("/api/cookies").json() == ["site.txt"]


def test_long_answers_are_compressed(client):
    """Long lists (a channel's files), logs and the page's scripts go compressed; short
    answers don't bother."""
    gzip = {"Accept-Encoding": "gzip"}
    assert client.get("/js/files.js", headers=gzip).headers["content-encoding"] == "gzip"
    urls = [f"https://a.b/{n}" for n in range(20)]
    client.post("/api/jobs", json={"urls": urls, "tool": "dummy", "paused": True})
    assert client.get("/api/jobs", headers=gzip).headers["content-encoding"] == "gzip"
    assert "content-encoding" not in client.get("/api/health", headers=gzip).headers


def test_request_guards(client):
    assert client.get("/api/state", headers={"host": "rebind.attacker.com"}).status_code == 421
    evil = {"origin": "http://attacker.com", "host": "nas:8080"}
    assert client.post("/api/queue/pause", headers=evil).status_code == 403
    same = {"origin": "http://nas:8080", "host": "nas:8080"}
    assert client.post("/api/queue/pause", headers=same).status_code == 200


def test_event_stream(settings, registry):
    """SSE over a real server: a snapshot first, then live job events."""
    events: list[tuple[str, dict]] = []
    with (
        serve_app(create_app(settings, registry)) as port,
        httpx2.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as http,
        http.stream("GET", "/api/events") as stream,
    ):
        event = None
        for line in stream.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event:
                events.append((event, json.loads(line[6:])))
                if event == "state":
                    http.post("/api/jobs", json={"url": "https://a.b", "tool": "dummy"})
                elif event == "job" and events[-1][1]["status"] == "completed":
                    break
    assert events[0][0] == "state"
    assert "jobs" in events[0][1]
    assert [e for e, _ in events].count("job") >= 2  # queued ... completed


def test_pages_are_told_how_many_tasks_there_are(settings, registry, monkeypatch):
    """The navbar's count of the running tasks, as their window counts them: in the state a page
    is sent first, then over the event stream as it changes, once for each change. It's counted
    again only once what it's made of changes, and not at all while no page is open."""
    monkeypatch.setattr("dlui.queue.tasks.TELL_EVERY", 0.02)
    counted: list[int] = []
    count = Tasks.count

    async def counting(self: Tasks) -> int:
        counted.append(n := await count(self))
        return n

    monkeypatch.setattr(Tasks, "count", counting)
    with TestClient(create_app(settings, registry)) as client:
        client.post("/api/queue/pause")  # (held: downloads wait in line)
        first, second = add(client, "https://a.b/1"), add(client, "https://a.b/2")
        time.sleep(0.2)  # (no page open: nothing's counted)
        assert not counted
        events = client.portal.call(client.app.state.services.bus.subscribe)
        told: list[int] = []

        def tells(n: int) -> bool:
            while not events.empty():
                name, data = events.get_nowait()
                if name == "tasks":
                    told.append(data["count"])
            return told[-1:] == [n]

        def shown() -> int:  # (as the window counts them)
            tree = client.get("/api/tasks").json()
            groups = [g for p in tree for j in p["jobs"] for g in j["groups"]]
            return sum(len(g["tasks"]) + g["waiting"] for g in groups)

        wait_until(lambda: tells(2))  # (both in line)
        assert client.get("/api/state").json()["tasks"] == shown() == 2
        client.post(f"/api/jobs/{first['id']}/pause")
        wait_until(lambda: tells(1))
        client.delete(f"/api/jobs/{second['id']}")
        wait_until(lambda: tells(0))
        looked = len(counted)
        client.delete(f"/api/jobs/{first['id']}")  # (paused: none fewer)
        wait_until(lambda: len(counted) > looked)
        looked = len(counted)
        time.sleep(0.2)  # (nothing changes)
        assert len(counted) == looked
        tells(0)
        assert told[-1] == 0 and all(a != b for a, b in itertools.pairwise(told))


def test_a_task_over_as_its_counted_isnt_counted_for_good(settings, registry, monkeypatch):
    """What a job has under way for a moment alone, as the navbar's count is made (begun as the
    jobs are read, over by the next look), isn't left in it."""
    monkeypatch.setattr("dlui.queue.tasks.TELL_EVERY", 0.02)
    with TestClient(create_app(settings, registry)) as client:
        client.post("/api/queue/pause")
        job = add(client, files="a")
        wait_listed(client, job["id"])
        services = client.app.state.services
        tasks, heads, brief = services.manager.tasks, services.store.job_heads, []

        async def reading() -> list:
            found = await heads()
            if not brief:
                brief.append(doing := tasks.doing(job["id"], "sizes", "A file", lambda: None))
                doing.__enter__()
                asyncio.get_running_loop().call_soon(doing.__exit__, None, None, None)
            return found

        monkeypatch.setattr(services.store, "job_heads", reading)
        events = client.portal.call(services.bus.subscribe)
        told: list[int] = []

        def tells(n: int) -> bool:
            while not events.empty():
                name, data = events.get_nowait()
                if name == "tasks":
                    told.append(data["count"])
            return told[-1:] == [n]

        wait_until(lambda: tells(1))
        assert brief and told == [2, 1]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_unwritable_downloads_pause_the_queue(settings, registry):
    settings.download_dir.mkdir(parents=True)
    settings.download_dir.chmod(0o500)
    try:
        with TestClient(create_app(settings, registry)) as c:
            add(c)
            for _ in range(50):
                if (queue_state := c.get("/api/state").json()["queue"])["paused"]:
                    break
                time.sleep(0.1)
            assert "Can't write" in queue_state["reason"]
    finally:
        settings.download_dir.chmod(0o700)


def test_pictures_kept_by_an_older_dl_ui_move_to_the_downloads(settings, registry):
    """Pictures and clips kept in /config, with a job's scratch files, as before, move to the
    downloads, rather than be fetched again."""
    settings.ensure_dirs()
    with TestClient(create_app(settings, registry)) as c:
        job = add(c)
        wait_job(c, job["id"])
    old, new = settings.jobs_dir / job["id"], settings.previews_dir / job["id"]
    kept = ["previews/0123456789abcdef-0.mp4", "thumbs/0123456789abcdef.webp", "thumbs/f0.none"]
    for name in [*kept, "thumbs/0123456789abcdef-1a2b3c4d.part", "playlist.json"]:
        (old / name).parent.mkdir(exist_ok=True)  # (a picture cut short, and the tool's own)
        (old / name).write_text(name)
    with TestClient(create_app(settings, registry)):
        pass
    assert sorted(str(p.relative_to(new)) for p in new.rglob("*") if p.is_file()) == kept
    assert all((new / name).read_text() == name for name in kept)
    assert not (old / "thumbs").exists() and not (old / "previews").exists()
    assert (old / "playlist.json").exists()  # what the tool keeps stays


def test_orphaned_logs_are_cleaned_up(settings, registry):
    settings.ensure_dirs()
    (settings.logs_dir / "deadbeef00.log").write_text("old")
    (settings.jobs_dir / "deadbeef00").mkdir()
    (settings.previews_dir / "deadbeef00" / "thumbs").mkdir(parents=True)
    (settings.previews_dir / "deadbeef00" / "thumbs" / "0123456789abcdef.webp").write_text("")
    with TestClient(create_app(settings, registry)) as c:
        job = add(c)
        wait_job(c, job["id"])
        (settings.previews_dir / job["id"] / "thumbs").mkdir(parents=True)
    assert not (settings.logs_dir / "deadbeef00.log").exists()
    assert not (settings.jobs_dir / "deadbeef00").exists()
    assert not (settings.previews_dir / "deadbeef00").exists()
    with TestClient(create_app(settings, registry)) as c:
        # restart: the real job's log and pictures survive; removed, nothing of it is left
        assert (settings.logs_dir / f"{job['id']}.log").exists()
        assert (settings.previews_dir / job["id"] / "thumbs").is_dir()
        assert c.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert not (settings.logs_dir / f"{job['id']}.log").exists()
    assert not settings.previews_dir.exists()  # nor the folder of them, in the downloads


def test_a_long_log_says_its_lines_are_cut(client, settings):
    """A log's last lines, read from its end (a long one isn't read whole each time), saying
    when there are more; and the whole of it, as a file to save."""
    job = add_paused(client)
    path = settings.logs_dir / f"{job['id']}.log"
    path.write_text("".join(f"line {n} {'é' * (n % 50)}\n" for n in range(1, 30001)))
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 2000})
    lines = res.text.splitlines()
    assert (len(lines), lines[0].split()[1], lines[-1].split()[1]) == (2000, "28001", "30000")
    assert res.headers["X-Log-Cut"] == "1"
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 20000})
    assert len(res.text.splitlines()) == 20000 and res.headers["X-Log-Cut"] == "1"
    whole = client.get(f"/api/jobs/{job['id']}/log", params={"whole": True})
    assert whole.text == path.read_text()
    assert whole.headers["content-disposition"].startswith("attachment")
    path.write_text("one\ntwo\n")  # all of it: not cut
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 2})
    assert (res.text, "X-Log-Cut" in res.headers) == ("one\ntwo\n", False)
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 1})
    assert (res.text, res.headers["X-Log-Cut"]) == ("two\n", "1")
    path.write_text("a" * 200_000 + "\nlast")  # a long first line, no newline at the end
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 1})
    assert (res.text, res.headers["X-Log-Cut"]) == ("last\n", "1")
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 5})
    assert (len(res.text), "X-Log-Cut" in res.headers) == (200_006, False)
