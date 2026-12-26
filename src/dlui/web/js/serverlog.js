// The server log: dl-ui's own log (but uvicorn's line for each request), live while open, newest
// first. The last lines at a level or above (with how many warnings and errors there are), as many
// as chosen, with a filter that marks what it found; after the title, how many were ever logged (since
// dl-ui started). New lines come in at the top every 2 s; scrolled down, what's being read stays put,
// and a button in the title bar counts them and goes there.

import { jobTitle, state } from "./state.js";
import { $, api, compact, copyText, debounce, esc, storage, toast, when } from "./util.js";

const modalEl = $("#server-log-modal");
const tasksEl = $("#tasks-modal"); // it opens over it
const box = $("#server-log-lines");
const scroller = box.parentElement;
const more = $("#server-log-new");
const NAMES = { DEBUG: "Debug", INFO: "Info", WARNING: "Warning", ERROR: "Error" };
const SHORT = { WARNING: "WARN", CRITICAL: "CRIT" };
const EVERY = 2000; // ms between looks for new lines

let level = storage.get("dlui.logLevel", "INFO");
let limit = storage.get("dlui.logLines", 500);
let text = ""; // the filter
let last = 0; // the number of the last line logged, as of the last look: how many there are in all
let earlier = 0; // how many there were before dl-ui started again, if it did with the window open
let shown = []; // the lines shown
let unseen = 0; // lines that came while scrolled down
let timer = null;
let looks = 0; // the last look's number: an earlier one's answer, come late, is dropped
let anew = false; // the lines as now chosen are still to come (a look for them failed): all of them, next
let open = false;

const JOB = /\bjob ([0-9a-f]{8,16})\b/g;

/** A message as shown: each job it names (by id) with its title after it, if it's in the queue. */
const titled = (message) => message.replace(JOB, (match, id) => {
  const job = state.jobs.get(id);
  return job ? `${match} (“${jobTitle(job)}”)` : match;
});

/** ``message``, with what the filter found in it marked. */
function marked(message) {
  if (!text) return esc(message);
  const lower = message.toLowerCase();
  const find = text.toLowerCase();
  let out = "";
  let at = 0;
  for (let i = lower.indexOf(find); i !== -1; i = lower.indexOf(find, at)) {
    out += `${esc(message.slice(at, i))}<mark>${esc(message.slice(i, i + find.length))}</mark>`;
    at = i + find.length;
  }
  return out + esc(message.slice(at));
}

const source = (name) => (name === "uvicorn.error" ? "uvicorn" : name.replace(/^dlui\./, ""));

function line(l) {
  return `<div class="ln ln-${esc(l.level)}"><time datetime="${esc(l.time)}" title="${esc(new Date(l.time).toLocaleString())}">${esc(when(l.time))}</time>`
    + `<span class="lvl">${esc(SHORT[l.level] || l.level)}</span><span class="src" title="${esc(l.source)}">${esc(source(l.source))}</span>`
    + `<span class="msg">${marked(titled(l.message))}</span></div>`;
}

const atTop = () => scroller.scrollTop < 40;

/** The button that goes to the top of the log, with how many lines came meanwhile. */
function showMore() {
  more.classList.toggle("d-none", !unseen);
  more.querySelector("span").textContent = `${unseen.toLocaleString()} new`;
}

/** The levels' buttons: as many warnings and errors as are kept; those dl-ui doesn't log, off. */
function levels(counts, logged) {
  for (const badge of modalEl.querySelectorAll("[data-count]")) {
    const n = (counts[badge.dataset.count] || 0) + (badge.dataset.count === "ERROR" ? counts.CRITICAL || 0 : 0);
    badge.textContent = n ? compact(n) : ""; // (short; on hover, how many exactly)
    badge.title = n ? n.toLocaleString() : "";
  }
  const names = Object.keys(NAMES);
  const from = names.indexOf(logged);
  names.forEach((name, i) => {
    const off = i < from;
    const radio = $(`#log-level-${name.toLowerCase()}`);
    radio.disabled = off;
    if (off && radio.checked) radio.checked = false;
    $(`label[for="log-level-${name.toLowerCase()}"]`).title = off
      ? `dl-ui logs from ${NAMES[logged]} up (DLUI_LOG_LEVEL)` : "";
  });
  if (from > 0 && names.indexOf(level) < from) {
    $(`#log-level-${logged.toLowerCase()}`).checked = true;
  }
}

/** Let the oldest lines go, past as many as chosen: at the top only, so that what's being read
 *  further down stays until then. */
function trim() {
  const over = shown.length - limit;
  if (over <= 0) return;
  shown.splice(0, over);
  for (let i = 0; i < over; i++) box.lastElementChild.remove();
}

function status() {
  const n = shown.length;
  const total = earlier + last;
  $("#server-log-total").textContent = `· ${total.toLocaleString()} ${total === 1 ? "entry" : "entries"}`;
  $("#server-log-copy").disabled = !n;
  if (n) return;
  const why = text ? `No lines with “${esc(text)}”`
    : { WARNING: "No warnings or errors yet", ERROR: "No errors yet" }[level] || "No lines yet";
  box.innerHTML = `<div class="log-empty"><i class="bi bi-journal-check"></i><div>${why}</div></div>`;
}

/** The lines logged since the last look (``again``: all of them, as now chosen; till they come). */
async function look(again = false) {
  clearTimeout(timer);
  const mine = ++looks;
  anew ||= again;
  const query = new URLSearchParams({ level, limit, text, after: anew ? 0 : last });
  try {
    const data = await api(`/logs?${query}`);
    if (!open || mine !== looks) return;
    if (!anew && data.last < last) { // dl-ui started again, its log with it: its lines from the first
      [earlier, last] = [earlier + last, 0];
      return look();
    }
    again = anew;
    anew = false;
    const top = again || atTop();
    if (again || !shown.length) box.textContent = "";
    if (again) [shown, unseen, earlier] = [[], 0, 0];
    last = data.last;
    levels(data.counts, data.logged);
    if (data.lines.length) {
      const height = scroller.scrollHeight;
      box.insertAdjacentHTML("afterbegin", data.lines.map(line).reverse().join(""));
      shown.push(...data.lines);
      if (top) trim();
      else {
        scroller.scrollTop += scroller.scrollHeight - height; // (what's being read stays put)
        unseen += data.lines.length;
      }
    }
    status();
    if (top) scroller.scrollTop = 0;
    showMore();
  } catch (e) {
    if (!open || mine !== looks) return;
    if (!e.unreachable && (anew || !shown.length)) box.innerHTML = `<div class="log-empty text-danger"><i class="bi bi-exclamation-circle"></i><div>${esc(e.message)}</div></div>`;
  }
  timer = setTimeout(look, EVERY);
}

modalEl.addEventListener("show.bs.modal", () => {
  open = true;
  $(`#log-level-${level.toLowerCase()}`).checked = true;
  $("#server-log-limit").value = String(limit);
  $("#server-log-copy").disabled = true;
  box.innerHTML = `<div class="log-empty"><span class="spinner-border spinner-border-sm" aria-hidden="true"></span><div>Loading…</div></div>`;
  shown = [];
  look(true);
});

modalEl.addEventListener("hidden.bs.modal", () => {
  open = false;
  clearTimeout(timer);
  tasksEl.inert = false;
  if (!tasksEl.classList.contains("show")) return; // (signed out)
  // Tab stays in Tasks again (Bootstrap keeps it in one window at a time, the last opened)
  const trap = bootstrap.Modal.getInstance(tasksEl)._focustrap;
  trap.deactivate();
  trap.activate();
  $("#open-server-log").focus();
});

$("#open-server-log").addEventListener("click", () => {
  tasksEl.inert = true; // (else it takes the focus back from the window over it)
  bootstrap.Modal.getOrCreateInstance(modalEl).show();
});

$("#server-log-levels").addEventListener("change", (ev) => {
  level = ev.target.value;
  storage.set("dlui.logLevel", level);
  look(true);
});

$("#server-log-limit").addEventListener("change", (ev) => {
  limit = Number(ev.target.value);
  storage.set("dlui.logLines", limit);
  look(true);
});

$("#server-log-filter").addEventListener("input", debounce((ev) => {
  text = ev.target.value.trim();
  look(true);
}, 300));

scroller.addEventListener("scroll", () => {
  if (!atTop()) return;
  trim();
  if (unseen) {
    unseen = 0;
    showMore();
  }
});

more.addEventListener("click", () => {
  scroller.scrollTo({ top: 0, behavior: "smooth" });
  unseen = 0;
  showMore();
});

$("#server-log-copy").addEventListener("click", async () => {
  if (!shown.length) return;
  // (oldest first, as logs read)
  const lines = shown.map((l) => `${when(l.time)}  ${(SHORT[l.level] || l.level).padEnd(5)}  ${source(l.source)}  ${l.message}`);
  if (await copyText(lines.join("\n"), modalEl)) toast(`${lines.length.toLocaleString()} lines copied`, "success");
  else toast("Couldn't copy the log", "secondary");
});
