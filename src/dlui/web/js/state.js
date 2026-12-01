// Client-side state, kept in sync by the SSE stream (see main.js).

import { esc } from "./util.js";

export const state = {
  version: "",
  jobs: new Map(), // id -> job
  queue: { paused: false, reason: null, running: 0, max_active: 2, speed_limit: null },
  proxies: { default: "direct", profiles: [], colors: [], icons: [] },
  tools: [],
  cookies: [],
  agents: [], // browsers that downloads can present themselves as
  auth: { enabled: false, authenticated: true, user: null },
};

const listeners = new Map(); // topic -> Set(fn)

/** Subscribe to "jobs" | "job" | "queue" | "proxies" | "tools" | "auth". */
export function on(topic, fn) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(fn);
}

export function emit(topic, detail) {
  for (const fn of listeners.get(topic) || []) fn(detail);
}

export const toolName = (id) => state.tools.find((t) => t.id === id)?.name || id;

export const profile = (id) =>
  state.proxies.profiles.find((p) => p.id === id) || { id, name: id, color: "gray", icon: "question-circle" };

/** A proxy profile's badge: its icon and name, white on its color. */
export const proxyBadge = (p) =>
  `<span class="badge proxy proxy-${esc(p.color)}" title="Proxy profile"><i class="bi bi-${esc(p.icon)}"></i> ${esc(p.name)}</span>`;

/** How many downloads run at once ("Any": as many as overall): a button with the count, and a
 * menu of counts under `header`. Choices are buttons with `data-count`. */
export function atOnce(value, header, any = false) {
  const counts = Array.from({ length: Math.max(10, value || 0) }, (_, i) => i + 1);
  const item = (n, text) => `<li><button type="button" class="dropdown-item${n === (value ?? "") ? " active" : ""}"
    data-count="${n}">${text}</button></li>`;
  return `<button type="button" class="btn btn-sm btn-outline-secondary dropdown-toggle" data-bs-toggle="dropdown"
      aria-expanded="false" title="${esc(header)}"><i class="bi bi-arrow-down-circle"></i> <span class="count">${value ?? "Any"}</span></button>
    <ul class="dropdown-menu dropdown-menu-end at-once-menu">
      <li><h6 class="dropdown-header">${esc(header)}</h6></li>${any ? item("", "Any") : ""}${counts.map((n) => item(n, n)).join("")}
    </ul>`;
}

/** A job's title, or its link until the title is known. */
export const jobTitle = (job) => job.title || job.url.replace(/^https?:\/\/(www\.)?/, "");

export const toolBadge = (id, text = toolName(id)) =>
  `<span class="badge rounded-pill tool tool-${esc(id)}">${esc(text)}</span>`;

export const ACTIVE = new Set(["queued", "running"]);
const RANK = { running: 0, queued: 1, paused: 2 };

/** Running, queued and paused jobs (oldest first), then finished ones (newest first). */
export function sortedJobs() {
  return [...state.jobs.values()].sort((a, b) => {
    const ra = RANK[a.status] ?? 3, rb = RANK[b.status] ?? 3;
    if (ra !== rb) return ra - rb;
    if (ra < 3) return a.created_at.localeCompare(b.created_at);
    return (b.finished_at || b.created_at).localeCompare(a.finished_at || a.created_at);
  });
}
