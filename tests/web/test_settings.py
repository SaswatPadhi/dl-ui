"""Settings, in a browser: its duplicates (when files are copies), Auto's, Retries and File ends,
each change saved at once; a right or middle click, which switches nothing."""

from __future__ import annotations

import json

from dlui.downloaders import Item
from tests.web.conftest import DESKTOP, PHONE, Hand, close_files, gallery, open_page, serve, until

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


AUTO = "async () => (await (await fetch('api/state')).json()).auto"
# The tools as Auto's order shows them; its exceptions, by tool
ORDER = """() => [...document.querySelectorAll('#auto-priority [data-tool]')]
  .map((el) => el.dataset.tool)"""
EXCEPTIONS = """() => [...document.querySelectorAll('.auto-line')].map((line) =>
  [...line.querySelectorAll('.badge')].map((el) => el.innerText.trim()))"""
IS = "(want) => JSON.stringify(({})()) === JSON.stringify(want)"


def test_autos_order_is_dragged(page):
    """A tool's chip, moved past the others (each makes room as it's passed), is where it's let go,
    and saved so; let go where it was, or moved a little, nothing is. Moved with the arrow keys, it
    keeps the focus. Reset puts them back."""
    puts = []
    page.on("request", lambda r: r.method == "PUT" and puts.append(json.loads(r.post_data)))
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    until(page, IS.format(ORDER), ["gallerydl", "ytdlp", "cyberdl"])
    page.locator("#auto-exceptions").evaluate("(el) => el.parentElement.scrollIntoView()")

    def drag(tool: str, past: str, to: float) -> None:
        """Its chip by its left end, to there on another's (0: its left edge, 1: its right one)."""
        start, end = (
            page.locator(f"#auto-priority [data-tool={it}]").bounding_box() for it in (tool, past)
        )
        page.mouse.move(start["x"] + 5, y := start["y"] + start["height"] / 2)
        page.mouse.down()
        page.mouse.move(end["x"] + end["width"] * to, y + 4, steps=8)

    drag("gallerydl", "gallerydl", 0.3)
    page.mouse.up()
    drag("gallerydl", "ytdlp", 0.7)
    assert (
        page.evaluate(ORDER) == ["ytdlp", "gallerydl", "cyberdl"] and not puts
    )  # (not let go yet)
    page.mouse.up()
    until(page, f"async () => (await ({AUTO})()).priority[0] === 'ytdlp'")
    drag("cyberdl", "ytdlp", 0)
    page.mouse.up()
    until(page, f"async () => (await ({AUTO})()).priority[0] === 'cyberdl'")
    until(page, IS.format(ORDER), ["cyberdl", "ytdlp", "gallerydl"])
    for key, order in {
        "ArrowRight": ["ytdlp", "cyberdl", "gallerydl"],
        "ArrowDown": ["ytdlp", "gallerydl", "cyberdl"],
        "ArrowLeft": ["ytdlp", "cyberdl", "gallerydl"],
    }.items():
        page.keyboard.press(key)
        until(page, IS.format(ORDER), order)
        until(page, "() => document.activeElement.dataset.tool === 'cyberdl'")
        until(page, f"async () => (await ({AUTO})()).priority.join() === '{','.join(order)}'")
    page.click("#auto-reset")
    until(page, IS.format(ORDER), ["gallerydl", "ytdlp", "cyberdl"])
    until(page, "() => document.querySelector('#auto-reset').disabled")
    assert [list(put["auto"]) for put in puts] == [["priority"]] * 5 + [["priority", "exceptions"]]


def test_autos_order_is_dragged_with_a_finger(browser, base):
    """On a touch screen: the page doesn't scroll with it."""
    page = open_page(browser, base, PHONE, has_touch=True, is_mobile=True, reduced_motion="reduce")
    hand = Hand(page)
    page.tap('[data-bs-target="#settings-modal"]')
    page.tap("#tab-btn-tools")
    until(page, IS.format(ORDER), ["gallerydl", "ytdlp", "cyberdl"])
    # (the tools above it as they are once their versions are known)
    until(page, "() => document.querySelectorAll('.tool-version a').length > 4", timeout=30_000)
    page.locator("#auto-exceptions").evaluate("(el) => el.parentElement.scrollIntoView()")
    scrolled = "() => document.querySelector('.settings-pane').scrollTop"
    was = page.evaluate(scrolled)
    hand.down("#auto-priority [data-tool=gallerydl]")
    hand.move(90, -30)
    hand.up()
    until(page, f"async () => (await ({AUTO})()).priority[0] === 'ytdlp'")
    assert page.evaluate(scrolled) == was
    page.click("#auto-reset")
    until(page, "() => document.querySelector('#auto-reset').disabled")
    page.context.close()
    assert not page.errors


def test_autos_exceptions(page):
    """A site added, written as dl-ui keeps it, with the tool chosen; several pasted, a line each;
    one of them given another tool. One that isn't a site stays in the field, marked, with those
    beside it, till it's put right (Esc clears it, and leaves Settings open). One taken away, the
    next one has the focus."""
    site = "#auto-site"
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.fill(site, "https://www.Files.example/s/1")
    page.press(site, "Enter")
    until(page, IS.format(EXCEPTIONS), [["yt-dlp", "files.example"]])
    page.click("#auto-tool")
    page.click("#auto-tools [data-tool=curl]")
    page.evaluate("""() => {
      const data = new DataTransfer();
      data.setData('text', 'x.com\\n files.example\\nreddit.com');
      document.querySelector('#auto-site').dispatchEvent(
        new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
    }""")
    page.click("#auto-add [type=submit]")
    until(page, IS.format(EXCEPTIONS), [["curl", "x.com", "files.example", "reddit.com"]])
    page.click("#auto-tool")
    page.click("#auto-tools [data-tool=ytdlp]")
    page.fill(site, "x.com nowhere")
    page.press(site, "Enter")
    until(page, f"() => document.querySelector('{site}').matches('.is-invalid')")
    assert page.input_value(site) == "x.com nowhere"
    page.press(site, "Escape")
    assert page.input_value(site) == "" and page.locator("#settings-modal").is_visible()
    page.fill(site, "x.com")
    page.press(site, "Enter")
    shown = [["curl", "files.example", "reddit.com"], ["yt-dlp", "x.com"]]
    until(page, IS.format(EXCEPTIONS), shown)
    page.click('[data-site="files.example"]')
    until(page, IS.format(EXCEPTIONS), [["curl", "reddit.com"], ["yt-dlp", "x.com"]])
    until(page, "() => document.activeElement.dataset.site === 'reddit.com'")
    assert page.evaluate(AUTO)["exceptions"] == {"reddit.com": "curl", "x.com": "ytdlp"}
    page.click("#auto-reset")
    until(page, IS.format(EXCEPTIONS), [])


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
    names = page.locator("#tool-list .tool-line .badge").all_inner_texts()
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


def test_a_retries_menu_open_as_the_other_is_saved_stays_open(page):
    """Settings' Retries: one's menu, opened as what was chosen in the other is saved, stays open
    as that's shown."""
    shown = """() => [...document.querySelectorAll('#retry-max .count, #retry-every .count')]
      .map((el) => el.textContent)"""
    held = []
    page.route("**/api/settings", held.append)
    page.click('[data-bs-target="#settings-modal"]')
    until(page, f'() => JSON.stringify(({shown})()) === \'["3","5 min"]\'')
    page.click("#retry-max > button")
    with page.expect_request("**/api/settings"):
        page.click('#retry-max [data-count=""]')
    while not held:  # (asked to be saved: held, till the other's menu is open)
        page.wait_for_timeout(50)
    page.click("#retry-every > button")
    held[0].continue_()
    page.unroute("**/api/settings")
    until(page, f'() => JSON.stringify(({shown})()) === \'["No limit","5 min"]\'')
    page.click('#retry-every [data-count="600"]')
    until(page, f'() => JSON.stringify(({shown})()) === \'["No limit","10 min"]\'')


def test_a_right_or_middle_click_switches_nothing(page):
    """A right click on a setting's switch, or on its label, is for the browser's menu alone, and a
    middle one isn't a click either: the setting stays as it was (WebKit took them for clicks)."""
    page.click('[data-bs-target="#settings-modal"]')
    for button in ("right", "middle"):
        page.click("label[for='pv-full']", button=button)
        assert not page.is_checked("#pv-full"), button
        page.click("#pv-full", button=button)
        assert not page.is_checked("#pv-full"), button


def test_an_image_with_no_smaller_picture_has_one_if_settings_says_so(browser):
    """An image that its site has no smaller picture of has none, till Settings has full images
    fetched for their thumbnails (Previews; off at first), saved as it's flipped."""
    link = "https://media.test/1.jpg"
    item = Item("a", "a/1.jpg", url=link, thumb=link)
    pictured = """async () =>
      Boolean((await (await fetch('api/jobs/done00/items')).json())[0].thumb)"""
    with serve(jobs=[gallery()], items={"done00": [item]}) as site:
        page = open_page(browser, site.url, DESKTOP)
        assert not page.evaluate(pictured)
        page.click('[data-bs-target="#settings-modal"]')
        assert not page.is_checked("#pv-full")
        page.click("#pv-full")
        until(page, pictured)
        page.click("#pv-full")
        until(page, f"async () => !(await ({pictured})())")


def test_file_ends_are_chosen_under_prefetch(page):
    """Settings' File ends, under Prefetch: its kinds, and MEGA's own switch (apart from its
    clips'), saved as they're flipped, and its Max. as it's chosen; with none of its kinds, Max.
    and MEGA's greyed out, MEGA's off as it's shown (as saved, once a kind is on again)."""
    previews = "async () => (await (await fetch('api/state')).json()).queue.previews"
    shown = """() => {
      const [most, mega] = [$('#fe-most .dropdown-toggle'), $('#fe-mega')];
      const kinds = ['videos', 'audio', 'archives'].map((kind) => $(`#fe-${kind}`).checked);
      return JSON.stringify([most.textContent.trim(), most.disabled, ...kinds, mega.checked,
        mega.disabled]);
    }""".replace("$(", "document.querySelector(")
    shows = f"(want) => ({shown})() === JSON.stringify(want)"
    page.click('[data-bs-target="#settings-modal"]')
    until(page, shows, ["5 MB", False, True, True, True, False, False])
    page.click("#fe-mega")
    until(page, f"async () => (await ({previews})()).ends_quota")
    chosen = page.evaluate(previews)
    assert (chosen["clips_quota"], chosen["prefetch_quota"]) == (True, False)  # (clips': apart)
    for kind in ("videos", "audio", "archives"):
        page.click(f"#fe-{kind}")
    until(page, shows, ["5 MB", True, False, False, False, False, True])
    chosen = page.evaluate(previews)
    assert not (chosen["ends_videos"] or chosen["ends_audio"] or chosen["ends_archives"])
    assert chosen["ends_quota"]  # (as it was)
    page.click("#fe-audio")
    until(page, shows, ["5 MB", False, False, True, False, True, False])
    page.click("#fe-most > button")
    assert page.locator("#fe-most .dropdown-item").all_text_contents() == [
        "1 MB",
        "2 MB",
        "5 MB",
        "10 MB",
        "20 MB",
        "50 MB",
    ]
    page.click('#fe-most [data-value="20"]')
    until(page, shows, ["20 MB", False, False, True, False, True, False])
    assert page.evaluate(previews)["ends_most"] == 20


def test_storage_is_kept_as_chosen_and_purged_as_asked(page, site):
    """Storage: how much each kind takes, measured as it's opened; for how long it's kept, saved as
    it's chosen (the trash: forever, as its own window says then). A kind purged, after a question
    where it isn't made again: nothing left to purge. One that couldn't be: said, and as it was."""
    for name in ("a.bin", "b.bin", "c.bin"):
        (site.downloads / name).write_bytes(b"x" * 2048)
    (pictures := site.downloads.parent / "cache" / "files").mkdir(parents=True, exist_ok=True)
    (pictures / "a.webp").write_bytes(b"x" * 4096)
    delete = "async (name) => (await fetch(`api/files/${name}`, {method: 'DELETE'})).status"
    assert page.evaluate(delete, "a.bin") == 200
    # A kind's size and whether there's something to purge; and all of them
    row = """([kind, size, some]) => {
      const row = document.querySelector(`#storage-list [data-kind=${kind}]`);
      return row?.querySelector('.size').innerText.replace('\\u00a0', ' ') === size
        && row.querySelector('[data-purge]').disabled !== some;
    }"""
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-storage")
    until(page, row, ["thumbnails", "4.0 KB", True])
    page.evaluate("() => document.querySelector('#storage-list').click()")  # (between its rows)
    page.click("#storage-list [data-kind=trash] .pick")
    page.click("#storage-list [data-kind=trash] [data-keep=null]")
    until(page, "async () => (await (await fetch('api/storage')).json()).keep.trash === null")
    until(page, "() => document.querySelector('[data-kind=trash] .pick').innerText === 'forever'")
    page.keyboard.press("Escape")
    page.click("#open-downloads")
    page.click("#files-trash")
    no_ring = (
        "() => document.querySelector('#files-list [data-idx]')"
        " && !document.querySelector('#files-list .trash-ring')"
    )
    until(page, no_ring)
    close_files(page)
    assert page.evaluate(delete, "b.bin") == 200
    (pictures / "b.webp").write_bytes(b"x" * 4096)
    page.click('[data-bs-target="#settings-modal"]')
    until(page, row, ["trash", "4.0 KB", True])
    until(page, row, ["thumbnails", "8.0 KB", True])
    page.click("#storage-list [data-kind=trash] [data-purge]")
    page.click("dialog.ask .btn-danger")
    until(page, row, ["trash", "0 B", False])
    assert page.evaluate("async () => (await (await fetch('api/trash')).json()).count") == 0
    assert page.evaluate(delete, "c.bin") == 200
    until(page, row, ["trash", "2.0 KB", True])  # (the trash's: as it changes)
    page.route(
        "**/api/storage/thumbnails",
        lambda route: route.fulfill(status=409, json={"detail": "Cannot purge them"}),
        times=1,
    )
    page.click("#storage-list [data-kind=thumbnails] [data-purge]")
    until(page, "() => document.querySelector('.toast')?.innerText.includes('Cannot purge them')")
    until(page, row, ["thumbnails", "8.0 KB", True])
    page.click("#storage-list [data-kind=thumbnails] [data-purge]")
    until(page, row, ["thumbnails", "0 B", False])
