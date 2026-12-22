// What sheets (<dialog class="sheet">) have in common: a download's own options (jobsheet.js) and a link's
// own, as it's added (linksheet.js).

/** A tap beside ``sheet`` closes it, as Cancel does (one that began on it doesn't: a selection, say). */
export function tapBesideCloses(sheet) {
  let downBeside = false;
  sheet.addEventListener("pointerdown", (ev) => { downBeside = ev.target === sheet; });
  sheet.addEventListener("click", (ev) => {
    if (ev.target === sheet && downBeside) sheet.close();
    downBeside = false;
  });
}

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
