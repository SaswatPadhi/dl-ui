"""Downloads from hosts without a plugin, done by the user by hand in dl-ui's browser, and the
plugins learned from them (queue/solving.py, queue/learned.py). The browser's container is a
stand-in (tests/support/browser.py)."""

# ruff: noqa: F811 (fixtures, imported by their names)

from __future__ import annotations

import base64
import gzip
import json
import queue
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from urllib.parse import urlsplit

import httpx2
import pytest

from dlui.disk.temporaries import CHOICES
from dlui.downloaders.auto import Preference
from dlui.downloaders.filehost import FileHost
from dlui.filehosts.hosts import BIGGEST, PLUGINS
from dlui.queue import learned
from dlui.queue.solving import Solving
from tests.conftest import wait_job
from tests.support.browser import StandIn, Visit
from tests.support.recorded import Told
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


def by_hand(http, job: dict) -> dict:
    """Have a download's browser opened, and what's done in it done, till it's over."""
    until(http, job, lambda now: (now["solve"] or {}).get("state") == "take")
    assert http.post("/api/jobs/solve", json={"ids": [job["id"]]}).status_code == 200
    return wait_job(http, job["id"])


def tells(visit: Visit, *more: dict[str, Any], **press: Any) -> None:
    """What the browser records of a page and of a press on its button."""
    about = {"t": 1000, "doc": "d", "tab": 1}
    asked = {"k": "ask", "t": 900, "id": "1", "tab": 1, "type": "main_frame", "method": "GET"}
    up = [{"n": 1, "size": [90, 30], "over": False}]
    nodes = {"1": [2, "button", {"id": "free"}], "2": [0, "body", {}]}
    for seen in (
        {**asked, "url": visit.order["link"]},
        {**about, "k": "page", "url": visit.order["link"]},
        {**about, "k": "look", "on": [1], "fresh": {"1": FREE}, "nodes": nodes},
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


def goes_by(file_server, visit: Visit, *names: str) -> None:
    """A page is gone through by these buttons, each of which has the next in its place, up to the
    file."""
    file, told = file_server.url("/files/a.rar?size=5000"), Told(visit.order["link"])
    told.page(told.recording.link, **{names[0]: names[0]})
    for name, after in pairwise([*names, None]):
        told.press(name)
        if after:
            told.shows(500, gone=name, **{after: after})
    told.ask(file)
    for seen in told.recording.kept()["seen"]:
        visit.say("seen", seen=seen)
    visit.leads_to(file)


def review(http, job: dict) -> dict:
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
        made = review(http, jobs[0])
        assert (made["plugin"], made["new"], made["added"]) == ("127.json", True, [])
        given = json.loads(made["text"])
        assert given["steps"] == [{"name": "free download", "press": "#free"}]
        assert {"line": 3, "about": "link", "text": "From the added link"} in made["notes"]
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
    """As the user says it does: what's at the place they tapped is asked for, and how long it says
    is waited for; or it's what the browser took for a limit by itself. It's in the plugin too, once
    there's one for its host, whichever download that's from: where it was, and its words. One
    that's said of a removed file fails its download at once."""
    asked: queue.Queue[dict] = queue.Queue()
    limit = {"text": "You have to wait 1 hour, 30 minutes", "seconds": 5400, "by": "#sorry"}
    removed = {"text": "File was removed", "seconds": None, "by": "p.err"}
    says: list[dict | None] = [None, {**limit, "box": [280, 190, 200, 40]}, removed]

    def script(visit: Visit) -> None:
        if not says:
            return gets(file_server)(visit)
        while says:
            asked.put(visit.heard("read"))
            visit.say("read", found=(found := says.pop(0)))
            if found:
                visit.heard("end")
                return None
        return None

    def select(job: dict) -> Any:
        return http.post(f"/api/jobs/{job['id']}/screen/select", json={"x": 300, "y": 200})

    def mark(job: dict, kind: str, **more: Any) -> int:
        to = f"/api/jobs/{job['id']}/screen/mark"
        return http.post(to, json={"as": kind, **more}).status_code

    with StandIn(settings.browser_dir, script):
        limited, gone = add(http, link(file_server)), add(http, link(file_server, "5h8j2k9m3n"))
        take(http, limited)
        assert mark(limited, "limit") == 409  # (nothing's selected)
        assert select(limited).status_code == 422  # (nothing's there)
        there = {"box": [280, 190, 200, 40], "text": limit["text"], "seconds": 5400}
        assert select(limited).json() == there
        assert mark(limited, "limit", found=True) == 409  # (the browser took nothing for one)
        assert mark(limited, "limit") == 204
        assert [(one["x"], one["y"]) for one in (asked.get(), asked.get())] == [(300, 200)] * 2
        now = until(http, limited, lambda now: (now["solve"] or {}).get("state") == "wait")
        left = datetime.fromisoformat(now["solve"]["until"]) - datetime.now(UTC)
        assert 5300 < left.total_seconds() <= 5400 and now["learned"] is False
        assert mark(limited, "limit") == 409  # (its browser's closed)
        http.post(f"/api/jobs/{gone['id']}/next")  # (not to wait with it, through the same address)
        take(http, gone)
        assert select(gone).status_code == 200 and mark(gone, "count") == 422  # (no time there)
        assert mark(gone, "gone") == 204
        failed = wait_job(http, gone["id"])
        assert (failed["status"], failed["error"]) == ("failed", "127.0.0.1: File was removed")
        http.post(f"/api/jobs/{limited['id']}/next")
        until(http, limited, lambda now: (now["solve"] or {}).get("state") == "take")
        http.post("/api/jobs/solve", json={"ids": [limited["id"]]})
        assert wait_job(http, limited["id"])["status"] == "completed"
    assert json.loads(review(http, limited)["text"])["steps"] == [
        {"name": "download limit", "limit": "You have to wait", "in": "#sorry"},
        {"name": "file removed", "gone": "File was removed", "in": "p.err"},
        {"name": "free download", "press": "#free"},
    ]


def test_what_the_browser_takes_for_a_limit_is_one_once_the_user_says_so(
    http, settings, file_server
):
    """A page that watches is told of it, as it is on the screen; and a countdown they mark is the
    browser's to record."""
    limit = {"text": "Next download in 2 hours", "seconds": 7200, "by": "#next"}
    gone = {"text": "No such file", "seconds": None, "by": "h2"}
    marked: queue.Queue[dict] = queue.Queue()

    def script(visit: Visit) -> None:
        visit.say("read", found=None)  # (nobody asked)
        found = [{"as": "gone", **gone}, {"as": "limit", **limit, "box": [5, 5, 90, 9]}]
        visit.say("marks", marks=[*found, {"as": "?"}, 1])
        visit.heard("read")
        visit.say("read", found={"text": "42", "seconds": None, "by": "#left"})
        marked.put(visit.heard("mark"))
        page = {"k": "page", "t": 1, "doc": "b", "tab": 1, "url": visit.order["link"]}
        visit.say("seen", seen=page)
        visit.say("fields", boxes=[[1, 1, 9, 9]])  # (by when dl-ui knows)
        visit.heard("end")

    with StandIn(settings.browser_dir, script):
        take(http, job := add(http, link(file_server)))
        until(http, job, lambda now: now["solve"]["phase"] == "stuck")
        to = f"/api/jobs/{job['id']}/screen"
        with http.stream("GET", f"{to}?fields=true", timeout=10) as screen:  # (as it joins)
            told = b""
            for part in screen.iter_raw():
                if b"]" in (told := told + part):
                    break
        assert told[:1] == b"M" and int.from_bytes(told[1:5], "little") == len(told) - 5
        assert json.loads(told[5:]) == [
            {"as": "gone", "box": None, "text": "No such file", "seconds": None},
            {"as": "limit", "box": [5, 5, 90, 9], "text": limit["text"], "seconds": 7200},
        ]
        assert http.post(f"{to}/select", json={"x": 1, "y": 1}).json()["text"] == "42"
        assert http.post(f"{to}/mark", json={"as": "count"}).status_code == 204
        assert marked.get(timeout=10)["as"] == "count"
        with http.stream("GET", f"{to}?fields=true", timeout=10) as screen:
            assert any(b"T\x01" in part for part in screen.iter_raw())
        assert http.post(f"{to}/mark", json={"as": "count"}).status_code == 409  # (another page)
        assert http.post(f"{to}/mark", json={"as": "limit", "found": True}).status_code == 204
        now = until(http, job, lambda now: (now["solve"] or {}).get("state") == "wait")
        left = datetime.fromisoformat(now["solve"]["until"]) - datetime.now(UTC)
        assert 7100 < left.total_seconds() <= 7200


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
    monkeypatch.setattr(Solving, "_waits", lambda self, run: 1)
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


@pytest.mark.parametrize(
    ("pressed", "why", "lacks"),
    [
        ((), "no plugin step matched this page", "Buttons not found: “Free download”, “Get link”"),
        (("free",), "no plugin step matched this page", "Button not found: “Get link”"),
        (("free", "link"), "no plugin step matched this page", "Download link not found"),
        ((), "free: another element covers it", "Button covered: “Free download”"),
        ((), "SyntaxError: '#' is not a valid selector", None),
    ],
)
def test_a_stuck_plugin_says_which_button_it_lacks(
    http, settings, file_server, pressed, why, lacks
):
    """Each by its words, or its name, where a pattern has them; none that it has pressed."""
    steps = [
        {"name": "link", "press": "a", "says": r"^Get\b.*link"} | {"name": "get link"},
        {"name": "free", "press": "button", "says": "^Free download"},
    ]
    plugin = {**PLUGIN, "steps": [{"gone": "Not here"}, *steps]}
    (settings.config_dir / PLUGINS / "stand.json").write_text(json.dumps(plugin))
    names = {"free": "free", "link": "get link"}

    def script(visit: Visit) -> None:
        for step in pressed:
            visit.say("pressed", step=names[step])
        visit.say("stuck", why=why, page=None, picture=None, html=None)
        visit.heard("end")

    with StandIn(settings.browser_dir, script):
        job = add(http, file_server.url("/stand/a/a.rar.html"))
        now = until(http, job, lambda now: phase(now) == "stuck")
        assert now["solve"]["lacks"] == lacks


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
    made = review(http, job)
    assert (made["plugin"], made["new"]) == ("stand.json", False)
    lines = made["text"].split("\n")
    assert [json.loads(lines[n - 1]) for n in made["added"]] == [
        {"name": "free download", "press": "#free"}
    ]
    assert http.delete(f"/api/jobs/{job['id']}/plugin").status_code == 204
    assert http.get(f"/api/jobs/{job['id']}").json()["learned"] is False
    assert path.read_text() == text
    assert not [*(settings.config_dir / "file-host/recordings").glob("*/*")]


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


# --- the recording's parts, and those that are saved ----------------------------------------------


def says(http, job: dict, part: int | None, tag: str) -> httpx2.Response:
    return http.put(f"/api/jobs/{job['id']}/plugin", json={"part": part, "tag": tag})


def test_what_a_part_of_the_recording_was_is_the_users_to_say(http, settings, file_server):
    """The plugin's made anew with it, and tried on the recording; it's kept, till it's said to be
    what it was taken for."""
    with StandIn(settings.browser_dir, lambda visit: goes_by(file_server, visit, "more", "free")):
        by_hand(http, job := add(http, link(file_server)))
    made = review(http, job)
    ends = [(part["id"], part["kind"], part["says"], part["tag"]) for part in made["parts"]]
    more, free = ends[0][0], ends[1][0]
    file = [None, "file", "a.rar", "file"]
    assert [*map(list, ends)] == [
        *([more, "press", "“more”", "step"], [free, "press", "“free”", "step"], file)
    ]
    works = {"stop": None, "where": None, "why": None, "unsure": False}
    assert (made["check"], made["saved"]) == (works, [])
    for part, tag in ((99, "out"), (more, "count"), (more, "file"), (None, "out")):
        assert says(http, job, part, tag).status_code == 422
    res = says(http, job, more, "out")
    assert res.status_code == 200, res.text
    now = res.json()
    assert [step["name"] for step in json.loads(now["text"])["steps"]] == ["free"]
    why = "Appears only after “more”"
    assert now["check"] == {**works, "stop": free, "where": "“free”", "why": why}
    assert review(http, job) == now
    assert says(http, job, more, "step").json() == made
    kept = json.loads((settings.jobs_dir / job["id"] / "plugin.json").read_text())
    assert kept["tags"] == {}


def test_what_is_said_as_its_plugin_goes_brings_nothing_back(
    http, settings, file_server, monkeypatch
):
    """The user ignores it in one window as another has said what a part of it was."""
    with StandIn(settings.browser_dir, gets(file_server)):
        by_hand(http, job := add(http, link(file_server)))
    part = review(http, job)["parts"][0]["id"]
    began, goes_on, tagged = threading.Event(), threading.Event(), learned._tagged

    def slowly(*args: Any) -> dict[int, str]:
        began.set()
        assert goes_on.wait(10)
        return tagged(*args)

    monkeypatch.setattr(learned, "_tagged", slowly)
    plugin = f"/api/jobs/{job['id']}/plugin"
    with ThreadPoolExecutor() as at_once:
        said = at_once.submit(http.put, plugin, json={"part": part, "tag": "out"})
        assert began.wait(10)
        gone = at_once.submit(http.delete, plugin)
        time.sleep(0.3)  # (it's been asked for: done only after the other)
        goes_on.set()
        assert (said.result().status_code, gone.result().status_code) == (200, 204)
    assert [path.name for path in (settings.jobs_dir / job["id"]).glob("*plugin*")] == []
    assert http.get(plugin).status_code == 404


def test_all_thats_new_may_be_left_out(http, settings, file_server):
    path = settings.config_dir / PLUGINS / "stand.json"

    def script(visit: Visit) -> None:
        stuck(visit)
        gets(file_server)(visit)

    with StandIn(settings.browser_dir, script):
        job = add(http, file_server.url("/stand/a/a.rar.html"))
        wait_job(http, job["id"])
    part = review(http, job)["parts"][0]["id"]
    now = says(http, job, part, "out").json()
    assert (now["text"], now["added"], now["check"]["stop"]) == (path.read_text(), [], part)
    assert review(http, job) == now
    assert len(json.loads(says(http, job, part, "step").json()["text"])["steps"]) == 2


@pytest.mark.parametrize("how", ["merged", "edited", "ignored"])
def test_a_plugins_recording_is_saved_for_the_next_time_its_edited(
    http, settings, file_server, how
):
    """Without what tells the file: once it's merged, or saved as edited. The plugin's tried on it
    as it's written; and it can be deleted."""
    with StandIn(settings.browser_dir, gets(file_server)):
        by_hand(http, job := add(http, link(file_server)))
    to, text = f"/api/jobs/{job['id']}/plugin", review(http, job)["text"]
    if how == "merged":
        assert http.post(to, json={"text": text}).status_code == 204
    elif how == "edited":
        plugin = "/api/tools/filehost/plugins/127.json"
        assert http.put(plugin, json={"text": text.replace("free d", "Free d")}).status_code == 200
        assert http.delete(f"{to}?merged=true").status_code == 204
    else:
        assert http.delete(to).status_code == 204
    files = [*(settings.config_dir / "file-host/recordings").glob("*/*")]
    assert len(files) == (how != "ignored")
    if how == "ignored":
        return
    saved = gzip.decompress(files[0].read_bytes()).decode()
    assert files[0].parent.name == "127" and ID not in saved and "Free download" in saved
    tried = "/api/plugins/127/check"
    (one,) = http.post(tried, json={"text": text}).json()
    assert (one["host"], one["why"]) == ("127", None)
    assert datetime.now(UTC) - datetime.fromisoformat(one["at"]) < timedelta(minutes=5)
    (other,) = http.post(tried, json={"text": text.replace("#free", "#paid")}).json()
    assert (other["where"], other["name"]) == ("“Free download”", one["name"])
    others = json.dumps({**json.loads(text), "links": "^https://other/(?<id>.+)"})
    (other,) = http.post(tried, json={"text": others}).json()
    assert other["why"] == "“links” does not match this link"
    big = json.dumps({**json.loads(text), "notes": "n" * BIGGEST})
    bad_schema = json.dumps({**json.loads(text), "unknown_key": 1}, indent=2)
    bad_step = json.dumps({**json.loads(text), "steps": [{"press": "div >"}]}, indent=2)
    for wrong in ("{", big, bad_schema, bad_step):
        assert http.post(tried, json={"text": wrong}).status_code == 422
    answer = http.post(tried, json={"text": bad_schema}).json()["detail"]
    assert "unknown keys: unknown_key" in answer and re.search(r"\(line \d+\)$", answer)
    # None but a host's own, by its name; nor one that isn't what it was, or is far too big
    outside = settings.config_dir / "file-host/x.json.gz"
    outside.write_bytes(files[0].read_bytes())
    assert http.post("/api/plugins/%2e%2e/check", json={"text": text}).status_code == 422
    huge = json.dumps({**json.loads(saved), "more": "n" * learned.BIGGEST}).encode()
    for n, wrong in enumerate((files[0].read_bytes()[:-20], gzip.compress(huge))):
        (files[0].parent / f"{n}.json.gz").write_bytes(wrong)
    assert http.post(tried, json={"text": text}).json() == [one]
    gone = f"/api/plugins/127/recordings/{one['name']}"
    assert http.delete(gone.replace("127/", "128/")).status_code == 404
    assert [http.delete(gone).status_code for _ in range(2)] == [204, 404]
    assert http.post(tried, json={"text": text}).json() == []


def test_a_run_that_took_a_new_route_is_saved(http, settings, file_server, monkeypatch):
    """One of each: that a plugin gets through by itself, by other buttons than in any that are.
    Of too many, the oldest go. A plugin's tried on those of the hosts that are like it, too."""
    monkeypatch.setitem(CHOICES, "recordings", (2,))
    assert http.put("/api/settings", json={"keep": {"recordings": 2}}).status_code == 200
    folder = settings.config_dir / PLUGINS
    steps = [{"name": name, "press": f"#{name}"} for name in ("free", "more", "code")]
    given = {**PLUGIN, "steps": steps, "file": ["/files/"]}
    (folder / "stand.json").write_text(text := json.dumps(given))
    like = {"like": "stand", "name": "Like", "links": "/like/", "pages": "/like/"}
    (folder / "like.json").write_text(json.dumps(like))
    ways = [
        *(("free",), ("free",), ("more", "free"), ("other",), ("more", "free")),
        *(("code", "free"), ("more", "free")),
    ]
    left = iter(ways)
    saved = settings.config_dir / "file-host/recordings/stand"
    seen: list[set[str]] = [set()]
    with StandIn(settings.browser_dir, lambda visit: goes_by(file_server, visit, *next(left))):
        for n in range(len(ways)):
            job = add(http, file_server.url(f"/stand/{n}/a{n}.rar.html"))
            assert wait_job(http, job["id"])["learned"] is False
            seen.append({path.name for path in saved.glob("*")})
        left = iter([("free",)])
        wait_job(http, add(http, file_server.url("/like/a"))["id"])
    new = [len(now - before) for before, now in pairwise(seen)]
    assert new == [1, 0, 1, 0, 0, 1, 0] and len(seen[-1]) == 2 and not seen[1] & seen[-1]
    tried = http.post("/api/plugins/stand/check", json={"text": text}).json()
    assert [(one["host"], one["why"]) for one in tried] == [
        *(("like", None), ("stand", None), ("stand", None))
    ]


def counted(file_server, visit: Visit) -> None:
    """A plugin gets through by itself: a button that starts a countdown, then the file."""
    file, told = file_server.url("/files/a.rar?size=5000"), Told(visit.order["link"])
    told.page(told.recording.link, free="Free download")
    told.press("free", known="free")
    told.counts(30)
    told.t += 30_000
    told.ask(file)
    for seen in told.recording.kept()["seen"]:
        visit.say("seen", seen=seen)
    visit.leads_to(file)


def test_a_plugin_that_works_could_be_better(http, settings, file_server):
    """What its run showed is the user's to look through: one download of a host's has it at a time.
    Merged, it's the host's plugin; ignored, it isn't said again."""
    path = settings.config_dir / PLUGINS / "stand.json"
    free = {"name": "free", "press": "#free"}
    old = json.dumps({**PLUGIN, "file": ["/files/"], "steps": [{**free, "wait": "x"}]})
    path.write_text(old)

    def done(n: int) -> dict:
        job = wait_job(http, add(http, file_server.url(f"/stand/{n}/a{n}.rar.html"))["id"])
        assert job["learned"] is job["improves"]
        return job

    with StandIn(settings.browser_dir, lambda visit: counted(file_server, visit)):
        first = done(1)
        assert first["improves"] and not done(2)["improves"]
        made = review(http, first)
        assert (made["plugin"], made["new"], made["improves"]) == ("stand.json", False, True)
        assert made["check"]["why"] is None and made["better"] == ["wait"]
        merge = http.post(f"/api/jobs/{first['id']}/plugin", json={"text": made["text"]})
        assert merge.status_code == 204
        wait = {"name": "countdown", "wait": r"^\d+$", "in": "#left"}
        assert json.loads(path.read_text())["steps"] == [wait, free]
        assert not done(3)["improves"]
        path.write_text(old)
        fourth = done(4)
        assert fourth["improves"]
        assert http.delete(f"/api/jobs/{fourth['id']}/plugin").status_code == 204
        assert path.read_text() == old and not done(5)["improves"]
        assert not http.get(f"/api/jobs/{fourth['id']}").json()["learned"]


def test_how_a_run_ended_could_be_told_better(http, settings, file_server):
    """By a limit that its plugin looked for on the whole page. The download waits as it says; what
    its next run shows goes with that."""
    path = settings.config_dir / PLUGINS / "stand.json"
    later = {"name": "later", "limit": r"Wait (\d+) s"}
    steps = [later, {"name": "free", "press": "#free", "wait": "x"}]
    path.write_text(json.dumps({**PLUGIN, "file": ["/files/"], "steps": steps}))
    left = iter([True, False])

    def script(visit: Visit) -> None:
        if next(left):
            visit.ends("limit", text="Wait 1 s", seconds=1, by="#sorry")
        else:
            counted(file_server, visit)

    with StandIn(settings.browser_dir, script):
        job = add(http, file_server.url("/stand/1/a.rar.html"))
        until(http, job, lambda now: now["improves"])
        assert review(http, job)["better"] == ["limit"]
        assert wait_job(http, job["id"])["improves"]
        made = review(http, job)
        assert made["better"] == ["wait", "limit"] and made["parts"]
        first = json.loads(made["text"])["steps"][0]
        assert first == {"name": "later", "limit": "Wait", "in": "#sorry"}


def test_a_host_that_sent_no_part_of_a_file_could_say_so(http, settings, file_server, monkeypatch):
    """Known only as its file comes: its plugin gets it then."""
    path = settings.config_dir / PLUGINS / "stand.json"
    path.write_text(json.dumps({**PLUGIN, "file": ["/files/"]}))
    begins = FileHost._begins
    monkeypatch.setattr(
        FileHost,
        "_begins",
        lambda self, said, *rest: begins(self, {**said, "refused": True}, *rest),
    )

    def script(visit: Visit) -> None:
        visit.leads_to(file_server.url("/files/a.rar?size=5000"))

    with StandIn(settings.browser_dir, script):
        job = wait_job(http, add(http, file_server.url("/stand/1/a.rar.html"))["id"])
        assert job["status"] == "completed" and job["improves"]
        made = review(http, job)
        assert made["better"] == ["no_resume"] and made["check"] is None and made["parts"] == []
        assert json.loads(made["text"])["no_resume"] is True
