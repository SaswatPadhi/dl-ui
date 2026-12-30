// The machine figures at the top of the Tasks window (GET /api/machine): CPU, memory and load for the
// whole machine, with dl-ui's share in brackets (its own container plus its browser's), and how many
// of dl-ui's browsers are open out of how many its browser container has room for. A bar turns amber
// from 75% full and red from 90%; Browsers turns amber when every browser is in use.

import { $, bytes } from "./util.js";

const WARM = 75; // percent
const HOT = 90;
const tiles = Object.fromEntries([...$("#tasks-machine").querySelectorAll("[data-gauge]")]
  .map((el) => [el.dataset.gauge, el]));

/** Set an element's text if it changed (so that nothing is redrawn for nothing). */
function put(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

/** A size as its number and its unit: "2.9 GB" is ["2.9", "GB"]. */
const sized = (n) => bytes(n).split("\u00a0");

/** One tile: its figure (``n``, ``unit``), dl-ui's ``share``, the detail at the right (``of``), how
 * full its bar is (``fill``, in percent), its colour (``tone``), and the bar's segments (``segments``
 * of them, ``taken`` filled; else one, filled by ``fill``). */
function show(tile, { n = "—", unit = "", share = "", of = "", fill = 0, tone = "", segments = 1, taken = null, title = "" }) {
  put(tile.querySelector(".task-stat-n"), n);
  const units = tile.querySelector(".task-stat-unit");
  put(units, unit);
  units.classList.toggle("pct", unit === "%");
  put(tile.querySelector(".task-stat-share"), share);
  put(tile.querySelector(".task-stat-of"), of);
  tile.classList.toggle("warm", tone === "warm");
  tile.classList.toggle("hot", tone === "hot");
  if (tile.title !== title) tile.title = title;
  const bar = tile.querySelector(".task-stat-bar");
  const count = Math.max(1, segments);
  if (bar.children.length !== count) bar.innerHTML = "<span><i></i></span>".repeat(count);
  [...bar.children].forEach((segment, i) => {
    const width = `${taken == null ? Math.min(100, Math.max(0, fill)) : i < taken ? 100 : 0}%`;
    if (segment.firstElementChild.style.width !== width) segment.firstElementChild.style.width = width;
  });
  bar.setAttribute("aria-valuenow", String(Math.round(Math.min(100, Math.max(0, fill)))));
}

/** Amber or red, by how full. */
const toneOf = (percent) => (percent >= HOT ? "hot" : percent >= WARM ? "warm" : "");

/** All four as the server says them, or (none) not known yet. */
export function drawMachine(now = null) {
  const { cpu = null, memory = null, load = null, browsers = null } = now || {};
  if (cpu) {
    const cores = `${cpu.cores} ${cpu.cores === 1 ? "core" : "cores"}`;
    const share = cpu.dlui == null ? "" : `(${Math.round(cpu.dlui)}%)`;
    show(tiles.cpu, {
      n: String(Math.round(cpu.used)), unit: "%", share, of: cores, fill: cpu.used, tone: toneOf(cpu.used),
      title: `${Math.round(cpu.used)}% of ${cores}${cpu.dlui == null ? "" : ` · dl-ui ${Math.round(cpu.dlui)}%`}`,
    });
  } else show(tiles.cpu, {});
  if (memory) {
    const [n, unit] = sized(memory.used);
    const part = 100 * memory.used / (memory.total || 1);
    show(tiles.memory, {
      n, unit, share: memory.dlui == null ? "" : `(${bytes(memory.dlui)})`, of: `of ${bytes(memory.total)}`,
      fill: part, tone: toneOf(part),
      title: `${bytes(memory.used)} of ${bytes(memory.total)}${memory.dlui == null ? "" : ` · dl-ui ${bytes(memory.dlui)}`}`,
    });
  } else show(tiles.memory, {});
  if (load && cpu) {
    const [one, five, fifteen] = load.map((n) => n.toFixed(2));
    const part = 100 * load[0] / cpu.cores;
    show(tiles.load, {
      n: one, of: `${five} · ${fifteen}`, fill: part, tone: toneOf(part),
      title: `Load average over 1, 5 and 15 minutes: ${one}, ${five}, ${fifteen}`,
    });
  } else show(tiles.load, {});
  if (browsers) {
    const { used, room } = browsers;
    show(tiles.browsers, {
      n: room ? String(used) : "—", of: `of ${room}`, fill: room ? 100 * used / room : 0,
      tone: room && used >= room ? "warm" : "", segments: room, taken: room ? used : 0,
      title: room ? `${used} of ${room} in use` : "",
    });
  } else show(tiles.browsers, {});
}
