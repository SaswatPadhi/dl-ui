"""Listed files' sizes looked up: when, how many at once, and those a site doesn't give."""

from __future__ import annotations

import logging
import re
import time

from dlui.queue import listings
from tests.api.common import add, add_paused, held_last
from tests.conftest import wait_job, wait_listed, wait_until
from tests.support.dummy import Dummy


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
