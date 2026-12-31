// Entry point: sign-in, live state over Server-Sent Events, and the theme.

import { dismissAll } from "./ask.js";
import "./auto.js";
import "./back.js";
import "./dupes.js";
import "./duplicates.js";
import "./form.js";
import { closeOptions } from "./jobsheet.js";
import { closeLink } from "./linksheet.js";
import "./limits.js";
import { heard } from "./live.js";
import "./prefetch.js";
import "./queue.js";
import "./serverlog.js";
import "./sets.js";
import "./settings.js";
import { closeSolve } from "./solve.js";
import "./tasks.js";
import { came, emit, state } from "./state.js";
import "./storage.js";
import { $, api, storage } from "./util.js";
import { closeViewer } from "./viewer.js";

let source = null; // the EventSource, while signed in
let away = null; // the tab's out of sight: till its stream's let go, a timer
let asleep = false; // it's been let go
const REST = 10000; // ms: out of sight for so long
let cutOff = null; // live updates lost a moment ago: the banner that says so, soon
let opened = 0; // when they last came on (performance.now()'s clock)
const banner = $("#offline-banner");

/** Say that dl-ui can't be reached, or no longer: over everything, windows and dialogs too, one that's
 * opened meanwhile as well (a popover, put over it again; where the browser has none, under dialogs). */
function sayAway(away) {
  if (away !== banner.classList.contains("d-none")) return;
  banner.classList.toggle("d-none", !away);
  if (!banner.showPopover) return;
  if (away) {
    banner.showPopover();
    dialogs.observe(document.body, { subtree: true, attributeFilter: ["open"] });
  } else {
    banner.hidePopover();
    dialogs.disconnect();
  }
}
const dialogs = new MutationObserver((changes) => {
  if (!changes.some(({ target }) => target.matches("dialog[open]"))) return;
  banner.hidePopover();
  banner.showPopover();
});

/** Show whether the live updates come: the dot, and, once they've been cut off for 4 s (``now``:
 * at once), a banner saying so; what's shown may be out of date meanwhile. (Not sooner: the
 * stream tries again 3 s after a blip, which needs no banner.) */
function setConnected(ok, now = false) {
  const dot = $("#conn");
  dot.className = `conn-dot ${ok ? "ok" : "bad"}`;
  dot.title = ok ? "Live" : "Reconnecting…";
  dot.setAttribute("aria-label", dot.title);
  if (ok) {
    clearTimeout(cutOff);
    cutOff = null;
    sayAway(false);
  } else if (now) sayAway(true);
  else cutOff ??= setTimeout(sayAway, 4000, true);
}

// A request that didn't reach dl-ui (util.js: api) says so at once, if the live updates are cut off too.
// If they seem to come still (a network gone without a word leaves them open), they're asked for anew,
// which tells; not over and over, where it's that request alone that gets nowhere.
document.addEventListener("dlui:unreachable", () => {
  if (!source) return; // (signed out: what was asked for says it; or it's being tried: resume)
  if (source.readyState !== EventSource.OPEN) setConnected(false, true);
  else if (performance.now() - opened > 10000) {
    connect();
    setConnected(false);
  }
});

// The banner's and the navbar's heights (none while hidden), for what's below them as the page scrolls
// (app.css): the navbar under the banner, the add form and what's scrolled to under both.
const tops = new ResizeObserver((entries) => {
  for (const { target, borderBoxSize: [box] } of entries) {
    const name = target.id === "offline-banner" ? "--banner-height" : "--navbar-height";
    document.documentElement.style.setProperty(name, `${box.blockSize}px`);
  }
});
tops.observe(banner, { box: "border-box" });
tops.observe($("#app-view > .navbar"), { box: "border-box" });

// A window has the focus once it has faded in (Bootstrap's: for keys), but not if something in it does
// by then: tapped as it was fading in, Search lost what was typed next.
document.addEventListener("show.bs.modal", ({ target }) => {
  bootstrap.Modal.getInstance(target)._focustrap._config.autofocus = false;
});
document.addEventListener("shown.bs.modal", ({ target }) => {
  if (!target.contains(document.activeElement)) target.focus();
});
// Esc in a window's Search (or the log's Filter) closes it, as anywhere in it: a browser would empty the
// field as well, and what's typed there is for when the window's opened next.
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && ev.target.matches?.(".modal input[type=search]")) ev.preventDefault();
});
// A dialog over a window (the viewer, a question) keeps the focus by itself. Bootstrap, which keeps it in
// the window, isn't told as it moves there: it'd look at each of the window's files for one to give it to.
document.addEventListener("focusin", (ev) => {
  if (ev.target.closest?.("dialog")) ev.stopPropagation();
}, true);
// A right click is for the browser's menu alone, and a middle one isn't a click either. WebKit takes them for clicks
// too, on a box or a switch or its label (a file's box ticked, a setting switched); the other browsers don't. (A link
// or a field in a label is spared: a middle click opens the one, and pastes into the other.)
document.addEventListener("auxclick", (ev) => {
  const on = ev.target.closest?.("a, input, textarea, select, label"); // (the nearest)
  if (ev.button <= 2 && on?.matches("label, input[type=checkbox], input[type=radio]")) ev.preventDefault();
});

const HANDLERS = {
  state(s) {
    Object.assign(state, s, { jobs: new Map(s.jobs.map((j) => [j.id, came(j)])), ahead: Date.parse(s.now) - Date.now() });
    ["tools", "proxies", "queue", "jobs", "auto", "trash", "tasks", "sets"].forEach((topic) => emit(topic));
    opened = performance.now();
    setConnected(true);
  },
  job(job) {
    const prev = state.jobs.get(job.id);
    state.jobs.set(job.id, came(job));
    emit("job", { job, prev });
  },
  job_removed({ id }) {
    state.jobs.delete(id);
    emit("job_removed", id);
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
  live: heard, // (whether a profile works now, while it's wanted here: live.js)
  auto(auto) {
    state.auto = auto;
    emit("auto");
  },
  trash(trash) {
    state.trash = trash;
    emit("trash");
  },
  tasks({ count }) { // (how many, as that changes)
    state.tasks = count;
    emit("tasks");
  },
  sets({ count }) { // (how many sets of copies, as that changes)
    state.sets = count;
    emit("sets");
  },
  browser(status) { // (dl-ui's own, for file hosts: it's there, or gone)
    state.tools = state.tools.map((tool) => (tool.id === "filehost" ? { ...tool, status } : tool));
    emit("tools");
  },
  tools(tools) { // (their plugins, once a look upstream finds a bug they work around is fixed)
    state.tools = tools;
    emit("tools");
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
  if (document.visibilityState === "hidden") sight(); // (opened behind another)
}

function disconnect() {
  source?.close();
  source = null;
  asleep = false;
}

/** A tab out of sight for a while lets its stream go, and has it again as it's back: each is a
 * connection, and browsers open six to a server for all of its tabs (three tabs' and a gallery's
 * pictures were all six: whatever else was asked for waited for a picture). So has one whose
 * stream was cut off meanwhile (a phone that slept): at once, rather than after the stream's own wait. */
function sight() {
  clearTimeout(away);
  if (document.visibilityState === "hidden") {
    away = setTimeout(() => {
      if (!source) return;
      disconnect();
      asleep = true;
    }, REST);
  } else if (asleep || (source && source.readyState !== EventSource.OPEN)) connect();
}
document.addEventListener("visibilitychange", sight);

// --- sign-in ---------------------------------------------------------------------

function showApp() {
  setConnected(true); // (until the stream says otherwise)
  $("#login-view").classList.add("d-none");
  $("#app-view").classList.remove("d-none");
  emit("auth");
  connect();
}

function showLogin(message = "") {
  disconnect();
  setConnected(true); // (no banner: it's reachable)
  $("#app-view").classList.add("d-none"); // first: dialogs closing see it's gone (nothing to ask)
  dismissAll();
  closeViewer();
  closeOptions();
  closeLink();
  closeSolve();
  document.querySelectorAll(".modal.show").forEach((el) => bootstrap.Modal.getInstance(el)?.hide());
  $("#login-view").classList.remove("d-none");
  $("#login-error").textContent = message; // (its line kept, empty: the card doesn't move)
  ($("#login-user").value ? $("#login-pass") : $("#login-user")).focus();
}

/** Start (or resume) the app if the session is valid, else ask to sign in. */
async function resume() {
  try {
    state.auth = await api("/auth/status");
  } catch {
    setConnected(false, true); // (else a blank page)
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

// Signing out, from Settings (this device's sign-in: settings.js)
document.addEventListener("dlui:logout", async () => {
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

// --- chips: where their text sits on their middle line (app.css) -----------------

const EM = 200; // px: the size glyphs are drawn at to find their ink (a row, 1/200 of an em)

/** Where a glyph's ink is, in the canvas' font: its middle, over its baseline (px, at EM). Drawn and
 * read back, its top row and its bottom one counted by how much of them it covers (the browser's
 * own measure of a glyph's box, coarser, puts it a little apart from its ink). */
function inkMiddle(ink, glyph) {
  const { width, height } = ink.canvas;
  ink.clearRect(0, 0, width, height);
  ink.fillText(glyph, EM / 4, EM);
  const { data } = ink.getImageData(0, 0, width, height);
  const rows = [];
  for (let y = 0; y < height; y++) {
    let most = 0;
    for (let i = y * width * 4 + 3; i < (y + 1) * width * 4; i += 4) most = Math.max(most, data[i]);
    if (most) rows.push(y + 1 - most / 255, y + most / 255); // (its ink's top edge, if it's the first; bottom, if last)
  }
  return rows.length ? EM - (rows[0] + rows.at(-1)) / 2 : NaN;
}

/** A chip's text is centered on its hyphen's middle, a number on a 3's middle; app.css centers the
 * x-height (the figures' height, cap height). How far apart those are in the page's own font, at
 * each weight chips are in (and the text and numbers beside them), in em, + lower: --hyphen-shift-500
 * and --figure-shift-500, say (none where the browser can't trim a line: no use there). */
function centerChips() {
  const canvas = Object.assign(document.createElement("canvas"), { width: EM, height: 1.25 * EM });
  const ink = canvas.getContext("2d", { willReadFrequently: true });
  if (!ink || !CSS.supports("text-box: trim-both ex alphabetic")) return;
  const family = getComputedStyle(document.body).fontFamily;
  const em = (px) => `${Number.isFinite(px) && Math.abs(px) < EM / 10 ? Math.round((px / EM) * 1e4) / 1e4 : 0}em`;
  const probe = document.body.appendChild(document.createElement("span"));
  for (const weight of [400, 500, 600, 700]) {
    ink.font = `${weight} ${EM}px ${family}`;
    probe.style.cssText = `position: fixed; left: 0; top: 0; visibility: hidden; font: ${ink.font}; width: 1cap; height: 1ex`;
    const { width: cap, height: ex } = probe.getBoundingClientRect();
    document.documentElement.style.setProperty(`--hyphen-shift-${weight}`, em(inkMiddle(ink, "-") - ex / 2));
    document.documentElement.style.setProperty(`--figure-shift-${weight}`, em(inkMiddle(ink, "3") - cap / 2));
  }
  probe.remove();
}
centerChips();

// --- keyboard scrolling (any open modal's body, else the queue) ------------------

const SCROLL_KEYS = new Set(["ArrowDown", "ArrowUp", "PageDown", "PageUp", "Home", "End"]);
const KEY_OWNERS = 'textarea, select, [contenteditable], [role="slider"], [role="listbox"], [role="menu"], [role="menuitem"], [role="combobox"], input:not([type="checkbox"])';

document.addEventListener("keydown", (ev) => {
  if (ev.defaultPrevented || ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
  if (!SCROLL_KEYS.has(ev.key)) return;
  if (document.querySelector("dialog[open], .dropdown-menu.show")) return;
  if (document.activeElement?.closest(KEY_OWNERS)) return;
  const modal = [...document.querySelectorAll(".modal.show")].at(-1);
  const el = modal ? (modal.querySelector(".settings-pane, .modal-body") || modal) : (document.scrollingElement || document.documentElement);
  if (!el) return;
  const page = Math.max(100, Math.round((modal ? el.clientHeight : window.innerHeight) * 0.85));
  ev.preventDefault();
  if (ev.key === "Home") el.scrollTo({ top: 0, behavior: "instant" });
  else if (ev.key === "End") el.scrollTo({ top: el.scrollHeight, behavior: "instant" });
  else {
    const step = ev.key === "ArrowDown" ? 64 : ev.key === "ArrowUp" ? -64 : ev.key === "PageDown" ? page : -page;
    el.scrollBy({ top: step, behavior: "instant" });
  }
});

applyTheme(storage.get("dlui.theme", "auto"));
resume();
