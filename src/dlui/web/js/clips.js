// A video's clips, cut from across it, play one after another over its picture while the mouse rests
// on it, or on a touch screen once it's swiped across; the next one loads as one plays, and once the
// first is in, the others are fetched too, as many at once as the server cuts a download's (Settings:
// the last file's first), while pictures wait. Under the picture, a strip has a segment for each clip:
// the playing one's lit, one being cut striped, one not cut yet faint; tapped, that clip alone plays,
// over and over (until the next swipe, or the mouse comes back). The server cuts each as it's first
// asked for (the first files' first ones ahead). One it couldn't cut just now (503: its site didn't
// answer, say) isn't taken for the last (404), so they're fetched here, to see which, rather than by the
// video itself: those there are play in turn, and the others are asked for again, one at a time and less
// often while they still can't be cut; not before the server says (Retry-After: when MEGA's quota lets
// them come, used up on the job's profile). The server cuts the clips of the file asked for last first,
// then others' asked for before.

import { state } from "./state.js";

// The clips a video has, as Settings has them (previews.chosen); a short one, or one of unknown
// length, has one
const clipCount = () => state.queue.previews?.clip_places?.length || 5;
const SHORT = 12; // s: shorter, a video has one (previews.SHORT)
const RETRY = 3000; // ms before a clip is asked for again; twice as long each time, up to a minute
const atOnce = () => state.queue.previews?.clips_at_once || 2; // fetched at once (as cut)

/** Clip ``n``'s segment of its video's strip (faint, ``ghost``, while it isn't cut): tapped, that
 * clip plays over and over. */
const dot = (n, ghost = false) => `<button type="button" class="clip-dot${ghost ? " ghost" : ""}" data-n="${n}" style="grid-column: ${n + 1}"
  title="Play clip ${n + 1} over and over" aria-label="Play clip ${n + 1} over and over"></button>`;

/** A video's strip, under its picture, from the first: a segment for each clip it may have, back to
 * back as a timeline's, those not cut yet faint in their places. */
export const dotsOf = (it) => `<span class="clip-dots" style="--slots: ${slots(it)}">${
  Array.from({ length: slots(it) }, (_, n) => dot(n, !(it.clips || []).includes(n))).join("")}</span>`;

/** The places for a video's dots: one for each clip it may have (a length unknown here may be found). */
const slots = (it) => (it.duration && it.duration < SHORT ? 1 : clipCount());

/** Put a clip's video away, its picture let go (the clip stays fetched, for its turn). */
function drop(video) {
  if (!video) return;
  if (video.src.startsWith("blob:")) URL.revokeObjectURL(video.src);
  video.removeAttribute("src"); // and stop loading it
  video.load();
  video.remove();
}

// A mouse plays a video's clips once it rests on it, REST ms moving REST_PX at most (a hand's
// tremor): moved across files, however slowly, it plays none.
const REST = 800;
const REST_PX = 4;

/** Plays the clips of a list's videos. ``files``, what the list shows, says: ``entry(idx)``, a file
 * by its number; ``key(it)``, what a video is known by for good; ``clip(it, n)``, its clip ``n``'s
 * address. It's told of a clip ``cut(idx)`` (its strip as it's drawn now), of a file that has
 * ``none(idx)`` after all, and once no more clips are on their way (``idle()``). */
export function clipPlayer(list, files) {
  // Videos found here to have no clips: their files count as having none, as those the server found
  // none of do (null).
  const clipless = new Set();
  let clipping = 0; // clips on their way
  let clips = null; // {tile, timer, wait, at, player: {loop, stop}}

  /** Play a video tile's clips one after another, or clip ``first`` over and over. With ``cutOnly`` (its
   * video is being streamed), only those that are cut already play: none is asked for that isn't, as the
   * server would cut it from the video, which the stream fetches too. */
  function playClips(tile, first = -1, cutOnly = false) {
    const it = files.entry(tile.dataset.idx);
    const key = files.key(it); // (as none() names it)
    const pic = tile.querySelector(".pic");
    const clipsOf = clipCount(); // (as Settings had them as it started)
    let count = clipsOf; // how many it has: fewer once the server says one past the last isn't there
    const had = new Set(it.clips); // those cut
    const wanted = (n) => !cutOnly || had.has(n); // (to be asked for)
    const asked = new Map(); // those on their way: how many fetches of each
    const failed = new Set(); // those it couldn't cut just now, the first to fail first
    let retry = null; // the next try of one of them: {timer, fetching}
    let wait = RETRY;
    let notBefore = 0; // when the server said to ask again (Retry-After: MEGA's quota, used up)
    let playing = null; // the clip shown; ended, it holds its last picture until the next plays
    let only = first; // the clip that plays over and over, once its dot is tapped
    let stopped = false;
    const url = (n) => files.clip(it, n);
    const get = (n, signal) => {
      asked.set(n, (asked.get(n) || 0) + 1);
      clipping += 1;
      paint();
      return fetch(url(n), { signal })
        .then((res) => {
          if (res.ok) return res.blob();
          const after = Number(res.headers.get("Retry-After")); // (s)
          if (after > 0) notBefore = Date.now() + after * 1000;
          return Promise.reject(res.status);
        })
        .then((blob) => {
          cut(n);
          return blob;
        })
        .finally(() => {
          if (asked.get(n) > 1) asked.set(n, asked.get(n) - 1);
          else asked.delete(n);
          if (!stopped) {
            paint();
            more(); // the others, once one is in
          }
          if (!--clipping) files.idle(); // then the pictures
        });
    };
    const fetching = new AbortController(); // the clips' fetches, stopped with the player
    const blobs = new Map(); // n -> clip n's fetch: here, or on its way (one that failed: forgotten)
    const clip = (n) => {
      if (!blobs.has(n)) {
        blobs.set(n, get(n, fetching.signal));
        blobs.get(n).catch(() => blobs.delete(n)); // (asked for again when it's next wanted)
      }
      return blobs.get(n);
    };
    let dots = tile.querySelector(".clip-dots"); // (drawn with its tile)
    if (!dots) {
      dots = Object.assign(document.createElement("span"), { className: "clip-dots" });
      pic.after(dots); // (under its picture)
      dots.style.setProperty("--slots", slots(it));
    }
    const start = wanted(first) && first >= 0 ? first : [...Array(clipsOf).keys()].find(wanted) ?? 0;
    let next = load(start); // null while none is to be had
    // Once it's in (if the video's still wanted), the others, in their order, a few at a time.
    const rest = Array.from({ length: clipsOf - 1 }, (_, k) => (start + k + 1) % clipsOf);
    function more() {
      while (!stopped && asked.size < atOnce() && rest.length) {
        const n = rest.shift();
        if (n >= count || blobs.has(n) || failed.has(n) || !wanted(n)) continue;
        clip(n).catch((status) => status === 404 && n > 0 && last(n)); // (one past the last)
      }
    }

    function load(n) {
      const video = Object.assign(document.createElement("video"), { muted: true, playsInline: true, preload: "auto" });
      video.dataset.n = n;
      video.addEventListener("canplay", () => video === next && (!playing || playing.ended || only === n) && swap(), { once: true });
      video.addEventListener("ended", () => video === playing && next?.readyState >= 3 && swap());
      clip(n)
        .then((blob) => { if (!stopped && video === next) video.src = URL.createObjectURL(blob); })
        .catch((status) => video === next && !stopped && missing(n, status)); // (or the network's error)
      return video;
    }
    /** A segment for each clip it may have: those cut, the playing one's lit, a striped one for each
     * being cut, a faint one for each other. */
    function paint() {
      const places = Math.min(count, Number(dots.style.getPropertyValue("--slots")) || clipsOf);
      dots.style.setProperty("--slots", places); // (fewer, once one past the last is found: each as wide)
      for (let n = 0; n < clipsOf; n++) {
        let el = dots.querySelector(`[data-n="${n}"]`);
        const ghost = !had.has(n) && !asked.has(n);
        if (n >= places) {
          el?.remove();
          continue;
        }
        if (!el) {
          dots.insertAdjacentHTML("beforeend", dot(n)); // (in its own place)
          el = dots.lastElementChild;
        }
        el.classList.toggle("ghost", ghost);
        el.classList.toggle("wait", !had.has(n) && asked.has(n));
        el.classList.toggle("on", playing?.dataset.n === String(n));
      }
    }
    /** Clip ``n`` is cut: its dot stays, also when the file is drawn again (as it's drawn now). */
    function cut(n) {
      had.add(n);
      const now = files.entry(it.idx);
      if (now?.preview !== it.preview || now.clips.includes(n)) return;
      now.clips = [...now.clips, n].sort((a, b) => a - b);
      files.cut(now.idx);
    }
    /** Play clip ``n`` alone, over and over: at once if it's playing or here, else once it is. */
    function loop(n) {
      if (!wanted(n)) return; // (not cut: the stream's video isn't fetched for it)
      only = n;
      if (playing?.dataset.n === String(n)) {
        playing.loop = true;
        if (playing.ended) playing.play().catch(() => {});
        drop(next);
        next = null;
      } else if (next?.dataset.n !== String(n)) {
        drop(next);
        next = load(n);
      } else if (next.readyState >= 3) swap();
    }
    /** The clip to play after ``n``: the next that may be had, else ``n`` again; -1 if none. */
    function after(n) {
      for (let k = 1; k <= count; k++) {
        const m = (n + k) % count;
        if (!failed.has(m) && wanted(m)) return m;
      }
      return -1;
    }
    function swap() {
      const old = playing;
      playing = next;
      playing.loop = Number(playing.dataset.n) === only;
      pic.append(playing);
      playing.play().catch(() => {});
      drop(old);
      next = playing.loop ? null : load(after(Number(playing.dataset.n)));
      paint();
    }
    function missing(n, status) {
      if (cutOnly) had.delete(n); // (gone since: not asked for again, nor cut)
      else if (status === 404 && n === 0 && !playing) return none();
      if (n === only) only = -1; // not to be had just now: each in turn again
      if (cutOnly) failed.add(n);
      else if (status === 404 && n > 0) last(n);
      else { failed.add(n); tryAgain(); } // the others meanwhile
      const m = after(playing ? Number(playing.dataset.n) : n);
      next = m >= 0 ? load(m) : null;
    }
    /** None at all: not a video after all, so its file has no preview, nor a strip (its picture as
     * tall as any other's then). */
    function none() {
      tile.removeAttribute("data-preview");
      dots.remove();
      clipless.add(key);
      files.none(Number(tile.dataset.idx));
      stopClips();
    }
    /** None from ``n`` on (a short video's). */
    function last(n) {
      count = Math.min(count, n);
      for (const m of failed) if (m >= count) failed.delete(m);
    }
    /** Ask for the first clip that couldn't be cut again, after a while; it plays in its turn
     * once it's there (the browser keeps it), or at once if none was to be had. */
    function tryAgain() {
      if (retry || stopped || !failed.size) return;
      const n = failed.values().next().value;
      const fetching = new AbortController();
      const timer = setTimeout(() => get(n, fetching.signal)
        .then(() => {
          if (stopped) return;
          failed.delete(n);
          wait = RETRY;
          if (only < 0) next ??= load(n);
        })
        .catch((status) => {
          if (stopped) return;
          if (status === 404 && n > 0) return last(n);
          if (status === 404 && !playing) return none();
          failed.delete(n); // to the back, and later
          failed.add(n);
          wait = Math.min(wait * 2, 60000);
        })
        .finally(() => {
          retry = null;
          tryAgain();
        }), Math.max(wait, notBefore - Date.now())); // (not before the server said)
      retry = { timer, fetching };
    }
    return {
      loop,
      stop() {
        stopped = true;
        clearTimeout(retry?.timer);
        retry?.fetching.abort();
        fetching.abort();
        drop(playing);
        drop(next);
        playing = next = null;
        asked.clear();
        paint(); // the segments of the clips that are cut, none lit, the others faint
      },
    };
  }

  function stopClips() {
    if (!clips) return;
    clearTimeout(clips.timer);
    clips.player?.stop();
    clips = null;
  }

  /** Play a tile's clips once it has been under the pointer for ``wait`` ms: a mouse's resting there
   * (``at``, where it is: each move further than REST_PX starts the wait over). */
  function preview(tile, wait, at = null) {
    if (tile === clips?.tile) return;
    stopClips();
    clips = { tile, player: null, wait, at };
    startWait(clips);
  }

  /** Start the wait for a tile's clips (over, if it was under way). */
  function startWait(played) {
    clearTimeout(played.timer);
    played.timer = setTimeout(() => { played.player = playClips(played.tile); }, played.wait);
  }

  // A segment tapped: its clip plays over and over, at once.
  list.addEventListener("click", (ev) => {
    const el = ev.target.closest(".clip-dot");
    if (!el) return;
    ev.preventDefault(); // the file stays chosen or not
    const tile = el.closest(".file-tile");
    if (clips?.tile === tile && clips.player) return clips.player.loop(Number(el.dataset.n));
    stopClips();
    clips = { tile, timer: null, player: playClips(tile, Number(el.dataset.n)) };
  });

  list.addEventListener("pointerover", (ev) => {
    const tile = ev.target.closest(".file-tile[data-preview]");
    if (ev.pointerType === "mouse" && tile) preview(tile, REST, { x: ev.clientX, y: ev.clientY });
  });

  list.addEventListener("pointermove", (ev) => {
    const played = clips;
    if (ev.pointerType !== "mouse" || !played?.at || played.player) return;
    if (Math.max(Math.abs(ev.clientX - played.at.x), Math.abs(ev.clientY - played.at.y)) <= REST_PX) return;
    played.at = { x: ev.clientX, y: ev.clientY }; // still moving: its wait starts over
    startWait(played);
  });

  list.addEventListener("pointerout", (ev) => {
    if (ev.pointerType === "mouse" && clips && !clips.tile.contains(ev.relatedTarget)) stopClips();
  });

  // On a touch screen, swiping sideways across videos plays the clips of the one under the finger;
  // they play on once it lifts, until the next touch. Up and down, the dialog scrolls as ever
  // (touch-action: pan-y), and a swipe doesn't choose or unchoose a file.
  let swipe = null; // {x, y, sideways}: where the finger came down
  let swiped = 0; // when the last swipe ended: a click it brings is no tap
  list.addEventListener("pointerdown", (ev) => {
    if (ev.pointerType !== "touch" || ev.target.closest(".clip-dot")) return; // a dot: one clip plays on
    stopClips(); // a new touch: what played stops
    swipe = { x: ev.clientX, y: ev.clientY, sideways: false };
  });

  list.addEventListener("pointermove", (ev) => {
    if (ev.pointerType !== "touch" || !swipe) return;
    const dx = Math.abs(ev.clientX - swipe.x);
    swipe.sideways ||= dx > 10 && dx > Math.abs(ev.clientY - swipe.y);
    const under = swipe.sideways && document.elementFromPoint(ev.clientX, ev.clientY);
    const tile = under && under.closest(".file-tile[data-preview]");
    if (tile && list.contains(tile)) preview(tile, 150);
  });

  for (const type of ["pointerup", "pointercancel"]) {
    list.addEventListener(type, (ev) => {
      if (ev.pointerType !== "touch" || !swipe) return;
      if (swipe.sideways) swiped = performance.now();
      swipe = null;
    });
  }

  list.addEventListener("click", (ev) => {
    if (performance.now() - swiped > 400) return; // a tap
    ev.preventDefault(); // a swipe's own click: the file stays chosen or not
    ev.stopPropagation(); // nor is it downloaded now (⚡)
  }, true);

  return {
    stop: stopClips,
    /** Play a file's clips in ``el``, as its tile would play them (``el`` is drawn as one is: its
     * ``data-idx``, a ``.pic``, and its strip after that): one after another, or, with ``n``, clip ``n``
     * alone, over and over (as its segment is tapped). What plays elsewhere stops. With ``cutOnly`` (its
     * video is being streamed), only the clips that are cut play, and none if none is: its picture stays. */
    show(el, n = -1, cutOnly = false) {
      if (clips?.tile === el && clips.player && n >= 0) return clips.player.loop(n);
      stopClips();
      if (cutOnly && !files.entry(el.dataset.idx)?.clips?.some((m) => m < clipCount())) return;
      clips = { tile: el, timer: null, player: playClips(el, n, cutOnly) };
    },
    /** The tile whose clips play (or are about to), if any. */
    tile: () => clips?.tile,
    /** Whether clips are on their way. */
    busy: () => clipping > 0,
    /** Whether a video was found here to have no clips. */
    none: (it) => clipless.has(files.key(it)),
  };
}
