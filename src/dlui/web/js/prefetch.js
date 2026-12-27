// Settings' previews, under Downloads: how the file picker's pictures and clips are fetched, and
// what's prefetched (Prefetch: the first files' previews, and downloading files' ends, of the kinds
// chosen, so that they open as they download). Each change is saved at once (PUT /settings
// {previews}), and what the server has comes with the queue's state (another page's change too). The clips' track is a video, each of its clips where
// it's cut from: dragged by a pointer or a finger (a tap on the track takes the nearest clip
// there), or moved by keys, and saved as it's let go. − takes the clip last moved away (else the
// last one), + adds one in the middle of the widest gap (the others stay where they are); Reset
// spreads them evenly again.

import { on, state } from "./state.js";
import { $, api, esc, toast } from "./util.js";

const PREFETCH = [0, 6, 12, 24, 48, 96]; // files of each sort (0: none)
const PICTURES = [1, 2, 3, 4, 6, 8]; // at once, each download's
const CUTS = [1, 2, 3, 4]; // clips cut at once, each download's
const MOST = 8; // a video's clips, at most (previews.MOST_CLIPS)
const SECONDS = [1, 2, 3, 4, 5]; // each clip's
const SLEEPS = [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1]; // at most, before a request
const ENDS = [1, 2, 5, 10, 20, 50]; // MB of a downloading file's end, at most
const KINDS = { "fe-videos": "ends_videos", "fe-audio": "ends_audio", "fe-archives": "ends_archives" };
const GAP = 0.02; // between two clips' places, at least
const LAST = 0.98; // a clip's place, at most (one at the very end would have nothing to show)
const KEYS = { ArrowLeft: -0.01, ArrowDown: -0.01, ArrowRight: 0.01, ArrowUp: 0.01, PageDown: -0.1, PageUp: 0.1 };

const boxes = [$("#previews"), $("#prefetch")];
const track = $("#pv-track");
let drawn = ""; // the choice as drawn (JSON): drawn again only when it changes
let places = []; // the clips' places, as shown (dragged, but not saved yet)
let dragging = null; // {n, handle}: the clip under a pointer
let keyed = null; // a save after keys moved a clip, once they stop
let touched = null; // the clip last moved (or added): − takes it away

const choice = () => state.queue.previews;
const pct = (at) => `${Math.round(at * 100)}%`;

async function save(changes) {
  try {
    const saved = await api("/settings", { method: "PUT", body: { previews: changes } });
    state.queue.previews = saved.previews;
  } catch (e) {
    toast(e);
  }
  draw(true);
}

/** A dropdown of ``choices`` with ``value`` chosen, its button showing ``icon`` and the value as
 * ``text`` writes it (Duplicates' too: duplicates.js). */
export function pick(el, value, choices, header, icon, text = String) {
  const all = [...new Set([...choices, value])].sort((a, b) => a - b);
  const item = (n) => `<li><button type="button" class="dropdown-item${n === value ? " active" : ""}"
    data-value="${n}">${esc(text(n))}</button></li>`;
  el.innerHTML = `<button type="button" class="btn btn-sm btn-outline-secondary dropdown-toggle"
      data-bs-toggle="dropdown" aria-expanded="false" title="${esc(header)}"><i class="bi ${icon}"
      aria-hidden="true"></i> <span>${esc(text(value))}</span></button>
    <ul class="dropdown-menu pv-menu"><li><h6 class="dropdown-header">${esc(header)}</h6></li>${all.map(item).join("")}</ul>`;
}

/** Draw what the server has (``force``: also if it's drawn already), unless a clip is moved. */
function draw(force = false) {
  const now = choice();
  if (!now || dragging || keyed) return;
  const json = JSON.stringify(now);
  if (json === drawn && !force) return;
  drawn = json;
  places = [...now.clip_places];
  pick($("#pv-prefetch"), now.prefetch, PREFETCH, "Previews per sort", "bi-collection",
    (n) => (n ? String(n) : "Off"));
  pick($("#pv-pictures"), now.pictures_at_once, PICTURES, "Per download", "bi-image"); // (fetched at once)
  pick($("#pv-cuts"), now.clips_at_once, CUTS, "Per download", "bi-film"); // (clips cut at once)
  $("#pv-full").checked = now.full_images;
  $("#pv-mega").checked = now.clips_quota;
  pick($("#pv-seconds"), now.clip_seconds, SECONDS, "Per clip", "bi-stopwatch", (n) => `${n} s`); // (its seconds)
  pick($("#pv-sleep"), now.sleep, SLEEPS, "Before each request to a site, at most", "bi-hourglass-split",
    (n) => (n ? `${n.toFixed(1)} s` : "None"));
  // Clips are prefetched only if files are, and MEGA's only if clips are, and only if they're cut
  // at all: shown off meanwhile (as saved, once they are again)
  const clips = now.prefetch > 0 && now.prefetch_clips;
  $("#pv-clips").checked = clips;
  $("#pv-clips").disabled = !now.prefetch;
  $("#pv-quota").checked = clips && now.clips_quota && now.prefetch_quota;
  $("#pv-quota").disabled = !clips || !now.clips_quota;
  // Files' ends: of none of the kinds, none at all (MEGA's neither: shown off meanwhile, as saved)
  pick($("#fe-most"), now.ends_most, ENDS, "Of each file's end, at most", "bi-skip-end", (n) => `${n} MB`);
  for (const [id, field] of Object.entries(KINDS)) $(`#${id}`).checked = now[field];
  const kinds = Object.values(KINDS).some((field) => now[field]);
  $("#fe-most button").disabled = !kinds;
  $("#fe-mega").checked = kinds && now.ends_quota;
  $("#fe-mega").disabled = !kinds;
  drawTrack();
}

/** The track: a handle for each clip where it's cut from (those there kept: focus stays); − and
 * + as there can be one fewer, or one more. */
function drawTrack() {
  const seconds = choice()?.clip_seconds ?? 2;
  if (touched !== null && touched >= places.length) touched = null;
  const fewer = $("#pv-fewer");
  fewer.disabled = places.length <= 1;
  fewer.title = `One clip fewer: ${touched === null ? "the last" : `clip ${touched + 1}`}`;
  fewer.setAttribute("aria-label", fewer.title);
  $("#pv-more").disabled = places.length >= MOST;
  if (track.children.length !== places.length) {
    track.innerHTML = places.map((_, n) => `<button type="button" class="clip-handle" data-n="${n}"
      role="slider" aria-valuemin="0" aria-valuemax="${Math.round(LAST * 100)}"><span class="num">${n + 1}</span><span
      class="clip-at" aria-hidden="true"></span></button>`).join("");
  }
  track.style.setProperty("--seconds", seconds);
  places.forEach((_, n) => place(n));
}

/** Put clip ``n``'s handle where its place says. */
function place(n) {
  const handle = track.children[n];
  const at = places[n];
  handle.style.setProperty("--at", at / LAST);
  handle.querySelector(".clip-at").textContent = pct(at);
  handle.setAttribute("aria-valuenow", Math.round(at * 100));
  handle.setAttribute("aria-valuetext", `${pct(at)} of the way into a video`);
  handle.setAttribute("aria-label", `Clip ${n + 1} of ${places.length}`);
  handle.title = `Clip ${n + 1}: from ${pct(at)} of the way into each video`;
}

/** Move clip ``n`` to ``at`` (a fraction of a video), between its neighbors. */
function move(n, at) {
  const low = n ? places[n - 1] + GAP : 0;
  const high = n < places.length - 1 ? places[n + 1] - GAP : LAST;
  places[n] = Math.round(Math.min(high, Math.max(low, at)) * 1000) / 1000;
  place(n);
}

/** Where a pointer is along the track, as a fraction of a video (a handle's middle there). */
function along(ev) {
  const rect = track.getBoundingClientRect();
  const width = track.firstElementChild?.offsetWidth || 0;
  return ((ev.clientX - rect.left - width / 2) / Math.max(1, rect.width - width)) * LAST;
}

track.addEventListener("pointerdown", (ev) => {
  if (ev.button > 0 || !places.length) return;
  let handle = ev.target.closest(".clip-handle");
  if (!handle) { // a tap on the track: the nearest clip comes there
    const at = along(ev);
    const nearest = places.reduce((best, p, n) => (Math.abs(p - at) < Math.abs(places[best] - at) ? n : best), 0);
    handle = track.children[nearest];
    move(nearest, at);
  }
  ev.preventDefault(); // (no text selected, no scrolling: touch-action none too)
  handle.focus({ preventScroll: true });
  handle.setPointerCapture(ev.pointerId);
  handle.classList.add("dragging");
  dragging = { n: Number(handle.dataset.n), handle };
  touched = dragging.n;
  drawTrack();
});
track.addEventListener("pointermove", (ev) => {
  if (dragging) move(dragging.n, along(ev));
});
const letGo = () => {
  if (!dragging) return;
  dragging.handle.classList.remove("dragging");
  dragging = null;
  unkey();
  save({ clip_places: places });
};
track.addEventListener("pointerup", letGo);
track.addEventListener("pointercancel", letGo);
track.addEventListener("lostpointercapture", letGo);

track.addEventListener("keydown", (ev) => {
  const handle = ev.target.closest(".clip-handle");
  if (!handle) return;
  const n = Number(handle.dataset.n);
  const by = KEYS[ev.key];
  if (by === undefined && ev.key !== "Home" && ev.key !== "End") return;
  ev.preventDefault();
  if (touched !== n) {
    touched = n;
    drawTrack();
  }
  if (ev.key === "Home") move(n, 0);
  else if (ev.key === "End") move(n, LAST);
  else move(n, places[n] + (ev.shiftKey ? by * 5 : by));
  clearTimeout(keyed);
  keyed = setTimeout(() => { // saved once the keys stop
    keyed = null;
    save({ clip_places: places });
  }, 600);
});

/** What the keys did just before, not saved after what's done now (their save, still to come):
 * spread again, it would undo that; a clip more or fewer, or one dragged, saves them too. */
function unkey() {
  clearTimeout(keyed);
  keyed = null;
}

$("#pv-spread").addEventListener("click", () => {
  unkey();
  save({ clip_count: places.length });
});

/** A clip more or fewer: drawn at once, saved (drawn again as the server has it). */
function recount(next, last) {
  unkey();
  places = next;
  touched = last;
  drawTrack();
  save({ clip_places: places });
}
$("#pv-fewer").addEventListener("click", () => {
  if (places.length <= 1 || dragging) return;
  const n = touched !== null && touched < places.length ? touched : places.length - 1;
  recount(places.filter((_, i) => i !== n), null);
});
$("#pv-more").addEventListener("click", () => {
  if (places.length >= MOST || dragging) return;
  const edges = [0, ...places, LAST]; // (the gaps: between each two of these; the first of the widest)
  const gap = (i) => Math.round((edges[i + 1] - edges[i]) * 1000); // (places: to the thousandth)
  let widest = 0;
  for (let i = 1; i < edges.length - 1; i++) if (gap(i) > gap(widest)) widest = i;
  const at = Math.round(((edges[widest] + edges[widest + 1]) / 2) * 1000) / 1000;
  recount([...places.slice(0, widest), at, ...places.slice(widest)], widest);
});

for (const box of boxes) {
  box.addEventListener("click", (ev) => {
    const item = ev.target.closest("[data-value]");
    if (!item) return;
    const value = Number(item.dataset.value);
    const field = {
      "pv-prefetch": "prefetch",
      "pv-pictures": "pictures_at_once",
      "pv-cuts": "clips_at_once",
      "pv-seconds": "clip_seconds",
      "pv-sleep": "sleep",
      "fe-most": "ends_most",
    }[item.closest(".dropdown")?.id];
    if (field) save({ [field]: value });
  });
}
/** A switch tapped or clicked doesn't stay focused, looking it (the keyboard's stays). */
const toggled = (ev) => ev.target.matches(":focus-visible") || ev.target.blur();
$("#pv-clips").addEventListener("change", (ev) => {
  toggled(ev);
  save({ prefetch_clips: ev.target.checked });
});
$("#pv-mega").addEventListener("change", (ev) => {
  toggled(ev);
  save({ clips_quota: ev.target.checked });
});
$("#pv-quota").addEventListener("change", (ev) => {
  toggled(ev);
  save({ prefetch_quota: ev.target.checked });
});
const others = [["fe-mega", "ends_quota"], ["pv-full", "full_images"]];
for (const [id, field] of [...Object.entries(KINDS), ...others]) {
  $(`#${id}`).addEventListener("change", (ev) => {
    toggled(ev);
    save({ [field]: ev.target.checked });
  });
}

on("queue", () => draw());
