// What sheets (<dialog class="sheet">) have in common: a download's own options (jobsheet.js) and a link's
// own, as it's added (linksheet.js).

/** ✕ and Cancel (``data-close``) close ``sheet``, nothing saved; so does a tap beside it (one that began
 * on it doesn't: a selection, say). Save is its form's one submit button: Enter in a field is Save. */
export function closes(sheet) {
  for (const btn of sheet.querySelectorAll("[data-close]")) btn.addEventListener("click", () => sheet.close(""));
  let downBeside = false;
  sheet.addEventListener("pointerdown", (ev) => { downBeside = ev.target === sheet; });
  sheet.addEventListener("click", (ev) => {
    if (ev.target === sheet && downBeside) sheet.close();
    downBeside = false;
  });
}

// Esc on a menu's button, its menu closed, closes the window, as anywhere in it: Bootstrap's menus, which take keys
// as they come through the document (captured), would keep it
addEventListener("keydown", (ev) => {
  const button = ev.key === "Escape" && ev.target.closest?.("dialog [data-bs-toggle=dropdown]");
  if (button && !button.nextElementSibling.classList.contains("show")) ev.stopPropagation();
}, true);

/** Controls drawn again in ``el`` (which of them show may change with them), the focus where it was if
 * it was in there (a field's caret too). */
export function redraw(el, html) {
  const at = el.contains(document.activeElement) ? document.activeElement : null;
  const caret = at?.type === "text" ? [at.selectionStart, at.selectionEnd] : null;
  el.innerHTML = html;
  const again = at?.id && el.querySelector(`#${CSS.escape(at.id)}`);
  if (again) {
    again.focus({ preventScroll: true });
    if (caret) again.setSelectionRange(...caret);
  }
}
