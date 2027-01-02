"""A job's files, in a browser: chosen and saved; sent to the trash and back, or downloaded now;
shown as they're found, and as its run goes; many of them; their pictures; a video's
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
    AT,
    DESKTOP,
    FADED_IN,
    MARK,
    NAMES,
    SEARCHED,
    WEBKIT,
    close_files,
    finished_job,
    gallery,
    into,
    open_page,
    scrolled_to,
    serve,
    stays,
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


def test_a_choice_not_saved_is_saved_or_lost_as_the_window_closes(browser):
    """Closed with changes, it asks: Save saves them, and it closes, but stays with them where they
    can't be; Exit loses them. So it does from an archive opened in it."""
    files = [Item("a.jpg", "a.jpg"), Item("b.zip", "b.zip", size=9), Item("c.jpg", "c.jpg")]
    listed = {"path": "", "entries": [], "more": False, "archive": {"name": "b.zip"}}
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.route("**/items/1/inside*", lambda route: route.fulfill(json=listed))
        save, close = "dialog.ask button[value=ok]", "#files-modal .btn-close"
        page.click(CARD)
        page.uncheck(f"{row('a.jpg')} input")
        page.route("**/api/jobs/done00/items", lambda route: route.abort())
        page.click(close)
        page.click(save)
        page.wait_for_selector(".toast")
        says(page, "Save 2 files")
        assert page.is_visible("#files-modal") and page.locator("dialog.ask").count() == 0
        page.unroute("**/api/jobs/done00/items")
        page.click("#files-list [title='b.zip'] .pic, #files-list [title='b.zip']")
        page.wait_for_selector("#files-modal[data-window=inside]")
        page.click(close)
        with page.expect_request("**/api/jobs/done00/items") as saved:
            page.click(save)
        assert saved.value.post_data_json["selected"] == [1, 2]
        page.wait_for_selector("#files-modal", state="hidden")
        page.click(CARD)
        says(page, "Save 2 files")
        page.check(f"{row('a.jpg')} input")
        page.click(close)
        page.click("dialog.ask button[value=also]")  # (Exit)
        page.wait_for_selector("#files-modal", state="hidden")
        page.click(CARD)
        says(page, "Save 2 files")
        page.context.close()
        assert not page.errors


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


ABOUT = """() => document.querySelector('#viewer').open
  ? document.querySelector('#viewer-name').textContent : null"""
FACTS = "() => document.querySelector('#viewer .about-props').textContent"
FOCUSED = """() => document.activeElement.closest('[data-idx]')?.querySelector('[title]')?.title
  ?? null"""


TYPE = """() => [...document.querySelectorAll('#viewer .about-props > div')]
  .find((fact) => fact.querySelector('dt').textContent === 'Details')
  ?.querySelector('dd').textContent.split(' \u00b7 ')[0]"""


def test_a_files_window_says_what_kind_of_file_it_is(browser):
    """By its name's extension, a part of an archive in parts too; else a file. A video listed by
    its title (yt-dlp's): as its download is to save it, once its lookup has found that, else a
    video; with its sound alone saved, audio in the format asked for."""
    video, sound = gallery(1), gallery(2)
    for job, options in (
        (video, {"container": "mkv"}),
        (sound, {"quality": "audio", "audio_format": "mp3"}),
    ):
        job.requested_tool = job.tool = "ytdlp"
        job.options = options
    names = ["clip.webm", "film.7z.001", "film.part2.rar", "film.r00", "notes"]
    items = {
        "done00": [Item(name, name) for name in names],
        "done01": [Item("v1", "Lecture 3.1", ext="mkv"), Item("v2", "Lecture 3.2")],
        "done02": [Item("v3", "Lecture 3.3", ext="webm")],
    }
    with serve(jobs=[gallery(), video, sound], items=items) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")

        def types(job: str, first: str, count: int) -> list[str]:
            """What the windows of a job's files say they are, from ``first`` on."""
            page.click(f".job[data-id={job}]")
            page.click(f"{row(first)} .name-clamp")
            until(page, f"(name) => ({ABOUT})() === name", first)
            said = [page.evaluate(TYPE)]
            for _ in range(count - 1):
                was = page.evaluate(ABOUT)
                page.keyboard.press("ArrowRight")
                until(page, f"(was) => ({ABOUT})() !== was", was)
                said.append(page.evaluate(TYPE))
            page.keyboard.press("Escape")
            close_files(page)
            return said

        assert types("done00", "clip.webm", 5) == [
            "WebM video",
            "Part 1 of a 7-Zip archive",
            "Part 2 of a RAR archive",
            "Part 2 of a RAR archive",
            "File",
        ]
        assert types("done01", "Lecture 3.1", 2) == ["MKV video", "Video"]
        assert types("done02", "Lecture 3.3", 1) == ["MP3 audio"]
        page.context.close()
        assert not page.errors


def test_a_file_tapped_opens_its_window_and_its_box_chooses_it(browser):
    """Any file tapped opens in the unified viewer, chosen no more than it was: what's known of it;
    ←/→ step across all files shown (downloaded and undownloaded alike), its Queue/Unqueue button
    toggles selection, its ⚡ downloads it now, F toggles fullscreen, and Esc exits fullscreen then
    closes it with focus on the last file. Its box, Ctrl+click and Space choose a file, or not;
    Enter opens it."""
    names = ["a.jpg", "b.jpg", "c.mp4", "d/e.txt", "f.pdf"]
    # (as its tool has them)
    files = [Item(name.rsplit(".", 1)[0], name, size=2048) for name in names]
    files[1].done, files[1].size = True, None  # (as its file there is)
    files[2].duration, files[2].selected = 102.0, False
    with serve(jobs=[gallery()], items={"done00": files}, files=["b.jpg"]) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        page.click(CARD)
        says(page, "Save 4 files")
        page.click(f"{row('a.jpg')} .name-clamp")
        until(page, f"() => ({ABOUT})() === 'a.jpg'")
        assert page.evaluate(SAVE) == "Save 4 files"
        assert page.text_content("#viewer-queue").strip() == "Unqueue"
        assert page.get_attribute("#viewer-queue", "aria-pressed") == "true"
        steps = [
            ("ArrowRight", "b.jpg"),
            ("ArrowRight", "c.mp4"),
            ("ArrowRight", "f.pdf"),
            ("ArrowRight", "f.pdf"),
        ]
        for key, name in [*steps, ("ArrowLeft", "c.mp4")]:
            page.keyboard.press(key)
            until(page, f"(name) => ({ABOUT})() === name", name)
            if name == "b.jpg":
                assert page.is_hidden("#viewer-queue")
                assert page.is_visible("#viewer-trash")
        assert "1:42" in page.evaluate(FACTS)
        assert page.text_content("#viewer-queue").strip() == "Queue"
        assert page.get_attribute("#viewer-queue", "aria-pressed") == "false"
        page.click("#viewer-queue")
        says(page, "Save 5 files")
        assert page.text_content("#viewer-queue").strip() == "Unqueue"
        assert page.get_attribute("#viewer-queue", "aria-pressed") == "true"
        assert page.is_checked(f"{row('c.mp4')} input")
        page.route("**/now", lambda route: route.fulfill(json={}))
        with page.expect_request("**/api/jobs/done00/items/2/now"):
            page.click("#viewer-now")
        page.keyboard.press("f")
        until(page, "() => document.querySelector('#viewer').classList.contains('fullscreen')")
        page.keyboard.press("Escape")
        until(page, "() => !document.querySelector('#viewer').classList.contains('fullscreen')")
        assert page.evaluate(ABOUT) == "c.mp4"
        page.keyboard.press("Escape")
        until(page, f"() => ({ABOUT})() === null && ({FOCUSED})() === 'c.mp4'")
        page.click(f"{row('a.jpg')} .name-clamp", modifiers=["Control"])
        says(page, "Save 4 files")
        page.click(f"{row('a.jpg')} input")
        says(page, "Save 5 files")
        assert page.evaluate(ABOUT) is None
        page.focus(row("f.pdf"))
        page.keyboard.press("Space")
        says(page, "Save 4 files")
        page.keyboard.press("Enter")
        until(page, f"() => ({ABOUT})() === 'f.pdf'")
        page.keyboard.press("Escape")
        # (its box can't be ticked: Playwright wouldn't click it)
        page.click(f"{row('b.jpg')} .name-clamp", force=True)
        page.wait_for_selector("#viewer[open]")
        assert page.is_visible("#viewer-trash")
        page.context.close()
        assert not page.errors


def test_one_files_details_or_list_is_waited_for_at_a_time(browser):
    """What a file's window asks for, or an archive's list, may take a while (its link expired:
    its download's files are listed again first): it's let go once another file's is asked for,
    or the window closes. Browsers have six connections to a server, for all a page asks for."""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg", "c.zip", "d.zip")]
    asks = """window.asks.map(([of, { aborted }]) => of + (aborted ? ' left' : '')).join()"""
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("""() => { localStorage.setItem('dlui.files.view', '"list"');
          const { fetch } = window;
          window.asks = [];
          window.fetch = (url, init) => {
            const [of] = /\\d+\\/(about|inside)$/.exec(url) ?? [];
            if (!of) return fetch(url, init);
            window.asks.push([of, init.signal]);
            return new Promise((_, gone) => init.signal.addEventListener('abort',
              () => gone(init.signal.reason)));
          }; }""")
        page.click(CARD)
        page.click(f"{row('a.jpg')} .name-clamp")
        until(page, f"() => {asks} === '0/about'")
        page.keyboard.press("ArrowRight")
        until(page, f"() => {asks} === '0/about left,1/about'")
        page.keyboard.press("Escape")
        until(page, f"() => {asks} === '0/about left,1/about left'")
        page.click(f"{row('c.zip')} .name-clamp")
        page.click(f"{row('d.zip')} .name-clamp")
        until(page, f"() => {asks}.endsWith(',2/inside left,3/inside')")
        page.context.close()
        assert not page.errors


def test_a_pictures_window_shows_what_the_server_knows_of_it(browser):
    """A picture's window asks the server what it knows of it past its listing, once, and shows
    it as it comes: its size, when, with which camera and lens, its exposure, where. A PDF's asks
    nothing, nor a video's that was listed with its size (yt-dlp's): it's shown."""
    said = {
        "width": 4080, "height": 3072, "taken": "2026-07-01T10:29:00", "camera": "Google Pixel 8",
        "lens": "Pixel 8 back camera 6.9mm f/1.68", "aperture": 1.7, "shutter": 1 / 640,
        "iso": 45, "place": [36.62, -121.9],
    }  # fmt: skip
    video = Item("c", "c.mp4", width=1920, height=1080)
    files = [Item("a", "a.jpg"), Item("b", "b.pdf"), video]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        asks = []

        def about(route):
            asks.append(route.request.url)
            route.fulfill(json=said)

        page.route("**/items/*/about", about)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        page.click(CARD)
        page.click(f"{row('a.jpg')} .name-clamp")
        until(page, f"() => ({FACTS})().includes('Pixel 8 back camera 6.9mm f/1.68')")
        facts = page.evaluate(FACTS)
        for shown in (
            "4080",
            "3072",
            "2026",
            "Google Pixel 8",
            "1.7",
            "1/640",
            "45",
            "36.62",
            "121.90",
        ):
            assert shown in facts, facts
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({ABOUT})() === 'b.pdf'")
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({FACTS})().includes('1920 × 1080')")
        page.keyboard.press("ArrowLeft")
        page.keyboard.press("ArrowLeft")
        until(page, f"() => ({FACTS})().includes('Google Pixel 8')")
        assert len(asks) == 1 and "/items/0/about" in asks[0]
        page.context.close()
        assert not page.errors


def listed(path: str, *entries: tuple[str, int | None]) -> dict[str, Any]:
    """An archive's folder, as the server lists it (``entries``: each one's name, and its size;
    None, a folder's of two files)."""
    when = "2026-07-01T09:14:00+00:00"
    said = [
        {"name": name, "folder": True, "files": 2, "size": 8_200, "modified": when, "saved": None}
        if size is None
        else {"name": name, "size": size, "modified": when, "saved": None, "kind": "image"}
        for name, size in entries
    ]
    return {"path": path, "entries": said, "more": False, "archive": {"name": "photos.zip"}}


def test_an_archive_tapped_opens_as_its_list_says(browser):
    """An archive not downloaded, tapped: its icon turns as its list is fetched (and stops, another
    tapped meanwhile), then it opens as a folder of its own, from its job's files: its folders and
    files, nothing to choose; a folder of it opened; a file in it tapped, its window says where it
    is, with nothing to choose, nothing asked of the server; ←/→ go through the others; Backspace,
    up, then the job's files again, as they were."""
    files = [Item("a", "photos.zip", size=3_400_000), Item("b", "b.jpg"), Item("c", "more.7z")]
    top = listed("", ("Day 1", None), ("Cover.jpg", 3_900))
    day = listed("Day 1", ("IMG_0412.jpg", 4_100), ("IMG_0413.jpg", 4_200))
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        held, asked = [], []
        page.on("request", lambda request: asked.append(request.url))
        page.route("**/items/*/inside*", held.append)  # (answered as the test lets them)
        page.click(CARD)
        says(page, "Save 3 files")
        page.click(f"{row('more.7z')} .name-clamp")
        page.wait_for_selector(f"{row('more.7z')} .spinner-border")
        page.click(f"{row('photos.zip')} .name-clamp")
        page.wait_for_selector(f"{row('photos.zip')} .spinner-border")
        assert not page.query_selector(f"{row('more.7z')} .spinner-border")
        until(page, "(n) => n === 2", len(held))
        late = listed("", ("other.txt", 1)) | {"archive": {"name": "more.7z"}}
        held[0].fulfill(json=late)  # (the first's, after another was tapped: nothing comes of it)
        held[1].fulfill(json=top)
        page.wait_for_selector("#files-modal[data-window=inside]")
        until(page, f'() => JSON.stringify(({NAMES})()) === \'["Day 1","Cover.jpg"]\'')
        assert page.text_content("#files-path .here") == "photos.zip"
        assert page.is_hidden(f"{row('Cover.jpg')} input") and page.is_hidden("#files-save")
        page.unroute("**/items/*/inside*")
        page.route(
            "**/items/0/inside*",
            lambda route: route.fulfill(json=day if "Day" in route.request.url else top),
        )
        page.click(f"{row('Day 1')} .name-clamp")
        until(page, f"() => ({NAMES})().includes('IMG_0412.jpg')")
        page.click(f"{row('IMG_0412.jpg')} .name-clamp")
        until(page, f"() => ({ABOUT})() === 'IMG_0412.jpg'")
        facts = page.evaluate(FACTS)
        assert "photos.zip / Day 1" in facts and "JPEG picture" in facts, facts
        assert page.is_hidden("#viewer .about-foot")
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({ABOUT})() === 'IMG_0413.jpg'")
        page.keyboard.press("Escape")
        until(page, f"() => ({ABOUT})() === null && ({FOCUSED})() === 'IMG_0413.jpg'")
        page.keyboard.press("Backspace")
        until(page, f"() => ({NAMES})().includes('Cover.jpg')")
        page.keyboard.press("Backspace")
        page.wait_for_selector("#files-modal[data-window=job]")
        says(page, "Save 3 files")
        assert not any("/about" in url for url in asked)
        page.context.close()
        assert not page.errors


def test_a_jobs_folder_gone_back_to_is_as_it_was_left(browser):
    """In a job's files, and in an archive among them: gone back to, a folder has the one that was
    opened from it where it was in view."""
    files = [Item(str(n), f"{n:02}/a.jpg", size=9) for n in range(60)]
    files.append(Item("z", "z.zip", size=9))
    top = listed("", *((f"{n:02}", None) for n in range(60)))
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        page.route(
            "**/items/60/inside*",
            lambda route: route.fulfill(json=listed("40") if "=40" in route.request.url else top),
        )
        page.click(CARD)
        until(page, FADED_IN)
        for again in (page.go_back, lambda: page.click("#files-list [data-up]")):
            was = into(page, "40")
            again()
            stays(page, AT, was)
        scrolled_to(page, row("z.zip"))
        page.click(f"{row('z.zip')} .name-clamp")
        page.wait_for_selector("#files-modal[data-window=inside]")
        was = into(page, "40")
        page.keyboard.press("Backspace")
        stays(page, AT, was)
        page.context.close()
        assert not page.errors


def test_an_archive_that_cant_be_opened_flashes_red_then_says_why(browser):
    """An archive that can't be opened, tapped: it's red a moment, then its window opens, which
    says why; it can be chosen there, as any file not downloaded."""
    files = [Item("t", "edits.tar", size=1_600_000_000)]
    why = {"detail": "tar archives have no file list"}
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        page.route("**/items/0/inside*", lambda route: route.fulfill(status=422, json=why))
        page.click(CARD)
        page.click(f"{row('edits.tar')} .name-clamp")
        page.wait_for_selector(f"{row('edits.tar')}.cant")
        until(page, f"() => ({ABOUT})() === 'edits.tar'")
        assert not page.query_selector("#files-list .cant")
        said = page.text_content("#viewer .about-stage")
        assert why["detail"] in said
        assert "Tar archive" in page.evaluate(FACTS)
        assert page.is_visible("#viewer-queue")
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
        assert page.is_visible(f"{row('h.jpg')} [data-now] .bi-arrow-counterclockwise")
        page.click("#toasts [aria-label=Undo]")
        says(page, "Save 4 files")
        assert (site.downloads / "h.jpg").exists()
        page.wait_for_selector("#toasts .toast", state="detached")
        page.click(f"{row('h.jpg')} [data-bin]")
        says(page, "Save 3 files")
        page.click(f"{row('h.jpg')} .name-clamp")
        until(page, f"() => ({ABOUT})() === 'h.jpg'")
        assert page.is_visible("#viewer-restore")
        assert page.is_hidden("#viewer-now")
        page.click("#viewer-restore")
        until(page, "() => !document.querySelector('#viewer-trash').hidden")
        assert page.is_hidden("#viewer-restore")
        assert (site.downloads / "h.jpg").exists()
        page.keyboard.press("Escape")
        until(page, f"() => ({ABOUT})() === null")
        page.click(f"{row('g')} [data-bin]")
        says(page, "Save 1 file")  # (h: 3.jpg isn't either)
        assert not (site.downloads / "g").exists()
        page.click("#toasts [aria-label=Undo]")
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


# The files seen as the list is scrolled from its top to its end, half the view at a time: each as
# it's first seen, all of it; and how many were on the page at once, at most
WALK = """async () => {
  const box = document.querySelector('#files-modal .modal-body');
  const seen = new Set();
  let most = 0;
  for (box.scrollTop = 0;; box.scrollTop += box.clientHeight / 2) {
    for (let n = 0; n < 3; n++) await new Promise((done) => requestAnimationFrame(done));
    const view = box.getBoundingClientRect();
    const tiles = [...document.querySelectorAll('#files-list [data-idx]')];
    most = Math.max(most, tiles.length);
    for (const tile of tiles) {
      const { top, bottom } = tile.getBoundingClientRect();
      if (top >= view.top - 1 && bottom <= view.bottom + 1) seen.add(Number(tile.dataset.idx));
    }
    if (box.scrollTop + box.clientHeight >= box.scrollHeight - 1) return [[...seen], most];
  }
}"""


@pytest.mark.parametrize("view", ["list", "grid"])
def test_of_many_files_those_near_whats_in_view_are_on_the_page(browser, view):
    """However many files there are, only those around what's in view are on the page (all of them
    on it took gigabytes, and seconds each time they were drawn again), and each is there as it's
    scrolled to, in its order: as some are hidden, too, by an eye or one alone, and shown again."""
    files = [Item(str(n), f"{n}.jpg", selected=n % 3 == 0) for n in range(200)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("(v) => localStorage.setItem('dlui.files.view', JSON.stringify(v))", view)
        page.reload()
        page.click(CARD)
        until(page, FADED_IN)

        def shows(ones):
            seen, most = page.evaluate(WALK)
            assert seen == ones
            assert most <= 72

        shows(list(range(200)))
        page.click("#files-shown")
        page.click("#files-show-selected")
        rest = [n for n in range(200) if n % 3]
        shows(rest)
        page.keyboard.press("Escape")  # (the eyes' menu)
        page.evaluate("() => { document.querySelector('#files-modal .modal-body').scrollTop = 0; }")
        page.click("#files-list [data-idx='1'] input")  # (chosen: hidden, as those are)
        shows(rest[1:])
        page.click("#files-show-all")
        shows(list(range(200)))
        page.context.close()
        assert not page.errors


def test_whats_in_view_stays_as_the_files_above_it_come(browser):
    """Scrolled up through files not on the page yet, some of whose names take two lines, what's in
    view moves as far as it's scrolled, and no more (Safari's engine leaves that to dl-ui)."""
    names = [f"{n:03d}{' of a long name' * (12 * (n * n % 5 == 1))}.jpg" for n in range(400)]
    with serve(jobs=[gallery()], items={"done00": [Item(name, name) for name in names]}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)
        until(page, FADED_IN)
        listed = """() => { const box = document.querySelector('#files-modal .modal-body');
          return box.scrollHeight > box.clientHeight; }"""
        until(page, listed)  # (its files there: on a busy machine, only after it's faded in)
        highs, steps = page.evaluate("""async () => {
          const box = document.querySelector('#files-modal .modal-body');
          const drawn = async () => {
            for (let n = 0; n < 4; n++) await new Promise((done) => requestAnimationFrame(done)); };
          const tiles = () => [...document.querySelectorAll('#files-list [data-idx]')];
          const at = (el) => el.getBoundingClientRect().top;
          const highs = new Set();
          const steps = [];
          box.scrollTop = box.scrollHeight / 2;
          await drawn();
          for (let n = 0; n < 40; n++) {
            for (const tile of tiles()) highs.add(Math.round(tile.getBoundingClientRect().height));
            const first = tiles().find((tile) => at(tile) >= at(box));
            const [was, from] = [at(first), box.scrollTop];
            box.scrollTop -= 150;
            await drawn();
            const off = +Math.abs(at(first) - was - 150).toFixed(2);
            steps.push([off, from, box.scrollTop, first.dataset.idx]);
          }
          return [highs.size, steps]; }""")
        assert highs > 1  # (else this tells nothing)
        # (3 px, as CI's Chromium was 2.2 off once, Dec 29: the jumps it's for are a line's. Those
        # off, said: how far the first in view is, where it was scrolled from and to, that file)
        assert max(off for off, *_ in steps) <= 3, str([step for step in steps if step[0] > 0.5])
        page.context.close()
        assert not page.errors


def test_keys_go_on_from_file_to_file_in_a_long_list(browser):
    """What has the focus keeps it, wherever the list is scrolled to; and Tab goes from each file to
    the next, those not on the page yet too."""
    if WEBKIT:
        pytest.skip("its Tab passes over boxes, as Safari's does")
    files = [Item(str(n), f"{n}.jpg") for n in range(200)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)
        page.wait_for_selector("#files-list [data-idx='0']")
        until(page, FADED_IN)
        page.focus("#files-list [data-idx='0'] input")
        page.evaluate(
            "() => { document.querySelector('#files-modal .modal-body').scrollTop = 1e6; }"
        )
        page.wait_for_selector("#files-list [data-idx='199']")
        on = "() => document.activeElement.closest('[data-idx]')?.dataset.idx"
        for n in range(1, 60):
            page.keyboard.press("Tab")  # (its ⚡)
            page.keyboard.press("Tab")
            assert page.evaluate(on) == str(n)
        page.context.close()
        assert not page.errors


def test_the_window_is_as_tall_as_its_files_or_as_it_gets(browser):
    """A few files' window is as tall as they are; one whose files don't fit is as tall as the page
    lets it be, and told so (``tall``), for the browser not to lay all of them out, twice, each time
    one changes: so, as they're searched, it's as tall as those found."""
    names = [f"{n:03d}.jpg" for n in range(200)]
    with serve(jobs=[gallery()], items={"done00": [Item(name, name) for name in names]}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)
        page.wait_for_selector("#files-list [data-idx]")
        high = """() => { const el = document.querySelector('#files-modal .modal-content');
          return [document.querySelector('#files-modal').classList.contains('tall'),
            Math.round(el.getBoundingClientRect().height)]; }"""
        most = DESKTOP["height"] - 2 * 28  # (Bootstrap's margin, above it and below)
        until(page, f"(most) => ({high})().join() === `true,${{most}}`", most)
        page.fill("#files-filter", "007")
        until(page, f"() => !({high})()[0] && ({high})()[1] < 400")
        page.fill("#files-filter", "")
        until(page, f"(most) => ({high})().join() === `true,${{most}}`", most)
        page.context.close()
        assert not page.errors


def test_each_jobs_files_have_a_search_of_their_own(browser):
    """What was typed in Search over a job's files last is there as they're opened again, the page
    loaded anew too, whatever folder of them was opened since; not over another job's. None over a
    job's one file, which can't be searched. A removed job's isn't kept."""
    one = finished_job(2)
    one.status, one.finished_at = "paused", None
    one.listing = {"state": "ready", "looked_up": True}
    names = ("a.jpg", "b.jpg", "sea/c.jpg")
    items = {job: [Item(f"{job}/{n}", n) for n in names] for job in ("done00", "done01")}
    items["done02"] = [Item(one.url, "02.bin", url=one.url)]
    with serve(jobs=[gallery(0), gallery(1), one], items=items) as site:
        page = open_page(browser, site.url, DESKTOP)
        kept = "() => JSON.parse(localStorage.getItem('dlui.files.search'))"

        def opens(job: str, text: str, *names: str) -> None:
            page.click(f".job[data-id={job}] .job-open")
            until(page, FADED_IN)
            until(page, SEARCHED, [text, names])

        opens("done00", "", "sea", "a.jpg", "b.jpg")
        page.fill("#files-filter", "SEA")
        page.click(row("sea"))
        until(page, SEARCHED, ["", ["c.jpg"]])  # (another folder has none, as before)
        close_files(page)
        opens("done01", "", "sea", "a.jpg", "b.jpg")
        page.fill("#files-filter", "b")
        close_files(page)  # (at once, however long till it's looked for)
        page.evaluate(
            f"""() => localStorage.setItem('dlui.files.search',
              JSON.stringify({{ ...({kept})(), done02: 'z' }}))"""
        )
        page.reload()
        opens("done00", "SEA", "sea")
        close_files(page)
        opens("done01", "b", "b.jpg")
        close_files(page)
        opens("done02", "", "02.bin")
        close_files(page)
        page.evaluate("() => fetch('api/jobs/done01', { method: 'DELETE' })")
        page.wait_for_selector(".job[data-id=done01]", state="detached")
        opens("done00", "SEA", "sea")
        page.fill("#files-filter", "a.")
        assert page.evaluate(kept) == {"done00": "a.", "done02": "z"}
        page.fill("#files-filter", "")
        assert page.evaluate(kept) == {"done02": "z"}
        close_files(page)
        opens("done00", "", "sea", "a.jpg", "b.jpg")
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
    ten times a second at most, those that came meanwhile at once, till they're all there; those
    further down are fetched meanwhile. (Each time, Firefox draws its whole window again.)"""
    (picture := Image.new("RGB", (64, 48), "teal")).save(buf := io.BytesIO(), "WEBP")
    files = [Item(f"k{n}", f"{n}.jpg", thumb=f"http://127.0.0.1:9/{n}.jpg") for n in range(80)]
    kept = {f"done00/thumbs/{thumb_id(f.thumb)}.webp": buf.getvalue() for f in files}
    with serve(jobs=[gallery()], items={"done00": files}, cached=kept) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"grid\"')")
        page.reload()
        page.wait_for_selector(f"{CARD} .job-open")
        page.evaluate(SHOWN)
        fetched = set()
        page.on("request", lambda req: "/thumb?" in req.url and fetched.add(req.url))
        page.click(CARD)
        until(page, FADED_IN)
        here = page.evaluate("() => document.querySelectorAll('#files-list img').length")
        assert 12 < here < 80
        shown = "(here) => window.shown.reduce((sum, [, n]) => sum + n, 0) === here"
        until(page, shown, here, timeout=20000)
        times = [at for at, _ in page.evaluate("() => window.shown")]
        assert len(times) <= (times[-1] - times[0]) / 100 + 2
        there = """(wide) => [...document.querySelectorAll('#files-list img')]
          .filter((img) => img.naturalWidth === wide && img.checkVisibility()).length"""
        assert page.evaluate(there, picture.width) == here
        for _ in range(100):
            if len(fetched) == 80:
                break
            page.wait_for_timeout(100)
        assert len(fetched) == 80
        page.context.close()
        assert not page.errors


# A half-second VP8 video, which every browser plays
CLIP = Path(__file__).parents[1] / "support" / "clip.webm"


def with_clips(page: Any, count: int, **more: Any) -> None:
    """Show the job's files as videos in the grid, with the first ``count`` clips of each (``CLIP``
    each time), and the fields in ``more`` added to each file (a callable value is called with
    the file)."""
    video = CLIP.read_bytes()

    def told(item: dict) -> dict:  # (callable values are called with the file)
        return {key: value(item) if callable(value) else value for key, value in more.items()}

    def items(route):
        said = route.fetch().json()
        route.fulfill(json=[item | {"preview": "v", "clips": [], **told(item)} for item in said])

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


SHOWING = """() => { const video = document.querySelector('#viewer .about-stage video');
  return video && !video.paused ? `${video.dataset.n}${video.loop ? ' alone' : ''}` : null; }"""


def test_a_videos_window_plays_its_clips_one_after_another(browser):
    """A video's window plays its clips one after another, as its tile does, also as the picker is
    drawn anew under it; one of its strip's tapped, that one alone; closed, none."""
    if WEBKIT:
        pytest.skip("its video player for Linux (not Safari's) at times hangs as a clip is closed")
    files = [Item("0", "0.mp4", duration=60.0), Item("1", "1.mp4", duration=60.0)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        with_clips(page, 2)
        page.click(CARD)
        page.click("#files-list [data-idx='1'] .name")
        until(page, f"() => ({ABOUT})() === '1.mp4' && ({SHOWING})() === '0'")
        page.evaluate("async () => (await import('./js/files.js')).current.render()")
        until(page, f"() => ({SHOWING})() === '1'")  # (the next, by itself)
        page.click("#viewer .clip-dot[data-n='0']")
        until(page, f"() => ({SHOWING})() === '0 alone'")
        page.keyboard.press("Escape")
        until(page, f"() => ({ABOUT})() === null")
        until(page, "() => !document.querySelector('#viewer video, #files-list video')")
        page.context.close()
        assert not page.errors


STREAM = "#viewer .about-stream"
# The stream in the window: its address, whether it has played, and whether it is muted
STREAMED = """() => { const video = document.querySelector('#viewer .about-stream');
  return video ? [video.src.split('/api/')[1], video.played.length > 0 || video.ended, video.muted]
    .filter(Boolean).join(' ') : null; }"""
SPINNING = "() => document.querySelector('#viewer .about-spin') !== null"
CLIPPING = """() => {
  const video = document.querySelector('#viewer .about-stage video:not(.about-stream)');
  return video !== null && !video.paused; }"""
TOASTED = """(said) => [...document.querySelectorAll('#toasts .toast-text')]
  .some((toast) => toast.textContent === said)"""
# As a browser that blocks autoplay with sound: only muted media play. Each element played is kept.
MUTED_ALONE = """() => { const play = HTMLMediaElement.prototype.play;
  window.played = [];
  HTMLMediaElement.prototype.play = function () {
    window.played.push(this);
    const no = new DOMException('aloud', 'NotAllowedError');
    return this.muted ? play.call(this) : Promise.reject(no);
  }; }"""


# No stream plays on out of sight: a removed stream is paused, with no source
STOPPED = """() => window.played.filter((video) => video.classList.contains('about-stream'))
  .every((video) => video.isConnected || (video.paused && !video.getAttribute('src')))"""


def held_one(page: Any, held: list) -> Any:
    """The first request held in ``held``, once it arrives."""
    for _ in range(100):
        if held:
            return held.pop(0)
        page.wait_for_timeout(50)
    raise AssertionError("never asked")


def test_a_videos_window_streams_it_at_once(browser):
    """A video that can be streamed plays in its window at once, in place of its clips, with the
    browser's own controls (muted where the browser blocks autoplay with sound). Its clips that are
    cut play, with a spinner in a corner, while the server finds the stream. ←/→ seek in a focused
    stream; otherwise they go to the next file, which stops the stream. A video that the server
    cannot stream shows the reason, and its clips play. A format that this browser does not play
    (AVI, in Chromium) shows a toast too, without a request to the server when the name has the
    extension (a title is checked once the server finds the extension). Closed, nothing plays."""
    if WEBKIT:
        pytest.skip("its video player for Linux (not Safari's) at times hangs as a clip is closed")
    names = ("0.webm", "1.webm", "2.avi", "A title")
    files = [Item(str(n), name, duration=60.0) for n, name in enumerate(names)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate(MUTED_ALONE)
        with_clips(
            page,
            2,
            stream=True,
            kind=lambda item: "." not in item["name"] and "video",
            clips=lambda item: [0, 1] if item["name"] == "0.webm" else [],
        )
        found, held = [], []

        def stream(route):
            if route.request.method != "POST":
                return route.fulfill(body=CLIP.read_bytes(), content_type="video/webm")
            found.append(route.request.url.split("/items/")[1])
            held.append(route)

        page.route("**/items/*/stream", stream)
        page.click(CARD)
        page.click("#files-list [data-idx='0'] .name")
        asked = held_one(page, held)
        until(page, f"() => ({ABOUT})() === '0.webm' && ({CLIPPING})() && ({SPINNING})()")
        assert page.evaluate(STREAMED) is None
        asked.fulfill(json={"ext": "webm", "type": "video/webm"})
        until(page, f"() => ({STREAMED})() === 'jobs/done00/items/0/stream true true'")
        assert not page.evaluate(SPINNING) and not page.evaluate(CLIPPING)
        assert page.is_hidden("#viewer .clip-dots")
        page.focus(STREAM)
        page.keyboard.press("ArrowRight")  # (seeks)
        page.wait_for_timeout(300)
        assert page.evaluate(ABOUT) == "0.webm"
        page.focus("#viewer .btn-close")
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({ABOUT})() === '1.webm' && ({STREAMED})() === null")
        assert page.evaluate(STOPPED)
        why = "Cannot stream: the site serves this video in segments"
        held_one(page, held).fulfill(status=409, json={"detail": why})
        until(page, TOASTED, why)
        until(page, CLIPPING)
        assert not page.evaluate(SPINNING) and page.evaluate(STREAMED) is None
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({ABOUT})() === '2.avi'")
        until(page, TOASTED, "Cannot stream: this browser does not support AVI video")
        assert found == ["0/stream", "1/stream"]  # (no request for the AVI)
        page.evaluate(
            "() => document.querySelectorAll('#toasts .toast').forEach((t) => t.remove())"
        )
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({ABOUT})() === 'A title'")
        held_one(page, held).fulfill(json={"ext": "avi", "type": "video/x-msvideo"})
        until(page, TOASTED, "Cannot stream: this browser does not support AVI video")
        until(page, CLIPPING)
        assert page.evaluate(STREAMED) is None and found[-1] == "3/stream"
        page.keyboard.press("ArrowLeft")
        page.keyboard.press("ArrowLeft")
        held_one(page, held).fulfill(json={"ext": "webm", "type": "video/webm"})
        until(page, f"() => ({STREAMED})() === 'jobs/done00/items/1/stream true true'")
        page.keyboard.press("Escape")
        until(page, f"() => ({ABOUT})() === null")
        until(page, "() => !document.querySelector('#viewer video, #files-list video')")
        assert page.evaluate(STOPPED)
        page.context.close()
        assert not page.errors


# What the file window has instead of a clip playing: "picture" or its kind's "icon"
INSTEAD = """() => document.querySelector('#viewer .about-stage video:not(.about-stream)') ? 'clip'
  : document.querySelector('#viewer .pic > img') ? 'picture'
  : document.querySelector('#viewer .pic > .bi-film') ? 'icon' : null"""


def test_a_streamed_videos_window_has_no_clip_cut_for_it(browser):
    """While a video is streamed in its window, no clip is asked for that isn't cut (the server
    would cut it from the video, which the stream fetches too): those that are cut play, one that
    can't be had now isn't asked for again, and a segment of another, tapped, plays nothing; with
    none cut, its picture shows, else its kind's icon. Once the server cannot stream it, its clips
    play as any video's do."""
    if WEBKIT:
        pytest.skip("its video player for Linux (not Safari's) at times hangs as a clip is closed")
    files = [Item(str(n), f"{n}.webm", duration=60.0) for n in range(3)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate(MUTED_ALONE)
        cut = {"0.webm": [1, 3]}
        with_clips(
            page,
            5,
            stream=True,
            clips=lambda item: cut.get(item["name"], []),
            thumb=lambda item: "1" if item["name"] == "1.webm" else None,
        )
        asked, held = [], []

        def clip(route):  # (0.webm's 3, cut, can't be had now: as when its site doesn't answer)
            there = route.request.url.split("/items/")[1].split("?")[0] != "0/preview/3"
            route.fulfill(
                body=CLIP.read_bytes(), content_type="video/webm"
            ) if there else route.fulfill(status=503)

        def stream(route):
            if route.request.method != "POST":
                return route.fulfill(body=CLIP.read_bytes(), content_type="video/webm")
            held.append(route)

        page.route("**/preview/*", clip)
        page.route("**/items/*/stream", stream)
        page.click(CARD)
        page.on("request", lambda req: "/preview/" in req.url and asked.append(req.url))
        page.click("#files-list [data-idx='0'] .name")
        lookup = held_one(page, held)
        until(page, f"() => ({CLIPPING})() && ({SPINNING})()")
        page.wait_for_timeout(2500)  # (any video's others would be asked for by now)
        tried = len(asked)
        page.click("#viewer .clip-dot[data-n='0']")  # (not cut)
        page.wait_for_timeout(3500)  # (any video's 3 would be asked for again by now)
        page.click("#viewer .clip-dot[data-n='3']")  # (can't be had now)
        page.wait_for_timeout(500)
        paths = [url.split("/items/")[1].split("?")[0] for url in asked]
        assert sorted(set(paths)) == ["0/preview/1", "0/preview/3"] and len(asked) == tried
        lookup.fulfill(json={"ext": "webm", "type": "video/webm"})
        until(page, f"() => ({STREAMED})() === 'jobs/done00/items/0/stream true true'")
        page.focus("#viewer .btn-close")
        page.keyboard.press("ArrowRight")
        lookup = held_one(page, held)
        until(page, f"() => ({ABOUT})() === '1.webm' && ({INSTEAD})() === 'picture'")
        page.keyboard.press("ArrowRight")
        until(page, f"() => ({ABOUT})() === '2.webm' && ({INSTEAD})() === 'icon'")
        page.click("#viewer .clip-dot[data-n='1']")
        page.wait_for_timeout(500)
        assert not [url for url in asked if "/items/1/" in url or "/items/2/" in url]
        why = "Cannot stream: the site serves this video in segments"
        held_one(page, held).fulfill(status=409, json={"detail": why})
        until(page, f"() => ({INSTEAD})() === 'clip'")
        assert [url for url in asked if "/items/2/preview/0" in url]
        page.context.close()
        assert not page.errors


def test_a_pickers_tool_chip_opens_its_jobs_options(browser):
    """The file picker's tool chip, as its card's, opens the job's options and its log, over the
    picker, which is there as it was once they are closed."""
    with serve(jobs=[gallery()], items={"done00": [Item("0", "0.jpg")]}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.click(CARD)
        until(page, FADED_IN)
        page.click("#files-via .job-tool")
        page.wait_for_selector("#job-sheet[open]")
        assert page.locator("#job-sheet-tool .tool-gallerydl").count() == 1
        page.keyboard.press("Escape")
        until(page, "() => !document.querySelector('#job-sheet').open")
        until(page, FADED_IN)
        assert page.is_visible("#files-list [data-idx='0']")
        page.context.close()
        assert not page.errors


def test_a_stream_of_any_extension_the_browser_may_play_plays(browser):
    """A stream whose extension, as the server finds it, is not one the browser is asked about
    plays, whatever word it is: even the name of what every object has ("constructor")."""
    if WEBKIT:
        pytest.skip("its video player for Linux (not Safari's) at times hangs as a clip is closed")
    files = [Item("0", "A title", duration=60.0)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        page.evaluate(MUTED_ALONE)
        with_clips(page, 2, stream=True, kind="video")

        def stream(route):
            if route.request.method != "POST":
                return route.fulfill(body=CLIP.read_bytes(), content_type="video/webm")
            return route.fulfill(json={"ext": "constructor", "type": "video/webm"})

        page.route("**/items/*/stream", stream)
        page.click(CARD)
        page.click("#files-list [data-idx='0'] .name")
        until(page, f"() => ({STREAMED})() === 'jobs/done00/items/0/stream true true'")
        page.context.close()
        assert not page.errors


def test_a_stream_that_stops_is_found_again_once(browser):
    """When a stream stops playing, the server is asked again: if it can stream the video, it is
    played once more; otherwise the reason is shown, and the clips play again. A video that the
    browser cannot play shows that after it is played again."""
    if WEBKIT:
        pytest.skip("its video player for Linux (not Safari's) at times hangs as a clip is closed")
    files = [Item(str(n), f"{n}.webm", duration=60.0) for n in range(3)]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, DESKTOP)
        with_clips(page, 2, stream=True)
        asked: dict[str, list[str]] = {"0": [], "1": [], "2": []}
        why = "Cannot stream: the video server returned 403 Forbidden"

        def stream(route):
            n = route.request.url.split("/items/")[1].split("/")[0]
            asked[n].append(route.request.method)
            if route.request.method == "POST":  # (the second file: refused when asked again)
                no = n == "1" and asked[n].count("POST") > 1
                return route.fulfill(
                    **(
                        {"status": 409, "json": {"detail": why}}
                        if no
                        else {"json": {"ext": "webm", "type": "video/webm"}}
                    )
                )
            if n == "2":
                return route.fulfill(body=b"not a video" * 100, content_type="video/webm")
            if asked[n].count("GET") == 1:
                return route.abort("failed")
            route.fulfill(body=CLIP.read_bytes(), content_type="video/webm")

        page.route("**/items/*/stream", stream)
        page.click(CARD)
        page.click("#files-list [data-idx='0'] .name")
        until(page, f"() => ({STREAMED})() === 'jobs/done00/items/0/stream true'")
        assert asked["0"] == ["POST", "GET", "POST", "GET"]
        page.keyboard.press("ArrowRight")
        until(page, TOASTED, why)
        until(page, f"() => ({STREAMED})() === null && ({CLIPPING})()")
        assert asked["1"] == ["POST", "GET", "POST"]
        page.keyboard.press("ArrowRight")
        until(page, TOASTED, "Cannot stream: this browser does not support this video")
        until(page, f"() => ({STREAMED})() === null && ({CLIPPING})()")
        assert asked["2"].count("POST") == 3
        page.context.close()
        assert not page.errors
