// The add form: links, a proxy profile, a browser and cookies; which tools take the links, each its chip
// and how many. A link goes to the tool Auto picks for it, or to its own: the button beside it, in the
// box's margin (linkbox.js), in its tool's color, opens its sheet (linksheet.js), for a tool and options
// of its own, until it's queued. Queue starts them as their turn comes; Add paused waits, for their files
// and options to be chosen from their cards first. Choices are remembered in localStorage, and so is the
// box as it's left (its links' own too, but their secrets), till its links are queued or this device signs
// out. Each tool's options, as new downloads get them, are set in Settings (toolDefaults, setOption); a
// download's own are its own.
// Links are found in what's pasted: one or more on a line, or amid words ("Watch this:
// https://…!"), several pasted on a line each put on a line of its own; lines without one stay in the
// box as the links are queued. A link needn't have its scheme ("example.com/page": links.js).

import { linkBox } from "./linkbox.js";
import { hasLink, LINK, SCHEMES, withScheme } from "./links.js";
import { dot } from "./live.js";
import { openLink, settle } from "./linksheet.js";
import { inSettings, optionControls } from "./options.js";
import { ACTIVE, emit, on, profile, proxyBadge, state, toolBadge, toolName } from "./state.js";
import { $, api, byName, debounce, esc, storage, toast } from "./util.js";

const KEY = "dlui.form.v1";
const BOX = "dlui.links.v1"; // the box as it was left: {lines, own: its links' (but their secrets)}
const saved = storage.get(KEY, {});
const values = {}; // tool id -> { option key -> value }: new downloads' (Settings')
const picks = new Map(); // link -> the tool Auto picks for it, as the server says (those in the box)
const known = new Map(); // and what else it says of it: its key (of every link to the same thing), and the
// downloads that have it already (jobs: their ids)
const twice = new WeakMap(); // a row of the box -> why a link in it is left out: "queued", or "repeated"
// link -> {tool, options}: its own, from its sheet; tool: null for Auto's pick; options: by tool id, those
// that aren't as Settings has them (one tool's), or null
const own = new Map();
let stale = false; // Auto's choices, or the queue, changed since the server was asked: about all of them again
let epoch = 0; // how many times Auto's choices have: picks asked for before then are dropped
let unsaved = false; // the box changed since it was last kept (keep)
let proxyChosen = saved.proxy || null; // explicit pick; null = follow the default
let proxyShown = null; // as shown: the pick, else the default
let cookiesChosen = saved.cookies || ""; // as picked, whether the list has it or not (yet)
// Proxy choices that spread the links over the profiles in turn.
const TURNS = {
  "round-robin": { name: "Round robin", icon: "arrow-repeat" },
  "round-robin-proxied": { name: "Proxy round robin", icon: "arrow-repeat" },
};
const box = $("#urls");
const MAC = /Mac|iPhone|iPad/.test(navigator.platform);
const ALT = MAC ? "⌥ Enter" : "Alt+Enter"; // a link's sheet, from its line

const AT_ONCE = 500; // links a request takes at most (the API's): more go in parts
const CLOSING = { ")": "(", "]": "[", "}": "{" };
const tally = (text, char) => text.split(char).length - 1;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** A link found in text, without what follows it there ("…/abc)." is "…/abc"); but a bracket
 * that closes one of its own stays ("…/Foo_(bar)"). */
function trimLink(url) {
  let end = url.length;
  for (;;) {
    const c = url[end - 1];
    const open = CLOSING[c];
    if (/[.,;:!?'"»”’]/.test(c) || (open && tally(url.slice(0, end), open) < tally(url.slice(0, end), c))) end--;
    else return url.slice(0, end);
  }
}

// A link whose file's name has spaces, as a file server's listing shows it ("https://host/My
// Video.mp4"): the rest of its line is its own when that ends with a file's extension, and the
// link, cut at the space, has a last part without one (no query, no other link after it).
const CUT = new RegExp(String.raw`^${SCHEMES}[^\s/?#]+\/(?:[^?#\s]*\/)?[^/?#.\s]+$`, "i");
const HOSTED = new RegExp(String.raw`^${SCHEMES}[^\s/?#]+`, "i"); // (a link's scheme, and its host)
const NAMED = /^(?: +[^\s<>"'`]+)+?\.[a-z0-9]{2,5}[.,;:!?)\]"'»”’]*$/i;

/** The links in a line of text, as written: each without what follows it there, but its spaces. */
function written(text) {
  const found = [];
  for (const match of text.matchAll(LINK)) {
    const rest = text.slice(match.index + match[0].length).trimEnd();
    const spaced = CUT.test(withScheme(match[0])) && NAMED.test(rest) && !hasLink(rest);
    found.push(trimLink(spaced ? match[0] + rest : match[0]).replaceAll(" ", "%20"));
    if (spaced) break; // (the rest of the line was its own)
  }
  return found.filter((url) => HOSTED.test(withScheme(url)));
}

/** The links in a line of text, each with its scheme. */
const linksIn = (text) => written(text).map(withScheme);

/** The links on each of the box's lines. */
const linesNow = () => links.lines().map((line) => linksIn(line.trim()));

/** The links in the box, as they come (repeats too), those of each line (``found``), and its lines that
 * have none. */
function parse() {
  const lines = links.lines().map((line) => line.trim());
  const found = lines.map(linksIn);
  return { found, urls: found.flat(), other: lines.filter((text, i) => text && !found[i].length) };
}

/** The tool a link goes to: its own, else Auto's pick (null: not known yet). */
const toolOf = (url) => own.get(url)?.tool || picks.get(url) || null;

/** Whether a link has a tool of its own, or options for its tool. */
function hasOwn(url) {
  const mine = own.get(url);
  return Boolean(mine && (mine.tool || mine.options?.[toolOf(url)]));
}

/** Whether a download isn't finished: another of its link, with its tool, would be left out. */
const goes = (job) => ACTIVE.has(job?.status) || job?.status === "paused";

/** Whether a link is in the queue already, with the tool it goes to. */
const queued = (url) => (known.get(url)?.jobs || []).some((id) => {
  const job = state.jobs.get(id);
  return goes(job) && job.tool === toolOf(url);
});

function remember() {
  const options = Object.fromEntries(state.tools.map((tool) => [tool.id, Object.fromEntries(
    tool.options.filter(inSettings).map((spec) => [spec.key, values[tool.id]?.[spec.key]]))]));
  storage.set(KEY, {
    proxy: proxyChosen,
    cookies: cookiesChosen || null,
    options: state.tools.length ? options : saved.options,
  });
}

/** A link's own, as kept for the next visit: but its secrets (a folder's password), never kept; none
 * if that leaves nothing. */
function keepable({ tool, options }) {
  const kept = Object.entries(options || {}).map(([id, vals]) => {
    const secret = new Set(state.tools.find((t) => t.id === id)?.options.filter((spec) => spec.secret).map((spec) => spec.key));
    return [id, Object.fromEntries(Object.entries(vals).filter(([key]) => !secret.has(key)))];
  }).filter(([, vals]) => Object.keys(vals).length);
  return tool || kept.length ? { tool, options: kept.length ? Object.fromEntries(kept) : null } : null;
}

/** Keep the box as it is (if it changed), for the next visit on this device: its lines, and its links'
 * own; nothing once it's empty. */
function keepNow() {
  if (!unsaved) return;
  unsaved = false;
  const lines = links.lines();
  if (!lines.some((line) => line.trim())) return storage.remove(BOX);
  const there = new Set(lines.flatMap((line) => linksIn(line.trim())));
  const mine = [...own].filter(([url]) => there.has(url)).map(([url, it]) => [url, keepable(it)]);
  storage.set(BOX, { lines, own: Object.fromEntries(mine.filter(([, it]) => it)) });
}

const keepSoon = debounce(keepNow, 400);

/** The box changed (or its links' own): kept a moment later (not each key typed), or ``now``; or as
 * the page goes. */
function keep(now = false) {
  unsaved = true;
  if (now) keepNow();
  else keepSoon();
}

/** The box as it was left on this device, its links' own too. */
function restore() {
  const left = storage.get(BOX, null);
  const lines = Array.isArray(left?.lines) ? left.lines.filter((line) => typeof line === "string") : [];
  if (!lines.some((line) => line.trim())) return;
  links.set(lines);
  for (const [url, it] of Object.entries(left.own || {})) {
    const tool = typeof it?.tool === "string" ? it.tool : null;
    const options = it?.options && typeof it.options === "object" ? it.options : null;
    if (tool || options) own.set(url, { tool, options });
  }
}

function initValues() {
  for (const tool of state.tools) {
    const current = values[tool.id]; // as shown (the tools again, as the page reconnects)
    const stored = saved.options?.[tool.id] || {}; // or as left before (the links' own: not)
    values[tool.id] = Object.fromEntries(tool.options.map((spec) => {
      const v = current ? current[spec.key] : spec.per_link ? undefined : stored[spec.key];
      const valid = v !== undefined && (spec.type !== "select" || spec.choices.some((c) => c.value === v));
      return [spec.key, valid ? v : spec.default];
    }));
  }
  follow();
}

/** The options that follow another tool's (curl's speed), as that one's are. */
function follow() {
  for (const tool of state.tools) {
    for (const { key, follows } of tool.options.filter((spec) => spec.follows)) {
      const theirs = values[follows]?.[key];
      if (theirs !== undefined && values[tool.id]) values[tool.id][key] = theirs;
    }
  }
}

// --- rendering ------------------------------------------------------------------

/** A choice, as it's shown: a profile as it's shown everywhere; a way of taking turns in no color
 * (it's no profile: each link gets one). */
const chip = (id) => TURNS[id]
  ? `<span class="badge proxy turns"><i class="bi bi-${TURNS[id].icon}"></i> ${esc(TURNS[id].name)}</span>`
  : proxyBadge(profile(id));

/** Proxy round robin, then the saved profiles, then Round robin and Direct, at the bottom (the default starred),
 * each as it's shown, a profile with its dot (whether it works now: live.js); the one chosen, checked, and in the
 * button, with its dot too. */
function renderProxyPicker() {
  const { profiles, default: fallback } = state.proxies;
  const [direct, ...others] = profiles.map((p) => p.id);
  const proxied = profiles.length > 2 ? ["round-robin-proxied"] : [];
  const all = profiles.length > 1 ? ["round-robin", direct] : [direct];
  proxyShown = profiles.some((p) => p.id === proxyChosen) || [...proxied, ...all].includes(proxyChosen) ? proxyChosen : fallback;
  const marked = (id) => (TURNS[id] ? '<span class="live none" aria-hidden="true"></span>' : dot(id)) + chip(id);
  const item = (id) => `<li role="none"><button type="button" class="dropdown-item" role="menuitemradio"
      aria-checked="${id === proxyShown}" data-proxy="${esc(id)}"><i class="bi bi-check2 check" aria-hidden="true"></i>${marked(id)}${
      id === fallback ? '<i class="bi bi-star-fill star" title="The default"></i><span class="visually-hidden"> (default)</span>' : ""}</button></li>`;
  $("#proxy-menu").innerHTML = [proxied, others, all].filter((group) => group.length)
    .map((group) => group.map(item).join("")).join('<li role="none"><hr class="dropdown-divider"></li>');
  $("#proxy-chosen").innerHTML = TURNS[proxyShown] ? chip(proxyShown) : marked(proxyShown);
  fadeMenu();
  fadeButton();
}

const FADE_GAP = 12; // px from the end of a profile's name to where its color starts to fade (app.css)

/** How far from `box`'s left edge `name` ends, in px. */
const nameEnd = (box, name) => name.getBoundingClientRect().right - box.getBoundingClientRect().left;

/** Set where the profiles' color starts to fade in the link box's menu: past the longest profile name (round
 * robins have no color). Only a shown menu is laid out, so this runs as the menu opens, and when it is drawn
 * while open. */
function fadeMenu() {
  const menu = $("#proxy-menu");
  if (!menu.classList.contains("show")) return;
  const ends = [...menu.querySelectorAll(".dropdown-item")].flatMap((item) => {
    const name = item.querySelector(".proxy:not(.turns)");
    return name ? [nameEnd(item, name)] : [];
  });
  if (ends.length) menu.style.setProperty("--fade-at", `${Math.max(...ends) + FADE_GAP}px`);
}

/** Set where the chosen profile's color starts to fade in the link box's button: past its name. Also run as the
 * name's width changes after it's drawn (the icons' font loaded, or the name cut short in a narrower button). */
function fadeButton() {
  const toggle = $("#proxy-toggle"), name = toggle.querySelector(".proxy:not(.turns)");
  if (name && toggle.offsetWidth) toggle.style.setProperty("--fade-at", `${nameEnd(toggle, name) + FADE_GAP}px`);
}
new ResizeObserver(fadeButton).observe($("#proxy-chosen"));

function renderCookies() {
  $("#cookies-wrap").classList.toggle("d-none", state.cookies.length === 0);
  $("#cookies-select").innerHTML = `<option value="">No cookies</option>` + state.cookies
    .map((c) => `<option value="${esc(c)}" ${c === cookiesChosen ? "selected" : ""}>${esc(c)}</option>`)
    .join("");
}

/** The cookie files there are now (added since the page loaded, say). */
async function lookForCookies() {
  if ($("#app-view").classList.contains("d-none")) return; // (signing in)
  try {
    const files = await api("/cookies");
    if (JSON.stringify(files) === JSON.stringify(state.cookies)) return;
    state.cookies = files;
    renderCookies();
  } catch { /* as they were */ }
}

// "×", drawn to sit centered on the digits beside it, whatever the font (app.css); screen readers
// read the sign
const TIMES = '<span class="times" aria-hidden="true"></span><span class="visually-hidden">×</span>';

/** Which tools take the links, by their names: each its chip and how many ("yt-dlp ×&thinsp;2": a thin
 * space apart), the links on hover (those Auto hasn't picked one for yet, not yet); how many are left
 * out, as the API has it (in the queue already, or the same as one before it, with the same tool: their
 * rows, noted); and the lines without one. */
function renderCounts() {
  const { found, other } = parse();
  const rows = [...box.children];
  const links = {}; // tool id -> the links that will use it
  const given = new Set(); // each link so far, by its key, and its tool
  const out = { queued: 0, repeated: 0 };
  found.forEach((urls, i) => {
    twice.delete(rows[i]);
    for (const url of urls) {
      const tool = toolOf(url);
      const one = `${tool} ${known.get(url)?.key ?? url}`;
      const why = given.has(one) ? "repeated" : queued(url) ? "queued" : null;
      given.add(one);
      if (why) {
        out[why] += 1;
        twice.set(rows[i], why);
      } else if (tool) (links[tool] ||= []).push(url);
    }
  });
  const all = (urls) => urls.slice(0, 20).join("\n") + (urls.length > 20 ? `\n… and ${urls.length - 20} more` : "");
  const used = state.tools.filter((t) => links[t.id]?.length).sort((a, b) => byName(a.name, b.name));
  $("#tool-counts").innerHTML = used.map((t) =>
    `<span class="tool-count" title="${esc(all(links[t.id]))}">${toolBadge(t.id)}<span class="count">${TIMES}&thinsp;${links[t.id].length}</span></span>`).join("");
  const notes = [out.queued && `${plural(out.queued, "link")} already in the queue`,
    out.repeated && plural(out.repeated, "repeated link"),
    other.length && `${plural(other.length, "line")} without a link ${other.length === 1 ? "was" : "were"} left in the box`].filter(Boolean);
  $("#detected").innerHTML = notes.length ? `<i class="bi bi-exclamation-triangle"></i> ${notes.join(" · ")}` : "";
}

// --- Settings: each tool's options as new downloads get them (as remembered) --------------------

/** A tool's options that are remembered (not the links' own), essentials first: each one's control,
 * its id under ``prefix``. */
export function toolDefaults(tool, prefix) {
  if (!values[tool.id]) initValues(); // (a tool new to the form)
  return optionControls(tool, values[tool.id], prefix, false);
}

/** One of a tool's options, set in Settings: new downloads', remembered. */
export function setOption(tool, key, value) {
  values[tool][key] = value;
  follow();
  remember();
}

// --- the links' tools ------------------------------------------------------------------

/** What's known of a link, by the server's answer. */
function learn(url, { tool, key, jobs }) {
  if (tool) picks.set(url, tool);
  known.set(url, { key, jobs });
}

/** What's shown of the links, as they are by now: their buttons in the margin, and the counts. */
function show() {
  renderCounts();
  links.paint();
}

/** Auto's pick for each link it hasn't been asked about (each one, as its choices have changed), and
 * whether it's there twice: its button in the margin and the counts, as they come. */
const detect = debounce(async () => {
  const unique = new Set(parse().urls);
  for (const url of known.keys()) { // (those in the box)
    if (unique.has(url)) continue;
    picks.delete(url);
    known.delete(url);
  }
  const again = stale;
  const asking = again ? [...unique] : [...unique].filter((url) => !picks.has(url));
  const asked = epoch;
  stale = false;
  try {
    for (let i = 0; i < asking.length; i += AT_ONCE) {
      const part = await api("/resolve", { method: "POST", body: { urls: asking.slice(i, i + AT_ONCE) } });
      if (asked !== epoch) return; // (its choices changed meanwhile: asked again)
      part.forEach((found, j) => learn(asking[i + j], found));
    }
  } catch { // (only a hint: those not known yet, asked for as the box changes)
    if (asked === epoch) stale ||= again;
  }
  show();
}, 250);

/** All of them asked about again. */
function askAgain() {
  stale = true;
  detect();
}

const WHY = { queued: "Already in the queue", repeated: "Duplicate of a link above" };

/** What the button of a line of the box shows, in its margin: the tool its links go to (the first
 * one's), whether they have their own, and whether one's left out (its ``row``, as last noted); none
 * for a line without a link. */
function button(text, row) {
  const found = linksIn(text.trim());
  if (!found.length) return null;
  const tool = toolOf(found[0]);
  const mine = found.some(hasOwn);
  const why = WHY[twice.get(row)];
  const these = found.length > 1 ? `these ${found.length} links` : "this link";
  return {
    tool,
    own: mine,
    twice: Boolean(why),
    label: `${why ? `${why}. ` : ""}Options for ${found[0]}${found.length > 1 ? ` and ${found.length - 1} more` : ""}`,
    title: `${why ? `${why} · ` : ""}${tool ? `${toolName(tool)}: options` : "Options"} for ${these}${
      mine ? " (custom)" : ""} · ${ALT}`,
  };
}

/** A line's sheet: its links' tool and options (Auto's pick for the first, asked for first if it
 * isn't known yet). Saved, each of them has them as its own, but where they're as its own already
 * are: Auto's pick, Settings' options. */
async function openLine(i) {
  settle(); // (what it saved as it last closed: the links' own, now)
  const found = linesNow()[i];
  if (!found?.length || !state.tools.length) return;
  const [first] = found;
  if (!picks.has(first)) {
    try {
      const [answer] = await api("/resolve", { method: "POST", body: { urls: [first] } });
      if (!answer.tool) return toast(`Not an http(s) or ftp(s) URL: ${first}`); // (as it would be turned down)
      learn(first, answer);
    } catch (e) {
      return toast(e);
    }
    show();
  }
  openLink(found, picks.get(first), own.get(first), values, (tool, options) => {
    for (const url of found) {
      const mine = { tool: tool === picks.get(url) ? null : tool, options: options && { [tool]: options } };
      if (mine.tool || mine.options) own.set(url, mine);
      else own.delete(url);
    }
    show();
    keep();
  });
}

/** A line's links, as written, if it has several (pasted, each on a row of its own). */
function apart(line) {
  const found = written(line.trim());
  return found.length > 1 ? found : null;
}

// --- submit --------------------------------------------------------------------------

async function submit(ev, paused = false) {
  ev?.preventDefault();
  const { urls: found, other } = parse();
  const urls = [...new Set(found)];
  if (!urls.length) {
    box.focus();
    return;
  }
  $("#queue-btn").disabled = $("#paused-btn").disabled = true;
  try {
    const jobs = [];
    for (let i = 0; i < urls.length; i += AT_ONCE) { // (in parts, as the API takes them)
      try {
        jobs.push(...await api("/jobs", {
          method: "POST",
          body: {
            urls: urls.slice(i, i + AT_ONCE),
            proxy: proxyShown,
            cookies: $("#cookies-select").value || null,
            options: values, // (each tool's, as Settings has them)
            own: Object.fromEntries(urls.slice(i, i + AT_ONCE).filter((url) => own.has(url)).map((url) => {
              const { tool, options } = own.get(url);
              return [url, { ...(tool && { tool }), ...(options && { options }) }];
            })),
            paused,
          },
        }));
      } catch (e) {
        if (e.status !== 409 || urls.length <= AT_ONCE) throw e; // (a part all in the queue: on)
      }
    }
    if (!jobs.length) throw new Error("Already in the queue");
    emit("added", jobs);
    links.set(other);
    for (const url of urls) own.delete(url);
    renderCounts();
    remember();
    keep(true);
  } catch (e) {
    toast(e);
  } finally {
    $("#queue-btn").disabled = $("#paused-btn").disabled = false;
  }
}

// --- wiring ---------------------------------------------------------------------------

const links = linkBox(box, { button, open: openLine, apart });
restore();
if (MAC) $(".kbd-hint").textContent = "⌘ Enter";
$("#add-form").addEventListener("submit", submit);
$("#paused-btn").addEventListener("click", (ev) => submit(ev, true));
box.addEventListener("input", detect);
box.addEventListener("input", () => keep());
// Kept as the page goes (reloaded, closed), or is hidden (a phone's may be closed then, unsaid)
addEventListener("pagehide", keepNow);
document.addEventListener("visibilitychange", () => document.visibilityState === "hidden" && keepNow());
// Signed out from Settings: nothing of the box is left on this device (main.js signs out)
document.addEventListener("dlui:logout", () => {
  links.set([]);
  own.clear();
  renderCounts();
  unsaved = false;
  storage.remove(BOX);
});
box.addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter") return;
  if (ev.ctrlKey || ev.metaKey) submit(ev);
  else if (ev.altKey && !ev.shiftKey) { // its line's sheet
    ev.preventDefault();
    const line = links.caretLine();
    if (line !== null) openLine(line);
  }
});

$("#proxy-toggle").addEventListener("shown.bs.dropdown", fadeMenu);
$("#proxy-menu").addEventListener("click", (ev) => {
  const choice = ev.target.closest("[data-proxy]");
  if (!choice) return;
  proxyChosen = choice.dataset.proxy;
  renderProxyPicker();
  remember();
  $("#proxy-toggle").focus(); // (the item it was on is gone)
});
$("#cookies-select").addEventListener("change", (ev) => {
  cookiesChosen = ev.target.value;
  remember();
});
// Cookie files added since: there as the page is shown again, or the list is opened
document.addEventListener("visibilitychange", () => document.visibilityState === "visible" && lookForCookies());
$("#cookies-select").addEventListener("focus", lookForCookies);

on("tools", () => {
  initValues();
  renderCookies();
  show();
});
on("auto", () => { // (its choices, as they are: what's asked for by now is out of date)
  epoch++;
  askAgain();
});
// A link in the box may be a new download's, or that of one that goes on again; not anymore, one's that
// has finished, or gone
on("job", ({ job, prev }) => {
  if (!known.size || (goes(job) === goes(prev) && job.tool === prev?.tool)) return;
  if (goes(job) && !goes(prev)) askAgain();
  else show();
});
on("job_removed", () => known.size && show());
on("jobs", () => known.size && askAgain());
on("proxies", renderProxyPicker);
