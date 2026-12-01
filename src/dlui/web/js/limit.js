// The overall speed limit, as a slider in the navbar: from 100 KB/s to no limit.

import { on, state } from "./state.js";
import { $, api, speed, toast } from "./util.js";

// Where the slider stops (bytes/s); one more step is no limit.
const STOPS = [100, 200, 300, 500, 1024, 2048, 3072, 5120, 10240, 20480, 30720, 51200, 102400]
  .map((k) => k * 1024);
const range = $("#speed-range");
const label = $("#speed-value");
let held = false; // while the slider is held, the server's updates wait
range.max = STOPS.length;

/** The stop nearest to a limit, on a log scale. */
const stop = (rate) => (!rate ? STOPS.length : STOPS.reduce((best, at, i) =>
  (Math.abs(Math.log(at / rate)) < Math.abs(Math.log(STOPS[best] / rate)) ? i : best), 0));

/** Show a limit; ``moved``: the slider is where it should be already. */
function show(rate, moved = false) {
  if (!moved) range.value = stop(rate);
  label.textContent = rate ? speed(rate) : "No limit";
  range.setAttribute("aria-valuetext", label.textContent);
}

range.addEventListener("pointerdown", () => { held = true; });
for (const end of ["pointerup", "pointercancel"]) range.addEventListener(end, () => { held = false; });
range.addEventListener("input", () => show(STOPS[range.value], true));
range.addEventListener("change", async () => {
  held = true; // until saved
  try {
    const body = { speed_limit: STOPS[range.value] ?? null };
    show((await api("/settings", { method: "PUT", body })).speed_limit);
  } catch (e) {
    toast(e.message);
    show(state.queue.speed_limit);
  } finally {
    held = false;
  }
});
on("queue", () => {
  if (!held) show(state.queue.speed_limit);
});
