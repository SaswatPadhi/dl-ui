// Entry point: sign-in, live state over Server-Sent Events, the theme, and the back button.

import "./form.js";
import "./navbar.js";
import "./queue.js";
import "./settings.js";
import { emit, state } from "./state.js";
import { $, api, storage } from "./util.js";

let source = null; // the EventSource, while signed in

// The back button (Android's, or its gesture; a browser's) closes an open dialog, as its ✕
// does, rather than leave dl-ui: an open dialog has a history entry of its own, which back
// takes away, and which closing it otherwise (✕, Save, Esc) takes away too.
const dialogs = new Map(); // those open (true) or opening (false)
let unwinding = false; // a step back of dl-ui's own, after a dialog closed otherwise
if (history.state?.dialog) history.replaceState(null, ""); // reloaded with one open
document.addEventListener("show.bs.modal", (ev) => {
  if (ev.defaultPrevented) return;
  dialogs.set(ev.target, false);
  if (!history.state?.dialog) history.pushState({ dialog: true }, "");
});
document.addEventListener("shown.bs.modal", (ev) => dialogs.set(ev.target, true));
document.addEventListener("hidden.bs.modal", (ev) => {
  dialogs.delete(ev.target);
  if (!dialogs.size && history.state?.dialog) {
    unwinding = true;
    history.back();
  }
});
window.addEventListener("popstate", () => {
  if (unwinding) {
    unwinding = false;
    if (dialogs.size) history.pushState({ dialog: true }, ""); // one opened meanwhile
    return;
  }
  for (const [el, open] of dialogs) {
    const hide = () => bootstrap.Modal.getInstance(el)?.hide();
    if (open) hide();
    else el.addEventListener("shown.bs.modal", hide, { once: true }); // once it's open
  }
});

function setConnected(ok) {
  const dot = $("#conn");
  dot.className = `conn-dot ${ok ? "ok" : "bad"}`;
  dot.title = ok ? "Live" : "Reconnecting…";
}

const HANDLERS = {
  state(s) {
    Object.assign(state, s, { jobs: new Map(s.jobs.map((j) => [j.id, j])) });
    ["tools", "proxies", "queue", "jobs"].forEach((topic) => emit(topic));
    setConnected(true);
  },
  job(job) {
    const prev = state.jobs.get(job.id);
    state.jobs.set(job.id, job);
    emit("job", { job, prev });
  },
  job_removed({ id }) {
    state.jobs.delete(id);
    emit("jobs");
  },
  order({ positions }) {
    for (const [id, position] of Object.entries(positions)) {
      const job = state.jobs.get(id);
      if (job) job.position = position;
    }
    emit("order");
  },
  queue(queue) {
    state.queue = queue;
    emit("queue");
  },
  proxies(proxies) {
    state.proxies = proxies;
    emit("proxies");
  },
};

function connect() {
  disconnect();
  source = new EventSource("api/events");
  for (const [name, handle] of Object.entries(HANDLERS)) {
    source.addEventListener(name, (ev) => handle(JSON.parse(ev.data)));
  }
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

// --- theme: auto (as the system's), light or dark -------------------------------

const themeMode = () => document.documentElement.dataset.themeMode || "auto";

function applyTheme(mode) {
  window.dluiTheme(mode); // see theme.js
  $(`#theme-${mode}`).checked = true;
}

$("#theme-picker").addEventListener("change", (ev) => {
  storage.set("dlui.theme", ev.target.value);
  applyTheme(ev.target.value);
});
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => applyTheme(themeMode()));

applyTheme(storage.get("dlui.theme", "auto"));
resume();
