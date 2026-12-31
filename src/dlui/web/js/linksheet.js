// A link's own tool and options, as it's added (form.js): a sheet, from its button in the links box's
// margin (or Alt+Enter on its line), with every tool's chip, Auto's pick or the one chosen filled (the
// others in outline), and the chosen one's options, as its config files have them or as changed for the link (each
// tool's kept as another is tried). Defaults: Auto's pick and the config files' options again. Saved, the link's own
// (those of its line, if it has several), until it's queued; closed otherwise (✕, Cancel, Esc, a tap beside it,
// back), nothing changes.

import { opened } from "./back.js";
import { optionControls, take, visible } from "./options.js";
import { closes, redraw } from "./sheet.js";
import { state, toolBadge } from "./state.js";
import { $, esc } from "./util.js";

const sheet = $("#link-sheet");
let link = null; // {links, pick, chosen, vals, defaults, was, save}: as it's being changed

/** Closed as it is (signed out, say): nothing saved. */
export const closeLink = () => sheet.open && sheet.close();

/** A closing whose close event isn't in yet (opened again that soon, by a script, say): done with
 * now, so that what it saved is there for the next opening. */
export function settle() {
  if (link && !sheet.open) closed();
}

/** Open the sheet of ``links`` (a line's), for Auto's ``pick`` (the first one's), with ``mine`` (its own:
 * {tool, options by tool id}, or none) over each tool's options as its config files have them (``defaults``);
 * ``save(tool, options)`` as it's saved: the tool chosen, and its options that aren't as those. */
export function openLink(links, pick, mine, defaults, save) {
  settle();
  const vals = Object.fromEntries(state.tools.map((t) => [t.id, { ...defaults[t.id], ...mine?.options?.[t.id] }]));
  const chosen = state.tools.some((t) => t.id === mine?.tool) ? mine.tool : pick;
  link = { links, pick, chosen, vals, defaults, save };
  link.was = JSON.stringify(result());
  $("#link-sheet-title").textContent = links[0];
  $("#link-sheet-title").title = links.join("\n");
  $("#link-sheet-more").textContent = links.length > 1 ? `+${links.length - 1}` : "";
  draw();
  sheet.showModal();
  opened(sheet);
}

/** The chosen tool's options that aren't as its config files have them, of those shown (none: null). */
function changes() {
  const { chosen, vals, defaults } = link;
  const tool = state.tools.find((t) => t.id === chosen);
  const own = tool.options.filter((o) => visible(tool, o, vals[chosen], link.links) && vals[chosen][o.key] !== defaults[chosen][o.key]);
  return own.length ? Object.fromEntries(own.map((o) => [o.key, vals[chosen][o.key]])) : null;
}

/** What's set, as it would be saved: a tool other than Auto's pick, options other than the config files'. */
const result = () => ({ tool: link.chosen === link.pick ? null : link.chosen, options: changes() });

/** The tools, the one chosen filled (Auto's pick, said so on hover), its options; Save once anything's
 * changed, Defaults while anything's set. */
function draw() {
  const { chosen, pick } = link;
  $("#link-sheet-tools").innerHTML = state.tools.map((t) => `<input type="radio" class="btn-check" name="link-tool"
      id="link-tool-${esc(t.id)}" value="${esc(t.id)}"${t.id === chosen ? " checked" : ""}><label for="link-tool-${esc(t.id)}"${
      t.id === pick ? ` title="Auto's pick"` : ""}>${toolBadge(t.id)}</label>`).join("");
  options();
}

function options() {
  const tool = state.tools.find((t) => t.id === link.chosen);
  redraw($("#link-sheet-options"), optionControls(tool, link.vals[link.chosen], "link", link.links, link.defaults[link.chosen]));
  buttons();
}

function buttons() {
  const now = result();
  $("#link-sheet-save").disabled = JSON.stringify(now) === link.was;
  $("#link-sheet-defaults").disabled = !now.tool && !now.options;
}

$("#link-sheet-tools").addEventListener("change", (ev) => {
  link.chosen = ev.target.value;
  options();
});
$("#link-sheet-options").addEventListener("input", (ev) => {
  const { key, type } = ev.target.dataset;
  if (!link || !key) return;
  take(ev.target, link.vals[link.chosen], link.defaults[link.chosen]);
  if (type === "text") buttons();
  else options(); // (which of them show may change)
});
$("#link-sheet-defaults").addEventListener("click", () => {
  link.chosen = link.pick;
  link.vals = Object.fromEntries(Object.entries(link.defaults).map(([id, vals]) => [id, { ...vals }]));
  draw();
  // (as it's disabled, the focus to Save, if that's to be: else to ✕)
  ($("#link-sheet-save").disabled ? sheet.querySelector(".btn-close") : $("#link-sheet-save")).focus();
});
closes(sheet);

/** As it's closed: saved, if Save closed it and anything's changed. */
function closed() {
  const saving = link && sheet.returnValue === "save" && JSON.stringify(result()) !== link.was;
  const { chosen, save } = link || {};
  const options = saving ? changes() : null;
  link = null;
  sheet.returnValue = "";
  if (saving) save(chosen, options);
}
// A close event comes after the closing, as a task of its own: one that comes as the sheet is open
// again was dealt with as it opened (settle).
sheet.addEventListener("close", () => { if (!sheet.open) closed(); });
