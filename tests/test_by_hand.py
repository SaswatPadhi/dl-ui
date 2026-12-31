"""Downloads from hosts without a plugin, done by the user by hand in dl-ui's browser, and the
plugins learned from them (queue/solving.py, queue/learned.py). The browser's container is a
stand-in (tests/support/browser.py)."""

# ruff: noqa: F811 (fixtures, imported by their names)

from __future__ import annotations

import base64
import json
import queue
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import pytest

from dlui.downloaders.auto import Preference
from dlui.downloaders.filehost import FileHost
from dlui.filehosts.hosts import PLUGINS
from tests.conftest import wait_job
from tests.support.browser import StandIn, Visit
from tests.support.servers import TEST_IP
from tests.test_inspect import PLUGIN, http, settings, until  # noqa: F401
from tests.test_takeover import phase, stuck

ID = "9k2m7x4t1q"
FREE = {"tag": "button", "says": "Free download", "names": ["#free", "button"]}


def link(file_server, id_: str = ID) -> str:
    return file_server.url(f"/page/{id_}")


def add(http, url: str, tool: str = "filehost") -> dict:
    res = http.post("/api/jobs", json={"url": url, "tool": tool})
    assert res.status_code == 201, res.text
    return res.json()[0]


def take(http, job: dict) -> dict:
    """Take a download over, once it can be, till its browser waits for the user."""
    until(http, job, lambda now: (now["solve"] or {}).get("state") == "take")
    assert http.post("/api/jobs/solve", json={"ids": [job["id"]]}).status_code == 200
    return until(http, job, lambda now: phase(now) == "stuck")


def tells(visit: Visit, *more: dict[str, Any], **press: Any) -> None:
    """What the browser records of a page and of a press on its button."""
    about = {"t": 1000, "doc": "d", "tab": 1}
    asked = {"k": "ask", "t": 900, "id": "1", "tab": 1, "type": "main_frame", "method": "GET"}
    up = [{"n": 1, "size": [90, 30], "over": False}]
    for seen in (
        {**asked, "url": visit.order["link"]},
        {**about, "k": "page", "url": visit.order["link"]},
        {**about, "k": "look", "on": [1], "fresh": {"1": FREE}},
        *more,
        {**about, "t": 9000, "k": "press", "n": 1, "el": FREE, "button": True, "picture": False}
        | {"by": [{"press": "#free"}], "up": up, **press},
    ):
        visit.say("seen", seen=seen)


def gets(file_server, *more: dict[str, Any], **press: Any) -> Callable[[Visit], None]:
    """The user gets the file, with one press."""
    file = file_server.url("/files/a.rar?size=5000")

    def script(visit: Visit) -> None:
        tells(visit, *more, **press)
        asked = {"k": "ask", "t": 9100, "id": "2", "tab": 1, "type": "main_frame", "method": "GET"}
        visit.say("seen", seen={**asked, "url": file, "from": visit.order["link"]})
        visit.leads_to(file)

    return script


def plugin(http, job: dict) -> dict:
    res = http.get(f"/api/jobs/{job['id']}/plugin")
    assert res.status_code == 200, res.text
    return res.json()


def test_a_page_that_no_tool_can_download_is_the_users_to_do_by_hand(http, settings, file_server):
    """Auto's last resort: nothing's opened till they take it over. Its browser has no plugin, and
    is theirs from the start; the file that they get to is downloaded, and its plugin learned."""
    opened: list[dict] = []

    def script(visit: Visit) -> None:
        opened.append(visit.order)
        gets(file_server)(visit)

    with StandIn(settings.browser_dir, script):
        job = add(http, file_server.url(f"/page?f={ID}"), "auto")
        now = until(http, job, lambda now: now["tool"] == "filehost" and now["solve"], timeout=60)
        assert (now["status"], now["error"], now["attempts"]) == ("queued", None, 0)
        said = {"state": "take", "host": "127.0.0.1", "by_hand": True}
        assert until(http, job, lambda now: now["solve"] == said)["learned"] is False
        assert opened == []
        http.post("/api/jobs/solve", json={"ids": [job["id"]]})
        done = wait_job(http, job["id"])
    assert done["status"] == "completed" and done["learned"] is True
    assert opened[0]["link"] == job["url"] and opened[0]["plugin"] is None


@pytest.mark.parametrize(
    "why", ["no such page", "a tool's site", "the user's word", "an old browser"]
)
def test_a_link_thats_not_to_be_done_by_hand_fails_as_ever(
    http, settings, registry, file_server, monkeypatch, why
):
    if why == "a tool's site":
        monkeypatch.setattr(registry.get("ytdlp"), "knows_site", lambda url: True)
    if why == "the user's word":
        monkeypatch.setattr(registry, "preference", Preference(exceptions={"127.0.0.1": "ytdlp"}))
    old = {"version": "1.1"} if why == "an old browser" else {}
    with StandIn(settings.browser_dir, lambda visit: None, **old) as stand:
        url = file_server.url("/nothing" if why == "no such page" else "/page")
        done = wait_job(http, add(http, url, "auto")["id"], timeout=60)
        assert done["status"] == "failed" and done["tool"] != "filehost"
        res = http.post("/api/jobs", json={"url": url, "tool": "filehost"})
        assert res.status_code == (422 if old else 201), res.text
    assert stand.seen == []


@pytest.mark.parametrize(
    ("path", "name"),
    [
        (f"/f/{ID}/Night.Sky.mkv.html", "Night.Sky.mkv"),
        (f"/f/{ID}/a%20b.part1.rar?x=1", "a b.part1.rar"),
        (f"/f/{ID}", None),
        ("/download.php?f=a.rar", None),
        ("/page.html", None),
    ],
)
def test_its_named_by_its_link_till_its_file_comes(path, name):
    assert FileHost().initial_title(f"https://vault.example{path}", {}) == name


def test_what_was_learned_is_used_once_its_merged(http, settings, file_server):
    """Its text is as it was looked through, or it isn't saved. Then the host's other downloads go
    by it, and what they taught too, which is the same, isn't there to look through any more."""
    with StandIn(settings.browser_dir, gets(file_server)):
        jobs = [add(http, link(file_server, id_)) for id_ in (ID, "5h8j2k9m3n")]
        waits = add(http, link(file_server, "7p4q6r1s8t"))
        for job in jobs:
            http.post("/api/jobs/solve", json={"ids": [job["id"]]})
            assert wait_job(http, job["id"])["learned"] is True
        made = plugin(http, jobs[0])
        assert (made["plugin"], made["new"], made["added"]) == ("127.json", True, [])
        given = json.loads(made["text"])
        assert given["steps"] == [{"name": "free download", "press": "#free"}]
        assert {"line": 3, "about": "link", "text": "From the link you added"} in made["notes"]
        path, to = settings.config_dir / PLUGINS / "127.json", f"/api/jobs/{jobs[0]['id']}/plugin"
        assert http.post(to, json={"text": made["text"] + " "}).status_code == 409
        assert not path.exists()
        assert http.post(to, json={"text": made["text"]}).status_code == 204
        assert path.read_text() == made["text"]
        said = until(http, waits, lambda now: now["solve"] is None or "by_hand" not in now["solve"])
        assert said["solve"] is None or said["solve"]["host"] == "127"
        for job in jobs:
            assert until(http, job, lambda now: not now["learned"])
            assert http.get(f"/api/jobs/{job['id']}/plugin").status_code == 404
            assert http.get(f"/api/jobs/{job['id']}/recording").status_code == 404


def test_what_a_page_means_ends_it_and_is_learned(http, settings, file_server):
    """As the user says it does: the sentence they tapped is asked for, and how long it says is
    waited for. It's in the plugin too, once there's one for its host, whichever download that's
    from; and one that's said of a removed file fails its download at once."""
    asked: queue.Queue[dict] = queue.Queue()
    says: list[str | None] = [None, "You have to wait 1 hour, 30 minutes", "File was removed"]

    def script(visit: Visit) -> None:
        if not says:
            return gets(file_server)(visit)
        while says:
            asked.put(visit.heard("read"))
            if text := says.pop(0):
                visit.say("read", text=text)
                visit.heard("end")
                return None
            visit.say("read", text=None)
        return None

    def means(job: dict, what: str) -> int:
        spot = {"means": what, "x": 300, "y": 200}
        return http.post(f"/api/jobs/{job['id']}/screen/meaning", json=spot).status_code

    with StandIn(settings.browser_dir, script):
        limited, gone = add(http, link(file_server)), add(http, link(file_server, "5h8j2k9m3n"))
        take(http, limited)
        assert means(limited, "limit") == 422  # (no text there)
        assert means(limited, "limit") == 204
        assert [(one["x"], one["y"]) for one in (asked.get(), asked.get())] == [(300, 200)] * 2
        now = until(http, limited, lambda now: (now["solve"] or {}).get("state") == "wait")
        left = datetime.fromisoformat(now["solve"]["until"]) - datetime.now(UTC)
        assert 5300 < left.total_seconds() <= 5400 and now["learned"] is False
        assert means(limited, "limit") == 409  # (its browser's closed)
        http.post(f"/api/jobs/{gone['id']}/next")  # (not to wait with it, through the same address)
        take(http, gone)
        assert means(gone, "gone") == 204
        failed = wait_job(http, gone["id"])
        assert (failed["status"], failed["error"]) == ("failed", "127.0.0.1: File was removed")
        http.post(f"/api/jobs/{limited['id']}/next")
        until(http, limited, lambda now: (now["solve"] or {}).get("state") == "take")
        http.post("/api/jobs/solve", json={"ids": [limited["id"]]})
        assert wait_job(http, limited["id"])["status"] == "completed"
    assert [step["name"] for step in json.loads(plugin(http, limited)["text"])["steps"]] == [
        *("download limit", "file removed", "free download")
    ]


def test_a_closed_pop_up_is_opened_after_all(http, settings, file_server):
    opened: queue.Queue[dict] = queue.Queue()

    def script(visit: Visit) -> None:
        for n in (1, 2):
            visit.say("seen", seen={"k": "ad", "t": n, "url": f"https://a{n}.ads.test/{n}"})
        opened.put(visit.heard("open"))
        gets(file_server)(visit)

    with StandIn(settings.browser_dir, script):
        take(http, job := add(http, link(file_server)))
        now = until(http, job, lambda now: now["solve"]["popups"] == [["ads.test", 2]])
        assert now["solve"]["by_hand"] is True
        to = f"/api/jobs/{job['id']}/screen/popup"
        assert http.post(to, json={"site": "other.test"}).status_code == 404
        assert http.post(to, json={"site": "ads.test"}).status_code == 204
        assert opened.get(timeout=10)["link"] == "https://a2.ads.test/2"
        assert wait_job(http, job["id"])["status"] == "completed"


def test_left_alone_it_can_be_taken_over_again(http, settings, file_server, monkeypatch):
    """Its browser closes, once it has waited: that's no failed try."""
    monkeypatch.setattr(FileHost, "waits", staticmethod(lambda options: 1))
    closed = threading.Event()

    def script(visit: Visit) -> None:
        if closed.is_set():
            return gets(file_server)(visit)
        try:
            visit.heard("end")
        finally:
            closed.set()

    with StandIn(settings.browser_dir, script):
        job = add(http, link(file_server))
        for _ in range(2):
            now = until(http, job, lambda now: (now["solve"] or {}).get("state") == "take")
            assert (now["status"], now["attempts"], now["error"]) == ("queued", 0, None)
            http.post("/api/jobs/solve", json={"ids": [job["id"]]})
            assert closed.wait(20)
        assert wait_job(http, job["id"])["status"] == "completed"


@pytest.mark.parametrize("known", [False, True])
def test_a_plugin_that_got_stuck_is_added_to(http, settings, file_server, known):
    """With what the user did, but what it has already. Ignored, it's as it was."""
    path = settings.config_dir / PLUGINS / "stand.json"
    text = json.dumps(PLUGIN, indent=2)
    path.write_text(text)

    def script(visit: Visit) -> None:
        stuck(visit)
        gets(file_server, known="free" if known else None)(visit)

    with StandIn(settings.browser_dir, script):
        job = add(http, file_server.url("/stand/a/a.rar.html"))
        done = wait_job(http, job["id"])
    assert (done["status"], done["learned"]) == ("completed", not known)
    if known:
        return
    made = plugin(http, job)
    assert (made["plugin"], made["new"]) == ("stand.json", False)
    lines = made["text"].split("\n")
    assert [json.loads(lines[n - 1]) for n in made["added"]] == [
        {"name": "free download", "press": "#free"}
    ]
    assert http.delete(f"/api/jobs/{job['id']}/plugin").status_code == 204
    assert http.get(f"/api/jobs/{job['id']}").json()["learned"] is False
    assert path.read_text() == text


def test_its_recording_can_be_had_without_what_is_the_users(http, settings, file_server):
    """The exit's address, and what they typed, by whichever keys."""

    def script(visit: Visit) -> None:
        for _ in range(6):
            visit.told.get(timeout=20)
        page = f"Hi me@mail.example, secret, from {TEST_IP}".encode()
        body = {"k": "body", "t": 950, "id": "1", "body": base64.b64encode(page).decode()}
        gets(file_server, body)(visit)

    with StandIn(settings.browser_dir, script):
        take(http, job := add(http, link(file_server)))
        did = [{"text": "me@mail.exampel"}, {"key": "Backspace"}, {"key": "Backspace"}]
        did += [{"text": "le"}, {"key": "Tab"}, {"text": "secret"}]
        res = http.post(f"/api/jobs/{job['id']}/screen", json={"did": did})
        assert res.status_code == 204, res.text
        assert wait_job(http, job["id"])["learned"] is True
    res = http.get(f"/api/jobs/{job['id']}/recording")
    assert res.headers["content-disposition"] == 'attachment; filename="127.0.0.1.har"'
    entries = res.json()["log"]["entries"]
    assert urlsplit(entries[0]["request"]["url"]).path == f"/page/{ID}"
    assert entries[0]["response"]["content"]["text"] == "Hi ***, ***, from ***"
