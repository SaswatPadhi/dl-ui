// The back button (Android's, or its gesture; a browser's) closes an open dialog, as its ✕ does,
// rather than leave dl-ui: an open dialog has a history entry of its own, which back takes away,
// and which closing it otherwise (✕, Save, Esc) takes away too. Entries are made only as a dialog
// is tapped open: should dl-ui make one after a back, with no tap since, Chrome's back button would
// skip past dl-ui, and leave it. A <dialog> of the page's own (a question, ask.js;
// the player, viewer.js) has one too when it's tapped open: back closes it (a question's answer: no),
// and nothing else.

import { $ } from "./util.js";

const dialogs = new Map(); // those open (true) or opening (false)
const handlers = new Map(); // modal -> () => boolean (true: handled back without closing)
const trails = new Map(); // modal -> extra history entries pushed for steps inside it
const own = new Set(); // <dialog>s of the page's own open (questions, the player)
let unwinding = false; // a step back of dl-ui's own, after a dialog closed otherwise
const depth = () => history.state?.dialog || 0; // dl-ui's entries, up to this one
const extra = () => [...trails.values()].reduce((sum, n) => sum + n, 0);
const needed = () => (dialogs.size ? 1 + extra() : 0) + (own.size ? 1 : 0); // for those open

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
  trails.delete(ev.target);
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
    const handle = handlers.get(el);
    if (open && handle) {
      const n = trails.get(el) || 0;
      if (n > 1) trails.set(el, n - 1);
      else trails.delete(el);
      if (handle()) {
        if (depth() < needed()) history.pushState({ dialog: depth() + 1 }, "");
        return;
      }
      trails.delete(el);
    }
    const hide = () => bootstrap.Modal.getInstance(el)?.hide();
    if (open) hide();
    else el.addEventListener("shown.bs.modal", hide, { once: true }); // once it's open
  }
});

/** Let an open modal intercept back (e.g. step up a folder); returning false closes it as usual. */
export function onBack(el, fn) {
  handlers.set(el, fn);
}

/** A step deeper inside an open modal (into a folder, or the trash): an entry of its own when tapped. */
export function step(el) {
  if (!dialogs.has(el) || unwinding || !depth() || !navigator.userActivation?.isActive) return;
  trails.set(el, (trails.get(el) || 0) + 1);
  history.pushState({ dialog: depth() + 1 }, "");
}

/** Trim a modal's trail to at most ``max`` steps (after jumping up via breadcrumbs, "..", or keys). */
export function trim(el, max) {
  const n = trails.get(el) || 0;
  if (n <= max) return;
  if (max > 0) trails.set(el, max);
  else trails.delete(el);
  unwind();
}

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
