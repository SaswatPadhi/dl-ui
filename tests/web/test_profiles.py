"""Proxy profiles in Settings and in the link box's menu: each one's dot and line as its checks come
while they're shown (queue/liveness.py); its star; its form, in its card's place as it's edited, or
in the last row's as one's added; and its own browser, from its card (a stand-in's:
queue/browsing.py)."""

from __future__ import annotations

import queue
import socket
import threading
from typing import Any

from tests.support.browser import Over, Visit
from tests.support.servers import GEO
from tests.web.conftest import DESKTOP, until
from tests.web.test_inspect import NEAR, RED
from tests.web.test_solve import solving  # noqa: F401

SEND = """async ([method, path, body]) => (await fetch(path, {method, headers: {'content-type':
  'application/json'}, body: JSON.stringify(body)})).status"""
AWAY = {"name": "Away", "url": "socks5h://127.0.0.1:9"}  # (nothing's there: it doesn't work)
OPEN = "() => document.querySelector('#inspect').open"


def proxies(page: Any) -> None:
    """Settings' Proxy profiles, open."""
    page.click("[data-bs-target='#settings-modal']")
    page.wait_for_selector("#settings-modal.show")
    page.click("#tab-btn-proxies")


CHIPS = "document.querySelectorAll('#proxy-list .proxy-row .badge')"
NAMED = f"[...{CHIPS}].map((chip) => chip.textContent.trim())"
NO_FORM = "!document.querySelector('#proxy-list #proxy-form')"


def live(id_: str, how: str) -> str:
    dot = f"document.querySelector('#proxy-list [data-live=\"{id_}\"]')"
    return f"() => {dot}?.classList.contains('{how}')"


def test_each_profile_says_whether_it_works_while_its_shown(solving, socks_proxy):  # noqa: F811
    """Settings: Direct's dot is green, its line what its check found; a profile that doesn't work,
    red, and why; one that goes to another proxy, gray with no line till that one answers. In the
    link box's menu, as links are in the box: each profile's dot too."""
    page = solving.page(DESKTOP)
    assert page.evaluate(SEND, ["POST", "api/proxies", AWAY]) == 201
    proxies(page)
    until(page, live("direct", "up"), timeout=20000)
    until(page, live("away", "down"), timeout=20000)
    line = "(id) => document.querySelector(`[data-live-line='${id}']`).textContent"
    assert GEO["ip"] in page.evaluate(line, "direct")
    assert page.evaluate(line, "away") and GEO["ip"] not in page.evaluate(line, "away")
    with socket.create_server(("127.0.0.1", 0)) as silent:  # (it never answers)
        moved = {**AWAY, "url": f"socks5h://127.0.0.1:{silent.getsockname()[1]}"}
        assert page.evaluate(SEND, ["PUT", "api/proxies/away", moved]) == 200
        until(page, live("away", "wait"))
        assert page.evaluate(line, "away") == ""
        moved = {**AWAY, "url": socks_proxy.url("socks5h")}
        assert page.evaluate(SEND, ["PUT", "api/proxies/away", moved]) == 200
    until(page, live("away", "up"), timeout=20000)
    page.keyboard.press("Escape")
    page.wait_for_selector("#settings-modal", state="hidden")
    page.fill("#urls", "https://example.com/a.zip")
    page.click("#proxy-toggle")
    page.wait_for_selector("#proxy-menu.show")
    dot = "(id) => document.querySelector(`#proxy-menu [data-live='${id}']`)?.className"
    both = f"() => ({dot})('direct') === 'live up' && ({dot})('away') === 'live up'"
    until(page, both, timeout=20000)


def test_a_profile_is_edited_in_its_place_and_added_in_the_last_row(solving):  # noqa: F811
    """Its form takes its card's place, and goes once it's saved or cancelled; a new one's takes
    the last row's. Its star makes it the default."""
    page = solving.page(DESKTOP)
    assert page.evaluate(SEND, ["POST", "api/proxies", AWAY]) == 201
    proxies(page)
    until(page, live("direct", "up"), timeout=20000)  # (each line in: the cards stay put as it's
    until(page, live("away", "down"), timeout=20000)  # clicked, and WebKit doesn't lose the click)
    page.click('#proxy-list [data-id="away"] [data-act="edit"]')
    placed = """() => { const form = document.querySelector('#proxy-list #proxy-form');
      return form && !document.querySelector('#proxy-list .proxy-row[data-id="away"]')
        && form.previousElementSibling?.dataset.id === 'direct'; }"""
    until(page, placed)
    page.fill("#proxy-name", "Far")
    page.click("#proxy-save")
    until(page, f"() => {NAMED}.join() === 'Direct,Far' && {NO_FORM}")
    page.click("#proxy-list [data-act='add']")
    until(page, "() => document.querySelector('#proxy-list').lastElementChild.id === 'proxy-form'")
    page.fill("#proxy-name", "Home")
    page.fill("#proxy-url", "socks5h://127.0.0.1:10")
    page.click("#proxy-save")
    until(page, f"() => {NAMED}.join() === 'Direct,Far,Home'")
    page.click('#proxy-list [data-id="home"] [data-act="edit"]')
    until(page, "() => !!document.querySelector('#proxy-list #proxy-form')")
    page.click("#proxy-cancel-edit")
    until(page, f"() => {NAMED}.join() === 'Direct,Far,Home' && {NO_FORM}")
    page.click('#proxy-list [data-id="home"] [data-act="default"]')
    until(page, "async () => (await (await fetch('api/proxies')).json()).default === 'home'")


def test_a_profiles_browser_opens_from_its_card(solving):  # noqa: F811
    """In Inspect's window, the user's from a blank page: a click goes to it; closed, it's gone."""
    did: queue.Queue[dict] = queue.Queue()

    def script(visit: Visit) -> None:
        assert visit.order.get("browse") is True

        def screens() -> None:
            while True:
                try:
                    shown = visit.screen(timeout=30)
                except queue.Empty:
                    return
                if shown.send((320, 200), [((0, 0, 320, 200), RED)], mouse=(5, 5, False)):
                    shown.closed(30)

        threading.Thread(target=screens, daemon=True).start()
        while (told := visit.told.get(timeout=30))["do"] != "end":
            did.put(told)
        did.put(told)
        raise Over

    solving.script = script
    page = solving.page(DESKTOP)
    proxies(page)
    page.click('#proxy-list [data-id="direct"] [data-act="browse"]')
    until(page, NEAR, [10, 10, RED], timeout=20000)
    box = page.locator("#inspect .inspect-screen").bounding_box()
    page.mouse.click(box["x"] + 50, box["y"] + 30)
    while (told := did.get(timeout=10))["do"] != "mouse" or not told["down"]:
        pass
    page.keyboard.press("Escape")
    until(page, f"() => !({OPEN})()")
    while did.get(timeout=10)["do"] != "end":
        pass
