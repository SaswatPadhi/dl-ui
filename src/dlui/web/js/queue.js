// The queue: a tab for each proxy profile with downloads, with its speed; in its panel, how many it has, what
// acts on all of them, and a card for each (card.js), kept in sync with SSE events. No pagination. A tap on a
// card's buttons soon after one on them, which changed them, is a double tap's second: it doesn't land on
// the button that took the first one's place (Remove, where Cancel was). A card's eye hides the job from
// the queue (it goes on as it was), on every device: the eye above (in the navbar, per browser) shows
// hidden ones again, their eyes shut, as it's open. A tap on a card's status bar opens its log; elsewhere
// on it, its files or its folder.

import { ask } from "./ask.js";
import { still } from "./back.js";
import {
  BUTTONS, STATUS, changed, drop, lightning, lineUp, nodes, put, render, stuck, takeOver, tick,
} from "./card.js";
import { openDownloads } from "./downloads.js";
import { openInspect } from "./inspect.js";
import { openFiles } from "./jobfiles.js";
import { openOptions } from "./jobsheet.js";
import { openLog } from "./log.js";
import { openReview } from "./review.js";
import { needsYou, openSolve } from "./solve.js";
import { swipes } from "./swipe.js";
import {
  ACTIVE, came, emit, on, profile, proxyBadge, sortedJobs, state, toolName, UNTITLED,
} from "./state.js";
import {
  $, api, bytes, compact, copyText, esc, hold, storage, toast,
} from "./util.js";

const list = $("#jobs");
const holding = hold(list); // (a card pressed stays where it is till it's had its click)
// A card swiped presses a button of its own (before the click listener below: the click a swipe may make isn't a tap)
swipes(list, (btn) => act(btn, false), () => holding.free());
let showHidden = storage.get("dlui.queue.showHidden", false); // hidden jobs shown too (the eye above, open)
/** Whether a job is in the queue: in its profile's tab. */
const inQueue = (job) => showHidden || !job.hidden;
const filter = $("#queue-filter"); // for the downloads of every tab, kept in this browser
filter.value = storage.get("dlui.queue.filter", "");
let sought = filter.value.trim().toLowerCase();
/** Whether a job has what's in the filter in its name, its link or its tool's name. */
const found = (job) => !sought
  || [job.title, job.url, toolName(job.tool)].some((text) => text?.toLowerCase().includes(sought));
let open = null; // the profile whose tab is open (none while there are no tabs)
/** Whether a job's card is in the open tab's panel. */
const inTab = (job) => job.proxy === open && inQueue(job) && found(job);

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
 * shows the icon or the word). Those their host holds (purple: a captcha, a host's limit or wait, MEGA's quota,
 * its page, a stuck browser) are counted together, as stuck, whatever their status. */
const WORDS = { stuck: "stuck", running: "running", queued: "queued", paused: "paused", completed: "done", failed: "failed", cancelled: "cancelled" };
const STUCK = ["bi-exclamation-diamond-fill", "text-host"];
function countsHtml(jobs) {
  const counts = {};
  for (const job of jobs) {
    const status = lightning(job) ? "paused" : stuck(job) ? "stuck" : job.status;
    counts[status] = (counts[status] || 0) + 1;
  }
  return Object.entries(WORDS).filter(([status]) => counts[status]).map(([status, word]) => {
    const [icon, color] = status === "stuck" ? STUCK : STATUS[status];
    const n = counts[status];
    return `<span class="count ${status === "paused" ? "text-gold" : color}" title="${n} ${word}"><i class="bi ${icon} ${color}"
      aria-hidden="true"></i><span class="n">${n}</span><span class="word"> ${word}</span></span>`;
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
  const unfound = sought && shown.length > 0;
  $("#empty").classList.toggle("d-none", mine.length > 0);
  $("#empty > .bi").className = `bi bi-${unfound ? "search" : "inbox"} fs-3 d-block mb-1`;
  // (all hidden: how many, the eye above says)
  $("#empty-text").textContent = unfound ? "No downloads match"
    : jobs.length ? "No downloads to show" : "Nothing here yet. Paste a link to get started.";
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
}).observe($(".queue-head"));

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

/** While downloads run, their speed together, and the free space in /downloads, each after its icon; and each
 * profile's speed, in its tab. */
function renderTotals() {
  const { free } = state.queue;
  const jobs = [...state.jobs.values()], rate = pace(jobs);
  const shown = (icon, label, text) => `<span title="${label}"><i class="bi ${icon}" role="img" aria-label="${label}"></i> ${text}</span>`;
  put($("#queue-totals"), [
    rate > 0 && shown("bi-arrow-down", "Overall speed", `${bytes(rate)}/s`), // (none while they start)
    free != null && shown("bi-hdd", "Free space", `${bytes(free)} free`),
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

/** What a profile's tab says: the profile, and under it how fast its downloads (``jobs``) come, "Idle" while none
 * runs; and that one needs the user, for its captcha, or to take its browser over. */
function tabHtml(id, jobs) {
  const speed = jobs.some((job) => job.status === "running")
    ? `<i class="bi bi-arrow-down" role="img" aria-label="Speed"></i> ${bytes(pace(jobs))}/s` : "Idle";
  const asks = jobs.some((job) => inQueue(job) && needsYou(job))
    ? ' <i class="bi bi-puzzle-fill text-host ms-1" role="img" aria-label="Captcha needed" title="Captcha needed"></i>' : "";
  const takes = jobs.some((job) => inQueue(job) && takeOver(job))
    ? ' <i class="bi bi-hand-index-thumb-fill text-host ms-1" role="img" aria-label="Stuck: take over" title="Stuck: take over"></i>' : "";
  return `${proxyBadge(profile(id))}<span class="pace">${speed}${asks}${takes}</span>`;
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
    const its = jobs.filter((job) => job.proxy === id);
    put(tab, tabHtml(id, its));
    tab.classList.toggle("unfound", sought !== "" && !its.some((job) => inQueue(job) && found(job)));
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
    ${folders.map((f) => `<code>${esc(f)}</code>`).join(" or ")}, so Docker created ${many ? "anonymous volumes" : "an anonymous volume"}
    there: <code>docker volume prune</code> deletes ${many ? "them" : "it"} once the container is removed. Mount
    ${many ? "folders or named volumes" : "a folder or a named volume"} there to keep ${many ? "their" : "its"} contents.`;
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
  if (what & ORDER) holding.later(reorder); // (the header too)
  else if (what & HEADER) renderHeader(); // (the totals too)
  else if (what & TOTALS) renderTotals();
}

let folders = 0; // how many times one was asked for

/** Open a job's folder in the download folder's window: but not once another's asked for, or anything's open. */
async function openFolder(id) {
  const mine = ++folders, here = still();
  const { path: folder } = await api(`/jobs/${id}/folder`);
  if (mine === folders && here()) openDownloads({ id, folder });
}

/** Open what tapping a card opens, but on its status bar (pick()): its file picker, or its folder; or nothing. */
function openCard(card) {
  const { id, open } = card.dataset;
  if (open === "files") openFiles(id);
  else if (open === "folder") openFolder(id).catch((e) => toast(e));
}

const tapped = new WeakMap(); // a card's buttons (those of one of BUTTONS' places) -> when they were last tapped, and which
const SETTLE = 600; // ms: a tap this soon after one on them is a double tap's second, if they changed since or it's the same

list.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-action]");
  if (!btn) {
    if (ev.target.closest("button, a, input, select, textarea, .dropdown-menu")) return;
    if (window.getSelection?.()?.toString()) return;
    const card = ev.target.closest(".job");
    if (ev.target.closest(".foot")) openLog(card.dataset.id);
    else if (card) openCard(card);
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
  await act(btn, ev.detail === 0);
});

/** Do what a card's button does, as a tap on it would; ``keyed``, as a key's click (the next card's eye
 * takes the focus from a hidden one's). False where it didn't happen: a removal not confirmed after all, or
 * an error (toasted). */
async function act(btn, keyed) {
  const { action, id, tool, proxy } = btn.dataset;
  try {
    if (["cancel", "pause", "resume", "next"].includes(action)) await api(`/jobs/${id}/${action}`, { method: "POST" });
    if (action === "solve") await openSolve(id);
    else if (action === "inspect") openInspect(id);
    else if (action === "take") openInspect(id, true);
    else if (action === "review") await openReview(id);
    else if (action === "copy") await copyText(btn, state.jobs.get(id)?.url);
    else if (action === "hide") await hide(state.jobs.get(id), keyed);
    else if (action === "retry") {
      await api(`/jobs/${id}/retry`, { method: "POST", body: { tool: tool || null, proxy: proxy || null } });
    } else if (action === "remove") {
      if (!await mayRemove([state.jobs.get(id)])) return false;
      await api(`/jobs/${id}`, { method: "DELETE" });
    }
    else if (action === "folder") await openFolder(id);
    else if (action === "options") openOptions(id);
  } catch (e) {
    toast(e);
    return false;
  }
  return true;
}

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

/** Show the downloads that have what's in the filter now. */
function sift() {
  storage.set("dlui.queue.filter", filter.value);
  sought = filter.value.trim().toLowerCase();
  soon(ORDER);
}
filter.addEventListener("input", sift);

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
    api(`/jobs/${what}`, { method: "POST", body: { ids } }).catch((e) => toast(e));
  });
}

$("#clear-btn").addEventListener("click", async () => {
  const done = [...state.jobs.values()].filter((job) => inTab(job) && clears(job));
  if (!done.length || !await mayRemove(done)) return;
  api("/jobs/clear", { method: "POST", body: { ids: done.map((job) => job.id) } }).catch((e) => toast(e));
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
  const who = jobs.length === 1 ? "It" : watched.length === 1 ? named(watched[0]) : `${watched.length} of them`;
  return ask(`Remove ${what} from the list? ${who} will stop checking for new files. ${jobs.length === 1 ? "Its" : "Their"} files are kept.`,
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
  saved: { desc: "Recently saved (unfinished first)", asc: "Saved earliest (unfinished last)" },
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
  api("/jobs/sort", { method: "POST", body: { by, order, proxy: open } }).catch((e) => toast(e));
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
  // A new job: on top, in its tab; one hidden: out of the list; one retried through another profile: in its tab;
  // one whose name's known now, say: in the list if it's what's filtered for
  if (!prev || prev.hidden !== job.hidden || prev.proxy !== job.proxy || found(prev) !== found(job)) soon(ORDER);
  else if (prev.status !== job.status || lightning(prev) !== lightning(job) || needsYou(prev) !== needsYou(job)
    || stuck(prev) !== stuck(job) || takeOver(prev) !== takeOver(job)) soon(HEADER); // it stays where it is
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
on("added", (jobs) => { // (seen at once: the tab of one of them, unless one's open; the filter emptied, if it hides any)
  if (!jobs.some((job) => job.proxy === open)) openTab(jobs[0].proxy);
  if (jobs.every(found)) return;
  filter.value = "";
  sift();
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
