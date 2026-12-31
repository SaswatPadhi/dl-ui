// Settings modal: installed tool versions and their options' defaults, proxy profiles (add, edit,
// delete, default, downloads at once, a browser through one; whether each works: live.js), where dl-ui is
// signed in (and signing out here) and API tokens. (The speed limit and downloads at once, at its top: limits.js. Auto's pick: auto.js. The
// theme, in its title bar: main.js. The running tasks are the navbar's, and the server log theirs:
// tasks.js, serverlog.js.)

import { ask } from "./ask.js";
import { setOption, toolDefaults } from "./form.js";
import { openBrowser } from "./inspect.js";
import { dot, found, line, why } from "./live.js";
import { inSettings, valueOf } from "./options.js";
import { openPlugins } from "./plugins.js";
import { atOnce, on, proxyBadge, state, toolBadge } from "./state.js";
import { $, api, byName, clock, copyText, esc, toast } from "./util.js";

const settingsEl = $("#settings-modal");

let editing = null; // id of the profile being edited (its form in its card's place)
let adding = false; // or one being added (its form in the last row's place)
let picked = false; // a color or icon picked for the profile being added

/** A proxy URL that wraps after its scheme and its credentials, where it must wrap. */
const breakable = (url) => esc(url).replace("://", "://<wbr>").replace("@", "@<wbr>");

/** What the form's Test found: that it works, and what its check says (live.js), or why it doesn't. */
const testResult = (r) => (r.ok
  ? `<span class="text-success"><i class="bi bi-check-circle"></i> Works · ${found(r)}</span>`
  : `<span class="text-danger"><i class="bi bi-x-circle"></i> ${esc(why(r.error))}</span>`);

/** The form's Test: Bootstrap's spinner stands in for its icon meanwhile. */
async function runTest(btn, out, body) {
  const icon = btn.querySelector("i");
  const spinner = Object.assign(document.createElement("span"), { className: "spinner-border spinner-border-sm" });
  spinner.setAttribute("aria-hidden", "true");
  btn.disabled = true;
  if (icon) icon.replaceWith(spinner);
  out.classList.add("opacity-50");
  let result;
  try {
    result = testResult(await api("/proxies/test", { method: "POST", body }));
  } catch (e) {
    result = e.unreachable ? "" : testResult({ ok: false, error: e.message });
    if (e.unreachable) toast(e);
  } finally {
    btn.disabled = false;
    if (icon && spinner.isConnected) spinner.replaceWith(icon);
    out.classList.remove("opacity-50");
  }
  out.innerHTML = result;
}

const tool = (act, icon, title, tone = "secondary") => `<button type="button" class="btn btn-sm btn-outline-${tone}"
  data-act="${act}" title="${title}" aria-label="${title}"><i class="bi bi-${icon}"></i></button>`;

/** The focus, lost with what had it (a list drawn again: a token revoked, a profile made the
 * default): back on Settings, so that keys work there still (Esc, Tab). */
export function refocus() {
  if (settingsEl.classList.contains("show") && (!document.activeElement || document.activeElement === document.body)) {
    settingsEl.focus({ preventScroll: true });
  }
}

let quotaShown = ""; // the profiles' MEGA quotas as drawn
let quotaEnds = null; // (a timer: drawn again as the first ends)

/** Each profile, in Settings' own rows: its dot (whether it works now: live.js), its name, and ★ Default, or a star
 * that makes it the default; at the right, its browser, then edit and delete (Direct has neither), as wide as all
 * three, so that they line up. Under them its address and what its check found (or why it doesn't work); while
 * MEGA's transfer quota is used up on it, until when, which ↻ asks MEGA again (through it): until when now, or gone,
 * its MEGA downloads and previews, which waited for it, going on; then its limits: downloads at once, and lookups at
 * once (of sizes, and pictures and clips ahead of time). A profile being edited has its form in its place; one being
 * added, in the last row's (Add a profile). */
function renderProxies() {
  const held = Object.fromEntries(Object.entries(state.queue.mega_quota || {})
    .filter(([, until]) => new Date(until) > Date.now()));
  quotaShown = JSON.stringify(state.queue.mega_quota || {});
  clearTimeout(quotaEnds);
  const first = Math.min(...Object.values(held).map((until) => new Date(until) - Date.now()));
  if (Number.isFinite(first)) quotaEnds = setTimeout(renderProxies, first + 1000);
  const form = $("#proxy-form");
  $("#proxy-park").append(form); // (kept as it is, typed in, while the list's drawn anew)
  $("#proxy-list").innerHTML = state.proxies.profiles.map((p) => {
    const direct = p.id === "direct";
    const star = p.id === state.proxies.default
      ? '<span class="proxy-default"><i class="bi bi-star-fill"></i>Default</span>'
      : '<button type="button" class="btn btn-link proxy-star" data-act="default" title="Make default" aria-label="Make default"><i class="bi bi-star"></i></button>';
    const quota = held[p.id] ? `<div class="mega-quota text-host-emphasis">MEGA quota used up until ${esc(clock(held[p.id], true))}
      <button type="button" class="btn btn-link p-0" data-act="mega" title="Check again" aria-label="Check again"><i class="bi bi-arrow-clockwise"></i></button></div>` : "";
    return `<div class="list-group-item set-row-stack proxy-row" data-id="${esc(p.id)}">
      <div class="set-row-top">
        <div class="proxy-name">${dot(p.id)}${proxyBadge(p)}${star}</div>
        <div class="set-ctrl proxy-tools">${tool("browse", "window", "Open a browser through it")}${
          direct ? "" : `<div class="btn-group">${tool("edit", "pencil", "Edit")}${tool("delete", "trash3", "Delete", "danger")}</div>`}</div>
      </div>
      <div class="set-meta proxy-meta">
        <span class="set-desc${direct ? "" : " font-monospace proxy-url"}">${direct ? "No proxy" : breakable(p.url)}</span>
        <span class="set-desc" data-live-line="${esc(p.id)}">${line(p.id)}</span>
      </div>${quota}
      <div class="set-ctrl set-pair proxy-limits">
        <span class="set-pair-item"><span class="set-unit">Downloads</span>
          <div class="dropdown" data-limit="downloads">${atOnce(p.max_active, `Downloads at once via ${p.name}`, true)}</div></span>
        <span class="set-pair-item"><span class="set-unit">Lookups</span>
          <div class="dropdown" data-limit="lookups">${atOnce(p.lookups, `Lookups at once via ${p.name}: sizes, and previews ahead of time`, false, { icon: "search" })}</div></span>
      </div>
    </div>`;
  }).join("") + `<button type="button" class="list-group-item list-group-item-action proxy-add" data-act="add">
    <i class="bi bi-plus-lg"></i>Add a profile</button>`;
  const place = adding ? $("#proxy-list .proxy-add") : editing && $(`#proxy-list [data-id="${CSS.escape(editing)}"]`);
  if (place) place.replaceWith(form);
  else if (editing) resetForm(); // (it's gone meanwhile)
  refocus();
}

/** How a profile in the form will be shown, as it's typed in and picked; nothing, till it has a name. */
function previewed() {
  const name = $("#proxy-name").value.trim();
  const color = $("[name=proxy-color]:checked")?.value, icon = $("[name=proxy-icon]:checked")?.value;
  $("#proxy-form-chip").innerHTML = name && color && icon ? proxyBadge({ name, color, icon }) : "";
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

const CROSS = '<i class="bi bi-x-lg text-danger" aria-hidden="true"></i> ';

/** A tool's version, or of something that it runs on (a link to a page about that): a cross before it, if it's wrong. */
function versionOf({ name, version, url, wrong }) {
  const says = esc([name, version].filter(Boolean).join(" "));
  const shown = url ? `<a class="text-reset" href="${esc(url)}" target="_blank" rel="noopener">${says}</a>` : says;
  return `<span class="text-nowrap">${wrong ? CROSS : ""}${shown}</span>`;
}

let defaultsOpen = null; // the tool whose options' defaults are open: one at a time

/** A tool: its chip (and its plugins' button, if it takes some: how many it has, loaded or not); its version, with
 * those of what it runs on; what it does; and the plugins it loads, or what's wrong with it. Under them, folded as Auto
 * is, its options' defaults (new downloads', as this device remembers them), its first line the fold's. */
function toolRow(t) {
  const { parts = [], wrong = !t.version, problem = null } = t.status ?? {};
  const all = [{ version: t.version ?? "not installed", wrong }, ...parts].map(versionOf);
  const version = t.checked ? [all[0], all.slice(1).join(", ")].filter(Boolean).join(" · ") : "checking…";
  const bad = wrong || parts.some((part) => part.wrong);
  const plugins = problem ? `<div class="${bad ? "text-danger" : "text-body-secondary"}">${esc(problem)}</div>`
    : t.version && t.loaded_plugins?.length
      ? `<div class="text-body-secondary">Loaded plugins: ${t.loaded_plugins.map(esc).join(", ")}</div>` : "";
  const defaults = t.options.some(inSettings) ? toolDefaults(t, "def") : null;
  const open = defaults !== null && defaultsOpen === t.id;
  const line = `<span class="tool-marker" aria-hidden="true"></span><span class="tool-line">${toolBadge(t.id)}</span>`;
  const head = defaults === null ? `<div class="tool-head">${line}</div>`
    : `<button type="button" class="tool-head" data-defaults="${esc(t.id)}" aria-expanded="${open}"
        aria-controls="defaults-${esc(t.id)}" title="Default options">${line}</button>`;
  const many = t.plugins?.length ?? 0;
  const edit = t.plugin_kind ? `<button type="button" class="btn btn-sm btn-outline-secondary tool-plugins" data-plugins="${esc(t.id)}"><i
      class="bi bi-plugin" aria-hidden="true"></i> ${many} ${many === 1 ? "Plugin" : "Plugins"}</button>` : "";
  return `<div class="list-group-item tool-row">${head}${edit}
      <div class="tool-about"><div class="tool-version text-body-secondary">${version}</div>
        <div class="text-body-secondary">${esc(t.description)}</div>${plugins}</div>
      ${defaults === null ? "" : `<div id="defaults-${esc(t.id)}" class="tool-options"${open ? "" : " hidden"}>${defaults}</div>`}
    </div>`;
}

/** The tools, by their names, drawn again: the focus, if it was in there, where it was (a field's caret
 * too). */
function renderTools() {
  const list = $("#tool-list");
  const at = list.contains(document.activeElement) ? document.activeElement : null;
  const again = at?.id ? `#${CSS.escape(at.id)}` : at?.dataset.defaults ? `[data-defaults="${CSS.escape(at.dataset.defaults)}"]`
    : at?.dataset.plugins ? `[data-plugins="${CSS.escape(at.dataset.plugins)}"]` : null;
  const caret = at?.type === "text" ? [at.selectionStart, at.selectionEnd] : null;
  list.innerHTML = [...state.tools].sort((a, b) => byName(a.name, b.name)).map(toolRow).join("");
  const el = again && list.querySelector(again);
  if (el) {
    el.focus({ preventScroll: true });
    if (caret) el.setSelectionRange(...caret);
  } else if (at) refocus();
  $("#app-version").textContent = state.version;
}

$("#tool-list").addEventListener("click", (ev) => {
  const plugins = ev.target.closest("[data-plugins]")?.dataset.plugins;
  if (plugins) {
    openPlugins(state.tools.find((t) => t.id === plugins));
    return;
  }
  const tool = ev.target.closest("[data-defaults]")?.dataset.defaults;
  if (!tool) return;
  defaultsOpen = defaultsOpen === tool ? null : tool; // (the others' fold)
  renderTools();
});
$("#tool-list").addEventListener("input", (ev) => {
  const { tool, key, type } = ev.target.dataset;
  if (!key) return;
  setOption(tool, key, valueOf(ev.target));
  if (type !== "text") renderTools(); // may change which options show
});

/** No profile in the form: none edited or added, and what was typed or picked gone. */
function resetForm() {
  [editing, adding, picked] = [null, false, false];
  $("#proxy-form").reset();
  $("#proxy-form-result").innerHTML = "";
  renderPickers();
  previewed();
  renderProxies();
}

/** The form, with a profile to edit (or a new one: ``null``), in its place: the name's to type in. */
function opened(id) {
  const profile = id && state.proxies.profiles.find((p) => p.id === id);
  if (editing !== id || adding === !id) $("#proxy-form-result").innerHTML = "";
  [editing, adding] = [profile ? id : null, !profile];
  if (profile) {
    $("#proxy-name").value = profile.name;
    $("#proxy-url").value = profile.url;
    renderPickers(profile.color, profile.icon);
  }
  previewed();
  renderProxies();
  $("#proxy-name").focus();
}

async function saveSettings(body) {
  try {
    await api("/settings", { method: "PUT", body });
  } catch (e) {
    toast(e);
  }
}

$("#proxy-list").addEventListener("click", async (ev) => {
  if (ev.target.closest("[data-act='add']")) return opened(null);
  const row = ev.target.closest(".proxy-row");
  const choice = ev.target.closest("[data-count]"); // a limit: downloads at once, say
  const btn = ev.target.closest("[data-act]");
  if (!row || !(choice || btn)) return;
  const id = row.dataset.id;
  const profile = state.proxies.profiles.find((p) => p.id === id);
  if (choice) {
    const key = { downloads: "profile_max_active", lookups: "profile_lookups" };
    const limit = choice.closest("[data-limit]").dataset.limit;
    await saveSettings({ [key[limit]]: { [id]: Number(choice.dataset.count) || null } });
  } else if (btn.dataset.act === "default") {
    if (id !== state.proxies.default) await saveSettings({ default_proxy: id });
  } else if (btn.dataset.act === "browse") {
    openBrowser(profile);
  } else if (btn.dataset.act === "edit") {
    opened(id);
  } else if (btn.dataset.act === "mega") { // (the line, drawn anew as MEGA answers)
    const spinner = Object.assign(document.createElement("span"), { className: "spinner-border spinner-border-sm" });
    spinner.setAttribute("aria-hidden", "true");
    btn.disabled = true;
    btn.firstElementChild.replaceWith(spinner);
    try {
      await api(`/proxies/${id}/mega-quota/check`, { method: "POST" });
    } catch (e) {
      toast(e);
    } finally {
      renderProxies();
    }
  } else if (btn.dataset.act === "delete") {
    if (!await ask(`Delete the proxy profile “${profile.name}”?`, { ok: "Delete", danger: true })) return;
    try {
      await api(`/proxies/${id}`, { method: "DELETE" });
      if (editing === id) resetForm();
    } catch (e) {
      toast(e);
    }
  }
});

const NAME_MAX = 8; // the most characters in a profile's name, so that it fits a queue tab (as in the API)
$("#proxy-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const saveBtn = $("#proxy-save");
  if (saveBtn.disabled) return;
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
  if ([...body.name].length > NAME_MAX) { // (one named before names were this short)
    $("#proxy-form-result").innerHTML = `<span class="text-danger">Name must be at most ${NAME_MAX} characters</span>`;
    $("#proxy-name").focus();
    return;
  }
  saveBtn.disabled = true;
  try {
    if (editing) await api(`/proxies/${editing}`, { method: "PUT", body });
    else await api("/proxies", { method: "POST", body });
    resetForm();
  } catch (e) {
    if (e.unreachable) toast(e);
    else $("#proxy-form-result").innerHTML = `<span class="text-danger">${esc(e.message)}</span>`;
  } finally {
    saveBtn.disabled = false;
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

$("#proxy-cancel-edit").addEventListener("click", () => resetForm());
// A color or icon picked for a profile being added: kept, as its name and link are, as Settings
// closes and comes back.
for (const id of ["#proxy-colors", "#proxy-icons"]) {
  $(id).addEventListener("change", () => {
    picked = true;
    previewed();
  });
}
$("#proxy-name").addEventListener("input", previewed);

// --- API tokens ------------------------------------------------------------------

function renderTokens(tokens) {
  $("#token-list").innerHTML = tokens.length
    ? tokens.map((t) => `<div class="list-group-item d-flex align-items-center gap-2" data-token="${esc(t.id)}">
        <div class="flex-grow-1 min-w-0">
          <div class="fw-medium">${esc(t.name)}</div>
          <div class="small text-body-secondary"><span class="font-monospace">${esc(t.hint)}</span>
            · Created ${esc(clock(t.created_at))} · ${t.last_used_at ? `Last used ${esc(clock(t.last_used_at))}` : "Never used"}</div>
        </div>
        <button type="button" class="btn btn-sm btn-outline-danger" data-revoke title="Revoke" aria-label="Revoke ${esc(t.name)}">
          <i class="bi bi-trash3"></i></button>
      </div>`).join("")
    : `<div class="list-group-item small text-body-secondary">No tokens yet</div>`;
  refocus();
}

async function loadTokens() {
  const show = state.auth.enabled && state.auth.via === "session";
  $("#tokens-section").classList.toggle("d-none", !show);
  if (!show) return;
  try {
    renderTokens(await api("/auth/tokens"));
  } catch (e) {
    toast(e);
  }
}

$("#token-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const submitBtn = $("#token-form button[type='submit']");
  if (submitBtn?.disabled) return;
  const name = $("#token-name").value.trim();
  if (!name) {
    $("#token-name").focus();
    return;
  }
  if (submitBtn) submitBtn.disabled = true;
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
      <pre class="mb-0 small token-example"><code>curl -H 'Authorization: Bearer ${esc(created.token)}' \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://…"}' \
  ${esc(apiBase)}</code></pre>`;
    box.classList.remove("d-none");
    await loadTokens();
  } catch (e) {
    toast(e);
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
});

$("#token-created").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-copy]");
  if (!btn) return;
  const input = $("#token-created input");
  if (await copyText(btn, input.value)) return;
  input.focus();
  input.select(); // (to copy it from there)
});

$("#token-list").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-revoke]");
  if (!btn) return;
  const row = btn.closest("[data-token]");
  const name = row.querySelector(".fw-medium").textContent;
  if (!await ask(`Revoke the API token “${name}”? Scripts using it will stop working.`, { ok: "Revoke", danger: true })) return;
  try {
    await api(`/auth/tokens/${row.dataset.token}`, { method: "DELETE" });
    await loadTokens();
  } catch (e) {
    toast(e);
  }
});

// --- where dl-ui is signed in ----------------------------------------------------------

/** "Chrome on Android", from a browser's User-Agent. */
function device(agent) {
  const browser = [["SamsungBrowser", "Samsung Internet"], ["Edg", "Edge"], ["Firefox", "Firefox"], ["FxiOS", "Firefox"],
    ["CriOS", "Chrome"], ["Chrome", "Chrome"], ["Safari", "Safari"]].find(([key]) => agent.includes(key))?.[1];
  const system = [["Android", "Android"], ["iPhone", "iPhone"], ["iPad", "iPad"], ["Mac OS X", "macOS"],
    ["Windows", "Windows"], ["CrOS", "ChromeOS"], ["Linux", "Linux"]].find(([key]) => agent.includes(key))?.[1];
  if (browser && system) return `${browser} on ${system}`;
  return browser || system || (agent ? agent.slice(0, 60) : "Unknown browser");
}

const deviceIcon = (agent) => (/iPhone|Android.*Mobile/.test(agent) ? "phone" : /iPad|Android/.test(agent) ? "tablet" : "laptop");

// Where dl-ui is signed in: this browser first (signing out here at its right; when it was last seen, now,
// not said), then the others, last seen first, each with its own sign-out; those beyond the first few,
// folded (a private window's sign-in stays until it's unused for DLUI_SESSION_DAYS).
const SESSIONS_SHOWN = 4;
let allSessions = false; // the folded ones shown too

function renderSessions(sessions) {
  sessions = [...sessions.filter((s) => s.current), ...sessions.filter((s) => !s.current)];
  const folded = allSessions ? [] : sessions.splice(sessions.length > SESSIONS_SHOWN + 1 ? SESSIONS_SHOWN : Infinity);
  const more = folded.length ? `<button type="button" class="list-group-item list-group-item-action small text-body-secondary"
    data-more>Show ${folded.length} more, last seen ${esc(clock(folded[0].last_seen_at))} or before</button>` : "";
  $("#session-list").innerHTML = sessions.map((s) => `<div class="list-group-item d-flex align-items-center gap-2" data-session="${esc(s.id)}">
      <i class="bi bi-${deviceIcon(s.user_agent)} text-body-secondary"></i>
      <div class="flex-grow-1 min-w-0">
        <div class="fw-medium text-truncate" title="${esc(s.user_agent)}">${esc(device(s.user_agent))}${s.current
          ? ' <span class="badge rounded-pill text-bg-success">This device</span>' : ""}</div>
        ${s.created_at ? `<div class="small text-body-secondary">Signed in ${esc(clock(s.created_at))}${s.current
          ? "" : ` · Last seen ${esc(clock(s.last_seen_at))}`}</div>` : ""}
      </div>
      ${s.current ? `<button type="button" class="btn btn-sm btn-outline-secondary text-nowrap" data-logout
        title="Sign out" aria-label="Sign out"><i class="bi bi-box-arrow-right"></i><span class="d-none d-sm-inline"> Sign out</span></button>` : `<button type="button" class="btn btn-sm btn-outline-danger" data-end
        title="Sign out" aria-label="Sign out ${esc(device(s.user_agent))}"><i class="bi bi-box-arrow-right"></i></button>`}
    </div>`).join("") + more;
  $("#sessions-end").classList.toggle("d-none", !sessions.some((s) => !s.current));
  refocus();
}

async function loadSessions() {
  const show = state.auth.enabled && state.auth.via === "session";
  $("#sessions-section").classList.toggle("d-none", !show);
  if (!show) return;
  try {
    renderSessions(await api("/auth/sessions"));
  } catch (e) {
    toast(e);
    // (signing out here, still: this browser alone)
    if (!$("#session-list [data-logout]")) renderSessions([{ id: "", current: true, user_agent: navigator.userAgent }]);
  }
}

$("#session-list").addEventListener("click", async (ev) => {
  if (ev.target.closest("[data-logout]")) return document.dispatchEvent(new CustomEvent("dlui:logout")); // (main.js)
  if (ev.target.closest("[data-more]")) {
    allSessions = true;
    return loadSessions();
  }
  const row = ev.target.closest("[data-end]")?.closest("[data-session]");
  if (!row) return;
  const name = row.querySelector(".fw-medium").textContent.trim();
  if (!await ask(`Sign out “${name}”? It will need to sign in again.`, { ok: "Sign out", danger: true })) return;
  try {
    await api(`/auth/sessions/${row.dataset.session}`, { method: "DELETE" });
  } catch (e) {
    toast(e);
  }
  loadSessions();
});

$("#sessions-end").addEventListener("click", async () => {
  if (!await ask("Sign out all other devices? They will need to sign in again.", { ok: "Sign out", danger: true })) return;
  try {
    await api("/auth/sessions", { method: "DELETE" });
  } catch (e) {
    toast(e);
  }
  loadSessions();
});

$("#settings-nav").addEventListener("shown.bs.tab", () => {
  settingsEl.querySelector(".settings-pane").scrollTop = 0;
});

settingsEl.addEventListener("show.bs.modal", async () => {
  const account = state.auth.enabled && state.auth.via === "session";
  const accountTab = $("#tab-btn-account");
  accountTab.classList.toggle("d-none", !account);
  if (!account && accountTab.classList.contains("active")) {
    bootstrap.Tab.getOrCreateInstance($("#tab-btn-downloads")).show();
  }
  if (!editing && !picked) renderPickers(); // (a profile's next color; not one being added's, as picked)
  renderProxies();
  renderTools();
  $("#token-created").classList.add("d-none"); // (a new token is shown once)
  allSessions = false; // (folded again)
  loadSessions();
  loadTokens();
  try {
    let was;
    let tools;
    do { // (again, if they changed meanwhile, as dl-ui's browser stopped, say: the answer may be from before)
      was = state.tools;
      tools = await api("/tools"); // versions are detected after startup
    } while (state.tools !== was);
    state.tools = tools;
    renderTools();
  } catch { /* keep what we have */ }
});

settingsEl.addEventListener("hidden.bs.modal", () => {
  if (editing) resetForm();
});


on("proxies", renderProxies);
on("queue", () => { // (as a profile's MEGA quota changes: not each time the queue's does)
  if (JSON.stringify(state.queue.mega_quota || {}) !== quotaShown) renderProxies();
});
on("tools", renderTools);
