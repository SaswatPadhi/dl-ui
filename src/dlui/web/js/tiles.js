// A list's files (and folders), as rows or as a grid of pictures: drawn a part at a time, in blocks that
// the browser skips while they're out of view, each file drawn again in place as it changes; and their
// pictures, loaded ahead of the scrolling.

// Files drawn at once: a gallery's thousands at once kept the page from answering for seconds
const PART = 240;
// Files in blocks of as many shown (the hidden ones among them, as they come): the browser skips
// each block out of view (lays out and paints none of it, nor watches its files as the list
// scrolls), rather than each file: watching thousands of them took a phone's every frame. As many
// as fill their rows, 1 to 6 to a row (in the grid, each block is a grid of its own).
const BLOCK = 240;
// Files drawn anew that are laid out at once (laidOut): about as many as are in view
const FEW = 30;
// Pictures load ahead of the scrolling, a few at a time: from the first one in view on down,
// then those above it, while the dialog is open (the server may have them already); and those of
// the files hidden for having no picture yet (No Thumbnail), from there on down only, each file
// shown as its picture comes (none above, which would move what's in view). Three:
// browsers open six connections to a server, and the page needs some for everything else. They
// wait while the clips of a video hovered or swiped across are on their way: those come first.
const LOADING = 3;
// Pictures that come one right after another (a hundred a second, once the server has them) are shown
// together, so often at most: each time, Firefox draws its whole window again, wherever they are in it.
const TOGETHER = 100; // ms
const SETTLING = 500; // ms: a file come back to is held where it was for so long, and so many frames
const SETTLED = 12; // (a slow phone's), at least (show)

/** Shows files in ``list``. ``files``, what it shows, says: ``entry(idx)``, a file by its number;
 * ``draw(it)``, its markup; ``hides(it)``, whether it's hidden: [by an eye, or by that or for having no
 * picture yet]; ``busy()``, whether clips are on their way. It's told of files drawn since the first
 * (``filter(idxs)``), to be shown or hidden with what goes with that. */
export function tileList(list, files) {
  const body = list.parentElement; // it scrolls
  let view = "list"; // or "grid"
  let cols = 4; // to a row, in the grid
  let kind = ""; // which window's files (each has as many lines to a file as it says of one)
  let shown = new Map(); // idx -> the markup shown for it, to redraw only what changed
  let tiles = null; // idx -> its tile, in the list's order: found once for all until they're drawn anew
  let placed = []; // the files' numbers, in the order they're drawn (those still to come too)
  let ready = 0; // how many of them are drawn: the others come a part at a time (drawPart)
  let drawing = 0; // the drawing under way (its number): a new one stops the last one's parts
  let measured = ""; // the view, number per row and kind whose files' height is known (--file-h)
  const loaded = new Set(); // pictures' URLs: drawn again, they show at once
  let loading = 0;
  // The pictures still to load, in the list's order: each {img, tile, seen} (seen: its tile shown;
  // else it's awaiting its picture), and those shown apart. Found again only once what's drawn or
  // shown changes (filter), not as each picture comes: a gallery's thousands of tiles, each time.
  // Each picture is asked for once, from the first shown in view on: where the last look stopped
  // (``after``, ``before``: those above it), from that same first one, as none before is left.
  let waiting = null;
  let scrolled = false;
  let come = []; // the pictures to show next, together (reveal): when that is, once it's known; and when some last were
  let showing = null;
  let lately = -Infinity;

  /** Draw the next ``count`` files placed (as ordered, or found since) at the list's end, then the
   * others a part at a time, each in a task of its own so that the page answers meanwhile (``later``:
   * such a part, whose files are shown or hidden as it's drawn). */
  function drawPart(mine, count = PART, later = false) {
    if (mine !== drawing) return; // (drawn anew since)
    const part = placed.slice(ready, ready + count);
    ready += part.length;
    place(list, part);
    if (later) files.filter(part);
    if (ready < placed.length) setTimeout(() => drawPart(mine, PART, true));
  }

  /** Files numbered ``idxs`` drawn at the end of ``box`` (the list): in its last block while it has
   * room for more shown, then in new ones; shown or hidden as they come. */
  function place(box, idxs) {
    let block = box.lastElementChild?.classList.contains("files-block") ? box.lastElementChild : null;
    let room = block ? BLOCK - countShown(block) : 0;
    let made = []; // {html, hidden, awaiting} of those going in the block being filled
    const flush = () => {
      if (!made.length) return;
      block.insertAdjacentHTML("beforeend", made.map((m) => m.html).join(""));
      const els = [...block.children].slice(-made.length);
      for (const el of els) some(el);
      made.forEach((m, k) => {
        if (!m.hidden) return;
        els[k].classList.add("d-none");
        els[k].classList.toggle("awaiting", m.awaiting); // its picture's fetched all the same
      });
      fit(block);
      made = [];
    };
    for (const idx of idxs) {
      const it = files.entry(idx);
      const [other, hidden] = files.hides(it);
      if (!block || (!hidden && room === 0)) {
        flush();
        block = newBlock();
        box.append(block);
        room = BLOCK;
      }
      const html = files.draw(it);
      shown.set(idx, html);
      made.push({ html, hidden, awaiting: !other && !!it.thumb });
      if (!hidden) room -= 1;
    }
    flush();
    tiles = null;
    waiting = null; // (their pictures, to load)
  }

  /** A new block, empty. */
  function newBlock() {
    const block = document.createElement("div");
    block.className = "files-block";
    return block;
  }

  /** How many of a block's files are shown. */
  function countShown(block) {
    let n = 0;
    for (const tile of block.children) n += !tile.classList.contains("d-none");
    return n;
  }

  /** A block, as high as its rows of files shown, until it's been shown (then as it was); none
   * while they're all hidden. */
  function fit(block) {
    const n = countShown(block);
    block.style.setProperty("--rows", view === "list" ? n : Math.ceil(n / cols));
    block.classList.toggle("d-none", !n);
  }

  /** A box's blocks (the list's, or a folder's) from the first of ``changed`` on, as files in them
   * were shown or hidden (``many``: more than a block's): as many shown in each again but the last,
   * so that each fills its rows and is as high as it was (its height kept from when it was last
   * shown, until it's shown again). A few: those at the ends of the blocks move over to the next or
   * the last, as few as that takes (what's in view stays put); many: each block filled anew, in
   * turn. */
  function rebalance(box, changed, many) {
    const blocks = [...box.children].filter((el) => el.classList.contains("files-block"));
    const from = blocks.findIndex((b) => changed.has(b));
    if (from < 0) return;
    if (many) {
      const all = blocks.slice(from).flatMap((b) => [...b.children]);
      let i = from, n = 0;
      let block = blocks[i];
      let part = [];
      for (const tile of all) {
        const on = !tile.classList.contains("d-none");
        if (on && n === BLOCK) { // the next block's first
          block.append(...part);
          block = blocks[++i] ?? block.parentElement.insertBefore(newBlock(), block.nextSibling);
          if (!blocks.includes(block)) blocks.splice(i, 0, block);
          part = [];
          n = 0;
        }
        part.push(tile);
        n += on;
      }
      block.append(...part);
    } else {
      for (let i = from; i < blocks.length; i++) {
        const block = blocks[i];
        let n = countShown(block);
        if (n > BLOCK) { // those past its BLOCK-th shown, to the next block's start
          let k = 0, cut = block.firstElementChild;
          for (; cut; cut = cut.nextElementSibling) if (!cut.classList.contains("d-none") && ++k > BLOCK) break;
          const moving = [];
          for (let t = cut; t; t = t.nextElementSibling) moving.push(t);
          if (!blocks[i + 1]) blocks.push(block.parentElement.insertBefore(newBlock(), block.nextSibling));
          blocks[i + 1].prepend(...moving);
        }
        for (let j = i + 1; j < blocks.length && n < BLOCK; j++) { // too few: the next ones' first
          for (let t = blocks[j].firstElementChild; t && n < BLOCK; t = blocks[j].firstElementChild) {
            block.append(t);
            n += !t.classList.contains("d-none");
          }
        }
      }
    }
    for (const b of blocks) {
      if (!b.firstElementChild) b.remove(); // (emptied)
      else fit(b);
    }
  }

  /** A file's height isn't known, till one's measured. */
  function forget() {
    measured = "";
    for (const name of ["--file-h", "--file-in"]) list.style.removeProperty(name);
  }

  /** Show the files numbered ``idxs``, in that order (``as``: {view, cols, kind}); ``top``: from the top,
   * or from where a file was in view (``at``: ``spot``'s; it has the focus then). Whether it is. */
  function show(idxs, as, top = false, at = null) {
    ({ view, cols, kind } = as);
    if (top) body.scrollTop = 0;
    list.className = view === "list" ? "list-group list-group-flush" : "files-grid";
    list.style.setProperty("--cols", cols);
    if (measured !== `${view} ${cols} ${kind}`) forget(); // (another view's, or window's)
    // At first, as many as reach as far down as the list is scrolled (by a file's height, once it's
    // known), so that it stays there
    const height = parseFloat(list.style.getPropertyValue("--file-h"));
    const rows = height ? Math.ceil((body.scrollTop + body.clientHeight) / height) : 0;
    placed = idxs;
    const there = at && new Set(idxs);
    const back = at?.idxs.find((idx) => there.has(idx));
    // (what had the focus keeps it, where it's drawn again)
    const had = list.contains(document.activeElement) && document.activeElement;
    const was = had && [Number(had.closest("[data-idx]")?.dataset.idx), had.matches("input")];
    shown = new Map();
    ready = 0;
    list.replaceChildren();
    tiles = null;
    drawPart(++drawing, Math.max(PART, rows * (view === "list" ? 1 : cols), back == null ? 0 : idxs.indexOf(back) + PART));
    if (was) (was[1] ? document.getElementById(`file-${was[0]}`) : tileMap().get(was[0]))?.focus({ preventScroll: true });
    if (back == null) return false;
    // Held there for a moment, till a hand's on the page: those above it have their own heights only once
    // they're laid out (a long name's two lines), and Safari moves what's under them then (other browsers
    // don't). (Where it's scrolled to doesn't tell of a hand: Safari rounds it, a pixel off.)
    measure();
    const mine = drawing;
    const since = performance.now();
    const held = new AbortController();
    for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) {
      addEventListener(type, () => held.abort(), { capture: true, passive: true, signal: held.signal });
    }
    let frames = 0;
    const hold = () => {
      const tile = mine === drawing && tileMap().get(back);
      if (!tile || held.signal.aborted) return held.abort();
      const off = downTo(tile) - at.top;
      if (Math.abs(off) >= 1) body.scrollTop += off;
      frames += 1;
      if (frames < SETTLED || performance.now() - since < SETTLING) requestAnimationFrame(hold);
      else held.abort();
    };
    hold();
    tileMap().get(back)?.focus({ preventScroll: true });
    return true;
  }

  /** How far down the list's box a file's tile is. */
  const downTo = (tile) => tile.getBoundingClientRect().top - body.getBoundingClientRect().top;

  /** Show no files: ``html`` instead. */
  function say(html) {
    list.className = "";
    tiles = null;
    placed = [];
    ready = 0;
    drawing += 1;
    list.innerHTML = html;
  }

  /** So many to a row now: each block's rows, and a file's height, as they are then (else those out of
   * view kept the old ones: gaps, and a scrollbar that jumped). */
  function columns(n) {
    cols = n;
    list.style.setProperty("--cols", cols);
    if (view !== "grid") return;
    forget();
    for (const block of list.querySelectorAll(".files-block")) fit(block);
    pump(); // (more may be in view)
  }

  /** Show those that aren't hidden, and hide the others: those numbered ``only`` (that changed: their
   * pictures came, say), else all of them. */
  function hide(only) {
    const changed = new Map(); // box -> {blocks: those with a file shown or hidden anew, n: how many}
    let awaiting = false; // (a tile awaits its picture anew, or no longer)
    for (const idx of only ?? tileMap().keys()) {
      const el = tileMap().get(idx);
      if (!el) continue; // (still to be drawn: shown or not as it is)
      const it = files.entry(idx);
      if (!it) continue;
      const [other, hidden] = files.hides(it);
      if (el.classList.contains("d-none") !== hidden) {
        el.classList.toggle("d-none", hidden);
        const block = el.parentElement, box = block.parentElement;
        if (!changed.has(box)) changed.set(box, { blocks: new Set(), n: 0 });
        changed.get(box).blocks.add(block);
        changed.get(box).n += 1;
      }
      const waits = !other && hidden && !!it.thumb; // its picture's fetched all the same
      if (el.classList.contains("awaiting") !== waits) {
        el.classList.toggle("awaiting", waits);
        awaiting = true;
      }
    }
    for (const [box, { blocks, n }] of changed) rebalance(box, blocks, n > BLOCK);
    // (those shown, or awaiting their pictures, changed: found again as pictures are next asked for)
    if (!only || changed.size || awaiting) waiting = null;
  }

  /** Draw the files found meanwhile at the end, after those drawn, which stay put. */
  function append(added) {
    const idle = ready === placed.length; // (no parts left to draw: these are next)
    placed.push(...added.map((it) => it.idx));
    if (idle) drawPart(drawing);
  }

  /** Draw anew those drawn that changed (those numbered ``only``, else all of them), in their place. */
  function redraw(only) {
    let anew = 0;
    for (const [idx, el] of only ? only.map((n) => [n, tileMap().get(n)]) : tileMap()) {
      const it = el && files.entry(idx);
      if (!it) continue; // (still to be drawn, as it is then; or gone: drawn anew next)
      const html = files.draw(it);
      if (shown.get(idx) === html) continue;
      shown.set(idx, html);
      const tmp = document.createElement("template");
      tmp.innerHTML = html;
      const fresh = tmp.content.firstElementChild;
      for (const cls of ["d-none", "awaiting"]) fresh.classList.toggle(cls, el.classList.contains(cls)); // (as it was, till filter says)
      const focusedInput = el.querySelector("input") === document.activeElement;
      const focusedRow = !focusedInput && el.contains(document.activeElement);
      if (++anew <= FEW) laidOut(fresh);
      el.replaceWith(fresh);
      some(fresh);
      tiles.set(idx, fresh); // (in its place in the map's order too)
      waiting = null; // (its picture, if it's still to load)
      if (focusedInput) document.getElementById(`file-${idx}`)?.focus({ preventScroll: true });
      else if (focusedRow) fresh.focus({ preventScroll: true });
    }
  }

  /** A file drawn anew is laid out from its first frame on. It'd be skipped in that one, else, as high
   * as most are: with a longer name, those below it would jump. */
  function laidOut(el) {
    el.style.contentVisibility = "visible";
    requestAnimationFrame(() => requestAnimationFrame(() => { el.style.contentVisibility = ""; }));
  }

  /** A folder's box, some of whose files are chosen: neither ticked nor not (markup can't say). */
  function some(el) {
    for (const box of el.matches("[data-some]") ? [el] : el.querySelectorAll("[data-some]")) box.indeterminate = true;
  }

  /** Each file's tile, by its number, in the list's order. */
  function tileMap() {
    tiles ??= new Map([...list.querySelectorAll("[data-idx]")].map((el) => [Number(el.dataset.idx), el]));
    return tiles;
  }

  function pending() {
    if (waiting) return waiting;
    const all = [], seen = [], blocks = []; // blocks: those with pictures shown, from their first's (in seen)
    for (const block of list.querySelectorAll(".files-block")) {
      for (const tile of block.children) {
        const img = tile.querySelector("img[data-src]");
        const shows = img && !tile.classList.contains("d-none");
        if (!shows && !(img && tile.classList.contains("awaiting"))) continue;
        const pic = { img, tile, seen: shows, at: all.length };
        all.push(pic);
        if (!shows) continue;
        if (blocks.at(-1)?.block !== block) blocks.push({ block, from: seen.length });
        seen.push(pic);
      }
    }
    waiting = { all, seen, blocks };
    return waiting;
  }

  /** Of the tiles shown (``seen``, in ``blocks``), the first that reaches into view: its place among
   * all those whose pictures are to load. The blocks, then the tiles in the one there, go down the list
   * in its order, so this asks where a dozen of them are, not every one above. Blocks are laid out even
   * while what's in them isn't (out of view: content-visibility), so asking where they are lays out none
   * of them; and the tiles asked of are in the one in view. */
  function firstInView(seen, blocks) {
    const top = body.getBoundingClientRect().top;
    let lo = 0;
    let hi = blocks.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (blocks[mid].block.getBoundingClientRect().bottom >= top) hi = mid;
      else lo = mid + 1;
    }
    let at = seen.length;
    if (lo < blocks.length) {
      at = blocks[lo].from;
      let end = lo + 1 < blocks.length ? blocks[lo + 1].from : seen.length;
      if (blocks[lo].block.getBoundingClientRect().top < top) { // (above the top too: where in it)
        while (at < end) {
          const mid = (at + end) >> 1;
          if (seen[mid].tile.getBoundingClientRect().bottom >= top) end = mid;
          else at = mid + 1;
        }
      }
    }
    return at < seen.length ? seen[at].at : 0;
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

  function pump() {
    const cap = files.busy() ? 1 : LOADING;
    if (loading >= cap || !list.offsetParent) return; // (1 picture slot kept while clips load; none while shut)
    measure();
    const { all, seen, blocks } = pending();
    const left = (pic) => pic.img.dataset.src && pic.img.isConnected; // (not under way, nor drawn anew)
    // The first shown tile that reaches into view: as found last, while the list is scrolled as it was
    // (asking where tiles are lays them out again, as each picture comes)
    const view = waiting.view?.top === body.scrollTop && waiting.view.height === body.clientHeight ? waiting.view : null;
    const first = view ? view.first : firstInView(seen, blocks);
    waiting.view = { top: body.scrollTop, height: body.clientHeight, first };
    const next = []; // from there on down (those awaiting their pictures too), then those shown above
    const from = (look) => (look?.first === first ? look.i : null); // (where the last look from there stopped)
    let i = from(waiting.after) ?? first;
    for (; i < all.length && next.length < cap - loading; i++) if (left(all[i])) next.push(all[i].img);
    waiting.after = { first, i };
    let j = from(waiting.before) ?? 0;
    for (; j < first && next.length < cap - loading; j++) if (all[j].seen && left(all[j])) next.push(all[j].img);
    waiting.before = { first, i: j };
    for (const img of next) {
      const src = img.dataset.src;
      const settle = () => {
        loading -= 1;
        loaded.add(src);
        reveal(img);
        const idx = img.closest("[data-idx]")?.dataset.idx;
        if (idx != null && img.isConnected && files.entry(idx)) shown.set(Number(idx), files.draw(files.entry(idx))); // as it is
        pump();
      };
      loading += 1;
      img.removeAttribute("data-src");
      img.classList.add("coming");
      img.addEventListener("load", settle, { once: true });
      img.addEventListener("error", settle, { once: true });
      img.src = src;
    }
  }

  // Files out of view aren't laid out (content-visibility), taking the height of one that is until
  // they're drawn, and so are all of them in their first frame: one's laid out to be measured before
  // that, for each view and number per row, or they'd all move as it's known. What's in it apart
  // (--file-in): the browser adds a file's own padding and border to that.
  function measure() {
    const as = `${view} ${cols} ${kind}`;
    if (measured === as) return;
    const [first, second] = list.querySelectorAll("[data-idx]:not(.d-none)");
    const el = second ?? first; // (the first row has no line over it)
    if (!el) return;
    const skipped = []; // it, and its block
    for (let up = el; up !== list; up = up.parentElement) skipped.push(up);
    for (const up of skipped) up.style.contentVisibility = "visible";
    const { height } = el.getBoundingClientRect();
    const own = getComputedStyle(el);
    const around = ["paddingTop", "paddingBottom", "borderTopWidth", "borderBottomWidth"]
      .reduce((sum, side) => sum + parseFloat(own[side]), 0);
    for (const up of skipped) up.style.contentVisibility = "";
    if (!height) return; // (not on the page: next time)
    measured = as;
    list.style.setProperty("--file-h", `${height}px`);
    list.style.setProperty("--file-in", `${height - around}px`);
    if (waiting) waiting.view = null; // (the tiles out of view, as high as that now)
  }

  body.addEventListener("scroll", () => {
    if (scrolled) return;
    scrolled = true;
    requestAnimationFrame(() => { scrolled = false; pump(); });
  }, { passive: true });

  return {
    show, say, append, redraw, hide, columns, pump,
    /** The files' numbers, in the order they're drawn (those still to come too). */
    placed: () => placed,
    /** A file's tile, once it's drawn. */
    tile: (idx) => tileMap().get(idx),
    /** Where a file is in view, for it to be there as it's shown again (show): how far down it is
     * (``top``), and which it is, then those after it, and before (``idxs``: the first that's still
     * there takes its place). */
    spot(idx) {
      const tile = tileMap().get(idx);
      const n = placed.indexOf(idx);
      return tile ? { idxs: [...placed.slice(n), ...placed.slice(0, n).reverse()], top: downTo(tile) } : null;
    },
    /** Whether a picture has loaded here: drawn again, it shows at once. */
    loaded: (src) => loaded.has(src),
    /** A file's tile changed in place: it's as it'd be drawn now. */
    changed: (idx) => shown.set(idx, files.draw(files.entry(idx))),
    /** A file's box was ticked, or not, by hand: drawn anew as the choice changes next. */
    ticked: (idx) => shown.delete(idx),
  };
}
