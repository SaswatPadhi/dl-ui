// Choosing which files of a job to download: its listed files as a list or as a grid
// of pictures (one to six per row), in any order. Files already downloaded, the one a running job
// is on (with a ring of how far it is), and those the site no longer has can't be changed;
// each kind can be hidden (downloaded, unavailable, chosen, not chosen, with no picture, with no
// clips); a running job can get a file next (⚡, where the ring would be). The title copies the
// job's link. Opened, files deleted from disk since they were downloaded can be chosen again; closed
// with changes not saved, it asks first. A finished job's new choice downloads at once. A downloaded
// file, tapped, plays (viewer.js). A single file's (curl's, once saved) has nothing to choose, order,
// filter or look for again: those are off. A completed or cancelled job's downloaded files can go to
// the trash (🗑 on each, Delete, or the viewer's 🗑), and Undo puts one back; one in the trash, chosen
// again, is put back as it's saved (not downloaded again).

import { ask } from "./ask.js";
import { on, profile, proxyBadge, state, toolBadge, UNTITLED } from "./state.js";
import { $, api, byName, bytes, copyLink, day, deletes, duration, esc, format, storage, toast } from "./util.js";
import { closeViewer, openViewer } from "./viewer.js";

const FINISHED = new Set(["completed", "failed", "cancelled"]);
const DELETABLE = new Set(["completed", "cancelled"]); // whose files can go to the trash (not a failed one's: retried)
const modalEl = $("#files-modal");
const modal = new bootstrap.Modal(modalEl);
const list = $("#files-list");
const sortEl = $("#files-sort"); // a button for each key
let jobId = null;
let one = false; // its listing is the one file it saved (curl's): nothing to choose
let items = []; // {idx, key, name, size, duration, date, thumb, preview, clips, selected, done, gone, failed, trashed}, by idx
let chosen = new Set(); // idx of the files to download, downloaded ones included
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
// Files in folders: a tool that names its files by their paths from the folder they all share
// (MEGA's folders, a host's, a manga's chapters) has them drawn under a heading for each folder,
// with a box for all of its files, their count and size; a heading folds its files away. Those at
// the top come first, then each folder's, from its first file in the order chosen (as listed, the
// biggest, the newest); within a folder, they're in that order. Each folder's blocks are in a box
// of its own, after its heading (which stays in view while they scroll, within its box).
let grouped = false; // (drawn under headings)
let members = new Map(); // folder -> its files' numbers
const folded = new Set(); // folders folded away (the job's)
let boxes = null; // folder -> its box, found once for all until they're drawn anew
const folderOf = (it) => it.name.slice(0, Math.max(0, it.name.lastIndexOf("/")));
const baseOf = (it) => it.name.slice(it.name.lastIndexOf("/") + 1);
let view = storage.get("dlui.files.view", "list").replace("big", "grid"); // ("big": 1.5's first builds)
let cols = storage.get("dlui.files.cols", matchMedia("(max-width: 575.98px)").matches ? 2 : 4); // pictures per row
let order = storage.get("dlui.files.order", "listed"); // e.g. "name", or "-size": largest first
let drawn = order; // the order the files are in: the chosen one, or as listed while no file has its key
// Files found while the dialog is open come at the end: they're drawn as listed meanwhile (and
// after, until an order is chosen), so that nothing drawn moves as they come.
let asListed = false;
let dirty = false; // files chosen or not by hand, since it opened or was saved
let saving = false;
const RELOAD = 4000; // ms: the files fetched again at most so often as the job finds sizes, say
let lastLoad = 0;
let later = null; // a fetch of the files, due once RELOAD has passed
let measured = ""; // the view and number per row whose files' height is known (--file-h)
// A key chosen anew starts the way most wanted: names A to Z, the largest, newest, longest first.
const START = { listed: "listed", name: "name", size: "-size", date: "-date", duration: "-duration" };
const TITLES = {
  listed: "As listed", "-listed": "As listed, reversed", name: "Name, A to Z", "-name": "Name, Z to A",
  size: "Smallest first", "-size": "Largest first", date: "Oldest first", "-date": "Newest first",
  duration: "Shortest first", "-duration": "Longest first",
};
// Whether downloaded files, those the site no longer has, chosen and unchosen ones, and those
// with no picture or no clips are shown: for every job's files.
const show = {
  done: storage.get("dlui.files.show-done", true),
  gone: storage.get("dlui.files.show-gone", true),
  selected: storage.get("dlui.files.show-selected", true),
  unselected: storage.get("dlui.files.show-unselected", true),
  nothumb: storage.get("dlui.files.show-nothumb", true),
  nopreview: storage.get("dlui.files.show-nopreview", true),
};
const SHOWN = {
  done: "downloaded files", gone: "unavailable files", selected: "selected files", unselected: "unselected files",
  nothumb: "files with no thumbnail", nopreview: "files with no preview",
};

const job = () => state.jobs.get(jobId);
/** Whether the job's downloaded files can go to the trash: it's completed or cancelled. */
const binnable = () => DELETABLE.has(job()?.status);
/** Whether some file has a key: the files can be sorted by those only. */
const has = (key) => key === "listed" || key === "name" || items.some((it) => it[key] != null);
/** Whether the running job is on this file now. */
const busy = (it) => job()?.status === "running" && (job().stats?.downloading || []).includes(it.key);
// Videos found here to have no clips: their files count as having none, as those the server found
// none of do (null).
const clipless = new Set();
/** A file's picture, if it has one (loaded by pump()). */
const picture = (it) => it.thumb && `api/jobs/${jobId}/items/${it.idx}/thumb?v=${it.thumb}`;
/** Whether a file has no picture yet: none, or one not fetched yet (it has once it loads here). */
const noThumb = (it) => !it.pictured;
/** Whether a file has no clips to play: not a video, or one found to have none. */
const noPreview = (it) => !it.preview || clipless.has(`${jobId} ${it.preview}`);

/** Open the dialog. A job's files are listed if they aren't yet; the job carries on
 * meanwhile, and a finished one stays finished until files it lacks are chosen. */
export async function openFiles(id) {
  const target = state.jobs.get(id);
  if (!target) return;
  jobId = id;
  one = Boolean(state.tools.find((t) => t.id === target.tool)?.one_file);
  folded.clear();
  for (const el of [$("#files-filter"), $("#files-shown"), ...modalEl.querySelectorAll("[data-select]")]) el.disabled = one;
  items = [];
  asListed = false;
  render(); // no files of the last job meanwhile
  more(target.listing);
  // As tall as it gets while its files are being listed (and until it's closed): nothing moves
  // as they come.
  modalEl.classList.toggle("listing", target.listing?.state !== "ready");
  heading(target);
  $("#files-filter").value = "";
  dirty = false;
  modal.show();
  let { listing } = target;
  try {
    if (listing?.state !== "ready" || !listing.looked_up) { // listed (or its sizes found) first
      ({ listing } = await api(`/jobs/${id}/list`, { method: "POST" }));
    }
  } catch (e) {
    toast(e.message);
  }
  load(listing, true);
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
  const was = new Set(items.filter((it) => it.trashed).map((it) => it.idx));
  for (const it of fresh) if (it.trashed && !was.has(it.idx)) chosen.delete(it.idx); // (to the trash meanwhile)
  items = fresh;
  asListed ||= finding;
  more(listing);
  if (!listed) return update(); // sizes found, files downloaded: in place, keeping what is chosen
  if (!again || drawn !== "listed" || (!grouped && byFolder() && added.some((it) => it.name.includes("/")))) return render();
  if (grouped) insert(added);
  else append(added);
  update();
}

/** Draw the files found meanwhile at the end, after those drawn, which stay put. */
function append(added) {
  const idle = ready === placed.length; // (no parts left to draw: these are next)
  placed.push(...added.map((it) => it.idx));
  if (idle) drawPart(drawing);
}

/** In folders, the files found meanwhile: each after the last of its folder's, or, of a new
 * folder, in its box after every other folder's (before those at the top, the last of all); those
 * drawn stay put. */
function insert(added) {
  const idle = ready === placed.length;
  for (const it of added) {
    const folder = folderOf(it);
    const mates = members.get(folder), top = members.get("");
    const at = mates ? placed.indexOf(mates.at(-1)) + 1 : folder && top ? placed.indexOf(top[0]) : placed.length;
    placed.splice(at, 0, it.idx);
    if (mates) mates.push(it.idx);
    else members.set(folder, [it.idx]);
    if (at > ready || (at === ready && !idle)) continue; // (to be drawn in its part)
    place(boxFor(folder), [it.idx]); // (after its folder's last)
    ready += 1;
  }
  filter(added.map((it) => it.idx));
}

/** Draw the next ``count`` files placed (as ordered, or found since) at the list's end, then the
 * others a part at a time, each in a task of its own so that the page answers meanwhile (``later``:
 * such a part, whose files are shown or hidden as it's drawn). */
function drawPart(mine, count = PART, later = false) {
  if (mine !== drawing) return; // (drawn anew since)
  const part = placed.slice(ready, ready + count);
  ready += part.length;
  for (let i = 0; i < part.length;) { // each folder's, in its box
    const box = boxFor(grouped ? folderOf(items[part[i]]) : null);
    let j = i + 1;
    while (j < part.length && (!grouped || folderOf(items[part[j]]) === box.dataset.folder)) j++;
    place(box, part.slice(i, j));
    i = j;
  }
  if (later) filter(part);
  if (ready < placed.length) setTimeout(() => drawPart(mine, PART, true));
}

/** The box a folder's files go in (``null``: the list, not in folders), made if it isn't there:
 * after every other folder's, before the box of those at the top, the last. */
function boxFor(folder) {
  if (folder === null) return list;
  const there = boxMap().get(folder);
  if (there) return there;
  const top = boxMap().get("");
  const tmp = document.createElement("template");
  tmp.innerHTML = folderBox(folder);
  const box = tmp.content.firstElementChild;
  if (top && folder) top.before(box);
  else list.append(box);
  boxes.set(folder, box);
  return box;
}

/** Files numbered ``idxs`` drawn at the end of ``box`` (the list, or a folder's): in its last
 * block while it has room for more shown, then in new ones; shown or hidden as they come. */
function place(box, idxs) {
  const query = nameQuery();
  let block = box.lastElementChild?.classList.contains("files-block") ? box.lastElementChild : null;
  let room = block ? BLOCK - countShown(block) : 0;
  let made = []; // {html, hidden, awaiting} of those going in the block being filled
  const flush = () => {
    if (!made.length) return;
    block.insertAdjacentHTML("beforeend", made.map((m) => m.html).join(""));
    const els = [...block.children].slice(-made.length);
    made.forEach((m, k) => {
      if (!m.hidden) return;
      els[k].classList.add("d-none");
      els[k].classList.toggle("awaiting", m.awaiting); // its picture's fetched all the same
    });
    fit(block);
    made = [];
  };
  for (const idx of idxs) {
    const it = items[idx];
    const [other, hidden] = hides(it, query);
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

/** Draw every file, in the chosen order. */
function render() {
  stopClips();
  drawn = !asListed && has(order.replace("-", "")) ? order : "listed";
  list.className = view === "list" ? "list-group list-group-flush" : "files-grid";
  list.style.setProperty("--cols", cols);
  if (measured !== `${view} ${cols}`) list.style.removeProperty("--file-h"); // (another view's)
  // At first, as many as reach as far down as the list is scrolled (by a file's height, once it's
  // known), so that it stays there
  const height = parseFloat(list.style.getPropertyValue("--file-h"));
  const rows = height ? Math.ceil((body.scrollTop + body.clientHeight) / height) : 0;
  grouped = byFolder() && items.some((it) => it.name.includes("/"));
  members = new Map();
  for (const it of grouped ? items : []) {
    const folder = folderOf(it);
    if (!members.has(folder)) members.set(folder, []);
    members.get(folder).push(it.idx);
  }
  placed = sorted().map((it) => it.idx);
  shown = new Map();
  ready = 0;
  list.replaceChildren();
  tiles = null;
  boxes = new Map();
  drawPart(++drawing, Math.max(PART, rows * (view === "list" ? 1 : cols)));
  showOrder();
  filter();
  summarize();
}

/** Redraw the files that changed, where they are. */
function update() {
  for (const it of items) {
    if (it.done || busy(it)) chosen.add(it.idx);
    else if (it.gone) chosen.delete(it.idx);
    const el = tileMap().get(it.idx);
    if (!el) continue; // (still to be drawn: as it is then)
    const html = draw(it);
    if (shown.get(it.idx) === html) continue;
    shown.set(it.idx, html);
    const tmp = document.createElement("template");
    tmp.innerHTML = html;
    const fresh = tmp.content.firstElementChild;
    for (const cls of ["d-none", "awaiting"]) fresh.classList.toggle(cls, el.classList.contains(cls)); // (as it was, till filter says)
    const focused = el.contains(document.activeElement); // (its checkbox, chosen with a key: still)
    el.replaceWith(fresh);
    tiles.set(it.idx, fresh); // (in its place in the map's order too)
    if (focused) document.getElementById(`file-${it.idx}`)?.focus({ preventScroll: true });
  }
  if (clips && !clips.tile.isConnected) stopClips(); // its tile was drawn anew
  showOrder(); // e.g. sizes found: Size offered
  filter();
  summarize();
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
    if (block.parentElement.classList.contains("folded")) continue; // (its folder's folded away: none)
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

function pump() {
  if (clipping || loading >= LOADING || !list.offsetParent) return; // (then the pictures; none while shut)
  measure();
  const { all, seen, blocks } = pending();
  const left = (pic) => pic.img.dataset.src && pic.img.isConnected; // (not under way, nor drawn anew)
  // The first shown tile that reaches into view: the blocks, then the tiles in the one there, go
  // down the list in its order, so this asks where a dozen of them are, not every one above.
  // Blocks are laid out even while what's in them isn't (out of view: content-visibility), so
  // asking where they are lays out none of them; and the tiles asked of are in the one in view.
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
  const first = at < seen.length ? seen[at].at : 0;
  const next = []; // from there on down (those awaiting their pictures too), then those shown above
  for (let i = first; i < all.length && next.length < LOADING - loading; i++) if (left(all[i])) next.push(all[i].img);
  for (let i = 0; i < first && next.length < LOADING - loading; i++) if (all[i].seen && left(all[i])) next.push(all[i].img);
  for (const img of next) {
    const src = img.dataset.src;
    const settle = () => {
      loading -= 1;
      loaded.add(src);
      const idx = img.closest("[data-idx]")?.dataset.idx;
      if (idx != null && img.isConnected) shown.set(Number(idx), draw(items[idx])); // as it is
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
  const head = grouped ? list.querySelector(".folder-head")?.offsetHeight || 0 : 0; // (one, at the top)
  const el = document.elementFromPoint(box.left + 24, box.top + head + 24)?.closest("#files-list [data-idx]");
  const height = el?.getBoundingClientRect().height;
  if (!height) return; // (none there: a gap, say; next time)
  measured = as;
  list.style.setProperty("--file-h", `${height}px`);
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
let clips = null; // {tile, timer, player: {loop, stop}}

/** Clip ``n``'s dot (faint, ``ghost``, while it isn't cut): tapped, that clip plays over and over. */
const dot = (n, ghost = false) => `<button type="button" class="clip-dot${ghost ? " ghost" : ""}" data-n="${n}" style="grid-column: ${n + 1}"
  title="Play clip ${n + 1} over and over" aria-label="Play clip ${n + 1} over and over"></button>`;
/** A video's dots, once a clip of it is cut: one for each, the others faint in their places. */
const dotsOf = (it) => `<span class="clip-dots" style="--slots: ${slots(it)}">${
  Array.from({ length: slots(it) }, (_, n) => dot(n, !it.clips.includes(n))).join("")}</span>`;
/** The places for a video's dots: one for each clip it may have (a length unknown here may be found). */
const slots = (it) => (it.duration && it.duration < SHORT ? 1 : clipCount());

/** Play a video tile's clips one after another, or clip ``first`` over and over. */
function playClips(tile, first = -1) {
  const it = items[tile.dataset.idx];
  const key = `${jobId} ${it.preview}`; // (as noPreview() names it)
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
  const url = (n) => `api/jobs/${jobId}/items/${it.idx}/preview/${n}?v=${it.preview}`;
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
  let dots = pic.querySelector(".clip-dots"); // (those cut before)
  if (!dots) {
    dots = pic.appendChild(Object.assign(document.createElement("span"), { className: "clip-dots" }));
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
  /** A dot for each clip that's cut, the playing one's lit, a spinning one for each being cut,
   * and while any is either, a faint one in the place of each other one it may have. */
  function paint() {
    const places = Math.min(count, Number(dots.style.getPropertyValue("--slots")) || clipsOf);
    const any = had.size > 0 || asked.size > 0;
    for (let n = 0; n < clipsOf; n++) {
      let el = dots.querySelector(`[data-n="${n}"]`);
      const ghost = !had.has(n) && !asked.has(n);
      if (n >= places || (ghost && !any)) {
        el?.remove();
        continue;
      }
      if (!el) {
        dots.insertAdjacentHTML("beforeend", dot(n)); // (in its own place)
        el = dots.lastElementChild;
      }
      const waiting = !had.has(n) && asked.has(n);
      el.classList.toggle("ghost", ghost);
      el.classList.toggle("wait", waiting);
      if (waiting && !el.firstElementChild) el.innerHTML = '<span class="spinner-border" aria-hidden="true"></span>';
      else if (!waiting) el.replaceChildren();
      el.classList.toggle("on", playing?.dataset.n === String(n));
    }
  }
  /** Clip ``n`` is cut: its dot stays, also when the file is drawn again (as it's drawn now). */
  function cut(n) {
    had.add(n);
    const now = items[it.idx];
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
  /** None at all: not a video after all, so its file has no preview. */
  function none() {
    tile.removeAttribute("data-preview");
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
      paint(); // the dots of the clips that are cut, none lit
      if (!dots.children.length) dots.remove();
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

/** Play a tile's clips once it has been under the pointer for ``wait`` ms. */
function preview(tile, wait) {
  if (tile === clips?.tile) return;
  stopClips();
  const played = { tile, player: null };
  played.timer = setTimeout(() => { played.player = playClips(tile); }, wait);
  clips = played;
}

// A dot tapped: its clip plays over and over, at once.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest(".clip-dot");
  if (!el) return;
  ev.preventDefault(); // the file stays chosen or not
  const tile = el.closest(".file-tile");
  if (clips?.tile === tile && clips.player) return clips.player.loop(Number(el.dataset.n));
  stopClips();
  clips = { tile, timer: null, player: playClips(tile, Number(el.dataset.n)) };
});

list.addEventListener("pointerover", (ev) => {
  const tile = ev.target.closest(".file-tile[data-preview]");
  if (ev.pointerType === "mouse" && tile) preview(tile, 300); // resting on it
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

function sorted() {
  const key = drawn.replace("-", "");
  const dir = drawn.startsWith("-") ? -1 : 1;
  const all = key === "listed" ? (dir > 0 ? items : [...items].reverse()) : [...items].sort((a, b) => {
    const x = a[key], y = b[key];
    if (x == null || y == null) return (x == null) - (y == null) || a.idx - b.idx; // unknown last
    const diff = key === "name" ? byName(x, y) : (x > y) - (x < y);
    return dir * diff || a.idx - b.idx;
  });
  if (!grouped) return all;
  // Each folder's, from its first file; then those at the top, last, so that the folders are
  // found, not under a long run of files (until 3.1, first)
  const by = new Map(), top = [];
  for (const it of all) {
    const folder = folderOf(it);
    if (!folder) {
      top.push(it);
      continue;
    }
    if (!by.has(folder)) by.set(folder, []);
    by.get(folder).push(it);
  }
  return [...[...by.values()].flat(), ...top];
}

/** Whether the job's tool names its files by their folders. */
function byFolder() {
  return Boolean(state.tools.find((t) => t.id === job()?.tool)?.folders);
}

/** A folder's box, for its blocks of files: after its heading (but the files at the top's, which
 * have none), with what folds them away, a box for all of them, its path, and their count and size
 * (showHeads fills those in). */
function folderBox(folder) {
  return `<div class="files-folder" data-folder="${esc(folder)}">${!folder ? "" : `<div class="folder-head">
    <button type="button" class="btn btn-sm fold"><i class="bi bi-chevron-down"></i></button>
    <input class="form-check-input" type="checkbox" aria-label="All of ${esc(folder)}">
    <span class="folder-name text-truncate" title="${esc(folder)}">${esc(folder.split("/").join(" / "))}</span>
    <span class="folder-meta text-body-secondary text-nowrap"></span>
  </div>`}</div>`;
}

/** Each folder's box, by its folder. */
function boxMap() {
  boxes ??= new Map([...list.querySelectorAll(":scope > .files-folder")].map((el) => [el.dataset.folder, el]));
  return boxes;
}

/** The headings of the folders of the files numbered ``only`` (else all): each one's box (its
 * files shown that can be chosen: all chosen, some, or none), how many files it has and how big
 * they are (of those chosen too, if not all or none); hidden while all of its files are. */
function showHeads(only, query = nameQuery()) {
  showFoldAll();
  if (!grouped) return;
  const which = only ? new Set([...only].map((idx) => folderOf(items[idx]))) : null;
  for (const [folder, box] of boxMap()) {
    if (which && !which.has(folder)) continue;
    let files = 0, on = 0, size = 0, sizeOn = 0, shown = 0, open = 0, openOn = 0;
    for (const idx of members.get(folder) || []) {
      const it = items[idx];
      const now = busy(it), picked = chosen.has(idx) || now;
      files += 1;
      on += picked;
      size += it.size || 0;
      if (picked) sizeOn += it.size || 0;
      if (hides(it, query)[1]) continue;
      shown += 1;
      if (!(one || it.done || now || it.gone)) {
        open += 1;
        openOn += picked;
      }
    }
    box.classList.toggle("d-none", !shown);
    box.classList.toggle("folded", folded.has(folder));
    const el = box.firstElementChild?.classList.contains("folder-head") ? box.firstElementChild : null;
    if (!el) continue; // (those at the top: no heading)
    const all = el.querySelector("input");
    all.checked = open ? openOn === open : on === files;
    all.indeterminate = openOn > 0 && openOn < open;
    all.disabled = !open;
    // Partly chosen: those chosen, of all ("2 / 3 files · 677 MB / 1.1 GB"); else all of them.
    const some = on && on < files;
    const of = (part, all) => (some ? `${part} / ${all}` : all);
    const count = `${of(on.toLocaleString(), files.toLocaleString())} file${files === 1 ? "" : "s"}`;
    const big = size ? of(bytes(sizeOn), bytes(size)) : "";
    el.querySelector(".folder-meta").textContent = [count, big].filter(Boolean).join(" · ");
    const fold = el.querySelector(".fold");
    fold.setAttribute("aria-expanded", !folded.has(folder));
    fold.title = folded.has(folder) ? "Expand" : "Collapse";
    fold.setAttribute("aria-label", `${fold.title} ${folder}`);
  }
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

function draw(it) {
  const now = busy(it);
  const box = (cls = "") => `<input class="form-check-input ${cls}" type="checkbox" id="file-${it.idx}"
    ${chosen.has(it.idx) || now ? "checked" : ""} ${it.done || now || it.gone || one ? "disabled" : ""}>`;
  const next = job()?.status === "running" && !it.done && !now && !it.gone
    ? '<button type="button" class="btn btn-sm now" data-now title="Download now" aria-label="Download now"><i class="bi bi-lightning-charge-fill"></i></button>'
    : it.done && binnable()
      ? '<button type="button" class="btn btn-sm now bin" data-bin title="Move to the trash" aria-label="Move to the trash"><i class="bi bi-trash3"></i></button>'
      : "";
  const cls = it.done ? " done" : now ? " busy" : it.gone ? " gone" : it.trashed ? " trashed" : "";
  // Tapped (or Enter), it plays: a downloaded file, or the one being downloaded, as far as it's there
  const play = it.done || now ? ' data-play tabindex="0"' : "";
  if (view !== "list") {
    const src = picture(it);
    const dots = it.preview && it.clips.length ? dotsOf(it) : "";
    // (for: its checkbox, not the clips' dots before it, though they're buttons too)
    return `<label class="file-tile${cls}" for="file-${it.idx}" data-idx="${it.idx}"${play}${noPreview(it) ? "" : " data-preview"}
      title="${esc(it.gone ? `${it.name}: ${it.gone}` : it.name)}">
      <span class="pic">${src
        ? `<img ${loaded.has(src) ? "src" : "data-src"}="${src}" alt="">`
        : `<i class="bi ${it.duration || it.preview ? "bi-film" : "bi-file-earmark"}"></i>`}${dots}</span>
      ${box()}${now ? ring(it) : next}
      <span class="name text-truncate">${esc(grouped ? baseOf(it) : it.name)}</span>
      <span class="meta text-body-secondary text-truncate">${meta(it)}</span>
    </label>`;
  }
  return `<label class="list-group-item d-flex gap-2 align-items-start file-row${cls}" data-idx="${it.idx}"${play}>
      ${box("mt-1 flex-shrink-0")}
      <span class="min-w-0 flex-grow-1">
        <span class="name-clamp" title="${esc(it.name)}">${esc(grouped ? baseOf(it) : it.name)}</span>
        <span class="d-block meta text-body-secondary">${meta(it)}</span>
      </span>${now ? ring(it) : next}
    </label>`;
}

/** "4:12 · 12.3 MB · Nov 2, 2026 · downloaded"; a tile's mark comes first, and its date and the
 * mark's word show where it's wide enough (.roomy). */
function meta(it) {
  const parts = [duration(it.duration), bytes(it.size)].filter(Boolean).map(esc);
  const date = esc(day(it.date));
  const [mark, label, tone] = it.done ? ['<i class="bi bi-check-circle-fill text-success"></i>', "downloaded", "text-success"]
    : it.gone ? ['<i class="bi bi-slash-circle"></i>', `unavailable: ${esc(it.gone)}`, ""]
    : it.trashed ? ['<i class="bi bi-trash3"></i>', "in the trash", ""]
    : it.failed ? ['<i class="bi bi-exclamation-triangle-fill"></i>', `failed: ${esc(it.failed)}`, "text-danger-emphasis"]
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

/** "Save 37 files · 4.2 GB": how many are chosen and how big they are, downloaded ones included;
 * a finished job's new choice, "Download 3 more · 1.2 GB". And how many files are downloaded,
 * unavailable, chosen and not, and have no picture or no clips, on the eyes that show them. */
function summarize() {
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
    done: count((it) => it.done), gone: count((it) => it.gone), selected: picked.length,
    unselected: items.length - picked.length, nothumb: count(noThumb), nopreview: count(noPreview),
  };
  for (const [kind, n] of Object.entries(counts)) $(`#files-${kind}-count`).textContent = items.length ? n.toLocaleString() : "";
}

const nameQuery = () => $("#files-filter").value.trim().toLowerCase();

/** Whether a file is hidden: [by the name filter (``query``) or an eye, or by either or for having
 * no picture yet]. */
function hides(it, query) {
  const other = !one && ((query && !it.name.toLowerCase().includes(query))
    || (it.done && !show.done) || (it.gone && !show.gone) || !show[chosen.has(it.idx) ? "selected" : "unselected"]
    || (noPreview(it) && !show.nopreview));
  return [other, other || (!one && noThumb(it) && !show.nothumb)];
}

/** Show the files the name filter and the eyes leave, and hide the others: those numbered ``only``
 * (whose files changed: their pictures came, say), else all of them. */
function filter(only) {
  const query = nameQuery();
  const changed = new Map(); // box -> {blocks: those with a file shown or hidden anew, n: how many}
  for (const idx of only ?? tileMap().keys()) {
    const el = tileMap().get(idx);
    if (!el) continue; // (still to be drawn: shown or not as it is)
    const it = items[idx];
    const [other, hidden] = hides(it, query);
    if (el.classList.contains("d-none") !== hidden) {
      el.classList.toggle("d-none", hidden);
      const block = el.parentElement, box = block.parentElement;
      if (!changed.has(box)) changed.set(box, { blocks: new Set(), n: 0 });
      changed.get(box).blocks.add(block);
      changed.get(box).n += 1;
    }
    el.classList.toggle("awaiting", !other && hidden && !!it.thumb); // its picture's fetched all the same
  }
  for (const [box, { blocks, n }] of changed) rebalance(box, blocks, n > BLOCK);
  showHeads(only, query);
  const visible = items.reduce((n, it) => n + !hides(it, query)[1], 0); // (drawn or still to be)
  waiting = null; // (those shown, or awaiting their pictures, may have changed)
  $("#files-none").classList.toggle("d-none", !items.length || visible > 0);
  showShown(visible);
  pump(); // the pictures of the files shown
}

function showView() {
  for (const btn of modalEl.querySelectorAll("[data-view]")) {
    btn.classList.toggle("active", btn.dataset.view === view);
    btn.setAttribute("aria-pressed", btn.dataset.view === view);
  }
  $("#files-cols-menu").classList.toggle("active", view === "grid"); // the grid's own
  for (const item of modalEl.querySelectorAll("[data-cols]")) {
    item.classList.toggle("active", Number(item.dataset.cols) === cols);
    item.setAttribute("aria-current", Number(item.dataset.cols) === cols);
  }
}

/** The order on its buttons: one for each key some file has, the files' order pressed, and
 * each key's icon the way it sorts (or would, chosen). */
function showOrder() {
  for (const btn of sortEl.children) {
    const key = btn.dataset.sort;
    const value = key === drawn.replace("-", "") ? drawn : START[key];
    const listing = job()?.listing;
    // Sizes on their way: their button there already, so that nothing moves as it comes
    const coming = key === "size" && !has(key) && Boolean(listing?.looking_up || listing?.state === "listing");
    btn.hidden = !has(key) && !coming;
    btn.disabled = one || listing?.state === "listing" || coming; // (until all are found: see asListed)
    btn.classList.toggle("active", value === drawn);
    btn.setAttribute("aria-pressed", value === drawn);
    btn.lastElementChild.className = `bi bi-caret-${value.startsWith("-") ? "down" : "up"}-fill`;
    btn.title = TITLES[value];
  }
}

function setOrder(value) {
  asListed = false;
  order = drawn = value;
  storage.set("dlui.files.order", order);
  if (items.length) render();
  else showOrder();
}

async function save() {
  if (saving) return; // (asking first, or saving)
  const id = jobId;
  const finished = FINISHED.has(job()?.status);
  const selected = [...chosen].filter((idx) => !items[idx].done);
  saving = true;
  try {
    if (!finished && !items.some((it) => chosen.has(it.idx)) && !await ask(
      "No files are chosen: the job will finish without downloading any. Save anyway?", { ok: "Save" })) return;
    // (those found after these: chosen if all these are, as the job takes them)
    const saved = await api(`/jobs/${id}/items`, { method: "PUT", body: { selected, seen: items.length } });
    dirty = false; // (saved, whatever comes next)
    // A finished job re-opens (paused) for the files it lacks: they're downloaded now, as the button said
    if (finished && selected.length && saved?.status === "paused") await api(`/jobs/${id}/resume`, { method: "POST" });
    modal.hide();
  } catch (e) {
    toast(e.message);
  } finally {
    saving = false;
  }
}

/** A running job gets this file next, then carries on with the others. */
async function downloadNow(idx) {
  try {
    await api(`/jobs/${jobId}/items/${idx}/now`, { method: "POST" });
    chosen.add(idx);
    update();
  } catch (e) {
    toast(e.message);
  }
}

/** A folder's box, ticked or not: its files shown that can be chosen, all chosen, or none. */
function chooseFolder(ev) {
  const head = ev.target.closest(".folder-head");
  if (!head) return false;
  const files = members.get(head.parentElement.dataset.folder) || [];
  const on = ev.target.checked, query = nameQuery();
  for (const idx of files) {
    const it = items[idx];
    if (one || it.done || busy(it) || it.gone || hides(it, query)[1]) continue;
    if (on) chosen.add(idx);
    else chosen.delete(idx);
    const box = tileMap().get(idx)?.querySelector("input");
    if (box) box.checked = on;
  }
  dirty = true;
  summarize();
  filter(files); // (chosen files hidden, say)
  return true;
}

const foldAll = $("#files-fold-all");
/** The button that collapses every folder, or, once all are, expands them again: there only with
 * folders. */
function showFoldAll() {
  const folders = grouped ? [...members.keys()].filter(Boolean) : [];
  foldAll.classList.toggle("d-none", !folders.length);
  const all = folders.length > 0 && folders.every((folder) => folded.has(folder));
  const label = all ? "Expand all folders" : "Collapse all folders";
  foldAll.title = label;
  foldAll.setAttribute("aria-label", label);
  foldAll.firstElementChild.className = `bi ${all ? "bi-arrows-expand" : "bi-arrows-collapse"}`;
}
foldAll.addEventListener("click", () => {
  const folders = [...members.keys()].filter(Boolean);
  if (folders.every((folder) => folded.has(folder))) folded.clear();
  else for (const folder of folders) folded.add(folder);
  filter();
});

// A folder's heading, tapped (but on its box): its files fold away, or come back.
list.addEventListener("click", (ev) => {
  const head = ev.target.closest(".folder-head");
  if (!head || ev.target.closest("input")) return;
  const folder = head.parentElement.dataset.folder;
  if (!folded.delete(folder)) folded.add(folder);
  filter(members.get(folder) || []);
});

list.addEventListener("change", (ev) => {
  if (chooseFolder(ev)) return;
  const idx = Number(ev.target.closest("[data-idx]").dataset.idx);
  if (ev.target.checked) chosen.add(idx);
  else chosen.delete(idx);
  shown.delete(idx); // (ticked as the box is, not as drawn: drawn anew as the choice changes next)
  dirty = true;
  summarize();
  filter([idx]); // e.g. chosen, while chosen files are hidden
});
// A downloaded file, tapped (it can't be chosen or not), or Enter or Space on it: it plays, over the
// picker.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-play]");
  if (!el || ev.defaultPrevented || ev.target.closest(".clip-dot, [data-now], [data-bin]")) return;
  ev.preventDefault(); // (its box stays as it is)
  play(items[el.dataset.idx]);
});
list.addEventListener("keydown", (ev) => {
  if (!ev.target.matches("[data-play]")) return;
  if (deletes(ev) && binnable()) { // (Delete: to the trash)
    ev.preventDefault();
    if (!ev.repeat) bin(items[ev.target.dataset.idx]);
    return;
  }
  if (ev.key !== "Enter" && ev.key !== " ") return;
  ev.preventDefault();
  play(items[ev.target.dataset.idx]);
});

/** Play a downloaded file (or the one being downloaded, as far as it's there); the others, before and
 * after it as shown, come with it. Closed, the file shown last has the focus here (in view). */
function play(it) {
  stopClips();
  const query = nameQuery();
  const playable = placed.map((idx) => items[idx]).filter((f) => f && (f.done || busy(f)) && !hides(f, query)[1]);
  const files = playable.map((f) => ({
    idx: f.idx, name: f.name, src: `/jobs/${jobId}/items/${f.idx}/file`, picture: f.thumb ? picture(f) : null,
    partial: !f.done, // (being downloaded)
  }));
  openViewer(files, Math.max(0, playable.indexOf(it)), (last) => tileMap().get(last.idx)?.focus(),
    binnable() ? () => load() : null);
}

/** A downloaded file to the trash: not downloaded, nor chosen; Undo puts it back. */
async function bin(it) {
  const id = jobId;
  let entry;
  try {
    entry = await api(`/jobs/${id}/items/${it.idx}/file`, { method: "DELETE" });
  } catch (e) {
    toast(e.message);
    return;
  }
  if (id === jobId && items[it.idx]?.key === it.key) {
    chosen.delete(it.idx);
    items[it.idx] = { ...items[it.idx], done: false, selected: false, trashed: true }; // (as the server has it now)
    update();
  }
  toast(`${it.name}: moved to the trash`, "dark", { label: "Undo", run: async () => {
    try {
      await api(`/trash/${entry.id}/restore`, { method: "POST" });
    } catch (e) {
      toast(e.message);
    }
    if (id === jobId) load();
  } });
}

list.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-bin]");
  if (!btn) return;
  ev.preventDefault(); // (it doesn't play)
  bin(items[btn.closest("[data-idx]").dataset.idx]);
});

list.addEventListener("click", (ev) => {
  if (!ev.target.closest("[data-now]")) return;
  ev.preventDefault();
  downloadNow(Number(ev.target.closest("[data-idx]").dataset.idx));
});
list.addEventListener("dblclick", (ev) => {
  if (ev.target.closest(".clip-dot")) return; // dots tapped in turn
  const el = ev.target.closest("[data-idx]");
  if (el?.querySelector("[data-now]")) downloadNow(Number(el.dataset.idx));
});
// A picture that can't be had: a plain icon instead.
list.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image"></i>';
}, true);
// A picture fetched: its file has one now (and shows, if it was hidden for having none).
list.addEventListener("load", (ev) => {
  const it = ev.target.tagName === "IMG" && items[ev.target.closest("[data-idx]")?.dataset.idx];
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
    filter(only);
  });
}
$("#files-filter").addEventListener("input", () => filter());
/** What's shown, on the button that opens the eyes: "All 120 files", or "25 of 120 shown" (and its eye
 * shut) while a kind of file is hidden, or the name filter hides some. */
function showShown(visible) {
  const btn = $("#files-shown");
  const hiding = Object.values(show).includes(false);
  const all = items.length.toLocaleString();
  btn.firstElementChild.className = `bi bi-eye${hiding ? "-slash" : ""}`;
  btn.lastElementChild.textContent = !items.length ? "All files"
    : hiding || visible < items.length ? `${visible.toLocaleString()} of ${all} shown`
    : items.length === 1 ? "1 file" : `All ${all} files`;
}
/** Each eye: open while its files are shown, shut while they're hidden; the button that opens them
 * all again, greyed out while they are. */
function showEyes() {
  for (const [kind, shown] of Object.entries(show)) {
    const eye = $(`#files-show-${kind}`);
    eye.setAttribute("aria-pressed", shown);
    eye.firstElementChild.className = `bi bi-eye${shown ? "" : "-slash"}`;
    eye.title = `${shown ? "Hide" : "Show"} ${SHOWN[kind]}`;
  }
  $("#files-show-all").disabled = !Object.values(show).includes(false);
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
    filter();
  });
}
$("#files-show-all").addEventListener("click", () => {
  for (const kind of Object.keys(show)) setShown(kind, true);
  showEyes();
  filter();
});
showEyes();
modalEl.querySelector('[aria-label="Select"]').addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-select]");
  if (!btn) return;
  const all = btn.dataset.select === "all";
  const query = nameQuery();
  for (const it of items) { // those shown (drawn or still to be) whose boxes can be ticked
    if (one || it.done || busy(it) || it.gone || hides(it, query)[1]) continue;
    if (all) chosen.add(it.idx);
    else chosen.delete(it.idx);
    const box = tileMap().get(it.idx)?.querySelector("input");
    if (box) box.checked = all;
    dirty = true;
  }
  summarize();
  filter();
});
modalEl.querySelector('[aria-label="View"]').addEventListener("click", (ev) => {
  const n = Number(ev.target.closest("[data-cols]")?.dataset.cols);
  const next = n ? "grid" : ev.target.closest("[data-view]")?.dataset.view; // so many per row: the grid
  if (n && n !== cols) {
    cols = n;
    storage.set("dlui.files.cols", cols);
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
    storage.set("dlui.files.view", view);
    if (items.length) render();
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
let asking = false; // looking for new files, until the server answers: then as the job says
$("#files-refresh").addEventListener("click", async () => {
  const id = jobId;
  asking = true;
  $("#files-refresh").disabled = true; // a spinner until the job's files are listed again
  let answer = null;
  try {
    answer = await api(`/jobs/${id}/refresh`, { method: "POST" });
  } catch (e) {
    toast(e.message);
  }
  asking = false;
  if (id === jobId) heading(answer || job()); // (its updates may come after it)
});
// How often the job's files are listed again by themselves, for new ones (never, at first): so many
// hours apart, after everything else. The clock's menu, under when they last were; the clock is blue
// while they are.
const EVERY = [0, 6, 12, 24, 168]; // hours: never, every 6 or 12 hours, every day, every week
$("#files-auto-menu").addEventListener("click", async (ev) => {
  const item = ev.target.closest("[data-hours]");
  if (!item) return;
  const id = jobId;
  $("#files-auto").focus(); // (not the item, hidden with its menu: keys go on to the dialog)
  try {
    const changed = await api(`/jobs/${id}`, { method: "PATCH", body: { refresh_hours: Number(item.dataset.hours) } });
    if (id === jobId) heading(changed); // (its update may come after it)
  } catch (e) {
    toast(e.message);
  }
});
/** How often, in words: "every 6 hours", "every day", "every 2 weeks". */
function every(hours) {
  const [n, unit] = hours % 168 === 0 ? [hours / 168, "week"] : hours % 24 === 0 ? [hours / 24, "day"]
    : hours >= 1 ? [hours, "hour"] : [Math.max(1, Math.round(hours * 60)), "minute"];
  return n === 1 ? `every ${unit}` : `every ${n} ${unit}s`;
}
/** When, as a time if it's today ("4:19 PM"), else with its day ("Dec 12, 4:19 PM"; its year too, if
 * it isn't this one's). */
function stamp(iso) {
  const at = new Date(iso);
  const today = new Date();
  const time = format(at, { hour: "numeric", minute: "2-digit" });
  if (at.toDateString() === today.toDateString()) return time;
  const year = at.getFullYear() === today.getFullYear() ? {} : { year: "numeric" };
  return `${format(at, { month: "short", day: "numeric", ...year })}, ${time}`;
}
$("#files-title button").addEventListener("click", () => copyLink(job()?.url, modalEl));
// Closed (✕, Esc, a tap beside it, back) with changes not saved: it asks first.
let closing = false; // asking
modalEl.addEventListener("hide.bs.modal", (ev) => {
  if (!dirty || saving || $("#app-view").classList.contains("d-none")) return; // (signed out: no)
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
  clearTimeout(later);
  later = null;
  modalEl.classList.remove("listing");
  jobId = null;
});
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

function heading(job) {
  $("#files-title span").textContent = job.title || UNTITLED;
  $("#files-title span").classList.toggle("untitled", !job.title);
  const hours = job.refresh_hours || 0;
  const auto = $("#files-auto");
  auto.classList.toggle("on", hours > 0);
  auto.title = `Refresh: ${hours ? every(hours) : "never"}`;
  auto.setAttribute("aria-label", auto.title);
  // The menu: when its files were last listed (or that they're being listed again), on one line with
  // "Refresh:" (the menu as wide as that needs), then the choices (and one set otherwise, through the
  // API), the job's checked
  const listing = job.listing || {};
  const synced = listing.refreshing ? "Syncing…" : `Synced: ${listing.listed_at ? stamp(listing.listed_at) : "not yet"}`;
  const menu = [...new Set([...EVERY, hours])].sort((a, b) => a - b).map((n) => `<li><button type="button"
      class="dropdown-item${n === hours ? " active" : ""}"${n === hours ? ' aria-current="true"' : ""} data-hours="${n}">${
      n ? every(n).replace(/^e/, "E") : "Never"}</button></li>`).join("");
  put("#files-auto-menu", `<li><h6 class="dropdown-header">${esc(synced)} · Refresh:</h6></li>${menu}`);
  // The tag line: with which tool, from which site, on which profile
  const site = job.site ? ` from <span class="badge rounded-pill site">${esc(job.site)}</span>` : "";
  put("#files-via", `with ${toolBadge(job.tool)}${site} on ${proxyBadge(profile(job.proxy))}`);
  // Where its listing's limits stopped it (more files are there): "Listed up to its limit: 100,000 files"
  const cut = Object.entries(job.listing?.cut || {}).map(([limit, n]) => `${n.toLocaleString()} ${CUT[limit] || limit}`);
  $("#files-cut").classList.toggle("d-none", !cut.length);
  put("#files-cut", cut.length ? `<i class="bi bi-exclamation-triangle" aria-hidden="true"></i> Listed up to its limit${
    cut.length > 1 ? "s" : ""}: ${esc(cut.join(", "))}` : "");
  // (its spinner meanwhile, as while they're listed)
  $("#files-refresh").disabled = one || asking || Boolean(job.listing?.refreshing) || job.listing?.state === "listing";
  $("#files-auto").disabled = one; // (nothing new to look for)
}

// Follow the job: its files once listed, sizes as they are found, and while it runs,
// the files it has downloaded and the one it is on.
on("job", ({ job: changed, prev }) => {
  if (changed.id !== jobId) return;
  heading(changed); // e.g. titled by its listing
  const [now, before] = [changed.stats || {}, prev?.stats || {}];
  if (JSON.stringify(changed.listing) !== JSON.stringify(prev?.listing)) {
    if (changed.listing?.state === prev?.listing?.state) reload(); // (sizes found, files downloaded)
    else load();
  }
  else if (changed.status !== prev?.status
    || JSON.stringify(now.downloading) !== JSON.stringify(before.downloading)) update();
  else if (now.file_bytes !== before.file_bytes || now.file_size !== before.file_size) tick();
});
