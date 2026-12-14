// Playing a downloaded file, over the file picker, as the browser does it: a video or music in its
// own player, a picture as big as fits; nothing of dl-ui's own but the frame. The downloaded files
// before and after it, as the picker shows them, come with ←/→, a swipe sideways, or the arrows at
// its sides (where there's a mouse). ✕, Esc and back close it, to the picker as it was. What each
// file is, its server says (a HEAD request): one that's none of these says so, as does one this
// browser can't play.

import { opened } from "./back.js";
import { $, api } from "./util.js";

const dialog = $("#viewer");
const stage = dialog.querySelector(".viewer-stage");
let job = null; // its id
let files = []; // the files to go through, as shown: {idx, name, picture}
let at = 0; // the one shown
let asked = 0; // the file asked for last: an answer to an earlier one that comes later is old
let closed = null; // called with the file shown last, as it closes

/** Play ``list[start]``, of job ``id``'s downloaded files, and go through ``list`` in its order;
 * ``onClose(file)`` once it's closed, with the file shown last. */
export function openViewer(id, list, start, onClose) {
  job = id;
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
  const path = `/jobs/${job}/items/${it.idx}/file`;
  let kind;
  try {
    const { headers } = await api(path, { method: "HEAD", withHeaders: true });
    kind = (headers.get("content-type") || "").split("/")[0];
  } catch (e) {
    if (ask === asked) {
      say(e.status === 415 ? "Only pictures, videos and music play here."
        : e.status === 404 ? "This file isn't on disk anymore." : e.message);
    }
    return;
  }
  if (ask !== asked || !dialog.open) return; // (moved on, or closed, meanwhile)
  const src = `api${path}`;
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
  if (kind !== "video" && kind !== "audio") return say("Only pictures, videos and music play here.");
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
