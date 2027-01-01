// A file host's browser, watched as it goes (Inspect): its page, live, over everything as the viewer is, under a
// bar with the download's name, how many frames came in the last second and the picture's quality (remembered
// on this device); on a desktop, what its card says there too; on a phone, at the bottom. Nothing's done in it: a
// look, no more. Its screen comes as it changes (GET /api/jobs/{id}/screen: its size, then frames of the parts
// that changed, JPEGs, with where its mouse is, drawn here, as the screen's grab has none); a spinner till the
// first, and the window closes by itself once the browser does (its file's request had: curl's to download
// now). On a desktop it's as big as fits, from its top (⤢: as big as it is, scrolled); on a phone it fills the
// height, its mouse in view (⤡: all of it); watched, a finger moves it; two fingers zoom it (bigger, or smaller till
// all of it is in view) and move it. ✕, Esc and back close it.
//
// Taken over (Take over, its card's hand: its plugin got stuck; or there's none, and it's opened only then), the
// user's hand goes to it (POST /api/jobs/{id}/screen), and a hint says so as it opens. What dl-ui says and asks there,
// at its foot, is guide.js's. The hand goes in a proxy profile's own browser (Settings'
// window button: /api/proxies/{id}/browser, "Browser via Away"), the user's from a blank page; closed, it's gone.
// On a desktop, their mouse (its own isn't drawn), wheel and keys, Esc aside (it closes the window); on a phone, a
// tap clicks, with a ring where; a drag up or down scrolls the page, a flick keeps it scrolling, and a drag sideways
// moves the view; a tap on one of the page's text fields (where they
// are comes with its screen) brings up the keyboard, and its button in the bar does for one it can't tell (in
// another site's frame). The keyboard comes over the page: the window's what is left of it, what was tapped in
// view. Once the browser's closed (its file's request had, say), the window says what the card does, then closes.

import { opened } from "./back.js";
import { says, takeOver } from "./card.js";
import { Guide } from "./guide.js";
import { jobTitle, on, state } from "./state.js";
import { $, api, storage, toast } from "./util.js";

const dialog = $("#inspect");
const stage = dialog.querySelector(".inspect-stage");
const canvas = dialog.querySelector(".inspect-screen");
const pointer = dialog.querySelector(".inspect-pointer");
const pill = dialog.querySelector(".inspect-pill");
const hint = dialog.querySelector(".inspect-hint");
const ring = dialog.querySelector(".inspect-ring");
const keys = dialog.querySelector(".inspect-keys"); // (a phone's keyboard comes up for it)
const fit = dialog.querySelector(".inspect-fit");
const fps = dialog.querySelector(".inspect-fps");
const quality = dialog.querySelector(".inspect-quality"); // its menu's button
const qualities = dialog.querySelector(".inspect-qualities");
const guide = new Guide(dialog, stage);
const wait = dialog.querySelector(".inspect-wait");
const draw = canvas.getContext("2d");
const narrow = matchMedia("(max-width: 575.98px)"); // (a phone's: Bootstrap's sm)
const NOWHERE = 0xffff; // where its mouse is, if that isn't known
const QUALITY = "dlui.inspect.quality";
const [SIZE, FRAME, END, TYPED, MARKS] = ["S", "F", "E", "T", "M"].map((letter) => letter.charCodeAt(0));
const HINT = 4000; // ms the hint's there, taken over
const FAREWELL = 1500; // ms it says what its card does, closed, before it goes
const SLOP = 10; // px a finger moves before it's more than a tap
const TAP = 600; // ms a tap lasts, at most
const MOST_ZOOM = 4; // times a pinch makes it bigger than it fills a phone's height
const NEAR = 40; // px of what's around a place tapped that's in view too, the keyboard up
const NOTCH = 50; // px of a wheel's turn (a finger's drag, on a phone) for a click of the browser's
const FLICK = 0.998; // share of a flick's speed kept per ms (iOS's normal deceleration rate)
const FLICKED = 0.05; // px/ms: the slowest lift that flicks, and the speed a flick stops at (Android's 50 dp/s)
const FLICK_SPAN = 100; // ms of a drag's last moves that its speed at the lift is measured over

let opening = 0; // how many times it was opened, or asked to be: an earlier one's, come later, isn't shown
let shown = null; // what it shows: a download's browser ({ job }: its id), or a profile's ({ profile })
let taking = false; // the user's hand goes to it (Take over)
let awaited = false; // it isn't open yet: its screen's streamed once it is
let begun = false; // (and it's being opened, by now)
let chosen = "75"; // the picture's quality, as its menu has it
let reading = null; // its screen's stream, to stop it by (an AbortController)
let leaving = null; // the one before, of another quality: stopped once this one has drawn a frame
let came = []; // when the frames of the last second came (performance.now())
let ticking = null;
let hinting = null; // (a timer: the hint goes)
let closing = null; // (a timer: the window goes, once it's said what its card does)
let mouse = null; // [x, y], on its screen
let big = false; // a phone's, more than all of it in view; a desktop's, as big as it is
let offset = 0; // px it's moved left by, on a phone
let lift = 0; // px it's moved up by, on a phone
let zoom = 1; // times as big as it would be, on a phone (a pinch's)
let centered = false; // its middle's been put in view (a phone's: as it's first drawn)
let followed = null; // the mouse, as the view last went to it (a phone's, watched)
let full = 0; // px the stage is high, with no keyboard over it
let aim = null; // [x, y], on its screen: what was tapped last
let typed = []; // where its page's text fields are on its screen, taken over: [x, y, width, height] each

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

/** Watch a download's browser, while it's open (its card has the glass then); or (``take``) take it over: it's
 * stuck, or its host has no plugin, and it's opened for that. */
export function openInspect(id, take = false) {
  const job = state.jobs.get(id);
  show({ job: id }, take || Boolean(job && theirs(job)));
  if (!awaited || state.jobs.get(id)?.solve?.state !== "take") return;
  api("/jobs/solve", { method: "POST", body: { ids: [id] } }).catch((e) => {
    toast(e);
    if (shown?.job === id) dialog.close();
  });
}

/** A browser through a proxy profile, the user's from a blank page (in place of another profile's: one at a time). */
export async function openBrowser(profile) {
  const mine = ++opening;
  try {
    await api(`/proxies/${encodeURIComponent(profile.id)}/browser`, { method: "POST" });
  } catch (e) {
    return toast(e);
  }
  if (mine === opening) show({ profile }, true);
}

function show(what, take) {
  opening++;
  if (dialog.open) dialog.close();
  shown = what;
  taking = take;
  big = narrow.matches;
  [came, mouse, followed, offset, lift, zoom, typed, centered, aim] = [[], null, null, 0, 0, 1, [], false, null];
  canvas.width = canvas.height = 0;
  wait.hidden = false;
  dialog.classList.toggle("taking", take);
  stage.classList.remove("over");
  const job = what.job && (state.jobs.get(what.job) ?? { id: what.job });
  if (job) guide.open(job, !takeOver(job));
  [awaited, begun] = [take && Boolean(what.job) && !state.jobs.get(what.job)?.solve?.watch, false];
  const kept = String(storage.get(QUALITY, ""));
  choose(qualities.querySelector(`[data-quality="${CSS.escape(kept)}"]`) ? kept : "75");
  hinted(take && !guide.watched);
  tell();
  count();
  layout();
  dialog.showModal();
  opened(dialog);
  fitted();
  if (take) stage.focus({ preventScroll: true }); // (its keys go to the browser)
  ticking = setInterval(() => { tell(); count(); }, 1000); // (a countdown, and frames no longer coming)
  if (!awaited) stream();
}

/** Whether the user's hand goes to a download's browser: its plugin is stuck, or there's none; or a captcha waits for
 * them there, after which its plugin goes on. */
const theirs = (job) => takeOver(job) || job.solve?.picture != null;

/** Watched, it becomes the user's as it needs them: for good, once its plugin's stuck; else till its captcha's solved. */
function hands(on, job) {
  if (guide.watched && takeOver(job)) {
    guide.open(job);
    hinted(true);
  }
  if (on === taking) return;
  taking = on;
  dialog.classList.toggle("taking", on);
  unflicked();
  [hand, down, gesture] = [[], false, null];
  if (on) stage.focus({ preventScroll: true }); // (its keys go to the browser)
  else keys.blur();
  place();
}

/** What its download is at, by now: once its browser's open, its screen comes; if it won't be, the window goes. */
function follow(job) {
  tell();
  if (!awaited) hands(theirs(job), job);
  if (!awaited) return;
  const { state: at, watch, why } = job.solve ?? {};
  if (watch) {
    awaited = false;
    stream();
  } else if (at === "told" || at === "going") begun = true;
  else if (begun || at !== "take") {
    if (why) toast(why);
    dialog.close();
  }
}

/** What's done in it, said at its foot as it's taken over, for a while: what a desktop's hand does, or a phone's. */
function hinted(take) {
  clearTimeout(hinting);
  hint.textContent = narrow.matches ? "Tap to click, drag to scroll, pinch to zoom" : "Your clicks, scrolling and typing go to the browser";
  hint.classList.remove("gone");
  hint.hidden = !take;
  dialog.classList.toggle("hinting", take);
  if (take) {
    hinting = setTimeout(() => {
      hint.classList.add("gone");
      dialog.classList.remove("hinting");
    }, HINT);
  }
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

async function watch(what, controller, asked) {
  const { signal } = controller;
  try {
    const query = `quality=${asked}&fields=true`;
    const url = what.job ? `api/jobs/${encodeURIComponent(what.job)}/screen?${query}`
      : `api/proxies/${encodeURIComponent(what.profile.id)}/browser/screen?${query}`;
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
      } else if (kind === TYPED) {
        const count = (await bytes.take(2)).getUint16(0, true), all = await bytes.take(8 * count);
        typed = Array.from({ length: count }, (_, i) => [0, 2, 4, 6].map((at) => all.getUint16(8 * i + at, true)));
      } else if (kind === MARKS) {
        const length = (await bytes.take(4)).getUint32(0, true);
        guide.told(JSON.parse(new TextDecoder().decode(await bytes.take(length))));
        place();
      } else if (kind === FRAME) await frame(bytes, controller);
      else throw new Error("dl-ui sent an invalid screen image");
    }
  } catch (e) {
    if (signal.aborted || controller === leaving) return;
    if (!(e instanceof Ended)) toast(e.name === "TypeError" ? "Cannot reach the dl-ui server" : e);
  }
  if (controller === reading && dialog.open && shown === what) { // (its browser's closed)
    farewell();
  }
}

/** Its browser closed: what its card says now (its file coming, say), over its last picture, and then it goes; or,
 * watched, what ended it, outlined there. */
function farewell() {
  clearTimeout(hinting);
  unflicked();
  closing = setTimeout(() => dialog.open && dialog.close(), FAREWELL);
  if (guide.ended) return;
  guide.close();
  stage.classList.add("over");
  tell();
  const job = shown.job && state.jobs.get(shown.job);
  hint.textContent = (job && says(job)[0]) || "Closed";
  hint.classList.remove("gone");
  hint.hidden = false;
  dialog.classList.add("hinting");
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

/** What its card says, and its name; a profile's: whose it is, and nothing said. */
function tell() {
  if (shown?.profile) {
    dialog.querySelector(".inspect-title").textContent = `Browser via ${shown.profile.name}`;
    for (const el of dialog.querySelectorAll(".inspect-says")) el.textContent = "";
    pill.hidden = true;
    return;
  }
  const job = shown && state.jobs.get(shown.job);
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

/** The window is what's in view of it: a phone's keyboard comes over the page, which only the page's visual
 * viewport tells (pinched, the browser's own zoom: not that). What's typed into stays in view. */
function fitted() {
  if (!dialog.open) return;
  const view = window.visualViewport, typing = document.activeElement === keys;
  for (const side of ["--above", "--below"]) dialog.style.removeProperty(side);
  const tall = stage.getBoundingClientRect().height, { bottom } = dialog.getBoundingClientRect();
  full = typing ? Math.max(full, tall) : tall; // (or the browser has made the whole page shorter for it)
  if (view && view.scale < 1.01) {
    dialog.style.setProperty("--above", `${Math.max(0, view.offsetTop)}px`);
    dialog.style.setProperty("--below", `${Math.max(0, bottom - view.offsetTop - view.height)}px`);
  }
  place();
  if (!typing || !aim || !narrow.matches) return;
  const box = stage.getBoundingClientRect(), y = aim[1] * drawn().scale, near = Math.min(NEAR, box.height / 2);
  lift = Math.min(Math.max(lift, y + near - box.height), y - near);
  place();
}

/** How big a pixel of its screen is on a phone: with all of it in view, and as it fills the height. (The keyboard
 * up, as it was: the window's shorter then, and its picture isn't smaller.) */
function sizes(box) {
  const [across, along] = [box.width / canvas.width, Math.max(box.height, full) / canvas.height];
  return { whole: Math.min(across, along), filled: Math.max(across, along) };
}

/** Its mouse, where it is on the screen as it's drawn. On a phone, it's as big as it fills its height (or all of
 * it, in view), times its zoom, its middle in view at first, then where a finger moved it; or its mouse, as that
 * moves (watched; taken over, it isn't drawn: a tap's ring is shown). */
function place() {
  const [width, height] = [canvas.width, canvas.height];
  for (const side of ["position", "left", "top", "width", "height", "objectFit"]) canvas.style[side] = "";
  if (!width || !height) {
    pointer.hidden = true;
    return;
  }
  const box = stage.getBoundingClientRect();
  let scale = 1, left = 0, top = 0; // (as big as it is: the stage scrolls, and it with it)
  if (narrow.matches) {
    const { whole, filled } = sizes(box);
    scale = (big ? filled : whole) * zoom;
    const [w, h] = [width * scale, height * scale];
    if (!centered) [offset, lift, centered] = [(w - box.width) / 2, (h - box.height) / 2, true];
    const at = guide.spot ?? (taking ? null : mouse); // (watched: what's outlined, or else its mouse, as that moves)
    if (at && !fingers.size && String(at) !== String(followed)) {
      [offset, lift, followed] = [at[0] * scale - box.width / 2, at[1] * scale - box.height / 2, at];
    }
    offset = Math.min(Math.max(offset, 0), Math.max(0, w - box.width));
    lift = Math.min(Math.max(lift, 0), Math.max(0, h - box.height));
    left = w > box.width ? -offset : (box.width - w) / 2;
    top = h > box.height ? -lift : (box.height - h) / 2;
    Object.assign(canvas.style, { position: "absolute", left: `${left}px`, top: `${top}px`, width: `${w}px`,
      height: `${h}px`, objectFit: "fill" });
  } else if (!big) {
    scale = Math.min(box.width / width, box.height / height);
    left = (box.width - width * scale) / 2;
  }
  guide.place({ left, top, scale });
  pointer.hidden = !mouse || taking; // (taken over: the user's own mouse is over it, or a finger's ring)
  if (mouse) pointer.style.translate = `${left + mouse[0] * scale}px ${top + mouse[1] * scale}px`;
}

/** Where its picture is drawn, in the window: its top left corner, and how big a pixel of its screen is. */
function drawn() {
  const at = canvas.getBoundingClientRect(), [width, height] = [canvas.width, canvas.height];
  if (big || narrow.matches) return { left: at.left, top: at.top, scale: at.width / width };
  const scale = Math.min(at.width / width, at.height / height);
  return { left: at.left + (at.width - width * scale) / 2, top: at.top, scale };
}

/** Where a place in the window is on its screen, whole pixels (``inside``: never off it, else null there). */
function onScreen(x, y, inside = false) {
  const [width, height] = [canvas.width, canvas.height];
  if (!width || !height) return null;
  const { left, top, scale } = drawn();
  let [across, along] = [Math.floor((x - left) / scale), Math.floor((y - top) / scale)];
  const off = across < 0 || along < 0 || across >= width || along >= height;
  if (off && !inside) return null;
  [across, along] = [Math.min(Math.max(across, 0), width - 1), Math.min(Math.max(along, 0), height - 1)];
  return [across, along];
}

/** Whether a place on its screen is on one of its page's text fields: a tap there brings up a phone's keyboard. */
const typedAt = (x, y) => typed.some(([left, top, width, height]) =>
  x >= left && x < left + width && y >= top && y < top + height);

// --- the user's hand, taken over ------------------------------------------------------------------------------

// What they do, still to be sent, in its order, as POST /api/jobs/{id}/screen has it: where their mouse went
// ([x, y, down, ms since the last]), its wheel, keys, and what they typed
let hand = [];
let sending = null; // while it's sent: a promise, till all of it has been
let last = 0; // when their mouse was there last (its event's timeStamp)
let down = false;
let turned = [0, 0]; // px of a wheel's turn (or a finger's drag) not sent yet: down, right

function push(doing) {
  hand.push(doing);
  sending ??= sendAll().finally(() => { sending = null; });
}

/** What they do, sent on, one thing after another, for it to arrive in its order. */
async function sendAll() {
  while (hand.length && shown && taking) {
    const did = hand.splice(0, 200);
    try {
      if (shown.job) await api(`/jobs/${encodeURIComponent(shown.job)}/screen`, { method: "POST", body: { did } });
      else await api(`/proxies/${encodeURIComponent(shown.profile.id)}/browser/screen`, { method: "POST", body: { did } });
    } catch (e) {
      hand = [];
      if (e.status !== 409) toast(e); // (409: it's done waiting for them, and its window closes as it does)
    }
  }
}

/** Their mouse there, on its screen: down or up, the ms since it was there last as it's sent. */
function moved(at, pressed, ev) {
  if (ev.timeStamp - last < 12 && pressed === down) return; // (as many as a screen shows)
  const since = hand.length || sending ? Math.min(ev.timeStamp - last, 60_000) : 0;
  push({ mouse: [...at, pressed, Math.max(0, Math.round(since))] });
  last = ev.timeStamp;
  down = pressed;
}

/** A wheel's turn there, as so many clicks of the browser's as it makes, each way. */
function wheeled(at, across, along) {
  turned = [turned[0] + along, turned[1] + across];
  const clicks = turned.map((px) => Math.trunc(px / NOTCH));
  if (!clicks[0] && !clicks[1]) return;
  turned = turned.map((px, i) => px - clicks[i] * NOTCH);
  push({ wheel: [...at, Math.max(-20, Math.min(20, clicks[0])), Math.max(-20, Math.min(20, clicks[1]))] });
}

// A desktop's keys, as the browser takes them: a letter's own (or another of ASCII's), these by their names, and
// Ctrl with those that edit alone (none that would close it). Esc closes the window, as anywhere.
const NAMED = new Set(["Enter", "Backspace", "Tab", "Delete", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
  "Home", "End", "PageUp", "PageDown", "F5"]);
const WITH_CTRL = new Set([..."acvxyz", "Backspace", "Delete", "ArrowLeft", "ArrowRight", "Home", "End"]);

function keyOf(ev) {
  const { key } = ev, single = key.length === 1 && key >= " " && key <= "~";
  if (ev.altKey || ev.metaKey || !(single || NAMED.has(key)) || (ev.ctrlKey && !WITH_CTRL.has(key))) return null;
  return { key, ctrl: ev.ctrlKey, shift: ev.shiftKey && !single };
}

/** A tap of a finger's, there: a click; and the keyboard, if it's on one of its page's text fields (else, gone). */
function tapped([x, y]) {
  const at = onScreen(x, y);
  if (!at) return;
  aim = at;
  const box = stage.getBoundingClientRect();
  ring.hidden = false;
  ring.style.translate = `${x - box.left}px ${y - box.top}px`;
  ring.classList.remove("ringing");
  void ring.offsetWidth; // (its animation again)
  ring.classList.add("ringing");
  if (guide.selecting) return void guide.pick(at);
  guide.touch();
  push({ mouse: [...at, true, 0] });
  push({ mouse: [...at, false, 80] });
  if (typedAt(...at)) keys.focus({ preventScroll: true });
  else keys.blur();
}

// A phone's fingers on it: where each is (client), and what they're doing together. They're dl-ui's, none of them
// the browser's (touch-action: app.css). Watched, one finger moves the view. Taken over, a tap clicks, a drag up or
// down scrolls the page where it began (a flick keeps it scrolling, slower and slower, as a phone's own page does),
// and a drag any other way moves the view. Two fingers zoom it and move it, either way.
const fingers = new Map();
let gesture = null;
let flick = null; // the page scrolling on after a flick: { at, speed (px/ms, up the page), when, frame }

const midst = () => {
  const [[ax, ay], [bx, by]] = [...fingers.values()];
  return [(ax + bx) / 2, (ay + by) / 2, Math.hypot(ax - bx, ay - by)];
};

/** Pinched, its button is still for the other of the two: all of it in view, or as it fills the height. */
function pinched() {
  const { whole, filled } = sizes(stage.getBoundingClientRect()), scale = (big ? filled : whole) * zoom;
  const more = scale > whole * 1.01;
  if (more === big) return;
  [big, zoom] = [more, scale / (more ? filled : whole)];
  layout();
}

/** A flick's page, scrolled on by a frame's worth, its speed falling (FLICK) till it is slow enough to stop. */
function flicking(now) {
  if (!flick) return;
  const ms = Math.max(0, now - flick.when), kept = FLICK ** ms;
  wheeled(flick.at, 0, flick.speed * (kept - 1) / Math.log(FLICK)); // (the way it went, its speed falling all along)
  flick.speed *= kept;
  flick.when = now;
  if (Math.abs(flick.speed) < FLICKED || !taking) flick = null;
  else flick.frame = requestAnimationFrame(flicking);
}

/** A flick stopped, as a finger that touches the page stops it: whether there was one. */
function unflicked() {
  if (!flick) return false;
  cancelAnimationFrame(flick.frame);
  flick = null;
  return true;
}

/** How fast a finger went up the page as it lifted (px/ms), by its moves in the last FLICK_SPAN ms. */
function speedOf(moves, now) {
  const recent = moves.filter(([when]) => now - when <= FLICK_SPAN);
  if (recent.length < 2) return 0;
  const [[from, high], [to, low]] = [recent[0], recent.at(-1)];
  return to > from ? (high - low) / (to - from) : 0;
}

stage.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch") { // (Linux Chromium can report a mouse or trackpad as "pen")
    if (!taking || ev.button !== 0) return;
    const at = onScreen(ev.clientX, ev.clientY);
    if (!at) return;
    ev.preventDefault(); // (no selection, nor the picture dragged)
    stage.focus({ preventScroll: true });
    if (guide.selecting) return void guide.pick(at);
    guide.touch();
    stage.setPointerCapture(ev.pointerId);
    moved(at, true, ev);
    return;
  }
  if (!narrow.matches) return;
  ev.preventDefault();
  stage.setPointerCapture(ev.pointerId);
  fingers.set(ev.pointerId, [ev.clientX, ev.clientY]);
  const stopped = unflicked(); // (a finger that stops a flick clicks nothing)
  if (fingers.size === 1) {
    const at = [ev.clientX, ev.clientY];
    gesture = { kind: "tap", at, when: ev.timeStamp, from: [offset, lift], stopped, moves: [[ev.timeStamp, at[1]]] };
  } else if (fingers.size === 2 && canvas.width) { // (none before its picture's there)
    const [x, y, apart] = midst(), box = stage.getBoundingClientRect(), { left, top, scale } = drawn();
    // (what's under them on its screen stays under them as it's zoomed, and as they move)
    const under = [(x - left) / scale, (y - top) / scale];
    gesture = { kind: "pinch", apart: Math.max(apart, 1), zoom, under, box };
  } else gesture = null;
});

stage.addEventListener("pointermove", (ev) => {
  if (ev.pointerType !== "touch") {
    if (!taking) return;
    const at = onScreen(ev.clientX, ev.clientY, down);
    if (at) moved(at, down, ev);
    return;
  }
  if (!fingers.has(ev.pointerId)) return;
  fingers.set(ev.pointerId, [ev.clientX, ev.clientY]);
  if (!gesture) return;
  if (fingers.size === 1 && ["tap", "pan", "scroll", "drag"].includes(gesture.kind)) {
    const [dx, dy] = [ev.clientX - gesture.at[0], ev.clientY - gesture.at[1]];
    const { moves } = gesture;
    moves.push([ev.timeStamp, ev.clientY]);
    while (ev.timeStamp - moves[0][0] > FLICK_SPAN) moves.shift();
    if (gesture.kind === "tap" && Math.hypot(dx, dy) > SLOP) {
      const from = taking && onScreen(...gesture.at, true);
      // (taken over, up or down scrolls the page, from where the finger went down; any other way moves the view. On a
      // captcha, it's the browser's mouse, for a slider, say)
      if (from && guide.solves(from)) {
        moved(from, true, ev);
        gesture.kind = "drag";
      } else {
        const spot = Math.abs(dy) > Math.abs(dx) && from;
        Object.assign(gesture, spot ? { kind: "scroll", spot, last: gesture.at[1] } : { kind: "pan" });
      }
    }
    if (gesture.kind === "drag") moved(onScreen(ev.clientX, ev.clientY, true), true, ev);
    else if (gesture.kind === "pan") {
      [offset, lift] = [gesture.from[0] - dx, gesture.from[1] - dy];
      place();
    } else if (gesture.kind === "scroll") {
      // (the page goes the way the finger does: up, it's scrolled down)
      wheeled(gesture.spot, 0, gesture.last - ev.clientY);
      gesture.last = ev.clientY;
    }
  } else if (fingers.size === 2 && gesture.kind === "pinch") {
    const [x, y, apart] = midst();
    const { box } = gesture, { whole, filled } = sizes(box), one = big ? filled : whole;
    zoom = Math.min(Math.max(gesture.zoom * apart / gesture.apart, whole / one), MOST_ZOOM * filled / one);
    place();
    const { scale } = drawn();
    const [left, top] = [canvas.offsetLeft, canvas.offsetTop]; // (as place() has it: where it's moved to)
    offset += left - (x - box.left - gesture.under[0] * scale);
    lift += top - (y - box.top - gesture.under[1] * scale);
    place();
  }
});

for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
  stage.addEventListener(type, (ev) => {
    if (ev.pointerType !== "touch") {
      if (down) moved(onScreen(ev.clientX, ev.clientY, true) ?? [0, 0], false, ev);
      return;
    }
    if (!fingers.delete(ev.pointerId)) return;
    if (down) moved(onScreen(ev.clientX, ev.clientY, true) ?? [0, 0], false, ev); // (a drag's)
    const lifted = taking && type === "pointerup" && !fingers.size;
    if (lifted && gesture?.kind === "tap" && !gesture.stopped && ev.timeStamp - gesture.when <= TAP) {
      tapped(gesture.at);
    } else if (lifted && gesture?.kind === "scroll") {
      gesture.moves.push([ev.timeStamp, ev.clientY]);
      const speed = speedOf(gesture.moves, ev.timeStamp);
      if (Math.abs(speed) >= FLICKED) {
        flick = { at: gesture.spot, speed, when: performance.now(), frame: requestAnimationFrame(flicking) };
      }
    }
    if (gesture?.kind === "pinch") pinched();
    if (!fingers.size) gesture = null;
    else if (gesture && gesture.kind !== "tap" && gesture.kind !== "pan") gesture = { kind: "done" }; // (till all are up)
  });
}

stage.addEventListener("wheel", (ev) => {
  if (!taking) return;
  const at = onScreen(ev.clientX, ev.clientY);
  if (!at) return;
  ev.preventDefault();
  const px = ev.deltaMode === 1 ? 40 : ev.deltaMode === 2 ? 800 : 1;
  wheeled(at, ev.deltaX * px, ev.deltaY * px);
}, { passive: false });
stage.addEventListener("contextmenu", (ev) => { if (taking) ev.preventDefault(); });

addEventListener("keydown", (ev) => {
  if (!dialog.open || !taking || ev.isComposing || ev.target === keys) return;
  if (ev.target.closest?.(".viewer-bar, .inspect-guide")) return; // (its own buttons, and the quality's menu)
  const key = keyOf(ev);
  if (!key) return;
  ev.preventDefault();
  push(key);
});

// A phone's keyboard, for the field tapped: what's typed into the field kept here goes to the browser as it
// changes, by what changed (its keyboard may put in whole words, and take them back): so many Backspaces, and
// what's new; Enter, as itself. It's never empty, for a Backspace to have something to take whatever there is
// in the page's field.
const BLANK = "_".repeat(32);
let kept = BLANK;
let composing = false;

function blank() {
  keys.value = kept = BLANK;
  keys.setSelectionRange(BLANK.length, BLANK.length);
}

keys.addEventListener("focus", blank);
keys.addEventListener("compositionstart", () => { composing = true; });
keys.addEventListener("compositionend", () => { composing = false; });
keys.addEventListener("input", () => {
  const now = keys.value;
  let same = 0;
  while (same < kept.length && same < now.length && kept[same] === now[same]) same++;
  for (let i = same; i < kept.length; i++) push({ key: "Backspace" });
  const added = now.slice(same).replace(/[^ -~]/g, ""); // (ASCII's alone: the browser types none else)
  if (added) push({ text: added });
  kept = now;
  if (!composing && (now.length < 8 || now.length > 64)) blank();
});
keys.addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter") return;
  ev.preventDefault();
  push({ key: "Enter" });
});
dialog.querySelector(".inspect-type").addEventListener("click", () => {
  if (document.activeElement === keys) keys.blur();
  else keys.focus({ preventScroll: true });
});

// --- as Inspect has it -------------------------------------------------------------------------------------

qualities.addEventListener("click", (ev) => {
  const item = ev.target.closest("[data-quality]");
  if (!item) return;
  quality.focus(); // (its item's gone with its menu)
  if (item.dataset.quality === chosen) return;
  choose(item.dataset.quality);
  storage.set(QUALITY, chosen);
  stream();
});
dialog.addEventListener("cancel", (ev) => { // (Esc)
  if (!guide.selecting) return;
  ev.preventDefault();
  guide.select(false);
});
fit.addEventListener("click", () => {
  big = !big;
  [followed, zoom, offset, lift, centered] = [null, 1, 0, 0, false];
  layout();
});
addEventListener("resize", fitted);
for (const type of ["resize", "scroll"]) window.visualViewport?.addEventListener(type, fitted);
narrow.addEventListener("change", () => { if (dialog.open) layout(); });
dialog.querySelector(".btn-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => {
  bootstrap.Dropdown.getInstance(quality)?.hide(); // (its menu, if it was open)
  guide.close();
  if (shown?.profile) { // (closed, a profile's browser is gone, nothing of it kept)
    api(`/proxies/${encodeURIComponent(shown.profile.id)}/browser`, { method: "DELETE" }).catch((e) => {
      if (!e.unreachable) toast(e);
    });
  }
  reading?.abort();
  leaving?.abort();
  clearInterval(ticking);
  clearTimeout(hinting);
  clearTimeout(closing);
  keys.blur();
  unflicked();
  fingers.clear();
  [reading, leaving, ticking, shown, mouse, aim, came, typed] = [null, null, null, null, null, null, [], []];
  [taking, awaited, hand, down, gesture, turned] = [false, false, [], false, null, [0, 0]];
  dialog.classList.remove("taking", "hinting");
  stage.classList.remove("over");
  hint.hidden = ring.hidden = true;
  canvas.width = canvas.height = 0; // (its pixels let go of)
});
on("job", ({ job }) => {
  if (job.id !== shown?.job) return;
  guide.follow(job);
  follow(job);
});
