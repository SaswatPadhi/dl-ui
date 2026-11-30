// Settings modal: proxy profiles (add, edit, delete, default, test), API
// tokens and installed tool versions.

import { on, state } from "./state.js";
import { $, api, clock, esc, toast } from "./util.js";

let editing = null; // id of the profile being edited, or null when adding

function testResult(r) {
  if (r.ok) {
    return `<span class="text-success"><i class="bi bi-check-circle"></i> Works · exit IP
      <span class="font-monospace">${esc(r.ip || "?")}</span> · ${esc(r.seconds)} s</span>`;
  }
  return `<span class="text-danger"><i class="bi bi-x-circle"></i> ${esc(r.error || "Failed")}</span>`;
}

function renderProxies() {
  $("#proxy-list").innerHTML = state.proxies.profiles.map((p) => {
    const isDefault = p.id === state.proxies.default;
    const direct = p.id === "direct";
    return `<div class="list-group-item proxy-row d-flex align-items-center gap-2" data-id="${esc(p.id)}">
      <input class="form-check-input mt-0 flex-shrink-0" type="radio" name="default-proxy" value="${esc(p.id)}"
        ${isDefault ? "checked" : ""} title="Use by default" aria-label="Make ${esc(p.name)} the default">
      <div class="flex-grow-1 min-w-0">
        <div class="fw-medium">${esc(p.name)}${isDefault ? ' <span class="badge text-bg-primary">default</span>' : ""}</div>
        <div class="url font-monospace text-body-secondary">${direct ? "No proxy" : esc(p.url)}</div>
        <div class="proxy-test" data-result></div>
      </div>
      <div class="btn-group btn-group-sm flex-shrink-0">
        <button type="button" class="btn btn-outline-secondary" data-act="test">Test</button>
        ${direct ? "" : `<button type="button" class="btn btn-outline-secondary" data-act="edit" title="Edit" aria-label="Edit"><i class="bi bi-pencil"></i></button>
        <button type="button" class="btn btn-outline-danger" data-act="delete" title="Delete" aria-label="Delete"><i class="bi bi-trash3"></i></button>`}
      </div>
    </div>`;
  }).join("");
}

function renderTools() {
  $("#tool-list").innerHTML = state.tools.map((t) => `<div class="list-group-item px-0 d-flex gap-2 align-items-baseline">
      <a class="fw-medium" href="${esc(t.homepage)}" target="_blank" rel="noopener">${esc(t.name)}</a>
      <span class="text-body-secondary flex-grow-1 text-truncate">${esc(t.description || "")}</span>
      <span class="font-monospace">${t.version ? esc(t.version)
        : t.checked ? '<span class="text-danger">not installed</span>' : '<span class="text-body-secondary">checking…</span>'}</span>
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
    const out = row.querySelector("[data-result]");
    out.innerHTML = `<span class="spinner-border spinner-border-sm"></span> Testing…`;
    try {
      out.innerHTML = testResult(await api("/proxies/test", { method: "POST", body: { id } }));
    } catch (e) {
      out.innerHTML = testResult({ ok: false, error: e.message });
    }
  } else if (btn.dataset.act === "edit") {
    editing = id;
    $("#proxy-name").value = profile.name;
    $("#proxy-url").value = profile.url;
    $("#proxy-default").checked = id === state.proxies.default;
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
  out.innerHTML = `<span class="spinner-border spinner-border-sm"></span> Testing…`;
  try {
    out.innerHTML = testResult(await api("/proxies/test", { method: "POST", body: { url, id: editing } }));
  } catch (e) {
    out.innerHTML = testResult({ ok: false, error: e.message });
  }
});

$("#proxy-cancel-edit").addEventListener("click", resetForm);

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
  renderProxies();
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
