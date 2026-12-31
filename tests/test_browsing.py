"""A proxy profile's own browser (queue/browsing.py): the user's from a blank page, its screen and
their hand going to it as a stuck download's do; one at a time, in one of the browsers' places;
closed by them, or once no window has shown it for a while, or as its profile goes, nothing of it
left. The container is a stand-in (tests/support/browser.py)."""

from __future__ import annotations

import asyncio
import itertools
import queue
import threading
import time

from dlui.queue import browsing, solving
from tests.conftest import wait_until
from tests.support.browser import Over, StandIn, Visit
from tests.test_inspect import RED, SIZE, Page, http, settings  # noqa: F401

SCREEN = "/api/proxies/{}/browser/screen"
AWAY = {"name": "Away", "url": "socks5h://127.0.0.1:9"}


def held(visit: Visit) -> None:
    """Open till dl-ui ends it, whatever's done to it meanwhile, its screen sent to each page
    that watches it (``let_go``: dl-ui has, with one that watched)."""
    visit.let_go = threading.Event()  # ty: ignore[unresolved-attribute]
    threading.Thread(target=shown, args=(visit,), daemon=True).start()
    while visit.told.get(timeout=30)["do"] != "end":
        pass
    raise Over


def shown(visit: Visit) -> None:
    """Its screen, red, to each page that watches it, till dl-ui lets go of it."""
    while True:
        try:
            screen = visit.screen(timeout=30)
        except queue.Empty:
            return
        if screen.send(SIZE, [((0, 0, *SIZE), RED)]):
            screen.closed(30)
        if let_go := getattr(visit, "let_go", None):
            let_go.set()


def ends(page: Page) -> None:
    """Till its screen ends: its browser's closed."""
    while page.next()[0] != "E":
        pass


def test_a_profiles_browser_is_the_users_from_a_blank_page(http, settings):  # noqa: F811
    """No link, no plugin: its screen goes to the page that watches it, with where its text
    fields are, and the user's hand goes to it, in its order. Asked for again, it's the same one.
    Closed, nothing of it's left, and its screen ends."""
    did: queue.Queue[dict] = queue.Queue()

    def script(visit: Visit) -> None:
        visit.say("fields", boxes=[[263, 48, 1466, 32], [1, 2, 3]])
        threading.Thread(target=shown, args=(visit,), daemon=True).start()
        while (told := visit.told.get(timeout=30))["do"] != "end":
            did.put({**told, "visit": visit.name})
        raise Over

    hand = [{"mouse": [10, 20, True, 0]}, {"key": "Enter"}, {"text": "a.test\n"}]
    with StandIn(settings.browser_dir, script) as container:
        assert http.post("/api/proxies/direct/browser").status_code == 204
        with Page(http, None, fields=True, path=SCREEN.format("direct")) as page:
            while (said := page.next())[0] != "T":
                pass
            assert said == ("T", [(263, 48, 1466, 32)])
            order = container.seen[0].order
            assert order["browse"] is True and not {"link", "plugin", "hold"} & {*order}
            assert set(order["exit"]) == {"address", "timezone", "trip"}
            answer = http.post(SCREEN.format("direct"), json={"did": hand})
            assert answer.status_code == 204, answer.text
            heard = [did.get(timeout=10) for _ in range(3)]
            assert [one["do"] for one in heard] == ["mouse", "key", "type"]
            assert (heard[0]["x"], heard[0]["y"], heard[0]["down"]) == (10, 20, True)
            assert (heard[1]["key"], heard[2]["text"]) == ("Enter", "a.test\n")
            assert http.post("/api/proxies/direct/browser").status_code == 204
            assert http.post(SCREEN.format("direct"), json={"did": hand[1:2]}).status_code == 204
            assert did.get(timeout=10)["visit"] == heard[0]["visit"]  # (the same one)
            assert len(container.seen) == 1
            assert http.delete("/api/proxies/direct/browser").status_code == 204
            ends(page)
        assert not container.visits
        assert http.post(SCREEN.format("direct"), json={"did": hand}).status_code == 409
        assert http.get(SCREEN.format("direct")).status_code == 404


def test_the_users_input_is_played_after_its_request_is_answered(http, settings, monkeypatch):  # noqa: F811
    """A request with the user's input is answered at once, so the next one can come at once, and
    its input is played after, in its order: each move as long after the one before as theirs
    was, or at once if it came later than that. Past ``MOST_WAITING`` waiting, no more is taken."""
    monkeypatch.setattr(solving, "PAUSE", 2.0)  # (as long as these gaps are)
    monkeypatch.setattr(solving, "MOST_WAITING", 5)
    did: queue.Queue[tuple[float, dict]] = queue.Queue()

    def script(visit: Visit) -> None:
        threading.Thread(target=shown, args=(visit,), daemon=True).start()
        while (told := visit.told.get(timeout=30))["do"] != "end":
            did.put((time.monotonic(), told))
        raise Over

    def moves(*gaps: int) -> dict:
        return {"did": [{"mouse": [n, n, False, ms]} for n, ms in enumerate(gaps, len(sent))]}

    sent: list[int] = []
    with StandIn(settings.browser_dir, script):
        assert http.post("/api/proxies/direct/browser").status_code == 204
        with Page(http, None, path=SCREEN.format("direct")):
            asked = time.monotonic()
            assert http.post(SCREEN.format("direct"), json=moves(0, 600, 600)).status_code == 204
            assert time.monotonic() - asked < 0.4  # (answered before its moves are played)
            sent += [0, 1, 2]
            played = [did.get(timeout=10) for _ in range(3)]
            assert [told["x"] for _, told in played] == [0, 1, 2]
            gaps = [b - a for (a, _), (b, _) in itertools.pairwise(played)]
            assert all(gap > 0.5 for gap in gaps), gaps  # (as their hand went)
            time.sleep(0.9)  # (longer than the next one's gap: it's played at once)
            asked = time.monotonic()
            assert http.post(SCREEN.format("direct"), json=moves(700)).status_code == 204
            sent += [3]
            at, told = did.get(timeout=10)
            assert told["x"] == 3 and at - asked < 0.4
            # (5 moves: the first is played at once, the others wait 1.5 s each)
            assert http.post(SCREEN.format("direct"), json=moves(0, *[1500] * 4)).status_code == 204
            sent += [4, 5, 6, 7, 8]
            assert did.get(timeout=10)[1]["x"] == 4
            answer = http.post(SCREEN.format("direct"), json=moves(1500, 1500))
            assert answer.status_code == 429  # (4 waiting, and 2 more: past 5)
            assert http.post(SCREEN.format("direct"), json=moves(1500)).status_code == 204
            assert http.delete("/api/proxies/direct/browser").status_code == 204


def test_one_at_a_time(http, settings):  # noqa: F811
    """Another profile's, asked for, takes its place. None's opened where all of the browsers
    are in use, or by an image from before; nor for a profile that isn't there."""
    assert http.post("/api/proxies", json=AWAY).status_code == 201
    with StandIn(settings.browser_dir, held) as container:
        assert http.post("/api/proxies/direct/browser").status_code == 204
        with Page(http, None, path=SCREEN.format("direct")) as page:
            assert http.post("/api/proxies/away/browser").status_code == 204
            ends(page)  # (Direct's closed)
        with Page(http, None, path=SCREEN.format("away")):
            assert [visit.order["browse"] for visit in container.seen] == [True, True]
            assert http.get(SCREEN.format("direct")).status_code == 404
            assert http.delete("/api/proxies/direct/browser").status_code == 204  # (not its)
            hand = {"did": [{"key": "a"}]}
            assert http.post(SCREEN.format("direct"), json=hand).status_code == 409
            assert http.post(SCREEN.format("away"), json=hand).status_code == 204
        assert http.post("/api/proxies/nobody/browser").status_code == 404
    with StandIn(settings.browser_dir, held, room=0):
        answer = http.post("/api/proxies/direct/browser")
        assert answer.status_code == 409 and "in use" in answer.json()["detail"]
    with StandIn(settings.browser_dir, held, version="1.1"):  # (an image from before)
        answer = http.post("/api/proxies/direct/browser")
        why = "dl-ui's browser is too old for this dl-ui: update it"
        assert (answer.status_code, answer.json()["detail"]) == (503, why)


class Clock:
    """Its time, as dl-ui's profile's browser goes by it (``now``), and how often it looked."""

    def __init__(self) -> None:
        self.now, self.looks = 0.0, 0

    def monotonic(self) -> float:
        self.looks += 1
        return self.now


def test_one_that_no_window_shows_is_closed(http, settings, monkeypatch):  # noqa: F811
    """Once no window has shown it for 5 minutes (however long one does), as it is when its
    profile goes elsewhere, or goes."""
    clock = Clock()
    monkeypatch.setattr(browsing, "time", clock)
    monkeypatch.setattr(browsing, "LOOK", 0.02)
    assert http.post("/api/proxies", json=AWAY).status_code == 201
    with StandIn(settings.browser_dir, held) as container:
        assert http.post("/api/proxies/direct/browser").status_code == 204
        with Page(http, None, path=SCREEN.format("direct")) as page:
            assert page.next()[0] == "S"  # (watched)
            clock.now += 10 * browsing.UNSEEN
            looks = clock.looks
            wait_until(lambda: clock.looks > looks + 3)
            assert len(container.visits) == 1  # (open still)
        wait_until(container.seen[0].let_go.is_set)  # (no window shows it now)
        clock.now += 10 * browsing.UNSEEN
        wait_until(lambda: not container.visits)
        assert http.post("/api/proxies/direct/browser").status_code == 204  # (a new one)
        wait_until(lambda: len(container.visits) == 1 and len(container.seen) == 2)
        assert http.post("/api/proxies/away/browser").status_code == 204
        with Page(http, None, path=SCREEN.format("away")) as page:
            moved = {**AWAY, "url": "socks5h://127.0.0.1:10"}
            assert http.put("/api/proxies/away", json=moved).status_code == 200
            ends(page)
        assert http.post("/api/proxies/away/browser").status_code == 204
        with Page(http, None, path=SCREEN.format("away")) as page:
            assert http.delete("/api/proxies/away").status_code == 204
            ends(page)


def test_asked_for_twice_at_once_its_one(client, settings):  # noqa: F811
    """As another profile's is closed for it: none's left that nothing closes."""
    browsing = client.app.state.services.manager.browsing

    async def twice() -> None:
        await asyncio.gather(browsing.open("direct"), browsing.open("direct"))

    assert client.post("/api/proxies", json=AWAY).status_code == 201
    with StandIn(settings.browser_dir, held) as container:
        assert client.post("/api/proxies/away/browser").status_code == 204
        wait_until(lambda: len(container.visits) == 1)
        client.portal.call(twice)
        wait_until(lambda: len(container.seen) > 1)
        assert client.delete("/api/proxies/direct/browser").status_code == 204
        wait_until(lambda: not container.visits)


def test_why_one_ended_by_itself_is_logged(http, settings, caplog):  # noqa: F811
    """Its window can only close."""

    def script(visit: Visit) -> None:
        visit.ends("failed", why="Firefox exited unexpectedly")

    with StandIn(settings.browser_dir, script):
        assert http.post("/api/proxies/direct/browser").status_code == 204
        wait_until(
            lambda: (
                "Browser via Direct exited unexpectedly: Firefox exited unexpectedly" in caplog.text
            )
        )


def test_it_takes_a_downloads_browsers_place(client, settings, monkeypatch):  # noqa: F811
    """While it's open, downloads have a browser fewer; once it's closed (or closes by itself,
    as no window shows it), it's theirs again."""
    clock = Clock()
    monkeypatch.setattr(browsing, "time", clock)
    monkeypatch.setattr(browsing, "LOOK", 0.02)
    solving = client.app.state.services.manager.solving
    with StandIn(settings.browser_dir, held) as container:  # (room for 2)
        wait_until(lambda: solving.room == 2)
        assert client.post("/api/proxies/direct/browser").status_code == 204
        assert solving.room == 1
        assert client.delete("/api/proxies/direct/browser").status_code == 204
        assert solving.room == 2
        assert client.post("/api/proxies/direct/browser").status_code == 204
        wait_until(lambda: len(container.visits) == 1)
        clock.now += 10 * browsing.UNSEEN
        wait_until(lambda: not container.visits)
        wait_until(lambda: solving.room == 2)
