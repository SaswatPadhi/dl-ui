// A file of a download that isn't downloaded, nor being downloaded, tapped in its file picker (or in an
// archive of its, not downloaded: inside.js): what's known of it, in a window over the picker. Above, a
// video's clips play one after another, as its tile's do (its strip under them: a segment tapped, that clip
// over and over), else its picture shows, whole, else an icon of its kind (an archive's that can't be opened,
// with why); under that, what's known of it: its name, its folder, its kind, size, length,
// resolution and date; a picture's EXIF (when it was taken, by which camera and lens, its exposure,
// where), as the server says (GET .../about: kept, else looked at as it's asked for, first); what's
// become of it (failed; unavailable, and why; deleted; in the trash; new), and its duplicates (tapped:
// their window). At its foot, Choose (as its box) and Download now (as its ⚡). ←/→,
// a swipe sideways or the arrows at its sides (where there's a mouse) go through the others the picker
// shows whose windows these are, in its order. ✕, Esc, back or a click beside it close it: the file shown
// last has the focus in the picker then (in view).

import { opened } from "./back.js";
import { dotsOf } from "./clips.js";
import { openDupes } from "./dupes.js";
import { baseName, clips, noPreview, tiles } from "./files.js";
import { copiesOf } from "./layers.js";
import { $, api, bytes, day, duration, esc, format } from "./util.js";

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
const NAMES = { jpg: "JPEG", tif: "TIFF", htm: "HTML", "7z": "7-Zip", gz: "Gzip", md: "Markdown", txt: "Plain", tar: "Tar",
  webm: "WebM", opus: "Opus" };
const OWN = {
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
  title.textContent = baseName(it.name);
  draw(it);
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
 * opened, and why). */
function draw(it) {
  const src = files.picture(it);
  const video = !noPreview(it);
  const why = files.why(it);
  const icon = `<i class="bi ${video ? "bi-film" : typeOf(it)[1]}" aria-hidden="true"></i>`;
  stage.dataset.idx = it.idx; // (its clips are found by it, as a tile's)
  stage.classList.toggle("plain", !src && !video);
  stage.innerHTML = `<span class="pic">${src ? `<img src="${src}" alt="">`
    : why ? `<span class="about-cant">${icon}<span class="about-why">Cannot open: ${esc(why)}</span></span>`
      : icon}</span>${video ? dotsOf(it) : ""}`;
  if (video) clips.show(stage);
  else clips.stop(); // (another's: a tile's, or the file's before)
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
  if (dot) return clips.show(stage, Number(dot.dataset.n)); // that clip, over and over
  if (ev.target.closest(".about-dupes")) {
    const [it, picker] = [files?.entry(list[at]), files];
    dialog.close();
    if (it && picker) openDupes(picker, it);
  }
});
dialog.addEventListener("keydown", (ev) => {
  ev.stopPropagation(); // (its keys: not the picker's under it)
  if (ev.altKey || ev.ctrlKey || ev.metaKey || !["ArrowLeft", "ArrowRight"].includes(ev.key)) return;
  ev.preventDefault();
  go(ev.key === "ArrowLeft" ? -1 : 1);
});
// A swipe sideways on what it shows (one finger, not on its strip): the next file, or the one before
let touch = null; // where the finger came down
stage.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch" || ev.target.closest(".clip-dot")) return;
  touch = touch ? null : { id: ev.pointerId, x: ev.clientX, y: ev.clientY }; // (a second finger: none)
});
stage.addEventListener("pointerup", (ev) => {
  if (ev.pointerId !== touch?.id) return;
  const [dx, dy] = [ev.clientX - touch.x, ev.clientY - touch.y];
  touch = null;
  if (Math.abs(dx) > 50 && Math.abs(dx) > 2 * Math.abs(dy)) go(dx < 0 ? 1 : -1);
});
stage.addEventListener("pointercancel", () => { touch = null; });
// A picture that can't be had: its kind's icon instead
stage.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image" aria-hidden="true"></i>';
}, true);
// Its picker closed under it (signed out, say): it closes too
$("#files-modal").addEventListener("hidden.bs.modal", closeAbout);
dialog.addEventListener("close", () => {
  learning?.abort();
  if (clips.tile() === stage) clips.stop();
  stage.replaceChildren();
  const [last, picker] = [list[at], files];
  files = null;
  list = [];
  if (picker?.shown && last != null) tiles.focus(last);
});
