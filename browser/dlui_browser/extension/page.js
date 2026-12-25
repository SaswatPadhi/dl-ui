"use strict";
// What's done on the host's pages, by its recipe (README.md): it looks at the page a few times a
// second, and does the first step that applies. It finds what to press and where the captcha is;
// the pressing is the driver's, by the display's own mouse. It runs in a world of its own, which
// the page doesn't see, and changes nothing in it.
/* global RUN */

(() => {
  const TICK = 250; // ms between two looks
  const PATIENCE = 45_000; // ms with nothing to do on a page, till it's given up on
  const AGAIN = 15_000; // ms till a button that did nothing is pressed again
  const { captcha } = RUN.recipe;

  // Captchas' own frames, by their addresses (the box to tick, or the challenge it opened), each
  // with the field its answer goes to
  const KNOWN = [
    [
      /^https?:\/\/www\.(google\.com|recaptcha\.net)\/recaptcha\/(api2|enterprise)\/(anchor|bframe)/,
      '[name="g-recaptcha-response"]',
    ],
    [/^https?:\/\/([\w-]+\.)*hcaptcha\.com\/captcha\//, '[name="h-captcha-response"]'],
    [/^https?:\/\/challenges\.cloudflare\.com\//, '[name="cf-turnstile-response"]'],
  ];
  const HIDDEN = /[?&#](size=invisible|frame=checkbox-invisible)/; // (a badge, nothing to tick)
  const FIELDS = 'input:not([type]), input[type="text"], input[type="number"], input[type="tel"]';

  const say = (what) => browser.runtime.sendMessage(what).catch(() => {});
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  let steps = [];
  let busy = Date.now(); // when something last happened here
  let until = 0; // when the page's countdown ends
  let shown = "null"; // the captcha's box, as it was last said
  let asked = null; // the known one it was, if it was one: its frame, and its answer's field
  let words = null; // the page's text, as this look at it found it
  let over = false;

  // --- the page ---------------------------------------------------------------------------------

  /** Where an element is on the page, if it's seen there. */
  function seen(element) {
    if (!element.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return null;
    const { x, y, width, height } = element.getBoundingClientRect();
    const there = x + width + scrollX > 0 && y + height + scrollY > 0;
    return width >= 4 && height >= 4 && there ? { x, y, width, height } : null;
  }

  const find = (selector) =>
    [...document.querySelectorAll(selector)].find(
      (e) => !e.matches(':disabled, [aria-disabled="true"]') && seen(e),
    );
  const text = () => (words ??= document.body?.innerText ?? "");
  const source = () => document.documentElement.outerHTML;

  /** A place in the window, as the display has it. */
  const spot = (x, y) =>
    [mozInnerScreenX + x, mozInnerScreenY + y].map((at) => Math.round(at * devicePixelRatio));

  /** The seconds a pattern found: its groups `hours`, `minutes` and `seconds`, or its first. */
  function seconds(found) {
    const { hours, minutes, seconds: rest } = found?.groups ?? {};
    if (hours || minutes || rest) {
      return 3600 * Number(hours ?? 0) + 60 * Number(minutes ?? 0) + Number(rest ?? 0);
    }
    return Number.parseInt(found?.[1], 10) || null;
  }
  const countdown = ({ wait }) => wait && seconds(text().match(wait) ?? source().match(wait));

  // --- the captcha ------------------------------------------------------------------------------

  /** Every frame of the page, those in closed shadow roots too (Turnstile's). */
  function* frames(root = document) {
    yield* root.querySelectorAll("iframe");
    for (const element of root.querySelectorAll("*")) {
      const shadow = element.openOrClosedShadowRoot;
      if (shadow) yield* frames(shadow);
    }
  }

  /** Whether a known one is answered: by the field nearest to it, its own; or, for a challenge,
   * which opens elsewhere on the page, by all of its kind there are. */
  function answered([frame, field]) {
    const up = (element) => element.parentElement ?? element.getRootNode().host;
    for (let at = up(frame); at && at !== document.body; at = up(at)) {
      const own = at.querySelectorAll(field);
      if (own.length) return [...own].some(({ value }) => value);
    }
    const all = [...document.querySelectorAll(field)];
    return all.length > 0 && all.every(({ value }) => value);
  }

  /** The captcha to be answered, if there's one: a known one's box (its challenge, the bigger,
   * once that's open), or the recipe's. */
  function asking() {
    let [found, at] = [null, null];
    for (const frame of frames()) {
      const field = KNOWN.find(([address]) => address.test(frame.src))?.[1];
      if (!field || HIDDEN.test(frame.src) || answered([frame, field])) continue;
      const place = seen(frame);
      const bigger = place && (!at || place.width * place.height > at.width * at.height);
      if (bigger && place.width >= 40 && place.height >= 40) [found, at] = [[frame, field], place];
    }
    const box = found?.[0] ?? (captcha.box ? find(captcha.box) : null) ?? null;
    if (box) asked = found;
    return box;
  }

  /** Where it is on the display, scrolled to if it's out of sight. */
  function show(box) {
    let { x, y, width, height } = box.getBoundingClientRect();
    if (y < 0 || x < 0 || y + height > innerHeight || x + width > innerWidth) {
      const block = height > innerHeight ? "start" : "center";
      box.scrollIntoView({ block, inline: "nearest", behavior: "instant" });
      ({ x, y, width, height } = box.getBoundingClientRect());
    }
    const [left, top] = [Math.max(0, x), Math.max(0, y)];
    const [right, bottom] = [Math.min(innerWidth, x + width), Math.min(innerHeight, y + height)];
    const [from, to] = [spot(left, top), spot(right, bottom)];
    const typing = [...box.querySelectorAll(FIELDS)].some(seen);
    return { x: from[0], y: from[1], width: to[0] - from[0], height: to[1] - from[1], typing };
  }

  // --- the steps --------------------------------------------------------------------------------

  /** Whether a person's click reaches an element, or the page is left, in that many ms. */
  function clicked(element, ms) {
    return new Promise((resolve) => {
      const done = (reached) => {
        removeEventListener("click", click, true);
        removeEventListener("pagehide", left, true);
        resolve(reached);
      };
      const click = (e) => e.isTrusted && e.composedPath().includes(element) && done(true);
      const left = () => done(true);
      addEventListener("click", click, true);
      addEventListener("pagehide", left, true);
      setTimeout(() => done(false), ms);
    });
  }

  async function press(step) {
    for (let tries = 0; tries < 6; tries++) {
      const element = find(step.press);
      if (!element) return; // (the page has moved on)
      element.scrollIntoView({ block: "center", inline: "nearest", behavior: "instant" });
      await sleep(200);
      const { x, y, width, height } = element.getBoundingClientRect();
      const within = (size) => size * (0.35 + 0.3 * Math.random());
      const wait = countdown(step);
      const reached = clicked(element, 2000);
      say({ press: spot(x + within(width), y + within(height)), step: step.name });
      if (await reached) {
        step.pressed = { at: Date.now(), times: (step.pressed?.times ?? 0) + 1 };
        busy = Date.now();
        if (wait) until = busy + 1000 * wait;
        say({ pressed: step.name, wait });
        return;
      }
    } // (else something was over it: an ad, gone with that click)
    stuck(`${step.name}: something is in its way`);
  }

  const mayPress = ({ pressed }) =>
    !pressed || (pressed.times < 3 && Date.now() > Math.max(pressed.at, until) + AGAIN);

  /** Does a step, if it applies: whether it did. */
  async function apply(step, waiting) {
    if (step.on && !step.on.test(location.href)) return false;
    const end = ["limit", "gone", "refused"].find((kind) => step[kind]);
    if (end) {
      const found = text().match(step[end]);
      if (!found) return false;
      over = true;
      const more = end === "limit" ? { seconds: seconds(found) ?? step.seconds ?? null } : {};
      say({ ended: end, step: step.name, text: found[0].slice(0, 500), ...more });
      return true;
    }
    if (!step.press) {
      const left = !step.told && countdown(step);
      if (left) {
        step.told = true;
        until = Date.now() + 1000 * left;
        say({ wait: left });
      }
      return false; // (the page counts by itself: the others may apply meanwhile)
    }
    // (a captcha is answered before anything's pressed)
    if (waiting || !mayPress(step) || !find(step.press)) return false;
    await press(step);
    return true;
  }

  async function look() {
    words = null;
    const box = asking();
    const place = box && show(box);
    if (JSON.stringify(place) !== shown) {
      if (shown !== "null" && !box && asked && answered(asked)) say({ solved: true });
      shown = JSON.stringify(place);
      say({ captcha: place });
    }
    if (box) busy = Date.now();
    for (const step of steps) if (await apply(step, box)) return;
    if (Date.now() > Math.max(busy, until) + PATIENCE) stuck("nothing on this page was a step");
  }

  /** Given up on, with the page as it is: a recipe is mended by it. */
  function stuck(why) {
    over = true;
    say({ stuck: why, html: source().slice(0, 3_000_000) });
  }

  async function start() {
    say({ page: { address: location.href, title: document.title } });
    if (new RegExp(RUN.recipe.pages, "i").test(location.href)) {
      const compiled = (step, key) => (step[key] ? { [key]: new RegExp(step[key], "i") } : {});
      steps = RUN.recipe.steps.map((step) =>
        Object.assign({ ...step }, ...RUN.patterns.map((key) => compiled(step, key))),
      );
    }
    while (!over) {
      try {
        await look();
      } catch (error) {
        stuck(`${error}`);
      }
      await sleep(TICK);
    }
  }

  // Once the page is read, or after a while: what's on it can keep it from ever being
  const read = new Promise((resolve) => {
    if (document.readyState === "loading") addEventListener("DOMContentLoaded", resolve);
    else resolve();
  });
  Promise.race([read, sleep(15_000)]).then(start);
})();
