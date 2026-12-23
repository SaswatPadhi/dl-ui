// A download's own options, and its log, from its card (its tool's chip): a sheet with its tool's
// options (as it was added with them, or saved since; none if dl-ui no longer has its tool), and how
// often its files are listed again by themselves, for new ones (never, at first: so many hours apart,
// after everything else), saved together; Refresh lists them again now; Log, its log (the sheet closed,
// nothing saved). Closed otherwise (✕, Cancel, Esc, a tap beside it, back), nothing changes. On a phone,
// it comes up from the bottom, the queue still in view above it.

import { opened } from "./back.js";
import { openLog } from "./log.js";
import { optionControls, valueOf } from "./options.js";
import { redraw, tapBesideCloses } from "./sheet.js";
import { jobTitle, on, state, toolBadge, UNTITLED } from "./state.js";
import { $, api, format, toast } from "./util.js";

const EVERY = [0, 6, 12, 24, 168]; // hours: never, every 6 or 12 hours, every day, every week
const sheet = $("#job-sheet");
let own = null; // {id, tool, vals, was, hours, files}: the job's options as they're being changed (tool: null, gone)
let asking = false; // looking for new files, until the server answers: then as the job says

/** Closed as it is (signed out, say): nothing saved. */
export const closeOptions = () => sheet.open && sheet.close();

/** Open a job's sheet: its options (its tool's, if dl-ui has it still), and its log. */
export function openOptions(id) {
  const job = state.jobs.get(id);
  if (!job) return;
  if (own) closed(); // (closed just now, but its close event not in yet: done with first)
  const tool = state.tools.find((t) => t.id === job.tool) || null;
  const vals = Object.fromEntries((tool?.options || []).map((o) => [o.key, job.options?.[o.key] ?? o.default]));
  const hours = job.refresh_hours || 0;
  own = { id, tool, vals, was: JSON.stringify(vals), hours, files: Boolean(tool?.can_list && !tool.one_file) };
  $("#job-sheet-title").textContent = job.title || UNTITLED;
  $("#job-sheet-title").title = jobTitle(job);
  $("#job-sheet-tool").innerHTML = toolBadge(job.tool);
  const every = [...new Set([...EVERY, hours])].sort((a, b) => a - b);
  $("#job-every").innerHTML = every.map((n) => `<option value="${n}"${n === hours ? " selected" : ""}>${
    n ? sentence(often(n)) : "Never"}</option>`).join("");
  draw();
  newFiles(job);
  $("#job-sheet-save").disabled = true;
  sheet.showModal();
  opened(sheet);
}

/** The options as they're being changed (which of them show may change with them); none, its tool gone. */
const draw = () => redraw($("#job-sheet-options"), own.tool ? optionControls(own.tool, own.vals, "own")
  : '<span class="small text-body-secondary">No options: dl-ui doesn\'t have this tool now</span>');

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
  own.vals[key] = valueOf(ev.target);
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
$("#job-sheet-log").addEventListener("click", () => {
  const { id } = own;
  sheet.close(""); // (as Cancel: nothing saved)
  openLog(id);
});
tapBesideCloses(sheet);

/** As it's closed: saved, if Save closed it and anything's changed. */
async function closed() {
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
}
// A close event comes after the closing, as a task of its own: one that comes as the sheet is open
// again (opened that soon by a script, say) was dealt with as it opened.
sheet.addEventListener("close", () => { if (!sheet.open) closed(); });
on("job", ({ job }) => { if (own?.id === job.id) newFiles(job); }); // (as its files are listed again)
on("job_removed", (id) => { if (own?.id === id) sheet.close(); }); // (as it is: nothing saved)
