"""Downloads and files that fail: tried again, by themselves (as Settings' Retries say) or by
hand, or given up."""

from __future__ import annotations

import sqlite3
import time

import httpx2
import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.queue import progress, runs
from dlui.store import now
from tests.api.common import add, add_paused, finished
from tests.conftest import wait_job, wait_listed
from tests.support.dummy import Dummy, routes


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
