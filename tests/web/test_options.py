"""Options, in a browser: each tool's as new downloads get them (Settings), and a download's own
(its card's sheet, from its tool's chip)."""

from __future__ import annotations

import json

from tests.web.conftest import add


def test_new_downloads_options_from_settings(page):
    """A tool's defaults open from Settings, one tool's at a time, a group's toggles on a line;
    changed, folded, it says how many; new downloads get them (Queue sends them), remembered."""
    page.click('[data-bs-target="#settings-modal"]')
    page.wait_for_selector('#tool-list [data-defaults="ytdlp"]')
    page.click('#tool-list [data-defaults="ytdlp"]')
    page.wait_for_selector('#defaults-ytdlp [data-key="quality"]')
    assert page.locator('#defaults-ytdlp .opt-line[aria-label="Embed"]').count() == 1
    assert page.locator("#defaults-ytdlp [data-key='filename']").count() == 0  # (a link's own)
    page.select_option('#defaults-ytdlp [data-key="quality"]', "720")
    page.click('#tool-list [data-defaults="gallerydl"]')  # (the other folds)
    assert page.is_hidden("#defaults-ytdlp")
    assert page.inner_text('#tool-list [data-defaults="ytdlp"]').strip() == "1"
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
