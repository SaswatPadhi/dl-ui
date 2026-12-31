// Settings' Storage tab: what dl-ui keeps besides the downloads, a row for each kind: how much it takes, measured as
// the tab's opened (a slow disk takes a while), until when it's kept, and a button that deletes all of it. What goes
// after some days, or beyond some number, has that in its line, a menu to choose another (PUT /settings {keep}).

import { ask } from "./ask.js";
import { plural } from "./files.js";
import { refocus } from "./settings.js";
import { on, state } from "./state.js";
import { $, api, bytes, toast } from "./util.js";

// Each kind: its name, until when it's kept ("{}": the user's choice), and what's asked before it's purged ("{}": how
// much), if what's gone isn't made or fetched again. (Fingerprints would be made again at once: no Purge.)
const KINDS = {
  trash: ["Trash", "Deleted files, {}", "Empty the trash ({})? This cannot be undone."],
  partials: ["Removed downloads", "Partial files, {}", "Purge the partial files of removed downloads ({})? Added again, they start over."],
  thumbnails: ["Thumbnails", "Until file or download is gone"],
  clips: ["Preview clips", "Until file or download is gone"],
  ends: ["File ends", "Until the file is downloaded"],
  fingerprints: ["Fingerprints", "Until the file is gone"],
  logs: ["Logs", "Until the download is removed", "Purge the logs ({})? Running downloads keep theirs."],
  recordings: ["Recordings", "Last {} of each file host", "Purge the recordings ({})? Plugins are then checked only on new ones."],
  caches: ["Tool caches", "Sign-ins and scripts, forever", "Purge the tool caches ({})? Tools sign in again, except where a token is kept only there."],
};
const CHOICES = { trash: [7, 14, 30, 90, null], partials: [1, 3, 7, 14, 30], recordings: [5, 10, 20, 50] };

const tab = $("#tab-btn-storage");
const list = $("#storage-list");
let sizes = null; // bytes, by kind (null: not measured yet)
let keep = null; // the user's choices
let asks = 0; // so that an answer that a later one overtook isn't shown
const purging = new Set();

/** The user's choice for a kind, in its line: "for 30 days", "forever", or a number, a menu of the others on it. */
function pick(kind) {
  const said = (n) => (kind === "recordings" ? String(n) : n === null ? "Forever" : plural(n, "day"));
  const n = keep[kind];
  return `${kind === "recordings" || n === null ? "" : "for "}<button type="button" class="pick dropdown-toggle" data-bs-toggle="dropdown"
      data-bs-popper-config='{"strategy": "fixed"}' aria-expanded="false">${said(n).toLowerCase()}</button><ul class="dropdown-menu">${
    CHOICES[kind].map((one) => `<li><button type="button" class="dropdown-item${one === n ? " active" : ""}"
      data-keep="${one}">${said(one)}</button></li>`).join("")}</ul>`;
}

list.innerHTML = Object.entries(KINDS).map(([kind, [name, until]]) => `<div class="list-group-item set-row stored" data-kind="${kind}">
    <div class="set-meta"><span class="set-title">${name}</span><span class="set-desc">${until.replace("{}", '<span class="dropdown">…</span>')}</span></div>
    <div class="set-ctrl"><span class="size"></span><button type="button" class="btn btn-sm btn-outline-danger${
  kind === "fingerprints" ? " invisible" : ""}" data-purge aria-label="Purge ${name}"></button></div>
  </div>`).join("");

/** What changed, shown (a menu that's open stays open). */
function draw() {
  const now = sizes && { ...sizes, trash: state.trash?.size ?? sizes.trash }; // (the trash's: told as it changes)
  for (const row of list.children) {
    const { kind } = row.dataset, size = now?.[kind], busy = purging.has(kind);
    row.querySelector(".size").textContent = size === undefined ? "…" : bytes(size);
    const purge = row.querySelector("[data-purge]"), kept = row.querySelector(".dropdown");
    purge.disabled = busy || !size;
    purge.innerHTML = busy ? '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span>' : "Purge";
    if (kept && keep && kept.dataset.shown !== `${keep[kind]}`) {
      kept.dataset.shown = keep[kind];
      kept.innerHTML = pick(kind);
    }
  }
  $("#storage-total").textContent = now ? `${bytes(Object.values(now).reduce((sum, n) => sum + n, 0))} in all` : "";
  refocus();
}

/** Measure it all anew. */
async function load() {
  const mine = ++asks;
  try {
    const now = await api("/storage");
    if (mine === asks) ({ sizes, keep } = now);
  } catch (e) {
    toast(e);
  }
  draw();
}

async function choose(kind, value) {
  try {
    ({ keep } = await api("/settings", { method: "PUT", body: { keep: { [kind]: value } } }));
  } catch (e) {
    toast(e);
  }
  draw();
  if (kind === "recordings") load(); // (those over it went at once; the others go within the hour)
}

async function purge(kind) {
  const question = KINDS[kind][2]?.replace("{}", list.querySelector(`[data-kind=${kind}] .size`).textContent);
  if (question && !await ask(question, { ok: "Purge", danger: true })) return;
  purging.add(kind);
  draw();
  try {
    await api(`/storage/${kind}`, { method: "DELETE" });
  } catch (e) {
    toast(e);
  }
  purging.delete(kind); // (shown as it's measured)
  load();
}

list.addEventListener("click", (ev) => {
  const kind = ev.target.closest("[data-kind]")?.dataset.kind, choice = ev.target.closest("[data-keep]");
  if (choice) choose(kind, JSON.parse(choice.dataset.keep));
  else if (ev.target.closest("[data-purge]")) purge(kind);
});

draw();
on("trash", draw);
tab.addEventListener("shown.bs.tab", load);
$("#settings-modal").addEventListener("show.bs.modal", () => { if (tab.classList.contains("active")) load(); });
