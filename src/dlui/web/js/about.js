// A file of a download that isn't downloaded, nor being downloaded, tapped in its file picker (or in an
// archive of its, not downloaded: inside.js): what's known of it, in a window over the picker. Above, a
// video's clips play one after another, as its tile's do (its strip under them: a segment tapped, that clip
// over and over), else its picture shows, whole, else an icon of its kind (an archive's that can't be opened,
// with why). A video that is a single file with video and audio is streamed from its site in their place as
// soon as the window shows it (see stream(), below). Under that, what's known of it: its name, its folder,
// its kind, size, length, resolution and date; a picture's EXIF (when it was taken, by which camera and lens, its exposure,
// where), as the server says (GET .../about: kept, else looked at as it's asked for, first); what's
// become of it (failed; unavailable, and why; deleted; in the trash; new), and its duplicates (tapped:
// their window). At its foot, Choose (as its box) and Download now (as its ⚡). ←/→,
// a horizontal swipe anywhere in the window or the arrows at its sides (where there's a mouse) go through the
// others the picker shows whose windows these are, in its order (except that ←/→ seek in a focused stream,
// and touches on a playing stream go to its player). ✕, Esc, back or a click beside it close it: the file
// shown last has the focus in the picker then (in view).

import { opened } from "./back.js";
import { dotsOf } from "./clips.js";
import { openDupes } from "./dupes.js";
import { baseName, clips, noPreview, tiles } from "./files.js";
import { copiesOf } from "./layers.js";
import { $, api, bytes, day, duration, esc, format, toast } from "./util.js";

const dialog = $("#about");
const title = $("#about-name");
const stage = dialog.querySelector(".about-stage");
const facts = dialog.querySelector(".about-props");
const chosen = $("#about-chosen");
const choose = dialog.querySelector('label[for="about-chosen"]');
const now = $("#about-now");

let files = null; // the picker it's over (jobfiles.js; or an archive's files, inside.js)
let list = []; // the files to go through, by their numbers, as the picker shows them
let at = 0; // the one shown
const asked = new Set(); // those downloaded now (⚡) since it opened: its ⚡ is gone
const known = new Map(); // idx -> what the server knows of it past its listing (its about), since it opened
let learning = null; // the asking for that of the file shown: one at a time (learn)
let streaming = null; // the stream of the file shown: {idx, url, finding (AbortController), video, again}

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

/** Which part of an archive in parts a file is, by its name, as the server tells them (media/unpack.py): its
 * format's extension and its number, from 1 ("x.part2.rar"; "x.7z.001"; "x.rar", then "x.r00"; "x.z01", the
 * last "x.zip"). Null: none. */
function partOf(name) {
  let found;
  if ((found = /\.part(\d+)\.(rar|cbr)$/i.exec(name))) return [found[2], Number(found[1])];
  if ((found = /\.(zip|cbz|7z|cb7|rar|cbr|tar|cbt)\.(\d{3,})$/i.exec(name))) return [found[1], Number(found[2])];
  if ((found = /\.r(\d\d)$/i.exec(name))) return ["rar", Number(found[1]) + 2]; // (its first is "x.rar")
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

/** When, as a day and its time ("Jul 2, 2026, 4:20 PM"); a day alone, as such (as day() takes them: a time
 * without its zone is UTC). */
function dated(iso) {
  if (!iso || iso.length === 10) return day(iso);
  const date = new Date(/(?:Z|[+-]\d\d:?\d\d)$/i.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(date.getTime()) ? "" : format(date, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const capital = (word) => word.charAt(0).toUpperCase() + word.slice(1);

/** [what a listed file is, its icon]: by its name, but where that's a title (a video's, yt-dlp's), by what the
 * server says of it: its kind, and its file's extension once that's known ("MP4 video", else "Video"). */
function typeOf(it) {
  if (it.kind !== "video" && it.kind !== "audio") return kindOf(it.name);
  const icon = it.kind === "audio" ? "bi-file-earmark-music" : "bi-file-earmark-play";
  return [it.ext ? `${NAMES[it.ext] || it.ext.toUpperCase()} ${it.kind}` : capital(it.kind), icon];
}

/** Open it on ``idxs[start]`` of the picker ``picker``, the others of ``idxs`` to go through. */
export function openAbout(picker, idxs, start) {
  files = picker;
  list = idxs;
  asked.clear();
  known.clear();
  if (!dialog.open) {
    dialog.showModal();
    opened(dialog);
  }
  show(start);
}

/** Close it, if it's open (its picker closes, say). */
export function closeAbout() {
  if (dialog.open) dialog.close();
}

function show(i) {
  const it = files?.entry(list[i]);
  if (!it) return;
  at = i;
  stopStream();
  title.textContent = baseName(it.name);
  const url = streamed(it);
  draw(it, Boolean(url));
  if (url) stream(it, url);
  tell(it);
  foot(it);
  learn(it);
  for (const btn of dialog.querySelectorAll("[data-go]")) {
    const to = at + Number(btn.dataset.go);
    btn.disabled = to < 0 || to >= list.length;
  }
}

function go(step) {
  if (at + step >= 0 && at + step < list.length) show(at + step);
}

/** Its clips (as its tile plays them), else its picture, else its kind's icon (an archive's that can't be
 * opened, and why). With ``cutOnly`` (its video is streamed), only the clips that are cut already play: none is
 * cut for it, as that would fetch the video beside the stream. */
function draw(it, cutOnly = false) {
  const src = files.picture(it);
  const video = !noPreview(it);
  const why = files.why(it);
  const icon = `<i class="bi ${video ? "bi-film" : typeOf(it)[1]}" aria-hidden="true"></i>`;
  stage.dataset.idx = it.idx; // (its clips are found by it, as a tile's)
  stage.classList.toggle("plain", !src && !video);
  stage.innerHTML = `<span class="pic">${src ? `<img src="${src}" alt="">`
    : why ? `<span class="about-cant">${icon}<span class="about-why">Cannot open: ${esc(why)}</span></span>`
      : icon}</span>${video ? dotsOf(it) : ""}`;
  if (video) clips.show(stage, -1, cutOnly);
  else clips.stop(); // (another's: a tile's, or the file's before)
}

// Media types to check with the browser (canPlayType), by file extension. QuickTime files are checked as MP4,
// which they mostly are, and the server sends them as MP4 too (queue/streams.py).
const PLAYED = {
  __proto__: null, // (as OWN's)
  mp4: "video/mp4", m4v: "video/mp4", mov: "video/mp4", webm: "video/webm", mkv: "video/x-matroska",
  ogv: "video/ogg", "3gp": "video/3gpp", flv: "video/x-flv", avi: "video/x-msvideo", wmv: "video/x-ms-wmv",
};
const tester = document.createElement("video");
/** Whether the browser may be able to play a video with extension ``ext`` (true for an unknown one). */
const plays = (ext) => !PLAYED[ext] || tester.canPlayType(PLAYED[ext]) !== "";

/** The address of a video's stream, if it is a single file with video and audio (``it.stream``) that the
 * browser may be able to play (checked by extension before anything is requested: if it cannot, a toast says
 * so). */
function streamed(it) {
  const url = it.stream && files.streamOf?.(it);
  if (!url) return null;
  const ext = it.kind ? "" : /\.([a-z0-9]+)$/i.exec(it.name)?.[1].toLowerCase() || ""; // (titles: as found)
  if (plays(ext)) return url;
  toast(`Cannot stream: this browser does not support ${kindOf(`.${ext}`)[0]}`);
  return null;
}

/** Stream a video (at ``url``, as ``streamed`` gives it) and play it at once with the browser's own controls,
 * muted if the browser blocks autoplay with sound. Its clips that are cut play, with a spinner in a corner,
 * while the server finds the stream (yt-dlp extracts it); the stream then replaces them. If the browser cannot
 * play the format the server finds, or the server cannot stream the video, a toast gives the reason and its
 * clips play as they do for a video that isn't streamed. */
function stream(it, url) {
  const one = (streaming = { idx: it.idx, url, finding: new AbortController(), video: null, again: false });
  spin(true);
  find(one).then((said) => {
    if (!said) return;
    if (plays(said.ext)) return play(one);
    stopStream(true);
    toast(`Cannot stream: this browser does not support ${kindOf(`.${said.ext}`)[0]}`);
  });
}

/** The server's lookup of a stream (``POST``: its extension), or null if the file is no longer shown or
 * cannot be streamed (a toast gives the server's reason, and its clips play on). */
async function find(one) {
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

/** Play a stream that was found, in place of the clips, from ``from`` seconds (when played again). */
function play(one, from = 0) {
  spin(false);
  if (clips.tile() === stage) clips.stop();
  stage.classList.add("streaming"); // (hides the clip strip)
  const video = Object.assign(document.createElement("video"), { className: "about-stream", controls: true,
    playsInline: true, preload: "auto" });
  video.poster = stage.querySelector(".pic > img")?.src || "";
  video.addEventListener("error", () => failed(one), { once: true });
  if (from) video.addEventListener("loadedmetadata", () => { video.currentTime = from; }, { once: true });
  video.src = `api${one.url}`;
  one.video?.remove();
  one.video = video;
  stage.querySelector(".pic").append(video);
  video.play().catch((e) => {
    if (e.name !== "NotAllowedError" || streaming !== one) return;
    video.muted = true; // (autoplay with sound is blocked: play muted)
    video.play().catch(() => {});
  });
}

/** Handle a stream that stopped playing by asking the server again (which asks the video's server again). If it
 * cannot stream the video now, a toast gives the reason. If it can, the video is played once more from where it
 * stopped (its link may have expired and been found again); if it stops again, the browser cannot play it. The
 * clips play again in either case. */
async function failed(one) {
  if (streaming !== one) return;
  const from = one.video.currentTime;
  spin(true);
  if (!(await find(one))) return;
  if (!one.again) {
    one.again = true;
    return play(one, from);
  }
  stopStream(true);
  toast("Cannot stream: this browser does not support this video");
}

/** Show or hide the spinner in the picture's corner, shown while a stream is being found. */
function spin(on) {
  stage.querySelector(".about-spin")?.remove();
  if (on) stage.querySelector(".pic")?.insertAdjacentHTML("beforeend",
    '<span class="about-spin spinner-border spinner-border-sm" aria-hidden="true"></span>');
}

/** Stop the stream of the file shown, if any. With ``back`` (it cannot be streamed), its clips play as any
 * video's do: those not cut are asked for now. */
function stopStream(back = false) {
  const one = streaming;
  streaming = null;
  if (!one) return;
  one.finding.abort();
  spin(false);
  if (one.video) {
    one.video.removeAttribute("src"); // and stop loading it
    one.video.load();
    one.video.remove();
    stage.classList.remove("streaming");
  }
  if (back && stage.querySelector(".clip-dots")) clips.show(stage);
}

/** What the server knows of a picture or a video past its listing, asked for once (where it knows of it;
 * not of a video listed with its resolution: that's all): shown as it comes. That may take a while (its link
 * expired: its download's files are listed again first), and a browser has six connections to a server for all
 * it asks: another's isn't waited for any longer (it comes all the same, for when that's shown again). */
function learn(it) {
  learning?.abort();
  learning = null;
  const where = files.aboutOf(it);
  if (!where || it.width || known.has(it.idx) || !(it.preview || /-(image|play)$/.test(kindOf(it.name)[1]))) return;
  known.set(it.idx, {}); // (asked for)
  const picker = files;
  learning = new AbortController();
  api(where, { signal: learning.signal }).then((said) => {
    if (files !== picker || !said || typeof said !== "object") return;
    known.set(it.idx, said);
    const shown = files.entry(list[at]);
    if (shown?.idx === it.idx) tell(shown);
  }).catch(() => known.delete(it.idx)); // (asked again as it's shown again)
}

/** "ƒ/1.7 · 1/640 s · ISO 45", of what it says of its exposure. */
function exposure({ aperture, shutter, iso }) {
  const time = shutter >= 1 ? `${+shutter.toFixed(1)} s` : shutter > 0 ? `1/${Math.round(1 / shutter)} s` : "";
  return [aperture && `ƒ/${aperture}`, time, iso && `ISO ${iso}`].filter(Boolean).join(" · ");
}

/** "36.62° N, 121.90° W". */
const place = ([lat, lon]) => `${Math.abs(lat).toFixed(2)}° ${lat < 0 ? "S" : "N"}, ${Math.abs(lon).toFixed(2)}° ${lon < 0 ? "W" : "E"}`;

/** When a picture was taken, as its camera's clock said (no time zone: as it is). */
function taken(iso) {
  const [y, mo, d, h, mi] = String(iso).split(/\D/).map(Number);
  const date = new Date(y, mo - 1, d, h, mi);
  return Number.isNaN(date.getTime()) ? "" : format(date, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** What's known of it: name, folder, kind, size, length, resolution, date, its EXIF's, what's become
 * of it, its duplicates. */
function tell(it) {
  const folder = files.folderOf(it);
  const [icon, word, color] = files.mark(it);
  const dupes = files.dupesOf(it);
  const said = known.get(it.idx) || {};
  const { width, height } = it.width ? it : said;
  const rows = [
    ["Name", esc(baseName(it.name))],
    folder && ["In", esc(folder)],
    ["Type", esc(typeOf(it)[0])],
    it.size != null && ["Size", esc(bytes(it.size))],
    it.duration && ["Duration", esc(duration(it.duration))],
    width && height && ["Resolution", esc(`${width} × ${height}`)],
    it.date && ["Date", esc(dated(it.date))],
    said.taken && ["Taken", esc(taken(said.taken))],
    said.camera && ["Camera", esc(said.camera)],
    said.lens && ["Lens", esc(said.lens)],
    (said.aperture || said.shutter || said.iso) && ["Exposure", esc(exposure(said))],
    Array.isArray(said.place) && ["Location", esc(place(said.place))],
    word && ["Status", `<span class="${color}"><i class="bi ${icon}" aria-hidden="true"></i> ${esc(capital(word))}${
      typeof it.gone === "string" && it.gone ? `: ${esc(it.gone)}` : ""}</span>`],
    dupes && ["Duplicates", `<button type="button" class="btn btn-link p-0 about-dupes">${esc(capital(copiesOf(...dupes)))}</button>`],
  ];
  facts.innerHTML = rows.filter(Boolean).map(([name, value]) => `<div><dt>${name}</dt><dd>${value}</dd></div>`).join("");
}

/** Choose (ticked: Chosen), where it can be chosen; ⚡, where it can be downloaded now. */
function foot(it) {
  const can = files.choosable(it);
  chosen.hidden = choose.hidden = !can;
  chosen.checked = can && files.chosen.has(it.idx);
  choose.querySelector("i").className = `bi ${chosen.checked ? "bi-check-square-fill" : "bi-square"}`;
  choose.querySelector("span").textContent = chosen.checked ? "Chosen" : "Choose";
  now.hidden = !files.canNow(it) || asked.has(it.idx);
  dialog.querySelector(".about-foot").hidden = !can && now.hidden;
}

chosen.addEventListener("change", () => {
  const it = files?.entry(list[at]);
  if (!it || !files.choosable(it)) return;
  files.pick(it, chosen.checked);
  files.lastPicked = it.idx; // (Shift+click from it, in the picker)
  files.update(); // its box there, and what Save says
  foot(it);
});

now.addEventListener("click", async () => {
  const [it, picker] = [files?.entry(list[at]), files];
  if (!it) return;
  asked.add(it.idx);
  foot(it);
  await picker.now(it); // (chosen, too)
  const shown = files?.entry(list[at]);
  if (shown?.idx === it.idx) foot(shown);
});

dialog.querySelector(".btn-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (ev) => {
  if (ev.target === dialog) return dialog.close(); // (beside it: its backdrop)
  const btn = ev.target.closest("[data-go]");
  if (btn) return go(Number(btn.dataset.go));
  const dot = ev.target.closest(".clip-dot");
  if (dot) return clips.show(stage, Number(dot.dataset.n), Boolean(streaming)); // that clip, over and over
  if (ev.target.closest(".about-dupes")) {
    const [it, picker] = [files?.entry(list[at]), files];
    dialog.close();
    if (it && picker) openDupes(picker, it);
  }
});
dialog.addEventListener("keydown", (ev) => {
  ev.stopPropagation(); // (its keys: not the picker's under it)
  if (ev.altKey || ev.ctrlKey || ev.metaKey || !["ArrowLeft", "ArrowRight"].includes(ev.key)) return;
  if (streaming?.video && ev.target === streaming.video) return; // (the focused stream seeks)
  ev.preventDefault();
  go(ev.key === "ArrowLeft" ? -1 : 1);
});
// A horizontal swipe anywhere in the window (one finger; not on the clip strip, nor on a playing stream, whose
// player handles touches) shows the next file, or the one before
let touch = null; // where the finger came down
dialog.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch" || ev.target.closest(".clip-dot") || ev.target === streaming?.video) return;
  touch = touch ? null : { id: ev.pointerId, x: ev.clientX, y: ev.clientY }; // (a second finger: none)
});
dialog.addEventListener("pointerup", (ev) => {
  if (ev.pointerId !== touch?.id) return;
  const [dx, dy] = [ev.clientX - touch.x, ev.clientY - touch.y];
  touch = null;
  if (Math.abs(dx) > 50 && Math.abs(dx) > 2 * Math.abs(dy)) go(dx < 0 ? 1 : -1);
});
dialog.addEventListener("pointercancel", () => { touch = null; });
// A picture that can't be had: its kind's icon instead
stage.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image" aria-hidden="true"></i>';
}, true);
// Its picker closed under it (signed out, say): it closes too
$("#files-modal").addEventListener("hidden.bs.modal", closeAbout);
dialog.addEventListener("close", () => {
  stopStream();
  learning?.abort();
  if (clips.tile() === stage) clips.stop();
  stage.replaceChildren();
  const [last, picker] = [list[at], files];
  files = null;
  list = [];
  if (picker?.shown && last != null) tiles.focus(last);
});
