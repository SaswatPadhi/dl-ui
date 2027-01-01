// Solving file hosts' captchas: a sheet over the queue, from a card's Solve. dl-ui's browser opens the
// download's page, and those of the others whose turn it is, as many at once as there's room for, so that
// a host's countdown goes on for all of them meanwhile. Their captchas come here one after another, each
// as a picture that changes as it does there; the user's finger goes to it as it moves, and what they
// type. Till one comes, it says what its page is at, and what its plugin clicks there; Inspect shows that page
// (inspect.js; Take over, once its plugin is stuck). Closed (✕, Close, Esc, a tap beside it, back), it leaves
// their browsers open for a while, for the user to come back to.

import { opened } from "./back.js";
import { clicked } from "./guide.js";
import { openInspect } from "./inspect.js";
import { closes } from "./sheet.js";
import { on, profile, proxyBadge, secondsLeft, sortedJobs, state, UNTITLED } from "./state.js";
import { $, api, duration, esc, toast } from "./util.js";

const sheet = $("#solve-sheet");
const box = $("#solve-box"); // around a captcha's picture
let ids = []; // those to solve, in order: the one tapped first
let begun = new Set(); // those of them that dl-ui has told it's at
const answered = new Map(); // and those whose answer the host is looking at: a timer
let now = null; // the one shown
let times = 0; // that the sheet has been opened

export const closeSolve = () => sheet.open && sheet.close();

/** Whether a download needs the user: its captcha is there to be solved, or will be (not once it's
 * answered, unless it's back; nor once its browser's stuck, or if its host has no plugin: that's taken over, card.js). */
export const needsYou = ({ solve }) => ["ready", "told", "going"].includes(solve?.state) && solve.phase !== "stuck"
  && !solve.by_hand && !(solve.solved && solve.picture == null);
/** Whether its captcha is there, now. */
const asks = (id) => state.jobs.get(id)?.solve?.picture != null;

/** Open the sheet for a download's captcha, those of the others that need the user after it. */
export async function openSolve(id) {
  if (!state.jobs.has(id)) return;
  ids = [id, ...sortedJobs().filter((job) => job.id !== id && needsYou(job)).map((job) => job.id)];
  begun = new Set(ids.filter((i) => state.jobs.get(i)?.solve?.state !== "ready"));
  now = id;
  const ready = ids.filter((i) => !begun.has(i) || state.jobs.get(i)?.solve?.alone);
  const opening = ++times;
  sheet.showModal(); // (first: its bar only goes on from where the time is once it's seen)
  opened(sheet);
  draw();
  if (!ready.length) return;
  let solving = [];
  try {
    ({ solving } = await tell("", ready));
  } catch (e) {
    toast(e);
  }
  if (!sheet.open || opening !== times) return; // (closed meanwhile, or opened for another)
  ids = ids.filter((i) => begun.has(i) || solving.includes(i)); // (the others are to be solved still)
  draw();
}

let told = Promise.resolve(); // when dl-ui has all it was told till now

/** The user's here for these: those that are ready are begun; those that started by themselves, and have a
 * captcha all the same, stay open for them. Or (``/leave``) they've closed the sheet. One thing after
 * another, however slow the way is: closed at once, they're left after they're begun. */
function tell(what, those) {
  const answer = told.then(() => api(`/jobs/solve${what}`, { method: "POST", body: { ids: those } }));
  told = answer.catch(() => {});
  return answer;
}

const VERDICT = 8000; // ms that a captcha that's answered is waited for, to be back (a wrong answer's)

/** One of them is done with: the sheet goes on to the next. */
function done(id) {
  clearTimeout(answered.get(id));
  answered.delete(id);
  ids = ids.filter((i) => i !== id);
  if (sheet.open) draw();
}

/** What became of one of them since: gone from the sheet once it's not the user's any more. An
 * answer is, once its host goes on by it (to a countdown, say), or in a while. */
function follow(id, job) {
  if (!ids.includes(id)) {
    const alone = job?.solve?.alone; // (one that started by itself has a captcha, and the user's here)
    if (!sheet.open || !asks(id) || !(begun.has(id) || alone)) return;
    ids.push(id); // (or it's back)
    if (alone) tell("", [id]).catch(() => {}); // (gone meanwhile: it says so itself)
  }
  const at = job?.solve?.state;
  if (at === "line" && job.solve.place == null) return; // (just back in line: what for, in a moment)
  if (at === "going" && !needsYou(job)) {
    if (job.solve.phase === "stuck") return sheet.open ? draw() : undefined; // (Take over is there then)
    if (job.solve.phase === "countdown") return done(id);
    if (!answered.has(id)) answered.set(id, setTimeout(done, VERDICT, id));
  } else {
    clearTimeout(answered.get(id));
    answered.delete(id);
  }
  if (at === "told" || at === "going") begun.add(id);
  else if (at !== "ready" || begun.has(id)) { // (ready still: not begun yet)
    ids = ids.filter((i) => i !== id);
    if (at === "ready" && job.solve.why) toast(`${job.title || UNTITLED}: ${job.solve.why}`); // (else its card says why)
  }
  if (sheet.open) draw();
}

const HEAD_START = 700; // ms that the one shown has, for its captcha to come, before another's is shown
let other = 0; // since when another's has been there, and not its own (performance.now()'s clock)

/** Which is shown: the one that was, for as long as it asks for the user, or no other does; else the
 * next that does; else the first (their pages opening, or their hosts' countdowns). */
function pick() {
  if (now && ids.includes(now)) {
    const alone = asks(now) || !ids.some(asks);
    if (alone) other = 0;
    else other ||= performance.now();
    const more = alone ? 0 : other + HEAD_START - performance.now();
    if (more > 0) setTimeout(() => { if (sheet.open) draw(); }, more + 1);
    if (alone || more > 0) return now;
  }
  other = 0;
  return ids.find(asks) ?? ids[0] ?? null;
}

// --- what's shown -------------------------------------------------------------------------------------

let shown = null; // the one drawn last
let time = null; // its countdown's, or what's left to answer it, as they're drawn: whose, till when, of how much
let ticking = 0;

function draw() {
  const id = pick();
  const job = state.jobs.get(id);
  if (!job) return sheet.close(); // (all solved)
  if (id !== shown) {
    now = shown = id;
    $("#solve-via").innerHTML = `<span class="badge rounded-pill site">${esc(job.site)}</span>${proxyBadge(profile(job.proxy))}`;
    drop();
    box.replaceChildren(); // (the last one's picture)
  }
  $("#solve-title").textContent = $("#solve-title").title = job.title || UNTITLED; // (its page may say it)
  const { host, phase, picture, width, height, typing, watch } = job.solve || {};
  const there = picture != null, stuck = phase === "stuck";
  $("#solve-note").textContent = there ? "" : clicking(job)
    ?? { countdown: `${host} requires a wait`, sent: `Waiting for ${host}…`, stuck: "Plugin failed" }[phase] ?? `Opening ${host || job.site}…`;
  $("#solve-wait").hidden = there;
  $("#solve-wait .spinner-border").hidden = phase === "countdown" || stuck;
  const inspect = $("#solve-inspect");
  inspect.hidden = !watch;
  inspect.innerHTML = `<i class="bi ${stuck ? "bi-hand-index-thumb-fill" : "bi-window"}" aria-hidden="true"></i> ${stuck ? "Take over" : "Inspect"}`;
  $("#solve-typing").hidden = !(there && typing);
  box.hidden = !there;
  if (there) {
    box.style.setProperty("--w", width);
    box.style.setProperty("--h", height);
    look(`api/jobs/${id}/captcha?n=${picture}`);
  } else {
    drop();
    box.replaceChildren();
  }
  timed(job);
  const more = ids.length - 1;
  $("#solve-more").textContent = more ? `${more} more after this` : "";
  return undefined;
}

const CLICKED = 1500; // ms that a button its plugin clicks is said
let clicks = [null, 0, 0]; // whose plugin clicked last, how many it had by then, and when (performance.now()'s clock)

/** What a download's plugin has just clicked, for a moment; or null. */
function clicking({ id, solve }) {
  const [n, says] = solve?.clicks ?? [0, ""];
  if (n && (clicks[0] !== id || clicks[1] !== n)) {
    clicks = [id, n, performance.now()];
    setTimeout(() => { if (sheet.open) draw(); }, CLICKED + 1);
  }
  return n && performance.now() < clicks[2] + CLICKED ? clicked(says) : null;
}

/** The time left, as a bar and in words; none, where it has no limit. They go on by themselves, for as long
 * as it's the same (to a second: it's told anew with each picture). */
function timed(job) {
  const left = secondsLeft(job), of = job.solve?.of;
  const till = left == null || !of ? null : performance.now() + left * 1000;
  if (till && time?.id === job.id && time.of === of && Math.abs(time.till - till) < 1000) return;
  const bar = $("#solve-left");
  time = till && { id: job.id, till, of };
  bar.hidden = !time;
  clearInterval(ticking);
  if (!time) return;
  const line = bar.querySelector(".progress-bar");
  line.style.transition = "none";
  line.style.transform = `scaleX(${Math.min(left / of, 1)})`;
  void getComputedStyle(line).transform; // (from there on)
  line.style.transition = `transform ${left}s steps(${Math.ceil(1000 * Math.min(left / of, 1))})`; // (as the queue's bars: card.js, slide)
  line.style.transform = "scaleX(0)";
  const say = () => { bar.lastElementChild.textContent = `${duration(Math.max(0, (till - performance.now()) / 1000))} left`; };
  say();
  ticking = setInterval(say, 250);
}

let wanted = ""; // the picture to show, by its address
let looking = false;

/** A captcha's picture as it is now: the last one stays till the next is there (those between, as it
 * changes faster than they come, are passed over). */
async function look(at) {
  wanted = at;
  if (looking) return;
  looking = true;
  for (let src = ""; src !== wanted && !box.hidden;) {
    src = wanted;
    const img = new Image();
    img.alt = "Captcha: tap or drag as you would on the page";
    img.draggable = false;
    img.src = src;
    try {
      await img.decode();
      if (!box.hidden && wanted.split("?")[0] === src.split("?")[0]) box.replaceChildren(img); // (its own still)
    } catch { /* solved meanwhile, or another there already */ }
  }
  looking = false;
}

// --- the user's hand ----------------------------------------------------------------------------------

// What they do, still to be sent, in its order: where the finger (or the mouse) went, [x, y, down, ms since the
// last], and what they typed, a text
let way = [];
let last = 0; // when the finger was there last
let sending = null; // while it's sent: a promise, till all of it has been
let down = false;

/** That captcha's gone, or another's there: nothing more is done to it. */
function drop() {
  way = [];
  down = false;
  $("#solve-text").value = "";
}

/** A point of the finger's way, on the picture as it is there. */
function point(ev, pressed) {
  if (ev.timeStamp - last < 12 && pressed === down) return; // (as many as a screen shows)
  const at = box.getBoundingClientRect();
  if (!at.width || !at.height) return; // (it has just gone)
  const [w, h] = ["--w", "--h"].map((name) => Number(box.style.getPropertyValue(name)));
  const across = Math.min(Math.max((ev.clientX - at.left) / at.width, 0), 1) * w;
  const along = Math.min(Math.max((ev.clientY - at.top) / at.height, 0), 1) * h;
  // (it has been waited for already, if there's none on its way)
  const since = way.length || sending ? Math.min(ev.timeStamp - last, 60_000) : 0;
  way.push([Math.round(across * 10) / 10, Math.round(along * 10) / 10, pressed, Math.max(0, Math.round(since))]);
  last = ev.timeStamp;
  down = pressed;
  send();
}

/** What they do, sent on, one thing after another, for it to arrive in its order. */
async function sendAll() {
  while (way.length && now) {
    const text = way.findIndex((what) => typeof what === "string");
    await hand(text === 0 ? { text: way.shift() } : { points: way.splice(0, text < 0 ? 200 : Math.min(text, 200)) });
  }
}
function send() {
  sending ??= sendAll().finally(() => { sending = null; });
}

/** What the user does goes to the captcha shown. */
async function hand(body) {
  try {
    await api(`/jobs/${now}/captcha`, { method: "POST", body });
  } catch (e) {
    if (e.status !== 404) toast(e); // (404: it's gone meanwhile)
  }
}

box.addEventListener("pointerdown", (ev) => {
  if (!ev.isPrimary || ev.button || !box.firstChild) return; // (its picture isn't there yet)
  ev.preventDefault(); // (no selection, nor the picture dragged)
  if (document.activeElement === $("#solve-text")) $("#solve-text").blur(); // (a phone's keyboard)
  box.setPointerCapture(ev.pointerId);
  point(ev, true);
});
box.addEventListener("pointermove", (ev) => {
  if (ev.isPrimary && box.firstChild && (down || ev.pointerType !== "touch")) point(ev, down);
});
for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
  box.addEventListener(type, (ev) => { if (ev.isPrimary && down) point(ev, false); });
}
box.addEventListener("contextmenu", (ev) => ev.preventDefault()); // (a long press)

/** What's typed goes into the field tapped in the picture, all at once, in place of what's in it. */
$("#solve-sheet form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const text = $("#solve-text").value;
  if ($("#solve-typing").hidden || !text) return;
  way.push(text);
  send();
});

closes(sheet);
sheet.addEventListener("close", () => {
  if (sheet.open) return; // (opened again meanwhile)
  clearInterval(ticking);
  time = null;
  // (one that's been answered goes on by itself)
  const left = ids.filter((id) => state.jobs.has(id) && needsYou(state.jobs.get(id)));
  for (const timer of answered.values()) clearTimeout(timer);
  answered.clear();
  begun.clear();
  ids = [];
  now = shown = null;
  wanted = "";
  drop();
  box.hidden = true;
  box.replaceChildren();
  if ($("#app-view").classList.contains("d-none")) return; // (signed out: nothing more can be asked)
  if (left.length) tell("/leave", left).catch((e) => toast(e));
});
$("#solve-inspect").addEventListener("click", () => {
  const id = now;
  sheet.close();
  openInspect(id, state.jobs.get(id)?.solve?.phase === "stuck");
});

on("job", ({ job }) => follow(job.id, job));
on("job_removed", (id) => follow(id, null));
on("jobs", () => { for (const id of ids) follow(id, state.jobs.get(id)); }); // (back after a while cut off)
