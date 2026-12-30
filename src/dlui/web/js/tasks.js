// Running tasks: downloads, and what dl-ui does in the background, as a tree: each proxy profile it goes
// through, each site (and its downloads' tools), each kind of work (its downloads, file lists, file sizes,
// thumbnails, previews, hashing, titles), then each task (whose it is, and how long it has run, or that it
// waits its turn), and how many more wait to start. The server's own work comes first, as if through a
// profile of its own: the Downloads folder's (its files no job lists), and all files compared with each
// other. Any of it stops, at any level (a download pauses, keeping what it has), but what can't be: what's
// stopped is done again when it's needed. Live while open (every second); what's folded, and what has
// focus, stays so as it changes; all of it folds, or unfolds, at once. An eye for each kind of work hides
// it, or shows it again (remembered), as the file picker's do its files.

import { drawMachine } from "./machine.js";
import { on, profile, proxyBadge, siteBadge, state, toolBadge, toolName, UNTITLED } from "./state.js";
import { $, api, byName, compact, duration, esc, hold, storage, toast } from "./util.js";

const modalEl = $("#tasks-modal");
const tree = $("#tasks-tree");
const holding = hold(tree);
const folds = $("#tasks-folds");
// Each kind of work, in their order: its name and its icon; and whether its tasks are each a file's (they say
// which), rather than a download's
const KINDS = {
  download: ["Downloads", "download"],
  files: ["File lists", "list-ul"],
  sizes: ["File sizes", "rulers"],
  pictures: ["Thumbnails", "image", true],
  clips: ["Previews", "film", true],
  hashing: ["Hashing", "fingerprint", true],
  comparing: ["Comparing", "intersect"],
  title: ["Titles", "type"],
};
// Whether each is shown
const show = Object.fromEntries(Object.keys(KINDS).map((kind) => [kind, storage.get(`dlui.tasks.show-${kind}`, true)]));
const shows = ({ kind }) => show[kind] ?? true;
// The server's own work, as the server names it: its profile, and what it's on, as jobs
const SERVER = ":server";
const OWN = { downloads: "Downloads/", duplicates: "Duplicates" };
/** Words (as markup) that end in a small "…" where their line has no room for them all. */
const cut = (html) => `<span class="cut"><span>${html}</span></span>`;
/** A profile, as it's shown, or the server. */
const chipOf = (id) => (id === SERVER
  ? '<span class="badge proxy server"><i class="bi bi-hdd-rack" aria-hidden="true"></i> Server</span>' : proxyBadge(profile(id), cut));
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

/** How much there is of something, as markup: "5 jobs · 10 running · 12 waiting". On a phone, a symbol for each
 * word, and a space for each dot. */
function line({ jobs = 0, running, waiting }) {
  const count = (n, word, icon) => n && `<i class="bi bi-${icon} d-sm-none me-1" role="img" aria-label="${word}"></i>${n.toLocaleString()}<span
    class="d-none d-sm-inline"> ${word}</span>`;
  const work = jobs && `<span class="task-jobs-count">${count(jobs, jobs === 1 ? "job" : "jobs", "box-arrow-in-down")}</span>`;
  return [work, count(running, "running", "play-circle"), count(waiting, "waiting", "hourglass-split")]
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
      <div class="task-hosts"></div>
    </details>${stopButton("")}`);
}

function updateProfile(el, group) {
  draw(el.querySelector(".task-name"), chipOf(group.profile));
  const all = group.part ? "all shown" : "all"; // (what's hidden goes on)
  el.classList.toggle("part", group.part);
  label(el, group.profile === SERVER ? `Stop ${all} server tasks` : `Stop ${all} via “${profile(group.profile).name}”`);
  const groups = group.hosts.flatMap((host) => host.groups);
  stoppable(el, groups);
  draw(el.querySelector(".task-meta"), line({ jobs: group.hosts.reduce((n, host) => n + host.jobs, 0), ...counts(groups) }));
  reconcile(el.querySelector(".task-hosts"), group.hosts, (host) => host.key, makeHost, updateHost);
}

/** What a host's work is stopped by: its site's, of a profile's; or the server's own, by what it's on. */
const whose = ({ own, profile, site }) => (own ? { job: own } : { profile, site });

function makeHost(host) {
  return node("div", "task-host", { key: host.key, ...whose(host) }, `${details()}
      <summary class="task-row"><i class="bi bi-chevron-right chev" aria-hidden="true"></i>
        <span class="task-name fw-medium">${host.own ? cut(OWN[host.own]) : siteBadge(host.site, cut)}</span>${
          host.own ? "" : '<span class="task-tools"></span>'}
        <span class="task-meta"></span></summary>
      <div class="task-groups"></div>
    </details>${stopButton("")}`);
}

function updateHost(el, host) {
  const all = host.part ? "all shown" : "all";
  el.classList.toggle("part", host.part);
  label(el, host.own ? `Stop ${all} “${OWN[host.own]}” tasks` : `Stop ${all} tasks for “${host.site}”`);
  const tools = el.querySelector(":scope > details > summary > .task-tools");
  if (tools) draw(tools, host.tools.map((tool) => toolBadge(tool, true, cut)).join(""));
  stoppable(el, host.groups);
  draw(el.querySelector(".task-meta"), line({ jobs: host.jobs, ...counts(host.groups) }));
  reconcile(el.querySelector(".task-groups"), host.groups, (g) => g.kind, (g) => makeGroup(host, g), updateGroup);
}

function makeGroup(host, group) {
  const [name, icon] = KINDS[group.kind] || [group.kind, "gear"];
  const [what, how] = group.kind === "download" ? ["Pause", "pause-fill"] : ["Stop"];
  return node("div", "task-group", { key: group.kind, kind: group.kind, ...whose(host) }, `${details()}
      <summary class="task-row"><i class="bi bi-chevron-right chev" aria-hidden="true"></i>
        <i class="bi bi-${icon} kind" aria-hidden="true"></i><span class="task-name">${cut(esc(name))}</span>
        <span class="task-meta"></span></summary>
      <ul class="task-list"></ul>
    </details>${stopButton(`${what} all of its ${name.toLowerCase()}`, how)}`);
}

function updateGroup(el, group) {
  draw(el.querySelector(".task-meta"), line(counts([group])));
  stoppable(el, [group]);
  reconcile(el.querySelector(".task-list"), group.tasks, (t) => `${t.job}:${t.id}`, (t) => makeTask(group.kind, t), updateTask);
}

/** How far a task is, at the end of what it's on: never cut short. */
const FAR = / · (\d+%|Clip \d+)$/;

function makeTask(kind, task) {
  const part = (cls) => `<span class="${cls}">${cut("")}<span class="task-far"></span></span>`;
  return node("li", "task-item", { key: `${task.job}:${task.id}`, job: task.job, kind, task: task.id }, `<div class="task-row">
      <span class="task-state"></span>${part("task-name")}${part("task-of")}<span class="task-meta"></span>
    </div>${kind === "download" ? pauseButton() : stopButton("")}`);
}

/** What a task's line says, what tells it from the others first: a file, and the download it's of; or a download,
 * and what it's at, if there's more to say than its kind does (without its title again: "38%"). The server's own:
 * what it's on. */
function words({ kind, job }, { what }) {
  if (OWN[job]) return [what, ""];
  const title = state.jobs.get(job)?.title || UNTITLED;
  if (what === title) return [title, ""];
  if (what.startsWith(`${title} · `)) return [title, what.slice(title.length + 3)];
  return KINDS[kind]?.[2] ? [what, title] : [title, what];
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
  const said = words(el.dataset, task);
  if (el.dataset.kind !== "download") label(el, `Stop “${said[0]}”`);
  for (const [i, part] of [".task-name", ".task-of"].entries()) {
    const at = el.querySelector(part);
    const far = FAR.exec(said[i])?.[0] ?? "";
    put(at.querySelector(".cut > span"), said[i].slice(0, said[i].length - far.length));
    put(at.querySelector(".task-far"), far);
    at.title = said[i];
    at.classList.toggle("untitled", said[i] === UNTITLED);
  }
  put(el.querySelector(".task-meta"), running ? duration((Date.now() - Date.parse(task.began)) / 1000) : "waiting");
}

/** The tasks whose eyes are open, as the window has them: by profile, by site (the server's own: by what it's on),
 * then by kind, all of its jobs' together, those under way first (``part``: some of what one has is hidden); a site's
 * with the tools of its jobs that have some shown, by their names. */
function seen() {
  const order = Object.keys(KINDS);
  const when = (task) => task.began ?? "~"; // (after any time)
  return last.map(({ profile, jobs }) => {
    const hosts = new Map();
    for (const { id, site, groups } of jobs) {
      const own = OWN[id] ? id : null;
      const key = own ?? site;
      if (!hosts.has(key)) hosts.set(key, { key, own, profile, site, jobs: 0, part: false, tools: new Set(), groups: [] });
      const host = hosts.get(key);
      const some = groups.filter(shows);
      host.part ||= some.length < groups.length;
      host.jobs += !own && some.length > 0;
      const tool = !own && some.length > 0 && state.jobs.get(id)?.tool;
      if (tool) host.tools.add(tool);
      for (const { kind, tasks, waiting } of some) {
        let group = host.groups.find((g) => g.kind === kind);
        if (!group) host.groups.push(group = { kind, tasks: [], waiting: 0 });
        group.tasks.push(...tasks.map((task) => ({ ...task, job: id })));
        group.waiting += waiting;
      }
    }
    const its = [...hosts.values()];
    for (const host of its) host.tools = [...host.tools].sort((a, b) => byName(toolName(a), toolName(b)));
    for (const { groups } of its) {
      groups.sort((a, b) => order.indexOf(a.kind) - order.indexOf(b.kind));
      for (const { tasks } of groups) tasks.sort((a, b) => (when(a) < when(b) ? -1 : when(a) > when(b) ? 1 : 0));
    }
    return { profile, hosts: its.filter((host) => host.groups.length), part: its.some((host) => host.part) };
  }).filter(({ hosts }) => hosts.length);
}

function render() {
  const profiles = seen();
  reconcile(tree, profiles, (p) => p.profile, makeProfile, updateProfile);
  $("#tasks-empty").classList.toggle("d-none", last.length > 0);
  $("#tasks-none-shown").classList.toggle("d-none", !last.length || profiles.length > 0);
  for (const button of folds.children) button.disabled = !profiles.length;
  const jobs = last.flatMap((p) => p.jobs);
  const all = line({ jobs: jobs.filter((j) => !OWN[j.id]).length, ...counts(jobs.flatMap((j) => j.groups)) });
  draw($("#tasks-summary"), all && `· ${all}`);
  showEyes();
}

/** The eyes, one for each kind (one there are none of now too: it can be hidden before it comes): open while
 * its tasks are shown, shut while they're hidden, and how many there are; how many are shown, on the button
 * that opens the menu ("All 12 tasks", or "3 of 12 shown" and its eye shut while some are hidden); and the
 * one that opens them all again, greyed out while they are. */
function showEyes() {
  const many = (of) => { const { running, waiting } = counts(of); return running + waiting; };
  const groups = last.flatMap((p) => p.jobs).flatMap((j) => j.groups);
  const menu = $("#tasks-shown");
  const opened = menu.classList.contains("show");
  for (const eye of kinds.querySelectorAll("[data-kind]")) {
    const { kind } = eye.dataset;
    const n = many(groups.filter((g) => g.kind === kind));
    eye.setAttribute("aria-pressed", show[kind]);
    eye.firstElementChild.className = `bi bi-eye${show[kind] ? "" : "-slash"}`;
    eye.title = `${show[kind] ? "Hide" : "Show"} ${KINDS[kind][0].toLowerCase()}`;
    put(eye.lastElementChild, (n || "").toLocaleString());
  }
  const all = many(groups);
  const shown = many(groups.filter(shows));
  menu.disabled = !all && !opened;
  menu.firstElementChild.className = `bi bi-eye${shown < all ? "-slash" : ""}`;
  put(menu.lastElementChild, !all ? "All tasks" : shown < all ? `${shown.toLocaleString()} of ${all.toLocaleString()} shown`
    : all === 1 ? "1 task" : `All ${all.toLocaleString()} tasks`);
  $("#tasks-show-all").disabled = Object.values(show).every(Boolean);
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
kinds.innerHTML = Object.entries(KINDS).map(([kind, [name]]) => `<li><button type="button" class="dropdown-item files-eye"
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
  const machine = api("/machine").then((now) => open && mine === looks && drawMachine(now), () => {});
  try {
    const now = await api("/tasks");
    if (!open || mine !== looks) return;
    last = now;
    holding.later(render); // (what's pressed stays where it is till it's had its click)
    failing = false;
  } catch (e) {
    if (!open || mine !== looks) return;
    if (!failing && !e.unreachable) toast(e);
    failing = true;
  }
  await machine;
  if (open && mine === looks) timer = setTimeout(look, EVERY);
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
  const { profile = null, site = null, job = null, kind: its = null, task = null } = el.dataset;
  // (partly hidden: the kinds of its that are shown)
  const some = el.classList.contains("part") ? new Set([...el.querySelectorAll(".task-group")].map((g) => g.dataset.kind)) : [its];
  try {
    for (const kind of some) await api("/tasks/stop", { method: "POST", body: { profile, site, job, kind, task } });
    if (open) look(); // (at once)
  } catch (e) {
    clearTimeout(reset);
    el.classList.remove("stopping");
    button.disabled = false;
    toast(e);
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
  drawMachine(); // (not known yet)
  showEyes();
  look();
});

modalEl.addEventListener("hidden.bs.modal", () => {
  open = false;
  clearTimeout(timer);
});
