// A download's card in the queue (queue.js): its numbers, its bar, its buttons, and its status bar at its
// foot. Its title opens its file picker (its folder, once it's finished with nothing left to choose); the
// icon before it copies its link. A file host's download waits for the user to solve its captcha
// (solve.js), once it's its turn at its host: its card has Solve then. Waiting jobs say where they are in
// line (they start oldest first), and any of them can go first.

import { needsYou } from "./solve.js";
import {
  ACTIVE, endedWell, here, leftOut, profile, proxyBadge, secondsLeft, siteBadge, state, toolName, UNTITLED,
} from "./state.js";
import {
  bytes, clock, duration, esc, eta, format, parseSpeed, speed, stamp,
} from "./util.js";

export const nodes = new Map(); // job id -> its card, made as its tab is first opened

// Each status's icon, its color, its name, and its status bar's color, the same
export const STATUS = {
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
export const lightning = (job) => (job.status === "running" || job.status === "queued") && job.stats?.grab?.length > 0;
const LIGHTNING = ["bi-lightning-charge-fill", "text-warning", "Paused · Downloading chosen files", "warning"];
// Purple: a host's gate, all that comes before its file does (blue: the file, coming). A captcha, which needs the
// user, waiting for them or as they solve it.
const CAPTCHA = ["bi-puzzle-fill", "text-host", "Captcha needed", "host"];
/** Held back by its host, not the queue (never the queue's gray): one download at a time there, through a profile,
 * or a wait between two; or by its profile's MEGA transfer quota. */
const HOST = ["bi-hourglass-split", "text-host", "Host limit", "host"];
const held = (job) => job.status === "queued" && (job.solve?.state === "line" || job.solve?.state === "wait" || job.quota);
/** Its browser, at its host's page by itself: opening it, counting down, waiting for the site. */
const PAGE = ["bi-hourglass-split", "text-host", "On the host's page", "host"];
/** The user's to take over (Take over): its browser, which its recipe got stuck in, waits for them for a while; or
 * its host has no recipe, and a browser is opened for them (again) as they do. */
export const takeOver = ({ solve }) => solve?.phase === "stuck" || Boolean(solve?.by_hand && ["take", "told", "going"].includes(solve.state));
/** Whether a job's file host browser is open and can be watched: its header has Inspect then. */
const watched = (job) => job.solve?.state === "going" && Boolean(job.solve.watch);
const TAKE = ["bi-hand-index-thumb-fill", "text-host", "Stuck", "host"];
const BY_HAND = ["bi-hand-index-thumb-fill", "text-host", "No recipe", "host"];
const statusOf = (job) => (lightning(job) ? LIGHTNING : takeOver(job) ? (job.solve.by_hand ? BY_HAND : TAKE) : needsYou(job) ? CAPTCHA
  : held(job) ? HOST : job.solve?.state === "going" ? PAGE : STATUS[job.status] || STATUS.queued);
/** Whether its host holds it, whatever by (its card's purple): counted as stuck, all of them together. */
export const stuck = (job) => statusOf(job)[3] === "host";

/** Whether a job has come to its end: done, failed or cancelled. */
const over = (job) => !ACTIVE.has(job.status) && job.status !== "paused";
/** Whether a job failed for files it's without, not for an error of its own: its status bar says which. */
const forFiles = (job) => job.status === "failed" && !job.error;
const count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
/** Whether a job's listing is the one file it saved (curl's), to play: its card says nothing of it. */
const oneFile = (job) => Boolean(state.tools.find((t) => t.id === job.tool)?.one_file);

/** A job's numbers, on a line under its chips: how much it has got. Its files, "184 / 615 files"
 * (downloaded, of those chosen: those its site no longer has too), "615 files" (all of them downloaded, or
 * none yet of a job waiting to), "5 / 10 files" (completed, downloaded of all that it has: some weren't
 * chosen, or new ones were found since), "13+ files" (more than are known: being listed, or its listing's
 * limits stopped it), and how many it went past, "(3 skipped)"; and how big: "300 MB / 1.2 GB", or "1.2 GB"
 * as its files are (a paused or waiting one's of one file too, as far as it got); "+" while there's more
 * than is known. (How far it is, in all, its bar says; what it's at and how fast, or how it ended, its
 * foot.) On two lines where one won't do, each part whole. */
function statsText(job) {
  const s = job.stats || {};
  const running = job.status === "running", waiting = job.status === "queued" || job.status === "paused";
  // Listed: its chosen files, over all its runs (a waiting job's as they're found). (A curl job's
  // listing is its one file, to play: its card says nothing of that.)
  const listed = job.listing?.state === "ready" || (waiting && job.listing?.state === "listing");
  const l = listed && !oneFile(job) ? job.listing : null;
  const more = l?.state === "listing"; // more may be found
  const cut = Object.keys(l?.cut || {}).length > 0; // its limits stopped its listing: more are there
  const has = [];
  const chosen = l ? l.selected + (l.missing || 0) : 0;
  const one = oneFile(job) || (l?.total === 1 && chosen === 1 && !more && !cut); // a download of one file: not counted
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
    if (!one) has.push(chosen ? files : "No files chosen");
  } else if (running && s.items) has.push(`${(s.item - 1).toLocaleString()} / ${s.items.toLocaleString()} files`); // (those before the one it's on)
  else if (running && s.files_done) has.push(`${s.files_done.toLocaleString()}+ files`);
  else if (endedWell(job) && job.file_count > 1) has.push(count(job.file_count, "file"));
  const past = one ? 0 : skipped(job);
  if (past) has[0] = has.length ? `${has[0]} (${past.toLocaleString()} skipped)` : `${count(past, "file")} skipped`;
  if (running) {
    const total = s.bytes_total || l?.size;
    has.push(sizes(s.bytes_done, total, !s.bytes_total && (!l || l.unsized > 0), whole));
  } else if (short) has.push(sizes(l.done_size, l.size_all, l.unsized_all > 0, false));
  else if (l) has.push(sizes(l.done_size, l.size, more || l.unsized > 0, whole));
  else if (waiting && s.bytes_done) has.push(sizes(s.bytes_done, s.bytes_total, !s.bytes_total, false)); // (one file: so far)
  // How much its files take, over all its runs (of jobs done before dl-ui kept that: the last run's)
  else if (endedWell(job)) has.push(sizes(0, s.saved ?? (job.file_count > 1 ? null : s.bytes_total || s.bytes_done), false, true));
  return has.filter(Boolean).map((part) => part.replaceAll(" ", "\u00a0")).join(" · ");
}

// --- a card's status bar, at its foot ---

const SOON = 300; // s: with no more left than this, a wait counts down
// The jobs whose bars say when a wait ends -> when (ms, by this device's clock), and from how many s left it counts
// down
const waits = new Map();
let ticking = 0; // (a timer: when the next of them changes)

/** When a job's wait ends (``at``: ms, by this device's clock): " in 4:32", counting down, once that's under 5
 * minutes (``within``: so many s); else " at 4:53 PM" (its day too, past midnight). None once it's over. */
function ends(job, at, soon = " in ", later = " at ", within = SOON) {
  const left = Math.round((at - Date.now()) / 1000);
  if (left <= 0) return "";
  waits.set(job.id, [at, within]);
  return left > within ? `${later}${clock(at, true)}` : `${soon}${duration(left)}`;
}

/** Draw the bars that say when a wait ends again as they change: each second, as they count down; once,
 * as they start to. */
export function tick() {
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
  const next = [...waits.values()].map(([at, within]) => {
    const left = at - Date.now() + half;
    return left > (within + 1) * 1000 ? left - (within + 1) * 1000 : left % 1000;
  });
  ticking = setTimeout(tick, Math.min(...next, 3_600_000) + 10); // (looked at again within the hour: timers go no further than days)
}

/** What a job's status bar says, at its left and at its right, in as few words as do: nothing that its chips,
 * its icon, its color or its numbers say already. At its left, what it's at, or waits for, or why it failed; at
 * its right, how fast it goes, or what goes on as it waits, or when it ended. */
export function says(job) {
  const s = job.stats || {}, lacks = lacking(job);
  if (job.status === "running") return job.solve ? captchaSays(job, pace(job)) : [step(job), pace(job)];
  if (job.status === "queued" || job.status === "paused") {
    const { state: listing, in_line: later, looking_up: sizing } = job.listing || {};
    const meanwhile = listing === "listing" ? `Listing ${later ? "soon" : "files"}` : sizing ? "Finding sizes" : lacks;
    if (job.solve) return captchaSays(job, meanwhile);
    if (lightning(job)) return [`Getting ${count(s.grab.length, "file")} next`, meanwhile];
    if (job.quota) return ["Quota reached", `Retry${ends(job, here(job.retry_at)) || " soon"}`]; // (its chip says MEGA)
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

/** How fast a running job goes, and how long it has to go: "7.7 MB/s · ETA 0:49". */
function pace(job) {
  const { stage, speed: rate, eta: time } = job.stats || {};
  const known = stage === "downloading" || (job.listing?.state === "ready" && !oneFile(job));
  const left = known && eta(time); // (none past 99 days)
  return [rate && `${bytes(rate)}/s`, left && `ETA ${left}`].filter(Boolean).join(" · ");
}

/** What a job is without, and why: of its files, if it failed for those (else its numbers count them: skipped), "1 file
 * failed, 2 unavailable", or passed by (there already); and what else of its link: "1 folder: access denied". */
function lacking(job) {
  const files = (forFiles(job) ? [[failedFiles(job), "failed"], [unavailable(job), "unavailable"], [passed(job), "skipped"]] : [])
    .filter(([n]) => n).map(([n, what], i) => `${i ? n.toLocaleString() : count(n, "file")} ${what}`);
  return [...files, leftOut(job.stats?.left_out)].filter(Boolean).join(", ");
}

/** What a file host's download says of its host, at its bar's left and right: that its captcha needs the user;
 * that its recipe failed, or that there's none, and how long its browser waits for the user (a countdown, however
 * long; none while a window has it taken over, as it waits on then); that it waits for its host's other download
 * (one at a time through a profile), its place in line at the right; that its host's limit is reached, when it's
 * tried again at the right; how its browser gets on; or that there's none to use. ``aside``: what's at the right
 * otherwise. */
function captchaSays(job, aside) {
  const { state: at, place, until, why, phase, picture, by_hand: byHand } = job.solve;
  if (takeOver(job)) {
    const what = byHand ? "No recipe" : "Recipe failed", left = secondsLeft(job);
    if (left == null) return [what, why || aside];
    return [what, `Closes${ends(job, Date.now() + left * 1000, " in ", " at ", Infinity) || " in 0:00"}`];
  }
  if (at === "wait") return ["Bandwidth limit reached", `Retry${ends(job, here(until)) || " soon"}`];
  if (at === "off") return [why, aside];
  if (at === "line") return ["Parallel downloads limit reached", place ? placeText(place) : aside];
  if (at !== "going" || picture != null) return ["Captcha needed", aside];
  if (phase === "sent") return ["Waiting for site", aside];
  if (phase !== "countdown") return ["Opening page", aside];
  return [`Countdown${ends(job, Date.now() + (secondsLeft(job) || 0) * 1000, ": ", " till ")}`, aside];
}

/** Draw a job's status bar: its status icon, in whose color it is, then what it says. */
function drawFoot(job) {
  const el = nodes.get(job.id).querySelector(".foot");
  waits.delete(job.id);
  const [icon, color, label, tone] = statusOf(job);
  el.className = `foot bg-${tone}-subtle text-${tone}-emphasis`;
  const status = el.querySelector(".status-icon");
  status.className = `bi ${icon} ${tone === "warning" ? "text-gold" : color} status-icon`; // (bright yellow: hard to see on yellow)
  status.title = label;
  status.setAttribute("aria-label", label);
  const [text, aside] = says(job);
  put(el.querySelector(".says"), esc(text));
  put(el.querySelector(".aside"), esc(aside || ""));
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

/** How many of its files a run of a job not listed passed by, as they were there already. */
const passed = (job) => (job.listing?.state !== "ready" && (job.status === "running" || endedWell(job)) && job.stats?.files_skipped) || 0;

/** How many of its files a job went past: all of these (none of one that failed for them, whose foot says which). */
const skipped = (job) => (forFiles(job) ? 0 : failedFiles(job) + unavailable(job) + passed(job));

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
export function lineUp() {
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

const group = (...buttons) => `<div class="btn-group btn-group-sm">${buttons.join("")}</div>`;

/** A job's way out, at its left, away from its other buttons (a tap meant for one of them stays clear of
 * it): Cancel while it's unfinished, Remove (red) once it's finished. */
function exit(job) {
  const id = esc(job.id);
  return over(job) ? button("remove", "bi-trash3", "Remove from list (keep files)", id, "btn-sm btn-outline-danger")
    : button("cancel", "bi-x-lg", "Cancel", id, "btn-sm btn-outline-secondary");
}

function actions(job) {
  const id = esc(job.id);
  const saved = hasFiles(job);
  const folderTitle = saved ? "Open folder" : "No downloaded files yet";
  // Last on every card: its folder
  const last = group(`<button type="button" class="btn btn-outline-secondary" data-action="folder" data-id="${id}"
    title="${folderTitle}" aria-label="${folderTitle}"${saved ? "" : " disabled"}><i class="bi bi-folder2-open"></i></button>`);
  if (lightning(job)) {
    return group(button("resume", "bi-play-fill", "Resume (the rest after these files)", id, "btn-outline-success")) + last;
  }
  if (takeOver(job) && (watched(job) || job.solve.by_hand)) { // (its icon alone, as Solve's; it opens Inspect's window)
    return group(`<button type="button" class="btn btn-host take" data-action="take" data-id="${id}"
      title="Take over browser" aria-label="Take over browser" aria-haspopup="dialog"><i
      class="bi bi-hand-index-thumb-fill" aria-hidden="true"></i></button>`) + last;
  }
  if (needsYou(job)) { // (its icon alone: it's purple, and its bar says what's wanted)
    return group(`<button type="button" class="btn btn-host solve" data-action="solve" data-id="${id}"
      title="Solve captcha" aria-label="Solve captcha" aria-haspopup="dialog"><i class="bi bi-puzzle-fill"
      aria-hidden="true"></i></button>`) + last;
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
  const what = "Download the page where the recipe failed (to fix the recipe)";
  const page = job.status === "failed" && job.stats?.page ? group(`<a class="btn btn-outline-secondary" href="api/jobs/${id}/page"
    download title="${what}" aria-label="${what}"><i class="bi bi-file-earmark-zip"></i></a>`) : "";
  const again = [failedFiles(job) && "the files that failed", unavailable(job) && "the unavailable files",
    job.stats?.left_out && "the skipped files"].filter(Boolean).join(" and ");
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
export function drop(el) {
  el.remove();
}

// A card, made once: render() changes only what changed in it, so that its bar slides on (and its
// stripes keep moving) rather than starting over with each update, and buttons stay under the finger.
const CARD = `<div class="top"></div>
  <div class="head d-flex align-items-center gap-2"></div>
  <div class="way"></div>
  <div class="body text-body-secondary">
    <div class="chips"></div>
    <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100"><div class="progress-bar"></div></div>
    <div class="actions"></div><div class="stats"></div>
  </div>
  <div class="foot"><i class="bi status-icon" role="img"></i><span class="says"></span><span class="aside"></span></div>`;
const drawn = new WeakMap(); // element -> the markup in it
export const changed = new WeakMap(); // a card's buttons (those of one of these places) -> when they last changed
export const BUTTONS = ["top", "way", "actions"]; // where a card's buttons are: its tool's chip and its eye, its way out, the others

/** Set an element's markup, unless it has it already. The focus, if it was in there, goes to what's
 * in its place (the button for the same action, else the first; of a card's others, for its way out:
 * never to Remove where Cancel was, whose key pressed again would remove the job it stopped), not lost
 * (keys would start over). */
export function put(el, html) {
  if (drawn.get(el) === html) return;
  const before = drawn.has(el); // (a card's first buttons: no taps to take for a double tap's)
  const focused = el.contains(document.activeElement) ? document.activeElement.dataset.action || "" : null;
  drawn.set(el, html);
  el.innerHTML = html;
  if (focused !== null && !el.contains(document.activeElement)) {
    const same = el.querySelector(`[data-action="${CSS.escape(focused)}"]`);
    const others = el.matches(".way") ? el.parentElement.querySelector(".actions") : el;
    (same || others.querySelector("button"))?.focus({ preventScroll: true });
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

export function render(job) {
  let el = nodes.get(job.id);
  if (!el) {
    el = document.createElement("div");
    el.innerHTML = CARD;
    nodes.set(job.id, el);
  }
  const how = pick(job);
  el.className = `job status-${job.status} border-${statusOf(job)[3]}-subtle${how ? " job-clickable" : ""}`; // (framed in its bar's color)
  el.dataset.id = job.id;
  if (how) {
    el.dataset.open = how;
    el.tabIndex = 0;
  } else {
    delete el.dataset.open;
    el.removeAttribute("tabindex");
  }
  // A finished job whose link has new files (found by listing it again): how many, by its title.
  const added = endedWell(job) && job.listing?.new
    ? `<span class="badge rounded-pill text-bg-info" title="New files found: choose them in the file picker">${job.listing.new}&nbsp;new</span>` : "";
  const title = job.title; // (no link: those are for logs)
  const name = `<span class="title${title ? "" : " untitled"}"${title ? ` title="${esc(title)}"` : ""}>${esc(title || UNTITLED)}</span>`;
  const opens = `<span class="job-open">${name}</span>`;
  const copy = `<button type="button" class="copy-link job-copy" data-action="copy" data-id="${job.id}"
    title="Copy link" aria-label="Copy link"><i class="bi bi-copy small"></i></button>`;
  put(el.querySelector(".head"), `<span class="job-name">${copy}${opens}${added}</span>`);
  // Above it: its tool's chip, which opens its own options and its log; Inspect, while its file host's
  // browser is open, which shows that browser live (inspect.js); or, once it isn't, Review recipe, if one was
  // learned in it (review.js), till that's merged or ignored; a triangle, if pausing would start
  // it over, as it can't resume; at the right, when it was added (today's: the time alone), and its eye:
  // open, it hides the job from the queue; shut (a hidden job, shown as the navbar's eye is open), it shows
  // it again. (Its profile, its tab says.)
  const when = esc(stamp(job.added_at));
  const toolText = esc(toolName(job.tool));
  const tool = `<button type="button" class="badge rounded-pill tool tool-${esc(job.tool)} job-tool" data-action="options"
    data-id="${esc(job.id)}" title="Options and log" aria-label="${toolText}: options and log" aria-haspopup="dialog"><i
    class="bi bi-gear" aria-hidden="true"></i>${toolText}</button>`;
  const inspect = watched(job) ? `<button type="button" class="badge rounded-pill job-inspect" data-action="inspect"
    data-id="${esc(job.id)}" title="Inspect browser" aria-label="Inspect browser" aria-haspopup="dialog"><i
    class="bi bi-window" aria-hidden="true"></i>Inspect</button>` : job.recipe ? `<button type="button"
    class="badge rounded-pill job-inspect" data-action="review" data-id="${esc(job.id)}" aria-haspopup="dialog"><i
    class="bi bi-file-earmark-diff" aria-hidden="true"></i>Review recipe</button>` : "";
  const starts = "Cannot resume: pausing restarts the current file";
  const restarts = job.resumable === false && !over(job)
    ? `<i class="bi bi-exclamation-triangle-fill text-warning restarts" role="img" title="${starts}" aria-label="${starts}"></i>` : "";
  const eye = job.hidden ? button("hide", "bi-eye-slash", "Hidden · Show in the queue again", esc(job.id), "quiet job-eye")
    : button("hide", "bi-eye", "Hide from the queue", esc(job.id), "quiet job-eye");
  put(el.querySelector(".top"), `${tool}${inspect}${restarts}
    <span class="added" title="Added ${esc(addedAt(job.added_at))}"><span class="visually-hidden">Added </span>${when}</span>${eye}`);
  const own = parseSpeed(job.options?.rate_limit); // its own speed limit
  const limit = own ? `<span class="badge rounded-pill site number" title="Speed limit for this download">
    <i class="bi bi-speedometer2"></i> ${speed(own)}</span>` : "";
  put(el.querySelector(".chips"), `${job.site ? siteBadge(job.site) : ""}${limit}`);
  put(el.querySelector(".stats"), esc(statsText(job)));
  put(el.querySelector(".actions"), actions(job));
  put(el.querySelector(".way"), exit(job));
  drawBar(el.querySelector(".progress"), job);
  drawFoot(job);
  goOn(); // (its wait, if it's in one)
  return el;
}
