// The download folder, looked through: a folder at a time, its folders first, then its files, with
// the way back up above them (each folder on the way a tap away; Backspace or Alt+↑, one up). A file
// tapped is shown as the file picker's are, in the viewer, with the folder's other files, as shown,
// before and after it. Opened again, it's at the folder it was at last, as it was ordered. 🗑 on a file
// or folder (or Delete) moves it to the trash, and Undo puts it back. The trash (🗑 above, with how
// much is in it) is listed as a folder is, the last deleted first: each thing to put back where it
// was, or delete for good; and it can be emptied.

import { ask } from "./ask.js";
import { on, state } from "./state.js";
import { $, api, bytes, day, deletes, esc, storage, toast } from "./util.js";
import { openViewer } from "./viewer.js";

const modal = $("#explorer-modal");
const list = $("#explorer-list");
const trail = $("#explorer-path");
const filterEl = $("#explorer-filter");
const sortEl = $("#explorer-sort");
const refresh = $("#explorer-refresh");
const binBtn = $("#explorer-trash");
const emptyBtn = $("#explorer-empty");
const ICONS = {
  image: "bi-file-earmark-image", video: "bi-file-earmark-play", audio: "bi-file-earmark-music",
  pdf: "bi-file-earmark-pdf", page: "bi-filetype-html", text: "bi-file-earmark-text",
};
const START = { name: "name", size: "-size", modified: "-modified" };
const TITLES = {
  name: "Name, A to Z", "-name": "Name, Z to A", size: "Smallest first", "-size": "Largest first",
  modified: "Oldest first", "-modified": "Newest first",
};

let path = storage.get("dlui.explorer.path", ""); // the folder shown, as the server names it ("": the top)
let order = storage.get("dlui.explorer.order", "name");
if (!TITLES[order]) order = "name";
let binned = false; // the trash is shown, rather than a folder
let entries = []; // the folder's (or the trash's), as listed
let shown = []; // as shown: those the filter leaves, in order
let asked = 0; // the folder asked for last: an answer for an earlier one that comes later is old

const parentOf = (rel) => rel.slice(0, Math.max(0, rel.lastIndexOf("/")));
const join = (folder, name) => (folder ? `${folder}/${name}` : name);
/** A file's address in the API: each name on its way encoded. */
const address = (rel) => `/files/${rel.split("/").map(encodeURIComponent).join("/")}`;
const count = (n, one) => `${n.toLocaleString()} ${one}${n === 1 ? "" : "s"}`;
const iconOf = (entry) => (entry.folder ? "bi-folder-fill explorer-folder" : ICONS[entry.kind] || "bi-file-earmark");

/** List a folder (the one shown, again, by default); one that's gone, the folder it was in. */
async function go(to = path) {
  const ask = ++asked;
  refresh.disabled = true;
  try {
    const answer = await api(`/files?path=${encodeURIComponent(to)}`);
    if (ask !== asked) return;
    const moved = answer.path !== path || binned;
    [path, entries, binned] = [answer.path, answer.entries, false];
    storage.set("dlui.explorer.path", path);
    if (moved) filterEl.value = ""; // (a filter is for the folder it was typed in)
    render();
    if (moved) modal.querySelector(".modal-body").scrollTop = 0;
  } catch (e) {
    if (ask !== asked) return;
    if (e.status === 404 && to) return go(parentOf(to));
    toast(e.message);
  } finally {
    if (ask === asked) refresh.disabled = false;
  }
}

/** List what's in the trash (its date: when each was deleted). */
async function openBin() {
  const ask = ++asked;
  refresh.disabled = true;
  try {
    const answer = await api("/trash");
    if (ask !== asked) return;
    const moved = !binned;
    entries = answer.entries.map((entry) => ({ ...entry, modified: entry.deleted_at }));
    binned = true;
    if (moved) filterEl.value = "";
    render();
    if (moved) modal.querySelector(".modal-body").scrollTop = 0;
  } catch (e) {
    if (ask === asked) toast(e.message);
  } finally {
    if (ask === asked) refresh.disabled = false;
  }
}

/** What's shown, listed again. */
const again = () => (binned ? openBin() : go());

function compare(a, b) {
  if (Boolean(a.folder) !== Boolean(b.folder)) return a.folder ? -1 : 1; // folders first
  const key = order.replace("-", "");
  const dir = order.startsWith("-") ? -1 : 1;
  const byName = a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" });
  if (key === "name") return dir * byName;
  const x = a[key], y = b[key];
  if (x == null || y == null) return (x == null) - (y == null) || byName; // (a folder has no size)
  return dir * ((x > y) - (x < y)) || byName;
}

const sizeOf = (entry) => (entry.size == null ? ""
  : entry.folder ? `${count(entry.files, "file")}, ${bytes(entry.size)}` : bytes(entry.size));

function row(entry, i) {
  const about = [entry.folder ? "" : bytes(entry.size), day(entry.modified)].filter(Boolean).join(" · ");
  return `<div class="list-group-item list-group-item-action explorer-row" data-at="${i}">
    <button type="button" class="explorer-open" data-open><i class="bi ${iconOf(entry)}" aria-hidden="true"></i>
      <span class="explorer-text"><span class="explorer-name">${esc(entry.name)}</span><span
        class="explorer-about">${esc(about)}</span></span>${entry.folder ? '<i class="bi bi-chevron-right" aria-hidden="true"></i>' : ""}</button>
    <button type="button" class="btn explorer-act explorer-act-delete" data-delete title="Move to the trash"
      aria-label="Move ${esc(entry.name)} to the trash"><i class="bi bi-trash3"></i></button></div>`;
}

/** Something in the trash: where it was, how big it is (once counted), when it was deleted. */
function binRow(entry, i) {
  const about = [`from ${parentOf(entry.path) || "Downloads"}`, sizeOf(entry), `deleted ${day(entry.deleted_at)}`];
  return `<div class="list-group-item explorer-row" data-at="${i}">
    <span class="explorer-open"><i class="bi ${iconOf(entry)}" aria-hidden="true"></i>
      <span class="explorer-text"><span class="explorer-name">${esc(entry.name)}</span><span
        class="explorer-about">${esc(about.filter(Boolean).join(" · "))}</span></span></span>
    <button type="button" class="btn explorer-act" data-restore title="Put back"
      aria-label="Put ${esc(entry.name)} back"><i class="bi bi-arrow-counterclockwise"></i></button>
    <button type="button" class="btn explorer-act explorer-act-delete" data-forever title="Delete for good"
      aria-label="Delete ${esc(entry.name)} for good"><i class="bi bi-x-lg"></i></button></div>`;
}

function render() {
  // (what had the focus keeps it, where it's still there: the list is drawn anew as things change)
  const focus = document.activeElement?.closest("#explorer-list [data-at]");
  const [at, which] = focus ? [focus.dataset.at, [...focus.querySelectorAll("button")].indexOf(document.activeElement)] : [];
  const names = path ? path.split("/") : [];
  const way = binned ? [[path, "Downloads"], [null, "Trash"]]
    : [["", "Downloads"], ...names.map((name, i) => [names.slice(0, i + 1).join("/"), name])];
  trail.innerHTML = way.map(([to, name], i) => (i === way.length - 1
    ? `<li class="breadcrumb-item active" aria-current="page">${esc(name)}</li>`
    : `<li class="breadcrumb-item"><button type="button" class="btn btn-link" data-to="${esc(to)}">${esc(name)}</button></li>`)).join("");
  $("#explorer-title").innerHTML = binned ? '<i class="bi bi-trash3"></i> Trash' : '<i class="bi bi-folder2-open"></i> Downloads';
  binBtn.classList.toggle("active", binned);
  binBtn.setAttribute("aria-pressed", binned);
  const needle = filterEl.value.trim().toLocaleLowerCase();
  shown = entries.filter((entry) => entry.name.toLocaleLowerCase().includes(needle)).sort(compare);
  list.innerHTML = shown.map(binned ? binRow : row).join("");
  if (focus) list.querySelector(`[data-at="${Math.min(at, shown.length - 1)}"]`)?.querySelectorAll("button")[which]?.focus();
  const none = $("#explorer-none");
  none.textContent = entries.length ? "No names match." : binned ? "The trash is empty." : "This folder is empty.";
  none.classList.toggle("d-none", shown.length > 0);
  const folders = shown.filter((entry) => entry.folder).length;
  const files = shown.length - folders;
  const size = shown.reduce((sum, entry) => sum + (entry.size || 0), 0);
  // In the trash: how long things stay there (as the server keeps them)
  const kept = entries[0] && Math.round((Date.parse(entries[0].expires_at) - Date.parse(entries[0].deleted_at)) / 864e5);
  $("#explorer-sum").textContent = binned
    ? [shown.length && `${count(shown.length, "item")}, ${bytes(size)}`, kept && `each deleted for good after ${count(kept, "day")}`].filter(Boolean).join(" · ")
    : [folders && count(folders, "folder"), files && `${count(files, "file")}, ${bytes(size)}`].filter(Boolean).join(" · ");
  emptyBtn.classList.toggle("d-none", !binned || !entries.length);
  for (const btn of sortEl.children) {
    const key = btn.dataset.sort;
    const value = key === order.replace("-", "") ? order : START[key];
    btn.classList.toggle("active", value === order);
    btn.setAttribute("aria-pressed", value === order);
    btn.lastElementChild.className = `bi bi-caret-${value.startsWith("-") ? "down" : "up"}-fill`;
    btn.title = TITLES[value];
  }
}

/** The trash's button: how many things are in it. */
function showBin() {
  const { count: n = 0, size = 0 } = state.trash || {};
  binBtn.querySelector(".explorer-bin-count").textContent = n ? n.toLocaleString() : "";
  binBtn.title = n ? `Trash: ${count(n, "item")}${size ? `, ${bytes(size)}` : ""}` : "Trash: empty";
  binBtn.setAttribute("aria-label", binBtn.title);
}

/** Show a file, with the others shown in the folder before and after it; closed, the file shown last
 * has the focus here. One moved to the trash there is gone from here too. */
function view(entry) {
  const files = shown.filter((it) => !it.folder).map((it) => ({ name: it.name, src: address(join(path, it.name)) }));
  openViewer(files, Math.max(0, files.findIndex((it) => it.name === entry.name)), (last) => {
    const i = shown.findIndex((it) => !it.folder && it.name === last.name);
    list.querySelector(`[data-at="${i}"] [data-open]`)?.focus();
  }, () => !binned && go());
}

/** A file or folder of the one shown, moved to the trash; Undo puts it back. */
async function trash(entry) {
  const [rel, folder] = [join(path, entry.name), path];
  let binnedEntry;
  try {
    binnedEntry = await api(address(rel), { method: "DELETE" });
  } catch (e) {
    toast(e.message);
    return;
  }
  if (!binned && path === folder) {
    entries = entries.filter((it) => it.name !== entry.name);
    render();
  }
  toast(`${entry.name}: moved to the trash`, "dark", { label: "Undo", run: async () => {
    try {
      await api(`/trash/${binnedEntry.id}/restore`, { method: "POST" });
    } catch (e) {
      toast(e.message);
    }
    again();
  } });
}

/** Something in the trash, put back where it was (beside what's there now, named anew, if need
 * be); Show goes to it. */
async function putBack(entry) {
  let back;
  try {
    back = await api(`/trash/${entry.id}/restore`, { method: "POST" });
  } catch (e) {
    toast(e.message);
    return openBin();
  }
  entries = entries.filter((it) => it.id !== entry.id);
  render();
  const named = back.path.split("/").pop();
  toast(`${entry.name}: put back${named !== entry.name ? `, as ${named}` : ""}`, "success",
    { label: "Show", run: () => go(parentOf(back.path)) });
}

/** Something in the trash, deleted for good, once that's confirmed. */
async function forget(entry) {
  if (!await ask(`Delete ${entry.name} for good? It can't be put back.`, { ok: "Delete", danger: true })) return;
  try {
    await api(`/trash/${entry.id}`, { method: "DELETE" });
  } catch (e) {
    toast(e.message);
  }
  openBin();
}

list.addEventListener("click", (ev) => {
  const entry = shown[ev.target.closest("[data-at]")?.dataset.at];
  if (!entry) return;
  if (ev.target.closest("[data-delete]")) trash(entry);
  else if (ev.target.closest("[data-restore]")) putBack(entry);
  else if (ev.target.closest("[data-forever]")) forget(entry);
  else if (binned || !ev.target.closest("[data-open]")) return;
  else if (entry.folder) go(join(path, entry.name));
  else view(entry);
});
trail.addEventListener("click", (ev) => {
  const to = ev.target.closest("[data-to]")?.dataset.to;
  if (to != null) go(to);
});
filterEl.addEventListener("input", render);
sortEl.addEventListener("click", (ev) => {
  const key = ev.target.closest("[data-sort]")?.dataset.sort;
  if (!key) return;
  if (key !== order.replace("-", "")) order = START[key];
  else order = order.startsWith("-") ? key : `-${key}`; // the other way round
  storage.set("dlui.explorer.order", order);
  render();
});
refresh.addEventListener("click", again);
binBtn.addEventListener("click", () => (binned ? go() : openBin()));
emptyBtn.addEventListener("click", async () => {
  const size = entries.reduce((sum, entry) => sum + (entry.size || 0), 0);
  const what = `${count(entries.length, "item")}${size ? `, ${bytes(size)}` : ""}`;
  if (!await ask(`Delete everything in the trash for good (${what})? None of it can be put back.`,
    { ok: "Empty trash", danger: true })) return;
  emptyBtn.disabled = true;
  try {
    await api("/trash", { method: "DELETE" });
  } catch (e) {
    toast(e.message);
  }
  emptyBtn.disabled = false;
  openBin();
});
modal.addEventListener("show.bs.modal", () => go());
modal.addEventListener("keydown", (ev) => {
  if (ev.target === filterEl) return;
  const entry = shown[ev.target.closest?.("#explorer-list [data-at]")?.dataset.at];
  if (entry && deletes(ev)) { // what has the focus: to the trash, or (in it) deleted for good
    ev.preventDefault();
    if (!ev.repeat) (binned ? forget : trash)(entry);
    return;
  }
  if (ev.ctrlKey || ev.metaKey || !(ev.key === "Backspace" || (ev.altKey && ev.key === "ArrowUp"))) return;
  if (!binned && !path) return;
  ev.preventDefault();
  go(binned ? path : parentOf(path)); // (from the trash: back to the folder)
});
// Things put in the trash, or taken out of it, from anywhere (another device, the file picker): what's
// shown, listed again.
on("trash", () => {
  showBin();
  if (modal.classList.contains("show")) again();
});
showBin();
