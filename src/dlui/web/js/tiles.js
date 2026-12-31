// A list's files (and folders), as rows or as a grid of pictures: those near what's in view alone are on
// the page, in blocks, drawn as they come near and gone once they're far; the other blocks are empty, as
// high as with their files. So tens of thousands of files take no more of the browser than a hundred do.
// (With each of them on the page, it took gigabytes, and seconds whenever they were drawn again.) Each is
// drawn again in place as it changes; and their pictures load ahead of the scrolling.

// Files to a block, of those shown (the hidden ones aren't on the page): as many as fill their rows, 1 to
// 4 to a row (in the grid, each block is a grid of its own), and as few as a phone draws in no time.
const BLOCK = 12;
// How far above and below what's in view they're drawn: so many times as high as that is.
const NEAR = 1;
const OPENING = 3; // blocks: before it's known how high that is (as the window opens)
// Pictures load ahead of the scrolling, a few at a time: from the first file in view on down, then those
// above it, some way (``ahead``), while the dialog is open (the server may have them already); and those of
// the files hidden for having no picture yet (No Thumbnail), from there on down only, each file shown as its
// picture comes (none above, which would move what's in view). Three: browsers open six connections to a
// server, and the page needs some for everything else. They wait while the clips of a video hovered or
// swiped across are on their way: those come first.
const LOADING = 3;
// Pictures that come one right after another (a hundred a second, once the server has them) are shown
// together, so often at most: each time, Firefox draws its whole window again, wherever they are in it.
const TOGETHER = 100; // ms
// Browsers keep what's in view where it is as what's above it gets another height. But Safari's engine takes
// back what was scrolled meanwhile, each time (27.2 does): there, that's off, and done here (steady).
const SAFARI = navigator.vendor.startsWith("Apple");
const SETTLING = 500; // ms: a file come back to is held where it was for so long, and so many frames
const SETTLED = 12; // (a slow phone's), at least (show)

/** Whether two nodes are of one shape: the same elements and text, in the same places. */
function alike(a, b) {
  if (a.nodeName !== b.nodeName || a.childNodes.length !== b.childNodes.length) return false;
  for (let n = 0; n < a.childNodes.length; n++) if (!alike(a.childNodes[n], b.childNodes[n])) return false;
  return true;
}

/** ``a`` made as ``b`` is (of its shape), its elements kept: its text, its attributes, and a box's state as
 * drawn (not as it was ticked by hand). But a picture's load goes on (it frees its turn as it ends: put): it's
 * left as it is, or, of another address by now, another takes its place. */
function become(a, b) {
  if (a.nodeType !== Node.ELEMENT_NODE) {
    if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
    return;
  }
  if (a.tagName === "IMG" && a.hasAttribute("src")) {
    if (a.getAttribute("src") !== (b.dataset.src ?? b.getAttribute("src"))) a.replaceWith(b.cloneNode());
    return;
  }
  for (const { name } of [...a.attributes]) if (!b.hasAttribute(name)) a.removeAttribute(name);
  for (const { name, value } of b.attributes) if (a.getAttribute(name) !== value) a.setAttribute(name, value);
  if (a.tagName === "INPUT") Object.assign(a, { checked: b.checked, indeterminate: false });
  for (let n = 0; n < a.childNodes.length; n++) become(a.childNodes[n], b.childNodes[n]);
}

/** Shows files in ``list``. ``files``, what it shows, says: ``entry(idx)``, a file by its number;
 * ``draw(it)``, its markup; ``picture(it)``, its picture's address, if it has one; ``ahead()``, how many
 * files' pictures load ahead; ``hides(it)``, whether it's hidden: [by an eye, or by that or for having no
 * picture yet]; ``busy()``, whether clips are on their way. It's told of a file whose picture came
 * (``came(idx)``), and as some have left the page (``left()``). */
export function tileList(list, files) {
  const body = list.parentElement; // it scrolls
  let of = null; // what's shown (files.js: Files)
  let view = "list"; // or "grid"
  let cols = 4; // to a row, in the grid
  let placed = []; // the files' numbers, in their order (the hidden ones' too)
  let seen = new Map(); // idx -> its place among those shown (not hidden)
  let blocks = []; // of those shown: {el, idxs, rows, drawn: whether they're on the page}
  let anew = true; // whether they've been split anew since it was last seen to which are
  const tiles = new Map(); // idx -> its tile, of those on the page
  const shown = new Map(); // idx -> the markup shown for it, to redraw only what changed
  let measured = ""; // the view, number per row and kind whose files' height is known (--file-h)
  const heights = new Map(); // each one measured (by its view, number per row and kind): a window come back to has its own
  let holding = 0; // how many times a file was held where it was (show): each stops the one before
  const loaded = new Set(); // pictures' URLs: drawn again, they show at once
  const asked = new Set(); // those on their way
  const addresses = new WeakMap(); // a file -> its picture's (asked of hundreds each time it's scrolled)
  // Where the last look for pictures to load ahead stopped: from the first file in view (``idx``, the
  // ``first``th placed) on ``down``, past so many shown (``passed``), then above it (``up``), down to that one
  // again. From the start again once the files, or where they're scrolled to, change.
  let looked = null; // {top, high, idx, first, down, passed, up}
  let wide = 0; // the list's box, as they were last drawn
  let soon = false; // whether what's near is to be seen to, next frame
  let come = []; // the pictures to show next, together (reveal): when that is, once it's known; and when some last were
  let showing = null;
  let lately = -Infinity;

  if (SAFARI) body.style.overflowAnchor = "none";

  // --- on the page -----------------------------------------------------------------------------

  /** Those shown, in their blocks: as they're to be. (Which of them are on the page: look.) */
  function split() {
    const idxs = placed.filter((idx) => { const it = files.entry(idx); return it && !files.hides(it)[1]; });
    seen = new Map(idxs.map((idx, n) => [idx, n]));
    const count = Math.ceil(idxs.length / BLOCK);
    for (const { el } of blocks.splice(count)) el.remove();
    for (let i = 0; i < count; i++) {
      const block = blocks[i] ??= { el: list.appendChild(newBlock()), idxs: [], rows: 0, drawn: false };
      block.idxs = idxs.slice(i * BLOCK, (i + 1) * BLOCK);
      const rows = view === "list" ? block.idxs.length : Math.ceil(block.idxs.length / cols);
      if (rows === block.rows) continue;
      block.rows = rows;
      block.el.style.setProperty("--rows", rows);
      block.el.style.height = ""; // (as high as so many files, till they've been there)
    }
    anew = true;
    looked = null;
  }

  function newBlock() {
    return Object.assign(document.createElement("div"), { className: "files-block" });
  }

  /** Have the files near what's in view on the page, and no others. */
  function look() {
    const near = nearby();
    if (!anew && blocks.every((block) => block.drawn === near.has(block))) return;
    anew = false;
    const going = blocks.filter((block) => block.drawn && !near.has(block));
    const highs = going.map((block) => block.el.getBoundingClientRect().height);
    going.forEach((block, i) => {
      block.drawn = false;
      if (highs[i]) block.el.style.height = `${highs[i]}px`; // (as with its files)
    });
    const had = list.contains(document.activeElement) ? document.activeElement : null;
    const stay = new Set([...near].flatMap((block) => block.idxs).filter((idx) => files.entry(idx))); // (not those gone meanwhile)
    let left = false;
    for (const [idx, tile] of tiles) {
      if (stay.has(idx)) continue;
      tile.remove();
      tiles.delete(idx);
      shown.delete(idx);
      left = true;
    }
    make([...stay].filter((idx) => !tiles.has(idx)));
    for (const block of near) arrange(block);
    if (had?.isConnected && document.activeElement !== had) had.focus({ preventScroll: true }); // (moved to another block)
    if (left) files.left();
  }

  /** The blocks near what's in view, and near what has the focus, wherever that is (keys go on from
   * there). */
  function nearby() {
    const high = list.offsetParent ? body.clientHeight : 0;
    const top = high && body.getBoundingClientRect().top;
    const near = new Set(high ? blocks.slice(past(top - NEAR * high), past(top + (1 + NEAR) * high) + 1) : blocks.slice(0, OPENING));
    const at = list.contains(document.activeElement) && seen.get(Number(document.activeElement.closest("[data-idx]")?.dataset.idx));
    if (Number.isInteger(at)) for (const n of [at - BLOCK, at, at + BLOCK]) if (blockOf(n)) near.add(blockOf(n));
    return near;
  }

  /** The number of the first block that reaches down to ``y`` (as the page has it). */
  function past(y) {
    let lo = 0, hi = blocks.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (blocks[mid].el.getBoundingClientRect().bottom >= y) hi = mid;
      else lo = mid + 1;
    }
    return lo;
  }

  /** The block of the ``n``th file shown. */
  const blockOf = (n) => blocks[Math.floor(n / BLOCK)];

  /** Draw files, not on the page yet. */
  function make(idxs) {
    if (!idxs.length) return;
    const html = idxs.map((idx) => files.draw(files.entry(idx)));
    const box = document.createElement("template");
    box.innerHTML = html.join("");
    [...box.content.children].forEach((tile, n) => {
      tiles.set(idxs[n], tile);
      shown.set(idxs[n], html[n]);
      some(tile);
    });
    looked = null; // (their pictures, to load)
  }

  /** A block's files in it, in their order; those there already stay as they are. */
  function arrange(block) {
    let at = block.el.firstElementChild;
    for (const idx of block.idxs) {
      const tile = tiles.get(idx);
      if (tile && tile === at) at = at.nextElementSibling;
      else if (tile) block.el.insertBefore(tile, at); // (what's left at its end is the next one's, arranged after it)
    }
    block.drawn = true;
    block.el.style.height = "";
  }

  /** A folder's box, some of whose files are chosen: neither ticked nor not (markup can't say). */
  function some(el) {
    for (const box of el.matches("[data-some]") ? [el] : el.querySelectorAll("[data-some]")) box.indeterminate = true;
  }

  /** Nothing on the page. */
  function clear() {
    list.replaceChildren();
    blocks = [];
    tiles.clear();
    shown.clear();
    anew = true;
    looked = null;
  }

  /** Empty blocks take the height of so many rows of files, each as high as those of one that's on the page
   * are, on average (some names take two lines): measured for each view and number per row, each window's
   * own (they have as many lines to a file as that says of one). Whether it's known only now. */
  function measure() {
    const as = `${view} ${cols} ${of?.kind}`;
    const block = blocks.find(({ drawn }) => drawn);
    const { height = 0 } = block?.el.getBoundingClientRect() ?? {};
    if (measured === as || !height) return false; // (not on the page: next time)
    const gap = parseFloat(getComputedStyle(block.el).rowGap) || 0; // (a list's rows have none)
    measured = as;
    heights.set(as, `${(height + gap) / block.rows - gap}px`);
    list.style.setProperty("--file-h", heights.get(as));
    return true;
  }

  /** How high files are isn't known, till one's measured. */
  function forget() {
    measured = "";
    list.style.removeProperty("--file-h");
    for (const { el } of blocks) el.style.height = "";
  }

  /** The files near what's in view on the page, all others as high as they'd be. */
  function draw() {
    if (body.clientWidth !== wide) { // (another width, other heights: of every window)
      heights.clear();
      forget();
    }
    wide = body.clientWidth;
    look();
    if (measure()) look();
    fill();
  }

  /** What's first in view stays where it is as they change (``change``). */
  function steady(change) {
    const first = SAFARI && body.scrollTop > 0 ? tiles.get(firstInView()) : null;
    const was = first && downTo(first);
    change();
    const off = first?.isConnected ? downTo(first) - was : 0;
    if (Math.abs(off) >= 1) body.scrollTop += off;
  }

  /** Whether there's more than the window has room for: it's as tall as it gets then, and told so, for the
   * browser not to see to that each time a file changes (app.css). */
  function fill() {
    body.closest(".modal").classList.toggle("tall", body.scrollHeight > body.clientHeight);
  }

  /** Show the files numbered ``idxs``, in that order, as ``as`` has them ({view, cols, kind}); ``top``: from
   * the top, or from where a file was in view (``at``: ``spot``'s; it has the focus then). Whether it is. */
  function show(idxs, as, top = false, at = null) {
    // (what had the focus keeps it, where it's drawn again)
    const had = list.contains(document.activeElement) && document.activeElement;
    const was = had && [Number(had.closest("[data-idx]")?.dataset.idx), had.matches("input")];
    if (as !== of || as.view !== view || as.cols !== cols) clear();
    of = as;
    ({ view, cols } = as);
    if (top) body.scrollTop = 0;
    list.className = view === "list" ? "list-group list-group-flush" : "files-grid";
    list.style.setProperty("--cols", cols);
    const kind = `${view} ${cols} ${as.kind}`;
    if (measured !== kind) { // (another view's, or window's: its own, if it was measured before)
      forget();
      if (heights.has(kind)) {
        measured = kind;
        list.style.setProperty("--file-h", heights.get(kind));
      }
    }
    placed = idxs;
    split();
    redraw(); // (those on the page that stay there)
    const back = at?.idxs.find((idx) => seen.has(idx));
    if (back != null) reach(back, at.top); // (first: none drawn where it was before, the top, say)
    draw();
    if (was) (was[1] ? document.getElementById(`file-${was[0]}`) : tiles.get(was[0]))?.focus({ preventScroll: true });
    holding += 1;
    if (back == null) return false;
    // Held there for a moment, till a hand's on the page: those above it have their own heights only once
    // they're there (a long name's two lines), and Safari moves what's under them then (other browsers
    // don't). (Where it's scrolled to doesn't tell of a hand: Safari rounds it, a pixel off.)
    reach(back, at.top);
    const mine = holding;
    const since = performance.now();
    const held = new AbortController();
    for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) {
      addEventListener(type, () => held.abort(), { capture: true, passive: true, signal: held.signal });
    }
    let frames = 0;
    const hold = () => {
      const tile = mine === holding && tiles.get(back);
      if (!tile || held.signal.aborted) return held.abort();
      const off = downTo(tile) - at.top;
      if (Math.abs(off) >= 1) body.scrollTop += off;
      frames += 1;
      if (frames < SETTLED || performance.now() - since < SETTLING) requestAnimationFrame(hold);
      else held.abort();
    };
    hold();
    // (Search, gone to meanwhile, keeps the focus)
    if (!document.activeElement?.matches("input:not([type=checkbox])")) tiles.get(back)?.focus({ preventScroll: true });
    return true;
  }

  /** Scroll to about where a file is, so that it's on the page, ``top`` down the list's box. */
  function reach(idx, top) {
    if (tiles.has(idx)) return;
    const n = seen.get(idx);
    const { el } = blockOf(n);
    const rows = Math.floor((n % BLOCK) / (view === "list" ? 1 : cols));
    body.scrollTop += downTo(el) + (rows * el.getBoundingClientRect().height) / blockOf(n).rows - top;
    look();
  }

  /** How far down the list's box an element is. */
  const downTo = (el) => el.getBoundingClientRect().top - body.getBoundingClientRect().top;

  /** Show no files: ``html`` instead. */
  function say(html) {
    clear();
    of = null;
    list.className = "";
    placed = [];
    seen = new Map();
    list.innerHTML = html;
    fill();
  }

  /** So many to a row now. */
  function columns(n) {
    cols = n;
    list.style.setProperty("--cols", cols);
    if (view !== "grid") return;
    steady(() => {
      forget();
      split();
      draw();
    });
    load(); // (more may be in view)
  }

  /** Show those that aren't hidden, and hide the others: those numbered ``only`` (that changed: their
   * pictures came, say), else all of them. */
  function hide(only) {
    const same = (idx) => { const it = files.entry(idx); return !it || files.hides(it)[1] !== seen.has(idx); };
    if (only?.every(same)) {
      if (only.some((idx) => lacks(idx, true))) looked = null; // (one has a picture to load now)
      return;
    }
    steady(() => {
      split();
      draw();
    });
  }

  /** Files found meanwhile, at the end. */
  function append(added) {
    placed = placed.concat(added.map((it) => it.idx));
    split();
    draw();
  }

  /** Draw anew those on the page that changed (those numbered ``only``, else all of them), in their place.
   * (The others are drawn as they are once they come near.) */
  function redraw(only) {
    for (const idx of only ?? [...tiles.keys()]) {
      const el = tiles.get(idx);
      const it = el && files.entry(idx);
      if (!it) continue;
      const html = files.draw(it);
      if (shown.get(idx) === html) continue;
      shown.set(idx, html);
      const box = document.createElement("template");
      box.innerHTML = html;
      const fresh = box.content.firstElementChild;
      looked = null; // (its picture, if it's still to load)
      if (alike(el, fresh)) { // (as its size comes, say: its elements kept, so that a click held on it isn't lost)
        become(el, fresh);
        some(el);
        continue;
      }
      const focusedInput = el.querySelector("input") === document.activeElement;
      const focusedRow = !focusedInput && el.contains(document.activeElement);
      el.replaceWith(fresh);
      some(fresh);
      tiles.set(idx, fresh);
      if (focusedInput) document.getElementById(`file-${idx}`)?.focus({ preventScroll: true });
      else if (focusedRow) fresh.focus({ preventScroll: true });
    }
  }

  // --- their pictures ----------------------------------------------------------------------------

  /** The first file that reaches into view. */
  function firstInView() {
    const { top } = body.getBoundingClientRect();
    const idxs = blocks[past(top)]?.idxs ?? [];
    return idxs.find((idx) => tiles.get(idx)?.getBoundingClientRect().bottom >= top) ?? idxs[0];
  }

  /** The address of the picture of a file that isn't on the page, if it's to load (``down``: or its file's
   * hidden till it has). */
  function lacks(idx, down) {
    const it = files.entry(idx);
    if (!it?.thumb || tiles.has(idx) || !(seen.has(idx) || (down && !files.hides(it)[0]))) return null;
    if (!addresses.has(it)) addresses.set(it, files.picture(it));
    const src = addresses.get(it);
    return src && !loaded.has(src) && !asked.has(src) ? src : null;
  }

  /** The pictures to load next, so many at most ([a file's number, its picture's address]): of the files on
   * the page, from the first in view on down, then those above it; then of the others, likewise. */
  function next(count) {
    const { scrollTop: top, clientHeight: high } = body;
    if (looked?.top !== top || looked.high !== high) {
      const idx = firstInView();
      const first = Math.max(0, placed.indexOf(idx));
      looked = { top, high, idx, first, down: first, passed: 0, up: Math.max(0, first - files.ahead()) };
    }
    const found = [];
    const here = blocks.filter((block) => block.drawn).flatMap((block) => block.idxs);
    const n = Math.max(0, here.indexOf(looked.idx));
    for (const idx of [...here.slice(n), ...here.slice(0, n)]) {
      const src = tiles.get(idx)?.querySelector("img[data-src]")?.dataset.src;
      if (src && !asked.has(src)) found.push([idx, src]);
    }
    for (; found.length < count && looked.down < placed.length && looked.passed < files.ahead(); looked.down++) {
      const idx = placed[looked.down];
      const src = lacks(idx, true);
      if (src) found.push([idx, src]);
      looked.passed += seen.has(idx);
    }
    for (; found.length < count && looked.up < looked.first; looked.up++) {
      const src = lacks(placed[looked.up], false);
      if (src) found.push([placed[looked.up], src]);
    }
    return found.slice(0, count);
  }

  /** Load the pictures that come next, as many as may at once: in their tiles, of those on the page; the
   * others', for the browser to have them by the time they are. */
  function load() {
    const free = (files.busy() ? 1 : LOADING) - asked.size; // (1 picture slot kept while clips load)
    if (free <= 0 || view === "list" || !list.offsetParent) return; // (rows have none; nor while it's shut)
    for (const [idx, src] of next(free)) {
      const mine = of;
      asked.add(src);
      const img = tiles.get(idx)?.querySelector("img[data-src]");
      (img ? put(img, src) : fetched(src)).then((came) => {
        asked.delete(src);
        loaded.add(src);
        if (of === mine) settle(idx, src, came);
        load();
      });
    }
  }

  /** A picture put in its tile: shown once it has come (reveal). Whether it has. */
  function put(img, src) {
    return new Promise((done) => {
      img.addEventListener("load", () => { reveal(img); done(true); }, { once: true });
      img.addEventListener("error", () => { reveal(img); done(false); }, { once: true });
      img.removeAttribute("data-src");
      img.classList.add("coming");
      img.src = src;
    });
  }

  /** A picture fetched ahead (all of it, for the browser to keep). Whether it came. */
  const fetched = (src) => fetch(src, { priority: "low" }).then((res) => res.arrayBuffer().then(() => res.ok)).catch(() => false);

  /** A file's picture came, or not: so its tile is as it'd be drawn now (with its picture in it, if it was
   * drawn, or drawn again, meanwhile). */
  function settle(idx, src, came) {
    const it = files.entry(idx);
    if (!it) return;
    const tile = tiles.get(idx);
    const late = tile?.querySelector("img[data-src]");
    if (late?.dataset.src === src) {
      late.removeAttribute("data-src");
      late.src = src;
    }
    if (tile) shown.set(idx, files.draw(it));
    if (came) files.came(idx);
  }

  /** Show a picture that has come: at once, or with others as they come (TOGETHER). */
  function reveal(img) {
    come.push(img);
    showing ??= setTimeout(() => {
      for (const one of come) one.classList.remove("coming");
      come = [];
      showing = null;
      lately = performance.now();
    }, Math.max(0, lately + TOGETHER - performance.now()));
  }

  /** What's near on the page, and pictures loading. */
  function pump() {
    if (!list.offsetParent) return; // (shut)
    steady(draw);
    load();
  }

  function pumpSoon() {
    if (soon) return;
    soon = true;
    requestAnimationFrame(() => { soon = false; pump(); });
  }
  body.addEventListener("scroll", pumpSoon, { passive: true });
  new ResizeObserver(pumpSoon).observe(body); // (as the window opens, too)

  return {
    show, say, append, redraw, hide, columns, pump,
    /** The files' numbers, in their order (the hidden ones' too). */
    placed: () => placed,
    /** A file's tile, while it's on the page. */
    tile: (idx) => tiles.get(idx),
    /** Give a file the focus, in view, wherever it is. */
    focus(idx) {
      if (!seen.has(idx)) return;
      reach(idx, body.clientHeight / 2);
      tiles.get(idx)?.focus();
    },
    /** Where a file is in view (the first there, unless it's said), for it to be there as it's shown
     * again (show): how far down it is (``top``), and which it is, then those after it, and before
     * (``idxs``: the first that's still there takes its place). */
    spot(idx = firstInView()) {
      const tile = tiles.get(idx);
      const n = placed.indexOf(idx);
      return tile ? { idxs: [...placed.slice(n), ...placed.slice(0, n).reverse()], top: downTo(tile) } : null;
    },
    /** Whether a picture has loaded here: drawn again, it shows at once. */
    loaded: (src) => loaded.has(src),
    /** A file's tile changed in place: it's as it'd be drawn now. */
    changed: (idx) => { if (tiles.has(idx)) shown.set(idx, files.draw(files.entry(idx))); },
    /** A file's box was ticked, or not, by hand: drawn anew as the choice changes next. */
    ticked: (idx) => shown.delete(idx),
  };
}
