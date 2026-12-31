// In Settings: what Auto goes by where more than one tool knows a link's site. The tools' order, for
// those that none of them is best at: chips, dragged, or moved with the arrow keys. And the exceptions:
// sites (domains, each with its subdomains) that have one tool whatever Auto would pick, a line for
// each tool, each site a chip with × to take it away; and a field to add one, or several (typed apart,
// or pasted: a line each, say). All is saved as it changes, the sites written as dl-ui keeps them
// (tiktok.com of "https://www.TikTok.com/@someone", each once). Sites that can't be saved (one that
// isn't a domain) stay in the field, marked, to put right; Esc there clears it.

import { numeric, on, state, toolBadge, toolName } from "./state.js";
import { $, api, esc, toast } from "./util.js";

const order = $("#auto-priority");
const lines = $("#auto-exceptions");
const site = $("#auto-site");
const GIVEN = ["curl", "cyberdl", "gallerydl", "opendir", "ytdlp"]; // the tools that a site may have
const KEYS = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 };
let chosen = "ytdlp"; // the tool of the next site added
let dragging = null; // the chip being dragged, where in it the pointer took it, and the order it was in
let keeping = 0; // orders on their way to be saved
let saves = Promise.resolve(); // changes are saved one after another, each made of what those before it left

const apart = (text) => text.split(/[\s,]+/).filter(Boolean);
const named = () => [...GIVEN].sort((a, b) => toolName(a).localeCompare(toolName(b)));

/** What's saved, shown; what's being typed stays as it is. */
function show() {
  const { auto, auto_defaults: initial } = state;
  if (!auto || dragging || keeping) return; // (the chips are ahead of what's saved)
  const focused = document.activeElement?.closest?.(".auto-rank")?.dataset.tool;
  order.innerHTML = auto.priority.map((id, n) => `<button type="button" class="auto-rank" data-tool="${esc(id)}"
      title="Drag to reorder" aria-label="${esc(toolName(id))}, ${n + 1} of ${auto.priority.length}"
      aria-keyshortcuts="ArrowLeft ArrowRight">${toolBadge(id).replace(">", '><i class="bi bi-grip-vertical" aria-hidden="true"></i>')}</button>`)
    .join('<i class="bi bi-chevron-right auto-then" aria-hidden="true"></i>');
  if (focused) order.querySelector(`[data-tool="${focused}"]`)?.focus();
  lines.replaceChildren(...named().map((tool) => line(tool, sitesOf(tool))).filter(Boolean));
  $("#auto-chosen").innerHTML = toolBadge(chosen);
  $("#auto-tools").innerHTML = named().map((id) => `<li role="none"><button type="button" class="dropdown-item"
    role="menuitemradio" aria-checked="${id === chosen}" data-tool="${id}"><i class="bi bi-check2 check"
    aria-hidden="true"></i>${toolBadge(id)}</button></li>`).join("");
  $("#auto-reset").disabled = !initial || JSON.stringify(auto) === JSON.stringify(initial);
}

const sitesOf = (tool) => Object.keys(state.auto.exceptions).filter((at) => state.auto.exceptions[at] === tool);

/** Whether a change (what ``changes`` returns, as its turn comes) was saved (else it says why). */
function save(changes) {
  saves = saves.then(async () => {
    try {
      const { auto } = await api("/settings", { method: "PUT", body: { auto: changes() } });
      state.auto = auto;
      return true;
    } catch (e) {
      toast(e);
      return false;
    }
  });
  return saves;
}

// --- the order ---------------------------------------------------------------------

const ordered = () => [...order.querySelectorAll(".auto-rank")].map((rank) => rank.dataset.tool);

/** The tools in the order that their chips are in, saved. */
async function keepOrder() {
  keeping++;
  await save(() => ({ priority: ordered() }));
  keeping--;
  show();
}

/** A chip put after ``n`` of the others: they go around it (moved itself, it would lose the pointer). */
function place(rank, n) {
  const others = [...order.querySelectorAll(".auto-rank")].filter((other) => other !== rank);
  const between = [...order.querySelectorAll(".auto-then")];
  rank.before(...others.slice(0, n).flatMap((other, i) => [other, between[i]]));
  rank.after(...others.slice(n).flatMap((other, i) => [between[n + i], other]));
}

order.addEventListener("pointerdown", (ev) => {
  const rank = ev.target.closest(".auto-rank");
  if (!rank || ev.button > 0) return;
  ev.preventDefault(); // (no text selected, no scrolling: touch-action none too)
  rank.focus({ preventScroll: true });
  rank.setPointerCapture(ev.pointerId);
  const at = rank.getBoundingClientRect();
  dragging = { rank, x: ev.clientX - at.left, y: ev.clientY - at.top, was: ordered().join() };
  rank.classList.add("dragging");
});

// It goes with the pointer; the others make room for it as its edge passes their middles
order.addEventListener("pointermove", (ev) => {
  if (!dragging) return;
  const { rank, x, y } = dragging;
  rank.style.transform = "";
  const { width, height } = rank.getBoundingClientRect();
  const { top, bottom } = order.getBoundingClientRect();
  const left = ev.clientX - x;
  const row = Math.min(Math.max(ev.clientY - y + height / 2, top + height / 2), bottom - height / 2);
  const ranks = [...order.querySelectorAll(".auto-rank")];
  const now = ranks.indexOf(rank);
  const before = ranks.filter((other, n) => {
    const at = other.getBoundingClientRect(); // (in a row above, or before it in its own)
    const passed = at.left + at.width / 2 < (n < now ? left : left + width);
    return other !== rank && (at.bottom < row || (at.top < row && passed));
  });
  if (before.length !== now) place(rank, before.length);
  const at = rank.getBoundingClientRect(); // (where it's now, to be drawn at the pointer)
  rank.style.transform = `translate(${left - at.left}px, ${ev.clientY - y - at.top}px)`;
});

for (const end of ["pointerup", "pointercancel", "lostpointercapture"]) {
  order.addEventListener(end, () => {
    if (!dragging) return;
    const { rank, was } = dragging;
    dragging = null;
    rank.classList.remove("dragging");
    rank.style.transform = "";
    if (end === "pointerup" && ordered().join() !== was) keepOrder();
    else show(); // (as it was)
  });
}

order.addEventListener("keydown", (ev) => {
  const rank = ev.target.closest(".auto-rank");
  const by = KEYS[ev.key];
  if (!rank || !by) return;
  ev.preventDefault();
  const ranks = [...order.querySelectorAll(".auto-rank")];
  const to = ranks.indexOf(rank) + by;
  if (to < 0 || to >= ranks.length) return;
  place(rank, to);
  rank.focus();
  keepOrder();
});

// --- the exceptions ----------------------------------------------------------------

/** A tool's line: its chip, and its sites', each with its ×; none where it has none. */
function line(tool, sites) {
  if (!sites.length) return null;
  const made = document.createElement("div");
  made.className = "auto-line";
  made.innerHTML = `${toolBadge(tool)}<div class="auto-sites"></div>`;
  made.lastChild.append(...sites.map(chip));
  return made;
}

/** A site's chip, with its ×. */
function chip(at) {
  const made = document.createElement("span");
  made.className = `badge rounded-pill site${numeric(at) ? " number" : ""}`;
  made.append(Object.assign(document.createElement("span"), { textContent: at }));
  const away = document.createElement("button");
  away.type = "button";
  away.dataset.site = at;
  away.title = `Not ${at}`;
  away.setAttribute("aria-label", `Remove ${at}`);
  away.innerHTML = '<i class="bi bi-x" aria-hidden="true"></i>';
  made.append(away);
  return made;
}

/** The exceptions but for some sites. */
const without = (sites) => Object.fromEntries(Object.entries(state.auto.exceptions).filter(([at]) => !sites.includes(at)));

function clear() {
  site.value = "";
  site.classList.remove("is-invalid");
}

lines.addEventListener("click", async (ev) => {
  const away = ev.target.closest("button[data-site]");
  if (!away) return;
  const at = [...lines.querySelectorAll("button[data-site]")].indexOf(away);
  await save(() => ({ exceptions: without([away.dataset.site]) }));
  show();
  (lines.querySelectorAll("button[data-site]")[at] || site).focus(); // (the next one's ×, else the field)
});

// The sites typed, with the tool chosen (those that had another, too: the last said is theirs)
$("#auto-add").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const text = site.value, added = apart(text);
  if (!added.length) return site.focus();
  const its = Object.fromEntries(added.map((at) => [at, chosen]));
  const saved = await save(() => ({ exceptions: { ...without(added), ...its } }));
  if (site.value === text) { // (else it's another's by now)
    if (saved) clear();
    site.classList.toggle("is-invalid", !saved);
  }
  show();
  site.focus();
});

site.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape" || !site.value) return;
  ev.stopPropagation(); // (not Settings' own Esc, which would close it)
  clear();
});
site.addEventListener("input", () => site.classList.remove("is-invalid"));
// Several pasted (a field would run their lines together): each apart
site.addEventListener("paste", (ev) => {
  const several = apart(ev.clipboardData?.getData("text") || "");
  if (several.length < 2) return;
  ev.preventDefault();
  site.setRangeText(several.join(" "), site.selectionStart, site.selectionEnd, "end");
});

$("#auto-tools").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-tool]");
  if (!choice) return;
  chosen = choice.dataset.tool;
  show();
  $("#auto-tool").focus(); // (the item it was on is gone)
});

$("#auto-reset").addEventListener("click", async () => {
  if (await save(() => ({ priority: null, exceptions: null }))) clear();
  show();
});

on("auto", show);
on("tools", show); // (their names)
