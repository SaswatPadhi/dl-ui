"use strict";
// What's done on the host's pages, by its plugin (docs/BROWSER.md): it looks at the page a few
// times a second, and does the first step that applies. It finds what to press and where the
// captcha is; the pressing is the driver's, by the display's own mouse. It runs in a world of its
// own, which the page doesn't see, and changes nothing in it.
//
// Once the plugin's stuck, the run is the user's to take over (if dl-ui holds it: else it's over),
// here and on the pages they go to: nothing's pressed then, and of the steps only those that end it
// apply (`limit`, `gone`, `refused`); what's told is where the page's text fields are, for a phone's
// keyboard to come up as one's tapped on its picture of the page, and what's to be outlined on that.
/* global RUN, howLong, onDisplay, PATIENT, SEEN */

(() => {
  const TICK = 250; // ms between two looks
  const PATIENCE = 45_000; // ms with nothing to do on a page, till it's given up on
  const AGAIN = 15_000; // ms till a button that did nothing is pressed again
  const CALM = 1000; // ms after a captcha is answered, till something's pressed: another may come
  const COMING = 20_000; // ms that one has to come, where its place is there
  const MOST = 3 << 20; // bytes of the page's source that are told: a line's never too long, then
  const { captcha } = RUN.plugin;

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
  // Where one is to be, once its own script has come and put it there
  const PLACE = ':is(.cf-turnstile, .g-recaptcha, .h-captcha)[data-sitekey]:not([data-size="invisible"])';
  const FIELDS = 'input:not([type]), input[type=""], input[type="text" i], input[type="number" i], input[type="tel" i]';
  const TYPABLE = new Set(["text", "search", "email", "password", "url", "tel", "number"]);
  // What's typed into: where they are is told, once the run's the user's
  const TYPING = 'input, textarea, [contenteditable]:not([contenteditable="false" i])';
  const MANY = 32; // text fields told, at most

  // Tells the driver. The answer to what's to be done is `false` while that has to wait (background.js)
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
  let marked = "[]"; // and what's to be outlined: what the plugin does, or once it's stuck, what's found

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
  const button = ({ press, close, says }) =>
    all(press ?? close).find((e) => !says || says.test((e.innerText || e.value || "").trim()));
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

  /** Tells where the page's text fields are, while the user's hand may go to them, as that changes. */
  function fields(all) {
    if (JSON.stringify(all) === fielded) return;
    fielded = JSON.stringify(all);
    say({ fields: all });
  }

  /** Tells what's to be outlined, as that changes. */
  function mark(marks) {
    if (JSON.stringify(marks) === marked) return;
    marked = JSON.stringify(marks);
    say({ marks });
  }

  /** The countdown that's waited for, where the page has it. */
  function counting() {
    const count = SEEN.marks().find(({ as }) => as === "count"), left = Math.round((until - Date.now()) / 1000);
    return count ? [count] : left > 0 ? [{ as: "count", box: null, seconds: left }] : [];
  }

  /** A place in the window, as the display has it. */
  const spot = (x, y) =>
    [mozInnerScreenX + x, mozInnerScreenY + y].map((at) => Math.round(at * devicePixelRatio));

  /** A same-origin iframe's document and content box (in its parent's viewport); null if cross-origin. */
  function frameBox(frame) {
    let doc;
    try {
      doc = frame.contentDocument;
    } catch {
      return null;
    }
    const view = frame.ownerDocument?.defaultView;
    if (!doc?.documentElement || !view) return null;
    const r = frame.getBoundingClientRect(), cs = view.getComputedStyle(frame), n = (s) => parseFloat(s) || 0;
    const x = r.x + n(cs.borderLeftWidth) + n(cs.paddingLeft);
    const y = r.y + n(cs.borderTopWidth) + n(cs.paddingTop);
    const { clientWidth, clientHeight } = doc.documentElement;
    return {
      doc,
      x,
      y,
      right: Math.min(r.right - n(cs.borderRightWidth) - n(cs.paddingRight), clientWidth ? x + clientWidth : Infinity),
      bottom: Math.min(r.bottom - n(cs.borderBottomWidth) - n(cs.paddingBottom), clientHeight ? y + clientHeight : Infinity),
    };
  }

  /** Whether a tap at viewport point (x, y) reaches ``field`` (or its label), drilling through shadow
   * roots and same-origin iframes so overlays over any of them still block it. */
  function reaches(field, x, y) {
    let root = document, ox = 0, oy = 0, hit = null;
    for (let depth = 0; depth < 16; depth++) {
      const next = root.elementFromPoint?.(x - ox, y - oy);
      if (!next || next === hit) return false;
      hit = next;
      if (hit === field || field.contains(hit) || hit.closest("label")?.control === field) return true;
      if (hit.openOrClosedShadowRoot) root = hit.openOrClosedShadowRoot;
      else if (hit.localName === "iframe") {
        const inner = frameBox(hit);
        if (!inner) return false;
        [ox, oy, root] = [ox + inner.x, oy + inner.y, inner.doc];
      } else return false;
    }
    return false;
  }

  /** Where on the display the page's text fields are, those a tap would reach (in view, and not
   * under something else), as boxes: x, y, width and height — including Shadow DOM and same-origin
   * iframes. (Where each is, first: most are out of view, and that's the quickest to know.) */
  function collect(root, ox, oy, clip, found, depth = 0) {
    if (depth >= 8 || found.length >= MANY) return;
    for (const field of root.querySelectorAll(TYPING)) {
      if (found.length >= MANY) return;
      const ok = field.localName === "input" ? TYPABLE.has(field.type) : field.localName === "textarea" || field.isContentEditable;
      if (!ok) continue;
      const { x, y, width, height } = field.getBoundingClientRect();
      const [left, top] = [Math.max(clip[0], ox + x), Math.max(clip[1], oy + y)];
      const [right, bottom] = [Math.min(clip[2], ox + x + width), Math.min(clip[3], oy + y + height)];
      if (right - left < 4 || bottom - top < 4) continue; // (out of view)
      if (field.matches(":disabled, :read-only")) continue;
      if (!field.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      const my = (top + bottom) / 2;
      if (![0.5, 0.25, 0.75].some((f) => reaches(field, left + (right - left) * f, my))) continue;
      const [[x0, y0], [x1, y1]] = [spot(left, top), spot(right, bottom)];
      found.push([x0, y0, x1 - x0, y1 - y0]);
    }
    if (found.length >= MANY) return;
    for (const frame of root.querySelectorAll("iframe")) {
      if (found.length >= MANY) return;
      if (!frame.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      const inner = frameBox(frame);
      if (!inner) continue;
      const [fx, fy] = [ox + inner.x, oy + inner.y];
      const fClip = [Math.max(clip[0], fx), Math.max(clip[1], fy), Math.min(clip[2], ox + inner.right), Math.min(clip[3], oy + inner.bottom)];
      if (fClip[2] - fClip[0] >= 4 && fClip[3] - fClip[1] >= 4) collect(inner.doc, fx, fy, fClip, found, depth + 1);
    }
    for (const element of root.querySelectorAll("*")) {
      if (found.length >= MANY) return;
      if (element.openOrClosedShadowRoot) collect(element.openOrClosedShadowRoot, ox, oy, clip, found, depth + 1);
    }
  }

  function typing() {
    const found = [];
    collect(document, 0, 0, [0, 0, innerWidth, innerHeight], found);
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
  const even = (one) => one.replace(/[^\S\n]+/g, " ").trim(); // (its spaces plain ones, and one at a time)

  /** What a step's words (``key``) find on the page, and how long that says, by the pattern's groups. In the elements
   * that its ``in`` names, it's the line that has them (of the least of those), and how long is read as anybody
   * would. */
  function says(step, key) {
    const parts = step.in && step.in !== "body" ? [...document.querySelectorAll(step.in)].filter(seen) : null;
    const all = parts?.map((e) => even(e.innerText ?? "")) ?? [step.in ? even(text()) : text()];
    const whole = all.filter((one) => step[key].test(one)).sort((a, b) => a.length - b.length)[0];
    const found = whole?.match(step[key]);
    if (!found || !step.in) return found && { text: found[0], seconds: seconds(found) };
    const line = whole.split("\n").find((one) => step[key].test(one)) ?? found[0], count = key === "wait";
    const near = () => howLong(line, count) ?? (step.in === "body" ? null : howLong(whole, count));
    return { text: line, seconds: seconds(found) ?? howLong(found[0]) ?? near() };
  }
  function countdown(step) {
    if (!step.wait) return null;
    if (!step.in) return seconds(text().match(step.wait) ?? source().match(step.wait));
    const left = says(step, "wait")?.seconds;
    return left <= PATIENT ? left : null; // (else it's the host's limit, in the same place)
  }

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
   * once that's open), or what the plugin names, all of it. */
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
    // (Another site's frame isn't seen into: the plugin says so, and there may be something in it)
    const typing = captcha.typing || fields.length > 0;
    const filled = fields.length ? fields.some(({ value }) => value) : captcha.typing;
    return { x: from[0], y: from[1], width: to[0] - from[0], height: to[1] - from[1], typing, filled };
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
      const at = spot(x + within(width), y + within(height));
      const words = (element.innerText || element.value || element.ariaLabel || element.title || "").trim();
      mark([{ as: step.close ? "close" : "press", box: onDisplay(element), text: words.split("\n")[0].slice(0, 60) }]);
      if ((await say({ press: at, step: step.name })) === false) return;
      if (await reached) {
        step.pressed = { at: Date.now(), times: (step.pressed?.times ?? 0) + 1 };
        busy = Date.now();
        if (wait) until = busy + 1000 * wait;
        say({ pressed: step.name, wait, alone: step.alone });
        return;
      }
    } // (else something was over it: an ad, gone with that click)
    await stuck(`${step.name}: another element covers it`);
  }

  const mayPress = ({ pressed }) =>
    !pressed || (pressed.times < 3 && Date.now() > Math.max(pressed.at, until) + AGAIN);

  /** Does a step, if it applies: whether it did. */
  async function apply(step, waiting) {
    if (step.on && !step.on.test(location.href)) return false;
    const end = ["limit", "gone", "refused"].find((kind) => step[kind]);
    if (end) {
      const found = says(step, end);
      if (!found) return false;
      const more = end === "limit" ? { seconds: found.seconds ?? step.seconds ?? null } : {};
      const element = step.in ? find(step.in) : SEEN.holder(found.text);
      if (!yours) mark([{ as: end, box: element && element !== document.body ? onDisplay(element) : null, ...more }]);
      if (element && !step.in) more.by = SEEN.named(element);
      over = (await say({ ended: end, step: step.name, text: found.text.slice(0, 500), ...more })) !== false;
      return true;
    }
    if (!step.press && !step.close) {
      const left = !step.told && countdown(step);
      if (left) {
        step.told = true;
        until = Date.now() + 1000 * left;
        say({ wait: left, alone: step.alone });
      }
      return false; // (the page counts by itself: the others may apply meanwhile)
    }
    // (a captcha is answered before anything's pressed, but what closes a box over the page, and it)
    if ((waiting && !step.close) || !mayPress(step) || !button(step)) return false;
    await press(step);
    return true;
  }

  async function look() {
    words = null;
    const named = RUN.plugin.title && find(RUN.plugin.title)?.textContent.replace(/\s+/g, " ").trim();
    if (named && named !== title) say({ title: (title = named).slice(0, 300) });
    const parts = asking();
    const place = parts && show(parts);
    if (JSON.stringify(place) !== shown) {
      if (shown !== "null" && !parts && asked && answered(asked)) say({ solved: true });
      shown = JSON.stringify(place);
      say({ captcha: place });
    }
    if (parts) busy = last = Date.now();
    mark(place ? [{ as: "captcha", box: [place.x, place.y, place.width, place.height] }] : counting());
    fields(parts ? typing() : []);
    const waiting = parts || Date.now() < last + CALM || coming();
    for (const step of steps) if (await apply(step, waiting)) return;
    if (Date.now() > Math.max(busy, until) + PATIENCE) await stuck("no plugin step matched this page");
  }

  /** Given up on, with the page as it is: a plugin is mended by it. The user's from then on. */
  async function stuck(why) {
    busy = Date.now();
    yours = (await say({ stuck: why, html: excerpt() })) !== false;
  }

  /** The user's: the steps that end it, looked for, and where the page's text fields are, and what's to be
   * outlined, told as they change; nothing else. */
  async function takenOver() {
    const ends = steps.filter((step) => ["limit", "gone", "refused"].some((kind) => step[kind]));
    let scrolled = 0;
    const onScroll = () => {
      if (scrolled) return;
      scrolled = setTimeout(() => {
        scrolled = 0;
        if (over) return;
        try {
          fields(typing());
        } catch {
          // (the page's own doing, as it changes under it: the next look's)
        }
      }, 100);
    };
    addEventListener("scroll", onScroll, { capture: true, passive: true });
    try {
      while (!over) {
        words = null;
        try {
          for (const step of ends) if (await apply(step, true)) return;
          fields(typing());
          mark(SEEN.marks());
        } catch {
          // (the page's own doing, as it changes under it: the next look's)
        }
        await sleep(TICK);
      }
    } finally {
      removeEventListener("scroll", onScroll, true);
      clearTimeout(scrolled);
    }
  }

  async function start() {
    say({ page: { address: location.href, title: document.title.slice(0, 1000) } });
    if (new RegExp(RUN.plugin.pages, "i").test(location.href)) {
      const compiled = (step, key) => (step[key] ? { [key]: new RegExp(step[key], "i") } : {});
      steps = RUN.plugin.steps.map((step) =>
        Object.assign({ ...step }, ...RUN.patterns.map((key) => compiled(step, key))),
      );
    }
    yours = (await browser.runtime.sendMessage({ taken: true }).catch(() => false)) === true;
    while (!over && !yours) {
      try {
        await look();
      } catch (error) {
        await stuck(`${error}`);
      }
      await sleep(TICK);
    }
    if (yours) await takenOver();
  }

  // (its tab's come into view again: what's there is said anew, that of the one before being gone)
  browser.runtime.onMessage.addListener(({ again }) => {
    if (again) [fielded, marked, shown, title] = ["[]", "[]", "null", null];
  });

  // Once the page is read, or after a while: what's on it can keep it from ever being
  const read = new Promise((resolve) => {
    if (document.readyState === "loading") addEventListener("DOMContentLoaded", resolve);
    else resolve();
  });
  Promise.race([read, sleep(15_000)]).then(start);
})();
