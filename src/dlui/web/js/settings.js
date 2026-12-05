// Settings modal: the server log and running tasks (windows of their own), proxy profiles (add,
// edit, delete, default, downloads at once, test), API tokens and installed tool versions.

import { openServerLog } from "./serverlog.js";
import { atOnce, on, proxyBadge, state } from "./state.js";
import { openTasks, taskCount } from "./tasks.js";
import { $, api, clock, esc, toast } from "./util.js";

const settingsEl = $("#settings-modal");

let editing = null; // id of the profile being edited, or null when adding

/** Emoji flag for a two-letter country code, e.g. "DE". */
const flag = (code) => (/^[A-Z]{2}$/i.test(code || "")
  ? String.fromCodePoint(...[...code.toUpperCase()].map((c) => 0x1f1a5 + c.charCodeAt(0))) : "");

/** A proxy URL that wraps after its scheme and its credentials, where it must wrap. */
const breakable = (url) => esc(url).replace("://", "://<wbr>").replace("@", "@<wbr>");

/** "320 ms", or "1.4 s". */
const took = (s) => (s < 1 ? `${Math.max(1, Math.round(s * 1000))} ms` : `${s.toFixed(1)} s`);

function testResult(r) {
  if (!r.ok) return `<span class="text-danger"><i class="bi bi-x-circle"></i> ${esc(r.error || "Failed")}</span>`;
  const where = [r.ip && `exit IP ${esc(r.ip)}`,
    r.place && `${flag(r.country_code)} ${esc(r.place)}`, r.org && esc(r.org), took(r.seconds)];
  return `<span class="text-success"><i class="bi bi-check-circle"></i> Works · ${where.filter(Boolean).join(" · ")}</span>`;
}

/** Bootstrap's spinner stands in for the arrow while testing, and the result then takes the last one's place. */
async function runTest(btn, out, body) {
  const arrow = btn.querySelector("i");
  const spinner = Object.assign(document.createElement("span"), { className: "spinner-border spinner-border-sm" });
  spinner.setAttribute("aria-hidden", "true");
  btn.disabled = true;
  arrow.replaceWith(spinner);
  out.classList.add("opacity-50");
  try {
    out.innerHTML = testResult(await api("/proxies/test", { method: "POST", body }));
  } catch (e) {
    out.innerHTML = testResult({ ok: false, error: e.message });
  } finally {
    btn.disabled = false;
    spinner.replaceWith(arrow);
    out.classList.remove("opacity-50");
  }
}

const tool = (act, icon, title, tone = "secondary") => `<button type="button" class="btn btn-sm btn-outline-${tone}"
  data-act="${act}" title="${title}" aria-label="${title}"><i class="bi bi-${icon}"></i></button>`;

/** Each profile: a star, the default's filled (tap another to make it the default), its badge, then
 * the same tools in every row: downloads at once, test, edit, delete. Under it, its URL. */
function renderProxies() {
  $("#proxy-list").innerHTML = state.proxies.profiles.map((p) => {
    const star = p.id === state.proxies.default;
    return `<div class="list-group-item proxy-row" data-id="${esc(p.id)}">
      <button type="button" class="btn btn-link star${star ? " on" : ""}" data-act="default"
        title="${star ? "The default" : "Make it the default"}" aria-label="${star ? "The default" : "Make it the default"}"
        aria-pressed="${star}"><i class="bi bi-star${star ? "-fill" : ""}"></i></button>
      <div class="name">${proxyBadge(p)}</div>
      <div class="tools">
        <div class="dropdown">${atOnce(p.max_active, `Downloads at once via ${p.name}`, true)}</div>
        ${tool("test", "arrow-clockwise", "Test: exit IP and location")}
        ${p.id === "direct" ? "" : tool("edit", "pencil", "Edit") + tool("delete", "trash3", "Delete", "danger")}
      </div>
      <div class="url text-body-secondary">${p.id === "direct" ? "No proxy" : `<span class="font-monospace">${breakable(p.url)}</span>`}</div>
      <div class="proxy-test" data-result></div>
    </div>`;
  }).join("");
}

/** Color and icon choices in the profile form; new profiles start with an unused color. */
function renderPickers(color, icon) {
  const { colors, icons, profiles } = state.proxies;
  color ||= colors.find((c) => !profiles.some((p) => p.color === c)) || colors[0];
  icon ||= icons[0];
  $("#proxy-colors").innerHTML = colors.map((c) => `<input type="radio" class="btn-check" name="proxy-color"
      id="color-${c}" value="${c}" ${c === color ? "checked" : ""}>
    <label class="swatch proxy-${c}" for="color-${c}" title="${c}"></label>`).join("");
  $("#proxy-icons").innerHTML = icons.map((i) => `<input type="radio" class="btn-check" name="proxy-icon"
      id="icon-${i}" value="${i}" ${i === icon ? "checked" : ""}>
    <label class="btn btn-outline-secondary" for="icon-${i}" title="${i}"><i class="bi bi-${i}"></i></label>`).join("");
}

function renderTools() {
  $("#tool-list").innerHTML = state.tools.map((t) => `<div class="list-group-item px-0">
      <div class="d-flex justify-content-between gap-2">
        <a class="fw-medium" href="${esc(t.homepage)}" target="_blank" rel="noopener">${esc(t.name)}</a>
        <span class="text-body-secondary">${t.version ? esc(t.version)
          : t.checked ? '<span class="text-danger">not installed</span>' : "checking…"}</span>
      </div>
      <div class="text-body-secondary">${esc(t.description)}</div>
    </div>`).join("");
  $("#app-version").textContent = state.version;
}

/** Adding a profile again, rather than editing one; folded away with ``fold``. */
function resetForm(fold = false) {
  editing = null;
  if (fold) $("#proxy-add").open = false;
  $("#proxy-form").reset();
  $("#proxy-form-title").textContent = "Add a profile";
  $("#proxy-save").textContent = "Save";
  $("#proxy-cancel-edit").classList.add("d-none");
  $("#proxy-form-result").innerHTML = "";
  renderPickers();
}

async function saveSettings(body) {
  try {
    await api("/settings", { method: "PUT", body });
  } catch (e) {
    toast(e.message);
  }
}

$("#proxy-list").addEventListener("click", async (ev) => {
  const row = ev.target.closest("[data-id]");
  const choice = ev.target.closest("[data-count]"); // downloads at once
  const btn = ev.target.closest("[data-act]");
  if (!row || !(choice || btn)) return;
  const id = row.dataset.id;
  const profile = state.proxies.profiles.find((p) => p.id === id);
  if (choice) {
    await saveSettings({ profile_max_active: { [id]: Number(choice.dataset.count) || null } });
  } else if (btn.dataset.act === "default") {
    if (id !== state.proxies.default) await saveSettings({ default_proxy: id });
  } else if (btn.dataset.act === "test") {
    await runTest(btn, row.querySelector("[data-result]"), { id });
  } else if (btn.dataset.act === "edit") {
    editing = id;
    $("#proxy-name").value = profile.name;
    $("#proxy-url").value = profile.url;
    renderPickers(profile.color, profile.icon);
    $("#proxy-form-title").textContent = `Edit “${profile.name}”`;
    $("#proxy-save").textContent = "Save changes";
    $("#proxy-cancel-edit").classList.remove("d-none");
    $("#proxy-form-result").innerHTML = "";
    $("#proxy-add").open = true;
    $("#proxy-name").focus();
  } else if (btn.dataset.act === "delete") {
    if (!confirm(`Delete the proxy profile “${profile.name}”?`)) return;
    try {
      await api(`/proxies/${id}`, { method: "DELETE" });
      if (editing === id) resetForm(true);
    } catch (e) {
      toast(e.message);
    }
  }
});

$("#proxy-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const body = {
    name: $("#proxy-name").value.trim(),
    url: $("#proxy-url").value.trim(),
    color: $("[name=proxy-color]:checked")?.value,
    icon: $("[name=proxy-icon]:checked")?.value,
  };
  if (!body.name || !body.url) {
    $("#proxy-form-result").innerHTML = `<span class="text-danger">Name and URL are required</span>`;
    return;
  }
  try {
    if (editing) await api(`/proxies/${editing}`, { method: "PUT", body });
    else await api("/proxies", { method: "POST", body });
    toast(editing ? "Profile updated" : "Profile added", "success");
    resetForm(true);
  } catch (e) {
    $("#proxy-form-result").innerHTML = `<span class="text-danger">${esc(e.message)}</span>`;
  }
});

$("#proxy-form-test").addEventListener("click", async () => {
  const url = $("#proxy-url").value.trim();
  const out = $("#proxy-form-result");
  if (!url) {
    out.innerHTML = `<span class="text-danger">Enter a proxy URL first</span>`;
    return;
  }
  await runTest($("#proxy-form-test"), out, { url, id: editing });
});

$("#proxy-cancel-edit").addEventListener("click", () => resetForm(true));
// Folded while editing a profile: that's cancelled too.
$("#proxy-add").addEventListener("toggle", () => {
  if (!$("#proxy-add").open && editing) resetForm();
});

// --- API tokens ------------------------------------------------------------------

function renderTokens(tokens) {
  $("#token-list").innerHTML = tokens.length
    ? tokens.map((t) => `<div class="list-group-item d-flex align-items-center gap-2" data-token="${esc(t.id)}">
        <div class="flex-grow-1 min-w-0">
          <div class="fw-medium">${esc(t.name)}</div>
          <div class="small text-body-secondary"><span class="font-monospace">${esc(t.hint)}</span>
            · created ${esc(clock(t.created_at))} · ${t.last_used_at ? `last used ${esc(clock(t.last_used_at))}` : "never used"}</div>
        </div>
        <button type="button" class="btn btn-sm btn-outline-danger" data-revoke title="Revoke" aria-label="Revoke ${esc(t.name)}">
          <i class="bi bi-trash3"></i></button>
      </div>`).join("")
    : `<div class="list-group-item small text-body-secondary">No tokens yet.</div>`;
}

async function loadTokens() {
  const show = state.auth.enabled && state.auth.via === "session";
  $("#tokens-section").classList.toggle("d-none", !show);
  if (!show) return;
  try {
    renderTokens(await api("/auth/tokens"));
  } catch (e) {
    toast(e.message);
  }
}

$("#token-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const name = $("#token-name").value.trim();
  if (!name) {
    $("#token-name").focus();
    return;
  }
  try {
    const created = await api("/auth/tokens", { method: "POST", body: { name } });
    $("#token-name").value = "";
    const apiBase = new URL("api/jobs", document.baseURI).href;
    const box = $("#token-created");
    box.innerHTML = `<div class="fw-medium mb-1">Token “${esc(created.name)}” created. Copy it now; it won't be shown again.</div>
      <div class="input-group input-group-sm mb-2">
        <input class="form-control font-monospace token-value" value="${esc(created.token)}" readonly aria-label="New API token">
        <button class="btn btn-outline-secondary" type="button" data-copy title="Copy"><i class="bi bi-clipboard"></i></button>
      </div>
      <div class="text-body-secondary">Example:</div>
      <pre class="mb-0 small"><code>curl -H 'Authorization: Bearer ${esc(created.token)}' \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://…"}' ${esc(apiBase)}</code></pre>`;
    box.classList.remove("d-none");
    await loadTokens();
  } catch (e) {
    toast(e.message);
  }
});

$("#token-created").addEventListener("click", async (ev) => {
  if (!ev.target.closest("[data-copy]")) return;
  const input = $("#token-created input");
  try {
    await navigator.clipboard.writeText(input.value);
    toast("Token copied", "success");
  } catch {
    input.select();
    toast("Token selected; copy it with Ctrl+C", "secondary");
  }
});

$("#token-list").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-revoke]");
  if (!btn) return;
  const row = btn.closest("[data-token]");
  const name = row.querySelector(".fw-medium").textContent;
  if (!confirm(`Revoke the API token “${name}”? Scripts using it will stop working.`)) return;
  try {
    await api(`/auth/tokens/${row.dataset.token}`, { method: "DELETE" });
    await loadTokens();
  } catch (e) {
    toast(e.message);
  }
});

// --- the server log and running tasks: each opens in Settings' place, and Settings again as it
// closes (so does the back button: one step at a time) ---------------------------------------

function openOver(open) {
  settingsEl.addEventListener("hidden.bs.modal", () => {
    const back = () => {
      if (!$("#app-view").classList.contains("d-none")) bootstrap.Modal.getOrCreateInstance(settingsEl).show();
    };
    open().addEventListener("hidden.bs.modal", back, { once: true });
  }, { once: true });
  bootstrap.Modal.getOrCreateInstance(settingsEl).hide();
}

$("#open-server-log").addEventListener("click", () => openOver(openServerLog));
$("#open-tasks").addEventListener("click", () => openOver(openTasks));

/** How many tasks are under way or waiting, beside "Running tasks". */
async function countTasks() {
  const count = await taskCount().catch(() => 0);
  $("#tasks-count").textContent = count;
  $("#tasks-count").classList.toggle("d-none", !count);
}

settingsEl.addEventListener("show.bs.modal", async () => {
  countTasks();
  renderProxies();
  if (!editing) renderPickers();
  renderTools();
  $("#token-created").classList.add("d-none");
  loadTokens();
  try {
    state.tools = await api("/tools"); // versions are detected after startup
    renderTools();
  } catch { /* keep what we have */ }
});

on("proxies", renderProxies);
on("tools", renderTools);
