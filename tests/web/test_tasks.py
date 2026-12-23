"""The running tasks window, in a browser: its lines close together, each stop button on its
line's middle (a finger's lines a little apart)."""

from __future__ import annotations

import json

import pytest

from tests.web.conftest import add

ROWS = """() => [...document.querySelectorAll('#tasks-modal .task-row')].map((row) => {
  const node = row.closest('.task-node'), stop = node.querySelector(':scope > .task-stop');
  const first = row.firstElementChild, name = row.querySelector('.task-name');
  const meta = row.querySelector('.task-meta');
  const mid = (el) => { const r = el.getBoundingClientRect(); return (r.top + r.bottom) / 2; };
  return {item: node.matches('.task-item'), height: row.getBoundingClientRect().height,
          wrapped: meta.getBoundingClientRect().top > name.getBoundingClientRect().bottom - 1,
          off: mid(stop) - mid(first)}; })"""


@pytest.mark.parametrize(("device", "line", "item"), [("page", 32, 28), ("phone", 36, 32)])
def test_running_tasks_lines_close_together(device, line, item, request):
    """A profile's, a job's and a kind's lines 32 px tall (36 for a finger), a task's 28 (32),
    each stop button on its line's middle (its first's, wrapped on a phone)."""
    page = request.getfixturevalue(device)
    job = add(page)
    tasks = [
        {
            "profile": "direct",
            "jobs": [
                {
                    "id": job,
                    "groups": [
                        {
                            "kind": "download",
                            "tasks": [{"id": f"download:{job}", "what": "0.bin", "began": None}],
                            "waiting": 0,
                        },
                        {
                            "kind": "clips",
                            "tasks": [
                                {
                                    "id": f"clips:{job}:{n}",
                                    "what": f"{n}.mp4 · clip 1",
                                    "began": None,
                                }
                                for n in range(2)
                            ],
                            "waiting": 1,
                        },
                    ],
                }
            ],
        }
    ]
    page.route(
        "**/api/tasks",
        lambda route: route.fulfill(content_type="application/json", body=json.dumps(tasks)),
    )
    page.click("[data-bs-target='#tasks-modal']")
    page.wait_for_selector("#tasks-modal.show .task-item")
    rows = page.evaluate(ROWS)
    assert [r["item"] for r in rows] == [False, False, False, True, False, True, True]
    one = [
        r for r in rows if not r["wrapped"]
    ]  # (on a phone, a job's title and counts may not fit)
    assert len(one) >= 6
    assert [round(r["height"]) for r in one] == [item if r["item"] else line for r in one]
    assert all(abs(r["off"]) < 1 for r in rows)  # (its first line's, the stop's middle)
