// A file host's browser, watched as it goes (Inspect): its page, live, over everything as the viewer is, under a
// bar with the download's name, how many frames came in the last second and the picture's quality (remembered
// on this device); on a desktop, what its card says there too; on a phone, at the bottom. Nothing's done in it: a
// look, no more. Its screen comes as it changes (GET /api/jobs/{id}/screen: its size, then frames of the parts
// that changed, JPEGs, with where its mouse is, drawn here, as the screen's grab has none); a spinner till the
// first, and the window closes by itself once the browser does (its file's request had: curl's to download
// now). On a desktop it's as big as fits, from its top (⤢: as big as it is, scrolled); on a phone it fills the
// height, its mouse in view (⤡: all of it), and a finger moves it sideways. ✕, Esc and back close it.

import { opened } from "./back.js";
import { says } from "./card.js";
import { jobTitle, on, state } from "./state.js";
import { $, storage, toast } from "./util.js";

const dialog = $("#inspect");
const stage = dialog.querySelector(".inspect-stage");
const canvas = dialog.querySelector(".inspect-screen");
const pointer = dialog.querySelector(".inspect-pointer");
const pill = dialog.querySelector(".inspect-pill");
const fit = dialog.querySelector(".inspect-fit");
const fps = dialog.querySelector(".inspect-fps");
const quality = dialog.querySelector(".inspect-quality"); // its menu's button
const qualities = dialog.querySelector(".inspect-qualities");
const wait = dialog.querySelector(".inspect-wait");
const draw = canvas.getContext("2d");
const narrow = matchMedia("(max-width: 575.98px)"); // (a phone's: Bootstrap's sm)
const NOWHERE = 0xffff; // where its mouse is, if that isn't known
const QUALITY = "dlui.inspect.quality";
const [SIZE, FRAME, END] = ["S", "F", "E"].map((letter) => letter.charCodeAt(0));

let shown = null; // the download's id
let chosen = "75"; // the picture's quality, as its menu has it
let reading = null; // its screen's stream, to stop it by (an AbortController)
let leaving = null; // the one before, of another quality: stopped once this one has drawn a frame
let came = []; // when the frames of the last second came (performance.now())
let ticking = null;
let mouse = null; // [x, y], on its screen
let big = false; // a phone's, filling its height; a desktop's, as big as it is
let offset = 0; // px it's moved left by, filling a phone's height
let followed = null; // the mouse, as the view last went to it
let finger = null; // a finger that moves it: its pointer, where it came down, and the offset then

class Ended extends Error {} // (the stream, before what it was saying was said)

/** A stream's bytes, as many at a time as are asked for: each is copied once, however it came. */
class Bytes {
  constructor(reader) {
    this.reader = reader;
    this.chunks = [];
    this.length = 0;
  }

  async take(n) {
    while (this.length < n) {
      const { value, done } = await this.reader.read();
      if (done) throw new Ended();
      this.chunks.push(value);
      this.length += value.length;
    }
    const out = new Uint8Array(n);
    for (let at = 0; at < n;) {
      const chunk = this.chunks[0], some = Math.min(chunk.length, n - at);
      out.set(chunk.subarray(0, some), at);
      at += some;
      if (some === chunk.length) this.chunks.shift();
      else this.chunks[0] = chunk.subarray(some);
    }
    this.length -= n;
    return new DataView(out.buffer);
  }
}

/** Watch a download's browser, while it's open (its card has the glass then). */
export function openInspect(id) {
  if (dialog.open) dialog.close();
  shown = id;
  big = narrow.matches;
  [came, mouse, followed, offset] = [[], null, null, 0];
  canvas.width = canvas.height = 0;
  wait.hidden = false;
  const kept = String(storage.get(QUALITY, ""));
  choose(qualities.querySelector(`[data-quality="${CSS.escape(kept)}"]`) ? kept : "75");
  tell();
  count();
  layout();
  dialog.showModal();
  opened(dialog);
  ticking = setInterval(() => { tell(); count(); }, 1000); // (a countdown, and frames no longer coming)
  stream();
}

/** Its screen, as JPEGs of the quality chosen: a stream of them (one of another quality is stopped once this one
 * has drawn its first frame, the picture shown meanwhile). */
function stream() {
  leaving?.abort(); // (chosen again before it got there)
  leaving = reading;
  reading = new AbortController();
  watch(shown, reading, chosen);
}

/** The picture's quality, as its menu shows it: ticked there, its name on its button. */
function choose(value) {
  chosen = value;
  for (const item of qualities.querySelectorAll("[data-quality]")) {
    const on = item.dataset.quality === value;
    item.classList.toggle("active", on);
    if (on) item.setAttribute("aria-current", "true");
    else item.removeAttribute("aria-current");
  }
  const name = qualities.querySelector(".active").textContent.trim();
  dialog.querySelector(".inspect-quality-name").textContent = name;
  quality.setAttribute("aria-label", `Picture quality: ${name}`);
}

async function watch(id, controller, asked) {
  const { signal } = controller;
  try {
    const url = `api/jobs/${encodeURIComponent(id)}/screen?quality=${asked}`;
    const res = await fetch(url, { signal, cache: "no-store" });
    if (!res.ok) throw new Error(await failure(res));
    const bytes = new Bytes(res.body.getReader());
    for (;;) {
      const kind = (await bytes.take(1)).getUint8(0);
      if (kind === END) break;
      if (kind === SIZE) {
        const size = await bytes.take(4);
        const [width, height] = [size.getUint16(0, true), size.getUint16(2, true)];
        if (width !== canvas.width || height !== canvas.height) [canvas.width, canvas.height] = [width, height];
        place();
      } else if (kind === FRAME) await frame(bytes, controller);
      else throw new Error("dl-ui sent what isn't a browser's screen");
    }
  } catch (e) {
    if (signal.aborted || controller === leaving) return;
    if (!(e instanceof Ended)) toast(e.name === "TypeError" ? "Can't reach the dl-ui server" : e);
  }
  if (controller === reading && dialog.open && shown === id) dialog.close(); // (its browser's closed)
}

async function failure(res) {
  try {
    return (await res.json()).detail || `HTTP ${res.status}`;
  } catch {
    return `HTTP ${res.status}`;
  }
}

/** A frame: where its mouse is, and each part of its screen that changed, drawn all at once. */
async function frame(bytes, controller) {
  const head = await bytes.take(7);
  const parts = [];
  for (let i = head.getUint16(5, true); i > 0; i--) {
    const at = await bytes.take(12);
    const jpeg = await bytes.take(at.getUint32(8, true));
    parts.push([at.getUint16(0, true), at.getUint16(2, true), new Blob([jpeg], { type: "image/jpeg" })]);
  }
  const pictures = await Promise.all(parts.map(([, , jpeg]) => createImageBitmap(jpeg)));
  const drawn = parts.length && !controller.signal.aborted;
  if (drawn) {
    parts.forEach(([x, y], i) => draw.drawImage(pictures[i], x, y));
    wait.hidden = true;
  }
  for (const picture of pictures) picture.close();
  if (controller !== reading) return; // (the one before, till this one draws)
  const [x, y] = [head.getUint16(0, true), head.getUint16(2, true)];
  mouse = x === NOWHERE ? null : [x, y];
  if (drawn) {
    leaving?.abort();
    leaving = null;
    came.push(performance.now());
    count();
  }
  place();
}

/** What its card says, and its name. */
function tell() {
  const job = state.jobs.get(shown);
  if (!job) return;
  dialog.querySelector(".inspect-title").textContent = jobTitle(job);
  const [what] = says(job);
  for (const el of dialog.querySelectorAll(".inspect-says")) el.textContent = what;
  pill.hidden = !what;
}

/** How many frames came in the last second. */
function count() {
  const now = performance.now();
  came = came.filter((at) => now - at < 1000);
  fps.textContent = `${came.length} fps`;
}

/** As big as fits, or (``big``) as big as it is, or filling a phone's height. */
function layout() {
  dialog.classList.toggle("big", big);
  fit.querySelector(".bi").className = `bi ${big ? "bi-arrows-angle-contract" : "bi-arrows-angle-expand"}`;
  const title = big ? "Whole screen" : narrow.matches ? "Fill the screen" : "Actual size";
  fit.title = title;
  fit.setAttribute("aria-label", title);
  place();
}

/** Its mouse, where it is on the screen as it's drawn; filling a phone's height, the screen moved to it as it
 * moves (a finger moves it too, till the mouse does again). */
function place() {
  const [width, height] = [canvas.width, canvas.height];
  const filling = big && narrow.matches;
  canvas.style.objectPosition = "";
  if (!width || !height) {
    pointer.hidden = true;
    return;
  }
  const box = stage.getBoundingClientRect();
  let scale = 1, left = 0, top = 0; // (as big as it is: the stage scrolls, and it with it)
  if (filling) {
    scale = Math.max(box.width / width, box.height / height);
    if (mouse && !finger && String(mouse) !== String(followed)) {
      offset = mouse[0] * scale - box.width / 2;
      followed = mouse;
    }
    offset = Math.min(Math.max(offset, 0), Math.max(0, width * scale - box.width));
    canvas.style.objectPosition = `${-offset}px 0`;
    left = -offset;
  } else if (!big) {
    scale = Math.min(box.width / width, box.height / height);
    left = (box.width - width * scale) / 2;
    top = narrow.matches ? (box.height - height * scale) / 2 : 0; // (a desktop's from its top)
  }
  pointer.hidden = !mouse;
  if (mouse) pointer.style.translate = `${left + mouse[0] * scale}px ${top + mouse[1] * scale}px`;
}

qualities.addEventListener("click", (ev) => {
  const item = ev.target.closest("[data-quality]");
  if (!item) return;
  quality.focus(); // (its item's gone with its menu)
  if (item.dataset.quality === chosen) return;
  choose(item.dataset.quality);
  storage.set(QUALITY, chosen);
  stream();
});
// Esc on its button, its menu closed, closes the window, as anywhere in it: Bootstrap's menus, which take keys as
// they come through the document (captured), would keep it
addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && ev.target === quality && !qualities.classList.contains("show")) ev.stopPropagation();
}, true);
fit.addEventListener("click", () => {
  big = !big;
  followed = null;
  layout();
});
// A finger moves it sideways, filling a phone's height; two are a pinch, the browser's (touch-action: app.css).
stage.addEventListener("pointerdown", (ev) => {
  if (!big || !narrow.matches || ev.pointerType === "mouse") return;
  finger = finger ? null : { id: ev.pointerId, x: ev.clientX, offset };
});
stage.addEventListener("pointermove", (ev) => {
  if (ev.pointerId !== finger?.id) return;
  offset = finger.offset - (ev.clientX - finger.x);
  place();
});
for (const type of ["pointerup", "pointercancel"]) {
  stage.addEventListener(type, (ev) => { if (ev.pointerId === finger?.id) finger = null; });
}
addEventListener("resize", () => { if (dialog.open) place(); });
narrow.addEventListener("change", () => { if (dialog.open) layout(); });
dialog.querySelector(".btn-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => {
  bootstrap.Dropdown.getInstance(quality)?.hide(); // (its menu, if it was open)
  reading?.abort();
  leaving?.abort();
  clearInterval(ticking);
  [reading, leaving, ticking, shown, mouse, finger, came] = [null, null, null, null, null, null, []];
  canvas.width = canvas.height = 0; // (its pixels let go of)
});
on("job", ({ job }) => { if (job.id === shown) tell(); });
