// The download folder, looked through: a folder at a time, its folders first, then its files, with
// the way back up above them (each folder on the way a tap away; Backspace or Alt+↑, one up). A file
// tapped is shown as the file picker's are, in the viewer, with the folder's other files, as shown,
// before and after it. Opened again, it's at the folder it was at last, as it was ordered.

import { $, api, bytes, day, esc, storage, toast } from "./util.js";
import { openViewer } from "./viewer.js";

const modal = $("#explorer-modal");
const list = $("#explorer-list");
const trail = $("#explorer-path");
const filterEl = $("#explorer-filter");
const sortEl = $("#explorer-sort");
const refresh = $("#explorer-refresh");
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
let entries = []; // the folder's, as listed
let shown = []; // as shown: those the filter leaves, in order
let asked = 0; // the folder asked for last: an answer for an earlier one that comes later is old

const parentOf = (rel) => rel.slice(0, Math.max(0, rel.lastIndexOf("/")));
const join = (folder, name) => (folder ? `${folder}/${name}` : name);
/** A file's address in the API: each name on its way encoded. */
const address = (rel) => `/files/${rel.split("/").map(encodeURIComponent).join("/")}`;
const count = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;

/** List a folder (the one shown, again, by default); one that's gone, the folder it was in. */
async function go(to = path) {
  const ask = ++asked;
  refresh.disabled = true;
  try {
    const answer = await api(`/files?path=${encodeURIComponent(to)}`);
    if (ask !== asked) return;
    const moved = answer.path !== path;
    path = answer.path;
    entries = answer.entries;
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

function row(entry, i) {
  const icon = entry.folder ? "bi-folder-fill explorer-folder" : ICONS[entry.kind] || "bi-file-earmark";
  const about = [entry.folder ? "" : bytes(entry.size), day(entry.modified)].filter(Boolean).join(" · ");
  return `<button type="button" class="list-group-item list-group-item-action explorer-row" data-at="${i}">
    <i class="bi ${icon}" aria-hidden="true"></i>
    <span class="explorer-text"><span class="explorer-name">${esc(entry.name)}</span><span
      class="explorer-about">${about}</span></span>${entry.folder ? '<i class="bi bi-chevron-right" aria-hidden="true"></i>' : ""}</button>`;
}

function render() {
  const names = path ? path.split("/") : [];
  const way = [["", "Downloads"], ...names.map((name, i) => [names.slice(0, i + 1).join("/"), name])];
  trail.innerHTML = way.map(([to, name], i) => (i === way.length - 1
    ? `<li class="breadcrumb-item active" aria-current="page">${esc(name)}</li>`
    : `<li class="breadcrumb-item"><button type="button" class="btn btn-link" data-to="${esc(to)}">${esc(name)}</button></li>`)).join("");
  const needle = filterEl.value.trim().toLocaleLowerCase();
  shown = entries.filter((entry) => entry.name.toLocaleLowerCase().includes(needle)).sort(compare);
  list.innerHTML = shown.map(row).join("");
  const none = $("#explorer-none");
  none.textContent = entries.length ? "No names match." : "This folder is empty.";
  none.classList.toggle("d-none", shown.length > 0);
  const folders = shown.filter((entry) => entry.folder).length;
  const files = shown.length - folders;
  const size = shown.reduce((sum, entry) => sum + (entry.size || 0), 0);
  $("#explorer-sum").textContent = [folders && count(folders, "folder"),
    files && `${count(files, "file")}, ${bytes(size)}`].filter(Boolean).join(" · ");
  for (const btn of sortEl.children) {
    const key = btn.dataset.sort;
    const value = key === order.replace("-", "") ? order : START[key];
    btn.classList.toggle("active", value === order);
    btn.setAttribute("aria-pressed", value === order);
    btn.lastElementChild.className = `bi bi-caret-${value.startsWith("-") ? "down" : "up"}-fill`;
    btn.title = TITLES[value];
  }
}

/** Show a file, with the others shown in the folder before and after it; closed, the file shown last
 * has the focus here. */
function view(entry) {
  const files = shown.filter((it) => !it.folder).map((it) => ({ name: it.name, src: address(join(path, it.name)) }));
  openViewer(files, Math.max(0, files.findIndex((it) => it.name === entry.name)), (last) => {
    const i = shown.findIndex((it) => !it.folder && it.name === last.name);
    list.querySelector(`[data-at="${i}"]`)?.focus();
  });
}

list.addEventListener("click", (ev) => {
  const entry = shown[ev.target.closest("[data-at]")?.dataset.at];
  if (entry?.folder) go(join(path, entry.name));
  else if (entry) view(entry);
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
refresh.addEventListener("click", () => go());
modal.addEventListener("show.bs.modal", () => go());
modal.addEventListener("keydown", (ev) => {
  if (!path || ev.target === filterEl || ev.ctrlKey || ev.metaKey) return;
  if (ev.key === "Backspace" || (ev.altKey && ev.key === "ArrowUp")) {
    ev.preventDefault();
    go(parentOf(path));
  }
});
