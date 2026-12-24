// Files, a folder at a time, as a list or as a grid of pictures (one to six per row), in any order;
// the way there is the title (its first folder whole, those between as "..", the one shown), a
// ".." first in each folder goes up one (as Backspace or Alt+↑ do), and Search finds names in the
// folder and every folder below it. Three windows in one, alike but for what they're for:
//
// - A job's files (``openFiles``), to choose which to download: Save. Files already downloaded,
//   the one a running job is on (with a ring of how far it is), and those the site no longer has
//   can't be changed; each kind can be hidden (downloaded, unavailable, chosen, not chosen, with no
//   picture, with no clips); a running job can get a file next (⚡, where the ring would be). A
//   folder's box chooses every file in it. The title's first copies the job's link. Files deleted
//   since they were downloaded (by anything: the server sees them go) are marked so, and can be
//   chosen again; closed with changes not saved, it asks first. A finished job's new choice
//   downloads at once. A single file's (curl's, once saved) has nothing to choose, order, filter or
//   look for again: those are off. Its downloaded files can go to the trash (🗑 on each, Delete, or
//   the viewer's 🗑), and the one it's on (Delete, or the viewer's 🗑: no longer chosen), and Undo
//   puts one back; one in the trash, chosen again, is put back as it's saved (not downloaded
//   again).
// - The download folder (``openDownloads``), to choose what to delete: Delete moves what's
//   chosen to the trash (Undo puts it back). Listed again every second while it's open, each
//   folder with how big it is; pictures and clips are made as they come into view.
// - The trash (Trash, in the download folder's), the last deleted first: what's chosen is put
//   back where it was (Restore), or purged (Purge).
//
// A downloaded file, tapped, plays (viewer.js).

import { ask } from "./ask.js";
import { onBack, step, trim } from "./back.js";
import { on, profile, proxyBadge, state, toolBadge, UNTITLED } from "./state.js";
import { $, api, byName, bytes, clock, copyLink, day, deletes, duration, esc, storage, toast } from "./util.js";
import { closeViewer, openViewer } from "./viewer.js";

const FINISHED = new Set(["completed", "failed", "cancelled"]);
const modalEl = $("#files-modal");
const modal = new bootstrap.Modal(modalEl);
const list = $("#files-list");
const sortEl = $("#files-sort"); // a button for each key
let mode = "job"; // "job": a job's files, to choose; "downloads": the download folder's; "trash"
let jobId = null;
let one = false; // its listing is the one file it saved (curl's): nothing to choose
// The files ({idx, key, name, size, duration, date, thumb, preview, clips, selected, done, gone,
// failed, trashed}, by idx): a job's, all of them; else the folder's (or the trash's) shown, its
// folders among them ({folder: true, files, ...}), each numbered once, while the window is open
let items = [];
let chosen = new Set(); // idx of the files to download (downloaded ones included), or to delete
let here = ""; // the folder shown ("": the top), as its files' names (a job's) or the server name it
let going = null; // folder being fetched while navigating, so rapid back steps don't repeat
let remember = true; // whether the download folder remembers the path shown (false when opened for a job)
let trail = []; // [{mode, path}, ...] stepped into during this open modal, 1-to-1 with back.js
// Inside the trash, the folder shown: {id, name, inner}, its entry's id and name, and where in it
// ("": the entry itself; "sub/dir"); null: the trash's own list
let binAt = null;
/** A place in the trash, as the trail names it: "" (its list), or "<id>:<inner>". */
const binKey = (to) => (to ? `${to.id}:${to.inner}` : "");
/** The folder above a place in the trash (above an entry's own: the trash's list). */
const binUp = (to) => (to?.inner ? { ...to, inner: parentOf(to.inner) } : null);
const at = () => going ?? here;
const folderDepth = (path) => (path ? path.split("/").length : 0);
// Shown among the files: a job's folders (made of its files' names) and "..", numbered past them
let extra = new Map();
const EXTRA = 2 ** 30;
/** A file, a folder or "..", by its number (from a tile's data-idx too). */
const entryOf = (idx) => (idx >= EXTRA ? extra.get(Number(idx)) : mode === "job" ? items[idx] : byIdx.get(Number(idx)));
let shown = new Map(); // idx -> the markup shown for it, to redraw only what changed
let tiles = null; // idx -> its tile, in the list's order: found once for all until they're drawn anew
let placed = []; // the files' numbers, in the order they're drawn (those still to come too)
let ready = 0; // how many of them are drawn: the others come a part at a time (drawPart)
let drawing = 0; // the drawing under way (its number): a new one stops the last one's parts
// Files drawn at once: a gallery's thousands at once kept the page from answering for seconds
const PART = 240;
// Files in blocks of as many shown (the hidden ones among them, as they come): the browser skips
// each block out of view (lays out and paints none of it, nor watches its files as the list
// scrolls), rather than each file: watching thousands of them took a phone's every frame. As many
// as fill their rows, 1 to 6 to a row (in the grid, each block is a grid of its own).
const BLOCK = 240;
// A job's files in folders: a tool that names its files by their paths from the folder they all
// share (MEGA's folders, a host's, a manga's chapters) has them shown a folder at a time, as the
// download folder is: each folder with its files' count and size, and a box that chooses them all.
// (but not yt-dlp's, whose titles may have a "/": its tool says, ``folders``)
let byFolders = false;
const folderOf = (it) => (byFolders ? it.name.slice(0, Math.max(0, it.name.lastIndexOf("/"))) : "");
const baseOf = (it) => (byFolders ? it.name.slice(it.name.lastIndexOf("/") + 1) : it.name);
const parentOf = (path) => path.slice(0, Math.max(0, path.lastIndexOf("/")));
const join = (folder, name) => (folder && name ? `${folder}/${name}` : folder || name);
const baseName = (path) => path.slice(path.lastIndexOf("/") + 1);
const folderParts = (path) => (path ? path.split("/") : []);
/** Whether a folder (a job's file's) is the one shown or in it, all the way down. */
const under = (folder) => !here || folder === here || folder.startsWith(`${here}/`);
// How each window shows its files (a job's, the download folder's, or the trash's): as a list
// or a grid, so many per row, in which order
const PREFS = { job: "dlui.files", downloads: "dlui.explorer", trash: "dlui.trash" };
const prefs = () => PREFS[mode];
const defaultOrder = () => (mode === "job" ? "listed" : mode === "trash" && !binAt ? "-deleted" : "name");
const narrow = matchMedia("(max-width: 575.98px)").matches;
let view = "list";
let cols = 4;
let order = "listed"; // e.g. "name", or "-size": largest first
let drawn = order; // the order the files are in: the chosen one, or as listed while no file has its key
/** The window's own way of showing its files, as it was left. */
function loadPrefs() {
  view = storage.get(`${prefs()}.view`, "list").replace("big", "grid"); // ("big": 1.5's first builds)
  cols = storage.get(`${prefs()}.cols`, narrow ? 2 : 4);
  const def = defaultOrder();
  const was = storage.get(`${prefs()}.order`, def).replace("modified", "date"); // (3.3's)
  const ok = mode === "job" ? !["saved", "-saved", "deleted", "-deleted"].includes(was)
    : mode === "downloads" ? !["listed", "-listed", "duration", "-duration", "deleted", "-deleted"].includes(was)
    : !["listed", "-listed", "duration", "-duration", "saved", "-saved", "date", "-date"].includes(was);
  order = drawn = TITLES[was] && ok ? was : def;
}
// Files found while the dialog is open come at the end: they're drawn as listed meanwhile (and
// after, until an order is chosen), so that nothing drawn moves as they come.
let asListed = false;
let dirty = false; // files chosen or not by hand, since it opened or was saved
let saving = null; // the job whose choice is being saved
const binning = new Set(); // keys of currently-downloading items just trashed, waiting for SSE
const knownItems = new Map(); // idx -> item in downloads/trash, preserved across search queries
const RELOAD = 4000; // ms: the files fetched again at most so often as the job finds sizes, say
let lastLoad = 0;
let later = null; // a fetch of the files, due once RELOAD has passed
let measured = ""; // the view and number per row whose files' height is known (--file-h)
// A key chosen anew starts the way most wanted: names A to Z, the largest, newest, longest first.
const START = { listed: "listed", name: "name", size: "-size", date: "-date", saved: "-saved", deleted: "-deleted", duration: "-duration" };
const TITLES = {
  listed: "As listed", "-listed": "As listed, reversed", name: "Name, A to Z", "-name": "Name, Z to A",
  size: "Smallest first", "-size": "Largest first", date: "Oldest first", "-date": "Newest first",
  saved: "Saved earliest", "-saved": "Recently saved",
  deleted: "Deleted earliest", "-deleted": "Recently deleted",
  duration: "Shortest first", "-duration": "Longest first",
};
// Whether downloaded files, deleted ones (including in the trash), those the site no longer has,
// chosen and unchosen ones, and those with no picture or no clips are shown: for every job's files.
const show = {
  done: storage.get("dlui.files.show-done", true),
  deleted: storage.get("dlui.files.show-deleted", true),
  gone: storage.get("dlui.files.show-gone", true),
  selected: storage.get("dlui.files.show-selected", true),
  unselected: storage.get("dlui.files.show-unselected", true),
  nothumb: storage.get("dlui.files.show-nothumb", true),
  nopreview: storage.get("dlui.files.show-nopreview", true),
};
const SHOWN = {
  done: "downloaded files", deleted: "deleted files", gone: "unavailable files",
  selected: "selected files", unselected: "unselected files",
  nothumb: "files with no thumbnail", nopreview: "files with no preview",
};
const isDeleted = (it) => !it.done && Boolean(it.deleted || it.trashed);

const job = () => state.jobs.get(jobId);
/** Whether the files can be sorted by a key: as listed, and by length, a job's alone; saved,
 * the download folder's alone; deleted, the trash's alone; by the others, once some file has it. */
const has = (key) => (mode === "job" ? key === "listed" || key === "name" || (!["saved", "deleted"].includes(key) && items.some((it) => it[key] != null))
  : mode === "trash" ? key === "name" || (["size", "deleted", "date"].includes(key) && items.some((it) => it[key] != null))
  : key === "name" || ((key === "size" || key === "date" || key === "saved") && items.some((it) => it[key] != null)));
/** Whether the running job is on this file now. */
const busy = (it) => mode === "job" && !it.folder && job()?.status === "running"
  && (job().stats?.downloading || []).includes(it.key);
/** A file of the download folder's address in the API: each name on its way encoded. */
const address = (rel) => rel.split("/").map(encodeURIComponent).join("/");
// Videos found here to have no clips: their files count as having none, as those the server found
// none of do (null).
const clipless = new Set();
/** A file's picture, if it has one (loaded by pump()). */
const picture = (it) => it.thumb && (mode === "job" ? `api/jobs/${jobId}/items/${it.idx}/thumb?v=${it.thumb}`
  : mode === "downloads" ? `api/thumbs/${address(it.rel)}?v=${it.thumb}`
  : `api/trash/${it.trash}/thumb?path=${encodeURIComponent(it.inner)}&v=${it.thumb}`);
/** A video's clip ``n``. */
const clipUrl = (it, n) => (mode === "job" ? `api/jobs/${jobId}/items/${it.idx}/preview/${n}?v=${it.preview}`
  : `api/clips/${n}/${address(it.rel)}?v=${it.preview}`);
/** Whether a file has no picture yet: none, or one not fetched yet (it has once it loads here). */
const noThumb = (it) => !it.pictured;
/** Whether a file has no clips to play: not a video, or one found to have none. */
const noPreview = (it) => !it.preview || clipless.has(`${jobId ?? mode} ${it.preview}`);

/** The window as the one asked for: its title's way, its buttons, how it shows files. */
function setMode(next) {
  mode = next;
  going = null;
  asListed = false; // (these were the last window's alone)
  dirty = false;
  lastPicked = null;
  modalEl.dataset.window = mode;
  loadPrefs();
  stopPolling();
  got = false;
  modalEl.classList.remove("listing");
  $("#files-more").classList.add("d-none"); // (a job's, being listed)
  for (const el of modalEl.querySelectorAll("[data-mode]")) el.classList.toggle("d-none", !el.dataset.mode.split(" ").includes(mode));
  $("#files-filter").value = "";
  showView();
  showOrder();
}

/** Open the dialog. A job's files are listed if they aren't yet; the job carries on
 * meanwhile, and a finished one stays finished until files it lacks are chosen. */
export async function openFiles(id) {
  const target = state.jobs.get(id);
  if (!target) return;
  setMode("job");
  jobId = id;
  here = "";
  trail = [];
  trim(modalEl, 0);
  binning.clear();
  knownItems.clear();
  const tool = state.tools.find((t) => t.id === target.tool);
  one = Boolean(tool?.one_file);
  byFolders = Boolean(tool?.folders);
  folderNumbers.clear();
  for (const el of [$("#files-filter"), $("#files-shown"), ...modalEl.querySelectorAll("[data-select]")]) el.disabled = one;
  showEyes();
  items = [];
  open = true;
  render(); // no files of the last job meanwhile
  more(target.listing);
  // As tall as it gets while its files are being listed (and until it's closed): nothing moves
  // as they come.
  modalEl.classList.toggle("listing", target.listing?.state !== "ready");
  heading(target);
  $("#files-filter").value = "";
  modal.show();
  let { listing } = target;
  try { // listed (or its sizes found) first; not again for one that couldn't be (Refresh files: in its card's options)
    if (listing?.state !== "error" && (listing?.state !== "ready" || !listing.looked_up)) {
      ({ listing } = await api(`/jobs/${id}/list`, { method: "POST" }));
    }
  } catch (e) {
    toast(e.message);
  }
  if (id === jobId) load(listing, true); // (else something else is shown by now)
}

/** The files again, soon: at most every RELOAD ms. */
function reload() {
  clearTimeout(later);
  const wait = lastLoad + RELOAD - performance.now();
  if (wait <= 0) return load();
  later = setTimeout(() => { later = null; load(); }, wait);
}

let loads = 0; // the files asked for last: an answer to an earlier ask that comes later is old
/** The job's files, drawn; ``check``: first, those downloaded that were deleted since aren't. */
async function load(listing = job()?.listing, check = false) {
  if (mode !== "job") return; // (it shows the download folder now, say: as the viewer's Undo comes)
  const finding = listing?.state === "listing" && listing.found > 0; // shown as they're found
  if (listing?.state === "listing") modalEl.classList.add("listing");
  if (listing?.state !== "ready" && !finding) {
    items = [];
    more(listing);
    list.className = "";
    tiles = null;
    placed = [];
    ready = 0;
    drawing += 1;
    list.innerHTML = `<div class="p-3 small ${listing?.state === "error" ? "text-danger-emphasis" : "text-body-secondary"}">${
      listing?.state === "error" ? esc(listing.error)
      : listing ? `<span class="spinner-border spinner-border-sm"></span> ${listing.in_line ? "In line to list files…" : "Listing files…"}`
      : "This job's files can't be listed."}</div>`;
    filter();
    summarize();
    return;
  }
  const id = jobId;
  const ask = ++loads;
  clearTimeout(later);
  later = null;
  lastLoad = performance.now();
  let fresh;
  try {
    fresh = await api(`/jobs/${id}/items${check ? "?check=true" : ""}`);
  } catch (e) {
    toast(e.message);
    return;
  }
  if (id !== jobId || ask !== loads) return; // the dialog moved on meanwhile, or asked again
  // A new listing starts from its choice (a finished job's from what it has, and those that failed,
  // to try again: choosing more re-opens it). Files found meanwhile, or new ones of a job listed
  // again, come at its end, as the job has them if all those here are chosen (else not, as the job
  // takes them once the choice is saved); the rest keep what's chosen here.
  const finished = FINISHED.has(job()?.status);
  const choice = (it) => it.done || (it.selected && (!finished || it.failed) && !it.gone);
  const again = items.length && items.every((it, i) => fresh[i]?.key === it.key);
  const listed = fresh.length !== items.length;
  const added = fresh.slice(items.length);
  if (listed && again) {
    const all = items.every((it) => it.gone || chosen.has(it.idx));
    for (const it of added.filter(choice)) if (all || it.done) chosen.add(it.idx);
  } else if (listed) {
    chosen = new Set(fresh.filter(choice).map((it) => it.idx));
  }
  const before = new Map(items.map((it) => [it.idx, it]));
  for (const it of fresh) {
    const was = before.get(it.idx);
    if (!was) continue;
    if ((it.trashed && !was.trashed) || (it.deleted && !was.deleted)) chosen.delete(it.idx); // (gone meanwhile)
    else if (it.done && !was.done) chosen.add(it.idx); // (downloaded, or put back, meanwhile)
  }
  items = fresh;
  asListed ||= finding;
  more(listing);
  if (!listed) return update(); // sizes found, files downloaded: in place, keeping what is chosen
  // Those found meanwhile in the folder shown: drawn at its end; in another (a new one, say), anew
  if (!again || drawn !== "listed" || nameQuery() || added.some((it) => folderOf(it) !== here)) return render();
  append(added);
  update();
}

/** Draw the files found meanwhile at the end, after those drawn, which stay put. */
function append(added) {
  const idle = ready === placed.length; // (no parts left to draw: these are next)
  placed.push(...added.map((it) => it.idx));
  if (idle) drawPart(drawing);
}

// The download folder (or the trash), listed again every second while the window shows it (a
// search's every few seconds: it looks through every folder below), each file and folder numbered
// once for all while it's open (by its path, or its trash entry's id), so that what changes is
// drawn again in place. The download folder's is asked whether it's as it was (its tag: 304), and
// while it is, it's asked a little less often each time, up to every few seconds.
const POLL = 1000;
const POLL_MOST = 5000;
const POLL_SEARCH = 3000;
let polling = null;
let tag = null; // {of: "path\nsearch", etag}: the download folder's listing as last taken
let unchanged = 0; // the polls in a row that found it so
let open = false; // (the window is open: polling goes on till it's closed)
let byIdx = new Map(); // (the download folder's, or the trash's: by number)
const numbers = new Map(); // path (or trash id) -> number
const numberOf = (key) => numbers.get(key) ?? numbers.set(key, numbers.size).get(key);
let failing = false; // (a failed listing is said once, until one works again)

function stopPolling() {
  clearTimeout(polling);
  polling = null;
}

function poll() {
  stopPolling();
  if (mode === "job" || !open) return;
  polling = setTimeout(() => {
    polling = null;
    if (document.visibilityState === "hidden") return poll(); // (not while the page isn't seen)
    (mode === "trash" ? listBin() : listFolder(at(), false, true)).finally(poll);
  }, mode !== "downloads" ? POLL : nameQuery() ? POLL_SEARCH : Math.min(POLL * 2 ** unchanged, POLL_MOST));
}

/** Open the download folder, at ``to`` if given, else at the folder it was at last. */
export function openDownloads(to) {
  const target = typeof to === "string" ? to : null;
  remember = target == null;
  trail = [];
  trim(modalEl, 0);
  if (mode !== "downloads" || !open) {
    setMode("downloads");
    jobId = null;
    one = false;
    here = target ?? storage.get("dlui.explorer.path", "");
    for (const el of [$("#files-filter"), ...modalEl.querySelectorAll("[data-select]")]) el.disabled = false;
    items = [];
    byIdx = new Map();
    knownItems.clear();
    chosen = new Set();
    render();
  } else if (target != null) {
    here = target;
    going = null;
    got = false; // (listed anew: not "empty" meanwhile)
    items = [];
    byIdx = new Map();
    knownItems.clear();
    chosen = new Set();
    render(true);
  }
  heading();
  open = true;
  modal.show();
  listFolder().finally(poll);
}

/** A folder of the download folder (the one shown, again, by default; a search's finds, while
 * there's one); one that's gone, the folder it was in. ``polled``: as it's listed again by itself
 * (as it was: nothing changes). */
async function listFolder(to = at(), top = false, polled = false) {
  const ask = ++loads;
  const query = nameQuery();
  if (to !== here) going = to;
  const of = `${to}\n${query}`;
  let answer;
  try {
    const since = polled && got && tag?.of === of ? tag.etag : null;
    const asked = await api(`/files?path=${encodeURIComponent(to)}${query ? `&search=${encodeURIComponent(query)}` : ""}`,
      { since, withHeaders: true });
    if (ask !== loads || mode !== "downloads") return;
    if (asked.body === null) { // (as it was)
      unchanged += 1;
      failing = false;
      return;
    }
    answer = asked.body;
    tag = { of: `${answer.path}\n${query}`, etag: asked.headers.get("ETag") };
  } catch (e) {
    if (ask !== loads || mode !== "downloads") return;
    if (e.status === 404 && to) return listFolder(parentOf(to), top);
    going = null;
    if (!failing) toast(e.message);
    failing = true;
    return;
  }
  if (ask !== loads || mode !== "downloads" || query !== nameQuery()) return;
  unchanged = 0;
  failing = false;
  going = null;
  const moved = answer.path !== here;
  here = answer.path;
  if (remember) storage.set("dlui.explorer.path", here);
  const backTo = trail.findLastIndex((t) => t.mode === "downloads" && t.path === here);
  if (backTo !== -1) {
    trail.length = backTo;
    trim(modalEl, trail.length);
  }
  if (moved) heading();
  take(answer.entries.map((e) => {
    const where = e.path || "";
    const rel = join(join(here, where), e.name);
    return { ...e, idx: numberOf(rel), rel, key: rel, where, date: e.modified };
  }), moved, top);
}

/** What's in the trash, the last deleted first (each one's deleted time: when it was); or in a folder
 * in it, as the download folder's are listed (``binAt``). One gone meanwhile (all of it put back, or
 * purged): the one above. */
async function listBin() {
  const ask = ++loads;
  const there = binAt;
  let answer;
  try {
    answer = await api(there ? `/trash/${there.id}/files?path=${encodeURIComponent(there.inner)}` : "/trash");
  } catch (e) {
    if (ask !== loads || mode !== "trash" || there !== binAt) return;
    if (there && e.status === 404) return goBin(binUp(there)); // (emptied, or gone: the one above)
    if (!failing) toast(e.message);
    failing = true;
    return;
  }
  if (ask !== loads || mode !== "trash" || there !== binAt) return;
  failing = false;
  if (!there) kept = answer.entries[0] && Math.round((Date.parse(answer.entries[0].expires_at) - Date.parse(answer.entries[0].deleted_at)) / 864e5);
  heading();
  if (there) {
    take(answer.entries.map((e) => {
      const inner = join(there.inner, e.name);
      return { ...e, idx: numberOf(`trash:${there.id}:${inner}`), key: `${there.id}:${inner}`, trash: there.id, inner, date: e.modified };
    }), false);
    return;
  }
  take(answer.entries.map((e) => ({
    ...e, idx: numberOf(`trash:${e.id}`), key: e.id, where: parentOf(e.path) || "Downloads", deleted: e.deleted_at,
    trash: e.id, inner: "",
  })), false);
}

/** A place in the trash shown (``to``: a folder in it; null, its own list), a step taken there for
 * the back gesture, unless it's back there (``fromBack``) or up. */
function goBin(to, fromBack = false) {
  const depth = (place) => (place ? 1 + folderDepth(place.inner) : 0);
  if (!fromBack) {
    const backTo = trail.findLastIndex((t) => t.mode === "trash" && t.path === binKey(to));
    if (backTo !== -1) {
      trail.length = backTo;
      trim(modalEl, trail.length);
    } else if (depth(to) > depth(binAt)) {
      if (step(modalEl)) trail.push({ mode: "trash", path: binKey(binAt), at: binAt });
    } else {
      while (trail.length && trail.at(-1).mode === "trash" && depth(trail.at(-1).at) >= depth(to)) trail.pop();
      trim(modalEl, trail.length);
    }
  }
  binAt = to;
  got = false; // (listed anew: not "empty" meanwhile)
  items = [];
  byIdx = new Map();
  knownItems.clear();
  chosen = new Set();
  $("#files-filter").value = ""; // (a search is for the folder it was typed in)
  render(true);
  heading();
  listBin();
}
let kept = 0; // days things stay in the trash (as the server keeps them)

/** The download folder's files (or the trash's), as listed now: drawn anew if others are there
 * (or it's another folder: ``moved``), else in place; those chosen that are gone, not anymore. */
function take(fresh, moved, top = false) {
  const first = !got;
  got = true;
  const same = !moved && fresh.length === items.length && fresh.every((it) => byIdx.has(it.idx));
  const key = drawn.replace("-", "");
  const changed = same && (key === "size" || key === "saved" || key === "deleted")
    && fresh.some((it) => byIdx.get(it.idx)?.[key] !== it[key]);
  const differ = same ? fresh.filter((it) => !alike(byIdx.get(it.idx), it)).map((it) => it.idx) : [];
  items = fresh;
  byIdx = new Map(fresh.map((it) => [it.idx, it]));
  if (moved) {
    chosen.clear();
    knownItems.clear();
  }
  for (const it of fresh) knownItems.set(it.idx, it);
  if (!nameQuery() || mode !== "downloads") { // keep checkmarks outside search results in Downloads
    for (const idx of chosen) if (!byIdx.has(idx)) chosen.delete(idx); // (gone)
    for (const idx of knownItems.keys()) if (!byIdx.has(idx)) knownItems.delete(idx);
  }
  const want = !asListed && has(order.replace("-", "")) ? order : defaultOrder();
  if (!same || changed || drawn !== want || top) render(moved || top);
  else if (differ.length || first) update(differ); // (as it was: nothing to draw again)
}

/** Whether two listings of a file (or a folder) say the same of it. */
function alike(was, now) {
  if (!was) return false;
  const keys = Object.keys(now);
  return keys.length === Object.keys(was).length && keys.every((k) => was[k] === now[k]
    || (typeof now[k] === "object" && JSON.stringify(was[k]) === JSON.stringify(now[k])));
}

/** Show a folder: the download folder's, or a job's (its files' names). */
function go(to, fromBack = false) {
  if (mode === "trash") return;
  const cur = at();
  if (!fromBack) {
    const backTo = trail.findLastIndex((t) => t.mode === mode && t.path === to);
    if (backTo !== -1) {
      trail.length = backTo;
      trim(modalEl, trail.length);
    } else if (folderDepth(to) > folderDepth(cur)) {
      if (step(modalEl)) trail.push({ mode, path: cur });
    } else if (folderDepth(to) < folderDepth(cur)) {
      while (trail.length && trail.at(-1).mode === mode && folderDepth(trail.at(-1).path) >= folderDepth(to)) {
        trail.pop();
      }
      trim(modalEl, trail.length);
    }
  }
  $("#files-filter").value = ""; // (a search is for the folder it was typed in)
  const lost = !modalEl.contains(document.activeElement) || !document.activeElement.isConnected;
  const done = mode === "downloads" ? listFolder(to) : Promise.resolve(((here = to), heading(job()), render(true)));
  // (the folder tapped, drawn anew: what has the focus is its first, for keys)
  done.then(() => lost || !modalEl.contains(document.activeElement) ? list.querySelector("[data-idx]")?.focus({ preventScroll: true }) : null);
}

/** The trash, or the download folder again (the folder it was at). */
function openBin(open = mode !== "trash", fromBack = false, backTo = null) {
  const from = at();
  binAt = null;
  setMode(open ? "trash" : "downloads");
  items = [];
  byIdx = new Map();
  knownItems.clear();
  chosen = new Set();
  if (open) {
    if (!fromBack && step(modalEl)) trail.push({ mode: "downloads", path: from });
  } else if (backTo != null) {
    here = backTo;
  } else {
    while (trail.at(-1)?.mode === "trash") trail.pop(); // (its folders: left with it)
    const prev = trail.at(-1)?.mode === "downloads" ? trail.pop() : null;
    here = prev ? prev.path : remember ? storage.get("dlui.explorer.path", "") : here;
    if (!fromBack) trim(modalEl, trail.length);
  }
  render(true);
  heading();
  (open ? listBin() : listFolder()).finally(poll);
}

/** Draw the next ``count`` files placed (as ordered, or found since) at the list's end, then the
 * others a part at a time, each in a task of its own so that the page answers meanwhile (``later``:
 * such a part, whose files are shown or hidden as it's drawn). */
function drawPart(mine, count = PART, later = false) {
  if (mine !== drawing) return; // (drawn anew since)
  const part = placed.slice(ready, ready + count);
  ready += part.length;
  place(list, part);
  if (later) filter(part);
  if (ready < placed.length) setTimeout(() => drawPart(mine, PART, true));
}

/** Files numbered ``idxs`` drawn at the end of ``box`` (the list): in its last block while it has
 * room for more shown, then in new ones; shown or hidden as they come. */
function place(box, idxs) {
  let block = box.lastElementChild?.classList.contains("files-block") ? box.lastElementChild : null;
  let room = block ? BLOCK - countShown(block) : 0;
  let made = []; // {html, hidden, awaiting} of those going in the block being filled
  const flush = () => {
    if (!made.length) return;
    block.insertAdjacentHTML("beforeend", made.map((m) => m.html).join(""));
    const els = [...block.children].slice(-made.length);
    for (const el of els) some(el);
    made.forEach((m, k) => {
      if (!m.hidden) return;
      els[k].classList.add("d-none");
      els[k].classList.toggle("awaiting", m.awaiting); // its picture's fetched all the same
    });
    fit(block);
    made = [];
  };
  for (const idx of idxs) {
    const it = entryOf(idx);
    const [other, hidden] = hides(it);
    if (!block || (!hidden && room === 0)) {
      flush();
      block = newBlock();
      box.append(block);
      room = BLOCK;
    }
    const html = draw(it);
    shown.set(idx, html);
    made.push({ html, hidden, awaiting: !other && !!it.thumb });
    if (!hidden) room -= 1;
  }
  flush();
  tiles = null;
  waiting = null; // (their pictures, to load)
}

/** A new block, empty. */
function newBlock() {
  const block = document.createElement("div");
  block.className = "files-block";
  return block;
}

/** How many of a block's files are shown. */
function countShown(block) {
  let n = 0;
  for (const tile of block.children) n += !tile.classList.contains("d-none");
  return n;
}

/** A block, as high as its rows of files shown, until it's been shown (then as it was); none
 * while they're all hidden. */
function fit(block) {
  const n = countShown(block);
  block.style.setProperty("--rows", view === "list" ? n : Math.ceil(n / cols));
  block.classList.toggle("d-none", !n);
}

/** A box's blocks (the list's, or a folder's) from the first of ``changed`` on, as files in them
 * were shown or hidden (``many``: more than a block's): as many shown in each again but the last,
 * so that each fills its rows and is as high as it was (its height kept from when it was last
 * shown, until it's shown again). A few: those at the ends of the blocks move over to the next or
 * the last, as few as that takes (what's in view stays put); many: each block filled anew, in
 * turn. */
function rebalance(box, changed, many) {
  const blocks = [...box.children].filter((el) => el.classList.contains("files-block"));
  const from = blocks.findIndex((b) => changed.has(b));
  if (from < 0) return;
  if (many) {
    const files = blocks.slice(from).flatMap((b) => [...b.children]);
    let i = from, n = 0;
    let block = blocks[i];
    let part = [];
    for (const tile of files) {
      const on = !tile.classList.contains("d-none");
      if (on && n === BLOCK) { // the next block's first
        block.append(...part);
        block = blocks[++i] ?? block.parentElement.insertBefore(newBlock(), block.nextSibling);
        if (!blocks.includes(block)) blocks.splice(i, 0, block);
        part = [];
        n = 0;
      }
      part.push(tile);
      n += on;
    }
    block.append(...part);
  } else {
    for (let i = from; i < blocks.length; i++) {
      const block = blocks[i];
      let n = countShown(block);
      if (n > BLOCK) { // those past its BLOCK-th shown, to the next block's start
        let k = 0, cut = block.firstElementChild;
        for (; cut; cut = cut.nextElementSibling) if (!cut.classList.contains("d-none") && ++k > BLOCK) break;
        const moving = [];
        for (let t = cut; t; t = t.nextElementSibling) moving.push(t);
        if (!blocks[i + 1]) blocks.push(block.parentElement.insertBefore(newBlock(), block.nextSibling));
        blocks[i + 1].prepend(...moving);
      }
      for (let j = i + 1; j < blocks.length && n < BLOCK; j++) { // too few: the next ones' first
        for (let t = blocks[j].firstElementChild; t && n < BLOCK; t = blocks[j].firstElementChild) {
          block.append(t);
          n += !t.classList.contains("d-none");
        }
      }
    }
  }
  for (const b of blocks) {
    if (!b.firstElementChild) b.remove(); // (emptied)
    else fit(b);
  }
}


/** Under the files, while more are being found: how many there are so far. */
function more(listing) {
  const finding = listing?.state === "listing" && listing.found > 0;
  $("#files-more").classList.toggle("d-none", !finding);
  if (finding) $("#files-more-count").textContent = listing.found.toLocaleString();
}

/** Draw every file (and folder) of the folder shown, in the chosen order; ``top``: from the top
 * (another folder). */
function render(top = false) {
  stopClips();
  drawn = !asListed && has(order.replace("-", "")) ? order : defaultOrder();
  if (top) body.scrollTop = 0;
  list.className = view === "list" ? "list-group list-group-flush" : "files-grid";
  list.style.setProperty("--cols", cols);
  if (measured !== `${view} ${cols}`) list.style.removeProperty("--file-h"); // (another view's)
  // At first, as many as reach as far down as the list is scrolled (by a file's height, once it's
  // known), so that it stays there
  const height = parseFloat(list.style.getPropertyValue("--file-h"));
  const rows = height ? Math.ceil((body.scrollTop + body.clientHeight) / height) : 0;
  extra = gather();
  placed = sorted().map((it) => it.idx);
  // (what had the focus keeps it, where it's drawn again: else the window, for keys such as Esc)
  const had = list.contains(document.activeElement) && document.activeElement;
  const was = had && [Number(had.closest("[data-idx]")?.dataset.idx), had.matches("input")];
  shown = new Map();
  ready = 0;
  list.replaceChildren();
  tiles = null;
  drawPart(++drawing, Math.max(PART, rows * (view === "list" ? 1 : cols)));
  if (was) (was[1] ? document.getElementById(`file-${was[0]}`) : tileMap().get(was[0]))?.focus({ preventScroll: true });
  // (not while the viewer, or a question, is over it: theirs)
  if (open && !document.querySelector("dialog[open]") && !modalEl.contains(document.activeElement)) modalEl.focus({ preventScroll: true });
  showOrder();
  filter();
  summarize();
}

/** Redraw the files (and folders) that changed, where they are (those numbered ``only``, if
 * given: the download folder's, or the trash's, as listed again). */
function update(only) {
  if (mode === "job") {
    for (const it of items) {
      if (!busy(it)) binning.delete(it.key);
      if (it.done || (busy(it) && !binning.has(it.key))) chosen.add(it.idx);
      else if (it.gone) chosen.delete(it.idx);
    }
    extra = gather(); // (each folder's counts, as its files are now)
  }
  redraw(only);
  if (clips && !clips.tile.isConnected) stopClips(); // its tile was drawn anew
  showOrder(); // e.g. sizes found: Size offered
  filter(only);
  summarize();
}

/** A job's folders (and ".."), counted again as their files are shown or hidden now (by the eyes,
 * or as pictures come), and those whose boxes or buttons changed drawn anew; then each shown or
 * hidden, as the eyes leave them. */
function refolder(only) {
  if (mode === "job") {
    extra = gather();
    redraw([...extra.keys()]);
  }
  filter(only && [...only, ...extra.keys()]);
}

/** Draw anew those drawn that changed (those numbered ``only``, else all of them), in their place. */
function redraw(only) {
  for (const [idx, el] of only ? only.map((n) => [n, tileMap().get(n)]) : tileMap()) {
    const it = el && entryOf(idx);
    if (!it) continue; // (still to be drawn, as it is then; or gone: drawn anew next)
    const html = draw(it);
    if (shown.get(idx) === html) continue;
    shown.set(idx, html);
    const tmp = document.createElement("template");
    tmp.innerHTML = html;
    const fresh = tmp.content.firstElementChild;
    for (const cls of ["d-none", "awaiting"]) fresh.classList.toggle(cls, el.classList.contains(cls)); // (as it was, till filter says)
    const focusedInput = el.querySelector("input") === document.activeElement;
    const focusedRow = !focusedInput && el.contains(document.activeElement);
    el.replaceWith(fresh);
    some(fresh);
    tiles.set(idx, fresh); // (in its place in the map's order too)
    waiting = null; // (its picture, if it's still to load)
    if (focusedInput) document.getElementById(`file-${idx}`)?.focus({ preventScroll: true });
    else if (focusedRow) fresh.focus({ preventScroll: true });
  }
}

/** A folder's box, some of whose files are chosen: neither ticked nor not (markup can't say). */
function some(el) {
  for (const box of el.matches("[data-some]") ? [el] : el.querySelectorAll("[data-some]")) box.indeterminate = true;
}

// A job's folders, numbered once for all while its files are shown
const folderNumbers = new Map();
const folderIdx = (path) => folderNumbers.get(path) ?? folderNumbers.set(path, EXTRA + 1 + folderNumbers.size).get(path);

/** The folders shown among the files, and "..": by number. "..", in a folder (but while searching:
 * every match comes from below it); a job's folders, made of its files' names: those in the folder
 * shown, or, searching, every folder under it whose name has the text. Each with its files (all the
 * way down): how many, how big, the newest one's date, the first one listed, how many are shown
 * (by the eyes), and how many of those that can be chosen are. */
function gather() {
  const found = new Map();
  const query = nameQuery();
  if (here && !query && mode !== "trash") found.set(EXTRA, { idx: EXTRA, up: true, name: "..", to: parentOf(here) });
  if (binAt && !query && mode === "trash") found.set(EXTRA, { idx: EXTRA, up: true, name: "..", to: binUp(binAt) });
  if (mode !== "job" || one) return found;
  const nameMatches = (path) => path.slice(path.lastIndexOf("/") + 1).toLowerCase().includes(query);
  for (const it of items) {
    const folder = folderOf(it);
    if (!folder || folder === here || !under(folder)) continue;
    const below = (here ? folder.slice(here.length + 1) : folder).split("/");
    const paths = !query ? [join(here, below[0])]
      : below.map((_, i) => join(here, below.slice(0, i + 1).join("/"))).filter(nameMatches);
    const now = busy(it), picked = chosen.has(it.idx) || now;
    const [, hidden] = hides(it);
    const open = !(it.done || now || it.gone) && !hidden;
    for (const path of paths) {
      const idx = folderIdx(path);
      let f = found.get(idx);
      if (!f) {
        const where = parentOf(path);
        found.set(idx, f = {
          idx, folder: true, path, name: path.slice(path.lastIndexOf("/") + 1), first: it.idx,
          where: where === here ? "" : here ? where.slice(here.length + 1) : where,
          files: 0, size: 0, sized: true, date: null, picked: 0, pickedSize: 0, shown: 0, open: 0, on: 0, done: 0,
        });
      }
      f.files += 1;
      f.size += it.size || 0;
      f.sized &&= it.size != null;
      if (it.date && (!f.date || it.date > f.date)) f.date = it.date;
      f.picked += picked;
      if (picked) f.pickedSize += it.size || 0;
      f.shown += !hidden;
      f.open += open;
      f.on += open && picked;
      f.done += it.done; // (its 🗑: any of it downloaded)
    }
  }
  return found;
}

// Pictures load ahead of the scrolling, a few at a time: from the first one in view on down,
// then those above it, while the dialog is open (the server may have them already); and those of
// the files hidden for having no picture yet (No Thumbnail), from there on down only, each file
// shown as its picture comes (none above, which would move what's in view). Three:
// browsers open six connections to a server, and the page needs some for everything else. They
// wait while the clips of a video hovered or swiped across are on their way: those come first.
const LOADING = 3;
const body = list.parentElement; // it scrolls
const loaded = new Set(); // pictures' URLs: drawn again, they show at once
let loading = 0;
let clipping = 0; // clips on their way
// The pictures still to load, in the list's order: each {img, tile, seen} (seen: its tile shown;
// else it's awaiting its picture), and those shown apart. Found again only once what's drawn or
// shown changes (filter), not as each picture comes: a gallery's thousands of tiles, each time.
// Each picture is asked for once, from the first shown in view on: where the last look stopped
// (``after``, ``before``: those above it), from that same first one, as none before is left.
let waiting = null;

/** Each file's tile, by its number, in the list's order. */
function tileMap() {
  tiles ??= new Map([...list.querySelectorAll("[data-idx]")].map((el) => [Number(el.dataset.idx), el]));
  return tiles;
}

function pending() {
  if (waiting) return waiting;
  const all = [], seen = [], blocks = []; // blocks: those with pictures shown, from their first's (in seen)
  for (const block of list.querySelectorAll(".files-block")) {
    for (const tile of block.children) {
      const img = tile.querySelector("img[data-src]");
      const shows = img && !tile.classList.contains("d-none");
      if (!shows && !(img && tile.classList.contains("awaiting"))) continue;
      const pic = { img, tile, seen: shows, at: all.length };
      all.push(pic);
      if (!shows) continue;
      if (blocks.at(-1)?.block !== block) blocks.push({ block, from: seen.length });
      seen.push(pic);
    }
  }
  waiting = { all, seen, blocks };
  return waiting;
}

/** Of the tiles shown (``seen``, in ``blocks``), the first that reaches into view: its place among
 * all those whose pictures are to load. The blocks, then the tiles in the one there, go down the list
 * in its order, so this asks where a dozen of them are, not every one above. Blocks are laid out even
 * while what's in them isn't (out of view: content-visibility), so asking where they are lays out none
 * of them; and the tiles asked of are in the one in view. */
function firstInView(seen, blocks) {
  const top = body.getBoundingClientRect().top;
  let lo = 0;
  let hi = blocks.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (blocks[mid].block.getBoundingClientRect().bottom >= top) hi = mid;
    else lo = mid + 1;
  }
  let at = seen.length;
  if (lo < blocks.length) {
    at = blocks[lo].from;
    let end = lo + 1 < blocks.length ? blocks[lo + 1].from : seen.length;
    if (blocks[lo].block.getBoundingClientRect().top < top) { // (above the top too: where in it)
      while (at < end) {
        const mid = (at + end) >> 1;
        if (seen[mid].tile.getBoundingClientRect().bottom >= top) end = mid;
        else at = mid + 1;
      }
    }
  }
  return at < seen.length ? seen[at].at : 0;
}

function pump() {
  const cap = clipping ? 1 : LOADING;
  if (loading >= cap || !list.offsetParent) return; // (1 picture slot kept while clips load; none while shut)
  measure();
  const { all, seen, blocks } = pending();
  const left = (pic) => pic.img.dataset.src && pic.img.isConnected; // (not under way, nor drawn anew)
  // The first shown tile that reaches into view: as found last, while the list is scrolled as it was
  // (asking where tiles are lays them out again, as each picture comes)
  const view = waiting.view?.top === body.scrollTop && waiting.view.height === body.clientHeight ? waiting.view : null;
  const first = view ? view.first : firstInView(seen, blocks);
  waiting.view = { top: body.scrollTop, height: body.clientHeight, first };
  const next = []; // from there on down (those awaiting their pictures too), then those shown above
  const from = (look) => (look?.first === first ? look.i : null); // (where the last look from there stopped)
  let i = from(waiting.after) ?? first;
  for (; i < all.length && next.length < cap - loading; i++) if (left(all[i])) next.push(all[i].img);
  waiting.after = { first, i };
  let j = from(waiting.before) ?? 0;
  for (; j < first && next.length < cap - loading; j++) if (all[j].seen && left(all[j])) next.push(all[j].img);
  waiting.before = { first, i: j };
  for (const img of next) {
    const src = img.dataset.src;
    const settle = () => {
      loading -= 1;
      loaded.add(src);
      const idx = img.closest("[data-idx]")?.dataset.idx;
      if (idx != null && img.isConnected && entryOf(idx)) shown.set(Number(idx), draw(entryOf(idx))); // as it is
      pump();
    };
    loading += 1;
    img.removeAttribute("data-src");
    img.addEventListener("load", settle, { once: true });
    img.addEventListener("error", settle, { once: true });
    img.src = src;
  }
}

// Files out of view aren't laid out (content-visibility), taking the height of one that is until
// they're drawn: one in view, measured once the dialog shows them, for each view and number per row.
function measure() {
  const as = `${view} ${cols}`;
  if (measured === as) return;
  const box = body.getBoundingClientRect();
  const el = document.elementFromPoint(box.left + 24, box.top + 24)?.closest("#files-list [data-idx]");
  const height = el?.getBoundingClientRect().height;
  if (!height) return; // (none there: a gap, say; next time)
  measured = as;
  list.style.setProperty("--file-h", `${height}px`);
  if (waiting) waiting.view = null; // (the tiles out of view, as high as that now)
}

let scrolled = false;
body.addEventListener("scroll", () => {
  if (scrolled) return;
  scrolled = true;
  requestAnimationFrame(() => { scrolled = false; pump(); });
}, { passive: true });
modalEl.addEventListener("shown.bs.modal", pump);

// A video's clips, cut from across it, play one after another over its picture while the
// mouse rests on it, or on a touch screen once it's swiped across; the next one loads as one
// plays, and once the first is in, the others are fetched too, as many at once as the server cuts
// a download's (Settings: the last file's first), while pictures wait. Over the bottom of the picture, a dot stands for each clip that's cut, playing or not
// (the playing one's lit), and spins while one is being cut: tapped, that clip alone plays, over
// and over (until the next swipe, or the mouse comes back). The server cuts each as it's first
// asked for (the first files' first ones ahead). One it couldn't cut just now (503: its site
// didn't answer, say) isn't taken for the last (404), so they're fetched here, to see which,
// rather than by the video itself: those there are play in turn, and the others are asked for
// again, one at a time and less often while they still can't be cut; not before the server says
// (Retry-After: when MEGA's quota lets them come, used up on the job's profile). The server cuts the clips
// of the file asked for last first, then others' asked for before.
// The clips a video has, as Settings has them (previews.chosen); a short one, or one of unknown
// length, has one
const clipCount = () => state.queue.previews?.clip_places?.length || 5;
const SHORT = 12; // s: shorter, a video has one (previews.SHORT)
const RETRY = 3000; // ms before a clip is asked for again; twice as long each time, up to a minute
const atOnce = () => state.queue.previews?.clips_at_once || 2; // fetched at once (as cut)
let clips = null; // {tile, timer, wait, at, player: {loop, stop}}

/** Clip ``n``'s segment of its video's strip (faint, ``ghost``, while it isn't cut): tapped, that
 * clip plays over and over. */
const dot = (n, ghost = false) => `<button type="button" class="clip-dot${ghost ? " ghost" : ""}" data-n="${n}" style="grid-column: ${n + 1}"
  title="Play clip ${n + 1} over and over" aria-label="Play clip ${n + 1} over and over"></button>`;
/** A video's strip, under its picture, from the first: a segment for each clip it may have, back to
 * back as a timeline's, those not cut yet faint in their places. */
const dotsOf = (it) => `<span class="clip-dots" style="--slots: ${slots(it)}">${
  Array.from({ length: slots(it) }, (_, n) => dot(n, !(it.clips || []).includes(n))).join("")}</span>`;
/** The places for a video's dots: one for each clip it may have (a length unknown here may be found). */
const slots = (it) => (it.duration && it.duration < SHORT ? 1 : clipCount());

/** Play a video tile's clips one after another, or clip ``first`` over and over. */
function playClips(tile, first = -1) {
  const it = entryOf(tile.dataset.idx);
  const key = `${jobId ?? mode} ${it.preview}`; // (as noPreview() names it)
  const pic = tile.querySelector(".pic");
  const clipsOf = clipCount(); // (as Settings had them as it started)
  let count = clipsOf; // how many it has: fewer once the server says one past the last isn't there
  const had = new Set(it.clips); // those cut
  const asked = new Map(); // those on their way: how many fetches of each
  const failed = new Set(); // those it couldn't cut just now, the first to fail first
  let retry = null; // the next try of one of them: {timer, fetching}
  let wait = RETRY;
  let notBefore = 0; // when the server said to ask again (Retry-After: MEGA's quota, used up)
  let playing = null; // the clip shown; ended, it holds its last picture until the next plays
  let only = first; // the clip that plays over and over, once its dot is tapped
  let stopped = false;
  const url = (n) => clipUrl(it, n);
  const get = (n, signal) => {
    asked.set(n, (asked.get(n) || 0) + 1);
    clipping += 1;
    paint();
    return fetch(url(n), { signal })
      .then((res) => {
        if (res.ok) return res.blob();
        const after = Number(res.headers.get("Retry-After")); // (s)
        if (after > 0) notBefore = Date.now() + after * 1000;
        return Promise.reject(res.status);
      })
      .then((blob) => {
        cut(n);
        return blob;
      })
      .finally(() => {
        if (asked.get(n) > 1) asked.set(n, asked.get(n) - 1);
        else asked.delete(n);
        if (!stopped) {
          paint();
          more(); // the others, once one is in
        }
        if (!--clipping) pump(); // then the pictures
      });
  };
  const fetching = new AbortController(); // the clips' fetches, stopped with the player
  const blobs = new Map(); // n -> clip n's fetch: here, or on its way (one that failed: forgotten)
  const clip = (n) => {
    if (!blobs.has(n)) {
      blobs.set(n, get(n, fetching.signal));
      blobs.get(n).catch(() => blobs.delete(n)); // (asked for again when it's next wanted)
    }
    return blobs.get(n);
  };
  let dots = tile.querySelector(".clip-dots"); // (drawn with its tile)
  if (!dots) {
    dots = Object.assign(document.createElement("span"), { className: "clip-dots" });
    pic.after(dots); // (under its picture)
    dots.style.setProperty("--slots", slots(it));
  }
  const start = Math.max(first, 0);
  let next = load(start); // null while none is to be had
  // Once it's in (if the video's still wanted), the others, in their order, a few at a time.
  const rest = Array.from({ length: clipsOf - 1 }, (_, k) => (start + k + 1) % clipsOf);
  function more() {
    while (!stopped && asked.size < atOnce() && rest.length) {
      const n = rest.shift();
      if (n >= count || blobs.has(n) || failed.has(n)) continue;
      clip(n).catch((status) => status === 404 && n > 0 && last(n)); // (one past the last)
    }
  }

  function load(n) {
    const video = Object.assign(document.createElement("video"), { muted: true, playsInline: true, preload: "auto" });
    video.dataset.n = n;
    video.addEventListener("canplay", () => video === next && (!playing || playing.ended || only === n) && swap(), { once: true });
    video.addEventListener("ended", () => video === playing && next?.readyState >= 3 && swap());
    clip(n)
      .then((blob) => { if (!stopped && video === next) video.src = URL.createObjectURL(blob); })
      .catch((status) => video === next && !stopped && missing(n, status)); // (or the network's error)
    return video;
  }
  /** A segment for each clip it may have: those cut, the playing one's lit, a striped one for each
   * being cut, a faint one for each other. */
  function paint() {
    const places = Math.min(count, Number(dots.style.getPropertyValue("--slots")) || clipsOf);
    dots.style.setProperty("--slots", places); // (fewer, once one past the last is found: each as wide)
    for (let n = 0; n < clipsOf; n++) {
      let el = dots.querySelector(`[data-n="${n}"]`);
      const ghost = !had.has(n) && !asked.has(n);
      if (n >= places) {
        el?.remove();
        continue;
      }
      if (!el) {
        dots.insertAdjacentHTML("beforeend", dot(n)); // (in its own place)
        el = dots.lastElementChild;
      }
      el.classList.toggle("ghost", ghost);
      el.classList.toggle("wait", !had.has(n) && asked.has(n));
      el.classList.toggle("on", playing?.dataset.n === String(n));
    }
  }
  /** Clip ``n`` is cut: its dot stays, also when the file is drawn again (as it's drawn now). */
  function cut(n) {
    had.add(n);
    const now = entryOf(it.idx);
    if (now?.preview !== it.preview || now.clips.includes(n)) return;
    now.clips = [...now.clips, n].sort((a, b) => a - b);
    shown.set(now.idx, draw(now));
  }
  /** Play clip ``n`` alone, over and over: at once if it's playing or here, else once it is. */
  function loop(n) {
    only = n;
    if (playing?.dataset.n === String(n)) {
      playing.loop = true;
      if (playing.ended) playing.play().catch(() => {});
      drop(next);
      next = null;
    } else if (next?.dataset.n !== String(n)) {
      drop(next);
      next = load(n);
    } else if (next.readyState >= 3) swap();
  }
  /** The clip to play after ``n``: the next that may be had, else ``n`` again; -1 if none. */
  function after(n) {
    for (let k = 1; k <= count; k++) {
      const m = (n + k) % count;
      if (!failed.has(m)) return m;
    }
    return -1;
  }
  function swap() {
    const old = playing;
    playing = next;
    playing.loop = Number(playing.dataset.n) === only;
    pic.append(playing);
    playing.play().catch(() => {});
    drop(old);
    next = playing.loop ? null : load(after(Number(playing.dataset.n)));
    paint();
  }
  function missing(n, status) {
    if (status === 404 && n === 0 && !playing) return none();
    if (n === only) only = -1; // not to be had just now: each in turn again
    if (status === 404 && n > 0) last(n);
    else { failed.add(n); tryAgain(); } // the others meanwhile
    const m = after(playing ? Number(playing.dataset.n) : n);
    next = m >= 0 ? load(m) : null;
  }
  /** None at all: not a video after all, so its file has no preview, nor a strip (its picture as
   * tall as any other's then). */
  function none() {
    tile.removeAttribute("data-preview");
    dots.remove();
    clipless.add(key);
    recount(Number(tile.dataset.idx));
    stopClips();
  }
  /** None from ``n`` on (a short video's). */
  function last(n) {
    count = Math.min(count, n);
    for (const m of failed) if (m >= count) failed.delete(m);
  }
  /** Ask for the first clip that couldn't be cut again, after a while; it plays in its turn
   * once it's there (the browser keeps it), or at once if none was to be had. */
  function tryAgain() {
    if (retry || stopped || !failed.size) return;
    const n = failed.values().next().value;
    const fetching = new AbortController();
    const timer = setTimeout(() => get(n, fetching.signal)
      .then(() => {
        if (stopped) return;
        failed.delete(n);
        wait = RETRY;
        if (only < 0) next ??= load(n);
      })
      .catch((status) => {
        if (stopped) return;
        if (status === 404 && n > 0) return last(n);
        if (status === 404 && !playing) return none();
        failed.delete(n); // to the back, and later
        failed.add(n);
        wait = Math.min(wait * 2, 60000);
      })
      .finally(() => {
        retry = null;
        tryAgain();
      }), Math.max(wait, notBefore - Date.now())); // (not before the server said)
    retry = { timer, fetching };
  }
  return {
    loop,
    stop() {
      stopped = true;
      clearTimeout(retry?.timer);
      retry?.fetching.abort();
      fetching.abort();
      drop(playing);
      drop(next);
      playing = next = null;
      asked.clear();
      paint(); // the segments of the clips that are cut, none lit, the others faint
    },
  };
}

/** Put a clip's video away, its picture let go (the clip stays fetched, for its turn). */
function drop(video) {
  if (!video) return;
  if (video.src.startsWith("blob:")) URL.revokeObjectURL(video.src);
  video.removeAttribute("src"); // and stop loading it
  video.load();
  video.remove();
}

function stopClips() {
  if (!clips) return;
  clearTimeout(clips.timer);
  clips.player?.stop();
  clips = null;
}

/** Play a tile's clips once it has been under the pointer for ``wait`` ms: a mouse's resting there
 * (``at``, where it is: each move further than REST_PX starts the wait over). */
function preview(tile, wait, at = null) {
  if (tile === clips?.tile) return;
  stopClips();
  clips = { tile, player: null, wait, at };
  startWait(clips);
}

/** Start the wait for a tile's clips (over, if it was under way). */
function startWait(played) {
  clearTimeout(played.timer);
  played.timer = setTimeout(() => { played.player = playClips(played.tile); }, played.wait);
}

// A segment tapped: its clip plays over and over, at once.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest(".clip-dot");
  if (!el) return;
  ev.preventDefault(); // the file stays chosen or not
  const tile = el.closest(".file-tile");
  if (clips?.tile === tile && clips.player) return clips.player.loop(Number(el.dataset.n));
  stopClips();
  clips = { tile, timer: null, player: playClips(tile, Number(el.dataset.n)) };
});

// A mouse plays a video's clips once it rests on it, REST ms moving REST_PX at most (a hand's
// tremor): moved across files, however slowly, it plays none.
const REST = 800;
const REST_PX = 4;
list.addEventListener("pointerover", (ev) => {
  const tile = ev.target.closest(".file-tile[data-preview]");
  if (ev.pointerType === "mouse" && tile) preview(tile, REST, { x: ev.clientX, y: ev.clientY });
});
list.addEventListener("pointermove", (ev) => {
  const played = clips;
  if (ev.pointerType !== "mouse" || !played?.at || played.player) return;
  if (Math.max(Math.abs(ev.clientX - played.at.x), Math.abs(ev.clientY - played.at.y)) <= REST_PX) return;
  played.at = { x: ev.clientX, y: ev.clientY }; // still moving: its wait starts over
  startWait(played);
});
list.addEventListener("pointerout", (ev) => {
  if (ev.pointerType === "mouse" && clips && !clips.tile.contains(ev.relatedTarget)) stopClips();
});

// On a touch screen, swiping sideways across videos plays the clips of the one under the finger;
// they play on once it lifts, until the next touch. Up and down, the dialog scrolls as ever
// (touch-action: pan-y), and a swipe doesn't choose or unchoose a file.
let swipe = null; // {x, y, sideways}: where the finger came down
let swiped = 0; // when the last swipe ended: a click it brings is no tap
list.addEventListener("pointerdown", (ev) => {
  if (ev.pointerType !== "touch" || ev.target.closest(".clip-dot")) return; // a dot: one clip plays on
  stopClips(); // a new touch: what played stops
  swipe = { x: ev.clientX, y: ev.clientY, sideways: false };
});
list.addEventListener("pointermove", (ev) => {
  if (ev.pointerType !== "touch" || !swipe) return;
  const dx = Math.abs(ev.clientX - swipe.x);
  swipe.sideways ||= dx > 10 && dx > Math.abs(ev.clientY - swipe.y);
  const under = swipe.sideways && document.elementFromPoint(ev.clientX, ev.clientY);
  const tile = under && under.closest(".file-tile[data-preview]");
  if (tile && list.contains(tile)) preview(tile, 150);
});
for (const type of ["pointerup", "pointercancel"]) {
  list.addEventListener(type, (ev) => {
    if (ev.pointerType !== "touch" || !swipe) return;
    if (swipe.sideways) swiped = performance.now();
    swipe = null;
  });
}
list.addEventListener("click", (ev) => {
  if (performance.now() - swiped > 400) return; // a tap
  ev.preventDefault(); // a swipe's own click: the file stays chosen or not
  ev.stopPropagation(); // nor is it downloaded now (⚡)
}, true);

/** What's shown in the folder, in the chosen order: "..", then its folders, then its files (by
 * size or saved time, folders and files together: the biggest or latest first, whatever it is). A
 * job's: those in the folder shown, or, searching, those under it whose names have the text; the
 * download folder's (or a search's finds) as listed; the trash's, those whose names have it.
 * Unknown last. */
function sorted() {
  const query = nameQuery();
  const files = mode === "job" ? items.filter(query ? (it) => under(folderOf(it)) && baseOf(it).toLowerCase().includes(query)
    : (it) => folderOf(it) === here)
    : mode === "trash" && query ? items.filter((it) => it.name.toLowerCase().includes(query)) : items;
  const all = [...[...extra.values()].filter((it) => it.folder), ...files];
  const key = drawn.replace("-", "");
  const dir = drawn.startsWith("-") ? -1 : 1;
  const value = (it) => (key === "listed" ? (it.folder ? it.first : it.idx) : it[key]);
  all.sort((a, b) => {
    if (key !== "size" && key !== "saved" && key !== "deleted" && Boolean(a.folder) !== Boolean(b.folder)) return a.folder ? -1 : 1;
    const x = value(a), y = value(b);
    if (x == null || y == null) return (x == null) - (y == null) || byName(a.name, b.name);
    const diff = key === "name" ? byName(x, y) : (x > y) - (x < y);
    return dir * diff || byName(a.name, b.name) || a.idx - b.idx;
  });
  const up = extra.get(EXTRA);
  return up ? [up, ...all] : all;
}

/** How far the running job is with a file: 0 to 1, or null if that isn't known. */
function progressOf(it) {
  const s = job()?.stats || {};
  const size = s.file_size || it.size;
  return size && s.file_bytes != null ? Math.min(s.file_bytes / size, 1) : null;
}

const ROUND = 2 * Math.PI * 8; // the ring's length (its radius: 8 of 20)
/** How much of the ring is left out: none of it, of a file downloaded. */
const gap = (p) => (ROUND * (1 - p)).toFixed(2);
const percent = (p) => (p == null ? "Downloading" : `${Math.floor(100 * p)}%`);

/** How far a file being downloaded is, as a ring where its ⚡ would be; Bootstrap's spinner while that
 * isn't known. */
function ring(it) {
  const p = progressOf(it);
  const shown = p == null ? '<span class="spinner-border text-primary"></span>'
    : `<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8"/><circle cx="10" cy="10" r="8" style="stroke-dashoffset: ${gap(p)}"/></svg>`;
  return `<span class="now ring${p == null ? " spinning" : ""}" role="img" title="${percent(p)}" aria-label="${percent(p)}">${shown}</span>`;
}

/** Move the rings of the files being downloaded along, in place (sliding, as a bar would). */
function tick() {
  for (const it of items.filter(busy)) {
    const el = tileMap().get(it.idx)?.querySelector(".ring");
    if (!el) continue;
    const p = progressOf(it);
    if ((p == null) !== el.classList.contains("spinning")) {
      el.outerHTML = ring(it); // known now, or no longer
    } else if (p != null) {
      el.querySelector("circle:last-child").style.strokeDashoffset = gap(p);
      el.title = percent(p);
      el.setAttribute("aria-label", percent(p));
    }
  }
}

// A file of the download folder (or the trash) with no picture: its kind's icon
const ICONS = {
  image: "bi-file-earmark-image", video: "bi-file-earmark-play", audio: "bi-file-earmark-music",
  pdf: "bi-file-earmark-pdf", page: "bi-filetype-html", text: "bi-file-earmark-text",
};
const iconOf = (it) => (mode === "job" ? (it.duration || it.preview ? "bi-film" : "bi-file-earmark")
  : ICONS[it.kind] || "bi-file-earmark");
const plural = (n, one) => `${n.toLocaleString()} ${one}${n === 1 ? "" : "s"}`;

/** Where something found by a search is (the folder it's in, from the one shown), or something in
 * the trash was: before what's said of it. */
function placeOf(it) {
  if (!nameQuery() && mode !== "trash") return "";
  const where = mode === "job" && !it.folder ? (here ? folderOf(it).slice(here.length + 1) : folderOf(it)) : it.where;
  return where ? `<span class="where"><i class="bi bi-folder2" aria-hidden="true"></i> ${esc(where)}</span>` : "";
}

// A job's file's (or folder's) buttons: 🗑, to the trash; ⚡, downloaded now (or, being downloaded,
// how far it is). A tile's: 🗑 at its top right, ⚡ at its picture's bottom right. A row's: at its
// right, side by side, 🗑 the last (a tap off the name, on the nearer: ⚡, not 🗑).
const NOW = '<button type="button" class="btn btn-sm now" data-now title="Download now" aria-label="Download now"><i class="bi bi-lightning-charge-fill"></i></button>';
const NOW_CHOSEN = NOW.replaceAll("Download now", "Download its chosen files now"); // (a folder's)
const BIN = '<button type="button" class="btn btn-sm now bin" data-bin title="Move to the trash" aria-label="Move to the trash"><i class="bi bi-trash3"></i></button>';
/** A row's buttons, at its right: the bottom one (⚡, or a ring), then the top one (🗑). */
const acts = (top, bottom) => (top || bottom ? `<span class="acts">${bottom}${top}</span>` : "");

function draw(it) {
  if (it.up) return drawUp(it);
  if (it.folder) return drawFolder(it);
  const now = busy(it) && !binning.has(it.key);
  const jobs = mode === "job";
  const box = (cls = "") => (`<input class="form-check-input ${cls}" type="checkbox" id="file-${it.idx}"
    ${chosen.has(it.idx) || now ? "checked" : ""} ${jobs && (it.done || now || it.gone || one) ? "disabled" : ""}>`);
  const top = jobs && it.done ? BIN : "";
  const bottom = now ? ring(it) : jobs && nowable(job()) && !it.done && !it.gone ? NOW : "";
  const cls = !jobs ? "" : it.done ? " done" : now ? " busy" : it.gone ? " gone" : it.trashed ? " trashed"
    : it.deleted ? " deleted" : "";
  // Tapped (or Enter), it plays: a downloaded file (any of the download folder's), or the one being
  // downloaded, as far as it's there; Trash rows are focusable for Space/Delete too.
  const play = (jobs ? it.done || now : mode === "downloads") ? ' data-play tabindex="0"'
    : mode === "trash" ? ' tabindex="0"' : "";
  const name = esc(jobs ? baseOf(it) : it.name);
  if (view !== "list") {
    const src = picture(it);
    const dots = noPreview(it) ? "" : dotsOf(it); // (a video's, from the first)
    // (for: its checkbox, not the clips' dots before it, though they're buttons too)
    return `<label class="file-tile${cls}" for="file-${it.idx}" data-idx="${it.idx}"${play}${noPreview(it) ? "" : " data-preview"}
      title="${esc(it.gone ? `${it.name}: ${it.gone}` : it.name)}">
      <span class="pic">${src
        ? `<img ${loaded.has(src) ? "src" : "data-src"}="${src}" alt="">`
        : `<i class="bi ${iconOf(it)}"></i>`}${bottom}</span>${dots}
      ${box()}${top}
      <span class="name text-truncate">${name}</span>
      <span class="meta text-body-secondary text-truncate">${meta(it)}</span>
    </label>`;
  }
  return `<label class="list-group-item d-flex gap-2 align-items-start file-row${cls}" data-idx="${it.idx}"${play}>
      ${box("mt-1 flex-shrink-0")}
      <span class="min-w-0 flex-grow-1">
        <span class="name-clamp" title="${esc(it.name)}">${name}</span>
        <span class="d-block meta text-body-secondary">${meta(it)}</span>
      </span>${acts(top, bottom)}
    </label>`;
}

/** Where a box would be, a 🔒: a file or folder of the download folder that a download has its files
 * in (or saves in), which can't be deleted until that download is removed. */

/** "..": the folder above, by name, tapped (or Enter) to go there. */
function drawUp(it) {
  const to = mode === "trash" ? (it.to ? baseName(it.to.inner) || it.to.name : "Trash")
    : it.to ? it.to.slice(it.to.lastIndexOf("/") + 1) : mode === "job" ? job()?.title || UNTITLED : "Downloads";
  const label = esc(`Up to ${to}`);
  if (view !== "list") {
    return `<div class="file-tile up-tile" data-idx="${it.idx}" data-up tabindex="0" role="button" title="${label}" aria-label="${label}">
      <span class="pic"><i class="bi bi-arrow-90deg-up" aria-hidden="true"></i></span>
      <span class="name text-truncate">..</span>
      <span class="meta text-body-secondary text-truncate">${esc(to)}</span>
    </div>`;
  }
  return `<div class="list-group-item list-group-item-action d-flex gap-2 align-items-center file-row up-row" data-idx="${it.idx}" data-up
      tabindex="0" role="button" aria-label="${label}">
      <i class="bi bi-arrow-90deg-up up-icon" aria-hidden="true"></i>
      <span class="min-w-0 flex-grow-1">
        <span class="name-clamp">..</span>
        <span class="d-block meta text-body-secondary">${esc(to)}</span>
      </span>
    </div>`;
}

/** A folder: tapped (or Enter), it's shown (a folder in the trash too); its box, a job's, chooses all of its
 * files that can be (ticked while they are, neither while some are), else the folder itself. A
 * job's has its files' buttons too: ⚡, those of it chosen and left to download, now; 🗑, it to the
 * trash, where any of it is downloaded. */
function drawFolder(it) {
  const jobs = mode === "job";
  const top = jobs && it.done ? BIN : "";
  const bottom = jobs && nowable(job()) && it.on ? NOW_CHOSEN : "";
  const [on, partly, off] = jobs ? [it.open ? it.on === it.open : it.picked === it.files, it.on > 0 && it.on < it.open, !it.open]
    : [chosen.has(it.idx), false, false];
  const label = esc(jobs ? `Choose all of ${it.name}` : `Choose ${it.name}`);
  const box = (cls = "") => (`<input class="form-check-input ${cls}" type="checkbox" id="file-${it.idx}"
    aria-label="${label}"${on ? " checked" : ""}${partly ? " data-some" : ""}${off ? " disabled" : ""}>`);
  const open = ' data-open tabindex="0"';
  if (view !== "list") {
    return `<label class="file-tile folder-tile" for="file-${it.idx}" data-idx="${it.idx}"${open} title="${esc(it.name)}">
      <span class="pic"><i class="bi bi-folder-fill" aria-hidden="true"></i>${bottom}</span>
      ${box()}${top}
      <span class="name text-truncate">${esc(it.name)}</span>
      <span class="meta text-body-secondary text-truncate">${folderMeta(it)}</span>
    </label>`;
  }
  return `<label class="list-group-item d-flex gap-2 align-items-start file-row folder-row" data-idx="${it.idx}"${open}>
      ${box("mt-1 flex-shrink-0")}
      <span class="min-w-0 flex-grow-1">
        <span class="name-clamp" title="${esc(it.name)}"><i class="bi bi-folder-fill folder-icon" aria-hidden="true"></i>${esc(it.name)}</span>
        <span class="d-block meta text-body-secondary">${folderMeta(it)}</span>
      </span>${acts(top, bottom)}
    </label>`;
}

/** When a file finished downloading or was deleted, as a time today ("4:48 PM"), month/day/time
 * this year ("Dec 14, 12:15 AM"), or calendar date in prior years ("Nov 2, 2025"). */
function savedAt(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.getFullYear() === new Date().getFullYear() ? clock(iso, true) : day(iso);
}

/** The date shown on a file or folder: its saved time when ordered by Saved, its deleted time in
 * Trash, else its date. */
function dateLabel(it) {
  if (mode === "trash" && !binAt) {
    return it.deleted ? esc(`Deleted: ${savedAt(it.deleted)}`) : "";
  }
  if (mode === "downloads" && drawn.replace("-", "") === "saved") {
    return it.saved ? esc(`Saved: ${savedAt(it.saved)}`) : "";
  }
  return it.date ? esc(day(it.date)) : "";
}

/** "12 files · 96 MB · Mar 3, 2024"; a job's folder partly chosen, "2 / 12 files · 18 MB / 96 MB". */
function folderMeta(it) {
  const where = placeOf(it);
  const date = dateLabel(it);
  if (mode === "job") {
    const partly = it.picked > 0 && it.picked < it.files;
    const of = (part, all) => (partly ? `${part} / ${all}` : all);
    const n = `${of(it.picked.toLocaleString(), it.files.toLocaleString())} file${it.files === 1 ? "" : "s"}`;
    const big = it.size ? of(bytes(it.pickedSize), `${bytes(it.size)}${it.sized ? "" : "+"}`) : "";
    return [where, n, big, view === "list" ? date : ""].filter(Boolean).join(" · ");
  }
  const counted = it.files == null ? "" : `${plural(it.files, "file")}${it.size ? ` · ${bytes(it.size)}` : ""}`;
  return [where, counted, view === "list" ? date : ""].filter(Boolean).join(" · ");
}

/** "4:12 · 12.3 MB · Nov 2, 2026 · downloaded" (a search's finds, their folder first); a tile's mark
 * comes first, and its date and the mark's word show where it's wide enough (.roomy). A file that
 * failed, or is unavailable, says so alone: why is its job's log's. */
function meta(it) {
  const where = placeOf(it);
  const parts = [where, ...[duration(it.duration), bytes(it.size)].filter(Boolean).map(esc)].filter(Boolean);
  const date = dateLabel(it);
  const [mark, label, tone] = mode !== "job" ? []
    : it.done ? ['<i class="bi bi-check-circle-fill text-success"></i>', "downloaded", "text-success"]
    : it.gone ? ['<i class="bi bi-slash-circle"></i>', "unavailable", ""]
    : it.trashed ? ['<i class="bi bi-trash3"></i>', "in the trash", ""]
    : it.deleted ? ['<i class="bi bi-file-earmark-x"></i>', "deleted", ""]
    : it.failed ? ['<i class="bi bi-exclamation-triangle-fill"></i>', "failed", "text-danger-emphasis"]
    : it.new ? ['<i class="bi bi-stars text-info"></i>', "new", "text-info-emphasis"] : [];
  if (view === "list") return [...parts, date, mark && `<span class="${tone}">${mark} ${label}</span>`].filter(Boolean).join(" · ");
  const more = [date, mark && `<span class="${tone}">${label}</span>`].filter(Boolean);
  const roomy = more.length ? `<span class="roomy">${parts.length ? " · " : ""}${more.join(" · ")}</span>` : "";
  return `${mark ? `${mark} ` : ""}${parts.join(" · ")}${roomy}`;
}

/** "4.2 GB" ("4.2 GB+" while some sizes aren't known). */
const sizeOf = (files) => {
  const size = files.reduce((sum, it) => sum + (it.size || 0), 0);
  return size ? `${bytes(size)}${files.some((it) => it.size == null) ? "+" : ""}` : "";
};

/** Selected items in Downloads/Trash (preserving selections outside the active Downloads search). */
const pickedItems = () => [...chosen].map((idx) => byIdx.get(idx) || knownItems.get(idx)).filter(Boolean);
/** Of the download folder's files and folders chosen (a search's, from all over), those not in a folder
 * that's chosen too: they go with it. */
function outermost(picked) {
  const folders = picked.filter((it) => it.folder).map((it) => `${it.rel}/`);
  return picked.filter((it) => !folders.some((folder) => it.rel.startsWith(folder)));
}

/** "Save 37 files · 4.2 GB": how many are chosen and how big they are, downloaded ones included;
 * a finished job's new choice, "Download 3 more · 1.2 GB". And how many files are downloaded,
 * unavailable, chosen and not, and have no picture or no clips, on the eyes that show them. */
function summarize() {
  if (mode !== "job") return summarizeDeletes();
  const count = (test) => items.filter(test).length;
  const picked = items.filter((it) => chosen.has(it.idx));
  const finished = FINISHED.has(job()?.status);
  const adding = finished ? picked.filter((it) => !it.done && !it.trashed && !it.failed) : [];
  const again = finished ? picked.filter((it) => !it.done && it.failed) : []; // (those that failed)
  const back = finished ? picked.filter((it) => it.trashed) : []; // put back as it's saved, not downloaded
  const save = $("#files-save");
  const more = [adding.length && `Download ${adding.length.toLocaleString()} more`, again.length && `retry ${again.length.toLocaleString()}`,
    back.length && `put back ${back.length.toLocaleString()}`].filter(Boolean).join(", ");
  const [label, files] = more ? [more.charAt(0).toUpperCase() + more.slice(1), [...adding, ...again, ...back]]
    : [picked.length ? `Save ${picked.length.toLocaleString()} file${picked.length === 1 ? "" : "s"}` : "Save", picked];
  save.textContent = [label, sizeOf(files)].filter(Boolean).join(" · ");
  save.disabled = one || !items.length;
  const counts = {
    done: count((it) => it.done), deleted: count(isDeleted), gone: count((it) => it.gone),
    selected: picked.length, unselected: items.length - picked.length,
    nothumb: count(noThumb), nopreview: count(noPreview),
  };
  for (const [kind, n] of Object.entries(counts)) $(`#files-${kind}-count`).textContent = items.length ? n.toLocaleString() : "";
}

/** How big what's listed is, all of it ("1.2 GB"; "+" while a folder's size is being counted): a
 * search's finds in a folder it found too, counted with it. */
function listedSize(shown) {
  const folders = shown.filter((it) => it.folder && it.rel).map((it) => `${it.rel}/`);
  let size = 0;
  let more = false;
  for (const it of shown) {
    if (it.rel && folders.some((up) => it.rel.startsWith(up))) continue;
    if (it.size == null) more = true;
    else size += it.size;
  }
  return size ? `${bytes(size)}${more ? "+" : ""}` : "";
}

/** "12 items · 1.2 GB" (what's listed); "Delete 1 folder, 2 files · 1.1 GB" (what's chosen of the
 * download folder's, to the trash); in the trash, "Restore 2" and "Purge 2". */
function summarizeDeletes() {
  const picked = pickedItems();
  const shown = mode === "trash" && nameQuery() ? placed.map(entryOf).filter((it) => it && !it.up) : items;
  $("#files-count").textContent = !got ? "" : !shown.length ? (mode === "trash" ? "" : "0 items")
    : [mode === "trash" && nameQuery() && shown.length < items.length
      ? `${shown.length.toLocaleString()} of ${items.length.toLocaleString()} items`
      : plural(shown.length, "item"), listedSize(shown)].filter(Boolean).join(" · ");
  if (mode === "trash") {
    const n = picked.length ? ` ${picked.length.toLocaleString()}` : "";
    $("#files-restore").textContent = `Restore${n}`;
    $("#files-purge").textContent = `Purge${n}`;
    $("#files-restore").disabled = $("#files-purge").disabled = !picked.length;
    return;
  }
  const going = outermost(picked);
  const folders = going.filter((it) => it.folder).length;
  const what = [folders && plural(folders, "folder"), going.length - folders && plural(going.length - folders, "file")];
  const size = going.reduce((sum, it) => sum + (it.size || 0), 0);
  $("#files-delete").textContent = [`Delete ${what.filter(Boolean).join(", ")}`.trim(), size ? bytes(size) : ""].filter(Boolean).join(" · ");
  $("#files-delete").disabled = !picked.length;
}

const nameQuery = () => $("#files-filter").value.trim().toLowerCase();

/** Whether a file is hidden: [by an eye, or by that or for having no picture yet] (a job's: the
 * download folder's and the trash's have none). A job's folder is while all of its files are. */
function hides(it) {
  if (mode !== "job" || one || it.up) return [false, false];
  if (it.folder) return [!it.shown, !it.shown];
  const other = (it.done && !show.done) || (isDeleted(it) && !show.deleted) || (it.gone && !show.gone)
    || !show[chosen.has(it.idx) ? "selected" : "unselected"] || (noPreview(it) && !show.nopreview);
  return [other, other || (noThumb(it) && !show.nothumb)];
}

/** Show the files the eyes leave, and hide the others: those numbered ``only`` (whose files
 * changed: their pictures came, say), else all of them. */
function filter(only) {
  const changed = new Map(); // box -> {blocks: those with a file shown or hidden anew, n: how many}
  let awaiting = false; // (a tile awaits its picture anew, or no longer)
  for (const idx of only ?? tileMap().keys()) {
    const el = tileMap().get(idx);
    if (!el) continue; // (still to be drawn: shown or not as it is)
    const it = entryOf(idx);
    if (!it) continue;
    const [other, hidden] = hides(it);
    if (el.classList.contains("d-none") !== hidden) {
      el.classList.toggle("d-none", hidden);
      const block = el.parentElement, box = block.parentElement;
      if (!changed.has(box)) changed.set(box, { blocks: new Set(), n: 0 });
      changed.get(box).blocks.add(block);
      changed.get(box).n += 1;
    }
    const waits = !other && hidden && !!it.thumb; // its picture's fetched all the same
    if (el.classList.contains("awaiting") !== waits) {
      el.classList.toggle("awaiting", waits);
      awaiting = true;
    }
  }
  for (const [box, { blocks, n }] of changed) rebalance(box, blocks, n > BLOCK);
  // The files of the folder shown, all the way down (a job's: the eye button's count is theirs)
  const mine = mode === "job" && here ? items.filter((it) => it.name.startsWith(`${here}/`)) : items;
  const visible = mode === "job" ? mine.reduce((n, it) => n + !hides(it)[1], 0) : items.length; // (drawn or still to be)
  // (those shown, or awaiting their pictures, changed: found again as pictures are next asked for)
  if (!only || changed.size || awaiting) waiting = null;
  // Nothing in the folder shown (but ".."), or none the eyes leave, or that the search finds. A folder
  // of the download folder's with nothing in it but "..": its count alone says so (0 items).
  const none = $("#files-none");
  const empty = placed.every((idx) => { const it = entryOf(idx); return !it || it.up || hides(it)[1]; });
  const up = placed.some((idx) => entryOf(idx)?.up);
  const listing = mode !== "job" && !got; // (the download folder's, or the trash's: on its way)
  if (listing) {
    none.innerHTML = '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>Listing…';
  } else if (mode === "job" && empty && mine.length && !nameQuery() && Object.values(show).includes(false)) {
    // (how many, the eyes' button says: "0 of 15 shown")
    none.innerHTML = 'No files to show. <button type="button" class="btn btn-link btn-sm p-0 align-baseline" data-show-all>Show all</button>';
  } else {
    none.textContent = mode === "trash" ? (nameQuery() && items.length ? "No names match." : binAt ? "This folder is empty." : "The trash is empty.")
      : nameQuery() ? "No names match." : mode === "downloads" ? "This folder is empty." : "No files to show.";
  }
  none.classList.toggle("d-none", !listing && (!empty || (mode === "job" ? !items.length : !got)
    || (mode === "downloads" && up && !nameQuery())));
  showShown(visible, mine.length);
  pump(); // the pictures of the files shown
}
let got = false; // (the download folder's, or the trash's: listed since the window showed it)

function showView() {
  for (const btn of modalEl.querySelectorAll("[data-view]")) {
    btn.classList.toggle("active", btn.dataset.view === view);
    btn.setAttribute("aria-pressed", btn.dataset.view === view);
  }
  $("#files-cols-menu").classList.toggle("active", view === "grid"); // the grid's own
  const grid = modalEl.querySelector('[data-view="grid"]'); // (in the grid, it opens its menu)
  grid.title = view === "grid" ? "Pictures per row" : "Pictures";
  grid.setAttribute("aria-label", grid.title);
  for (const item of modalEl.querySelectorAll("[data-cols]")) {
    item.classList.toggle("active", Number(item.dataset.cols) === cols);
    item.setAttribute("aria-current", Number(item.dataset.cols) === cols);
  }
}

/** The order on its buttons: one for each key some file has, the files' order pressed, and
 * each key's icon the way it sorts (or would, chosen); none where nothing's listed (a folder of the
 * download folder's with nothing in it, the trash emptied), but while the words searched for are
 * typed (they stay, as they find nothing, or something again). */
function showOrder() {
  sortEl.hidden = mode !== "job" && got && !items.length && !nameQuery();
  for (const btn of sortEl.children) {
    const key = btn.dataset.sort;
    const value = key === drawn.replace("-", "") ? drawn : START[key];
    const listing = mode === "job" ? job()?.listing : null;
    // Sizes / saved times on their way: their button there already, so that nothing moves as it comes
    const counting = mode === "downloads" && (key === "size" || key === "saved") && items.some((it) => it.folder && it.files == null);
    const coming = !has(key) && ((key === "size" && Boolean(listing?.looking_up || listing?.state === "listing")) || counting);
    btn.hidden = !has(key) && !coming;
    btn.disabled = one || listing?.state === "listing" || coming; // (until all are found: see asListed)
    btn.classList.toggle("active", value === drawn);
    btn.setAttribute("aria-pressed", value === drawn);
    btn.firstElementChild.className = `bi bi-arrow-${value.startsWith("-") ? "down" : "up"}`; // (no caret: a menu's)
    btn.title = TITLES[value];
  }
}

function setOrder(value) {
  asListed = false;
  order = drawn = value;
  storage.set(`${prefs()}.order`, order);
  render();
}

async function save() {
  const id = jobId;
  if (saving === id) return; // (asking first, or saving)
  const finished = FINISHED.has(job()?.status);
  const selected = [...chosen].filter((idx) => !items[idx].done);
  saving = id;
  try {
    if (!finished && !items.some((it) => chosen.has(it.idx)) && !await ask(
      "No files are chosen: the job will finish without downloading any. Save anyway?", { ok: "Save" })) return;
    // (those found after these: chosen if all these are, as the job takes them)
    const saved = await api(`/jobs/${id}/items`, { method: "PUT", body: { selected, seen: items.length } });
    if (id === jobId) dirty = false; // (saved, whatever comes next)
    // A finished job re-opens (paused) for the files it lacks: they're downloaded now, as the button said
    if (finished && selected.length && saved?.status === "paused") await api(`/jobs/${id}/resume`, { method: "POST" });
    if (id === jobId) modal.hide(); // (else closed meanwhile: something else may be open)
  } catch (e) {
    toast(e.message);
  } finally {
    if (saving === id) saving = null;
  }
}

/** Whether a job's files can be downloaded now: a running one's (next, then the others), a paused
 * one's (those alone, it paused again after them), one's waiting for those (or resumed as it
 * waited for them: those first, then the others), and a completed one's not chosen till now (it
 * runs again for them, as a running one: then it's completed again). */
const nowable = (j) => j?.status === "running" || j?.status === "paused" || j?.status === "completed"
  || (j?.status === "queued" && (j.stats?.grab?.length > 0 || j.stats?.first?.length > 0));

/** A running job gets this file next, then carries on with the others; a paused one, this file
 * alone (with any others asked for so), then it's paused again; a completed one runs again for it. */
async function downloadNow(idx) {
  const id = jobId;
  try {
    await api(`/jobs/${id}/items/${idx}/now`, { method: "POST" });
    if (id !== jobId) return; // (something else is shown by now)
    chosen.add(idx);
    update();
  } catch (e) {
    toast(e.message);
  }
}

/** A job's folder's chosen files left to download (as its ⚡ counts them, ``on``: chosen, and not
 * downloaded, nor the one being downloaded, nor gone, and shown), now, at once: a running job's
 * next, a paused one's alone, then it's paused again. Those not chosen stay as they are. */
async function downloadFolderNow(folder) {
  const idxs = filesIn(folder).filter((f) => chosen.has(f.idx) && !(f.done || busy(f) || f.gone || hides(f)[1]))
    .map((f) => f.idx);
  if (!idxs.length) return;
  try {
    await api(`/jobs/${jobId}/now`, { method: "POST", body: { items: idxs } });
  } catch (e) {
    toast(e.message);
  }
}

/** A job's folder's box, ticked or not: all of its files (all the way down) that can be chosen
 * and are shown, chosen, or none. */
function chooseFolder(ev) {
  const el = ev.target.closest("[data-idx]");
  const it = el && entryOf(el.dataset.idx);
  if (mode !== "job" || !it?.folder) return false;
  chooseAll(it, ev.target.checked);
  return true;
}

/** A job's folder: all of its files (all the way down) that can be chosen and are shown, chosen
 * (``on``), or none. */
function chooseAll(folder, on) {
  for (const f of filesIn(folder)) {
    if (one || f.done || busy(f) || f.gone || hides(f)[1]) continue;
    if (on) chosen.add(f.idx);
    else chosen.delete(f.idx);
  }
  dirty = true;
  update(); // (its box, and those of the files of it shown: a search's)
}

/** A job's folder's files, all the way down. */
const filesIn = (folder) => items.filter((f) => f.name.startsWith(`${folder.path}/`));

list.addEventListener("change", (ev) => {
  if (chooseFolder(ev)) return;
  const idx = Number(ev.target.closest("[data-idx]").dataset.idx);
  if (ev.target.checked) chosen.add(idx);
  else chosen.delete(idx);
  shown.delete(idx); // (ticked as the box is, not as drawn: drawn anew as the choice changes next)
  lastPicked = idx;
  dirty = mode === "job";
  if (mode === "job" && nameQuery() && extra.size) return update(); // (a search's folders, which it may be in)
  summarize();
  filter([idx]); // e.g. chosen, while chosen files are hidden
});
// A downloaded file, tapped (it can't be chosen or not), or Enter or Space on it: it plays, over the
// picker.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-play]");
  if (!el || ev.defaultPrevented || ev.target.closest(".clip-dot, [data-now], [data-bin], input")) return;
  if (choosing(ev)) return; // (its label ticks its box, or not)
  ev.preventDefault(); // (its box stays as it is)
  play(entryOf(el.dataset.idx));
});
list.addEventListener("keydown", (ev) => {
  const el = ev.target.closest("#files-list [data-idx]");
  const onRow = el && (el === ev.target || el.querySelector("input") === ev.target);
  const it = onRow && entryOf(el.dataset.idx);
  if (!it) return;
  if (deletes(ev)) {
    if (mode === "downloads" && (chosen.size || !it.up)) {
      ev.preventDefault();
      if (!ev.repeat) toTrash(chosen.size ? pickedItems() : [it]);
      return;
    }
    if (mode === "trash" && (chosen.size || !it.up)) {
      ev.preventDefault();
      if (!ev.repeat) purge(chosen.size ? pickedItems() : [it]);
      return;
    }
    if (mode === "job" && el.matches("[data-play]")) {
      ev.preventDefault();
      if (!ev.repeat) bin(it);
      return;
    }
    if (mode === "job" && it.folder && it.done) { // (as its 🗑)
      ev.preventDefault();
      if (!ev.repeat) binFolder(it);
      return;
    }
  }
  if (el !== ev.target) return;
  if (ev.key === " " && (mode === "downloads" || mode === "trash") && !it.up) {
    ev.preventDefault();
    if (chosen.has(it.idx)) chosen.delete(it.idx);
    else chosen.add(it.idx);
    lastPicked = it.idx;
    update();
    return;
  }
  if (ev.key !== "Enter" && ev.key !== " ") return;
  if (el.matches("[data-open], [data-up]")) {
    ev.preventDefault();
    into(it);
  } else if (el.matches("[data-play]")) {
    ev.preventDefault();
    play(it);
  }
});
// A folder tapped (but on its box, or its buttons), or "..": it's shown.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-open], [data-up]");
  if (!el || ev.target.closest("input, [data-now], [data-bin]") || (el.matches("[data-open]") && choosing(ev))) return;
  ev.preventDefault(); // (its box stays as it is)
  const it = entryOf(el.dataset.idx);
  if (it) into(it);
});
/** A folder opened, or "..": shown (in the trash, its place there). */
function into(it) {
  if (mode !== "trash") go(it.up ? it.to : it.path ?? it.rel);
  else goBin(it.up ? it.to : { id: it.trash, name: binAt?.name ?? it.name, inner: it.inner });
}

// The download folder's, as it's looked through: tapped, a file plays and a folder opens; checkboxes
// are available on hover/focus on desktop and always on touch, alongside long-press on touch. Once
// something's chosen, a tap ticks a box or not, Shift+click selects a range (in all modes), Esc
// clears selection in Downloads & Trash; once none is chosen, tapping opens again. A job's folder,
// tapped, opens too; long-pressed, all of its files are chosen (as its box chooses them), or none if
// they all are.
const LONG = 450; // ms held still: a long press
/** Whether a click chooses (or unchooses) rather than plays or opens: the download folder's, while
 * something's chosen or with Ctrl or ⌘. */
const choosing = (ev) => (mode === "downloads" || mode === "trash") && (chosen.size > 0 || ev.ctrlKey || ev.metaKey);
let lastPicked = null; // (Shift and a click: from there)
let pressing = null; // {x, y, timer}: a touch held, maybe long
let pressed = false; // a long press chose something: the click its lifting brings (if any) is none
list.addEventListener("pointerdown", (ev) => {
  pressed = false; // (a new touch, or a click: none of a long press's)
  if (ev.pointerType !== "touch" || ev.target.closest(".clip-dot, input, [data-now], [data-bin]")) return;
  const el = ev.target.closest("#files-list [data-idx]");
  const it = el && entryOf(el.dataset.idx);
  if (!it || it.up || (mode === "job" && !it.folder)) return;
  clearTimeout(pressing?.timer);
  pressing = { x: ev.clientX, y: ev.clientY, timer: setTimeout(() => {
    pressing = null;
    pressed = true;
    if (mode === "job") { // (as it is now: its files may have changed meanwhile)
      const folder = entryOf(it.idx);
      if (folder?.open) chooseAll(folder, folder.on !== folder.open); // (else, as its box: nothing)
      return;
    }
    stopClips();
    if (chosen.has(it.idx)) chosen.delete(it.idx);
    else chosen.add(it.idx);
    lastPicked = it.idx;
    update();
  }, LONG) };
});
list.addEventListener("pointermove", (ev) => {
  if (pressing && Math.hypot(ev.clientX - pressing.x, ev.clientY - pressing.y) > 10) { // (a swipe, a scroll)
    clearTimeout(pressing.timer);
    pressing = null;
  }
});
for (const type of ["pointerup", "pointercancel"]) {
  list.addEventListener(type, () => {
    clearTimeout(pressing?.timer);
    pressing = null;
  });
}
list.addEventListener("contextmenu", (ev) => {
  if (pressing || pressed) ev.preventDefault(); // (not the browser's menu)
});
list.addEventListener("click", (ev) => {
  if (pressed) { // the long press's own click: nothing more (a folder isn't opened, nor ticked)
    pressed = false;
    ev.preventDefault();
    ev.stopPropagation();
    return;
  }
  const el = ev.target.closest("#files-list [data-idx]");
  const it = el && entryOf(el.dataset.idx);
  if (!ev.shiftKey || !it || it.up || lastPicked == null || !placed.includes(lastPicked)) return;
  if (mode === "job" && (one || it.folder)) return;
  ev.preventDefault(); // Shift: those from the last one chosen to this one
  ev.stopPropagation();
  const [from, to] = [placed.indexOf(lastPicked), placed.indexOf(it.idx)].sort((a, b) => a - b);
  for (const idx of placed.slice(from, to + 1)) {
    const f = entryOf(idx);
    if (!f || f.up) continue;
    if (mode === "job" && (f.folder || f.done || busy(f) || f.gone || hides(f)[1])) continue;
    chosen.add(idx);
  }
  if (mode === "job") dirty = true;
  lastPicked = it.idx;
  update();
}, true);
// Esc in Downloads & Trash while something's chosen: none is (the window stays)
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape" || !open || mode === "job" || !chosen.size || document.querySelector("dialog[open]")) return;
  ev.preventDefault();
  ev.stopPropagation();
  chosen.clear();
  update();
}, true);

/** Play a downloaded file (or the one being downloaded, as far as it's there); the others, before and
 * after it as shown, come with it. Closed, the file shown last has the focus here (in view). */
function play(it) {
  stopClips();
  const playable = placed.map(entryOf).filter((f) => f && !f.folder && !f.up
    && (mode !== "job" || ((f.done || busy(f)) && !hides(f)[1])));
  const files = playable.map((f) => ({
    idx: f.idx, name: f.name.slice(f.name.lastIndexOf("/") + 1), // (a job's: its name alone, not its folders)
    picture: f.thumb ? picture(f) : null,
    src: mode === "job" ? `/jobs/${jobId}/items/${f.idx}/file` : `/files/${address(f.rel)}`,
    partial: mode === "job" && !f.done, // (being downloaded)
  }));
  const deleted = mode === "downloads" ? () => listFolder() : () => load();
  openViewer(files, Math.max(0, playable.indexOf(it)), (last) => tileMap().get(last.idx)?.focus(), deleted);
}

/** A downloaded file to the trash: not downloaded, nor chosen; Undo puts it back. Or the one being
 * downloaded, as far as it is: no longer chosen (its tool runs again without it); Undo puts it back,
 * chosen again, to be downloaded next. */
async function bin(it) {
  const id = jobId;
  const was = it.done;
  let entry;
  try {
    entry = await api(`/jobs/${id}/items/${it.idx}/file`, { method: "DELETE" });
  } catch (e) {
    toast(e.message);
    return;
  }
  if (id === jobId && items[it.idx]?.key === it.key) {
    if (!was) binning.add(it.key);
    chosen.delete(it.idx);
    items[it.idx] = { ...items[it.idx], done: false, selected: false, trashed: was }; // (as the server has it now)
    update();
  }
  toast(`${it.name}: moved to the trash`, "dark", { label: "Undo", run: async () => {
    try {
      await api(`/trash/${entry.id}/restore`, { method: "POST" });
      if (!was) {
        binning.delete(it.key);
        await api(`/jobs/${id}/items/${it.idx}/now`, { method: "POST" }).catch(() => {});
      }
    } catch (e) {
      toast(e.message);
    }
    if (id === jobId) load();
  } });
}

/** A job's folder to the trash, all of it (its partial files too, which the download folder's Delete
 * leaves), none of its files chosen anymore; Undo puts it back, its files chosen as they were. */
async function binFolder(folder) {
  const id = jobId;
  let answer;
  try {
    answer = await api(`/jobs/${id}/folders/${address(folder.path)}`, { method: "DELETE" });
  } catch (e) {
    toast(e.message);
    return;
  }
  for (const failed of answer.failed) toast(`${failed.path.split("/").pop()}: ${failed.error}`);
  if (id === jobId) {
    for (const idx of answer.unchosen) chosen.delete(idx);
    load(); // (its downloaded files in the trash, as the server has them now: not chosen either)
  }
  const ids = answer.entries.map((entry) => entry.id);
  toast(`${folder.name}: moved to the trash`, "dark", { label: "Undo", run: async () => {
    try {
      const back = await api("/trash/restore", { method: "POST", body: { ids } });
      for (const failed of back.failed) toast(failed.error);
      if (answer.unchosen.length) {
        await api(`/jobs/${id}/items/choose`, { method: "POST", body: { items: answer.unchosen } });
        if (id === jobId) for (const idx of answer.unchosen) chosen.add(idx);
      }
    } catch (e) {
      toast(e.message);
    }
    if (id === jobId) load();
  } });
}

list.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-bin]");
  if (!btn) return;
  ev.preventDefault(); // (it doesn't play, nor open)
  const it = entryOf(btn.closest("[data-idx]").dataset.idx);
  if (it?.folder) binFolder(it);
  else if (it) bin(it);
});

/** Files and folders of the download folder to the trash (those in a folder among them, with it); Undo
 * puts them back. */
async function toTrash(chosenOnes) {
  const picked = outermost(chosenOnes);
  if (!picked.length) return;
  $("#files-delete").disabled = true;
  try {
    let answer;
    try {
      answer = await api("/files/delete", { method: "POST", body: { paths: picked.map((it) => it.rel) } });
    } catch (e) {
      toast(e.message);
      return;
    }
    for (const failed of answer.failed) toast(`${failed.path.split("/").pop()}: ${failed.error}`);
    const { moved } = answer;
    if (moved.length) {
      const folders = moved.filter((entry) => entry.folder).length;
      const what = moved.length === 1 ? moved[0].name
        : [folders && plural(folders, "folder"), moved.length - folders && plural(moved.length - folders, "file")].filter(Boolean).join(", ");
      toast(`${what}: moved to the trash`, "dark", { label: "Undo", run: async () => {
        try {
          await api("/trash/restore", { method: "POST", body: { ids: moved.map((entry) => entry.id) } });
        } catch (e) {
          toast(e.message);
        }
        if (mode === "downloads") listFolder();
      } });
    }
    if (mode !== "downloads") return; // (something else is shown by now)
    const went = moved.map((entry) => entry.path);
    for (const it of chosenOnes) { // (those in a folder that went, with it)
      if (!went.some((path) => it.rel === path || it.rel.startsWith(`${path}/`))) continue;
      chosen.delete(it.idx);
      knownItems.delete(it.idx);
    }
    await listFolder();
  } finally {
    summarize();
  }
}

/** What's chosen in the trash, put back where it was (beside what's there now, named anew, if need
 * be). */
async function restore() {
  const picked = pickedItems();
  if (!picked.length) return;
  let answer;
  try {
    answer = await api(...binApi("restore", picked));
  } catch (e) {
    toast(e.message);
    return;
  }
  for (const failed of answer.failed) toast(`${nameOf(picked, failed)}: ${failed.error}`);
  if (mode !== "trash") return; // (something else is shown by now)
  chosen.clear();
  listBin();
}

/** The trash's call for what's chosen in it: its entries, or a folder's parts (``what``: restore,
 * purge). */
const binApi = (what, picked) => (binAt
  ? [`/trash/${binAt.id}/parts/${what}`, { method: "POST", body: { paths: picked.map((it) => it.inner) } }]
  : [`/trash/${what}`, { method: "POST", body: { ids: picked.map((it) => it.id) } }]);
/** What the trash's answer says failed, by name. */
const nameOf = (picked, failed) => (failed.path != null ? baseName(failed.path)
  : picked.find((it) => it.id === failed.id)?.name ?? failed.id);

/** What's chosen in the trash (or ``explicit``), purged, once that's confirmed (all of it: the
 * trash emptied). */
async function purge(explicit = null) {
  const picked = Array.isArray(explicit) ? explicit : pickedItems();
  if (!picked.length) return;
  const size = picked.reduce((sum, it) => sum + (it.size || 0), 0);
  const what = `${plural(picked.length, "item")}${size ? `, ${bytes(size)}` : ""}`;
  const all = !binAt && picked.length === items.length;
  const question = all ? `Empty the trash (${what})? None of it can be restored.`
    : picked.length === 1 ? `Purge ${picked[0].name}? It can't be restored.`
    : `Purge ${what}? None of it can be restored.`;
  if (!await ask(question, { ok: "Purge", danger: true })) return;
  try {
    const answer = await api(...binApi("purge", picked));
    for (const failed of answer.failed) toast(`${nameOf(picked, failed)}: ${failed.error}`);
  } catch (e) {
    toast(e.message);
  }
  if (mode !== "trash") return; // (something else is shown by now)
  chosen.clear();
  listBin();
}

list.addEventListener("click", (ev) => {
  if (!ev.target.closest("[data-now]")) return;
  ev.preventDefault();
  const it = entryOf(ev.target.closest("[data-idx]").dataset.idx);
  if (it?.folder) downloadFolderNow(it);
  else if (it) downloadNow(it.idx);
});
// A picture that can't be had: a plain icon instead.
list.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image"></i>';
}, true);
// A picture fetched: its file has one now (and shows, if it was hidden for having none: a job's,
// whose eyes may hide those without; the download folder's show all of them)
list.addEventListener("load", (ev) => {
  const it = mode === "job" && ev.target.tagName === "IMG" && entryOf(ev.target.closest("[data-idx]")?.dataset.idx);
  if (it && !it.pictured) {
    it.pictured = true;
    recount(it.idx);
  }
}, true);
let recounting = 0;
const changed = new Set(); // the files that changed since the last recount
/** Count the files and show or hide them again (the one numbered ``idx`` that changed), once for
 * all those that changed at once. */
function recount(idx) {
  changed.add(idx);
  recounting ||= requestAnimationFrame(() => {
    recounting = 0;
    const only = changed.has(undefined) ? undefined : [...changed];
    changed.clear();
    summarize();
    if (mode === "job" && nameQuery() && extra.size) refolder(only); // (a search's folders, which they may be in)
    else filter(only);
  });
}
// Searching: a job's files (and the trash's) at once, as they're typed; the download folder's, once
// typing stops a moment (the server looks through every folder below)
let searching = null;
$("#files-filter").addEventListener("input", () => {
  clearTimeout(searching);
  searching = setTimeout(() => {
    if (mode !== "downloads") return render(true);
    listFolder(at(), true).finally(poll);
  }, mode === "downloads" ? 300 : mode === "job" && items.length > 5000 ? 150 : 0);
});
/** What's shown of the folder shown (all the way down: ``total`` files, ``visible`` of them shown), on
 * the button that opens the eyes: "All 120 files", or "25 of 120 shown" (and its eye shut) while a
 * kind of file is hidden by the eye filters. */
function showShown(visible, total) {
  const btn = $("#files-shown");
  const hiding = Object.values(show).includes(false);
  const all = total.toLocaleString();
  btn.firstElementChild.className = `bi bi-eye${hiding ? "-slash" : ""}`;
  btn.lastElementChild.textContent = !total ? "All files"
    : hiding || visible < total ? `${visible.toLocaleString()} of ${all} shown`
    : total === 1 ? "1 file" : `All ${all} files`;
}
/** Each eye: open while its files are shown, shut while they're hidden; the button that opens them
 * all again, greyed out while they are (or on single-file jobs). */
function showEyes() {
  for (const [kind, shown] of Object.entries(show)) {
    const eye = $(`#files-show-${kind}`);
    eye.setAttribute("aria-pressed", shown);
    eye.firstElementChild.className = `bi bi-eye${shown ? "" : "-slash"}`;
    eye.title = `${shown ? "Hide" : "Show"} ${SHOWN[kind]}`;
  }
  $("#files-show-all").disabled = one || !Object.values(show).includes(false);
}
/** Show the files of a kind (``kind``), or hide them. */
function setShown(kind, shown) {
  show[kind] = shown;
  storage.set(`dlui.files.show-${kind}`, shown);
}
for (const kind of Object.keys(show)) {
  $(`#files-show-${kind}`).addEventListener("click", () => {
    setShown(kind, !show[kind]);
    showEyes();
    refolder(); // (a folder some of whose files are hidden now: its box, as those shown are)
  });
}
$("#files-show-all").addEventListener("click", () => {
  for (const kind of Object.keys(show)) setShown(kind, true);
  showEyes();
  refolder();
});
$("#files-none").addEventListener("click", (ev) => {
  if (ev.target.closest("[data-show-all]")) $("#files-show-all").click();
});
showEyes();
modalEl.querySelector('[aria-label="Select"]').addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-select]");
  if (!btn) return;
  const all = btn.dataset.select === "all";
  // Those shown (drawn or still to be) whose boxes can be ticked: a job's folders', their files
  for (const idx of placed) {
    const it = entryOf(idx);
    if (!it || it.up) continue;
    if (mode !== "job") {
      if (all) chosen.add(idx);
      else chosen.delete(idx);
      continue;
    }
    for (const f of it.folder ? filesIn(it) : [it]) {
      if (one || f.done || busy(f) || f.gone || hides(f)[1]) continue;
      if (all) chosen.add(f.idx);
      else chosen.delete(f.idx);
      dirty = true;
    }
  }
  update();
});
modalEl.querySelector('[aria-label="View"]').addEventListener("click", (ev) => {
  const n = Number(ev.target.closest("[data-cols]")?.dataset.cols);
  const next = n ? "grid" : ev.target.closest("[data-view]")?.dataset.view; // so many per row: the grid
  if (next === "grid" && !n && view === "grid") {
    // The grid's button, in the grid: its menu (how many to a row), as its chevron opens it, once
    // Bootstrap has shut the menus open (a tap elsewhere than a menu's own: this one's too, so a
    // second tap shuts it)
    const toggle = $("#files-cols-menu");
    if (!toggle.classList.contains("show")) {
      setTimeout(() => {
        toggle.focus({ preventScroll: true }); // (its keys then, as its chevron's: Escape shuts it alone)
        bootstrap.Dropdown.getOrCreateInstance(toggle).show();
      });
    }
    return;
  }
  if (n && n !== cols) {
    cols = n;
    storage.set(`${prefs()}.cols`, cols);
    list.style.setProperty("--cols", cols);
    if (view === "grid") {
      // So many to a row now: each block's rows, and a file's height, as they are now (else
      // those out of view kept the old ones: gaps, and a scrollbar that jumped)
      list.style.removeProperty("--file-h");
      for (const block of list.querySelectorAll(".files-block")) fit(block);
      pump(); // (more may be in view)
    }
  }
  if (next && next !== view) {
    view = next;
    storage.set(`${prefs()}.view`, view);
    render();
  }
  showView();
});
sortEl.addEventListener("click", (ev) => {
  const key = ev.target.closest("[data-sort]")?.dataset.sort;
  if (!key) return;
  if (key !== drawn.replace("-", "")) setOrder(START[key]);
  else setOrder(drawn.startsWith("-") ? key : `-${key}`); // the other way round
});
$("#files-save").addEventListener("click", save);
$("#files-copy").addEventListener("click", () => copyLink(job()?.url, modalEl));
// Closed (✕, Esc, a tap beside it, back) with changes not saved: it asks first.
let closing = false; // asking
modalEl.addEventListener("hide.bs.modal", (ev) => {
  if (!dirty || saving === jobId || $("#app-view").classList.contains("d-none")) return; // (signed out: no)
  ev.preventDefault();
  if (closing) return;
  closing = true;
  ask("Close without saving which files to download?", { ok: "Close", cancel: "Keep choosing", danger: true }).then((yes) => {
    closing = false;
    if (!yes) return;
    dirty = false;
    modal.hide();
  });
});
modalEl.addEventListener("hidden.bs.modal", () => {
  closeViewer(); // (signed out, say)
  stopClips();
  open = false;
  going = null;
  trail = [];
  binning.clear();
  knownItems.clear();
  stopPolling();
  clearTimeout(later);
  clearTimeout(searching);
  later = null;
  modalEl.classList.remove("listing");
  jobId = null;
});
modalEl.addEventListener("shown.bs.modal", () => way(state.jobs.get(jobId)));

// The download folder's Trash (pressed while it's shown), Delete, and the trash's Restore and Purge
$("#open-downloads").addEventListener("click", () => openDownloads());
$("#files-trash").addEventListener("click", () => openBin());
$("#files-delete").addEventListener("click", () => toTrash(pickedItems()));
$("#files-restore").addEventListener("click", restore);
$("#files-purge").addEventListener("click", () => purge());
// The way there, tapped: the folder on it ("…", those in its menu)
$("#files-path").addEventListener("click", (ev) => {
  const place = ev.target.closest("[data-bin-to]")?.dataset.binTo;
  if (place != null && mode === "trash") return goBin(place ? { ...binAt, inner: place.slice(place.indexOf(":") + 1) } : null);
  const to = ev.target.closest("[data-to]")?.dataset.to;
  if (to == null) return;
  if (mode === "trash") openBin(false);
  else go(to);
});
// Backspace or Alt+↑: the folder above (from the trash: back to the download folder's); from the
// page too, where the focus went once what had it was drawn anew
document.addEventListener("keydown", (ev) => {
  if (!open || ev.defaultPrevented || (ev.target !== document.body && !modalEl.contains(ev.target))) return;
  if (ev.ctrlKey || ev.metaKey || ev.target.matches("input[type=search], input[type=text]")) return;
  if (!(ev.key === "Backspace" || (ev.altKey && ev.key === "ArrowUp"))) return;
  const cur = at();
  if (mode !== "trash" && !cur) return;
  ev.preventDefault();
  if (mode === "trash") binAt ? goBin(binUp(binAt)) : openBin(false);
  else go(parentOf(cur));
});
// Back gesture / button: unwind steps taken inside the modal, and close once back where it opened
onBack(modalEl, () => {
  const prev = trail.pop();
  if (!prev) return false;
  if (mode === "trash" && prev.mode === "trash") goBin(prev.at, true);
  else if (mode === "trash" && prev.mode !== "trash") openBin(false, true, prev.path);
  else go(prev.path, true);
  return true;
});
// Something moved to the trash or out of it (here, or elsewhere): the trash's button says how much is
// in it, and the trash shown is listed again
on("trash", () => {
  showBin();
  if (mode === "trash" && open) listBin();
});
/** The trash's button: what's in it, on hover. */
function showBin() {
  const { count: n = 0, size = 0 } = state.trash || {};
  const btn = $("#files-trash");
  btn.title = n ? `Trash: ${plural(n, "item")}${size ? `, ${bytes(size)}` : ""}` : "Trash: empty";
}
showBin();
showView();

/** Set an element's markup, unless it's that already (as each update of the job would). */
function put(selector, html) {
  const el = $(selector);
  if (el.dataset.html !== html) {
    el.innerHTML = html;
    el.dataset.html = html;
  }
}

// A listing's limits, as its note says where they stopped it (an open directory's)
const CUT = { files: "files", folders: "folders", depth: "folders deep" };

/** The title: the way to the folder shown. A job's, its title, then those between as one "…" menu,
 * then the one shown; the download folder's, its icon (Downloads, at its top), then its first
 * folder's name (a host's), those between as one "…" menu, then the one shown; the trash's, the
 * icon, then Trash, then what was put there, those between as one "…" menu, then the one shown. */
function way(job) {
  const el = $("#files-path");
  const names = mode === "trash" ? ["Trash", ...(binAt ? [binAt.name, ...folderParts(binAt.inner)] : [])]
    : here ? here.split("/") : [];
  // As it is (a job's changes come every second as it runs): not drawn again, nor a "…" menu shut
  const key = JSON.stringify([mode, names, mode === "job" ? job?.title || "" : binKey(binAt)]);
  if (el.dataset.key === key) return;
  const parts = [];
  if (mode === "job") {
    const title = esc(job?.title || UNTITLED);
    parts.push(names.length ? `<button type="button" class="host" data-to="" title="${title}">${title}</button>`
      : `<span class="here${job?.title ? "" : " untitled"}">${title}</span>`);
  } else {
    parts.push(names.length ? '<button type="button" class="root" data-to="" title="Downloads" aria-label="Downloads"><i class="bi bi-folder2-open"></i></button>'
      : '<span class="root-now"><i class="bi bi-folder2-open" aria-hidden="true"></i> Downloads</span>');
  }
  const between = [];
  names.forEach((name, i) => {
    const to = names.slice(0, i + 1).join("/");
    if (mode === "trash" && i < names.length - 1) { // (each a place in the trash: "" its list)
      const place = i === 0 ? "" : binKey({ id: binAt.id, inner: names.slice(2, i + 1).join("/") });
      if (i > 1) between.push({ place, name }); // (Trash, and what was put there, stay)
      else parts.push('<span class="sep">/</span>', `<button type="button" class="host" data-bin-to="${esc(place)}" title="${esc(name)}">${esc(name)}</button>`);
      return;
    }
    if (i === names.length - 1) {
      parts.push('<span class="sep">/</span>', `<span class="here" title="${esc(name)}">${esc(name)}</span>`);
    } else if (i === 0 && mode === "downloads") {
      parts.push('<span class="sep">/</span>', `<button type="button" class="host" data-to="${esc(to)}" title="${esc(name)}">${esc(name)}</button>`);
    } else {
      between.push({ to, name });
    }
  });
  if (between.length) { // "…": a single tappable menu of every folder in between
    const menu = between.map(({ to, place, name }) => `<li><button type="button" class="dropdown-item" ${
      place == null ? `data-to="${esc(to)}"` : `data-bin-to="${esc(place)}"`}>${esc(name)}</button></li>`).join("");
    const at = parts.length - 2; // (before the one shown)
    parts.splice(at, 0, '<span class="sep">/</span>', `<span class="dropdown"><button type="button" class="up" data-bs-toggle="dropdown"
      aria-expanded="false" data-bs-popper-config='{"strategy": "fixed"}' title="${plural(between.length, "folder")}"
      aria-label="${plural(between.length, "folder")} on the way">…</button><ul class="dropdown-menu">${menu}</ul></span>`);
  }
  el.innerHTML = parts.join("");
  el.dataset.key = key;
}

/** The title as the way to the folder shown, and what goes with it: a job's tag line; how long the trash
 * keeps things. */
function heading(job = state.jobs.get(jobId)) {
  way(job);
  const trash = $("#files-trash");
  trash.classList.toggle("active", mode === "trash");
  trash.setAttribute("aria-pressed", mode === "trash");
  $("#files-cut").classList.add("d-none"); // (a job's alone: below)
  if (mode === "trash") put("#files-via", kept ? `Kept ${plural(kept, "day")}, then purged` : "");
  if (mode !== "job" || !job) return;
  // The tag line: with which tool, from which site, on which profile
  const site = job.site ? ` from <span class="badge rounded-pill site">${esc(job.site)}</span>` : "";
  put("#files-via", `with ${toolBadge(job.tool)}${site} on ${proxyBadge(profile(job.proxy))}`);
  // Where its listing's limits stopped it (more files are there): "Listed up to its limit: 100,000 files"
  const cut = Object.entries(job.listing?.cut || {}).map(([limit, n]) => `${n.toLocaleString()} ${CUT[limit] || limit}`);
  $("#files-cut").classList.toggle("d-none", !cut.length);
  put("#files-cut", cut.length ? `<i class="bi bi-exclamation-triangle" aria-hidden="true"></i> Listed up to its limit${
    cut.length > 1 ? "s" : ""}: ${esc(cut.join(", "))}` : "");
}

// Follow the job: its files once listed, sizes as they are found, and while it runs,
// the files it has downloaded and the one it is on.
on("job", ({ job: changed, prev }) => {
  if (changed.id !== jobId) return;
  heading(changed); // e.g. titled by its listing
  const [now, before] = [changed.stats || {}, prev?.stats || {}];
  if (JSON.stringify(changed.listing) !== JSON.stringify(prev?.listing)) {
    // (sizes found, files downloaded: soon; at once as a run ends, or starts)
    if (changed.listing?.state === prev?.listing?.state && changed.status === prev?.status) reload();
    else load();
  }
  else if (changed.status !== prev?.status
    || JSON.stringify(now.downloading) !== JSON.stringify(before.downloading)) update();
  else if (now.file_bytes !== before.file_bytes || now.file_size !== before.file_size) tick();
});
