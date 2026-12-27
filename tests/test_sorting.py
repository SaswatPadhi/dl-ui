"""The queue's sorts (dlui.queue.sorting): names as people read them, sizes as the jobs' cards show
them, and each sort either way round, those that tie as they were."""

from __future__ import annotations

from typing import Any

import pytest

from dlui.queue.sorting import SORTS, natural, shown_size, sort_jobs
from dlui.store import Job


def job(name: str = "", **fields: Any) -> Job:
    fields.setdefault("tool", "dummy")
    return Job(id=name or "j", url=f"https://a.b/{name}", requested_tool="auto", **fields)


def test_names_sort_as_people_read_them():
    """By letter whatever its case or accents, numbers by value however long they are (in any
    script; superscripts as digits), ties as written."""
    names = ["Zebra", "part 2", "Part 10", "éclair", "Eclair", "banana", "x007", "x7", "x٣", "x²"]
    names += ["v" + "1" + "0" * 5000, "v" + "9" * 5000, "  apple", "File 10.mp4", "File 9.mp4"]
    assert sorted(names, key=natural) == [
        "  apple",
        "banana",
        "Eclair",
        "éclair",
        "File 9.mp4",
        "File 10.mp4",
        "part 2",
        "Part 10",
        "v" + "9" * 5000,
        "v" + "1" + "0" * 5000,
        "x²",
        "x٣",
        "x007",
        "x7",
        "Zebra",
    ]
    assert natural("Éclair")[0] == natural("eclair")[0]  # (then as written)


LISTED = {"state": "ready", "total": 4, "selected": 3, "done": 1, "gone": 0}
SIZES = {"size": 3000, "done_size": 1000, "size_all": 4000}


@pytest.mark.parametrize(
    ("status", "stats", "listing", "file_count", "one_file", "size"),
    [
        # Running: what it's to download all told, as its tool or its listing says; else at
        # least what it has
        ("running", {"bytes_total": 5000, "bytes_done": 10}, None, 0, False, 5000),
        ("running", {"bytes_done": 10}, LISTED | SIZES, 0, False, 3000),
        ("running", {"bytes_done": 10}, None, 0, False, 10),
        ("running", {}, None, 0, False, None),
        # Listed: its chosen files (a waiting one's as they're found); a completed one that
        # lacks some (not chosen), all of them
        ("paused", {}, LISTED | SIZES, 0, False, 3000),
        ("queued", {}, {**LISTED, **SIZES, "state": "listing"}, 0, False, 3000),
        ("failed", {}, LISTED | SIZES, 0, False, 3000),
        ("failed", {"saved": 9}, {**LISTED, **SIZES, "state": "listing"}, 0, False, 9),
        ("completed", {"saved": 9}, LISTED | SIZES, 0, False, 4000),
        ("completed", {"saved": 9}, {**LISTED, **SIZES, "total": 3, "done": 3}, 0, False, 3000),
        ("completed", {}, {**LISTED, **SIZES, "selected": 0}, 0, False, 3000),
        ("paused", {}, {**LISTED, "size": 0, "done_size": 0}, 0, False, None),
        ("paused", {}, {**LISTED, "size": 0, "done_size": 700}, 0, False, 700),
        # Completed (or failed for some of its files alone), not listed (or curl's, whose listing
        # is its one file): what its files take
        ("completed", {"saved": 7000, "bytes_total": 5}, None, 3, False, 7000),
        ("completed", {"saved": 7000}, LISTED | SIZES, 1, True, 7000),
        ("completed", {"bytes_total": 5000, "bytes_done": 10}, None, 1, False, 5000),
        ("completed", {"bytes_done": 10}, None, 0, False, 10),
        ("completed", {"bytes_total": 5000}, None, 2, False, None),  # (before 3.4: its last run's)
        ("completed", {"saved": 0}, None, 1, False, None),
        # Not running, not listed, nor ended well: nothing said
        ("queued", {"bytes_total": 5000}, None, 0, False, None),
        ("cancelled", {"saved": 5000}, None, 2, False, None),
        ("failed: why", {"saved": 5000}, None, 2, False, None),
    ],
)
def test_a_jobs_size_is_as_its_card_says(status, stats, listing, file_count, one_file, size):
    status, _, error = status.partition(": ")
    fields = {"stats": stats, "listing": listing, "file_count": file_count, "error": error or None}
    assert shown_size(job(status=status, **fields), one_file) == size


TOOLS = {"y": "yt-dlp", "c": "curl", "g": "gallery-dl"}


def order(jobs: list[Job], sort: dict[str, Any]) -> list[str]:
    return [j.id for j in sort_jobs(jobs, sort, lambda j: TOOLS[j.tool], lambda j: j.tool == "c")]


def sized(name: str, size: int | None, tool: str = "y", **fields: Any) -> Job:
    listing = None if size is None else {"state": "ready", "total": 1, "selected": 1, "size": size}
    return job(name, tool=tool, status="paused", listing=listing, **fields)


def test_each_sort_either_way_those_that_tie_as_they_were():
    jobs = [
        sized("a", 300, title="Part 10", added_at="2026-01-03", finished_at=None),
        sized("b", None, title=None, added_at="2026-01-01", finished_at="2026-02-01"),
        sized("c", 100, title="part 2", added_at="2026-01-02", finished_at="2026-02-03"),
        sized("d", 300, title="  ", added_at="2026-01-04", finished_at="2026-02-02"),
        sized("e", None, title="banana", added_at="2026-01-05", finished_at=None),
    ]
    assert order(jobs, {"by": "name", "order": "asc"}) == ["e", "c", "a", "b", "d"]
    assert order(jobs, {"by": "name", "order": "desc"}) == ["a", "c", "e", "b", "d"]
    assert order(jobs, {"by": "size", "order": "desc"}) == ["a", "d", "c", "b", "e"]
    assert order(jobs, {"by": "size", "order": "asc"}) == ["c", "a", "d", "b", "e"]
    assert order(jobs, {"by": "added", "order": "desc"}) == ["e", "d", "a", "c", "b"]
    assert order(jobs, {"by": "added", "order": "asc"}) == ["b", "c", "a", "d", "e"]
    # Those not finished as if just now
    assert order(jobs, {"by": "saved", "order": "desc"}) == ["a", "e", "c", "d", "b"]
    assert order(jobs, {"by": "saved", "order": "asc"}) == ["b", "d", "c", "a", "e"]


def test_by_status_downloading_first_or_last():
    """Downloading, waiting, paused, failed, cancelled, then completed jobs ("asc": the other way
    round), those of a kind as they were."""
    statuses = ["completed", "paused", "running", "failed", "queued", "cancelled", "paused"]
    jobs = [job(f"{n}", status=status) for n, status in enumerate(statuses)]

    def by(order: str) -> list[str]:
        return [j.id for j in sort_jobs(jobs, {"by": "status", "order": order}, str, bool)]

    assert by("desc") == ["2", "4", "1", "6", "3", "5", "0"]
    assert by("asc") == ["0", "5", "3", "1", "6", "4", "2"]


def test_by_tool_then_within_each_by_another_sort():
    """Tools by name, A to Z (or Z to A), each one's jobs as the sort within has them: those
    with none of its key last within their tool."""
    jobs = [
        sized("y1", 100, "y"),
        sized("c1", None, "c"),
        sized("g1", 200, "g"),
        sized("y2", 300, "y"),
        sized("c2", 50, "c"),
        sized("g2", None, "g"),
    ]
    within = {"by": "size", "order": "desc"}
    by_tool = {"by": "tool", "order": "asc", "then": within}
    assert order(jobs, by_tool) == ["c1", "c2", "g1", "g2", "y2", "y1"]
    # (curl's listing is its one file: its card shows no size of it, nor does its sort)
    assert order(jobs, by_tool | {"order": "desc"}) == ["y2", "y1", "g1", "g2", "c1", "c2"]
    assert order(jobs, by_tool | {"then": {"by": "size", "order": "asc"}}) == [
        "c1",
        "c2",
        "g1",
        "g2",
        "y1",
        "y2",
    ]


def test_by_profile_then_within_each_by_another_sort():
    """Proxy profiles by name as their cards' badges have them (Direct's, an unknown one's id), A
    to Z (or Z to A), each one's jobs as the sort within has them."""
    names = {"direct": "Direct", "p1": "Home SSH", "p2": "away"}
    jobs = [
        sized("h1", 100, proxy_id="p1"),
        sized("d1", 300, proxy_id="direct"),
        sized("a1", 50, proxy_id="p2"),
        sized("h2", 200, proxy_id="p1"),
        sized("d2", None, proxy_id="direct"),
        sized("a2", 500, proxy_id="p2"),
        sized("g1", 10, proxy_id="gone"),  # (a profile deleted since: by its id)
    ]

    def by(sort: dict[str, Any]) -> list[str]:
        name = lambda j: names.get(j.proxy_id, j.proxy_id)  # noqa: E731
        return [j.id for j in sort_jobs(jobs, sort, str, lambda j: False, name)]

    within = {"by": "size", "order": "desc"}
    by_profile = {"by": "profile", "order": "asc", "then": within}
    assert by(by_profile) == ["a2", "a1", "d1", "d2", "g1", "h2", "h1"]
    assert by(by_profile | {"order": "desc"}) == ["h2", "h1", "g1", "d1", "d2", "a2", "a1"]
    assert by(by_profile | {"then": {"by": "size", "order": "asc"}}) == [
        "a1",
        "a2",
        "d1",
        "d2",
        "g1",
        "h1",
        "h2",
    ]


def test_each_sort_is_first_done_the_way_most_wanted():
    assert SORTS == {
        "status": "desc",
        "added": "desc",
        "saved": "desc",
        "name": "asc",
        "size": "desc",
        "tool": "asc",
        "profile": "asc",
    }
