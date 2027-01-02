// A job's files, in the file window (files.js), to choose which to download: Save. Files already
// downloaded, the one a running job is on (with a ring of how far it is), and those the site no longer has
// can't be changed; each kind can be hidden (the eyes: downloaded, deleted, unavailable, chosen, not
// chosen, with no picture, with no clips); a running job can get a file next (⚡, where the ring would be).
// The title's first copies the job's link. A file tapped opens in the unified viewer (viewer.js); an archive as a
// folder, the download folder's if it's downloaded, else as its list says (inside.js: fetched first, its icon
// turning as it comes), or, if it can't be, it flashes red, and its window says why; a file is chosen,
// or not, by its box, its long press (on a touch screen), Ctrl/⌘+click or Space, and Shift+click chooses those
// from the last one chosen. Files deleted since they were downloaded (by anything: the server sees them go)
// are marked so, and can be chosen again; closed with changes not saved, it asks first. A finished job's new choice downloads at once. A single file's (curl's, once saved) has nothing
// to choose, order, filter or look for again: those are off. Its downloaded files can go to the trash (🗑 on
// each, Delete, or the viewer's 🗑), and the one it's on (Delete, or the viewer's 🗑: no longer chosen), and
// Undo puts one back; one in the trash, chosen again, is put back as it's saved (not downloaded again).
//
// A tool that names its files by their paths from the folder they all share (MEGA's folders, a host's, a
// manga's chapters) has them shown a folder at a time, as the download folder is: each folder with its
// files' count and size, and a box that chooses them all, as its long press does (but not yt-dlp's, whose
// titles may have a "/": its tool says, ``folders``).

import { ask, choose } from "./ask.js";
import { openArchive } from "./downloads.js";
import { openInside } from "./inside.js";
import { openOptions } from "./jobsheet.js";
import {
  address, baseName, current, entryAt, EXTRA, Files, hollow, join, list, modal, modalEl, nameQuery, noPreview, OPENS, openWindow, parentOf, PLAYS,
  plural, put, tiles, UNFOUND,
} from "./files.js";
import { endedWell, leftOut, on, profile, proxyBadge, siteBadge, state, toolButton, UNTITLED } from "./state.js";
import { $, api, bytes, copyText, esc, failures, storage, toast, trashed } from "./util.js";

const FINISHED = new Set(["completed", "failed", "cancelled"]);
const RELOAD = 4000; // ms: the files fetched again at most so often as the job finds sizes, say
// Whether downloaded files, deleted ones (including in the trash), those the site no longer has,
// chosen and unchosen ones, and those with no picture or no clips are shown: for every job's files.
const eyes = {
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
const hiding = () => Object.values(eyes).includes(false);
const isDeleted = (it) => !it.done && Boolean(it.deleted || it.trashed);
/** Whether a file has no picture yet: none, or one not fetched yet (it has once it loads here). */
const noThumb = (it) => !it.pictured;
// A listing's limits, as its note says where they stopped it (an open directory's)
const CUT = { files: "files", folders: "folders", depth: "folders deep" };
// A file's (or folder's) buttons: 🗑, to the trash; ⚡, downloaded now (or, being downloaded, how far it is).
// A tile's: 🗑 at its top right, ⚡ at its picture's bottom right. A row's: at its right, side by side, 🗑 the
// last (a tap off the name, on the nearer: ⚡, not 🗑).
const NOW = '<button type="button" class="btn btn-sm now" data-now title="Download now" aria-label="Download now"><i class="bi bi-lightning-charge-fill"></i></button>';
const NOW_CHOSEN = NOW.replaceAll("Download now", "Download the chosen files now"); // (a folder's)
const RESTORE = '<button type="button" class="btn btn-sm now restore" data-now title="Restore from trash" aria-label="Restore from trash"><i class="bi bi-arrow-counterclockwise"></i></button>';
const BIN = '<button type="button" class="btn btn-sm now bin" data-bin title="Move to the trash" aria-label="Move to the trash"><i class="bi bi-trash3"></i></button>';
const ROUND = 2 * Math.PI * 8; // the ring's length (its radius: 8 of 20)
const SPIN = "spinner-border"; // an archive's icon, as its list is fetched
const FLASH = 600; // ms an archive that can't be opened is red, before its window opens
/** How much of the ring is left out: none of it, of a file downloaded. */
const gap = (p) => (ROUND * (1 - p)).toFixed(2);
const percent = (p) => (p == null ? "Downloading" : `${Math.floor(100 * p)}%`);

/** Whether a job's files can be downloaded now: a running one's (next, then the others), a paused
 * one's (those alone, it paused again after them), one's waiting for those (or resumed as it
 * waited for them: those first, then the others), and a completed one's not chosen till now, or one's
 * whose run went through all of its files but some failed (it runs again for them, as a running one). */
const nowable = (j) => Boolean(j) && (j.status === "running" || j.status === "paused" || endedWell(j)
  || (j.status === "queued" && (j.stats?.grab?.length > 0 || j.stats?.first?.length > 0)));

/** "4.2 GB" ("4.2 GB+" while some sizes aren't known). */
const sizeOf = (files) => {
  const size = files.reduce((sum, it) => sum + (it.size || 0), 0);
  return size ? `${bytes(size)}${files.some((it) => it.size == null) ? "+" : ""}` : "";
};

class JobFiles extends Files {
  here = ""; // the folder shown ("": the top), as its files' names have it
  // Files found while it's open come at the end: they're drawn as listed meanwhile (and after, until an
  // order is chosen), so that nothing drawn moves as they come.
  asListed = false;
  saving = false;
  asking = false; // whether to close, its changes not saved
  binning = new Set(); // keys of the one being downloaded just trashed, till the job says it isn't
  numbers = new Map(); // its folders', once for all
  fetched = 0; // when its files were last asked for
  later = null; // (again, once RELOAD has passed)
  opening = null; // {idx, asking}: the archive whose list is being fetched, tapped last
  cant = new Map(); // idx -> why an archive can't be opened, as the server said

  constructor(jobId) {
    super();
    this.jobId = jobId;
    const tool = state.tools.find((t) => t.id === this.job.tool);
    this.one = Boolean(tool?.one_file);
    this.byFolders = Boolean(tool?.folders);
  }

  get job() { return state.jobs.get(this.jobId); }

  get kind() { return "job"; }

  get prefs() { return "dlui.files"; }

  get orders() { return ["listed", "name", "size", "date", "duration", "matches"]; }

  get firstOrder() { return "listed"; }

  get whose() { return this.jobId; }

  get at() { return this.here; }

  begin() {
    super.begin();
    showEyes();
    const { listing } = this.job;
    this.more(listing);
    // As tall as it gets while its files are being listed (and until it's closed): nothing moves as they
    // come.
    modalEl.classList.toggle("listing", listing?.state !== "ready");
  }

  /** Its files listed if they aren't yet: the job carries on meanwhile, and a finished one stays finished
   * until files it lacks are chosen. */
  async start() {
    let { listing } = this.job;
    try { // listed (or its sizes found) first; not again for one that couldn't be (Refresh files: in its card's options)
      if (listing?.state !== "error" && (listing?.state !== "ready" || !listing.looked_up)) {
        ({ listing } = await api(`/jobs/${this.jobId}/list`, { method: "POST" }));
      }
    } catch (e) {
      toast(e);
    }
    this.load(listing, true);
  }

  leave() { clearTimeout(this.later); }

  again() { this.load(); }

  /** The files again, soon: at most every RELOAD ms. */
  reload() {
    clearTimeout(this.later);
    const wait = this.fetched + RELOAD - performance.now();
    if (wait <= 0) return this.load();
    this.later = setTimeout(() => this.load(), wait);
  }

  /** The job's files, drawn; ``check``: first, those downloaded that were deleted since aren't. */
  async load(listing = this.job?.listing, check = false) {
    if (!this.shown) return;
    const finding = listing?.state === "listing" && listing.found > 0; // shown as they're found
    if (listing?.state === "listing") modalEl.classList.add("listing");
    if (listing?.state !== "ready" && !finding) {
      this.items = [];
      this.more(listing);
      tiles.say(`<div class="p-3 small ${listing?.state === "error" ? "text-danger-emphasis" : "text-body-secondary"}">${
        listing?.state === "error" ? esc(listing.error)
        : listing ? `<span class="spinner-border spinner-border-sm"></span> ${listing.in_line ? "In line to list files…" : "Listing files…"}`
        : "This job's files cannot be listed."}</div>`);
      this.filter();
      this.summarize();
      return;
    }
    const ask = ++this.asks;
    clearTimeout(this.later);
    this.fetched = performance.now();
    let fresh;
    try {
      fresh = await api(`/jobs/${this.jobId}/items${check ? "?check=true" : ""}`);
    } catch (e) {
      toast(e);
      return;
    }
    if (!this.shown || ask !== this.asks) return; // something else is shown by now, or it was asked again
    // A new listing starts from its choice (a finished job's from what it has, and those that failed,
    // to try again: choosing more re-opens it). Files found meanwhile, or new ones of a job listed
    // again, come at its end, as the job has them if all those here are chosen (else not, as the job
    // takes them once the choice is saved); the rest keep what's chosen here.
    const { items, chosen } = this;
    const finished = FINISHED.has(this.job?.status);
    const choice = (it) => it.done || (it.selected && (!finished || it.failed) && !it.gone);
    const more = items.length && items.every((it, i) => fresh[i]?.key === it.key);
    const listed = fresh.length !== items.length;
    const added = fresh.slice(items.length);
    if (listed && more) {
      const all = items.every((it) => it.gone || chosen.has(it.idx));
      for (const it of added.filter(choice)) if (all || it.done) chosen.add(it.idx);
    } else if (listed) {
      this.chosen = new Set(fresh.filter(choice).map((it) => it.idx));
    }
    const before = new Map(items.map((it) => [it.idx, it]));
    for (const it of fresh) {
      const was = before.get(it.idx);
      if (!was) continue;
      if ((it.trashed && !was.trashed) || (it.deleted && !was.deleted)) this.chosen.delete(it.idx); // (gone meanwhile)
      else if (it.done && !was.done) this.chosen.add(it.idx); // (downloaded, or put back, meanwhile)
    }
    this.items = fresh;
    this.asListed ||= finding;
    this.more(listing);
    if (!listed) return this.update(); // sizes found, files downloaded: in place, keeping what is chosen
    // Those found meanwhile in the folder shown: drawn at its end; in another (a new one, say), anew
    if (!more || this.drawn !== "listed" || nameQuery() || added.some((it) => this.folderOf(it) !== this.here)) return this.render();
    tiles.append(added);
    this.update();
  }

  /** Under the files, while more are being found: how many there are so far. */
  more(listing) {
    const finding = listing?.state === "listing" && listing.found > 0;
    $("#files-more").classList.toggle("d-none", !finding);
    if (finding) $("#files-more-count").textContent = listing.found.toLocaleString();
  }

  /** The job changed: its files once listed, sizes as they are found, and while it runs, the files it has
   * downloaded and the one it is on. */
  changed(job, prev) {
    this.heading(); // e.g. titled by its listing
    const [now, before] = [job.stats || {}, prev?.stats || {}];
    if (JSON.stringify(job.listing) !== JSON.stringify(prev?.listing)) {
      // (sizes found, files downloaded: soon; at once as a run ends, or starts)
      if (job.listing?.state === prev?.listing?.state && job.status === prev?.status) this.reload();
      else this.load();
    } else if (job.status !== prev?.status || JSON.stringify(now.downloading) !== JSON.stringify(before.downloading)) this.update();
    else if (now.file_bytes !== before.file_bytes || now.file_size !== before.file_size) this.turn();
  }

  search() { this.render(true); }

  pause() { return this.items.length > 5000 ? 150 : 0; }

  // --- its files, in folders ----------------------------------------------------------------

  file(idx) { return this.items[idx]; }

  folderOf(it) { return this.byFolders ? parentOf(it.name) : ""; }

  baseOf(it) { return this.byFolders ? baseName(it.name) : it.name; }

  /** Whether a folder (a file's) is the one shown or in it, all the way down. */
  under(folder) { return !this.here || folder === this.here || folder.startsWith(`${this.here}/`); }

  /** A folder's files, all the way down. */
  filesIn(folder) { return this.items.filter((f) => f.name.startsWith(`${folder.path}/`)); }

  found() {
    const query = nameQuery();
    return this.items.filter(query ? (it) => this.under(this.folderOf(it)) && this.baseOf(it).toLowerCase().includes(query)
      : (it) => this.folderOf(it) === this.here);
  }

  /** And its folders, made of its files' names: those in the folder shown, or, searching, every folder
   * under it whose name has the text. Each with its files (all the way down): how many, how big, the
   * newest one's date, the first one listed, how many are shown (by the eyes), and how many of those that
   * can be chosen are. */
  gather() {
    const found = super.gather();
    if (this.one) return found;
    const { here } = this;
    const query = nameQuery();
    for (const it of this.items) {
      const folder = this.folderOf(it);
      if (!folder || folder === here || !this.under(folder)) continue;
      const below = (here ? folder.slice(here.length + 1) : folder).split("/");
      const paths = !query ? [join(here, below[0])]
        : below.map((_, i) => join(here, below.slice(0, i + 1).join("/"))).filter((path) => baseName(path).toLowerCase().includes(query));
      const now = this.busy(it), picked = this.chosen.has(it.idx) || now;
      const [, hidden] = this.hides(it);
      const open = !(it.done || now || it.gone) && !hidden;
      for (const path of paths) {
        const idx = this.numbers.get(path) ?? this.numbers.set(path, EXTRA + 1 + this.numbers.size).get(path);
        let f = found.get(idx);
        if (!f) {
          const where = parentOf(path);
          found.set(idx, f = {
            idx, folder: true, path, name: baseName(path), first: it.idx,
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

  pathOf(folder) { return folder.path; }

  moveTo(path) {
    this.here = path;
    this.heading();
    this.render(true);
    this.spot = null; // (none of what was there is, else)
  }

  wanted() { return this.asListed ? this.firstOrder : super.wanted(); }

  sort(key) {
    this.asListed = false;
    super.sort(key);
  }

  /** Until all are found (asListed). */
  fixed() { return this.one || this.job?.listing?.state === "listing"; }

  /** Sizes, on their way. */
  coming(key) {
    const { looking_up, state: listing } = this.job?.listing ?? {};
    return key === "size" && Boolean(looking_up || listing === "listing");
  }

  // --- drawn ------------------------------------------------------------------------------------

  update(only) {
    if (!this.shown) return;
    for (const it of this.items) {
      if (!this.busy(it)) this.binning.delete(it.key);
      if (it.done || this.underWay(it)) this.chosen.add(it.idx);
      else if (it.gone) this.chosen.delete(it.idx);
    }
    this.extra = this.gather(); // (each folder's counts, as its files are now)
    super.update(only);
  }

  /** Its folders (and ".."), counted again as their files are shown or hidden now (by the eyes, or as
   * pictures come), and those whose boxes or buttons changed drawn anew; then each shown or hidden, as the
   * eyes leave them. */
  refolder(only) {
    this.extra = this.gather();
    tiles.redraw([...this.extra.keys()]);
    this.filter(only && [...only, ...this.extra.keys()]);
  }

  settle(only) {
    if (!this.shown) return;
    this.summarize();
    if (nameQuery() && this.extra.size) this.refolder(only); // (a search's folders, which they may be in)
    else this.filter(only);
  }

  /** By an eye, or by that or for having no picture yet; a folder is while all of its files are. */
  hides(it) {
    if (this.one || it.up) return [false, false];
    if (it.folder) return [!it.shown, !it.shown];
    const other = (it.done && !eyes.done) || (isDeleted(it) && !eyes.deleted) || (it.gone && !eyes.gone)
      || !eyes[this.chosen.has(it.idx) ? "selected" : "unselected"] || (noPreview(it) && !eyes.nopreview);
    return [other, other || (noThumb(it) && !eyes.nothumb)];
  }

  /** The files of the folder shown, all the way down: the button that opens the eyes counts them. */
  below() { return this.here ? this.items.filter((it) => it.name.startsWith(`${this.here}/`)) : this.items; }

  filter(only) {
    if (!this.shown) return;
    super.filter(only);
    const below = this.below();
    const visible = below.reduce((n, it) => n + !this.hides(it)[1], 0); // (drawn or still to be)
    // "All 120 files", or "25 of 120 shown" (and its eye shut) while a kind of file is hidden
    const btn = $("#files-shown");
    const all = below.length.toLocaleString();
    btn.firstElementChild.className = `bi bi-eye${hiding() ? "-slash" : ""}`;
    btn.lastElementChild.textContent = !below.length ? "All files"
      : hiding() || visible < below.length ? `${visible.toLocaleString()} of ${all} shown`
      : below.length === 1 ? "1 file" : `All ${all} files`;
  }

  nothing(empty) {
    if (!empty || !this.items.length) return "";
    if (nameQuery()) return UNFOUND;
    // (how many, the eyes' button says: "0 of 15 shown")
    return hollow("bi-eye-slash", "No files to show", hiding() && this.below().length
      ? '<button type="button" class="btn btn-link btn-sm" data-show-all>Show all</button>' : "");
  }

  get top() { return this.job?.title || UNTITLED; }

  get whole() { return 0; }

  root() {
    const title = esc(this.top);
    return this.here ? `<button type="button" class="host" data-to="" title="${title}">${title}</button>`
      : `<span class="here${this.job?.title ? "" : " untitled"}">${title}</span>`;
  }

  /** And its tag line (``via``); and what its listing lacks: where its limits stopped it ("Listed up to its limit:
   * 100,000 files"), and what it couldn't get at ("1 folder: access denied"). */
  heading() {
    const { job } = this;
    if (!this.shown || !job) return;
    super.heading();
    put("#files-via", this.via());
    const cut = Object.entries(job.listing?.cut || {}).map(([limit, n]) => `${n.toLocaleString()} ${CUT[limit] || limit}`);
    const limits = cut.length && `Listing stopped at the limit${cut.length > 1 ? "s" : ""}: ${cut.join(", ")}`;
    const lacks = [limits, leftOut(job.listing?.left_out)].filter(Boolean).join(" · ");
    $("#files-cut").classList.toggle("d-none", !lacks);
    put("#files-cut", lacks && `<i class="bi bi-exclamation-triangle" aria-hidden="true"></i> ${esc(lacks)}`);
  }

  /** Its tag line: with which tool (its chip opens the job's options and log, as its card's does), from which
   * site, on which profile. */
  via() {
    const { job } = this;
    const site = job.site ? ` from ${siteBadge(job.site)}` : "";
    return `with ${toolButton(job)}${site} on ${proxyBadge(profile(job.proxy))}`;
  }

  marks(it) {
    const now = this.underWay(it);
    return {
      cls: it.done ? " done" : now ? " busy" : it.gone ? " gone" : it.trashed ? " trashed" : it.deleted ? " deleted" : "",
      on: this.chosen.has(it.idx) || now,
      off: it.done || now || it.gone || this.one,
      top: it.done ? BIN : "",
      bottom: now ? this.ring(it) : this.canRestore(it) ? RESTORE : this.canNow(it) ? NOW : "",
      ...(it.archive ? { ...OPENS, icon: this.iconOf(it, OPENS.icon) } : { keys: PLAYS }), // (tapped: it opens; the viewer; its window)
      boxed: ' tabindex="-1"', // (a key for it alone: Space on it chooses it, Enter opens it)
      name: this.baseOf(it),
    };
  }

  /** Its box chooses all of its files that can be (ticked while they are, neither while some are); ⚡,
   * those of it chosen and left to download, now; 🗑, it to the trash, where any of it is downloaded. */
  folderMarks(it) {
    return {
      on: it.open ? it.on === it.open : it.picked === it.files,
      partly: it.on > 0 && it.on < it.open,
      off: !it.open,
      top: it.done ? BIN : "",
      bottom: nowable(this.job) && it.on ? NOW_CHOSEN : "",
      label: `Choose all in ${it.name}`,
    };
  }

  picture(it) { return it.thumb && `api/jobs/${this.jobId}/items/${it.idx}/thumb?v=${it.thumb}`; }

  /** A picture fetched: its file has one now (and shows, if it was hidden for having none). */
  came(it) {
    if (it.pictured) return;
    it.pictured = true;
    this.recount(it.idx);
  }

  clip(it, n) { return `api/jobs/${this.jobId}/items/${it.idx}/preview/${n}?v=${it.preview}`; }

  src(it) { return `/jobs/${this.jobId}/items/${it.idx}/file`; }

  /** A file as its copies are asked for (dupes.js): its job's, by its number. */
  copyOf(it) { return { job: this.jobId, idx: it.idx }; }

  icon(it) { return this.iconOf(it, it.duration || it.preview ? "bi-film" : it.archive ? "bi-file-earmark-zip" : "bi-file-earmark"); }

  /** An archive's own icon, but while its list is being fetched. */
  iconOf(it, icon) { return this.opening?.idx === it.idx ? SPIN : icon; }

  where(it) {
    if (!nameQuery()) return "";
    return it.folder ? it.where : this.here ? this.folderOf(it).slice(this.here.length + 1) : this.folderOf(it);
  }

  /** "12 files", "96 MB"; partly chosen, "2 / 12 files", "18 MB / 96 MB". */
  counted(it) {
    const partly = it.picked > 0 && it.picked < it.files;
    const of = (part, all) => (partly ? `${part} / ${all}` : all);
    return [`${of(it.picked.toLocaleString(), it.files.toLocaleString())} file${it.files === 1 ? "" : "s"}`,
      it.size ? of(bytes(it.pickedSize), `${bytes(it.size)}${it.sized ? "" : "+"}`) : ""];
  }

  /** A file that failed, or is unavailable, says so alone: why is its job's log's. A downloaded one's ✓
   * needs no word. */
  mark(it) {
    return it.done ? ["bi-check-circle-fill text-success", "downloaded", "text-success", true]
      : it.gone ? ["bi-slash-circle", "unavailable", ""]
      : it.trashed ? ["bi-trash3", "in the trash", ""]
      : it.deleted ? ["bi-file-earmark-x", "deleted", ""]
      : it.failed ? ["bi-exclamation-triangle-fill", "failed", "text-danger-emphasis"]
      : it.new ? ["bi-stars text-info", "new", "text-info-emphasis"] : [];
  }

  /** "Save 37 files · 4.2 GB": how many are chosen and how big they are, downloaded ones included;
   * a finished job's new choice, "Download 3 more · 1.2 GB". And how many files are downloaded,
   * unavailable, chosen and not, and have no picture or no clips, on the eyes that show them. */
  summarize() {
    if (!this.shown) return;
    const { items } = this;
    const count = (test) => items.filter(test).length;
    const picked = items.filter((it) => this.chosen.has(it.idx));
    const finished = FINISHED.has(this.job?.status);
    const adding = finished ? picked.filter((it) => !it.done && !it.trashed && !it.failed) : [];
    const again = finished ? picked.filter((it) => !it.done && it.failed) : []; // (those that failed)
    const back = finished ? picked.filter((it) => it.trashed) : []; // put back as it's saved, not downloaded
    const more = [adding.length && `Download ${adding.length.toLocaleString()} more`, again.length && `retry ${again.length.toLocaleString()}`,
      back.length && `put back ${back.length.toLocaleString()}`].filter(Boolean).join(", ");
    const [label, files] = more ? [more.charAt(0).toUpperCase() + more.slice(1), [...adding, ...again, ...back]]
      : [picked.length ? `Save ${plural(picked.length, "file")}` : "Save", picked];
    $("#files-save").textContent = [label, sizeOf(files)].filter(Boolean).join(" · ");
    $("#files-save").disabled = this.one || !items.length;
    const counts = {
      done: count((it) => it.done), deleted: count(isDeleted), gone: count((it) => it.gone),
      selected: picked.length, unselected: items.length - picked.length,
      nothumb: count(noThumb), nopreview: count(noPreview),
    };
    for (const [kind, n] of Object.entries(counts)) $(`#files-${kind}-count`).textContent = items.length ? n.toLocaleString() : "";
  }

  // --- the one being downloaded -------------------------------------------------------------------

  /** Whether the running job is on this file now. */
  busy(it) {
    return !it.folder && this.job?.status === "running" && (this.job.stats?.downloading || []).includes(it.key);
  }

  /** And it's to have it (not just sent to the trash). */
  underWay(it) { return this.busy(it) && !this.binning.has(it.key); }

  /** How far the running job is with a file: 0 to 1, or null if that isn't known. */
  progress(it) {
    const { file_size, file_bytes } = this.job?.stats || {};
    const size = file_size || it.size;
    return size && file_bytes != null ? Math.min(file_bytes / size, 1) : null;
  }

  /** That, as a ring where its ⚡ would be; Bootstrap's spinner while it isn't known. */
  ring(it) {
    const p = this.progress(it);
    const drawn = p == null ? '<span class="spinner-border text-primary"></span>'
      : `<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8"/><circle cx="10" cy="10" r="8" style="stroke-dashoffset: ${gap(p)}"/></svg>`;
    return `<span class="now ring${p == null ? " spinning" : ""}" role="img" title="${percent(p)}" aria-label="${percent(p)}">${drawn}</span>`;
  }

  /** Move the rings of the files being downloaded along, in place (sliding, as a bar would). */
  turn() {
    for (const it of this.items.filter((f) => this.busy(f))) {
      const el = tiles.tile(it.idx)?.querySelector(".ring");
      if (!el) continue;
      const p = this.progress(it);
      if ((p == null) !== el.classList.contains("spinning")) {
        el.outerHTML = this.ring(it); // known now, or no longer
      } else if (p != null) {
        el.querySelector("circle:last-child").style.strokeDashoffset = gap(p);
        el.title = percent(p);
        el.setAttribute("aria-label", percent(p));
      }
    }
  }

  // --- chosen ---------------------------------------------------------------------------------------

  choosing(ev) { return ev.ctrlKey || ev.metaKey; } // (else a file opens, as a folder does: its box chooses it)

  choosable(it) { return !(this.one || it.up || it.folder || it.done || this.busy(it) || it.gone || this.hides(it)[1]); }

  within(it) { return it.folder ? this.filesIn(it) : [it]; }

  pick(it, on) {
    super.pick(it, on);
    this.dirty = true;
  }

  tick(it, on) {
    if (it.folder) this.chooseAll(it, on);
    else super.tick(it, on);
  }

  range(it) { return !this.one && !it.folder && super.range(it); }

  /** A folder: all of its files (all the way down) that can be chosen and are shown, chosen (``on``), or
   * none. */
  chooseAll(folder, on) {
    for (const f of this.filesIn(folder)) if (this.choosable(f)) this.pick(f, on);
    this.update(); // (its box, and those of the files of it shown: a search's)
  }

  flips(it) { return this.choosable(it); } // (Space; Enter opens it)

  pressable(it) { return it.folder || this.choosable(it); }

  /** A file chosen, or not, as its box would be; a folder, all of its files (as its box chooses them), or
   * none if they all are. */
  press({ idx }) {
    const it = this.entry(idx); // (as it is now: its files may have changed meanwhile)
    if (!it?.folder) {
      if (it && this.choosable(it)) this.flip(it);
    } else if (it.open) this.chooseAll(it, it.on !== it.open); // (else, as its box: nothing)
  }

  clear() { return false; }

  playable(it) { return (it.done || this.busy(it)) && !it.archive && !this.hides(it)[1]; }

  viewable(it) { return !it.folder && !it.up && !it.archive && !this.hides(it)[1]; }

  stays(it) { return !it.done && !this.underWay(it); }

  queueState(it) { return this.choosable(it) ? { on: this.chosen.has(it.idx) } : null; }

  toggleQueue(it) {
    if (!this.choosable(it)) return;
    this.pick(it, !this.chosen.has(it.idx));
    this.lastPicked = it.idx;
    this.update();
  }

  /** Where the server's asked what's known of a file, for its window. */
  aboutOf(it) { return `/jobs/${this.jobId}/items/${it.idx}/about`; }

  /** The address a video is streamed from, for its window (``stream``). */
  streamOf(it) { return `/jobs/${this.jobId}/items/${it.idx}/stream`; }

  /** Why an archive can't be opened, if the server said so. */
  why(it) { return this.cant.get(it.idx) ?? null; }

  /** Whether a trashed file can be restored directly from the trash (↺). */
  canRestore(it) { return !it.folder && !it.done && !it.gone && Boolean(it.trashed) && !this.underWay(it); }

  /** Whether a file can be downloaded now (⚡): one of a job that can, not downloaded, nor in the trash,
   * nor being downloaded already, nor gone. */
  canNow(it) { return nowable(this.job) && !it.done && !it.gone && !it.trashed && !this.underWay(it); }

  /** A folder opened; an archive too, the download folder's if it's downloaded (or being), else as its list
   * says (``look``). */
  into(it) {
    if (!it.archive) super.into(it);
    else if (it.done || this.underWay(it)) openArchive(this, it);
    else this.look(it);
  }

  /** An archive not downloaded, as its list says, once that's fetched (its icon turning meanwhile; another
   * tapped since, that one alone); or, if it can't be, it flashes red, then its window says why. */
  async look(it) {
    const was = this.opening;
    was?.asking.abort(); // (its list comes all the same, for when it's tapped again)
    const opening = this.opening = { idx: it.idx, asking: new AbortController() };
    this.update(was ? [was.idx, it.idx] : [it.idx]);
    let answer = null;
    try {
      answer = await api(`/jobs/${this.jobId}/items/${it.idx}/inside`, { signal: opening.asking.signal });
    } catch (e) {
      if (e.status === 422) this.cant.set(it.idx, e.message);
      else if (this.opening === opening) toast(e);
    }
    if (this.opening !== opening) return;
    this.opening = null;
    this.update([it.idx]);
    if (!this.shown) return;
    if (answer) {
      this.cant.delete(it.idx);
      openInside(this, it, answer);
    } else if (this.cant.has(it.idx)) {
      const el = list.querySelector(`[data-idx="${it.idx}"]`);
      el?.classList.add("cant");
      setTimeout(() => {
        el?.classList.remove("cant");
        if (this.shown && !this.opening) this.play(it);
      }, FLASH);
    }
  }

  partial(it) { return !it.done; }

  async save() {
    if (this.saving) return; // (asking first, or saving)
    const finished = FINISHED.has(this.job?.status);
    const selected = [...this.chosen].filter((idx) => !this.items[idx].done);
    this.saving = true;
    try {
      if (!finished && !this.items.some((it) => this.chosen.has(it.idx)) && !await ask(
        "No files are chosen: the job will finish without downloading any. Save anyway?", { ok: "Save" })) return;
      // (those found after these: chosen if all these are, as the job takes them)
      const saved = await api(`/jobs/${this.jobId}/items`, { method: "PUT", body: { selected, seen: this.items.length } });
      this.dirty = false; // (saved, whatever comes next)
      // A finished job re-opens (paused) for the files it lacks: they're downloaded now, as the button said
      if (finished && selected.length && saved?.status === "paused") await api(`/jobs/${this.jobId}/resume`, { method: "POST" });
      if (this.shown) modal.hide();
    } catch (e) {
      toast(e);
    } finally {
      this.saving = false;
    }
  }

  /** A running job gets this file next, then carries on with the others; a paused one, this file alone
   * (with any others asked for so), then it's paused again; a completed one runs again for it; a trashed
   * one is restored from the trash immediately. */
  async now(it) {
    if (it.folder) return this.folderNow(it);
    try {
      await api(`/jobs/${this.jobId}/items/${it.idx}/now`, { method: "POST" });
      this.chosen.add(it.idx);
      if (it.trashed && this.items[it.idx]?.key === it.key) {
        this.items[it.idx] = { ...this.items[it.idx], done: true, selected: true, trashed: false };
        this.load();
      }
      this.update();
      return true;
    } catch (e) {
      toast(e);
      return false;
    }
  }

  /** Restore a trashed file from inside the unified viewer and refresh it in place as downloaded. */
  async restoreOne(it) {
    return (await this.now(it)) ? "refresh" : false;
  }

  /** A folder's chosen files left to download (as its ⚡ counts them, ``on``: chosen, and not downloaded,
   * nor the one being downloaded, nor gone, and shown), now, at once: a running job's next, a paused one's
   * alone, then it's paused again. Those not chosen stay as they are. */
  async folderNow(folder) {
    const items = this.filesIn(folder).filter((f) => this.chosen.has(f.idx) && this.choosable(f)).map((f) => f.idx);
    if (!items.length) return;
    try {
      await api(`/jobs/${this.jobId}/now`, { method: "POST", body: { items } });
    } catch (e) {
      toast(e);
    }
  }

  // --- to the trash, and back ---------------------------------------------------------------------------

  /** A file that plays, or a folder with any of it downloaded (as its 🗑). */
  deleting(it) {
    return it.done || (!it.up && !it.folder && this.underWay(it)) ? () => this.bin(it) : null;
  }

  /** A downloaded file to the trash: not downloaded, nor chosen; Undo puts it back. Or the one being
   * downloaded, as far as it is: no longer chosen (its tool runs again without it); Undo puts it back,
   * chosen again, to be downloaded next. */
  async bin(it) {
    if (it.folder) return this.binFolder(it);
    const was = it.done;
    let entry;
    try {
      entry = await api(`/jobs/${this.jobId}/items/${it.idx}/file`, { method: "DELETE" });
    } catch (e) {
      toast(e);
      return;
    }
    if (this.items[it.idx]?.key === it.key) {
      if (!was) this.binning.add(it.key);
      this.chosen.delete(it.idx);
      this.items[it.idx] = { ...this.items[it.idx], done: false, selected: false, trashed: was }; // (as the server has it now)
      this.update();
    }
    trashed(it.name, async () => {
      try {
        await api(`/trash/${entry.id}/restore`, { method: "POST" });
        if (!was) {
          this.binning.delete(it.key);
          await api(`/jobs/${this.jobId}/items/${it.idx}/now`, { method: "POST" }).catch(() => {});
        }
      } catch (e) {
        toast(e);
      }
      shownOf(this.jobId)?.load();
    });
  }

  /** A folder to the trash, all of it (its partial files too, which the download folder's Delete leaves),
   * none of its files chosen anymore; Undo puts it back, its files chosen as they were. */
  async binFolder(folder) {
    let answer;
    try {
      answer = await api(`/jobs/${this.jobId}/folders/${address(folder.path)}`, { method: "DELETE" });
    } catch (e) {
      toast(e);
      return;
    }
    failures(answer.failed.map(({ path, error }) => ({ name: baseName(path), error })));
    for (const idx of answer.unchosen) this.chosen.delete(idx);
    this.load(); // (its downloaded files in the trash, as the server has them now: not chosen either)
    const ids = answer.entries.map((entry) => entry.id);
    trashed(folder.name, async () => {
      const files = () => shownOf(this.jobId);
      try {
        const back = await api("/trash/restore", { method: "POST", body: { ids } });
        failures(back.failed.map(({ error }) => ({ name: folder.name, error })));
        if (answer.unchosen.length) {
          await api(`/jobs/${this.jobId}/items/choose`, { method: "POST", body: { items: answer.unchosen } });
          for (const idx of answer.unchosen) files()?.chosen.add(idx);
        }
      } catch (e) {
        toast(e);
      }
      files()?.load();
    });
  }
}

/** A job's files, if the window shows them: opened again since, say (as an Undo comes). */
const shownOf = (jobId) => (current instanceof JobFiles && current.jobId === jobId ? current : null);

/** Open a job's files. */
export function openFiles(jobId) {
  if (state.jobs.has(jobId)) openWindow(new JobFiles(jobId));
}

on("job", ({ job, prev }) => shownOf(job.id)?.changed(job, prev));

$("#files-save").addEventListener("click", () => current.save());
$("#files-copy").addEventListener("click", (ev) => copyText(ev.currentTarget, current.job?.url));
$("#files-via").addEventListener("click", (ev) => {
  const chip = ev.target.closest('[data-action="options"]'); // (its tool's: over the picker)
  if (chip) openOptions(chip.dataset.id);
});
list.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-bin], [data-now]");
  const it = btn && entryAt(btn);
  if (!it) return;
  ev.preventDefault(); // (it doesn't play, nor open)
  if (btn.matches("[data-bin]")) current.bin(it);
  else current.now(it);
});

/** Each eye: open while its files are shown, shut while they're hidden; the button that opens them
 * all again, greyed out while they are (or on single-file jobs). */
function showEyes() {
  for (const [kind, shown] of Object.entries(eyes)) {
    const eye = $(`#files-show-${kind}`);
    eye.setAttribute("aria-pressed", shown);
    eye.firstElementChild.className = `bi bi-eye${shown ? "" : "-slash"}`;
    eye.title = `${shown ? "Hide" : "Show"} ${SHOWN[kind]}`;
  }
  $("#files-show-all").disabled = current.one || !hiding();
}
/** Show the files of some kinds, or hide them. */
function setShown(kinds, shown) {
  for (const kind of kinds) {
    eyes[kind] = shown;
    storage.set(`dlui.files.show-${kind}`, shown);
  }
  showEyes();
  current.refolder(); // (a folder some of whose files are hidden now: its box, as those shown are)
}
for (const kind of Object.keys(eyes)) $(`#files-show-${kind}`).addEventListener("click", () => setShown([kind], !eyes[kind]));
$("#files-show-all").addEventListener("click", () => setShown(Object.keys(eyes), true));
$("#files-none").addEventListener("click", (ev) => {
  if (ev.target.closest("[data-show-all]")) setShown(Object.keys(eyes), true);
});

// Closed (✕, Esc, a tap beside it, back) with changes not saved: it asks first.
modalEl.addEventListener("hide.bs.modal", (ev) => {
  const files = current;
  if (!files?.dirty || files.saving || $("#app-view").classList.contains("d-none")) return; // (signed out: no)
  ev.preventDefault();
  if (files.asking) return;
  files.asking = true;
  choose("Save file choices before exiting?", { also: "Exit", cancel: "Keep choosing", ok: "Save", danger: true }).then(async (answer) => {
    files.asking = false;
    if (answer === "ok") await files.save(); // (not saved, it stays: it says why, or asks once more)
    else if (answer) files.dirty = false;
    if (answer && files.shown && !files.dirty) modal.hide();
  });
});
