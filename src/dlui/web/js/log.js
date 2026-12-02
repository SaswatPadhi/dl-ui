// Log viewer modal; refreshes every 2 s while the job runs, or its files are listed or their sizes
// looked up. Each run of a tool (an attempt, a listing, a lookup) folds away, all but the latest,
// under what it was, then when it started and ended and its exit code; command lines show their
// tool, proxy, speed limit and link in color.

import { ACTIVE, jobTitle, state } from "./state.js";
import { $, api, copyText, esc, toast } from "./util.js";

const modalEl = $("#log-modal");
const modal = new bootstrap.Modal(modalEl);
const box = $("#log-text");
let current = null;
let timer = null;
let raw = ""; // the log as shown
let folds = new Map(); // a run's heading -> open, as the user left it

export function openLog(id) {
  current = id;
  raw = "";
  folds = new Map();
  const job = state.jobs.get(id);
  $("#log-title").textContent = job ? jobTitle(job) : id;
  $("#log-site").textContent = job?.site || "";
  box.textContent = "Loading…";
  modal.show();
  refresh(true);
}

/** "14:01:31", or "Dec 1, 14:01:31" on another day than ``since`` (today). */
function when(iso, since = new Date()) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
  const day = d.toDateString() === new Date(since).toDateString() ? "" : `${d.toLocaleDateString([], { month: "short", day: "numeric" })}, `;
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
    return live ? `${started} · Running for ${value(took(run.at, new Date()))}` : `${started} · No end recorded`;
  }
  const [, code, at, why] = run.end;
  const ended = at ? ` · Ended ${value(when(at, run.at))} (${took(run.at, at)})` : "";
  const stopped = why === STOPPED || code === "-15";
  const exit = stopped ? value(code ? `Stopped by dl-ui (exit code ${code})` : "Stopped by dl-ui")
    : code ? value(`Exit code ${code}`, code === "0" ? "log-ok" : "log-failed")
    : value(`Ended: ${why || "no exit code"}`, "log-failed");
  return `${started}${ended} · ${exit}`;
}

function draw(text, live) {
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
  const last = runs.length - 1;
  box.innerHTML = runs.map((run, i) => {
    if (!run.head) return run.lines.length ? `<pre>${body(run.lines)}</pre>` : "";
    const open = folds.get(run.head) ?? i === last;
    return `<details data-head="${esc(run.head)}"${open ? " open" : ""}>
      <summary>${esc(run.what)}<span class="log-when">${ending(run, live && going.includes(run))}</span></summary><pre>${body(run.lines)}</pre></details>`;
  }).join("");
}

async function refresh(scrollToEnd) {
  const id = current;
  if (!id) return;
  const scroller = box.parentElement;
  const job = state.jobs.get(id);
  // While it runs, or its files are listed or their sizes looked up
  const live = Boolean(job && (ACTIVE.has(job.status) || job.listing?.state === "listing"
    || job.listing?.looking_up || job.listing?.refreshing));
  try {
    const text = await api(`/jobs/${id}/log?tail=2000`);
    if (id !== current) return;
    const atEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
    if (text !== raw || live) { // (live: how long it has been running)
      raw = text;
      if (text.trim()) draw(text, live);
      else box.textContent = "(no output yet)";
    }
    if (scrollToEnd || atEnd) scroller.scrollTop = scroller.scrollHeight;
  } catch (e) {
    box.textContent = e.message;
  }
  $("#log-live").textContent = live ? "Live: refreshing every 2 s" : "";
  clearTimeout(timer);
  if (live) timer = setTimeout(() => refresh(false), 2000);
}

// Folded or opened by hand: kept so, as the log grows.
box.addEventListener("click", (ev) => {
  const run = ev.target.closest("summary")?.parentElement;
  if (run) folds.set(run.dataset.head, !run.open);
});

modalEl.addEventListener("hidden.bs.modal", () => {
  current = null;
  clearTimeout(timer);
});

$("#log-copy").addEventListener("click", async () => {
  if (await copyText(raw.trim(), modalEl)) toast("Log copied", "success");
  else toast("Couldn't copy the log", "secondary");
});
