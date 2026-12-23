"""The download folder's window, in a browser: what an empty folder shows."""

from __future__ import annotations

from tests.web.conftest import until

COUNT = "() => document.querySelector('#files-count').textContent"
NONE = """() => { const none = document.querySelector('#files-none');
  return none.classList.contains('d-none') ? null : none.textContent; }"""


def test_an_empty_folder_counts_0_items(page, site):
    """An empty folder of the download folder's: its count says 0 items, with nothing under "..";
    the download folder itself, empty, says so (there's no ".." there), as the trash does."""
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    until(page, f"() => ({COUNT})() === '0 items'")
    assert page.evaluate(NONE) == "This folder is empty."
    (site.downloads / "nothing").mkdir()
    until(page, f"() => ({COUNT})() === '1 item'")  # (listed again every second)
    assert page.evaluate(NONE) is None
    page.click("#files-list [data-open]")
    page.wait_for_selector("#files-list [data-up]")
    until(page, f"() => ({COUNT})() === '0 items'")
    assert page.evaluate(NONE) is None  # (the count says it: ".." alone)
    page.click("#files-trash")
    until(page, f"() => ({NONE})() === 'The trash is empty.'")
    assert page.evaluate(COUNT) == ""
