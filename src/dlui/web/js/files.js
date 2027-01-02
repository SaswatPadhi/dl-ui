// Files, a folder at a time, as a list or as a grid of pictures (one to four per row), in any order;
// the way there is the title (its first folder whole, those between as "…", the one shown), a
// ".." first in each folder goes up one (as Backspace or Alt+↑ do), and Search finds names in the
// folder and every folder below it. One window, for a few uses:
//
// - a job's files (jobfiles.js), to choose which to download;
// - the download folder's (downloads.js), to choose what to delete;
// - the trash's (trash.js), to choose what to put back, or to purge;
// - every file that has copies (sets.js), to choose which are cleared of them, and a file's copies
//   (dupes.js), from any of those.
//
// Each time it's opened, or goes from one to another, what it shows is an object made anew (Files),
// with all that changes in it: its files, those chosen, where among them it is, their order. So
// nothing of one is left for the next, and an answer that comes late changes the one that asked,
// which draws nothing once another is shown. Here is what they share: how files are ordered, drawn
// and chosen, and the window's buttons and keys, which ask the one shown (``current``).
//
// A downloaded file, tapped, plays (viewer.js). One that has copies has an icon that says how many,
// and how many of them are downloaded (layers.js); tapped, it shows them (dupes.js).

import { fit, onBack } from "./back.js";
import { clipPlayer, dotsOf } from "./clips.js";
import { dupesButton } from "./layers.js";
import { state } from "./state.js";
import { tileList } from "./tiles.js";
import { $, byName, bytes, day, deletes, duration, esc, hold, storage } from "./util.js";
import { closeViewer, openViewer } from "./viewer.js";

export const modalEl = $("#files-modal");
export const modal = new bootstrap.Modal(modalEl);
export const list = $("#files-list");
const holding = hold(list); // (its rows keep their places till what's pressed has had its click)
const orderEls = [...modalEl.querySelectorAll(".files-order")]; // their buttons, one for each key (each kind's own)
const narrow = matchMedia("(max-width: 575.98px)").matches;
// A key chosen anew starts the way most wanted: names A to Z, the largest, newest, longest first, and
// files with the most copies; of a file's copies, the most alike, and the most pixels, first; of sets of
// them, those with the most extra.
const START = {
  listed: "listed", name: "name", size: "-size", date: "-date", saved: "-saved", deleted: "-deleted", duration: "-duration",
  overall: "-overall", visual: "-visual", named: "-named", pixels: "-pixels", extra: "-extra", alike: "-alike", copies: "-copies",
  updated: "-updated", matches: "-matches",
};
const TITLES = {
  listed: "As listed", "-listed": "As listed, reversed", name: "Name, A to Z", "-name": "Name, Z to A",
  size: "Smallest first", "-size": "Largest first", date: "Oldest first", "-date": "Newest first",
  saved: "Saved earliest", "-saved": "Recently saved",
  deleted: "Deleted earliest", "-deleted": "Recently deleted",
  duration: "Shortest first", "-duration": "Longest first",
  overall: "Least alike first", "-overall": "Most alike first", visual: "Look least alike first", "-visual": "Look most alike first",
  named: "Names least alike first", "-named": "Names most alike first", pixels: "Fewest pixels first", "-pixels": "Most pixels first",
  extra: "Least extra first", "-extra": "Most extra first", alike: "Least alike first", "-alike": "Most alike first",
  copies: "Fewest items first", "-copies": "Most items first", updated: "Updated earliest", "-updated": "Recently updated",
  matches: "Fewest matches first", "-matches": "Most matches first",
};
// Shown among the files, numbered past them: ".." (this one), and a job's folders
export const EXTRA = 2 ** 30;
// A tile that plays as it's tapped (or Enter); and an archive's, which opens, as a folder does (its
// ``marks``)
export const PLAYS = ' data-play tabindex="0"';
export const OPENS = { keys: ' data-open tabindex="0"', icon: "bi-file-earmark-zip-fill" };

export const parentOf = (path) => path.slice(0, Math.max(0, path.lastIndexOf("/")));
export const join = (folder, name) => (folder && name ? `${folder}/${name}` : folder || name);
export const baseName = (path) => path.slice(path.lastIndexOf("/") + 1);
export const folderDepth = (path) => (path ? path.split("/").length : 0);
/** A file's address in the API, by its path: each name on its way encoded. */
export const address = (path) => path.split("/").map(encodeURIComponent).join("/");
export const plural = (n, one) => `${n.toLocaleString()} ${one}${n === 1 ? "" : "s"}`;
/** What a window with nothing in it says: an icon (a name of Bootstrap's, or markup), big, and words
 * under it; and what to do about it (``more``: a button). The same wherever it's said, in any view. */
export const hollow = (icon, said, more = "") => `<div class="hollow">${icon.startsWith("<") ? icon
  : `<i class="bi ${icon}" aria-hidden="true"></i>`}<div class="fw-medium text-body">${said}</div>${more}</div>`;
/** What it says of a search with no finds. */
export const UNFOUND = hollow("bi-search", "No names match");
/** What's typed in Search. */
export const nameQuery = () => $("#files-filter").value.trim().toLowerCase();
/** The key of an order: "-size"'s is "size". */
export const keyOf = (order) => order.replace("-", "");

/** What the window shows, while it's open: Files. */
export let current = null;

export const clips = clipPlayer(list, {
  entry: (idx) => current?.entry(idx),
  key: (it) => current?.clip(it, 0), // (its first clip's address: no two files' are alike)
  clip: (it, n) => current.clip(it, n),
  cut: (idx) => tiles.changed(idx),
  none: (idx) => current?.recount(idx),
  idle: () => tiles.pump(),
});
export const tiles = tileList(list, {
  entry: (idx) => current?.entry(idx),
  draw: (it) => current.draw(it),
  picture: (it) => current.picture(it),
  ahead: () => current.ahead,
  hides: (it) => current.hides(it),
  came: (idx) => current.came(current.entry(idx)),
  left: () => { if (clips.tile()?.isConnected === false) clips.stop(); }, // (scrolled away as its clips played)
  busy: clips.busy,
});
/** Whether a file has no clips to play: not a video, or one found to have none. */
export const noPreview = (it) => !it.preview || clips.none(it);

/** Open the window, on ``files``. */
export function openWindow(files) {
  trail = [];
  show(files);
}

/** Show ``files`` in the window from now on, rather than what it showed. */
export function show(files) {
  closeViewer();
  current?.leave();
  clearTimeout(searching);
  current = files;
  modalEl.dataset.window = files.kind;
  modalEl.classList.remove("listing");
  for (const el of modalEl.querySelectorAll("[data-mode]")) el.classList.toggle("d-none", !el.dataset.mode.split(" ").includes(files.kind));
  for (const el of [$("#files-more"), $("#files-cut")]) el.classList.add("d-none"); // (a job's, at times)
  for (const el of [$("#files-filter"), $("#files-shown"), ...modalEl.querySelectorAll("[data-select]")]) el.disabled = files.one;
  const { query = files.one ? "" : files.searched, spot = null } = files.was ?? {};
  files.was = null;
  files.spot = spot;
  $("#files-filter").value = query; // (as it's come back to; opened, what was searched for there last)
  files.begin();
  showView();
  files.render(true);
  files.heading();
  modal.show();
  files.start();
}

// The steps taken since the window was opened (into a folder, or the trash), one for each of the back
// gesture's (back.js): the places left, {kind, key, depth, was, back}: what kind of files' (Files.kind),
// which one, how deep it is, how it was left (a folder: as Files.was), and what goes back there
let trail = [];

/** A step taken, deeper: from the place ``left``. */
export function stepIn(left) {
  trail.push(left);
  fit();
}

/** The step taken from a place that was passed on the way here, if it was: gone back to, that one and
 * those since are none. */
export function stepBack(kind, key) {
  const at = trail.findLastIndex((t) => t.kind === kind && t.key === key);
  if (at === -1) return null;
  const [step] = trail.splice(at);
  fit();
  return step;
}

/** Up, to a place ``depth`` deep: the steps of its kind from there on are none. */
export function stepUp(kind, depth) {
  while (trail.at(-1)?.kind === kind && trail.at(-1).depth >= depth) trail.pop();
  fit();
}

/** What the window shows, from the moment it's opened, or goes to it, till it shows something else.
 *
 * What a kind of it is, it says itself:
 * - ``kind``, its name; ``prefs``, what its like were shown as is stored under (and what was searched for
 *   in each, by ``whose`` it is); ``viewPrefs``, the prefix for its list/grid view and grid columns
 *   (``prefs`` by default); ``orders``, the keys its files can be sorted by, and ``firstOrder``;
 * - ``start()``, as it's shown; ``leave()``, as something else is; ``again()``, to list its files again;
 *   ``summarize()``, its footer;
 * - its files: ``file(idx)``, one by its number; ``found()``, those in the folder shown, or that Search
 *   finds (``search()``, as it's typed; ``pause()``, how long after); ``nothing(empty)``, what to say
 *   under them, if anything (``empty``: none is shown);
 * - the folder shown: ``here``, its path; ``at``, the one it's on the way to; ``root()``, the title's
 *   first, called ``top``, and how many of the names after that are written out (``whole``);
 * - a file: ``picture``, ``clip`` and ``src``, its addresses; ``icon``, ``marks``, ``folderMarks``,
 *   ``mark``, ``where``, ``date`` and ``counted``, what its tile has (draw);
 * - what's done with one: ``choosing(ev)``, whether a tap chooses; ``choosable``, whether its box can be
 *   ticked; ``flips``, whether Space does; ``press``, held; ``deleting``, what Delete does;
 *   ``pathOf(folder)`` and ``moveTo(path)``, a folder opened. */
export class Files {
  // The files ({idx, key, name, size, duration, date, thumb, preview, clips, selected, done, gone,
  // failed, trashed}, by idx): a job's, all of them; else the folder's shown (the download folder's, or
  // the trash's), its folders among them ({folder: true, files, ...})
  items = [];
  chosen = new Set(); // idx of the files to download (downloaded ones included), or to delete
  extra = new Map(); // shown among them, by number: "..", and a job's folders
  one = false; // a job's one file, with nothing to choose, order or look for (curl's)
  dirty = false; // changed by hand, and not saved (a job's choice): the window asks before it closes
  view = "list"; // or "grid"
  cols = 4; // to a row, in the grid
  order = "name"; // the one chosen, e.g. "name", or "-size": largest first
  drawn = "name"; // the one they're in: that, or the first one while no file has its key
  lastPicked = null; // (Shift and a click: from there)
  asks = 0; // times its files were asked for: an answer to an earlier ask that comes later is old
  was = null; // {query, spot}: what was searched for, and which file was where, as it's left to come back to
  spot = null; // that, come back to, till its files are there (tiles.spot)
  counting = null; // the files to count and show or hide again (recount)

  /** Whether the window shows it. Nothing is drawn of it otherwise. */
  get shown() { return current === this; }

  /** The storage prefix for the list/grid view and the grid's column count: its own ``prefs``, unless it
   * shows part of another window's files, as an archive opened from a job's files does. */
  get viewPrefs() { return this.prefs; }

  /** As its like were shown last. */
  begin() {
    this.view = storage.get(`${this.viewPrefs}.view`, "list").replace("big", "grid"); // ("big": 1.5's first builds)
    this.cols = Math.min(4, storage.get(`${this.viewPrefs}.cols`, narrow ? 2 : 4)); // (up to 6, before 3.8)
    const was = storage.get(`${this.prefs}.order`, this.firstOrder).replace("modified", "date"); // (3.3's)
    this.order = TITLES[was] && this.orders.includes(keyOf(was)) ? was : this.firstOrder;
  }

  /** What was typed in Search there last, for it to have again as it's opened: kept as the order is, but
   * each job's, and each file's copies', its own (``whose``), as the names in one say nothing of another's. */
  get searched() { return storage.get(`${this.prefs}.search`, {})[this.whose] ?? ""; }

  get whose() { return ""; }

  /** What's typed there now, kept; nothing, forgotten. (Emptied for another folder, what was typed stays.) */
  keepSearch(text) {
    const all = Object.entries(storage.get(`${this.prefs}.search`, {})).filter(([whose]) => whose !== this.whose);
    if (text.trim()) all.push([this.whose, text]);
    storage.set(`${this.prefs}.search`, Object.fromEntries(this.stillKept(all)));
  }

  /** Of what's kept so ([whose, text]), what's to stay: no removed job's (once it's known which there
   * are: the page may be so new that none is here yet). */
  stillKept(all) { return state.jobs.size ? all.filter(([id]) => !id || state.jobs.has(id)) : all; }

  // --- its files ------------------------------------------------------------------

  /** A file, a folder or "..", by its number (from a tile's data-idx too). */
  entry(idx) {
    return idx >= EXTRA ? this.extra.get(Number(idx)) : this.file(Number(idx));
  }

  /** Shown among the files: "..", in a folder, but while searching (every match comes from below it). */
  gather() {
    const above = nameQuery() ? null : this.above();
    return new Map(above ? [[EXTRA, { idx: EXTRA, up: true, name: "..", ...above }]] : []);
  }

  /** Whether a file is hidden: [by an eye, or by that or for having no picture yet]. */
  hides() { return [false, false]; }

  /** Whether the files can be sorted by a key: by most, once some file has it. */
  has(key) {
    if (key === "matches") return this.orders.includes(key) && this.items.some((it) => this.dupesOf(it)); // (once one has)
    return this.orders.includes(key) && (key === "listed" || key === "name" || this.items.some((it) => it[key] != null));
  }

  /** The order they're to be in. */
  wanted() { return this.has(keyOf(this.order)) ? this.order : this.firstOrder; }

  /** What's shown, in its order: "..", then its folders, then its files (by size or saved time, folders
   * and files together: the biggest or latest first, whatever it is). Unknown last. */
  /** What a file (or folder) is put in order by, in an order (``key``): its value of it (a folder's,
   * as listed: its first file's number; by its matches, how many copies of it are found so far). */
  sortValue(it, key) {
    if (key === "matches") return (this.dupesOf(it)?.[0] ?? 1) - 1;
    return key === "listed" ? (it.folder ? it.first : it.idx) : it[key];
  }

  sorted() {
    const all = [...[...this.extra.values()].filter((it) => it.folder), ...this.found()];
    const key = keyOf(this.drawn);
    const dir = this.drawn.startsWith("-") ? -1 : 1;
    const value = (it) => this.sortValue(it, key);
    all.sort((a, b) => {
      if (key !== "size" && key !== "saved" && key !== "deleted" && Boolean(a.folder) !== Boolean(b.folder)) return a.folder ? -1 : 1;
      const x = value(a), y = value(b);
      if (x == null || y == null) return (x == null) - (y == null) || byName(a.name, b.name);
      const diff = key === "name" ? byName(x, y) : (x > y) - (x < y);
      return dir * diff || byName(a.name, b.name) || a.idx - b.idx;
    });
    const up = this.extra.get(EXTRA);
    return up ? [up, ...all] : all;
  }

  // --- drawn ------------------------------------------------------------------------

  /** Draw every file (and folder) of the folder shown, in their order; ``top``: from the top (another
   * folder). */
  render(top = false) {
    if (!this.shown) return;
    if (holding.held) return this.owe(top);
    if (!clips.tile() || list.contains(clips.tile())) clips.stop(); // (a file's own window's play on)
    this.drawn = this.wanted();
    this.extra = this.gather();
    const spot = this.items.length ? this.spot : null; // (not till they're listed: ".." alone is there then)
    if (tiles.show(this.sorted().map((it) => it.idx), this, top, spot)) this.spot = null;
    // (what had the focus isn't there: the window has it, for keys such as Esc; but not while the viewer,
    // or a question, is over it: theirs)
    if (!document.querySelector("dialog[open]") && !modalEl.contains(document.activeElement)) modalEl.focus({ preventScroll: true });
    this.showOrder();
    this.filter();
    this.summarize();
  }

  /** Drawn anew once a press on the list is over (``hold``): from the ``top``, if that was asked for meanwhile. */
  owe(top) {
    this.owedTop ||= top;
    holding.later(() => {
      const from = this.owedTop;
      this.owedTop = false;
      this.render(from);
    });
  }

  /** Redraw the files (and folders) that changed, where they are (those numbered ``only``, if given). */
  update(only) {
    if (!this.shown) return;
    tiles.redraw(only);
    if (clips.tile()?.isConnected === false) clips.stop(); // its tile was drawn anew
    this.showOrder(); // e.g. sizes found: Size offered
    this.filter(only);
    this.summarize();
  }

  /** Show the files that aren't hidden, and hide the others: those numbered ``only`` (whose files
   * changed: their pictures came, say), else all of them; and say so where none is left. */
  filter(only) {
    if (!this.shown) return;
    tiles.hide(only);
    const placed = tiles.placed();
    const seen = (idx) => { const it = this.entry(idx); return it && !this.hides(it)[1] ? it : null; };
    const empty = !placed.some((idx) => { const it = seen(idx); return it && !it.up; }); // (".." alone: still nothing)
    const said = this.nothing(empty);
    if (said) put("#files-none", said);
    $("#files-none").classList.toggle("d-none", !said);
    list.classList.toggle("bare", empty && !placed.some(seen)); // (it takes no room: what's said stays put in any view)
    tiles.pump(); // the pictures of the files shown
  }

  /** Count a file that changed, and show or hide it again, with all those that changed at once. */
  recount(idx) {
    if (!this.counting) {
      this.counting = new Set();
      requestAnimationFrame(() => {
        const only = [...this.counting];
        this.counting = null;
        this.settle(only);
      });
    }
    this.counting.add(idx);
  }

  /** How many files' pictures load ahead of the scrolling: a job's whole gallery's (sites are slow to give
   * them), but of thousands. */
  get ahead() { return 1000; }

  /** A file's picture came. */
  came() {}

  /** Files changed in place, but how they're drawn (one was ticked, its picture came): counted, and
   * shown or hidden again. */
  settle(only) {
    if (!this.shown) return;
    this.summarize();
    this.filter(only);
  }

  /** The order on its buttons: one for each key some file has, the files' order pressed, and each key's
   * icon the way it sorts (or would, chosen); none where nothing's listed (a folder of the download
   * folder's with nothing in it, the trash emptied), but while the words searched for are typed (they
   * stay, as they find nothing, or something again). */
  showOrder() {
    for (const el of orderEls) el.hidden = this.bare() && !nameQuery();
    for (const btn of orderEls.flatMap((el) => [...el.children])) {
      const key = btn.dataset.sort;
      const value = key === keyOf(this.drawn) ? this.drawn : START[key];
      const coming = !this.has(key) && this.coming(key); // (there already, so that nothing moves as it comes)
      btn.hidden = !this.has(key) && !coming;
      btn.disabled = this.fixed() || coming;
      btn.classList.toggle("active", value === this.drawn);
      btn.setAttribute("aria-pressed", value === this.drawn);
      btn.firstElementChild.className = `bi bi-arrow-${value.startsWith("-") ? "down" : "up"}`; // (no caret: a menu's)
      btn.title = TITLES[value];
    }
  }

  /** Whether there's nothing there, as listed. */
  bare() { return false; }

  /** Whether the order can't be changed now. */
  fixed() { return false; }

  /** Whether files are to have a key none has yet (their sizes, being found). */
  coming() { return false; }

  /** Another order, as one of its buttons says: that key's, or if it's the one they're in, the other way
   * round. */
  sort(key) {
    this.order = key !== keyOf(this.drawn) ? START[key] : this.drawn.startsWith("-") ? key : `-${key}`;
    storage.set(`${this.prefs}.order`, this.order);
    this.render();
  }

  /** So many to a row, in the grid. */
  columns(n) {
    this.cols = n;
    storage.set(`${this.viewPrefs}.cols`, n);
    tiles.columns(n);
  }

  /** As a list, or as a grid. */
  as(view) {
    this.view = view;
    storage.set(`${this.viewPrefs}.view`, view);
    this.render();
  }

  /** The title: the way to the folder shown. Its first, then the names from there on: the first
   * ``whole`` of them, those between as one "…" menu, then the one shown. */
  heading() {
    if (!this.shown) return;
    const names = this.names();
    const parts = [this.root()];
    const between = [];
    names.forEach((name, i) => {
      if (i === names.length - 1) parts.push('<span class="sep">/</span>', `<span class="here" title="${esc(name)}">${esc(name)}</span>`);
      else if (i < this.whole) parts.push('<span class="sep">/</span>', `<button type="button" class="host" ${this.link(i)} title="${esc(name)}">${esc(name)}</button>`);
      else between.push(`<li><button type="button" class="dropdown-item" ${this.link(i)}>${esc(name)}</button></li>`);
    });
    if (between.length) { // "…": a single tappable menu of every folder in between
      const n = plural(between.length, "folder");
      parts.splice(-2, 0, '<span class="sep">/</span>', `<span class="dropdown"><button type="button" class="up" data-bs-toggle="dropdown"
      aria-expanded="false" data-bs-popper-config='{"strategy": "fixed"}' title="${n}"
      aria-label="${n} in between">…</button><ul class="dropdown-menu">${between.join("")}</ul></span>`);
    }
    put("#files-path", parts.join("")); // (as it was, as a job runs: a "…" menu stays open)
  }

  // --- a tile, or a row ---------------------------------------------------------------

  /** A file. ``marks``, what's its kind's own: its class; its box, ticked (``on``) or one that can't be
   * (``off``); its buttons, ``top`` and ``bottom``; ``keys``, what it does as it's tapped, or has the
   * focus; its ``name``; and in the list, an ``icon`` before that, and a line ``under`` what's said of
   * it. */
  draw(it) {
    if (it.up) return this.drawUp(it);
    if (it.folder) return this.drawFolder(it);
    const { cls = "", on = this.chosen.has(it.idx), off = false, top = "", bottom = "", beside = "", keys = PLAYS, name = it.name, icon = "", under = "", boxed = "" } = this.marks(it);
    const box = (of = "") => (`<input class="form-check-input ${of}" type="checkbox" id="file-${it.idx}"
    ${on ? "checked" : ""} ${off ? "disabled" : ""}${boxed}>`);
    const dupes = this.dupesOf(it);
    const copies = dupes ? dupesButton(...dupes) : "";
    if (this.view !== "list") {
      const src = this.picture(it);
      const dots = noPreview(it) ? "" : dotsOf(it); // (a video's, from the first)
      const said = `<span class="name text-truncate">${esc(name)}</span>
      <span class="meta text-body-secondary text-truncate">${this.meta(it)}</span>`;
      const tail = copies + beside;
      // (for: its checkbox, not the clips' dots before it, though they're buttons too; its copies'
      // icon at the right of its two lines, centred on them)
      return `<label class="file-tile${cls}" for="file-${it.idx}" data-idx="${it.idx}"${keys}${dots && " data-preview"}
      title="${esc(it.gone ? `${it.name}: ${it.gone}` : it.name)}">
      <span class="pic">${src
        ? `<img ${tiles.loaded(src) ? "src" : "data-src"}="${src}" alt="">`
        : `<i class="bi ${this.icon(it)}"></i>`}${bottom}</span>${dots}
      ${box()}${top}
      ${tail ? `<span class="tile-text"><span class="lines">${said}</span>${tail}</span>` : said}
    </label>`;
    }
    // (its box and buttons centred on its lines; its copies' icon after its name)
    const named = `<span class="name-clamp" title="${esc(it.name)}">${icon && `<i class="bi ${icon} folder-icon" aria-hidden="true"></i>`}${esc(name)}</span>`;
    return `<label class="list-group-item d-flex gap-2 align-items-center file-row${cls}" data-idx="${it.idx}"${keys}>
      ${box("flex-shrink-0")}
      <span class="min-w-0 flex-grow-1">
        ${copies ? `<span class="title-line">${named}${copies}</span>` : named}
        <span class="d-block meta text-body-secondary">${this.meta(it)}</span>${under && `<span class="d-block under">${under}</span>`}
      </span>${acts(top, bottom)}
    </label>`;
  }

  /** "..": the folder above, by name, tapped (or Enter) to go there. */
  drawUp(it) {
    const label = esc(`Up to ${it.title}`);
    if (this.view !== "list") {
      return `<div class="file-tile up-tile" data-idx="${it.idx}" data-up tabindex="0" role="button" title="${label}" aria-label="${label}">
      <span class="pic"><i class="bi bi-arrow-90deg-up" aria-hidden="true"></i></span>
      <span class="name text-truncate">..</span>
      <span class="meta text-body-secondary text-truncate">${esc(it.title)}</span>
    </div>`;
    }
    return `<div class="list-group-item list-group-item-action d-flex gap-2 align-items-center file-row up-row" data-idx="${it.idx}" data-up
      tabindex="0" role="button" aria-label="${label}">
      <i class="bi bi-arrow-90deg-up up-icon" aria-hidden="true"></i>
      <span class="min-w-0 flex-grow-1">
        <span class="name-clamp">..</span>
        <span class="d-block meta text-body-secondary">${esc(it.title)}</span>
      </span>
    </div>`;
  }

  /** A folder: tapped (or Enter), it's shown; its box chooses it, or what its kind says
   * (``folderMarks``: as a file's, and ``partly``, its box neither ticked nor not). */
  drawFolder(it) {
    const { on = this.chosen.has(it.idx), partly = false, off = false, top = "", bottom = "", beside = "", label = `Choose ${it.name}` } = this.folderMarks(it);
    const box = (of = "") => (`<input class="form-check-input ${of}" type="checkbox" id="file-${it.idx}"
    aria-label="${esc(label)}"${on ? " checked" : ""}${partly ? " data-some" : ""}${off ? " disabled" : ""}>`);
    if (this.view !== "list") {
      const said = `<span class="name text-truncate">${esc(it.name)}</span>
      <span class="meta text-body-secondary text-truncate">${this.folderMeta(it)}</span>`;
      return `<label class="file-tile folder-tile" for="file-${it.idx}" data-idx="${it.idx}" data-open tabindex="0" title="${esc(it.name)}">
      <span class="pic"><i class="bi bi-folder-fill" aria-hidden="true"></i>${bottom}</span>
      ${box()}${top}
      ${beside ? `<span class="tile-text"><span class="lines">${said}</span>${beside}</span>` : said}
    </label>`;
    }
    return `<label class="list-group-item d-flex gap-2 align-items-center file-row folder-row" data-idx="${it.idx}" data-open tabindex="0">
      ${box("flex-shrink-0")}
      <span class="min-w-0 flex-grow-1">
        <span class="name-clamp" title="${esc(it.name)}"><i class="bi bi-folder-fill folder-icon" aria-hidden="true"></i>${esc(it.name)}</span>
        <span class="d-block meta text-body-secondary">${this.folderMeta(it)}</span>
      </span>${acts(top, bottom)}
    </label>`;
  }

  marks() { return {}; }

  folderMarks() { return {}; }

  /** How many copies a file has (itself among them), and how many of those are downloaded: [copies,
   * downloaded], as the server says (``dupes``); none where it has no other. */
  dupesOf(it) { return it.dupes?.[0] > 1 ? it.dupes : null; }

  /** What marks a file apart: [icon, word, color, whether its icon says it alone], or nothing. */
  mark() { return []; }

  /** The date shown on a file or folder. */
  date(it) { return day(it.date); }

  /** Where a file or folder is, or was, where that isn't the folder shown: before what's said of it. */
  place(it) {
    const where = this.where(it);
    return where ? `<span class="where"><i class="bi bi-folder2" aria-hidden="true"></i> ${esc(where)}</span>` : "";
  }

  /** "12 files · 96 MB · Mar 3, 2024", as its kind counts them (``counted``). */
  folderMeta(it) {
    return [this.place(it), ...this.counted(it), this.view === "list" && esc(this.date(it))].filter(Boolean).join(" · ");
  }

  /** "✓ 4:12 · 12.3 MB · Nov 2, 2026" (a search's finds, their folder first): its mark first, then its
   * word at the end, but for one that says it alone (downloaded's ✓); a tile's date and that word show
   * where it's wide enough (.roomy). */
  meta(it) {
    const parts = [this.place(it), esc(duration(it.duration)), esc(bytes(it.size))].filter(Boolean);
    const date = esc(this.date(it));
    const [icon, word, color, alone = false] = this.mark(it);
    const mark = icon ? `<i class="bi ${icon}" role="img" title="${word}" aria-label="${word}"></i> ` : "";
    const said = icon && !alone ? `<span class="${color}">${word}</span>` : "";
    if (this.view === "list") return mark + [...parts, date, said].filter(Boolean).join(" · ");
    const more = [date, said].filter(Boolean);
    const roomy = more.length ? `<span class="roomy">${parts.length ? " · " : ""}${more.join(" · ")}</span>` : "";
    return `${mark}${parts.join(" · ")}${roomy}`;
  }

  // --- chosen, opened, played -----------------------------------------------------------

  /** A file (or folder) chosen, or not. */
  pick(it, on) {
    if (on) this.chosen.add(it.idx);
    else this.chosen.delete(it.idx);
  }

  /** A box ticked, or not, by hand. */
  tick(it, on) {
    this.pick(it, on);
    tiles.ticked(it.idx); // (as the box is, not as it was drawn)
    this.lastPicked = it.idx;
    this.settle([it.idx]); // e.g. chosen, while chosen files are hidden
  }

  /** Chosen, if it wasn't: else not. */
  flip(it) {
    this.pick(it, !this.chosen.has(it.idx));
    this.lastPicked = it.idx;
    this.update();
  }

  /** Those from the last one chosen to this one, chosen: whether there's one to start from. */
  range(it) {
    const placed = tiles.placed();
    if (it.up || this.lastPicked == null || !placed.includes(this.lastPicked)) return false;
    const [from, to] = [placed.indexOf(this.lastPicked), placed.indexOf(it.idx)].sort((a, b) => a - b);
    for (const f of placed.slice(from, to + 1).map((idx) => this.entry(idx))) if (f && this.choosable(f)) this.pick(f, true);
    this.lastPicked = it.idx;
    this.update();
    return true;
  }

  /** All of those shown (drawn or still to be) whose boxes can be ticked, chosen or not. */
  all(on) {
    for (const it of tiles.placed().map((idx) => this.entry(idx))) {
      for (const f of it ? this.within(it) : []) if (this.choosable(f)) this.pick(f, on);
    }
    this.update();
  }

  /** What a box chooses: what it's on. */
  within(it) { return [it]; }

  choosing(ev) { return ev.ctrlKey || ev.metaKey; }

  choosable(it) { return !it.up; }

  /** A folder opened, or "..". */
  into(it) { this.go(it.up ? it.to : this.pathOf(it), it.idx); }

  /** A place shown, and a step taken there, by the folder tapped (``idx``). One gone back to is as it was
   * left: with what was searched for there, and that folder where it was in view. */
  go(to, idx) {
    const { kind, at } = this;
    const step = stepBack(kind, this.key(to));
    if (!step && this.depth(to) > this.depth(at)) {
      const was = { query: $("#files-filter").value, spot: tiles.spot(idx) };
      stepIn({ kind, key: this.key(at), depth: this.depth(at), was, back: () => current.goTo(at, was) });
    } else if (!step) stepUp(kind, this.depth(to));
    this.goTo(to, step?.was);
  }

  /** A place shown: a folder (as it was left, if it's gone back to: ``was``). */
  async goTo(to, { query = "", spot = null } = {}) {
    $("#files-filter").value = query; // (a search is for the folder it was typed in)
    this.spot = spot;
    const lost = !modalEl.contains(document.activeElement);
    await this.moveTo(to);
    // (the folder tapped, drawn anew: what has the focus is its first, for keys; or the one it was left by)
    if (!this.shown || list.contains(document.activeElement) || document.activeElement === $("#files-filter")) return;
    if (lost || !modalEl.contains(document.activeElement)) list.querySelector("[data-idx]")?.focus({ preventScroll: true });
  }

  // A place is a folder's path (the trash's have more to them): what it's known by, how deep it is, the
  // one above ({to, title}), and those on the way to it, what leads to each, as it's tapped

  key(place) { return place; }

  depth(place) { return folderDepth(place); }

  above() {
    if (!this.here) return null;
    const to = parentOf(this.here);
    return { to, title: baseName(to) || this.top };
  }

  names() { return this.here ? this.here.split("/") : []; }

  link(i) { return `data-to="${esc(this.names().slice(0, i + 1).join("/"))}"`; }

  follow(to) { this.go(to); }

  /** Up, to the folder above: whether there's one. */
  up() {
    if (!this.at) return false;
    this.go(parentOf(this.at));
    return true;
  }

  /** Open a file in the unified viewer; the others shown come with it to step through. */
  play(it) {
    clips.stop();
    const shown = tiles.placed().map((idx) => this.entry(idx)).filter((f) => f && this.viewable(f));
    const idxs = shown.map((f) => f.idx);
    const start = idxs.indexOf(it.idx);
    if (start < 0) openViewer(this, [it.idx], 0);
    else openViewer(this, idxs, start);
  }

  /** Whether an item is included when stepping through files in the viewer. */
  viewable(it) { return !it.folder && !it.up; }

  /** Whether a file can be loaded directly from the server (vs. remote clips/thumbnail/icon). */
  local(it) { return this.playable(it); }

  playable() { return true; }

  /** Whether a file isn't all there yet (being downloaded). */
  partial() { return false; }

  /** Whether a file stays as the viewer's Trash is pressed: none has one then. */
  stays() { return false; }

  /** Destructive footer action in the viewer (right edge), or null if none applies. */
  trashAction(it) { return this.local(it) && !this.stays(it) ? { label: "Trash" } : null; }
}

/** A row's buttons, at its right: the bottom one (⚡, or a ring), then the top one (🗑). */
const acts = (top, bottom) => (top || bottom ? `<span class="acts">${bottom}${top}</span>` : "");

/** Set an element's markup, unless it's that already (as each update of a job would). */
export function put(selector, html) {
  const el = $(selector);
  if (el.dataset.html !== html) {
    el.innerHTML = html;
    el.dataset.html = html;
  }
}

function showView() {
  const { view, cols } = current;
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

// --- the list's clicks and keys -------------------------------------------------------------

/** The file, folder or ".." that something in the list is of. */
export const entryAt = (el) => current.entry(el.closest("[data-idx]")?.dataset.idx);

list.addEventListener("change", (ev) => {
  const it = entryAt(ev.target);
  if (it) current.tick(it, ev.target.checked);
});
// A downloaded file, tapped (it can't be chosen or not), or Enter or Space on it: it plays, over the
// picker.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-play]");
  if (!el || ev.defaultPrevented || ev.target.closest(".clip-dot, [data-now], [data-bin], [data-dupes], input")) return;
  if (current.choosing(ev)) return; // (its label ticks its box, or not)
  ev.preventDefault(); // (its box stays as it is)
  current.play(entryAt(el));
});
list.addEventListener("keydown", (ev) => {
  const el = ev.target.closest("[data-idx]");
  const onRow = el && (el === ev.target || el.querySelector("input") === ev.target);
  const it = onRow && entryAt(el);
  if (!it) return;
  if (deletes(ev)) {
    const run = current.deleting(it);
    if (!run) return;
    ev.preventDefault();
    if (!ev.repeat) run();
    return;
  }
  if (el !== ev.target || (ev.key !== "Enter" && ev.key !== " ")) return;
  const run = ev.key === " " && current.flips(it) ? () => current.flip(it)
    : el.matches("[data-open], [data-up]") ? () => current.into(it)
    : el.matches("[data-play]") ? () => current.play(it) : null;
  if (!run) return;
  ev.preventDefault();
  run();
});
// A folder tapped (but on its box, or its buttons), or "..": it's shown.
list.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-open], [data-up]");
  if (!el || ev.target.closest("input, [data-now], [data-bin], [data-dupes]") || (el.matches("[data-open]") && current.choosing(ev))) return;
  ev.preventDefault(); // (its box stays as it is)
  const it = entryAt(el);
  if (it) current.into(it);
});

// As it's looked through: tapped, a file plays and a folder opens; checkboxes are available on
// hover/focus on desktop and always on touch, alongside long-press on touch. Shift+click selects a
// range, Esc clears the selection (a job's choice stays).
const LONG = 450; // ms held still: a long press
let pressing = null; // {x, y, timer}: a touch held, maybe long
let pressed = false; // a long press chose something: the click its lifting brings (if any) is none
list.addEventListener("pointerdown", (ev) => {
  pressed = false; // (a new touch, or a click: none of a long press's)
  if (ev.pointerType !== "touch" || ev.target.closest(".clip-dot, input, [data-now], [data-bin], [data-dupes]")) return;
  const it = entryAt(ev.target);
  if (!it || !current.pressable(it)) return;
  clearTimeout(pressing?.timer);
  pressing = { x: ev.clientX, y: ev.clientY, timer: setTimeout(() => {
    pressing = null;
    pressed = true;
    clips.stop();
    current?.press(it);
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
  if (pressed) pressed = false; // the long press's own click: nothing more (a folder isn't opened, nor ticked)
  else {
    const it = ev.shiftKey && entryAt(ev.target);
    if (!it || !current.range(it)) return;
  }
  ev.preventDefault();
  ev.stopPropagation();
}, true);
// Esc while something's chosen (but by a job's window): none is (the window stays)
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape" || !current || document.querySelector("dialog[open]") || !current.clear()) return;
  ev.preventDefault();
  ev.stopPropagation();
}, true);
// A picture that can't be had: a plain icon instead.
list.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image"></i>';
}, true);

// --- the window's own -----------------------------------------------------------------------

let searching = null; // a search, once typing stops a moment
$("#files-filter").addEventListener("input", (ev) => {
  current?.keepSearch(ev.target.value); // (at once: the window may be closed before it's looked for)
  if (current) current.spot = null; // (what's found is shown from its top)
  clearTimeout(searching);
  searching = setTimeout(() => current?.search(), current.pause());
});
modalEl.querySelector('[aria-label="Select"]').addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-select]");
  if (btn) current.all(btn.dataset.select === "all");
});
modalEl.querySelector('[aria-label="View"]').addEventListener("click", (ev) => {
  const n = Number(ev.target.closest("[data-cols]")?.dataset.cols);
  const next = n ? "grid" : ev.target.closest("[data-view]")?.dataset.view; // so many per row: the grid
  if (next === "grid" && !n && current.view === "grid") {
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
  if (n && n !== current.cols) current.columns(n);
  if (next && next !== current.view) current.as(next);
  showView();
});
for (const el of orderEls) {
  el.addEventListener("click", (ev) => {
    const key = ev.target.closest("[data-sort]")?.dataset.sort;
    if (key) current.sort(key);
  });
}
// The way there, tapped: the folder on it ("…", those in its menu)
$("#files-path").addEventListener("click", (ev) => {
  const to = ev.target.closest("[data-to]")?.dataset.to;
  if (to != null) current.follow(to);
});
// Backspace or Alt+↑: the folder above (from the trash: back to the download folder's); from the
// page too, where the focus went once what had it was drawn anew
document.addEventListener("keydown", (ev) => {
  if (!current || ev.defaultPrevented || (ev.target !== document.body && !modalEl.contains(ev.target))) return;
  if (ev.ctrlKey || ev.metaKey || ev.target.matches("input[type=search], input[type=text]")) return;
  if (!(ev.key === "Backspace" || (ev.altKey && ev.key === "ArrowUp"))) return;
  if (current.up()) ev.preventDefault();
});
// Back: from each step taken in the window, then it closes
onBack(modalEl, {
  steps: () => trail.length,
  back: () => trail.pop().back(),
  asks: () => current?.dirty ?? false,
});
// Leaving dl-ui with changes not saved (reloaded, its tab closed, or back a third time with no tap since
// the first: back.js), the browser asks first
addEventListener("beforeunload", (ev) => { if (current?.dirty) ev.preventDefault(); });
modalEl.addEventListener("hidden.bs.modal", () => {
  closeViewer(); // (signed out, say)
  clips.stop();
  clearTimeout(searching);
  current?.leave();
  current = null;
  trail = [];
  tiles.say("");
  modalEl.classList.remove("listing");
});
