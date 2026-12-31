"""Options, in a browser: a link's, as it's added, and a download's (its card's sheet, from its
tool's chip), over what the tool's config files say."""

from __future__ import annotations

from typing import Any

import pytest

from tests.web.conftest import NOWHERE, Hand, add


def config(page, tool: str, text: str, profile: str = "") -> None:
    """A tool's config file, GLOBAL or a profile's, as the Config Editor saves it."""
    path = f"api/tools/{tool}/config" + (f"?profile={profile}" if profile else "")
    script = """async ([path, text]) => (await fetch(path, {method: 'PUT',
      headers: {'content-type': 'application/json'}, body: JSON.stringify({text})})).status"""
    assert page.evaluate(script, [path, text]) == 200


OWN = "() => [...document.querySelectorAll('.opt.own [data-key]')].map((el) => el.dataset.key)"


def test_a_links_options_start_from_its_tools_configs(page):
    """GLOBAL's, or the chosen profile's over it. Those changed for the link are its own, marked so,
    and sent with it alone: the rest are the configs', whatever they say once it runs."""
    away = page.evaluate(
        """async () => (await (await fetch('api/proxies', {method: 'POST',
             headers: {'content-type': 'application/json'},
             body: JSON.stringify({name: 'Away', url: 'socks5h://127.0.0.1:9'})})).json()).id"""
    )
    config(page, "ytdlp", "--format-sort res:720\n--embed-metadata\n")
    config(page, "ytdlp", "--format best\n--no-embed-metadata\n", away)
    page.fill("#urls", "https://www.youtube.com/watch?v=abc")
    quality, metadata = (
        f'#link-sheet-options [data-key="{key}"]' for key in ("quality", "embed_metadata")
    )

    def opened() -> tuple[str, bool]:
        page.click(".link-opts.tool-ytdlp")
        page.wait_for_selector("#link-sheet[open]")
        return page.input_value(quality), page.is_checked(metadata)

    assert opened() == ("720", True)
    assert page.evaluate(OWN) == []
    page.keyboard.press("Escape")
    page.wait_for_selector("#link-sheet", state="hidden")
    page.click("#proxy-toggle")
    page.click(f'#proxy-menu [data-proxy="{away}"]')
    assert opened() == ("config", False)  # (a --format of its own: no choice of the sheet's)
    assert page.evaluate(OWN) == []
    page.click(metadata)
    page.select_option(quality, "480")
    assert sorted(page.evaluate(OWN)) == ["embed_metadata", "quality"]
    page.select_option(quality, "config")  # (as it was)
    assert page.evaluate(OWN) == ["embed_metadata"]
    page.click("#link-sheet-save")
    page.wait_for_selector("#link-sheet", state="hidden")
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/jobs")) as sent:
        page.click("#paused-btn")
    body = sent.value.post_data_json
    assert "options" not in body
    assert [it["options"] for it in body["own"].values()] == [{"ytdlp": {"embed_metadata": True}}]


def test_a_downloads_own_options(page):
    """A download's options from its card (its tool's chip): its own, and the rest as its tool's
    config has them; changed (which others show follows), Save sends its own, as Enter in a field
    does (none changed: it stays open); a tap beside the sheet closes it, nothing saved."""
    options = f'#jobs .job[data-id="{add(page)}"] .job-tool'
    page.wait_for_selector(options)
    page.click(options)
    page.wait_for_selector("#job-sheet[open]")
    assert page.is_disabled("#job-sheet-save")
    assert page.input_value('#job-sheet-options [data-key="quality"]') == "1080"
    assert page.evaluate(OWN) == []
    shown = page.locator("#job-sheet-options [data-key]").count()
    page.focus('#job-sheet-options [data-key="quality"]')
    page.select_option('#job-sheet-options [data-key="quality"]', "audio")
    assert page.locator("#job-sheet-options [data-key]").count() != shown  # (as audio has them)
    assert page.evaluate("() => document.activeElement.dataset.key") == "quality"  # (focus kept)
    page.click('#job-sheet-options [data-key="referer"]')
    page.keyboard.type("https://a.example/")
    assert page.evaluate(OWN) == ["quality", "referer"]
    with page.expect_request(lambda r: r.method == "PATCH", timeout=3000) as patch:
        page.keyboard.press("Enter")
    own = {"quality": "audio", "referer": "https://a.example/"}
    assert patch.value.post_data_json["options"] == own
    page.wait_for_selector("#job-sheet", state="hidden")
    page.wait_for_timeout(700)  # (past the card's double-tap guard)
    page.click(options)
    page.wait_for_selector("#job-sheet[open]")
    assert page.input_value('#job-sheet-options [data-key="quality"]') == "audio"
    assert page.evaluate(OWN) == ["quality", "referer"]
    page.press('#job-sheet-options [data-key="referer"]', "Enter")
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
    assert patch.value.post_data_json["options"] == ({"password": new} if new else {})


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
