// Log viewer modal; refreshes every second while the job runs, or its files are listed or their sizes
// looked up. Each run of a tool (an attempt, a listing, a lookup) folds away, all but the latest,
// under what it was, then when it started and ended and its exit code; command lines show their
// tool, proxy, speed limit and link in color. First, folded, where its files were saved. Text
// selected in it stays: new lines wait until it's let go of (how long runs have run goes on). An
// eye for each kind of run hides them, or shows them again (remembered), as the file picker's
// do its files: those that went well, title, file and size lookups; Copy copies those shown.

import { ACTIVE, jobTitle, on, state } from "./state.js";
import { $, api, copyText, esc, format, storage, toast } from "./util.js";

const modalEl = $("#log-modal");
const modal = new bootstrap.Modal(modalEl);
const box = $("#log-text");
let current = null;
let timer = null;
let raw = ""; // the log as shown
let cut = false; // only its last lines are shown (TAIL)
const TAIL = 2000;
let folds = new Map(); // a run's heading -> open, as the user left it
let drawnFiles = "[]"; // the files shown with it
let live = false; // it's refreshed as it goes
let shownText = ""; // the runs shown, as text (to copy)
// Which runs are shown, by kind: those that went well (exit code 0), and lookups of its title,
// its files and their sizes (as they're named in the log)
const show = Object.fromEntries(["ok", "title", "files", "sizes"].map((kind) => [kind, storage.get(`dlui.log.show-${kind}`, true)]));
const KINDS = { title: /^finding the title\b/, files: /^listing files\b/, sizes: /^looking up sizes\b/ };
const kindOf = (run) => Object.keys(KINDS).find((kind) => KINDS[kind].test(run.what)) || null;
const went = (run) => run.end?.[1] === "0"; // (well)
const shows = (run) => !run.head || ((show.ok || !went(run)) && (!kindOf(run) || show[kindOf(run)]));
const copyable = () => (Object.values(show).includes(false) ? shownText : (raw || "").trim());

function setHeader(job) {
  $("#log-title").textContent = job ? jobTitle(job) : (current || "");
  $("#log-site").textContent = job?.site || "";
}

function updateCopy() {
  $("#log-copy").disabled = !copyable();
}

export function openLog(id) {
  current = id;
  raw = null;
  cut = false;
  drawnFiles = "[]";
  folds = new Map();
  shownText = "";
  showShown([]);
  setHeader(state.jobs.get(id));
  $("#log-id").textContent = `job ${id}`;
  box.textContent = "Loading…";
  updateCopy();
  modal.show();
  refresh(true);
}

/** "14:01:31", or "Dec 1, 14:01:31" on another day than ``since`` (today). */
function when(iso, since = new Date()) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const time = format(d, { hour: "numeric", minute: "2-digit", second: "2-digit" });
  const day = d.toDateString() === new Date(since).toDateString() ? "" : `${format(d, { month: "short", day: "numeric" })}, `;
  return day + time;
}

/** "3 s", "1 m 39 s", "2 h 5 m": how long from ``from`` to ``to``. */
function took(from, to) {
  const s = Math.max(0, Math.round((new Date(to) - new Date(from)) / 1000));
  if (Number.isNaN(s)) return "";
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} m ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor(s / 60) % 60} m`;
}

/** A command line, its tool, proxy, speed limit (every tool's --limit-rate), user agent and link
 * in color. */
function command(line) {
  const words = line.slice(2).match(/(?:'[^']*'|"[^"]*"|[^\s'"]+)+/g) || [];
  let after = ""; // the kind of the flag whose value comes next
  return "$ " + words.map((word, i) => {
    const text = esc(word);
    const flag = /^--(?:geo-verification-|no)?proxy$/.test(word) ? "proxy" : word === "--limit-rate" ? "limit"
      : word === "--user-agent" || (word === "--add-headers" && /^["']?User-Agent:/i.test(words[i + 1] || "")) ? "agent"
      : "";
    const kind = i === 0 ? "tool"
      : words[i - 1] === "--" ? "url"
      : word === "proxy=null" ? "proxy"
      : flag || after;
    after = flag;
    if (kind === "tool") { // its name, not where it lives
      const cut = text.lastIndexOf("/") + 1;
      return `${text.slice(0, cut)}<span class="log-tool">${text.slice(cut)}</span>`;
    }
    return kind ? `<span class="log-${kind}">${text}</span>` : text;
  }).join(" ");
}

// How a run ended, last in it: "=== exit code 1 · <when>", then why it failed, or that dl-ui
// stopped it (as exit code -15 says too); or "=== ended · <when> · <why>", with no exit code (a
// listing or lookup that dl-ui stopped, say). Logs of dl-ui before 1.5 lack when, and a listing
// that went well, the line.
const END = /^=== (?:exit code (-?\d+)|ended)(?: · (\d{4}-\d\d-\d\dT\S+))?(?: · (.*))?$/;
const STOPPED = "stopped by dl-ui";

/** How a run ended, as its heading's second line says: when, after how long, and its exit code
 * (or why it has none); or how long it has been running. */
function ending(run, live) {
  const value = (text, cls = "") => `<span class="${cls || "log-value"}">${esc(text)}</span>`;
  const started = `Started ${value(when(run.at))}`;
  if (!run.end) {
    const since = `<span class="log-value" data-since="${esc(run.at)}">${esc(took(run.at, new Date()))}</span>`;
    return live ? `${started} · Running for ${since}` : `${started} · No end recorded`;
  }
  const [, code, at, why] = run.end;
  const ended = at ? ` · Ended ${value(when(at, run.at))} (${took(run.at, at)})` : "";
  const stopped = why === STOPPED || code === "-15";
  const exit = stopped ? value(code ? `Stopped by dl-ui (exit code ${code})` : "Stopped by dl-ui")
    : code ? value(`Exit code ${code}`, code === "0" ? "log-ok" : "log-failed")
    : value(`Ended: ${why || "no exit code"}`, "log-failed");
  return `${started}${ended} · ${exit}`;
}

function draw(text) {
  // Each line goes to the latest run that hasn't ended: a listing's or lookup's lines come all at
  // once as it ends, between a download's.
  const runs = [{ head: null, lines: [] }];
  const going = [];
  for (const line of text.split("\n")) {
    if (!line.trim()) continue; // (between runs)
    const end = line.match(END);
    if (line.startsWith("=== ") && !end) {
      const [what, at, ...rest] = line.slice(4).split(" · ");
      runs.push({ head: line.slice(4), what: [what, ...rest].join(" · "), at, lines: [], end: null });
      going.push(runs.at(-1));
      continue;
    }
    const run = going.at(-1) || runs.at(-1);
    run.lines.push(line);
    if (end && run.head) {
      run.end ??= end;
      going.splice(going.indexOf(run), 1);
    }
  }
  const body = (lines) => lines.map((line) => {
    if (line.startsWith("$ ")) return command(line);
    const end = line.match(END);
    if (!end?.[2]) return esc(line);
    return esc(line.replace(end[2], when(end[2]))); // its time, as in its heading
  }).join("\n").trimEnd();
  const shown = runs.filter(shows);
  const last = shown.at(-1);
  shownText = shown.map((run) => [run.head ? `=== ${run.head}` : "", ...run.lines].filter(Boolean).join("\n"))
    .filter(Boolean).join("\n\n");
  showShown(runs);
  updateCopy();
  // Its earlier lines, left out: the whole log, as a file
  const earlier = cut ? `<p class="log-cut">Only its last ${TAIL.toLocaleString()} lines are shown.
    <a href="api/jobs/${encodeURIComponent(current)}/log?whole=true" download>Download the whole log</a></p>` : "";
  const hiddenCount = runs.filter((r) => r.head).length;
  const empty = hiddenCount ? `<p class="text-body-secondary">All ${hiddenCount.toLocaleString()} run${hiddenCount === 1 ? "" : "s"} hidden by filters — <button type="button" class="btn btn-link btn-sm p-0 align-baseline" data-show-all>Show all</button></p>` : "";
  box.innerHTML = files() + earlier + shown.map((run) => {
    if (!run.head) return run.lines.length ? `<pre>${body(run.lines)}</pre>` : "";
    const open = folds.get(run.head) ?? run === last;
    return `<details data-head="${esc(run.head)}"${open ? " open" : ""}>
      <summary>${esc(run.what)}<span class="log-when">${ending(run, live && going.includes(run))}</span></summary><pre>${body(run.lines)}</pre></details>`;
  }).join("") || empty;
}

/** The eyes: how many runs are of each kind, and on the button that opens them, how many are shown
 * ("All 9 runs", or "4 of 9 runs" and its eye shut while some are hidden). */
function showShown(runs) {
  const all = runs.filter((run) => run.head);
  const shown = all.filter(shows).length;
  for (const kind of Object.keys(KINDS)) $(`#log-${kind}-count`).textContent = all.filter((run) => kindOf(run) === kind).length || "";
  $("#log-ok-count").textContent = all.filter(went).length || "";
  const btn = $("#log-shown");
  btn.firstElementChild.className = `bi bi-eye${shown < all.length ? "-slash" : ""}`;
  btn.lastElementChild.textContent = !all.length ? "All runs" : shown < all.length ? `${shown} of ${all.length} runs`
    : all.length === 1 ? "1 run" : `All ${all.length} runs`;
}

/** Each eye: open while its runs are shown, shut while they're hidden; the button that opens them
 * all again, greyed out while they are. */
function showEyes() {
  const names = { ok: "those that went well", title: "title lookups", files: "file lookups", sizes: "size lookups" };
  for (const [kind, shown] of Object.entries(show)) {
    const eye = $(`#log-show-${kind}`);
    eye.setAttribute("aria-pressed", shown);
    eye.firstElementChild.className = `bi bi-eye${shown ? "" : "-slash"}`;
    eye.title = `${shown ? "Hide" : "Show"} ${names[kind]}`;
  }
  $("#log-show-all").disabled = !Object.values(show).includes(false);
}
/** Show the runs of a kind (``kind``), or hide them. */
function setShown(kind, shown) {
  show[kind] = shown;
  storage.set(`dlui.log.show-${kind}`, shown);
}
for (const kind of Object.keys(show)) {
  $(`#log-show-${kind}`).addEventListener("click", () => {
    setShown(kind, !show[kind]);
    showEyes();
    if (raw?.trim()) draw(raw);
    else updateCopy();
  });
}
$("#log-show-all").addEventListener("click", () => {
  for (const kind of Object.keys(show)) setShown(kind, true);
  showEyes();
  if (raw?.trim()) draw(raw);
  else updateCopy();
});
showEyes();

/** Where the job's files were saved (in /downloads), folded first; as many as the queue knows of. */
function files() {
  const job = state.jobs.get(current);
  const paths = job?.files || [];
  if (!paths.length) return "";
  const count = Math.max(job.file_count || 0, paths.length);
  const more = count > paths.length ? `<li class="text-body-secondary">… and ${(count - paths.length).toLocaleString()} more</li>` : "";
  const open = folds.get("files") ?? false;
  // A listed job's are its last run's: the file picker has all of them
  const last = job.listing?.state === "ready" && job.listing.done > count;
  const what = last ? `Saved by its last run (${count.toLocaleString()} of ${job.listing.done.toLocaleString()})`
    : count === 1 ? "Its file" : `Its files (${count.toLocaleString()})`;
  return `<details data-head="files" class="log-files"${open ? " open" : ""}>
    <summary>${what}<span class="log-when">In /downloads:</span></summary>
    <ul>${paths.map((path) => `<li>${esc(path)}</li>`).join("")}${more}</ul></details>`;
}

/** Whether text in the log is selected (to copy, say): it isn't drawn anew meanwhile. */
function selecting() {
  const selection = getSelection();
  return Boolean(selection && !selection.isCollapsed && box.contains(selection.anchorNode));
}

async function refresh(scrollToEnd) {
  const id = current;
  if (!id) return;
  const scroller = box.parentElement;
  const job = state.jobs.get(id);
  // While it runs, or its files are listed or their sizes looked up
  live = Boolean(job && (ACTIVE.has(job.status) || job.listing?.state === "listing"
    || job.listing?.looking_up || job.listing?.refreshing));
  let held = false; // new lines, waiting while text is selected
  try {
    const { body: text, headers } = await api(`/jobs/${id}/log?tail=${TAIL}`, { withHeaders: true });
    if (id !== current) return;
    const atEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
    const saved = JSON.stringify(state.jobs.get(id)?.files || []);
    const changed = text !== raw || saved !== drawnFiles;
    held = changed && selecting();
    if (changed && !held) {
      raw = text;
      cut = headers.get("X-Log-Cut") === "1";
      drawnFiles = saved;
      if (text.trim()) draw(text);
      else {
        shownText = "";
        showShown([]);
        updateCopy();
        box.innerHTML = `${files()}(no output yet)`;
      }
    } else if (live) { // how long runs have been running, in place
      for (const el of box.querySelectorAll("[data-since]")) el.textContent = took(el.dataset.since, new Date());
    }
    if ((scrollToEnd || atEnd) && !selecting()) scroller.scrollTop = scroller.scrollHeight;
  } catch (e) {
    if (id !== current) return;
    raw = null; // next successful poll restores the log even if text didn't change
    box.textContent = e.message;
    updateCopy();
  }
  $("#log-live").textContent = held ? "New lines wait while text is selected" : "";
  clearTimeout(timer);
  if (live || held) timer = setTimeout(() => refresh(false), 1000); // (held: once it's let go of)
}

// Folded or opened by hand: kept so, as the log grows.
box.addEventListener("click", (ev) => {
  if (ev.target.closest("[data-show-all]")) {
    $("#log-show-all").click();
    return;
  }
  const run = ev.target.closest("summary")?.parentElement;
  if (run) folds.set(run.dataset.head, !run.open);
});

modalEl.addEventListener("hidden.bs.modal", () => {
  current = null;
  clearTimeout(timer);
});

on("job", ({ job }) => {
  if (current && job.id === current) setHeader(job);
});

// What's shown: all of it, as it is, or the runs shown
$("#log-copy").addEventListener("click", async () => {
  const text = copyable();
  if (!text) return;
  const hiding = Object.values(show).includes(false);
  const done = hiding ? "Runs shown copied" : cut ? `Its last ${TAIL.toLocaleString()} lines copied` : "Log copied";
  if (await copyText(text, modalEl)) toast(done, "success");
  else toast("Couldn't copy the log", "secondary");
});
