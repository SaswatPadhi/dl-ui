"""Options, in a browser: each tool's as new downloads get them (Settings), and a download's own
(its card's sheet, from its tool's chip)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.web.conftest import NOWHERE, Hand, add


def test_new_downloads_options_from_settings(page):
    """A tool's defaults fold open under its line in Settings, as Auto's do (anywhere on the line,
    its version too), one tool's at a time, a group's toggles on a line; changed, then folded, the
    line is as it was; new downloads get them (Queue sends them), remembered."""
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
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


def test_what_downloads_with_curl_has_curls_speed(page):
    """open-dir's and the file hosts' downloads are curl's: Settings has no Max speed for them, and
    new ones have curl's, unless a link has its own."""
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.wait_for_selector('#tool-list [data-defaults="opendir"]')
    speeds = page.locator('#tool-list [data-key="rate_limit"]')
    tools = speeds.evaluate_all("(els) => els.map((el) => el.dataset.tool)")
    assert tools == ["curl", "gallerydl", "megatools", "ytdlp"]
    assert page.locator('#tool-list [data-defaults="filehost"]').count() == 0  # (it had no other)
    page.click('#tool-list [data-defaults="curl"]')
    page.fill('#defaults-curl [data-key="rate_limit"]', "7M")
    page.keyboard.press("Escape")
    page.wait_for_selector("#settings-modal", state="hidden")
    page.fill("#urls", "http://127.0.0.1:9/a/")
    page.wait_for_selector(".link-opts.tool-opendir")
    page.click(".link-opts.tool-opendir")
    page.wait_for_selector("#link-sheet[open]")
    assert page.input_value('#link-sheet-options [data-key="rate_limit"]') == "7M"
    page.keyboard.press("Escape")
    page.wait_for_selector("#link-sheet", state="hidden")
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/jobs")) as sent:
        page.click("#paused-btn")
    options = sent.value.post_data_json["options"]
    assert {t: options[t]["rate_limit"] for t in ("curl", "opendir", "filehost")} == {
        "curl": "7M",
        "opendir": "7M",
        "filehost": "7M",
    }
    assert options["ytdlp"]["rate_limit"] == ""
    page.reload()  # (as this device remembers it)
    page.wait_for_selector("#conn.ok")
    page.fill("#urls", "http://127.0.0.1:9/b/")
    page.wait_for_selector(".link-opts.tool-opendir")
    page.click(".link-opts.tool-opendir")
    page.wait_for_selector("#link-sheet[open]")
    assert page.input_value('#link-sheet-options [data-key="rate_limit"]') == "7M"


def test_a_downloads_own_options(page):
    """A download's options from its card (its tool's chip): its tool's, as it was added with them;
    changed (which others show follows), Save sends them, as Enter in a field does (none changed:
    it stays open); a tap beside the sheet closes it, nothing saved."""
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
    with page.expect_request(lambda r: r.method == "PATCH", timeout=3000) as patch:
        page.keyboard.press("Enter")
    sent = patch.value.post_data_json["options"]
    assert (sent["quality"], sent["rate_limit"]) == ("audio", "5M")
    page.wait_for_selector("#job-sheet", state="hidden")
    page.wait_for_timeout(700)  # (past the card's double-tap guard)
    page.click(options)
    page.wait_for_selector("#job-sheet[open]")
    assert page.input_value('#job-sheet-options [data-key="quality"]') == "audio"
    page.press('#job-sheet-options [data-key="rate_limit"]', "Enter")
    page.wait_for_timeout(100)
    assert page.is_visible("#job-sheet")
    page.mouse.click(5, 5)  # beside it
    page.wait_for_selector("#job-sheet", state="hidden")


@pytest.mark.parametrize("how", ["typed", "composed", "deleted"])
def test_a_downloads_password_is_never_in_the_page(page, how):
    """A download's password is never in the page: its sheet shows its mask. Typed over (composed,
    as a phone's keyboard does, too), the new one is sent, whole, and not the mask with it; any of
    it deleted, none is."""
    job = page.evaluate(
        """async (url) => {
             await fetch('api/queue/pause', {method: 'POST'});
             const res = await fetch('api/jobs', {method: 'POST',
               headers: {'content-type': 'application/json'},
               body: JSON.stringify({url, tool: 'gallerydl', paused: true,
                                     options: {password: 'hunter2'}})});
             return (await res.json())[0].id;
           }""",
        NOWHERE.format(0),
    )
    chip = f'#jobs .job[data-id="{job}"] .job-tool'
    page.wait_for_selector(chip)
    page.click(chip)
    field = '#job-sheet-options [data-key="password"]'
    page.wait_for_selector(field)
    assert page.input_value(field) == "\u2022" * 4
    assert "hunter2" not in page.content()
    page.click(field)
    new = "" if how == "deleted" else "swordfish"
    if how == "typed":
        page.keyboard.type(new)
    elif how == "composed":
        Hand(page).composes(new)
    else:
        page.keyboard.press("Backspace")
    assert page.input_value(field) == new
    with page.expect_request(lambda r: r.method == "PATCH") as patch:
        page.click("#job-sheet-save")
    assert patch.value.post_data_json["options"]["password"] == new


def test_ftp_tls_is_an_ftp_links_alone(page):
    """FTP's TLS is among a link's own options (its sheet's, a download's) for an FTP link alone; a
    link of another scheme (sftp://) isn't one."""
    page.fill(
        "#urls", "ftp://ftp.example.com/pub/\nsftp://ftp.example.com/x\nhttps://example.com/r/"
    )
    tls = '#link-sheet-options [data-key="ftp_tls"]'
    for line, shown in ((0, True), (2, False)):
        page.wait_for_selector(f'.link-opts[data-line="{line}"].tool-opendir')
        page.click(f'.link-opts[data-line="{line}"]')
        page.wait_for_selector("#link-sheet[open]")
        assert page.locator(tls).count() == shown
        page.click("#link-sheet .sheet-foot >> text=Cancel")
        page.wait_for_selector("#link-sheet", state="hidden")
    assert page.locator('.link-opts[data-line="1"]').count() == 0
    jobs = page.evaluate(
        """async (urls) => {
             await fetch('api/queue/pause', {method: 'POST'});
             const res = await fetch('api/jobs', {method: 'POST',
               headers: {'content-type': 'application/json'},
               body: JSON.stringify({urls, tool: 'curl', paused: true})});
             return (await res.json()).map((job) => job.id);
           }""",
        ["ftp://127.0.0.1:9/x.bin", NOWHERE.format(0)],
    )
    for job, shown in zip(jobs, (True, False), strict=True):
        chip = f'#jobs .job[data-id="{job}"] .job-tool'
        page.wait_for_selector(chip)
        page.click(chip)
        page.wait_for_selector("#job-sheet[open]")
        assert page.locator('#job-sheet-options [data-key="ftp_tls"]').count() == shown
        page.mouse.click(5, 5)  # beside it
        page.wait_for_selector("#job-sheet", state="hidden")
        page.wait_for_timeout(700)  # (past the card's double-tap guard)


def test_clips_spread_again_just_after_keys_moved_one(page):
    """Settings' clips: one moved by keys (saved once they stop), then spread again at once (Reset):
    as Reset has them, not moved back by the keys' save, still to come then. One more at once
    (+), or one dragged: saved once, with the keys' move. (The page's clock held: the keys' save
    comes only as it's run on, however long a click takes.)"""
    page.clock.install()
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#pv-track .clip-handle")
    page.clock.pause_at(page.evaluate("Date.now()") + 1000)
    page.keyboard.press("ArrowRight")
    assert page.get_attribute("#pv-track .clip-handle", "aria-valuenow") == "11"

    def spread(answer: Any) -> bool:
        return answer.request.method == "PUT" and "clip_count" in answer.request.post_data

    with page.expect_response(spread):
        page.click("#pv-spread")
    page.clock.run_for(900)  # (the keys' save, if it's still to come)
    page.wait_for_timeout(300)  # (and its answer, which mustn't come)
    places = "async () => (await (await fetch('api/state')).json()).queue.previews.clip_places"
    assert page.evaluate(places) == [0.1, 0.3, 0.5, 0.7, 0.9]
    saves = []
    page.on("request", lambda r: r.method == "PUT" and saves.append(r.post_data_json))
    for then in ("#pv-more", "#pv-track .clip-handle"):  # (a tap: dragged, and let go)
        saves.clear()
        page.focus("#pv-track .clip-handle")
        page.keyboard.press("ArrowRight")
        page.click(then)
        page.clock.run_for(900)
        page.wait_for_timeout(300)  # (a second save, which mustn't come)
        assert len(saves) == 1
