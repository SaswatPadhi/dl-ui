"""The running tasks: which there are, each stopped alone, and how many the navbar says."""

from __future__ import annotations

import asyncio
import itertools
import time

from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.queue.tasks import Tasks
from tests.api.common import add
from tests.conftest import wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy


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
    assert [task["what"] for task in looking["tasks"]] == ["1–2 of 10", "3–4 of 10"]
    [listing] = tree[1]["jobs"][0]["groups"]
    assert listing["kind"] == "files" and listing["tasks"][0]["what"] == ""

    stop = client.post("/api/tasks/stop", json={"job": sizes, "task": looking["tasks"][0]["id"]})
    assert stop.status_code == 200
    wait_until(lambda: [t["what"] for t in jobs()[sizes][0]["tasks"]][-1] == "5–6 of 10")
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


def test_a_sites_running_tasks_stop_at_once(client):
    """Each job of the running tasks has its site; a site's stop at once, all of them or those of a
    kind, of the profile's they go through; the others go on."""
    client.post("/api/queue/pause")  # (nothing downloads)
    far = client.post("/api/proxies", json={"name": "Far", "url": "socks5h://127.0.0.1:9"})
    assert far.status_code == 201

    def listing(url: str, proxy: str | None) -> str:
        options = {"files": "a", "list_delay": "30"}
        body = {"url": url, "tool": "dummy", "paused": True, "proxy": proxy, "options": options}
        return client.post("/api/jobs", json=body).json()[0]["id"]

    def sites() -> dict[str, tuple[str, str]]:
        tree = client.get("/api/tasks").json()
        return {j["id"]: (p["profile"], j["site"]) for p in tree for j in p["jobs"]}

    ones = [listing(f"https://a.b/{n}", "far") for n in range(2)]
    other, here = listing("https://c.d/1", "far"), listing("https://a.b/here", None)
    each = {**dict.fromkeys(ones, ("far", "a.b")), other: ("far", "c.d"), here: ("direct", "a.b")}
    wait_until(lambda: sites() == each)
    for kind in ("sizes", "files"):  # (none of the first there)
        stop = {"profile": "far", "site": "a.b", "kind": kind}
        assert client.post("/api/tasks/stop", json=stop).status_code == 200
        if kind == "sizes":
            assert sites() == each
    wait_until(lambda: sites() == {other: ("far", "c.d"), here: ("direct", "a.b")})
    assert client.post("/api/tasks/stop", json={"profile": "far", "site": "c.d"}).status_code == 200
    wait_until(lambda: sites() == {here: ("direct", "a.b")})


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
    assert tasks[second][1]["what"] == ""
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
