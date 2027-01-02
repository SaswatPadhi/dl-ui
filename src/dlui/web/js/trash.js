// What's in the trash, in the file window (files.js), the last deleted first: what's chosen there is put
// back where it was (Restore), or purged (Purge). A folder there is looked through as the download
// folder's are, and a part of it put back, or purged.

import { ask } from "./ask.js";
import { baseName, current, folderDepth, hollow, join, nameQuery, parentOf, plural, show, stepBack, stepUp, tiles, UNFOUND } from "./files.js";
import { FolderFiles, listedSize, numberOf, POLL } from "./folderfiles.js";
import { on, state } from "./state.js";
import { $, api, bytes, esc, failures, toast } from "./util.js";

const DOWNLOADS = "downloads"; // (out of the trash, on the way there)
const RING = 2 * Math.PI * 9; // a ring's length (its radius: 9 of 24)

/** The folder above a place in the trash (above an entry's own: the trash's list). */
const aboveIt = (place) => (place.inner ? { ...place, inner: parentOf(place.inner) } : null);

/** Remaining keep info (ring SVG + tooltip text) for an entry in the trash; empty when kept forever. */
function expiryInfo({ deleted, expires }) {
  if (!deleted || !expires) return { ring: "", purged: "" };
  const from = Date.parse(deleted);
  const until = Date.parse(expires);
  const span = until - from;
  if (!(span > 0)) return { ring: "", purged: "" };
  const left = Math.min(span, Math.max(0, until - Date.now()));
  const share = left / span;
  const tone = share > 0.5 ? "ok" : share > 0.25 ? "warn" : "soon";
  const shown = left > 0 ? Math.max(share, 0.04) : 0; // (a sliver left, till it's purged)
  const purged = left <= 0 ? "Due to be purged"
    : left < 36e5 ? "Purged in less than an hour"
    : left < 864e5 ? `Purged in ${plural(Math.ceil(left / 36e5), "hour")}`
    : `Purged in ${plural(Math.ceil(left / 864e5), "day")}`;
  const arc = shown > 0 ? `<circle class="arc" cx="12" cy="12" r="9" stroke-dasharray="${(RING * shown).toFixed(2)} ${RING.toFixed(2)}"/>` : "";
  const ring = `<span class="trash-ring ${tone}" role="img" title="${purged}" aria-label="${purged}"><svg
    viewBox="0 0 24 24"><circle class="track" cx="12" cy="12" r="9"/>${arc}</svg></span>`;
  return { ring, purged };
}

export class Trash extends FolderFiles {
  /** ``from``: the download folder's files, as they're shown once it's left; ``at``: the folder shown in
   * the trash, {id, name, inner}, its entry's id and name, and where in it ("": the entry itself); null:
   * the trash's own list. */
  constructor(from, at = null) {
    super();
    this.from = from;
    this.at = at;
  }

  get kind() { return "trash"; }

  get prefs() { return "dlui.trash"; }

  get orders() { return ["name", "size", this.at ? "date" : "deleted"]; }

  get firstOrder() { return this.at ? "name" : "-deleted"; }

  pace() { return POLL; }

  /** One gone meanwhile (all of it put back, or purged): the one above. */
  async list() {
    if (!this.shown) return;
    const ask = ++this.asks;
    const { at } = this;
    let answer;
    try {
      answer = await api(at ? `/trash/${at.id}/files?path=${encodeURIComponent(at.inner)}` : "/trash");
    } catch (e) {
      if (!this.shown || ask !== this.asks) return;
      if (at && e.status === 404) return this.go(aboveIt(at));
      if (!this.failing && !e.unreachable) toast(e);
      this.failing = true;
      return;
    }
    if (!this.shown || ask !== this.asks) return;
    const { entries } = answer;
    this.heading();
    this.take(entries.map((e) => {
      if (!at) return { ...e, idx: numberOf(`trash:${e.id}`), key: e.id, from: parentOf(e.path) || "Downloads", deleted: e.deleted_at, expires: e.expires_at, trash: e.id, inner: "" };
      const inner = join(at.inner, e.name);
      return { ...e, idx: numberOf(`trash:${at.id}:${inner}`), key: `${at.id}:${inner}`, from: answer.was || "Downloads", trash: at.id, inner, date: e.modified,
        deleted: answer.deleted_at, expires: answer.expires_at };
    }));
  }

  search() { this.render(true); }

  pause() { return 0; }

  // --- its places ------------------------------------------------------------------------------

  /** Each place in it is shown anew (as it was left, if it's gone back to: ``was``). */
  goTo(to, was = { query: "" }) { // (a search is for the folder it was typed in)
    const place = new Trash(this.from, to);
    place.was = was;
    show(place);
  }

  /** (In its list alone: it's opened there.) */
  keepSearch(text) { if (!this.at) super.keepSearch(text); }

  key(place) { return place ? `${place.id}:${place.inner}` : ""; }

  depth(place) { return place ? 1 + folderDepth(place.inner) : 0; }

  pathOf(folder) { return { id: folder.trash, name: this.at?.name ?? folder.name, inner: folder.inner }; }

  up() {
    if (this.at) this.go(aboveIt(this.at));
    else this.swap();
    return true;
  }

  /** The download folder again, where it was left. */
  swap() {
    if (!stepBack(this.from.kind, this.from.here)) stepUp(this.kind, 0);
    show(this.from);
  }

  // --- drawn --------------------------------------------------------------------------------------

  found() {
    const query = nameQuery();
    return query ? this.items.filter((it) => it.name.toLowerCase().includes(query)) : this.items;
  }

  above() {
    if (!this.at) return null;
    const to = aboveIt(this.at);
    return { to, title: to ? baseName(to.inner) || to.name : "Trash" };
  }

  none() {
    return nameQuery() && this.items.length ? UNFOUND
      : this.at ? hollow("bi-folder2-open", "This folder is empty") : hollow("bi-trash3", "The trash is empty");
  }

  get whole() { return 2; } // (Trash, and what was put there)

  root() { return `<button type="button" class="root" data-to="${DOWNLOADS}" title="Downloads" aria-label="Downloads"><i class="bi bi-folder2-open"></i></button>`; }

  names() {
    if (!this.at) return ["Trash"];
    return ["Trash", this.at.name, ...(this.at.inner ? this.at.inner.split("/") : [])];
  }

  link(i) { return `data-to="${esc(i ? this.key({ id: this.at.id, inner: this.names().slice(2, i + 1).join("/") }) : "")}"`; }

  follow(to) {
    if (to === DOWNLOADS) this.swap();
    else this.go(to ? { ...this.at, inner: to.slice(to.indexOf(":") + 1) } : null);
  }

  ring(it) {
    const { ring } = expiryInfo(it);
    return ring ? (this.view === "list" ? { bottom: ring } : { beside: ring }) : {};
  }

  marks(it) { return this.ring(it); }

  folderMarks(it) { return this.ring(it); }

  picture(it) { return it.thumb && `api/trash/${it.trash}/thumb?path=${encodeURIComponent(it.inner)}&v=${it.thumb}`; }

  src(it) { return `/trash/${it.trash}/file${it.inner ? `?path=${encodeURIComponent(it.inner)}` : ""}`; }

  aboutOf(it) { return `/trash/${it.trash}/about${it.inner ? `?path=${encodeURIComponent(it.inner)}` : ""}`; }

  folderOf(it) { return it.from || ""; }

  trashMeta(it) {
    const { ring, purged } = expiryInfo(it);
    return { ring, purged, deleted: it.deleted };
  }

  stays() { return true; }

  canRestore() { return true; }

  trashAction() { return { label: "Purge", run: (it) => this.purgeOne(it) }; }

  where() { return ""; }

  date(it) { return this.at ? super.date(it) : ""; }

  /** "12 items · 1.2 GB" (what's listed, or "3 of 12 items" as searched); "Restore 2" and "Purge 2" (what's
   * chosen). */
  summarize() {
    if (!this.shown) return;
    const total = this.items.length;
    const shown = nameQuery() ? tiles.placed().map((idx) => this.entry(idx)).filter((it) => it && !it.up) : this.items;
    $("#files-count").textContent = !this.got || !shown.length ? ""
      : [shown.length < total ? `${shown.length.toLocaleString()} of ${total.toLocaleString()} items` : plural(shown.length, "item"),
        listedSize(shown)].filter(Boolean).join(" · ");
    const picked = this.picked().length;
    for (const [id, does] of [["#files-restore", "Restore"], ["#files-purge", "Purge"]]) {
      $(id).textContent = `${does}${picked ? ` ${picked.toLocaleString()}` : ""}`;
      $(id).disabled = !picked;
    }
  }

  // --- put back, or purged -------------------------------------------------------------------------

  /** The server asked to restore, or purge (``what``), ``files``: its entries, or a folder's parts. What
   * failed, said. */
  async send(what, files) {
    const { at } = this;
    const answer = await (at ? api(`/trash/${at.id}/parts/${what}`, { method: "POST", body: { paths: files.map((it) => it.inner) } })
      : api(`/trash/${what}`, { method: "POST", body: { ids: files.map((it) => it.id) } }));
    failures(answer.failed.map(({ path, id, error }) => (
      { name: path != null ? baseName(path) : files.find((it) => it.id === id)?.name ?? id, error })));
  }

  /** What's chosen, put back where it was (beside what's there now, named anew, if need be). */
  async restore() {
    const picked = this.picked();
    if (!picked.length) return;
    try {
      await this.send("restore", picked);
    } catch (e) {
      toast(e);
      return;
    }
    this.chosen.clear();
    this.list();
  }

  /** Restore a single file from the viewer; returns whether it succeeded. */
  async restoreOne(it) {
    await this.send("restore", [it]);
    this.chosen.delete(it.idx);
    this.list();
    return true;
  }

  /** Purge a single file from the viewer after confirmation; returns whether it was purged. */
  async purgeOne(it) {
    if (!await ask(`Purge ${it.name}? This cannot be undone.`, { ok: "Purge", danger: true })) return false;
    await this.send("purge", [it]);
    this.chosen.delete(it.idx);
    this.list();
    return true;
  }

  /** Files purged, once that's confirmed (all of it: the trash emptied). */
  async remove(files) {
    if (!files.length) return;
    const size = files.reduce((sum, it) => sum + (it.size || 0), 0);
    const what = `${plural(files.length, "item")}${size ? `, ${bytes(size)}` : ""}`;
    const question = !this.at && files.length === this.items.length ? `Empty the trash (${what})? This cannot be undone.`
      : files.length === 1 ? `Purge ${files[0].name}? This cannot be undone.`
      : `Purge ${what}? This cannot be undone.`;
    if (!await ask(question, { ok: "Purge", danger: true })) return;
    try {
      await this.send("purge", files);
    } catch (e) {
      toast(e);
    }
    this.chosen.clear();
    this.list();
  }
}

$("#files-trash").addEventListener("click", () => current.swap());
$("#files-restore").addEventListener("click", () => current.restore());
$("#files-purge").addEventListener("click", () => current.remove(current.picked()));

/** The trash's button: what's in it, on hover. */
function showBin() {
  const { count: n = 0, size = 0 } = state.trash || {};
  $("#files-trash").title = n ? `Trash: ${plural(n, "item")}${size ? `, ${bytes(size)}` : ""}` : "Trash: empty";
}
showBin();
// Something moved to the trash or out of it (here, or elsewhere): the trash shown is listed again
on("trash", () => {
  showBin();
  if (current instanceof Trash) current.list();
});
