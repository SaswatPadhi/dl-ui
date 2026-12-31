"""The Config Editor in Settings: a tool's config files, GLOBAL and each proxy profile's: edited,
turned down by the tool, their lines marked, and one deleted (its plugins: test_plugins.py)."""

from __future__ import annotations

import pytest

from dlui.downloaders.ytdlp import YtDlp
from tests.web.conftest import until
from tests.web.test_plugins import MARKED, OPEN, SAID, SAVED, TYPED

FIRST = YtDlp.config.first if YtDlp.config else ""
CHOSEN = "() => document.querySelector('#plugins-chosen').innerText.replace(/\\s+/g, ' ').trim()"


@pytest.fixture(params=["page", "phone"])
def anywhere(request):
    """A desktop's page, then a phone's."""
    return request.getfixturevalue(request.param)


def profile(page, name: str = "Away") -> str:
    """A proxy profile, added: its id."""
    return page.evaluate(
        """async (name) => (await (await fetch('api/proxies', {method: 'POST',
             headers: {'content-type': 'application/json'},
             body: JSON.stringify({name, url: 'socks5h://127.0.0.1:9'})})).json()).id""",
        name,
    )


def configs_of(page, tool: str = "ytdlp") -> None:
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.click(f"#tool-list [data-config={tool}]")
    until(page, OPEN)


def choose(page, path: str) -> None:
    """Another of the tool's files: from the list, or on a phone from the menu."""
    if page.is_visible("#plugins-chosen"):
        page.click("#plugins-chosen")
        page.click(f"#plugins-menu [data-path='{path}']")
        page.wait_for_selector("#plugins-menu.show", state="hidden")
    else:
        page.click(f"#plugins-list [data-path='{path}']")


def test_a_config_is_saved_once_its_tool_takes_it(page, site):
    """GLOBAL opens first, with what dl-ui wrote in it. What yt-dlp says of a mistake is shown, its
    line marked until the text changes, and nothing's saved; corrected, it is. Defaults has what
    dl-ui wrote back, to be saved as any change is."""
    config = site.downloads.parent / "config" / "yt-dlp" / "config"
    configs_of(page)
    assert page.evaluate(TYPED) == FIRST
    assert page.is_disabled("#plugins-save") and page.is_disabled("#plugins-defaults")
    assert page.is_hidden("#plugins-delete") and page.is_hidden(".plugins-global")
    page.fill("#plugins-text", FIRST.replace("--embed-metadata", "--embed-metdata"))
    page.click("#plugins-save")
    line = str(FIRST.split("\n").index("--embed-metadata") + 1)
    until(page, f"(line) => ({MARKED})('wrong').join() === line", line, timeout=20000)
    assert page.evaluate(SAID) == f"yt-dlp: no such option: --embed-metdata (line {line})"
    assert config.read_text() == FIRST
    page.fill("#plugins-text", "--no-mtime\n")
    assert page.evaluate(MARKED, "wrong") == []
    page.click("#plugins-save")
    until(page, SAVED, timeout=20000)
    assert config.read_text() == "--no-mtime\n" and page.evaluate(SAID) == ""
    page.click("#plugins-defaults")
    assert page.evaluate(TYPED) == FIRST and page.is_disabled("#plugins-defaults")
    assert page.is_enabled("#plugins-save") and config.read_text() == "--no-mtime\n"


def test_its_lines_that_are_sensitive_or_do_nothing_are_marked(page):
    """As they're typed: those that may tell a site who the user is, by the options' names; and
    those that dl-ui's own options go over."""
    configs_of(page)
    lines = ["# --password none", "--username me", "--no-mtime", "--proxy socks5://127.0.0.1:9"]
    lines += ["--add-headers 'Referer:https://a.example'", "--write-comments", "--netrc"]
    page.fill("#plugins-text", "\n".join(lines))
    until(page, f"() => ({MARKED})('beaten').join() === '4'")
    assert page.evaluate(MARKED, "sensitive") == [2, 5, 7]
    said = page.locator("#plugins-said > div").all_inner_texts()
    assert said == [
        "Lines 2, 5 and 7 may contain sensitive information",
        "Line 4 is overridden by dl-ui",
    ]
    page.click("#plugins-text")
    page.keyboard.press("Control+End")
    page.keyboard.type("\n--no-suc")  # (not an option yet: the others' marks stay)
    page.wait_for_timeout(600)
    assert (page.evaluate(MARKED, "beaten"), page.evaluate(MARKED, "sensitive")) == ([4], [2, 5, 7])


def test_its_tool_checks_it_as_its_saved(page, site):
    """A spinner in Save meanwhile, which saves once however often it's pressed; closed meanwhile,
    the editor waits for that, and asks nothing."""
    configs_of(page)
    held = []
    page.route("**/api/tools/ytdlp/config", held.append)  # (its tool takes its time)
    page.fill("#plugins-text", "--no-mtime\n")
    page.click("#plugins-save")
    page.wait_for_selector("#plugins-save .spinner-border")
    assert page.is_disabled("#plugins-save")
    page.click("#plugins-sheet .btn-close")
    assert page.evaluate(OPEN) and page.locator("dialog.ask[open]").count() == 0
    held[0].continue_()
    until(page, f"() => !({OPEN})()", timeout=20000)
    assert page.locator("dialog.ask[open]").count() == 0 and len(held) == 1
    config = site.downloads.parent / "config" / "yt-dlp" / "config"
    assert config.read_text() == "--no-mtime\n"


def test_a_config_that_its_tool_rejects_is_said_on_the_page(page, site):
    """On the navbar's button and Settings' tab, till it's right again."""
    config = site.downloads.parent / "config" / "yt-dlp" / "config"
    marks = ("#settings-wrong", "#tools-wrong")
    assert all(page.is_hidden(mark) for mark in marks)
    config.write_text("--no-such-option\n")
    page.evaluate("fetch('api/tools')")  # (as dl-ui starts, or Settings opens)
    page.wait_for_selector(marks[0], timeout=20000)
    page.click('[data-bs-target="#settings-modal"]')
    page.wait_for_selector(marks[1])
    page.click("#tab-btn-tools")
    page.click("#tool-list [data-config=ytdlp]")
    until(page, OPEN)
    page.fill("#plugins-text", "--no-mtime\n")
    page.click("#plugins-save")
    for mark in marks:
        page.wait_for_selector(mark, state="hidden", timeout=20000)


def test_settings_that_its_tool_doesnt_know_are_marked(page):
    """gallery-dl takes them, and says nothing of it: the config's saved, and it's said still."""
    configs_of(page, "gallerydl")
    page.fill("#plugins-text", '{"extractor": {\n "vidoes": false,\n "videos": true}}')
    until(page, f"() => ({MARKED})('unknown').join() === '2'")
    assert page.evaluate(SAID) == "Line 2 may be unknown to gallery-dl"
    page.click("#plugins-save")
    until(page, SAVED, timeout=20000)
    assert page.evaluate(MARKED, "unknown") == [2]


def test_the_same_words_in_each_tools_own_way(page):
    configs_of(page, "gallerydl")
    lines = ['{"extractor": {', ' "reddit": {"client-id": "x"},', ' "password": null,']
    lines += [' "cookies": "",', ' "cookies": ["firefox"],', ' "#cookies": "x",']
    lines += [' "sessions": 3}}']
    page.fill("#plugins-text", "\n".join(lines))
    assert page.evaluate(MARKED, "sensitive") == [2, 5]
    page.keyboard.press("Escape")
    page.click('dialog.ask[open] button:text-is("Don\'t save")')
    page.click("#tool-list [data-config=cyberdl]")
    until(page, OPEN)
    page.fill("#plugins-text", "auth:\n  api_key: abc\n  x: ''\nuser_agent: Me\ndownloads: 3\n")
    assert page.evaluate(MARKED, "sensitive") == [2, 4]


def test_a_profiles_config_goes_over_global_or_without_it(anywhere, site):
    """In its color, grayed out while it has none. Whether its downloads use GLOBAL too is saved
    with it; deleted, it's as before, and Undo brings both back."""
    page = anywhere
    away = profile(page)
    config = site.downloads.parent / "config/profiles" / away / "yt-dlp/config"
    configs_of(page)
    path = f"config {away}"
    item = f"document.querySelector(\"#plugins-list [data-path='{path}']\")"
    grayed = f"() => {item}.matches('.unloaded')"
    assert page.evaluate(grayed)
    choose(page, path)
    until(page, f"() => ({TYPED})() === ''")
    assert page.is_checked("#plugins-global") and page.is_disabled("#plugins-delete")
    if page.is_visible("#plugins-chosen"):
        assert page.evaluate(CHOSEN) == "Config · Away"
    page.fill("#plugins-text", "--no-mtime\n")
    page.click("#plugins-global")
    page.click("#plugins-save")
    until(page, SAVED, timeout=20000)
    assert config.read_text() == "--no-mtime\n" and not page.evaluate(grayed)
    page.click("#plugins-global")  # (a change by itself)
    page.click("#plugins-save")
    until(page, SAVED, timeout=20000)
    page.click("#plugins-global")
    page.click("#plugins-save")
    until(page, SAVED, timeout=20000)
    page.click("#plugins-delete")
    until(page, f"() => ({TYPED})() === '' && document.querySelector('#plugins-global').checked")
    assert not config.exists() and page.evaluate(grayed)
    page.click(".toast .toast-undo")
    until(page, f"() => ({TYPED})() === '--no-mtime\\n'", timeout=20000)
    assert config.read_text() == "--no-mtime\n" and not page.is_checked("#plugins-global")


def test_a_downloads_sheet_goes_by_its_profiles_config(page):
    """Its options are shown over what that says, not GLOBAL; one of its own that's as GLOBAL has it
    stays its own."""
    away = profile(page)
    job = page.evaluate(
        """async ([url, proxy]) => {
             const send = (method, to, body) => fetch(to, {method,
               headers: {'content-type': 'application/json'}, body: JSON.stringify(body)});
             await send('PUT', `api/tools/ytdlp/config?profile=${proxy}`,
               {text: '--embed-subs\\n--format-sort res:480\\n'});
             await send('POST', 'api/queue/pause');
             const res = await send('POST', 'api/jobs', {url, proxy, tool: 'ytdlp', paused: true,
               options: {subtitles: false}});
             return (await res.json())[0].id;
           }""",
        ["http://127.0.0.1:9/a", away],
    )
    chip = f'#jobs .job[data-id="{job}"] .job-tool'
    page.wait_for_selector(chip)
    page.click(chip)
    page.wait_for_selector("#job-sheet[open]")
    option = '#job-sheet-options [data-key="{}"]'
    assert page.input_value(option.format("quality")) == "480"
    assert not page.is_checked(option.format("subtitles"))
    page.select_option(option.format("quality"), "720")
    with page.expect_request(lambda r: r.method == "PATCH") as patch:
        page.click("#job-sheet-save")
    assert patch.value.post_data_json["options"] == {"quality": "720", "subtitles": False}


def test_the_other_file_waits_for_whats_unsaved(anywhere, site):
    """Changed, another file opens once it's said what to do: Cancel leaves everything as it was."""
    page = anywhere
    profile(page)
    configs_of(page)
    page.fill("#plugins-text", "--no-mtime\n")
    choose(page, "config direct")
    page.click('dialog.ask[open] button:text-is("Cancel")')
    assert page.evaluate(TYPED) == "--no-mtime\n"
    if page.is_visible("#plugins-chosen"):
        assert page.evaluate(CHOSEN) == "Config · GLOBAL"
    choose(page, "config direct")
    page.click('dialog.ask[open] button:text-is("Don\'t save")')
    until(page, f"() => ({TYPED})() === ''")
    assert (site.downloads.parent / "config/yt-dlp/config").read_text() == FIRST


def test_esc_shuts_the_menu_then_the_editor(phone):
    """Its button, which has the focus then, doesn't keep it."""
    configs_of(phone)
    phone.click("#plugins-chosen")
    phone.wait_for_selector("#plugins-menu.show")
    phone.keyboard.press("Escape")
    phone.wait_for_selector("#plugins-menu.show", state="hidden")
    assert phone.evaluate(OPEN)
    phone.keyboard.press("Escape")
    until(phone, f"() => !({OPEN})()")


def test_settings_says_whats_wrong_with_a_config_edited_on_disk(page, site):
    """And so does the editor, at its line."""
    (site.downloads.parent / "config/yt-dlp/config").write_text("\n--no-such-option\n")
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    row = "document.querySelector('[data-config=ytdlp]').closest('.tool-row')"
    said = f"() => {row}.querySelector('.text-danger')?.textContent"
    until(page, said, timeout=20000)
    assert page.evaluate(said) == "GLOBAL config: no such option: --no-such-option (line 2)"
    page.click("#tool-list [data-config=ytdlp]")
    until(page, f"() => ({MARKED})('wrong').join() === '2'")
    assert page.evaluate(SAID).startswith("yt-dlp: no such option")


def test_each_version_links_to_its_release_notes(page):
    """A tool's own, and those of what it runs on; the number alone is the link."""
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    version = "document.querySelector('.tool-row:has([data-config={}]) .tool-version')"
    links = f"() => [...{version}.querySelectorAll('a')].map((a) => [a.textContent, a.href])"
    until(page, f"() => {version.format('opendir')}.querySelector('a')", timeout=20000)
    own, curl = page.evaluate(links.format("opendir"))
    assert own[1] == "https://github.com/SaswatPadhi/dl-ui/releases"
    assert curl[1] == f"https://curl.se/ch/{curl[0]}.html"
    said = page.evaluate(f"() => {version.format('opendir')}.innerText")
    assert said == f"Versions: {own[0]} · curl {curl[0]}"
    ((number, url),) = page.evaluate(links.format("ytdlp"))
    assert url == f"https://github.com/yt-dlp/yt-dlp/releases/tag/{number}"
    assert page.evaluate(f"() => {version.format('ytdlp')}.innerText") == f"Version: {number}"
