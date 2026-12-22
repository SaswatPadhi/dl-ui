// A download's own options, from its card (right of its folder): a sheet with its tool's options (as it
// was added with them, or saved since), and how often its files are listed again by themselves, for new
// ones (never, at first: so many hours apart, after everything else), saved together; Refresh lists them
// again now. Closed otherwise (✕, Cancel, Esc, a tap beside it, back), nothing changes. On a phone, it
// comes up from the bottom, the queue still in view above it.

import { opened } from "./back.js";
import { optionControls } from "./form.js";
import { jobTitle, on, state, toolBadge, UNTITLED } from "./state.js";
import { $, api, format, toast } from "./util.js";

const EVERY = [0, 6, 12, 24, 168]; // hours: never, every 6 or 12 hours, every day, every week
const sheet = $("#job-sheet");
let own = null; // {id, tool, vals, was, hours, files}: the job's options as they're being changed
let asking = false; // looking for new files, until the server answers: then as the job says

/** Closed as it is (signed out, say): nothing saved. */
export const closeOptions = () => sheet.open && sheet.close();

/** Open a job's options (its tool's, if dl-ui has it still). */
export function openOptions(id) {
  const job = state.jobs.get(id);
  const tool = state.tools.find((t) => t.id === job?.tool);
  if (!tool) return;
  const vals = Object.fromEntries(tool.options.map((o) => [o.key, job.options?.[o.key] ?? o.default]));
  const hours = job.refresh_hours || 0;
  own = { id, tool, vals, was: JSON.stringify(vals), hours, files: tool.can_list && !tool.one_file };
  $("#job-sheet-title").textContent = job.title || UNTITLED;
  $("#job-sheet-title").title = jobTitle(job);
  $("#job-sheet-tool").innerHTML = toolBadge(tool.id);
  const every = [...new Set([...EVERY, hours])].sort((a, b) => a - b);
  $("#job-every").innerHTML = every.map((n) => `<option value="${n}"${n === hours ? " selected" : ""}>${
    n ? sentence(often(n)) : "Never"}</option>`).join("");
  draw();
  newFiles(job);
  $("#job-sheet-save").disabled = true;
  sheet.showModal();
  opened(sheet);
}

/** The options as they're being changed (which of them show may change with them), the focus where it
 * was (a field's caret too). */
function draw() {
  const at = sheet.contains(document.activeElement) ? document.activeElement : null;
  const caret = at?.type === "text" ? [at.selectionStart, at.selectionEnd] : null;
  $("#job-sheet-options").innerHTML = optionControls(own.tool, own.vals, "own");
  const el = at?.id && $("#job-sheet-options").querySelector(`#${CSS.escape(at.id)}`);
  if (el) {
    el.focus({ preventScroll: true });
    if (caret) el.setSelectionRange(...caret);
  }
}

/** Saving: once anything's changed. */
const changed = () => JSON.stringify(own.vals) !== own.was || Number($("#job-every").value) !== own.hours;

/** How its files are listed again: when they last were (or that they are), and Refresh, a spinner while
 * they are; none for a job of one file (nothing new to look for). */
function newFiles(job) {
  $("#job-sheet-new").classList.toggle("d-none", !own.files);
  const listing = job.listing || {};
  $("#job-synced").textContent = listing.refreshing ? "Syncing…" : `Synced: ${listing.listed_at ? stamp(listing.listed_at) : "not yet"}`;
  $("#job-refresh").disabled = !own.files || asking || Boolean(listing.refreshing) || listing.state === "listing";
}

/** How often, in words: "every 6 hours", "every day", "every 2 weeks". */
function often(hours) {
  const [n, unit] = hours % 168 === 0 ? [hours / 168, "week"] : hours % 24 === 0 ? [hours / 24, "day"]
    : hours >= 1 ? [hours, "hour"] : [Math.max(1, Math.round(hours * 60)), "minute"];
  return n === 1 ? `every ${unit}` : `every ${n} ${unit}s`;
}
const sentence = (text) => text.replace(/^e/, "E");

/** When, as a time if it's today ("4:19 PM"), else with its day ("Dec 12, 4:19 PM"; its year too, if it
 * isn't this one's). */
function stamp(iso) {
  const at = new Date(iso);
  const today = new Date();
  const time = format(at, { hour: "numeric", minute: "2-digit" });
  if (at.toDateString() === today.toDateString()) return time;
  const year = at.getFullYear() === today.getFullYear() ? {} : { year: "numeric" };
  return `${format(at, { month: "short", day: "numeric", ...year })}, ${time}`;
}

$("#job-sheet-options").addEventListener("input", (ev) => {
  const { key, type } = ev.target.dataset;
  if (!own || !key) return;
  own.vals[key] = type === "bool" ? ev.target.checked : ev.target.value;
  if (type !== "text") draw();
  $("#job-sheet-save").disabled = !changed();
});
$("#job-every").addEventListener("change", () => { $("#job-sheet-save").disabled = !changed(); });
$("#job-refresh").addEventListener("click", async () => {
  const { id } = own;
  asking = true;
  $("#job-refresh").disabled = true; // a spinner until its files are listed again
  try {
    await api(`/jobs/${id}/refresh`, { method: "POST" });
  } catch (e) {
    toast(e.message);
  }
  asking = false;
  const job = state.jobs.get(id);
  if (own?.id === id && job) newFiles(job); // (its updates may come after it)
});
// A tap beside it closes it, as Cancel does (one that began on it doesn't: a selection, say)
let downBeside = false;
sheet.addEventListener("pointerdown", (ev) => { downBeside = ev.target === sheet; });
sheet.addEventListener("click", (ev) => {
  if (ev.target === sheet && downBeside) sheet.close();
  downBeside = false;
});
sheet.addEventListener("close", async () => {
  const saving = own && sheet.returnValue === "save" && changed();
  const { id, vals } = own || {};
  const hours = Number($("#job-every").value);
  own = null;
  sheet.returnValue = "";
  if (!saving) return;
  try {
    await api(`/jobs/${id}`, { method: "PATCH", body: { options: vals, refresh_hours: hours } });
  } catch (e) {
    toast(e.message);
  }
});
on("job", ({ job }) => { if (own?.id === job.id) newFiles(job); }); // (as its files are listed again)
on("job_removed", (id) => { if (own?.id === id) sheet.close(); }); // (as it is: nothing saved)
