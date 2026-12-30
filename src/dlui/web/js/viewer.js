// Showing a downloaded file, over the file picker or the download folder, as the browser does it: a
// video or music in its own player (one still being downloaded, as it comes), a picture as big as
// fits, a PDF in the browser's own viewer, a page as it looks (its scripts off, nothing of
// elsewhere's fetched), text as text; nothing of dl-ui's own but the frame. The files before and
// after it, as shown there, come with ←/→, a swipe sideways, or the arrows at its sides (where
// there's a mouse). ✕, Esc and back close it, to where it was opened. What each file is, its server
// says (a HEAD request): one that's none of these says so, as does one this browser can't play or
// show. ↗ opens one it can show in a tab of its own (to zoom into a picture, say; a page, as its
// text). 🗑 (or Delete) moves it to the trash, where it can be: the next one is shown, and Undo puts
// it back, where it was.

import { opened } from "./back.js";
import { $, api, bytes, deletes, toast, trashed } from "./util.js";

const dialog = $("#viewer");
const stage = dialog.querySelector(".viewer-stage");
const tab = dialog.querySelector(".viewer-open"); // ↗
const bin = dialog.querySelector(".viewer-delete"); // 🗑
const CANT = "This file cannot be previewed here.";
const TEXT_MAX = 1 << 20; // of a text file: its first MiB
const PAGE_MAX = 4 << 20; // of a page: its first 4 MiB
// What a page holds that would fetch or run anything but pictures, media and styles (which dl-ui's
// own policy keeps to dl-ui): left out of it as it's shown.
const UNSAFE = "link, meta, base, script, iframe, frame, frameset, object, embed, applet, portal, fencedframe";
const XLINK = "http://www.w3.org/1999/xlink"; // (an SVG link's older href)

/** Whether a link (as a page has it, from where it is) leads to dl-ui itself. */
function sameSite(href, from) {
  try {
    return new URL(href, from).origin === location.origin;
  } catch {
    return false;
  }
}
let files = []; // the files to go through, as shown: {name, src (its address in the API), picture, partial, stays}
let at = 0; // the one shown
let asked = 0; // the file asked for last: an answer to an earlier one that comes later is old
let closed = null; // called with the file shown last, as it closes
let reading = null; // a page's or text's fetch, under way (firstBytes)
let changed = null; // called as a file is moved to the trash, or put back: null, where none can be
let deleting = false;

/** Show ``list[start]`` and go through ``list`` in its order; ``onClose(file)`` once it's closed,
 * with the file shown last. ``onChange``: the files can be moved to the trash (each by its address,
 * DELETE), and it's called as one is (or is put back). */
export function openViewer(list, start, onClose, onChange = null) {
  files = list;
  closed = onClose;
  changed = onChange;
  bin.hidden = !changed;
  if (!dialog.open) {
    dialog.showModal();
    opened(dialog);
    pans(); // (the page zoomed in already)
  }
  show(start);
}

/** The file shown, moved to the trash: the one after it shown (or before it, if it was the last),
 * else the viewer closes; Undo puts it back, and shows it again, where it was, if it's still open
 * over the same files. */
async function remove() {
  const it = files[at];
  if (!changed || deleting || !it || it.stays) return;
  const [list, where, told] = [files, at, changed];
  deleting = bin.disabled = true;
  let entry;
  try {
    entry = await api(it.src, { method: "DELETE" });
  } catch (e) {
    toast(e);
    return;
  } finally {
    deleting = bin.disabled = false;
  }
  const shown = files[at]; // (gone on to another meanwhile: it stays)
  list.splice(list.indexOf(it), 1);
  told();
  if (files === list) { // (still shown)
    if (!list.length) dialog.close();
    else if (shown === it) show(Math.min(where, list.length - 1));
    else {
      at = list.indexOf(shown);
      place();
    }
  }
  trashed(it.name, async () => {
    try {
      await api(`/trash/${entry.id}/restore`, { method: "POST" });
    } catch (e) {
      toast(e);
      return;
    }
    told();
    if (files !== list || !dialog.open) return;
    list.splice(Math.min(where, list.length), 0, it);
    show(list.indexOf(it));
  });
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

/** Where the file shown is among them ("3 / 12"), and the arrows to those before and after it. */
function place() {
  dialog.querySelector(".viewer-at").textContent = files.length > 1 ? `${at + 1} / ${files.length}` : "";
  for (const btn of dialog.querySelectorAll("[data-go]")) btn.disabled = !files[at + Number(btn.dataset.go)];
}

/** How much of a file is there, as its server says; whether that's all of it (``done``), or it's still being
 * downloaded; and then how big it's to be (``whole``), where its end is there already, and whether it doesn't
 * play without that (``needs``). */
const isAs = (headers) => ({
  there: Number(headers.get("content-length")),
  done: !(headers.get("cache-control") || "").includes("no-store"),
  whole: Number(headers.get("x-whole")),
  needs: headers.get("x-end") === "needed",
});

async function show(n) {
  at = n;
  const it = files[at];
  const ask = ++asked;
  stop();
  $("#viewer-name").textContent = it.partial ? `${it.name} · Downloading` : it.name; // (as far as it's there)
  bin.hidden = !changed || it.stays; // (one that can't be moved to the trash)
  place();
  stage.innerHTML = '<span class="spinner-border" role="status" aria-label="Loading"></span>';
  tab.hidden = true; // (until it's known to be one the browser shows)
  let type, isPage, now;
  try {
    const { headers } = await api(it.src, { method: "HEAD", withHeaders: true });
    type = (headers.get("content-type") || "").split(";")[0].trim();
    now = isAs(headers);
    isPage = headers.get("x-page") === "1"; // (sent as its text: see page())
  } catch (e) {
    const gone = it.partial ? "Nothing is downloaded yet." : "This file is no longer on disk.";
    if (e.unreachable) setTimeout(() => ask === asked && dialog.open && show(n), 3000); // (the banner says so; till then, it's loading)
    else if (ask === asked) say(e.status === 415 ? CANT : e.status === 404 ? gone : e.message);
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
    img.addEventListener("error", () => ask === asked && say("This browser cannot display this image."), { once: true });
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
  const cant = () => say(`This browser cannot play this ${kind === "video" ? "video" : "music"}.`);
  if (!now.done && now.there) asItComes(media, it, now, ask, cant);
  else {
    media.addEventListener("error", () => { if (ask === asked && media.error) cant(); });
    media.src = src;
  }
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

/** Play a video or music that's still being downloaded. Where its end is there already, as all of it: its server
 * sends the rest as it comes, and turns down what's further on (jumped to: an error). Else as it ``was`` as it was
 * opened, with so many bytes (a browser gives up on a file that's another size from one part it asks for to the
 * next). Where it stops (it's over, or an error: each browser has its own), it's opened again, as it is by then:
 * where it was, once there's more; jumped past what was there, there if it has come since, else where it was.
 * ``cant``: said of one that doesn't play. */
function asItComes(media, it, was, ask, cant) {
  let loaded = false;
  let at = 0; // how far it has played
  let to = null; // where it's to play from, and doesn't yet: jumped to, or opened again at
  let newest = false; // (that, as big as it is by now)
  let plays = true; // (not: paused, by hand)
  let paused = null; // where it was, last
  let more = 1; // (seconds of it to go on with: twice as many each time it has to wait)
  let whole = 0; // how big it's to be, once that's known
  let asking = false, opening = false;
  const isOver = () => media.ended || media.error;
  const size = (is) => (!is.done && is.whole) || is.there;
  const open = (now, from, anew = true) => {
    [was, to, newest] = [now, from, anew];
    media.autoplay = plays;
    media.defaultPlaybackRate = media.playbackRate; // (kept, as it loads)
    media.src = tab.href = `api${it.src}?size=${size(was)}`;
    if (from) media.currentTime = from;
    opening = from > 0; // (it jumps there by itself, then)
    if (plays) media.play().catch(() => {}); // (by autoplay alone, not till it's sure to play to its end with no wait)
  };
  /** It's over, and it's as it's ``now``: on it goes, if it can. Whether that's that. */
  const goOn = (now, waited) => {
    if (!now.there) return false; // (begun again)
    whole ||= was.whole || now.whole;
    if (now.there < whole) now.done = false; // (left as it is: its download is paused, say)
    const jumped = to !== null && Math.abs(to - at) > 0.5;
    if (was.done || (media.ended && (now.done ? now.there === size(was) : was.whole && !jumped))) { // its own end
      if (media.error) cant();
      return true;
    }
    const less = was.whole && !now.whole && !now.done; // (its end isn't there anymore: as far as it's there, then)
    if (less && was.needs) return false;
    if (jumped || less) { // past what was there, it may be
      const come = waited || less || (!was.whole && now.there !== was.there);
      open(now, jumped && (now.done || (come && !newest)) ? to : at);
      return true;
    }
    if (was.whole && !waited) was.there = now.there; // (as it stopped)
    const come = now.there - was.there;
    if (!now.done && come >= 0 && come < (more * was.there) / Math.max(at, 1)) return false;
    if (waited || to !== null) more *= 2; // (or it got no further, opened again)
    open(now, at);
    return true;
  };
  const over = async () => {
    if (asking || ask !== asked) return;
    if (!loaded) return cant(); // (its index comes last, say: not till it's all there)
    asking = true;
    for (let waited = false; ; waited = true) {
      try {
        const { headers } = await api(it.src, { method: "HEAD", withHeaders: true });
        if (ask !== asked) return;
        if (!isOver() || goOn(isAs(headers), waited)) break; // (or jumped back)
      } catch { /* its download paused, say, or out of reach: it may be there again */ }
      await new Promise((then) => setTimeout(then, 1000));
      if (ask !== asked) return;
    }
    asking = false;
  };
  media.addEventListener("loadedmetadata", () => { loaded = true; });
  media.addEventListener("play", () => { plays = true; });
  media.addEventListener("pause", () => { if (!isOver()) [plays, paused] = [false, media.currentTime]; });
  media.addEventListener("seeking", () => {
    const own = opening && Math.abs(media.currentTime - to) < 0.5;
    opening = false;
    if (own) return;
    const again = asking && !media.error && !media.paused; // (▶, as it waits: a browser would start it over)
    [to, newest] = [again ? at : media.currentTime, false];
    if (again || media.error) open(was, to, false); // (with an error, it takes no jump)
    else if (asking && plays) media.play(); // (it had stopped, as at its end)
  });
  media.addEventListener("timeupdate", () => {
    if (media.seeking || media.ended) return; // (Firefox plays on what it has, after an error)
    if (to === null || media.currentTime > to + 0.2) [at, to] = [media.currentTime, null];
  });
  // (paused, it says no more than that it's there; that this is its end, it knows a moment later)
  media.addEventListener("seeked", () => setTimeout(() => { if (media.ended) over(); }, 100));
  media.addEventListener("ended", () => {
    plays ||= paused === media.currentTime; // (Safari says it's paused before it says that it's over)
    over();
  });
  media.addEventListener("error", over);
  open(was, 0);
}

/** A PDF, in the browser's own viewer, where it has one that shows PDFs in a page: Chrome on Android
 * shows one only as a tab of its own (↗; in a page, it might save it to the device). */
function pdf(src, name) {
  if (!navigator.pdfViewerEnabled || /Android/i.test(navigator.userAgent)) {
    say("This browser opens PDFs in a new tab: use ↗ above.");
    return;
  }
  stop();
  const el = document.createElement("iframe");
  el.className = "viewer-doc";
  el.title = name;
  el.src = src; // (not sandboxed: no browser shows a PDF in a sandbox)
  stage.replaceChildren(el);
}

/** A file's first ``max`` bytes (a page's or text's), asked for in part: ``data``, and the answer and
 * all it got; null if they're not to be shown (another file asked for, or the viewer closed), or there
 * are none (it says why). */
async function firstBytes(src, max, ask) {
  const read = new AbortController();
  reading = read;
  let res, got;
  try {
    res = await fetch(src, { headers: { Range: `bytes=0-${max - 1}` }, signal: read.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    got = await res.arrayBuffer();
  } catch (e) {
    if (ask === asked && e.name !== "AbortError") say(e.message);
    return null;
  }
  if (ask !== asked || !dialog.open) return null;
  reading = null;
  if (!got.byteLength) {
    say("Empty file");
    return null;
  }
  return { res, got, data: new Uint8Array(got, 0, Math.min(got.byteLength, max)) };
}

/** A page as it looks (its first 4 MiB), on white, as pages expect. Its server sends it as its text,
 * never as a page: Chrome fetches what a page's links name to prerender, whatever its policy says,
 * sandboxed or not (Chrome 158 was seen to), from the browser's own address, around every proxy. So
 * it's put together here: read by the browser into a page that does nothing (DOMParser's: nothing in
 * it runs or is fetched), without what would fetch or run anything (UNSAFE), then copied into a
 * frame in which nothing runs (sandboxed: its scripts off), whose policy is dl-ui's own (pictures,
 * media and styles from dl-ui alone; those it names beside it, as it's in the download folder). */
async function page(src, name, ask) {
  const read = await firstBytes(src, PAGE_MAX, ask);
  if (!read) return;
  const { res, got, data } = read;
  const doc = new DOMParser().parseFromString(markup(data, got.byteLength > data.length || res.status === 206), "text/html");
  for (const el of doc.querySelectorAll(UNSAFE)) el.remove();
  for (const el of doc.querySelectorAll("[ping]")) el.removeAttribute("ping");
  const base = doc.createElement("base"); // (what it names beside it: from where it is)
  base.href = new URL(src, document.baseURI).href;
  doc.head.prepend(base);
  // Links to other sites go nowhere: a click can't leave the frame (dl-ui's policy), but one
  // opened in a new tab (Ctrl, or the middle button) would, from your address, around every
  // proxy. Where it led is said as the pointer is on it.
  for (const el of doc.querySelectorAll("a, area")) {
    for (const ns of [null, XLINK]) {
      const href = ns ? el.getAttributeNS(ns, "href") : el.getAttribute("href");
      if (href === null || sameSite(href, base.href)) continue;
      if (!el.hasAttribute("title")) el.setAttribute("title", href);
      if (ns) el.removeAttributeNS(ns, "href");
      else el.removeAttribute("href");
    }
  }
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
    shown.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        dialog.close();
        return;
      }
      if (deletes(ev) && changed) {
        ev.preventDefault();
        if (!ev.repeat) remove();
        return;
      }
      if (ev.altKey || ev.ctrlKey || ev.metaKey || !["ArrowLeft", "ArrowRight"].includes(ev.key)) return;
      const canScrollX = shown.documentElement.scrollWidth > shown.documentElement.clientWidth + 1;
      if (!ev.shiftKey && canScrollX) return;
      ev.preventDefault();
      go(ev.key === "ArrowLeft" ? -1 : 1);
    });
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
  const read = await firstBytes(src, TEXT_MAX, ask);
  if (!read) return;
  const { res, got, data } = read; // (all of it, if not in part)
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
    cut.textContent = `Showing the first ${bytes(data.length)} of ${bytes(total)}.`;
    el.append(cut);
  }
  stage.replaceChildren(el);
  el.focus({ preventScroll: true });
}

dialog.querySelector(".btn-close").addEventListener("click", () => dialog.close());
bin.addEventListener("click", remove);
dialog.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-go]");
  if (btn) go(Number(btn.dataset.go));
});
dialog.addEventListener("keydown", (ev) => {
  ev.stopPropagation(); // (its keys: not the picker's under it)
  if (deletes(ev) && changed) {
    ev.preventDefault();
    if (!ev.repeat) remove(); // (one a press: held down, it doesn't empty the folder)
    return;
  }
  if (ev.altKey || ev.ctrlKey || ev.metaKey || !["ArrowLeft", "ArrowRight"].includes(ev.key)) return;
  const dir = ev.key === "ArrowLeft" ? -1 : 1;
  if (ev.shiftKey) { // Shift+←/→: always switch files
    ev.preventDefault();
    go(dir);
    return;
  }
  const media = stage.querySelector("video, audio");
  if (media) { // ←/→ seeks video/audio; never switches files
    if (ev.target === media) return; // let the browser's player seek natively
    ev.preventDefault();
    const end = Number.isFinite(media.duration) ? media.duration : Infinity;
    media.currentTime = Math.max(0, Math.min(end, media.currentTime + dir * 5));
    return;
  }
  if (stage.querySelector(".viewer-doc:not(.viewer-page)")) return; // PDF: let native viewer paginate
  ev.preventDefault();
  go(dir);
});
// A swipe sideways (one finger, not zoomed in, not on a player's controls, at its bottom): the next
// or last file. Pinching still zooms.
let touch = null; // where the finger came down
const zoomed = () => (window.visualViewport?.scale ?? 1) > 1.05;
stage.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch" || zoomed()) return;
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
  if (!zoomed() && Math.abs(dx) > 50 && Math.abs(dx) > 2 * Math.abs(dy)) go(dx < 0 ? 1 : -1);
});
stage.addEventListener("pointercancel", () => { touch = null; });
// Zoomed in, a finger pans what's shown, as the browser does it; else one finger is the viewer's,
// for the swipes above, and the browser takes pinches alone (touch-action: see app.css).
const pans = () => dialog.classList.toggle("zoomed", zoomed());
window.visualViewport?.addEventListener("resize", pans);
dialog.addEventListener("close", () => {
  asked++; // (what's on its way is no longer wanted)
  stop();
  stage.replaceChildren();
  const [last, done] = [files[at], closed];
  files = [];
  closed = changed = null;
  if (last) done?.(last);
});
