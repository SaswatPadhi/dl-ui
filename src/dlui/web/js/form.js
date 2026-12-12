// The add form: URLs, tool, proxy profile, cookies and per-tool options.
// Essentials are always visible with defaults; advanced options sit behind one
// "More" tap (which says how many of them are changed). Choices are remembered in
// localStorage, but the links' own: a tool chosen for them, a file name, a range. The next
// links start from Auto, and those options' defaults.

import { on, profile, state } from "./state.js";
import { $, api, debounce, esc, storage, toast } from "./util.js";

const KEY = "dlui.form.v1";
const saved = storage.get(KEY, {});
const values = {}; // tool id -> { option key -> value }
const expanded = new Set(saved.expanded || []);
let selectedTool = "auto"; // the links' own
let proxyChosen = saved.proxy || null; // explicit pick; null = follow the default
let cookiesChosen = saved.cookies || ""; // as picked, whether the list has it or not (yet)
let agentChosen = saved.agent || "";
// Proxy choices that spread the links over the profiles in turn.
const TURNS = {
  "round-robin": { name: "Round robin", color: "slate", icon: "arrow-repeat" },
  "round-robin-proxied": { name: "Round robin without Direct", color: "slate", icon: "arrow-repeat" },
};
let counts = {}; // tool id -> number of URLs that will use it
let invalid = 0;
let resolveSeq = 0;
let shownKey = "";

const urlLines = () => $("#urls").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
const isUrl = (s) => /^https?:\/\/[^\s/]+/i.test(s);
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function remember() {
  const options = Object.fromEntries(state.tools.map((tool) => [tool.id, Object.fromEntries(
    tool.options.filter((spec) => !spec.per_link).map((spec) => [spec.key, values[tool.id]?.[spec.key]]))]));
  storage.set(KEY, {
    proxy: proxyChosen,
    cookies: cookiesChosen || null,
    agent: agentChosen,
    options: state.tools.length ? options : saved.options,
    expanded: [...expanded],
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

/** The links' own options back to their defaults, and Auto: for the next links. */
function startOver() {
  for (const tool of state.tools) {
    for (const spec of tool.options) if (spec.per_link) values[tool.id][spec.key] = spec.default;
  }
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

/** Direct, then the saved profiles, then the ways of taking turns. */
function renderProxySelect() {
  const { profiles, default: fallback } = state.proxies;
  const turns = profiles.length > 1 ? TURNS : {}; // with only Direct, there's nothing to spread
  const pick = profiles.some((p) => p.id === proxyChosen) || proxyChosen in turns ? proxyChosen : fallback;
  const [direct, ...others] = profiles.map((p) => ({ id: p.id, name: `${p.name}${p.id === fallback ? " ★" : ""}` }));
  const spread = Object.entries(turns).map(([id, t]) => ({ id, name: t.name }));
  $("#proxy-select").innerHTML = optionGroups([[direct], others, spread], pick);
  renderProxyBadge();
}

/** The profile's colored icon beside the picker, so the route is recognizable at a glance. */
function renderProxyBadge() {
  const p = TURNS[$("#proxy-select").value] || profile($("#proxy-select").value);
  $("#proxy-badge").className = `input-group-text proxy proxy-${p.color}`;
  $("#proxy-badge").innerHTML = `<i class="bi bi-${esc(p.icon)}"></i>`;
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

const visible = (tool, spec) =>
  Object.entries(spec.show_if).every(([k, allowed]) => allowed.includes(values[tool.id][k]));

function control(tool, spec) {
  const id = `opt-${tool.id}-${spec.key}`;
  const v = values[tool.id][spec.key];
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
  return `<div class="opt input-group input-group-sm ${spec.max_length > 250 ? "wide" : "narrow"}"${title}>${label}
    <input class="form-control" id="${id}" ${data} type="text" maxlength="${spec.max_length}"
      value="${esc(v)}" placeholder="${esc(spec.placeholder)}" autocapitalize="off" autocorrect="off"></div>`;
}

/** Tools whose options are shown: the chosen one, or (Auto) the detected ones. */
function shownTools() {
  return state.tools.filter((t) => t.options.length
    && (selectedTool === "auto" ? counts[t.id] > 0 : t.id === selectedTool));
}

function renderOptions() {
  const tools = shownTools();
  shownKey = tools.map((t) => t.id).join(",");
  $("#tool-options").innerHTML = tools.map((t) => {
    const [essentials, advanced] = [false, true].map((adv) =>
      t.options.filter((o) => o.advanced === adv && visible(t, o)).map((o) => control(t, o)).join(""));
    const open = expanded.has(t.id);
    // Folded, it says how many of them aren't as they'd be by default
    const changed = t.options.filter((o) => o.advanced && visible(t, o) && values[t.id][o.key] !== o.default).length;
    const marked = !open && changed ? ` <span class="badge rounded-pill text-bg-secondary" title="${plural(changed, "option")} changed">${changed}</span>` : "";
    const more = t.options.some((o) => o.advanced)
      ? `<button type="button" class="btn btn-link btn-sm p-0 ms-auto small text-decoration-none" data-more="${esc(t.id)}"
           aria-expanded="${open}">${open ? "Less" : "More"}${marked} <i class="bi bi-chevron-${open ? "up" : "down"}"></i></button>`
      : "";
    return `<div class="tool-group tool-${esc(t.id)}" data-tool="${esc(t.id)}">
      <div class="d-flex align-items-center gap-2 mb-1">
        <span class="small fw-semibold">${esc(t.name)}</span>
        <span class="badge rounded-pill tool tool-${esc(t.id)} d-none" data-count></span>${more}
      </div>
      <div class="d-flex flex-wrap gap-2 align-items-center">${essentials}</div>
      ${advanced ? `<div class="d-flex flex-wrap gap-2 align-items-center mt-2 ${open ? "" : "d-none"}">${advanced}</div>` : ""}
    </div>`;
  }).join("");
  applyCounts();
}

function applyCounts() {
  for (const group of document.querySelectorAll(".tool-group")) {
    const n = counts[group.dataset.tool] || 0;
    const badge = group.querySelector("[data-count]");
    badge.textContent = plural(n, "link");
    badge.classList.toggle("d-none", !n);
  }
  // A file name only makes sense for a single curl download.
  const filename = document.querySelector('[data-tool="curl"][data-key="filename"]');
  if (filename) {
    filename.disabled = counts.curl > 1;
    filename.placeholder = counts.curl > 1 ? "auto (several links)" : "auto";
  }
  $("#detected").innerHTML = invalid
    ? `<i class="bi bi-exclamation-triangle"></i> ${invalid} line${invalid > 1 ? "s aren't links" : " isn't a link"}` : "";
}

// --- detection ---------------------------------------------------------------------

const detect = debounce(async () => {
  const lines = urlLines();
  const seq = ++resolveSeq;
  let tools = [];
  if (selectedTool !== "auto") {
    tools = lines.map((line) => (isUrl(line) ? selectedTool : null));
  } else if (lines.length) {
    try {
      tools = (await api("/resolve", { method: "POST", body: { urls: lines.slice(0, 500) } })).map((r) => r.tool);
    } catch { /* detection is only a hint */ }
  }
  if (seq !== resolveSeq) return; // a newer edit superseded this one
  counts = {};
  for (const tool of tools.filter(Boolean)) counts[tool] = (counts[tool] || 0) + 1;
  invalid = tools.filter((t) => !t).length;
  if (shownTools().map((t) => t.id).join(",") !== shownKey) renderOptions();
  else applyCounts();
}, 250);

// --- submit --------------------------------------------------------------------------

async function submit(ev, paused = false) {
  ev?.preventDefault();
  const urls = urlLines();
  if (!urls.length) {
    $("#urls").focus();
    return;
  }
  const options = structuredClone(values);
  if (options.curl && counts.curl > 1) options.curl.filename = "";
  $("#queue-btn").disabled = $("#paused-btn").disabled = true;
  try {
    const jobs = await api("/jobs", {
      method: "POST",
      body: {
        urls,
        tool: selectedTool,
        proxy: $("#proxy-select").value || null,
        cookies: $("#cookies-select").value || null,
        agent: $("#agent-select").value,
        options,
        paused,
      },
    });
    toast(`${paused ? "Added" : "Queued"} ${plural(jobs.length, "download")}${paused ? ", paused" : ""}`, "success");
    $("#urls").value = "";
    counts = {};
    invalid = 0;
    startOver();
    renderOptions();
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
  renderOptions();
  detect();
  remember();
});

$("#proxy-select").addEventListener("change", (ev) => {
  proxyChosen = ev.target.value;
  renderProxyBadge();
  remember();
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

$("#tool-options").addEventListener("click", (ev) => {
  const id = ev.target.closest("[data-more]")?.dataset.more;
  if (!id) return;
  if (!expanded.delete(id)) expanded.add(id);
  renderOptions();
  remember();
});
$("#tool-options").addEventListener("input", (ev) => {
  const { tool, key, type } = ev.target.dataset;
  if (!key) return;
  values[tool][key] = type === "bool" ? ev.target.checked : ev.target.value;
  if (type !== "text") renderOptions(); // may change which options show
  remember();
});

on("tools", () => {
  initValues();
  renderToolPicker();
  renderOptions();
  renderCookies();
  renderAgents();
});
on("proxies", renderProxySelect);
