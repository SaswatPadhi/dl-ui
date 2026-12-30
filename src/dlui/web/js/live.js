// Whether each proxy profile works now (POST /api/proxies/live): asked for every 5 s while Settings' Proxy
// profiles show, or the link box has the focus or links, or its menu of profiles is open, and the page is in view.
// Each answer is a dot beside its profile's chip there (green, red; gray till it comes, and again once the
// profile goes to another proxy), and in Settings its line: its exit's address, where that is, its network and
// how long it took, or why it doesn't work.

import { emit, on, state } from "./state.js";
import { $, api, esc } from "./util.js";

const EVERY = 5000; // ms between two asks, as the server keeps on asking for 15 s after each
let asking = null; // (a timer, while it's wanted)

/** Emoji flag for a two-letter country code, e.g. "DE". */
const flag = (code) => (/^[A-Z]{2}$/i.test(code || "")
  ? String.fromCodePoint(...[...code.toUpperCase()].map((c) => 0x1f1a5 + c.charCodeAt(0))) : "");

/** "320 ms", or "1.4 s". */
const took = (s) => (s < 1 ? `${Math.max(1, Math.round(s * 1000))} ms` : `${s.toFixed(1)} s`);

/** curl's words for why a profile doesn't work, without its proxy's address, which is right above them: "Failed
 * to connect after 3001 ms", whichever curl's ("to 10.0.0.1 port 1080 via 10.0.0.1", or "to example.com:443 over
 * proxy 10.0.0.1", left out). */
export function why(error) {
  return (error || "Failed").replace(/^curl: \(\d+\) /, "").replace(/^(Failed to connect) .*?(?= after \d+ ms)/, "$1")
    .replace(/: Could(?:n't| not) connect to server$/, "").replace(/^(Could not resolve proxy): \S+$/, "$1");
}

/** What a check found, in a few words: "Exit IP: 203.0.113.7 · 🇳🇱 Amsterdam, Netherlands · Example · 112 ms". */
export function found(r) {
  const where = [r.ip && `Exit IP: ${esc(r.ip)}`, r.place && `${flag(r.country_code)} ${esc(r.place)}`.trim(),
    r.org && esc(r.org), r.seconds != null && took(r.seconds)];
  return where.filter(Boolean).join(" · ");
}

/** A profile's dot: "up", "down", or "wait" till its first answer comes. */
const how = (id) => (state.live[id] ? (state.live[id].ok ? "up" : "down") : "wait");
export const dot = (id) => `<span class="live ${how(id)}" data-live="${esc(id)}" aria-hidden="true"></span>`;

/** A profile's line in Settings: what was found, or why it doesn't work (red); nothing till it's known. */
export function line(id) {
  const r = state.live[id];
  if (!r) return "";
  return r.ok ? `<span class="says">${found(r)}</span>` : `<span class="text-danger-emphasis">${esc(why(r.error))}</span>`;
}

/** Each profile's dot and line, wherever they're drawn, as they are now. */
function shown(id) {
  for (const el of document.querySelectorAll(`[data-live="${CSS.escape(id)}"]`)) el.className = `live ${how(id)}`;
  for (const el of document.querySelectorAll(`[data-live-line="${CSS.escape(id)}"]`)) el.innerHTML = line(id);
}

function wanted() {
  if (document.visibilityState !== "visible" || !state.auth.authenticated) return false;
  const settings = $("#settings-modal").classList.contains("show") && $("#tab-proxies").classList.contains("active");
  const box = $("#urls");
  return settings || document.activeElement === box || box.textContent.trim() !== ""
    || $("#proxy-menu").classList.contains("show");
}

async function ask() {
  try {
    for (const [id, r] of Object.entries(await api("/proxies/live", { method: "POST" }))) state.live[id] ??= r;
    for (const id of Object.keys(state.live)) shown(id);
  } catch {
    // (out of reach, say: the banner says so; the next ask, 5 s on)
  }
}

/** Asked for while it's wanted; once it isn't, nothing's known (the next time, a dot's gray till it is). */
function look() {
  if (wanted()) {
    if (!asking) {
      ask();
      asking = setInterval(ask, EVERY);
    }
  } else if (asking) {
    clearInterval(asking);
    asking = null;
    const known = Object.keys(state.live);
    state.live = {};
    for (const id of known) shown(id);
  }
}

on("live", ({ profile }) => shown(profile));
for (const name of ["visibilitychange", "focusin", "focusout", "input", "shown.bs.modal", "hidden.bs.modal",
  "shown.bs.tab", "shown.bs.dropdown", "hidden.bs.dropdown"]) document.addEventListener(name, () => setTimeout(look));
setInterval(look, 1000); // (and whatever else changes it: links pasted, the box cleared by a script)

/** An answer, as the server's event has it; one with none: its profile goes to another proxy now. */
export function heard(r) {
  if (!asking) return; // (one that comes as it's no longer wanted)
  if ("ok" in r) state.live[r.profile] = r;
  else delete state.live[r.profile];
  emit("live", r);
}
