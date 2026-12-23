"""The download folder's window, in a browser: what an empty folder shows, and one on its way; a
folder listed again as it was; the trash's folders."""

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


# Each file's row: whether it was marked (drawn again: not), and what it says of the file
ROWS = """() => Object.fromEntries(
  [...document.querySelectorAll('#files-list .file-row:not(.up-row)')].map((el) => [
    el.querySelector('.name-clamp').textContent,
    [!!el.dataset.kept, el.querySelector('.meta').textContent]]))"""
MARK = """() => document.querySelectorAll('#files-list .file-row')
  .forEach((el) => { el.dataset.kept = 1; })"""


def test_a_folder_listed_again_as_it_was_draws_nothing_anew(page, site):
    """A folder is listed again every second or so, by its tag: as it was, the server says so
    (304), and nothing is drawn again; a file that changed is drawn again, alone."""
    folder = site.downloads / "g"
    folder.mkdir()
    for name in ("a.bin", "b.bin", "c.bin"):
        (folder / name).write_bytes(b"x" * 10)
    asked = []
    page.on("response", lambda r: "/api/files?" in r.url and asked.append(r.status))
    page.evaluate("() => import('./js/files.js').then((m) => m.openDownloads('g'))")
    until(page, f"() => Object.keys(({ROWS})()).length === 3")
    page.evaluate(MARK)
    for _ in range(100):  # (listed again, as it was)
        if 304 in asked:
            break
        page.wait_for_timeout(50)
    assert 304 in asked
    before = page.evaluate(ROWS)
    assert all(kept for kept, _ in before.values())  # (none drawn again)
    (folder / "b.bin").write_bytes(b"x" * 2000)
    rows = until(
        page, f"() => {{ const r = ({ROWS})(); return !r['b.bin'][0] && r; }}", timeout=8000
    )
    assert rows["a.bin"][0] and rows["c.bin"][0] and rows["b.bin"][1] != before["b.bin"][1]


def test_a_folder_on_its_way_says_so(page, site):
    """Until a folder's first listing comes, the window says it's being listed, not empty."""
    (site.downloads / "g").mkdir()
    (site.downloads / "g" / "a.bin").write_bytes(b"x")
    held = []
    page.route("**/api/files?*", lambda route: held.append(route))
    page.evaluate("() => import('./js/files.js').then((m) => m.openDownloads('g'))")
    until(page, "() => document.querySelector('#files-modal.show')")
    page.wait_for_timeout(200)
    assert page.evaluate(
        "() => !!document.querySelector('#files-none:not(.d-none) .spinner-border')"
    )
    assert page.evaluate(NONE) != "This folder is empty."
    for route in held:
        route.continue_()
    page.unroute("**/api/files?*")
    until(page, f"() => Object.keys(({ROWS})()).length === 1")
    assert page.evaluate(NONE) is None
