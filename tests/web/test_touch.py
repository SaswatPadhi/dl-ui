"""The page under a finger, as a browser takes one: a file held, a swipe (across videos, or in the
viewer), a scroll begun on either, and the list sorted anew under it; and the browser's own Back,
with a choice not saved."""

from __future__ import annotations

from dlui.downloaders import Item
from tests.support.servers import picture
from tests.web.conftest import DESKTOP, NAMES, PHONE, Hand, gallery, open_page, serve, until
from tests.web.test_job_files import CARD, CLIP, SAVE, STREAM, STREAMED, row, with_clips

# (no fading in or out: a window that's on its way takes no Back, nor ✕)
TOUCH = {"has_touch": True, "is_mobile": True, "reduced_motion": "reduce"}
CHOSEN = """() => [...document.querySelectorAll('#files-list input:checked')]
  .map((el) => el.closest('[data-idx]').querySelector('.name-clamp').textContent)"""
SCROLLED = "() => document.querySelector('#files-modal .modal-body').scrollTop"
LONG = 600  # ms: longer than a press has to be held


def test_a_file_held_is_chosen(browser):
    """A file held in the download folder's window is chosen, and so is a folder: neither opens.
    A single tap still opens a file in the viewer even while others are chosen; tapping its box
    chooses it. A scroll begun on one chooses nothing, though the finger stays."""
    with serve(files=["a/x.txt", *(f"{i:02d}.txt" for i in range(40))]) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.tap("#open-downloads")
        for name in ("02.txt", "a"):
            hand.down(f"{row(name)} .name-clamp")
            until(page, f"(name) => ({CHOSEN})().includes(name)", name)
            hand.up()
        page.tap(f"{row('04.txt')} .name-clamp")
        until(
            page,
            "() => document.querySelector('#viewer')?.open"
            " && document.querySelector('#viewer-name').textContent === '04.txt'",
        )
        assert page.evaluate(CHOSEN) == ["a", "02.txt"]
        page.tap("#viewer .btn-close")
        until(page, "() => !document.querySelector('#viewer')?.open")
        page.tap(f"{row('04.txt')} input")
        until(page, f"() => ({CHOSEN})().length === 3")
        hand.down(f"{row('05.txt')} .name-clamp")
        hand.move(0, -250)
        page.wait_for_timeout(LONG)
        hand.up()
        assert page.evaluate(SCROLLED) > 100
        assert page.evaluate(CHOSEN) == ["a", "02.txt", "04.txt"]
        assert "a" in page.evaluate(NAMES) and not page.query_selector("dialog[open]")
        page.context.close()
        assert not page.errors


def test_a_list_scrolled_by_a_finger_is_sorted_anew_under_it(browser):
    """A finger that scrolls the list holds none of it where it is (as a finger that taps does,
    till its tap): a file grown past the others meanwhile is sorted first, the finger still down."""
    with serve() as site:
        for n in range(40):
            (site.downloads / f"{n:02d}.txt").write_text("x" * (n + 1))
        page = open_page(browser, site.url, DESKTOP, **TOUCH)
        hand = Hand(page)
        page.tap("#open-downloads")
        page.tap("#files-sort [data-sort=size]")
        until(page, f"() => ({NAMES})()[0] === '39.txt'")  # (the largest first)
        hand.down(f"{row('30.txt')} .name-clamp")
        hand.move(0, -250)
        (site.downloads / "00.txt").write_text("x" * 99)
        until(page, f"() => ({NAMES})()[0] === '00.txt'")
        hand.up()
        page.context.close()
        assert not page.errors


def test_a_file_held_in_a_downloads_files_is_chosen(browser):
    """In a download's files, a file held is chosen, and again not: its window doesn't open. A tap
    opens it, and a swipe sideways there shows the next one; Back closes it alone."""
    about = """() => document.querySelector('#viewer').open
      ? document.querySelector('#viewer-name').textContent : null"""
    files = [Item(name, name) for name in ("a.jpg", "b.jpg", "c.jpg")]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        page.tap(CARD)
        until(page, f"() => ({SAVE})() === 'Save 3 files'")
        for label in ("Save 2 files", "Save 3 files"):
            hand.down(f"{row('b.jpg')} .name-clamp")
            until(page, f"(label) => ({SAVE})() === label", label)
            hand.up()
        page.wait_for_timeout(LONG)
        assert page.evaluate(about) is None
        page.tap(f"{row('a.jpg')} .name-clamp")
        until(page, f"() => ({about})() === 'a.jpg'")
        hand.down("#viewer .about-stage")
        hand.move(-150, 10)
        hand.up()
        until(page, f"() => ({about})() === 'b.jpg'")
        hand.back()
        hand.waits(f"({about})() === null && document.querySelector('#files-modal.show') !== null")
        page.context.close()
        assert not page.errors


def test_a_swipe_across_videos_plays_their_clips(browser):
    """A finger drawn sideways across videos plays the clips of the one it's on, which play on once
    it's lifted, till the next touch; the choice stays as it is. Drawn up, the window scrolls, and
    none plays."""
    files = [Item(str(i), f"{i}.mp4", duration=60.0) for i in range(24)]
    playing = """() => [...document.querySelectorAll('#files-list video')]
      .filter((el) => !el.paused).map((el) => el.closest('[data-idx]').dataset.idx).join()"""
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        with_clips(page, 5)
        page.tap(CARD)
        until(page, f"() => ({SAVE})() === 'Save 24 files'")
        hand.down("#files-list [data-idx='4'] .pic")
        hand.move(5, -300)
        hand.up()
        until(page, f"() => ({SCROLLED})() > 100")
        page.wait_for_timeout(LONG)
        assert not page.query_selector("#files-list video")
        page.evaluate("() => { document.querySelector('#files-modal .modal-body').scrollTop = 0; }")
        hand.down("#files-list [data-idx='0'] .pic")
        hand.move(190, 5)
        until(page, f"() => ({playing})() === '1'")
        hand.up()
        page.wait_for_timeout(LONG)
        assert page.evaluate(playing) == "1"
        assert page.evaluate(SAVE) == "Save 24 files"
        hand.down("#files-list [data-idx='3'] .pic")
        until(page, f"() => ({playing})() === ''")
        hand.up()
        page.context.close()
        assert not page.errors


def test_a_swipe_in_the_viewer_goes_to_the_next(browser):
    """In the viewer, a swipe to the left shows the next file, one to the right the one before; one
    up, neither."""
    with serve() as site:
        site.downloads.mkdir(exist_ok=True)
        for name in "abc":
            (site.downloads / f"{name}.png").write_bytes(picture("red"))
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        page.tap("#open-downloads")
        page.tap(f"{row('b.png')} .name-clamp")
        shown = "() => document.querySelector('#viewer-name').textContent"
        until(page, f"() => ({shown})() === 'b.png' && document.querySelector('#viewer img')")
        for dx, dy, name in ((-150, 10, "c.png"), (150, 10, "b.png"), (10, -200, "b.png")):
            hand.down("#viewer .viewer-stage")
            hand.move(dx, dy)
            hand.up()
            page.wait_for_timeout(100)  # (what an upward one would show: in by then)
            until(page, f"() => ({shown})() === '{name}'")
        # Swiping down hides properties (fullscreen); swiping up restores them
        fs = "() => document.querySelector('#viewer').classList.contains('fullscreen')"
        assert not page.evaluate(fs)
        hand.down("#viewer .viewer-stage")
        hand.move(0, 150)
        hand.up()
        until(page, fs)
        hand.down("#viewer .viewer-stage")
        hand.move(0, -150)
        hand.up()
        until(page, f"() => !({fs})()")
        page.context.close()
        assert not page.errors


def test_back_with_a_choice_not_saved_keeps_the_window(browser):
    """The browser's own Back asks before a job's choice that isn't saved is lost; again, it's no:
    the window stays, dl-ui too (that Back passes over entries made with no tap since the last:
    there can be none). Once more, it would leave dl-ui: the browser asks itself. After a tap, all
    that again; the window closed, its entries are gone."""
    asks = "document.querySelector('dialog.ask[open]') !== null"
    window = "document.querySelector('#files-modal.show') !== null"
    files = [Item("a.jpg", "a.jpg"), Item("b.jpg", "b.jpg")]
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        asked = []  # by the browser
        page.on("dialog", lambda dialog: (asked.append(dialog.type), dialog.dismiss()))
        page.tap(CARD)
        for n in range(2):
            hand.tap(f"{row('b.jpg')} input")
            hand.waits("history.state?.dialog === 2")
            hand.back()
            hand.waits(asks)
            hand.back()
            hand.waits(f"!{asks}")
            assert hand.sees(window) and len(asked) == n
            with page.expect_event("dialog"):
                hand.back()
            assert hand.sees(window) and asked[n] == "beforeunload"
        hand.tap("#files-modal .btn-close")
        hand.waits(asks)
        hand.tap("dialog.ask button[value=also]")  # (Exit)
        hand.waits(f"!{window} && !history.state?.dialog")
        page.context.close()
        assert not page.errors


def test_a_swipe_anywhere_in_a_files_window_but_on_its_stream(browser):
    """A horizontal swipe anywhere in a file's window shows the next file, or the one before: on the
    file's details or the title bar too. Not on a playing stream, whose player handles touches
    (Chromium's player takes them all, so a synthetic swipe stands in for them here)."""
    about = """() => document.querySelector('#viewer').open
      ? document.querySelector('#viewer-name').textContent : null"""
    swiped = """(selector) => { const el = document.querySelector(selector);
      const { x, y, width, height } = el.getBoundingClientRect();
      const at = { pointerType: 'touch', pointerId: 77, bubbles: true, clientY: y + height / 2 };
      el.dispatchEvent(new PointerEvent('pointerdown', { ...at, clientX: x + width * 0.8 }));
      el.dispatchEvent(new PointerEvent('pointerup', { ...at, clientX: x + width * 0.2 })); }"""
    files = [Item(str(n), name, duration=60.0) for n, name in enumerate(("0.webm", "1.webm"))]
    files.append(Item("2", "2.jpg"))
    with serve(jobs=[gallery()], items={"done00": files}) as site:
        page = open_page(browser, site.url, PHONE, **TOUCH)
        hand = Hand(page)
        with_clips(page, 1, stream=lambda item: item["name"].endswith(".webm"))
        page.route(
            "**/items/*/stream",
            lambda route: route.fulfill(
                **(
                    {"json": {"ext": "webm", "type": "video/webm"}}
                    if route.request.method == "POST"
                    else {"body": CLIP.read_bytes(), "content_type": "video/webm"}
                )
            ),
        )
        page.evaluate("() => localStorage.setItem('dlui.files.view', '\"list\"')")
        page.tap(CARD)
        until(page, f"() => ({SAVE})() === 'Save 3 files'")
        page.tap(f"{row('0.webm')} .name-clamp")
        until(page, f"() => ({STREAMED})() !== null && ({about})() === '0.webm'")
        page.evaluate(swiped, STREAM)
        page.wait_for_timeout(300)
        assert page.evaluate(about) == "0.webm"
        for on, then in (("#viewer .about-props", "1.webm"), ("#viewer .sheet-head", "2.jpg")):
            hand.down(on)
            hand.move(-150, 0)
            hand.up()
            until(page, f"(then) => ({about})() === then", then)
        hand.down("#viewer .about-props")
        hand.move(150, 0)
        hand.up()
        until(page, f"() => ({about})() === '1.webm'")
        page.context.close()
        assert not page.errors
