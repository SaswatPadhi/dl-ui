// Every file that has copies, in the file window (files.js), in sets of them: each a stack, its best copy
// on top, with how many there are and how much space the others take. Opened by the button in the page's
// bar. A set, tapped, shows its copies (dupes.js), and back to where it was; chosen (as files are), it's
// cleared of its extra copies: of each set chosen, all but the best; of all those shown, while none is,
// those that are the same bytes as another alone. Those downloaded go to the trash, the others are no
// longer chosen; Undo puts them back.
//
// What's extra never takes the last of a file with it: a downloaded one goes only for a copy that's
// downloaded too (the best one of its set may be still to come), and none whose name alone is alike, so
// far. (The server sees to the first again, as things may have changed since they were shown.)
//
// From the server: GET /dupes/sets, ``sets`` of {file, copies}: the best one, as its own window lists it,
// and the others, where each is, how big, how alike it is to that one (``overall``, null while only their
// names are known to be) and the first of the set that's the same bytes (``twin``: 0, the best one; 1, the
// first copy); and POST /dupes/sets/trash, ``sets`` of {file, copies}: what stays, and what goes for it.

import { clipOf, keyOf, likeness, openDupes, pictureOf, refOf, sayGone } from "./dupes.js";
import { baseName, current, hollow, keyOf as keyOrder, nameQuery, openWindow, plural, put, UNFOUND } from "./files.js";
import { FolderFiles, numberOf, POLL } from "./folderfiles.js";
import { layers } from "./layers.js";
import { on, state } from "./state.js";
import { $, api, bytes, compact, inParts, same, storage, toast } from "./util.js";

const POLL_MOST = 5000;
const MANY = 5000; // sets: looked through once typing stops a moment
const AT_ONCE = 100; // files that go in one request
const ICON = layers(3, 1);

/** What a set is known by: where its best copy is. */
const setKey = (said) => `set:${keyOf(refOf(said.file))}`;

/** A set, as the server has it (``said``): its best copy's, with what's said of the others (``at``: where
 * each is, as they're told apart by). */
function setOf(said) {
  const { file, copies } = said;
  const key = setKey(said);
  const placed = (copy) => { const ref = refOf(copy); return { ...copy, ref, at: keyOf(ref) }; };
  const rest = copies.map(placed);
  const sure = rest.filter((copy) => copy.overall != null); // (else by their names alone, so far)
  const known = (copies) => copies.map((copy) => copy.size).filter((size) => size != null);
  const sum = (sizes) => (sizes.length ? sizes.reduce((all, size) => all + size, 0) : null);
  const sizes = known(sure);
  const all = known([file, ...copies]);
  const names = [file, ...copies].map((copy) => baseName(copy.name).toLowerCase());
  return {
    ...placed(file), said, key, idx: numberOf(key), name: baseName(file.name), rest,
    names: [...new Set(names)],
    copies: 1 + rest.length,
    dupes: [1 + rest.length, [file, ...copies].filter((copy) => copy.path != null).length],
    extra: sum(sizes),
    more: sizes.length < sure.length, // (some aren't known to be so big)
    space: sum(all), // (all of them take)
    bigger: all.length < 1 + copies.length,
    alike: sure.length ? Math.min(...sure.map((copy) => copy.overall)) : null,
    exact: rest.every((copy) => copy.twin != null),
  };
}

/** The extra copies of some sets, each once (one may be in two), by where it is. */
function extras(sets) {
  const found = new Map();
  for (const { rest } of sets) for (const copy of rest) if (copy.overall != null) found.set(copy.at, copy);
  return found;
}

/** "918 MB+ extra": a "+" while it isn't known how big some of them are; nothing while none is. */
const extraOf = (size, more, word = "extra") => (size ? `${bytes(size)}${more ? "+" : ""}<span class="word"> ${word}</span>` : "");

/** What goes of some sets (``exact``: the same bytes as another alone; else all but the best), each once:
 * {copy, left}, it and what stays for it. */
function going(sets, exact) {
  const goes = new Map(); // by where it is
  const stay = new Set();
  for (const best of sets) {
    const { rest } = best;
    for (const copy of rest) {
      const early = copy.path != null && best.path == null; // (it's here, the best one isn't yet)
      const twin = copy.twin === 0 ? best : rest[copy.twin - 1];
      const left = exact || early ? twin : copy.overall != null && best;
      if (!left) continue;
      stay.add(left.at);
      goes.set(copy.at, { copy, left });
    }
  }
  for (const at of stay) goes.delete(at); // (what stays for one set stays for all)
  return [...goes.values()];
}

/** That, as the server's told: {file, copies}, for each file that stays. */
function told(goes) {
  const sets = new Map();
  for (const { copy, left } of goes) {
    if (!sets.has(left.at)) sets.set(left.at, { file: left.ref, copies: [] });
    sets.get(left.at).copies.push(copy.ref);
  }
  return [...sets.values()];
}

class Sets extends FolderFiles {
  here = "";
  best = true; // (its files are each the best of its copies: dupes.js)
  tag = null; // the sets as last listed, as the server tags them (ETag)
  unchanged = 0; // the times in a row they were listed as they were
  comparing = true; // whether there are files still to be compared
  busy = null; // while what's extra goes: {done, all}, how many have
  sums = null; // what's said of those shown, all told, and which exact extras go (summarize)

  get kind() { return "sets"; }

  get prefs() { return "dlui.sets"; }

  get orders() { return ["extra", "space", "alike", "copies", "name"]; }

  get firstOrder() { return "-extra"; }

  get at() { return ""; }

  get top() { return "Duplicates"; }

  begin() {
    super.begin();
    if (storage.get(`${this.prefs}.view`, null) == null) this.view = "grid"; // (stacks, at first)
  }

  pace() { return Math.min(POLL * 2 ** this.unchanged, POLL_MOST); }

  kept(part) { return { ...super.kept(part), tag: this.tag, comparing: this.comparing }; }

  recall(was) {
    this.tag = was.tag;
    this.comparing = was.comparing;
    super.recall(was);
  }

  /** Something was done with them (one was put back, say): seen to soon, and again soon after. */
  again() {
    this.unchanged = 0;
    this.list().finally(() => this.poll());
  }

  async list() {
    if (!this.shown) return;
    const ask = ++this.asks;
    let asked;
    try {
      asked = await api("/dupes/sets", { since: this.tag, withHeaders: true });
    } catch (e) {
      if (!this.shown || ask !== this.asks) return;
      if (!this.failing && !e.unreachable) toast(e.message);
      this.failing = true;
      return;
    }
    if (!this.shown || ask !== this.asks) return;
    this.failing = false;
    this.unchanged += 1;
    if (asked.body === null) return; // (as they were: the server says so by its tag)
    this.unchanged = 0;
    this.tag = asked.headers.get("ETag");
    this.comparing = asked.body.comparing;
    // (of thousands, most are as they were, each time: those stay)
    const was = (said) => this.byIdx.get(numberOf(setKey(said)));
    this.take(asked.body.sets.map((said) => (same(was(said)?.said, said) ? was(said) : setOf(said))));
    if (!this.items.length) this.settle([]); // (whether there may be some yet)
  }

  /** The way they're in, but by what none of them has (how big they are). */
  wanted() {
    const order = super.wanted();
    return this.items.length && order === this.firstOrder && !this.has("extra") ? "-copies" : order;
  }

  resorts() { return true; }

  /** Exact copies are more alike than any other: before those 100% alike. */
  sortValue(it, key) { return key === "alike" && it.exact ? Infinity : super.sortValue(it, key); }

  search() { this.render(true); }

  pause() { return this.items.length > MANY ? 150 : 0; }

  /** Those with a copy of such a name. */
  found() {
    const query = nameQuery();
    return query ? this.items.filter((it) => it.names.some((name) => name.includes(query))) : this.items;
  }

  nothing(empty) {
    if (this.got && !this.items.length && this.comparing) {
      return hollow('<span class="spinner-border" aria-hidden="true"></span>', "Comparing files…");
    }
    return super.nothing(empty);
  }

  none() { return nameQuery() && this.items.length ? UNFOUND : hollow(ICON, "No duplicates"); }

  // --- drawn --------------------------------------------------------------------------------------

  root() { return `<span class="sets-title">${ICON} Duplicates</span>`; }

  /** How alike its copies are to the best one: the least of them. */
  marks(it) {
    const pill = likeness({ exact: it.exact, overall: it.alike }, 0, it.copies > 2 ? "alike, or more" : "alike");
    const keys = ' data-open tabindex="0"'; // (tapped, it's opened)
    return this.view === "list" ? { bottom: pill, keys } : { cls: " stack", top: pill, keys };
  }

  /** "4 copies · 12.4 MB extra" (on a narrow tile, how much alone: its icon tells how many); in the order
   * of how much space they take, that: "4 copies · 16.5 MB total". */
  meta(it) {
    const size = keyOrder(this.drawn) === "space" ? extraOf(it.space, it.bigger, "total") : extraOf(it.extra, it.more);
    const copies = `${it.copies.toLocaleString()} copies`;
    return size ? `<span class="fits">${copies} · </span>${size}` : copies;
  }

  icon(it) { return it.duration != null || it.preview || it.kind === "video" ? "bi-film" : "bi-image"; }

  picture(it) { return it.thumb ? pictureOf(it.ref, it.thumb) : null; }

  clip(it, n) { return clipOf(it.ref, n, it.preview); }

  copyOf(it) { return it.ref; }

  into(it) { openDupes(this, it); }

  /** "· 12 sets · 918 MB+ extra", after the title: those shown. The button: "Trash exact extras · 702 MB",
   * of those; of those chosen, "Trash 5 extras · 420 MB" (how big the downloaded ones are), or "Unselect 5
   * extras" where none of them is downloaded. */
  summarize() {
    if (!this.shown) return;
    const sum = (copies) => copies.reduce((size, copy) => size + (copy.size || 0), 0);
    const { items } = this, query = nameQuery();
    if (this.sums?.items !== items || this.sums.query !== query) { // (once for all, however many are ticked)
      const shown = this.found();
      const extra = [...extras(shown).values()];
      const said = [plural(shown.length, "set"), extraOf(sum(extra), extra.some((copy) => copy.size == null))];
      this.sums = { items, query, said, exact: going(shown, true) };
    }
    put("#sets-summary", items.length ? this.sums.said.filter(Boolean).map((part) => `· ${part}`).join(" ") : "");
    const picked = this.picked();
    const files = (picked.length ? going(picked) : this.sums.exact).map(({ copy }) => copy);
    const here = files.filter((copy) => copy.ref.path != null);
    const size = sum(here);
    const trash = `<i class="bi bi-trash3" aria-hidden="true"></i> Trash`;
    const does = !picked.length ? `${trash} exact extras`
      : !files.length ? `${trash} extras`
      : `${here.length ? trash : "Unselect"} ${plural(files.length, "extra")}`;
    put("#sets-trash", this.busy ? `<span class="spinner-border spinner-border-sm" aria-hidden="true"></span> ${this.busy.done.toLocaleString()} of ${this.busy.all.toLocaleString()}`
      : `${does}${size ? ` · ${bytes(size)}` : ""}`);
    $("#sets-trash").disabled = Boolean(this.busy) || !files.length;
    put("#sets-count", picked.length ? `${plural(picked.length, "set")}<span class="word"> selected</span>` : ""); // (the button counts files)
  }

  // --- cleared --------------------------------------------------------------------------------------

  /** What the button does: of the sets chosen, or of those shown. */
  clean() {
    const picked = this.picked();
    return this.remove(picked.length ? picked : this.found(), !picked.length);
  }

  /** What's extra of some sets, gone: a part at a time, the button saying how many have (they're thousands,
   * maybe, the first time). */
  async remove(sets, exact = false) {
    const goes = going(sets, exact);
    if (!goes.length || this.busy) return;
    const answer = { entries: [], unchosen: [], failed: [] };
    try {
      await inParts(goes, AT_ONCE, async (part, done) => {
        this.busy = { done, all: goes.length };
        this.summarize();
        const gone = await api("/dupes/sets/trash", { method: "POST", body: { sets: told(part) } });
        for (const [key, all] of Object.entries(answer)) all.push(...(gone[key] || []));
      });
      this.chosen.clear();
    } catch (e) {
      toast(e.message); // (those gone so far are, and come back by Undo)
    }
    this.busy = null;
    this.update();
    this.again();
    sayGone(goes.map(({ copy }) => copy), answer);
  }
}

$("#open-dupes").insertAdjacentHTML("afterbegin", ICON);
$("#open-dupes").addEventListener("click", () => openWindow(new Sets()));

/** How many sets of copies there are, on the navbar's button for them (short, as Tasks' count): as the
 * server says, in the state it sends first, then as that changes. */
on("sets", () => {
  const badge = $("#dupes-count");
  const button = badge.closest("button");
  badge.textContent = compact(state.sets);
  badge.classList.toggle("d-none", !state.sets);
  button.title = state.sets ? `Duplicates (${state.sets.toLocaleString()})` : "Duplicates";
  button.setAttribute("aria-label", button.title);
});
$("#sets-trash").addEventListener("click", () => current.clean());
