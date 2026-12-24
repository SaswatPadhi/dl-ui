"""The logs, in a browser: a download's (its runs, hidden by the eyes) and dl-ui's own (the server
log, as it's looked at again)."""

from __future__ import annotations

import logging
import re

from tests.web.conftest import DESKTOP, finished_job, open_page, serve, until


def test_a_logs_runs_all_hidden_say_so_after_its_files(browser):
    """A download's log, each of its runs hidden by the eyes: it says so, with Show all, after its
    files as ever."""
    job = finished_job(0)
    job.files = ["got/00.bin"]
    with serve(jobs=[job]) as site:
        logs = site.downloads.parent / "config" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        at = "2026-12-01T10:00:0{}+00:00"
        run = f"=== attempt 1 \u00b7 {at.format(0)}\nfine\n=== exit code 0 \u00b7 {at.format(5)}\n"
        (logs / "done00.log").write_text(run)
        page = open_page(browser, site.url, DESKTOP)
        page.click('#jobs .job[data-id="done00"] .job-tool')
        page.click("#job-sheet-log")
        runs = "() => document.querySelector('#log-text details:not(.log-files)')"
        until(page, runs)
        page.click("#log-shown")
        page.click("#log-show-ok")
        until(page, "() => document.querySelector('#log-text [data-show-all]')")
        assert page.is_visible("#log-text .log-files")
        page.click("#log-text [data-show-all]")
        until(page, runs)
        page.context.close()
        assert not page.errors


def test_the_server_log_after_a_look_that_failed(page):
    """The server log's lines as now chosen (as many as it shows), not had at once (the network,
    for a moment): had at its next look, all of them, what it said of the failure gone."""
    logging.getLogger("dlui.test").warning("a line to look at")  # (dl-ui's, served from here)
    page.click('[data-bs-target="#server-log-modal"]')
    until(page, "() => document.querySelector('#server-log-lines .ln')")
    failed = []

    def once(route):
        if failed:
            return route.continue_()
        failed.append(route.request.url)
        return route.abort()

    page.route(re.compile(r"/api/logs\?"), once)
    page.select_option("#server-log-limit", "100")
    until(page, "() => document.querySelector('#server-log-lines .text-danger')")
    until(
        page,
        """() => !document.querySelector('#server-log-lines .text-danger')
          && document.querySelector('#server-log-lines .ln')""",
        timeout=8000,
    )
