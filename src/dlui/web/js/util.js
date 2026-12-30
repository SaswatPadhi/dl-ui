// Small helpers shared by the UI modules.

const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

/** Escape text for safe use inside HTML (titles, errors, paths come from the web). */
export function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
}

export const $ = (sel) => document.querySelector(sel);

/** Whether two answers of the server's (or parts of them) say the same. */
export function same(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  const keys = Object.keys(b);
  return keys.length === Object.keys(a).length && keys.every((key) => same(a[key], b[key]));
}

/** What's thrown as dl-ui can't be reached (`unreachable`): the page's banner says so, over everything
 * (main.js: "dlui:unreachable"), so that no window has to. */
function unreachable(message, status) {
  document.dispatchEvent(new CustomEvent("dlui:unreachable"));
  return Object.assign(new Error(message), { unreachable: true, status });
}

/**
 * JSON API call. Throws Error(message) on HTTP errors (its `status` too), and where dl-ui can't be
 * reached (above). A 401 also dispatches "dlui:unauthorized" so the app can return to the sign-in
 * screen. `withHeaders`: the answer is {body, headers}. `since`: the ETag of the answer last taken;
 * while it's the same (304), the answer is {body: null, headers}. `signal`: an AbortController's,
 * which gives up on it.
 */
export async function api(path, { method = "GET", body, withHeaders = false, since = null, signal } = {}) {
  const init = { method, headers: {}, signal };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  if (since) init.headers["If-None-Match"] = since; // (304, as it was: null, with its headers)
  let res;
  try {
    res = await fetch("api" + path, init);
  } catch (e) {
    if (e.name === "AbortError") throw e;
    throw unreachable("Cannot reach the dl-ui server");
  }
  if (res.status === 401 && !path.startsWith("/auth/")) {
    document.dispatchEvent(new CustomEvent("dlui:unauthorized"));
  }
  if (res.status === 304 && since) return { body: null, headers: res.headers };
  if (!res.ok) {
    if ([502, 503, 504].includes(res.status) && !res.headers.get("content-type")?.includes("json")) {
      throw unreachable(`The dl-ui server is not responding (HTTP ${res.status})`, res.status); // (a reverse proxy's)
    }
    let message = `HTTP ${res.status}${res.statusText ? ` ${res.statusText}` : ""}`; // (HTTP/2's have no reason phrase)
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
      else if (Array.isArray(data.detail)) message = data.detail.map((d) => d.msg).join("; ");
    } catch { /* not JSON */ }
    throw Object.assign(new Error(message), { status: res.status });
  }
  const type = res.headers.get("content-type") || "";
  const data = res.status === 204 ? null : type.includes("json") ? await res.json() : await res.text();
  return withHeaders ? { body: data, headers: res.headers } : data;
}

// --- toasts ----------------------------------------------------------------------------------------------
// Only what the page doesn't show by itself: that something went wrong, or that what was done can be undone.
// One of each at a time, the last.

const toasts = $("#toasts");

/** Toasts are where they're seen and can be tapped: in the <dialog> that's open over the rest (a question
 * aside: it's gone once it's answered), else on the page; there again once it closes. */
function placeToasts() {
  const over = [...document.querySelectorAll("dialog[open]:not(.ask)")].at(-1) || document.body;
  if (toasts.parentElement !== over) over.append(toasts);
}
document.addEventListener("close", placeToasts, true); // (it doesn't bubble)

/** A toast, in place of the last one of its ``kind``, till it's tapped or for ``ms``. */
function say(kind, role, html, ms) {
  placeToasts();
  toasts.querySelector(`.${kind}`)?.remove();
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.setAttribute("role", role);
  el.innerHTML = html;
  toasts.prepend(el);
  const shown = new bootstrap.Toast(el, { delay: ms });
  el.addEventListener("click", () => shown.hide(), { once: true });
  el.addEventListener("hidden.bs.toast", () => {
    shown.dispose();
    el.remove();
  });
  shown.show();
  return el;
}

/** What went wrong: an error, or words (but that dl-ui can't be reached, while the banner says so). */
export function toast(wrong) {
  if (wrong.unreachable && !$("#offline-banner").classList.contains("d-none")) return;
  say("wrong", "alert", `<span class="toast-text">${esc(wrong.message ?? wrong)}</span>`, 8000);
}

/** What some files failed by ({name, error} of each), if any did: the first, and how many more. */
export function failures(failed) {
  if (!failed.length) return;
  const [{ name, error }] = failed;
  toast(`${name}: ${error}${failed.length > 1 ? ` · ${(failed.length - 1).toLocaleString()}\u00a0more\u00a0failed` : ""}`);
}

/** What was done (``what``: a few words, after its ``icon`` if it has one), undone by ``undo``. */
export function undoable(what, undo, icon = "") {
  say("undoable", "status", `${icon}<span class="toast-text" title="${esc(what)}">${esc(what)}</span>
    <button type="button" class="toast-undo" title="Undo" aria-label="Undo"><i class="bi bi-reply-fill" aria-hidden="true"></i></button>`, 5000)
    .querySelector("button").addEventListener("click", () => undo(), { once: true });
}

/** Files (``what``: one's name, or how many) went to the trash; ``undo`` puts them back. */
export const trashed = (what, undo) => undoable(what, undo,
  '<i class="bi bi-trash3" role="img" title="Moved to the trash" aria-label="Moved to the trash"></i>');

/** ``each(part, done)`` of ``all``, so many at a time, one after another: each answer comes soon, however
 * many there are in all (a reverse proxy waits a minute for one, say). */
export async function inParts(all, most, each) {
  for (let done = 0; done < all.length; done += most) await each(all.slice(done, done + most), done);
}

/** Whether a key moves what's chosen to the trash: Delete, or ⌘⌫ (a Mac's, as its Finder has it). */
export const deletes = (ev) => !ev.altKey && !ev.ctrlKey && !ev.shiftKey
  && ((ev.key === "Delete" && !ev.metaKey) || (ev.key === "Backspace" && ev.metaKey));

/** Copy text: with the Clipboard API where the page may use it (over HTTPS, or on localhost),
 * else the old way, from a hidden box put in `place` (in an open dialog, which keeps the focus
 * in itself). Whether it worked. */
async function toClipboard(text, place) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const box = document.createElement("textarea");
    box.value = text;
    box.readOnly = true;
    box.className = "position-fixed top-0 start-0 opacity-0";
    place.append(box);
    box.select();
    box.setSelectionRange(0, text.length); // iOS
    const done = document.execCommand("copy");
    box.remove();
    return done;
  }
}

const ticks = new WeakMap(); // a button that copied -> till when its icon is a tick: a timer

/** Copy ``text``, as ``btn`` does: its icon a tick for a moment. Whether it worked (else it's said). */
export async function copyText(btn, text) {
  if (!text) return false;
  if (!await toClipboard(text, btn.closest(".modal, dialog") || document.body)) {
    toast("Could not copy");
    return false;
  }
  btn.classList.add("copied");
  clearTimeout(ticks.get(btn));
  ticks.set(btn, setTimeout(() => btn.classList.remove("copied"), 1500));
  return true;
}

export const storage = {
  get(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      return raw === null ? fallback : JSON.parse(raw);
    } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage off, or full */ }
  },
  remove(key) {
    try { localStorage.removeItem(key); } catch { /* storage off */ }
  },
};

const UNITS = ["B", "KB", "MB", "GB", "TB"];
const SHORT = [["K", 1e3], ["M", 1e6], ["G", 1e9]];

/** A count, short enough for a badge: as it is up to 999; past that in thousands, millions or
 * billions, to a tenth under ten ("1.5 K", "13 K", "1.3 M"), a hair space before the unit. */
export function compact(n) {
  let text = String(n);
  for (const [unit, size] of SHORT) {
    if (n < size * 0.9995) break; // (999.5 of the one before is 1 of this one, rounded)
    const value = n / size;
    text = `${value < 9.95 ? Math.round(value * 10) / 10 : Math.round(value)}\u200a${unit}`;
  }
  return text;
}

export function bytes(n) {
  if (n == null || !isFinite(n)) return "";
  let i = 0;
  while (n >= 1024 && i < UNITS.length - 1) { n /= 1024; i++; }
  return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)}\u00a0${UNITS[i]}`; // never split across lines
}

/** A speed limit: "5 MB/s", "1.5 MB/s", "300 KB/s", "300 B/s" (one under a KB/s was "0 KB/s",
 * which, saved again, was none). */
export const speed = (rate) => (rate >= 1048576 ? `${+(rate / 1048576).toFixed(1)}\u00a0MB/s`
  : rate >= 1024 ? `${Math.round(rate / 1024)}\u00a0KB/s` : `${Math.round(rate)}\u00a0B/s`);

/** Bytes per second from a limit as the tools take it: "5M", "409.6K", "300". */
export function parseSpeed(text) {
  const match = /^(\d+(?:\.\d+)?)([KMG]?)$/i.exec(text || "");
  return match ? Math.round(match[1] * 1024 ** " KMG".indexOf(match[2].toUpperCase() || " ")) : null;
}

export function duration(seconds) {
  if (seconds == null || !isFinite(seconds)) return "";
  seconds = Math.max(0, Math.round(seconds));
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
  const mm = h ? String(m).padStart(2, "0") : String(m);
  return `${h ? h + ":" : ""}${mm}:${String(s).padStart(2, "0")}`;
}

/** An ETA: "3:33", "1:02:03"; a day or more, "2d 4h"; none past 99 days (no telling, then). */
export function eta(seconds) {
  if (seconds == null || !isFinite(seconds)) return "";
  if (seconds < 86400) return duration(seconds);
  const days = Math.floor(seconds / 86400), hours = Math.floor((seconds % 86400) / 3600);
  return days > 99 ? "" : `${days}d${hours ? ` ${hours}h` : ""}`;
}

// Intl's formatters, each made once: making one takes a tenth of a millisecond or so, and a
// gallery's thousands of files made one each (toLocaleDateString's), a third of a second a picker
const formats = new Map();

/** ``date`` as the device's locale writes it, with ``options`` (Intl.DateTimeFormat's). */
export function format(date, options) {
  const key = JSON.stringify(options);
  let formatter = formats.get(key);
  if (!formatter) formats.set(key, (formatter = new Intl.DateTimeFormat([], options)));
  return formatter.format(date);
}

const days = new Map(); // iso -> its day, as written: a folder's thousands of files, drawn again and again

/** A calendar date, e.g. "Nov 2, 2026" (date-only values aren't shifted by time zones). */
export function day(iso) {
  if (!iso) return "";
  let said = days.get(iso);
  if (said !== undefined) return said;
  const [y, m, d] = iso.split(/\D/).map(Number);
  // A day alone is that day anywhere; a time without its zone is UTC (as listed before 1.6)
  const zoned = /(?:Z|[+-]\d\d:?\d\d)$/i.test(iso) ? iso : `${iso}Z`;
  const date = iso.length === 10 ? new Date(y, m - 1, d) : new Date(zoned);
  said = format(date, { year: "numeric", month: "short", day: "numeric" });
  if (days.size >= 50000) days.clear();
  days.set(iso, said);
  return said;
}

/** A time, as "4:48 PM" today, else its day ("Dec 14"); ``timed``, the time of another day too
 * ("Dec 16, 12:15 AM"): one to come, such as when a job is retried, which may be after midnight. */
export function clock(iso, timed = false) {
  if (!iso) return "";
  const d = new Date(iso);
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  if (sameDay) return format(d, { hour: "numeric", minute: "2-digit" });
  return format(d, timed ? { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric" });
}

/** A log line's time, to the second ("14:01:31"), with its day on another day than ``since`` (today):
 * "Dec 1, 14:01:31". As written, if it isn't one. */
export function when(iso, since = new Date()) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const time = format(d, { hour: "numeric", minute: "2-digit", second: "2-digit" }); // (as the device tells time)
  const day = d.toDateString() === new Date(since).toDateString() ? "" : `${format(d, { month: "short", day: "numeric" })}, `;
  return day + time;
}

/** When, as a time if it's today ("4:19 PM"), else with its day ("Dec 12, 4:19 PM"; its year too, if it
 * isn't this one's): a download's, added (its card) or its files listed (its sheet). */
export function stamp(iso) {
  const at = new Date(iso);
  const today = new Date();
  const time = format(at, { hour: "numeric", minute: "2-digit" });
  if (at.toDateString() === today.toDateString()) return time;
  const year = at.getFullYear() === today.getFullYear() ? {} : { year: "numeric" };
  return `${format(at, { month: "short", day: "numeric", ...year })}, ${time}`;
}

/** Names in the order people read them ("2" before "10"): a collator made once, as localeCompare's
 * options made one each comparison. */
export const byName = new Intl.Collator(undefined, { numeric: true }).compare;

export function debounce(fn, ms) {
  let timer;
  return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), ms); };
}

/** A press (a mouse button, a finger) on ``el``, till the click it makes has come, or it's taken for a scroll:
 * meanwhile ``later(draw)`` waits, and the last of what waited is drawn after that click's own handlers (theirs, at
 * once). So what's pressed isn't moved from under it (a list sorted anew as more is known, say). ``free()`` ends
 * a press that makes no click (a swipe). */
export function hold(el) {
  let held = false, due = null;
  const free = () => {
    if (!held) return;
    held = false;
    const draw = due;
    due = null;
    if (draw) setTimeout(draw);
  };
  el.addEventListener("pointerdown", (ev) => { held ||= ev.button === 0; }, true); // (not a right click's menu)
  addEventListener("click", free, true);
  addEventListener("pointercancel", free, true);
  return { later(draw) { if (held) due = draw; else draw(); }, get held() { return held; }, free };
}
