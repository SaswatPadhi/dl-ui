"""A download's files, chosen or asked for now (⚡), as it waits, runs, is paused or is done."""

from __future__ import annotations

import asyncio
import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from dlui.downloaders import Item
from dlui.queue import listings, partials, progress, runs
from tests.api.common import add, add_paused, finished, held_last
from tests.conftest import refresh_listing, wait_job, wait_listed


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
