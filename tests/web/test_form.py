"""The add form, in a browser: the links box (a row a line), each link's cell and sheet, and what
Queue sends."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from tests.web.conftest import NOWHERE, add, until
from tests.web.test_dupes import asked

LINKS = [
    ("https://www.youtube.com/watch?v=YE7VzlLtp-4", "ytdlp"),
    ("https://www.flickr.com/photos/nasa2explore/albums/72157719264386711", "gallerydl"),
    ("https://mega.nz/folder/NkQ2xbZT#Lr8yP3dVwqH5sT0aE7cJ1g", "megatools"),
    (
        "https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/debian-13.2.0-amd64-netinst.iso",
        "curl",
    ),
    ("https://download.blender.org/release/", "opendir"),
]

TEXT = "() => [...document.querySelector('#urls').children].map((d) => d.textContent).join('\\n')"
# A row a line: rows (divs) of text alone, a <br> at the end of an empty one, nothing else
ROWS = """() => [...document.querySelector('#urls').childNodes].every((n) => n.nodeName === 'DIV'
  && [...n.childNodes].every((c) => c.nodeType === 3 && !c.data.includes('\\n')
    || c.nodeName === 'BR' && !c.nextSibling))"""
GEOMETRY = """() => {
  const box = document.querySelector('#urls');
  const rows = [...box.children].map((d) => {
    const r = d.getBoundingClientRect(), s = getComputedStyle(d);
    const range = document.createRange();
    range.selectNodeContents(d);
    const tops = [...range.getClientRects()].map((q) => Math.round(q.top * 10) / 10);
    const lines = [...new Set(tops)];
    const above = r.top + d.clientTop + parseFloat(s.paddingTop);
    const below = r.bottom - parseFloat(s.paddingBottom);
    return { top: r.top + d.clientTop, bottom: r.bottom, lines, mid: (above + below) / 2 };
  });
  const cells = [...document.querySelectorAll('.link-opts')].map((b) => {
    const r = b.getBoundingClientRect(), i = b.querySelector('i').getBoundingClientRect();
    return { line: +b.dataset.line, top: r.top, bottom: r.bottom, mid: (i.top + i.bottom) / 2,
             tool: (b.className.match(/tool-(\\w+)/) || [])[1] || null,
             own: b.classList.contains('own'), title: b.title };
  });
  const b = box.getBoundingClientRect();
  return { rows, cells, height: b.height, top: b.top + box.clientTop,
           bottom: b.bottom - box.clientTop, scrollHeight: box.scrollHeight,
           clientHeight: box.clientHeight };
}"""


def geometry(page: Any) -> dict:
    return page.evaluate(GEOMETRY)


def cells(page: Any, n: int) -> list[dict]:
    """The cells of the first ``n`` links, once each has its tool's color."""
    for _ in range(100):
        found = geometry(page)["cells"]
        if len(found) >= n and all(c["tool"] for c in found[:n]):
            return found
        page.wait_for_timeout(50)
    raise AssertionError(f"cells not colored: {geometry(page)['cells']}")


def cell(page: Any, line: int, tool: str, own: bool) -> dict:
    """A link's cell, once it's in this tool's color: as the link's own, or as Auto's pick."""
    drawn = f"""([line, tool, own]) => {{ const cell = ({GEOMETRY})().cells[line];
      return cell.tool === tool && cell.own === own && cell; }}"""
    return until(page, drawn, [line, tool, own])


def lines(page: Any) -> list[str]:
    return page.evaluate(TEXT).split("\n")


def caret(page: Any, row: int, offset: int) -> None:
    page.evaluate(
        """([row, offset]) => { const t = document.querySelector('#urls').children[row].firstChild;
           getSelection().setBaseAndExtent(t, offset, t, offset); }""",
        [row, offset],
    )


def fits(g: dict) -> bool:
    """Each cell its row's (under the rule above it), its icon centered on the row's link."""
    for c in g["cells"]:
        r = g["rows"][c["line"]]
        if r["bottom"] < g["top"] or r["top"] > g["bottom"]:
            continue  # (scrolled out of the box)
        if (
            max(abs(c["top"] - r["top"]), abs(c["bottom"] - r["bottom"]), abs(c["mid"] - r["mid"]))
            > 0.6
        ):
            return False
    return True


def paste(page: Any, text: str) -> None:
    page.evaluate(
        """(text) => { window.pasted = false;
             addEventListener('paste', () => { window.pasted = true; }, { once: true });
             return navigator.clipboard.writeText(text); }""",
        text,
    )
    page.keyboard.press("Control+V")
    until(page, "() => window.pasted")


@pytest.mark.parametrize("device", ["page", "phone"])
def test_a_row_a_link_in_its_tools_color(device, request):
    """A row a line, the first and last as tall as the others; a wrapped link's lines closer than
    links; each link's cell its row's, in its tool's color, its icon centered on the link."""
    page = request.getfixturevalue(device)
    g = geometry(page)
    one = g["rows"][0]["bottom"] - g["rows"][0]["top"]
    assert page.evaluate("() => document.querySelector('.urls-wrap').hasAttribute('data-empty')")
    assert abs(g["height"] - 2 - (3 * one + 2)) < 1.5  # (empty: 3 rows tall)
    page.fill("#urls", "\n".join(url for url, _ in LINKS))
    assert page.evaluate(ROWS)
    assert [c["tool"] for c in cells(page, 5)] == [tool for _, tool in LINKS]
    g = geometry(page)
    assert fits(g)
    single = [r["bottom"] - r["top"] for r in g["rows"] if len(r["lines"]) == 1]
    assert max(single) - min(single) < 0.6
    wrapped = next(r for r in g["rows"] if len(r["lines"]) > 1)
    between = min(
        b["lines"][0] - a["lines"][-1] for a, b in zip(g["rows"], g["rows"][1:], strict=False)
    )
    assert wrapped["lines"][1] - wrapped["lines"][0] < between - 4
    counts = page.inner_text("#tool-counts").split()
    assert counts.count("1") == 5
    names = page.locator("#tool-counts .tool-count > :first-child").all_inner_texts()
    assert names == sorted(names)


def test_pasted_links_a_row_each_undone_at_once(page):
    """Several links pasted on a line: a row each (the words between them left out); undone, as it
    was before. A link pasted just after a link, or before one: a row of its own; into the middle of
    a line, where it's put, the caret after it."""
    page.fill("#urls", LINKS[0][0])
    page.focus("#urls")
    page.keyboard.press("Control+End")
    page.keyboard.press("Enter")
    before = page.evaluate(TEXT)
    paste(page, "see https://example.com/a.mp4 and https://example.com/b.mp4!")
    assert lines(page)[-2:] == ["https://example.com/a.mp4", "https://example.com/b.mp4"]
    assert page.evaluate(ROWS)
    page.keyboard.press("Control+Z")
    assert page.evaluate(TEXT) == before and page.evaluate(ROWS)
    caret(page, 0, len(LINKS[0][0]))
    paste(page, "https://example.com/c.mp4")
    assert lines(page)[:2] == [LINKS[0][0], "https://example.com/c.mp4"]
    caret(page, 0, 0)
    paste(page, "https://example.com/d.mp4")
    assert lines(page)[:2] == ["https://example.com/d.mp4", LINKS[0][0]]
    caret(page, 1, 8)
    paste(page, "XY")
    page.keyboard.type("Z")
    assert lines(page)[1] == "https://XYZwww.youtube.com/watch?v=YE7VzlLtp-4"


def test_typing_keeps_a_row_a_line(page):
    """Enter and Shift+Enter: a row each; Ctrl+B: plain text still. All of it deleted: one empty
    row, its placeholder; typed into: rows; undone step by step: as it was, rows all along."""
    page.fill("#urls", LINKS[0][0])
    page.focus("#urls")
    page.keyboard.press("Control+End")
    page.keyboard.press("Enter")
    page.keyboard.type("https://example.com/t1")
    page.keyboard.press("Shift+Enter")
    page.keyboard.press("Control+b")
    page.keyboard.type("https://example.com/t2")
    assert lines(page) == [LINKS[0][0], "https://example.com/t1", "https://example.com/t2"]
    assert page.evaluate(ROWS)
    before = page.evaluate(TEXT)
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    assert page.evaluate(TEXT) == "" and page.evaluate(ROWS)
    assert page.evaluate("() => document.querySelector('.urls-wrap').hasAttribute('data-empty')")
    page.keyboard.type("https://example.com/n1")
    page.keyboard.press("Enter")
    page.keyboard.type("x")
    assert page.evaluate(TEXT) == "https://example.com/n1\nx" and page.evaluate(ROWS)
    for _ in range(40):  # (as many as typing made: one a key, as a busy machine types)
        page.keyboard.press("Control+Z")
        page.wait_for_timeout(30)
        assert page.evaluate(ROWS)
        if page.evaluate(TEXT) == before:
            break
    assert page.evaluate(TEXT) == before
    assert all(r["bottom"] - r["top"] > 10 for r in geometry(page)["rows"])  # (no empty row left)


def test_dropped_links_after_the_row_dropped_on(page):
    """Dropped from elsewhere: its text alone (no markup), its links a row each, after the row it's
    dropped on."""
    page.fill("#urls", "\n".join(url for url, _ in LINKS[:2]))
    row = geometry(page)["rows"][0]
    left = page.evaluate("() => document.querySelector('#urls').getBoundingClientRect().left")
    page.evaluate(
        """([x, y]) => { const dt = new DataTransfer();
           dt.setData('text/html', '<b>bold</b> <a href="https://example.com/d1">x</a>');
           dt.setData('text/plain', 'https://example.com/d1 https://example.com/d2');
           document.querySelector('#urls').dispatchEvent(new DragEvent('drop',
             { dataTransfer: dt, clientX: x, clientY: y, bubbles: true, cancelable: true })); }""",
        [left + 120, row["bottom"] - 4],
    )
    assert lines(page) == [
        LINKS[0][0],
        "https://example.com/d1",
        "https://example.com/d2",
        LINKS[1][0],
    ]
    assert "<b>" not in page.evaluate("() => document.querySelector('#urls').innerHTML")


def test_a_links_sheet(page):
    """A cell tapped: the link's sheet, Auto's pick chosen; another tool, or its options, saved
    (Save, or Enter in a field; none changed, it stays open): the link's own (its cell's color, a
    dot on its icon, the counts); Cancel changes nothing; Defaults: Auto's pick and Settings'
    options again."""
    page.fill("#urls", "\n".join(url for url, _ in LINKS[:2]))
    cells(page, 2)
    page.click('.link-opts[data-line="1"]')
    page.wait_for_selector("#link-sheet[open]")
    assert page.input_value("#link-sheet-tools input:checked") == "gallerydl"
    assert page.is_disabled("#link-sheet-save") and page.is_disabled("#link-sheet-defaults")
    page.fill('#link-sheet-options [data-key="password"]', "x")
    assert not page.is_disabled("#link-sheet-save")
    page.fill('#link-sheet-options [data-key="password"]', "")
    assert page.is_disabled("#link-sheet-save")  # (as it was: nothing to save)
    page.press('#link-sheet-options [data-key="password"]', "Enter")
    page.wait_for_timeout(100)
    assert page.is_visible("#link-sheet")
    page.fill('#link-sheet-options [data-key="password"]', "x")
    page.press('#link-sheet-options [data-key="password"]', "Enter")
    page.wait_for_selector("#link-sheet", state="hidden")
    assert "(custom)" in cell(page, 1, "gallerydl", own=True)["title"]

    page.click('.link-opts[data-line="0"]')
    page.wait_for_selector("#link-sheet[open]")
    page.click('label[for="link-tool-gallerydl"]')
    page.click("#link-sheet-save")
    page.wait_for_selector("#link-sheet", state="hidden")
    cell(page, 0, "gallerydl", own=True)
    assert "yt-dlp" not in page.inner_text("#tool-counts")

    page.click('.link-opts[data-line="0"]')
    page.wait_for_selector("#link-sheet[open]")
    page.click('label[for="link-tool-curl"]')
    page.click("#link-sheet .sheet-foot >> text=Cancel")
    page.wait_for_selector("#link-sheet", state="hidden")
    assert geometry(page)["cells"][0]["tool"] == "gallerydl"

    page.focus("#urls")
    caret(page, 0, 5)
    page.keyboard.press("Alt+Enter")  # (its line's sheet, from the keyboard)
    page.wait_for_selector("#link-sheet[open]")
    assert page.inner_text("#link-sheet-title") == LINKS[0][0]
    page.click("#link-sheet-defaults")
    assert page.input_value("#link-sheet-tools input:checked") == "ytdlp"
    page.click("#link-sheet-save")
    page.wait_for_selector("#link-sheet", state="hidden")
    cell(page, 0, "ytdlp", own=False)


def test_links_that_are_there_twice_are_marked(page):
    """A link that a download has already, or the same as one above it, as Queue would leave them
    out: its cell says so, and the line under the box, and it isn't among its tool's. Not with
    another tool of its own, nor once that download's cancelled; again, as one's added elsewhere."""
    marked = '.link-opts[data-line="0"][title^="Already in the queue"]'
    repeated = '.link-opts[data-line="2"][title^="Duplicate of a link above"]'
    said = "() => document.querySelector('#detected').innerText.trim()"
    job = add(page, 0, "curl")
    new = NOWHERE.format(1)
    page.fill("#urls", f"{NOWHERE.format(0)}?utm_source=x\n{new}\n{new}#top")
    page.wait_for_selector(marked)
    page.wait_for_selector(repeated)
    assert page.locator(".link-opts.twice").count() == 2
    assert page.evaluate(said) == "1 link already in the queue \u00b7 1 repeated link"
    assert re.sub(r"\s", "", page.inner_text("#tool-counts")) == "curl\u00d71"

    for one in (marked, repeated):
        page.click(one)
        page.click('label[for="link-tool-ytdlp"]')
        page.click("#link-sheet-save")
        page.wait_for_selector(one, state="detached")
    page.click('.link-opts[data-line="0"]')
    page.click("#link-sheet-defaults")
    page.click("#link-sheet-save")
    page.wait_for_selector(marked)

    page.evaluate("(id) => fetch(`api/jobs/${id}/cancel`, { method: 'POST' })", job)
    page.wait_for_selector(marked, state="detached")
    assert page.evaluate(said) == ""
    add(page, 0, "curl")
    page.wait_for_selector(marked)


def test_a_cell_pressed_as_its_tool_is_found_opens(page):
    """A link's cell is brought up to date as its tool is found, not drawn anew: pressed just then,
    it opens the link's options as it's let go of."""
    asks: list = []
    page.route("**/api/resolve", asks.append)  # (its answer waits, till it's let go on)
    page.fill("#urls", LINKS[0][0])
    asked(page, asks, 1)
    cell = page.locator('.link-opts[data-line="0"]')
    box = cell.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    asks.pop().continue_()
    page.wait_for_selector(f".link-opts.tool-{LINKS[0][1]}")
    page.mouse.up()
    page.wait_for_selector("#link-sheet[open]")
    assert page.inner_text("#link-sheet-title") == LINKS[0][0]


def test_a_line_that_isnt_a_link_after_all_says_so(page):
    """A line the box takes for a link that the server doesn't (no host): its options say so, as
    queueing it would, rather than opening its sheet."""
    page.fill("#urls", "http://:80/x")
    page.click('.link-opts[data-line="0"]')
    until(page, "() => document.querySelector('#toasts').textContent.includes('Not an http(s)')")
    assert not page.is_visible("#link-sheet")


def test_a_links_sheet_opened_again_before_its_close_event(page):
    """Saved, then opened again at once (by a script: sooner than its close event, which comes as a
    task of its own): saved first, then opened as ever; that close event, as it comes, changes
    nothing."""
    page.fill("#urls", "\n".join(url for url, _ in LINKS[:2]))
    cells(page, 2)
    page.click('.link-opts[data-line="0"]')
    page.wait_for_selector("#link-sheet[open]")
    page.click('label[for="link-tool-gallerydl"]')
    page.evaluate(
        """() => {
             const box = document.querySelector('#urls'), text = box.children[0].firstChild;
             document.querySelector('#link-sheet').close('save');
             box.focus();
             getSelection().setBaseAndExtent(text, 3, text, 3);
             box.dispatchEvent(new KeyboardEvent('keydown',
               { key: 'Enter', altKey: true, bubbles: true, cancelable: true }));
           }"""
    )
    page.wait_for_selector("#link-sheet[open]")
    assert page.input_value("#link-sheet-tools input:checked") == "gallerydl"  # (saved: its own)
    page.wait_for_timeout(100)  # (its close event in)
    page.click("#link-sheet-defaults")
    assert page.input_value("#link-sheet-tools input:checked") == "ytdlp"
    page.click("#link-sheet-save")
    page.wait_for_selector("#link-sheet", state="hidden")
    cell(page, 0, "ytdlp", own=False)


def test_links_without_their_scheme(page):
    """A host and a path, or a host beginning with www., is a link without its scheme: https:// (but
    http:// for an IP address); a file's name, or a word with dots, isn't."""
    sent = []

    def added(route, request):
        body = json.loads(request.post_data)
        sent.append(body)
        jobs = [{"id": f"x{i}"} for i, _ in enumerate(body["urls"])]
        route.fulfill(status=201, content_type="application/json", body=json.dumps(jobs))

    page.route(
        "**/api/jobs",
        lambda route, request: (
            added(route, request) if request.method == "POST" else route.continue_()
        ),
    )
    page.fill("#urls", "example.com/a.mp4\nfile.txt\nwww.example.org\n192.168.1.5:8080/files/")
    assert [c["line"] for c in cells(page, 3)] == [0, 2, 3]  # (none for file.txt)
    page.focus("#urls")
    page.keyboard.press("Control+End")
    page.keyboard.press("Enter")
    paste(page, "see youtu.be/abc and t.co/xyz!")
    assert lines(page)[-2:] == ["youtu.be/abc", "t.co/xyz"]  # (a row each, as typed)
    page.click("#queue-btn")
    for _ in range(50):
        if sent:
            break
        page.wait_for_timeout(50)
    assert sent[0]["urls"] == [
        "https://example.com/a.mp4",
        "https://www.example.org",
        "http://192.168.1.5:8080/files/",
        "https://youtu.be/abc",
        "https://t.co/xyz",
    ]
    until(page, f"() => ({TEXT})() === 'file.txt'")  # (no link: it stays)


def test_queue_sends_each_links_own(page):
    """Queue: Auto for the links, each one's own tool and options with it; the box emptied, the
    links' own gone with them."""
    sent = []

    def add(route, request):
        body = json.loads(request.post_data)
        sent.append(body)
        jobs = [{"id": f"x{i}"} for i, _ in enumerate(body["urls"])]
        route.fulfill(status=201, content_type="application/json", body=json.dumps(jobs))

    page.route(
        "**/api/jobs",
        lambda route, request: (
            add(route, request) if request.method == "POST" else route.continue_()
        ),
    )
    page.fill("#urls", "\n".join(url for url, _ in LINKS[:2]))
    cells(page, 2)
    page.click('.link-opts[data-line="1"]')
    page.wait_for_selector("#link-sheet[open]")
    page.fill('#link-sheet-options [data-key="password"]', "x")
    page.click("#link-sheet-save")
    page.wait_for_selector("#link-sheet", state="hidden")
    page.click("#queue-btn")
    for _ in range(50):
        if sent:
            break
        page.wait_for_timeout(50)
    body = sent[0]
    assert "tool" not in body and body["urls"] == [url for url, _ in LINKS[:2]]
    assert body["own"] == {LINKS[1][0]: {"options": {"gallerydl": {"password": "x"}}}}
    until(page, f"() => ({TEXT})() === '' && !document.querySelector('.link-opts')")
    page.fill("#urls", LINKS[1][0])
    assert not cells(page, 1)[0]["own"]  # (queued: none of its own now)


def test_the_box_is_kept_for_the_next_visit(page):
    """The links box as it's left comes back as the page is loaded again on this device: its
    lines, and its links' own tools and options, but their secrets (a folder's password, never
    kept); its links queued, they're gone; signed out, all of it."""
    page.route(
        "**/api/jobs",
        lambda route, request: (
            route.fulfill(status=201, content_type="application/json", body='[{"id": "x0"}]')
            if request.method == "POST"
            else route.continue_()
        ),
    )

    def own(line: int, set_it: Any) -> None:
        page.click(f'.link-opts[data-line="{line}"]')
        page.wait_for_selector("#link-sheet[open]")
        set_it()
        page.click("#link-sheet-save")
        page.wait_for_selector("#link-sheet", state="hidden")
        until(page, "() => !history.state?.dialog")  # (its entry gone: a reload isn't cut short)

    page.fill("#urls", f"{LINKS[0][0]}\n{LINKS[1][0]}\nnotes")
    cells(page, 2)
    own(0, lambda: page.click('label[for="link-tool-gallerydl"]'))
    own(1, lambda: page.fill('#link-sheet-options [data-key="password"]', "x"))
    page.focus("#urls")
    caret(page, 2, 5)
    page.keyboard.type(" too")
    page.reload()  # (at once: kept as the page went)
    page.wait_for_selector("#conn.ok")
    assert lines(page) == [LINKS[0][0], LINKS[1][0], "notes too"]
    first, second = cells(page, 2)
    assert (first["tool"], first["own"], second["own"]) == ("gallerydl", True, False)
    kept = json.loads(page.evaluate("() => localStorage.getItem('dlui.links.v1')"))
    assert kept["own"] == {LINKS[0][0]: {"tool": "gallerydl", "options": None}}  # (no password)
    page.click("#queue-btn")
    until(page, "() => document.querySelector('#urls').textContent === 'notes too'")
    page.reload()
    page.wait_for_selector("#conn.ok")
    assert lines(page) == ["notes too"]  # (the line without a link, left in the box)
    page.evaluate("() => document.dispatchEvent(new CustomEvent('dlui:logout'))")
    page.wait_for_selector("#login-view:not(.d-none)")
    assert page.evaluate("() => localStorage.getItem('dlui.links.v1')") is None
    assert page.evaluate(TEXT) == ""


def test_the_box_grows_then_scrolls(page):
    """As tall as its rows, 12 at most; then it scrolls, the cells with their rows."""
    page.fill("#urls", "\n".join(f"https://example.com/files/{i:02d}.bin" for i in range(20)))
    cells(page, 20)
    g = geometry(page)
    row = g["rows"][1]["bottom"] - g["rows"][1]["top"] + 1
    assert abs(g["height"] - 2 - (12 * row - 1)) < 2 and g["scrollHeight"] > g["clientHeight"]
    page.evaluate("() => { document.querySelector('#urls').scrollTop = 100; }")
    for _ in range(100):
        if fits(geometry(page)):
            break
        page.wait_for_timeout(50)
    assert fits(geometry(page))


def test_a_cell_tapped_on_a_phone_leaves_the_keyboard_down(phone):
    """Tapped on a phone, a cell opens its sheet without the box focused (its keyboard stays
    down)."""
    phone.fill("#urls", "\n".join(url for url, _ in LINKS[:2]))
    cells(phone, 2)
    phone.evaluate("() => document.activeElement.blur()")
    phone.tap('.link-opts[data-line="1"]')
    phone.wait_for_selector("#link-sheet[open]")
    assert phone.evaluate("() => document.activeElement?.id") != "urls"
