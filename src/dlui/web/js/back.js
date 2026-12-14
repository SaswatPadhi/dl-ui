// The back button (Android's, or its gesture; a browser's) closes an open dialog, as its ✕ does,
// rather than leave dl-ui: an open dialog has a history entry of its own, which back takes away,
// and which closing it otherwise (✕, Save, Esc) takes away too. A window opened in another's
// place (Settings' server log and running tasks) has one more, so that back closes one at a time:
// the window, then the other, as it comes back. Entries are made only as a dialog is tapped open:
// should dl-ui make one after a back, with no tap since (as Settings comes back, say), Chrome's
// back button would skip past dl-ui, and leave it. A <dialog> of the page's own (a question, ask.js;
// the player, viewer.js) has one too when it's tapped open: back closes it (a question's answer: no),
// and nothing else.

import { $ } from "./util.js";

const dialogs = new Map(); // those open (true) or opening (false)
const over = new Set(); // windows open in another's place
const own = new Set(); // <dialog>s of the page's own open (questions, the player)
let unwinding = false; // a step back of dl-ui's own, after a dialog closed otherwise
const depth = () => history.state?.dialog || 0; // dl-ui's entries, up to this one
const needed = () => (dialogs.size ? 1 : 0) + (over.size ? 1 : 0) + (own.size ? 1 : 0); // for those open

/** Back to the entries the dialogs open need (one step of dl-ui's own at a time). */
function unwind() {
  if (unwinding || depth() <= needed()) return;
  unwinding = true;
  history.go(needed() - depth());
}

if (depth()) history.replaceState(null, ""); // reloaded with one open
document.addEventListener("show.bs.modal", (ev) => {
  if (ev.defaultPrevented) return;
  dialogs.set(ev.target, false);
  if (!depth()) history.pushState({ dialog: 1 }, "");
});
document.addEventListener("shown.bs.modal", (ev) => dialogs.set(ev.target, true));
document.addEventListener("hidden.bs.modal", (ev) => {
  dialogs.delete(ev.target);
  unwind();
});
// A dialog that stays open when asked to close (it asks first: unsaved choices, say), as back
// took its entry away: the entry again, for back to close it later.
document.addEventListener("hide.bs.modal", (ev) => {
  if (ev.defaultPrevented && dialogs.get(ev.target) && depth() < needed()) history.pushState({ dialog: depth() + 1 }, "");
});
window.addEventListener("popstate", () => {
  if (unwinding) {
    unwinding = false;
    if (dialogs.size && !depth()) history.pushState({ dialog: 1 }, ""); // one opened meanwhile
    return unwind(); // (one closed meanwhile)
  }
  if (own.size) { // a question (back answers it, no), or the player
    for (const el of own) el.close();
    own.clear();
    if (depth() < needed()) history.pushState({ dialog: depth() + 1 }, ""); // (it had none: the dialog under it keeps its own)
    return;
  }
  for (const [el, open] of dialogs) {
    const hide = () => bootstrap.Modal.getInstance(el)?.hide();
    if (open) hide();
    else el.addEventListener("shown.bs.modal", hide, { once: true }); // once it's open
  }
});

/** A <dialog> of the page's own opens (a question, the player): an entry of its own if it was tapped
 * open (else back would leave dl-ui); as it's closed otherwise, the entry goes. */
export function opened(el) {
  own.add(el);
  if (depth() < needed() && navigator.userActivation?.isActive) history.pushState({ dialog: depth() + 1 }, "");
  el.addEventListener("close", () => {
    own.delete(el);
    unwind();
  }, { once: true });
}

/** Open a window in the place of the dialog ``under``: ``open()`` shows it, and returns its
 * element. Its entry is made now, as it's tapped open; as it closes, by back too, ``under`` comes
 * back. */
export function openOver(under, open) {
  if (!dialogs.get(under) || !under.classList.contains("show")) return; // on its way in or out
  const at = depth() + 1;
  history.pushState({ dialog: at }, "");
  const instance = bootstrap.Modal.getOrCreateInstance(under);
  under.addEventListener("hidden.bs.modal", () => {
    if (depth() < at) return; // back already: neither comes back
    const el = open();
    over.add(el);
    el.addEventListener("hidden.bs.modal", () => {
      over.delete(el);
      if ($("#app-view").classList.contains("d-none")) return; // (signed out meanwhile)
      under.dataset.back = "1"; // (coming back, not opened anew)
      instance.show();
    }, { once: true });
  }, { once: true });
  instance.hide();
}
