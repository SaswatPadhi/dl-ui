// A plugin learned from a download that was done by hand (its card's Review plugin): its host's plugin as it would
// be, to be looked through before it's used (GET /api/jobs/{id}/plugin). Each part says where it's from. Of a
// plugin that's there already, the lines added are marked, and those far from them folded. Its Recording tab has all
// that was done, to say what each was if it was taken for something else (recording.js). Merge saves it, Edit opens the
// plugin editor with it, Ignore forgets it; HAR downloads what it was learned from.

import { ask } from "./ask.js";
import { opened, still } from "./back.js";
import { loadPrism, openPlugins, rowsOf } from "./plugins.js";
import { drawParts } from "./recording.js";
import { closes } from "./sheet.js";
import { on, state, toolBadge } from "./state.js";
import { Tried } from "./tried.js";
import { $, api, esc, toast } from "./util.js";

const sheet = $("#review-sheet");
const tabs = $("#review-tabs");
const code = $("#review-code");
const parts = $("#review-parts");
const tried = new Tried($("#review-tried"), again);
const AROUND = 2; // lines shown around those added
const FEW = 3; // lines that aren't worth folding
const ICONS = {
  link: "bi-link-45deg", file: "bi-link-45deg", captcha: "bi-puzzle-fill", counted: "bi-hourglass-split",
  pressed: "bi-hand-index-thumb-fill", closed: "bi-hand-index-thumb-fill", said: "bi-hand-index-thumb-fill",
  wait: "bi-stopwatch", limit: "bi-hourglass-split", gone: "bi-file-earmark-x", refused: "bi-gem", // (of one that works)
  pages: "bi-link-45deg", alone: "bi-puzzle-fill", no_resume: "bi-exclamation-triangle-fill",
};

let job = null; // whose plugin it is
let made = null; // and that, as dl-ui sent it
let asks = 0; // how many times one was asked for: an earlier one's answer that comes later is dropped

/** Get it, or with what one of its recording's parts is said to be (``said``: {part, tag}): false if another's
 * been asked for since, or it was closed. */
async function load(id, said = null) {
  const mine = ++asks;
  const now = await api(`/jobs/${id}/plugin`, said ? { method: "PUT", body: said } : {});
  if (mine !== asks) return false;
  [job, made] = [id, now];
  return true;
}

/** The same, with one of its host's recordings less (deleted here): nothing if it's closed by now. */
async function again() {
  try {
    if (job && await load(job)) draw();
  } catch (e) {
    toast(e);
  }
}

export async function openReview(id) {
  const here = still();
  try {
    if (!await load(id)) return;
  } catch (e) {
    return toast(e);
  }
  if (!sheet.open && !here()) {
    [job, made] = [null, null];
    return;
  }
  $("#review-recording").href = `api/jobs/${encodeURIComponent(id)}/recording`;
  draw();
  show("plugin");
  if (!sheet.open) {
    sheet.showModal();
    opened(sheet);
  }
  for (const body of [code.parentElement, parts]) body.scrollTop = 0;
  loadPrism().then(drawText, () => {}); // (without it, plain)
}

function draw() {
  if (!made) return;
  $("#review-title").innerHTML = `${made.improves ? "Improve" : "Review"} Plugin ${toolBadge("filehost")} · ${esc(made.plugin.replace(/\.json$/, ""))}`;
  $("#review-new").hidden = !made.new;
  tabs.hidden = !made.parts.length;
  drawText();
  drawParts(parts, made, job);
  tried.show(made.saved, made.check);
}

function drawText() {
  if (!made) return;
  const text = made.text.trimEnd(), grammar = window.Prism?.languages?.json;
  const colored = (json) => rowsOf(grammar ? window.Prism.highlight(json, grammar, "json") : esc(json));
  const rows = colored(text);
  const notes = new Map(made.notes.map((note) => [note.line, note])), added = new Set(made.added);
  const near = (n) => made.new || made.added.some((line) => Math.abs(line - n) <= AROUND);
  let html = "", far = []; // (the lines not near any that's added, till one is)
  const fold = () => {
    if (far.length <= FEW) html += far.join("");
    else {
      html += `<button type="button" class="fold"><i class="bi bi-arrows-expand" aria-hidden="true"></i> ${
        far.length} unchanged lines</button><div hidden>${far.join("")}</div>`; // (its white space is shown)
    }
    far = [];
  };
  rows.forEach((row, i) => {
    const n = i + 1, note = notes.get(n), mark = added.has(n) ? " added" : "";
    const said = note ? `<div class="note${mark}"><i class="bi ${ICONS[note.about] ?? ""}" aria-hidden="true"></i><span>${esc(note.text)}</span></div>` : "";
    const was = made.removed[n]; // (the lines that this one, and those added after it, take the place of)
    const gone = was ? colored(was).map((line) => `<div class="code-line removed" data-n="">${line}</div>`).join("") : "";
    const line = `${gone}${said}<div class="code-line${mark}" data-n="${n}">${row}</div>`;
    if (!near(n)) return far.push(line);
    fold();
    html += line;
    return undefined;
  });
  fold();
  code.innerHTML = html;
}

code.addEventListener("click", (ev) => {
  const button = ev.target.closest(".fold");
  if (!button) return;
  button.nextElementSibling.hidden = false;
  button.remove();
});

// --- its recording ----------------------------------------------------------------------------------------

/** Show one of the tabs: "plugin" or "parts". */
function show(tab) {
  for (const button of tabs.children) {
    button.setAttribute("aria-selected", button.dataset.tab === tab);
    $(`#review-${button.dataset.tab}`).hidden = button.dataset.tab !== tab;
  }
}
tabs.addEventListener("click", (ev) => { if (ev.target.dataset.tab) show(ev.target.dataset.tab); });

const toStop = () => parts.querySelector(".wrong")?.scrollIntoView({ block: "nearest" });
$("#review-tried").addEventListener("click", (ev) => {
  if (!ev.target.closest("[data-own]") || !made.parts.length) return;
  show("parts");
  toStop();
});

parts.addEventListener("click", async (ev) => {
  const tag = ev.target.closest("[data-tag]")?.dataset.tag;
  if (!tag) return;
  const { id } = ev.target.closest(".part").dataset;
  try {
    if (!await load(job, { part: Number(id), tag })) return;
  } catch (e) {
    return toast(e);
  }
  draw();
  parts.querySelector(`[data-id="${id}"] .tag`)?.focus({ preventScroll: true });
  toStop();
});
// (the ticks fade by themselves: they don't again, as the tab's come back to)
parts.addEventListener("animationend", (ev) => { if (ev.target.matches(".tick")) ev.target.remove(); });

// --- what becomes of it ----------------------------------------------------------------------------------

/** Save it as it was looked through; one that has changed since is shown as it is now. */
$("#review-merge").addEventListener("click", async () => {
  const id = job;
  try {
    await api(`/jobs/${id}/plugin`, { method: "POST", body: { text: made.text } });
    if (id === job) sheet.close(); // (else it's closed already, and may show another's)
  } catch (e) {
    toast(e);
    if (e.status === 409 && id === job) await openReview(id);
  }
});

$("#review-ignore").addEventListener("click", async () => {
  const id = job;
  const question = made.improves ? "Ignore these improvements? They will not be suggested again." : "Ignore this plugin? Its recording will also be deleted.";
  if (!await ask(question, { ok: "Ignore", danger: true })) return;
  try {
    await api(`/jobs/${id}/plugin`, { method: "DELETE" });
    if (id === job) sheet.close();
  } catch (e) {
    toast(e);
  }
});

$("#review-edit").addEventListener("click", () => {
  const [id, { plugin: path, text }] = [job, made];
  sheet.close();
  const saved = () => api(`/jobs/${id}/plugin?merged=true`, { method: "DELETE" }).catch(toast); // (as edited)
  openPlugins(state.tools.find((tool) => tool.id === "filehost"), { path, text, saved });
});

closes(sheet);
sheet.addEventListener("close", () => {
  asks++;
  [job, made] = [null, null];
});
on("job", ({ job: now }) => { if (now.id === job && !now.learned) sheet.close(); }); // (merged elsewhere, say)
on("job_removed", (id) => { if (id === job) sheet.close(); });
