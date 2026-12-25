"""File hosts, by their parts: which links are theirs and what those are of (``filehosts.hosts``),
what the browser's container says, as far as it's taken (``filehosts.browser``), and a file asked
for as its Firefox would have (``downloaders/filehost_run.py``), from a stand-in host."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from dlui.filehosts import browser
from dlui.filehosts.hosts import KNOWN, PLUGINS, Hosts

# --- whose links are whose ------------------------------------------------------------------------

FIRST = {
    "name": "First",
    "links": r"^https?://(www\.)?first\.test/file/(?<id>\w+)(/(?<name>[^/?#]+?)(\.html?)?)?/?([?#]|$)",
    "between": 3600,
    "pages": r"^https?://(www\.)?first\.test/",
    "steps": [{"press": "a.free"}],
}


def plugins(config: Path, **given: Any) -> Hosts:
    """Those a dl-ui finds in its /config."""
    folder = config / PLUGINS
    folder.mkdir(parents=True, exist_ok=True)
    for name, recipe in given.items():
        text = recipe if isinstance(recipe, str) else json.dumps(recipe)
        (folder / f"{name}.json").write_text(text)
    KNOWN.look(config)
    return KNOWN


@pytest.fixture(autouse=True)
def none_after(tmp_path) -> Iterator[None]:
    yield
    KNOWN.look(tmp_path / "none")


def test_plugins_are_taken_as_they_are_now(tmp_path):
    """Changed, added or gone, while dl-ui runs; one can be like another; and one that isn't a
    recipe says why."""
    given = {
        "first": FIRST,
        "sister": {"like": "first", "name": "Sister", "links": "^https?://sister\\.test/"},
        "nameless": {"links": "x"},
        "wrong": {"name": "Wrong", "links": "("},
        "orphan": {"like": "nobody", "name": "Orphan"},
        "never": {"name": "Never", "links": "x", "between": "an hour"},
        "broken": "{",
        "list": "[]",
        "huge": json.dumps({**FIRST, "notes": "x" * (1 << 20)}),
    }
    hosts = plugins(tmp_path, **given)
    (tmp_path / PLUGINS / "notes.txt").write_text("not one")
    assert hosts.of("https://sister.test/a").recipe == {k: FIRST[k] for k in ("pages", "steps")}
    assert hosts.of("https://sister.test/a").between == 3600
    assert hosts.plugins == sorted(given)
    assert set(hosts.wrong) == set(given) - {"first", "sister"}
    assert "nobody" in hosts.wrong["orphan"] and "pattern" in hosts.wrong["wrong"]
    hosts = plugins(tmp_path, first={**FIRST, "name": "First, mended"}, wrong=FIRST)
    assert hosts.of("https://first.test/file/a").name == "First, mended"
    assert "wrong" not in hosts.wrong
    (tmp_path / PLUGINS / "first.json").unlink()
    (tmp_path / PLUGINS / "wrong.json").unlink()
    KNOWN.look(tmp_path)
    assert hosts.of("https://first.test/file/a") is None and "sister" in hosts.wrong


# --- what the container says ----------------------------------------------------------------------

GET = {"url": "https://media.test/a", "method": "GET", "headers": [["Host", "media.test"]]}


def test_a_files_request_is_taken_as_it_is():
    given = {"headers": [["Host", "media.test"]], "url": "https://media.test/a"}
    assert browser.link(GET) == {**given, "body": None, "asked": False}
    form = {**GET, "method": "POST", "body": "a=1&b=%20", "asked": True}
    assert browser.link(form) == {**given, "body": "a=1&b=%20", "asked": True}
    assert browser.link({**GET, "method": "POST"})["body"] == ""


@pytest.mark.parametrize(
    "wrong",
    [
        {"url": "file:///etc/passwd"},
        {"url": "https://media.test/a\nX: 1"},
        {"method": "PUT"},
        {"body": "a=1"},  # (a GET's)
        {"method": "POST", "body": "a=1\r\n\r\nGET /"},
        {"method": "POST", "body": {"a": 1}},
        {"headers": []},
        {"headers": None},
        {"headers": [["X"]]},
        {"headers": [["X", 1]]},
        {"headers": [["X", "1\r\nHost: elsewhere"]]},
        {"headers": [["X: 1\r\nY", "1"]]},
        {"headers": [["", "1"]]},
        {"headers": [["X y", "1"]]},
        {"headers": [["X", "\x01"]]},
        {"headers": [["X", "1"]] * 101},
    ],
)
def test_what_isnt_a_files_request(wrong):
    assert browser.link({**GET, **wrong}) is None


def test_words_and_numbers():
    assert browser.words("  a\n b\tc ", 3) == "a b" and len(browser.words("x" * 9000)) == 500
    assert browser.words(7) is None and browser.words(" \n") is None
    assert [browser.number(n) for n in (True, "1", None, float("nan"), -1)] == [None] * 5
    assert browser.number(float("inf")) is None and browser.number(10**9) == 7 * 86400
