"use strict";
// Records what happens on the pages of a run, whoever goes through them, so that dl-ui can make a plugin of what the
// user did, and try plugins on it (docs/BROWSER.md, "seen"): the buttons and links there are, with what they're in,
// as they come and go; what's pressed, and what that takes off the page; which fields are typed in, never what; the
// page's text; countdowns; known captchas; and elements that show a file's name. It looks at the page a few times a
// second and changes nothing on it. Once the run is the user's, it also says what's to be outlined there (`marks`), and
// what's at a place on the page, for them to say what that is (`at`).
/* global RUN, howLong, onDisplay, PATIENT, SEEN */

(() => {
  if (RUN.browse) return;
  const TICK = 250; // ms between two looks
  const SETTLED = 700; // ms after a press until what it took off the page is told
  const MOST = 400; // buttons and links in a look, at most
  const DEEP = 12; // ancestors described, at most
  const LONG = 200; // characters of a sentence, or of an attribute, at most
  const FAR = 480; // of an element's place on the page, from its nearest part on
  const LINES = 2000; // of a page's text, at most
  const CHANGES = 8; // times that an element's told anew as its attributes change, at most
  const STAYS = 3000; // ms that a line that may end it is there before it's outlined
  const LONGEST = 172_800; // seconds of a host's limit: more are how long files are kept, say
  // Words of one, which tell it from other times on a page ("Uploaded 2 hours ago")
  const LIMIT = /\b(wait|limit|again|back|next|reached|exceeded|remaining|delay|(available|download) in)\b/i;
  // Words of a removed file's page, as hosts have them; not of a rule ("Files are deleted after 30 days"), a condition, a
  // question, or of what else can be missing
  const THING = "(file|link|page|video|folder|content)";
  const GONE = new RegExp([
    String.raw`\b(not (\w+ )?(found|exist)|(\w+n['’]t|can ?not) (\w+ )?(find|found|exist)|no longer (\w+ )?(exists?|available)|no such file`,
    String.raw`(was|were|been|got) (\w+ )?(removed|deleted|disabled|suspended|banned|taken down)|(deleted|removed) (this|the) \w+|took .{0,60} down`,
    String.raw`${THING}\b.{0,40}(\bnot (\w+ )?available|n['’]t available|\bunavailable|\bis gone|\b(deleted|removed|expired|dead))`,
    String.raw`(invalid|expired|dead) (\w+ )?(file|link))\b(?! (after|if|when))|^\W*(error )?404\b`,
  ].join("|"), "i");
  const ELSE = /^\W*if\b|\?|\b(preview|session)\b/i;
  const BUTTONS = `a, button, summary, label, input:is([type="submit"], [type="button"], [type="image"], [type="radio"],
    [type="checkbox"]), [role="button"], [role="link"], [onclick]`;
  const FIELDS = `input:not([type]), input:is([type="text"], [type="number"], [type="tel"], [type="email"], [type="url"],
    [type="search"], [type="password"]), textarea`;
  const NAMED = "h1, h2, h3, h4, h5, p, b, strong, span, div, td, a, li, dd"; // what may show a file's name
  // Known captchas' frames, by their addresses, and the fields their answers go to (as in page.js)
  const CAPTCHAS = [
    ["reCAPTCHA", /^https?:\/\/www\.(google\.com|recaptcha\.net)\/recaptcha\/(api2|enterprise)\/(anchor|bframe)/,
      '[name="g-recaptcha-response"]'],
    ["hCaptcha", /^https?:\/\/([\w-]+\.)*hcaptcha\.com\/captcha\//, '[name="h-captcha-response"]'],
    ["Turnstile", /^https?:\/\/challenges\.cloudflare\.com\//, '[name="cf-turnstile-response"]'],
  ];
  const HIDDEN = /[?&#](size=invisible|frame=checkbox-invisible)/;
  // Class names that say how an element looks, not what it's for
  const STYLE = /^(btn|button|col|row|[mp][trblxyse]?|[wh]|d|text|font|fw|fs|rounded|bg|border|flex|align|justify|float|active|disabled|clearfix|container|content|position|shadow|sm|md|lg|xl)([-_]|$)/i;

  const doc = Math.random().toString(36).slice(2, 10); // this page's own name
  const say = (what) => browser.runtime.sendMessage({ seen: { t: Date.now(), ...what, doc } }).catch(() => {});

  // --- elements ---------------------------------------------------------------------------------

  const numbers = new WeakMap(); // each element's number, by which later messages name it
  let count = 0;
  const number = (element) => numbers.get(element) ?? (numbers.set(element, ++count), count);

  /** Where an element is on the page, if it can be seen (as page.js has it). */
  function box(element) {
    if (!element.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return null;
    const { x, y, width, height } = element.getBoundingClientRect();
    const there = x + width + scrollX > 0 && y + height + scrollY > 0;
    return width >= 4 && height >= 4 && there ? { x, y, width, height } : null;
  }
  const enabled = (element) => !element.matches(':disabled, [aria-disabled="true"]');
  const printed = (element) => (element.innerText || element.value || "").trim(); // (as page.js reads it)
  /** What an element says; an icon, what describes it. */
  const words = (element) =>
    printed(element) || (element.alt || element.getAttribute("aria-label") || element.title || "").trim();

  /** Whether a name was given by a person ("regular-download"), not made by a program ("css-1x9d3k"): of words,
   * each with a number of one or two digits after it, if any. */
  function given(name) {
    if (!name || name.length > 40 || !/^([a-z]*\d{0,2}([_-]|$))+$/i.test(name) || /^(css|sc|jsx|svelte)-/.test(name)) return false;
    const parts = name.match(/[A-Z]?[a-z]+|[A-Z]+/g) ?? [];
    return parts.some((part) => part.length > 2) && parts.every((part) => part.length < 4 || /[aeiouy]/i.test(part));
  }

  /** CSS selectors that an element matches, the most telling first; its tag alone is last. */
  function selectors(element) {
    const tag = element.localName, own = [], within = [], looks = [];
    const attributes = (e, before = "") => [
      ...(given(e.dataset?.testid) ? [`[data-testid="${e.dataset.testid}"]`] : []),
      ...(given(e.id) ? [`#${e.id}`] : []),
      ...(given(e.getAttribute("name")) ? [`${before || e.localName}[name="${e.getAttribute("name")}"]`] : []),
    ];
    own.push(...attributes(element));
    for (const name of element.classList) if (given(name)) (STYLE.test(name) ? looks : own).push(`${tag}.${name}`);
    for (let at = element.parentElement, deep = 0; at && at !== document.body && deep < DEEP && within.length < 3; at = at.parentElement, deep++) {
      within.push(...attributes(at).map((selector) => `${selector} ${tag}`));
      const named = [...at.classList].find((name) => given(name) && !STYLE.test(name));
      if (named) within.push(`${at.localName}.${named} ${tag}`);
    }
    return [...new Set([...own, ...within, ...looks, tag])];
  }

  /** The words a button starts with: its first line, up to a number, which may be another the next time. */
  function start(element) {
    const found = printed(element).split(/\s*[\d~|([:\n]/, 1)[0].trim().slice(0, 40).trim();
    return found.length > 1 ? found : null;
  }
  const escaped = (text) => text.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");

  /** Steps that press this element and no other as the page is now, the most telling first: found as page.js finds
   * what a step presses, by a selector, and by the words the element starts with. */
  function steps(element) {
    const says = start(element), found = [];
    for (const press of selectors(element)) {
      const all = [...document.querySelectorAll(press)].filter((e) => enabled(e) && box(e));
      const alone = /^(#|\[)[^ ]+$/.test(press); // (a name of its own needs no words)
      if (alone && all[0] === element) found.push({ press });
      if (!says) {
        if (!alone && all[0] === element) found.push({ press });
        continue;
      }
      const pattern = new RegExp(`^${escaped(says)}`, "i");
      if (all.find((e) => pattern.test(printed(e))) === element) found.push({ press, says: pattern.source });
    }
    return found;
  }

  /** The step of the plugin that would press this element, by its name. */
  const step = (element) => RUN.plugin.steps.find(({ press, close, says }) => {
    const all = press || close ? [...document.querySelectorAll(press ?? close)].filter((e) => enabled(e) && box(e)) : [];
    return all.find((e) => !says || new RegExp(says, "i").test(printed(e))) === element;
  })?.name;

  /** What tells an element from others, for the ones that could be pressed. */
  function about(element) {
    const link = element.closest("a[href]");
    let leads;
    try {
      const to = link && new URL(link.href);
      leads = to ? (/^https?:$/.test(to.protocol) ? to.href.slice(0, 300) : "") : undefined;
    } catch {
      // (its address isn't one)
    }
    const type = element.getAttribute("type") ?? undefined, says = printed(element).slice(0, 120);
    const label = says ? undefined : words(element).slice(0, 120) || undefined;
    return { tag: element.localName, type, says, label, names: selectors(element), leads };
  }

  const TOLD = ({ name, value }) => !/^(style$|on)/.test(name) && value.length <= LONG; // (attributes)
  let placed = new WeakMap(); // elements told as `nodes`: how many times
  const moved = new WeakSet(); // those whose attributes have changed since
  new MutationObserver((all) => {
    for (const { target, attributeName: name } of all) if (name !== "style" && placed.get(target) < CHANGES) moved.add(target);
  }).observe(document, { attributes: true, subtree: true });

  /** What's to be told of where an element is: the number of its parent, its tag and its attributes, and the same of
   * all that it's in, but for those told already. */
  function place(element, nodes = {}) {
    for (let at = element; at; at = at.parentElement) {
      if (placed.has(at) && !moved.delete(at)) continue;
      placed.set(at, (placed.get(at) ?? 0) + 1);
      const attributes = Object.fromEntries([...at.attributes].filter(TOLD).map(({ name, value }) => [name, value]));
      nodes[number(at)] = [at.parentElement ? number(at.parentElement) : 0, at.localName, attributes];
    }
    return nodes;
  }

  /** An element and those it's in, below the page's body: where one is over the page, whether it covers the middle
   * of the window, its size, and a selector that finds it alone. */
  function chain(element) {
    const all = [];
    for (let at = element; at && at !== document.body && all.length < DEEP; at = at.parentElement) {
      const { left, top, right, bottom, width, height } = at.getBoundingClientRect();
      const [x, y] = [innerWidth / 2, innerHeight / 2];
      all.push({
        n: number(at),
        size: [Math.round(width), Math.round(height)],
        over: /^(fixed|absolute|sticky)$/.test(getComputedStyle(at).position) && left < x && right > x && top < y && bottom > y,
        by: selectors(at).slice(0, -1).find((selector) => document.querySelector(selector) === at),
        captcha: /captcha/i.test(`${at.id} ${at.className} ${at.getAttribute("name") ?? ""} ${at.getAttribute("src") ?? ""}`),
      });
    }
    return all;
  }

  /** A selector that finds an element alone: the most telling one, if it has a name; or else its place in the nearest
   * part around it that has. */
  function named(element) {
    if (element === document.body) return "body";
    const own = selectors(element).slice(0, -1).find((selector) => document.querySelectorAll(selector).length === 1);
    if (own) return own;
    const { parentElement: around } = element;
    const place = `${named(around)} > :nth-child(${[...around.children].indexOf(element) + 1})`;
    return place.length > FAR ? place.slice(place.indexOf(" > ", place.length - FAR) + 3) : place;
  }

  /** The smallest element with a line of the page's text in it; with ``value``, the smallest part of it that says so
   * many seconds. */
  function holder(line, value) {
    const into = (at, has) => {
      for (let next = at; next; next = [...at.children].find((e) => box(e) && has(e.innerText ?? ""))) at = next;
      return at;
    };
    const all = into(document.body, (text) => text.includes(line));
    return value === undefined ? all : into(all, (text) => howLong(text, true) === value);
  }

  // --- what's there to be pressed -----------------------------------------------------------------

  const told = new Map(); // elements described already: their numbers, and the words they had
  let shown = "";

  function look() {
    const on = [], fresh = {}, nodes = {};
    for (const element of document.querySelectorAll(BUTTONS)) {
      if (!enabled(element) || !box(element)) continue;
      const n = number(element), says = words(element).slice(0, 120);
      on.push(n);
      if (told.get(n) !== says) {
        told.set(n, says);
        fresh[n] = about(element);
      }
      place(element, nodes);
      if (on.length === MOST) break;
    }
    const now = on.join();
    if (now === shown && !Object.keys(fresh).length && !Object.keys(nodes).length) return;
    shown = now;
    say({ k: "look", on, fresh, nodes });
  }

  // --- the page's text, and countdowns ------------------------------------------------------------

  const read = new Set(); // lines told, but for their numbers
  const lines = new Map(); // a line of the page's text, by its words: the number it had, and since when
  const falling = new Set(); // those that turned out to count down
  const counting = new Set(); // selectors for the elements that do
  let ends = new Map(); // lines that may end it, by their words: as what, since when, and what they say

  /** What a line of the page may be: its host's limit, or that the file's gone. */
  function may(line) {
    const long = LIMIT.test(line) ? howLong(line) : null;
    if (long >= PATIENT && long <= LONGEST) return "limit"; // (less: a countdown, which may not have begun)
    return GONE.test(line) && !ELSE.test(line) ? "gone" : null;
  }

  /** Tell of an element that counts down: how it's found, and what it says by itself. */
  function counts(element, about) {
    const by = element === document.body ? undefined : named(element);
    if (by) counting.add(by);
    say({ k: "count", ...about, by, says: by && printed(element).slice(0, LONG) });
  }

  /** Tell the lines of text that are new, and one whose time goes down by about a second a second. */
  function text() {
    const now = Date.now(), fresh = [], there = new Map();
    for (const line of (document.body?.innerText ?? "").split("\n")) {
      const key = line.replace(/\d+/g, "#").trim();
      if (!key || line.length > LONG) continue;
      if (!read.has(key) && read.size < LINES) {
        read.add(key);
        fresh.push(line.trim());
      }
      const value = howLong(line, true), before = lines.get(key), as = may(line);
      if (as) there.set(key, { since: now, ...ends.get(key), as, line: line.trim(), value });
      if (value === null || falling.has(key)) continue;
      if (!before || value > before.last) lines.set(key, { line: line.trim(), from: value, last: value, at: now, falls: 0 });
      else if (value < before.last) {
        const [fell, took] = [before.from - value, (now - before.at) / 1000];
        before.last = value;
        if (++before.falls < 2 || fell > took + 2 || fell < took / 2 - 1) continue;
        falling.add(key);
        counts(holder(line.trim(), value), { line: before.line, from: Math.round(before.from), at: before.at });
      }
    }
    ends = there;
    if (fresh.length) say({ k: "text", lines: fresh });
  }

  /** What's to be outlined, once the run is the user's: the countdown there is; or else what may be the host's limit
   * (not a countdown yet, or one for longer than anybody waits here), and that the file's gone, a line of each. */
  Object.assign(SEEN, { holder, named });
  SEEN.marks = () => {
    const [count] = [...counting].map((by) => document.querySelector(by)).filter((e) => e && box(e))
      .map((e) => ({ as: "count", box: onDisplay(e), seconds: howLong(e.innerText, true) }))
      .filter(({ seconds }) => seconds > 0 && seconds <= PATIENT).sort((a, b) => a.seconds - b.seconds);
    if (count) return [count];
    return ["limit", "gone"].flatMap((kind) => {
      const one = [...ends].find(([key, { as, since, value }]) =>
        as === kind && Date.now() - since >= STAYS && !(falling.has(key) && value <= PATIENT))?.[1];
      if (!one) return [];
      if (!one.element?.isConnected) one.by = named(one.element = holder(one.line));
      return [{ as: kind, box: onDisplay(one.element), seconds: howLong(one.line), text: one.line, by: one.by }];
    });
  };

  // --- known captchas -----------------------------------------------------------------------------

  /** Every frame of the page, those in closed shadow roots too. */
  function* frames(root = document) {
    yield* root.querySelectorAll("iframe");
    for (const element of root.querySelectorAll("*")) {
      const shadow = element.openOrClosedShadowRoot;
      if (shadow) yield* frames(shadow);
    }
  }

  let asked = "";
  function captcha() {
    let found = { kind: null };
    for (const frame of frames()) {
      const known = CAPTCHAS.find(([, address]) => address.test(frame.src)), place = known && box(frame);
      if (!place || place.width < 40 || place.height < 40 || HIDDEN.test(frame.src)) continue;
      found = { kind: known[0], answered: [...document.querySelectorAll(known[2])].some(({ value }) => value) };
    }
    const now = JSON.stringify(found);
    if (now === (asked || '{"kind":null}')) return;
    asked = now;
    say({ k: "captcha", ...found });
  }

  // --- files' names -------------------------------------------------------------------------------

  let titles = "";
  function names() {
    const all = [];
    for (const element of document.querySelectorAll(NAMED)) {
      if (element.children.length > 2 || all.length === 60) continue;
      const text = element.textContent.replace(/\s+/g, " ").trim();
      if (text.length < 4 || text.length > 260 || !/\.[a-z\d]{2,5}\b/i.test(text) || !box(element)) continue;
      const by = selectors(element).slice(0, -1).find((selector) => [...document.querySelectorAll(selector)].find(box) === element);
      if (by) all.push({ text, by });
    }
    const now = JSON.stringify(all);
    if (!all.length || now === titles) return;
    titles = now;
    say({ k: "names", all });
  }

  // --- what the user does ---------------------------------------------------------------------------

  /** What the button under something says, at a place on the page: an ad's empty layer was pressed in its stead. */
  function under(element, { clientX, clientY }) {
    const those = document.elementsFromPoint(clientX, clientY).map((e) => e.closest(BUTTONS));
    const other = those.find((e) => e && e !== element && words(e));
    return other && words(other).slice(0, 120);
  }

  /** An element pressed (``target``: what the mouse was on), told at once, as the page may go; and a moment later,
   * what of it, and of what it's in, that took off the page. */
  function pressed(element, target, e) {
    look(); // (what else was there then)
    const all = chain(target), at = element ?? target;
    const picture = target.matches("img, canvas, svg, svg *, input[type=image]");
    const by = element ? steps(element) : [], known = element ? step(element) : undefined;
    const below = words(at) || !("clientX" in e) ? undefined : under(element, e);
    say({ k: "press", n: number(at), button: element !== null, picture, el: about(at), by, known, under: below, up: all, nodes: place(target) });
    const those = [];
    for (let e = target; e && e !== document.body && those.length < DEEP; e = e.parentElement) those.push(e);
    setTimeout(() => say({ k: "after", n: number(at), gone: those.filter((e) => !e.isConnected || !box(e)).map(number) }), SETTLED);
  }

  let last = 0;
  function clicked(e) {
    const target = e.composedPath()[0];
    if (!(target instanceof Element) || e.timeStamp < last + 50) return; // (a label's presses its field too)
    last = e.timeStamp;
    pressed(target.closest(BUTTONS), target, e);
  }

  /** Enter in a form's field presses its button. */
  function entered(e) {
    const { key, target, timeStamp } = e;
    if (key !== "Enter" || !target.form || !target.matches(FIELDS)) return;
    const button = [...target.form.querySelectorAll('button:not([type]), [type="submit"], [type="image"]')].find(box);
    if (!button) return;
    last = timeStamp; // (its click is told of here)
    pressed(button, button, e);
  }

  const typed = new WeakSet();
  function wrote({ target }) {
    if (!target.matches?.(FIELDS) || typed.has(target)) return;
    typed.add(target);
    const { name, type } = target;
    say({ k: "typed", n: number(target), name: name || undefined, type, by: selectors(target)[0], up: chain(target), nodes: place(target) });
  }

  // --- what's at a place ------------------------------------------------------------------------------

  /** The text at a place in the window, or null: the element that has it, and of its text, the line there, and if
   * that's long, the sentence that has the word there. */
  function sentence(left, top) {
    const place = document.caretPositionFromPoint(left, top), node = place?.offsetNode;
    if (node?.nodeType !== Node.TEXT_NODE) return null;
    const range = document.createRange();
    range.selectNodeContents(node); // (the nearest text, which may be far)
    const near = (r) => left > r.left - 10 && left < r.right + 10 && top > r.top - 6 && top < r.bottom + 6;
    if (![...range.getClientRects()].some(near)) return null;
    let block = node.parentElement;
    if (!block) return null;
    const inline = (element) => element !== document.body && getComputedStyle(element).display.startsWith("inline");
    while (block.parentElement && inline(block)) block = block.parentElement;
    // (which of its lines has the word: counted by the text before it, without the spaces between)
    range.setStart(block, 0);
    range.setEnd(node, place.offset);
    let before = `${range}`.replace(/\s+/g, "").length;
    for (const line of (block.innerText ?? block.textContent).split("\n")) { // (a drawing's has no innerText)
      const size = line.replace(/\s+/g, "").length;
      if (before > size || !size) {
        before -= size;
        continue;
      }
      if (line.length <= LONG) return { element: block, text: line.trim() };
      for (const part of line.split(/(?<=[.!?])\s+/)) {
        const long = part.replace(/\s+/g, "").length;
        if (before <= long) return { element: block, text: part.trim().slice(0, LONG) };
        before -= long;
      }
    }
    return null;
  }

  /** The line of an element's text that's beside a place in it, or nearest to that, up and down; or null. */
  function beside(element, top) {
    const texts = document.createTreeWalker(element, NodeFilter.SHOW_TEXT), range = document.createRange(), all = [];
    while (texts.nextNode()) {
      range.selectNodeContents(texts.currentNode);
      all.push(...range.getClientRects());
    }
    const far = (line) => Math.max(line.top - top, top - line.bottom, 0);
    const [line] = all.filter(({ width }) => width > 1).sort((a, b) => far(a) - far(b));
    return (line && sentence(line.left + line.width / 2, line.top + line.height / 2)?.text) ?? null;
  }

  let picked = null; // what was at the last place asked for

  /** What's at a place on the display, for the user to say what it is: the text there, and the part of the page that
   * has it; or else the smallest part there (a picture, a frame, the space beside a line), with its text there, if it
   * hasn't much; with how long it says. Null if there's nothing. */
  function at(x, y) {
    const [left, top] = [x / devicePixelRatio - mozInnerScreenX, y / devicePixelRatio - mozInnerScreenY];
    const element = document.elementFromPoint(left, top), little = element?.innerText?.trim().length <= LONG;
    picked = sentence(left, top);
    if (!picked && element && !element.matches("html, body")) picked = { element, text: little ? beside(element, top) : null };
    if (!picked) return null;
    const { element: own, text } = picked, seconds = howLong(text ?? "") ?? howLong(own.innerText ?? "");
    return { box: onDisplay(own), text, seconds, by: named(own) };
  }

  /** The user says what that is: the page's countdown, or its captcha. */
  function mark(as) {
    if (!picked?.element.isConnected) return;
    const { element, text: line } = picked;
    if (as === "count") {
      return counts(element, { line, from: Math.round(howLong(printed(element), true) ?? 0), at: Date.now(), marked: true });
    }
    const [own, ...around] = chain(element);
    if (own) say({ k: "mark", n: own.n, up: [{ ...own, by: named(element) }, ...around], nodes: place(element) });
  }

  // --- the recording ----------------------------------------------------------------------------------

  async function watch() {
    for (let n = 0; ; n++) {
      try {
        look();
        captcha();
        if (n % 2 === 0) text();
        if (n % 4 === 0) names();
      } catch {
        // (the page changed under it: the next look's)
      }
      await new Promise((resolve) => setTimeout(resolve, TICK));
    }
  }

  say({ k: "page", url: location.href });
  for (const [type, done] of [["click", clicked], ["keydown", entered], ["input", wrote]]) {
    addEventListener(type, (e) => { if (e.isTrusted) done(e); }, true);
  }
  addEventListener("pageshow", (e) => { // (gone back to: as it was left, and said anew)
    if (!e.persisted) return;
    for (const all of [told, read]) all.clear();
    placed = new WeakMap();
    shown = "";
    say({ k: "again", url: location.href });
  });
  if (document.readyState === "loading") addEventListener("DOMContentLoaded", watch);
  else watch();
  browser.runtime.onMessage.addListener((what) => {
    if (what.mark) mark(what.mark);
    return what.read ? Promise.resolve(at(...what.read)) : undefined;
  });
})();
