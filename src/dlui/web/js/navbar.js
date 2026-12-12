// The navbar's controls: the speed limit of each download, as a slider from 100 KB/s to no
// limit, and how many downloads run at once. On a touch screen the slider moves only as it's
// slid: a tap (a stray one, reaching for a button) leaves it, and so does scrolling the page
// over it. Keys moving it are saved once they stop, so that running downloads start over once.

import { atOnce, on, state } from "./state.js";
import { $, api, speed, toast } from "./util.js";

// Where the slider stops (bytes/s); one more step is no limit.
const STOPS = [100, 200, 300, 500, 1024, 2048, 3072, 5120, 10240, 20480, 30720, 51200, 102400]
  .map((k) => k * 1024);
const range = $("#speed-range");
const label = $("#speed-value");
let held = false; // while the slider is held, or a change waits to be saved, the server's updates wait
let count = null; // downloads at once, as shown
let press = null; // a pointer on the slider: where it came down, and the slider's place then
let lastUp = 0; // when a pointer last let go of it (its change comes just before or after)
let pending = null; // a change, saved in a moment
range.max = STOPS.length;

/** The stop nearest to a limit, on a log scale. */
const stop = (rate) => (!rate ? STOPS.length : STOPS.reduce((best, at, i) =>
  (Math.abs(Math.log(at / rate)) < Math.abs(Math.log(STOPS[best] / rate)) ? i : best), 0));

/** Show a limit; `moved`: the slider is where it should be already. */
function show(rate, moved = false) {
  if (!moved) range.value = stop(rate);
  label.textContent = rate ? speed(rate) : "No limit";
  range.setAttribute("aria-valuetext", label.textContent);
}

async function save(body) {
  try {
    return await api("/settings", { method: "PUT", body });
  } catch (e) {
    toast(e.message);
    return null;
  }
}

/** Save the slider's limit, unless it's the one there is already. */
async function commit() {
  pending = null;
  const rate = STOPS[range.value] ?? null;
  if (rate === (state.queue.speed_limit ?? null)) {
    held = Boolean(press);
    return;
  }
  held = true; // until saved
  const saved = await save({ speed_limit: rate });
  show(saved ? saved.speed_limit : state.queue.speed_limit);
  held = Boolean(press || pending);
  const n = saved?.restarting;
  if (n) toast(`${n === 1 ? "A running download starts" : `${n} running downloads start`} over at the new limit, where ${n === 1 ? "it" : "they"} stopped`, "secondary");
}

/** Back to where the slider was as the pointer came down: nothing to save. */
function undo() {
  clearTimeout(pending);
  pending = null;
  range.value = press.from;
  show(STOPS[range.value], true);
}

range.addEventListener("pointerdown", (ev) => {
  held = true;
  press = { x: ev.clientX, from: range.value, touch: ev.pointerType !== "mouse", moved: false };
});
range.addEventListener("pointermove", (ev) => {
  if (press && Math.abs(ev.clientX - press.x) > 8) press.moved = true;
});
range.addEventListener("pointerup", () => {
  lastUp = performance.now();
  if (press?.touch && !press.moved) undo(); // a tap, not a slide
  press = null;
  held = Boolean(pending);
});
range.addEventListener("pointercancel", () => { // the page scrolled instead
  if (press) undo();
  press = null;
  held = false;
});
range.addEventListener("input", () => show(STOPS[range.value], true));
range.addEventListener("change", () => {
  held = true;
  clearTimeout(pending);
  const pointer = press || performance.now() - lastUp < 100;
  pending = setTimeout(commit, pointer ? 60 : 700); // keys: once they've stopped
});

$("#at-once").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-count]");
  if (choice) save({ max_active: Number(choice.dataset.count) });
});

on("queue", () => {
  if (!held) show(state.queue.speed_limit);
  if (count !== state.queue.max_active) { // redrawn only when it changes, so an open menu stays open
    count = state.queue.max_active;
    $("#at-once").innerHTML = atOnce(count, "Downloads at once");
  }
});
