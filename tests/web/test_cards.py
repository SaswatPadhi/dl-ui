"""The queue's cards, in a browser: what's on a card and where (its way out at its left, red as
Remove; its status in the bar at its foot), its tool's chip and the sheet that opens (its options,
its log), and the navbar, on top as the page scrolls past them."""

from __future__ import annotations

import io
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from dlui.downloaders import Item
from tests.web.conftest import (
    DESKTOP,
    MORNING,
    NAMES,
    PHONE,
    add,
    close_files,
    finished_job,
    gallery,
    open_page,
    serve,
    settled,
    until,
)

RECT = """(selector) => { const r = document.querySelector(selector).getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right}; }"""


@pytest.fixture
def base() -> Iterator[str]:
    """(Here, a queue long enough to scroll: 30 finished downloads.)"""
    with serve(finished=30) as served:
        yield served.url


def card(job: str) -> str:
    return f'#jobs .job[data-id="{job}"]'


def plain(text: str) -> str:
    """(Its spaces that don't break a line, as any other.)"""
    return text.replace("\u00a0", " ")


@pytest.mark.parametrize("screen", [DESKTOP, PHONE])
def test_where_a_cards_parts_are(browser, screen):
    """On top, its tool's chip, with a triangle if pausing would start it over; at the right, when
    it was added, then its eye. Its way out at its left, in the middle of the lines beside it, two
    or three, which start at one edge. At its foot, its status icon, right before what it says."""
    with serve(jobs=[gallery(0, "completed")]) as site:
        page = open_page(browser, site.url, screen)
        job = card("done00")
        page.wait_for_selector(job)
        running = {"status": "running", "resumable": False}
        page.evaluate(SAYS, ["done00", running | {"stats": {"stage": "downloading"}}])

        def at(part: str) -> dict[str, float]:
            box = page.evaluate(RECT, f"{job} {part}")
            return box | {"middle": (box["top"] + box["bottom"]) / 2}

        def lines(last: str) -> None:
            way, top, bottom = at(".way > button"), at(".head")["top"], at(last)["bottom"]
            assert abs(way["middle"] - (top + bottom) / 2) <= 0.5
            assert way["right"] < at(".head")["left"] == at(".chips")["left"]

        lines(".actions")
        page.evaluate(SAYS, ["done00", running | {"stats": {"bytes_done": 3 << 30}}])
        lines(".stats")
        assert at(".stats")["left"] == at(".chips")["left"]
        folder, eye = at("[data-action='folder']"), at(".job-eye")
        assert at(".way > button")["middle"] == folder["middle"]
        chip, icon = at(".job-tool"), at(".foot .status-icon")
        assert at(".way > button")["left"] == chip["left"] == icon["left"]
        assert chip["right"] < at(".restarts")["left"] < at(".added")["left"]
        assert at(".added")["right"] < eye["left"] and abs(eye["right"] - folder["right"]) < 0.1
        assert 0 < at(".says")["left"] - icon["right"] < 8
        assert icon["middle"] == at(".foot")["middle"]
        page.evaluate(SAYS, ["done00", {**running, "status": "cancelled"}])
        assert page.locator(f"{job} .restarts").count() == 0  # (over: no pausing it)
        page.context.close()
        assert not page.errors


def test_a_card_cancelled_from_keys(page):
    """Its way out, Cancel; cancelled, Remove there, in red, and the focus on Retry, the first of
    its other buttons, not on it."""
    job = card(add(page))
    page.focus(f"{job} .way [data-action='cancel']")
    assert page.locator(f"{job} .way .btn-outline-danger").count() == 0
    page.keyboard.press("Enter")
    page.wait_for_selector(f"{job} .way .btn-outline-danger[data-action='remove']")
    assert page.evaluate("() => document.activeElement.dataset.action") == "retry"


def test_the_eye_hides_a_card_and_shows_it_again(page):
    """Its eye takes a card out of the queue; with the hidden ones shown (the navbar's eye), its eye
    shut, which shows it again."""
    job = card(add(page))
    page.click(f"{job} .job-eye")
    page.wait_for_selector(job, state="detached")
    page.click("#hidden-btn")
    page.wait_for_selector(f"{job} .job-eye .bi-eye-slash")
    page.wait_for_timeout(700)  # (past the card's double-tap guard)
    page.click(f"{job} .job-eye")
    page.wait_for_selector(f"{job} .job-eye .bi-eye")
    page.click("#hidden-btn")
    page.wait_for_timeout(300)
    assert page.locator(job).count() == 1


def test_every_download_hidden(page):
    """With every download hidden, the queue says there's none to show (how many, the navbar's eye
    says)."""
    page.evaluate(
        """async () => {
             const jobs = await (await fetch('api/jobs')).json();
             for (const job of jobs) {
               await fetch(`api/jobs/${job.id}`, {method: 'PATCH',
                 headers: {'content-type': 'application/json'},
                 body: JSON.stringify({hidden: true})});
             }
           }"""
    )
    until(page, "() => !document.querySelector('#empty').classList.contains('d-none')")
    assert page.inner_text("#empty-text") == "No downloads to show"
    assert page.inner_text("#hidden-count") == "30"


def test_todays_time_alone_its_day_after_midnight(browser, base):
    """A card added today says when as the time alone (as its sheet does), with its day on hover;
    the page left open past midnight, its day comes back (a finished one's too)."""
    page = open_page(browser, base, DESKTOP, locale="en-US")
    added = add(page)
    at = page.evaluate(
        "async (id) => (await (await fetch(`api/jobs/${id}`)).json()).added_at", added
    )
    # Two seconds before the end of the day it was added on, here (the page's time zone): held
    # there once the page is shown again (its time going on till then, from a minute before)
    late = page.evaluate(
        "(iso) => { const d = new Date(iso); d.setHours(23, 59, 58, 0); return +d; }", at
    )
    page.clock.install(time=datetime.fromtimestamp(late / 1000 - 60, tz=UTC))
    page.reload()
    page.wait_for_selector(f"{card(added)} .added")
    page.clock.pause_at(datetime.fromtimestamp(late / 1000, tz=UTC))
    shown = "(sel) => document.querySelector(sel).lastChild.textContent"  # (not "Added ", unseen)
    time = r"\d{1,2}:\d{2}\s?[AP]M"
    assert re.fullmatch(time, page.evaluate(shown, f"{card(added)} .added"))
    title = page.get_attribute(f"{card(added)} .added", "title")
    assert re.fullmatch(rf"Added [A-Z][a-z]{{2}} \d{{1,2}}, {time}", title)
    ended = f"{card('done00')} .foot > :last-child"
    assert re.fullmatch(time, page.inner_text(ended))
    page.clock.run_for(4000)
    until(page, f"(sel) => !/^\\d/.test(({shown})(sel))", f"{card(added)} .added")
    said = page.evaluate(shown, f"{card(added)} .added")
    year = r", \d{4}"  # (with its day, once the year's another: on Dec 31)
    assert re.sub(year, "", said) == title.removeprefix("Added ")
    assert re.fullmatch(rf"[A-Z][a-z]{{2}} \d{{1,2}}({year})?", page.inner_text(ended))
    page.context.close()
    assert not page.errors


# A job changed, as the live updates would say; and what its status bar says then
SAYS = """async ([id, change]) => {
  const { emit, state } = await import('./js/state.js');
  const plain = { stats: {}, listing: null, error: null, why: null, retry_at: null };
  const prev = state.jobs.get(id), job = { ...prev, ...plain, ...change };
  state.jobs.set(id, job);
  emit('job', { job, prev });
  const foot = document.querySelector(`.job[data-id="${id}"] .foot`);
  return [...foot.querySelectorAll('span')].map((part) => part.textContent).filter(Boolean);
}"""


def test_a_card_says_what_its_download_lacks(browser):
    """Its numbers count those of its files that it went past, failed or no longer at its site: as
    the others come, as it waits to try them again, paused, or failed for an error of its own, which
    its bar says. Failed for them, its bar says how many of each. And what of its link was left out,
    and why."""
    listing = {"state": "ready", "total": 12, "selected": 10, "gone": 2, "missing": 2}
    listing |= {"done": 9, "failed": 1, "size": 5 << 30, "done_size": 3 << 30}
    waits = {"status": "queued", "retry_at": "2020-01-01T00:00:00+00:00"}
    refused = {"status": "failed", "error": "…", "why": "No space left"}
    with serve(jobs=[gallery(0, "completed")]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.wait_for_selector(card("done00"))
        numbers = page.locator(f"{card('done00')} .stats")
        for change, bar in (
            ({"status": "running"}, "Starting"),
            (waits, "Retrying soon"),
            ({"status": "paused"}, "Paused"),
            (refused, "No space left"),
        ):
            says = page.evaluate(SAYS, ["done00", {"listing": listing, **change}])
            assert says[0] == bar and not any("failed" in part for part in says)
            assert plain(numbers.inner_text()).startswith("9 / 12 files (3 skipped) · ")
        says = page.evaluate(SAYS, ["done00", {"listing": listing, "status": "failed"}])
        assert says[0] == "1 file failed, 2 unavailable"
        assert plain(numbers.inner_text()) == "9 / 12 files · 3.0 / 5.0 GB"
        folders = {"what": "folder", "count": 3, "why": "Access denied"}
        folder = {"what": "folder", "count": 1, "why": None}
        posts = {"what": "post", "count": None, "why": "DRM-protected"}
        for left_out, words in (
            ([folders], "3 folders: access denied"),
            ([posts], "Some posts: DRM-protected"),
            ([folder, posts], "1 folder skipped, some posts: DRM-protected"),
        ):
            stats = {"left_out": left_out, "retry_files": True}
            says = page.evaluate(SAYS, ["done00", {"status": "failed", "stats": stats}])
            assert says[0] == words
            says = page.evaluate(SAYS, ["done00", {**waits, "stats": stats}])
            assert says[0] == f"{words}; retrying soon"
        page.context.close()
        assert not page.errors


def test_a_running_download_says_how_fast_in_its_bar(browser):
    """As it downloads, its speed and how long it has to go, at its bar's right. Not listed, its
    files that were there already are counted with those it went past; of one file, none are."""
    with serve(jobs=[gallery(0, "completed")]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.wait_for_selector(card("done00"))
        numbers = page.locator(f"{card('done00')} .stats")
        stats = {"stage": "downloading", "speed": 6 << 20, "eta": 49, "bytes_done": 3 << 20}
        one = {"state": "ready", "total": 1, "selected": 1, "done": 0, "failed": 1, "size": 9 << 20}
        for more, listing, says in (
            ({}, None, "3.0 MB+"),
            ({"files_done": 5, "files_skipped": 40}, None, "5+ files (40 skipped) · 3.0 MB+"),
            ({"files_skipped": 40}, None, "40 files skipped · 3.0 MB+"),
            ({}, one, "3.0 / 9.0 MB"),
        ):
            change = {"status": "running", "stats": stats | more, "listing": listing}
            bar = page.evaluate(SAYS, ["done00", change])
            assert bar == ["Downloading", "6.0\u00a0MB/s · ETA 0:49"]
            assert plain(numbers.inner_text()) == says
        page.context.close()
        assert not page.errors


def test_a_wait_counts_down_once_its_close(browser):
    """A job that's to be tried again says when; from 5 minutes before, how long is left, each
    second; then that it's soon. By dl-ui's clock: this device's is an hour ahead."""
    with serve(finished=1) as site:
        page = open_page(browser, site.url, DESKTOP, locale="en-US", timezone_id=MORNING)
        ahead = datetime.now(UTC) + timedelta(hours=1)
        page.clock.install(time=ahead)
        page.reload()
        page.wait_for_selector(card("done00"))
        page.clock.pause_at(ahead + timedelta(minutes=1))
        again = datetime.now(UTC) + timedelta(minutes=7)  # (by the page's, in 6)
        change = {"status": "queued", "retry_at": again.isoformat(), "why": "No answer"}
        [says] = page.evaluate(SAYS, ["done00", change])
        assert re.fullmatch(r"No answer; retrying at \d+:\d\d [AP]M", says)
        page.clock.run_for(70_000)
        left = []
        for _ in range(3):
            says = page.inner_text(f"{card('done00')} .foot")
            minutes, seconds = re.fullmatch(r"No answer; retrying in (\d):(\d\d)", says).groups()
            left.append(60 * int(minutes) + int(seconds))
            page.clock.run_for(1000)
        assert 280 < left[0] < 300 and [left[0] - n for n in left] == [0, 1, 2]
        page.clock.run_for(300_000)
        assert page.inner_text(f"{card('done00')} .foot") == "No answer; retrying soon"
        page.context.close()
        assert not page.errors


def off_its_middle(shot: Image.Image, scale: int, box: list[float]) -> float | None:
    """How far a bar's capital is from its middle as painted (screen pixels, + lower), by where its
    color begins and ends, and by how much of each of its rows the letter covers; None if it isn't
    painted yet. (``box``: the bar's left, top and bottom, and its text's left.)"""
    left, top, bottom, text = (value * scale for value in box)
    px, beside = shot.load(), int(left + 50 * scale)  # (clear of the letter)
    first = last = int((top + bottom) / 2)
    own = px[beside, first]

    def unlike(x: int, y: int) -> int:
        return sum(abs(a - b) for a, b in zip(px[x, y], own, strict=True))

    while unlike(beside, first - 1) < 8:
        first -= 1
    while unlike(beside, last + 1) < 8:
        last += 1
    rows = [max(unlike(x, y) for x in range(int(text), beside)) for y in range(first, last + 1)]
    ink = [y for y, value in enumerate(rows) if value > 0.08 * max(rows)]
    if not ink:
        return None
    over = ink[0] + 1 - rows[ink[0]] / max(rows)
    under = len(rows) - ink[-1] - rows[ink[-1]] / max(rows)
    return (over - under) / 2


@pytest.mark.parametrize("scale", [1, 2, 3])
def test_a_status_bars_text_is_on_its_middle(browser, scale):
    """As a screen paints it, a computer's or a phone's (3 of its pixels to one of the page's): each
    bar's capitals are as far from its top edge as from its bottom one, to a pixel of the screen's,
    whatever's above it in its card."""
    looks = ("running", "queued", "paused", "failed", "cancelled", "completed")
    title = "A title that takes both of the lines it may on a phone's screen, and then some more"
    more = {"running": {"stats": {"bytes_done": 3 << 30}}, "paused": {"title": title}}
    tall = {**PHONE, "height": 1600}  # (all of them in view: what's scrolled to is painted late)
    with serve(finished=len(looks)) as site:
        page = open_page(browser, site.url, tall, device_scale_factor=scale)
        page.wait_for_selector(card("done00"))
        for i, status in enumerate(looks):
            page.evaluate(SAYS, [f"done{i:02d}", {"status": status, **more.get(status, {})}])
        settled(page, RECT, f"{card('done00')} .foot")  # (the line over the queue: counted anew)
        boxes = page.evaluate(
            """() => [...document.querySelectorAll('.job .foot')].map((foot) => {
              const text = foot.querySelector('.says');
              text.textContent = 'H';
              const { left, top, bottom } = foot.getBoundingClientRect();
              return [left, top, bottom, text.getBoundingClientRect().left]; })"""
        )
        off = [None]
        for _ in range(20):
            shot = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
            off = [off_its_middle(shot, scale, box) for box in boxes]
            if None not in off:
                break
            page.wait_for_timeout(100)
        assert len(off) == len(looks) and all(abs(by) <= 0.6 for by in off), off
        page.context.close()
        assert not page.errors


MARKED = """() => [...document.querySelectorAll('#sort-menu [data-sort].active')].map((item) =>
  [item.dataset.sort, item.firstElementChild.className])"""


def test_the_sort_menu_marks_added_till_a_sort_is_chosen(page):
    """Till a sort is chosen, a tab's Sort menu marks Added, the newest first: its order (new
    ones on top, links added at once in the order given); chosen again, the other way round."""
    page.evaluate(
        """async () => { await fetch('api/jobs', {method: 'POST',
             headers: {'content-type': 'application/json'},
             body: JSON.stringify({urls: ['http://127.0.0.1:9/a', 'http://127.0.0.1:9/b'],
                                   tool: 'curl', paused: true})}); }"""
    )
    until(page, "() => document.querySelectorAll('#jobs .job').length === 32")
    page.click("#sort-btn")
    page.wait_for_selector("#sort-menu.show")
    assert page.evaluate(MARKED) == [["added", "bi bi-arrow-down"]]
    with page.expect_request(lambda r: r.url.endswith("/api/jobs/sort")) as sort:
        page.click("#sort-menu [data-sort='added']")
    assert sort.value.post_data_json == {"by": "added", "order": "asc", "proxy": "direct"}
    until(page, "() => !document.querySelector('#sort-menu.show')")
    until(page, "() => document.querySelector('#jobs .job').dataset.id === 'done00'")
    page.click("#sort-btn")
    page.wait_for_selector("#sort-menu.show")
    assert page.evaluate(MARKED) == [["added", "bi bi-arrow-up"]]


def test_a_queue_in_another_order_has_no_sort_marked(browser):
    """A queue in another order, sorted by none (as one shown before there were sorts): nothing
    marked in the Sort menu."""
    older, newer = finished_job(0), finished_job(1)
    older.position, newer.position = 1, 2  # (the older one on top)
    with serve(jobs=[older, newer]) as site:
        page = open_page(browser, site.url, DESKTOP)
        until(page, "() => document.querySelectorAll('#jobs .job').length === 2")
        page.click("#sort-btn")
        page.wait_for_selector("#sort-menu.show")
        assert page.evaluate(MARKED) == []
        page.context.close()
        assert not page.errors


def test_a_finished_download_opens_its_folder_or_its_files_left_to_choose(browser):
    """Tapped, a finished download opens its folder if it has nothing left to choose (curl's one
    file, say), and its file picker if it has (files it lists that weren't chosen: each can be
    downloaded now, ⚡, as it runs again for them)."""
    done, partly = finished_job(0), finished_job(1)
    done.files = ["got/00.bin"]
    partly.requested_tool = partly.tool = "gallerydl"
    partly.listing = {"state": "ready", "looked_up": True}
    listed = [Item("a", "a.jpg", done=True), Item("b", "b.jpg", selected=False)]
    with serve(jobs=[done, partly], items={"done01": listed}) as site:
        (site.downloads / "got").mkdir()
        (site.downloads / "got" / "00.bin").write_bytes(b"0")
        page = open_page(browser, site.url, DESKTOP)
        window = "() => document.querySelector('#files-modal.show')?.dataset.window"
        page.click(f"{card('done00')} .job-open")
        assert until(page, window) == "downloads"
        close_files(page)
        page.click(f"{card('done01')} .job-open")
        assert until(page, window) == "job"
        until(
            page,
            """() => Boolean(document.querySelector('#files-modal [data-idx="1"] [data-now]'))""",
        )
        page.context.close()
        assert not page.errors


def test_a_download_of_one_file_opens_its_file_picker_once_its_file_comes(browser):
    """Tapped, a download of one file (curl's, a file host's) opens its file picker with that file
    once it has come (paused as it came, say); before that, it opens nothing."""
    coming, waiting = finished_job(0), finished_job(1)
    for job in (coming, waiting):
        job.status, job.finished_at = "paused", None
    coming.listing = {"state": "ready", "looked_up": True}
    listed = [Item(coming.url, "00.bin", url=coming.url)]
    with serve(jobs=[coming, waiting], items={"done00": listed}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.wait_for_selector(card("done01"))
        assert page.get_attribute(card("done01"), "data-open") is None
        page.click(f"{card('done00')} .job-open")
        window = "() => document.querySelector('#files-modal.show')?.dataset.window"
        assert until(page, window) == "job"
        until(page, f"() => ({NAMES})().join() === '00.bin'")
        page.context.close()
        assert not page.errors


def test_quiet_buttons_stay_bare(page):
    """A card's eye, a bare icon, and a tool's line in Settings, whose defaults it folds: no border
    nor fill, at rest, hovered, pressed, or open."""
    style = """(el) => { const s = getComputedStyle(el);  // (a border seen, and the fill)
      return [s.borderTopStyle !== 'none' && parseFloat(s.borderTopWidth) > 0
              && s.borderTopColor !== 'rgba(0, 0, 0, 0)', s.backgroundColor]; }"""
    bare = [False, "rgba(0, 0, 0, 0)"]

    def each_way(selector):
        button = page.locator(selector).first
        assert button.evaluate(style) == bare
        box = button.bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        assert button.evaluate(style) == bare
        page.mouse.down()
        assert button.evaluate(style) == bare
        page.mouse.move(1, 1)
        page.mouse.up()

    each_way("#jobs .job .job-eye")
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.wait_for_selector('#tool-list [data-defaults="ytdlp"]')
    each_way('#tool-list [data-defaults="ytdlp"]')
    page.click('#tool-list [data-defaults="ytdlp"]')
    assert page.get_attribute('#tool-list [data-defaults="ytdlp"]', "aria-expanded") == "true"
    assert page.locator('#tool-list [data-defaults="ytdlp"]').evaluate(style) == bare


def test_a_cards_chip_opens_its_sheet_and_its_log(page):
    """Its tool's chip opens its sheet, its options there; Log, at its foot, its log, the sheet
    closed; that closed, Back has nothing left to close."""
    added = add(page)
    page.click(f"{card(added)} .job-tool")
    page.wait_for_selector("#job-sheet[open]")
    assert page.locator('#job-sheet-options [data-key="quality"]').count() == 1
    page.click("#job-sheet-log")
    page.wait_for_selector("#log-modal.show")
    assert not page.evaluate("() => document.querySelector('#job-sheet').open")
    assert page.inner_text("#log-id") == f"job {added}"
    fading = "document.querySelector('#log-modal .modal-dialog').getAnimations().length"
    until(page, f"() => !{fading}")  # (till it's faded in, Bootstrap's dialogs take no Esc)
    page.keyboard.press("Escape")
    page.wait_for_selector("#log-modal", state="hidden")
    until(page, "() => !history.state?.dialog")


def test_a_cards_status_bar_opens_its_log(browser):
    """Tapped, a card's status bar opens its log, not its folder; on a card that opens nothing
    elsewhere, too."""
    done, waiting = finished_job(0), finished_job(1)
    done.files = ["got/00.bin"]
    waiting.status, waiting.finished_at = "paused", None
    with serve(jobs=[done, waiting]) as site:
        page = open_page(browser, site.url, PHONE)
        page.wait_for_selector(card("done01"))
        opens = [page.get_attribute(card(job), "data-open") for job in ("done00", "done01")]
        assert opens == ["folder", None]
        asked = []
        page.on("request", lambda request: asked.append(request.url.partition("/jobs/")[2]))
        for job in ("done00", "done01"):
            page.click(f"{card(job)} .foot")
            until(page, "() => document.activeElement.id === 'log-modal'")  # (it closes from then)
            assert page.text_content("#log-id") == f"job {job}"
            page.click("#log-modal .btn-close")
            page.wait_for_selector("#log-modal", state="hidden")
        assert not [path for path in asked if path.endswith("/folder")]
        page.context.close()
        assert not page.errors


def test_a_cards_sheet_opened_again_before_its_close_event(page):
    """Saved, then opened again at once (by a script: sooner than its close event, which comes as a
    task of its own): saved first, then opened as ever; that close event, as it comes, changes
    nothing."""
    added = add(page)
    page.click(f"{card(added)} .job-tool")
    page.wait_for_selector("#job-sheet[open]")
    page.select_option('#job-sheet-options [data-key="quality"]', "audio")
    with page.expect_request(lambda r: r.method == "PATCH") as patch:
        page.evaluate(
            """(chip) => { document.querySelector('#job-sheet').close('save');
                           document.querySelector(chip).click(); }""",
            f"{card(added)} .job-tool",
        )
    assert patch.value.post_data_json["options"]["quality"] == "audio"
    page.wait_for_selector("#job-sheet[open]")
    page.wait_for_timeout(100)  # (its close event in)
    page.click("#job-sheet-log")
    page.wait_for_selector("#log-modal.show")
    assert page.inner_text("#log-id") == f"job {added}"


def test_a_cards_sheet_looks_for_its_own_new_files(page):
    """Its sheet's Refresh files, the sheet closed before the server answers: another's sheet,
    opened meanwhile, can look for its own."""
    first, second = add(page, 0), add(page, 1)
    listed = """async (id) => { const job = await (await fetch(`api/jobs/${id}`)).json();
      return job.listing && job.listing.state !== 'listing'; }"""
    for job in (first, second):  # (as far as they can be: their links go nowhere)
        until(page, listed, job)
    held = []
    page.route(re.compile(r"/refresh$"), held.append)  # (no answer yet)
    page.click(f"{card(first)} .job-tool")
    page.wait_for_selector("#job-sheet[open]")
    page.click("#job-refresh")
    until(page, "() => document.querySelector('#job-refresh').disabled")
    page.keyboard.press("Escape")
    page.wait_for_selector("#job-sheet", state="hidden")
    page.click(f"{card(second)} .job-tool")
    page.wait_for_selector("#job-sheet[open]")
    assert page.is_enabled("#job-refresh")
    held[0].continue_()


def test_a_tool_thats_gone_still_has_its_sheet_and_log(page):
    """A job whose tool dl-ui no longer has (a plugin taken away): its chip still opens its sheet,
    no options there, but its log."""
    job = card(add(page, tool="gallerydl"))
    page.wait_for_selector(f"{job} .job-tool")
    page.evaluate(
        """async () => { const { state, emit } = await import('./js/state.js');
             state.tools = state.tools.filter((t) => t.id !== 'gallerydl'); emit('tools'); }"""
    )
    page.click(f"{job} .job-tool")
    page.wait_for_selector("#job-sheet[open]")
    assert "No options" in page.inner_text("#job-sheet-options")
    assert page.is_visible("#job-sheet-log") and page.is_hidden("#job-sheet-new")


@pytest.mark.parametrize("device", ["page", "phone"])
def test_the_navbar_stays_on_top(device, request):
    """Scrolled, the navbar stays on top (under the offline banner while it shows: test_reach), the
    add form below it on a desktop; what's focused from under it comes to rest below it; its own
    buttons focused, the page stays where it is."""
    page = request.getfixturevalue(device)
    # Scrolled at once, as with less motion: a focus that comes while a smooth scroll (the page's
    # way) still goes on, WebKit at times doesn't scroll to
    page.emulate_media(reduced_motion="reduce")
    page.wait_for_selector("#jobs .job:nth-child(30)")
    page.evaluate("() => scrollBy(0, 1500)")
    until(page, "() => scrollY > 1000")
    nav = settled(page, RECT, "#app-view > nav")
    assert nav["top"] == 0
    form = page.evaluate(RECT, "#add-form")
    if device == "page":
        assert abs(form["top"] - (nav["bottom"] + 16)) < 1  # (1rem below it)
    else:
        assert form["bottom"] < 0  # (on a phone, it scrolls away)
    under = page.evaluate(
        """(navBottom) => {
             const all = [...document.querySelectorAll('#jobs .job button:not(:disabled)')];
             const b = all.find((x) => {
                 const r = x.getBoundingClientRect();
                 return r.top >= 0 && r.top < navBottom - 4;
               }) || all.findLast((x) => x.getBoundingClientRect().bottom < 0);
             b.id = 'under-the-navbar';
             b.focus();
             return true;
           }""",
        nav["bottom"],
    )
    assert under
    # (where it comes to rest: in WebKit, a moment after it's focused)
    until(page, f"() => ({RECT})('#under-the-navbar').top >= {nav['bottom']}")
    y = settled(page, "() => scrollY")
    page.focus('#app-view > nav [data-bs-target="#settings-modal"]')
    page.wait_for_timeout(300)
    assert abs(settled(page, "() => scrollY") - y) <= 2  # (browsers round)


# Each of the navbar's buttons: its icon's color, and its own background and border
PAINT = """() => [...document.querySelectorAll('.navbar .btn')].map((btn) => {
  const { color, backgroundColor, borderTopColor } = getComputedStyle(btn);
  return [color, backgroundColor, borderTopColor]; })"""
CLEAR = "rgba(0, 0, 0, 0)"


@pytest.mark.parametrize("device", ["page", "phone"])
def test_the_navbars_buttons_have_a_color_each(device, request):
    """Each its own, its icon's, in the same gray border; hovered with a mouse, or pressed, one's
    tinted with it, border and all, and no longer once it's let go of (a phone keeps the button
    last tapped hovered); the eye is while it's on."""
    page = request.getfixturevalue(device)
    page.emulate_media(reduced_motion="reduce")  # (at once)
    rest = page.evaluate(PAINT)
    assert len(rest) == 5
    assert len({icon for icon, _, _ in rest}) == 5
    assert [back for _, back, _ in rest] == [CLEAR] * 5
    assert len({border for _, _, border in rest}) == 1

    def tinted(n: int | None) -> None:
        """The ``n``th alone is, or comes to be, background and border (None: none is); the
        icons as they were."""
        until(
            page,
            f"""([was, want]) => ({PAINT})().every(([icon, back, border], i) =>
              icon === was[i][0] && (back !== was[i][1]) === (i === want)
              && (border !== was[i][2]) === (i === want))""",
            [rest, n],
        )

    if device == "page":
        for n, btn in enumerate(page.query_selector_all(".navbar .btn")):
            btn.hover()
            tinted(n)
        page.mouse.down()
        tinted(4)
        page.mouse.move(5, 500)
        page.mouse.up()
        tinted(None)
        page.click("#hidden-btn")
        page.mouse.move(5, 500)
    else:
        page.tap("#open-downloads")
        page.wait_for_selector("#files-modal.show")
        close_files(page)
        tinted(None)
        page.tap("#hidden-btn")
    tinted(0)


# A download running, so far on (of 100), as the live updates would say; and how its bar goes there:
# in how many steps, if it slides; how far along it's to be; and how its light goes
RUNS = """async ([id, progress]) => {
  const { emit, state } = await import('./js/state.js');
  const prev = state.jobs.get(id);
  const job = { ...prev, status: 'running', progress, listing: null };
  state.jobs.set(id, job);
  emit('job', { job, prev });
  const bar = document.querySelector(`.job[data-id="${id}"] .progress-bar`);
  return [bar.getAnimations().length ? bar.style.transitionTimingFunction : null,
    bar.style.transform, getComputedStyle(bar, '::after').animationTimingFunction];
}"""


def test_a_bar_slides_by_steps_that_show(page):
    """On by a thousandth of its length at a time, about a pixel; by one alone, there at once; and
    by less, not till it's one. Its light goes by steps too while there's little of it to cross.
    (Firefox draws its whole window again for each frame in which nothing to be seen changes: a
    gallery's bar, taken on by less than a pixel by each of its files, kept a processor busy.)"""
    page.wait_for_selector(card("done29"))

    def runs(progress: float) -> list[str | None]:
        return page.evaluate(RUNS, ["done29", progress])

    assert runs(10) == [None, "scaleX(0.1)", "ease-in-out"]  # (where it is, first)
    assert runs(12) == ["steps(20)", "scaleX(0.12)", "ease-in-out"]
    bar = f"document.querySelector('{card('done29')} .progress-bar')"
    until(page, f"() => !{bar}.getAnimations().length")
    assert runs(12.04) == [None, "scaleX(0.12)", "ease-in-out"]
    assert runs(12.08) == [None, "scaleX(0.121)", "ease-in-out"]
    assert runs(2)[2] == "steps(40)"


# The tab's in sight ("visible"), or not ("hidden"), from now on
SIGHT = """(how) => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => how });
  document.dispatchEvent(new Event('visibilitychange')); }"""


def test_a_tab_out_of_sight_lets_its_updates_go(browser, base):
    """After a while, not at once; back in sight, it has what came meanwhile. (Each tab's updates
    are a connection, of the six a browser opens to a server: three tabs' and a gallery's pictures
    were all of them, and whatever else was asked for waited.)"""
    page, other = (open_page(browser, base, DESKTOP) for _ in range(2))
    page.clock.install()
    page.evaluate(SIGHT, "hidden")
    page.clock.run_for(8000)
    page.wait_for_selector(card(add(other)))
    page.clock.run_for(3000)
    job = card(add(other, 1))
    other.wait_for_selector(job)
    page.wait_for_timeout(300)
    assert page.locator(job).count() == 0
    page.evaluate(SIGHT, "visible")
    page.wait_for_selector(job)
    job = card(add(other, 2))  # (and what comes from then on)
    page.wait_for_selector(job)
    for one in (page, other):
        one.context.close()
        assert not one.errors
