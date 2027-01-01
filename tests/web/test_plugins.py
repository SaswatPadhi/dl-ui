"""Plugins in Settings' Config Editor: creating and saving one, one it rejects with its line marked,
the save prompt on close, delete and Undo, line numbers and linked ticket lines, line wrapping,
unloaded plugins grayed out with the reason shown, syntax highlighting, read-only files, and file
names that need URL encoding."""

from __future__ import annotations

from tests.web.conftest import until

MODULE = '"""attic.example\'s albums."""\n\nVALUE = 1\n'
ISSUE = "https://codeberg.org/attic/attic/issues/12"
SAID = """() => { const said = document.querySelector('#plugins-said');
  return said.hidden ? '' : said.textContent; }"""
OPEN = "() => document.querySelector('#plugins-sheet').open"
TYPED = "() => document.querySelector('#plugins-text').value"
SAVED = "() => document.querySelector('#plugins-save:disabled:not(:has(.spinner-border))')"
# Numbers of the lines marked as kind
MARKED = """(kind) => [...document.querySelectorAll('.code-line')]
  .flatMap((line, i) => (line.classList.contains(kind) ? [i + 1] : []))"""


def folder(site, tool: str = "gallery-dl"):
    made = site.downloads.parent / "config" / tool / "plugins"
    made.mkdir(parents=True, exist_ok=True)
    return made


def loaded(tool: str = "gallerydl") -> str:
    """JS expression for the text where Settings lists the plugins that ``tool`` loads."""
    return (
        f"document.querySelector('[data-config={tool}]').closest('.tool-row')"
        ".querySelector('.tool-about').textContent"
    )


def plugins_of(page, path: str | None = None) -> None:
    """The editor, opened for gallery-dl; with a plugin in it, if one's named."""
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    page.click("#tool-list [data-config=gallerydl]")
    until(page, OPEN)
    if path:
        page.click(f"#plugins-list [data-path='{path}']")


def test_a_new_plugin_is_written_and_saved(page, site):
    """A new plugin is created by name, edited (Tab inserts two spaces) and saved as typed;
    Settings then lists it as loaded."""
    plugins = folder(site)
    plugins_of(page)
    page.click("#plugins-list [data-new]")
    page.fill(".plugins-name", "attic")
    page.press(".plugins-name", "Enter")
    until(page, "() => document.querySelector('#plugins-list [data-path=\"attic.py\"]')")
    page.click("#plugins-text")
    page.keyboard.type("def f():\n")
    page.keyboard.press("Tab")
    page.keyboard.type("return 1\n")
    page.click("#plugins-save")
    until(page, SAVED)
    assert (plugins / "attic.py").read_text() == "def f():\n  return 1\n"
    until(page, f"() => {loaded()}.includes('attic')")


def test_one_that_doesnt_compile_isnt_saved(page, site):
    """Saving Python that doesn't compile fails: the error is shown, the line it names is marked
    until the text changes, and the file is unchanged."""
    plugins = folder(site)
    (plugins / "attic.py").write_text(MODULE)
    plugins_of(page, "attic.py")
    until(page, f'() => ({TYPED})().startsWith(\'"""attic\')')
    page.click("#plugins-text")
    page.keyboard.press("Control+End")
    page.keyboard.type("def broken(:\n")
    page.click("#plugins-save")
    until(page, f"() => ({SAID})() !== '' && ({MARKED})('wrong').join() === '4'")
    assert (plugins / "attic.py").read_text() == MODULE
    assert not page.is_disabled("#plugins-save")
    page.click("#plugins-text")
    page.keyboard.press("Control+End")
    page.keyboard.type("x")
    until(page, f"() => ({MARKED})('wrong').length === 0")
    until(page, f"() => ({SAID})() !== '' && ({MARKED})('wrong').join() === '4'")
    page.fill("#plugins-text", MODULE)
    until(page, f"() => ({SAID})() === '' && ({MARKED})('wrong').length === 0")


def test_closing_with_changes_asks_to_save_them(page, site):
    """Closing with unsaved changes (Esc or ✕) asks whether to save them: Cancel keeps the editor
    open as it was, Don't save closes it without saving, and Save saves and closes."""
    plugins = folder(site)
    (plugins / "attic.py").write_text(MODULE)
    plugins_of(page, "attic.py")
    until(page, f'() => ({TYPED})().startsWith(\'"""attic\')')
    page.click("#plugins-text")
    page.keyboard.press("Control+End")
    page.keyboard.type("MORE = 2\n")
    for close, answer in (("Escape", "Cancel"), ("✕", "Don't save")):
        if close == "✕":
            page.click("#plugins-sheet .btn-close")
        else:
            page.keyboard.press("Escape")
        page.click(f'dialog.ask[open] button:text-is("{answer}")')
        page.wait_for_timeout(100)  # Time for the sheet to close, if it's going to
        assert page.evaluate(OPEN) is (answer == "Cancel"), answer
    assert (plugins / "attic.py").read_text() == MODULE
    page.click("#tool-list [data-config=gallerydl]")
    page.click("#plugins-list [data-path='attic.py']")
    until(page, f'() => ({TYPED})().startsWith(\'"""attic\')')
    page.click("#plugins-text")
    page.keyboard.press("Control+End")
    page.keyboard.type("MORE = 3\n")
    page.click("#plugins-sheet .btn-close")
    page.click('dialog.ask[open] button:text-is("Save")')
    until(page, f"() => !({OPEN})()")
    assert (plugins / "attic.py").read_text() == f"{MODULE}MORE = 3\n"


def test_one_thats_slow_to_load_isnt_taken_for_another(page, site):
    """The file that's open stays, read-only, until its text is there. Another picked meanwhile is
    shown, its own text under its name, and nothing is asked: neither has changes."""
    plugins = folder(site)
    (plugins / "attic.py").write_text(MODULE)
    (plugins / "crate.py").write_text("VALUE = 2\n")
    plugins_of(page, "crate.py")
    until(page, f"() => ({TYPED})() === 'VALUE = 2\\n'")
    held = []
    page.route("**/plugins/attic.py", held.append)
    page.click("#plugins-list [data-path='attic.py']")
    until(page, "() => document.querySelector('#plugins-text').readOnly")
    assert page.evaluate(TYPED) == "VALUE = 2\n"
    page.click("#plugins-list [data-path='config ']")
    until(
        page,
        f"() => ({TYPED})().includes('dl-ui') && !document.querySelector('#plugins-text').readOnly",
    )
    with page.expect_response("**/plugins/attic.py"):
        held[0].continue_()
    page.wait_for_timeout(100)  # Time for its text to be shown, if it's going to be
    assert "dl-ui" in page.evaluate(TYPED)
    page.click("#plugins-sheet .btn-close")
    until(page, f"() => !({OPEN})()")
    assert (plugins / "attic.py").read_text() == MODULE


def test_one_deleted_comes_back_with_undo(page, site):
    """Deleting a plugin removes its file and opens the next one; Undo restores the file."""
    plugins = folder(site)
    (plugins / "attic.py").write_text(MODULE)
    (plugins / "crate.py").write_text("VALUE = 2\n")
    plugins_of(page, "attic.py")
    until(page, f'() => ({TYPED})().startsWith(\'"""attic\')')
    page.click("#plugins-delete")
    until(page, f"() => ({TYPED})() === 'VALUE = 2\\n'")
    assert not (plugins / "attic.py").exists()
    page.click(".toast .toast-undo")
    until(page, "() => document.querySelector('#plugins-list [data-path=\"attic.py\"]')")
    assert (plugins / "attic.py").read_text() == MODULE


def test_lines_numbered_and_a_tickets_issue_linked(page, site):
    """Every line is numbered. A "# dl-ui: until <issue>" line is marked, and its issue is a link
    that opens in a new tab; a similar line without a GitHub or Codeberg issue isn't. A wheel over
    the link scrolls the text like a wheel anywhere else, and the marks and link stay aligned with
    the text."""
    lines = ['"""attic.example."""', "", f"# dl-ui: until {ISSUE}"]
    lines += ["# dl-ui: until https://attic.example/attic/attic/issues/12"]  # Not a forge's issue
    lines += [f"VALUE_{i} = {i}" for i in range(60)]
    (folder(site) / "attic.py").write_text("\n".join(lines) + "\n")
    page.context.route(ISSUE, lambda route: route.fulfill(content_type="text/plain", body="#12"))
    plugins_of(page, "attic.py")
    until(page, "() => document.querySelector('.code-shown a')")
    numbered = "() => document.querySelectorAll('.code-shown .code-line').length"
    assert page.evaluate(numbered) == len(lines) + 1  # Plus the empty line after the last newline
    assert page.evaluate(MARKED, "ticket") == [3]
    links = "[...document.querySelectorAll('.code-shown a')].map((a) => a.href)"
    assert page.evaluate(f"() => {links}") == [ISSUE]
    with page.context.expect_page() as opened:
        page.click(".code-shown a")
    opened.value.wait_for_load_state()
    assert opened.value.url == ISSUE
    opened.value.close()
    settled = """async () => {
      const typed = document.querySelector('#plugins-text');
      const frame = () => new Promise(requestAnimationFrame);
      let at;
      do {
        at = typed.scrollTop;
        await frame();
        await frame();
      } while (typed.scrollTop !== at);
      return at;
    }"""  # The scroll position once scrolling has stopped and been painted
    page.hover(".code-shown a")
    page.mouse.wheel(0, 120)
    until(page, "() => document.querySelector('#plugins-text').scrollTop > 0")
    over = page.evaluate(settled)
    box = page.locator("#plugins-text").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, 120)
    until(page, f"() => document.querySelector('#plugins-text').scrollTop > {over}")
    assert page.evaluate(settled) == 2 * over  # As far as a wheel elsewhere scrolls
    in_line = page.evaluate(
        """() => {
          const typed = document.querySelector('#plugins-text');
          const style = getComputedStyle(typed);
          const height = parseFloat(style.lineHeight);
          const top = typed.getBoundingClientRect().top + parseFloat(style.paddingTop) + 2 * height
            - typed.scrollTop;  // Top of the third line
          const mark = document.querySelector('.code-line.ticket').getBoundingClientRect();
          const link = document.querySelector('.code-shown a').getBoundingClientRect();
          const [above, below] = [link.top - (top - 1), top + height + 1 - link.bottom];
          return [Math.abs(mark.top - top) < 1, above > 0 && below > 0];
        }"""
    )
    assert in_line == [True, True]


def test_those_not_loaded_are_grayed_out(page, site):
    """A plugin that doesn't compile (written outside the editor) is missing from Settings' list of
    loaded plugins, grayed out in the editor's list, and, when opened, shows why with its line
    marked. Syntax is highlighted, including a multi-line string."""
    plugins = folder(site)
    (plugins / "attic.py").write_text(MODULE)
    (plugins / "draft.py").write_text("VALUE = 1\ndef broken(:\n")
    (plugins / "notes.py").write_text('"""attic.example:\nits albums.\n"""\n')
    page.click('[data-bs-target="#settings-modal"]')
    page.click("#tab-btn-tools")
    until(page, f"() => {loaded()}.includes('attic')")
    assert "draft" not in page.evaluate(f"() => {loaded()}")
    page.click("#tool-list [data-config=gallerydl]")
    page.click("#plugins-list [data-path='attic.py']")
    unloaded = "'#plugins-list .plugin:not(.config).unloaded'"
    grayed = f"[...document.querySelectorAll({unloaded})].map((b) => b.dataset.path)"
    until(page, f"() => {grayed}.length")
    assert page.evaluate(f"() => {grayed}") == ["draft.py"]
    until(page, "() => document.querySelector('.code-shown .token.string')")
    assert page.evaluate(SAID) == ""
    page.click("#plugins-list [data-path='draft.py']")
    until(page, f"() => ({SAID})() !== '' && ({MARKED})('wrong').join() === '2'")
    until(page, "() => document.querySelector('.code-shown .token.keyword')?.textContent === 'def'")
    page.click("#plugins-list [data-path='notes.py']")  # A multi-line string: colored on each line
    second = "document.querySelectorAll('.code-line')[1]"
    until(page, f"() => {second}?.textContent === 'its albums.'")
    colored = f"{second}.querySelector('.token').matches('.string, .triple-quoted-string')"
    assert page.evaluate(f"() => {colored}")


def test_one_it_cant_edit_opens_read_only_saying_why(page, site):
    """A file that isn't UTF-8, or that fails to load when opened (deleted in the meantime), opens
    read-only with the reason shown; Save and Delete are disabled, and the file is unchanged."""
    plugins = folder(site)
    (plugins / "attic.py").write_text(MODULE)
    (plugins / "latin.py").write_bytes(b"# coding: latin-1\nNAME = '\xe9'\n")
    page.route(
        "**/api/tools/gallerydl/plugins/attic.py",
        lambda route: route.fulfill(
            status=404, content_type="application/json", body='{"detail": "Plugin not found"}'
        ),
    )
    plugins_of(page)
    for name in ("attic.py", "latin.py"):
        page.click(f"#plugins-list [data-path='{name}']")
        until(
            page,
            f"""() => document.querySelector('#plugins-list [aria-current=true]')
              ?.dataset.path === '{name}' && ({SAID})() !== ''""",
        )
        assert page.evaluate("() => document.querySelector('#plugins-text').readOnly"), name
        assert page.is_disabled("#plugins-save") and page.is_disabled("#plugins-delete"), name
    assert (plugins / "attic.py").read_text() == MODULE


def test_long_lines_wrap_as_whats_typed_does(page, site):
    """There's no horizontal scrolling: a long line wraps the same way in the textarea and in the
    highlighted copy, so both are equally tall, and no text is under the scrollbar."""
    long = "VALUE = '" + "word " * 80 + "'"
    lines = [long] * 3 + [f"V{i} = {i}" for i in range(80)]
    (folder(site) / "attic.py").write_text("\n".join(lines) + "\n")
    plugins_of(page, "attic.py")
    until(page, "() => document.querySelectorAll('.code-line').length > 80")
    got = """() => {
      const typed = document.querySelector('#plugins-text');
      const shown = document.querySelector('.code-shown');
      const edge = typed.getBoundingClientRect().left + typed.clientWidth;  // Scrollbar's left
      const row = parseFloat(getComputedStyle(typed).lineHeight);
      return [typed.scrollWidth > typed.clientWidth,
        document.querySelector('.code-line').offsetHeight > 2 * row,
        Math.abs(shown.offsetHeight - typed.scrollHeight) < 1,
        shown.getBoundingClientRect().right < edge + 0.5]; }"""
    until(page, f"() => JSON.stringify(({got})()) === '[false,true,true,true]'")


def test_one_named_oddly_opens_and_saves(page, site):
    """A plugin whose name has a hyphen, a space or a # (the tool loads it all the same) opens and
    saves like any other."""
    plugins = folder(site)
    (plugins / "attic-example.py").write_text(MODULE)
    (plugins / "crate #2.py").write_text("VALUE = 2\n")
    plugins_of(page)
    page.click("#plugins-list [data-path='crate #2.py']")
    until(page, f"() => ({TYPED})() === 'VALUE = 2\\n'")
    page.click("#plugins-text")
    page.keyboard.press("Control+End")
    page.keyboard.type("MORE = 3\n")
    page.click("#plugins-save")
    until(page, SAVED)
    assert (plugins / "crate #2.py").read_text() == "VALUE = 2\nMORE = 3\n"
