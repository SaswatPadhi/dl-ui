// The queue: a tab for each proxy profile with downloads, with its speed; in its panel, how many it has, what
// acts on all of them, and a card for each, kept in sync with SSE events. No pagination. Waiting jobs say
// where they are in line (they start oldest first), and any of them can go first. A tap on a card's
// buttons soon after one on them, which changed them, is a double tap's second: it doesn't land on
// the button that took the first one's place (Remove, where Cancel was). A job's title opens its file
// picker (its folder, once it's finished with nothing left to choose); the icon before it copies its
// link. A file host's download waits for the user to solve its captcha (solve.js), once it's its turn at
// its host: its card has Solve then. A card's eye hides the job from the queue (it goes on as it was),
// on every device: the eye above (in the navbar, per browser) shows hidden ones again, their eyes shut,
// as it's open.

import { ask } from "./ask.js";
import { openDownloads } from "./downloads.js";
import { openFiles } from "./jobfiles.js";
import { openOptions } from "./jobsheet.js";
import { needsYou, openSolve } from "./solve.js";
import {
  ACTIVE, came, emit, endedWell, here, leftOut, on, profile, proxyBadge, secondsLeft, siteBadge, sortedJobs, state, toolName,
  UNTITLED,
} from "./state.js";
import {
  $, api, bytes, clock, compact, copyLink, duration, esc, eta, format, parseSpeed, speed, stamp, storage, toast,
} from "./util.js";

const list = $("#jobs");
const nodes = new Map(); // job id -> its card, made as its tab is first opened
let showHidden = storage.get("dlui.queue.showHidden", false); // hidden jobs shown too (the eye above, open)
/** Whether a job is in the queue: in its profile's tab. */
const inQueue = (job) => showHidden || !job.hidden;
let open = null; // the profile whose tab is open (none while there are no tabs)
/** Whether a job's card is in the open tab's panel. */
const inTab = (job) => job.proxy === open && inQueue(job);

// Each status's icon, its color, its name, and its status bar's color, the same
const STATUS = {
  queued: ["bi-hourglass-split", "text-body-secondary", "Queued", "secondary"],
  paused: ["bi-pause-circle-fill", "text-warning", "Paused", "warning"],
  running: ["bi-arrow-down-circle-fill", "text-primary", "Downloading", "primary"],
  completed: ["bi-check-circle-fill", "text-success", "Done", "success"],
  failed: ["bi-x-octagon-fill", "text-danger", "Failed", "danger"],
  cancelled: ["bi-slash-circle", "text-body-secondary", "Cancelled", "secondary"],
};
/** A paused download getting files asked for now (its ⚡), or waiting its turn to: paused, as the
 * queue counts it, its bar yellow (a paused one's), sweeping while they come; ▶ resumes it all, and
 * the running tasks' pause stops them. */
const lightning = (job) => (job.status === "running" || job.status === "queued") && job.stats?.grab?.length > 0;
const LIGHTNING = ["bi-lightning-charge-fill", "text-warning", "Paused, getting files now", "warning"];
/** One that needs the user, for its captcha: counted by itself, waiting for them or as they solve it. */
const CAPTCHA = ["bi-puzzle-fill", "text-primary", "Captcha needed", "primary"];
const statusOf = (job) => (lightning(job) ? LIGHTNING : needsYou(job) ? CAPTCHA : STATUS[job.status] || STATUS.queued);

const count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
/** Whether a job's listing is the one file it saved (curl's), to play: its card says nothing of it. */
const oneFile = (job) => Boolean(state.tools.find((t) => t.id === job.tool)?.one_file);

/** A job's numbers, on a line under its title, as markup. At its left, how much it has got: its files,
 * "184 / 615 files" (downloaded, of those chosen: those its site no longer has too), "615 files" (all of
 * them downloaded, or none yet of a job waiting to), "5 / 10 files" (completed, downloaded of all that it
 * has: some weren't chosen, or new ones were found since), "13+ files" (more than are known: being listed,
 * or its listing's limits stopped it); and how big: "300 MB / 1.2 GB", or "1.2 GB" as its files are (a paused
 * or waiting one's of one file too, as far as it got); "+" while there's more than is known. At its right, as
 * it runs, its speed and ETA. (How far it is, in all, its bar says; what it's at, or how it ended, its foot.) */
function statsHtml(job) {
  const s = job.stats || {};
  const running = job.status === "running", waiting = job.status === "queued" || job.status === "paused";
  // Listed: its chosen files, over all its runs (a waiting job's as they're found). (A curl job's
  // listing is its one file, to play: its card says nothing of that.)
  const listed = job.listing?.state === "ready" || (waiting && job.listing?.state === "listing");
  const l = listed && !oneFile(job) ? job.listing : null;
  const more = l?.state === "listing"; // more may be found
  const cut = Object.keys(l?.cut || {}).length > 0; // its limits stopped its listing: more are there
  const has = [], pace = [];
  const chosen = l ? l.selected + (l.missing || 0) : 0;
  // All of its files downloaded, or none yet of one waiting to: just how many and how big they are.
  const whole = l && ((!more && l.done >= chosen) || (waiting && !l.done));
  // Completed without all of its files (some not chosen, new ones found since): downloaded, of all
  // that it has (but those unavailable): "5 / 10 files · 1.2 GB / 3.4 GB".
  const there = l ? l.total - l.gone : 0;
  const short = job.status === "completed" && l && !more && l.selected > 0 && l.done < there && l.size_all != null;
  if (short) has.push(`${l.done.toLocaleString()} / ${there.toLocaleString()}${cut ? "+" : ""} files`);
  else if (l?.total > 0) {
    const of = `${chosen.toLocaleString()}${more || cut ? "+" : ""}`;
    const files = `${whole ? of : `${l.done.toLocaleString()} / ${of}`} file${chosen === 1 && !more && !cut ? "" : "s"}`;
    const one = l.total === 1 && chosen === 1 && !more && !cut; // (a download of one file: not counted)
    if (!one) has.push(chosen ? files : "No files chosen");
  } else if (running && s.items) has.push(`${(s.item - 1).toLocaleString()} / ${s.items.toLocaleString()} files`); // (those before the one it's on)
  else if (running && s.files_done) has.push(`${s.files_done.toLocaleString()}+ files`);
  else if (endedWell(job) && job.file_count > 1) has.push(count(job.file_count, "file"));
  if (running) {
    const total = s.bytes_total || l?.size;
    has.push(sizes(s.bytes_done, total, !s.bytes_total && (!l || l.unsized > 0), whole));
    if (s.speed) pace.push(`${bytes(s.speed)}/s`);
    const left = eta(s.eta); // (none past 99 days)
    if (left && (l || s.stage === "downloading")) pace.push(`ETA ${left}`);
  } else if (short) has.push(sizes(l.done_size, l.size_all, l.unsized_all > 0, false));
  else if (l) has.push(sizes(l.done_size, l.size, more || l.unsized > 0, whole));
  else if (waiting && s.bytes_done) has.push(sizes(s.bytes_done, s.bytes_total, !s.bytes_total, false)); // (one file: so far)
  // How much its files take, over all its runs (of jobs done before dl-ui kept that: the last run's)
  else if (endedWell(job)) has.push(sizes(0, s.saved ?? (job.file_count > 1 ? null : s.bytes_total || s.bytes_done), false, true));
  const line = (parts) => parts.filter(Boolean).map(esc).join(" · ");
  return line([...has, ...pace]) && `<span>${line(has)}</span><span>${line(pace)}</span>`;
}

// --- a card's status bar, at its foot ---

const SOON = 300; // s: with no more left than this, a wait counts down
const waits = new Map(); // the jobs whose bars say when a wait ends -> when (ms, by this device's clock)
let ticking = 0; // (a timer: when the next of them changes)

/** When a job's wait ends (``at``: ms, by this device's clock): " in 4:32", counting down, once that's under 5
 * minutes; else " at 4:53 PM" (its day too, past midnight). None once it's over. */
function ends(job, at, soon = " in ", later = " at ") {
  const left = Math.round((at - Date.now()) / 1000);
  if (left <= 0) return "";
  waits.set(job.id, at);
  return left > SOON ? `${later}${clock(at, true)}` : `${soon}${duration(left)}`;
}

/** Draw the bars that say when a wait ends again as they change: each second, as they count down; once,
 * as they start to. */
function tick() {
  for (const id of [...waits.keys()]) {
    waits.delete(id);
    if (state.jobs.has(id) && nodes.has(id)) drawFoot(state.jobs.get(id));
  }
  goOn();
}
function goOn() {
  clearTimeout(ticking);
  if (!waits.size) return;
  const half = 500; // (what's left is rounded: it changes half a second off)
  const next = [...waits.values()].map((at) => {
    const left = at - Date.now() + half;
    return left > (SOON + 1) * 1000 ? left - (SOON + 1) * 1000 : left % 1000;
  });
  ticking = setTimeout(tick, Math.min(...next, 3_600_000) + 10); // (looked at again within the hour: timers go no further than days)
}

/** What a job's status bar says, at its left and at its right, in as few words as do: nothing that its chips,
 * its icon or its color say already. At its left, what it's at, or waits for, or why it failed; at its right,
 * what else there is to say: how many of its files it's without, what goes on as it waits, when it ended. */
function says(job) {
  const s = job.stats || {}, lacks = lacking(job);
  if (job.status === "running") return [job.solve ? captchaText(job) : step(job), lacks];
  if (job.status === "queued" || job.status === "paused") {
    const { state: listing, in_line: later, looking_up: sizing } = job.listing || {};
    const meanwhile = listing === "listing" ? `Listing ${later ? "soon" : "files"}` : sizing ? "Finding sizes" : lacks;
    if (job.solve) return [captchaText(job), meanwhile];
    if (lightning(job)) return [`Getting ${count(s.grab.length, "file")} next`, meanwhile];
    if (job.status === "paused") return [after(job.why, "paused"), meanwhile];
    if (!job.retry_at) return [placeText(inLine.get(job.id)), meanwhile];
    return [after(job.why || lacks, again(job)), job.why || meanwhile !== lacks ? meanwhile : ""];
  }
  const what = job.status === "failed" ? job.why || lacks || "Failed" : job.status === "cancelled" ? "Cancelled" : "Finished";
  const tries = job.error && job.attempts > 1 && count(job.attempts, "attempt");
  return [what, [tries, what !== lacks && lacks, clock(job.finished_at)].filter(Boolean).join(" · ")];
}

/** Why, then what comes of it: "Server error; retrying in 4:32"; just that, where nothing's known of why. */
const after = (why, what) => (why ? `${why}; ${what}` : what[0].toUpperCase() + what.slice(1));

/** When a job is tried again: "retrying in 4:32", "retrying at 4:53 PM"; "retrying soon", as it waits for its turn. */
const again = (job) => `retrying${ends(job, here(job.retry_at)) || " soon"}`;

/** Where a job is in line: "Next in line", "#3 in line". */
const placeText = (n) => (n == null ? "In line" : n === 1 ? "Next in line" : `#${n} in line`);

/** What a running job is at: its step, and when it goes on from there, if it waits; or that it downloads. */
function step(job) {
  const { stage, until, speed: pace, downloading, grab } = job.stats || {};
  if (stage && stage !== "downloading" && stage !== "downloaded") return `${stage}${until ? ends(job, here(until)) : ""}`;
  if (lightning(job)) return `Getting ${count(grab.length, "file")} now`;
  return stage || pace || downloading?.length ? "Downloading" : "Starting";
}

/** Which of its files a job is without, and why: "1 file failed, 2 unavailable"; or passed by (there already); and what
 * else of its link: "1 folder: access denied". */
function lacking(job) {
  const passed = job.listing?.state !== "ready" && (job.status === "running" || endedWell(job)) ? job.stats?.files_skipped : 0;
  const files = [[failedFiles(job), "failed"], [unavailable(job), "unavailable"], [passed, "skipped"]].filter(([n]) => n)
    .map(([n, what], i) => `${i ? n.toLocaleString() : count(n, "file")} ${what}`);
  return [...files, leftOut(job.stats?.left_out)].filter(Boolean).join(", ");
}

/** What a file host's download says of its captcha: that it needs the user; where it is in line for its host
 * (one at a time through a profile); when its host lets it, past its limit; how its browser gets on; or that
 * there's none to use. */
function captchaText(job) {
  const { state: at, place, until, why, phase, picture } = job.solve;
  if (at === "wait") return `Limit reached; ready${ends(job, here(until)) || " soon"}`;
  if (at === "off") return why;
  if (at === "line") return placeText(place);
  if (at !== "going" || picture != null) return "Captcha needed";
  if (phase === "sent") return "Waiting for site";
  if (phase !== "countdown") return "Opening page";
  return `Countdown${ends(job, Date.now() + (secondsLeft(job) || 0) * 1000, ": ", " till ")}`;
}

/** Draw a job's status bar, in its status icon's color. */
function drawFoot(job) {
  const el = nodes.get(job.id).querySelector(".foot");
  waits.delete(job.id);
  const [text, aside] = says(job);
  const tone = statusOf(job)[3];
  el.className = `foot bg-${tone}-subtle text-${tone}-emphasis`;
  put(el, `<span class="says">${esc(text)}</span>${aside ? `<span>${esc(aside)}</span>` : ""}`);
}

/** When a job was added, with its day: "Dec 15, 4:31 PM" (another year's with it), as its card's time
 * says it on hover (shown, today's is the time alone: stamp). */
function addedAt(iso) {
  const d = new Date(iso);
  const year = d.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
  return format(d, { year, month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** How many of a job's files its site no longer has: of a listed job, those chosen; or as its last run
 * found them (one's not listed; or a feed's episodes, say, which its listing knows by other keys). */
const unavailable = (job) => Math.max(job.listing?.missing || 0, job.stats?.files_gone || 0);

/** How many of a job's files failed to download, not for good (tried again): of a listed job, those
 * chosen. */
const failedFiles = (job) => (job.listing?.state === "ready" ? job.listing.failed : job.stats?.files_failed) || 0;

/** How big: "300 MB / 1.2 GB" (downloaded, of all), "1.1 / 4.2 GB" (in the same unit); ``whole`` (or all of
 * it downloaded), just "1.2 GB"; "+" if there's more than ``total`` says (some sizes not known, more files
 * coming); "137 MB+" with no total known. */
function sizes(done, total, more, whole) {
  const plus = more ? "+" : "";
  if (!total) return done ? `${bytes(done)}${plus}` : "";
  if (whole || (done >= total && !more)) return `${bytes(total)}${plus}`;
  const [[some, unit], [, of]] = [done || 0, total].map((n) => bytes(n).split("\u00a0"));
  return `${unit === of ? some : bytes(done || 0)} / ${bytes(total)}${plus}`;
}

// Where each waiting job is in line: they start oldest first, as downloads end, but a profile
// held to fewer at once has its jobs wait for its own, in a line of their own.
let inLine = new Map(); // id -> its place there
/** Each waiting job's place (those waiting to be retried later aside), as the server takes them: those
 * for files asked for now first, then by when they came, to the microsecond (to the second for jobs
 * from before 1.7, which tie by where they're shown); the ids of those whose place changed. */
function lineUp() {
  const grabs = (job) => (job.stats?.grab?.length > 0 || job.stats?.first?.length > 0 ? 0 : 1); // (files asked for now: first)
  const waiting = [...state.jobs.values()].filter((job) => job.status === "queued" && !job.retry_at && !job.solve)
    .sort((a, b) => grabs(a) - grabs(b)
      || (a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.position - b.position));
  const going = new Map(); // profile -> its downloads running, and those before in line to
  for (const job of state.jobs.values()) if (job.status === "running") going.set(job.proxy, (going.get(job.proxy) || 0) + 1);
  const behind = new Map(); // profile -> how many wait for it
  let place = 0;
  const before = inLine;
  inLine = new Map(waiting.map((job) => {
    const limit = profile(job.proxy).max_active;
    if (limit != null && (going.get(job.proxy) || 0) >= limit) {
      behind.set(job.proxy, (behind.get(job.proxy) || 0) + 1);
      return [job.id, behind.get(job.proxy)];
    }
    going.set(job.proxy, (going.get(job.proxy) || 0) + 1);
    return [job.id, ++place];
  }));
  return [...new Set([...before.keys(), ...inLine.keys()])].filter((id) => before.get(id) !== inLine.get(id));
}

/** First in line, a job whose profile is full still waits for one of its downloads to end: say so. */
function waitsForProfile(job) {
  if (job?.solve) return; // (a file host's: its captcha comes first, whatever runs)
  const p = job && profile(job.proxy);
  let running = 0;
  for (const other of state.jobs.values()) running += other.status === "running" && other.proxy === job?.proxy;
  if (p?.max_active != null && running >= p.max_active) {
    toast(`Next through ${p.name}, once one of its downloads ends (${p.max_active} at a time)`, "secondary");
  }
}

function button(action, icon, title, id, cls = "btn-outline-secondary") {
  return `<button type="button" class="btn ${cls}" data-action="${action}" data-id="${id}" title="${title}" aria-label="${title}"><i class="bi ${icon}"></i></button>`;
}

/** Whether a job has downloaded files, for its folder to show. */
const hasFiles = (job) => job.file_count > 0 || job.files?.length > 0 || job.listing?.done > 0;

/** What tapping a job's title does: open its folder ("folder") once it's finished with nothing left to
 * choose (all of its listed files chosen, but those gone); else its file picker ("files"; one whose
 * files couldn't be listed says why there: its options, from its card, may be why, a password say);
 * null where it has neither (a tool that lists nothing; a download of one file, curl's or a file
 * host's, till its file comes: listed as it does, to play as it comes). */
function pick(job) {
  const { total = 0, selected = 0, gone = 0 } = job.listing || {};
  if (job.status === "completed" && hasFiles(job) && total - selected - gone <= 0) return "folder";
  const tool = state.tools.find((t) => t.id === job.tool);
  if (!tool?.can_list || (tool.one_file && !job.listing && !job.files?.length)) return null;
  return "files";
}

/** Open a job's folder in the download folder's window. */
async function openFolder(id) {
  const { path } = await api(`/jobs/${id}/folder`);
  openDownloads(path);
}

/** Open what tapping a card opens (pick()): its file picker, or its folder. */
function openCard(card) {
  const { id, open } = card.dataset;
  if (open === "files") openFiles(id);
  else if (open === "folder") openFolder(id).catch((e) => toast(e.message));
}

const group = (...buttons) => `<div class="btn-group btn-group-sm">${buttons.join("")}</div>`;

/** A job's way out, the last of its buttons, a little apart from them (a tap meant for its folder stays
 * clear of it): Cancel while it's unfinished, Remove (red) once it's finished. */
function exit(job) {
  const id = esc(job.id);
  const way = ACTIVE.has(job.status) || job.status === "paused" ? button("cancel", "bi-x-lg", "Cancel", id)
    : button("remove", "bi-trash3", "Remove from list (files stay)", id, "btn-outline-danger");
  return `<div class="btn-group btn-group-sm way">${way}</div>`;
}

function actions(job) {
  const id = esc(job.id);
  const saved = hasFiles(job);
  const folderTitle = saved ? "Open folder" : "No downloaded files yet";
  // Last on every card: its folder, then its way out
  const last = group(`<button type="button" class="btn btn-outline-secondary" data-action="folder" data-id="${id}"
    title="${folderTitle}" aria-label="${folderTitle}"${saved ? "" : " disabled"}><i class="bi bi-folder2-open"></i></button>`) + exit(job);
  if (lightning(job)) {
    return group(button("resume", "bi-play-fill", "Resume: the rest too, once these are in", id, "btn-outline-success")) + last;
  }
  if (needsYou(job)) {
    return group(`<button type="button" class="btn btn-primary solve" data-action="solve" data-id="${id}"
      aria-haspopup="dialog"><i class="bi bi-puzzle-fill" aria-hidden="true"></i> Solve</button>`) + last;
  }
  if (ACTIVE.has(job.status)) {
    const pause = button("pause", "bi-pause-fill", "Pause (choose files, resume later)", id);
    const now = job.retry_at || job.solve?.state === "wait" ? button("next", "bi-arrow-clockwise", "Retry now", id)
      : (inLine.get(job.id) ?? job.solve?.place) > 1 ? button("next", "bi-chevron-double-up", "Start next", id) : "";
    return group(now, pause) + last;
  }
  if (job.status === "paused") {
    return group(button("resume", "bi-play-fill", "Resume", id, "btn-outline-success")) + last;
  }
  // Done, nothing to retry: but files that failed, or that the site didn't have, which a retry tries again
  // (failed for those alone).
  const done = endedWell(job);
  if (job.status === "completed" && !unavailable(job) && !failedFiles(job)) return last;
  // The page that dl-ui's browser gave up on, at a file host: what its recipe is mended by
  const what = "Download the page it gave up on (to mend its host's recipe by)";
  const page = job.status === "failed" && job.stats?.page ? group(`<a class="btn btn-outline-secondary" href="api/jobs/${id}/page"
    download title="${what}" aria-label="${what}"><i class="bi bi-file-earmark-zip"></i></a>`) : "";
  const again = [failedFiles(job) && "the files that failed", unavailable(job) && "the unavailable files",
    job.stats?.left_out && "what was left out"].filter(Boolean).join(" and ");
  const toolItems = [{ id: "auto", name: "Auto" }, ...state.tools]
    .map((t) => `<li><button class="dropdown-item" type="button" data-action="retry" data-id="${id}" data-tool="${esc(t.id)}">
        ${esc(t.name)}${t.id === job.tool ? ' <span class="text-body-secondary">(same)</span>' : ""}</button></li>`)
    .join("");
  const proxyItems = state.proxies.profiles
    .map((p) => `<li><button class="dropdown-item" type="button" data-action="retry" data-id="${id}" data-proxy="${esc(p.id)}">
        ${proxyBadge(p)}${p.id === job.proxy ? ' <span class="text-body-secondary">(same)</span>' : ""}</button></li>`)
    .join("");
  return `<div class="btn-group btn-group-sm">
      ${button("retry", "bi-arrow-clockwise", done && again ? `Retry: try ${again} again` : "Retry", id)}
      <button type="button" class="btn btn-outline-secondary dropdown-toggle dropdown-toggle-split" data-bs-toggle="dropdown"
        aria-expanded="false" title="Retry with another tool or proxy"><span class="visually-hidden">Retry with…</span></button>
      <ul class="dropdown-menu dropdown-menu-end small">
        <li><h6 class="dropdown-header">Retry with tool</h6></li>${toolItems}
        <li><hr class="dropdown-divider"></li>
        <li><h6 class="dropdown-header">Retry via</h6></li>${proxyItems}
      </ul>
    </div>
    ${page}${last}`;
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
    <div class="eye"></div><div class="chips"></div>
    <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100"><div class="progress-bar"></div></div>
    <div class="actions"></div><div class="stats"></div>
  </div>
  <div class="foot"></div>`;
const drawn = new WeakMap(); // element -> the markup in it
const changed = new WeakMap(); // a card's buttons (its eye, the others, its chip) -> when they last changed
const tapped = new WeakMap(); // a card's buttons (its eye, the others, its chip) -> when they were last tapped, and which
const SETTLE = 600; // ms: a tap this soon after one on them is a double tap's second, if they changed since or it's the same
const BUTTONS = ["eye", "actions", "top"]; // a card's buttons: its eye, under its status icon, the others (its way out the last), its tool's chip

/** Set an element's markup, unless it has it already. The focus, if it was in there, goes to what's
 * in its place (the button for the same action, else the first: never Remove where Cancel was, the
 * last, whose key pressed again would remove the job it stopped), not lost (keys would start over). */
function put(el, html) {
  if (drawn.get(el) === html) return;
  const before = drawn.has(el); // (a card's first buttons: no taps to take for a double tap's)
  const focused = el.contains(document.activeElement) ? document.activeElement.dataset.action || "" : null;
  drawn.set(el, html);
  el.innerHTML = html;
  if (focused !== null && !el.contains(document.activeElement)) {
    const same = el.querySelector(`[data-action="${CSS.escape(focused)}"]`);
    (same || el.querySelector("button"))?.focus({ preventScroll: true });
  }
  if (before && BUTTONS.some((c) => el.classList.contains(c))) changed.set(el, performance.now()); // (events' timeStamp's clock)
}

const places = new WeakMap(); // a bar -> how far it's drawn, in thousandths
const SHORT = 50; // so long, the light crossing it goes by steps too (else it eases in and out)

/** Slide a bar on to ``to`` (0 to 1): over a second (app.css), a thousandth of its length at a time (about
 * a pixel); by just one, or the first time, at once. Firefox draws its whole window again for each frame
 * of a slide in which nothing to be seen changes: with no graphics card to do it, on a big screen, a
 * gallery's bar took a processor to itself, each file that came taking it on by less than a pixel. */
function slide(bar, to) {
  const at = Math.round(1000 * to);
  const from = places.get(bar);
  if (at === from) return;
  const steps = Math.abs(at - (from ?? at));
  bar.style.transition = steps > 1 ? "" : "none";
  if (steps > 1) bar.style.transitionTimingFunction = `steps(${steps})`;
  bar.style.transform = `scaleX(${at / 1000})`;
  bar.style.setProperty("--light", at < SHORT ? `steps(${2 * at || 1})` : ""); // (it goes twice the bar's length)
  places.set(bar, at);
}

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
 * how much of it is downloaded (empty where nothing is, or that isn't known). A paused one getting
 * files now: yellow, sweeping as they come (still as it waits its turn). */
const STILL = { paused: "bg-warning", failed: "bg-danger", cancelled: "bg-secondary" };
function drawBar(el, job) {
  const grab = lightning(job);
  const tone = grab ? "paused" : job.status;
  const still = grab ? job.status !== "running" : job.status in STILL;
  el.hidden = (job.status !== "running" && !still) || job.solve != null; // (nothing comes till it's solved)
  const bar = el.firstElementChild;
  if (el.hidden) {
    places.delete(bar); // (shown again, it's where it is by then at once)
    return;
  }
  const value = still ? grabbed(job) ?? 0 : grabbed(job);
  for (const [status, color] of Object.entries(STILL)) bar.classList.toggle(color, tone === status);
  const known = value != null;
  bar.classList.toggle("flowing", !still && known);
  const to = known ? Math.min(Math.max(value, 0), 100) / 100 : 1;
  if (bar.classList.contains("progress-bar-striped") === known) { // stripes to a bar, or back: at once
    bar.classList.toggle("progress-bar-striped", !known);
    bar.classList.toggle("progress-bar-animated", !known);
    places.delete(bar);
    slide(bar, to);
    void getComputedStyle(bar).transform; // (there, before it slides again)
  } else slide(bar, to);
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
  const [icon, color, label, tone] = statusOf(job);
  const how = pick(job);
  el.className = `job status-${job.status} border-${tone}-subtle${how ? " job-clickable" : ""}`; // (framed in its bar's color)
  el.dataset.id = job.id;
  if (how) {
    el.dataset.open = how;
    el.tabIndex = 0;
  } else {
    delete el.dataset.open;
    el.removeAttribute("tabindex");
  }
  const status = el.querySelector(".status-icon");
  status.className = `bi ${icon} ${color} status-icon`;
  status.title = label;
  status.setAttribute("aria-label", label);
  // Under the status icon: a download that pausing would start over, as it can't resume.
  el.querySelector(".restarts").hidden = !(job.resumable === false && (ACTIVE.has(job.status) || job.status === "paused"));
  // A finished job whose link has new files (found by listing it again): how many, by its title.
  const added = endedWell(job) && job.listing?.new
    ? `<span class="badge rounded-pill text-bg-info" title="New files: choose them in the file picker">${job.listing.new}&nbsp;new</span>` : "";
  const title = job.title; // (no link: those are for logs)
  const name = `<span class="title${title ? "" : " untitled"}"${title ? ` title="${esc(title)}"` : ""}>${esc(title || UNTITLED)}</span>`;
  const opens = `<span class="job-open">${name}</span>`;
  const copy = `<button type="button" class="copy-link job-copy" data-action="copy" data-id="${job.id}"
    title="Copy the link" aria-label="Copy the link"><i class="bi bi-copy small"></i></button>`;
  put(el.querySelector(".head"), `<span class="job-name">${copy}${opens}${added}</span>`);
  // Above it: its tool's chip, which opens its own options and its log; at the right, when it was added
  // (today's: the time alone). (Its profile, its tab says.)
  const when = esc(stamp(job.added_at));
  const toolText = esc(toolName(job.tool));
  const tool = `<button type="button" class="badge rounded-pill tool tool-${esc(job.tool)} job-tool" data-action="options"
    data-id="${esc(job.id)}" title="Options and log" aria-label="${toolText}: options and log" aria-haspopup="dialog"><i
    class="bi bi-gear" aria-hidden="true"></i>${toolText}</button>`;
  put(el.querySelector(".top"), `${tool}
    <span class="added" title="Added ${esc(addedAt(job.added_at))}"><span class="visually-hidden">Added </span>${when}</span>`);
  // Under its status icon, its eye: open, it hides the job from the queue; shut (a hidden job, shown as
  // the navbar's eye is open), it shows it again.
  const eye = job.hidden ? button("hide", "bi-eye-slash", "Hidden: show it in the queue again", esc(job.id), "quiet job-eye")
    : button("hide", "bi-eye", "Hide from the queue", esc(job.id), "quiet job-eye");
  const own = parseSpeed(job.options?.rate_limit); // its own speed limit
  const limit = own ? `<span class="badge rounded-pill site number" title="This download's speed limit">
    <i class="bi bi-speedometer2"></i> ${speed(own)}</span>` : "";
  put(el.querySelector(".chips"), `${job.site ? siteBadge(job.site) : ""}${limit}`);
  put(el.querySelector(".stats"), statsHtml(job));
  put(el.querySelector(".eye"), group(eye));
  put(el.querySelector(".actions"), actions(job));
  drawBar(el.querySelector(".progress"), job);
  drawFoot(job);
  goOn(); // (its wait, if it's in one)
  return el;
}

/** Whether Clear removes a job: a completed or cancelled one, not hidden (kept, out of sight). */
const clears = (job) => (job.status === "completed" || job.status === "cancelled") && !job.hidden;
/** Whether Pause all pauses a job, and Resume all resumes it (one getting files now: counted as paused). */
const pauses = (job) => ACTIVE.has(job.status) && !lightning(job);
const resumes = (job) => job.status === "paused" || lightning(job);

/** The open tab's buttons, as there's anything to pause, resume, clear or sort among its jobs (``shown``; the
 * queue, held: Resume, to carry on). */
function tabButtons(shown = [...state.jobs.values()].filter(inTab)) {
  $("#pause-btn").disabled = !shown.some(pauses);
  $("#resume-btn").disabled = !shown.some(resumes) && !state.queue.paused;
  $("#clear-btn").disabled = !shown.some(clears);
  $("#sort-btn").disabled = !shown.length;
}

/** How many of ``jobs`` there are of each status, as markup, each in its status icon's color (queued and
 * cancelled: gray, as the rest; paused, a darker yellow, as text): its icon, the number and its word (app.css
 * shows the icon or the word). */
const WORDS = { captcha: "captcha", running: "running", queued: "queued", paused: "paused", completed: "done", failed: "failed", cancelled: "cancelled" };
function countsHtml(jobs) {
  const counts = {};
  for (const job of jobs) {
    const status = lightning(job) ? "paused" : needsYou(job) ? "captcha" : job.status;
    counts[status] = (counts[status] || 0) + 1;
  }
  return Object.entries(WORDS).filter(([status]) => counts[status]).map(([status, word]) => {
    const [icon, color] = status === "captcha" ? CAPTCHA : STATUS[status];
    const n = counts[status], said = status === "captcha" && n > 1 ? "captchas" : word;
    return `<span class="count ${status === "paused" ? "text-gold" : color}" title="${n} ${said}"><i class="bi ${icon} ${color}"
      aria-hidden="true"></i><span class="n">${n}</span><span class="word"> ${said}</span></span>`;
  }).join(" ");
}

function renderHeader() {
  const jobs = [...state.jobs.values()];
  const shown = jobs.filter(inQueue), mine = shown.filter(inTab);
  renderTotals(); // (first: there's no panel to fit anything in without a tab)
  put($("#queue-counts"), countsHtml(shown));
  put($("#tab-counts"), countsHtml(mine));
  fit();
  tabButtons(mine);
  $("#empty").classList.toggle("d-none", mine.length > 0);
  // (all hidden: how many, the eye above says)
  $("#empty-text").textContent = jobs.length ? "No downloads to show." : "Nothing here yet. Paste a link to get started.";
  renderEye(jobs.filter((job) => job.hidden).length);
}

/** The queue's counts in words, and the tab's buttons with theirs, wherever that fits on a line (the tab's counts
 * beside its buttons); else, as on a phone, by their icons alone. */
function fit() {
  const all = $("#queue-counts"), bar = $(".queue-bar"), mine = $("#tab-counts");
  all.classList.remove("short");
  bar.classList.remove("short");
  const long = all.scrollWidth > all.clientWidth;
  const wraps = mine.lastElementChild?.offsetTop > mine.firstElementChild?.offsetTop;
  all.classList.toggle("short", long);
  bar.classList.toggle("short", wraps);
}
let queueWidth = 0;
new ResizeObserver(([entry]) => {
  if (entry.contentRect.width === queueWidth) return; // (its height changes with its lines)
  queueWidth = entry.contentRect.width;
  fit();
}).observe($(".queue-info"));

/** The eye above: open while hidden jobs are shown too, shut while they aren't; how many there are. */
function renderEye(hidden) {
  const eye = $("#hidden-btn");
  eye.querySelector(".bi").className = `bi bi-eye${showHidden ? "" : "-slash"}`;
  eye.setAttribute("aria-pressed", showHidden);
  eye.classList.toggle("active", showHidden);
  eye.title = `${showHidden ? "Hide" : "Show"} hidden downloads (${hidden.toLocaleString()})`;
  eye.setAttribute("aria-label", eye.title);
  const badge = $("#hidden-count");
  badge.textContent = hidden ? compact(hidden) : ""; // (short: its button's title says how many exactly)
  badge.classList.toggle("d-none", !hidden);
}

/** How fast ``jobs`` come, together. */
const pace = (jobs) => jobs.reduce((sum, job) => sum + (job.status === "running" ? job.stats?.speed || 0 : 0), 0);

/** Free space in /downloads, and while downloads run, their speed together, each after its icon; and each
 * profile's, in its tab. */
function renderTotals() {
  const { free, total } = state.queue;
  const jobs = [...state.jobs.values()], rate = pace(jobs);
  const shown = (icon, label, text) => `<span title="${label}"><i class="bi ${icon}" role="img" aria-label="${label}"></i> ${text}</span>`;
  put($("#queue-totals"), [
    free != null && total && shown("bi-hdd", "Free space", `${bytes(free)} (${Math.round((100 * free) / total)}%) free`),
    rate > 0 && shown("bi-arrow-down", "Overall speed", `${bytes(rate)}/s`), // (none while they start)
  ].filter(Boolean).join(" · "));
  renderTabs(jobs);
}

// --- the tabs ---

const strip = $("#queue-tabs");
const tabs = new Map(); // profile id -> its tab

/** The profiles that have a tab: those with downloads in the queue, in the proxy picker's order (those since
 * deleted, last); and the open one, though its downloads have gone meanwhile, till another is opened. */
function tabbed() {
  const has = new Set();
  for (const job of state.jobs.values()) if (inQueue(job)) has.add(job.proxy);
  if (!has.size) return [];
  const known = state.proxies.profiles.map((p) => p.id);
  return [...known.filter((id) => has.has(id) || id === open), ...[...has].filter((id) => !known.includes(id))];
}

/** See to it that a tab's open, if there are any: the one that is; else the one opened last in this browser, the
 * default profile's, or the first. */
function settle() {
  const ids = tabbed();
  if (!ids.includes(open)) open = [storage.get("dlui.queue.tab", null), state.proxies.default, ids[0]].find((id) => ids.includes(id)) ?? null;
}

/** What a profile's tab says: its chip, and under it how fast its downloads (``jobs``) come, "Idle" while none
 * runs; and that one needs the user, for its captcha. */
function tabHtml(id, jobs) {
  const speed = jobs.some((job) => job.status === "running")
    ? `<i class="bi bi-arrow-down" role="img" aria-label="Speed"></i> ${bytes(pace(jobs))}/s` : "Idle";
  const asks = jobs.some((job) => inQueue(job) && needsYou(job))
    ? ' <i class="bi bi-puzzle-fill text-primary ms-1" role="img" aria-label="Captcha needed" title="Captcha needed"></i>' : "";
  return `${proxyBadge(profile(id))}<span class="pace">${speed}${asks}</span>`;
}

/** Draw the tabs, as far as they changed: made once each, so that they stay under the finger. */
function renderTabs(jobs) {
  const ids = tabbed();
  let moved = false; // (else nothing's read of the layout: speeds change all the time)
  for (const [id, tab] of tabs) {
    if (ids.includes(id)) continue;
    tab.remove();
    tabs.delete(id);
    moved = true;
  }
  ids.forEach((id, i) => {
    let tab = tabs.get(id);
    if (!tab) {
      tab = Object.assign(document.createElement("button"), { type: "button", className: "queue-tab", id: `queue-tab-${id}` });
      tab.dataset.proxy = id;
      tab.setAttribute("role", "tab");
      tab.setAttribute("aria-controls", "queue-panel");
      tabs.set(id, tab);
    }
    put(tab, tabHtml(id, jobs.filter((job) => job.proxy === id)));
    if (tab.getAttribute("aria-selected") !== `${id === open}`) {
      tab.setAttribute("aria-selected", id === open);
      tab.tabIndex = id === open ? 0 : -1; // (the others: by the arrows)
      if (id === open) $("#queue-panel").setAttribute("aria-labelledby", tab.id);
    }
    if (strip.children[i] === tab) return;
    strip.insertBefore(tab, strip.children[i] || null);
    moved = true;
  });
  $(".queue-col").classList.toggle("bare", !ids.length);
  if (moved) fade();
}

/** Open a profile's tab (in this browser, from now on): its downloads' cards in the panel. */
function openTab(id) {
  storage.set("dlui.queue.tab", id);
  if (id === open) return;
  open = id;
  reorder();
  const tab = tabs.get(id), room = 40; // (whole, and past where the strip fades out)
  if (!tab) return;
  const over = tab.offsetLeft + tab.offsetWidth + room - strip.clientWidth;
  strip.scrollLeft = Math.min(Math.max(strip.scrollLeft, over), tab.offsetLeft - room);
}

/** Fade the strip out where there are more tabs than fit. */
function fade() {
  const { scrollLeft, clientWidth, scrollWidth } = strip;
  strip.classList.toggle("before", scrollLeft > 1);
  strip.classList.toggle("after", scrollLeft + clientWidth < scrollWidth - 1);
}
strip.addEventListener("scroll", fade, { passive: true });
new ResizeObserver(fade).observe(strip);
strip.addEventListener("wheel", (ev) => { // (a mouse's wheel only goes up and down)
  const was = strip.scrollLeft;
  if (!ev.deltaX) strip.scrollLeft += ev.deltaY * (ev.deltaMode ? 16 : 1);
  if (strip.scrollLeft !== was) ev.preventDefault();
}, { passive: false });

strip.addEventListener("click", (ev) => {
  const tab = ev.target.closest("[data-proxy]");
  if (tab) openTab(tab.dataset.proxy);
});
strip.addEventListener("keydown", (ev) => {
  const all = [...strip.children], at = all.indexOf(document.activeElement);
  const to = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: -1 }[ev.key];
  if (at < 0 || to === undefined) return;
  ev.preventDefault();
  const tab = all.at(to % all.length);
  tab.focus();
  openTab(tab.dataset.proxy);
});

function renderQueueState() {
  const q = state.queue;
  tabButtons();
  const banner = $("#paused-banner");
  banner.classList.toggle("d-none", !q.paused);
  banner.innerHTML = q.paused
    ? `<i class="bi bi-pause-circle"></i> ${q.reason ? `Queue paused: ${esc(q.reason)}` : "Queue paused. Downloads carry on when you resume."}`
    : "";
  volumeWarning(q.anonymous_volumes || []);
  if ($("#sort-menu").classList.contains("show")) showSort(); // (else as it opens)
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

/** Draw again those of these jobs' cards that are made (the others, as their tab's first opened). */
function redraw(jobs) {
  for (const job of jobs) if (job && nodes.has(job.id)) render(job);
}

/** Redraw the waiting cards whose place in line changed. */
function relined() {
  redraw(lineUp().map((id) => state.jobs.get(id)));
}

/** Put the open tab's cards in display order; drop cards of removed jobs, and take the other tabs' and hidden
 * ones' out of the list (kept, to come back as they are; out of it, not hidden in it: a long queue's cards take
 * a phone seconds to lay out). */
function reorder() {
  settle();
  for (const [id, el] of nodes) { // (first: those after them needn't move, which loses the focus)
    if (!state.jobs.has(id)) {
      drop(el);
      nodes.delete(id);
    } else if (!inTab(state.jobs.get(id))) el.remove();
  }
  sortedJobs().filter(inTab).forEach((job, i) => {
    const el = nodes.get(job.id) || render(job);
    if (list.children[i] !== el) list.insertBefore(el, list.children[i] || null);
  });
  renderHeader();
}

function renderAll() {
  lineUp();
  redraw(state.jobs.values());
  reorder();
}

// What can wait for the next frame, so that a burst of events (hundreds of links added at once,
// many downloads' progress) costs one each: the cards' order, the header's counts (whose fitting on
// one line reads the layout: after each event, it laid out all the cards), and the speeds.
const ORDER = 1, HEADER = 2, TOTALS = 4;
let due = 0;
function soon(what) {
  if (!due) requestAnimationFrame(catchUp);
  due |= what;
}
function catchUp() {
  const what = due;
  due = 0;
  if (what & ORDER) reorder(); // (the header too)
  else if (what & HEADER) renderHeader(); // (the totals too)
  else if (what & TOTALS) renderTotals();
}

list.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-action]");
  if (!btn) {
    if (ev.target.closest("button, a, input, select, textarea, .dropdown-menu")) return;
    if (window.getSelection?.()?.toString()) return;
    const card = ev.target.closest(".job[data-open]");
    if (card) openCard(card);
    return;
  }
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
    if (action === "solve") await openSolve(id);
    else if (action === "next") waitsForProfile(state.jobs.get(id));
    else if (action === "copy") await copyLink(state.jobs.get(id)?.url);
    else if (action === "hide") await hide(state.jobs.get(id), ev.detail === 0);
    else if (action === "retry") {
      await api(`/jobs/${id}/retry`, { method: "POST", body: { tool: tool || null, proxy: proxy || null } });
    } else if (action === "remove") {
      if (await mayRemove([state.jobs.get(id)])) await api(`/jobs/${id}`, { method: "DELETE" });
    }
    else if (action === "folder") await openFolder(id);
    else if (action === "options") openOptions(id);
  } catch (e) {
    toast(e.message);
  }
});

// Keyboard activation on openable job cards: Enter or Space opens what a tap would.
list.addEventListener("keydown", (ev) => {
  if ((ev.key !== "Enter" && ev.key !== " ") || !ev.target.matches?.(".job[data-open]")) return;
  ev.preventDefault();
  openCard(ev.target);
});

/** Hide a job from the queue, or show it there again. Its card goes at once, as the eye above is shut;
 * from keys (``keyed``), the next card's eye has the focus (else the one before it). */
async function hide(job, keyed) {
  if (!job) return;
  const card = nodes.get(job.id);
  const next = card?.nextElementSibling || card?.previousElementSibling;
  const changed = await api(`/jobs/${job.id}`, { method: "PATCH", body: { hidden: !job.hidden } });
  if (state.jobs.get(job.id) === job) { // (its event, which may come first, hasn't yet)
    state.jobs.set(job.id, came(changed));
    emit("job", { job: changed, prev: job });
  }
  if (keyed && !inQueue(state.jobs.get(job.id) || changed)) next?.querySelector('[data-action="hide"]')?.focus();
}

$("#hidden-btn").addEventListener("click", () => {
  showHidden = !showHidden;
  storage.set("dlui.queue.showHidden", showHidden);
  redraw([...state.jobs.values()].filter((job) => job.hidden)); // (their eyes: shut)
  reorder();
});

// Pause all, Resume all: every download the open tab shows (hidden ones too, while they're shown)
for (const [button, what] of [["#pause-btn", "pause"], ["#resume-btn", "resume"]]) {
  $(button).addEventListener("click", () => {
    const ids = [...state.jobs.values()].filter(inTab).map((job) => job.id);
    api(`/jobs/${what}`, { method: "POST", body: { ids } }).catch((e) => toast(e.message));
  });
}

$("#clear-btn").addEventListener("click", async () => {
  const done = [...state.jobs.values()].filter((job) => inTab(job) && clears(job));
  if (!done.length || !await mayRemove(done)) return;
  api("/jobs/clear", { method: "POST", body: { ids: done.map((job) => job.id) } }).catch((e) => toast(e.message));
});

/** Removing jobs from the list asks first only if some of them look for new files, which they won't
 * anymore (the files stay either way): true to remove them. */
async function mayRemove(jobs) {
  const watched = jobs.filter((job) => job?.refresh_hours > 0);
  if (!watched.length) return true;
  const named = (job) => `“${job.title || UNTITLED}”`;
  let what = named(jobs[0]);
  if (jobs.length > 1) {
    const n = { completed: 0, cancelled: 0 };
    for (const job of jobs) n[job.status] += 1;
    what = `${Object.entries(n).filter(([, k]) => k).map(([status, k]) => `${k} ${status}`).join(" and ")} jobs`;
  }
  const who = jobs.length === 1 ? "It looks" : watched.length === 1 ? `${named(watched[0])} looks` : `${watched.length} of them look`;
  return ask(`Remove ${what} from the list? ${who} for new files, and won't anymore. ${jobs.length === 1 ? "Its files stay" : "Their files stay"}.`,
    { ok: "Remove", danger: true });
}

// Sort: a menu of sorts (by name in it), as the file picker's buttons are. Each orders the open tab's jobs as
// it's chosen (what happens to them after doesn't move them, and new ones come on top), the way
// it's first done: A to Z by name or by tool, else downloading, the newest or the largest
// first. The one chosen last, the profile's (on every device), is marked, its arrow the way it sorts:
// chosen again, the other way round. By tool, each one's are sorted as the sort chosen
// before had them (by name if none was).
const SORTS = { status: "desc", added: "desc", saved: "desc", name: "asc", size: "desc", tool: "asc" };
const SORT_TITLES = {
  status: { desc: "Downloading, then waiting, paused, failed, cancelled and completed", asc: "Completed, then cancelled, failed, paused, waiting and downloading" },
  added: { desc: "Newest first", asc: "Oldest first" },
  saved: { desc: "Recently saved, those not finished first", asc: "Saved earliest, those not finished last" },
  name: { asc: "Name, A to Z", desc: "Name, Z to A" },
  size: { desc: "Largest first", asc: "Smallest first" },
  tool: { asc: "Tool, A to Z", desc: "Tool, Z to A" },
};
/** The open tab's sort: the one chosen last there, or for all; none chosen yet, Added, the newest first, if
 * its jobs are in that order (they are till they're sorted, new ones going on top, links added at once as given:
 * by when added, they tie), but an old queue's, as it was shown before there were sorts. */
function tabSort() {
  const chosen = state.queue.sorts?.[open] || state.queue.sort;
  if (chosen) return chosen;
  const jobs = sortedJobs().filter((job) => job.proxy === open);
  return jobs.every((job, i) => !i || jobs[i - 1].added_at >= job.added_at) ? { by: "added", order: "desc" } : null;
}

/** The sorts in their menu: the open tab's marked, each's arrow the way it sorts (or would, chosen). */
function showSort() {
  const sort = tabSort();
  for (const item of $("#sort-menu").querySelectorAll("[data-sort]")) {
    const key = item.dataset.sort;
    const on = sort?.by === key;
    const order = on ? sort.order : SORTS[key];
    item.classList.toggle("active", on);
    if (on) item.setAttribute("aria-current", "true");
    else item.removeAttribute("aria-current");
    item.firstElementChild.className = `bi bi-arrow-${order === "desc" ? "down" : "up"}`; // (no caret: a menu's)
    item.title = SORT_TITLES[key][order];
  }
}
$("#sort-btn").addEventListener("show.bs.dropdown", showSort); // (the jobs as they are now: Added's mark)
$("#sort-menu").addEventListener("click", (ev) => {
  const item = ev.target.closest("[data-sort]");
  if (!item) return;
  const by = item.dataset.sort;
  const sort = tabSort();
  const order = sort?.by !== by ? SORTS[by] : sort.order === "desc" ? "asc" : "desc";
  api("/jobs/sort", { method: "POST", body: { by, order, proxy: open } }).catch((e) => toast(e.message));
});

on("jobs", () => {
  for (const el of nodes.values()) drop(el);
  nodes.clear();
  renderAll();
});
on("job", ({ job, prev }) => {
  const moved = !prev || prev.status !== job.status || prev.retry_at !== job.retry_at || prev.created_at !== job.created_at
    || !prev.solve !== !job.solve;
  if (moved) relined(); // (others' places in line, and its own)
  redraw([job]);
  // A new job: on top, in its tab; one hidden: out of the list; one retried through another profile: in its tab
  if (!prev || prev.hidden !== job.hidden || prev.proxy !== job.proxy) soon(ORDER);
  else if (prev.status !== job.status || lightning(prev) !== lightning(job) || needsYou(prev) !== needsYou(job)) soon(HEADER); // it stays where it is
  else soon(TOTALS); // its speed
});
on("job_removed", (id) => { // that card alone: the others stay as they are (a menu open in one, say)
  if (nodes.has(id)) drop(nodes.get(id));
  nodes.delete(id);
  relined();
  soon(ORDER); // (its tab may go with it)
});
on("order", () => {
  relined(); // (jobs added in the same second: in line as shown)
  soon(ORDER);
});
on("queue", () => {
  renderQueueState();
  soon(TOTALS); // the free space
});
on("proxies", renderAll); // names, retry menus, and the tabs' order
on("tools", renderAll);
on("added", (jobs) => { // (seen at once: the tab of one of them, unless one's open)
  if (!jobs.some((job) => job.proxy === open)) openTab(jobs[0].proxy);
});

// Today's times are the time alone (when a card was added, when it finished): drawn again with their
// day once it's over, at midnight, or as the page is seen again after it (a computer asleep, say).
let today = new Date().toDateString();
function redate() {
  if (new Date().toDateString() === today) return;
  today = new Date().toDateString();
  redraw(state.jobs.values());
}
function atMidnight() {
  const now = new Date();
  const next = new Date(now);
  next.setHours(24, 0, 1, 0); // (a second past)
  setTimeout(() => {
    redate();
    atMidnight();
  }, next - now);
}
atMidnight();
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  redate();
  tick(); // (its timers were held back)
});
