// Client-side state, kept in sync by the SSE stream (see main.js).

import { esc } from "./util.js";

export const state = {
  version: "",
  jobs: new Map(), // id -> job
  queue: { paused: false, reason: null, running: 0, max_active: 2, speed_limit: null, previews: null },
  proxies: { default: "direct", profiles: [], colors: [], icons: [] },
  live: {}, // whether each profile works now, by its id, while that's wanted here (live.js)
  tools: [],
  cookies: [],
  auto: null, // what Auto goes by: {priority, exceptions} (auto.js)
  auto_defaults: null, // and as it is unless changed
  auth: { enabled: false, authenticated: true, user: null },
  trash: { count: 0, size: 0 }, // what's in the trash: how many things, how big
  ahead: 0, // ms: how far dl-ui's clock is ahead of this device's
};

const listeners = new Map(); // topic -> Set(fn)

/** Subscribe to "jobs" | "job" | "job_removed" | "order" | "queue" | "proxies" | "live" | "tools" | "auth" | "auto" | "trash";
 * or "added": downloads just added here, from the form. */
export function on(topic, fn) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(fn);
}

export function emit(topic, detail) {
  for (const fn of listeners.get(topic) || []) fn(detail);
}

/** A tool's options as its config files have them, for a download through a profile; as GLOBAL has them, for one
 * that isn't known yet (a round robin's). */
export const configured = (tool, proxy) => tool.defaults[proxy] ?? tool.defaults[""];

export const toolName = (id) => state.tools.find((t) => t.id === id)?.name || id;

export const profile = (id) =>
  state.proxies.profiles.find((p) => p.id === id) || { id, name: id, color: "gray", icon: "question-circle" };

/** A proxy profile, as it's shown: its icon in its color and its name (``within`` what they're put in, as markup). */
export const proxyBadge = (p, within = String) =>
  `<span class="badge proxy proxy-${esc(p.color)}" title="Proxy profile">${within(`<i class="bi bi-${esc(p.icon)}"></i> ${esc(p.name)}`)}</span>`;

// How many downloads (or lookups) may run at once: one by one up to 10, then in bigger steps up to the
// most (32).
const AT_ONCE = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 16, 20, 24, 32];

/** How many downloads run at once ("Any": as many as overall), or such a count (``icon``, ``counts``,
 * each said as ``said`` says): a button with the count, and a menu of counts under `header`, ``any``
 * first, where there's one (true: "Any"; or what it's called: "No limit"). Choices are buttons with
 * `data-count` ("" for ``any``). */
export function atOnce(value, header, any = false, { icon = "arrow-down-circle", counts: some = AT_ONCE, said = String } = {}) {
  const none = any === true ? "Any" : any;
  const counts = [...new Set([...some, value || 1])].sort((a, b) => a - b);
  const item = (n, text) => `<li><button type="button" class="dropdown-item${n === (value ?? "") ? " active" : ""}"
    data-count="${n}">${text}</button></li>`;
  return `<button type="button" class="btn btn-sm btn-outline-secondary dropdown-toggle" data-bs-toggle="dropdown"
      aria-expanded="false" title="${esc(header)}"><i class="bi bi-${icon}"></i> <span class="count">${value == null ? none || "Any" : said(value)}</span></button>
    <ul class="dropdown-menu dropdown-menu-end at-once-menu">
      <li><h6 class="dropdown-header">${esc(header)}</h6></li>${none ? item("", none) : ""}${counts.map((n) => item(n, said(n))).join("")}
    </ul>`;
}

/** A job as logs name it: its title, else its link (without the scheme and www.). Elsewhere, a job
 * without a title yet says so (UNTITLED): links are shown only in logs. */
export const jobTitle = (job) => job.title || job.url.replace(/^https?:\/\/(www\.)?/, "");
export const UNTITLED = "No title yet";

/** A tool's chip (``titled``: hovered, it says its name, where there may be no room for that; ``within``: as a site's). */
export const toolBadge = (id, titled = false, within = String) =>
  `<span class="badge rounded-pill tool tool-${esc(id)}"${titled ? ` title="${esc(toolName(id))}"` : ""}>${within(esc(toolName(id)))}</span>`;

/** A job's tool's chip as a button, its cog before the name, that opens the job's options and its log
 * (``data-action="options"``, its ``data-id``). */
export const toolButton = (job) => {
  const toolText = esc(toolName(job.tool));
  return `<button type="button" class="badge rounded-pill tool tool-${esc(job.tool)} job-tool" data-action="options"
    data-id="${esc(job.id)}" title="Options and log" aria-label="${toolText}: options and log" aria-haspopup="dialog"><i
    class="bi bi-gear" aria-hidden="true"></i>${toolText}</button>`;
};

/** Whether a chip's text is centered as a number's is, on a 3's middle (app.css): no small letter in
 * it, as in an address (127.0.0.1). */
export const numeric = (text) => !/\p{Ll}/u.test(text);

/** A site's chip (``within``: as a profile's). */
export const siteBadge = (site, within = String) =>
  `<span class="badge rounded-pill site${numeric(site) ? " number" : ""}">${within(esc(site))}</span>`;

/** A job as it has just come, with when (performance.now()'s clock): what it counts down goes on from there. */
export const came = (job) => Object.assign(job, { came: performance.now() });
/** The seconds left by now of what its browser waits for (its host's countdown, or its captcha's time): none
 * (null), where there's no such end. */
export const secondsLeft = ({ solve, came: at }) =>
  (solve?.left == null ? null : Math.max(0, solve.left - (performance.now() - at) / 1000));

/** A time of dl-ui's (ISO 8601), by this device's clock (ms): the one may be ahead of the other. */
export const here = (iso) => Date.parse(iso) - state.ahead;

export const ACTIVE = new Set(["queued", "running"]);
/** Whether a job's last run went through all of its files, though some failed, or its site no longer has them, or
 * its tool couldn't get at some of its link: completed, failed for those alone (no error of its own), or waiting to
 * try them again. */
export const endedWell = (job) => job.status === "completed" || (job.status === "failed" && !job.error)
  || (job.status === "queued" && Boolean(job.stats?.retry_files));

/** What of a job's link its tool couldn't get at (left_out, of its last run's stats or its listing), and why: "3 folders:
 * access denied", "Some posts: members only"; or just "1 post skipped" (why, its log says). */
export const leftOut = (parts) => (parts || []).map(({ what, count: n, why }, i) => {
  const which = `${n == null ? (i ? "some" : "Some") : n.toLocaleString()} ${what}${n === 1 ? "" : "s"}`;
  return why ? `${which}: ${why.replace(/^[A-Z](?=[a-z])/, (letter) => letter.toLowerCase())}` : `${which} skipped`;
}).join(", ");

/** Jobs in the queue's order, top first: new ones go on top, and only sorting moves them. */
export const sortedJobs = () => [...state.jobs.values()].sort((a, b) => a.position - b.position);
