"""Answers that come late, in a browser: once something else is asked for in that window, they
aren't taken for its own; nor do they take away what's been typed or opened since. (The file
windows': test_files.py; a plugin's text, in the Config Editor: test_plugins.py.)"""

from __future__ import annotations

import json

import pytest

from tests.web.conftest import DESKTOP, NOWHERE, open_page, serve, stays, until
from tests.web.test_configs import choose, configs_of, profile
from tests.web.test_plugins import MODULE, OPEN, TYPED, folder

SETTINGS = '[data-bs-target="#settings-modal"]'
ONE, TWO = NOWHERE.format("one"), NOWHERE.format("two")
LINKS = "() => [...document.querySelectorAll('#urls > div')].map((el) => el.textContent)"
SHOWN = "(text) => document.querySelector(text[0]).textContent.includes(text[1])"


def came(page, held, n: int = 1) -> list:
    """The requests ``held`` back, once there are as many: a page is a moment late with them."""
    for _ in range(100):
        if len(held) >= n:
            return held
        page.wait_for_timeout(50)
    raise AssertionError(f"{len(held)} of {n} requests came")


def test_a_tools_config_isnt_taken_for_anothers(page):
    """Config tapped for one tool, then for another before that one's has come."""
    page.click(SETTINGS)
    page.click("#tab-btn-tools")
    held = []
    page.route("**/api/tools/ytdlp/configs", held.append)
    page.click("#tool-list [data-config=ytdlp]")
    page.click("#tool-list [data-config=curl]")
    until(page, OPEN)
    text = until(page, TYPED)
    with page.expect_response("**/api/tools/ytdlp/configs"):
        came(page, held)[0].continue_()
    stays(page, f"(text) => ({TYPED})() === text", text)


@pytest.mark.parametrize("closed", [True, False], ids=["closed", "closing"])
def test_a_tools_config_isnt_opened_once_settings_is_closed(page, closed):
    """Config tapped, and Settings closed before it has come, or on its way out still."""
    page.click(SETTINGS)
    page.click("#tab-btn-tools")
    held = []
    page.route("**/api/tools/ytdlp/configs", held.append)
    page.click("#tool-list [data-config=ytdlp]")
    came(page, held)
    page.click("#settings-modal .btn-close")
    if closed:
        page.wait_for_selector("#settings-modal", state="hidden")
    held[0].continue_()
    stays(page, f"() => !({OPEN})() && !document.querySelector('.modal.show')")


def test_a_file_thats_slow_to_load_is_passed_over_for_another(page, site):
    """The one that's open still, too: tapped, it stays. And one that failed to load once another
    was picked isn't locked for that: it's loaded once it's picked again."""
    (folder(site) / "one.py").write_text(MODULE)
    configs_of(page, "gallerydl")
    held = []
    page.route("**/api/tools/gallerydl/plugins/one.py", held.append)
    for n, other in enumerate(("config ", "config direct"), 1):
        choose(page, "one.py")
        choose(page, other)
        came(page, held, n)[-1].abort()
        stays(
            page,
            "(path) => document.querySelector(`#plugins-list [data-path='${path}']`)"
            ".ariaCurrent === 'true'",
            other,
        )
        assert not page.evaluate("document.querySelector('#plugins-text').readOnly")
    page.unroute("**/api/tools/gallerydl/plugins/one.py")
    choose(page, "one.py")
    until(page, f"(text) => ({TYPED})() === text", MODULE)
    assert not page.evaluate("document.querySelector('#plugins-text').readOnly")


def deleting(page, held) -> None:
    """A profile's config of yt-dlp's is being deleted: the server's answer, ``held``."""
    away = profile(page)
    configs_of(page)
    choose(page, f"config {away}")
    page.fill("#plugins-text", "--no-mtime\n")
    page.click("#plugins-save")
    page.wait_for_selector("#plugins-delete:enabled", timeout=20000)
    page.route("**/api/tools/ytdlp/config?profile=*", held.append)
    page.click("#plugins-delete")


def test_whats_typed_in_a_config_as_another_is_deleted_stays(page):
    """GLOBAL's, picked and typed in before a profile's is gone: it stays open, and as typed."""
    deleting(page, held := [])
    choose(page, "config ")
    page.fill("#plugins-text", "--mtime\n")
    came(page, held)[0].continue_()
    page.wait_for_selector(".toast.undoable")  # (deleted)
    assert page.evaluate(TYPED) == "--mtime\n" and page.is_enabled("#plugins-save")


def test_a_tools_config_opened_as_anothers_is_deleted_stays(page):
    """The editor's closed before it's gone, and opened for another tool: with that one's files."""
    deleting(page, held := [])
    page.click("#plugins-sheet .btn-close")
    page.click("#tool-list [data-config=curl]")
    text, listed = until(page, TYPED), page.inner_text("#plugins-list")
    none = {"configs": {}, "first": "", "writable": True, "language": "flags"}
    came(page, held)[0].fulfill(json=none)  # (none of that tool's left)
    page.wait_for_selector(".toast.undoable")
    stays(page, f"(text) => ({TYPED})() === text", text)
    assert page.inner_text("#plugins-list") == listed and "Away" in listed


def test_whats_typed_in_the_editor_opened_again_as_one_is_deleted_stays(page, site):
    """Closed before it's gone, and opened for the same tool, with that profile's config picked."""
    away = profile(page)
    config = site.downloads.parent / "config" / "profiles" / away / "yt-dlp" / "config"
    config.parent.mkdir(parents=True)
    config.write_text("--no-mtime\n")
    configs_of(page)
    choose(page, f"config {away}")
    held = []
    page.route("**/api/tools/ytdlp/config?profile=*", held.append)
    page.click("#plugins-delete")
    page.click("#plugins-sheet .btn-close")
    page.click("#tool-list [data-config=ytdlp]")
    until(page, OPEN)
    choose(page, f"config {away}")
    page.fill("#plugins-text", "--mtime\n")
    came(page, held)[0].continue_()
    page.wait_for_selector(".toast.undoable")
    assert page.evaluate(TYPED) == "--mtime\n" and page.is_enabled("#plugins-save")


def test_a_plugins_review_isnt_taken_for_anothers(browser):
    """Review opened for one download, then for another before that one's has come. And one that's
    closed as it's merged leaves the other, opened meanwhile, open. Nor is one opened over another
    window, opened since."""
    page_of = "(id) => { import('./js/review.js').then((m) => m.openReview(id)); }"
    held = []

    def plugin(route):
        first = "done00" in route.request.url
        if route.request.method == "POST" or (first and not held):
            return held.append(route)
        return route.fulfill(json=answer("one" if first else "two"))

    def answer(name):
        lists = {key: [] for key in ("added", "notes", "parts", "saved", "better")}
        return {
            "plugin": f"{name}.json",
            "text": "{}\n",
            "new": True,
            "improves": False,
            "removed": {},
            "check": None,
            **lists,
        }

    with serve(finished=2) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/api/jobs/*/plugin", plugin)
        page.evaluate(page_of, "done00")
        page.evaluate(page_of, "done01")
        until(page, SHOWN, ["#review-title", "two"])
        came(page, held)[0].fulfill(json=answer("one"))
        stays(page, SHOWN, ["#review-title", "two"])
        page.click("#review-merge")
        page.click("#review-sheet .btn-close")
        page.evaluate(page_of, "done00")
        until(page, SHOWN, ["#review-title", "one"])
        came(page, held, 2)[1].fulfill(status=204)
        stays(page, "() => document.querySelector('#review-sheet').open")
        page.click("#review-sheet .btn-close")
        held.clear()
        page.evaluate(page_of, "done00")
        page.click(SETTINGS)
        came(page, held)[0].fulfill(json=answer("one"))
        stays(page, "() => !document.querySelector('#review-sheet').open")


def test_a_proxys_test_isnt_taken_for_anothers(page):
    """A profile's proxy tested, then another edited: that one's form says nothing of it. And one
    that's saved meanwhile leaves the other's form as it is, and as typed."""
    one, two = profile(page, "One"), profile(page, "Two")
    page.click(SETTINGS)
    page.click("#tab-btn-proxies")
    held = []
    page.route("**/api/proxies/test", held.append)
    page.route(f"**/api/proxies/{two}", held.append)
    edit = "#proxy-list [data-id='{}'] [data-act=edit]"
    page.click(edit.format(one))
    page.click("#proxy-form-test")
    page.click(edit.format(two))
    page.click("#proxy-form-test:enabled")  # (its own, at once)
    came(page, held)[0].fulfill(json={"ok": True, "ip": "203.0.113.1", "seconds": 0.1})
    came(page, held, 2)[1].fulfill(json={"ok": True, "ip": "203.0.113.2", "seconds": 0.1})
    until(page, SHOWN, ["#proxy-form-result", "203.0.113.2"])
    page.click("#proxy-save")
    page.click(edit.format(one))
    page.fill("#proxy-name", "Typed")
    came(page, held, 3)
    assert page.is_enabled("#proxy-save")  # (its own)
    with page.expect_response(f"**/api/proxies/{two}"):
        held[2].continue_()
    stays(page, "() => document.querySelector('#proxy-name').value === 'Typed'")
    assert page.is_visible("#proxy-form")


def test_sites_taken_off_autos_list_in_a_row_all_go(page):
    """Each of them, though the one before is still being saved."""
    page.click(SETTINGS)
    page.click("#tab-btn-tools")
    page.fill("#auto-site", "a.example b.example c.example")
    page.press("#auto-site", "Enter")
    site = "#auto-exceptions [data-site='{}.example']"
    page.wait_for_selector(site.format("c"))
    held = []

    def first_held(route):
        held.append(route)
        if len(held) > 1:
            route.continue_()

    page.route("**/api/settings", first_held)
    page.click(site.format("a"))
    page.click(site.format("b"))
    came(page, held)[0].continue_()
    left = (
        "[...document.querySelectorAll('#auto-exceptions [data-site]')].map((x) => x.dataset.site)"
    )
    stays(page, f"() => {left}.join() === 'c.example'")


def test_a_site_typed_as_another_is_added_to_autos_list_stays(page):
    """Its field is cleared of that one alone."""
    page.click(SETTINGS)
    page.click("#tab-btn-tools")
    held = []
    page.route("**/api/settings", held.append)
    page.fill("#auto-site", "a.example")
    page.press("#auto-site", "Enter")
    page.fill("#auto-site", "b.example")
    came(page, held)[0].continue_()
    page.wait_for_selector("#auto-exceptions [data-site='a.example']")
    assert page.input_value("#auto-site") == "b.example"


@pytest.mark.parametrize("typed", [len(TWO) - 3, 0], ids=["in part", "not yet"])
def test_a_link_typed_as_others_are_added_stays(page, typed):
    """What's been typed in the link box since stays there, and so does its caret, on a line of its
    own; with what isn't a link, as ever."""
    page.click("#urls")
    for line in ("a note", "", ONE):
        page.keyboard.type(line)
        if line != ONE:
            page.keyboard.press("Enter")
    held = []
    page.route("**/api/jobs", held.append)
    page.click("#paused-btn")
    page.click("#urls")
    page.keyboard.press("Control+End")
    page.keyboard.press("Enter")
    page.keyboard.type(TWO[:typed])
    came(page, held)[0].continue_()
    until(page, f"(lines) => ({LINKS})().join() === lines.join()", ["a note", TWO[:typed]])
    page.keyboard.type(TWO[typed:])
    assert page.evaluate(LINKS) == ["a note", TWO]


def test_many_links_all_go_through_the_profile_chosen_for_them(page):
    """More than one request takes, and another profile is chosen before they're all in."""
    away = profile(page)
    page.wait_for_selector(f"#proxy-menu [data-proxy='{away}']", state="attached")
    page.evaluate(
        """(url) => { const box = document.querySelector('#urls');
          box.replaceChildren(...Array.from({length: 501}, (_, n) => Object.assign(
            document.createElement('div'), {textContent: url.replace('{}', n)})));
          box.dispatchEvent(new InputEvent('input')); }""",
        NOWHERE,
    )
    held = []
    page.route("**/api/jobs", held.append)
    page.click("#paused-btn")
    page.click("#proxy-toggle")
    page.click(f"#proxy-menu [data-proxy='{away}']")
    with page.expect_request("**/api/jobs") as second:
        came(page, held)[0].fulfill(
            status=409, json={"detail": "Already in the queue"}
        )  # (that part: on)
    sent = [json.loads(request.post_data) for request in (held[0].request, second.value)]
    assert [(len(one["urls"]), one["proxy"]) for one in sent] == [(500, "direct"), (1, "direct")]


def test_a_links_options_arent_taken_for_anothers(page):
    """A line's options tapped, then another line's before that one's tool is known; or another
    window opened, which they aren't opened over."""
    held = []

    def asked(route):
        if json.loads(route.request.post_data)["urls"] == [TWO]:
            return route.continue_()
        return held.append(route)

    page.route("**/api/resolve", asked)
    page.click("#urls")
    page.keyboard.type(ONE)
    page.keyboard.press("Enter")
    page.keyboard.type(TWO)
    page.click(".link-opts[data-line='0']")
    page.click(".link-opts[data-line='1']")
    until(page, SHOWN, ["#link-sheet-title", TWO])
    for route in came(page, held):
        route.continue_()
    stays(page, SHOWN, ["#link-sheet-title", TWO])
    page.click("#link-sheet .sheet-foot >> text=Cancel")
    held.clear()
    page.fill("#urls", NOWHERE.format("three"))
    page.click(".link-opts[data-line='0']")
    page.click(SETTINGS)
    for route in came(page, held):
        route.continue_()
    stays(page, "() => !document.querySelector('#link-sheet').open")


@pytest.mark.parametrize("since", ["being queued", "typed over"])
def test_the_options_of_a_link_thats_gone_arent_shown(page, since):
    """They were tapped before its tool was known, and it isn't one to have some by then."""
    held, queued = [], []
    page.route("**/api/resolve", held.append)
    page.route("**/api/jobs", queued.append)
    page.click("#urls")
    page.keyboard.type(ONE)
    page.click(".link-opts[data-line='0']")
    came(page, held)
    if since == "being queued":
        page.click("#paused-btn")
        came(page, queued)
    else:
        page.fill("#urls", TWO)
    for route in held:
        route.continue_()
    stays(page, "() => !document.querySelector('#link-sheet').open")


def test_a_profiles_browser_opened_twice_is_shown_once(page):
    """Its button tapped again before it's open: the window is the browser's still."""
    one = profile(page, "One")
    held, others = [], []
    page.route("**/api/proxies/*/browser", held.append)
    page.route("**/api/proxies/*/browser/screen*", others.append)  # (its picture: on its way)
    page.click(SETTINGS)
    page.click("#tab-btn-proxies")
    for _ in range(2):
        page.click(f"#proxy-list [data-id='{one}'] [data-act=browse]")
    for route in list(came(page, held, 2)):
        route.fulfill(status=204)
    stays(page, "() => document.querySelector('#inspect').matches('[open].taking')")
    assert [route.request.method for route in held] == ["POST", "POST"]  # (not closed again)


def test_a_downloads_folder_isnt_opened_over_anothers(browser):
    """Its button tapped, then another's before it's known where the first is: that other's is
    opened. Nor is one opened over another window, opened since."""
    with serve(finished=2, files=["one/1.bin", "two/2.bin"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        held = []
        page.route("**/api/jobs/*/folder", held.append)
        for job in ("done00", "done01"):
            page.click(f".job[data-id={job}] [data-action=folder]")
        for route, its in zip(came(page, held, 2), ("one", "two"), strict=True):
            route.fulfill(json={"path": its})
        until(page, SHOWN, ["#files-path", "two"])
        page.click("#files-modal .btn-close")
        page.wait_for_selector("#files-modal", state="hidden")
        page.click(".job[data-id=done00] [data-action=folder]")
        page.click(SETTINGS)
        came(page, held, 3)[2].fulfill(json={"path": "one"})
        stays(page, "() => !document.querySelector('#files-modal').matches('.show')")
