// Entry point: sign-in, live state over Server-Sent Events, theme toggle.

import "./form.js";
import "./queue.js";
import "./settings.js";
import { emit, state } from "./state.js";
import { $, api, storage } from "./util.js";

let source = null; // the EventSource, while signed in

function applySnapshot(s) {
  state.version = s.version;
  state.queue = s.queue;
  state.proxies = s.proxies;
  state.tools = s.tools;
  state.cookies = s.cookies;
  state.jobs = new Map(s.jobs.map((j) => [j.id, j]));
  emit("tools");
  emit("proxies");
  emit("queue");
  emit("jobs");
}

function setConnected(ok) {
  state.connected = ok;
  const dot = $("#conn");
  dot.className = `conn-dot ${ok ? "ok" : "bad"}`;
  dot.title = ok ? "Live" : "Reconnecting…";
}

function connect() {
  disconnect();
  source = new EventSource("api/events");
  const data = (ev) => JSON.parse(ev.data);
  source.addEventListener("state", (ev) => {
    applySnapshot(data(ev));
    setConnected(true);
  });
  source.addEventListener("job", (ev) => {
    const job = data(ev);
    const prev = state.jobs.get(job.id);
    state.jobs.set(job.id, job);
    emit("job", { job, prev });
  });
  source.addEventListener("job_removed", (ev) => {
    state.jobs.delete(data(ev).id);
    emit("jobs");
  });
  source.addEventListener("queue", (ev) => {
    state.queue = data(ev);
    emit("queue");
  });
  source.addEventListener("proxies", (ev) => {
    state.proxies = data(ev);
    emit("proxies");
  });
  source.addEventListener("error", () => {
    setConnected(false);
    // EventSource retries network errors itself, but gives up on HTTP errors
    // such as 401. Then find out why and recover.
    if (source?.readyState === EventSource.CLOSED) {
      disconnect();
      setTimeout(resume, 3000);
    }
  });
}

function disconnect() {
  source?.close();
  source = null;
}

// --- sign-in ---------------------------------------------------------------------

function showApp() {
  $("#login-view").classList.add("d-none");
  $("#app-view").classList.remove("d-none");
  $("#logout-btn").classList.toggle("d-none", !state.auth.enabled);
  emit("auth");
  connect();
}

function showLogin(message = "") {
  disconnect();
  document.querySelectorAll(".modal.show").forEach((el) => bootstrap.Modal.getInstance(el)?.hide());
  $("#app-view").classList.add("d-none");
  $("#login-view").classList.remove("d-none");
  const error = $("#login-error");
  error.textContent = message;
  error.classList.toggle("d-none", !message);
  ($("#login-user").value ? $("#login-pass") : $("#login-user")).focus();
}

/** Start (or resume) the app if the session is valid, else ask to sign in. */
async function resume() {
  try {
    state.auth = await api("/auth/status");
  } catch {
    setTimeout(resume, 5000); // server unreachable: keep trying
    return;
  }
  if (state.auth.enabled && !state.auth.authenticated) showLogin();
  else showApp();
}

$("#login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const btn = $("#login-btn");
  btn.disabled = true;
  try {
    await api("/auth/login", {
      method: "POST",
      body: { username: $("#login-user").value.trim(), password: $("#login-pass").value },
    });
    $("#login-pass").value = "";
    await resume();
  } catch (e) {
    showLogin(e.message);
  } finally {
    btn.disabled = false;
  }
});

$("#logout-btn").addEventListener("click", async () => {
  try {
    await api("/auth/logout", { method: "POST" });
  } finally {
    state.auth.authenticated = false;
    showLogin();
  }
});

document.addEventListener("dlui:unauthorized", () => {
  if (state.auth.enabled) showLogin("Your session has ended. Please sign in again.");
});

// --- theme: auto -> light -> dark ---------------------------------------------------

const THEMES = { auto: "bi-circle-half", light: "bi-sun", dark: "bi-moon-stars" };
const media = window.matchMedia("(prefers-color-scheme: dark)");

function applyTheme(mode) {
  const dark = mode === "dark" || (mode === "auto" && media.matches);
  document.documentElement.setAttribute("data-bs-theme", dark ? "dark" : "light");
  document.documentElement.dataset.themeMode = mode;
  const btn = $("#theme-btn");
  btn.innerHTML = `<i class="bi ${THEMES[mode]}"></i>`;
  btn.title = `Theme: ${mode}`;
}

$("#theme-btn").addEventListener("click", () => {
  const order = Object.keys(THEMES);
  const current = document.documentElement.dataset.themeMode || "auto";
  const next = order[(order.indexOf(current) + 1) % order.length];
  storage.set("dlui.theme", next);
  applyTheme(next);
});
media.addEventListener("change", () => applyTheme(document.documentElement.dataset.themeMode || "auto"));

applyTheme(storage.get("dlui.theme", "auto"));
resume();
