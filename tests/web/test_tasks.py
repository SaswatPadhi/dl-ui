"""The running tasks, in a browser: their count on the navbar's button, and their window."""

from __future__ import annotations

import asyncio
import contextlib
import io
import threading

import pytest

from dlui.media import thumbs
from dlui.queue import copies
from tests.support.servers import scene
from tests.web.conftest import DESKTOP, NOWHERE, open_page, serve, until

BADGE = """() => { const badge = document.querySelector('#tasks-count');
  return badge.classList.contains('d-none') ? '' : badge.textContent; }"""
# The queue held (a download waits in line), then a download added: its id
ADDED = """async (url) => {
  const post = (path, body) => fetch(path, { method: 'POST',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  await post('api/queue/pause', {});
  return (await (await post('api/jobs', { url, tool: 'curl' })).json())[0].id;
}"""


def test_the_navbar_counts_the_tasks_as_the_server_says(browser, monkeypatch):
    """The navbar's count of the running tasks is the server's: as the page opens, then as it
    changes (a download in line, then none); the page never asks for it."""
    monkeypatch.setattr("dlui.queue.tasks.TELL_EVERY", 0.05)
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        asked = []
        page.on("request", lambda request: "/api/tasks" in request.url and asked.append(request))
        assert page.evaluate(BADGE) == ""
        job = page.evaluate(ADDED, NOWHERE.format(0))
        until(page, f"() => ({BADGE})() === '1'")
        page.reload()  # (told as it opens, nothing changed meanwhile)
        page.wait_for_selector("#conn.ok")
        until(page, f"() => ({BADGE})() === '1'")
        page.evaluate("(id) => fetch(`api/jobs/${id}`, { method: 'DELETE' })", job)
        until(page, f"() => ({BADGE})() === ''")
        assert not asked
        page.context.close()
        assert not page.errors


def test_the_navbars_counts_are_short(browser, monkeypatch):
    """The navbar's counts take little room: past 999, in thousands (to a tenth under ten), then
    millions, a hair space before the unit; the button says how many there are exactly."""
    monkeypatch.setattr("dlui.queue.tasks.TELL_EVERY", 0.05)
    monkeypatch.setattr(copies.Copies, "unhashed", lambda self: {copies.FOLDER: 12_950})
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        until(page, f"() => ({BADGE})() === '13\\u200aK'")
        button = "[data-bs-target='#tasks-modal']"
        assert page.get_attribute(button, "title") == "Tasks (12,950)"
        counts = [999, 1000, 1049, 1050, 9949, 9950, 999_499, 999_500, 1_250_000]
        short = "async (ns) => ns.map((await import('./js/util.js')).compact)"
        assert page.evaluate(short, counts) == [
            *("999", "1\u200aK", "1\u200aK", "1.1\u200aK", "9.9\u200aK", "10\u200aK"),
            *("999\u200aK", "1\u200aM", "1.3\u200aM"),
        ]
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("width", [320, 1280])
def test_the_counts_fit_after_the_windows_title(browser, width):
    """How many jobs, and tasks under way and waiting, are after the window's title, whole however
    many there are: in words, or on a phone (the narrowest too), by symbols."""
    task = {"id": "1", "what": "a.jpg", "began": "2026-12-25T20:00:00+00:00"}
    hashing = {"kind": "hashing", "waiting": 12_950, "tasks": [task]}
    tasks = [{"profile": "direct", "jobs": [{"id": "a1b2c3d4", "groups": [hashing]}]}]
    with serve() as site:
        page = open_page(browser, site.url, {"width": width, "height": 700})
        page.route("**/api/tasks", lambda route: route.fulfill(json=tasks))
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-summary:not(:empty)")
        summary = page.locator("#tasks-summary")
        said, symbols = summary.inner_text(), summary.locator(".bi:visible").count()
        if width == 320:
            assert "running" not in said and "waiting" not in said and symbols == 2
        else:
            assert said == "· 1 job · 1 running · 12,950 waiting" and not symbols
        assert summary.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        page.context.close()
        assert not page.errors


def test_the_download_folders_hashing_shows_as_its_own(browser, monkeypatch):
    """The download folder's hashing (of its files no job lists) shows in the running tasks as an
    entry of its own, not counted as a job: a picture being fingerprinted, and how many wait;
    one stopped, the next one's fingerprinted, and the navbar's count is told; all of it, none."""
    go, measure = threading.Event(), thumbs.measure

    async def measuring(file, picture, root):
        await asyncio.to_thread(go.wait, 30)
        return await measure(file, picture, root)

    def jpeg(seed: int) -> bytes:
        scene(seed).save(saved := io.BytesIO(), "JPEG")
        return saved.getvalue()

    def summed(text: str) -> str:
        return f"() => document.querySelector('#tasks-summary').textContent === '· {text}'"

    monkeypatch.setattr(copies, "FIRST_WALK", 0)
    monkeypatch.setattr(thumbs, "measure", measuring)
    monkeypatch.setattr("dlui.queue.tasks.TELL_EVERY", 0.05)
    names = "(s) => [...document.querySelectorAll(`#tasks-tree ${s}`)].map((e) => e.textContent)"
    named = "> details > summary > .task-name"
    with (
        serve(kept={f"x/{n}.jpg": jpeg(n) for n in range(3)}) as site,
        contextlib.ExitStack() as later,
    ):
        later.callback(go.set)  # (before dl-ui stops: its threads, done)
        page = open_page(browser, site.url, DESKTOP)
        page.click("[data-bs-target='#tasks-modal']")
        until(page, summed("1 running · 2 waiting"))
        assert page.evaluate(names, f".task-job {named}") == ["Downloads folder"]
        assert page.evaluate(names, f".task-group {named}") == ["Hashing"]
        until(page, f"() => ({BADGE})() === '3'")
        page.click("#tasks-tree .task-item .task-stop")  # (the next one's turn)
        until(page, summed("1 running · 1 waiting"))
        until(page, f"() => ({BADGE})() === '2'")
        page.click("#tasks-tree .task-job > .task-stop")  # (all of it)
        until(page, f"() => ({BADGE})() === ''")
        until(page, "() => !document.querySelector('#tasks-tree .task-job')")
        page.context.close()
        assert not page.errors
