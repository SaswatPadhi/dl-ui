"""Chips as a screen paints them: what a chip (a badge, or a copies window's pill) holds on its
middle line (its text by its hyphen's middle, a number by a 3's, an icon by its own), a number
beside a chip on the chip's (and a times sign before it), and a chip in a line of text on the
text's (by its hyphen too): each within a screen pixel, the grid's own limit (a box and the text in
it each land on its pixels). Every kind of chip each view shows is found as it is, one added later
too. At 8x, a real scale (Chrome's flag: Playwright's own lays text on whole CSS pixels): Chromium
alone."""

from __future__ import annotations

import io
import math
from typing import Any

import pytest
from PIL import Image, ImageChops

from dlui.downloaders import Item
from dlui.queue.dupes import copies
from tests.web.conftest import DESKTOP, PASSWORD, WEBKIT, gallery, serve, unavailable
from tests.web.test_dupes import CARD, counted, row

S = 8  # device pixels to a CSS pixel
LIMIT = 1.25  # device pixels: one, and a quarter for finding an antialiased edge

# Every kind of chip in ``scope`` that's shown (one of each: its classes, and its row's), of number
# beside one (its line trimmed to its figures, as such numbers are) and of chip in a line of text
# (its row lined up on baselines, or none): each marked (data-chip-i) and described.
COLLECT = """(scope) => {
  const shown = (el) => el.getClientRects().length && el.getBoundingClientRect().width > 1
    && getComputedStyle(el).visibility === 'visible';
  const isChip = (el) => el.matches('.badge, .dupe-pill');
  const own = (n, but) => (n.nodeType === 3 ? n.data : n.matches(but) ? '' : n.textContent);
  const root = document.querySelector(scope), out = [], kinds = new Set();
  const mark = (el) => (el.dataset.chipI ??= String((window.chipN = (window.chipN || 0) + 1)));
  const add = (kind, el, chip, more = {}) => {
    const key = [kind, el.className, chip.parentElement.className, chip.className].join('|');
    if (kinds.has(key)) return;
    kinds.add(key);
    const name = `${el.className} "${el.textContent.trim().slice(0, 16)}"`;
    out.push({ kind, i: mark(el), chip: mark(chip), name, ...more });
  };
  for (const chip of [...root.querySelectorAll('.badge, .dupe-pill')].filter(shown)) {
    const held = [...chip.childNodes].map((n) => own(n, '.bi, button, .visually-hidden'));
    if (!/\\S/.test(held.join('')) && !chip.querySelector('.bi')) continue;
    add('chip', chip, chip, { number: chip.matches('.number') });
    const row = getComputedStyle(chip.parentElement), self = getComputedStyle(chip);
    const align = self.alignSelf === 'auto' ? row.alignItems : self.alignSelf;
    const lined = !/flex|grid/.test(row.display) || align === 'baseline';
    const words = [...chip.parentElement.childNodes].some((n) => n !== chip
      && /[a-z]/i.test(own(n, '.badge, .dupe-pill, .visually-hidden')));
    if (lined && words && !/absolute|fixed/.test(self.position)) add('inline', chip, chip);
  }
  for (const el of root.querySelectorAll('*')) {
    const style = getComputedStyle(el);
    if (!(style.textBoxEdge || '').startsWith('cap') || style.textBoxTrim === 'none') continue;
    if (el.closest('.badge, .dupe-pill') || !shown(el)) continue;
    const chip = [...el.parentElement.children].find((c) => isChip(c) && shown(c));
    if (chip) add('beside', el, chip);
  }
  return out;
}"""

# A target set for its shot (in view, its text a hyphen, a number's a 3; for a chip in a line of
# text, a hyphen in that text, before it), and where that, its chip, its icons and its times signs
# are; then made transparent, chip and all; then as it was, and where it and its chip were then.
PREPARE = """([i, chip, mode]) => {
  const el = document.querySelector(`[data-chip-i="${i}"]`);
  const box = document.querySelector(`[data-chip-i="${chip}"]`);
  el.scrollIntoView({ block: 'center', behavior: 'instant' }); // (not at a scrollbox's edge)
  const texts = [], walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  for (let n; (n = walk.nextNode());) {
    const away = n.parentElement.closest('.bi, button, .visually-hidden');
    if (!(away && away !== el && el.contains(away))) texts.push(n);
  }
  const saved = { el, box, texts: texts.map((n) => [n, n.data]), hyphen: null };
  window.chipSaved = saved;
  if (mode === 'inline') {
    saved.hyphen = el.parentElement.insertBefore(document.createElement('span'), el);
    saved.hyphen.textContent = '-';
  } else if (texts.length) {
    const glyph = mode === 'number' ? '3' : '-';
    texts.forEach((n, k) => { n.data = k ? '' : (/^\\s/.test(n.data) ? ' ' : '') + glyph; });
  } else return null;
  const rect = (e) => {
    const r = e.getBoundingClientRect();
    return [r.left, r.top, r.right, r.bottom];
  };
  const marks = (s) => [...el.querySelectorAll(s)].map(rect);
  return [rect(saved.hyphen || el), rect(box), marks('.bi'), marks('.times')];
}"""
CLEAR = """() => { const { el, box, hyphen } = window.chipSaved;
  // (an icon too: a profile's has a color of its own)
  for (const e of [el, box, hyphen]) for (const held of e ? [e, ...e.querySelectorAll('*')] : [])
    held.style.setProperty('color', 'transparent', 'important'); }"""
RESTORE = """() => {
  const { el, box, texts, hyphen } = window.chipSaved;
  const now = [hyphen || el, box].map((e) => e.getBoundingClientRect()).map((r) => [r.left, r.top]);
  hyphen?.remove();
  texts.forEach(([n, data]) => { n.data = data; });
  for (const e of [el, box]) for (const held of [e, ...e.querySelectorAll('*')])
    held.style.removeProperty('color');
  return [el.isConnected, now];
}"""


def edges(values: list[float], at: float) -> tuple[float, float] | None:
    """The first and last rows a profile (0 to 1, a row each) is over ``at`` in, each counted by
    how much of it is covered (device pixels)."""
    on = [y for y, v in enumerate(values) if v > at]
    if not on:
        return None
    return on[0] + 1 - min(values[on[0]], 1), on[-1] + min(values[on[-1]], 1)


def middle_of_box(bare: Image.Image, box: list[float], clip: dict) -> float:
    """A chip's middle as painted (device px, in the shot): its background's edges, at its middle
    column, from the color around it to its own."""
    px = bare.load()
    x = int(((box[0] + box[2]) / 2 - clip["x"]) * S)
    top, bottom = (int((v - clip["y"]) * S) for v in (box[1], box[3]))
    inside, outside = px[x, (top + bottom) // 2], px[x, max(0, top - S)]
    span = sum(abs(u - v) for u, v in zip(inside, outside, strict=True))
    if span < 30:  # (no edge to see: as laid out)
        return ((box[1] + box[3]) / 2 - clip["y"]) * S
    cover = [
        1 - sum(abs(u - v) for u, v in zip(px[x, y], inside, strict=True)) / span
        for y in range(bare.height)
    ]
    up = down = (top + bottom) // 2  # (its own rows: those on from its middle, as far as they go)
    while up > 0 and cover[up - 1] > 0.5:
        up -= 1
    while down < bare.height - 1 and cover[down + 1] > 0.5:
        down += 1
    return (up + 1 - min(cover[up], 1) + down + min(cover[down], 1)) / 2


def ink(shown: Image.Image, bare: Image.Image) -> tuple[Image.Image, list[tuple[int, int]]]:
    """Where a shot's text and icons are (as they're made transparent), and its runs of columns
    with some, apart from each other (a glyph each, or an icon)."""
    diff = ImageChops.difference(shown, bare).convert("L")
    columns = [diff.crop((x, 0, x + 1, diff.height)).getextrema()[1] for x in range(diff.width)]
    peak = max(columns) or 1
    runs: list[tuple[int, int]] = []
    for x, value in enumerate(columns):
        if value > peak * 0.1:
            if runs and x - runs[-1][1] <= S // 2:
                runs[-1] = (runs[-1][0], x + 1)
            else:
                runs.append((x, x + 1))
    return diff, runs


def middle_of_ink(diff: Image.Image, run: tuple[int, int]) -> float:
    rows = [diff.crop((run[0], y, run[1], y + 1)).getextrema()[1] for y in range(diff.height)]
    peak = max(rows) or 1
    found = edges([v / peak for v in rows], 0.02)
    return (found[0] + found[1]) / 2


def half_painted(diff: Image.Image, box: list[float], clip: dict) -> bool:
    """Whether a chip's top or bottom edge changed from one shot to the other, not its text alone:
    it wasn't all painted in the first (what's just been scrolled to comes a tile at a time)."""
    left, top, right, bottom = ((v - clip[k]) * S for v, k in zip(box, "xyxy", strict=True))
    first, last = int(left + (right - left) / 3), int(right - (right - left) / 3)
    rows = [diff.crop((first, int(y), last, int(y) + S)) for y in (top, bottom - S)]
    return any(row.getextrema()[1] > 8 for row in rows)


def measure(page: Any, target: dict) -> list[tuple[str, float]]:
    """A target's offsets from its chip's middle line (device px, + lower), as the page paints
    them; again if the page drew it anew meanwhile, or hadn't all of it yet."""
    mode = (
        "inline"
        if target["kind"] == "inline"
        else "number"
        if target.get("number", True)
        else "text"
    )
    for _ in range(5):
        boxes = page.evaluate(PREPARE, [target["i"], target["chip"], mode])
        if boxes is None:
            page.evaluate(RESTORE)
            return []
        own, chip, icons, times = boxes
        left, top = (max(math.floor(min(own[k], chip[k])) - 2, 0) for k in (0, 1))
        right, bottom = (math.ceil(max(own[k], chip[k])) + 2 for k in (2, 3))
        clip = {"x": left, "y": top, "width": right - left, "height": bottom - top}
        shown = Image.open(io.BytesIO(page.screenshot(clip=clip))).convert("RGB")
        page.evaluate(CLEAR)
        bare = Image.open(io.BytesIO(page.screenshot(clip=clip))).convert("RGB")
        connected, now = page.evaluate(RESTORE)
        if not connected or now != [own[:2], chip[:2]]:  # (drawn anew, or moved, meanwhile)
            continue
        diff, runs = ink(shown, bare)
        if half_painted(diff, chip, clip):
            continue
        middle = middle_of_box(bare, chip, clip)
        runs = [r for r in runs if r[1] > (own[0] - left) * S and r[0] < (own[2] - left) * S]

        x = [((b[0] - left - 1) * S, (b[2] - left + 1) * S) for b in icons + times]
        marks = [any(lo <= r[0] and r[1] <= hi for lo, hi in x[: len(icons)]) for r in runs]
        signs = [any(lo <= r[0] and r[1] <= hi for lo, hi in x[len(icons) :]) for r in runs]
        out = [
            ("icon", middle_of_ink(diff, r) - middle) for r, m in zip(runs, marks, strict=True) if m
        ]
        out += [
            ("times sign", middle_of_ink(diff, r) - middle)
            for r, t in zip(runs, signs, strict=True)
            if t
        ]
        glyphs = [r for r, m, t in zip(runs, marks, signs, strict=True) if not (m or t)]
        if glyphs:
            what = {"inline": "on the text's hyphen", "number": "3", "text": "hyphen"}[mode]
            out.append((what, middle_of_ink(diff, glyphs[-1]) - middle))
        return out
    pytest.fail(f"{target['name']}: drawn anew each time it was measured")


FILE = {
    "job": "done00",
    "idx": 1,
    "name": "b.jpg",
    "size": 3_000_000,
    "width": 4032,
    "height": 3024,
}
DUPES = {  # (an exact copy, one 78% alike, one still being compared: a pill of each kind)
    "file": {**FILE, "done": True},
    "copies": [
        {
            "job": "done01",
            "idx": 7,
            "name": "dump/b.jpg",
            "size": 3_000_000,
            "done": True,
            "exact": True,
        }
        | {"visual": 1, "named": 1, "overall": 1},
        {"path": "misc/b-full.jpg", "name": "b-full.jpg", "size": 9_000_000, "done": True}
        | {"visual": 0.97, "named": 0.22, "overall": 0.78},
        {"path": "misc/b-new.jpg", "name": "b-new.jpg", "size": 1_000_000, "done": True}
        | {"visual": None, "named": 0.9, "overall": None},
    ],
}


def test_chips_hold_what_they_hold_on_their_middle_line(browser, monkeypatch):
    """Every kind of chip in each view (the queue's cards, the form, the navbar, Settings, the tasks
    window, the proxies' menu, the file picker, the copies window): measured as painted."""
    if WEBKIT:
        pytest.skip(
            "a real device scale is Chrome's flag (WebKit's emulated one isn't checked here)"
        )
    monkeypatch.setattr(copies.Copies, "waiting", lambda self: {(copies.FOLDER, "hashing"): 3})
    files = [Item(name, name) for name in ("a.jpg", "b.jpg")]
    files[1].done = True
    jobs = [gallery(0), gallery(1, status="completed", new=12)]
    found = dict.fromkeys(("hyphen", "3", "icon", "times sign", "on the text's hyphen"), 0)
    off = []
    with serve(jobs=jobs, items={"done00": files}) as site:
        for channel in ("chromium", "chrome"):  # (as conftest's browser: its own, else Chrome)
            try:  # (another of them: that one has no flag)
                scaled = browser.browser_type.launch(
                    channel=channel, args=[f"--force-device-scale-factor={S}"]
                )
                break
            except Exception as exc:
                why = str(exc).splitlines()[0]
        else:
            unavailable(f"no Chromium here: {why}")
        # (reduced motion: no fades, no smooth scrolling)
        context = scaled.new_context(
            viewport=DESKTOP, device_scale_factor=S, reduced_motion="reduce"
        )
        page = context.new_page()
        page.route("**/api/dupes?*", lambda route: route.fulfill(json=DUPES))
        page.route("**/jobs/done00/items*", counted("idx", {1: [3, 3]}))
        page.goto(site.url)
        page.fill("#login-user", "admin")
        page.fill("#login-pass", PASSWORD)
        page.click("#login-btn")
        page.wait_for_selector("#conn.ok")
        page.fill("#urls", "https://www.youtube.com/watch?v=aqz-KE-bpKQ\nhttps://example.com/a.zip")
        page.wait_for_selector("#tool-counts .tool-count")
        page.wait_for_selector(".job-name .badge")
        page.wait_for_function(
            "!document.querySelector('#tasks-count').classList.contains('d-none')"
        )
        page.wait_for_function(  # (the tools' chips are drawn anew as their versions are known)
            "import('./js/state.js').then(({ state }) => state.tools.every((t) => t.checked))"
        )

        def check(scope: str) -> None:
            page.mouse.move(1, 1)
            page.wait_for_timeout(100)
            for target in page.evaluate(COLLECT, scope):
                offsets = measure(page, target)
                if any(abs(offset) > LIMIT for _, offset in offsets):
                    # (once more: what's around it wasn't all painted, maybe, just scrolled to)
                    page.wait_for_timeout(300)
                    offsets = measure(page, target)
                for what, offset in offsets:
                    found[what] += 1
                    if abs(offset) > LIMIT:
                        off.append(f"{scope} {target['name']}: {what} {offset:+.2f} device px")

        check("#app-view")
        page.evaluate("""() => fetch('api/settings', {method: 'PUT',
          headers: {'content-type': 'application/json'},
          body: '{"auto": {"exceptions": {"x.com": "ytdlp", "files.example": "curl"}}}'})""")
        page.click("[data-bs-target='#settings-modal']")
        page.wait_for_selector("#settings-modal.show")
        page.click("#tab-btn-tools")
        page.wait_for_selector("#auto-exceptions .site")
        check("#settings-modal")
        page.click("#tab-btn-proxies")
        check("#settings-modal")
        page.click("#settings-modal .btn-close")
        page.wait_for_selector("#settings-modal", state="hidden")
        page.click("[data-bs-target='#tasks-modal']")
        page.wait_for_selector("#tasks-modal.show")
        check("#tasks-modal")
        page.keyboard.press("Escape")
        page.wait_for_selector("#tasks-modal", state="hidden")
        page.click("#proxy-toggle")
        page.wait_for_selector("#proxy-menu.show")
        check("#proxy-menu")
        page.keyboard.press("Escape")
        page.click(CARD)
        page.wait_for_selector("#files-modal.show")
        check("#files-modal")
        page.click(f"{row('b.jpg')} [data-dupes]")
        page.wait_for_selector("#files-modal .dupe-pill")
        for view in ("list", "grid"):
            page.click(f"#files-modal [data-view='{view}']")
            check("#files-modal")
        scaled.close()  # (before the server stops: else it waits on the page's live updates)
    assert all(found.values()), found  # (each kind of thing found: else it was checked nowhere)
    assert not off, "\n".join(off)
