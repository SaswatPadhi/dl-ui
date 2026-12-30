"""The logs, in a browser: a download's (its runs, hidden by the eyes) and dl-ui's own (the server
log, over the running tasks, as it's looked at again)."""

from __future__ import annotations

import itertools
import logging
import re

import pytest

from dlui.serverlog import ServerLog
from tests.web.conftest import DESKTOP, PHONE, finished_job, open_page, serve, settled, until


def test_a_logs_runs_all_hidden_say_so(browser):
    """A download's log, each of its runs hidden by the eyes: it says so, with Show all."""
    job = finished_job(0)
    with serve(jobs=[job]) as site:
        logs = site.downloads.parent / "config" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        at = "2026-12-01T10:00:0{}+00:00"
        run = f"=== attempt 1 \u00b7 {at.format(0)}\nfine\n=== exit code 0 \u00b7 {at.format(5)}\n"
        (logs / "done00.log").write_text(run)
        page = open_page(browser, site.url, DESKTOP)
        page.click('#jobs .job[data-id="done00"] .job-tool')
        page.click("#job-sheet-log")
        runs = "() => document.querySelector('#log-text details')"
        until(page, runs)
        page.click("#log-shown")
        page.click("#log-show-ok")
        until(page, "() => document.querySelector('#log-text [data-show-all]')")
        page.click("#log-text [data-show-all]")
        until(page, runs)
        page.context.close()
        assert not page.errors


def test_a_logs_runs_read_in_either_case(browser):
    """Run lines in lowercase (logs written by older versions) and capitalized ones parse the
    same way: each run gets its end, a file listing is counted as one, and a run that dl-ui
    stopped is shown as stopped."""
    job = finished_job(0)
    with serve(jobs=[job]) as site:
        logs = site.downloads.parent / "config" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        at = [f"\u00b7 2026-12-01T10:00:0{n}+00:00" for n in range(6)]
        old = f"=== attempt 1 {at[0]}\nfine\n=== exit code 0 {at[1]}\n"
        listing = f"=== Listing files {at[2]}\nfound\n=== Exit code 0 {at[3]}\n"
        stopped = f"=== Attempt 2 {at[4]}\nhalf\n=== Ended {at[5]} \u00b7 Stopped by dl-ui\n"
        (logs / "done00.log").write_text(f"{old}\n{listing}\n{stopped}")
        page = open_page(browser, site.url, DESKTOP)
        page.click('#jobs .job[data-id="done00"] .job-tool')
        page.click("#job-sheet-log")
        ends = "() => [...document.querySelectorAll('#log-text .log-when')].map((e) => e.innerText)"
        until(page, f"() => ({ends})().length === 3")
        said = page.evaluate(ends)
        assert "Exit code 0" in said[0] and "Exit code 0" in said[1], said
        assert "Stopped by dl-ui" in said[2], said
        failed = ends.replace("e.innerText", "Boolean(e.querySelector('.log-failed'))")
        assert page.evaluate(failed) == [False, False, False]  # (stopped: not failed)
        assert page.text_content("#log-files-count") == "1"
        page.context.close()
        assert not page.errors


def test_a_logs_footer_on_a_phone_is_a_line(browser):
    """The runs shown, the job's id and Copy, side by side: the ✕ at the top closes it."""
    job = finished_job(0)
    job.id = "0123456789"  # (as long as they are)
    with serve(jobs=[job]) as site:
        page = open_page(browser, site.url, PHONE)
        page.click("#jobs .job .job-tool")
        page.click("#job-sheet-log")
        page.wait_for_selector("#log-modal.show")
        assert page.inner_text("#log-id") == "job 0123456789"
        assert page.inner_text("#log-copy").strip() == "Copy"
        until(
            page,
            """() => {
              const parts = document.querySelectorAll('#log-modal .modal-footer > :is(div, .btn)');
              const tops = [...parts].map((el) => el.getBoundingClientRect().top);
              return tops.length === 2 && Math.abs(tops[0] - tops[1]) < 10; }""",
        )
        page.click("#log-modal .btn-close")
        page.wait_for_selector("#log-modal", state="hidden")
        page.context.close()
        assert not page.errors


def open_server_log(page) -> None:
    """From the running tasks, over them; the focus is its own."""
    if not page.is_visible("#tasks-modal"):
        page.click("[data-bs-target='#tasks-modal']")
    page.click("#open-server-log")
    until(page, "() => document.activeElement.id === 'server-log-modal'")


def test_the_server_log_opens_over_the_running_tasks(page):
    """Back, Esc or its ✕ closes it alone, and the running tasks are as they were (what's folded,
    still), with the focus; then Back closes them, and dl-ui stays."""
    sizes = {"kind": "sizes", "waiting": 2, "tasks": []}
    tasks = [{"profile": "direct", "jobs": [{"id": "a1b2c3d4", "groups": [sizes]}]}]
    page.route("**/api/tasks", lambda route: route.fulfill(json=tasks))
    page.evaluate("""() => { document.querySelector("[data-bs-target='#tasks-modal']").click();
      document.querySelector('#open-server-log').click(); }""")  # (them still on their way in)
    until(page, "() => document.activeElement.id === 'server-log-modal'")
    page.click("#server-log-modal .btn-close")
    page.click("#tasks-tree summary >> nth=0")
    for closes in (
        page.go_back,
        lambda: page.keyboard.press("Escape"),
        lambda: page.click("#server-log-modal .btn-close"),
    ):
        open_server_log(page)
        until(page, "() => history.state?.dialog === 2")
        closes()
        page.wait_for_selector("#server-log-modal", state="hidden")
        until(page, "() => history.state?.dialog === 1")
        until(page, "() => document.activeElement.id === 'open-server-log'")
        page.wait_for_timeout(400)  # (a window's time to fade out, were they closing too)
        assert page.is_visible("#tasks-modal")
        assert not page.evaluate("() => document.querySelector('#tasks-tree details').open")
    page.go_back()
    page.wait_for_selector("#tasks-modal", state="hidden")
    assert page.is_visible("#urls")


def test_the_server_log_after_a_look_that_failed(page):
    """The server log's lines as now chosen (as many as it shows), not had at once: had at its next
    look, all of them, what it said of the failure gone. (Out of reach, it says nothing, and shows
    those it has: the page's banner does.)"""
    logging.getLogger("dlui.test").warning("a line to look at")  # (dl-ui's, served from here)
    open_server_log(page)
    until(page, "() => document.querySelector('#server-log-lines .ln')")
    failed = []

    def once(route):
        if failed:
            return route.continue_()
        failed.append(route.request.url)
        return route.fulfill(status=500, json={"detail": "It failed"})

    page.route(re.compile(r"/api/logs\?"), lambda route: route.abort())
    page.select_option("#server-log-limit", "500")
    page.wait_for_timeout(300)
    assert page.query_selector("#server-log-lines .ln")
    assert not page.query_selector("#server-log-lines .text-danger")
    page.unroute(re.compile(r"/api/logs\?"))
    page.route(re.compile(r"/api/logs\?"), once)
    page.select_option("#server-log-limit", "100")
    until(page, "() => document.querySelector('#server-log-lines .text-danger')")
    until(
        page,
        """() => !document.querySelector('#server-log-lines .text-danger')
          && document.querySelector('#server-log-lines .ln')""",
        timeout=8000,
    )


def test_the_server_log_titles_the_jobs_it_names(browser):
    """A job named by its id, where a line starts ("Job …") or within it ("… job …"), has its
    title after the id."""
    job = finished_job(0)
    job.id = "00c0ffee11"
    with serve(jobs=[job]) as site:
        said = logging.getLogger("dlui.test")
        said.warning("Job %s: 3 files listed", job.id)
        said.warning("Failed to list job %s", job.id)
        page = open_page(browser, site.url, DESKTOP)
        page.wait_for_selector(f'#jobs .job[data-id="{job.id}"]')
        open_server_log(page)
        lines = "() => document.querySelector('#server-log-lines').innerText"
        until(page, f"() => ({lines})().includes('Failed to list job')")
        text = page.evaluate(lines)
        assert f"Job {job.id} (\u201c00.bin\u201d): 3 files listed" in text, text
        assert f"Failed to list job {job.id} (\u201c00.bin\u201d)" in text, text
        page.context.close()
        assert not page.errors


WHERE = """(selectors) => selectors.map((selector) => {
  const box = document.querySelector(`#server-log-modal ${selector}`).getBoundingClientRect();
  return { left: box.left, right: box.right, middle: (box.top + box.bottom) / 2 };
})"""


@pytest.mark.parametrize("width", [320, 360, 1280])
def test_the_server_logs_controls_in_their_rows(browser, site, width):
    """In the title bar, a line, how many entries there are and, scrolled down, how many are new,
    whole on the narrowest phones too; the filter, then the levels, in a row (but on those), with
    many warnings and errors counted on them; how many lines to show, first in the footer."""
    log = logging.getLogger("dlui.test")
    for _ in range(600):
        log.warning("a warning to count")
        log.error("an error to count")
    page = open_page(browser, site.url, {"width": width, "height": 800})
    open_server_log(page)
    page.wait_for_selector("#server-log-modal.show #server-log-lines .ln")

    def in_a_row(*selectors):
        where = settled(page, WHERE, list(selectors))
        assert where[0]["left"] >= 0 and where[-1]["right"] <= width, where
        for one, other in itertools.pairwise(where):
            assert one["right"] <= other["left"], where
            assert abs(one["middle"] - other["middle"]) < 3, where
        return where

    if width >= 360:
        found, _ = in_a_row("#server-log-filter", "#server-log-levels")
        assert found["right"] - found["left"] >= 60  # (room to type in)
    in_a_row("#server-log-limit", "#server-log-copy")
    total = page.locator("#server-log-total")
    whole = "(el) => el.scrollWidth <= el.clientWidth"
    height = "() => document.querySelector('#server-log-modal .modal-header').offsetHeight"
    in_a_row("#server-log-title", "#server-log-total", ".btn-close")
    assert total.evaluate(whole)
    high = page.evaluate(height)
    page.evaluate(
        "() => { document.querySelector('#server-log-modal .modal-body').scrollTop = 900; }"
    )
    log.warning("one more")
    page.wait_for_selector("#server-log-new", timeout=8000)
    in_a_row("#server-log-title", "#server-log-total", "#server-log-new", ".btn-close")
    assert total.evaluate(whole)
    assert page.evaluate(height) == high
    page.context.close()
    assert not page.errors


def total(page) -> int:
    """How many entries the server log says there are."""
    return int(re.fullmatch(r"· (\d+) entries", page.inner_text("#server-log-total"))[1])


def test_the_server_log_says_how_many_entries_there_are(page):
    """In all, however few it shows of them, and whatever the filter finds; more as they come."""
    log = logging.getLogger("dlui.test")
    for i in range(150):
        log.warning("entry %d", i)
    open_server_log(page)
    page.select_option("#server-log-limit", "100")
    lines = "(n) => document.querySelectorAll('#server-log-lines .ln').length === n"
    until(page, lines, 100)
    before = total(page)
    assert before >= 150  # (dl-ui's own among them)
    page.fill("#server-log-filter", "entry 149")
    until(page, lines, 1)
    assert total(page) >= before
    log.warning("one more")
    until(
        page,
        "(n) => parseInt(document.querySelector('#server-log-total').textContent.slice(2)) > n",
        before,
        timeout=8000,
    )


def test_the_server_log_opened_again_has_its_filter(page):
    """What was typed in its filter last is there as it's opened again, the page loaded anew too,
    and only the lines it finds are shown. Esc in it closes the window alone (a browser would empty
    it too)."""
    log = logging.getLogger("dlui.test")
    for i in range(20):
        log.warning("entry %d", i)
    open_server_log(page)
    lines = "(n) => document.querySelectorAll('#server-log-lines .ln').length === n"
    page.fill("#server-log-filter", "entry 19")
    until(page, lines, 1)
    page.press("#server-log-filter", "Escape")
    page.wait_for_selector("#server-log-modal", state="hidden")
    assert page.input_value("#server-log-filter") == "entry 19"
    page.reload()
    page.wait_for_selector("#conn.ok")
    open_server_log(page)
    assert page.input_value("#server-log-filter") == "entry 19"
    until(page, lines, 1)


def test_an_open_server_log_goes_on_as_dl_ui_starts_again(page):
    """dl-ui started again with its log open: the new start's lines, from the first, come above
    those from before it, and count with them; as now chosen (another level), its own alone."""
    log = logging.getLogger("dlui.test")
    for i in range(20):
        log.warning("before %d", i)
    open_server_log(page)
    until(page, "() => document.querySelectorAll('#server-log-lines .ln').length >= 20")
    before = total(page)
    for handler in logging.getLogger().handlers:
        if isinstance(handler, ServerLog):  # (kept in memory: gone as it starts again)
            with handler.lock:
                handler._lines.clear()
                handler._last = 0
    log.warning("started again")
    log.error("something's wrong")
    first = """(n) => [...document.querySelectorAll('#server-log-lines .msg')].slice(0, n)
      .map((el) => el.textContent).join(', ')"""
    said = "something's wrong, started again, before 19"
    until(page, f"(said) => ({first})(3) === said", said, timeout=8000)
    assert total(page) == before + 2
    page.click('label[for="log-level-error"]')
    until(page, f"(said) => ({first})(3) === said", "something's wrong")
    assert total(page) == 2
