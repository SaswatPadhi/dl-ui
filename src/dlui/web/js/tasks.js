// Running tasks: downloads, and what dl-ui does in the background, as a tree: each proxy profile it
// goes through, each job, each kind of work (its download, file list, file sizes, thumbnails,
// previews, hashing, title), then each task (how long it has run, or that it waits its turn), and
// how many more wait to start. The server's own work comes first, as if through a profile of its own:
// the Downloads folder's (its files no job lists), and all files compared with each other. Any of it
// stops, at any level (a download pauses, keeping what it has), but what can't be: what's stopped is
// done again when it's needed. Live while open (every second); what's folded, and what has focus,
// stays so as it changes; all of it folds, or unfolds, at once. An eye for each kind of work hides it,
// or shows it again (remembered), as the file picker's do its files.

import { numeric, on, profile, proxyBadge, state, UNTITLED } from "./state.js";
import { $, api, compact, duration, esc, storage, toast } from "./util.js";

const modalEl = $("#tasks-modal");
const tree = $("#tasks-tree");
const folds = $("#tasks-folds");
// Each kind of work: what a job's is called, its icon, and what all of them are (its eye)
const KINDS = {
  download: ["Download", "download", "Downloads"],
  files: ["File list", "list-ul", "File lists"],
  sizes: ["File sizes", "rulers", "File sizes"],
  pictures: ["Thumbnails", "image", "Thumbnails"],
  clips: ["Previews", "film", "Previews"],
  hashing: ["Hashing", "fingerprint", "Hashing"],
  comparing: ["Comparing", "intersect", "Comparing"],
  title: ["Title", "type", "Titles"],
};
// Whether each is shown
const show = Object.fromEntries(Object.keys(KINDS).map((kind) => [kind, storage.get(`dlui.tasks.show-${kind}`, true)]));
const shows = ({ kind }) => show[kind] ?? true;
// The server's own work, as the server names it: its profile, and what it's on, as jobs
const SERVER = ":server";
const OWN = { downloads: "Downloads/", duplicates: "Duplicates" };
/** The jobs, as they're counted: not the server's own work. */
const jobsOf = (jobs) => jobs.filter((j) => !OWN[j.id]);
/** A profile's chip, or the server's. */
const chipOf = (id) => (id === SERVER
  ? '<span class="badge proxy server"><i class="bi bi-hdd-rack" aria-hidden="true"></i> Server</span>' : proxyBadge(profile(id)));
const EVERY = 1000; // ms between looks
let timer = null;
let looks = 0; // the last look's number: an earlier one's answer, come late, is dropped
let open = false;
let failing = false; // (a failed look is said once, until one works again)
let folded = false; // whether what comes is folded: once all was, till all's unfolded (or it's opened anew)
let last = []; // the tasks as of the last look, those hidden too

/** How many tasks are under way or wait to start, on the navbar's button for them (short: "13 K"; the
 * button says how many exactly): as the server says, in the state it sends first, then as that
 * changes. */
on("tasks", () => {
  const badge = $("#tasks-count");
  const button = badge.closest("button");
  badge.textContent = compact(state.tasks);
  badge.classList.toggle("d-none", !state.tasks);
  button.title = state.tasks ? `Tasks (${state.tasks.toLocaleString()})` : "Tasks";
  button.setAttribute("aria-label", button.title);
});

/** How many are under way, and wait. */
function counts(groups) {
  let running = 0;
  let waiting = 0;
  for (const g of groups) {
    for (const t of g.tasks) t.began ? running++ : waiting++;
    waiting += g.waiting;
  }
  return { running, waiting };
}

/** How much there is of something, as markup: "5 jobs · 10 running · 12 waiting" (a job's, after its status:
 * "paused · 2 running"). On a phone, a symbol for each word, and a space for each dot. */
function line({ status = "", jobs = 0, running, waiting }) {
  const count = (n, word, icon) => n && `<i class="bi bi-${icon} d-sm-none me-1" role="img" aria-label="${word}"></i>${n.toLocaleString()}<span
    class="d-none d-sm-inline"> ${word}</span>`;
  const work = jobs && `<span class="task-jobs-count">${count(jobs, jobs === 1 ? "job" : "jobs", "box-arrow-in-down")}</span>`;
  return [esc(status), work, count(running, "running", "play-circle"), count(waiting, "waiting", "hourglass-split")]
    .filter(Boolean).join('<span class="task-dot"> · </span>');
}

const stopButton = (label, icon = "stop-fill") => `<button type="button" class="btn btn-sm task-stop"
  title="${esc(label)}" aria-label="${esc(label)}"><i class="bi bi-${icon}"></i></button>`;
/** A download's: stopped, it pauses (keeping what it has). */
const pauseButton = () => stopButton("Pause the download", "pause-fill");

/** Set ``el``'s text, if it changed (so that nothing is redrawn for nothing). */
function put(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

/** And its markup. */
function draw(el, html) {
  if (el.drawn !== html) el.innerHTML = el.drawn = html;
}

/** Make ``parent``'s children those of ``items``, in their order, by key: kept (folded or not, and
 * with their focus), made, or taken away. */
function reconcile(parent, items, key, make, update) {
  const had = new Map([...parent.children].map((el) => [el.dataset.key, el]));
  items.forEach((item, i) => {
    let el = had.get(key(item));
    if (el) had.delete(key(item));
    else el = make(item);
    update(el, item);
    if (parent.children[i] !== el) parent.insertBefore(el, parent.children[i] || null);
  });
  had.forEach((el) => el.remove());
}

const details = () => `<details${folded ? "" : " open"}>`;

function node(tag, cls, data, html) {
  const el = document.createElement(tag);
  el.className = `task-node ${cls}`;
  Object.assign(el.dataset, data);
  el.innerHTML = html;
  return el;
}

/** Set a stop button's label, if it changed (a job's title, found meanwhile, say). */
function label(el, text) {
  const stop = el.querySelector(":scope > .task-stop");
  if (stop.title !== text) {
    stop.title = text;
    stop.setAttribute("aria-label", text);
  }
}

/** Its stop button is there only while there's something of it that can be stopped: a task of ``groups``
 * (or one yet to start). */
function stoppable(el, groups) {
  el.querySelector(":scope > .task-stop").hidden = !groups.some((g) => g.waiting || g.tasks.some((t) => t.stops !== false));
}

function makeProfile(group) {
  return node("section", "task-profile", { key: group.profile, profile: group.profile }, `${details()}
      <summary class="task-row"><i class="bi bi-chevron-right chev" aria-hidden="true"></i>
        <span class="task-name"></span><span class="task-meta"></span></summary>
      <div class="task-jobs"></div>
    </details>${stopButton("")}`);
}

function updateProfile(el, group) {
  draw(el.querySelector(".task-name"), chipOf(group.profile));
  const all = group.part ? "all shown" : "all"; // (what's hidden goes on)
  el.classList.toggle("part", group.part);
  label(el, group.profile === SERVER ? `Stop ${all} of the server's` : `Stop ${all} via “${profile(group.profile).name}”`);
  const jobs = jobsOf(group.jobs).length;
  const groups = group.jobs.flatMap((j) => j.groups);
  stoppable(el, groups);
  draw(el.querySelector(".task-meta"), line({ jobs, ...counts(groups) }));
  reconcile(el.querySelector(".task-jobs"), group.jobs, (j) => j.id, makeJob, updateJob);
}

function makeJob(job) {
  return node("div", "task-job", { key: job.id, job: job.id }, `${details()}
      <summary class="task-row"><i class="bi bi-chevron-right chev" aria-hidden="true"></i>
        <span class="badge rounded-pill site"></span><span class="task-name fw-medium"></span>
        <span class="task-meta"></span></summary>
      <div class="task-groups"></div>
    </details>${stopButton("")}`);
}

function updateJob(el, job) {
  const known = state.jobs.get(job.id);
  const site = el.querySelector(".site");
  put(site, known?.site || "");
  site.classList.toggle("d-none", !known?.site);
  site.classList.toggle("number", numeric(known?.site || ""));
  const title = OWN[job.id] ?? (known ? known.title || UNTITLED : job.id);
  put(el.querySelector(".task-name"), title);
  el.querySelector(".task-name").classList.toggle("untitled", Boolean(known && !known.title));
  const all = job.part ? "all shown" : "all";
  el.classList.toggle("part", job.part);
  label(el, OWN[job.id] || known?.title ? `Stop ${all} of “${title}”` : `Stop ${all} of this job's work`);
  stoppable(el, job.groups);
  const status = known && !["queued", "running"].includes(known.status) ? known.status : ""; // (its download says)
  draw(el.querySelector(".task-meta"), line({ status, ...counts(job.groups) }));
  reconcile(el.querySelector(".task-groups"), job.groups, (g) => `${job.id}:${g.kind}`,
    (g) => makeGroup(job, g), updateGroup);
}

function makeGroup(job, group) {
  const [name, icon] = KINDS[group.kind] || [group.kind, "gear"];
  return node("div", "task-group", { key: `${job.id}:${group.kind}`, job: job.id, kind: group.kind }, `${details()}
      <summary class="task-row"><i class="bi bi-chevron-right chev" aria-hidden="true"></i>
        <i class="bi bi-${icon} kind" aria-hidden="true"></i><span class="task-name">${esc(name)}</span>
        <span class="task-meta"></span></summary>
      <ul class="task-list"></ul>
    </details>${group.kind === "download" ? pauseButton() : stopButton(`Stop all of its ${name.toLowerCase()}`)}`);
}

function updateGroup(el, group) {
  draw(el.querySelector(".task-meta"), line(counts([group])));
  stoppable(el, [group]);
  const { job, kind } = el.dataset;
  reconcile(el.querySelector(".task-list"), group.tasks, (t) => t.id, (t) => makeTask(job, kind, t), updateTask);
}

function makeTask(job, kind, task) {
  return node("li", "task-item", { key: task.id, job, kind, task: task.id }, `<div class="task-row">
      <span class="task-state"></span><span class="task-name"></span><span class="task-meta"></span>
    </div>${kind === "download" ? pauseButton() : stopButton(`Stop “${task.what}”`)}`);
}

function updateTask(el, task) {
  const running = Boolean(task.began);
  const state_ = el.querySelector(".task-state");
  if (state_.dataset.running !== String(running)) { // (a spinner, made again, would start over)
    state_.dataset.running = running;
    state_.innerHTML = running ? `<span class="spinner-border text-primary" aria-hidden="true"></span>`
      : `<i class="bi bi-hourglass-split" aria-hidden="true"></i>`;
  }
  el.querySelector(":scope > .task-stop").hidden = task.stops === false;
  put(el.querySelector(".task-name"), task.what);
  el.querySelector(".task-name").title = task.what;
  put(el.querySelector(".task-meta"), running ? duration((Date.now() - Date.parse(task.began)) / 1000) : "waiting");
}

/** The tasks whose eyes are open: their jobs and profiles (``part``: some of what one has is hidden). */
function seen() {
  return last.map(({ profile, jobs }) => {
    const its = jobs.map(({ id, groups }) => {
      const some = groups.filter(shows);
      return { id, groups: some, part: some.length < groups.length };
    });
    return { profile, jobs: its.filter((job) => job.groups.length), part: its.some((job) => job.part) };
  }).filter(({ jobs }) => jobs.length);
}

function render() {
  const profiles = seen();
  reconcile(tree, profiles, (p) => p.profile, makeProfile, updateProfile);
  $("#tasks-empty").classList.toggle("d-none", last.length > 0);
  $("#tasks-none-shown").classList.toggle("d-none", !last.length || profiles.length > 0);
  for (const button of folds.children) button.disabled = !profiles.length;
  const jobs = last.flatMap((p) => p.jobs);
  const all = line({ jobs: jobsOf(jobs).length, ...counts(jobs.flatMap((j) => j.groups)) });
  draw($("#tasks-summary"), all && `· ${all}`);
  showEyes();
}

/** The eyes, one for each kind there are tasks of (those there were stay while the menu's open, so that
 * nothing moves under a finger): open while they're shown, shut while they're hidden, and how many there
 * are; how many are shown, on the button that opens the menu ("All 12 tasks", or "3 of 12 shown" and its
 * eye shut while some are hidden); and the one that shows them all again, greyed out while they are. */
function showEyes() {
  const many = (of) => { const { running, waiting } = counts(of); return running + waiting; };
  const groups = last.flatMap((p) => p.jobs).flatMap((j) => j.groups);
  const menu = $("#tasks-shown");
  const opened = menu.classList.contains("show");
  for (const eye of kinds.querySelectorAll("[data-kind]")) {
    const { kind } = eye.dataset;
    const n = many(groups.filter((g) => g.kind === kind));
    eye.parentElement.hidden = !n && (!opened || eye.parentElement.hidden);
    eye.setAttribute("aria-pressed", show[kind]);
    eye.firstElementChild.className = `bi bi-eye${show[kind] ? "" : "-slash"}`;
    eye.title = `${show[kind] ? "Hide" : "Show"} ${KINDS[kind][2].toLowerCase()}`;
    put(eye.lastElementChild, (n || "").toLocaleString());
  }
  const all = many(groups);
  const shown = many(groups.filter(shows));
  menu.disabled = !all && !opened;
  menu.firstElementChild.className = `bi bi-eye${shown < all ? "-slash" : ""}`;
  put(menu.lastElementChild, !all ? "All tasks" : shown < all ? `${shown.toLocaleString()} of ${all.toLocaleString()} shown`
    : all === 1 ? "1 task" : `All ${all.toLocaleString()} tasks`);
  $("#tasks-show-all").disabled = shown === all;
}

/** Show the tasks of some kinds, or hide them. */
function setShown(some, on) {
  for (const kind of some) {
    show[kind] = on;
    storage.set(`dlui.tasks.show-${kind}`, on);
  }
  render();
}

const kinds = $("#tasks-kinds");
kinds.innerHTML = Object.entries(KINDS).map(([kind, [, , name]]) => `<li><button type="button" class="dropdown-item files-eye"
  data-kind="${kind}"><i class="bi"></i> ${name} <span></span></button></li>`).join("");
kinds.addEventListener("click", (ev) => {
  const kind = ev.target.closest("[data-kind]")?.dataset.kind;
  if (kind) setShown([kind], !show[kind]);
});
for (const button of [$("#tasks-show-all"), $("#tasks-none-shown [data-show-all]")]) {
  button.addEventListener("click", () => setShown(Object.keys(KINDS), true));
}
modalEl.addEventListener("hidden.bs.dropdown", showEyes);

async function look() {
  clearTimeout(timer);
  const mine = ++looks;
  try {
    const now = await api("/tasks");
    if (!open || mine !== looks) return;
    last = now;
    render();
    failing = false;
  } catch (e) {
    if (!open || mine !== looks) return;
    if (!failing && !e.unreachable) toast(e.message);
    failing = true;
  }
  timer = setTimeout(look, EVERY);
}

tree.addEventListener("click", async (ev) => {
  const button = ev.target.closest(".task-stop");
  if (!button) return;
  const el = button.closest(".task-node");
  el.classList.add("stopping");
  button.disabled = true;
  const reset = setTimeout(() => { // (one that goes on, or starts again: that can be stopped again)
    el.classList.remove("stopping");
    button.disabled = false;
  }, 4000);
  const { profile = null, job = null, kind: its = null, task = null } = el.dataset;
  // (partly hidden: the kinds of its that are shown)
  const some = el.classList.contains("part") ? new Set([...el.querySelectorAll(".task-group")].map((g) => g.dataset.kind)) : [its];
  try {
    for (const kind of some) await api("/tasks/stop", { method: "POST", body: { profile, job, kind, task } });
    if (open) look(); // (at once)
  } catch (e) {
    clearTimeout(reset);
    el.classList.remove("stopping");
    button.disabled = false;
    toast(e.message);
  }
});

// Collapse all, Expand all: what's there, at every level, and what comes from then on
folds.addEventListener("click", (ev) => {
  const button = ev.target.closest("[data-fold]");
  if (!button) return;
  folded = button.dataset.fold === "all";
  for (const el of tree.querySelectorAll("details")) el.open = !folded;
});

modalEl.addEventListener("show.bs.modal", () => {
  open = true;
  folded = failing = false;
  tree.textContent = "";
  last = [];
  for (const none of ["#tasks-empty", "#tasks-none-shown"]) $(none).classList.add("d-none");
  draw($("#tasks-summary"), "");
  showEyes();
  look();
});

modalEl.addEventListener("hidden.bs.modal", () => {
  open = false;
  clearTimeout(timer);
});
