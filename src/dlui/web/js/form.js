// The add form: links, a tool (or Auto), a proxy profile, a browser and cookies; which tools take the
// links, each its chip and how many. Queue starts them as their turn comes; Add paused waits, for their
// files and options to be chosen from their cards first. Choices are remembered in localStorage, but the
// tool chosen for the links (the next start from Auto). Each tool's options, as new downloads get them,
// are set in Settings (toolDefaults, setOption); a download's own are its own.
// Links are found in what's pasted: one or more on a line, or amid words ("Watch this:
// https://…!"); lines without one stay in the box as the links are queued.

import { on, profile, proxyBadge, state, toolBadge } from "./state.js";
import { $, api, debounce, esc, storage, toast } from "./util.js";

const KEY = "dlui.form.v1";
const saved = storage.get(KEY, {});
const values = {}; // tool id -> { option key -> value }: new downloads' (Settings')
let selectedTool = "auto"; // the links' own
let proxyChosen = saved.proxy || null; // explicit pick; null = follow the default
let proxyShown = null; // as shown: the pick, else the default
let cookiesChosen = saved.cookies || ""; // as picked, whether the list has it or not (yet)
let agentChosen = saved.agent || "";
// Proxy choices that spread the links over the profiles in turn.
const TURNS = {
  "round-robin": { name: "Round robin", icon: "arrow-repeat" },
  "round-robin-proxied": { name: "Proxy round robin", icon: "arrow-repeat" },
};
let links = {}; // tool id -> the links that will use it
let invalid = 0; // lines without a link
let resolveSeq = 0;

const LINK = /https?:\/\/[^\s<>"'`]+/gi;
const AT_ONCE = 500; // links a request takes at most (the API's): more go in parts
const CLOSING = { ")": "(", "]": "[", "}": "{" };
const tally = (text, char) => text.split(char).length - 1;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** A link found in text, without what follows it there ("…/abc)." is "…/abc"); but a bracket
 * that closes one of its own stays ("…/Foo_(bar)"). */
function trimLink(url) {
  let end = url.length;
  for (;;) {
    const c = url[end - 1];
    const open = CLOSING[c];
    if (/[.,;:!?'"»”’]/.test(c) || (open && tally(url.slice(0, end), open) < tally(url.slice(0, end), c))) end--;
    else return url.slice(0, end);
  }
}

// A link whose file's name has spaces, as a file server's listing shows it ("https://host/My
// Video.mp4"): the rest of its line is its own when that ends with a file's extension, and the
// link, cut at the space, has a last part without one (no query, no other link after it).
const CUT = /^https?:\/\/[^\s/?#]+\/(?:[^?#\s]*\/)?[^/?#.\s]+$/i;
const NAMED = /^(?: +[^\s<>"'`]+)+?\.[a-z0-9]{2,5}[.,;:!?)\]"'»”’]*$/i;

/** The links in a line of text: each without what follows it there, but its spaces. */
function linksIn(text) {
  const found = [];
  for (const match of text.matchAll(LINK)) {
    const rest = text.slice(match.index + match[0].length).trimEnd();
    const spaced = CUT.test(match[0]) && NAMED.test(rest) && !/https?:\/\//i.test(rest);
    found.push(trimLink(spaced ? match[0] + rest : match[0]).replaceAll(" ", "%20"));
    if (spaced) break; // (the rest of the line was its own)
  }
  return found.filter((url) => /^https?:\/\/[^\s/?#]+/i.test(url));
}

/** The links in the box, as they come (repeats too), and its lines that have none. */
function parse() {
  const urls = [];
  const other = [];
  for (const line of $("#urls").value.split(/\r?\n/)) {
    const text = line.trim();
    const found = linksIn(text);
    if (found.length) urls.push(...found);
    else if (text) other.push(text);
  }
  return { urls, other };
}

function remember() {
  const options = Object.fromEntries(state.tools.map((tool) => [tool.id, Object.fromEntries(
    tool.options.filter((spec) => !spec.per_link).map((spec) => [spec.key, values[tool.id]?.[spec.key]]))]));
  storage.set(KEY, {
    proxy: proxyChosen,
    cookies: cookiesChosen || null,
    agent: agentChosen,
    options: state.tools.length ? options : saved.options,
  });
}

function initValues() {
  for (const tool of state.tools) {
    const current = values[tool.id]; // as shown (the tools again, as the page reconnects)
    const stored = saved.options?.[tool.id] || {}; // or as left before (the links' own: not)
    values[tool.id] = Object.fromEntries(tool.options.map((spec) => {
      const v = current ? current[spec.key] : spec.per_link ? undefined : stored[spec.key];
      const valid = v !== undefined && (spec.type !== "select" || spec.choices.some((c) => c.value === v));
      return [spec.key, valid ? v : spec.default];
    }));
  }
}

/** Auto again: for the next links. */
function startOver() {
  selectedTool = "auto";
  renderToolPicker();
}

// --- rendering ------------------------------------------------------------------

function renderToolPicker() {
  const tools = [{ id: "auto", name: "Auto" }, ...state.tools];
  if (!tools.some((t) => t.id === selectedTool)) selectedTool = "auto";
  $("#tool-picker").innerHTML = tools
    .map((t) => `<input type="radio" class="btn-check" name="tool" id="tool-${esc(t.id)}" value="${esc(t.id)}"
        ${t.id === selectedTool ? "checked" : ""}><label class="btn btn-outline-primary" for="tool-${esc(t.id)}">${esc(t.name)}</label>`)
    .join("");
}

/** Options for a select, with lines between their groups. */
const optionGroups = (groups, current) => groups.filter((group) => group.length)
  .map((group) => group.map(({ id, name }) =>
    `<option value="${esc(id)}" ${id === current ? "selected" : ""}>${esc(name)}</option>`).join(""))
  .join("<hr>");

/** A choice's chip: a profile's, as it's shown everywhere; a way of taking turns, in outline
 * (it's no profile: each link gets one). */
const chip = (id) => TURNS[id]
  ? `<span class="badge proxy turns"><i class="bi bi-${TURNS[id].icon}"></i> ${esc(TURNS[id].name)}</span>`
  : proxyBadge(profile(id));

/** Direct, then the saved profiles (the default starred), then the ways of taking turns, each as
 * its chip; the one chosen, checked, and in the button. */
function renderProxyPicker() {
  const { profiles, default: fallback } = state.proxies;
  const turns = [profiles.length > 1 && "round-robin", profiles.length > 2 && "round-robin-proxied"].filter(Boolean);
  proxyShown = profiles.some((p) => p.id === proxyChosen) || turns.includes(proxyChosen) ? proxyChosen : fallback;
  const [direct, ...others] = profiles.map((p) => p.id);
  const item = (id) => `<li role="none"><button type="button" class="dropdown-item" role="menuitemradio"
      aria-checked="${id === proxyShown}" data-proxy="${esc(id)}"><i class="bi bi-check2 check" aria-hidden="true"></i>${chip(id)}${
      id === fallback ? '<i class="bi bi-star-fill star" title="The default"></i><span class="visually-hidden"> (default)</span>' : ""}</button></li>`;
  $("#proxy-menu").innerHTML = [[direct], others, turns].filter((group) => group.length && group[0])
    .map((group) => group.map(item).join("")).join('<li role="none"><hr class="dropdown-divider"></li>');
  $("#proxy-chosen").innerHTML = chip(proxyShown);
}

/** The tool's own user agent, the browsers, then one of them at random for each link. */
function renderAgents() {
  const agents = [{ id: "", name: "Default user agent" }, ...state.agents];
  $("#agent-select").innerHTML = optionGroups([agents, [{ id: "random", name: "Random user agent" }]], agentChosen);
}

function renderCookies() {
  $("#cookies-wrap").classList.toggle("d-none", state.cookies.length === 0);
  $("#cookies-select").innerHTML = `<option value="">No cookies</option>` + state.cookies
    .map((c) => `<option value="${esc(c)}" ${c === cookiesChosen ? "selected" : ""}>${esc(c)}</option>`)
    .join("");
}

/** The cookie files there are now (added since the page loaded, say). */
async function lookForCookies() {
  if ($("#app-view").classList.contains("d-none")) return; // (signing in)
  try {
    const files = await api("/cookies");
    if (JSON.stringify(files) === JSON.stringify(state.cookies)) return;
    state.cookies = files;
    renderCookies();
  } catch { /* as they were */ }
}

const visible = (tool, spec, vals = values[tool.id]) =>
  Object.entries(spec.show_if).every(([k, allowed]) => allowed.includes(vals[k]));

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
 * ("Embed: Subtitles Metadata Thumbnail"). */
function controls(tool, specs, prefix, vals) {
  const drawn = new Set();
  return specs.map((spec) => {
    if (!spec.group) return control(tool, spec, prefix, vals);
    if (drawn.has(spec.group)) return "";
    drawn.add(spec.group);
    const members = specs.filter((o) => o.group === spec.group).map((o) => control(tool, o, prefix, vals)).join("");
    return `<div class="opt-line" role="group" aria-label="${esc(spec.group)}"><span class="opt-line-name">${
      esc(spec.group)}:</span>${members}</div>`;
  }).join("");
}

// "×", drawn to sit centered on the digits beside it, whatever the font (app.css); screen readers
// read the sign
const TIMES = '<span class="times" aria-hidden="true"></span><span class="visually-hidden">×</span>';

/** Which tools take the links, each its chip and how many ("yt-dlp ×&thinsp;2": a thin space apart),
 * the links on hover; and the lines without one. */
function renderCounts() {
  const all = (urls) => urls.slice(0, 20).join("\n") + (urls.length > 20 ? `\n… and ${urls.length - 20} more` : "");
  $("#tool-counts").innerHTML = state.tools.filter((t) => links[t.id]?.length).map((t) =>
    `<span class="tool-count" title="${esc(all(links[t.id]))}">${toolBadge(t.id)}<span class="count">${TIMES}&thinsp;${links[t.id].length}</span></span>`).join("");
  $("#detected").innerHTML = invalid
    ? `<i class="bi bi-exclamation-triangle"></i> ${plural(invalid, "line")} without a link: left in the box` : "";
}

// --- Settings: each tool's options as new downloads get them (as remembered) --------------------

/** A tool's options as ``vals`` has them (all shown, essentials first): their controls, ids under
 * ``prefix``; with ``own``, the links' own too (a download's). */
export function optionControls(tool, vals, prefix, own = true) {
  const shown = tool.options.filter((o) => (own || !o.per_link) && visible(tool, o, vals));
  return controls(tool, [...shown.filter((o) => !o.advanced), ...shown.filter((o) => o.advanced)], prefix, vals);
}

/** A tool's options that are remembered (not the links' own), essentials first, each one's control
 * (its id under ``prefix``), and how many of them aren't as they'd be by default. */
export function toolDefaults(tool, prefix) {
  if (!values[tool.id]) initValues(); // (a tool new to the form)
  const changed = tool.options.filter((o) => !o.per_link && visible(tool, o) && values[tool.id][o.key] !== o.default);
  return { html: optionControls(tool, values[tool.id], prefix, false), changed: changed.length };
}

/** One of a tool's options, set in Settings: new downloads', remembered. */
export function setOption(tool, key, value) {
  values[tool][key] = value;
  remember();
}

// --- detection ---------------------------------------------------------------------

const detect = debounce(async () => {
  const { urls, other } = parse();
  const unique = [...new Set(urls)];
  const seq = ++resolveSeq;
  let tools = [];
  if (selectedTool !== "auto") {
    tools = unique.map(() => selectedTool);
  } else if (unique.length) {
    try {
      for (let i = 0; i < unique.length; i += AT_ONCE) {
        const part = await api("/resolve", { method: "POST", body: { urls: unique.slice(i, i + AT_ONCE) } });
        if (seq !== resolveSeq) return; // a newer edit superseded this one
        tools.push(...part.map((r) => r.tool));
      }
    } catch { /* detection is only a hint */ }
  }
  if (seq !== resolveSeq) return; // a newer edit superseded this one
  links = {};
  tools.forEach((tool, i) => tool && (links[tool] ||= []).push(unique[i]));
  invalid = other.length;
  renderCounts();
}, 250);

// --- submit --------------------------------------------------------------------------

async function submit(ev, paused = false) {
  ev?.preventDefault();
  const { urls: found, other } = parse();
  const urls = [...new Set(found)];
  if (!urls.length) {
    if (other.length) toast("No links to queue: they start with http:// or https://", "secondary");
    $("#urls").focus();
    return;
  }
  $("#queue-btn").disabled = $("#paused-btn").disabled = true;
  try {
    const jobs = [];
    for (let i = 0; i < urls.length; i += AT_ONCE) { // (in parts, as the API takes them)
      try {
        jobs.push(...await api("/jobs", {
          method: "POST",
          body: {
            urls: urls.slice(i, i + AT_ONCE),
            tool: selectedTool,
            proxy: proxyShown,
            cookies: $("#cookies-select").value || null,
            agent: $("#agent-select").value,
            options: values, // (each tool's, as Settings has them)
            paused,
          },
        }));
      } catch (e) {
        if (e.status !== 409 || urls.length <= AT_ONCE) throw e; // (a part all in the queue: on)
      }
    }
    if (!jobs.length) throw new Error("Already in the queue");
    const left = found.length - jobs.length; // given twice, or in the queue already
    const notes = [left && `${left} left out: already in the queue, or given twice`,
      other.length && `${plural(other.length, "line")} without a link left in the box`].filter(Boolean);
    toast([`${paused ? "Added" : "Queued"} ${plural(jobs.length, "download")}${paused ? ", paused" : ""}`, ...notes].join(" · "),
      notes.length ? "secondary" : "success");
    $("#urls").value = other.join("\n");
    links = {};
    invalid = other.length;
    startOver();
    renderCounts();
    remember();
  } catch (e) {
    toast(e.message);
  } finally {
    $("#queue-btn").disabled = $("#paused-btn").disabled = false;
  }
}

// --- wiring ---------------------------------------------------------------------------

if (/Mac|iPhone|iPad/.test(navigator.platform)) $(".kbd-hint").textContent = "⌘ Enter";
$("#add-form").addEventListener("submit", submit);
$("#paused-btn").addEventListener("click", (ev) => submit(ev, true));
$("#urls").addEventListener("input", detect);
$("#urls").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) submit(ev);
});

$("#tool-picker").addEventListener("change", (ev) => {
  selectedTool = ev.target.value;
  detect();
  remember();
});

$("#proxy-menu").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-proxy]");
  if (!choice) return;
  proxyChosen = choice.dataset.proxy;
  renderProxyPicker();
  remember();
  $("#proxy-toggle").focus(); // (the item it was on is gone)
});
$("#cookies-select").addEventListener("change", (ev) => {
  cookiesChosen = ev.target.value;
  remember();
});
$("#agent-select").addEventListener("change", (ev) => {
  agentChosen = ev.target.value;
  remember();
});
// Cookie files added since: there as the page is shown again, or the list is opened
document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && lookForCookies());
$("#cookies-select").addEventListener("focus", lookForCookies);

on("tools", () => {
  initValues();
  renderToolPicker();
  renderCounts();
  renderCookies();
  renderAgents();
});
on("proxies", renderProxyPicker);
