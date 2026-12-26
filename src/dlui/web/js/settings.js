// Settings modal: installed tool versions and their options' defaults, proxy profiles (add, edit,
// delete, default, downloads at once, test), where dl-ui is signed in (and signing out here) and API
// tokens. (The speed limit and downloads at once, at its top: limits.js. Auto's pick: auto.js. The
// theme, in its title bar: main.js. The running tasks are the navbar's, and the server log theirs:
// tasks.js, serverlog.js.)

import { ask } from "./ask.js";
import { setOption, toolDefaults } from "./form.js";
import { inSettings, valueOf } from "./options.js";
import { atOnce, LOOKUP_VIDEOS, on, proxyBadge, state, toolBadge } from "./state.js";
import { $, api, byName, clock, copyText, esc, toast } from "./util.js";

const settingsEl = $("#settings-modal");

let editing = null; // id of the profile being edited, or null when adding
let picked = false; // a color or icon picked for the profile being added
const tested = new Map(); // profile id -> its last test's result, shown again as the list is redrawn
const testing = new Set(); // profile ids currently running a proxy test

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

/** Bootstrap's spinner stands in for the icon while testing, and the result then takes the last
 * one's place (a saved profile's: kept, as the list is redrawn meanwhile or later). */
async function runTest(btn, out, body, id = null) {
  if (id) testing.add(id);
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
    if (e.unreachable) toast(e.message);
  } finally {
    if (id) testing.delete(id);
    if (btn.isConnected) {
      btn.disabled = false;
      if (icon && spinner.isConnected) spinner.replaceWith(icon);
      out.classList.remove("opacity-50");
    }
  }
  if (id) {
    tested.set(id, result);
    const row = $(`#proxy-list [data-id="${CSS.escape(id)}"]`);
    if (row) {
      const liveBtn = row.querySelector('[data-act="test"]');
      if (liveBtn) {
        liveBtn.disabled = false;
        liveBtn.innerHTML = '<i class="bi bi-activity"></i>';
      }
      out = row.querySelector("[data-result]") || out;
      out.classList.remove("opacity-50");
    }
  }
  out.innerHTML = result;
}

const tool = (act, icon, title, tone = "secondary", busy = false) => `<button type="button" class="btn btn-sm btn-outline-${tone}"
  data-act="${act}" title="${title}" aria-label="${title}"${busy ? " disabled" : ""}>${
  busy ? '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span>' : `<i class="bi bi-${icon}"></i>`}</button>`;

/** The focus, lost with what had it (a list drawn again: a token revoked, a profile made the
 * default): back on Settings, so that keys work there still (Esc, Tab). */
function refocus() {
  if (settingsEl.classList.contains("show") && (!document.activeElement || document.activeElement === document.body)) {
    settingsEl.focus({ preventScroll: true });
  }
}

let quotaShown = ""; // the profiles' MEGA quotas as drawn
let quotaEnds = null; // (a timer: drawn again as the first ends)

/** Each profile: a star, the default's filled (tap another to make it the default), its badge, then
 * the same tools in every row: test, edit, delete. Under it, its URL; and while MEGA's transfer quota
 * is used up on it, until when, which ↻ asks MEGA again (through it): until when now, or gone, its
 * MEGA downloads and previews, which waited for it, going on. Beside them (under them, on a phone),
 * its limits, each named over its menu, to read as "2 downloads + 4 lookups × 10 per yt-dlp job":
 * downloads at once, lookups at once (of sizes, and pictures and clips ahead of time), and the
 * videos a yt-dlp lookup extracts in a run. */
function renderProxies() {
  const held = Object.fromEntries(Object.entries(state.queue.mega_quota || {})
    .filter(([, until]) => new Date(until) > Date.now()));
  quotaShown = JSON.stringify(state.queue.mega_quota || {});
  clearTimeout(quotaEnds);
  const first = Math.min(...Object.values(held).map((until) => new Date(until) - Date.now()));
  if (Number.isFinite(first)) quotaEnds = setTimeout(renderProxies, first + 1000);
  $("#proxy-list").innerHTML = state.proxies.profiles.map((p) => {
    const star = p.id === state.proxies.default;
    const busy = testing.has(p.id);
    const quota = held[p.id] ? `<div class="mega-quota text-warning-emphasis">MEGA quota used up until ${esc(clock(held[p.id], true))}
      <button type="button" class="btn btn-link p-0" data-act="mega" title="Check again" aria-label="Check again"><i class="bi bi-arrow-clockwise"></i></button></div>` : "";
    return `<div class="list-group-item proxy-row" data-id="${esc(p.id)}">
      <button type="button" class="btn btn-link star${star ? " on" : ""}" data-act="default"
        title="${star ? "The default" : "Make it the default"}" aria-label="${star ? "The default" : "Make it the default"}"
        aria-pressed="${star}"><i class="bi bi-star${star ? "-fill" : ""}"></i></button>
      <div class="name">${proxyBadge(p)}</div>
      <div class="tools">
        ${tool("test", "activity", "Test: exit IP and location", "secondary", busy)}
        ${p.id === "direct" ? "" : tool("edit", "pencil", "Edit") + tool("delete", "trash3", "Delete", "danger")}
      </div>
      <div class="url text-body-secondary">${p.id === "direct" ? "No proxy" : `<span class="font-monospace">${breakable(p.url)}</span>`}</div>
      ${quota}<div class="limits">
        <span class="head">Downloads</span><span></span><span class="head">Lookups</span><span></span><span class="head">Per yt-dlp job</span>
        <div class="dropdown" data-limit="downloads">${atOnce(p.max_active, `Downloads at once via ${p.name}`, true)}</div>
        <span class="op" aria-hidden="true">+</span>
        <div class="dropdown" data-limit="lookups">${atOnce(p.lookups, `Lookups at once via ${p.name}: sizes, and previews ahead of time`, false, { icon: "search" })}</div>
        <span class="op" aria-hidden="true">×</span>
        <div class="dropdown" data-limit="videos">${atOnce(p.lookup_videos, `Videos a yt-dlp lookup via ${p.name} extracts in a run`, false, { icon: "film", counts: LOOKUP_VIDEOS })}</div>
      </div><div class="proxy-test${busy ? " opacity-50" : ""}" data-result>${tested.get(p.id) || ""}</div>
    </div>`;
  }).join("");
  refocus();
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

/** A plugin that isn't loaded: struck through, warned of, saying why. */
const unloaded = (name, why) => `<span title="${esc(why)}"><i class="bi bi-exclamation-triangle-fill text-warning" role="img"
  aria-label="${esc(why)}"></i> <s>${esc(name)}</s></span>`;

/** A plugin, by name, with the bugs upstream it works around (their issues, linked), if it says; not
 * loaded once the tool installed has them fixed (nor a file host's recipe that isn't one). */
function plugin(t, name) {
  if (t.status?.wrong?.[name]) return `${unloaded(name, t.status.wrong[name])} (${esc(t.status.wrong[name])})`;
  const note = t.plugin_notes?.[name];
  const issues = (note?.issues || []).map((issue) => ` <a href="${esc(issue.url)}" target="_blank" rel="noopener"
    class="link-secondary">#${esc(issue.number)}</a>`).join("");
  if (!note?.fixed_in) return `${esc(name)}${issues}`;
  return `${unloaded(name, `Fixed in ${t.name} ${note.fixed_in}: not loaded`)}${issues}`;
}

/** dl-ui's own browser, which file hosts' downloads begin in: its Firefox, or why it can't be used. */
function browserIs({ set_up: setUp, problem, firefox, stale }) {
  if (problem) return setUp ? `<span class="text-danger">${esc(problem)}</span>` : esc(problem);
  const old = "Its Firefox is old: update dl-ui's browser";
  return `Firefox ${esc(firefox)}${stale ? ` <i class="bi bi-exclamation-triangle-fill text-warning" role="img" title="${old}" aria-label="${old}"></i>` : ""}`;
}

let defaultsOpen = null; // the tool whose options' defaults are open: one at a time

/** A tool: its chip and version, what it does and its plugins; under them, folded as Auto is, its
 * options' defaults (new downloads', as this device remembers them), its line the fold's. */
function toolRow(t) {
  const version = t.status ? browserIs(t.status) : t.version ? esc(t.version) : t.checked ? '<span class="text-danger">not installed</span>' : "checking…";
  const plugins = t.plugins?.length
    ? `<div class="text-body-secondary">Detected plugins: ${t.plugins.map((name) => plugin(t, name)).join(", ")}</div>` : "";
  const defaults = t.options.some(inSettings) ? toolDefaults(t, "def") : null;
  const open = defaults !== null && defaultsOpen === t.id;
  const line = `<span class="tool-marker" aria-hidden="true"></span><span class="tool-line">${toolBadge(t.id)}
    <span class="tool-version text-body-secondary">${version}</span></span>`;
  const head = defaults === null ? `<div class="tool-head">${line}</div>`
    : `<button type="button" class="tool-head" data-defaults="${esc(t.id)}" aria-expanded="${open}"
        aria-controls="defaults-${esc(t.id)}" title="Default options">${line}</button>`;
  return `<div class="list-group-item tool-row">${head}
      <div class="tool-about"><div class="text-body-secondary">${esc(t.description)}</div>${plugins}</div>
      ${defaults === null ? "" : `<div id="defaults-${esc(t.id)}" class="tool-options"${open ? "" : " hidden"}>${defaults}</div>`}
    </div>`;
}

/** The tools, by their names, drawn again: the focus, if it was in there, where it was (a field's caret
 * too). */
function renderTools() {
  const list = $("#tool-list");
  const at = list.contains(document.activeElement) ? document.activeElement : null;
  const again = at?.id ? `#${CSS.escape(at.id)}` : at?.dataset.defaults ? `[data-defaults="${CSS.escape(at.dataset.defaults)}"]` : null;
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

/** Adding a profile again, rather than editing one; folded away with ``fold``. */
function resetForm(fold = false) {
  editing = null;
  picked = false;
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
  const choice = ev.target.closest("[data-count]"); // a limit: downloads at once, say
  const btn = ev.target.closest("[data-act]");
  if (!row || !(choice || btn)) return;
  const id = row.dataset.id;
  const profile = state.proxies.profiles.find((p) => p.id === id);
  if (choice) {
    const key = { downloads: "profile_max_active", lookups: "profile_lookups", videos: "profile_lookup_videos" };
    const limit = choice.closest("[data-limit]").dataset.limit;
    await saveSettings({ [key[limit]]: { [id]: Number(choice.dataset.count) || null } });
  } else if (btn.dataset.act === "default") {
    if (id !== state.proxies.default) await saveSettings({ default_proxy: id });
  } else if (btn.dataset.act === "test") {
    await runTest(btn, row.querySelector("[data-result]"), { id }, id);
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
  } else if (btn.dataset.act === "mega") { // (the line, drawn anew as MEGA answers)
    const spinner = Object.assign(document.createElement("span"), { className: "spinner-border spinner-border-sm" });
    spinner.setAttribute("aria-hidden", "true");
    btn.disabled = true;
    btn.firstElementChild.replaceWith(spinner);
    try {
      await api(`/proxies/${id}/mega-quota/check`, { method: "POST" });
    } catch (e) {
      toast(e.message);
    } finally {
      renderProxies();
    }
  } else if (btn.dataset.act === "delete") {
    if (!await ask(`Delete the proxy profile “${profile.name}”?`, { ok: "Delete", danger: true })) return;
    try {
      await api(`/proxies/${id}`, { method: "DELETE" });
      if (editing === id) resetForm(true);
    } catch (e) {
      toast(e.message);
    }
  }
});

const NAME_MAX = 8; // a profile's name's characters, so that its chip fits beside the rest (as the API has it)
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
    $("#proxy-form-result").innerHTML = `<span class="text-danger">A name has ${NAME_MAX} characters at most</span>`;
    $("#proxy-name").focus();
    return;
  }
  saveBtn.disabled = true;
  try {
    if (editing) {
      await api(`/proxies/${editing}`, { method: "PUT", body });
      tested.delete(editing); // (a test of what it was)
    } else await api("/proxies", { method: "POST", body });
    toast(editing ? "Profile updated" : "Profile added", "success");
    resetForm(true);
  } catch (e) {
    if (e.unreachable) toast(e.message);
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

$("#proxy-cancel-edit").addEventListener("click", () => resetForm(true));
// A color or icon picked for a profile being added: kept, as its name and link are, as Settings
// closes and comes back.
for (const id of ["#proxy-colors", "#proxy-icons"]) $(id).addEventListener("change", () => { picked = true; });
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
  refocus();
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
    toast(e.message);
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
});

$("#token-created").addEventListener("click", async (ev) => {
  if (!ev.target.closest("[data-copy]")) return;
  const input = $("#token-created input");
  if (await copyText(input.value, settingsEl)) return toast("Token copied", "success");
  input.focus();
  input.select();
  toast("Couldn't copy the token: it's selected in its box, to copy from there", "secondary");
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
    toast(e.message);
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
        ${s.created_at ? `<div class="small text-body-secondary">signed in ${esc(clock(s.created_at))}${s.current
          ? "" : ` · last seen ${esc(clock(s.last_seen_at))}`}</div>` : ""}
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
    toast(e.message);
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
  if (!await ask(`Sign out “${name}”? It has to sign in again.`, { ok: "Sign out", danger: true })) return;
  try {
    await api(`/auth/sessions/${row.dataset.session}`, { method: "DELETE" });
  } catch (e) {
    toast(e.message);
  }
  loadSessions();
});

$("#sessions-end").addEventListener("click", async () => {
  if (!await ask("Sign out everywhere but here? Each has to sign in again.", { ok: "Sign out", danger: true })) return;
  try {
    const { ended } = await api("/auth/sessions", { method: "DELETE" });
    toast(`Signed out ${ended === 1 ? "1 other browser" : `${ended} other browsers`}`, "success");
  } catch (e) {
    toast(e.message);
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
  renderProxies();
  if (!editing && !picked) renderPickers(); // (a profile's next color; not one being added's, as picked)
  renderTools();
  $("#token-created").classList.add("d-none"); // (a new token is shown once)
  allSessions = false; // (folded again)
  loadSessions();
  loadTokens();
  try {
    state.tools = await api("/tools"); // versions are detected after startup
    renderTools();
  } catch { /* keep what we have */ }
});

settingsEl.addEventListener("hidden.bs.modal", () => {
  if (editing) resetForm(true);
});


on("proxies", renderProxies);
on("queue", () => { // (as a profile's MEGA quota changes: not each time the queue's does)
  if (JSON.stringify(state.queue.mega_quota || {}) !== quotaShown) renderProxies();
});
on("tools", renderTools);
