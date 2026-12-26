"""A job's files, in a browser: chosen and saved; sent to the trash and back, or downloaded now;
shown as they're found, and as its run goes; thousands of them, in blocks; their pictures; a video's
clips."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from dlui.downloaders import Item
from dlui.media.thumbs import thumb_id
from tests.web.conftest import (
    DESKTOP,
    FADED_IN,
    MARK,
    NAMES,
    WEBKIT,
    gallery,
    open_page,
    serve,
    until,
)

CARD = ".job[data-id=done00]"
SAVE = "() => document.querySelector('#files-save').textContent.split(' \u00b7 ')[0]"


def row(name: str) -> str:
    """A file's row (or tile), or a folder's, by its name."""
    return f"#files-list [data-idx]:has([title='{name}'])"


def says(page: Any, label: str) -> None:
    """Save's button says how many are chosen (then how big they are, where that's known)."""
    until(page, f"(label) => ({SAVE})() === label", label)


def test_what_is_chosen_is_what_is_saved(browser):
    """Files chosen by their boxes, their folder's, a Shift range, or none at once: those are
    saved, and no others (nor one that can't be: gone, or downloaded). Closed with changes, the
    window asks first, and stays if they're to be kept; the browser asks, if dl-ui is left."""
    names = ["a/1.jpg", "a/2.jpg", "a/3.jpg", "b/4.jpg", "c.jpg", "d.jpg", "e.jpg", "f.jpg"]
    files = [Item(name, name) for name in names]
    files[0].done, files[5].gone = True, "404 Not Found"
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)
        says(page, "Save 7 files")  # (all but the one gone)
        page.click("#files-modal [data-select=none]")
        says(page, "Save 1 file")  # (downloaded already)
        page.check(f"{row('a')} input")
        says(page, "Save 3 files")
        page.check(f"{row('c.jpg')} input")
        page.click(row("f.jpg"), modifiers=["Shift"])
        says(page, "Save 6 files")  # (c, e and f: d is gone)
        page.uncheck(f"{row('e.jpg')} input")
        page.click("#files-modal .btn-close")
        page.click("dialog.ask button[value='']")  # (Keep choosing)
        page.wait_for_selector("dialog.ask", state="detached")
        with page.expect_event("dialog") as asked:
            page.evaluate("() => { setTimeout(() => location.reload()); }")
        assert asked.value.type == "beforeunload"
        asked.value.dismiss()
        assert page.is_visible("#files-modal")
        with page.expect_request("**/api/jobs/done00/items") as saved:
            page.click("#files-save")
        body = saved.value.post_data_json
        assert (sorted(body["selected"]), body["seen"]) == ([1, 2, 4, 7], 8)
        page.wait_for_selector("#files-modal", state="hidden")  # (nothing to ask)
        page.click(CARD)
        says(page, "Save 5 files")
        page.context.close()
        assert not page.errors


def test_a_jobs_files_and_folders_go_to_the_trash_and_back(browser):
    """🗑 on a job's downloaded file, and on its folder: to the trash, no longer chosen, those of
    the folder left to download neither; each one's Undo puts it back as it was. ⚡ downloads a
    file now, chosen then; a folder's, those of it that are chosen."""
    names = ["g/1.jpg", "g/2.jpg", "g/3.jpg", "g/4.jpg", "h.jpg", "i.jpg"]
    files = [Item(name.removesuffix(".jpg"), name) for name in names]  # (as its tool has them)
    files[0].done = files[1].done = files[4].done = True
    files[3].selected = files[5].selected = False
    there = [item.name for item in files if item.done]
    with serve(jobs=[gallery()], items={"done00": files}, files=there) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)
        says(page, "Save 4 files")
        page.click(f"{row('h.jpg')} [data-bin]")
        says(page, "Save 3 files")
        assert not (site.downloads / "h.jpg").exists()
        page.click("#toasts .toast-action")
        says(page, "Save 4 files")
        assert (site.downloads / "h.jpg").exists()
        page.wait_for_selector("#toasts .toast", state="detached")
        page.click(f"{row('g')} [data-bin]")
        says(page, "Save 1 file")  # (h: 3.jpg isn't either)
        assert not (site.downloads / "g").exists()
        page.click("#toasts .toast-action")
        says(page, "Save 4 files")
        assert (site.downloads / "g" / "2.jpg").exists()
        page.route("**/now", lambda route: route.fulfill(json={}))
        with page.expect_request("**/api/jobs/done00/now") as asked:
            page.click(f"{row('g')} [data-now]")
        assert asked.value.post_data_json == {"items": [2]}  # (left to download, and chosen)
        with page.expect_request("**/api/jobs/done00/items/5/now"):
            page.click(f"{row('i.jpg')} [data-now]")
        says(page, "Save 5 files")
        page.context.close()
        assert not page.errors


# What the server says of a job, as it comes on the live stream
CHANGE = """async (change) => {
  const { emit, state } = await import('./js/state.js');
  const prev = state.jobs.get('done00');
  const job = { ...prev, ...change };
  state.jobs.set(job.id, job);
  emit('job', { job, prev });
}"""
RING = """(name) => { const row = [...document.querySelectorAll('#files-list .file-row')]
  .find((el) => el.textContent.includes(name));
  return [row.querySelector('.ring')?.title ?? null, !!row.dataset.kept]; }"""


def test_files_come_as_they_are_found_and_go_as_they_are_downloaded(browser):
    """Files found while a job's window is open come at the end, whatever the order chosen (till
    one's pressed), those there not drawn again; as its run goes, the ring of the file it's on
    moves along, in place."""
    files = [Item(f"k{n}", f"{n}.jpg", size=1000 * (4 - n), idx=n) for n in range(4)]
    said = [vars(item) | {"clips": [], "trashed": False} for item in files]
    job = gallery()
    job.listing = None  # (listed as its window opens)
    with serve(jobs=[job]) as site:
        page = open_page(browser, site.url, DESKTOP)
        finding = {"state": "listing", "found": 2}
        page.route("**/jobs/done00/list", lambda route: route.fulfill(json={"listing": finding}))
        page.route("**/jobs/done00/items*", lambda route: route.fulfill(json=found))
        page.evaluate("() => localStorage.setItem('dlui.files.order', '\"size\"')")
        found = said[:2]
        page.click(CARD)
        until(page, f"() => ({NAMES})().join() === '0.jpg,1.jpg'")
        page.evaluate(MARK)
        found = said
        page.evaluate(CHANGE, {"listing": {"state": "ready", "looked_up": True}})
        until(page, f"() => ({NAMES})().join() === '0.jpg,1.jpg,2.jpg,3.jpg'")
        assert [page.evaluate(RING, f"{n}.jpg")[1] for n in range(4)] == [True, True, False, False]
        page.click("#files-sort [data-sort=size]")  # (the largest first)
        page.click("#files-sort [data-sort=size]")
        assert page.evaluate(NAMES) == ["3.jpg", "2.jpg", "1.jpg", "0.jpg"]
        run = {"downloading": ["k1"], "file_bytes": 750, "file_size": 3000}
        page.evaluate(CHANGE, {"status": "running", "stats": run})
        assert page.evaluate(RING, "1.jpg")[0] == "25%"
        page.evaluate(MARK)
        page.evaluate(CHANGE, {"stats": run | {"file_bytes": 1500}})
        assert page.evaluate(RING, "1.jpg") == ["50%", True]
        page.evaluate(CHANGE, {"stats": {"downloading": ["k2"]}})
        assert page.evaluate(RING, "1.jpg") == [None, False]
        page.context.close()
        assert not page.errors


BLOCKS = """() => [...document.querySelectorAll('#files-list .files-block')].map((block) =>
  [...block.children].filter((el) => !el.classList.contains('d-none'))
    .map((el) => Number(el.dataset.idx)))"""


def test_thousands_of_files_stay_in_full_blocks(browser):
    """A thousand files, in blocks of 60 the browser skips while they're out of view: as some are
    hidden, or shown again (by an eye, many at once, or one alone), each block has 60 shown but the
    last, all in their order."""
    files = [Item(str(n), f"{n}.jpg", selected=n % 3 == 0) for n in range(1000)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)

        def shows(ones):
            full = [ones[at : at + 60] for at in range(0, len(ones), 60)]
            until(page, f"(full) => JSON.stringify(({BLOCKS})()) === JSON.stringify(full)", full)

        shows(list(range(1000)))
        page.click("#files-shown")
        page.click("#files-show-selected")
        rest = [n for n in range(1000) if n % 3]
        shows(rest)
        page.keyboard.press("Escape")  # (the eyes' menu)
        page.check("#files-list [data-idx='1'] input")  # (chosen: hidden, as those are)
        shows(rest[1:])
        page.click("#files-show-all")
        shows(list(range(1000)))
        page.context.close()
        assert not page.errors


@pytest.mark.parametrize("view", ["list", "grid"])
def test_a_look_at_every_file_lays_out_each_block_once(browser, view):
    """What looks at everything on the page (a password manager's extension does, each time it
    changes) has the browser lay out each block of files out of view, once: not each of the files
    by itself, which held the page up for seconds with a gallery's hundreds."""
    if WEBKIT:
        pytest.skip("layouts are counted by Chromium")
    files = [Item(str(n), f"{n}.jpg") for n in range(1000)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate(
            "(view) => localStorage.setItem('dlui.files.view', JSON.stringify(view))", view
        )
        page.reload()
        page.click(CARD)
        until(page, f"() => ({BLOCKS})().flat().length === 1000")
        until(page, FADED_IN)
        session = page.context.new_cdp_session(page.page)
        session.send("Performance.enable")

        def layouts() -> int:
            said = session.send("Performance.getMetrics")["metrics"]
            return next(int(one["value"]) for one in said if one["name"] == "LayoutCount")

        before = layouts()
        looked = page.evaluate("""() => [...document.querySelectorAll('#files-list [data-idx], '
          + '#files-list input')].filter((el) => el.getBoundingClientRect().height
            && getComputedStyle(el).visibility === 'visible' && el.checkVisibility()).length""")
        assert looked == 2000
        assert layouts() - before < 100  # (17 blocks, asked three things)
        page.context.close()
        assert not page.errors


# When pictures are shown from now on, as they've come: how many at once, each time
SHOWN = """() => { window.shown = []; new MutationObserver((changes) => {
  const n = changes.filter(({ target, oldValue }) => oldValue?.includes('coming')
    && !target.classList.contains('coming')).length;
  if (n) window.shown.push([performance.now(), n]);
}).observe(document.querySelector('#files-list'),
  { subtree: true, attributeFilter: ['class'], attributeOldValue: true }); }"""


def test_pictures_that_come_together_are_shown_together(browser):
    """A gallery's pictures, once the server has them, come one right after another: they're shown
    ten times a second at most, those that came meanwhile at once, till they're all there. (Each
    time, Firefox draws its whole window again, even for those out of view.)"""
    (picture := Image.new("RGB", (64, 48), "teal")).save(buf := io.BytesIO(), "WEBP")
    files = [Item(f"k{n}", f"{n}.jpg", thumb=f"http://127.0.0.1:9/{n}.jpg") for n in range(80)]
    kept = {f".dl-ui/done00/thumbs/{thumb_id(f.thumb)}.webp": buf.getvalue() for f in files}
    with serve(jobs=[gallery()], items={"done00": files}, kept=kept) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"grid\"')")
        page.reload()
        page.wait_for_selector(f"{CARD} .job-open")
        page.evaluate(SHOWN)
        page.click(CARD)
        until(page, "() => window.shown.reduce((sum, [, n]) => sum + n, 0) === 80", timeout=20000)
        times = [at for at, _ in page.evaluate("() => window.shown")]
        assert len(times) <= (times[-1] - times[0]) / 100 + 2
        there = """(wide) => [...document.querySelectorAll('#files-list img')]
          .filter((img) => img.naturalWidth === wide && img.checkVisibility()).length"""
        assert page.evaluate(there, picture.width) == 80
        page.context.close()
        assert not page.errors


def with_clips(page: Any, count: int) -> None:
    """The job's files as videos in the grid, the first ``count`` of each one's clips there (each
    a half-second one that every browser plays: VP8)."""
    video = (Path(__file__).parents[1] / "support" / "clip.webm").read_bytes()

    def items(route):
        said = route.fetch().json()
        route.fulfill(json=[item | {"preview": "v", "clips": []} for item in said])

    def clip(route):
        n = int(route.request.url.split("/preview/")[1][0])
        there = {"body": video, "content_type": "video/webm"} if n < count else {"status": 404}
        route.fulfill(**there)

    page.route("**/jobs/done00/items*", items)
    page.route("**/preview/*", clip)
    page.evaluate("() => localStorage.setItem('dlui.files.view', '\"grid\"')")


PLAYING = """() => { const video = document.querySelector('#files-list [data-idx="0"] video');
  return video && !video.paused ? `${video.dataset.n}${video.loop ? ' alone' : ''}` : null; }"""
STRIP = """() => [...document.querySelectorAll('#files-list [data-idx="0"] .clip-dot')]
  .map((el) => ['ghost', 'on'].find((is) => el.classList.contains(is)) ?? 'cut').join(' ')"""


def test_a_videos_clips_play_as_the_mouse_rests_on_it(browser):
    """A video's clips play one after another over its picture as the mouse rests on it, its strip
    lit where it is; one of the strip's tapped, that one alone, its file no more chosen than it
    was; fewer than Settings has, once one isn't there (404); none, once the mouse is gone."""
    if WEBKIT:
        pytest.skip("its video player for Linux (not Safari's) at times hangs as a clip is closed")
    files = [Item("0", "0.mp4", duration=60.0), Item("1", "1.mp4", duration=60.0)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        with_clips(page, 3)
        page.click(CARD)
        until(page, f"() => ({STRIP})() === 'ghost ghost ghost ghost ghost'")
        page.hover("#files-list [data-idx='0'] .pic")
        until(page, f"() => ({PLAYING})() === '0'")
        until(page, f"() => ({STRIP})() === 'on cut cut'")
        until(page, f"() => ({PLAYING})() === '1'")  # (the next, by itself)
        page.click("#files-list [data-idx='0'] .clip-dot[data-n='2']")
        until(page, f"() => ({PLAYING})() === '2 alone'")
        assert page.evaluate(STRIP) == "cut cut on"
        assert page.is_checked("#files-list [data-idx='0'] input")  # (as it was)
        page.mouse.move(5, 5)
        until(page, f"() => ({PLAYING})() === null && ({STRIP})() === 'cut cut cut'")
        page.context.close()
        assert not page.errors
