// Choosing which files of a job to download: its listed files, with checkboxes.
// Files already downloaded stay checked and can't be changed.

import { on, state } from "./state.js";
import { $, api, bytes, day, duration, esc, toast } from "./util.js";

const modalEl = $("#files-modal");
const modal = new bootstrap.Modal(modalEl);
let jobId = null;
let items = []; // {idx, name, size, duration, date, selected, done}

const boxes = () => [...document.querySelectorAll("#files-list input[data-idx]")];

export function openFiles(id) {
  jobId = id;
  const job = state.jobs.get(id);
  $("#files-title").textContent = job?.title || job?.url || id;
  $("#files-filter").value = "";
  // Paused jobs resume after saving; finished ones are retried for the remaining files.
  $("#files-go").textContent = job?.status === "paused" ? "Save and resume" : "Save and retry";
  $("#files-go").classList.toggle("d-none", !["paused", "completed", "failed", "cancelled"].includes(job?.status));
  modal.show();
  load();
}

async function load() {
  const listing = state.jobs.get(jobId)?.listing;
  if (listing?.state !== "ready") {
    items = [];
    $("#files-list").innerHTML = listing?.state === "error"
      ? `<div class="p-3 text-danger-emphasis small">${esc(listing.error)}</div>`
      : `<div class="p-3 text-body-secondary small"><span class="spinner-border spinner-border-sm"></span> Listing files…</div>`;
    summarize();
    return;
  }
  try {
    items = await api(`/jobs/${jobId}/items`);
  } catch (e) {
    toast(e.message);
    return;
  }
  $("#files-list").innerHTML = items.map((it) => {
    const meta = [duration(it.duration), bytes(it.size), day(it.date)].filter(Boolean);
    if (it.done) meta.push('<span class="text-success"><i class="bi bi-check-circle-fill"></i> downloaded</span>');
    return `<label class="list-group-item d-flex gap-2 align-items-start file-row${it.done ? " done" : ""}">
      <input class="form-check-input mt-1 flex-shrink-0" type="checkbox" data-idx="${it.idx}"
        ${it.selected || it.done ? "checked" : ""} ${it.done ? "disabled" : ""}>
      <span class="min-w-0 flex-grow-1">
        <span class="d-block text-truncate" title="${esc(it.name)}">${esc(it.name)}</span>
        <span class="d-block meta text-body-secondary">${meta.map((m) => (m.startsWith("<") ? m : esc(m))).join(" · ")}</span>
      </span>
    </label>`;
  }).join("");
  summarize();
}

/** "37 of 120 chosen · 1.2 GB", counting downloaded files as chosen. */
function summarize() {
  const chosen = boxes().filter((b) => b.checked).map((b) => items[b.dataset.idx]);
  const size = chosen.reduce((sum, it) => sum + (it.size || 0), 0);
  $("#files-summary").textContent = items.length
    ? `${chosen.length} of ${items.length} chosen${size ? ` · ${bytes(size)}` : ""}` : "";
  $("#files-save").disabled = $("#files-go").disabled = !items.length;
}

async function save(andGo) {
  const job = state.jobs.get(jobId);
  try {
    const selected = boxes().filter((b) => b.checked && !b.disabled).map((b) => Number(b.dataset.idx));
    await api(`/jobs/${jobId}/items`, { method: "PUT", body: { selected } });
    if (andGo) await api(`/jobs/${jobId}/${job.status === "paused" ? "resume" : "retry"}`, { method: "POST" });
    modal.hide();
  } catch (e) {
    toast(e.message);
  }
}

$("#files-list").addEventListener("change", summarize);
$("#files-filter").addEventListener("input", (ev) => {
  const query = ev.target.value.trim().toLowerCase();
  for (const row of document.querySelectorAll("#files-list .file-row")) {
    row.classList.toggle("d-none", Boolean(query) && !row.textContent.toLowerCase().includes(query));
  }
});
modalEl.querySelector('[aria-label="Select"]').addEventListener("click", (ev) => {
  const all = ev.target.dataset.select === "all";
  for (const box of boxes()) {
    if (!box.disabled && !box.closest(".file-row").classList.contains("d-none")) box.checked = all;
  }
  summarize();
});
$("#files-save").addEventListener("click", () => save(false));
$("#files-go").addEventListener("click", () => save(true));
modalEl.addEventListener("hidden.bs.modal", () => { jobId = null; });

// Load the list as soon as it is ready, if the dialog is waiting for it.
on("job", ({ job, prev }) => {
  if (job.id === jobId && job.listing?.state !== prev?.listing?.state) load();
});
