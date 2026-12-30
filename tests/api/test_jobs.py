"""Downloads: added, run, paused, re-opened, hidden, removed; their titles, options and logs."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.disk import peeks
from dlui.downloaders.options import OptionSpec
from dlui.proxies import MASK
from dlui.queue import manager as manager_module
from dlui.queue import runs
from dlui.store import Job, now
from tests.api.common import _meanwhile, add, add_paused
from tests.conftest import wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy


class Titled(Dummy):
    """Finds its title with a command, as yt-dlp and gallery-dl do; ``fail`` fails it."""

    id = name = "titled"
    quick_title = True

    async def find_title(self, url, options, ctx, run):  # type: ignore[no-untyped-def]
        script = "import sys; sys.exit(sys.argv[1]) if sys.argv[1] else print('My channel')"
        return (await run([sys.executable, "-c", script, options["fail"]])).strip()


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
        assert "=== Finding the title" in logged and "\nMy channel\n" in logged  # (whole)
        assert "\n[dl-ui] title: My channel\n=== Exit code 0 · " in logged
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


def test_a_removed_jobs_partial_files_are_held(client, settings):
    """Removing an unfinished job holds the partial files it left (as its tool names them), hidden
    beside where they were: not a file downloaded, nor one of a file that another job has listed
    and not downloaded, and none while another job of the same link and tool may resume them;
    Clear done, those of the jobs it removes. A job of the same link and tool has them put back
    for its run: hidden again after, if it left them as they were (else they're its own). Held
    for 7 days, they're deleted."""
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
    # A week on, those held are deleted
    rows = client.portal.call(db.fetchall, "SELECT path FROM held")
    assert sorted(Path(row[0]).name for row in rows) == ["b.bin.part", "c.bin.part", "d.bin.part"]
    client.portal.call(db.execute, "UPDATE held SET held_at = ?", (now(-6.9 * 86400),))
    client.portal.call(manager.partials.purge)
    assert len(held()) == 3
    client.portal.call(db.execute, "UPDATE held SET held_at = ?", (now(-7 * 86400),))
    client.portal.call(manager.partials.purge)
    assert shown() == ["a.bin", "a.bin.part"] and held() == []
    assert client.portal.call(db.fetchall, "SELECT path FROM held") == []


def test_a_removed_finished_jobs_partial_files_are_deleted(client, settings):
    """A finished job removed has the partial files it left deleted, not held (of a file it didn't
    download in the end, say): none of it carries on; but not those another job may use yet."""
    folder = settings.download_dir / "dummy"
    folder.mkdir(parents=True)
    db = client.app.state.services.store.db

    def job(url: str, files: str) -> str:
        body = {"url": url, "tool": "dummy", "paused": True, "options": {"files": files}}
        return wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])["id"]

    done = job("https://a.b/1", "e,f,g")
    job("https://a.b/2", "g")  # (another, that hasn't downloaded g yet)
    assert client.put(f"/api/jobs/{done}/items", json={"selected": [0]}).status_code == 200
    for name in ("f.bin.part", "g.bin.part"):
        (folder / name).write_bytes(b"x")
    client.post(f"/api/jobs/{done}/resume")
    assert wait_job(client, done)["status"] == "completed"
    assert client.delete(f"/api/jobs/{done}").status_code == 204
    assert sorted(p.name for p in folder.iterdir()) == ["g.bin.part"]  # (the other job's too)
    assert client.portal.call(db.fetchall, "SELECT path FROM held") == []


def test_what_removed_jobs_left_is_deleted_every_day(settings, registry, monkeypatch):
    """What removed jobs left (their logs, scratch folders, pictures, made as they went, say) is
    looked for every day, as dl-ui starts too, and deleted; a job's own stay."""
    monkeypatch.setattr(manager_module, "ORPHANS_EVERY", 0.05)
    with TestClient(create_app(settings, registry)) as client:
        job = add_paused(client)["id"]
        (settings.logs_dir / "gone0.log").write_text("x")
        (settings.jobs_dir / "gone1").mkdir(parents=True)
        (settings.previews_dir / "gone2" / "thumbs").mkdir(parents=True)
        (settings.previews_dir / job / "thumbs").mkdir(parents=True)

        def left() -> set[str]:
            return {
                *(p.stem for p in settings.logs_dir.glob("*.log")),
                *(p.name for p in settings.jobs_dir.iterdir()),
                *(p.name for p in settings.previews_dir.iterdir()),
            } - {job, peeks.FILES}

        wait_until(lambda: not left())
        assert (settings.previews_dir / job / "thumbs").is_dir()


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
    assert re.search(r"\n\[dl-ui\] 3 files listed\n=== Exit code 0 · ", log)
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    assert [(i["idx"], i["name"], i["selected"], i["done"]) for i in items] == [
        (0, "a.bin", True, False),
        (1, "b.bin", True, False),
        (2, "c.bin", True, False),
    ]
    assert "Listing files" in client.get(f"/api/jobs/{job['id']}/log").text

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
    assert client.get(f"{url}/log").text.count("=== Attempt") == 1
    faster = client.patch(url, json={"options": {**listed, "delay": "0.01"}})
    assert (faster.status_code, faster.json()["options"]["delay"]) == (200, "0.01")
    assert wait_job(client, running["id"])["status"] == "completed"
    assert client.get(f"{url}/log").text.count("=== Attempt") == 2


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


def test_a_job_whose_tool_is_gone_shows_none_of_its_options(client):
    """A download whose tool is gone (a plugin's, removed): which of its options are secret isn't
    known, so none is shown; nor is it retried with options (409)."""
    options = {"password": "hunter2", "note": "", "n": 0}
    gone = Job("g1", "https://a.b/g", "gone", "gone", options=options, status="failed")
    client.portal.call(client.app.state.services.manager.store.add_job, gone)
    assert client.get("/api/jobs/g1").json()["options"] == {"password": MASK, "note": "", "n": 0}
    assert client.post("/api/jobs/g1/retry", json={"options": {"note": "x"}}).status_code == 409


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
        if line.startswith("=== ") and not re.match("=== (Exit code|Ended) ", line):
            runs.append([line])
        elif line.strip():
            runs[-1].append(line)
    heads = ["Listing files"] + ["Looking up sizes"] * 3 + ["Attempt 1"]
    assert [run[0].split(" · ")[0].removeprefix("=== ") for run in runs] == heads
    at = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00"
    for run in runs:
        assert re.match(rf"=== [A-Za-z1 ]+ · {at}", run[0]) and run[1].startswith("$ ")
        assert re.fullmatch(rf"=== Exit code 0 · {at}", run[-1])
        assert sum(line.startswith("=== ") for line in run) == 2  # (its own lines alone)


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


def test_a_browser_chosen_as_before_is_let_be(client):
    """An app or a script that still names one (till 3.9, a download could look like another)."""
    body = {"url": "https://a.b/c", "tool": "dummy", "agent": "edge-linux"}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201 and "agent" not in res.json()[0], res.text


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
    assert (log.count("=== Attempt"), log.count("· At most 50MB/s")) == (2, 1)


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
