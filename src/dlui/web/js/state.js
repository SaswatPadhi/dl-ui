// Client-side state, kept in sync by the SSE stream (see main.js).

export const state = {
  version: "",
  jobs: new Map(), // id -> job
  queue: { paused: false, reason: null, running: 0, slots: 0 },
  proxies: { default: "direct", profiles: [] },
  tools: [],
  cookies: [],
  connected: false,
  auth: { enabled: false, authenticated: true, user: null },
};

const listeners = new Map(); // topic -> Set(fn)

/** Subscribe to "jobs" | "job" | "queue" | "proxies" | "tools" | "conn". */
export function on(topic, fn) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(fn);
}

export function emit(topic, detail) {
  for (const fn of listeners.get(topic) || []) fn(detail);
}

export const toolName = (id) => state.tools.find((t) => t.id === id)?.name || id;

export function proxyName(id) {
  if (!id || id === "direct") return "Direct";
  return state.proxies.profiles.find((p) => p.id === id)?.name || id;
}

export const ACTIVE = new Set(["queued", "running"]);
const RANK = { running: 0, queued: 1 };

/** Running first, then queued (oldest first), then finished (newest first). */
export function sortedJobs() {
  return [...state.jobs.values()].sort((a, b) => {
    const ra = RANK[a.status] ?? 2, rb = RANK[b.status] ?? 2;
    if (ra !== rb) return ra - rb;
    if (ra < 2) return (b.priority - a.priority) || a.created_at.localeCompare(b.created_at);
    return (b.finished_at || b.created_at).localeCompare(a.finished_at || a.created_at);
  });
}
