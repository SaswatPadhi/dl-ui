"""CSS selectors on what a recording has of a page (filehosts/selectors.py)."""

from __future__ import annotations

import pytest

from dlui.filehosts.selectors import Unknown, matches

# <html><body class="home en"><form id="F1" name="get"><div class="box free-download">
#   <button class="btn btn-big" data-testid="go" disabled>, <a href="/get/1?x=y" lang="en-US">
NODES = {
    1: (0, "html", {}),
    2: (1, "body", {"class": "home en"}),
    3: (2, "form", {"id": "F1", "name": "get"}),
    4: (3, "div", {"class": "box free-download"}),
    5: (4, "button", {"class": "btn btn-big", "data-testid": "go", "disabled": ""}),
    6: (4, "a", {"href": "/get/1?x=y", "lang": "en-US", "title": "It's: a, b"}),
}


@pytest.mark.parametrize(
    ("selector", "named"),
    [
        ("button", [5]),
        ("BUTTON.btn", [5]),
        ("*", [1, 2, 3, 4, 5, 6]),
        ("#F1", [3]),
        (".btn.btn-big, a", [5, 6]),
        ("#F1 a", [6]),
        ("#F1 > a", []),
        ("#F1>div > a", [6]),
        ("html .home form[name=get] .box button", [5]),
        ("form.free-download a", []),
        ("[data-testid=go]", [5]),
        ("[data-testid='go'][disabled]", [5]),
        ('a[title="It\'s: a, b"]', [6]),
        ("[href^='/get/']", [6]),
        ("[href$=y], [href*='nope']", [6]),
        ("[lang|=en]", [6]),
        ("[class~=free-download]", [4]),
        ("[data-testid=GO i]", [5]),
        ("[data-testid=GO]", []),
        (".box :not(button)", [6]),
        (".box > :is(button, .none, [href])", [5, 6]),
        ("form :where(.btn)", [5]),
        ("div#F1", []),
        ("#\\46 1", []),
        (".box + a, [href], a:hover", [6]),  # (told by one of them)
    ],
)
def test_what_a_selector_names(selector, named):
    of = [6] if "+" in selector else NODES
    assert [n for n in of if matches(selector, n, NODES)] == named


def test_its_told_at_once_whatever_is_asked():
    """Names that aren't in English, and not closed, or much space (which other alphabets' isn't:
    it's a letter of a name); elements that are in one another, as only a browser gone wrong says;
    and many words, for elements that are deep in others."""
    for many in ("\u00e9" * 200, "a" + " " * 200_000 + "!", "\u00a0" * 20_000):
        endless = f"[title={many}"
        with pytest.raises(Unknown):
            matches(endless, 6, NODES)
    assert matches("[lang = en-us i ]", 6, NODES)
    assert matches("#\u00e9t\u00e9-1", 1, {1: (0, "a", {"id": "\u00e9t\u00e9-1"})})
    assert matches("a [title=\u00a0x]", 2, {1: (0, "a", {}), 2: (1, "b", {"title": "\u00a0x"})})
    around = {1: (2, "a", {}), 2: (3, "div", {}), 3: (2, "div", {})}
    assert matches("div div a", 1, around) and not matches("p a", 1, around)
    deep = {n: (n + 1, "div", {}) for n in range(1, 400)}
    assert matches("div " * 9 + "div", 1, deep) and not matches("p " + "div " * 9 + "div", 1, deep)


@pytest.mark.parametrize(
    "selector",
    [
        *("", "a:nth-child(2)", ".box + a", "a ~ button", "a:hover", "div >", "> a", "a,"),
        *("a::before", ":not(form a)", "[href", ":is(a", "a)", "div:has(a)", "button, a:hover"),
        pytest.param(":not(" * 5000 + "a" + ")" * 5000, id="many in one another"),
    ],
)
def test_what_cant_be_told(selector):
    with pytest.raises(Unknown):
        matches(selector, 6, NODES)
