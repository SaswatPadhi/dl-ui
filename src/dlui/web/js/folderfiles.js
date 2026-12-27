// What the download folder's window (downloads.js) and the trash's (trash.js) have in common: a folder's
// files as they're on the server's disk, listed again every second while the window shows them, each
// drawn again only as it changes. Tapped, a file plays and a folder opens, till one is chosen (its box, a
// long press, Space, or a tap with Ctrl or ⌘): from then on a tap chooses, until Esc, or the last one's
// unchosen.

import { Files, clips, keyOf, plural } from "./files.js";
import { $, bytes, clock, day } from "./util.js";

export const POLL = 1000; // ms between listings
// A file with no picture: its kind's icon
const ICONS = {
  image: "bi-file-earmark-image", video: "bi-file-earmark-play", audio: "bi-file-earmark-music",
  pdf: "bi-file-earmark-pdf", page: "bi-filetype-html", text: "bi-file-earmark-text",
};

// Each file and folder is numbered once for all (by its path, or its trash entry's id), so that what
// changes is drawn again in place
const numbers = new Map(); // path (or trash id) -> number
export const numberOf = (key) => numbers.get(key) ?? numbers.set(key, numbers.size).get(key);

// What each place was listed as last, while the page is open: shown at once as its window opens again,
// and as it's listed anew, in place. (An answer may take a while: a big library's, a slow disk's.)
const lasts = new Map(); // a kind of files and a place of its (last) -> what it was (kept), the oldest first
const LASTS = 20;

/** When a file finished downloading or was deleted, as a time today ("4:48 PM"), month/day/time
 * this year ("Dec 14, 12:15 AM"), or calendar date in prior years ("Nov 2, 2025"). */
export function savedAt(iso) {
  const d = new Date(iso);
  return d.getFullYear() === new Date().getFullYear() ? clock(iso, true) : day(iso);
}

/** How big what's listed is, all of it ("1.2 GB"; "+" while a folder's size is being counted): a
 * search's finds in a folder it found too, counted with it. */
export function listedSize(shown) {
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

/** Whether two listings of a file (or a folder) say the same of it. */
function alike(was, now) {
  const keys = Object.keys(now);
  return keys.length === Object.keys(was).length && keys.every((k) => was[k] === now[k]
    || (typeof now[k] === "object" && JSON.stringify(was[k]) === JSON.stringify(now[k])));
}

/** A folder's files. A kind of it says how it's listed (``list()``: ``polled``, by itself), how long
 * till it is again (``pace()``), what it says when there's none (``none()``), and what Delete does
 * (``remove(files)``). */
export class FolderFiles extends Files {
  byIdx = new Map();
  known = new Map(); // by number too: those a search left out as well, which stay chosen
  got = false; // listed since the window showed it
  failing = false; // (a failed listing is said once, until one works again)
  polling = null;

  begin() {
    super.begin();
    const trash = $("#files-trash"); // (pressed while it's shown)
    trash.classList.toggle("active", this.kind === "trash");
    trash.setAttribute("aria-pressed", this.kind === "trash");
  }

  start() {
    const was = !this.got && lasts.get(this.last);
    if (was) this.recall(was);
    this.list().finally(() => this.poll());
  }

  /** What it's listed as now is kept by, for it to be shown as it's opened next: its kind, and the place
   * shown. */
  get last() { return `${this.kind}\n${this.key(this.at)}`; }

  /** What's kept of that (``part``: take's). */
  kept(part) { return { items: this.items, part }; }

  /** Shown as it was last, till it's listed. */
  recall({ items, part }) { this.take(items, { part }); }

  leave() { clearTimeout(this.polling); }

  again() { this.list(); }

  poll() {
    clearTimeout(this.polling);
    if (!this.shown) return;
    this.polling = setTimeout(() => {
      if (document.visibilityState === "hidden") return this.poll(); // (not while the page isn't seen)
      this.list(this.at, { polled: true }).finally(() => this.poll());
    }, this.pace());
  }

  /** Its files, as listed now: drawn anew if others are there (or it's another folder: ``moved``), or
   * from the ``top``; else in place. Those chosen that are gone, not anymore (but as a search lists
   * ``part`` of them alone). */
  take(fresh, { moved = false, top = false, part = false } = {}) {
    const first = !this.got;
    const was = this.byIdx;
    const same = !moved && fresh.length === this.items.length && fresh.every((it) => was.has(it.idx));
    const key = keyOf(this.drawn);
    const resort = same && this.resorts(key) && fresh.some((it) => this.sortValue(was.get(it.idx), key) !== this.sortValue(it, key));
    const differ = same ? fresh.filter((it) => !alike(was.get(it.idx), it)).map((it) => it.idx) : [];
    this.got = true;
    this.failing = false;
    this.items = fresh;
    this.byIdx = new Map(fresh.map((it) => [it.idx, it]));
    if (moved) {
      this.chosen.clear();
      this.known.clear();
    }
    for (const it of fresh) this.known.set(it.idx, it);
    if (!part) {
      for (const idx of this.chosen) if (!this.byIdx.has(idx)) this.chosen.delete(idx); // (gone)
      for (const idx of this.known.keys()) if (!this.byIdx.has(idx)) this.known.delete(idx);
    }
    if (!same || resort || top || this.drawn !== this.wanted()) this.render(moved || top);
    else if (differ.length || first) this.update(differ); // (as it was: nothing to draw again)
    this.spot = null; // (none of what was there is, else)
    lasts.delete(this.last); // (the latest last)
    lasts.set(this.last, this.kept(part));
    if (lasts.size > LASTS) lasts.delete(lasts.keys().next().value);
  }

  /** Whether they're in their order again as what it's by changes (folders' sizes, as they're counted). */
  resorts(key) { return ["size", "saved", "deleted"].includes(key); }

  file(idx) { return this.byIdx.get(idx); }

  /** (The server makes them, from files it has.) */
  get ahead() { return 240; }

  bare() { return this.got && !this.items.length; }

  nothing(empty) {
    if (!this.got) return '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>Listing…';
    return empty ? this.none() : "";
  }

  icon(it) { return ICONS[it.kind] || "bi-file-earmark"; }

  counted(it) { return it.files == null ? [] : [plural(it.files, "file"), it.size ? bytes(it.size) : ""]; }

  // --- chosen -----------------------------------------------------------------------------

  picked() { return [...this.chosen].map((idx) => this.known.get(idx)).filter(Boolean); }

  choosing(ev) { return this.chosen.size > 0 || ev.ctrlKey || ev.metaKey; }

  flips(it) { return !it.up; }

  pressable(it) { return !it.up; }

  press(it) {
    clips.stop();
    this.flip(it);
  }

  clear() {
    if (!this.chosen.size) return false;
    this.chosen.clear();
    this.update();
    return true;
  }

  /** What's chosen, else the one it's pressed on. */
  deleting(it) {
    if (this.chosen.size) return () => this.remove(this.picked());
    return it.up ? null : () => this.remove([it]);
  }
}
