"""Settings, in a browser: its duplicates (when files are copies), each change saved at once."""

from __future__ import annotations

import json

from tests.web.conftest import PHONE, Hand, open_page, until

RULES = "async () => (await (await fetch('api/state')).json()).queue.duplicates"
# What's shown: each dropdown's and slider's value, in order, then whether each switch is on
SHOWN = """() => [
  ...[...document.querySelectorAll('#duplicates output, #duplicates .dropdown-toggle')]
    .map((el) => el.textContent.trim()),
  ...[...document.querySelectorAll('#duplicates [role=switch]')].map((el) => el.checked)]"""
SHOWS = f"(want) => JSON.stringify(({SHOWN})()) === JSON.stringify(want)"
DEFAULTS = ["1", "1", "70%", "75 / 25", "85%", "10", "90%", "3%", "6", "2", True, True]


def test_duplicates_are_saved_as_theyre_changed(page):
    """What the server has, shown; a dropdown's choice and a switch saved at once, a slider moved by
    keys once they stop (the weighting's, of the names' share), each shown as saved; another
    page's change shown too. Reset puts them all as by default."""
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-duplicates")
    until(page, SHOWS, DEFAULTS)
    page.click("#dd-fingerprints > button")
    page.click('#dd-fingerprints [data-value="3"]')
    page.click("#dd-shapes")
    page.focus("#dd-overall")
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    assert page.evaluate(SHOWN)[2] == "72%"  # (as it's moved)
    page.focus("#dd-weight")
    page.keyboard.press("ArrowLeft")
    page.focus("#dd-named-most")
    page.keyboard.press("ArrowRight")
    saved = """(r) => r.fingerprints === 3 && !r.shapes && r.overall === 0.72 && r.weight === 0.76
      && r.named_most === 15"""
    until(page, f"async () => ({saved})(await ({RULES})())")
    now = ["3", "1", "72%", "76 / 24", "85%", "15", "90%", "3%", "6", "2", False, True]
    until(page, SHOWS, now)
    page.evaluate("""() => fetch('api/settings', {method: 'PUT',
      headers: {'content-type': 'application/json'}, body: '{"duplicates": {"named": 0.9}}'})""")
    until(page, f"() => ({SHOWN})()[4] === '90%'")
    page.click("#dd-reset")
    until(page, SHOWS, DEFAULTS)
    assert page.evaluate(RULES)["named"] == 0.85


def test_a_duplicates_slider_moves_only_as_its_slid(browser, base):
    """On a touch screen, a tap on a slider leaves it where it was (nothing saved), as scrolling
    over it would; slid, it's saved as it's let go."""
    page = open_page(browser, base, PHONE, has_touch=True, is_mobile=True, reduced_motion="reduce")
    puts = []
    page.on(
        "request",
        lambda r: (
            r.method == "PUT" and r.url.endswith("/api/settings") and puts.append(r.post_data)
        ),
    )
    hand = Hand(page)
    page.tap('[data-bs-target="#settings-modal"]')
    page.tap("#tab-btn-duplicates")
    until(page, f"() => ({SHOWN})()[2] === '70%'")
    page.locator("#dd-overall").scroll_into_view_if_needed()
    hand.tap("#dd-overall")
    until(page, "() => document.querySelector('#dd-overall').value === '70'")
    hand.down("#dd-overall")
    hand.move(60, 0)
    hand.up()
    moved = int(page.input_value("#dd-overall"))
    assert moved > 75  # (from the middle, where the finger came down: 75%)
    until(page, f"async () => (await ({RULES})()).overall === {moved / 100}")
    assert [json.loads(put) for put in puts] == [{"duplicates": {"overall": moved / 100}}]
    page.context.close()
    assert not page.errors


def test_autos_two_lists_of_sites_are_apart(page):
    """Auto's exceptions and cyberdrop-dl's sites, each saved as it's changed, the other as it was:
    a site added, written as dl-ui keeps it; one that isn't one, left in its field to put right;
    one taken away. Defaults brings both back."""
    kept = "async () => (await (await fetch('api/state')).json()).auto"
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.click("#auto-fold > summary")
    initial = page.evaluate(kept)
    want = {name: list(initial[name]) for name in ("except", "cyberdl")}
    shown = """(want) => Object.entries(want).every(([name, sites]) => sites.join() ===
      [...document.querySelectorAll(`#auto-${name} .site`)].map((el) => el.innerText).join())"""
    for name, field in {"cyberdl": "#auto-share", "except": "#auto-add"}.items():
        until(page, shown, want)
        page.fill(field, "https://www.Files.example/s/1")
        page.press(field, "Enter")
        want[name].append("files.example")
        until(page, shown, want)
        page.fill(field, "nowhere")
        page.press(field, "Enter")
        until(page, "(at) => document.querySelector(at).matches('.is-invalid')", field)
        page.fill(field, "")
        page.click(f'#auto-{name} [data-site="{want[name].pop(0)}"]')
        until(page, shown, want)
        assert page.evaluate(kept) == {**initial, **want}
    page.click("#auto-defaults")
    until(page, shown, {name: initial[name] for name in want})
    assert page.evaluate(kept) == initial


def test_settings_tabs_and_mobile_fit(browser, base):
    """Each tab shows its own pane alone; Account is shown when signed in; no tab overflows
    horizontally on a phone."""
    page = open_page(browser, base, PHONE, has_touch=True, is_mobile=True, reduced_motion="reduce")
    page.tap('[data-bs-target="#settings-modal"]')
    page.wait_for_selector("#settings-modal.show")
    assert page.locator("#tab-btn-account").is_visible()
    for tab, pane in (
        ("#tab-btn-downloads", "#tab-downloads"),
        ("#tab-btn-duplicates", "#tab-duplicates"),
        ("#tab-btn-tools", "#tab-tools"),
        ("#tab-btn-proxies", "#tab-proxies"),
        ("#tab-btn-account", "#tab-account"),
    ):
        page.locator(tab).scroll_into_view_if_needed()
        page.tap(tab)
        page.wait_for_selector(f"{pane}.active")
        if pane == "#tab-duplicates":
            page.click("#dd-fold > summary")
        elif pane == "#tab-tools":
            page.click("#auto-fold > summary")
        overflow = page.evaluate(
            "() => { const p = document.querySelector('.settings-pane');"
            " return p.scrollWidth > p.clientWidth + 1; }"
        )
        assert not overflow, f"{pane} overflowed horizontally on phone"
    page.context.close()
    assert not page.errors


def test_the_tools_are_in_the_order_of_their_names(page):
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.wait_for_selector("#tool-list .tool-row")
    names = page.locator("#tool-list .tool-head .badge").all_inner_texts()
    assert len(names) >= 6 and names == sorted(names, key=str.lower)


def test_a_phones_settings_have_every_tab_in_view(browser, base):
    """On a phone, the tabs are icons (named for a screen reader), all in the bar, the one chosen
    with its name; and which of the browsers signed in is this one shows, beside its name."""
    page = open_page(browser, base, PHONE, has_touch=True, is_mobile=True, reduced_motion="reduce")
    page.tap('[data-bs-target="#settings-modal"]')
    page.wait_for_selector("#settings-modal.show")
    whole = """([sel, within]) => {
      const [a, b] = [sel, within].map((s) => document.querySelector(s)?.getBoundingClientRect());
      return a && a.width > 0 && a.left >= b.left && a.right <= b.right; }"""
    names = ["Downloads", "Duplicates", "Tools", "Proxies", "Account"]
    for chosen in names:
        page.get_by_role("tab", name=chosen).tap()
        until(page, f"() => document.querySelector('#tab-btn-{chosen.lower()}.active') !== null")
        for name in names:
            tab = f"#tab-btn-{name.lower()}"
            assert page.evaluate(whole, [tab, "#settings-nav"]), (chosen, name)
            assert page.is_visible(f"{tab} span") == (name == chosen)
    until(page, whole, ["#session-list .badge", "#session-list .text-truncate"])
    page.context.close()
    assert not page.errors


def test_retries_are_chosen_in_downloads(page):
    """Settings' Retries, beside Downloads at once: how many times (or no end), how far apart, each
    saved as it's chosen and shown as saved."""
    retries = "async () => (await (await fetch('api/state')).json()).queue.retries"
    shown = """() => [...document.querySelectorAll('#retry-max .count, #retry-every .count')]
      .map((el) => el.textContent)"""
    page.click('[data-bs-target="#settings-modal"]')
    until(page, f'() => JSON.stringify(({shown})()) === \'["3","5 min"]\'')
    page.click("#retry-max > button")
    assert page.locator("#retry-max .dropdown-item").all_text_contents()[:2] == ["No limit", "0"]
    page.click('#retry-max [data-count=""]')
    page.click("#retry-every > button")
    page.click('#retry-every [data-count="600"]')
    until(page, f'() => JSON.stringify(({shown})()) === \'["No limit","10 min"]\'')
    assert page.evaluate(retries) == {"max": None, "every": 600}
