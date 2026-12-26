// A tool's options as controls: Settings' (new downloads', form.js), a download's own (jobsheet.js) and
// a link's own, as it's added (linksheet.js).

import { esc } from "./util.js";

/** A secret that's set (a password), as dl-ui shows it: given back, it stands for the one kept. */
export const MASK = "••••";

const scheme = (url) => url.slice(0, Math.max(url.indexOf(":"), 0)).toLowerCase();

/** Whether an option shows, as the others are (``vals``): "Format" for a video, say; and for ``links``
 * (a link's own, a download's; none: Settings'), one of theirs if it's of some links alone (FTP's). */
export const visible = (tool, spec, vals, links) =>
  Object.entries(spec.show_if).every(([k, allowed]) => allowed.includes(vals[k]))
  && (!links || !spec.schemes.length || links.some((url) => spec.schemes.includes(scheme(url))));

/** An option's control, its id under ``prefix`` (Settings' and a download's own are theirs), as
 * ``vals`` has it. */
function control(tool, spec, prefix, vals) {
  const id = `${prefix}-${tool.id}-${spec.key}`;
  const v = vals[spec.key];
  const title = spec.help ? ` title="${esc(spec.help)}"` : "";
  const data = `data-tool="${esc(tool.id)}" data-key="${esc(spec.key)}" data-type="${spec.type}"`;
  if (spec.type === "bool") {
    return `<div class="opt form-check form-switch"${title}>
      <input class="form-check-input" type="checkbox" role="switch" id="${id}" ${data} ${v ? "checked" : ""}>
      <label class="form-check-label small" for="${id}">${esc(spec.label)}</label></div>`;
  }
  const label = `<label class="input-group-text" for="${id}">${esc(spec.label)}</label>`;
  if (spec.type === "select") {
    const opts = spec.choices
      .map((c) => `<option value="${esc(c.value)}" ${v === c.value ? "selected" : ""}>${esc(c.label)}</option>`)
      .join("");
    return `<div class="opt input-group input-group-sm"${title}>${label}<select class="form-select" id="${id}" ${data}>${opts}</select></div>`;
  }
  // A password: unseen, as dots, but not a password field (the browser would fill in dl-ui's own, or
  // offer to keep this one as dl-ui's), nor kept among what the browser suggests
  const secret = spec.secret ? ' class="form-control secret" autocomplete="off" spellcheck="false"' : ' class="form-control"';
  return `<div class="opt input-group input-group-sm ${spec.max_length > 250 ? "wide" : "narrow"}"${title}>${label}
    <input${secret} id="${id}" ${data} type="text" maxlength="${spec.max_length}"
      value="${esc(v)}" placeholder="${esc(spec.placeholder)}" autocapitalize="off" autocorrect="off"></div>`;
}

/** Options' controls, in their order: a group's (toggles) on a line of its own, after its name
 * ("Embed: Subtitles Metadata Thumbnail"), together (wrapped, under the first). */
function controls(tool, specs, prefix, vals) {
  const drawn = new Set();
  return specs.map((spec) => {
    if (!spec.group) return control(tool, spec, prefix, vals);
    if (drawn.has(spec.group)) return "";
    drawn.add(spec.group);
    const members = specs.filter((o) => o.group === spec.group).map((o) => control(tool, o, prefix, vals)).join("");
    return `<div class="opt-line" role="group" aria-label="${esc(spec.group)}"><span class="opt-line-name">${
      esc(spec.group)}:</span><div class="opt-line-items">${members}</div></div>`;
  }).join("");
}

/** Whether an option is one of Settings' (new downloads'): not a link's own, nor one that follows another
 * tool's (curl's speed, where curl downloads for it). */
export const inSettings = (spec) => !spec.per_link && !spec.follows;

/** A tool's options as ``vals`` has them (all shown, essentials first): their controls, ids under
 * ``prefix``; with ``own``, the links' own too (a download's, a link's: those of ``links``). */
export function optionControls(tool, vals, prefix, own = true, links = undefined) {
  const shown = tool.options.filter((o) => (own || inSettings(o)) && visible(tool, o, vals, links));
  return controls(tool, [...shown.filter((o) => !o.advanced), ...shown.filter((o) => o.advanced)], prefix, vals);
}

/** An option's control changed: its value, as ``vals`` keeps them. */
export const valueOf = (input) => (input.dataset.type === "bool" ? input.checked : input.value);
