// A plugin learned from a download that was done by hand (its card's Review plugin): its host's plugin as it would
// be, to be looked through before it's used (GET /api/jobs/{id}/plugin). Each part says where it's from. Of a
// plugin that's there already, the lines added are marked, and those far from them folded. Merge saves it, Edit
// opens the plugin editor with it, Ignore forgets it; Recording downloads what it was learned from.

import { ask } from "./ask.js";
import { opened } from "./back.js";
import { loadPrism, openPlugins, rowsOf } from "./plugins.js";
import { closes } from "./sheet.js";
import { on, state } from "./state.js";
import { $, api, esc, toast } from "./util.js";

const sheet = $("#review-sheet");
const code = $("#review-code");
const AROUND = 2; // lines shown around those added
const FEW = 3; // lines that aren't worth folding
const ICONS = {
  link: "bi-link-45deg", file: "bi-link-45deg", captcha: "bi-puzzle-fill", counted: "bi-hourglass-split",
  pressed: "bi-hand-index-thumb-fill", closed: "bi-hand-index-thumb-fill", said: "bi-hand-index-thumb-fill",
};

let job = null; // whose plugin it is
let made = null; // and that, as dl-ui sent it

export async function openReview(id) {
  try {
    made = await api(`/jobs/${id}/plugin`);
  } catch (e) {
    return toast(e);
  }
  job = id;
  $("#review-plugin").textContent = made.plugin;
  $("#review-new").hidden = !made.new;
  $("#review-recording").href = `api/jobs/${encodeURIComponent(id)}/recording`;
  const left = $("#review-left");
  left.textContent = leftOut(made);
  left.hidden = !left.textContent;
  draw();
  if (!sheet.open) {
    sheet.showModal();
    opened(sheet);
  }
  code.parentElement.scrollTop = 0;
  loadPrism().then(draw, () => {}); // (without it, plain)
}

/** What of the download isn't in the plugin, as it did nothing for the file. */
function leftOut({ ads, nowhere }) {
  const presses = (n) => `${n.toLocaleString()} press${n === 1 ? "" : "es"}`;
  const all = [ads && `${presses(ads)} that only opened ads`, nowhere && `${ads ? nowhere.toLocaleString() : presses(nowhere)} that led nowhere`];
  return all.some(Boolean) ? `Left out: ${all.filter(Boolean).join(", ")}` : "";
}

function draw() {
  if (!made) return;
  const text = made.text.trimEnd(), grammar = window.Prism?.languages?.json;
  const rows = rowsOf(grammar ? window.Prism.highlight(text, grammar, "json") : esc(text));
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
    const line = `${said}<div class="code-line${mark}" data-n="${n}">${row}</div>`;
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

/** Save it as it was looked through; one that has changed since is shown as it is now. */
$("#review-merge").addEventListener("click", async () => {
  const id = job;
  try {
    await api(`/jobs/${id}/plugin`, { method: "POST", body: { text: made.text } });
    sheet.close();
  } catch (e) {
    toast(e);
    if (e.status === 409) await openReview(id);
  }
});

const forget = (id) => api(`/jobs/${id}/plugin`, { method: "DELETE" });

$("#review-ignore").addEventListener("click", async () => {
  const id = job;
  if (!await ask("Ignore this plugin? Its recording is deleted too.", { ok: "Ignore", danger: true })) return;
  try {
    await forget(id);
    sheet.close();
  } catch (e) {
    toast(e);
  }
});

$("#review-edit").addEventListener("click", () => {
  const [id, { plugin: path, text }] = [job, made];
  sheet.close();
  const saved = () => forget(id).catch(toast); // (it's in the plugin, as edited)
  openPlugins(state.tools.find((tool) => tool.id === "filehost"), { path, text, saved });
});

closes(sheet);
sheet.addEventListener("close", () => { [job, made] = [null, null]; });
on("job", ({ job: now }) => { if (now.id === job && !now.learned) sheet.close(); }); // (merged elsewhere, say)
on("job_removed", (id) => { if (id === job) sheet.close(); });
