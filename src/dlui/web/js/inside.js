// A job's archive that isn't downloaded, opened from its file picker (jobfiles.js) as a folder: what's in
// it, as its list says (fetched from its site the first time, and kept: GET .../inside), as the download
// folder shows a downloaded one's, its folders opened, searched; a file tapped, its window (about.js):
// what its list says of it, and where it is in the archive. Nothing in it is chosen, nor played: none of
// it is here. The title's first, and ".." at its top: the job's files again, as they were left.

import { openAbout } from "./about.js";
import {
  baseName, hollow, join, modalEl, nameQuery, parentOf, PLAYS, put, show, stepBack, stepIn, tiles, UNFOUND,
} from "./files.js";
import { FolderFiles, numberOf } from "./folderfiles.js";
import { $, api, esc, toast } from "./util.js";

const BACK = "\n"; // (where its title's first and its top's ".." go: no folder's name in it)

/** An archive of a job's files that isn't downloaded (``it``: it, or one of its volumes), from where they
 * are now (``picker``), as the server listed its top first (``answer``): a step from them. */
export function openInside(picker, it, answer) {
  picker.was = { query: $("#files-filter").value, spot: tiles.spot(it.idx) };
  stepIn({ kind: picker.kind, key: picker.key(picker.at), depth: picker.depth(picker.at), back: () => show(picker) });
  const inside = new Inside(picker, it, answer);
  inside.was = { query: "" }; // (what's searched for there is another's)
  show(inside);
}

class Inside extends FolderFiles {
  going = null; // the folder being fetched, while navigating

  constructor(picker, it, answer) {
    super();
    delete this.dirty; // (the field all windows have would hide this one's: its picker's)
    this.picker = picker;
    this.jobId = picker.jobId;
    this.idx = it.idx;
    this.name = answer.archive.name;
    this.here = "";
    this.first = answer; // (its top, as listed already)
  }

  get job() { return this.picker.job; }

  // What its picker has chosen and not saved: closing asks about that first
  get dirty() { return this.picker.dirty; }

  set dirty(dirty) { this.picker.dirty = dirty; }

  get saving() { return this.picker.saving; }

  save() { return this.picker.save(); }

  get kind() { return "inside"; }

  get prefs() { return "dlui.inside"; }

  /** Shown as a list or a grid, with as many columns, as the job's files it was opened from. */
  get viewPrefs() { return this.picker.viewPrefs; }

  get orders() { return ["name", "size", "date"]; }

  get firstOrder() { return "name"; }

  get at() { return this.going ?? this.here; }

  get last() { return `${this.kind}\n${this.jobId}\n${this.name}\n${this.at}`; } // (each archive's own)

  begin() {
    super.begin();
    modalEl.classList.add("in-archive"); // (no boxes)
  }

  leave() {
    super.leave();
    modalEl.classList.remove("in-archive");
  }

  /** Its top as the server listed it already; another folder, as it's listed now. */
  start() {
    const { first } = this;
    this.first = null;
    if (first) this.taken(first, {});
    else this.list();
  }

  poll() {} // (its list is as it was)

  keepSearch() {} // (what's searched for in an archive isn't kept)

  /** A folder of it (the one shown, again, by default), or what's found in it and below. */
  async list(to = this.at, { top = false } = {}) {
    if (!this.shown) return;
    const ask = ++this.asks;
    const query = nameQuery();
    if (to !== this.here) this.going = to;
    let answer;
    try {
      const search = query ? `&search=${encodeURIComponent(query)}` : "";
      answer = await api(`/jobs/${this.jobId}/items/${this.idx}/inside?path=${encodeURIComponent(to)}${search}`);
    } catch (e) {
      if (!this.shown || ask !== this.asks) return;
      this.going = this.spot = null;
      if (e.status === 404 && to) return this.list(parentOf(to), { top });
      toast(e);
      return;
    }
    if (!this.shown || ask !== this.asks || query !== nameQuery()) return;
    this.taken(answer, { top });
  }

  /** What the server listed: drawn. */
  taken(answer, { top = false }) {
    this.going = null;
    const moved = answer.path !== this.here;
    this.here = answer.path;
    this.lacks(answer.archive);
    stepBack(this.kind, this.here);
    if (moved || !this.got) this.heading();
    const query = nameQuery();
    this.take(answer.entries.map((e) => {
      const where = e.path || "";
      const rel = join(join(this.here, where), e.name);
      return { ...e, idx: numberOf(`inside\n${this.jobId}\n${this.name}\n${rel}`), rel, key: rel, where, date: e.modified };
    }), { moved, top, part: Boolean(query) });
  }

  /** What of it isn't listed: a volume missing, some of its files, more than so many. */
  lacks({ missing, cut, more } = {}) {
    const said = [missing && `${missing} is missing`, cut && "Only some of the files are listed",
      more && `Only the first ${more.toLocaleString()} files are listed`].filter(Boolean).join(" · ");
    $("#files-cut").classList.toggle("d-none", !said);
    put("#files-cut", said && `<i class="bi bi-exclamation-triangle" aria-hidden="true"></i> ${esc(said)}`);
  }

  moveTo(to) { return this.list(to); }

  search() { this.list(this.at, { top: true }); }

  pause() { return 300; }

  // --- the way to the folder shown: its job's files, the archive, its folders ----------------------

  get top() { return this.job?.title || this.picker.top; }

  get whole() { return 1; } // (the archive's name)

  root() {
    const title = esc(this.top);
    return `<button type="button" class="host" data-to="${BACK}" title="${title}">${title}</button>`;
  }

  heading() {
    if (!this.shown) return;
    super.heading();
    put("#files-via", this.picker.via());
  }

  names() { return [this.name, ...(this.here ? this.here.split("/") : [])]; }

  link(i) { return `data-to="${esc(this.names().slice(1, i + 1).join("/"))}"`; }

  /** ".." at its top: back to its job's files, where it is among them. */
  above() {
    if (this.here) return { to: parentOf(this.here), title: baseName(parentOf(this.here)) || this.name };
    return { to: BACK, title: baseName(this.picker.here) || this.picker.top };
  }

  follow(to) { this.go(to); }

  go(to, idx) {
    if (to === BACK) this.back();
    else super.go(to, idx);
  }

  up() {
    this.go(this.at ? parentOf(this.at) : BACK);
    return true;
  }

  /** Its job's files again, as they were left. */
  back() {
    stepBack(this.picker.kind, this.picker.key(this.picker.at));
    show(this.picker);
  }

  pathOf(folder) { return folder.rel; }

  // --- drawn ---------------------------------------------------------------------------------

  found() { return this.items; }

  none() {
    if (nameQuery()) return UNFOUND;
    return hollow("bi-file-earmark-zip", this.here ? "This folder is empty" : "This archive is empty");
  }

  summarize() {}

  marks() { return { keys: PLAYS }; }

  picture() { return null; }

  where(it) { return nameQuery() && it.where; }

  /** Where a file is: the archive, and its folders in it. */
  folderOf(it) { return [this.name, ...join(this.here, it.where || "").split("/").filter(Boolean)].join(" / "); }

  // Nothing in it is chosen, played or deleted: a file tapped, its window

  choosing() { return false; }

  choosable() { return false; }

  flips() { return false; }

  pressable() { return false; }

  deleting() { return null; }

  canNow() { return false; }

  aboutOf() { return null; }

  streamOf() { return null; }

  why() { return null; }

  play(it) {
    const shown = tiles.placed().map((idx) => this.entry(idx)).filter((f) => f && !f.folder && !f.up);
    openAbout(this, shown.map((f) => f.idx), Math.max(0, shown.findIndex((f) => f.idx === it.idx)));
  }
}
