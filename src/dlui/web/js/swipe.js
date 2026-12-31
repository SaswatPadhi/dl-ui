// Swipes on a download's card, on a touch screen. Swiped left, a card presses the button left of its bar
// (Cancel, or Remove once the download has finished); swiped right, the first button right of its bar (Pause,
// Resume, Retry, Retry now, Start next, Solve, Take over, Open folder). Behind the card as it moves: that
// button's icon and name, in its color, faint until letting go would press it, then solid. A card doesn't
// move toward a side whose button is missing or disabled. Fingers and pens only: a mouse selects text as
// before, and the buttons stay as they are, for the mouse, the keys and screen readers.

import { esc } from "./util.js";

const START = 10; // px: a finger's move is a swipe once it's this far sideways, and more sideways than up or down
const EDGE = 20; // px: a finger that comes down this near the screen's left or right edge is the browser's (Back)
const PRESS = 0.4; // of the card's width: letting go this far or further presses the button
const SLIDE = 200; // ms: a card sliding back into place, or out of it (Remove)
const SWALLOW = 500; // ms: a tap's click this soon after a swipe is the swipe's (the browser's), not a tap of its own

// What a button is called behind a card; one not here, by its title ("Retry now", "Start next")
const NAMES = {
  cancel: "Cancel", remove: "Remove", pause: "Pause", resume: "Resume", retry: "Retry", folder: "Open folder",
  solve: "Solve", take: "Take over",
};
const nameOf = (btn) => NAMES[btn.dataset.action] ?? btn.title;
/** A button's color, behind a card: the button's own. */
const toneOf = (btn) => (btn.matches(".btn-host") ? "host" : btn.matches(".btn-outline-danger") ? "danger"
  : btn.matches(".btn-outline-success") ? "success" : "secondary");

/** The button that a swipe to ``side`` ("left", "right") presses on ``card``, if there's one to press. */
function buttonOf(card, side) {
  const btn = card.querySelector(side === "left" ? ".way [data-action]" : ".actions [data-action]");
  return btn && !btn.disabled ? btn : null;
}

const zoomed = () => (window.visualViewport?.scale ?? 1) > 1.05;
const still = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

/** A card slid ``x`` px aside, cut where its place in the list ends (its corners rounded there as the card's are). */
function place(card, x) {
  card.style.transform = `translateX(${x}px)`;
  card.style.clipPath = `inset(0 ${x}px 0 ${-x}px round .5rem)`;
}

/** Swipes on the cards in ``list``. ``press(btn)`` does what a tap on that button does, resolving to whether
 * it happened (Remove: whether the download was removed); ``done()`` is called as a swipe ends. */
export function swipes(list, press, done) {
  let swipe = null; // a finger on a card: where it came down; once it's a swipe, its side, its button, how far
  let ended = -Infinity; // when the last swipe ended (an event's timeStamp)
  const moving = new Set(); // cards sliding back, or slid out till their download is removed

  const zoom = () => list.classList.toggle("zoomed", zoomed()); // (the browser's moves again: app.css)
  window.visualViewport?.addEventListener("resize", zoom);
  zoom();

  /** Behind ``s.card``: its button's icon and name. */
  function under(s) {
    const el = document.createElement("div");
    el.className = `swipe-under ${s.side} ${toneOf(s.btn)}`;
    el.setAttribute("aria-hidden", "true");
    const icon = s.btn.querySelector(".bi")?.className ?? "bi";
    el.innerHTML = `<span class="swipe-act"><i class="${esc(icon)}"></i><span>${esc(s.name)}</span></span>`;
    list.append(el);
    return el;
  }

  /** ``s.card`` dx px aside, toward the button on that side; not at all toward a side with none. */
  function slide(s, dx) {
    const side = dx > 0 ? "right" : "left";
    if (side !== s.side) {
      s.side = side;
      s.card.dataset.swiped = side;
      s.btn = buttonOf(s.card, side);
      s.action = s.btn?.dataset.action;
      s.name = s.btn && nameOf(s.btn);
      s.under?.remove();
      s.under = s.btn ? under(s) : null;
    }
    s.x = s.btn ? dx : 0;
    place(s.card, s.x);
    if (!s.under) return;
    const { offsetTop: top, offsetLeft: left, offsetWidth: width, offsetHeight: height } = s.card;
    Object.assign(s.under.style, { top: `${top}px`, left: `${left}px`, width: `${width}px`, height: `${height}px` });
    s.under.classList.toggle("armed", Math.abs(s.x) >= PRESS * width);
  }

  /** ``s.card`` back in its place, then as it was. */
  function back(s) {
    moving.add(s.card);
    s.card.style.transition = still() ? "" : `transform ${SLIDE}ms ease-out, clip-path ${SLIDE}ms ease-out`;
    place(s.card, 0);
    setTimeout(() => tidy(s), still() ? 0 : SLIDE);
  }

  /** ``s.card`` slid out of its place: it stays so till it's gone from the list (or comes back: ``back()``). */
  function away(s) {
    moving.add(s.card);
    s.card.style.transition = still() ? "" : `transform ${SLIDE}ms ease-in, clip-path ${SLIDE}ms ease-in`;
    place(s.card, Math.sign(s.x) * (s.card.offsetWidth + 32)); // (its shadow too)
  }

  /** ``s.card`` as it was before the swipe, with nothing behind it. */
  function tidy(s) {
    if (swipe?.card === s.card) return; // (swiped again meanwhile: that swipe's now)
    for (const style of ["transform", "clipPath", "transition"]) s.card.style[style] = "";
    delete s.card.dataset.swiped;
    s.under?.remove();
    moving.delete(s.card);
    if (!swipe?.on && !moving.size) list.classList.remove("swiping");
  }

  // A card slid out, gone from the list (its download removed, or another tab opened): nothing left behind it
  const slid = new Map(); // a card slid out -> its swipe
  new MutationObserver(() => {
    for (const [card, s] of slid) {
      if (card.isConnected) continue;
      slid.delete(card);
      tidy(s);
    }
  }).observe(list, { childList: true });

  list.addEventListener("pointerdown", (ev) => {
    if (swipe || !ev.isPrimary || (ev.pointerType !== "touch" && ev.pointerType !== "pen") || zoomed()) return;
    const card = ev.target.closest(".job");
    if (!card || moving.has(card)) return;
    if (ev.clientX < EDGE || ev.clientX > document.documentElement.clientWidth - EDGE) return; // (the browser's Back)
    swipe = { id: ev.pointerId, card, x0: ev.clientX, y0: ev.clientY, on: false, side: null, x: 0 };
  });

  list.addEventListener("pointermove", (ev) => {
    if (ev.pointerId !== swipe?.id) return;
    const [dx, dy] = [ev.clientX - swipe.x0, ev.clientY - swipe.y0];
    if (!swipe.on) { // (a move up or down first is a scroll: the browser takes it, and cancels the pointer)
      if (Math.abs(dx) < START || Math.abs(dx) <= Math.abs(dy)) return;
      swipe.on = true;
      list.setPointerCapture(ev.pointerId); // (its buttons may be drawn anew under the finger)
      list.classList.add("swiping");
    }
    slide(swipe, dx);
  });

  /** A finger lifted (``lifted``), or taken by the browser: the button pressed if the card was let go far
   * enough, and it's still the one it showed (its download may have changed under the finger). */
  function end(ev, lifted) {
    if (ev.pointerId !== swipe?.id) return;
    const s = swipe;
    swipe = null;
    if (!s.on) return;
    ended = ev.timeStamp;
    // (a card gone from the list meanwhile has no width, and nothing to press)
    const far = lifted && s.btn && s.card.isConnected && Math.abs(s.x) >= PRESS * s.card.offsetWidth;
    const now = far ? buttonOf(s.card, s.side) : null;
    const btn = now && now.dataset.action === s.action && nameOf(now) === s.name ? now : null;
    if (btn?.dataset.action === "remove") {
      away(s);
      slid.set(s.card, s);
      press(btn).then((gone) => {
        if (gone || !s.card.isConnected) return;
        slid.delete(s.card);
        back(s);
      });
    } else {
      back(s);
      if (btn) press(btn);
    }
    done();
  }
  list.addEventListener("pointerup", (ev) => end(ev, true));
  list.addEventListener("pointercancel", (ev) => end(ev, false));

  // The click that a browser may make of a swipe that went only a little way: not a tap on the card
  list.addEventListener("click", (ev) => {
    if (ev.detail === 0 || ev.timeStamp - ended > SWALLOW) return;
    ev.preventDefault();
    ev.stopPropagation();
    ended = -Infinity;
  }, true);
}
