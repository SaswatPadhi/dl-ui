"""Options, in a browser: each tool's as new downloads get them (Settings), and a download's own
(its card's sheet, from its tool's chip)."""

from __future__ import annotations

import json

from tests.web.conftest import PHONE, add


def test_new_downloads_options_from_settings(page):
    """A tool's defaults fold open under its line in Settings, as Auto's do (anywhere on the line,
    its version too), one tool's at a time, a group's toggles on a line; changed, then folded, the
    line is as it was; new downloads get them (Queue sends them), remembered."""
    page.click('[data-bs-target="#settings-modal"]')
    ytdlp, gallerydl = (
        '#tool-list [data-defaults="ytdlp"]',
        '#tool-list [data-defaults="gallerydl"]',
    )
    page.wait_for_selector(ytdlp)
    # The line but its version (which may come as it's drawn): the tool's chip, nothing else
    line = """(sel) => { const el = document.querySelector(sel).cloneNode(true);
                         el.querySelector('.tool-version').remove();
                         return el.textContent.trim(); }"""
    assert page.evaluate(line, ytdlp) == "yt-dlp"
    assert page.get_attribute(ytdlp, "aria-expanded") == "false"
    page.click(ytdlp)
    page.wait_for_selector('#defaults-ytdlp [data-key="quality"]')
    assert page.get_attribute(ytdlp, "aria-expanded") == "true"
    assert page.locator('#defaults-ytdlp .opt-line[aria-label="Embed"]').count() == 1
    assert page.locator("#defaults-ytdlp [data-key='filename']").count() == 0  # (a link's own)
    page.select_option('#defaults-ytdlp [data-key="quality"]', "720")
    page.click(f"{gallerydl} .tool-version")  # (the other folds)
    page.wait_for_selector("#defaults-gallerydl:not([hidden])")
    assert page.is_hidden("#defaults-ytdlp")
    assert page.get_attribute(ytdlp, "aria-expanded") == "false"
    assert page.evaluate(line, ytdlp) == "yt-dlp"  # (no word of what's changed)
    page.click(gallerydl)
    assert page.is_hidden("#defaults-gallerydl")
    stored = page.evaluate(
        "() => JSON.parse(localStorage.getItem('dlui.form.v1')).options.ytdlp.quality"
    )
    assert stored == "720"
    page.keyboard.press("Escape")
    page.wait_for_selector("#settings-modal", state="hidden")
    sent = []

    def added(route, request):
        sent.append(json.loads(request.post_data))
        route.fulfill(status=201, content_type="application/json", body='[{"id": "x"}]')

    page.route(
        "**/api/jobs",
        lambda route, request: (
            added(route, request) if request.method == "POST" else route.continue_()
        ),
    )
    page.fill("#urls", "https://www.youtube.com/watch?v=abc")
    page.wait_for_selector(".link-opts.tool-ytdlp")
    page.click("#queue-btn")
    for _ in range(50):
        if sent:
            break
        page.wait_for_timeout(50)
    assert sent[0]["options"]["ytdlp"]["quality"] == "720"


def test_a_downloads_own_options(page):
    """A download's options from its card (its tool's chip): its tool's, as it was added with them;
    changed (which others show follows), Save sends them; a tap beside the sheet closes it, nothing
    saved."""
    options = f'#jobs .job[data-id="{add(page)}"] .job-tool'
    page.wait_for_selector(options)
    page.click(options)
    page.wait_for_selector("#job-sheet[open]")
    assert page.is_disabled("#job-sheet-save")
    shown = page.locator("#job-sheet-options [data-key]").count()
    page.focus('#job-sheet-options [data-key="quality"]')
    page.select_option('#job-sheet-options [data-key="quality"]', "audio")
    assert page.locator("#job-sheet-options [data-key]").count() != shown  # (as audio has them)
    assert page.evaluate("() => document.activeElement.dataset.key") == "quality"  # (focus kept)
    page.click('#job-sheet-options [data-key="rate_limit"]')
    page.keyboard.type("5M")
    with page.expect_request(lambda r: r.method == "PATCH") as patch:
        page.click("#job-sheet-save")
    sent = patch.value.post_data_json["options"]
    assert (sent["quality"], sent["rate_limit"]) == ("audio", "5M")
    page.wait_for_selector("#job-sheet", state="hidden")
    page.wait_for_timeout(700)  # (past the card's double-tap guard)
    page.click(options)
    page.wait_for_selector("#job-sheet[open]")
    assert page.input_value('#job-sheet-options [data-key="quality"]') == "audio"
    page.mouse.click(5, 5)  # beside it
    page.wait_for_selector("#job-sheet", state="hidden")


def test_a_groups_toggles_wrap_under_its_first(phone):
    """On a phone, a group's toggles that don't fit on its line go under its first one, not under
    its name ("Embed:"), whose words are in line with the first's."""
    options = f'#jobs .job[data-id="{add(phone)}"] .job-tool'
    phone.wait_for_selector(options)
    phone.click(options)
    phone.wait_for_selector("#job-sheet[open] .opt-line")
    for group in ("Embed", "SponsorBlock"):
        line = f'#job-sheet-options .opt-line[aria-label="{group}"]'
        boxes = phone.evaluate(
            """(line) => [...document.querySelectorAll(`${line} .opt`)].map((el) => {
                 const r = el.getBoundingClientRect(); return {left: r.left, top: r.top}; })""",
            line,
        )
        wrapped = [box for box in boxes if box["top"] > boxes[0]["top"] + 5]
        assert wrapped, f"{group}: all on one line, at {PHONE['width']} px"
        assert all(abs(box["left"] - boxes[0]["left"]) < 0.5 for box in wrapped)
        name, words = phone.evaluate(
            """(line) => [`${line} .opt-line-name`, `${line} .opt label`].map((s) =>
                 document.querySelector(s).getBoundingClientRect().top)""",
            line,
        )
        assert abs(name - words) < 1
