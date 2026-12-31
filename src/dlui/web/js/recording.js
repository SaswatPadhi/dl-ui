// What a learned plugin was learned from (review.js's Recording tab): all that was done in the browser, page by page,
// each with what it's taken for, to be called something else in a menu. The plugin is tried on it each time: what it
// gets past is ticked for a moment, and what it stops at says why.

import { state } from "./state.js";
import { bytes, esc } from "./util.js";

const ICONS = { press: "bi-hand-index-thumb-fill", count: "bi-hourglass-split", captcha: "bi-puzzle-fill", file: "bi-file-earmark-check" };
const NAMES = { close: "Closes a box", captcha: "Captcha", count: "Countdown", out: "Left out" }; // (a step has its number)
const STEP = ["step", "bi-hand-index-thumb", "Step"], OUT = ["out", "bi-slash-circle", "Leave out"];
const MENUS = {
  press: [STEP, ["captcha", "bi-puzzle", "Captcha"], ["close", "bi-window-x", "Closes a box"], OUT],
  count: [["count", "bi-hourglass-split", "Countdown"], OUT],
};
const TICK = '<i class="bi bi-check-circle-fill tick" aria-hidden="true"></i>';

/** The parts of a recording (``plugin``: GET /api/jobs/{id}/plugin), drawn in ``el``. ``id``: its job's. */
export function drawParts(el, { parts, check }, id) {
  let html = "", page = null, steps = 0;
  const stop = parts.findIndex((part) => part.id !== null && part.id === check?.stop);
  const passed = !check?.why ? parts.length : stop; // (as far as that: -1, not known)
  parts.forEach((part, n) => {
    if (part.page !== page) html += `<div class="page">${esc((page = part.page).replace(/^https?:\/\//, ""))}</div>`;
    const wrong = n === stop, out = part.tag === "out";
    const name = part.tag === "step" ? `Step ${++steps}` : NAMES[part.tag];
    const size = part.kind === "file" && state.jobs.get(id)?.stats?.saved;
    const note = wrong ? check.why : part.note ?? (size ? bytes(size) : "");
    const icon = wrong ? '<i class="bi bi-exclamation-circle-fill" aria-hidden="true"></i>'
      : `<i class="bi ${ICONS[part.tag === "captcha" ? "captcha" : part.kind]}" aria-hidden="true"></i>${check && n < passed && !out ? TICK : ""}`;
    const item = ([tag, picture, text]) => `<li><button type="button" class="dropdown-item" data-tag="${tag}"${
      tag === part.tag ? ' aria-current="true"' : ""}><i class="bi ${picture}" aria-hidden="true"></i>${text}</button></li>`;
    const tag = !name ? "" : part.fixed ? `<span class="tag">${name}</span>`
      : `<div class="dropdown"><button type="button" class="tag dropdown-toggle" data-bs-toggle="dropdown" aria-expanded="false"
        data-bs-popper-config='{"strategy": "fixed"}'>${name}</button><ul class="dropdown-menu dropdown-menu-end">${
        MENUS[part.kind].map(item).join("")}</ul></div>`;
    html += `<div class="part${out ? " out" : ""}${wrong ? " wrong" : ""}" data-id="${part.id ?? ""}"><span class="at">${icon}</span>
      <div class="what">${esc(part.says)}${note ? `<small>${esc(note)}</small>` : ""}</div>${tag}</div>`;
  });
  el.innerHTML = html;
}
