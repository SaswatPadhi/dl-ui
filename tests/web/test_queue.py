"""The queue's tabs, in a browser: one for each profile with downloads, its speed under its name; in
its panel, its downloads alone, how many there are, and the buttons that act on all of them."""

from __future__ import annotations

from typing import Any

import pytest

from tests.web.conftest import DESKTOP, NOWHERE, PHONE, Page, open_page, serve, until

TABS = "() => [...document.querySelectorAll('.queue-tab .proxy')].map((e) => e.textContent.trim())"
OPEN = "() => document.querySelector('.queue-tab[aria-selected=\"true\"]')?.dataset.proxy ?? null"
CARDS = "() => [...document.querySelectorAll('#jobs .job')].map((e) => e.dataset.id)"
SEND = """async ([method, path, body]) => {
  const headers = { 'content-type': 'application/json' };
  const res = await fetch(`api/${path}`, { method, headers, body: JSON.stringify(body) });
  return res.status === 204 ? null : res.json();
}"""
DRAWN = """async (id) => {
  const { state } = await import('./js/state.js');
  if (!state.jobs.has(id)) return false;
  await new Promise((done) => requestAnimationFrame(() => setTimeout(done)));
  return true;
}"""


def profile(page: Page, name: str) -> str:
    """A profile added: its id."""
    made = page.evaluate(SEND, ["POST", "proxies", {"name": name, "url": "socks5h://127.0.0.1:9"}])
    assert "id" in made, made
    return made["id"]


def paused(page: Page, n: int, proxy: str) -> str:
    """A download added paused on a profile (its link: nowhere), and drawn by the page: its id."""
    body = {"url": NOWHERE.format(n), "tool": "curl", "proxy": proxy, "paused": True}
    job = page.evaluate(SEND, ["POST", "jobs", body])[0]["id"]
    until(page, DRAWN, job)
    return job


def tab(page: Page, proxy: str) -> None:
    page.click(f'.queue-tab[data-proxy="{proxy}"]')
    until(page, f"(proxy) => ({OPEN})() === proxy", proxy)


@pytest.fixture
def base() -> Any:
    """(Here, two finished downloads, on Direct.)"""
    with serve(finished=2) as served:
        yield served.url


def test_each_profile_with_downloads_has_a_tab_of_them(page):
    """In the proxy picker's order, but one without any; the default's opens first. Each has its own
    downloads, and how many; over them all, how many there are together. The one opened last is
    open as the page is loaded again."""
    home, away = profile(page, "Home"), profile(page, "Away")
    assert page.evaluate(TABS) == ["Direct"] and page.evaluate(OPEN) == "direct"
    mine = [paused(page, 3, home), paused(page, 4, home)]
    until(page, f"() => ({TABS})().join() === 'Direct,Home'")  # (not Away: it has none)
    assert page.evaluate(CARDS) == ["done01", "done00"]
    assert page.inner_text("#tab-counts").split() == ["2", "done"]
    assert page.inner_text("#queue-counts").split() == ["2", "paused", "2", "done"]
    tab(page, home)
    assert page.evaluate(CARDS) == mine[::-1]
    assert page.inner_text("#tab-counts").split() == ["2", "paused"]
    page.reload()
    until(page, f"() => ({CARDS})().length === 2")
    assert page.evaluate(OPEN) == home
    paused(page, 5, away)
    until(page, f"() => ({TABS})().join() === 'Direct,Away,Home'")
    assert page.evaluate(OPEN) == home


def test_a_tabs_buttons_are_for_its_own_downloads(page):
    """Pause all, Resume all, Clear done and Sort leave the other tabs' downloads as they are. A tab
    whose downloads have all gone stays while it's open; another opened, it goes."""
    home = profile(page, "Home")
    first, second = paused(page, 3, home), paused(page, 4, home)
    paused(page, 5, "direct")
    until(page, f"() => ({TABS})().length === 2")
    tab(page, home)

    def asks(click: str, path: str) -> dict:
        with page.expect_request(lambda r: r.url.endswith(f"/api/jobs/{path}")) as asked:
            page.click(click)
        return asked.value.post_data_json

    assert page.is_disabled("#pause-btn") and page.is_disabled("#clear-btn")
    page.click("#sort-btn")
    assert asks("#sort-menu [data-sort='name']", "sort")["proxy"] == home
    until(page, f"(first) => ({CARDS})()[0] === first", first)  # (03.bin, 04.bin)
    assert set(asks("#resume-btn", "resume")["ids"]) == {first, second}
    until(page, "() => !document.querySelector('#tab-counts').innerText.includes('paused')")
    assert set(asks("#pause-btn", "pause")["ids"]) == {first, second}
    for job in (first, second):
        page.evaluate(SEND, ["POST", f"jobs/{job}/cancel", {}])
    until(page, "() => document.querySelectorAll('#jobs .status-cancelled').length === 2")
    assert set(asks("#clear-btn", "clear")["ids"]) == {first, second}
    page.wait_for_selector("#empty:not(.d-none)")
    assert page.inner_text("#empty-text") == "No downloads to show."
    assert page.evaluate(OPEN) == home
    tab(page, "direct")
    assert page.evaluate(TABS) == ["Direct"]
    assert page.locator("#jobs .job").count() == 3


CHANGED = """async (changes) => {
  const { emit, state } = await import('./js/state.js');
  for (const [id, change] of Object.entries(changes)) {
    const prev = state.jobs.get(id), job = { ...prev, ...change };
    state.jobs.set(id, job);
    emit('job', { job, prev });
  }
}"""


def test_a_tab_says_how_fast_its_downloads_come_and_that_one_needs_you(page):
    """Its downloads' speed together ("Idle" while none runs); and by a puzzle piece, that one's
    captcha waits, whichever tab is open."""
    home = profile(page, "Home")
    first, second = paused(page, 3, home), paused(page, 4, home)
    until(page, f"() => ({TABS})().length === 2")
    says = "(proxy) => document.querySelector(`.queue-tab[data-proxy='${proxy}'] .pace`).innerText"
    assert page.evaluate(says, home) == page.evaluate(says, "direct") == "Idle"
    runs = {"status": "running", "stats": {"speed": 3 << 20}}
    page.evaluate(CHANGED, {first: runs, second: runs})
    until(page, f"(proxy) => ({says})(proxy).includes('6.0\\u00a0MB/s')", home)
    assert page.evaluate(says, "direct") == "Idle"
    assert "6.0\u00a0MB/s" in page.inner_text("#queue-totals")
    needs = "[data-proxy='{}'] [aria-label='Captcha needed']"
    assert not page.locator(".queue-tab [aria-label='Captcha needed']").count()
    page.evaluate(CHANGED, {second: {"status": "queued", "stats": {}, "solve": {"state": "ready"}}})
    page.wait_for_selector(needs.format(home))
    assert not page.locator(needs.format("direct")).count()


def test_a_download_added_or_moved_is_in_its_own_profiles_tab(page):
    """The tab of what the form adds opens, for it to be seen; one retried through another profile
    leaves its tab for that one's."""
    home = profile(page, "Home")
    page.click("#proxy-toggle")
    page.click(f"#proxy-menu [data-proxy='{home}']")
    page.click("#urls")
    page.keyboard.type(NOWHERE.format(7))
    page.click("#paused-btn")
    until(page, f"(home) => ({OPEN})() === home && ({CARDS})().length === 1", home)
    tab(page, "direct")
    page.evaluate(CHANGED, {"done00": {"proxy": home, "status": "queued"}})
    until(page, f"() => ({CARDS})().join() === 'done01'")
    tab(page, home)
    assert "done00" in page.evaluate(CARDS)


def test_the_filter_is_for_every_tab(page):
    """Each tab has the downloads with what's typed in their name, link or tool alone, and its
    counts and buttons are for those; with none, it says so. It's kept as the page is loaded again.
    One whose name is known only now comes; and none that's added is hidden by it."""
    home = profile(page, "Home")
    first, second = paused(page, 3, home), paused(page, 4, home)
    until(page, f"() => ({TABS})().length === 2")
    page.fill("#queue-filter", "none of them")
    page.wait_for_selector("#empty:not(.d-none)")
    assert page.inner_text("#empty-text") == "No downloads match"
    page.fill("#queue-filter", " Files/1.BIN ")  # (its link has it)
    until(page, f"() => ({CARDS})().join() === 'done01'")
    assert page.inner_text("#tab-counts").split() == ["1", "done"]
    assert page.inner_text("#queue-counts").split() == ["2", "paused", "2", "done"]
    tab(page, home)
    assert page.evaluate(CARDS) == [] and page.is_disabled("#resume-btn")
    page.evaluate(CHANGED, {first: {"title": "files/1.bin, and more"}})
    until(page, f"(first) => ({CARDS})().join() === first", first)
    with page.expect_request(lambda r: r.url.endswith("/api/jobs/resume")) as asked:
        page.click("#resume-btn")
    assert asked.value.post_data_json["ids"] == [first]
    page.reload()
    until(page, f"() => ({TABS})().length === 2")
    assert page.input_value("#queue-filter") == " Files/1.BIN "
    tab(page, "direct")
    assert page.evaluate(CARDS) == ["done01"]
    page.click("#urls")
    page.keyboard.type(NOWHERE.format(7))
    page.click("#paused-btn")
    until(page, f"() => ({CARDS})().length === 3")
    assert page.input_value("#queue-filter") == ""
    tab(page, home)
    assert set(page.evaluate(CARDS)) == {first, second}


def test_the_filter_stays_under_the_finger(browser):
    """On a phone, under the form, it's where it was as its few finds make the page shorter."""
    with serve(finished=9) as site:
        page = open_page(browser, site.url, PHONE)
        page.wait_for_selector("#jobs .job")
        at = "() => document.querySelector('#queue-filter').getBoundingClientRect().top"
        page.evaluate(f"() => scrollBy({{ top: ({at})() - 80, behavior: 'instant' }})")
        was = page.evaluate(at)
        assert was < 100
        page.fill("#queue-filter", "07.bin")
        until(page, f"() => ({CARDS})().length === 1")
        assert page.evaluate(at) == was
        page.context.close()
        assert not page.errors


def test_a_card_held_down_keeps_its_place_till_its_click(page):
    """A download added on top as a card's button is held down: that card stays where it is till
    the button's let go, and does what it does; then the new one's on top."""
    first = paused(page, 0, "direct")
    resume = f".job[data-id='{first}'] [data-action=resume]"
    box = page.locator(resume).bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    body = {"url": NOWHERE.format(1), "tool": "curl", "proxy": "direct", "paused": True}
    then = page.evaluate(SEND, ["POST", "jobs", body])[0]["id"]
    until(page, DRAWN, then)  # (were it to be)
    assert page.locator(resume).bounding_box() == box
    page.mouse.up()
    status = "async (id) => (await (await fetch(`api/jobs/${id}`)).json()).status"
    until(page, f"async () => await ({status})('{first}') !== 'paused'")
    until(page, f"() => ({CARDS})()[0] === '{then}'")


def test_the_tabs_go_by_the_arrows_and_scroll(browser, base):
    """From keys, the arrows open the next tab, around the ends, and Home and End the first and the
    last; where there are more than fit (a phone's screen), the open one's scrolled to."""
    page = open_page(browser, base, PHONE)
    ids = ["direct", *(profile(page, f"Exit {n}") for n in range(1, 6))]
    for n, each in enumerate(ids[1:], start=3):
        paused(page, n, each)
    until(page, f"() => ({TABS})().length === 6")
    inside = """() => { const strip = document.querySelector('#queue-tabs').getBoundingClientRect();
      const tab = document.activeElement.getBoundingClientRect();
      return tab.left >= strip.left && tab.right <= strip.right; }"""
    page.focus(".queue-tab[aria-selected='true']")
    for key, there in (("ArrowLeft", 5), ("ArrowRight", 0), ("End", 5), ("Home", 0)):
        page.keyboard.press(key)
        until(page, f"(id) => ({OPEN})() === id", ids[there])
        assert page.evaluate("() => document.activeElement.dataset.proxy") == ids[there]
        until(page, inside)
    page.context.close()
    assert not page.errors


def test_no_downloads_no_tabs(browser):
    """Without a download to show, the queue has neither tabs nor buttons."""
    with serve() as site:
        page = open_page(browser, site.url, DESKTOP)
        page.wait_for_selector("#empty:not(.d-none)")
        assert page.inner_text("#empty-text").startswith("Nothing here yet")
        assert not page.is_visible("#queue-tabs") and not page.is_visible("#pause-btn")
        page.context.close()
        assert not page.errors
