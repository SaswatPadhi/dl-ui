// Choosing which files of a job to download: its listed files as a list, or as a
// grid of pictures. Files already downloaded stay checked and can't be changed.

import { on, state } from "./state.js";
import { $, api, bytes, day, duration, esc, storage, toast } from "./util.js";

const modalEl = $("#files-modal");
const modal = new bootstrap.Modal(modalEl);
const list = $("#files-list");
let jobId = null;
let items = []; // {idx, name, size, duration, date, thumb, selected, done}, by idx
let chosen = new Set(); // idx of the files to download, downloaded ones included
let view = storage.get("dlui.files.view", "list");

/** Open the dialog. Choosing files holds a job: a finished one re-opens as paused,
 * and one whose files aren't listed yet gets listed. */
export async function openFiles(id) {
  const job = state.jobs.get(id);
  if (!job) return;
  jobId = id;
  items = [];
  list.replaceChildren(); // no files of the last job meanwhile
  summarize();
  $("#files-title").textContent = job.title || job.url;
  $("#files-filter").value = "";
  const keep = job.status === "queued" && job.listing?.state === "ready"; // it runs as is
  $("#files-go").classList.toggle("d-none", keep);
  modal.show();
  let listing = job.listing;
  if (!keep && (job.status !== "paused" || !["ready", "listing"].includes(listing?.state))) {
    try {
      ({ listing } = await api(`/jobs/${id}/pause`, { method: "POST" }));
    } catch (e) {
      toast(e.message);
    }
  }
  load(listing);
}

async function load(listing = state.jobs.get(jobId)?.listing) {
  if (listing?.state !== "ready") {
    items = [];
    list.className = "";
    list.innerHTML = `<div class="p-3 small ${listing?.state === "error" ? "text-danger-emphasis" : "text-body-secondary"}">${
      listing?.state === "error" ? esc(listing.error)
      : listing ? '<span class="spinner-border spinner-border-sm"></span> Listing files…'
      : "This job's files can't be listed."}</div>`;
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
  const same = fresh.length === items.length && fresh.every((it, i) => it.done === items[i].done);
  items = fresh;
  if (same) {
    // Sizes found since: shown in place, keeping what is chosen.
    for (const it of items) {
      const el = list.querySelector(`[data-idx="${it.idx}"] .meta`);
      if (el) el.innerHTML = meta(it);
    }
  } else {
    chosen = new Set(items.filter((it) => it.selected || it.done).map((it) => it.idx));
    render();
  }
  summarize();
}

function render() {
  const grid = view === "grid";
  list.className = grid ? "files-grid" : "list-group list-group-flush";
  list.innerHTML = items.map(grid ? tile : row).join("");
  filter();
}

function showView() {
  for (const btn of modalEl.querySelectorAll("[data-view]")) {
    btn.classList.toggle("active", btn.dataset.view === view);
    btn.setAttribute("aria-pressed", btn.dataset.view === view);
  }
}

const box = (it, cls = "") => `<input class="form-check-input ${cls}" type="checkbox"
  ${chosen.has(it.idx) ? "checked" : ""} ${it.done ? "disabled" : ""}>`;

const row = (it) => `<label class="list-group-item d-flex gap-2 align-items-start file-row${it.done ? " done" : ""}" data-idx="${it.idx}">
    ${box(it, "mt-1 flex-shrink-0")}
    <span class="min-w-0 flex-grow-1">
      <span class="d-block text-truncate" title="${esc(it.name)}">${esc(it.name)}</span>
      <span class="d-block meta text-body-secondary">${meta(it)}</span>
    </span>
  </label>`;

const tile = (it) => `<label class="file-tile${it.done ? " done" : ""}" data-idx="${it.idx}" title="${esc(it.name)}">
    <span class="pic">${it.thumb
      ? `<img src="api/jobs/${jobId}/items/${it.idx}/thumb?v=${it.thumb}" alt="" loading="lazy">`
      : `<i class="bi ${it.duration ? "bi-film" : "bi-file-earmark"}"></i>`}</span>
    ${box(it)}
    <span class="name text-truncate">${esc(it.name)}</span>
    <span class="meta text-body-secondary text-truncate">${meta(it)}</span>
  </label>`;

/** "4:12 · 12.3 MB · Nov 2, 2026 · downloaded"; tiles leave out the date. */
function meta(it) {
  const grid = view === "grid";
  const parts = [duration(it.duration), bytes(it.size), grid ? "" : day(it.date)].filter(Boolean).map(esc);
  if (!it.done) return parts.join(" · ");
  if (grid) return `<i class="bi bi-check-circle-fill text-success" title="Downloaded"></i> ${parts.join(" · ")}`;
  return [...parts, '<span class="text-success"><i class="bi bi-check-circle-fill"></i> downloaded</span>'].join(" · ");
}

/** "37 of 120 chosen · 1.2 GB", counting downloaded files as chosen. */
function summarize() {
  const picked = items.filter((it) => chosen.has(it.idx));
  const size = picked.reduce((sum, it) => sum + (it.size || 0), 0);
  const job = state.jobs.get(jobId);
  const finding = job?.status === "paused" && job.listing?.state === "ready" && !job.listing.looked_up;
  $("#files-summary").textContent = items.length
    ? `${picked.length} of ${items.length} chosen${size ? ` · ${bytes(size)}` : ""}${finding ? " · finding sizes…" : ""}`
    : "";
  $("#files-save").disabled = $("#files-go").disabled = !items.length;
}

function filter() {
  const query = $("#files-filter").value.trim().toLowerCase();
  for (const el of list.querySelectorAll("[data-idx]")) {
    el.classList.toggle("d-none", Boolean(query) && !items[el.dataset.idx].name.toLowerCase().includes(query));
  }
}

async function save(andGo) {
  try {
    const selected = [...chosen].filter((idx) => !items[idx].done);
    await api(`/jobs/${jobId}/items`, { method: "PUT", body: { selected } });
    if (andGo) await api(`/jobs/${jobId}/resume`, { method: "POST" });
    modal.hide();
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
// A picture that can't be had: a plain icon instead.
list.addEventListener("error", (ev) => {
  if (ev.target.tagName === "IMG") ev.target.outerHTML = '<i class="bi bi-image"></i>';
}, true);
$("#files-filter").addEventListener("input", filter);
modalEl.querySelector('[aria-label="Select"]').addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-select]");
  if (!btn) return;
  const all = btn.dataset.select === "all";
  for (const el of list.querySelectorAll("[data-idx]:not(.d-none):not(.done)")) {
    if (all) chosen.add(Number(el.dataset.idx));
    else chosen.delete(Number(el.dataset.idx));
    el.querySelector("input").checked = all;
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
showView();
$("#files-save").addEventListener("click", () => save(false));
$("#files-go").addEventListener("click", () => save(true));
modalEl.addEventListener("hidden.bs.modal", () => { jobId = null; });

// Follow the listing: the files once listed, then their sizes as they are found.
on("job", ({ job, prev }) => {
  if (job.id === jobId && JSON.stringify(job.listing) !== JSON.stringify(prev?.listing)) load();
});
