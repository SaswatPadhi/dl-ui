// A download's own options, and its log, from its card (its tool's chip): a sheet with its tool's
// options (its own, and the rest as the tool's config files have them; none if dl-ui no longer has its tool), and how
// often its files are listed again by themselves, for new ones (never, at first: so many hours apart,
// after everything else), saved together; when they last were, and a button that lists them again now;
// Job log, its log (the sheet closed, nothing saved). Closed otherwise (✕, Cancel, Esc, a tap beside
// it, back), nothing changes. On a phone, it comes up from the bottom, the queue still in view above it.

import { opened } from "./back.js";
import { openLog } from "./log.js";
import { MASK, optionControls, take } from "./options.js";
import { closes, redraw } from "./sheet.js";
import { configured, jobTitle, on, state, toolBadge, UNTITLED } from "./state.js";
import { $, api, stamp, toast } from "./util.js";

const EVERY = [0, 6, 12, 24, 168]; // hours: never, every 6 or 12 hours, every day, every week
const sheet = $("#job-sheet");
let own = null; // {id, url, tool, vals, defaults, was, hours, files}: the job's options as they're being changed (tool: null, gone)
const asking = new Set(); // jobs whose new files are being looked for, until the server answers: then as each says

/** Closed as it is (signed out, say): nothing saved. */
export const closeOptions = () => sheet.open && sheet.close();

/** Open a job's sheet: its options (its tool's, if dl-ui has it still), and its log. */
export function openOptions(id) {
  const job = state.jobs.get(id);
  if (!job) return;
  if (own) closed(); // (closed just now, but its close event not in yet: done with first)
  const tool = state.tools.find((t) => t.id === job.tool) || null;
  const defaults = tool ? configured(tool, job.proxy_id) : {};
  const vals = { ...defaults, ...(tool && job.options) };
  const hours = job.refresh_hours || 0;
  own = { id, url: job.url, tool, vals, defaults, was: JSON.stringify(vals), hours, files: Boolean(tool?.can_list && !tool.one_file) };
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
const draw = () => redraw($("#job-sheet-options"), own.tool ? optionControls(own.tool, own.vals, "own", [own.url], own.defaults)
  : '<span class="small text-body-secondary">No options: this tool is no longer available</span>');

/** Saving: once anything's changed. */
const changed = () => JSON.stringify(own.vals) !== own.was || Number($("#job-every").value) !== own.hours;

/** Its new files: when they were last looked for ("Checked 4:19 PM"), or that they are being (its
 * button a spinner meanwhile); none for a job of one file (nothing new to look for). */
function newFiles(job) {
  $("#job-sheet-new").classList.toggle("d-none", !own.files);
  const listing = job.listing || {};
  const looking = Boolean(listing.refreshing) || listing.state === "listing";
  $("#job-synced").textContent = looking ? "Checking…" : listing.listed_at ? `Checked ${stamp(listing.listed_at)}` : "Not checked yet";
  $("#job-refresh").disabled = !own.files || asking.has(own.id) || looking;
}

/** How often, in words: "every 6 hours", "every day", "every 2 weeks". */
function often(hours) {
  const [n, unit] = hours % 168 === 0 ? [hours / 168, "week"] : hours % 24 === 0 ? [hours / 24, "day"]
    : hours >= 1 ? [hours, "hour"] : [Math.max(1, Math.round(hours * 60)), "minute"];
  return n === 1 ? `every ${unit}` : `every ${n} ${unit}s`;
}
const sentence = (text) => text.replace(/^e/, "E");

// A password it has, shown as its mask, is changed whole: for another one, or none. It's selected, for
// what's typed to replace it; Safari types beside it all the same, so its dots are then taken off. (Were
// it emptied first, Safari would lose the first letter typed; were its dots only taken off after, a word
// that a phone's keyboard composes could have its first letter twice.)
const masked = ({ classList, dataset }) => classList.contains("secret") && own?.vals[dataset.key] === MASK;
$("#job-sheet-options").addEventListener("beforeinput", (ev) => { if (masked(ev.target)) ev.target.select(); });
$("#job-sheet-options").addEventListener("input", (ev) => {
  const { key, type } = ev.target.dataset;
  if (!own || !key) return;
  if (masked(ev.target)) ev.target.value = ev.target.value.replaceAll(MASK[0], "");
  take(ev.target, own.vals, own.defaults);
  if (type !== "text") draw();
  $("#job-sheet-save").disabled = !changed();
});
$("#job-every").addEventListener("change", () => { $("#job-sheet-save").disabled = !changed(); });
$("#job-refresh").addEventListener("click", async () => {
  const { id } = own;
  asking.add(id);
  $("#job-refresh").disabled = true; // a spinner until its files are listed again
  try {
    await api(`/jobs/${id}/refresh`, { method: "POST" });
  } catch (e) {
    toast(e);
  }
  asking.delete(id);
  const job = state.jobs.get(id);
  if (own?.id === id && job) newFiles(job); // (its updates may come after it)
});
$("#job-sheet-log").addEventListener("click", () => {
  const { id } = own;
  sheet.close(""); // (as Cancel: nothing saved)
  openLog(id);
});
closes(sheet);

/** As it's closed: saved, if Save closed it and anything's changed. */
async function closed() {
  const saving = own && sheet.returnValue === "save" && changed();
  const { id, vals = {}, defaults } = own || {};
  const hours = Number($("#job-every").value);
  own = null;
  sheet.returnValue = "";
  if (!saving) return;
  try {
    const options = Object.fromEntries(Object.entries(vals).filter(([key, value]) => value !== defaults[key]));
    await api(`/jobs/${id}`, { method: "PATCH", body: { options, refresh_hours: hours } });
  } catch (e) {
    toast(e);
  }
}
// A close event comes after the closing, as a task of its own: one that comes as the sheet is open
// again (opened that soon by a script, say) was dealt with as it opened.
sheet.addEventListener("close", () => { if (!sheet.open) closed(); });
on("job", ({ job }) => { if (own?.id === job.id) newFiles(job); }); // (as its files are listed again)
on("job_removed", (id) => { if (own?.id === id) sheet.close(); }); // (as it is: nothing saved)
