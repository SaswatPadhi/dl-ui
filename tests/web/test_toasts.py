"""What is said over the page, in a browser: what went wrong, and what can be undone, one of each at
a time. The rest shows where it happens."""

from __future__ import annotations

from typing import Any

from dlui.downloaders import Item
from tests.web.conftest import DESKTOP, finished_job, gallery, open_page, serve, until

TOASTS = "() => [...document.querySelectorAll('.toast')].map((t) => t.innerText.trim())"
UNDO = ".toast [aria-label=Undo]"


def test_undo_is_the_last_ones(browser):
    """Two files moved to the trash one after another: said of the second alone, and its Undo puts
    back that one; the first stays where it went."""
    with serve(files=["a.txt", "b.txt", "c.txt"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click("#open-downloads")
        for name in ("a.txt", "b.txt"):
            page.check(f"#files-list [data-idx]:has([title='{name}']) input")
            page.click("#files-delete")
            until(page, f"(name) => ({TOASTS})().join() === name", name)
        page.click(UNDO)
        page.wait_for_selector(".toast", state="detached")
        for _ in range(50):
            if (site.downloads / "b.txt").exists():
                break
            page.wait_for_timeout(50)
        assert sorted(path.name for path in site.downloads.glob("*.txt")) == ["b.txt", "c.txt"]
        page.context.close()
        assert not page.errors


def test_files_that_fail_are_said_at_once(browser):
    """However many of those deleted couldn't be: the first and why, and how many more. (Those that
    went are said too, with Undo.)"""
    names = [f"{n}.txt" for n in range(5)]
    answer = {
        "moved": [{"id": "0123456789ab", "name": "4.txt", "path": "4.txt"}],
        "failed": [{"path": name, "status": 409, "error": "Read-only"} for name in names[:4]],
    }
    with serve(files=names) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/files/delete", lambda route: route.fulfill(json=answer))
        page.click("#open-downloads")
        page.click("#files-modal [data-select=all]")
        page.click("#files-delete")
        until(page, f"() => ({TOASTS})().length")
        said = [text.replace("\u00a0", " ") for text in page.evaluate(TOASTS)]
        assert sorted(said) == ["0.txt: Read-only \u00b7 3 more failed", "4.txt"]
        page.context.close()
        assert not page.errors


def test_an_error_over_a_sheet_is_in_reach(browser):
    """One that comes while a download's sheet is open is over it: a tap puts it away, not the
    sheet. Another is on the page once the sheet has closed."""
    with serve(jobs=[gallery()], items={"done00": [Item("a", "a.jpg")]}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/refresh", lambda r: r.fulfill(status=409, json={"detail": "Not now"}))
        page.click(".job[data-id=done00] .job-tool")
        page.click("#job-refresh")
        page.click(".toast")
        page.wait_for_selector(".toast", state="detached")
        assert page.evaluate("() => document.querySelector('#job-sheet').open")
        page.click("#job-refresh")
        page.wait_for_selector(".toast.show")
        page.keyboard.press("Escape")
        page.wait_for_selector("#job-sheet", state="hidden")
        page.click(".toast")
        page.context.close()
        assert not page.errors


def test_a_copy_button_says_so_itself(browser):
    """A link copied: its button shows it, for a moment, and nothing else does; it's said only where
    it couldn't be."""
    marked = ".job[data-id=done00] .job-copy.copied"
    with serve(jobs=[finished_job(0)]) as site:
        page = open_page(browser, site.url, DESKTOP)
        link = page.evaluate("async () => (await (await fetch('api/jobs')).json())[0].url")

        def copy() -> Any:
            page.click(".job[data-id=done00] .job-copy")

        copy()
        page.wait_for_selector(marked)
        assert page.evaluate("() => navigator.clipboard.readText()") == link
        assert page.evaluate(TOASTS) == []
        page.wait_for_selector(marked, state="detached")
        page.evaluate(
            """() => { navigator.clipboard.writeText = () => Promise.reject(new Error('no'));
              document.execCommand = () => false; }"""
        )
        copy()
        until(page, f'() => ({TOASTS})().join() === "Couldn\'t copy"')
        assert page.locator(marked).count() == 0
        page.context.close()
        assert not page.errors
