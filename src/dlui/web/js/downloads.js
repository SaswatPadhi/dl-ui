// The download folder's files, in the file window (files.js), to choose what to delete: Delete moves
// what's chosen to the trash (Undo puts it back). Listed again every second while it's shown (a search's
// finds, every few: it looks through every folder below), by its tag: the server says whether it's as it
// was (304), and while it is, it's asked a little less often each time, up to every few seconds. Each
// folder has how big it is; pictures and clips are made as they come into view. Hidden items (a name
// that starts with ".") and the tools' partial files are shown only by their eyes (in every folder); a
// file still being written can't be chosen (Delete leaves it).
//
// An archive (a zip, a 7z, a RAR) opens as a folder, whose files are shown from inside it, nothing
// unpacked: looked through, searched and played as any other, but nothing in it can be chosen, as nothing
// in it can go. One with a password asks for it, once.

import {
  address, baseName, current, folderDepth, hollow, join, keyOf, modalEl, nameQuery, OPENS, openWindow, parentOf, plural, put, show, stepBack,
  stepIn, tiles, UNFOUND,
} from "./files.js";
import { FolderFiles, listedSize, numberOf, POLL, savedAt } from "./folderfiles.js";
import { Trash } from "./trash.js";
import { $, api, bytes, esc, failures, storage, toast, trashed } from "./util.js";

const POLL_MOST = 5000;
const POLL_SEARCH = 3000;
const PATH = "dlui.explorer.path"; // the folder it was at last
// Whether hidden items and the tools' partial files are shown: in every folder
const eyes = {
  hidden: storage.get("dlui.explorer.show-hidden", false),
  partial: storage.get("dlui.explorer.show-partial", false),
};
const EYES = { hidden: "hidden items", partial: "partial items" };
/** The eyes, as the server's asked for them ("&hidden=1"). */
const shownBy = () => Object.entries(eyes).filter(([, on]) => on).map(([kind]) => `&${kind}=1`).join("");

/** What an archive with a password asks for, in place of what's in it. In plain sight, as it's typed off
 * a page, mostly, and is no one's own. */
const LOCKED = hollow("bi-file-earmark-lock", '<span class="lock-said">This archive is password-protected</span>', `<form class="input-group input-group-sm unlock">
  <input class="form-control" type="text" name="password" placeholder="Password" aria-label="Password" autocomplete="off" autocapitalize="off"
    autocorrect="off" spellcheck="false" required><button class="btn btn-primary" type="submit">Open</button></form>`);

/** Of files and folders chosen (a search's, from all over), those not in a folder that's chosen too:
 * they go with it. */
function outermost(picked) {
  const folders = picked.filter((it) => it.folder).map((it) => `${it.rel}/`);
  return picked.filter((it) => !folders.some((folder) => it.rel.startsWith(folder)));
}

/** "1 folder, 2 files" */
const countOf = (files) => {
  const folders = files.filter((it) => it.folder).length;
  return [folders && plural(folders, "folder"), files.length - folders && plural(files.length - folders, "file")].filter(Boolean).join(", ");
};

class Downloads extends FolderFiles {
  going = null; // the folder being fetched, while navigating, so that rapid steps back don't repeat
  tag = null; // {of: "path\nsearch\neyes", etag}: its listing as last taken
  unchanged = 0; // the times in a row it was listed as it was
  counts = null; // how many there are, shown or not: {all, hidden, partial}, as the server says
  archive = null; // the archive it's in, if it is, as the server says: {path, locked, error, missing, more}

  /** ``here``: the folder shown ("": the top), as the server names it; ``job``, where it's opened at a job's:
   * {id, folder}; ``visit``: the job's files it was opened from, to look into an archive of theirs. Else
   * it's the one shown next time. */
  constructor(here, job = null, visit = null) {
    super();
    this.here = here;
    this.job = job;
    this.visit = visit;
  }

  get kind() { return "downloads"; }

  get prefs() { return "dlui.explorer"; }

  /** An archive opened from a job's files is shown as a list or a grid, with as many columns, as those
   * files are. */
  get viewPrefs() { return this.visit?.viewPrefs ?? this.prefs; }

  get orders() { return ["name", "size", "date", "saved", "matches"]; }

  get firstOrder() { return "name"; }

  get at() { return this.going ?? this.here; }

  get last() { return `${super.last}\n${nameQuery()}${shownBy()}`; } // (the server's asked for a search's finds)

  kept(part) { return { ...super.kept(part), counts: this.counts, archive: this.archive }; }

  recall(was) {
    this.counts = was.counts;
    this.inside(was.archive);
    super.recall(was);
  }

  /** In an archive now (or not, anymore): nothing to choose there, nor to delete; and what of it isn't
   * there. */
  inside(archive) {
    this.archive = archive ?? null;
    modalEl.classList.toggle("in-archive", Boolean(archive));
    modalEl.classList.toggle("locked", Boolean(archive?.locked));
    const { missing, more } = archive ?? {};
    const lacks = [missing && `${missing} is missing`, more && `Only the first ${more.toLocaleString()} files are listed`].filter(Boolean).join(" · ");
    $("#files-cut").classList.toggle("d-none", !lacks);
    put("#files-cut", lacks && `<i class="bi bi-exclamation-triangle" aria-hidden="true"></i> ${esc(lacks)}`);
  }

  leave() {
    super.leave();
    modalEl.classList.remove("in-archive", "locked");
  }

  /** A file being written, chosen while it wasn't: no longer. */
  take(fresh, how) {
    for (const it of fresh) if (it.writing) this.chosen.delete(it.idx);
    super.take(fresh, how);
  }

  /** The same folder, opened again. */
  anew() { return new Downloads(this.at, this.job, this.visit); }

  get whose() { return this.job?.id ?? ""; }

  /** (A job's: in its folder, or below it, as that's where it's opened again.) */
  keepSearch(text) {
    if (this.visit) return;
    const { folder } = this.job ?? {};
    if (!folder || `${this.at}/`.startsWith(`${folder}/`)) super.keepSearch(text);
  }

  pace() { return nameQuery() ? POLL_SEARCH : Math.min(POLL * 2 ** this.unchanged, POLL_MOST); }

  /** A folder (the one shown, again, by default; a search's finds, while there's one); one that's gone,
   * the folder it was in. */
  async list(to = this.at, { top = false, polled = false } = {}) {
    if (!this.shown) return;
    const ask = ++this.asks;
    const query = nameQuery();
    const late = () => !this.shown || ask !== this.asks;
    if (to !== this.here) this.going = to;
    const eyed = shownBy();
    const of = `${to}\n${query}\n${eyed}`;
    let answer;
    try {
      const since = polled && this.got && this.tag?.of === of ? this.tag.etag : null;
      const asked = await api(`/files?path=${encodeURIComponent(to)}${query ? `&search=${encodeURIComponent(query)}` : ""}${eyed}`,
        { since, withHeaders: true });
      if (late()) return;
      if (asked.body === null) { // (as it was)
        this.unchanged += 1;
        this.failing = false;
        return;
      }
      answer = asked.body;
      this.tag = { of: `${answer.path}\n${query}\n${eyed}`, etag: asked.headers.get("ETag") };
    } catch (e) {
      if (late()) return;
      if (e.status === 404 && to) {
        $("#files-filter").value = ""; // (a search is for the folder it was typed in)
        return this.list(parentOf(to), { top });
      }
      this.going = this.spot = null;
      if (!this.failing && !e.unreachable) toast(e);
      this.failing = true;
      return;
    }
    if (query !== nameQuery() || eyed !== shownBy()) return; // (another's typed, or an eye: on its way)
    this.unchanged = 0;
    this.counts = answer.counts;
    this.inside(answer.archive);
    this.going = null;
    const moved = answer.path !== this.here;
    this.here = answer.path;
    if (!this.job && !this.visit) { // (shown next time, with what's searched for there)
      storage.set(PATH, this.here);
      if (moved) this.keepSearch($("#files-filter").value);
    }
    stepBack(this.kind, this.here);
    if (moved) this.heading();
    this.take(answer.entries.map((e) => {
      const where = e.path || "";
      const rel = join(join(this.here, where), e.name);
      return { ...e, idx: numberOf(rel), rel, key: rel, where, date: e.modified };
    }), { moved, top, part: Boolean(query) });
  }

  moveTo(to) { return this.list(to); }

  /** Its finds listed, once typing stops a moment. */
  search() {
    clearTimeout(this.polling); // (it'd be listed by itself meanwhile, and not from its top)
    this.list(this.at, { top: true }).finally(() => this.poll());
  }

  pause() { return 300; }

  /** The trash, a step from here. */
  swap() {
    const files = this.anew();
    files.was = { query: $("#files-filter").value, spot: tiles.spot() };
    stepIn({ kind: this.kind, key: this.at, depth: folderDepth(this.at), back: () => show(files) });
    show(new Trash(files));
  }

  // --- drawn --------------------------------------------------------------------------------

  found() { return this.items; }

  none() {
    if (this.archive?.locked) return LOCKED;
    if (this.archive?.error) return hollow("bi-file-earmark-x", esc(this.archive.error));
    if (nameQuery()) return UNFOUND;
    if (this.counts?.all) { // (all of it hidden: how many, the eyes' button says)
      return hollow("bi-eye-slash", "No items to show", '<button type="button" class="btn btn-link btn-sm" data-show-everything>Show all</button>');
    }
    if (this.archive?.path === this.here) return hollow("bi-file-earmark-zip", "This archive is empty");
    return hollow("bi-folder2-open", this.here ? "This folder is empty" : "Downloads is empty");
  }

  /** Sizes and saved times, while folders' files are being counted. */
  coming(key) { return (key === "size" || key === "saved") && this.items.some((it) => it.folder && it.files == null); }

  get top() { return "Downloads"; }

  get whole() { return 1; } // (a host's name, say)

  root() {
    return this.here ? '<button type="button" class="root" data-to="" title="Downloads" aria-label="Downloads"><i class="bi bi-folder2-open"></i></button>'
      : '<span class="root-now"><i class="bi bi-folder2-open" aria-hidden="true"></i> Downloads</span>';
  }

  pathOf(folder) { return folder.rel; }

  picture({ rel, thumb, download: of }) { // (of a file being downloaded: its site's, as its download has it)
    return thumb && (of ? `api/jobs/${of.job}/items/${of.idx}/thumb?v=${thumb}` : `api/thumbs/${address(rel)}?v=${thumb}`);
  }

  clip(it, n) { return `api/clips/${n}/${address(it.rel)}?v=${it.preview}`; }

  src(it) { return `/files/${address(it.rel)}`; }

  /** A file as its copies are asked for (dupes.js): by its path. */
  copyOf(it) { return { path: it.rel }; }

  where(it) { return nameQuery() && it.where; }

  date(it) {
    if (keyOf(this.drawn) !== "saved") return super.date(it);
    return it.saved ? `Saved: ${savedAt(it.saved)}` : "";
  }

  // A file still being written (as its download says; of the tools' partial files, one of the same file's
  // too): no box to tick, Delete (nor the viewer's 🗑) leaves it

  marks(it) {
    if (it.later) return { cls: " later", keys: "" };
    return { ...(it.writing && { off: true }), ...(it.kind === "archive" && !this.archive && OPENS) };
  }

  mark(it) { return it.later ? ["bi-hourglass-split", "not downloaded yet", ""] : super.mark(it); }

  playable(it) { return !it.later && (it.kind !== "archive" || Boolean(this.archive)); }

  viewable(it) { return !it.folder && !it.up && !it.later && (it.kind !== "archive" || Boolean(this.archive)); }

  aboutOf(it) { return !it.later && !it.writing ? `/about/${address(it.rel)}` : null; }

  folderOf(it) { return join(this.here, it.where || "") || "Downloads"; }

  choosable(it) { return super.choosable(it) && !it.writing && !this.archive; }

  choosing(ev) { return !this.archive && super.choosing(ev); }

  flips(it) { return super.flips(it) && !it.writing && !this.archive; }

  pressable(it) { return super.pressable(it) && !it.writing && !this.archive; }

  deleting(it) { return this.archive || (it.writing && !this.chosen.size) ? null : super.deleting(it); }

  partial(it) { return Boolean(it.writing); }

  stays(it) { return Boolean(it.writing || this.archive); }

  /** "All 12 items · 1.2 GB", or "5 of 12 shown · 1.1 GB" (and its eye shut) while some are hidden, on
   * the eyes' button, each eye with how many are of its kind; "Delete 1 folder, 2 files · 1.1 GB" (what's
   * chosen). */
  summarize() {
    if (!this.shown) return;
    const shown = this.items.length;
    const all = this.counts?.all ?? shown;
    const hiding = shown < all;
    const btn = $("#downloads-shown");
    btn.firstElementChild.className = `bi bi-eye${hiding ? "-slash" : ""}`;
    const many = !all ? "0 items" : hiding ? `${shown.toLocaleString()} of ${all.toLocaleString()} shown`
      : all === 1 ? "1 item" : `All ${all.toLocaleString()} items`;
    btn.lastElementChild.textContent = this.got ? [many, listedSize(this.items)].filter(Boolean).join(" · ") : "";
    $("#downloads-show-all").disabled = !hiding;
    for (const kind of Object.keys(eyes)) $(`#downloads-${kind}-count`).textContent = all ? (this.counts?.[kind] ?? 0).toLocaleString() : "";
    const picked = outermost(this.picked());
    const size = picked.reduce((sum, it) => sum + (it.size || 0), 0);
    $("#files-delete").textContent = [`Delete ${countOf(picked)}`.trim(), size ? bytes(size) : ""].filter(Boolean).join(" · ");
    $("#files-delete").disabled = !picked.length;
  }

  /** Files and folders to the trash (those in a folder among them, with it); Undo puts them back. */
  async remove(files) {
    const picked = outermost(files);
    if (!picked.length) return;
    $("#files-delete").disabled = true;
    try {
      let answer;
      try {
        const body = { paths: picked.map((it) => it.rel), ...(eyes.partial && { partial: true }) }; // (leftovers too, then)
        answer = await api("/files/delete", { method: "POST", body });
      } catch (e) {
        toast(e);
        return;
      }
      failures(answer.failed.map(({ path, error }) => ({ name: baseName(path), error })));
      const { moved } = answer;
      if (moved.length) {
        trashed(moved.length === 1 ? moved[0].name : countOf(moved), async () => {
          try {
            await api("/trash/restore", { method: "POST", body: { ids: moved.map((entry) => entry.id) } });
          } catch (e) {
            toast(e);
          }
          if (current instanceof Downloads) current.list();
        });
      }
      const went = moved.map((entry) => entry.path);
      for (const it of files) { // (those in a folder that went, with it; and an archive's ID)
        if (!went.some((path) => it.rel === path || it.rel.startsWith(`${path}/`) || (it.rel.startsWith(`${path}_`) && it.rel.endsWith(".id")))) continue;
        this.chosen.delete(it.idx);
        this.known.delete(it.idx);
      }
      await this.list();
    } finally {
      this.summarize();
    }
  }
}

/** Open the download folder: at a job's (``job``: {id, folder}), if given, else at the folder it was at last. */
export function openDownloads(job = null) {
  openWindow(new Downloads(job?.folder ?? storage.get(PATH, ""), job));
}

/** An archive of a job's, looked into where it is in the download folder, a step from the job's files:
 * back, those again, as they were left. */
export async function openArchive(files, it) {
  let path;
  try {
    ({ path } = await api(`/jobs/${files.jobId}/items/${it.idx}/path`));
  } catch (e) {
    toast(e);
    return;
  }
  if (current !== files) return; // (another window's shown by now)
  files.was = { query: $("#files-filter").value, spot: tiles.spot(it.idx) };
  stepIn({ kind: files.kind, key: files.key(files.at), depth: files.depth(files.at), back: () => show(files) });
  const inside = new Downloads(path, null, files);
  inside.was = { query: "" }; // (what's searched for there is another's)
  show(inside);
}

/** Each eye: open while its items are shown, shut while they're hidden. */
function showEyes() {
  for (const [kind, on] of Object.entries(eyes)) {
    const eye = $(`#downloads-show-${kind}`);
    eye.setAttribute("aria-pressed", on);
    eye.firstElementChild.className = `bi bi-eye${on ? "" : "-slash"}`;
    eye.title = `${on ? "Hide" : "Show"} ${EYES[kind]}`;
  }
}
/** Items of some kinds shown, or hidden: the folder listed again so. */
function setShown(kinds, on) {
  for (const kind of kinds) {
    eyes[kind] = on;
    storage.set(`dlui.explorer.show-${kind}`, on);
  }
  showEyes();
  if (current instanceof Downloads) current.list();
}
showEyes();

$("#open-downloads").addEventListener("click", () => openDownloads());
$("#files-delete").addEventListener("click", () => current.remove(current.picked()));
for (const kind of Object.keys(eyes)) $(`#downloads-show-${kind}`).addEventListener("click", () => setShown([kind], !eyes[kind]));
$("#downloads-show-all").addEventListener("click", () => setShown(Object.keys(eyes), true));
$("#files-none").addEventListener("click", (ev) => {
  if (ev.target.closest("[data-show-everything]")) setShown(Object.keys(eyes), true);
});
// An archive's password, given: it's listed then, or it's the wrong one
$("#files-none").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const { password } = ev.target.elements;
  const { archive } = current;
  password.classList.remove("is-invalid");
  ev.submitter.disabled = true;
  try {
    await api("/files/unlock", { method: "POST", body: { path: archive.path, password: password.value } });
    if (current.archive === archive) await current.list();
  } catch (e) {
    if (e.status !== 403) return toast(e);
    ev.target.parentElement.querySelector(".lock-said").textContent = "Wrong password";
    password.classList.add("is-invalid");
    password.select();
  } finally {
    ev.submitter.disabled = false;
  }
});
$("#files-none").addEventListener("input", (ev) => ev.target.classList.remove("is-invalid"));
