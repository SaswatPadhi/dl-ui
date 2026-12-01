// Choosing which files of a job to download: its listed files as a list or as a grid
// of pictures, in any order. Files already downloaded, the one a running job is on (with
// a bar of how far it is), and those the site no longer has can't be changed, and the
// downloaded and unavailable ones can be hidden; a running job can get a file next.

import { jobTitle, on, state } from "./state.js";
import { $, api, bytes, day, duration, esc, storage, toast } from "./util.js";

const FINISHED = new Set(["completed", "failed", "cancelled"]);
const modalEl = $("#files-modal");
const modal = new bootstrap.Modal(modalEl);
const list = $("#files-list");
const orderEl = $("#files-order");
let jobId = null;
let items = []; // {idx, key, name, size, duration, date, thumb, selected, done, gone}, by idx
let chosen = new Set(); // idx of the files to download, downloaded ones included
let shown = new Map(); // idx -> the markup shown for it, to redraw only what changed
let view = storage.get("dlui.files.view", "list");
let order = storage.get("dlui.files.order", "listed"); // e.g. "name", or "-size": largest first
// Whether downloaded files, and those the site no longer has, are shown: for every job's files.
const show = { done: $("#files-show-done"), gone: $("#files-show-gone") };

const job = () => state.jobs.get(jobId);
/** Whether the running job is on this file now. */
const busy = (it) => job()?.status === "running" && (job().stats?.downloading || []).includes(it.key);

/** Open the dialog. A job's files are listed if they aren't yet; the job carries on
 * meanwhile, and a finished one stays finished until files it lacks are chosen. */
export async function openFiles(id) {
  const target = state.jobs.get(id);
  if (!target) return;
  jobId = id;
  items = [];
  list.replaceChildren(); // no files of the last job meanwhile
  filter();
  summarize();
  heading(target);
  $("#files-filter").value = "";
  modal.show();
  let { listing } = target;
  try {
    if (!["ready", "listing"].includes(listing?.state)) {
      ({ listing } = await api(`/jobs/${id}/list`, { method: "POST" }));
    }
  } catch (e) {
    toast(e.message);
  }
  load(listing);
}

async function load(listing = job()?.listing) {
  if (listing?.state !== "ready") {
    items = [];
    list.className = "";
    list.innerHTML = `<div class="p-3 small ${listing?.state === "error" ? "text-danger-emphasis" : "text-body-secondary"}">${
      listing?.state === "error" ? esc(listing.error)
      : listing ? '<span class="spinner-border spinner-border-sm"></span> Listing files…'
      : "This job's files can't be listed."}</div>`;
    filter();
    summarize();
    return;
  }
  const id = jobId;
  let fresh;
  try {
    fresh = await api(`/jobs/${id}/items`);
  } catch (e) {
    toast(e.message);
    return;
  }
  if (id !== jobId) return; // the dialog moved on to another job meanwhile
  const listed = fresh.length !== items.length; // a new listing: start from its choice
  items = fresh;
  if (listed) {
    // A finished job starts from what it has: choosing more re-opens it.
    const finished = FINISHED.has(job()?.status);
    chosen = new Set(items.filter((it) => it.done || (it.selected && !finished && !it.gone)).map((it) => it.idx));
    render();
  } else {
    update(); // sizes found, files downloaded: in place, keeping what is chosen
  }
}

/** Draw every file, in the chosen order. */
function render() {
  list.className = view === "grid" ? "files-grid" : "list-group list-group-flush";
  shown = new Map(sorted().map((it) => [it.idx, draw(it)]));
  list.innerHTML = [...shown.values()].join("");
  for (const opt of orderEl.options) {
    const key = opt.value.replace("-", "");
    opt.hidden = key !== "listed" && !items.some((it) => it[key] != null); // nothing to sort by
  }
  filter();
  summarize();
}

/** Redraw the files that changed, where they are. */
function update() {
  for (const it of items) {
    if (it.done || busy(it)) chosen.add(it.idx);
    else if (it.gone) chosen.delete(it.idx);
    const html = draw(it);
    if (shown.get(it.idx) === html) continue;
    shown.set(it.idx, html);
    const tmp = document.createElement("template");
    tmp.innerHTML = html;
    list.querySelector(`[data-idx="${it.idx}"]`)?.replaceWith(tmp.content);
  }
  filter();
  summarize();
}

function sorted() {
  const key = order.replace("-", "");
  if (key === "listed") return items;
  const dir = order.startsWith("-") ? -1 : 1;
  return [...items].sort((a, b) => {
    const x = a[key], y = b[key];
    if (x == null || y == null) return (x == null) - (y == null) || a.idx - b.idx; // unknown last
    const diff = key === "name" ? x.localeCompare(y, undefined, { numeric: true }) : (x > y) - (x < y);
    return dir * diff || a.idx - b.idx;
  });
}

/** How far the running job is with a file: 0 to 1, or null if that isn't known. */
function progressOf(it) {
  const s = job()?.stats || {};
  const size = s.file_size || it.size;
  return size && s.file_bytes != null ? Math.min(s.file_bytes / size, 1) : null;
}

/** The bar of a file being downloaded: how far it is, or stripes while that isn't known. */
function bar(it) {
  const p = progressOf(it);
  return p == null
    ? '<span class="progress file-progress"><span class="progress-bar progress-bar-striped progress-bar-animated w-100"></span></span>'
    : `<span class="progress file-progress" title="${Math.floor(100 * p)}%"><span class="progress-bar" style="width:${(100 * p).toFixed(1)}%"></span></span>`;
}

/** Move the bars of the files being downloaded along, in place. */
function tick() {
  for (const it of items.filter(busy)) {
    const el = list.querySelector(`[data-idx="${it.idx}"] .file-progress`);
    if (!el) continue;
    const p = progressOf(it);
    if ((p == null) !== el.firstElementChild.classList.contains("progress-bar-striped")) {
      el.outerHTML = bar(it); // known now, or no longer
    } else if (p != null) {
      el.firstElementChild.style.width = `${(100 * p).toFixed(1)}%`;
      el.title = `${Math.floor(100 * p)}%`;
    }
  }
}

function draw(it) {
  const now = busy(it);
  const box = (cls = "") => `<input class="form-check-input ${cls}" type="checkbox"
    ${chosen.has(it.idx) || now ? "checked" : ""} ${it.done || now || it.gone ? "disabled" : ""}>`;
  const next = job()?.status === "running" && !it.done && !now && !it.gone
    ? '<button type="button" class="btn btn-sm now" data-now title="Download now" aria-label="Download now"><i class="bi bi-lightning-charge-fill"></i></button>'
    : "";
  const cls = it.done ? " done" : now ? " busy" : it.gone ? " gone" : "";
  if (view === "grid") {
    return `<label class="file-tile${cls}" data-idx="${it.idx}" title="${esc(it.gone ? `${it.name}: ${it.gone}` : it.name)}">
      <span class="pic">${it.thumb
        ? `<img src="api/jobs/${jobId}/items/${it.idx}/thumb?v=${it.thumb}" alt="" loading="lazy">`
        : `<i class="bi ${it.duration ? "bi-film" : "bi-file-earmark"}"></i>`}</span>
      ${box()}${next}${now ? bar(it) : ""}
      <span class="name text-truncate">${esc(it.name)}</span>
      <span class="meta text-body-secondary text-truncate">${meta(it)}</span>
    </label>`;
  }
  return `<label class="list-group-item d-flex gap-2 align-items-start file-row${cls}" data-idx="${it.idx}">
      ${box("mt-1 flex-shrink-0")}
      <span class="min-w-0 flex-grow-1">
        <span class="d-block text-truncate" title="${esc(it.name)}">${esc(it.name)}</span>
        <span class="d-flex align-items-center gap-2 meta text-body-secondary"><span>${meta(it)}</span>${now ? bar(it) : ""}</span>
      </span>${next}
    </label>`;
}

/** "4:12 · 12.3 MB · Nov 2, 2026 · downloaded"; tiles leave out the date. A file being
 * downloaded has a bar after it instead. */
function meta(it) {
  const grid = view === "grid";
  const parts = [duration(it.duration), bytes(it.size), grid ? "" : day(it.date)].filter(Boolean).map(esc);
  const [mark, label, tone] = it.done ? ['<i class="bi bi-check-circle-fill text-success"></i>', "downloaded", "text-success"]
    : it.gone ? ['<i class="bi bi-slash-circle"></i>', `unavailable: ${esc(it.gone)}`, ""] : [];
  if (!mark) return parts.join(" · ");
  if (grid) return `${mark} ${parts.join(" · ")}`;
  return [...parts, `<span class="${tone}">${mark} ${label}</span>`].join(" · ");
}

/** "37 of 120 chosen · 1.2 GB · 2 unavailable", counting downloaded files as chosen. */
function summarize() {
  const picked = items.filter((it) => chosen.has(it.idx));
  const size = picked.reduce((sum, it) => sum + (it.size || 0), 0);
  const gone = items.filter((it) => it.gone).length;
  $("#files-summary").textContent = items.length
    ? [`${picked.length} of ${items.length} chosen`, size && bytes(size), gone && `${gone} unavailable`,
      job()?.listing?.looking_up && "finding sizes…"].filter(Boolean).join(" · ")
    : "";
  $("#files-save").disabled = $("#files-go").disabled = !items.length;
  const status = job()?.status;
  $("#files-go").classList.toggle("d-none", status !== "paused" && !FINISHED.has(status)); // others run anyway
}

function filter() {
  const query = $("#files-filter").value.trim().toLowerCase();
  let visible = 0;
  for (const el of list.querySelectorAll("[data-idx]")) {
    const it = items[el.dataset.idx];
    const hidden = (query && !it.name.toLowerCase().includes(query))
      || (it.done && !show.done.checked) || (it.gone && !show.gone.checked);
    el.classList.toggle("d-none", hidden);
    visible += !hidden;
  }
  $("#files-none").classList.toggle("d-none", !items.length || visible > 0);
}

function showView() {
  for (const btn of modalEl.querySelectorAll("[data-view]")) {
    btn.classList.toggle("active", btn.dataset.view === view);
    btn.setAttribute("aria-pressed", btn.dataset.view === view);
  }
  orderEl.value = order;
}

async function save(andGo) {
  try {
    const selected = [...chosen].filter((idx) => !items[idx].done);
    const saved = await api(`/jobs/${jobId}/items`, { method: "PUT", body: { selected } });
    if (andGo && saved.status === "paused") await api(`/jobs/${jobId}/resume`, { method: "POST" });
    modal.hide();
  } catch (e) {
    toast(e.message);
  }
}

/** A running job gets this file next, then carries on with the others. */
async function downloadNow(idx) {
  try {
    await api(`/jobs/${jobId}/items/${idx}/now`, { method: "POST" });
    chosen.add(idx);
    update();
  } catch (e) {
    toast(e.message);
  }
}

list.addEventListener("change", (ev) => {
  const idx = Number(ev.target.closest("[data-idx]").dataset.idx);
  if (ev.target.checked) chosen.add(idx);
  else chosen.delete(idx);
  summarize();
});
list.addEventListener("click", (ev) => {
  if (!ev.target.closest("[data-now]")) return;
  ev.preventDefault();
  downloadNow(Number(ev.target.closest("[data-idx]").dataset.idx));
});
list.addEventListener("dblclick", (ev) => {
  const el = ev.target.closest("[data-idx]");
  if (el?.querySelector("[data-now]")) downloadNow(Number(el.dataset.idx));
});
// A picture that can't be had: a plain icon instead.
list.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image"></i>';
}, true);
$("#files-filter").addEventListener("input", filter);
for (const [kind, box] of Object.entries(show)) {
  box.checked = storage.get(`dlui.files.show-${kind}`, true);
  box.addEventListener("change", () => {
    storage.set(`dlui.files.show-${kind}`, box.checked);
    filter();
  });
}
modalEl.querySelector('[aria-label="Select"]').addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-select]");
  if (!btn) return;
  const all = btn.dataset.select === "all";
  for (const el of list.querySelectorAll("[data-idx]:not(.d-none)")) {
    const box = el.querySelector("input");
    if (box.disabled) continue;
    if (all) chosen.add(Number(el.dataset.idx));
    else chosen.delete(Number(el.dataset.idx));
    box.checked = all;
  }
  summarize();
});
modalEl.querySelector('[aria-label="View"]').addEventListener("click", (ev) => {
  const next = ev.target.closest("[data-view]")?.dataset.view;
  if (!next || next === view) return;
  view = next;
  storage.set("dlui.files.view", view);
  showView();
  if (items.length) render();
});
orderEl.addEventListener("change", () => {
  order = orderEl.value;
  storage.set("dlui.files.order", order);
  if (items.length) render();
});
$("#files-save").addEventListener("click", () => save(false));
$("#files-go").addEventListener("click", () => save(true));
modalEl.addEventListener("hidden.bs.modal", () => { jobId = null; });
showView();

function heading(job) {
  const link = $("#files-title a");
  link.href = job.url;
  link.firstChild.textContent = `${jobTitle(job)} `;
  $("#files-site").textContent = job.site || "";
}

// Follow the job: its files once listed, sizes as they are found, and while it runs,
// the files it has downloaded and the one it is on.
on("job", ({ job: changed, prev }) => {
  if (changed.id !== jobId) return;
  heading(changed); // e.g. titled by its listing
  const [now, before] = [changed.stats || {}, prev?.stats || {}];
  if (JSON.stringify(changed.listing) !== JSON.stringify(prev?.listing)) load();
  else if (changed.status !== prev?.status
    || JSON.stringify(now.downloading) !== JSON.stringify(before.downloading)) update();
  else if (now.file_bytes !== before.file_bytes || now.file_size !== before.file_size) tick();
});
