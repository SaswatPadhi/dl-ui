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
DEFAULTS = ["1", "1", "70%", "75 / 25", "85%", "90%", "3%", "6", "2", True, True]


def test_duplicates_are_saved_as_theyre_changed(page):
    """What the server has, shown; a dropdown's choice and a switch saved at once, a slider moved by
    keys once they stop (the weighting's, of the names' share), each shown as saved; another
    page's change shown too. Reset puts them all as by default."""
    page.click('[data-bs-target="#settings-modal"]')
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
    saved = "(r) => r.fingerprints === 3 && !r.shapes && r.overall === 0.72 && r.weight === 0.76"
    until(page, f"async () => ({saved})(await ({RULES})())")
    until(page, SHOWS, ["3", "1", "72%", "76 / 24", "85%", "90%", "3%", "6", "2", False, True])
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
