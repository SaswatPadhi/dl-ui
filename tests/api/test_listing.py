"""A link's files listed: as it's added, a file at a time, and again."""

from __future__ import annotations

import re
import sqlite3
import time

from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.errors import UserError
from dlui.media import previews
from dlui.queue import listings, pictures, runs
from dlui.store import now
from tests.api.common import JSON, _serving, add, held_last
from tests.conftest import wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy, routes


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


def test_a_job_whose_listing_starts_is_shown_before_thats_saved(client):
    """A job in line to be listed, looked up or listed again, whose copy has no listing yet
    (it's saved just after): shown as it is, not an error."""
    manager = client.app.state.services.manager
    body = {"url": "https://a.b/s.zip", "tool": "curl", "paused": True}  # (never listed)
    job_id = client.post("/api/jobs", json=body).json()[0]["id"]
    for marks in (manager.listings._in_line, manager.listings._refreshing):
        marks.add(job_id)
    manager.listings.looking_up[job_id] = object()
    try:
        res = client.get(f"/api/jobs/{job_id}")
    finally:
        for marks in (manager.listings._in_line, manager.listings._refreshing):
            marks.discard(job_id)
        manager.listings.looking_up.pop(job_id)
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
        await manager.listings.patch(job_id, {"looked_up": True})
        return found

    monkeypatch.setattr(manager.store, "item_counts", meanwhile)
    run = manager.active[job_id] = runs.Run(manager, job)  # running: its live copy
    try:
        run.tool, run.ctx = client.portal.call(manager.commands.context, job)
        client.portal.call(run._mark)
    finally:
        del manager.active[job_id]
    assert job.listing["looked_up"] is True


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
    lookup = client.get(f"/api/jobs/{job_id}/log").text.split("=== Looking up sizes")[-1]
    assert "' 0.5 '' c\n[dl-ui] sizes found: 1 of 1\n=== Exit code 0 · " in lookup  # c's alone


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
    assert re.search(r"\n=== Ended · \S+ · Stopped by dl-ui\n", log)
    assert re.search(r"' 0\.3 '' g ", log.split("=== Looking up sizes")[-1])  # g first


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
        assert log.rindex("=== Listing files") < log.index("=== Attempt 1")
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
    assert a["gone"] == listings.UNLISTED and all(item["done"] for item in others)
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
    assert "through the job's proxy profile" in client.get(f"/api/jobs/{job}").json()["error"]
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

    async def cut(url, start, path, root, cache):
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
