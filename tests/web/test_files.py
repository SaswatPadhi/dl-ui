"""The download folder's window, in a browser: what an empty folder shows; the trash's folders."""

from __future__ import annotations

from tests.support.servers import picture
from tests.web.conftest import until

COUNT = "() => document.querySelector('#files-count').textContent"
NONE = """() => { const none = document.querySelector('#files-none');
  return none.classList.contains('d-none') ? null : none.textContent; }"""
SORTS = "() => document.querySelector('#files-sort').checkVisibility()"


def test_an_empty_folder_counts_0_items(page, site):
    """An empty folder of the download folder's: its count says 0 items, with nothing under "..";
    the download folder itself, empty, says so (there's no ".." there), as the trash does. None has
    the order's buttons, with nothing to sort; a search that finds nothing keeps them."""
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    until(page, f"() => ({COUNT})() === '0 items'")
    assert page.evaluate(NONE) == "This folder is empty."
    assert not page.evaluate(SORTS)
    (site.downloads / "nothing").mkdir()
    until(page, f"() => ({COUNT})() === '1 item'")  # (listed again every second)
    assert page.evaluate(NONE) is None
    assert page.evaluate(SORTS)
    page.fill("#files-filter", "zzz")
    until(page, f"() => ({NONE})() === 'No names match.'")
    assert page.evaluate(SORTS)
    page.fill("#files-filter", "")
    until(page, f"() => ({NONE})() === null")
    page.click("#files-list [data-open]")
    page.wait_for_selector("#files-list [data-up]")
    until(page, f"() => ({COUNT})() === '0 items'")
    assert page.evaluate(NONE) is None  # (the count says it: ".." alone)
    assert not page.evaluate(SORTS)
    page.click("#files-trash")
    until(page, f"() => ({NONE})() === 'The trash is empty.'")
    assert page.evaluate(COUNT) == ""
    assert not page.evaluate(SORTS)


def test_a_folder_in_the_trash_is_looked_through_and_a_part_put_back(page, site):
    """A folder in the trash opens as the download folder's do: its folders and files, how many
    and how big, a picture's picture; one chosen there and put back is where it was, the folders
    on its way made again, the rest staying in the trash (a folder emptied so, gone: the one
    above it shown)."""
    (site.downloads / "g" / "sub").mkdir(parents=True)
    (site.downloads / "g" / "sub" / "a.png").write_bytes(picture("red"))
    (site.downloads / "g" / "b.txt").write_text("b")
    page.click("#open-downloads")
    page.wait_for_selector("#files-modal.show")
    assert (
        page.evaluate("async () => (await fetch('api/files/g', {method: 'DELETE'})).status") == 200
    )
    page.click("#files-trash")
    page.click("#files-list [data-open]")  # (g)
    until(page, "() => document.querySelector('#files-list [data-up]')")
    until(page, f"() => ({COUNT})().startsWith('2 items · ')")  # (sub, b.txt)
    page.click("#files-list [data-open]")  # (sub)
    until(page, "() => document.querySelector('#files-path').textContent.includes('sub')")
    with page.expect_request(lambda req: "/thumb?path=sub%2Fa.png" in req.url) as asked:
        page.click('#files-modal [data-view="grid"]')  # (its picture: made by the server, as
    assert "/api/trash/" in asked.value.url  # test_trash's test makes one, where it can)
    page.check("#files-list [data-idx]:not([data-up]) input")
    page.click("#files-restore")
    until(page, "() => !document.querySelector('#files-path').textContent.includes('sub')")
    assert (site.downloads / "g" / "sub" / "a.png").is_file()
    until(page, f"() => ({COUNT})().startsWith('1 item · ')")  # (b.txt, still in the trash)
