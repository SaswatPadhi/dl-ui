// Questions in a dialog of the page's own, rather than the browser's confirm(), which looks out of
// place on a phone and names the site. It's a <dialog> opened modally: over everything, other
// dialogs too, with the page under it out of reach. Esc, Cancel, a tap beside it or back answer no.

import { opened } from "./back.js";
import { esc } from "./util.js";

let asked = 0; // (ids for the questions' text, which names their dialogs)

/** Ask ``question``: true once ``ok`` is chosen. ``danger``: the answer can't be undone (its button
 * is red, and Cancel has the focus). */
export function ask(question, { ok = "OK", cancel = "Cancel", danger = false } = {}) {
  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    const id = `ask-${++asked}`;
    dialog.className = "ask";
    dialog.setAttribute("aria-labelledby", id);
    dialog.innerHTML = `<form method="dialog">
        <p id="${id}">${esc(question)}</p>
        <div class="buttons">
          <button type="submit" value="" class="btn btn-outline-secondary">${esc(cancel)}</button>
          <button type="submit" value="ok" class="btn ${danger ? "btn-danger" : "btn-primary"}">${esc(ok)}</button>
        </div>
      </form>`;
    let downOnBackdrop = false;
    dialog.addEventListener("pointerdown", (ev) => { downOnBackdrop = ev.target === dialog; });
    dialog.addEventListener("click", (ev) => {
      if (ev.target === dialog && downOnBackdrop) dialog.close();
      downOnBackdrop = false;
    }); // beside it
    dialog.addEventListener("keydown", (ev) => ev.stopPropagation()); // (its keys: not a dialog's under it)
    dialog.addEventListener("close", () => {
      dialog.remove();
      resolve(dialog.returnValue === "ok");
    }, { once: true });
    document.body.append(dialog);
    // Shown once the event that asked has ended: Esc, which closes a dialog asking first, would
    // close this one too as it ends.
    setTimeout(() => {
      if (!dialog.isConnected) return; // (answered already: dismissAll)
      dialog.showModal();
      dialog.querySelector(`[value="${danger ? "" : "ok"}"]`).focus();
      opened(dialog);
    });
  });
}

/** Questions open now are answered no (signed out, say). */
export function dismissAll() {
  for (const dialog of document.querySelectorAll("dialog.ask")) {
    if (dialog.open) dialog.close();
    else dialog.dispatchEvent(new Event("close")); // (asked, not shown yet)
  }
}
