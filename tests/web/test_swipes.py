"""A download's card swiped on a touch screen: to the left, it presses the button left of its
bar (Cancel, or Remove once the download has finished); to the right, the first button right of
its bar (Resume, Retry, Open folder, Pause...). Let go short of 40% of its width, begun at the
screen's edge, moved up or down first, dragged by a mouse, swiped zoomed in, or toward a button
that's disabled: nothing."""

from __future__ import annotations

from typing import Any

from dlui.downloaders import Item
from tests.web.conftest import PHONE, Hand, finished_job, gallery, open_page, serve, until

# (no sliding: a card let go is back in its place at once)
TOUCH = {"has_touch": True, "is_mobile": True, "reduced_motion": "reduce"}
CARD = '#jobs .job[data-id="{}"]'
LEFT = "(card) => document.querySelector(card).getBoundingClientRect().left"
AT_REST = """(card) => { const el = document.querySelector(card);
  return !el.dataset.swiped && !el.style.transform && !document.querySelector('.swipe-under'); }"""
# Nothing behind a card held in its place (by a finger toward a side it has no button on)
HELD = """(card) => !document.querySelector('.swipe-under')
  && document.querySelector(card).style.transform === 'translateX(0px)'"""
# A job as the server would send it, made up or changed in the page alone
PUT = """async (changes) => {
  const { state, emit, came } = await import(new URL('js/state.js', location).href);
  const prev = state.jobs.get(changes.id);
  const job = came({ ...structuredClone(prev || [...state.jobs.values()][0]), ...changes });
  state.jobs.set(job.id, job);
  emit('job', { job, prev });
}"""
# The clicks the browser makes, counted before the page has them
COUNTED = "() => { window.clicks = 0; addEventListener('click', () => clicks++, true); }"
ADD = """() => fetch('api/jobs', { method: 'POST', headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ url: 'https://example.com/a.bin', tool: 'curl', paused: true }) })"""
# Where a card's title is, zoomed in, as Chromium's touch events count (CSS pixels from the top left
# corner of the part of the page that's shown): a little in from its left, or from that part's
ON_SCREEN = """(card) => { const { offsetLeft: left, offsetTop: top } = visualViewport;
  const box = document.querySelector(card + ' .head').getBoundingClientRect();
  return [Math.max(box.left - left, 0) + 10, box.top + box.height / 2 - top]; }"""


def recording(page: Any, through: tuple[str, ...] = ()) -> list[str]:
    """What the page asks the server to do to its jobs, as "POST done00/resume": answered by
    nothing (no job changes), but those ``through`` ("DELETE", say)."""
    asked: list[str] = []

    def answer(route: Any) -> None:
        request = route.request
        if request.method != "GET":
            what = f"{request.method} {request.url.split('/api/jobs/')[1]}"
            asked.append(f"{what} {request.post_data}" if request.post_data else what)
        if request.method == "GET" or request.method in through:
            route.continue_()
        else:
            route.fulfill(json={})

    page.route("**/api/jobs/**", answer)
    return asked


def heard(page: Any, asked: list[str], *wanted: str) -> None:
    """Till the page has asked for what's ``wanted``, and nothing after it."""
    for _ in range(100):
        if len(asked) >= len(wanted):
            break
        page.wait_for_timeout(50)
    page.wait_for_timeout(100)
    assert asked == list(wanted)


def swipe(page: Any, hand: Hand, job: str, share: float, lift: bool = True) -> None:
    """A finger on a job's card, on its title, moved sideways ``share`` of the card's width (to
    the right from a quarter of the way in, to the left from three quarters), and lifted, unless
    not ``lift``."""
    card = page.locator(CARD.format(job)).bounding_box()
    title = page.locator(f"{CARD.format(job)} .head").bounding_box()
    x = card["x"] + card["width"] * (0.25 if share > 0 else 0.75)
    hand.down_at(x, title["y"] + title["height"] / 2)
    hand.move(share * card["width"], 0)
    if lift:
        hand.up()


def test_a_card_swiped_left_presses_the_button_left_of_its_bar(browser):
    """Cancel, while the download hasn't finished; Remove, once it has: that card slides out of
    its place and goes, nothing left behind it."""
    with serve(jobs=[gallery(0), finished_job(1)]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.wait_for_selector(CARD.format("done01"))
        asked = recording(page, through=("DELETE",))
        swipe(page, hand, "done00", -0.45)
        heard(page, asked, "POST done00/cancel")
        until(page, AT_REST, CARD.format("done00"))
        swipe(page, hand, "done01", -0.45)
        until(page, f"() => !document.querySelector('{CARD.format('done01')}')")
        assert asked == ["POST done00/cancel", "DELETE done01"]
        assert page.evaluate("() => !document.querySelector('.swipe-under')")
        page.context.close()
        assert not page.errors


def test_a_card_swiped_right_presses_the_first_button_right_of_its_bar(browser):
    """Resume, for a paused download; Retry, as it was (with its tool, through its profile), for
    a failed one; Open folder, for one that's done. A card slid aside doesn't widen the page."""
    failed = finished_job(2)
    failed.status, failed.error = "failed", "HTTP 503"
    saved = {"done01": [Item("g/x", "x.jpg", size=1, done=True, selected=True, path="g/x.jpg")]}
    jobs = [gallery(0), gallery(1, status="completed"), failed]
    with serve(jobs=jobs, items=saved, files=["g/x.jpg"]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.wait_for_selector(CARD.format("done02"))
        asked = recording(page)
        swipe(page, hand, "done00", 0.45, lift=False)
        assert page.evaluate("() => document.documentElement.scrollWidth") == PHONE["width"]
        hand.up()
        heard(page, asked, "POST done00/resume")
        swipe(page, hand, "done02", 0.45)
        retried = 'POST done02/retry {"tool":null,"proxy":null}'
        heard(page, asked, "POST done00/resume", retried)
        swipe(page, hand, "done01", 0.45)
        page.wait_for_selector("#files-modal[data-window=downloads]")
        page.context.close()
        assert not page.errors


def test_a_file_hosts_card_swiped_right_while_its_browser_is_open_pauses_it(browser):
    """Inspect, which shows that browser, is in the card's header then, not among the buttons
    right of its bar: a swipe to the right pauses the download, and opens no window."""
    counting = {"state": "going", "phase": "countdown", "watch": True, "left": 38, "solved": True}
    host = {"id": "host1", "tool": "filehost", "requested_tool": "filehost", "status": "running"}
    host |= {"title": "a.zip", "position": 2, "progress": None, "listing": None, "stats": {}}
    with serve(jobs=[gallery(0)]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.wait_for_selector(CARD.format("done00"))
        page.evaluate(PUT, host | {"solve": counting})
        page.wait_for_selector(f"{CARD.format('host1')} [data-action=inspect]")
        asked = recording(page)
        swipe(page, hand, "host1", 0.45)
        heard(page, asked, "POST host1/pause")
        assert not page.query_selector("dialog[open]")
        page.context.close()
        assert not page.errors


def test_a_card_let_go_short_of_40_percent_presses_nothing(browser):
    """It's back in its place, nothing behind it. Let go after a little way, it isn't taken for
    a tap either (the browser makes a click of that), which would open its files."""
    with serve(jobs=[gallery(0)]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        card = CARD.format("done00")
        page.wait_for_selector(card)
        asked = recording(page)
        left = page.evaluate(LEFT, card)
        page.evaluate(COUNTED)
        hand.down(f"{card} .head")  # (its title: a tap opens its files)
        hand.move(15, 0)
        hand.up()
        page.wait_for_timeout(500)
        assert page.evaluate("() => clicks") == 1, "Chromium no longer makes a click of 15 px"
        assert not page.query_selector("#files-modal.show")
        for share in (0.3, -0.3):
            swipe(page, hand, "done00", share)
            until(page, AT_REST, card)
        page.wait_for_timeout(500)
        assert asked == [] and page.evaluate(LEFT, card) == left
        page.context.close()
        assert not page.errors


def test_no_swipe_from_the_edge_up_or_down_by_mouse_zoomed_in_or_toward_no_button(browser):
    """A finger that comes down at the screen's edge is the browser's (its Back); one that moves
    up or down first scrolls; a mouse selects text; zoomed in, a finger moves the page; and a
    download that's done with no files has no folder to open. None of them moves a card or
    presses anything."""
    empty = finished_job(1)
    empty.file_count = 0
    with serve(jobs=[gallery(0), empty]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        card, done = CARD.format("done00"), CARD.format("done01")
        page.wait_for_selector(done)
        asked = recording(page)
        left = page.evaluate(LEFT, card)
        title = page.locator(f"{card} .head").bounding_box()
        y = title["y"] + title["height"] / 2
        hand.down_at(15, y)  # (the card begins 12 px in)
        hand.move(200, 0)
        assert page.evaluate(LEFT, card) == left
        hand.up()
        hand.down_at(100, y)
        hand.move(0, -40)
        hand.move(200, 0)
        assert page.evaluate(LEFT, card) == left
        hand.up()
        page.evaluate("() => scrollTo(0, 0)")
        page.mouse.move(100, y)
        page.mouse.down()
        page.mouse.move(300, y, steps=10)
        assert page.evaluate(LEFT, card) == left
        page.mouse.up()
        swipe(page, hand, "done01", 0.45, lift=False)
        assert page.evaluate(HELD, done) and page.evaluate(LEFT, done) == left
        hand.up()
        page.wait_for_timeout(500)
        assert asked == [] and not page.query_selector("#files-modal.show")
        hand.cdp.send("Input.synthesizePinchGesture", {"x": 195, "y": y, "scaleFactor": 2})
        until(page, "() => visualViewport.scale > 1.5")
        page.wait_for_timeout(200)  # (the page is told, as the browser has it)
        hand.down_at(*page.evaluate(ON_SCREEN, card))
        hand.move(150, 0)
        hand.up()
        page.wait_for_timeout(500)
        assert asked == [] and page.evaluate(AT_REST, card)
        page.context.close()
        assert not page.errors


def test_a_button_that_changed_under_the_finger_isnt_pressed(browser):
    """A download that finishes as its card is swiped toward Cancel has Remove there by the time
    the finger's lifted: neither is pressed, and the card is back in its place."""
    with serve(jobs=[gallery(0)]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        card = CARD.format("done00")
        page.wait_for_selector(card)
        asked = recording(page)
        swipe(page, hand, "done00", -0.45, lift=False)
        page.evaluate(PUT, {"id": "done00", "status": "completed", "file_count": 1})
        page.wait_for_selector(f"{card} .way [data-action=remove]")
        hand.up()
        page.wait_for_timeout(500)
        assert asked == []
        until(page, AT_REST, card)
        page.context.close()
        assert not page.errors


def test_a_card_gone_under_the_finger_presses_nothing(browser):
    """Removed in another window, as it's swiped a little way."""
    with serve(jobs=[finished_job(0), gallery(1)]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.wait_for_selector(CARD.format("done00"))
        asked = recording(page, through=("DELETE",))
        swipe(page, hand, "done00", 0.1, lift=False)
        page.evaluate("() => fetch('api/jobs/done00', { method: 'DELETE' })")
        until(page, "(card) => !document.querySelector(card)", CARD.format("done00"))
        hand.up()
        page.wait_for_timeout(500)
        shown = "() => document.querySelector('.modal.show, .swipe-under, .toast.show') === null"
        assert asked == ["DELETE done00"] and page.evaluate(shown)
        page.context.close()
        assert not page.errors


def test_a_removal_not_confirmed_brings_the_card_back(browser):
    """A download that checks for new files asks first, as its Remove button does: answered
    Cancel, its card, slid out of its place, comes back to it."""
    watched = finished_job(1)
    watched.refresh_hours = 6
    with serve(jobs=[watched]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        card = CARD.format("done01")
        page.wait_for_selector(card)
        left = page.evaluate(LEFT, card)
        asked = recording(page)
        swipe(page, hand, "done01", -0.45)
        page.click("dialog.ask[open] button[value='']")
        until(page, AT_REST, card)
        assert asked == [] and page.evaluate(LEFT, card) == left
        page.context.close()
        assert not page.errors


def test_the_queue_goes_on_after_a_swipe(browser):
    """A press on a card holds the queue as it is till its click, and a swipe makes none: a
    download added after one is shown all the same."""
    with serve(jobs=[gallery(0)]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        card = CARD.format("done00")
        page.wait_for_selector(card)
        swipe(page, hand, "done00", 0.3)
        until(page, AT_REST, card)
        page.evaluate(ADD)
        until(page, "() => document.querySelectorAll('#jobs .job').length === 2")
        page.context.close()
        assert not page.errors
