"""A file host's browser that its plugin gets stuck in (queue/solving.py): it waits for the user to
take it over, as long as its download's option has it (Wait if stuck), their hand going to it, and
closes once it has waited, as it would have failed. The browser's container is a stand-in
(tests/support/browser.py)."""

from __future__ import annotations

import base64
import io
import queue
import threading
import time
import zipfile

from dlui.downloaders.filehost import FileHost
from dlui.filehosts.browser import boxes
from dlui.queue import solving
from tests.support.browser import Over, StandIn, Visit
from tests.support.servers import picture
from tests.test_inspect import Page, add, http, settings, until, watchable  # noqa: F401

PICTURE = base64.b64encode(picture("white", (64, 32))).decode()
WHY = "free: another element covers it"


def stuck(visit: Visit) -> None:
    """Its plugin's stuck: how it is, as it would be of its failure."""
    page = {"address": visit.order["link"], "title": "a.rar", "status": 200}
    visit.say("stuck", why=WHY, page=page, picture=PICTURE, html="<p>A wall</p>")


def held(visit: Visit) -> None:
    """Stuck, and held till dl-ui ends it, whatever's done to it meanwhile."""
    stuck(visit)
    while visit.told.get(timeout=30)["do"] != "end":
        pass
    raise Over


def phase(now: dict) -> str | None:
    return (now["solve"] or {}).get("phase")


def test_a_stuck_browser_waits_for_the_user_whose_hand_goes_to_it(
    http,  # noqa: F811
    settings,  # noqa: F811
    file_server,
    monkeypatch,
):
    """Its card says so, and how long it waits (5 min at first); what they do is sent on in its
    order, after its request is answered (at once); where its page's text fields are goes to the
    pages that asked; its file's request ends it, as ever."""
    monkeypatch.setattr(solving, "PAUSE", 2.0)  # (as long as its gap is)
    did: queue.Queue[dict] = queue.Queue()
    go = threading.Event()

    def script(visit: Visit) -> None:
        stuck(visit)
        for do in ("mouse", "mouse", "wheel", "key", "type"):
            did.put(visit.heard(do))
        visit.say("fields", boxes=[[10, 20, 300, 30], [1, 2, 3], [-1, 0, 5, 5], [7, 8, 9, 0]])
        go.wait(20)
        visit.leads_to(file_server.url("/files/a.rar?size=5000"))

    with StandIn(settings.browser_dir, script) as container:
        job = add(http, file_server)
        now = until(http, job, lambda now: phase(now) == "stuck")
        assert container.seen[0].order["hold"] is True
        assert (now["solve"]["of"], now["status"]) == (300, "running")
        assert 295 <= now["solve"]["left"] <= 300
        with Page(http, job, fields=True):  # (while it's taken over, it doesn't close)
            until(http, job, lambda now: now["solve"]["left"] is None)
        until(http, job, lambda now: now["solve"]["left"])
        with Page(http, job, fields=True) as page, Page(http, job) as other:
            hand = [
                {"mouse": [10, 20, True, 0]},
                {"mouse": [12.5, 20, False, 900]},
                {"wheel": [10, 20, 3, -1]},
                {"key": "a", "ctrl": True},
                {"text": "7Kq\n"},
            ]
            asked = time.monotonic()
            answer = http.post(f"/api/jobs/{job['id']}/screen", json={"did": hand})
            assert answer.status_code == 204, answer.text
            assert time.monotonic() - asked < 0.5  # (before its hand has been played)
            heard = [did.get(timeout=10) for _ in range(5)]
            assert [{k: v for k, v in one.items() if k != "run"} for one in heard] == [
                {"do": "mouse", "x": 10, "y": 20, "down": True},
                {"do": "mouse", "x": 12.5, "y": 20, "down": False},
                {"do": "wheel", "x": 10, "y": 20, "down": 3, "right": -1},
                {"do": "key", "key": "a", "ctrl": True, "shift": False},
                {"do": "type", "text": "7Kq\n"},
            ]
            assert page.next() == ("T", [(10, 20, 300, 30)])
            go.set()
            done = until(http, job, lambda now: now["status"] == "completed")
            assert done["solve"] is None
            assert other.next() == ("E",)  # (never where its fields are: it didn't ask)


def test_a_stuck_browser_closes_once_it_has_waited_as_it_would_have_failed(
    http,  # noqa: F811
    settings,  # noqa: F811
    file_server,
    monkeypatch,
):
    """Each thing the user does in it starts its wait over; then it closes, its page kept, for its
    plugin to be mended by."""
    monkeypatch.setattr(FileHost, "waits", staticmethod(lambda options: 2))
    with StandIn(settings.browser_dir, held):
        job = add(http, file_server)
        until(http, job, lambda now: phase(now) == "stuck")
        time.sleep(1.2)  # (most of its wait)
        touch = {"did": [{"mouse": [1, 1, False, 0]}]}
        assert http.post(f"/api/jobs/{job['id']}/screen", json=touch).status_code == 204
        assert http.get(f"/api/jobs/{job['id']}").json()["solve"]["left"] > 1.5
        done = until(http, job, lambda now: now["status"] == "failed", timeout=15)
    assert done["error"] == f"Host page: {WHY}"
    with zipfile.ZipFile(io.BytesIO(http.get(f"/api/jobs/{job['id']}/page").content)) as kept:
        assert kept.read("page.html") == b"<p>A wall</p>"
        assert kept.read("page.png").startswith(b"\x89PNG")
    log = http.get(f"/api/jobs/{job['id']}/log").text
    assert (
        f"stuck: {WHY}; waiting 0 min for you to take over" in log
        and "nobody took over in time" in log
    )


def test_a_stuck_browser_never_closes_while_its_taken_over(
    http,  # noqa: F811
    settings,  # noqa: F811
    file_server,
    monkeypatch,
):
    """Though nothing's done in it for longer than it waits, as during a host's countdown. The wait
    starts as the last window that has it goes; one that only watches it isn't one."""
    monkeypatch.setattr(FileHost, "waits", staticmethod(lambda options: 1))

    screens = []

    def script(visit: Visit) -> None:
        screens.append(visit.screen())  # (taken over by then)
        held(visit)

    def taken(now: dict) -> bool:
        return phase(now) == "stuck" and now["solve"]["left"] is now["solve"]["of"] is None

    with StandIn(settings.browser_dir, script):
        until(http, job := add(http, file_server), watchable)
        taker = Page(http, job, fields=True)
        until(http, job, taken)
        with Page(http, job):
            with Page(http, job, fields=True):
                pass
            time.sleep(2)  # (twice its wait)
            touch = {"did": [{"mouse": [1, 1, False, 0]}]}
            assert http.post(f"/api/jobs/{job['id']}/screen", json=touch).status_code == 204
            assert taken(http.get(f"/api/jobs/{job['id']}").json())
            taker.__exit__()
            done = until(http, job, lambda now: now["status"] == "failed", timeout=15)
    assert done["error"] == f"Host page: {WHY}"


def test_off_a_stuck_browser_isnt_waited_for(http, settings, file_server):  # noqa: F811
    """It isn't told to hold: one that does all the same is closed at once."""
    with StandIn(settings.browser_dir, held) as stand:
        url = file_server.url("/stand/a/a.rar.html")
        body = {"url": url, "tool": "filehost", "options": {"take_over": "0"}}
        job = http.post("/api/jobs", json=body).json()[0]
        done = until(http, job, lambda now: now["status"] == "failed")
        assert stand.seen[0].order["hold"] is False
    assert done["error"] == f"Host page: {WHY}"


def test_what_isnt_a_hand_on_a_stuck_browser_is_turned_down(http, settings, file_server):  # noqa: F811
    with StandIn(settings.browser_dir, lambda visit: visit.heard("end")):
        job = add(http, file_server)
        until(http, job, lambda now: phase(now) == "opening")
        at = f"/api/jobs/{job['id']}/screen"
        assert http.post(at, json={"did": [{"key": "a"}]}).status_code == 409  # (not stuck)
        for wrong in (
            [],
            [{}],
            [{"mouse": [1, 2, True, 0], "key": "a"}],
            [{"key": "a" * 11}],
            [{"text": "é"}],
            [{"text": ""}],
            [{"wheel": [1, 2, 99, 0]}],
            [{"mouse": [-1, 2, True, 0]}],
            [{"key": "a"}] * 401,
        ):
            assert http.post(at, json={"did": wrong}).status_code == 422, wrong


def test_where_a_pages_text_fields_are_is_its_browsers_word():
    said = [[10, 20, 300, 30], [1, 2, 3], [0, 0, 0, 5], [True, 0, 5, 5], [1, 2, 70_000, 4], "x"]
    assert boxes(said) == [(10, 20, 300, 30)]
    assert len(boxes([[1, 2, 3, 4]] * 40)) == 32 and boxes({"x": 1}) == []
