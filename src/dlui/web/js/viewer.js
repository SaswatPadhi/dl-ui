// Showing a downloaded file, over the file picker or the download folder, as the browser does it: a
// video or music in its own player, a picture as big as fits, a PDF in the browser's own viewer, a
// page as it looks (its scripts off, nothing of elsewhere's fetched), text as text; nothing of dl-ui's
// own but the frame. The files before and after it, as shown there, come with ←/→, a swipe sideways,
// or the arrows at its sides (where there's a mouse). ✕, Esc and back close it, to where it was
// opened. What each file is, its server says (a HEAD request): one that's none of these says so, as
// does one this browser can't play or show. ↗ opens one it can show in a tab of its own (to zoom into
// a picture, say; a page, as its text).

import { opened } from "./back.js";
import { $, api, bytes } from "./util.js";

const dialog = $("#viewer");
const stage = dialog.querySelector(".viewer-stage");
const tab = dialog.querySelector(".viewer-open"); // ↗
const CANT = "This file can't be shown here.";
const TEXT_MAX = 1 << 20; // of a text file: its first MiB
const PAGE_MAX = 4 << 20; // of a page: its first 4 MiB
// What a page holds that would fetch or run anything but pictures, media and styles (which dl-ui's
// own policy keeps to dl-ui): left out of it as it's shown.
const UNSAFE = "link, meta, base, script, iframe, frame, frameset, object, embed, applet, portal, fencedframe";
let files = []; // the files to go through, as shown: {name, src (its address in the API), picture}
let at = 0; // the one shown
let asked = 0; // the file asked for last: an answer to an earlier one that comes later is old
let closed = null; // called with the file shown last, as it closes
let reading = null; // a text file's fetch, under way

/** Show ``list[start]`` and go through ``list`` in its order; ``onClose(file)`` once it's closed,
 * with the file shown last. */
export function openViewer(list, start, onClose) {
  files = list;
  closed = onClose;
  if (!dialog.open) {
    dialog.showModal();
    opened(dialog);
  }
  show(start);
}

/** Close it, if it's open (its picker closes, say). */
export function closeViewer() {
  if (dialog.open) dialog.close();
}

function go(step) {
  if (files[at + step]) show(at + step);
}

/** Stop what plays, and its download. */
function stop() {
  reading?.abort();
  reading = null;
  for (const media of stage.querySelectorAll("video, audio")) {
    media.pause();
    media.removeAttribute("src");
    media.load();
  }
}

function say(text) {
  stop();
  const el = document.createElement("div");
  el.className = "viewer-say";
  el.textContent = text;
  stage.replaceChildren(el);
}

async function show(n) {
  at = n;
  const it = files[at];
  const ask = ++asked;
  stop();
  $("#viewer-name").textContent = it.name;
  dialog.querySelector(".viewer-at").textContent = files.length > 1 ? `${at + 1} / ${files.length}` : "";
  for (const btn of dialog.querySelectorAll("[data-go]")) btn.disabled = !files[at + Number(btn.dataset.go)];
  stage.innerHTML = '<span class="spinner-border" role="status" aria-label="Loading"></span>';
  tab.hidden = true; // (until it's known to be one the browser shows)
  let type, isPage;
  try {
    const { headers } = await api(it.src, { method: "HEAD", withHeaders: true });
    type = (headers.get("content-type") || "").split(";")[0].trim();
    isPage = headers.get("x-page") === "1"; // (sent as its text: see page())
  } catch (e) {
    if (ask === asked) say(e.status === 415 ? CANT : e.status === 404 ? "This file isn't on disk anymore." : e.message);
    return;
  }
  if (ask !== asked || !dialog.open) return; // (moved on, or closed, meanwhile)
  const src = `api${it.src}`;
  tab.href = src;
  tab.hidden = false;
  const kind = type.split("/")[0];
  if (type === "application/pdf") return pdf(src, it.name);
  if (isPage) return page(src, it.name, ask);
  if (kind === "text") return text(src, ask);
  if (kind === "image") {
    const img = document.createElement("img");
    img.alt = it.name;
    // In place of the spinner once it's in, as big as fits.
    img.addEventListener("load", () => ask === asked && stage.replaceChildren(img), { once: true });
    img.addEventListener("error", () => ask === asked && say("This browser can't show this picture."), { once: true });
    img.src = src;
    stage.focus({ preventScroll: true });
    return;
  }
  if (kind !== "video" && kind !== "audio") return say(CANT);
  const media = document.createElement(kind);
  media.controls = true;
  media.autoplay = true;
  if (kind === "video") {
    media.playsInline = true; // (on an iPhone: here, its own full screen a tap away)
    if (it.picture) media.poster = it.picture;
  }
  media.addEventListener("error", () => {
    if (ask === asked && media.error) say(`This browser can't play this ${kind === "video" ? "video" : "music"}.`);
  });
  media.src = src;
  if (kind === "video") stage.replaceChildren(media);
  else { // its picture over its player, or a note where it has none
    const music = document.createElement("div");
    music.className = "viewer-music";
    const note = '<i class="bi bi-music-note-beamed" aria-hidden="true"></i>';
    music.innerHTML = it.picture ? '<img alt="">' : note;
    if (it.picture) {
      music.firstElementChild.addEventListener("error", (ev) => { ev.target.outerHTML = note; }, { once: true });
      music.firstElementChild.src = it.picture;
    }
    music.append(media);
    stage.replaceChildren(music);
  }
  media.focus({ preventScroll: true }); // (Space plays and pauses it)
}

/** A PDF, in the browser's own viewer, where it has one that shows PDFs in a page: Chrome on Android
 * shows one only as a tab of its own (↗; in a page, it might save it to the device). */
function pdf(src, name) {
  if (!navigator.pdfViewerEnabled || /Android/i.test(navigator.userAgent)) {
    say("This browser shows a PDF in a tab of its own: ↗, above.");
    return;
  }
  stop();
  const el = document.createElement("iframe");
  el.className = "viewer-doc";
  el.title = name;
  el.src = src; // (not sandboxed: no browser shows a PDF in a sandbox)
  stage.replaceChildren(el);
}

/** A page as it looks (its first 4 MiB), on white, as pages expect. Its server sends it as its text,
 * never as a page: Chrome fetches what a page's links name to prerender, whatever its policy says,
 * sandboxed or not (Chrome 158 was seen to), from the browser's own address, around every proxy. So
 * it's put together here: read by the browser into a page that does nothing (DOMParser's: nothing in
 * it runs or is fetched), without what would fetch or run anything (UNSAFE), then copied into a
 * frame in which nothing runs (sandboxed: its scripts off), whose policy is dl-ui's own (pictures,
 * media and styles from dl-ui alone; those it names beside it, as it's in the download folder). */
async function page(src, name, ask) {
  const read = new AbortController();
  reading = read;
  let res, got;
  try {
    res = await fetch(src, { headers: { Range: `bytes=0-${PAGE_MAX - 1}` }, signal: read.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    got = await res.arrayBuffer();
  } catch (e) {
    if (ask === asked && e.name !== "AbortError") say(e.message);
    return;
  }
  if (ask !== asked || !dialog.open) return;
  reading = null;
  const data = new Uint8Array(got, 0, Math.min(got.byteLength, PAGE_MAX));
  const doc = new DOMParser().parseFromString(markup(data, got.byteLength > data.length || res.status === 206), "text/html");
  for (const el of doc.querySelectorAll(UNSAFE)) el.remove();
  for (const el of doc.querySelectorAll("[ping]")) el.removeAttribute("ping");
  const base = doc.createElement("base"); // (what it names beside it: from where it is)
  base.href = new URL(src, document.baseURI).href;
  doc.head.prepend(base);
  stop();
  const el = document.createElement("iframe");
  el.className = "viewer-doc viewer-page";
  el.title = name;
  el.sandbox = "allow-same-origin"; // (for dl-ui to fill it: nothing in it runs)
  // Its first, empty, page (it has no src to go to), filled; again if a browser puts another in its
  // place as it loads (Firefox did), but not one a link in it led to.
  const filled = new WeakSet();
  const fill = () => {
    const shown = el.contentDocument;
    if (!shown || shown.URL !== "about:blank" || filled.has(shown)) return;
    filled.add(shown);
    shown.replaceChild(shown.importNode(doc.documentElement, true), shown.documentElement);
  };
  el.addEventListener("load", fill);
  stage.replaceChildren(el);
  fill();
}

/** A page's markup, in the charset it says it's in (in its first KiB, as browsers look for it, or
 * by a byte order mark), else in UTF-8 if it reads as that, else as the web reads old text. */
function markup(data, cut) {
  const bom = [[[0xef, 0xbb, 0xbf], "utf-8"], [[0xff, 0xfe], "utf-16le"], [[0xfe, 0xff], "utf-16be"]];
  const marked = bom.find(([mark]) => mark.every((byte, i) => data[i] === byte))?.[1];
  const head = new TextDecoder("windows-1252").decode(data.subarray(0, 1024));
  const said = /<meta[^>]*charset\s*=\s*["']?\s*([\w.:-]+)/i.exec(head)?.[1];
  // (a character cut short at its end isn't a mistake: it's left out)
  for (const label of [marked, said].filter(Boolean)) {
    try {
      return new TextDecoder(label).decode(data, { stream: cut });
    } catch { /* one this browser doesn't know */ }
  }
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(data, { stream: cut });
  } catch {
    return new TextDecoder("windows-1252").decode(data);
  }
}

/** Text, as text: its first MiB (more is too much for a phone), in UTF-8 if it reads as that, else as
 * the web reads old text (Windows-1252). */
async function text(src, ask) {
  const read = new AbortController();
  reading = read;
  let res, got;
  try {
    res = await fetch(src, { headers: { Range: `bytes=0-${TEXT_MAX - 1}` }, signal: read.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    got = await res.arrayBuffer();
  } catch (e) {
    if (ask === asked && e.name !== "AbortError") say(e.message);
    return;
  }
  if (ask !== asked || !dialog.open) return;
  reading = null;
  const data = new Uint8Array(got, 0, Math.min(got.byteLength, TEXT_MAX)); // (all of it, if not in part)
  const total = (res.status === 206 && Number(res.headers.get("content-range")?.split("/")[1])) || got.byteLength;
  let words;
  try { // (a character cut short at its end isn't a mistake: it's left out)
    words = new TextDecoder("utf-8", { fatal: true }).decode(data, { stream: total > data.length });
  } catch {
    words = new TextDecoder("windows-1252").decode(data);
  }
  const el = document.createElement("pre");
  el.className = "viewer-text";
  el.tabIndex = 0; // (its keys scroll it)
  el.textContent = words;
  if (total > data.length) {
    const cut = document.createElement("span");
    cut.className = "viewer-cut";
    cut.textContent = `The first ${bytes(data.length)} of ${bytes(total)}.`;
    el.append(cut);
  }
  stage.replaceChildren(el);
  el.focus({ preventScroll: true });
}

dialog.querySelector(".btn-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-go]");
  if (btn) go(Number(btn.dataset.go));
});
dialog.addEventListener("keydown", (ev) => {
  ev.stopPropagation(); // (its keys: not the picker's under it)
  if (ev.altKey || ev.ctrlKey || ev.metaKey || !["ArrowLeft", "ArrowRight"].includes(ev.key)) return;
  ev.preventDefault(); // (not a video's own seeking)
  go(ev.key === "ArrowLeft" ? -1 : 1);
});
// A swipe sideways (one finger, not on a player's controls, at its bottom): the next or last file.
// Pinching still zooms.
let touch = null; // where the finger came down
stage.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch") return;
  if (touch) { // a second finger: a pinch, not a swipe
    touch = null;
    return;
  }
  const player = ev.target.closest("video, audio");
  if (player && ev.clientY > player.getBoundingClientRect().bottom - 64) return;
  touch = { id: ev.pointerId, x: ev.clientX, y: ev.clientY };
});
stage.addEventListener("pointerup", (ev) => {
  if (ev.pointerId !== touch?.id) return;
  const [dx, dy] = [ev.clientX - touch.x, ev.clientY - touch.y];
  touch = null;
  if (Math.abs(dx) > 50 && Math.abs(dx) > 2 * Math.abs(dy)) go(dx < 0 ? 1 : -1);
});
stage.addEventListener("pointercancel", () => { touch = null; });
dialog.addEventListener("close", () => {
  asked++; // (what's on its way is no longer wanted)
  stop();
  stage.replaceChildren();
  const [last, done] = [files[at], closed];
  files = [];
  closed = null;
  if (last) done?.(last);
});
