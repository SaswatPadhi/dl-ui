"""The running tasks, in a browser: their count on the navbar's button, and their window."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import threading
from dataclasses import replace
from typing import Any

import pytest

from dlui.media import thumbs
from dlui.queue.dupes import copies
from dlui.queue.dupes import folder as dupes_folder
from tests.support.servers import scene
from tests.web.conftest import DESKTOP, NOWHERE, Hand, finished_job, open_page, serve, until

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
    waiting = {(copies.FOLDER, "hashing"): 12_950}
    monkeypatch.setattr(copies.Copies, "waiting", lambda self: waiting)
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


@pytest.mark.parametrize("width", [320, 360, 1280])
def test_the_counts_fit_after_the_windows_title(browser, width):
    """How many jobs, and tasks under way and waiting, are after the window's title, whole however
    many there are: in words, or on a phone, by symbols; on the narrowest, the tasks alone (each
    profile's line says how many jobs are its own)."""
    task = {"id": "1", "what": "a.jpg", "began": "2026-12-25T20:00:00+00:00"}
    hashing = {"kind": "hashing", "waiting": 12_950, "tasks": [task]}
    job = {"id": "a1b2c3d4", "site": "a.b", "groups": [hashing]}
    tasks = [{"profile": "direct", "jobs": [job]}]
    with serve() as site:
        page = open_page(browser, site.url, {"width": width, "height": 700})
        page.route("**/api/tasks", lambda route: route.fulfill(json=tasks))
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-summary:not(:empty)")
        summary = page.locator("#tasks-summary")
        said, symbols = summary.inner_text(), summary.locator(".bi:visible").count()
        if width == 1280:
            assert said == "· 1 job · 1 running · 12,950 waiting" and not symbols
        else:
            assert not {"job", "running", "waiting"} & set(said.split())
            assert symbols == (2 if width == 320 else 3)
        assert summary.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        page.context.close()
        assert not page.errors


# The names of the running tasks window's nodes of a class, and whether each has a stop button
NODES = """(cls) => [...document.querySelectorAll(`#tasks-tree .${cls}`)].map((el) =>
  [el.querySelector('.task-name').textContent.trim(),
    el.querySelector(':scope > .task-stop').checkVisibility()])"""
# What's said of how many there are (not a task's own: how long it has been at it)
COUNTS = """() => [...document.querySelectorAll('#tasks-tree summary .task-meta')]
  .filter((el) => el.checkVisibility())
  .map((el) => el.textContent.trim().replace(/\\s+/g, ' '))"""
BEGAN = "2026-12-26T10:00:00+00:00"
# The tasks shown, in their order, by their ids
ORDER = """() => [...document.querySelectorAll('#tasks-tree .task-item')]
  .map((el) => el.dataset.task)"""
# The window in its place (as it opens, it slides down)
SLID = """() => getComputedStyle(document.querySelector('#tasks-modal .modal-dialog'))
  .transform === 'none'"""
# What's asked to be stopped, but for what is
NONE = dict.fromkeys(("profile", "site", "job", "kind", "task"))


def test_the_servers_own_work_has_a_section_of_its_own(browser):
    """What dl-ui does that no job asked for comes first, under Server: the download folder's
    hashing, and all files compared with each other, which has nothing to stop it by; neither
    counted as a job."""

    def task(what: str, **more: object) -> dict:
        return {"id": what, "what": what, "began": BEGAN, **more}

    def job(name: str, kind: str, waiting: int, *tasks: dict, site: str | None = None) -> dict:
        group = {"kind": kind, "tasks": tasks, "waiting": waiting}
        return {"id": name, "site": site, "groups": [group]}

    comparing = job("duplicates", "comparing", 0, task("60,231 files · 43%", stops=False))
    planned = [
        {
            "profile": ":server",
            "jobs": [job("downloads", "hashing", 7, task("Old/b.jpg")), comparing],
        },
        {"profile": "direct", "jobs": [job("done00", "sizes", 0, task("a.jpg"), site="a.b")]},
    ]
    stopped = []
    with serve(finished=1) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/tasks", lambda route: route.fulfill(json=planned))
        page.route(
            "**/api/tasks/stop",
            lambda route: (stopped.append(route.request.post_data_json), route.fulfill(json=[])),
        )
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-modal.show .task-profile[data-profile=':server']")
        assert page.evaluate(NODES, "task-profile") == [["Server", True], ["Direct", True]]
        assert page.evaluate(NODES, "task-host") == [
            ["Downloads/", True],
            ["Duplicates", False],
            ["a.b", True],
        ]
        assert page.evaluate(NODES, "task-group") == [
            ["Hashing", True],
            ["Comparing", False],
            ["File sizes", True],
        ]
        assert page.evaluate(NODES, "task-item") == [
            ["Old/b.jpg", True],
            ["60,231 files · 43%", False],
            ["00.bin", True],
        ]
        assert page.inner_text("#tasks-summary") == "· 1 job · 3 running · 7 waiting"
        page.click(".task-profile[data-profile=':server'] > .task-stop")
        until(page, "() => !!document.querySelector('.task-profile.stopping')")
        assert stopped == [NONE | {"profile": ":server"}]
        planned[0]["jobs"] = [comparing]
        until(page, f"() => ({NODES})('task-host').length === 2")
        assert page.evaluate(NODES, "task-profile") == [["Server", False], ["Direct", True]]
        page.context.close()
        assert not page.errors


def test_a_sites_tasks_are_together(browser):
    """By site, then by kind, all of its downloads' tasks are together, those under way first; each
    says whose it is: a file, its download; a download, what it's at, without its title again.
    A site's stop at once, or one kind's of it, or one alone."""

    def group(kind: str, *whats: str, waiting: int = 0) -> dict:
        tasks = [{"id": what, "what": what, "began": BEGAN} for what in whats]
        return {"kind": kind, "tasks": tasks, "waiting": waiting}

    def job(n: int, at: str, *groups: dict) -> dict:
        return {"id": f"done0{n}", "site": at, "groups": groups}

    line = {"kind": "download", "waiting": 0}
    line["tasks"] = [{"id": "line", "what": "", "began": None}]
    jobs = [
        job(0, "a.b", line, group("clips", "00.bin · Clip 2")),
        job(1, "c.d", group("files", "1,240 found")),
        job(2, "a.b", group("download", "02.bin · 38%"), group("pictures", "x.jpg", waiting=4)),
        job(3, "c.d", group("download", "y.jpg · 40%")),
    ]
    lines = """() => {
      const said = (el, part) => el.querySelector(part).textContent;
      return [...document.querySelectorAll('#tasks-tree .task-item')].map((el) => [
        said(el.closest('.task-host'), '.task-name'), said(el.closest('.task-group'), '.task-name'),
        said(el, '.task-name'), said(el, '.task-of')].join(' | '));
    }"""
    with serve(finished=4) as site:
        page = open_page(browser, site.url, DESKTOP)
        planned = [{"profile": "direct", "jobs": jobs}]
        page.route("**/api/tasks", lambda route: route.fulfill(json=planned))
        page.route("**/api/tasks/stop", lambda route: route.fulfill(json=[]))
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-modal.show .task-item")
        assert page.evaluate(lines) == [
            "a.b | Downloads | 02.bin | 38%",
            "a.b | Downloads | 00.bin | ",
            "a.b | Thumbnails | x.jpg | 02.bin",
            "a.b | Previews | 00.bin | Clip 2",
            "c.d | Downloads | 03.bin | y.jpg · 40%",
            "c.d | File lists | 01.bin | 1,240 found",
        ]
        assert page.evaluate(COUNTS)[:3] == [
            "4 jobs · 5 running · 5 waiting",
            "2 jobs · 3 running · 5 waiting",
            "1 running · 1 waiting",
        ]
        of = {"profile": "direct", "site": "a.b"}
        host = ".task-host[data-site='a.b']"
        for node, what in (
            (host, of),
            (f"{host} .task-group[data-kind=pictures]", of | {"kind": "pictures"}),
            (".task-item[data-job=done00]", {"job": "done00", "kind": "download", "task": "line"}),
        ):
            with page.expect_request("**/api/tasks/stop") as asked:
                page.click(f"{node} > .task-stop >> nth=0")
            assert asked.value.post_data_json == NONE | what
        page.context.close()
        assert not page.errors


def test_a_site_says_its_downloads_tools(browser):
    """After a site, its downloads' tools, each once, by their names; not those of downloads whose
    work is all hidden. The server's own work has none."""

    def job(n: int, at: str, kind: str) -> dict:
        group = {"kind": kind, "tasks": [{"id": kind, "what": kind, "began": BEGAN}], "waiting": 0}
        return {"id": f"done0{n}", "site": at, "groups": [group]}

    own = {"id": "downloads", "groups": [{"kind": "hashing", "tasks": [], "waiting": 3}]}
    jobs = [job(2, "a.b", "sizes"), job(0, "a.b", "download"), job(1, "c.d", "download")]
    jobs.append(job(3, "a.b", "download"))
    planned = [{"profile": ":server", "jobs": [own]}, {"profile": "direct", "jobs": jobs}]
    tools = """() => [...document.querySelectorAll('#tasks-tree .task-host')].map((el) => {
      const its = el.querySelectorAll(':scope > details > summary .tool');
      const names = [...its].map((tool) => tool.textContent).join(' ');
      return `${el.querySelector('.task-name').textContent}: ${names}`;
    })"""
    gallery = replace(finished_job(2), requested_tool="gallerydl", tool="gallerydl")
    with serve(finished=2, jobs=[gallery, finished_job(3)]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/tasks", lambda route: route.fulfill(json=planned))
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-modal.show .task-host .tool")
        assert page.evaluate(tools) == ["Downloads/: ", "a.b: curl gallery-dl", "c.d: curl"]
        page.click("#tasks-shown")
        page.click("#tasks-kinds [data-kind=sizes]")
        until(page, f"() => ({tools})()[1] === 'a.b: curl'")
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("width", [320, 1280])
def test_all_tasks_fold_and_unfold_at_once(browser, width):
    """In the title bar, left of its ✕, Collapse all and Expand all: every profile, site and kind
    of work, and what comes after that too, till the window's opened again; there's nothing to
    fold while nothing runs."""
    task = {"id": "1", "what": "a.jpg", "began": BEGAN}

    def job(name: str) -> dict:
        group = {"kind": "sizes", "tasks": [task], "waiting": 0}
        return {"id": name, "site": f"{name}.example", "groups": [group]}

    planned: list[dict] = []
    folds = """() => [...document.querySelectorAll('#tasks-tree details')].map((el) => el.open)"""
    with serve(finished=2) as site:
        page = open_page(browser, site.url, {"width": width, "height": 700})
        page.route("**/api/tasks", lambda route: route.fulfill(json=planned))
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-empty:not(.d-none)")
        for fold in ("all", "none"):
            assert page.is_disabled(f"#tasks-folds [data-fold={fold}]")
        planned.append({"profile": "direct", "jobs": [job("done00")]})
        until(page, f"() => ({folds})().join() === 'true,true,true'")
        spots = """() => ['#tasks-summary', '[data-fold=all]', '[data-fold=none]', '.btn-close']
          .map((el) => document.querySelector(`#tasks-modal ${el}`).getBoundingClientRect())
          .map((r) => [r.left, r.right, (r.top + r.bottom) / 2])"""
        summary, collapse, expand, close = page.evaluate(spots)
        assert summary[1] <= collapse[0] < expand[0] < expand[1] <= close[0] < close[1] <= width
        assert max(abs(at[2] - close[2]) for at in (summary, collapse, expand)) <= 2  # a line

        page.click("#tasks-folds [data-fold=all]")
        assert page.evaluate(folds) == [False] * 3
        planned[0]["jobs"].append(job("done01"))
        until(page, f"() => ({folds})().length === 5")
        assert page.evaluate(folds) == [False] * 5
        page.click("#tasks-folds [data-fold=none]")
        assert page.evaluate(folds) == [True] * 5
        page.click("#tasks-folds [data-fold=all]")
        page.click("#tasks-modal .btn-close")
        page.wait_for_selector("#tasks-modal", state="hidden")
        page.click("[data-bs-target='#tasks-modal']")
        until(page, f"() => ({folds})().join() === 'true,true,true,true,true'")
        page.context.close()
        assert not page.errors


# The eyes the open menu lists, but those open of kinds there are none of: each kind, how many there
# are, and whether they're shown
EYES = """() => [...document.querySelectorAll('#tasks-kinds .dropdown-item')]
  .filter((el) => el.checkVisibility())
  .filter((el) => /\\d/.test(el.textContent) || el.ariaPressed === 'false')
  .map((el) => [el.textContent.trim().replace(/ +/g, ' '), el.ariaPressed].join(': '))"""


@pytest.mark.parametrize("width", [320, 1280])
def test_an_eye_for_each_kind_of_task(browser, width):
    """In the footer, before Log at its right edge, the eyes, as the file picker has: one for each
    kind of task, with how many there are, hides them or shows them again, remembered; another
    shows them all. A profile or a site some of whose tasks are hidden stops those shown alone."""

    def group(kind: str, waiting: int) -> dict:
        task = {"id": kind, "what": kind, "began": BEGAN}
        return {"kind": kind, "tasks": [task], "waiting": waiting}

    server = {"profile": ":server", "jobs": [{"id": "downloads", "groups": [group("hashing", 7)]}]}
    groups = [group("sizes", 1), group("pictures", 0)]
    mine = {"profile": "direct", "jobs": [{"id": "done00", "site": "a.b", "groups": groups}]}
    planned: list[dict] = []
    stopped = []
    said = "() => document.querySelector('#tasks-shown').textContent.trim()"
    with serve(finished=1) as site:
        page = open_page(browser, site.url, {"width": width, "height": 700})
        page.route("**/api/tasks", lambda route: route.fulfill(json=planned))
        page.route(
            "**/api/tasks/stop",
            lambda route: (stopped.append(route.request.post_data_json), route.fulfill(json=[])),
        )
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-empty:not(.d-none)")
        assert page.evaluate(said) == "All tasks"
        assert page.is_disabled("#tasks-shown") and page.is_disabled("#tasks-show-all")
        planned.extend([server, mine])
        until(page, f"() => ({said})() === 'All 11 tasks'")
        spots = """() => ['#tasks-show-all', '#tasks-shown', '#open-server-log', '#tasks-tree']
          .map((el) => document.querySelector(el).getBoundingClientRect())
          .map((r) => [r.left, r.right, r.top])"""
        reset, eyes, log, tree = page.evaluate(spots)
        assert reset[2] == eyes[2] == log[2] and eyes[1] < log[0]  # in a line
        assert abs(reset[0] - tree[0]) < 1 and abs(log[1] - tree[1]) < 1  # its edges

        page.click("#tasks-shown")
        eyes = page.evaluate(EYES)
        assert eyes == ["File sizes 2: true", "Thumbnails 1: true", "Hashing 8: true"]
        page.click("#tasks-kinds [data-kind=hashing]")
        page.click("#tasks-kinds [data-kind=sizes]")
        assert page.evaluate(said) == "1 of 11 shown"
        assert page.evaluate(NODES, "task-profile") == [["Direct", True]]
        assert page.evaluate(NODES, "task-group") == [["Thumbnails", True]]
        # (what's hidden isn't counted there: the profile's, the site's and the kind's)
        assert page.evaluate(COUNTS) == ["1 job · 1 running", "1 job · 1 running", "1 running"]
        mine["jobs"][0]["groups"] = groups[1:]  # its sizes are known by now
        until(page, f"() => ({said})() === '1 of 9 shown'")
        eyes = page.evaluate(EYES)
        assert eyes == ["File sizes: false", "Thumbnails 1: true", "Hashing 8: false"]
        page.keyboard.press("Escape")
        until(page, "() => !document.querySelector('#tasks-kinds').checkVisibility()")
        page.click("#tasks-shown")
        page.click("#tasks-kinds [data-kind=pictures]")
        page.wait_for_selector("#tasks-none-shown:not(.d-none)")
        if width == 320:  # (the machine takes three rows: the menu, open, is over it)
            page.keyboard.press("Escape")
        page.click("#tasks-none-shown [data-show-all]")
        assert page.evaluate(said) == "All 9 tasks" and page.is_disabled("#tasks-show-all")

        mine["jobs"][0]["groups"] = groups
        until(page, f"() => ({said})() === 'All 11 tasks'")
        page.click("#tasks-shown")
        page.click("#tasks-kinds [data-kind=sizes]")
        page.reload()  # (remembered)
        page.click("[data-bs-target='#tasks-modal']")
        until(page, f"() => ({said})() === '9 of 11 shown'")
        for node, what in (("profile", {}), ("host", {"site": "a.b"})):
            page.click(f".task-{node}.part > .task-stop")
            until(page, f"() => !!document.querySelector('.task-{node}.stopping')")
            asked = NONE | {"profile": "direct", "kind": "pictures"} | what
            assert stopped.pop() == asked and not stopped
        page.click("#tasks-show-all")
        assert page.evaluate(said) == "All 11 tasks" and not page.query_selector(".part")
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("by", ["mouse", "finger"])
def test_a_task_held_down_keeps_its_place_till_its_click(browser, by):
    """As another's work turns out to have begun before it: the one held down (by a mouse, by a
    finger) stays where it is till it's let go, and is stopped; then they're in their order."""
    a = "a"
    first = {"id": a, "what": "a.jpg", "began": BEGAN}
    then = {"id": "b", "what": "b.jpg", "began": None}
    looks = []

    def answer(route: Any) -> None:
        looks.append(1)
        group = {"kind": "pictures", "tasks": [first, then], "waiting": 0}
        route.fulfill(json=[{"profile": "direct", "jobs": [{"id": "done00", "groups": [group]}]}])

    with serve(finished=1) as site:
        page = open_page(browser, site.url, DESKTOP, has_touch=by == "finger")
        hand = Hand(page) if by == "finger" else None
        page.route("**/api/tasks", answer)
        page.route("**/api/tasks/stop", lambda route: route.fulfill(json=[]))
        page.click("[data-bs-target='#tasks-modal']")
        until(page, f"() => ({ORDER})().join() === 'a,b'")
        stop = ".task-item[data-task=a] > .task-stop"
        page.locator(stop).wait_for()
        until(page, SLID)
        if hand:
            hand.down(stop)
        else:
            box = page.locator(stop).bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
        then["began"] = "2026-12-26T09:00:00+00:00"  # (before the other's)
        till = len(looks) + 2
        while len(looks) < till:
            page.wait_for_timeout(50)
        page.wait_for_timeout(100)  # (drawn, were it to be)
        assert page.evaluate(ORDER) == ["a", "b"]
        with page.expect_request("**/api/tasks/stop") as asked:
            if hand:
                hand.up()
            else:
                page.mouse.up()
        assert asked.value.post_data_json == NONE | {"job": "done00", "kind": "pictures", "task": a}
        until(page, f"() => ({ORDER})().join() === 'b,a'")
        page.context.close()
        assert not page.errors


def test_a_right_click_holds_no_task_where_it_is(browser):
    """(It's for the browser's menu, not a click.)"""
    first = {"id": "a", "what": "a.jpg", "began": BEGAN}
    then = {"id": "b", "what": "b.jpg", "began": None}

    def answer(route: Any) -> None:
        group = {"kind": "pictures", "tasks": [first, then], "waiting": 0}
        route.fulfill(json=[{"profile": "direct", "jobs": [{"id": "done00", "groups": [group]}]}])

    with serve(finished=1) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/tasks", answer)
        page.click("[data-bs-target='#tasks-modal']")
        until(page, f"() => ({ORDER})().join() === 'a,b'")
        until(page, SLID)
        page.click(".task-item[data-task=a] .task-name", button="right")
        then["began"] = "2026-12-26T09:00:00+00:00"  # (before the other's)
        until(page, f"() => ({ORDER})().join() === 'b,a'")
        page.context.close()
        assert not page.errors


def test_a_kind_is_hidden_before_it_comes(browser):
    """Each kind has its eye while there are none of it, too: with downloads alone shown, what's
    made of a file once it's downloaded, the server's own work, doesn't come among them."""

    def group(kind: str) -> dict:
        return {"kind": kind, "tasks": [{"id": kind, "what": kind, "began": BEGAN}], "waiting": 0}

    job = {"id": "done00", "site": "a.b", "groups": [group("download")]}
    mine = {"profile": "direct", "jobs": [job]}
    made = [group("pictures"), group("clips"), group("hashing")]
    planned = [mine]
    said = "() => document.querySelector('#tasks-shown').textContent.trim()"
    with serve(finished=1) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/tasks", lambda route: route.fulfill(json=planned))
        page.click("[data-bs-target='#tasks-modal']")
        until(page, f"() => ({said})() === '1 task'")
        page.click("#tasks-shown")
        for eye in page.query_selector_all("#tasks-kinds [data-kind]:not([data-kind=download])"):
            eye.click()
        assert page.is_enabled("#tasks-show-all")
        planned.insert(0, {"profile": ":server", "jobs": [{"id": "downloads", "groups": made}]})
        until(page, f"() => ({said})() === '1 of 4 shown'")
        assert page.evaluate(NODES, "task-profile") == [["Direct", True]]
        assert page.evaluate(NODES, "task-group") == [["Downloads", True]]
        page.click("#tasks-show-all")
        assert len(page.evaluate(NODES, "task-group")) == 4
        assert page.is_disabled("#tasks-show-all")
        page.context.close()
        assert not page.errors


def test_the_download_folders_work_shows_as_its_own(browser, monkeypatch):
    """What's made of the download folder's files shows in the running tasks as an entry of its
    own: a picture being made, and how many wait; one stopped, the next one is, and the navbar's
    count is told; all of it, none."""
    go, make = threading.Event(), thumbs.from_file

    async def making(*args):
        await asyncio.to_thread(go.wait, 30)
        return await make(*args)

    def jpeg(seed: int) -> bytes:
        scene(seed).save(saved := io.BytesIO(), "JPEG")
        return saved.getvalue()

    def summed(text: str) -> str:
        return f"() => document.querySelector('#tasks-summary').textContent === '· {text}'"

    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(thumbs, "from_file", making)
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
        assert page.evaluate(names, f".task-host {named}") == ["Downloads/"]
        assert page.evaluate(names, f".task-group {named}") == ["Thumbnails"]
        until(page, f"() => ({BADGE})() === '3'")
        page.click("#tasks-tree .task-item .task-stop")  # (the next one's turn)
        until(page, summed("1 running · 1 waiting"))
        until(page, f"() => ({BADGE})() === '2'")
        page.click("#tasks-tree .task-host > .task-stop")  # (all of it)
        until(page, f"() => ({BADGE})() === ''")
        until(page, "() => !document.querySelector('#tasks-tree .task-host')")
        page.context.close()
        assert not page.errors


# --- the machine, at the top -----------------------------------------------------------------

GB = 1 << 30
FIGURES = {
    "cpu": {"used": 86.4, "dlui": 12.2, "cores": 4},
    "memory": {"used": round(2.9 * GB), "total": round(7.7 * GB), "dlui": round(1.1 * GB)},
    "disk": {"used": 37.6, "dlui": 21.4, "speed": 89_000_000, "pending": 242_000_000},
    "load": [2.37, 1.84, 1.12],
    "browsers": {"used": 1, "room": 2},
    "storage": {"used": round(3.2 * GB), "free": round(2.1 * 1024 * GB), "full": 41.7},
}
# Each tile as it reads: its figure, the share in brackets, the detail at its right; its colour
# (amber, red or none); and its bar's segments, as how full each is (in percent)
TILES = """() => Object.fromEntries(
  [...document.querySelectorAll('#tasks-machine [data-gauge]')].map((el) => {
    const text = (s) => el.querySelector(s).textContent;
    const is = (cls) => el.classList.contains(cls);
    const tone = is('hot') ? 'red' : is('warm') ? 'amber' : '';
    const bar = [...el.querySelectorAll('.task-stat-bar > span > i')]
      .map((i) => Math.round(parseFloat(i.style.width)));
    const figure = text('.task-stat-n') + text('.task-stat-unit');
    const [share, of] = [text('.task-stat-share'), text('.task-stat-of')];
    return [el.dataset.gauge, { figure, share, of, tone, bar }];
  }))"""
# Each tile's place: its top and left, whether each of its lines fits on one line (and the detail at
# the right of the first is whole), and whether its label is whole
PLACES = """() => [...document.querySelectorAll('#tasks-machine [data-gauge]')].map((el) => {
  const box = el.getBoundingClientRect();
  const whole = (line) =>
    line.scrollWidth <= line.clientWidth && line.getBoundingClientRect().height < 32;
  const lines = '.task-stat-head, .task-stat-of, .task-stat-value';
  const fits = [...el.querySelectorAll(lines)].every(whole);
  const named = whole(el.querySelector('.task-stat-head > span'));
  const [top, left] = [Math.round(box.top), Math.round(box.left)];
  return { gauge: el.dataset.gauge, top, left, fits, named };
})"""
TOP = "(s) => Math.round(document.querySelector(s).getBoundingClientRect().top)"


def tile(figure: str, share: str, of: str, tone: str, *bar: int) -> dict:
    return {"figure": figure, "share": share, "of": of, "tone": tone, "bar": list(bar)}


def busy(jobs: int) -> list[dict]:
    """Enough tasks to scroll: ``jobs`` downloads under way, each its own site."""
    task = {"id": "t", "what": "38%", "began": BEGAN}
    group = {"kind": "download", "tasks": [task], "waiting": 0}
    made = [{"id": f"{n:010x}", "site": f"site{n}.test", "groups": [group]} for n in range(jobs)]
    return [{"profile": "direct", "jobs": made}]


def open_tasks(page, figures: dict, tasks: list[dict] | None = None) -> None:
    page.route("**/api/machine", lambda route: route.fulfill(json=figures))
    page.route("**/api/tasks", lambda route: route.fulfill(json=tasks or []))
    page.click("[data-bs-target='#tasks-modal']")
    page.wait_for_selector("#tasks-modal.show")
    until(page, SLID)  # (in its place: it slides down as it opens)
    shown = "document.querySelector('[data-gauge=cpu] .task-stat-n').textContent !== '—'"
    until(page, f"() => {shown}")


@pytest.mark.parametrize(
    ("width", "rows"),
    [
        (1280, ["cpu memory disk load browsers storage"]),
        (412, ["cpu memory disk", "load storage browsers"]),
        (360, ["cpu memory", "disk load", "storage browsers"]),
    ],
)
def test_the_machine_is_at_the_top_in_a_row_or_as_many_as_fit(browser, width, rows):
    """CPU, memory, disk and load, with dl-ui's share in brackets, its browsers in use of how many
    there's room for, and what its own files take: in a row on a desktop; on a phone three in one,
    or two, in an order of their own; each line whole."""
    with serve() as site:
        page = open_page(browser, site.url, {"width": width, "height": 800})
        open_tasks(page, FIGURES, busy(3))
        tiles = page.evaluate(TILES)
        gb = "\u00a0GB"
        assert tiles == {
            "cpu": tile("86%", "(12%)", "4 cores", "amber", 86),
            "memory": tile("2.9GB", f"(1.1{gb})", f"of 7.7{gb}", "", 38),
            "disk": tile("38%", "(21%)", "84.9\u00a0MB/s", "", 38),
            "load": tile("2.37", "", "1.84 · 1.12", "", 59),
            "browsers": tile("1", "", "of 2", "", 100, 0),
            "storage": tile("3.2GB", "", "2.1\u00a0TB free", "", 42),
        }
        places = page.evaluate(PLACES)
        assert all(place["fits"] and place["named"] for place in places), places
        found: dict[float, list] = {}
        for place in sorted(places, key=lambda place: (place["top"], place["left"])):
            found.setdefault(place["top"], []).append(place["gauge"])
        assert [" ".join(row) for row in found.values()] == rows
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("width", [320, 360, 390, 412, 1000])
def test_each_line_of_the_machine_stays_whole_however_narrow(browser, width):
    """Long figures on narrow phones, and in a small desktop's window: the text shrinks with its
    card, and on the narrowest cards the icons go, so that no line wraps and no figure is cut (a
    label gives way first)."""
    worst = {
        "cpu": {"used": 100.0, "dlui": 100.0, "cores": 16},
        "memory": {"used": round(12.3 * GB), "total": round(15.6 * GB), "dlui": round(10.2 * GB)},
        "disk": {"used": 100.0, "dlui": 100.0, "speed": 402 << 20, "pending": 0},
        "load": [12.34, 10.11, 19.87],
        "browsers": {"used": 8, "room": 8},
        "storage": {"used": 125 * GB, "free": 850 * GB, "full": 87.0},
    }
    with serve() as site:
        page = open_page(browser, site.url, {"width": width, "height": 800})
        open_tasks(page, worst)
        places = page.evaluate(PLACES)
        assert all(place["fits"] for place in places), places
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("width", [390, 1280])
def test_the_machine_stays_put_as_the_tasks_scroll(browser, width):
    with serve() as site:
        page = open_page(browser, site.url, {"width": width, "height": 700})
        open_tasks(page, FIGURES, busy(40))
        until(page, "() => document.querySelectorAll('#tasks-tree .task-host').length === 40")
        machine, first = page.evaluate(TOP, "#tasks-machine"), page.evaluate(TOP, ".task-host")
        body = "document.querySelector('#tasks-modal .modal-body')"
        page.evaluate(f"() => {{ {body}.scrollTop = 400; }}")
        until(page, f"() => ({TOP})('.task-host') < {first - 300}")  # (the tasks went up)
        assert page.evaluate(TOP, "#tasks-machine") == machine
        page.context.close()
        assert not page.errors


def test_the_machines_colours_and_what_isnt_known(browser):
    """Amber from 75%, red from 90% (Storage by how full the disk is); Browsers amber with all of
    them in use, and a dash with no browser container ("of 0"); dl-ui's share left out while it
    isn't known, a dash for what a kernel doesn't tell or isn't measured yet, and for every figure
    where the machine can't be read. Asked for while the window is open, never after."""
    figures = {**FIGURES}
    asked = []

    def shows(page, gauge: str, **said: object) -> None:
        tile = f"({TILES})()[{json.dumps(gauge)}]"
        same = "([k, v]) => JSON.stringify(tile[k]) === JSON.stringify(v)"
        wanted = json.dumps(said)
        until(
            page, f"() => {{ const tile = {tile}; return Object.entries({wanted}).every({same}); }}"
        )

    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        page.on("request", lambda request: "/api/machine" in request.url and asked.append(1))
        open_tasks(page, figures)
        figures["cpu"] = {"used": 74.9, "dlui": None, "cores": 4}
        shows(page, "cpu", figure="75%", share="", tone="")  # (74.9: under 75)
        figures["cpu"] = {"used": 75.0, "dlui": 3.0, "cores": 4}
        shows(page, "cpu", tone="amber", share="(3%)")
        figures["cpu"] = {"used": 90.0, "dlui": 3.0, "cores": 1}
        shows(page, "cpu", tone="red", of="1 core")
        figures["browsers"] = {"used": 2, "room": 2}
        shows(page, "browsers", figure="2", of="of 2", tone="amber", bar=[100, 100])
        figures["browsers"] = {"used": 0, "room": 0}
        shows(page, "browsers", figure="—", of="of 0", tone="", bar=[0])
        figures["disk"] = {"used": None, "dlui": None, "speed": 3 << 20, "pending": 0}
        shows(page, "disk", figure="—", share="", of="3.0\u00a0MB/s", tone="", bar=[0])
        figures["disk"] = {"used": 92.0, "dlui": None, "speed": None, "pending": 0}
        shows(page, "disk", figure="92%", share="", of="", tone="red")
        figures["storage"] = {"used": None, "free": 5 * GB, "full": 76.2}
        shows(page, "storage", figure="—", of="5.0\u00a0GB free", tone="amber", bar=[76])
        figures["storage"] = {"used": 0, "free": 5 * GB, "full": 91.0}
        shows(page, "storage", figure="0B", tone="red")
        figures.update(cpu=None, memory=None, disk=None, load=None, storage=None)
        for gauge in ("cpu", "memory", "disk", "load", "storage"):
            shows(page, gauge, figure="—", share="", of="", bar=[0])
        page.keyboard.press("Escape")
        page.wait_for_selector("#tasks-modal", state="hidden")
        before = len(asked)
        page.wait_for_timeout(1500)
        assert len(asked) == before  # (not while it's closed)
        page.context.close()
        assert not page.errors
