// A tool's options as controls: a download's (jobsheet.js) and a link's, as it's added (linksheet.js). They start
// from what the tool's config files say (state.js: configured); those set to anything else are its own, each marked
// with a dot.

import { esc } from "./util.js";

/** A secret that's set (a password), as dl-ui shows it: given back, it stands for the one kept. */
export const MASK = "••••";

const scheme = (url) => url.slice(0, Math.max(url.indexOf(":"), 0)).toLowerCase();

/** Whether an option shows, as the others are (``vals``): "Format" for a video, say; and one of some links alone
 * (FTP's), if one of ``links`` is. */
export const visible = (tool, spec, vals, links) =>
  Object.entries(spec.show_if).every(([k, allowed]) => allowed.includes(vals[k]))
  && (!spec.schemes.length || links.some((url) => spec.schemes.includes(scheme(url))));

/** An option's control, its id under ``prefix``, as ``vals`` has it, over what the config files say (``defaults``). */
function control(tool, spec, prefix, vals, defaults) {
  const id = `${prefix}-${tool.id}-${spec.key}`;
  const v = vals[spec.key];
  const own = v === defaults[spec.key] ? "" : " own";
  const title = spec.help ? ` title="${esc(spec.help)}"` : "";
  const data = `data-tool="${esc(tool.id)}" data-key="${esc(spec.key)}" data-type="${spec.type}"`;
  if (spec.type === "bool") {
    return `<div class="opt form-check form-switch${own}"${title}>
      <input class="form-check-input" type="checkbox" role="switch" id="${id}" ${data} ${v ? "checked" : ""}>
      <label class="form-check-label small" for="${id}">${esc(spec.label)}</label></div>`;
  }
  const label = `<label class="input-group-text" for="${id}">${esc(spec.label)}</label>`;
  if (spec.type === "select") {
    // What the config files say of it may be none of its choices ("config"), or nothing (null: as the tool does)
    const theirs = defaults[spec.key];
    const known = spec.choices.some((c) => c.value === theirs);
    const choices = known ? spec.choices : [{ value: theirs ?? "", label: theirs ? "From config" : "Default" }, ...spec.choices];
    const opts = choices
      .map((c) => `<option value="${esc(c.value)}" ${(v ?? "") === c.value ? "selected" : ""}>${esc(c.label)}</option>`)
      .join("");
    return `<div class="opt input-group input-group-sm${own}"${title}>${label}<select class="form-select" id="${id}" ${data}>${opts}</select></div>`;
  }
  // A password: unseen, as dots, but not a password field (the browser would fill in dl-ui's own, or
  // offer to keep this one as dl-ui's), nor kept among what the browser suggests
  const secret = spec.secret ? ' class="form-control secret" autocomplete="off" spellcheck="false"' : ' class="form-control"';
  return `<div class="opt input-group input-group-sm ${spec.max_length > 250 ? "wide" : "narrow"}${own}"${title}>${label}
    <input${secret} id="${id}" ${data} type="text" maxlength="${spec.max_length}"
      value="${esc(v)}" placeholder="${esc(spec.placeholder)}" autocapitalize="off" autocorrect="off"></div>`;
}

/** Options' controls, in their order: a group's (toggles) on a line of its own, after its name
 * ("Embed: Subtitles Metadata Thumbnail"), together (wrapped, under the first). */
function controls(tool, specs, prefix, vals, defaults) {
  const drawn = new Set();
  return specs.map((spec) => {
    if (!spec.group) return control(tool, spec, prefix, vals, defaults);
    if (drawn.has(spec.group)) return "";
    drawn.add(spec.group);
    const members = specs.filter((o) => o.group === spec.group).map((o) => control(tool, o, prefix, vals, defaults)).join("");
    return `<div class="opt-line" role="group" aria-label="${esc(spec.group)}"><span class="opt-line-name">${
      esc(spec.group)}:</span><div class="opt-line-items">${members}</div></div>`;
  }).join("");
}

/** A tool's options as ``vals`` has them for ``links``, over the config files' (``defaults``): all that show,
 * essentials first, their ids under ``prefix``. */
export function optionControls(tool, vals, prefix, links, defaults) {
  const shown = tool.options.filter((o) => visible(tool, o, vals, links));
  return controls(tool, [...shown.filter((o) => !o.advanced), ...shown.filter((o) => o.advanced)], prefix, vals, defaults);
}

/** An option's control changed: put its value in ``vals``, marked if it's the download's own now. */
export function take(input, vals, defaults) {
  const { key, type } = input.dataset;
  vals[key] = type === "bool" ? input.checked : type === "select" ? input.value || null : input.value;
  input.closest(".opt").classList.toggle("own", vals[key] !== defaults[key]);
}
