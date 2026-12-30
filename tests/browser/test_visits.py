"""A visit to a site that checks who comes (docs/BROWSER.md): the browser's image gets past
its check, or has the user do so, and says what the site let it in with."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest

from dlui import look
from tests.browser.hosts import HCAPTCHA
from tests.browser.test_image import solve
from tests.support.checked import BOX, SITE, Checked, gallery, page

LINK = f"https://{SITE}/g/holiday"
CHALLENGE = HCAPTCHA.replace("})</script>", "  if (data === 'good') passed(data); })</script>")


@pytest.fixture
def site() -> Iterator[Checked]:
    with Checked() as started:
        gallery(started)
        yield started


def visit(half, site: Checked, link: str = LINK, **more: object):
    return half.run(link, None, site.port, visit=True, **more)


def let_in(site: Checked, ended: dict) -> bool:
    """Whether what it says it was let in with is what the site gave it."""
    assert ended["how"] == "in", ended.get("why")
    (cookie,) = ended["cookies"]
    assert (cookie["name"], cookie["domain"], cookie["http"]) == ("cf_clearance", SITE, True)
    return cookie["value"] in site.let_in


def test_a_site_that_checks_who_comes_lets_it_in(half, site):
    """By the site's own scripts, with nobody asked for anything. It goes by the name that dl-ui's
    tools do, which are to be taken for it."""
    assert half.hello["visit"] is True
    with visit(half, site) as run:
        ended = run.next("ended")
    assert let_in(site, ended) and "captcha" not in run.heard
    assert ended["agent"] == look.AGENT and ended["address"] == LINK
    assert [came.status for came in site.asked("/g/holiday")] == [403, 200]


def test_what_isnt_a_page_lets_it_in_too(half, site):
    """The address that turned a tool down may be one that a page's script asks."""
    with visit(half, site, f"https://{SITE}/api/link") as run:
        ended = run.next("ended")
    assert let_in(site, ended)
    assert [came.status for came in site.asked("/api/link")] == [403, 405]


def test_a_box_to_tick_is_ticked_here(half, site):
    """Nobody's asked for a tap that's always the same one."""
    site.box = BOX
    with visit(half, site) as run:
        assert run.next("pressed")["step"] == "the captcha box"
        ended = run.next("ended")
    assert let_in(site, ended)


def test_a_box_that_a_tick_isnt_enough_for_is_the_users(half, site):
    """It's ticked here once: there still, it's shown, and what the user does with it goes."""
    site.box, site.ticks = BOX, 2
    with visit(half, site) as run:
        run.next("pressed")
        shown = run.next("captcha")
        assert shown["picture"] and (shown["width"], shown["height"]) == (300, 65)
        time.sleep(0.5)
        run.tap(26, 32)
        ended = run.next("ended")
    assert let_in(site, ended) and "pressed" not in run.heard[1 + run.heard.index("pressed") :]


def test_a_challenge_behind_the_box_is_the_users(half, site):
    site.box = CHALLENGE
    with visit(half, site) as run:
        run.next("pressed")
        solve(run, 400)
        ended = run.next("ended")
    assert let_in(site, ended)


def test_a_site_that_doesnt_let_it_in_is_the_users_to_take_over(half, site):
    """However many pages it takes for its check, it's given so long, and no longer. An ad that
    opens over it as they press something isn't the site, letting them in."""
    site.box = """<p>No way in</p><script>
      setTimeout(() => location.reload(), 5000);
      onclick = () => { open("https://ads.test/"); fetch("/pressed"); };
    </script>"""
    site.routes["/"] = lambda came: page("Buy!")
    with visit(half, site, hold=True) as run:
        stuck = run.next("stuck")
        assert stuck["why"] == "the site blocked the browser"
        assert len(site.asked("/g/holiday")) > 5
        until = time.monotonic() + 30
        while not site.asked("/pressed"):  # (pressed as it's loaded anew, it's for nothing)
            assert time.monotonic() < until, "it was never pressed"
            run.click(500, 500)
            time.sleep(0.5)
        site.checks = lambda came: False  # (as they get past it, their way)
        ended = run.next("ended")
    assert (ended["how"], ended["address"], ended["cookies"]) == ("in", LINK, [])
