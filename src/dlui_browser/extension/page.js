"use strict";
// What's done on the host's pages, by its recipe (docs/BROWSER.md): it looks at the page a few
// times a second, and does the first step that applies. It finds what to press and where the
// captcha is; the pressing is the driver's, by the display's own mouse. It runs in a world of its
// own, which the page doesn't see, and changes nothing in it.
//
// Once the recipe's stuck, the run is the user's to take over (if dl-ui holds it: else it's over),
// here and on the pages they go to: nothing's pressed then, and of the steps only those that end it
// apply (`limit`, `gone`, `refused`); what's told is where the page's text fields are, for a phone's
// keyboard to come up as one's tapped on its picture of the page.
/* global RUN */

(() => {
  const TICK = 250; // ms between two looks
  const PATIENCE = 45_000; // ms with nothing to do on a page, till it's given up on
  const AGAIN = 15_000; // ms till a button that did nothing is pressed again
  const CALM = 1000; // ms after a captcha is answered, till something's pressed: another may come
  const COMING = 20_000; // ms that one has to come, where its place is there
  const MOST = 3 << 20; // bytes of the page's source that are told: a line's never too long, then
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
  const SQUARE = 28; // px from the left of any of their boxes to tick, halfway down: its square
  // Where one is to be, once its own script has come and put it there
  const PLACE = ':is(.cf-turnstile, .g-recaptcha, .h-captcha)[data-sitekey]:not([data-size="invisible"])';
  const FIELDS = 'input:not([type]), input[type="text"], input[type="number"], input[type="tel"]';
  // What's typed into: where they are is told, once the run's the user's
  const TYPING = `${FIELDS}, input[type="email"], input[type="password"], input[type="search"],
    input[type="url"], textarea, [contenteditable]:not([contenteditable="false"])`;
  const MANY = 32; // text fields told, at most
  // A page that checks who comes, before the site's own: by its title, or by what's on it (Cloudflare,
  // DDoS-Guard, Anubis and the like), whatever its status says
  const CHECKING =
    /^\s*(just a moment|attention required|ddos-guard|checking your browser|making sure you.re not a bot|please wait a few moments|verifying you are human|sentinel captcha)/i;
  const CHECK = `#challenge-running, #challenge-stage, #challenge-form, #challenge-spinner, #cf-wrapper
    #challenge-error-text, #trk_jschal_js, #turnstile-wrapper, #ddg-captcha, #anubis_challenge`;
  const LOOKS = 3; // in a row that find nothing of a check, till the site has let us in

  const say = (what) => browser.runtime.sendMessage(what).catch(() => {});
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const began = Date.now();
  let steps = [];
  let busy = began; // when something last happened here
  let until = 0; // when the page's countdown ends
  let shown = "null"; // the captcha's box, as it was last said
  let asked = null; // the known one it was, if it was one: its frame, and its answer's field
  let last = 0; // when there was one last
  let words = null; // the page's text, as this look at it found it
  let title = null; // what it calls the file, as it was last said
  let over = false;
  let yours = false; // stuck: the user's, from now on
  let fielded = "[]"; // where its text fields are, as it was last said

  // --- the page ---------------------------------------------------------------------------------

  /** Where an element is on the page, if it's seen there. */
  function seen(element) {
    if (!element.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return null;
    const { x, y, width, height } = element.getBoundingClientRect();
    const there = x + width + scrollX > 0 && y + height + scrollY > 0;
    return width >= 4 && height >= 4 && there ? { x, y, width, height } : null;
  }

  const all = (selector) =>
    [...document.querySelectorAll(selector)].filter(
      (e) => !e.matches(':disabled, [aria-disabled="true"]') && seen(e),
    );
  const find = (selector) => all(selector)[0];
  /** What a step presses: of what its selector names, the first that says what it's to say. */
  const button = ({ press, says }) =>
    all(press).find((e) => !says || says.test((e.innerText || e.value || "").trim()));
  const text = () => (words ??= document.body?.innerText ?? "");
  const source = () => document.documentElement.outerHTML;

  /** The page's source, or as much of its start as can be told: by its bytes, as it's sent (JSON, in
   * UTF-8), since a letter may take up to six. */
  function excerpt() {
    const size = (text) => new TextEncoder().encode(JSON.stringify(text)).length;
    let html = source().slice(0, MOST).toWellFormed();
    for (let bytes = size(html); bytes > MOST; bytes = size(html)) {
      html = html.slice(0, Math.floor((html.length * MOST) / bytes)).toWellFormed();
    }
    return html;
  }

  /** A place in the window, as the display has it. */
  const spot = (x, y) =>
    [mozInnerScreenX + x, mozInnerScreenY + y].map((at) => Math.round(at * devicePixelRatio));

  /** Where on the display the page's text fields are, those a tap would reach (in view, and not
   * under something else), as boxes: x, y, width and height. (Where each is, first: most are out of
   * view, and that's the quickest to know.) */
  function typing() {
    const found = [];
    for (const field of document.querySelectorAll(TYPING)) {
      if (found.length === MANY) break;
      const { x, y, width, height } = field.getBoundingClientRect();
      const [left, top] = [Math.max(0, x), Math.max(0, y)];
      const [right, bottom] = [Math.min(innerWidth, x + width), Math.min(innerHeight, y + height)];
      if (right - left < 4 || bottom - top < 4) continue; // (out of view)
      if (field.matches(":disabled, :read-only")) continue;
      if (!field.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
      if (!hit || !(hit === field || field.contains(hit))) continue;
      const [[x0, y0], [x1, y1]] = [spot(left, top), spot(right, bottom)];
      found.push([x0, y0, x1 - x0, y1 - y0]);
    }
    return found;
  }

  /** The seconds a pattern found: its groups `days`, `hours`, `minutes` and `seconds`, or its first. */
  function seconds(found) {
    const { days, hours, minutes, seconds: rest } = found?.groups ?? {};
    if (days || hours || minutes || rest) {
      const all = 24 * Number(days ?? 0) + Number(hours ?? 0);
      return 3600 * all + 60 * Number(minutes ?? 0) + Number(rest ?? 0);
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
    const fields = [...document.querySelectorAll(field)];
    return fields.length > 0 && fields.every(({ value }) => value);
  }

  /** The captcha to be answered, if there's one: a known one's box (its challenge, the bigger,
   * once that's open), or what the recipe names, all of it. */
  function asking() {
    let [found, at] = [null, null];
    for (const frame of frames()) {
      const field = KNOWN.find(([address]) => address.test(frame.src))?.[1];
      if (!field || HIDDEN.test(frame.src) || answered([frame, field])) continue;
      const place = seen(frame);
      const bigger = place && (!at || place.width * place.height > at.width * at.height);
      if (bigger && place.width >= 40 && place.height >= 40) [found, at] = [[frame, field], place];
    }
    const parts = found ? [found[0]] : captcha.box ? all(captcha.box) : [];
    if (parts.length) asked = found;
    return parts.length ? parts : null;
  }

  /** Whether one is to come yet: its place is empty. */
  const coming = () =>
    Date.now() < began + COMING &&
    [...document.querySelectorAll(PLACE)].some(
      (place) => place.checkVisibility() && !place.querySelector('iframe, [name$="-response"]'),
    );

  /** What's around elements, with a little room where they're several. */
  function around(parts) {
    const boxes = parts.map((part) => part.getBoundingClientRect());
    const edge = parts.length > 1 ? 8 : 0;
    const x = Math.min(...boxes.map(({ left }) => left)) - edge;
    const y = Math.min(...boxes.map(({ top }) => top)) - edge;
    const width = Math.max(...boxes.map(({ right }) => right)) + edge - x;
    const height = Math.max(...boxes.map(({ bottom }) => bottom)) + edge - y;
    return { x, y, width, height };
  }

  /** Where it is on the display, scrolled to if it's out of sight. */
  function show(parts) {
    let { x, y, width, height } = around(parts);
    if (y < 0 || x < 0 || y + height > innerHeight || x + width > innerWidth) {
      const block = height > innerHeight ? "start" : "center";
      parts[0].scrollIntoView({ block, inline: "nearest", behavior: "instant" });
      if (parts.length > 1) {
        const top = around(parts).y - Math.max(0, (innerHeight - height) / 2);
        scrollBy({ top, behavior: "instant" });
      }
      ({ x, y, width, height } = around(parts));
    }
    const [left, top] = [Math.max(0, x), Math.max(0, y)];
    const [right, bottom] = [Math.min(innerWidth, x + width), Math.min(innerHeight, y + height)];
    const [from, to] = [spot(left, top), spot(right, bottom)];
    const own = (part) => (part.matches(FIELDS) ? [part] : [...part.querySelectorAll(FIELDS)].filter(seen));
    const fields = parts.flatMap(own);
    // (Another site's frame isn't seen into: the recipe says so, and there may be something in it)
    const typing = captcha.typing || fields.length > 0;
    const filled = fields.length ? fields.some(({ value }) => value) : captcha.typing;
    // (A visit's: the driver ticks it. Its challenge, once that's open, is taller by far)
    const tick = RUN.visit && asked && width >= 200 && height <= 100 ? spot(x + SQUARE, y + height / 2) : null;
    return { x: from[0], y: from[1], width: to[0] - from[0], height: to[1] - from[1], typing, filled, tick };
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
      const element = button(step);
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
        say({ pressed: step.name, wait, alone: step.alone });
        return;
      }
    } // (else something was over it: an ad, gone with that click)
    stuck(`${step.name}: another element covers it`);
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
        say({ wait: left, alone: step.alone });
      }
      return false; // (the page counts by itself: the others may apply meanwhile)
    }
    // (a captcha is answered before anything's pressed)
    if (waiting || !mayPress(step) || !button(step)) return false;
    await press(step);
    return true;
  }

  /** The captcha on the page, if there's one to be answered: told each time it changes. */
  function captchaNow() {
    const parts = asking();
    const place = parts && show(parts);
    if (JSON.stringify(place) !== shown) {
      if (shown !== "null" && !parts && asked && answered(asked)) say({ solved: true });
      shown = JSON.stringify(place);
      say({ captcha: place });
    }
    if (parts) busy = last = Date.now();
    return parts;
  }

  async function look() {
    words = null;
    const named = RUN.recipe.title && find(RUN.recipe.title)?.textContent.replace(/\s+/g, " ").trim();
    if (named && named !== title) say({ title: (title = named).slice(0, 300) });
    const parts = captchaNow();
    const waiting = parts || Date.now() < last + CALM || coming();
    for (const step of steps) if (await apply(step, waiting)) return;
    if (Date.now() > Math.max(busy, until) + PATIENCE) stuck("no recipe step matched this page");
  }

  /** Whether this page checks who comes, rather than being the site's own. */
  const checking = (turned) => turned || CHECKING.test(document.title) || !!document.querySelector(CHECK);

  /** A site that checks who comes: its own scripts see to that, or its captcha, which the driver ticks
   * if that's all there is to it, and shows the user if it isn't. It's let us in once its page isn't one
   * that checks; one that goes on checking (``since`` when, however many pages it takes for it) doesn't. */
  async function visit(turned, since) {
    busy = since;
    for (let clear = 0; !over && !yours; await sleep(TICK)) {
      if (!checking(turned)) {
        if (++clear < LOOKS) continue;
        over = true;
        say({ in: true });
        return;
      }
      clear = 0;
      captchaNow();
      if (Date.now() > busy + PATIENCE) stuck("the site blocked the browser");
    }
  }

  /** Given up on, with the page as it is: a recipe is mended by it. The user's from then on. */
  function stuck(why) {
    yours = true;
    say({ stuck: why, html: excerpt() });
  }

  /** The user's: the steps that end it, looked for (or a site's having let them in), and where the
   * page's text fields are, told as they change; nothing else. */
  async function takenOver(turned) {
    const ends = steps.filter((step) => ["limit", "gone", "refused"].some((kind) => step[kind]));
    while (!over) {
      words = null;
      try {
        if (RUN.visit && !checking(turned)) return say({ in: true });
        for (const step of ends) if (await apply(step, true)) return;
        const fields = typing();
        const now = JSON.stringify(fields);
        if (now !== fielded) {
          fielded = now;
          say({ fields });
        }
      } catch {
        // (the page's own doing, as it changes under it: the next look's)
      }
      await sleep(TICK);
    }
  }

  async function start() {
    say({ page: { address: location.href, title: document.title.slice(0, 1000) } });
    if (new RegExp(RUN.recipe.pages, "i").test(location.href)) {
      const compiled = (step, key) => (step[key] ? { [key]: new RegExp(step[key], "i") } : {});
      steps = RUN.recipe.steps.map((step) =>
        Object.assign({ ...step }, ...RUN.patterns.map((key) => compiled(step, key))),
      );
    }
    yours = (await browser.runtime.sendMessage({ taken: true }).catch(() => false)) === true;
    const { turned, since } = RUN.visit ? await browser.runtime.sendMessage({ turned: true }) : {};
    if (RUN.visit && !yours) await visit(turned, since);
    while (!over && !yours) {
      try {
        await look();
      } catch (error) {
        stuck(`${error}`);
      }
      await sleep(TICK);
    }
    if (yours) await takenOver(turned);
  }

  // (its tab's come into view again: they're said anew, those of the one before being gone)
  browser.runtime.onMessage.addListener(() => void (fielded = "[]"));

  // Once the page is read, or after a while: what's on it can keep it from ever being
  const read = new Promise((resolve) => {
    if (document.readyState === "loading") addEventListener("DOMContentLoaded", resolve);
    else resolve();
  });
  Promise.race([read, sleep(15_000)]).then(start);
})();
