// The add form: URLs, tool, proxy profile, cookies and per-tool options.
// Essentials are always visible with defaults; advanced options sit behind one
// "More" tap. Choices are remembered in localStorage.

import { on, state, toolName } from "./state.js";
import { $, api, chipClass, debounce, esc, storage, toast } from "./util.js";

const KEY = "dlui.form.v1";
const saved = storage.get(KEY, {});
const values = {}; // tool id -> { option key -> value }
const expanded = new Set(saved.expanded || []);
let selectedTool = saved.tool || "auto";
let proxyChosen = saved.proxy || null; // explicit pick; null = follow the default
let counts = {}; // tool id -> number of URLs that will use it
let invalid = 0;
let resolveSeq = 0;

const urlLines = () => $("#urls").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
const isUrl = (s) => /^https?:\/\/[^\s/]+/i.test(s);

function remember() {
  storage.set(KEY, {
    tool: selectedTool,
    proxy: proxyChosen,
    cookies: $("#cookies-select").value || null,
    options: values,
    expanded: [...expanded],
  });
}

function initValues() {
  for (const tool of state.tools) {
    const current = values[tool.id] || saved.options?.[tool.id] || {};
    const next = {};
    for (const spec of tool.options) {
      const v = current[spec.key];
      const okChoice = spec.type !== "select" || spec.choices.some((c) => c.value === v);
      next[spec.key] = v === undefined || !okChoice ? spec.default : v;
    }
    values[tool.id] = next;
  }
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

function renderProxySelect() {
  const ids = state.proxies.profiles.map((p) => p.id);
  const pick = proxyChosen && ids.includes(proxyChosen) ? proxyChosen : state.proxies.default;
  $("#proxy-select").innerHTML = state.proxies.profiles
    .map((p) => `<option value="${esc(p.id)}" ${p.id === pick ? "selected" : ""}>${esc(p.name)}${
      p.id === state.proxies.default ? " ★" : ""}</option>`)
    .join("");
}

function renderCookies() {
  const sel = $("#cookies-select");
  const current = sel.value || saved.cookies || "";
  $("#cookies-wrap").classList.toggle("d-none", state.cookies.length === 0);
  sel.innerHTML = `<option value="">None</option>` + state.cookies
    .map((c) => `<option value="${esc(c)}" ${c === current ? "selected" : ""}>${esc(c)}</option>`)
    .join("");
}

const visible = (tool, spec) =>
  Object.entries(spec.show_if || {}).every(([k, allowed]) => allowed.includes(values[tool.id][k]));

function control(tool, spec) {
  const id = `opt-${tool.id}-${spec.key}`;
  const v = values[tool.id][spec.key];
  const title = spec.help ? ` title="${esc(spec.help)}"` : "";
  const data = `data-tool="${esc(tool.id)}" data-key="${esc(spec.key)}" data-type="${spec.type}"`;
  const label = `<label class="form-label small text-body-secondary mb-0" for="${id}">${esc(spec.label)}</label>`;
  if (spec.type === "bool") {
    return `<div class="opt form-check form-switch mb-1"${title}>
      <input class="form-check-input" type="checkbox" role="switch" id="${id}" ${data} ${v ? "checked" : ""}>
      <label class="form-check-label small" for="${id}">${esc(spec.label)}</label></div>`;
  }
  if (spec.type === "select") {
    const opts = spec.choices
      .map((c) => `<option value="${esc(c.value)}" ${String(v) === String(c.value) ? "selected" : ""}>${esc(c.label)}</option>`)
      .join("");
    return `<div class="opt"${title}>${label}<select class="form-select form-select-sm" id="${id}" ${data}>${opts}</select></div>`;
  }
  const size = spec.max_length > 250 ? " wide" : " narrow";
  const extra = spec.type === "int"
    ? `type="number" ${spec.min != null ? `min="${spec.min}"` : ""} ${spec.max != null ? `max="${spec.max}"` : ""}`
    : `type="text" maxlength="${spec.max_length}"`;
  return `<div class="opt${size}"${title}>${label}<input class="form-control form-control-sm" id="${id}" ${data} ${extra}
      value="${esc(v ?? "")}" placeholder="${esc(spec.placeholder || "")}" autocapitalize="off" autocorrect="off"></div>`;
}

/** Tools whose options are shown: the chosen one, or (Auto) the detected ones. */
function shownTools() {
  const tools = selectedTool === "auto"
    ? state.tools.filter((t) => (counts[t.id] || 0) > 0)
    : state.tools.filter((t) => t.id === selectedTool);
  return tools.filter((t) => t.options.length);
}

/** One line describing the current essential choices of every tool. */
function summary() {
  return state.tools.filter((t) => t.options.length).map((t) => {
    const bits = t.options.filter((o) => !o.advanced && visible(t, o)).map((o) => {
      const v = values[t.id][o.key];
      if (o.type === "select") return o.choices.find((c) => c.value === v)?.label;
      if (o.type === "bool") return v ? o.label.toLowerCase() : null;
      return v ? `${o.label.toLowerCase()} ${v}` : null;
    }).filter(Boolean);
    return `<span class="text-nowrap"><span class="badge rounded-pill tool-chip ${chipClass(t.id)}">${esc(t.name)}</span>
      ${esc(bits.join(", ") || "defaults")}</span>`;
  }).join(" ");
}

let shownKey = "";

function renderOptions() {
  const tools = shownTools();
  shownKey = tools.map((t) => t.id).join(",");
  if (!tools.length) {
    $("#tool-options").innerHTML = `<div class="small text-body-secondary d-flex flex-wrap gap-2 align-items-center">
      <span>Options for the detected tool show up here.</span>${summary()}</div>`;
    applyCounts();
    return;
  }
  $("#tool-options").innerHTML = tools.map((t) => {
    const essentials = t.options.filter((o) => !o.advanced && visible(t, o));
    const advanced = t.options.filter((o) => o.advanced && visible(t, o));
    const open = expanded.has(t.id);
    const more = t.options.some((o) => o.advanced)
      ? `<button type="button" class="btn btn-link btn-sm p-0 ms-auto small text-decoration-none" data-more="${esc(t.id)}">
           ${open ? "Less" : "More"} <i class="bi bi-chevron-${open ? "up" : "down"}"></i></button>`
      : "";
    return `<div class="tool-group" data-tool="${esc(t.id)}">
      <div class="group-head d-flex align-items-center gap-2 mb-1">
        <span class="small fw-semibold">${esc(t.name)}</span>
        <span class="badge rounded-pill tool-chip ${chipClass(t.id)} d-none" data-count></span>${more}
      </div>
      <div class="d-flex flex-wrap gap-2 align-items-end">${essentials.map((o) => control(t, o)).join("")}</div>
      ${advanced.length ? `<div class="d-flex flex-wrap gap-2 align-items-end mt-2 ${open ? "" : "d-none"}">${advanced.map((o) => control(t, o)).join("")}</div>` : ""}
    </div>`;
  }).join("");
  applyCounts();
}

function applyCounts() {
  for (const group of document.querySelectorAll(".tool-group")) {
    const n = counts[group.dataset.tool] || 0;
    const badge = group.querySelector("[data-count]");
    badge.textContent = `${n} link${n === 1 ? "" : "s"}`;
    badge.classList.toggle("d-none", !n);
  }
  // A filename only makes sense for a single curl download.
  const filename = document.querySelector('[data-tool="curl"][data-key="filename"]');
  if (filename) {
    const several = (counts.curl || 0) > 1;
    filename.disabled = several;
    filename.placeholder = several ? "auto (several links)" : "auto";
  }
  const parts = Object.entries(counts).map(([t, n]) =>
    `<span class="badge rounded-pill tool-chip ${chipClass(t)}">${esc(toolName(t))}${n > 1 ? " ×" + n : ""}</span>`);
  if (invalid) {
    parts.push(`<span class="text-warning-emphasis"><i class="bi bi-exclamation-triangle"></i> ${invalid} line${
      invalid > 1 ? "s aren't links" : " isn't a link"}</span>`);
  }
  $("#detected").innerHTML = parts.length
    ? `<span>${selectedTool === "auto" ? "Detected" : "Using"}:</span>${parts.join("")}` : "";
}

// --- detection ---------------------------------------------------------------------

const detect = debounce(async () => {
  const lines = urlLines();
  const seq = ++resolveSeq;
  const next = {};
  let bad = 0;
  if (lines.length && selectedTool !== "auto") {
    for (const line of lines) {
      if (isUrl(line)) next[selectedTool] = (next[selectedTool] || 0) + 1;
      else bad++;
    }
  } else if (lines.length) {
    try {
      const res = await api("/resolve", { method: "POST", body: { urls: lines.slice(0, 500) } });
      for (const r of res) {
        if (r.tool) next[r.tool] = (next[r.tool] || 0) + 1;
        else bad++;
      }
    } catch { /* detection is only a hint */ }
  }
  if (seq !== resolveSeq) return; // a newer edit superseded this one
  counts = next;
  invalid = bad;
  const key = shownTools().map((t) => t.id).join(",");
  if (key !== shownKey) renderOptions();
  else applyCounts();
}, 250);

// --- submit --------------------------------------------------------------------------

async function submit(ev) {
  ev?.preventDefault();
  const urls = urlLines();
  if (!urls.length) {
    $("#urls").focus();
    return;
  }
  const options = {};
  for (const t of state.tools) options[t.id] = { ...values[t.id] };
  if (options.curl && (counts.curl || 0) > 1) options.curl.filename = "";
  const btn = $("#queue-btn");
  btn.disabled = true;
  try {
    const jobs = await api("/jobs", {
      method: "POST",
      body: {
        urls,
        tool: selectedTool,
        proxy: $("#proxy-select").value || null,
        cookies: $("#cookies-select").value || null,
        options,
      },
    });
    toast(`Queued ${jobs.length} download${jobs.length === 1 ? "" : "s"}`, "success");
    $("#urls").value = "";
    autosize();
    counts = {};
    invalid = 0;
    renderOptions();
    remember();
  } catch (e) {
    toast(e.message);
  } finally {
    btn.disabled = false;
  }
}

// --- wiring ---------------------------------------------------------------------------

/** Grow the URL box with its content (up to a limit), so pasted links stay visible. */
function autosize() {
  const box = $("#urls");
  box.style.height = "auto";
  box.style.height = `${Math.min(box.scrollHeight + 2, 280)}px`;
}

$("#add-form").addEventListener("submit", submit);
$("#urls").addEventListener("input", () => {
  autosize();
  detect();
});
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
  remember();
});
$("#cookies-select").addEventListener("change", remember);

const opts = $("#tool-options");
opts.addEventListener("click", (ev) => {
  const more = ev.target.closest("[data-more]");
  if (!more) return;
  const id = more.dataset.more;
  if (expanded.has(id)) expanded.delete(id);
  else expanded.add(id);
  renderOptions();
  remember();
});
opts.addEventListener("input", (ev) => {
  const el = ev.target;
  if (!el.dataset.key || el.dataset.type === "bool" || el.dataset.type === "select") return;
  values[el.dataset.tool][el.dataset.key] = el.dataset.type === "int" ? Number(el.value) : el.value;
  remember();
});
opts.addEventListener("change", (ev) => {
  const el = ev.target;
  if (!el.dataset.key) return;
  const t = el.dataset.type;
  values[el.dataset.tool][el.dataset.key] = t === "bool" ? el.checked : t === "int" ? Number(el.value) : el.value;
  if (t === "bool" || t === "select") renderOptions(); // may change which options show
  remember();
});

if (window.isSecureContext && navigator.clipboard?.readText) {
  const paste = $("#paste-btn");
  paste.classList.remove("d-none");
  paste.addEventListener("click", async () => {
    try {
      const text = (await navigator.clipboard.readText()).trim();
      if (!text) return;
      const box = $("#urls");
      box.value = box.value.trim() ? `${box.value.trim()}\n${text}` : text;
      autosize();
      detect();
    } catch (e) {
      toast(`Couldn't read the clipboard: ${e.message}`, "secondary");
    }
  });
}

on("tools", () => {
  initValues();
  renderToolPicker();
  renderOptions();
  renderCookies();
});
on("proxies", renderProxySelect);
