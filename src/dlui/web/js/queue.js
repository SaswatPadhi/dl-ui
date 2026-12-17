// The job list: one card per job, kept in sync with SSE events. No pagination. Waiting jobs say
// where they are in line (they start oldest first), and any of them can go first. A tap on a card's
// buttons soon after one on them, which changed them, is a double tap's second: it doesn't land on
// the button that took the first one's place (Remove, where Cancel was). A job's title opens its file
// picker; the icon before it copies its link. A card's eye hides the job from the queue (it goes on as
// it was), on every device: the eye above (in the navbar, per browser) shows hidden ones again, their
// eyes shut, as it's open.

import { ask, promptText } from "./ask.js";
import { openFiles } from "./files.js";
import { openLog } from "./log.js";
import {
  ACTIVE, emit, groupMembers, groupTitle, on, profile, proxyBadge, sortedJobs, state, toolBadge, UNTITLED,
} from "./state.js";
import { $, api, bytes, clock, copyLink, esc, eta, format, parseSpeed, speed, storage, toast } from "./util.js";

const list = $("#jobs");
const nodes = new Map(); // job id -> element
const frames = new Map(); // group id -> frame element
const collapsed = new Set(storage.get("dlui.groups.collapsed", []));
let selectMode = false;
const selected = new Set(); // selected job ids in Select mode
let showHidden = storage.get("dlui.queue.showHidden", false); // hidden jobs shown too (the eye above, open)
/** Whether a job's card is in the queue. */
const inQueue = (job) => showHidden || !job.hidden;

const STATUS = {
  queued: ["bi-hourglass-split", "text-body-secondary", "Queued"],
  paused: ["bi-pause-circle-fill", "text-warning", "Paused"],
  running: ["bi-arrow-down-circle-fill", "text-primary", "Downloading"],
  completed: ["bi-check-circle-fill", "text-success", "Done"],
  failed: ["bi-x-octagon-fill", "text-danger", "Failed"],
  cancelled: ["bi-slash-circle", "text-body-secondary", "Cancelled"],
};

/** A value that never breaks across lines, e.g. "ETA 3:33". */
const tight = (text) => text.replaceAll(" ", "\u00a0");
const count = (n, word) => tight(`${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`);
/** Whether a job's listing is the one file it saved (curl's), to play: its card says nothing of it. */
const oneFile = (job) => Boolean(state.tools.find((t) => t.id === job.tool)?.one_file);

/** A job's line under its title, as markup: the same parts, in the same order, whatever its state
 * (those it has). What it's doing or waiting for: its step, its place in line ("Retrying: 4:19 PM",
 * in gold: one that failed for now, or that MEGA's quota holds), listing its files or finding
 * their sizes; or, finished, when it ended, first ("Finished: 4:48 PM"; "Failed: 4:48 PM", in red;
 * "Cancelled: 4:48 PM"), and when its files that failed are tried again: "Finished: 4:48 PM (Retrying: 4:53 PM)". Why it
 * failed is in its log, not here. Its files: "184 / 615 files"
 * (downloaded, of those chosen), "615 files" (all of them downloaded, or none yet of a job waiting
 * to), "5 / 10 files" (completed, downloaded of all that it has: some weren't chosen, or new ones
 * were found since), "13+ files" (more than are known: being listed, or its listing's limits stopped it), and
 * those skipped, unavailable and failed. How far it is,
 * unfinished: "30%". How big: "300 MB / 1.2 GB", or "1.2 GB" as its files are; "+" while there's
 * more than is known. Its speed and ETA, running; its attempts, failed. */
function statsHtml(job) {
  const s = job.stats || {};
  const running = job.status === "running", waiting = job.status === "queued" || job.status === "paused";
  // Listed: its chosen files, over all its runs (a waiting job's as they're found). (A curl job's
  // listing is its one file, to play: its card says nothing of that.)
  const listed = job.listing?.state === "ready" || (waiting && job.listing?.state === "listing");
  const l = listed && !oneFile(job) ? job.listing : null;
  const more = l?.state === "listing"; // more may be found
  const cut = Object.keys(l?.cut || {}).length > 0; // its limits stopped its listing: more are there
  const ended = { failed: "Failed", cancelled: "Cancelled" }[job.status] ?? "Finished";
  const finished = !running && !waiting && job.finished_at ? tight(`${ended}: ${clock(job.finished_at)}`) : "";
  const retrying = job.retry_at ? tight(`Retrying: ${clock(job.retry_at, true)}`) : ""; // (its time, after midnight too)
  // The first part, in its status's color: failed, or waiting to be tried again
  const mark = job.status === "failed" ? "text-danger" : job.status === "queued" && retrying ? "text-gold" : "";
  const parts = [];
  if (running && s.stage && s.stage !== "downloading" && s.stage !== "downloaded") parts.push(s.stage);
  if (job.status === "queued") parts.push(retrying || (inLine.has(job.id) ? placeText(job.id) : ""));
  else if (finished) parts.push(retrying ? `${finished} (${retrying})` : finished); // (and its files that failed)
  else if (retrying) parts.push(retrying);
  if (more) parts.push(l.in_line ? "in line to list files…" : "listing files…");
  else if (waiting && l?.looking_up) parts.push("finding sizes…");
  // All of its files downloaded, or none yet of one waiting to: just how many and how big they are.
  const whole = l && ((!more && l.done >= l.selected) || (waiting && !l.done));
  // Completed without all of its files (some not chosen, new ones found since): downloaded, of all
  // that it has (but those unavailable): "5 / 10 files · 1.2 GB / 3.4 GB".
  const has = l ? l.total - l.gone : 0;
  const short = job.status === "completed" && l && !more && l.selected > 0 && l.done < has && l.size_all != null;
  if (short) parts.push(tight(`${l.done.toLocaleString()} / ${has.toLocaleString()}${cut ? "+" : ""} files`));
  else if (l?.total > 0) {
    const of = `${l.selected.toLocaleString()}${more || cut ? "+" : ""}`;
    const files = `${whole ? of : `${l.done.toLocaleString()} / ${of}`} file${l.selected === 1 && !more && !cut ? "" : "s"}`;
    parts.push(tight(l.selected ? files : "no files chosen"));
  } else if (running && s.items) parts.push(tight(`${(s.item - 1).toLocaleString()} / ${s.items.toLocaleString()} files`)); // (those before the one it's on)
  else if (running && s.files_done) parts.push(tight(`${s.files_done.toLocaleString()}+ files`));
  else if (job.status === "completed" && job.file_count > 1) parts.push(count(job.file_count, "file"));
  if (!l && s.files_skipped && (running || job.status === "completed")) parts.push(tight(`${s.files_skipped.toLocaleString()} skipped`));
  if (unavailable(job)) parts.push(tight(`${unavailable(job).toLocaleString()} unavailable`));
  if (failedFiles(job)) parts.push(tight(`${failedFiles(job).toLocaleString()} failed`));
  const far = running ? job.progress : !waiting ? null : !job.listing ? job.progress
    : l?.state === "ready" && l.done ? (l.size && !l.unsized ? 100 * l.done_size / l.size : 100 * l.done / l.selected) : null;
  if (far != null && (running || far > 0)) parts.push(`${Math.floor(far)}%`);
  if (running) {
    const total = s.bytes_total || l?.size;
    parts.push(sizes(s.bytes_done, total, !s.bytes_total && (!l || l.unsized > 0), whole));
    if (s.speed) parts.push(`${bytes(s.speed)}/s`);
    const left = eta(s.eta); // (none past 99 days)
    if (left && (l || s.stage === "downloading")) parts.push(tight(`ETA ${left}`));
  } else if (short) parts.push(sizes(l.done_size, l.size_all, l.unsized_all > 0, false));
  else if (l) parts.push(sizes(l.done_size, l.size, more || l.unsized > 0, whole));
  // How much its files take, over all its runs (of jobs done before dl-ui kept that: the last run's)
  else if (job.status === "completed") parts.push(sizes(0, s.saved ?? (job.file_count > 1 ? null : s.bytes_total || s.bytes_done), false, true));
  if (job.status === "failed" && job.attempts > 1) parts.push(count(job.attempts, "attempt"));
  if (running && !parts.some(Boolean)) parts.push("starting…");
  return parts.filter(Boolean).map((part, i) => (i === 0 && mark ? `<span class="${mark}">${esc(part)}</span>` : esc(part)))
    .join(" · ");
}

/** When a job was added: "Dec 15, 4:31 PM" (another year's with it). */
function addedAt(iso) {
  const d = new Date(iso);
  const year = d.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
  return format(d, { year, month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** How many of a job's files its site no longer has, at least: as its listing has them, or as its
 * last run found them (a feed's episodes, say, which its listing knows by other keys). */
const unavailable = (job) => Math.max(job.listing?.gone || 0, job.stats?.files_gone || 0);

/** How many of a job's files failed to download, not for good (tried again): of a listed job, those
 * chosen. */
const failedFiles = (job) => (job.listing?.state === "ready" ? job.listing.failed : job.stats?.files_failed) || 0;

/** How big: "300 MB / 1.2 GB" (downloaded, of all); ``whole`` (or all of it downloaded), just "1.2
 * GB"; "+" if there's more than ``total`` says (some sizes not known, more files coming); "137 MB+"
 * with no total known. */
function sizes(done, total, more, whole) {
  const plus = more ? "+" : "";
  if (!total) return done ? tight(`${bytes(done)}${plus}`) : "";
  const all = whole || (done >= total && !more);
  return tight(all ? `${bytes(total)}${plus}` : `${bytes(done || 0)} / ${bytes(total)}${plus}`);
}

// Where each waiting job is in line: they start oldest first, as downloads end, but a profile
// held to fewer at once has its jobs wait for its own (those before them in line, and running).
let inLine = new Map(); // id -> [place, profile] (profile: the full one it waits for, else null)
/** Each waiting job's place (those waiting to be retried later aside), as the server takes them: by
 * when they came, to the microsecond (to the second for jobs from before 1.7, which tie by where
 * they're shown); the ids of those whose place changed. */
function lineUp() {
  const waiting = [...state.jobs.values()].filter((job) => job.status === "queued" && !job.retry_at)
    .sort((a, b) => (a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.position - b.position));
  const going = new Map(); // profile -> its downloads running, and those before in line to
  for (const job of state.jobs.values()) if (job.status === "running") going.set(job.proxy, (going.get(job.proxy) || 0) + 1);
  const behind = new Map(); // profile -> how many wait for it
  let place = 0;
  const before = inLine;
  inLine = new Map(waiting.map((job) => {
    const limit = profile(job.proxy).max_active;
    if (limit != null && (going.get(job.proxy) || 0) >= limit) {
      behind.set(job.proxy, (behind.get(job.proxy) || 0) + 1);
      return [job.id, [behind.get(job.proxy), job.proxy]];
    }
    going.set(job.proxy, (going.get(job.proxy) || 0) + 1);
    return [job.id, [++place, null]];
  }));
  const key = (id) => String(before.get(id) ?? "");
  return [...new Set([...before.keys(), ...inLine.keys()])].filter((id) => key(id) !== String(inLine.get(id) ?? ""));
}

/** First in line, a job whose profile is full still waits for one of its downloads to end: say so. */
function waitsForProfile(job) {
  const p = job && profile(job.proxy);
  let running = 0;
  for (const other of state.jobs.values()) running += other.status === "running" && other.proxy === job?.proxy;
  if (p?.max_active != null && running >= p.max_active) {
    toast(`Next through ${p.name}, once one of its downloads ends (${p.max_active} at a time)`, "secondary");
  }
}

/** "next in line", "#3 in line"; or for a full profile's, "next for Home SSH". */
function placeText(id) {
  const [n, waits] = inLine.get(id);
  return tight(`${n === 1 ? "next" : `#${n}`} ${waits ? `for ${profile(waits).name}` : "in line"}`);
}

function button(action, icon, title, id, cls = "btn-outline-secondary") {
  return `<button type="button" class="btn ${cls}" data-action="${action}" data-id="${id}" title="${title}" aria-label="${title}"><i class="bi ${icon}"></i></button>`;
}

/** What tapping a job's title does: open its file picker ("files"), or say why it has none ("why": its
 * files couldn't be listed; not a completed job's, whose files come from disk); null where it has none
 * (a tool that lists nothing; a curl download's, until its file is saved). */
function pick(job) {
  const tool = state.tools.find((t) => t.id === job.tool);
  if (!tool?.can_list || (tool.one_file && !job.files?.length)) return null;
  return job.listing?.state === "error" && job.status !== "completed" ? "why" : "files";
}

const group = (...buttons) => `<div class="btn-group btn-group-sm">${buttons.join("")}</div>`;

/** A job's way out, under its status icon, apart from its other buttons (beside them, a tap meant for
 * the files button stopped downloads): Cancel while it's unfinished, Remove once it's finished. */
function exit(job) {
  const id = esc(job.id);
  return ACTIVE.has(job.status) || job.status === "paused" ? group(button("cancel", "bi-x-lg", "Cancel", id))
    : group(button("remove", "bi-trash3", "Remove from list (files stay)", id));
}

function actions(job) {
  const id = esc(job.id);
  const log = group(button("log", "bi-journal-text", "Log", id)); // last on every card
  // Its eye: open, it hides the job from the queue; shut (a hidden job, shown as the eye above is open),
  // it shows it again.
  const eye = job.hidden ? button("hide", "bi-eye-slash", "Hidden: show it in the queue again", id)
    : button("hide", "bi-eye", "Hide from the queue", id);
  if (ACTIVE.has(job.status)) {
    const pause = button("pause", "bi-pause-fill", "Pause (choose files, resume later)", id);
    const now = job.retry_at ? button("next", "bi-arrow-clockwise", "Retry now", id)
      : inLine.get(job.id)?.[0] > 1 ? button("next", "bi-chevron-double-up", "Start next", id) : "";
    return group(now, pause, eye) + log;
  }
  if (job.status === "paused") {
    return group(button("resume", "bi-play-fill", "Resume", id, "btn-outline-success"), eye) + log;
  }
  // Done, nothing to retry: but files that failed, or that the site didn't have, which a retry tries again.
  if (job.status === "completed" && !unavailable(job) && !failedFiles(job)) return `${group(eye)}${log}`;
  const again = [failedFiles(job) && "the files that failed", unavailable(job) && "the unavailable files"].filter(Boolean).join(" and ");
  const toolItems = [{ id: "auto", name: "Auto" }, ...state.tools]
    .map((t) => `<li><button class="dropdown-item" type="button" data-action="retry" data-id="${id}" data-tool="${esc(t.id)}">
        ${esc(t.name)}${t.id === job.tool ? ' <span class="text-body-secondary">(same)</span>' : ""}</button></li>`)
    .join("");
  const proxyItems = state.proxies.profiles
    .map((p) => `<li><button class="dropdown-item" type="button" data-action="retry" data-id="${id}" data-proxy="${esc(p.id)}">
        ${proxyBadge(p)}${p.id === job.proxy ? ' <span class="text-body-secondary">(same)</span>' : ""}</button></li>`)
    .join("");
  return `<div class="btn-group btn-group-sm">
      ${button("retry", "bi-arrow-clockwise", job.status === "completed" ? `Retry: try ${again} again` : "Retry", id)}
      <button type="button" class="btn btn-outline-secondary dropdown-toggle dropdown-toggle-split" data-bs-toggle="dropdown"
        aria-expanded="false" title="Retry with another tool or proxy"><span class="visually-hidden">Retry with…</span></button>
      <ul class="dropdown-menu dropdown-menu-end small">
        <li><h6 class="dropdown-header">Retry with tool</h6></li>${toolItems}
        <li><hr class="dropdown-divider"></li>
        <li><h6 class="dropdown-header">Retry via</h6></li>${proxyItems}
      </ul>
    </div>
    ${group(eye)}${log}`;
}

/** A card gone from the queue. */
function drop(el) {
  el.remove();
}

// A card, made once: render() changes only what changed in it, so that its bar slides on (and its
// stripes keep moving) rather than starting over with each update, and buttons stay under the finger.
const CARD = `<div class="top"></div>
  <i class="bi status-icon" role="img"></i>
  <i class="bi bi-exclamation-triangle-fill text-warning restarts" title="Can't resume: paused, the file it's on starts over"></i>
  <div class="head d-flex align-items-center gap-2"></div>
  <div class="body text-body-secondary">
    <div class="exit"></div><div class="chips"></div>
    <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100"><div class="progress-bar"></div></div>
    <div class="actions"></div><div class="stats"></div>
  </div>`;
const drawn = new WeakMap(); // element -> the markup in it
const changed = new WeakMap(); // a card's buttons (its way out, or the others) -> when they last changed
const tapped = new WeakMap(); // a card's buttons (its way out, or the others) -> when they were last tapped, and which
const SETTLE = 600; // ms: a tap this soon after one on them is a double tap's second, if they changed since or it's the same
const BUTTONS = ["exit", "actions"]; // a card's buttons: its way out, under its status icon, and the others

/** Set an element's markup, unless it has it already. The focus, if it was in there, goes to what's
 * in its place (the button for the same action, else the first), not lost (keys would start over);
 * but not to Remove where Cancel was, whose key pressed again would remove the job it stopped: to the
 * card's other buttons' first instead. */
function put(el, html) {
  if (drawn.get(el) === html) return;
  const before = drawn.has(el); // (a card's first buttons: no taps to take for a double tap's)
  const focused = el.contains(document.activeElement) ? document.activeElement.dataset.action || "" : null;
  drawn.set(el, html);
  el.innerHTML = html;
  if (focused !== null && !el.contains(document.activeElement)) {
    const same = el.querySelector(`[data-action="${CSS.escape(focused)}"]`);
    const way = el.classList.contains("exit");
    (same || (way ? el.closest(".job")?.querySelector(".actions button") : el.querySelector("button")))?.focus({ preventScroll: true });
  }
  if (before && BUTTONS.some((c) => el.classList.contains(c))) changed.set(el, performance.now()); // (events' timeStamp's clock)
}

/** A running job's bar: how far it is, or stripes while that isn't known. */
/** How much of a job is downloaded, 0 to 100, or null if that isn't known: as it runs, as its
 * tool says (and of a listed job's chosen files, all of its runs); else of a listed one's chosen
 * files, by their sizes where all are known (else by how many), or as far as its last run got. */
function grabbed(job) {
  if (job.status === "running" || !job.listing || job.listing.state !== "ready") return job.progress ?? null;
  const l = job.listing;
  if (!l.selected) return null;
  return l.size && !l.unsized ? 100 * l.done_size / l.size : 100 * l.done / l.selected;
}

/** A job's bar: a running one's, blue, a soft light sweeping along it (striped while how far it is
 * isn't known); a paused one's, yellow, a failed one's, red, and a cancelled one's, gray, still:
 * how much of it is downloaded (empty where nothing is, or that isn't known). */
const STILL = { paused: "bg-warning", failed: "bg-danger", cancelled: "bg-secondary" };
function drawBar(el, job) {
  const still = job.status in STILL;
  el.hidden = job.status !== "running" && !still;
  if (el.hidden) return;
  const value = still ? grabbed(job) ?? 0 : grabbed(job);
  const bar = el.firstElementChild;
  for (const [status, color] of Object.entries(STILL)) bar.classList.toggle(color, job.status === status);
  const known = value != null;
  bar.classList.toggle("flowing", !still && known);
  const scale = `scaleX(${known ? Math.min(Math.max(value, 0), 100) / 100 : 1})`;
  if (bar.classList.contains("progress-bar-striped") === known) { // stripes to a bar, or back: at once
    bar.classList.toggle("progress-bar-striped", !known);
    bar.classList.toggle("progress-bar-animated", !known);
    bar.style.transition = "none";
    bar.style.transform = scale;
    void getComputedStyle(bar).transform; // (that scale, before sliding again)
    bar.style.transition = "";
  } else bar.style.transform = scale;
  if (known) el.setAttribute("aria-valuenow", value);
  else el.removeAttribute("aria-valuenow");
}

function render(job) {
  let el = nodes.get(job.id);
  if (!el) {
    el = document.createElement("div");
    el.innerHTML = CARD;
    nodes.set(job.id, el);
  }
  const [icon, color, label] = STATUS[job.status] || STATUS.queued;
  const picked = selectMode && selected.has(job.id);
  el.className = `list-group-item job status-${job.status}${picked ? " selected" : ""}`;
  el.dataset.id = job.id;
  const status = el.querySelector(".status-icon");
  status.className = `bi ${icon} ${color} status-icon`;
  status.title = label;
  status.setAttribute("aria-label", label);
  // Under the status icon: a download that pausing would start over, as it can't resume.
  el.querySelector(".restarts").hidden = !(job.resumable === false && (ACTIVE.has(job.status) || job.status === "paused"));
  // A completed job whose link has new files (found by listing it again): how many, by its title.
  const added = job.status === "completed" && job.listing?.new
    ? `<span class="badge rounded-pill text-bg-info" title="New files: choose them in the file picker">${job.listing.new}&nbsp;new</span>` : "";
  const title = job.title; // (no link: those are for logs)
  // Its title opens its file picker (or says why it has none); the icon before it copies its link.
  const name = `<span class="title${title ? "" : " untitled"}"${title ? ` title="${esc(title)}"` : ""}>${esc(title || UNTITLED)}</span>`;
  const how = pick(job);
  const opens = !how ? `<span class="job-open">${name}</span>`
    : `<a href="#" role="button" class="job-open" data-action="${how}" data-id="${job.id}"${how === "why"
      ? ` data-why="${esc(job.listing.error)}"` : ""}>${name}</a>`;
  const copy = `<button type="button" class="copy-link job-copy" data-action="copy" data-id="${job.id}"
    title="Copy the link" aria-label="Copy the link"><i class="bi bi-copy small"></i></button>`;
  put(el.querySelector(".head"), `<span class="job-name">${copy}${opens}${added}</span>`);
  // Above it: optional selection checkbox, its profile, when it was added, and its tool
  const check = `<input type="checkbox" class="form-check-input sel-check job-check" data-select-job="${esc(job.id)}"
    aria-label="Select download"${selected.has(job.id) ? " checked" : ""}>`;
  const via = proxyBadge(profile(job.proxy));
  put(el.querySelector(".top"), `${check}${via}<span class="added">Added: ${esc(addedAt(job.added_at || job.created_at))}</span>
    ${toolBadge(job.tool)}`);
  const own = parseSpeed(job.options?.rate_limit); // its own speed limit
  const limit = own ? `<span class="badge rounded-pill site" title="This download's speed limit">
    <i class="bi bi-speedometer2"></i> ${speed(own)}</span>` : "";
  put(el.querySelector(".chips"), `${job.site ? `<span class="badge rounded-pill site">${esc(job.site)}</span>` : ""}${limit}`);
  put(el.querySelector(".stats"), statsHtml(job));
  put(el.querySelector(".exit"), exit(job));
  put(el.querySelector(".actions"), actions(job));
  drawBar(el.querySelector(".progress"), job);
  return el;
}

const GROUP_FRAME = `<div class="group-head">
    <input type="checkbox" class="form-check-input sel-check group-check" aria-label="Select group">
    <button type="button" class="group-toggle" data-group-action="toggle"></button>
    <div class="group-meta"></div>
    <div class="group-proxies d-none d-sm-inline-flex"></div>
    <div class="dropdown">
      <button type="button" class="btn btn-sm btn-outline-secondary py-0 px-1" data-bs-toggle="dropdown"
        aria-expanded="false" title="Group actions" aria-label="Group actions"><i class="bi bi-three-dots"></i></button>
      <ul class="dropdown-menu dropdown-menu-end small group-menu"></ul>
    </div>
  </div>
  <div class="progress group-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" hidden><div class="progress-bar"></div></div>
  <div class="group-body"></div>`;

/** Aggregate byte progress across a group's jobs (0..100), or null when none are unfinished. */
function groupProgress(members) {
  if (!members.some((j) => ACTIVE.has(j.status) || j.status === "paused")) return null;
  let done = 0, total = 0, known = 0, pctSum = 0;
  for (const job of members) {
    const s = job.stats || {};
    const l = job.listing?.state === "ready" && !oneFile(job) ? job.listing : null;
    const size = s.bytes_total || l?.size || (job.status === "completed" ? s.saved || 0 : 0);
    if (size > 0) {
      total += size;
      done += job.status === "completed" ? size : (s.bytes_done || l?.done_size || 0);
    }
    const g = job.status === "completed" ? 100 : grabbed(job);
    if (g != null) { pctSum += g; known++; }
  }
  if (total > 0) return Math.min(100, Math.max(0, (100 * done) / total));
  return known ? pctSum / members.length : null;
}

function renderGroup(grp, visible) {
  let el = frames.get(grp.id);
  if (!el) {
    el = document.createElement("div");
    el.innerHTML = GROUP_FRAME;
    frames.set(grp.id, el);
  }
  const all = groupMembers(grp.id);
  const fold = collapsed.has(grp.id);
  el.className = `job-group${fold ? " collapsed" : ""}`;
  el.dataset.groupId = grp.id;

  const check = el.querySelector(".group-check");
  check.dataset.selectGroup = grp.id;
  const selCount = visible.filter((j) => selected.has(j.id)).length;
  check.checked = visible.length > 0 && selCount === visible.length;
  check.indeterminate = selCount > 0 && selCount < visible.length;

  const title = groupTitle(grp, all);
  const toggle = el.querySelector(".group-toggle");
  toggle.dataset.group = grp.id;
  toggle.setAttribute("aria-expanded", String(!fold));
  put(toggle, `<i class="bi bi-chevron-${fold ? "right" : "down"} text-body-secondary"></i><span class="group-name" title="${esc(title)}">${esc(title)}</span>`);

  // Counts by status, total size & active speed
  const counts = {};
  let totalSize = 0, rate = 0;
  const proxies = new Map();
  for (const j of visible) {
    counts[j.status] = (counts[j.status] || 0) + 1;
    const s = j.stats || {};
    const l = j.listing?.state === "ready" && !oneFile(j) ? j.listing : null;
    totalSize += s.bytes_total || l?.size || (j.status === "completed" ? s.saved || 0 : 0);
    if (j.status === "running" && s.speed) rate += s.speed;
    if (!proxies.has(j.proxy)) proxies.set(j.proxy, profile(j.proxy));
  }
  const metaParts = Object.entries(STATUS)
    .filter(([st]) => counts[st])
    .map(([st, [icon, cls, lbl]]) => `<span class="${st === "paused" ? "text-gold" : cls}" title="${counts[st]} ${lbl.toLowerCase()}"><i class="bi ${icon}"></i>${counts[st]}</span>`);
  if (totalSize > 0) metaParts.push(esc(bytes(totalSize)));
  if (rate > 0) metaParts.push(esc(`${bytes(rate)}/s`));
  put(el.querySelector(".group-meta"), metaParts.join(" "));
  put(el.querySelector(".group-proxies"), [...proxies.values()].map(proxyBadge).join(""));

  const others = [...state.groups.values()].filter((g) => g.id !== grp.id).sort((a, b) => a.position - b.position);
  const canPause = all.some((j) => ACTIVE.has(j.status));
  const canResume = all.some((j) => j.status === "paused");
  const canClear = all.some(clears);
  const mergeItems = others.length
    ? `<li><hr class="dropdown-divider"></li><li><h6 class="dropdown-header">Merge into</h6></li>` + others.map((o) =>
      `<li><button type="button" class="dropdown-item text-truncate" data-group-action="merge" data-group="${esc(grp.id)}" data-into="${esc(o.id)}">${esc(groupTitle(o))}</button></li>`).join("")
    : "";
  put(el.querySelector(".group-menu"), `
    <li><button type="button" class="dropdown-item" data-group-action="rename" data-group="${esc(grp.id)}"><i class="bi bi-pencil"></i> Rename</button></li>
    ${mergeItems}
    <li><hr class="dropdown-divider"></li>
    <li><button type="button" class="dropdown-item" data-group-action="pause" data-group="${esc(grp.id)}" ${canPause ? "" : "disabled"}><i class="bi bi-pause-fill"></i> Pause</button></li>
    <li><button type="button" class="dropdown-item" data-group-action="resume" data-group="${esc(grp.id)}" ${canResume ? "" : "disabled"}><i class="bi bi-play-fill"></i> Resume</button></li>
    <li><button type="button" class="dropdown-item" data-group-action="clear" data-group="${esc(grp.id)}" ${canClear ? "" : "disabled"}><i class="bi bi-check2-all"></i> Clear done</button></li>
    <li><hr class="dropdown-divider"></li>
    <li><button type="button" class="dropdown-item" data-group-action="ungroup" data-group="${esc(grp.id)}"><i class="bi bi-box-arrow-up-right"></i> Ungroup</button></li>`);

  const prog = groupProgress(visible);
  const barWrap = el.querySelector(".group-progress");
  barWrap.hidden = prog == null;
  if (prog != null) {
    const bar = barWrap.firstElementChild;
    const running = visible.some((j) => j.status === "running");
    bar.className = `progress-bar${running ? " flowing" : " bg-warning"}`;
    bar.style.transform = `scaleX(${prog / 100})`;
    barWrap.setAttribute("aria-valuenow", Math.round(prog));
  }

  const body = el.querySelector(".group-body");
  body.hidden = fold;
  return el;
}

/** Whether Clear removes a job: a completed or cancelled one, not hidden (kept, out of sight). */
const clears = (job) => (job.status === "completed" || job.status === "cancelled") && !job.hidden;

function renderHeader() {
  const c = { running: 0, queued: 0, paused: 0, completed: 0, failed: 0, cancelled: 0 };
  const jobs = [...state.jobs.values()];
  const shown = jobs.filter(inQueue);
  for (const job of shown) c[job.status] = (c[job.status] || 0) + 1;
  // Each in its status icon's color (queued and cancelled: gray, as the rest of the line; paused,
  // a darker yellow, as text)
  const words = { running: "running", queued: "queued", paused: "paused", completed: "done", failed: "failed", cancelled: "cancelled" };
  const ink = (status) => (status === "paused" ? "text-gold" : STATUS[status][1]);
  $("#queue-counts").innerHTML = Object.entries(words).filter(([status]) => c[status])
    .map(([status, word]) => `<span class="${ink(status)}">${c[status]} ${word}</span>`).join(" · ");
  $("#clear-btn").disabled = !jobs.some(clears);
  const hidden = jobs.length - jobs.filter((job) => !job.hidden).length;
  $("#empty").classList.toggle("d-none", shown.length > 0);
  $("#empty-text").textContent = jobs.length ? `${hidden === 1 ? "The one download is" : `All ${hidden} downloads are`} hidden: the eye above shows ${hidden === 1 ? "it" : "them"}.`
    : "Nothing here yet. Paste a link to get started.";
  renderEye(hidden);
  renderTotals();
}

/** The eye above: open while hidden jobs are shown too, shut while they aren't; how many there are. */
function renderEye(hidden) {
  const eye = $("#hidden-btn");
  eye.querySelector(".bi").className = `bi bi-eye${showHidden ? "" : "-slash"}`;
  eye.setAttribute("aria-pressed", showHidden);
  eye.classList.toggle("active", showHidden);
  eye.title = `${showHidden ? "Hide" : "Show"} hidden downloads (${hidden.toLocaleString()})`;
  eye.setAttribute("aria-label", eye.title);
  const badge = $("#hidden-count");
  badge.textContent = hidden ? hidden.toLocaleString() : "";
  badge.classList.toggle("d-none", !hidden);
}

/** Free space in /downloads, and while downloads run, their speed together: each after its icon. */
function renderTotals() {
  const { free, total } = state.queue;
  const parts = [];
  const shown = (icon, label, text) => `<span title="${label}"><i class="bi ${icon}" role="img" aria-label="${label}"></i> ${text}</span>`;
  if (free != null && total) {
    parts.push(shown("bi-hdd", "Free space", `${bytes(free)} (${Math.round((100 * free) / total)}%) free`));
  }
  const running = [...state.jobs.values()].filter((job) => job.status === "running");
  const rate = running.reduce((sum, job) => sum + (job.stats?.speed || 0), 0);
  if (rate > 0) parts.push(shown("bi-arrow-down", "Overall speed", `${bytes(rate)}/s`)); // (none while they start)
  $("#queue-totals").innerHTML = parts.join(" · ");
  fitInfo();
}

/** The counts and the free space on one line when they fit, else on two. Back on one only once
 *  they've fit for a moment with no download running (or right away, as the queue is resized), so
 *  that nothing below jumps as one download ends and the next starts. */
let together = null;
function fitInfo(now = false) {
  const info = $(".queue-info");
  const wide = (el) => {
    const range = document.createRange();
    range.selectNodeContents(el);
    return range.getBoundingClientRect().width;
  };
  const gap = parseFloat(getComputedStyle(info).columnGap) || 0;
  const fits = wide($("#queue-counts")) + gap + wide($("#queue-totals")) <= info.getBoundingClientRect().width;
  const running = [...state.jobs.values()].some((job) => job.status === "running");
  if (!fits) info.classList.add("apart");
  else if (now) info.classList.remove("apart");
  if (!fits || running || now) {
    clearTimeout(together);
    together = null;
  } else if (info.classList.contains("apart") && !together) together = setTimeout(() => fitInfo(true), 2000);
}
let infoWidth = 0;
new ResizeObserver(([entry]) => {
  if (entry.contentRect.width === infoWidth) return; // (its height changes with its lines)
  infoWidth = entry.contentRect.width;
  fitInfo(true);
}).observe($(".queue-info"));

function renderQueueState() {
  const q = state.queue;
  const btn = $("#pause-btn");
  const all = '<span class="d-none d-sm-inline"> All</span>'; // too long for a phone
  btn.innerHTML = q.paused ? `<i class="bi bi-play-fill"></i> Resume${all}` : `<i class="bi bi-pause-fill"></i> Pause${all}`;
  btn.className = `btn btn-sm ${q.paused ? "btn-warning" : "btn-outline-secondary"}`;
  btn.title = q.paused
    ? "Carry on with the queue, and the downloads it held where they left off"
    : "Hold running downloads (they carry on where they left off) and start nothing new";
  const banner = $("#paused-banner");
  banner.classList.toggle("d-none", !q.paused);
  banner.innerHTML = q.paused
    ? `<i class="bi bi-pause-circle"></i> ${q.reason ? `Queue paused: ${esc(q.reason)}` : "Queue paused. Downloads carry on when you resume."}`
    : "";
  volumeWarning(q.anonymous_volumes || []);
}

/** dl-ui's folders on volumes Docker made as nothing was mounted there: easily lost. Shown until
 * dismissed in this browser (again if another folder is). */
function volumeWarning(folders) {
  const banner = $("#volume-banner");
  const key = folders.join(" ");
  banner.classList.toggle("d-none", !key || storage.get("dlui.volumeWarning", "") === key);
  if (!key) return;
  const many = folders.length > 1;
  banner.dataset.key = key;
  banner.querySelector(".text").innerHTML = `<i class="bi bi-exclamation-triangle"></i> Nothing is mounted at
    ${folders.map((f) => `<code>${esc(f)}</code>`).join(" or ")}, so Docker made ${many ? "volumes" : "a volume"} there that
    ${many ? "are" : "is"} easily lost: <code>docker volume prune</code> deletes ${many ? "them" : "it"} once the container is gone.
    Mount ${many ? "folders" : "a folder"} of yours there to keep what's in ${many ? "them" : "it"}.`;
}
$("#volume-banner .btn-close").addEventListener("click", () => {
  const banner = $("#volume-banner");
  storage.set("dlui.volumeWarning", banner.dataset.key || "");
  banner.classList.add("d-none");
});

/** Redraw the waiting cards whose place in line changed. */
function relined() {
  for (const id of lineUp()) if (state.jobs.has(id)) render(state.jobs.get(id));
}

/** Reconcile child nodes of ``parent`` to match ``wanted`` without disturbing untouched elements. */
function syncChildren(parent, wanted) {
  const keep = new Set(wanted);
  for (const child of [...parent.children]) if (!keep.has(child)) child.remove();
  wanted.forEach((el, i) => {
    if (parent.children[i] !== el) parent.insertBefore(el, parent.children[i] || null);
  });
}

/** Refresh a group frame's header/progress without reordering the whole queue. */
function refreshGroup(groupId) {
  const grp = groupId && state.groups.get(groupId);
  if (!grp) return;
  const visible = groupMembers(grp.id).filter(inQueue);
  if (visible.length) renderGroup(grp, visible);
}

/** Put cards and group frames in display order; drop removed items and hide hidden ones. */
function reorder() {
  for (const [id, el] of nodes) {
    if (!state.jobs.has(id)) {
      drop(el);
      nodes.delete(id);
      selected.delete(id);
    } else if (!inQueue(state.jobs.get(id))) el.remove();
  }
  for (const [gid, el] of frames) {
    if (!state.groups.has(gid)) {
      drop(el);
      frames.delete(gid);
    }
  }
  const top = []; // { pos, el }
  for (const grp of state.groups.values()) {
    const visible = groupMembers(grp.id).filter(inQueue);
    if (!visible.length) {
      frames.get(grp.id)?.remove();
      continue;
    }
    const frame = renderGroup(grp, visible);
    syncChildren(frame.querySelector(".group-body"), visible.map((j) => nodes.get(j.id) || render(j)));
    top.push({ pos: grp.position, id: grp.id, el: frame });
  }
  for (const job of sortedJobs()) {
    if (job.group && state.groups.has(job.group)) continue;
    if (!inQueue(job)) continue;
    top.push({ pos: job.position, id: job.id, el: nodes.get(job.id) || render(job) });
  }
  top.sort((a, b) => a.pos - b.pos);
  syncChildren(list, top.map((t) => t.el));
  renderHeader();
  if (selectMode) renderSelectBar();
}

function renderAll() {
  lineUp();
  for (const job of state.jobs.values()) render(job);
  reorder();
}

// --- Select mode & bottom bar ---------------------------------------------------------

function setSelectMode(onMode) {
  selectMode = Boolean(onMode);
  if (!selectMode) selected.clear();
  list.classList.toggle("selecting", selectMode);
  const btn = $("#select-btn");
  btn.classList.toggle("active", selectMode);
  btn.setAttribute("aria-pressed", String(selectMode));
  $("#select-bar").classList.toggle("d-none", !selectMode);
  for (const job of state.jobs.values()) render(job);
  for (const grp of state.groups.values()) refreshGroup(grp.id);
  renderSelectBar();
}

function renderSelectBar() {
  if (!selectMode) return;
  for (const id of [...selected]) if (!state.jobs.has(id)) selected.delete(id);
  const jobs = [...selected].map((id) => state.jobs.get(id)).filter(Boolean);
  const n = jobs.length;
  $("#select-count").textContent = n ? `${n} selected` : "Select downloads";

  const groupsOfSel = new Set(jobs.map((j) => j.group).filter(Boolean));
  const sameGroup = n > 0 && groupsOfSel.size === 1 && jobs.every((j) => j.group);
  $("#sel-group").disabled = n < 2 || sameGroup;

  const allGroups = [...state.groups.values()].sort((a, b) => a.position - b.position);
  const targets = allGroups.filter((g) => !(sameGroup && groupsOfSel.has(g.id)));
  $("#sel-into-wrap").classList.toggle("d-none", !targets.length);
  $("#sel-into-btn").disabled = n === 0;
  $("#sel-into-menu").innerHTML = targets
    .map((g) => `<li><button type="button" class="dropdown-item text-truncate" data-move-into="${esc(g.id)}">${esc(groupTitle(g))}</button></li>`)
    .join("");

  const hasGrouped = jobs.some((j) => j.group);
  $("#sel-ungroup").classList.toggle("d-none", !hasGrouped);
  $("#sel-pause").disabled = !jobs.some((j) => ACTIVE.has(j.status));
  $("#sel-resume").disabled = !jobs.some((j) => j.status === "paused");
  $("#sel-remove").disabled = !jobs.some((j) => !ACTIVE.has(j.status) && j.status !== "paused");
}

$("#select-btn").addEventListener("click", () => setSelectMode(!selectMode));
$("#sel-close").addEventListener("click", () => setSelectMode(false));
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && selectMode && !document.querySelector(".modal.show, dialog[open]")) setSelectMode(false);
});

$("#sel-group").addEventListener("click", async () => {
  const ids = [...selected].filter((id) => state.jobs.has(id));
  if (ids.length < 2) return;
  try {
    await api("/groups", { method: "POST", body: { jobs: ids } });
    setSelectMode(false);
  } catch (e) { toast(e.message); }
});

$("#sel-into-menu").addEventListener("click", async (ev) => {
  const target = ev.target.closest("[data-move-into]")?.dataset.moveInto;
  const ids = [...selected].filter((id) => state.jobs.has(id));
  if (!target || !ids.length) return;
  try {
    await api(`/groups/${target}/jobs`, { method: "POST", body: { jobs: ids } });
    setSelectMode(false);
  } catch (e) { toast(e.message); }
});

$("#sel-ungroup").addEventListener("click", async () => {
  const byGroup = new Map();
  for (const id of selected) {
    const j = state.jobs.get(id);
    if (j?.group) (byGroup.get(j.group) || byGroup.set(j.group, []).get(j.group)).push(id);
  }
  try {
    for (const [gid, ids] of byGroup) {
      if (ids.length >= groupMembers(gid).length) await api(`/groups/${gid}`, { method: "DELETE" });
      else for (const jid of ids) await api(`/groups/${gid}/jobs/${jid}`, { method: "DELETE" });
    }
    setSelectMode(false);
  } catch (e) { toast(e.message); }
});

$("#sel-pause").addEventListener("click", async () => {
  const ids = [...selected].filter((id) => ACTIVE.has(state.jobs.get(id)?.status));
  try {
    await Promise.all(ids.map((id) => api(`/jobs/${id}/pause`, { method: "POST" })));
    setSelectMode(false);
  } catch (e) { toast(e.message); }
});

$("#sel-resume").addEventListener("click", async () => {
  const ids = [...selected].filter((id) => state.jobs.get(id)?.status === "paused");
  try {
    await Promise.all(ids.map((id) => api(`/jobs/${id}/resume`, { method: "POST" })));
    setSelectMode(false);
  } catch (e) { toast(e.message); }
});

$("#sel-remove").addEventListener("click", async () => {
  const finished = [...selected].map((id) => state.jobs.get(id))
    .filter((j) => j && !ACTIVE.has(j.status) && j.status !== "paused");
  if (!finished.length || !(await mayRemove(finished))) return;
  try {
    for (const j of finished) await api(`/jobs/${j.id}`, { method: "DELETE" });
    setSelectMode(false);
  } catch (e) { toast(e.message); }
});

// What can wait for the next frame, so that a burst of events (hundreds of links added at once,
// many downloads' progress) costs one each: the cards' order, the header's counts and the totals,
// whose fitting on one line reads the layout (which, after each event, laid out all the cards).
const ORDER = 1, HEADER = 2, TOTALS = 4;
let due = 0;
function soon(what) {
  if (!due) requestAnimationFrame(redraw);
  due |= what;
}
function redraw() {
  const what = due;
  due = 0;
  if (what & ORDER) reorder(); // (the header too)
  else if (what & HEADER) renderHeader(); // (the totals too)
  else if (what & TOTALS) renderTotals();
}

list.addEventListener("change", (ev) => {
  const jobCheck = ev.target.closest("[data-select-job]");
  if (jobCheck) {
    const id = jobCheck.dataset.selectJob;
    if (jobCheck.checked) selected.add(id); else selected.delete(id);
    const job = state.jobs.get(id);
    if (job) { render(job); refreshGroup(job.group); }
    renderSelectBar();
    return;
  }
  const grpCheck = ev.target.closest("[data-select-group]");
  if (grpCheck) {
    const gid = grpCheck.dataset.selectGroup;
    const members = groupMembers(gid).filter(inQueue);
    for (const m of members) {
      if (grpCheck.checked) selected.add(m.id); else selected.delete(m.id);
      render(m);
    }
    refreshGroup(gid);
    renderSelectBar();
  }
});

list.addEventListener("click", async (ev) => {
  const gbtn = ev.target.closest("[data-group-action]");
  if (gbtn) {
    const { groupAction: act, group: gid, into } = gbtn.dataset;
    try {
      if (act === "toggle") {
        if (!collapsed.delete(gid)) collapsed.add(gid);
        storage.set("dlui.groups.collapsed", [...collapsed]);
        refreshGroup(gid);
      } else if (act === "rename") {
        const grp = state.groups.get(gid);
        const name = await promptText("Rename group (leave blank for automatic name)", {
          value: grp?.name || "", placeholder: grp ? groupTitle({ ...grp, name: null }) : "", ok: "Rename",
        });
        if (name !== null) await api(`/groups/${gid}`, { method: "PATCH", body: { name } });
      } else if (act === "merge") {
        await api(`/groups/${gid}/merge`, { method: "POST", body: { into } });
      } else if (act === "pause" || act === "resume") {
        await api(`/groups/${gid}/${act}`, { method: "POST" });
      } else if (act === "clear") {
        const done = groupMembers(gid).filter(clears);
        if (done.length && await mayRemove(done)) await api(`/groups/${gid}/clear`, { method: "POST" });
      } else if (act === "ungroup") {
        await api(`/groups/${gid}`, { method: "DELETE" });
      }
    } catch (e) { toast(e.message); }
    return;
  }

  const btn = ev.target.closest("[data-action]");
  if (!btn) return;
  if (btn.tagName === "A") ev.preventDefault(); // (a title: no link, a button)
  const buttons = btn.closest(BUTTONS.map((c) => `.${c}`).join(", "));
  if (buttons && ev.detail > 0) { // (a key's "click" is no tap)
    const last = tapped.get(buttons);
    tapped.set(buttons, { at: ev.timeStamp, action: btn.dataset.action });
    if (last && ev.timeStamp - last.at < SETTLE
      && ((changed.get(buttons) ?? -Infinity) > last.at || last.action === btn.dataset.action)) {
      ev.preventDefault(); // (a menu doesn't open either)
      ev.stopPropagation();
      return;
    }
  }
  const { action, id, tool, proxy } = btn.dataset;
  try {
    if (["cancel", "pause", "resume", "next"].includes(action)) await api(`/jobs/${id}/${action}`, { method: "POST" });
    if (action === "next") waitsForProfile(state.jobs.get(id));
    else if (action === "files") openFiles(id);
    else if (action === "copy") await copyLink(state.jobs.get(id)?.url);
    else if (action === "why") toast(btn.dataset.why); // why its files couldn't be listed
    else if (action === "hide") await hide(state.jobs.get(id), ev.detail === 0);
    else if (action === "retry") {
      await api(`/jobs/${id}/retry`, { method: "POST", body: { tool: tool || null, proxy: proxy || null } });
    } else if (action === "remove") {
      if (await mayRemove([state.jobs.get(id)])) await api(`/jobs/${id}`, { method: "DELETE" });
    }
    else if (action === "log") openLog(id);
  } catch (e) {
    toast(e.message);
  }
});

// A title is a button to keys too: Space, as Enter (a link's own), opens its file picker.
list.addEventListener("keydown", (ev) => {
  if (ev.key !== " " || !ev.target.matches?.("a.job-open")) return;
  ev.preventDefault(); // (not scrolling the page)
  ev.target.click();
});

/** Hide a job from the queue, or show it there again. Its card goes at once, as the eye above is shut;
 * from keys (``keyed``), the next card's eye has the focus (else the one before it). */
async function hide(job, keyed) {
  if (!job) return;
  const card = nodes.get(job.id);
  const next = card?.nextElementSibling || card?.previousElementSibling;
  const changed = await api(`/jobs/${job.id}`, { method: "PATCH", body: { hidden: !job.hidden } });
  if (state.jobs.get(job.id) === job) { // (its event, which may come first, hasn't yet)
    state.jobs.set(job.id, changed);
    emit("job", { job: changed, prev: job });
  }
  if (keyed && !inQueue(state.jobs.get(job.id) || changed)) next?.querySelector('[data-action="hide"]')?.focus();
}

$("#hidden-btn").addEventListener("click", () => {
  showHidden = !showHidden;
  storage.set("dlui.queue.showHidden", showHidden);
  for (const job of state.jobs.values()) if (job.hidden) render(job); // (their eyes: shut)
  reorder();
});

$("#pause-btn").addEventListener("click", () => {
  api(state.queue.paused ? "/queue/resume" : "/queue/pause", { method: "POST" }).catch((e) => toast(e.message));
});

$("#clear-btn").addEventListener("click", async () => {
  const done = [...state.jobs.values()].filter(clears);
  if (done.length && await mayRemove(done)) api("/jobs/clear", { method: "POST" }).catch((e) => toast(e.message));
});

/** Removing jobs from the list asks first only if some of them look for new files, which they won't
 * anymore (the files stay either way): true to remove them. */
async function mayRemove(jobs) {
  const watched = jobs.filter((job) => job?.refresh_hours > 0);
  if (!watched.length) return true;
  const named = (job) => `“${job.title || UNTITLED}”`;
  let what = named(jobs[0]);
  if (jobs.length > 1) {
    const n = { completed: 0, cancelled: 0, failed: 0 };
    for (const job of jobs) if (job.status in n) n[job.status] += 1;
    what = `${Object.entries(n).filter(([, k]) => k).map(([status, k]) => `${k} ${status}`).join(" and ")} jobs`;
  }
  const who = jobs.length === 1 ? "It looks" : watched.length === 1 ? `${named(watched[0])} looks` : `${watched.length} of them look`;
  return ask(`Remove ${what} from the list? ${who} for new files, and won't anymore. ${jobs.length === 1 ? "Its files stay" : "Their files stay"}.`,
    { ok: "Remove", danger: true });
}

// Sort: a menu of orders, by status, or by when jobs were added or finished, either way. Each sorts the
// queue once (new jobs still come on top), so none is marked as the queue's.
$("#sort-menu").addEventListener("click", (ev) => {
  const item = ev.target.closest("[data-sort]");
  if (!item) return;
  const { sort: by, order } = item.dataset;
  api("/jobs/sort", { method: "POST", body: { by, order } }).catch((e) => toast(e.message));
});

on("jobs", () => {
  for (const el of nodes.values()) drop(el);
  nodes.clear();
  for (const el of frames.values()) drop(el);
  frames.clear();
  renderAll();
});
on("job", ({ job, prev }) => {
  const moved = !prev || prev.status !== job.status || prev.retry_at !== job.retry_at || prev.created_at !== job.created_at;
  if (moved) relined(); // (others' places in line, and its own)
  render(job);
  if (!prev || prev.hidden !== job.hidden || prev.group !== job.group || prev.position !== job.position) soon(ORDER);
  else {
    if (job.group) refreshGroup(job.group);
    if (prev.status !== job.status) soon(HEADER); // it stays where it is
    else soon(TOTALS); // its speed
  }
});
on("job_removed", (id) => { // that card alone: the others stay as they are (a menu open in one, say)
  const el = nodes.get(id);
  const gid = el?.closest(".job-group")?.dataset.groupId;
  if (el) drop(el);
  nodes.delete(id);
  selected.delete(id);
  if (gid) refreshGroup(gid);
  relined();
  soon(HEADER);
  if (selectMode) renderSelectBar();
});
on("groups", () => soon(ORDER));
on("group", () => soon(ORDER));
on("group_removed", (id) => {
  collapsed.delete(id);
  soon(ORDER);
});
on("order", () => {
  relined(); // (jobs added in the same second: in line as shown)
  soon(ORDER);
});
on("queue", () => {
  renderQueueState();
  soon(TOTALS); // the free space
});
on("proxies", renderAll); // names and retry menus
on("tools", renderAll);
