"""The queue: its order and sorts, its pause, how many download at once, and what holds it."""

from __future__ import annotations

import os
import shutil
import time
from urllib.parse import quote, unquote

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.downloaders import default_registry
from dlui.store import Job
from tests.api.common import add, names
from tests.conftest import wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy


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


def test_free_space(client, settings):
    queue = client.get("/api/state").json()["queue"]
    usage = shutil.disk_usage(settings.download_dir)
    assert 0 < queue["free"] <= queue["total"] == usage.total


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
            assert "Cannot write" in queue_state["reason"]
    finally:
        settings.download_dir.chmod(0o700)
