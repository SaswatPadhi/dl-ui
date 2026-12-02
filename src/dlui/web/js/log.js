// Log viewer modal; refreshes every 2 s while the job is active. Each run of a tool (an attempt,
// a listing, a lookup) folds away, all but the latest; command lines show their tool, proxy,
// speed limit and link in color.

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

/** "14:01:31", or "Dec 1, 14:01:31" on another day. */
function when(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
  const day = d.toDateString() === new Date().toDateString() ? "" : `${d.toLocaleDateString([], { month: "short", day: "numeric" })}, `;
  return day + time;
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

// A run that dl-ui stopped (a pause, a new choice of files or speed limit, a job that starts
// while its sizes are looked up, …) ends with SIGTERM: exit code -15, which isn't a failure.
const STOPPED = "=== exit code -15";

function draw(text) {
  const runs = [{ head: null, lines: [] }];
  for (const line of text.replace(/^\n+/, "").split("\n")) {
    if (line.startsWith("=== ") && !line.startsWith("=== exit code")) runs.push({ head: line.slice(4), lines: [] });
    else runs.at(-1).lines.push(line);
  }
  const body = (lines) => lines.map((line) => (line.startsWith("$ ") ? command(line)
    : line.startsWith(STOPPED) ? esc(`=== stopped by dl-ui${line.slice(STOPPED.length)} (exit code -15)`)
    : esc(line))).join("\n").trimEnd();
  const last = runs.length - 1;
  box.innerHTML = runs.map((run, i) => {
    if (!run.head) return run.lines.some((line) => line.trim()) ? `<pre>${body(run.lines)}</pre>` : "";
    const [what, at, ...rest] = run.head.split(" · ");
    const exit = run.lines.find((line) => line.startsWith("=== exit code"))?.match(/-?\d+/)?.[0];
    const ended = exit == null ? "" : exit === "-15" ? "\u00a0· stopped" // by dl-ui (SIGTERM): not a failure
      : `\u00a0· <span class="${exit === "0" ? "" : "log-failed"}">exit ${exit}</span>`;
    const open = folds.get(run.head) ?? i === last;
    return `<details data-head="${esc(run.head)}"${open ? " open" : ""}>
      <summary>${esc([what, when(at), ...rest].join("\u00a0· "))}${ended}</summary><pre>${body(run.lines)}</pre></details>`;
  }).join("");
}

async function refresh(scrollToEnd) {
  const id = current;
  if (!id) return;
  const scroller = box.parentElement;
  try {
    const text = await api(`/jobs/${id}/log?tail=2000`);
    if (id !== current) return;
    const atEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
    if (text !== raw) {
      raw = text;
      if (text.trim()) draw(text);
      else box.textContent = "(no output yet)";
    }
    if (scrollToEnd || atEnd) scroller.scrollTop = scroller.scrollHeight;
  } catch (e) {
    box.textContent = e.message;
  }
  const job = state.jobs.get(id);
  const live = Boolean(job && ACTIVE.has(job.status));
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
