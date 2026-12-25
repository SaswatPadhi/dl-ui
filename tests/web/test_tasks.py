"""The running tasks, in a browser: their count on the navbar's button."""

from __future__ import annotations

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
