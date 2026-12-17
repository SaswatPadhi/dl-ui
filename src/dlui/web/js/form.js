// The add form: URLs, tool, proxy profile, cookies and per-tool options.
// Essentials are always visible with defaults; advanced options sit behind one
// "More" tap (which says how many of them are changed). Choices are remembered in
// localStorage, but the links' own: a tool chosen for them, a file name, a range. The next
// links start from Auto, and those options' defaults.
// Links are found in what's pasted: one or more on a line, or amid words ("Watch this:
// https://…!"); lines without one stay in the box as the links are queued.

import { groupTitle, on, profile, proxyBadge, state } from "./state.js";
import { $, api, debounce, esc, storage, toast } from "./util.js";

const KEY = "dlui.form.v1";
const saved = storage.get(KEY, {});
const values = {}; // tool id -> { option key -> value }
const expanded = new Set(saved.expanded || []);
let selectedTool = "auto"; // the links' own
let groupChosen = ""; // the links' own: "" (none), "new", or a group id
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
let shownKey = "";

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

/** A link, short: "youtube.com/watch?v=dQw4w…", its spaces and such as they read ("My Video.mp4"). */
const short = (url) => {
  let bare = url.replace(/^https?:\/\/(www\.)?/i, "");
  try {
    bare = decodeURI(bare);
  } catch { /* not encoded as it should be: as it is */ }
  return bare.length > 28 ? `${bare.slice(0, 27)}…` : bare;
};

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
  groupChosen = "";
  renderToolPicker();
  renderGroupPicker();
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

/** Download group picker ("into"): No group, New group (with 2+ links), or an existing group. */
function renderGroupPicker() {
  const uniqueCount = new Set(parse().urls).size;
  const groups = [...state.groups.values()].sort((a, b) => a.position - b.position);
  if (groupChosen === "new" && uniqueCount < 2) groupChosen = "";
  if (groupChosen && groupChosen !== "new" && !state.groups.has(groupChosen)) groupChosen = "";
  const existing = groups.map((g) => `<option value="${esc(g.id)}" ${g.id === groupChosen ? "selected" : ""}>${esc(groupTitle(g))}</option>`).join("");
  const newLabel = uniqueCount >= 2 ? `New group (${uniqueCount} links)` : "New group (2+ links)";
  $("#group-select").innerHTML = `<option value="" ${!groupChosen ? "selected" : ""}>No group</option>
    <option value="new" ${groupChosen === "new" ? "selected" : ""} ${uniqueCount < 2 ? "disabled" : ""}>${esc(newLabel)}</option>${
    existing ? `<hr>${existing}` : ""}`;
}

/** A choice's chip: a profile's, as it's shown everywhere; a way of taking turns, in outline
 * (it's no profile: each link gets one). */
const chip = (id) => TURNS[id]
  ? `<span class="badge proxy turns"><i class="bi bi-${TURNS[id].icon}"></i> ${esc(TURNS[id].name)}</span>`
  : proxyBadge(profile(id));

/** Direct, then the saved profiles (the default starred), then the ways of taking turns, each as
 * its chip; the one chosen, checked, and in the button. */
function renderProxyPicker() {
  const { profiles, default: fallback } = state.proxies;
  const turns = profiles.length > 1 ? Object.keys(TURNS) : []; // with only Direct, nothing to spread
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
    && (selectedTool === "auto" ? links[t.id]?.length > 0 : t.id === selectedTool));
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
      <div class="tool-links small text-body-secondary text-truncate mb-1" data-links></div>
      <div class="d-flex flex-wrap gap-2 align-items-center">${essentials}</div>
      ${advanced ? `<div class="d-flex flex-wrap gap-2 align-items-center mt-2 ${open ? "" : "d-none"}">${advanced}</div>` : ""}
    </div>`;
  }).join("");
  applyCounts();
}

function applyCounts() {
  for (const group of document.querySelectorAll(".tool-group")) {
    const mine = links[group.dataset.tool] || [];
    const badge = group.querySelector("[data-count]");
    badge.textContent = plural(mine.length, "link");
    badge.classList.toggle("d-none", !mine.length);
    // Which links go to it: the first few, then how many more
    const listed = group.querySelector("[data-links]");
    listed.textContent = mine.slice(0, 3).map(short).join(" · ") + (mine.length > 3 ? ` · +${mine.length - 3} more` : "");
    listed.title = mine.slice(0, 20).join("\n") + (mine.length > 20 ? `\n… and ${mine.length - 20} more` : "");
  }
  // A file name only makes sense for a single curl download.
  const filename = document.querySelector('[data-tool="curl"][data-key="filename"]');
  if (filename) {
    filename.disabled = links.curl?.length > 1;
    filename.placeholder = links.curl?.length > 1 ? "auto (several links)" : "auto";
  }
  $("#detected").innerHTML = invalid
    ? `<i class="bi bi-exclamation-triangle"></i> ${plural(invalid, "line")} without a link: left in the box` : "";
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
  if (shownTools().map((t) => t.id).join(",") !== shownKey) renderOptions();
  else applyCounts();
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
  const options = structuredClone(values);
  const toCurl = selectedTool === "curl" ? urls.length : links.curl?.length || 0;
  if (options.curl && toCurl > 1) options.curl.filename = ""; // (a file name is one link's)
  $("#queue-btn").disabled = $("#paused-btn").disabled = true;
  try {
    const jobs = [];
    let targetGroup = groupChosen || null;
    for (let i = 0; i < urls.length; i += AT_ONCE) { // (in parts, as the API takes them)
      try {
        const part = await api("/jobs", {
          method: "POST",
          body: {
            urls: urls.slice(i, i + AT_ONCE),
            tool: selectedTool,
            proxy: proxyShown,
            cookies: $("#cookies-select").value || null,
            agent: $("#agent-select").value,
            options,
            paused,
            group: targetGroup,
          },
        });
        jobs.push(...part);
        if (targetGroup === "new" && part[0]?.group) targetGroup = part[0].group;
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
$("#urls").addEventListener("input", () => { renderGroupPicker(); detect(); });
$("#urls").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) submit(ev);
});
$("#group-select").addEventListener("change", (ev) => { groupChosen = ev.target.value; });

$("#tool-picker").addEventListener("change", (ev) => {
  selectedTool = ev.target.value;
  renderOptions();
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
  renderGroupPicker();
});
on("proxies", renderProxyPicker);
["groups", "group", "group_removed", "jobs", "job", "job_removed"].forEach((topic) => on(topic, renderGroupPicker));
