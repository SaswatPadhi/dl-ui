// Entry point: live state over Server-Sent Events, theme toggle.

import "./form.js";
import "./queue.js";
import "./settings.js";
import { emit, state } from "./state.js";
import { $, storage } from "./util.js";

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
  const source = new EventSource("api/events");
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
  source.addEventListener("error", () => setConnected(false)); // EventSource retries by itself
}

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
connect();
