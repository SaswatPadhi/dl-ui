// Back (a browser's button, a phone's gesture) closes what's open, as its ✕ does, rather than leave
// dl-ui: a window (one over another: the log, over the tasks), or first each step taken in it (into a
// folder); a question, a sheet or the player over it. Each has an entry in the browser's history, which
// back takes away; closed otherwise (✕, Save, Esc), it takes its entry along.
//
// An entry made with no tap since the last step back is worse than none: Chrome's back button then
// passes over all of dl-ui's, and leaves it. So they're made in one place (fit), and only after a tap:
// those missing till then, at the next one. And the question that back itself brings up, closing a
// window with changes not saved, has its entry before that, from the change on.

const windows = new Map(); // Bootstrap's modals, open (true) or opening (false)
const closing = new Set(); // those of them that fade out
const inside = new Map(); // modal -> {steps, back, asks}: what back does in it before it closes (onBack)
const over = new Set(); // <dialog>s of the page's own, open over them
let tapped = false; // a tap (a click, a key) since the last step back
let unwinding = false; // a step back of dl-ui's own, for what closed otherwise
let at = 0; // dl-ui's entries up to the one shown, as of the last step or the last made
let fitting = 0;
const depth = () => history.state?.dialog || 0; // those up to the one shown, now

/** The window on top, if one's open. */
const top = () => [...over].filter((el) => el.open).at(-1) ?? [...windows.keys()].filter((el) => !closing.has(el)).at(-1);

/** For what's asked for now, to be opened once it comes: whether what's on top now (nothing, maybe) still is, by then. */
export function still() {
  const was = top();
  return () => top() === was;
}

/** How many entries what's open needs. */
function needed() {
  let n = windows.size + (over.size ? 1 : 0);
  for (const [el, { steps, asks }] of inside) if (windows.has(el)) n += steps() + (asks() ? 1 : 0);
  return n;
}

/** Make dl-ui's entries fit what's open, once what's under way is done (one thing closing as another
 * opens, say): those too many go, by a step back of its own; those missing are made, if there's been a
 * tap since the last step back. */
export function fit() {
  clearTimeout(fitting);
  fitting = setTimeout(() => {
    if (unwinding) return; // (then)
    const more = needed() - depth();
    if (more < 0) {
      unwinding = true;
      history.go(more);
    } else if (tapped) {
      for (let n = 0; n < more; n++) history.pushState({ dialog: depth() + 1 }, "");
      at = depth();
    }
  });
}

if (depth()) history.replaceState(null, ""); // reloaded with one open
document.addEventListener("show.bs.modal", (ev) => {
  if (ev.defaultPrevented) return;
  windows.set(ev.target, false);
  fit();
});
document.addEventListener("shown.bs.modal", (ev) => windows.set(ev.target, true));
document.addEventListener("hide.bs.modal", (ev) => {
  if (!ev.defaultPrevented) closing.add(ev.target);
});
document.addEventListener("hidden.bs.modal", (ev) => {
  closing.delete(ev.target);
  windows.delete(ev.target);
  fit();
});

// A tap, as browsers count one: a mouse's button down, a finger lifted (not one that scrolled), a key
// (but Esc). What it opened or changed is known once its click is through.
const taps = { mousedown: () => true, pointerup: (ev) => ev.pointerType === "touch", keydown: (ev) => ev.key !== "Escape" };
for (const [type, counts] of Object.entries(taps)) {
  window.addEventListener(type, (ev) => {
    if (!counts(ev)) return;
    tapped = true;
    fit();
  }, true);
}
window.addEventListener("click", fit, true);

window.addEventListener("popstate", () => {
  const back = depth() < at; // (else forward, to what's closed since: fit goes back again)
  at = depth();
  tapped = false;
  if (unwinding) unwinding = false;
  else if (back) close();
  fit();
});

/** What back closes: what's over the windows; else a step in the one on top, or that. */
function close() {
  if (over.size) {
    for (const el of over) el.close();
    over.clear(); // (their entry is gone)
    return;
  }
  if (!windows.size) return;
  const [el, open] = [...windows].at(-1);
  const hide = () => bootstrap.Modal.getInstance(el)?.hide();
  if (!open) el.addEventListener("shown.bs.modal", hide, { once: true }); // once it's open
  else if (inside.get(el)?.steps()) inside.get(el).back();
  else hide();
}

/** What back does in a modal before it closes it: how many ``steps()`` were taken in it, ``back()`` from
 * the last; and whether it ``asks()`` before it closes (it stays open then, if the answer's no). */
export function onBack(el, { steps, back, asks }) {
  inside.set(el, { steps, back, asks });
}

/** A <dialog> of the page's own opens (a question, a sheet, the player): back closes it, and nothing
 * else (a question's answer: no). */
export function opened(el) {
  over.add(el);
  fit();
  el.addEventListener("close", () => {
    over.delete(el);
    fit();
  }, { once: true });
}
