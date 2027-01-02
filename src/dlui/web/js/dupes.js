// A file's copies, in the file window (files.js): opened by its icon (layers.js), from a job's files or
// Downloads, or from the sets of them (sets.js), in their place, and back to where it was (the way back,
// its title's first, Backspace: the same files in view, and searched for; what was chosen there, but not
// saved, is kept: closing asks first, as there). The file itself first, whatever the order; then the
// others, the surest first (or by how alike they look, or their names are; or by their length, size,
// resolution or date). On each, how alike it is to the file: overall (Exact for the same bytes; ⌛ while
// it's still being compared), and its picture's (a video's, its clips') and its name's, as rings, amber
// over their thresholds; and with which tool it's downloaded. Under its name, its properties, those
// better than the file's in bold. Those chosen can be ignored (they aren't copies of it), or go: those
// downloaded to the trash, the others no longer chosen; Undo puts them back. Asked for again every
// second while it's still being compared (or something's just been done with them), else now and then.
//
// From the server: GET /dupes?job=&idx= (a job's file) or ?path= (Downloads'), its
// ``file`` and its ``copies``, each as its own window lists it (where it is: ``job`` and ``idx``, or
// ``path``) with the ``tool`` of the download that has it (null: none has) and how alike it is
// (``exact``; ``visual``, ``named`` and ``overall``, 0 to 1, or null while still to come), whether it's
// still ``comparing``, and the ``thresholds`` over which they're alike; POST /dupes/trash and
// /dupes/ignore (and /dupes/unignore), {file, copies}, as a file is asked for. Copies are found by what's
// there already; asked for while they're still being compared, the server fetches what's missing to
// compare them (their pictures, videos' clips) before any other picture or clip, as long as this window
// keeps asking.

import { address, baseName, current, entryAt, hollow, list, nameQuery, parentOf, plural, put, show, stepBack, stepIn, stepUp, tiles, UNFOUND } from "./files.js";
import { FolderFiles, POLL, numberOf } from "./folderfiles.js";
import { layers } from "./layers.js";
import { toolBadge } from "./state.js";
import { $, api, bytes, day, duration, esc, failures, inParts, storage, toast, trashed, undoable } from "./util.js";

const COMPARING = POLL; // ms between askings while it's still being compared (as a folder's)
const COMPARED = 15000; // and after
const SETTLING = 10000; // but once something's done with them, every second for so long: it shows soon after
const THRESHOLDS = { overall: 0.7, visual: 0.9, named: 0.85 }; // (the server's, once it says)
const RING = 2 * Math.PI * 10; // a ring's length (its radius: 10 of 24)
const BACK_AT_ONCE = 500; // files put back in one request
const TICK = '<i class="bi bi-check-circle-fill text-success" role="img" title="downloaded" aria-label="downloaded"></i> ';

/** Where a copy is, as the server's asked for it: in Downloads, or among a job's files. */
export const refOf = (copy) => (copy.path != null ? { path: copy.path } : { job: copy.job, idx: copy.idx });

/** What a copy is known by: where it is. */
export const keyOf = (ref) => (ref.path != null ? `dupe:${ref.path}` : `dupe:${ref.job}:${ref.idx}`);

/** A copy's picture (``thumb``, its name), its clips (``preview``) and itself, by where it is. */
export const pictureOf = (ref, thumb) => (ref.path != null ? `api/thumbs/${address(ref.path)}?v=${thumb}`
  : `api/jobs/${ref.job}/items/${ref.idx}/thumb?v=${thumb}`);
export const clipOf = (ref, n, preview) => (ref.path != null ? `api/clips/${n}/${address(ref.path)}?v=${preview}`
  : `api/jobs/${ref.job}/items/${ref.idx}/preview/${n}?v=${preview}`);

/** How alike copies are, as a pill: Exact (the same bytes); ⌛ while that isn't known yet; else how alike
 * overall, ``said`` of it, amber over the threshold (``hot``). */
export function likeness({ exact, overall }, hot, said = "alike overall") {
  if (exact) return '<span class="dupe-pill hot" title="Identical files (byte for byte)">Exact</span>';
  if (overall == null) {
    return '<span class="dupe-pill" role="img" title="Still comparing" aria-label="Still comparing"><i class="bi bi-hourglass-split"></i></span>';
  }
  const pct = Math.round(100 * overall);
  return `<span class="dupe-pill number${overall >= hot ? " hot" : ""}" title="${pct}% ${said}">${pct}%</span>`;
}

/** What went of ``files`` (``answer``, the server's: POST /dupes/trash), said: those downloaded, to the
 * trash; the others, no longer chosen. Undo puts them back: the ones in the trash, and the others chosen
 * again (``undone()``, then). */
export function sayGone(files, answer, undone = () => {}) {
  const { entries = [], unchosen = [], failed = [] } = answer;
  failures(failed.map(({ name, error }) => ({ name: baseName(name), error })));
  if (!entries.length && !unchosen.length) return;
  const undo = async () => {
    try {
      const missed = [];
      await inParts(entries.map((entry) => entry.id), BACK_AT_ONCE, async (ids) => {
        missed.push(...(await api("/trash/restore", { method: "POST", body: { ids } })).failed);
      });
      failures(missed.map(({ id, error }) => ({ name: entries.find((entry) => entry.id === id).name, error })));
      for (const [job, items] of byJob(unchosen)) await api(`/jobs/${job}/items/choose`, { method: "POST", body: { items } });
      undone();
    } catch (e) {
      toast(e);
    }
    current?.again();
  };
  const which = (some) => (files.length === 1 ? files[0].name : plural(some.length, "file"));
  if (!entries.length) undoable(`Unselected ${which(unchosen)}`, undo);
  else trashed(`${which(entries)}${unchosen.length ? ` · ${unchosen.length.toLocaleString()} unselected` : ""}`, undo);
}

/** A copy (or the file), as the server has it: numbered once for all, by where it is. */
function entryOf(copy, own = false) {
  const ref = refOf(copy);
  const key = keyOf(ref);
  const pixels = copy.width && copy.height ? copy.width * copy.height : null;
  // (one of the download folder's, as its window lists it: downloaded, its date when it last changed)
  const folder = copy.path != null ? { done: true, date: copy.modified } : {};
  return { ...copy, ...folder, ref, key, idx: numberOf(key), own, fullName: copy.name, name: baseName(copy.name), pixels, dupes: null };
}

class Dupes extends FolderFiles {
  here = "";
  tag = null; // its copies as last listed, as the server tags them (ETag)
  comparing = false;
  thresholds = THRESHOLDS;
  asking = false; // (whether to close, the choice it came from not saved)
  settled = 0; // when what was done with them last has shown, surely
  unqueued = new Set(); // undownloaded copies unqueued from inside the viewer

  /** ``from``: the window it's opened from, shown again on the way back; ``it``: its file. */
  constructor(from, it) {
    super();
    delete this.dirty; // (the field all windows have would hide this one's: the window's it came from)
    this.from = from;
    this.of = from.copyOf(it);
    this.name = baseName(it.name);
    this.counts = it.dupes || [0, 0]; // (as its icon said, till its copies are here)
  }

  get kind() { return "dupes"; }

  get prefs() { return "dlui.dupes"; }

  get orders() { return ["overall", "visual", "named", "duration", "size", "pixels", "date"]; }

  get firstOrder() { return "-overall"; }

  get whose() { return keyOf(this.of); }

  stillKept(all) { return all; } // (each a file's, not a job's)

  get at() { return ""; }

  // What the window it came from has chosen and not saved is its: closing asks about that first.
  get dirty() { return Boolean(this.from.dirty); }

  set dirty(dirty) { if ("dirty" in this.from) this.from.dirty = dirty; }

  get saving() { return Boolean(this.from.saving); }

  save() { return this.from.save(); }

  /** As its like were shown last, or as the window it came from is, the first time. */
  begin() {
    super.begin();
    if (storage.get(`${this.prefs}.view`, null) == null) this.view = this.from.view;
    if (storage.get(`${this.prefs}.cols`, null) == null) this.cols = this.from.cols;
  }

  pace() { return this.comparing || Date.now() < this.settled ? COMPARING : COMPARED; }

  /** Its own copies, as they were listed last: never another file's. */
  get last() { return `${this.kind}\n${keyOf(this.of)}`; }

  kept(part) {
    const { tag, comparing, thresholds, counts } = this;
    return { ...super.kept(part), tag, comparing, thresholds, counts };
  }

  recall({ tag, comparing, thresholds, counts, ...was }) {
    Object.assign(this, { tag, comparing, thresholds, counts });
    super.recall(was);
    this.heading();
  }

  /** Something was done with them (one was put back, say): seen to every second for a while. */
  again() {
    this.settled = Date.now() + SETTLING;
    this.list().finally(() => this.poll());
  }

  /** Its copies, as the server has them now; once it has none, the way back. */
  async list() {
    if (!this.shown) return;
    const ask = ++this.asks;
    const where = this.of.path != null ? `path=${encodeURIComponent(this.of.path)}` : `job=${this.of.job}&idx=${this.of.idx}`;
    let answer;
    try {
      const asked = await api(`/dupes?${where}`, { since: this.tag, withHeaders: true });
      if (!this.shown || ask !== this.asks) return;
      this.failing = false;
      if (asked.body === null) return; // (as it was: the server says so by its tag)
      answer = asked.body;
      this.tag = asked.headers.get("ETag");
    } catch (e) {
      if (!this.shown || ask !== this.asks) return;
      if (e.status === 404) return this.back(); // (the file's gone)
      if (!this.failing && !e.unreachable) toast(e);
      this.failing = true;
      return;
    }
    this.comparing = Boolean(answer.comparing);
    this.thresholds = { ...THRESHOLDS, ...answer.thresholds };
    const fresh = [entryOf(answer.file, true), ...answer.copies.map((copy) => entryOf(copy))];
    const present = new Set(fresh.map((it) => it.idx));
    for (const idx of this.unqueued) if (!present.has(idx)) this.unqueued.delete(idx);
    this.counts = [fresh.length, fresh.filter((it) => it.done).length];
    this.take(fresh);
    this.heading();
  }

  /** As how alike they are comes, they're in that order again. */
  resorts() { return true; }

  search() { this.render(true); }

  pause() { return 0; }

  found() {
    const query = nameQuery();
    return query ? this.items.filter((it) => it.name.toLowerCase().includes(query)) : this.items;
  }

  /** An exact copy (the same bytes) is more alike than any other, overall and by its looks: before
   * those 100% alike. */
  sortValue(it, key) {
    return it.exact && (key === "overall" || key === "visual") ? Infinity : super.sortValue(it, key);
  }

  /** The file itself first, whatever the order. */
  sorted() {
    const all = super.sorted();
    const at = all.findIndex((it) => it.own);
    return at > 0 ? [all[at], ...all.slice(0, at), ...all.slice(at + 1)] : all;
  }

  none() { return nameQuery() ? UNFOUND : hollow(layers(1, 0), "No items"); }

  // --- the way back -----------------------------------------------------------------------------

  /** The window it was opened from, as it was. */
  back() {
    if (!stepBack(this.from.kind, this.from.key(this.from.at))) stepUp(this.kind, 0);
    show(this.from);
  }

  follow() { this.back(); }

  up() {
    this.back();
    return true;
  }

  above() { return null; }

  /** The title: the way back (to the window it came from: its folder, or its job), then the file, with
   * its icon; and how many copies it has, how many are downloaded, whether it's still being compared. */
  heading() {
    if (!this.shown) return;
    const back = esc(baseName(this.from.here || "") || this.from.top);
    const [copies, got] = this.counts;
    put("#files-path", `<button type="button" class="host" data-to="" title="Back to ${back}">${back}</button><span
      class="sep">/</span><span class="here dupes-of" title="${esc(this.name)}">${layers(copies, got)}<span
      class="text-truncate">${esc(this.name)}</span></span>`);
    put("#files-via", [plural(copies, "item"), `${got ? got.toLocaleString() : "None"} downloaded`,
      this.comparing && "Still comparing"].filter(Boolean).join(" · "));
  }

  // --- drawn ------------------------------------------------------------------------------------

  dupesOf() { return null; }

  /** In the grid, the headline at its tile's top right, the rings at its picture's bottom right, and with
   * which tool it's downloaded at its bottom left; in the list, the headline under what's said of it, and
   * at its right the rings, and the tool under them. Any copy opens in the unified viewer when tapped (till
   * one's chosen). */
  marks(it) {
    const headline = this.headline(it);
    const rings = it.own ? "" : `<span class="dupe-rings">${this.ring(it.exact ? 1 : it.visual, "visual", it)}${
      this.ring(it.named, "named", it)}</span>`;
    const tool = it.tool ? toolBadge(it.tool, true) : "";
    if (this.view !== "list") return { top: headline, bottom: tool + rings };
    return { bottom: rings || tool ? `<span class="dupe-side">${rings}${tool}</span>` : "", under: headline };
  }

  /** This file (a set's: the best of them); else how alike it is to it. */
  headline(it) {
    return it.own ? `<span class="dupe-pill own">${this.from.best ? "Best" : "This file"}</span>` : likeness(it, this.thresholds.overall);
  }

  /** How alike a copy's picture (a video's: its clips) or name is, as a ring round one; dashed, still to
   * come. */
  ring(value, kind, it) {
    const video = it.duration != null || Boolean(it.preview);
    const what = kind === "named" ? "Name" : video ? "Clips" : "Picture";
    const glyph = kind === "named" ? '<b class="aa">Aa</b>' : `<i class="bi ${video ? "bi-film" : "bi-image"}"></i>`;
    if (value == null) {
      return `<span class="dupe-ring wait" role="img" title="${what}: still comparing" aria-label="${what}: still comparing"><svg
        viewBox="0 0 24 24"><circle class="track" cx="12" cy="12" r="10"/></svg>${glyph}</span>`;
    }
    const pct = Math.round(100 * value);
    return `<span class="dupe-ring${value >= this.thresholds[kind] ? "" : " off"}" role="img" title="${what} ${pct}% alike"
      aria-label="${what} ${pct}% alike"><svg viewBox="0 0 24 24"><circle class="track" cx="12" cy="12" r="10"/><circle class="arc"
      cx="12" cy="12" r="10" stroke-dasharray="${(RING * value).toFixed(2)} ${RING.toFixed(2)}"/></svg>${glyph}</span>`;
  }

  /** "✓ 0:24 · 79.3 MB · 3840×2160 · Sep 28, 2026": its size and resolution in bold where they're more
   * than the file's; a tile's date where it's wide enough. */
  meta(it) {
    const own = this.items.find((f) => f.own);
    const more = (key, said) => (!it.own && own?.[key] != null && it[key] > own[key] ? `<b>${said}</b>` : said);
    const parts = [
      esc(duration(it.duration)),
      it.size != null && more("size", esc(bytes(it.size))),
      it.pixels && more("pixels", `${it.width}\u00d7${it.height}`),
    ].filter(Boolean);
    const date = esc(day(it.date));
    const tick = it.done ? TICK : "";
    if (this.view === "list") return tick + [...parts, date].filter(Boolean).join(" · ");
    return `${tick}${parts.join(" · ")}${date ? `<span class="roomy">${parts.length ? " · " : ""}${date}</span>` : ""}`;
  }

  /** With no picture (yet): a video's, a picture's (it has a resolution), or a file's. */
  icon(it) { return it.duration != null || it.preview ? "bi-film" : it.pixels ? "bi-image" : "bi-file-earmark"; }

  picture(it) { return it.thumb ? pictureOf(it.ref, it.thumb) : null; }

  clip(it, n) { return clipOf(it.ref, n, it.preview); }

  src(it) { return it.ref.path != null ? `/files/${address(it.ref.path)}` : `/jobs/${it.ref.job}/items/${it.ref.idx}/file`; }

  aboutOf(it) { return it.ref.path != null ? `/about/${address(it.ref.path)}` : `/jobs/${it.ref.job}/items/${it.ref.idx}/about`; }

  streamOf(it) { return !it.done && it.ref.job != null ? `/jobs/${it.ref.job}/items/${it.ref.idx}/stream` : null; }

  folderOf(it) { return it.ref.path != null ? (parentOf(it.ref.path) || "Downloads") : parentOf(it.fullName || ""); }

  matchText(it) {
    if (it.own) return this.from.best ? "Best copy" : "This file";
    if (it.exact) return "Exact copy (identical bytes)";
    if (it.overall == null) return "Still comparing";
    const pct = (v) => `${Math.round(100 * v)}%`;
    const video = it.duration != null || Boolean(it.preview);
    return [`${pct(it.overall)} alike`, it.visual != null && `${video ? "Clips" : "Picture"} ${pct(it.visual)}`,
      it.named != null && `Name ${pct(it.named)}`].filter(Boolean).join(" · ");
  }

  playable(it) { return Boolean(it.done); }

  queueState(it) { return !it.done && it.ref.job != null ? { on: !this.unqueued.has(it.idx) } : null; }

  async toggleQueue(it) {
    if (it.done || it.ref.job == null) return;
    this.asks++;
    if (this.unqueued.has(it.idx)) {
      await api(`/jobs/${it.ref.job}/items/choose`, { method: "POST", body: { items: [it.ref.idx] } });
      this.unqueued.delete(it.idx);
      this.unchoose([it.ref], false);
    } else {
      const answer = await api("/dupes/trash", { method: "POST", body: { file: this.of, copies: [it.ref] } });
      this.unqueued.add(it.idx);
      this.unchoose(answer.unchosen || [], true);
      this.chosen.delete(it.idx);
    }
    this.again();
  }

  canIgnore(it) { return !it.own; }

  ignoreOne(it) { return this.ignore([it]); }

  trashAction(it) { return it.done ? { label: "Trash", run: (f) => this.trash([f]) } : null; }

  /** How many are chosen; Ignore (but the file itself), and Trash with how big the downloaded ones are. */
  summarize() {
    if (!this.shown) return;
    const picked = this.picked();
    const size = picked.filter((it) => it.done).reduce((sum, it) => sum + (it.size || 0), 0);
    $("#dupes-count").textContent = picked.length ? `${picked.length.toLocaleString()} selected` : "";
    $("#dupes-ignore").disabled = !picked.some((it) => !it.own);
    $("#dupes-trash").disabled = !picked.length;
    $("#dupes-trash").innerHTML = `<i class="bi bi-trash3" aria-hidden="true"></i> Trash${size ? ` · ${bytes(size)}` : ""}`;
  }

  // --- what's done with them -----------------------------------------------------------------

  /** Delete: those chosen go, as Trash would have them. */
  remove(files) { return this.trash(files); }

  /** Those downloaded, to the trash; the others, no longer chosen (and not in the window it came from,
   * where that's their job's). Undo puts them back: the ones in the trash, and the others chosen again. */
  async trash(files) {
    if (!files.length) return false;
    let answer;
    try {
      answer = await api("/dupes/trash", { method: "POST", body: { file: this.of, copies: files.map((it) => it.ref) } });
    } catch (e) {
      toast(e);
      return false;
    }
    const unchosen = answer.unchosen || [];
    this.unchoose(unchosen, true);
    for (const it of files) this.chosen.delete(it.idx);
    this.again();
    sayGone(files, answer, () => this.unchoose(unchosen, false));
    return true;
  }

  /** Copies no longer chosen (or chosen again): so in the window it came from, if they're its job's. */
  unchoose(refs, gone) {
    const { from } = this;
    for (const ref of refs.filter((r) => from.jobId != null && r.job === from.jobId)) {
      if (gone) from.chosen.delete(ref.idx);
      else from.chosen.add(ref.idx);
    }
  }

  /** Those chosen aren't copies of the file (it itself aside): not shown with it again. Undo shows them
   * again. */
  async ignore(files) {
    const copies = files.filter((it) => !it.own);
    if (!copies.length) return false;
    const body = { file: this.of, copies: copies.map((it) => it.ref) };
    try {
      await api("/dupes/ignore", { method: "POST", body });
    } catch (e) {
      toast(e);
      return false;
    }
    for (const it of copies) this.chosen.delete(it.idx);
    this.list();
    undoable(`Ignored ${copies.length === 1 ? copies[0].name : plural(copies.length, "item")}`, async () => {
      try {
        await api("/dupes/unignore", { method: "POST", body });
      } catch (e) {
        toast(e);
      }
      if (current instanceof Dupes) current.again();
    });
    return true;
  }
}

/** [job, its files' numbers], of copies that are jobs' files. */
function byJob(refs) {
  const jobs = new Map();
  for (const ref of refs) jobs.set(ref.job, [...(jobs.get(ref.job) || []), ref.idx]);
  return jobs;
}

/** A file's copies, in the window, a step from ``from`` (the window it's in): on the way back, that
 * again (a job's as it was, with what's chosen there; Downloads' anew, as from the trash), what was
 * searched for there too, and the file where it is now. */
export function openDupes(from, it) {
  const back = from.anew ? from.anew() : from;
  back.was = { query: $("#files-filter").value, spot: tiles.spot(it.idx) };
  stepIn({ kind: from.kind, key: from.key(from.at), depth: from.depth(from.at), back: () => show(back) });
  show(new Dupes(back, { ...it, dupes: from.dupesOf(it) }));
}

// A file's icon, tapped: its copies
list.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-dupes]");
  const it = btn && entryAt(btn);
  if (!it) return;
  ev.preventDefault(); // (it doesn't play, nor is it chosen)
  openDupes(current, it);
});
$("#dupes-trash").addEventListener("click", () => current.trash(current.picked()));
$("#dupes-ignore").addEventListener("click", () => current.ignore(current.picked()));
