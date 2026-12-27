// At the top of Settings: the speed limit of each download, as a slider from 100 KB/s to no limit
// and as text (any speed: "5M", "500 KB/s"; a number alone is MB/s), how many downloads run at once,
// and how often, and how far apart, one that fails is tried again by itself. On a touch screen the
// slider moves only as it's slid: a tap (a stray one) leaves it, and so does scrolling over it. Keys
// moving it are saved once they stop, so that running downloads start over once; text is saved as
// it's left (Enter, or a tap elsewhere), and Esc puts it back.

import { atOnce, on, state } from "./state.js";
import { $, api, speed, toast } from "./util.js";

// Where the slider stops (bytes/s); one more step is no limit.
const STOPS = [100, 200, 300, 500, 1024, 2048, 3072, 5120, 10240, 20480, 30720, 51200, 102400]
  .map((k) => k * 1024);
const range = $("#speed-range");
const text = $("#speed-text");
let held = false; // while the slider is held, or a change waits to be saved, the server's updates wait
let count = null; // downloads at once, as shown
let retries = ""; // Settings' Retries, as shown: "max every"
let press = null; // a pointer on the slider: where it came down, and the slider's place then
let lastUp = 0; // when a pointer last let go of it (its change comes just before or after)
let pending = null; // a change, saved in a moment
range.max = STOPS.length;
// Retries: 0 to 10 times (or no end), so far apart
const TIMES = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10];
const WAITS = [60, 120, 300, 600, 900, 1800, 3600, 7200, 21600];
/** "5 min", "1 h" */
const wait = (s) => (s < 3600 ? `${s / 60} min` : `${s / 3600} h`);

/** The stop nearest to a limit, on a log scale. */
const stop = (rate) => (!rate ? STOPS.length : STOPS.reduce((best, at, i) =>
  (Math.abs(Math.log(at / rate)) < Math.abs(Math.log(STOPS[best] / rate)) ? i : best), 0));

/** Show a limit; `moved`: the slider is where it should be already. Text being typed stays. */
function show(rate, moved = false) {
  if (!moved) range.value = stop(rate);
  if (document.activeElement !== text) text.value = rate ? speed(rate).replace("\u00a0", " ") : "";
  range.setAttribute("aria-valuetext", rate ? speed(rate) : "No limit");
}

/** Bytes per second from what's typed: "5M", "5 MB/s", "500k", "1.5 G", "300 B/s"; a number alone is
 * MB/s. "", "0" and "none" are no limit (null); anything else isn't a speed (undefined). */
function typed(value) {
  const words = value.trim().toLowerCase().replace(",", ".");
  if (["", "0", "none", "no limit", "unlimited", "off"].includes(words)) return null;
  const match = /^(\d+(?:\.\d+)?)\s*(?:([kmg])i?b?|(b))?\s*(?:\/\s*s(?:ec)?|ps)?$/.exec(words);
  if (!match) return undefined;
  const [, number, unit, inBytes] = match;
  return Math.round(number * (inBytes ? 1 : 1024 ** (1 + "kmg".indexOf(unit || "m")))) || null;
}

async function save(body) {
  try {
    return await api("/settings", { method: "PUT", body });
  } catch (e) {
    toast(e.message);
    return null;
  }
}

/** Save a limit (the slider's, by default), unless it's the one there is already. */
async function commit(rate = STOPS[range.value] ?? null) {
  pending = null;
  if (rate === (state.queue.speed_limit ?? null)) {
    held = Boolean(press);
    show(rate); // (typed as another way of saying it, say)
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

text.addEventListener("change", () => {
  const rate = typed(text.value);
  if (rate === undefined) {
    toast(`Not a speed: “${text.value.trim()}” (e.g. 5M, 500K)`);
    text.blur();
    show(state.queue.speed_limit);
    return;
  }
  text.blur(); // (shown as saved)
  commit(rate);
});
text.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") text.blur(); // (a change: saved)
  if (ev.key !== "Escape" || text.value === text.defaultValue) return;
  ev.stopPropagation(); // (not Settings closing: the text put back)
  text.value = text.defaultValue;
  text.blur();
});
text.addEventListener("focus", () => { text.defaultValue = text.value; });
text.addEventListener("blur", () => { // (left as it was: as it is now, which may have changed meanwhile)
  if (text.value === text.defaultValue) show(state.queue.speed_limit);
});

$("#at-once").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-count]");
  if (choice) save({ max_active: Number(choice.dataset.count) });
});
$("#retry-max").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-count]");
  if (choice) save({ retries: { max: choice.dataset.count === "" ? null : Number(choice.dataset.count) } });
});
$("#retry-every").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-count]");
  if (choice) save({ retries: { every: Number(choice.dataset.count) } });
});

on("queue", () => {
  if (!held) show(state.queue.speed_limit);
  if (count !== state.queue.max_active) { // redrawn only when it changes, so an open menu stays open
    count = state.queue.max_active;
    $("#at-once").innerHTML = atOnce(count, "Downloads at once");
  }
  const { max, every } = state.queue.retries || {};
  if (every && retries !== `${max} ${every}`) { // (as at once: an open menu stays open)
    retries = `${max} ${every}`;
    $("#retry-max").innerHTML = atOnce(max, "Max. retries", "No limit", { icon: "arrow-clockwise", counts: TIMES });
    $("#retry-every").innerHTML = atOnce(every, "Retry interval", false, { icon: "hourglass-split", counts: WAITS, said: wait });
  }
});
