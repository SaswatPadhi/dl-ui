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
    dialog.addEventListener("click", (ev) => ev.target === dialog && dialog.close()); // beside it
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

/** Ask for a short line of text (e.g. a group's name): trimmed string on OK (empty resets), or null
 * on cancel/Esc. */
export function promptText(question, { value = "", placeholder = "", ok = "Save", cancel = "Cancel", maxLength = 120 } = {}) {
  return new Promise((resolve) => {
    const dialog = document.createElement("dialog");
    const id = `ask-${++asked}`;
    dialog.className = "ask";
    dialog.setAttribute("aria-labelledby", id);
    dialog.innerHTML = `<form method="dialog">
        <label id="${id}" for="${id}-in" class="d-block mb-2">${esc(question)}</label>
        <input id="${id}-in" type="text" class="form-control form-control-sm mb-3"
          value="${esc(value)}" placeholder="${esc(placeholder)}" maxlength="${maxLength}">
        <div class="buttons">
          <button type="submit" value="" class="btn btn-outline-secondary">${esc(cancel)}</button>
          <button type="submit" value="ok" class="btn btn-primary">${esc(ok)}</button>
        </div>
      </form>`;
    const input = dialog.querySelector("input");
    dialog.addEventListener("click", (ev) => ev.target === dialog && dialog.close());
    dialog.addEventListener("keydown", (ev) => ev.stopPropagation());
    dialog.addEventListener("close", () => {
      dialog.remove();
      resolve(dialog.returnValue === "ok" ? input.value.trim() : null);
    }, { once: true });
    document.body.append(dialog);
    setTimeout(() => {
      if (!dialog.isConnected) return;
      dialog.showModal();
      input.focus();
      input.select();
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
