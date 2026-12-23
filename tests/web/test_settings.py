"""Settings, in a browser: where dl-ui is signed in."""

from __future__ import annotations

from tests.web.conftest import DESKTOP, open_page

RECT = """(selector) => { const r = document.querySelector(selector).getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right}; }"""


def test_signed_in_on_a_phone_and_a_desktop(browser, base, phone):
    """Signed in: this device's sign-in without when it was last seen (now), the others' with it.
    On a phone, the note has the whole width and Sign out everywhere else is under it; on a
    desktop, beside it."""
    desktop = open_page(browser, base, DESKTOP)  # (a second sign-in)
    try:
        for page in (phone, desktop):
            page.click('[data-bs-target="#settings-modal"]')
            page.wait_for_selector("#session-list [data-end]")
            here = page.inner_text("#session-list .list-group-item:has([data-logout]) .small")
            there = page.inner_text("#session-list .list-group-item:has([data-end]) .small")
            assert here.startswith("signed in ") and "last seen" not in here
            assert there.startswith("signed in ") and " · last seen " in there
            assert page.is_visible("#sessions-end")
        note = phone.evaluate(RECT, "#sessions-section .sessions-note")
        button = phone.evaluate(RECT, "#sessions-end")
        section = phone.evaluate(RECT, "#sessions-section")
        assert button["top"] >= note["bottom"]
        assert abs(note["left"] - section["left"]) < 1 and abs(note["right"] - section["right"]) < 1
        note = desktop.evaluate(RECT, "#sessions-section .sessions-note")
        button = desktop.evaluate(RECT, "#sessions-end")
        assert button["top"] < note["bottom"] and button["left"] >= note["right"]
        assert not desktop.errors
    finally:
        desktop.context.close()
