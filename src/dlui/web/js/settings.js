// Settings modal: proxy profiles (add, edit, delete, default, test), API
// tokens and installed tool versions.

import { on, proxyBadge, state } from "./state.js";
import { $, api, bytes, clock, esc, toast } from "./util.js";

let editing = null; // id of the profile being edited, or null when adding

/** Emoji flag for a two-letter country code, e.g. "DE". */
const flag = (code) => (/^[A-Z]{2}$/i.test(code || "")
  ? String.fromCodePoint(...[...code.toUpperCase()].map((c) => 0x1f1a5 + c.charCodeAt(0))) : "");

/** A speed limit as the fields take it: "5M", "500K"; "" for none. */
const rate = (n) => (!n ? "" : n >= 1048576 ? `${+(n / 1048576).toFixed(2)}M` : `${+(n / 1024).toFixed(2)}K`);

/** "320 ms", or "1.4 s". */
const took = (s) => (s < 1 ? `${Math.max(1, Math.round(s * 1000))} ms` : `${s.toFixed(1)} s`);

function testResult(r) {
  if (!r.ok) return `<span class="text-danger"><i class="bi bi-x-circle"></i> ${esc(r.error || "Failed")}</span>`;
  const where = [r.ip && `exit IP ${esc(r.ip)}`,
    r.place && `${flag(r.country_code)} ${esc(r.place)}`, r.org && esc(r.org), took(r.seconds)];
  return `<span class="text-success"><i class="bi bi-check-circle"></i> Works · ${where.filter(Boolean).join(" · ")}</span>`;
}

/** The button spins while testing, at the same size, and the result then takes the last one's place. */
async function runTest(btn, out, body) {
  btn.style.width = `${btn.getBoundingClientRect().width}px`;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-border spinner-border-sm" role="status"><span class="visually-hidden">Testing…</span></span>';
  out.classList.add("opacity-50");
  try {
    out.innerHTML = testResult(await api("/proxies/test", { method: "POST", body }));
  } catch (e) {
    out.innerHTML = testResult({ ok: false, error: e.message });
  } finally {
    btn.textContent = "Test";
    btn.disabled = false;
    btn.style.width = "";
    out.classList.remove("opacity-50");
  }
}

function renderProxies() {
  $("#proxy-list").innerHTML = state.proxies.profiles.map((p) => {
    const isDefault = p.id === state.proxies.default;
    const direct = p.id === "direct";
    return `<div class="list-group-item proxy-row" data-id="${esc(p.id)}">
      <div class="d-flex align-items-center gap-2">
        <input class="form-check-input mt-0 flex-shrink-0" type="radio" name="default-proxy" value="${esc(p.id)}"
          ${isDefault ? "checked" : ""} title="Use by default" aria-label="Make ${esc(p.name)} the default">
        <div class="flex-grow-1 min-w-0">${proxyBadge(p)}${isDefault ? ' <span class="small text-body-secondary">default</span>' : ""}</div>
        ${direct ? "" : `<div class="btn-group btn-group-sm">
          <button type="button" class="btn btn-outline-secondary" data-act="edit" title="Edit" aria-label="Edit"><i class="bi bi-pencil"></i></button>
          <button type="button" class="btn btn-outline-danger" data-act="delete" title="Delete" aria-label="Delete"><i class="bi bi-trash3"></i></button>
        </div>`}
        <button type="button" class="btn btn-sm btn-outline-secondary" data-act="test">Test</button>
      </div>
      <div class="ms-4">
        <div class="url text-body-secondary">${direct ? "No proxy" : esc(p.url)}${
          p.speed_limit ? ` <span class="text-nowrap">· at most ${bytes(p.speed_limit)}/s</span>` : ""}</div>
        <div class="proxy-test" data-result></div>
      </div>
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

function resetForm() {
  editing = null;
  $("#proxy-form").reset();
  $("#proxy-form-title").textContent = "Add a profile";
  $("#proxy-save").textContent = "Save";
  $("#proxy-cancel-edit").classList.add("d-none");
  $("#proxy-form-result").innerHTML = "";
  renderPickers();
}

$("#proxy-list").addEventListener("change", async (ev) => {
  if (ev.target.name !== "default-proxy") return;
  try {
    await api("/settings", { method: "PUT", body: { default_proxy: ev.target.value } });
  } catch (e) {
    toast(e.message);
  }
});

$("#proxy-list").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-act]");
  if (!btn) return;
  const row = btn.closest("[data-id]");
  const id = row.dataset.id;
  const profile = state.proxies.profiles.find((p) => p.id === id);
  if (btn.dataset.act === "test") {
    await runTest(btn, row.querySelector("[data-result]"), { id });
  } else if (btn.dataset.act === "edit") {
    editing = id;
    $("#proxy-name").value = profile.name;
    $("#proxy-url").value = profile.url;
    $("#proxy-limit").value = rate(profile.speed_limit);
    $("#proxy-default").checked = id === state.proxies.default;
    renderPickers(profile.color, profile.icon);
    $("#proxy-form-title").textContent = `Edit “${profile.name}”`;
    $("#proxy-save").textContent = "Save changes";
    $("#proxy-cancel-edit").classList.remove("d-none");
    $("#proxy-form-result").innerHTML = "";
    $("#proxy-name").focus();
  } else if (btn.dataset.act === "delete") {
    if (!confirm(`Delete the proxy profile “${profile.name}”?`)) return;
    try {
      await api(`/proxies/${id}`, { method: "DELETE" });
      if (editing === id) resetForm();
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
    speed_limit: $("#proxy-limit").value.trim(),
    make_default: $("#proxy-default").checked,
  };
  if (!body.name || !body.url) {
    $("#proxy-form-result").innerHTML = `<span class="text-danger">Name and URL are required</span>`;
    return;
  }
  try {
    if (editing) await api(`/proxies/${editing}`, { method: "PUT", body });
    else await api("/proxies", { method: "POST", body });
    toast(editing ? "Profile updated" : "Profile added", "success");
    resetForm();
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

$("#proxy-cancel-edit").addEventListener("click", resetForm);

$("#limit-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const body = { speed_limit: $("#speed-limit").value.trim() };
    const { speed_limit: limit } = await api("/settings", { method: "PUT", body });
    $("#speed-limit").value = rate(limit);
    toast(limit ? `Downloads share ${bytes(limit)}/s` : "No speed limit", "success");
  } catch (e) {
    toast(e.message);
  }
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

$("#settings-modal").addEventListener("show.bs.modal", async () => {
  $("#speed-limit").value = rate(state.queue.speed_limit);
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
