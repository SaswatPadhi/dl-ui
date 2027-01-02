// Unified file viewer, over any file window (files.js): a video or music in the browser's own player
// (one still being downloaded, as it comes), a remote video streamed or previewed by its clips, a
// picture as big as fits, a PDF, a page as it looks (scripts off, nothing external fetched), text as
// text, or a file's kind icon (with why an archive couldn't be opened). Compact properties sit below
// (name, folder, details, date, camera EXIF, trash expiry, status, duplicates) with contextual footer
// actions (Queue/Unqueue, Download now, Restore, Ignore; Trash/Purge pinned right). Fullscreen (⛶ / F,
// or swipe down/up on a phone) hides the properties and footer without restarting playback.

import { opened } from "./back.js";
import { dotsOf } from "./clips.js";
import { openDupes } from "./dupes.js";
import { baseName, clips, noPreview, tiles } from "./files.js";
import { copiesOf } from "./layers.js";
import { $, api, bytes, day, deletes, duration, esc, format, toast, trashed } from "./util.js";

const dialog = $("#viewer");
const title = $("#viewer-name");
const atEl = dialog.querySelector(".viewer-at");
const fsBtn = dialog.querySelector(".viewer-fs");
const tab = dialog.querySelector(".viewer-open"); // ↗
const stage = dialog.querySelector(".about-stage");
const peek = dialog.querySelector(".viewer-peek");
const facts = dialog.querySelector(".about-props");
const footEl = dialog.querySelector(".about-foot");
const queueBtn = $("#viewer-queue");
const nowBtn = $("#viewer-now");
const restoreBtn = $("#viewer-restore");
const ignoreBtn = $("#viewer-ignore");
const trashBtn = $("#viewer-trash");

const CANT = "This file cannot be previewed here.";
const TEXT_MAX = 1 << 20; // of a text file: its first MiB
const PAGE_MAX = 4 << 20; // of a page: its first 4 MiB
// What a page holds that would fetch or run anything but pictures, media and styles (which dl-ui's
// own policy keeps to dl-ui): left out of it as it's shown.
const UNSAFE = "link, meta, base, script, iframe, frame, frameset, object, embed, applet, portal, fencedframe";
const XLINK = "http://www.w3.org/1999/xlink"; // (an SVG link's older href)

// A file's kind, by its name's extension: its word and its icon (as Downloads' for the same kinds); a few
// formats by their own names
const KINDS = [
  ["video", "bi-file-earmark-play", "mp4 m4v mov mkv mk3d webm avi wmv flv mpg mpeg ts m2ts mts 3gp ogv"],
  ["audio", "bi-file-earmark-music", "mp3 m4a m4b aac flac wav ogg oga opus wma aif aiff mka weba"],
  ["picture", "bi-file-earmark-image", "jpg jpeg png gif webp avif heic heif bmp tif tiff svg jxl"],
  ["archive", "bi-file-earmark-zip", "zip 7z rar tar gz tgz bz2 xz zst cbz cbr cb7 cbt iso"],
  ["document", "bi-file-earmark-pdf", "pdf"],
  ["text", "bi-file-earmark-text", "txt md nfo srt vtt ass ssa log csv json xml yml yaml"],
  ["page", "bi-file-earmark-richtext", "html htm mhtml"],
];
const NAMES = { __proto__: null, jpg: "JPEG", tif: "TIFF", htm: "HTML", "7z": "7-Zip", gz: "Gzip", md: "Markdown", txt: "Plain", tar: "Tar",
  webm: "WebM", opus: "Opus" };
const OWN = {
  __proto__: null, // (an extension may be the name of what every object has: "constructor")
  doc: ["Word document", "bi-file-earmark-word"], docx: ["Word document", "bi-file-earmark-word"],
  xls: ["Excel spreadsheet", "bi-file-earmark-excel"], xlsx: ["Excel spreadsheet", "bi-file-earmark-excel"],
  ppt: ["PowerPoint presentation", "bi-file-earmark-ppt"], pptx: ["PowerPoint presentation", "bi-file-earmark-ppt"],
  epub: ["EPUB book", "bi-book"],
};

// Media types to check with the browser (canPlayType), by file extension. QuickTime files are checked as MP4,
// which they mostly are, and the server sends them as MP4 too (queue/streams.py).
const PLAYED = {
  __proto__: null,
  mp4: "video/mp4", m4v: "video/mp4", mov: "video/mp4", webm: "video/webm", mkv: "video/x-matroska",
  ogv: "video/ogg", "3gp": "video/3gpp", flv: "video/x-flv", avi: "video/x-msvideo", wmv: "video/x-ms-wmv",
};
const tester = document.createElement("video");
const plays = (ext) => !PLAYED[ext] || tester.canPlayType(PLAYED[ext]) !== "";

/** Which part of an archive in parts a file is, by its name, as the server tells them (media/unpack.py). */
function partOf(name) {
  let found;
  if ((found = /\.part(\d+)\.(rar|cbr)$/i.exec(name))) return [found[2], Number(found[1])];
  if ((found = /\.(zip|cbz|7z|cb7|rar|cbr|tar|cbt)\.(\d{3,})$/i.exec(name))) return [found[1], Number(found[2])];
  if ((found = /\.r(\d\d)$/i.exec(name))) return ["rar", Number(found[1]) + 2];
  if ((found = /\.z(\d\d)$/i.exec(name))) return ["zip", Number(found[1])];
  return null;
}

/** [what a file is ("MP4 video", "Part 2 of a RAR archive"), its icon], by its name. */
export function kindOf(name) {
  const part = partOf(name);
  if (part) return [`Part ${part[1]} of a ${kindOf(`.${part[0]}`)[0]}`, "bi-file-earmark-zip"];
  const ext = /\.([a-z0-9]+)$/i.exec(name)?.[1].toLowerCase() || "";
  if (OWN[ext]) return OWN[ext];
  const [word, icon] = KINDS.find(([, , exts]) => exts.split(" ").includes(ext)) || ["file", "bi-file-earmark"];
  const said = NAMES[ext] || ext.toUpperCase();
  return [said ? `${said} ${word}` : "File", icon];
}

const capital = (word) => word.charAt(0).toUpperCase() + word.slice(1);

function typeOf(it) {
  if (it.kind !== "video" && it.kind !== "audio") return kindOf(it.name);
  const icon = it.kind === "audio" ? "bi-file-earmark-music" : "bi-file-earmark-play";
  return [it.ext ? `${NAMES[it.ext] || it.ext.toUpperCase()} ${it.kind}` : capital(it.kind), icon];
}

/** Whether a link (as a page has it, from where it is) leads to dl-ui itself. */
function sameSite(href, from) {
  try {
    return new URL(href, from).origin === location.origin;
  } catch {
    return false;
  }
}

/** When, as a day and its time ("Jul 2, 2026, 4:20 PM"); a day alone, as such (a time without zone is UTC). */
function dated(iso) {
  if (!iso || iso.length === 10) return day(iso);
  const date = new Date(/(?:Z|[+-]\d\d:?\d\d)$/i.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(date.getTime()) ? "" : format(date, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** When a picture was taken, as its camera's clock said (no time zone: as it is). */
function taken(iso) {
  const [y, mo, d, h, mi] = String(iso).split(/\D/).map(Number);
  const date = new Date(y, mo - 1, d, h, mi);
  return Number.isNaN(date.getTime()) ? "" : format(date, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** "ƒ/1.7 · 1/640 s · ISO 45", of what it says of its exposure. */
function exposure({ aperture, shutter, iso }) {
  const time = shutter >= 1 ? `${+shutter.toFixed(1)} s` : shutter > 0 ? `1/${Math.round(1 / shutter)} s` : "";
  return [aperture && `ƒ/${aperture}`, time, iso && `ISO ${iso}`].filter(Boolean).join(" · ");
}

/** "36.62° N, 121.90° W". */
const place = ([lat, lon]) => `${Math.abs(lat).toFixed(2)}° ${lat < 0 ? "S" : "N"}, ${Math.abs(lon).toFixed(2)}° ${lon < 0 ? "W" : "E"}`;

// --- state ---------------------------------------------------------------------------------------

let win = null; // the Files window it's over (null in direct-array mode)
let list = []; // idx numbers (window mode) or descriptor objects (direct-array mode)
const snaps = new Map(); // idx -> last known entry snapshot (keeps an unqueued item alive in Dupes)
let at = 0; // current position in list
let asked = 0; // increments on each navigation/close so stale async responses are ignored
let closed = null; // direct-array onClose callback
let changed = null; // direct-array onChange callback
let reading = null; // AbortController for firstBytes()
let learning = null; // AbortController for aboutOf()
let streaming = null; // {idx, url, finding, video, again}
let busy = false; // action in flight (trash/restore/ignore/queue)
let isFullscreen = false;
let peekTimer = null;
const nowAsked = new Set(); // idxs already triggered with Download now
const known = new Map(); // idx -> merged {width, height, taken, camera, lens, aperture, shutter, iso, place}
const aboutAsked = new Set(); // idxs whose aboutOf() was already fetched

/** Current item (fresh from window if present, else its snapshot; or the direct descriptor). */
function entryOf(i = at) {
  const ref = list[i];
  if (ref == null) return null;
  if (!win) return ref;
  const fresh = win.entry(ref);
  if (fresh) {
    snaps.set(ref, fresh);
    return fresh;
  }
  return snaps.get(ref) ?? null;
}

const idOf = (it) => (win ? it.idx : it);
const isLocal = (it) => (win ? win.local(it) : Boolean(it.src));
const srcOf = (it) => (win ? win.src(it) : it.src);
const picOf = (it) => (win ? (it.thumb ? win.picture(it) : null) : it.picture || null);
const isPartial = (it) => (win ? win.partial(it) : Boolean(it.partial));

/** Open the unified viewer. Accepts either ``(win, idxs, start)`` for a Files window, or
 * ``(items, start, onClose, onChange)`` for a plain list of file descriptors. */
export function openViewer(source, startOrIdxs, onCloseOrStart = null, onChange = null) {
  nowAsked.clear();
  known.clear();
  aboutAsked.clear();
  snaps.clear();
  if (Array.isArray(source)) {
    win = null;
    list = source;
    at = startOrIdxs;
    closed = onCloseOrStart;
    changed = onChange;
  } else {
    win = source;
    list = [...startOrIdxs];
    for (const idx of list) {
      const it = win.entry(idx);
      if (it) snaps.set(idx, it);
    }
    at = onCloseOrStart ?? 0;
    closed = null;
    changed = null;
  }
  setFullscreen(false, false); // always open with properties visible
  if (!dialog.open) {
    dialog.showModal();
    opened(dialog);
    pans();
  }
  show(at);
}

/** Close it, if it's open. */
export function closeViewer() {
  if (dialog.open) dialog.close();
}

function go(step) {
  if (at + step >= 0 && at + step < list.length) show(at + step);
}

// --- fullscreen & swipe-up peek hint -------------------------------------------------------------

function flashPeek(on) {
  clearTimeout(peekTimer);
  const touchy = window.matchMedia("(max-width: 575.98px), (pointer: coarse)").matches;
  if (!on || !touchy) {
    peek.classList.remove("visible");
    return;
  }
  peek.classList.add("visible");
  peekTimer = setTimeout(() => peek.classList.remove("visible"), 2000);
}

function setFullscreen(on, announce = true) {
  const was = isFullscreen;
  isFullscreen = on;
  dialog.classList.toggle("fullscreen", on);
  if (on) dialog.dataset.bsTheme = "dark";
  else dialog.removeAttribute("data-bs-theme");
  fsBtn.firstElementChild.className = `bi ${on ? "bi-fullscreen-exit" : "bi-arrows-fullscreen"}`;
  fsBtn.title = on ? "Exit fullscreen (F)" : "Fullscreen (F)";
  fsBtn.setAttribute("aria-label", on ? "Exit fullscreen" : "Fullscreen");
  if (announce && on && !was) flashPeek(true);
  else if (!on) flashPeek(false);
}

// --- media cleanup -------------------------------------------------------------------------------

function stopMedia() {
  reading?.abort();
  reading = null;
  for (const media of stage.querySelectorAll("video, audio")) {
    media.pause();
    media.removeAttribute("src");
    media.load();
  }
}

function spin(on) {
  stage.querySelector(".about-spin")?.remove();
  if (on) stage.querySelector(".pic")?.insertAdjacentHTML("beforeend",
    '<span class="about-spin spinner-border spinner-border-sm" aria-hidden="true"></span>');
}

function stopStream(back = false) {
  const one = streaming;
  streaming = null;
  if (!one) return;
  one.finding.abort();
  spin(false);
  if (one.video) {
    one.video.removeAttribute("src");
    one.video.load();
    one.video.remove();
    stage.classList.remove("streaming");
  }
  if (back && stage.querySelector(".clip-dots")) clips.show(stage);
}

function stopAll() {
  stopStream();
  stopMedia();
  if (clips.tile() === stage) clips.stop();
}

function stagePic() {
  let pic = stage.querySelector(".pic");
  if (!pic) {
    stage.innerHTML = '<span class="pic"></span>';
    pic = stage.querySelector(".pic");
  }
  return pic;
}

function say(text) {
  stopAll();
  stage.classList.remove("compact-audio", "doc-stage", "streaming");
  stage.classList.add("plain");
  const el = document.createElement("div");
  el.className = "viewer-say";
  el.textContent = text;
  stagePic().replaceChildren(el);
}

function placeNav() {
  atEl.textContent = list.length > 1 ? `${at + 1} / ${list.length}` : "";
  for (const btn of dialog.querySelectorAll("[data-go]")) {
    const to = at + Number(btn.dataset.go);
    btn.disabled = to < 0 || to >= list.length;
  }
}

/** Merge extra metadata (dimensions or EXIF) for ``it`` and redraw properties if still shown. */
function remember(it, extra) {
  if (!extra || typeof extra !== "object") return;
  const key = idOf(it);
  known.set(key, { ...known.get(key), ...extra });
  const cur = entryOf();
  if (cur && idOf(cur) === key) tell(cur);
}

// --- showing a file ------------------------------------------------------------------------------

const isAs = (headers) => ({
  there: Number(headers.get("content-length")),
  done: !(headers.get("cache-control") || "").includes("no-store"),
  whole: Number(headers.get("x-whole")),
  needs: headers.get("x-end") === "needed",
});

async function show(n) {
  at = n;
  const it = entryOf();
  if (!it) return;
  const ask = ++asked;
  stopAll();
  const partial = isPartial(it);
  const name = baseName(it.name);
  title.textContent = partial && isLocal(it) ? `${name} · Downloading` : name;
  placeNav();
  tab.hidden = true;
  stage.classList.remove("plain", "compact-audio", "doc-stage", "streaming");
  tell(it);
  foot(it);
  learn(it);

  if (!isLocal(it)) {
    const url = streamed(it);
    drawRemote(it, Boolean(url));
    if (url) stream(it, url);
    return;
  }

  stage.innerHTML = '<span class="pic"><span class="spinner-border text-light" role="status" aria-label="Loading"></span></span>';
  const itemSrc = srcOf(it);
  let type, isPage, now;
  try {
    const { headers } = await api(itemSrc, { method: "HEAD", withHeaders: true });
    type = (headers.get("content-type") || "").split(";")[0].trim();
    now = isAs(headers);
    isPage = headers.get("x-page") === "1";
  } catch (e) {
    const gone = partial ? "Nothing is downloaded yet." : "This file is no longer on disk.";
    if (e.unreachable) setTimeout(() => ask === asked && dialog.open && show(n), 3000);
    else if (ask === asked) say(e.status === 415 ? CANT : e.status === 404 ? gone : e.message);
    return;
  }
  if (ask !== asked || !dialog.open) return;
  const src = `api${itemSrc}`;
  tab.href = src;
  tab.hidden = false;
  const kind = type.split("/")[0];
  if (type === "application/pdf") return pdf(src, name);
  if (isPage) return page(src, name, ask);
  if (kind === "text") return text(src, ask);
  if (kind === "image") {
    const img = document.createElement("img");
    img.alt = name;
    img.addEventListener("load", () => {
      if (ask !== asked) return;
      stagePic().replaceChildren(img);
      if (img.naturalWidth && img.naturalHeight && !known.get(idOf(it))?.width) {
        remember(it, { width: img.naturalWidth, height: img.naturalHeight });
      }
    }, { once: true });
    img.addEventListener("error", () => ask === asked && say("This browser cannot display this image."), { once: true });
    img.src = src;
    stage.focus({ preventScroll: true });
    return;
  }
  if (kind !== "video" && kind !== "audio") return say(CANT);
  const media = document.createElement(kind);
  media.controls = true;
  media.autoplay = true;
  const poster = picOf(it);
  if (kind === "video") {
    media.playsInline = true;
    if (poster) media.poster = poster;
    media.addEventListener("loadedmetadata", () => {
      if (ask === asked && media.videoWidth && media.videoHeight) {
        remember(it, { width: media.videoWidth, height: media.videoHeight });
      }
    });
  }
  const cant = () => say(`This browser cannot play this ${kind === "video" ? "video" : "music"}.`);
  if (!now.done && now.there) asItComes(media, itemSrc, now, ask, cant);
  else {
    media.addEventListener("error", () => { if (ask === asked && media.error) cant(); });
    media.src = src;
  }
  if (kind === "video") {
    stagePic().replaceChildren(media);
  } else {
    stage.classList.add("compact-audio");
    const music = document.createElement("div");
    music.className = "viewer-music";
    const note = '<i class="bi bi-music-note-beamed" aria-hidden="true"></i>';
    music.innerHTML = poster ? '<img alt="">' : note;
    if (poster) {
      music.firstElementChild.addEventListener("error", (ev) => { ev.target.outerHTML = note; }, { once: true });
      music.firstElementChild.src = poster;
    }
    music.append(media);
    stagePic().replaceChildren(music);
  }
  media.focus({ preventScroll: true });
}

// --- remote previews (clips, thumbnail, stream) --------------------------------------------------

function drawRemote(it, cutOnly = false) {
  const src = picOf(it);
  const video = Boolean(win && !noPreview(it));
  const why = win?.why?.(it);
  const icon = `<i class="bi ${video ? "bi-film" : typeOf(it)[1]}" aria-hidden="true"></i>`;
  if (win) stage.dataset.idx = it.idx;
  stage.classList.toggle("plain", !src && !video);
  stage.innerHTML = `<span class="pic">${src ? `<img src="${src}" alt="">`
    : why ? `<span class="about-cant">${icon}<span class="about-why">Cannot open: ${esc(why)}</span></span>`
      : icon}</span>${video ? dotsOf(it) : ""}`;
  if (video) clips.show(stage, -1, cutOnly);
}

function streamed(it) {
  const url = it.stream && win?.streamOf?.(it);
  if (!url) return null;
  const ext = it.kind ? "" : /\.([a-z0-9]+)$/i.exec(it.name)?.[1].toLowerCase() || "";
  if (plays(ext)) return url;
  toast(`Cannot stream: this browser does not support ${kindOf(`.${ext}`)[0]}`);
  return null;
}

function stream(it, url) {
  const one = (streaming = { idx: it.idx, url, finding: new AbortController(), video: null, again: false });
  spin(true);
  findStream(one).then((said) => {
    if (!said) return;
    if (plays(said.ext)) return playStream(one);
    stopStream(true);
    toast(`Cannot stream: this browser does not support ${kindOf(`.${said.ext}`)[0]}`);
  });
}

async function findStream(one) {
  try {
    const said = await api(one.url, { method: "POST", signal: one.finding.signal });
    return streaming === one ? said : null;
  } catch (e) {
    if (e.name === "AbortError" || streaming !== one) return null;
    stopStream(true);
    toast(e);
    return null;
  }
}

function playStream(one, from = 0) {
  spin(false);
  if (clips.tile() === stage) clips.stop();
  stage.classList.add("streaming");
  const video = Object.assign(document.createElement("video"), { className: "about-stream", controls: true,
    playsInline: true, preload: "auto" });
  video.poster = stage.querySelector(".pic > img")?.src || "";
  video.addEventListener("error", () => failedStream(one), { once: true });
  video.addEventListener("loadedmetadata", () => {
    if (from) video.currentTime = from;
    const cur = entryOf();
    if (cur && cur.idx === one.idx && video.videoWidth && video.videoHeight) {
      remember(cur, { width: video.videoWidth, height: video.videoHeight });
    }
  }, { once: true });
  video.src = `api${one.url}`;
  one.video?.remove();
  one.video = video;
  stage.querySelector(".pic")?.append(video);
  video.play().catch((e) => {
    if (e.name !== "NotAllowedError" || streaming !== one) return;
    video.muted = true;
    video.play().catch(() => {});
  });
}

async function failedStream(one) {
  if (streaming !== one) return;
  const from = one.video.currentTime;
  spin(true);
  if (!(await findStream(one))) return;
  if (!one.again) {
    one.again = true;
    return playStream(one, from);
  }
  stopStream(true);
  toast("Cannot stream: this browser does not support this video");
}

// --- streaming a local file as it downloads (asItComes) ------------------------------------------

function asItComes(media, itemSrc, was, ask, cant) {
  let loaded = false;
  let pos = 0;
  let to = null;
  let newest = false;
  let playing = true;
  let paused = null;
  let more = 1;
  let whole = 0;
  let asking = false, opening = false;
  const isOver = () => media.ended || media.error;
  const size = (is) => (!is.done && is.whole) || is.there;
  const open = (now, from, anew = true) => {
    [was, to, newest] = [now, from, anew];
    media.autoplay = playing;
    media.defaultPlaybackRate = media.playbackRate;
    const sep = itemSrc.includes("?") ? "&" : "?";
    media.src = tab.href = `api${itemSrc}${sep}size=${size(was)}`;
    if (from) media.currentTime = from;
    opening = from > 0;
    if (playing) media.play().catch(() => {});
  };
  const goOn = (now, waited) => {
    if (!now.there) return false;
    whole ||= was.whole || now.whole;
    if (now.there < whole) now.done = false;
    const jumped = to !== null && Math.abs(to - pos) > 0.5;
    if (was.done || (media.ended && (now.done ? now.there === size(was) : was.whole && !jumped))) {
      if (media.error) cant();
      return true;
    }
    const less = was.whole && !now.whole && !now.done;
    if (less && was.needs) return false;
    if (jumped || less) {
      const come = waited || less || (!was.whole && now.there !== was.there);
      open(now, jumped && (now.done || (come && !newest)) ? to : pos);
      return true;
    }
    if (was.whole && !waited) was.there = now.there;
    const come = now.there - was.there;
    if (!now.done && come >= 0 && come < (more * was.there) / Math.max(pos, 1)) return false;
    if (waited || to !== null) more *= 2;
    open(now, pos);
    return true;
  };
  const over = async () => {
    if (asking || ask !== asked) return;
    if (!loaded) return cant();
    asking = true;
    for (let waited = false; ; waited = true) {
      try {
        const { headers } = await api(itemSrc, { method: "HEAD", withHeaders: true });
        if (ask !== asked) return;
        if (!isOver() || goOn(isAs(headers), waited)) break;
      } catch { /* paused or unreachable */ }
      await new Promise((then) => setTimeout(then, 1000));
      if (ask !== asked) return;
    }
    asking = false;
  };
  media.addEventListener("loadedmetadata", () => { loaded = true; });
  media.addEventListener("play", () => { playing = true; });
  media.addEventListener("pause", () => { if (!isOver()) [playing, paused] = [false, media.currentTime]; });
  media.addEventListener("seeking", () => {
    const own = opening && Math.abs(media.currentTime - to) < 0.5;
    opening = false;
    if (own) return;
    const again = asking && !media.error && !media.paused;
    [to, newest] = [again ? pos : media.currentTime, false];
    if (again || media.error) open(was, to, false);
    else if (asking && playing) media.play();
  });
  media.addEventListener("timeupdate", () => {
    if (media.seeking || media.ended) return;
    if (to === null || media.currentTime > to + 0.2) [pos, to] = [media.currentTime, null];
  });
  media.addEventListener("seeked", () => setTimeout(() => { if (media.ended) over(); }, 100));
  media.addEventListener("ended", () => {
    playing ||= paused === media.currentTime;
    over();
  });
  media.addEventListener("error", over);
  open(was, 0);
}

// --- PDF, HTML page, and text preview ------------------------------------------------------------

function pdf(src, name) {
  if (!navigator.pdfViewerEnabled || /Android/i.test(navigator.userAgent)) {
    say("This browser opens PDFs in a new tab: use ↗ above.");
    return;
  }
  stopAll();
  stage.classList.add("doc-stage");
  const el = document.createElement("iframe");
  el.className = "viewer-doc";
  el.title = name;
  el.src = src;
  stagePic().replaceChildren(el);
}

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

async function page(src, name, ask) {
  const read = await firstBytes(src, PAGE_MAX, ask);
  if (!read) return;
  const { res, got, data } = read;
  const doc = new DOMParser().parseFromString(markup(data, got.byteLength > data.length || res.status === 206), "text/html");
  for (const el of doc.querySelectorAll(UNSAFE)) el.remove();
  for (const el of doc.querySelectorAll("[ping]")) el.removeAttribute("ping");
  const base = doc.createElement("base");
  base.href = new URL(src, document.baseURI).href;
  doc.head.prepend(base);
  for (const el of doc.querySelectorAll("a, area")) {
    for (const ns of [null, XLINK]) {
      const href = ns ? el.getAttributeNS(ns, "href") : el.getAttribute("href");
      if (href === null || sameSite(href, base.href)) continue;
      if (!el.hasAttribute("title")) el.setAttribute("title", href);
      if (ns) el.removeAttributeNS(ns, "href");
      else el.removeAttribute("href");
    }
  }
  stopAll();
  stage.classList.add("doc-stage");
  const el = document.createElement("iframe");
  el.className = "viewer-doc viewer-page";
  el.title = name;
  el.sandbox = "allow-same-origin";
  const filled = new WeakSet();
  const fill = () => {
    const shown = el.contentDocument;
    if (!shown || shown.URL !== "about:blank" || filled.has(shown)) return;
    filled.add(shown);
    shown.replaceChild(shown.importNode(doc.documentElement, true), shown.documentElement);
    shown.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        if (isFullscreen) setFullscreen(false);
        else dialog.close();
        return;
      }
      if ((ev.key === "f" || ev.key === "F") && !ev.altKey && !ev.ctrlKey && !ev.metaKey) {
        ev.preventDefault();
        setFullscreen(!isFullscreen);
        return;
      }
      if (deletes(ev) && !trashBtn.hidden) {
        ev.preventDefault();
        if (!ev.repeat) trashBtn.click();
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
  stagePic().replaceChildren(el);
  fill();
}

function markup(data, cut) {
  const bom = [[[0xef, 0xbb, 0xbf], "utf-8"], [[0xff, 0xfe], "utf-16le"], [[0xfe, 0xff], "utf-16be"]];
  const marked = bom.find(([mark]) => mark.every((byte, i) => data[i] === byte))?.[1];
  const head = new TextDecoder("windows-1252").decode(data.subarray(0, 1024));
  const said = /<meta[^>]*charset\s*=\s*["']?\s*([\w.:-]+)/i.exec(head)?.[1];
  for (const label of [marked, said].filter(Boolean)) {
    try {
      return new TextDecoder(label).decode(data, { stream: cut });
    } catch { /* unsupported */ }
  }
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(data, { stream: cut });
  } catch {
    return new TextDecoder("windows-1252").decode(data);
  }
}

async function text(src, ask) {
  const read = await firstBytes(src, TEXT_MAX, ask);
  if (!read) return;
  const { res, got, data } = read;
  const total = (res.status === 206 && Number(res.headers.get("content-range")?.split("/")[1])) || got.byteLength;
  let words;
  try {
    words = new TextDecoder("utf-8", { fatal: true }).decode(data, { stream: total > data.length });
  } catch {
    words = new TextDecoder("windows-1252").decode(data);
  }
  stage.classList.add("doc-stage");
  const el = document.createElement("pre");
  el.className = "viewer-text";
  el.tabIndex = 0;
  el.textContent = words;
  if (total > data.length) {
    const cut = document.createElement("span");
    cut.className = "viewer-cut";
    cut.textContent = `Showing the first ${bytes(data.length)} of ${bytes(total)}.`;
    el.append(cut);
  }
  stagePic().replaceChildren(el);
  el.focus({ preventScroll: true });
}

// --- EXIF lookup & compact combined properties ---------------------------------------------------

function learn(it) {
  learning?.abort();
  learning = null;
  const where = win?.aboutOf?.(it);
  const key = idOf(it);
  if (!where || aboutAsked.has(key)) return;
  const icon = kindOf(it.name)[1];
  const picture = icon === "bi-file-earmark-image" || it.kind === "image";
  const remoteVideo = !isLocal(it) && !it.width && (it.preview || icon === "bi-file-earmark-play");
  if (!picture && !remoteVideo) return;
  aboutAsked.add(key);
  const owner = win;
  learning = new AbortController();
  api(where, { signal: learning.signal }).then((said) => {
    if (win !== owner || !said || typeof said !== "object") return;
    remember(it, said);
  }).catch(() => aboutAsked.delete(key));
}

function tell(it) {
  const folder = win?.folderOf?.(it) || "";
  const [icon, word, color] = win?.mark?.(it) || [];
  const match = win?.matchText?.(it) || "";
  const dupes = win?.dupesOf?.(it);
  const trash = win?.trashMeta?.(it);
  const said = known.get(idOf(it)) || {};
  const { width, height } = it.width ? it : said;

  const details = [
    typeOf(it)[0],
    it.size != null && bytes(it.size),
    it.duration && duration(it.duration),
    width && height && `${width} × ${height}`,
  ].filter(Boolean).join(" · ");

  const takenAt = said.taken && taken(said.taken);
  const fileDate = it.date && dated(it.date);
  const dateLine = takenAt && fileDate && takenAt !== fileDate
    ? `Taken ${takenAt} · ${fileDate}`
    : takenAt ? `Taken ${takenAt}` : fileDate || "";

  const camLine1 = [said.camera, said.lens].filter(Boolean).join(" · ");
  const camLine2 = [exposure(said), Array.isArray(said.place) && place(said.place)].filter(Boolean).join(" · ");
  const camera = camLine1 && camLine2
    ? `<div>${esc(camLine1)}</div><div class="about-sub">${esc(camLine2)}</div>`
    : esc(camLine1 || camLine2);

  const trashLine = trash && `<span class="about-trash">${trash.ring || ""}<span>${esc(
    [trash.purged, trash.deleted && `Deleted ${dated(trash.deleted)}`].filter(Boolean).join(" · "),
  )}</span></span>`;

  const status = word
    ? `<span class="${color}"><i class="bi ${icon}" aria-hidden="true"></i> ${esc(capital(word))}${
      typeof it.gone === "string" && it.gone ? `: ${esc(it.gone)}` : ""}</span>`
    : match ? esc(match) : "";

  const rows = [
    ["Name", esc(baseName(it.name))],
    folder && [win?.kind === "trash" ? "From" : "In", esc(folder)],
    details && ["Details", esc(details)],
    dateLine && ["Date", esc(dateLine)],
    camera && ["Camera", camera],
    trashLine && ["Trash", trashLine],
    status && ["Status", status],
    dupes && ["Duplicates", `<button type="button" class="btn btn-link p-0 about-dupes">${esc(capital(copiesOf(...dupes)))}</button>`],
  ];
  facts.innerHTML = rows.filter(Boolean).map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join("");
}

// --- unified contextual footer -------------------------------------------------------------------

function foot(it) {
  const q = win?.queueState?.(it);
  queueBtn.hidden = !q;
  if (q) {
    queueBtn.classList.toggle("active", q.on);
    queueBtn.setAttribute("aria-pressed", String(q.on));
    queueBtn.textContent = q.on ? "Unqueue" : "Queue";
  }

  nowBtn.hidden = !win?.canNow?.(it) || nowAsked.has(it.idx);
  restoreBtn.hidden = !win?.canRestore?.(it);
  ignoreBtn.hidden = !win?.canIgnore?.(it);

  const del = trashSpec(it);
  trashBtn.hidden = !del;
  if (del) {
    trashBtn.querySelector("span").textContent = del.label;
    trashBtn.title = `${del.label} (Delete)`;
    trashBtn.setAttribute("aria-label", del.label);
  }

  footEl.hidden = queueBtn.hidden && nowBtn.hidden && restoreBtn.hidden && ignoreBtn.hidden && trashBtn.hidden;
  keepFocus();
}

/** Return focus to the viewer stage if a hidden/disabled footer button would drop it to body. */
function keepFocus() {
  const active = document.activeElement;
  if (!dialog.open) return;
  if (!active || !dialog.contains(active) || active.disabled || active.closest("[hidden]")) {
    stage.focus({ preventScroll: true });
  }
}

/** Trash/Purge action spec for ``it`` (or null if none). */
function trashSpec(it) {
  if (!win) return changed && !it.stays ? { label: "Trash" } : null;
  return win.trashAction?.(it) ?? null;
}

/** Remove the current entry from the viewer's list and advance (or close if none left). */
function dropCurrent() {
  const here = at;
  const removed = list.splice(here, 1)[0];
  if (!list.length) dialog.close();
  else show(Math.min(here, list.length - 1));
  return { removed, here };
}

/** Direct DELETE on a local file (Downloads, or a downloaded item in File Picker) with Undo. */
async function deleteLocal(it) {
  const [items, owner, where, src, name] = [list, win, at, srcOf(it), baseName(it.name)];
  const entry = await api(src, { method: "DELETE" });
  const { removed } = dropCurrent();
  (owner ? () => owner.again?.() : changed)?.();
  trashed(name, async () => {
    try {
      await api(`/trash/${entry.id}/restore`, { method: "POST" });
    } catch (e) {
      toast(e);
      return;
    }
    (owner ? () => owner.again?.() : changed)?.();
    if (list !== items || !dialog.open) return;
    items.splice(Math.min(where, items.length), 0, removed);
    show(items.indexOf(removed));
  });
}

async function runAction(btn, work) {
  if (busy) return;
  busy = true;
  if (btn) btn.disabled = true;
  try {
    await work();
  } catch (e) {
    toast(e);
  } finally {
    busy = false;
    if (btn) btn.disabled = false;
    keepFocus();
  }
}

queueBtn.addEventListener("click", () => runAction(queueBtn, async () => {
  const it = entryOf();
  if (!it || !win?.toggleQueue) return;
  await win.toggleQueue(it);
  const cur = entryOf();
  if (cur && idOf(cur) === idOf(it)) {
    tell(cur);
    foot(cur);
  }
}));

nowBtn.addEventListener("click", () => runAction(nowBtn, async () => {
  const [it, owner] = [entryOf(), win];
  if (!it || !owner?.now) return;
  nowAsked.add(it.idx);
  foot(it);
  await owner.now(it);
  const cur = entryOf();
  if (cur && idOf(cur) === idOf(it)) foot(cur);
}));

restoreBtn.addEventListener("click", () => runAction(restoreBtn, async () => {
  const it = entryOf();
  if (!it || !win?.restoreOne) return;
  const result = await win.restoreOne(it);
  if (result === true) dropCurrent();
  else if (result === "refresh" && entryOf() && idOf(entryOf()) === idOf(it)) show(at);
}));

ignoreBtn.addEventListener("click", () => runAction(ignoreBtn, async () => {
  const it = entryOf();
  if (!it || !win?.ignoreOne) return;
  if (await win.ignoreOne(it)) dropCurrent();
}));

trashBtn.addEventListener("click", () => runAction(trashBtn, async () => {
  const it = entryOf();
  if (!it) return;
  const spec = trashSpec(it);
  if (!spec) return;
  if (spec.run) {
    if (await spec.run(it)) dropCurrent();
  } else {
    await deleteLocal(it);
  }
}));

// --- dialog events, keyboard, and Google Photos-style swipe gestures -----------------------------

dialog.querySelector(".btn-close").addEventListener("click", () => dialog.close());
fsBtn.addEventListener("click", () => setFullscreen(!isFullscreen));

dialog.addEventListener("cancel", (ev) => {
  if (!isFullscreen) return;
  ev.preventDefault();
  setFullscreen(false);
});

dialog.addEventListener("click", (ev) => {
  if (ev.target === dialog && !isFullscreen) return dialog.close();
  const btn = ev.target.closest("[data-go]");
  if (btn) return go(Number(btn.dataset.go));
  const dot = ev.target.closest(".clip-dot");
  if (dot) return clips.show(stage, Number(dot.dataset.n), Boolean(streaming));
  if (ev.target.closest(".about-dupes")) {
    const [it, owner] = [entryOf(), win];
    dialog.close();
    if (it && owner) openDupes(owner, it);
  }
});

dialog.addEventListener("keydown", (ev) => {
  ev.stopPropagation();
  if ((ev.key === "f" || ev.key === "F") && !ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.target.closest("input, textarea")) {
    ev.preventDefault();
    setFullscreen(!isFullscreen);
    return;
  }
  if (deletes(ev) && !trashBtn.hidden) {
    ev.preventDefault();
    if (!ev.repeat) trashBtn.click();
    return;
  }
  if (ev.altKey || ev.ctrlKey || ev.metaKey || !["ArrowLeft", "ArrowRight"].includes(ev.key)) return;
  const dir = ev.key === "ArrowLeft" ? -1 : 1;
  if (ev.shiftKey) {
    ev.preventDefault();
    go(dir);
    return;
  }
  const media = stage.querySelector("video[controls], audio");
  if (media) {
    if (ev.target === media) return;
    if (media === streaming?.video) {
      ev.preventDefault();
      go(dir);
      return;
    }
    ev.preventDefault();
    const end = Number.isFinite(media.duration) ? media.duration : Infinity;
    media.currentTime = Math.max(0, Math.min(end, media.currentTime + dir * 5));
    return;
  }
  if (stage.querySelector(".viewer-doc:not(.viewer-page)")) return;
  ev.preventDefault();
  go(dir);
});

// Touch gestures: swipe sideways anywhere (but on a playing stream, clip strip, or buttons) for
// prev/next; swipe down/up on the media or properties handle to hide/show properties (like Google
// Photos). Pinching still zooms.
let touch = null;
const zoomed = () => (window.visualViewport?.scale ?? 1) > 1.05;

function onTouchStart(ev) {
  if (ev.pointerType !== "touch" || zoomed()) return;
  if (ev.target.closest(".clip-dot, button, a, input")) return;
  if (touch) {
    touch = null;
    return;
  }
  const player = ev.target.closest("video, audio");
  if (player && ev.clientY > player.getBoundingClientRect().bottom - 64) return;
  touch = {
    id: ev.pointerId,
    x: ev.clientX,
    y: ev.clientY,
    canToggle: Boolean(ev.target.closest(".about-stage, .about-grab")) && !ev.target.closest(".viewer-text"),
    onStream: ev.target === streaming?.video,
  };
}

function onTouchEnd(ev) {
  if (ev.pointerId !== touch?.id) return;
  const { x, y, canToggle, onStream } = touch;
  const [dx, dy] = [ev.clientX - x, ev.clientY - y];
  touch = null;
  if (zoomed()) return;
  if (!onStream && Math.abs(dx) > 50 && Math.abs(dx) > 2 * Math.abs(dy)) {
    go(dx < 0 ? 1 : -1);
    return;
  }
  if (canToggle && Math.abs(dy) > 44 && Math.abs(dy) > 1.5 * Math.abs(dx)) {
    if (dy > 0 && !isFullscreen) setFullscreen(true);
    else if (dy < 0 && isFullscreen) setFullscreen(false);
  }
}

dialog.addEventListener("pointerdown", onTouchStart);
dialog.addEventListener("pointerup", onTouchEnd);
dialog.addEventListener("pointercancel", () => { touch = null; });

const pans = () => dialog.classList.toggle("zoomed", zoomed());
window.visualViewport?.addEventListener("resize", pans);

stage.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG" && !isLocal(entryOf() || {})) {
    ev.target.outerHTML = '<i class="bi bi-image" aria-hidden="true"></i>';
  }
}, true);

$("#files-modal").addEventListener("hidden.bs.modal", closeViewer);

dialog.addEventListener("close", () => {
  asked++;
  stopAll();
  learning?.abort();
  learning = null;
  flashPeek(false);
  setFullscreen(false, false);
  stage.replaceChildren();
  const last = entryOf();
  const [owner, done] = [win, closed];
  win = null;
  list = [];
  snaps.clear();
  closed = changed = null;
  if (owner?.shown && last != null) tiles.focus(last.idx);
  else if (last && done) done(last);
});
