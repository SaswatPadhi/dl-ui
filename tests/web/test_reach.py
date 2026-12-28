"""dl-ui's server out of reach, in a browser: a banner says so, over everything, and nothing else
does; what's shown goes on from where it was once it's back."""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import Any

import pytest
from PIL import Image

from tests.web.conftest import Site, serve, settled, until
from tests.web.test_cards import RECT

AWAY = "() => !document.querySelector('#offline-banner').classList.contains('d-none')"
# What's said anywhere else of its being out of reach: in a window, a dialog or a toast
SAID = """() => [...document.querySelectorAll('.modal.show, dialog[open], .toast')]
  .map((el) => el.innerText).filter((text) => /reach|answering/i.test(text))"""
# Whether the Tasks window has slid down to its place
IN_PLACE = """() => getComputedStyle(document.querySelector('#tasks-modal .modal-dialog'))
  .transform === 'none'"""


@pytest.fixture
def site() -> Iterator[Site]:
    """(Here, with a finished download, and a file in the download folder.)"""
    with serve(finished=1, files=["a.txt"]) as served:
        yield served


def starts(page: Any, sel: str, at: float) -> None:
    """It's there, or comes to be: a frame after what's over it came or went."""
    until(page, f"([sel, at]) => Math.abs(({RECT})(sel).top - at) < 1", [sel, at])


def passes(page: Any, script: str) -> None:
    """The page's time goes on, a second at once, till ``script`` is true (what it asks for
    meanwhile has a moment to come, or not to)."""
    for _ in range(60):
        if page.evaluate(script):
            return
        page.clock.run_for(1000)
        page.wait_for_timeout(50)
    raise AssertionError(f"never: {script}")


@pytest.mark.parametrize("device", ["page", "phone"])
def test_a_banner_says_so_over_everything(device, request):
    """The server out of reach: a banner at the top of the screen, over a window that's open and a
    dialog that's opened meanwhile, each starting under it (as the navbar does), its way out in
    reach. No window says so too, nor a toast, whatever's tapped. Back, it's gone, and each is where
    it was, a folder listed that couldn't be."""
    page = request.getfixturevalue(device)
    page.clock.install()
    window = "#tasks-modal .modal-content"
    page.click('.navbar [data-bs-target="#tasks-modal"]')
    page.wait_for_selector("#tasks-modal.show")
    page.clock.run_for(1000)  # (it has faded in, and slid down to its place:)
    until(page, IN_PLACE)
    top = settled(page, RECT, window)["top"]
    page.context.set_offline(True)
    passes(page, AWAY)
    banner = settled(page, RECT, "#offline-banner")
    width = page.evaluate("() => innerWidth")
    assert (banner["left"], banner["right"], banner["top"]) == (0, width, 0)
    assert 20 < banner["bottom"] < 40  # (a line, on a phone too)
    assert page.evaluate(
        "() => !!document.elementFromPoint(innerWidth / 2, 5).closest('#offline-banner')"
    )
    starts(page, window, top + banner["bottom"])
    starts(page, "#app-view > nav", banner["bottom"])
    assert page.evaluate(SAID) == []
    page.click("#tasks-modal .btn-close")
    page.clock.run_for(1000)
    page.wait_for_selector("#tasks-modal", state="hidden")

    def color() -> tuple[int, ...]:
        clip = {"x": 4, "y": 4, "width": 1, "height": 1}
        shot = Image.open(io.BytesIO(page.screenshot(clip=clip)))
        return shot.convert("RGB").getpixel((0, 0))

    with page.expect_event("requestfailed", lambda request: request.method == "PATCH"):
        page.click(".job[data-id=done00] [data-action=hide]")
    page.wait_for_timeout(100)
    assert page.evaluate(SAID) == []

    plain = color()
    page.click(".job[data-id=done00] .job-tool")
    page.wait_for_selector("#job-sheet[open]")
    assert color() == plain  # (over what dims the page, too)
    assert page.evaluate(RECT, "#job-sheet")["top"] >= banner["bottom"]
    page.keyboard.press("Escape")
    page.wait_for_selector("#job-sheet", state="hidden")

    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    page.clock.run_for(3000)
    page.wait_for_timeout(100)
    assert page.is_visible("#files-none .spinner-border")
    assert page.evaluate(SAID) == []
    page.context.set_offline(False)
    passes(page, f"() => !({AWAY})()")
    passes(page, "() => !!document.querySelector('#files-list [title=\"a.txt\"]')")
    starts(page, "#app-view > nav", 0)
    starts(page, "#files-modal .modal-content", top)
