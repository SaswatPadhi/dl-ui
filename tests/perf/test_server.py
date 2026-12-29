"""What dl-ui itself takes: to start, to answer, to trash files and put them back, and at rest."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from tests.perf.conftest import BIG_ID, PER_TAB, Cost, Costs, DlUi, Library
from tests.web.conftest import DESKTOP, until

QUIET = 30  # s at rest, measured


def test_it_starts(library: Library, costs: Costs, tmp_path: Path) -> None:
    """The first time, with every file to compare with every other, and the next, with what was
    found then kept."""

    def starts() -> list[Cost]:
        config = tmp_path / str(time.monotonic_ns())
        shutil.copytree(library.config, config)
        dlui = DlUi(library._replace(config=config))
        _, first, longest = dlui.compared()
        memory = dlui.memory()
        time.sleep(5)  # (till it has kept that: stopped before, it'd compare them all again)
        dlui.stop()
        database = (config / "dlui.db").stat().st_size / 1e6
        dlui = DlUi(library._replace(config=config))
        there, _, _ = dlui.compared()
        dlui.stop()
        return [
            Cost("First start: all files compared", first, 90, "s"),
            Cost("First start: the longest wait for an answer", longest, 2, "s"),
            Cost("First start: memory", memory, 500, "MB"),
            Cost("First start: the database", database, 20, "MB"),
            Cost("Next start: the duplicates are there", there, 30, "s"),
        ]

    costs.check(starts)


def test_it_answers(dlui: DlUi, costs: Costs) -> None:
    """What the page asks for as it loads, and as its windows open."""
    paths = [
        *(
            "state",
            "tasks",
            f"jobs/{BIG_ID}/items",
            "files",
            "files?path=notes",
            "files?path=removed",
        ),
        *("dupes/sets", "dupes?path=removed/00001.jpg", "trash"),
    ]

    def answers() -> list[Cost]:
        return [Cost(f"GET /api/{path}", dlui.ask(f"/api/{path}")[1], 1, "s") for path in paths]

    costs.check(answers)


@pytest.mark.skipif(not shutil.which("7zz"), reason="7-Zip isn't installed")
def test_it_lists_a_zip(dlui: DlUi, library: Library, costs: Costs) -> None:
    """A zip of twenty thousand files, opened as a folder: its list, read anew from it."""
    path = "files?path=archives/big.zip"

    def lists() -> list[Cost]:
        os.utime(library.downloads / "archives" / "big.zip")  # (not the list kept of it)
        return [Cost(f"GET /api/{path}", dlui.ask(f"/api/{path}")[1], 4, "s")]

    costs.check(lists)


def test_it_trashes(dlui: DlUi, costs: Costs) -> None:
    """Duplicates, five hundred of one picture, as the page has them go: to the trash, and back."""
    stays, *copies = [{"path": f"removed/{n:05d}.jpg"} for n in range(501)]

    def goes() -> list[Cost]:
        trashing, gone = 0.0, []
        for at in range(0, len(copies), 100):
            body = {"sets": [{"file": stays, "copies": copies[at : at + 100]}]}
            said, took = dlui.ask("/api/dupes/sets/trash", body)
            trashing += took
            gone += [entry["id"] for entry in said["entries"]]
        said, putting_back = dlui.ask("/api/trash/restore", {"ids": gone})
        assert len(gone) == len(said["restored"]) == len(copies)
        return [
            Cost("500 duplicates trashed", trashing, 6, "s"),
            Cost("and put back", putting_back, 6, "s"),
        ]

    costs.check(goes)


def test_it_rests(browser: Any, library: Library, costs: Costs, tmp_path: Path) -> None:
    """With nothing to do, all files compared: what it takes of a core meanwhile (its own work done
    by itself, every so often), with no page open, then with one showing the queue."""
    config = tmp_path / "config"
    shutil.copytree(library.config, config)
    dlui = DlUi(library._replace(config=config))
    dlui.compared()
    context = browser.new_context(viewport=DESKTOP)
    page = context.new_page()

    def rests() -> list[Cost]:
        before = dlui.cpu()
        time.sleep(QUIET)
        alone = dlui.cpu() - before
        page.goto(dlui.url)
        until(page, f"() => document.querySelectorAll('#jobs .job').length >= {PER_TAB}")
        before = dlui.cpu()
        page.wait_for_timeout(QUIET * 1000)
        shown = dlui.cpu() - before
        page.goto("about:blank")
        return [
            Cost(f"At rest, {QUIET} s: no page open", alone, 3, "s of a core"),
            Cost(f"At rest, {QUIET} s: the queue shown", shown, 3, "s of a core"),
        ]

    try:
        costs.check(rests)
    finally:
        context.close()
        dlui.stop()
