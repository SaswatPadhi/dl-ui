// Log viewer modal; refreshes every 2 s while the job is active.

import { ACTIVE, jobTitle, state } from "./state.js";
import { $, api, toast } from "./util.js";

const modalEl = $("#log-modal");
const modal = new bootstrap.Modal(modalEl);
let current = null;
let timer = null;

export function openLog(id) {
  current = id;
  const job = state.jobs.get(id);
  $("#log-title").textContent = job ? jobTitle(job) : id;
  $("#log-site").textContent = job?.site || "";
  $("#log-text").textContent = "Loading…";
  modal.show();
  refresh(true);
}

async function refresh(scrollToEnd) {
  const id = current;
  if (!id) return;
  const body = $("#log-text").parentElement;
  try {
    const text = await api(`/jobs/${id}/log?tail=2000`);
    if (id !== current) return;
    const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
    $("#log-text").textContent = text.trim() ? text.replace(/^\n+/, "") : "(no output yet)";
    if (scrollToEnd || atEnd) body.scrollTop = body.scrollHeight;
  } catch (e) {
    $("#log-text").textContent = e.message;
  }
  const job = state.jobs.get(id);
  const live = Boolean(job && ACTIVE.has(job.status));
  $("#log-live").textContent = live ? "Live: refreshing every 2 s" : "";
  clearTimeout(timer);
  if (live) timer = setTimeout(() => refresh(false), 2000);
}

modalEl.addEventListener("hidden.bs.modal", () => {
  current = null;
  clearTimeout(timer);
});

$("#log-copy").addEventListener("click", async () => {
  const text = $("#log-text").textContent;
  try {
    await navigator.clipboard.writeText(text);
    toast("Log copied", "success");
  } catch {
    const range = document.createRange();
    range.selectNodeContents($("#log-text"));
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    toast("Log selected; copy it with Ctrl+C", "secondary");
  }
});
