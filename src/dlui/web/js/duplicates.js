// Settings' duplicates, under Downloads: how many files are fingerprinted and checksummed at once,
// and when files are copies. Each change is saved at once (PUT /settings {duplicates}), and what the
// server has comes with the queue's state (another page's change too). A slider is saved as it's
// let go, as the speed limit's is (limits.js): on a touch screen it moves only as it's slid (a tap,
// or scrolling over it, leaves it), and keys moving it are saved once they stop.

import { pick } from "./prefetch.js";
import { on, state } from "./state.js";
import { $, api, toast } from "./util.js";

const AT_ONCE = [1, 2, 3, 4, 6, 8]; // fingerprints, of each kind
const CHECKSUMS = [1, 2, 3, 4];
const PICTURE_APART = [0, 2, 4, 6, 8, 10]; // bits
const FRAME_APART = [0, 1, 2, 3, 4, 6];
const DROPDOWNS = { "dd-fingerprints": "fingerprints", "dd-checksums": "checksums",
  "dd-picture-apart": "picture_apart", "dd-frame-apart": "frame_apart" };
const percent = (share) => Math.round(share * 100);
const share = (n) => n / 100;
const shown = (n) => `${n}%`;
// Each slider's setting; its place of the setting's, and the setting's of its place; and its place
// as it's shown, and as it's read out. The weighting's place is the names' share.
const SLIDERS = {
  "dd-overall": ["overall", percent, share, shown, shown],
  "dd-weight": ["weight", (w) => 100 - percent(w), (n) => (100 - n) / 100, (n) => `${100 - n} / ${n}`,
    (n) => `Appearance ${100 - n}%, name ${n}%`],
  "dd-named": ["named", percent, share, shown, shown],
  "dd-named-most": ["named_most", Number, Number, String, String],
  "dd-visual": ["visual", percent, share, shown, shown],
  "dd-crop": ["crop", percent, share, shown, shown],
};

const box = $("#duplicates");
let drawn = ""; // the rules as drawn (JSON): drawn again only when they change
let press = null; // a pointer on a slider: which, where it came down, and the slider's place then
let lastUp = 0; // when a pointer last let go of one (its change comes just before or after)
const pending = new Map(); // by slider: a change, saved in a moment

async function save(changes) {
  try {
    const saved = await api("/settings", { method: "PUT", body: { duplicates: changes } });
    state.queue.duplicates = saved.duplicates;
  } catch (e) {
    toast(e.message);
  }
  draw(true);
}

/** Show where a slider is. */
function show(slider) {
  const n = Number(slider.value);
  box.querySelector(`output[for="${slider.id}"]`).textContent = SLIDERS[slider.id][3](n);
  slider.setAttribute("aria-valuetext", SLIDERS[slider.id][4](n));
}

/** Draw what the server has (``force``: also if it's drawn already); a slider held, or whose change
 * waits to be saved, stays where it is. */
function draw(force = false) {
  const now = state.queue.duplicates;
  if (!now) return;
  const json = JSON.stringify(now);
  if (json === drawn && !force) return;
  drawn = json;
  pick($("#dd-fingerprints"), now.fingerprints, AT_ONCE, "At a time", "bi-fingerprint");
  pick($("#dd-checksums"), now.checksums, CHECKSUMS, "At a time", "bi-hash");
  pick($("#dd-picture-apart"), now.picture_apart, PICTURE_APART, "Bits apart, at most", "bi-bullseye");
  pick($("#dd-frame-apart"), now.frame_apart, FRAME_APART, "Bits apart, at most", "bi-film");
  for (const [id, [field, place]] of Object.entries(SLIDERS)) {
    const slider = $(`#${id}`);
    if (slider === press?.slider || pending.has(slider)) continue;
    slider.value = place(now[field]);
    show(slider);
  }
  $("#dd-shapes").checked = now.shapes;
  $("#dd-lengths").checked = now.lengths;
  const adv = $("#dd-adv-summary");
  if (adv) adv.textContent = `· highlight ${percent(now.visual)}%, crop ${percent(now.crop)}%, ${now.picture_apart}/${now.frame_apart} bits`;
}

/** Save a slider's place, unless it's the one there is already. */
function commit(slider) {
  pending.delete(slider);
  const [field, place, setting] = SLIDERS[slider.id];
  const now = state.queue.duplicates;
  if (!now || Number(slider.value) === place(now[field])) draw(true);
  else save({ [field]: setting(Number(slider.value)) });
}

/** Back to where the slider was as the pointer came down: nothing to save. */
function undo() {
  clearTimeout(pending.get(press.slider));
  pending.delete(press.slider);
  press.slider.value = press.from;
  show(press.slider);
}

box.addEventListener("pointerdown", (ev) => {
  if (!SLIDERS[ev.target.id]) return;
  const touch = ev.pointerType !== "mouse";
  press = { slider: ev.target, x: ev.clientX, from: ev.target.value, touch, moved: false };
});
box.addEventListener("pointermove", (ev) => {
  if (press && Math.abs(ev.clientX - press.x) > 8) press.moved = true;
});
box.addEventListener("pointerup", () => {
  if (!press) return;
  lastUp = performance.now();
  if (press.touch && !press.moved) undo(); // a tap, not a slide
  press = null;
});
box.addEventListener("pointercancel", () => { // the page scrolled instead
  if (press) undo();
  press = null;
});
box.addEventListener("input", (ev) => {
  if (SLIDERS[ev.target.id]) show(ev.target);
});
box.addEventListener("change", (ev) => {
  const slider = ev.target;
  if (!SLIDERS[slider.id]) return;
  clearTimeout(pending.get(slider));
  const pointer = press || performance.now() - lastUp < 100;
  pending.set(slider, setTimeout(() => commit(slider), pointer ? 60 : 700)); // keys: once they stop
});
box.addEventListener("click", (ev) => {
  const item = ev.target.closest("[data-value]");
  const field = item && DROPDOWNS[item.closest(".dropdown")?.id];
  if (field) save({ [field]: Number(item.dataset.value) });
});
/** A switch tapped or clicked doesn't stay focused, looking it (the keyboard's stays). */
const toggled = (ev) => ev.target.matches(":focus-visible") || ev.target.blur();
for (const [id, field] of [["dd-shapes", "shapes"], ["dd-lengths", "lengths"]]) {
  $(`#${id}`).addEventListener("change", (ev) => {
    toggled(ev);
    save({ [field]: ev.target.checked });
  });
}
$("#dd-reset").addEventListener("click", () => save({ reset: true }));

on("queue", () => draw());
