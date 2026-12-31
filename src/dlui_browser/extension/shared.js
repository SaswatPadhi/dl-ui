"use strict";
// What record.js and page.js, the scripts after this one, both need: how long a page's words say, read in one way
// for countdowns and limits alike; where an element is on the display; and what record.js tells page.js of the page.
/* exported howLong, onDisplay, PATIENT, SEEN */

const PATIENT = 300; // seconds of a countdown that's waited for at a page: a longer one is the host's limit
const SECONDS = { d: 86_400, h: 3600, m: 60, s: 1 };
// "5 minutes", "2h", "1.5 hours", "an hour": not "5 MB", "3 m/s", or the "59 minutes" of "01:59 minutes"
const AMOUNT = new RegExp(String.raw`(?<![\w:.])(\d+(?:\.\d+)?)\s*(d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)(?![\w/])`
  + String.raw`|\b(?:an?|one)\s+(day|hour|minute|second)\b`, "gi");
const CLOCK = /(?<![\d:])(\d{1,3}):(\d\d)(?::(\d\d))?(?![\d:])/g;

/** The seconds that a text says: "1 hour, 5 min", "2h 5m", "an hour", "1:05:00". Of several ("1 file an hour. Come
 * back in 35 minutes"), the shortest: what's left is never longer than what a host wants between two. With ``count``,
 * a number that's alone in it is of seconds. Null if it says none. */
function howLong(text, count = false) {
  const all = [], apart = text.replace(/(?<=\d[dhm])(?=\d)/gi, " "); // ("1h5m")
  let end = -1;
  for (const found of apart.matchAll(AMOUNT)) {
    const [whole, n = 1, unit = found[3]] = found, took = n * SECONDS[unit[0].toLowerCase()];
    // (what goes on from the one before is a part of it: "1 hour and 5 minutes")
    if (end >= 0 && /^[\s,]*(and\s+)?$/i.test(apart.slice(end, found.index))) all.push(all.pop() + took);
    else all.push(took);
    end = found.index + whole.length;
  }
  for (const [, first, second, third] of text.matchAll(CLOCK)) {
    const [a, b, c] = [first, second, third].map(Number);
    all.push(third === undefined ? 60 * a + b : 3600 * a + 60 * b + c);
  }
  if (all.length) return Math.min(...all);
  const numbers = text.match(/\d+/g);
  return count && numbers?.length === 1 ? Number(numbers[0]) : null;
}

/** Where an element is on the display, as far as it's in view: x, y, width and height; or null. */
function onDisplay(element) {
  const { left, top, right, bottom } = element.getBoundingClientRect();
  const [from, to] = [[Math.max(0, left), Math.max(0, top)], [Math.min(innerWidth, right), Math.min(innerHeight, bottom)]];
  if (to[0] - from[0] < 4 || to[1] - from[1] < 4) return null;
  const [[x, y], [x1, y1]] = [from, to].map(([across, along]) =>
    [mozInnerScreenX + across, mozInnerScreenY + along].map((at) => Math.round(at * devicePixelRatio)));
  return [x, y, x1 - x, y1 - y];
}

// (record.js's: what's to be outlined on the page; what has a text of its; and a selector for that)
const SEEN = { marks: () => [], holder: () => null, named: () => undefined };
