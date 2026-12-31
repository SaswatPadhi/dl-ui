// What dl-ui says and asks at the foot of a browser that's taken over (inspect.js), one thing at a time, with the part
// of the page that it's about outlined on the picture. What the browser finds there by itself comes with the screen
// (``told``): the page's countdown; or what may be its host's limit, or say that the file was removed, which is asked
// about. Select element (the target in the bar): the next tap is dl-ui's, not the page's, and what's there is marked as
// one of KINDS. A pop-up that was blocked, with a button that opens it after all; and what a stuck plugin lacks, till
// the page is touched.

import { api, duration, esc, toast } from "./util.js";

const KINDS = [ // what an element can be marked as
  ["count", "bi-stopwatch", "Countdown"],
  ["captcha", "bi-puzzle-fill", "Captcha"],
  ["limit", "bi-hourglass-split", "Download limit"],
  ["gone", "bi-file-earmark-x", "File removed"],
  ["refused", "bi-gem", "Premium only"],
];
const ASKED = { // what dl-ui may have found, as it asks about it
  limit: ({ seconds }) => `Possible download limit: ${spelled(seconds)}`,
  gone: () => "Possible file removal",
};
const NOTICE = 5000; // ms that a notice is there
const UNITS = [[86400, "d"], [3600, "h"], [60, "min"], [1, "s"]];

/** A time in words, by its two biggest units: "1 h 5 min". */
function spelled(seconds) {
  let left = Math.round(seconds);
  const all = UNITS.map(([size, unit]) => {
    const many = Math.floor(left / size);
    left %= size;
    return many && `${many} ${unit}`;
  });
  return all.filter(Boolean).slice(0, 2).join(" ");
}

/** What a line says, whatever its numbers: one that counts down is the same line. */
const words = (text) => text.replace(/\d+/g, "#");
const icon = (name) => `<i class="bi ${name}" aria-hidden="true"></i>`;
const line = (text, before = "") => `<div class="line">${before && icon(before)}<span>${esc(text)}</span></div>`;
const button = (data, text, look = "plain", before = "") =>
  `<button type="button" class="btn ${look}" ${data}>${before && icon(before)}<span>${esc(text)}</span></button>`;

export class Guide {
  /** In a window (``dialog``), of a browser whose picture is drawn on its ``stage``. */
  constructor(dialog, stage) {
    const [foot, outline, target] = [".inspect-guide", ".inspect-outline", ".inspect-select"].map((one) => dialog.querySelector(one));
    Object.assign(this, { dialog, stage, foot, outline, target });
    target.addEventListener("click", () => this.select(!this.selecting));
    foot.addEventListener("click", (ev) => this.answered(ev.target.closest("button")?.dataset ?? {}));
    this.close();
  }

  /** A download's browser is taken over: ``job``, as it is. */
  open(job) {
    this.close();
    this.job = job.id;
    this.target.hidden = false;
    this.popups = new Map(job.solve?.popups);
    this.follow(job);
  }

  close() {
    clearTimeout(this.timer);
    Object.assign(this, { job: null, marks: [], selecting: false, selected: null, notice: null, lacks: null, touched: false });
    this.dismissed = new Set(); // the times that aren't a limit, by what they say
    this.popups = new Map(); // how many of each site's have been blocked
    this.target.hidden = true;
    this.draw();
  }

  /** What became of it since: a pop-up blocked, its plugin stuck. */
  follow(job) {
    if (job.id !== this.job) return;
    this.lacks = this.touched ? null : job.solve?.lacks;
    for (const [site, n] of job.solve?.popups ?? []) {
      if (n > (this.popups.get(site) ?? 0)) this.say({ text: `Pop-up blocked: ${site}`, site });
      this.popups.set(site, n);
    }
    this.draw();
  }

  /** What dl-ui found on its page, as it's there now. */
  told(marks) {
    this.marks = marks;
    this.draw();
  }

  /** A press that went to the page: it goes on by hand. */
  touch() {
    this.touched = true;
    this.lacks = null;
    this.draw();
  }

  say(notice) {
    clearTimeout(this.timer);
    this.notice = notice;
    this.timer = setTimeout(() => {
      this.notice = null;
      this.draw();
    }, NOTICE);
  }

  /** Whether the next tap is dl-ui's. */
  select(on) {
    Object.assign(this, { selecting: on, selected: null });
    this.stage.focus({ preventScroll: true }); // (its keys go to the browser)
    this.draw();
  }

  /** That tap, at a place on its screen: what's there. */
  async pick([x, y]) {
    const { job } = this;
    try {
      const found = await this.ask("select", { x, y });
      if (this.job !== job || !this.selecting) return;
      this.selected = found;
      this.draw();
    } catch (e) {
      toast(e);
    }
  }

  ask(what, body) {
    return api(`/jobs/${encodeURIComponent(this.job)}/screen/${what}`, { method: "POST", body });
  }

  /** One of the foot's buttons. */
  async answered({ as, confirm, dismiss, open }) {
    const { job, selected } = this;
    this.stage.focus({ preventScroll: true });
    if (dismiss) this.dismissed.add(dismiss);
    try {
      if (as) {
        this.select(false);
        await this.ask("mark", { as });
        if (as === "captcha" && this.job === job) this.say({ text: "Captcha marked", icon: "bi-check2", box: selected.box });
      } else if (confirm) await this.ask("mark", { as: confirm, found: true });
      else if (open) {
        this.notice = null;
        await this.ask("popup", { site: open });
      }
    } catch (e) {
      toast(e);
    }
    this.draw();
  }

  /** The first of these that there is: [the foot's, the part of the page that it's about]. */
  now() {
    const { selecting, selected, notice, marks, lacks } = this;
    if (selected) {
      const kinds = KINDS.map(([as, look, name]) => button(`data-as="${as}"`, name, "plain", look)).join("");
      return [`${line("Mark selection as")}<div class="answers">${kinds}</div>`, selected.box];
    }
    if (selecting) return [line("Select an element on the page")];
    if (notice) {
      const { text, site } = notice;
      return [`<div class="said">${line(text, notice.icon)}${site ? button(`data-open="${esc(site)}"`, "Open") : ""}</div>`, notice.box];
    }
    const end = marks.find(({ as, text }) => as in ASKED && !this.dismissed.has(words(text)));
    if (end) {
      const answers = button(`data-confirm="${end.as}"`, "Confirm", "main") + button(`data-dismiss="${esc(words(end.text))}"`, "Dismiss");
      return [`${line(ASKED[end.as](end))}<div class="answers">${answers}</div>`, end.box];
    }
    const count = marks.find(({ as }) => as === "count");
    if (count) return [line(`Countdown: ${duration(count.seconds)}`, "bi-stopwatch"), count.box];
    return lacks ? [`${line(lacks)}<div class="line more"><span>Continue manually</span></div>`] : [""];
  }

  draw() {
    const [html, box] = this.job ? this.now() : [""];
    if (html !== this.shown) this.foot.innerHTML = this.shown = html;
    this.foot.hidden = !html;
    this.dialog.classList.toggle("guiding", Boolean(html)); // (the hint, and what its card says, give way to it)
    this.stage.classList.toggle("selecting", this.selecting);
    this.target.setAttribute("aria-pressed", String(this.selecting));
    this.box = box;
    this.place();
  }

  /** The outline, where its part of the page is drawn: ``at``, the picture's top left corner on the stage, and how big
   * a pixel of the screen is. */
  place(at = this.at) {
    this.at = at;
    const { outline, box } = this;
    outline.hidden = !(at && box);
    if (outline.hidden) return;
    const [x, y, width, height] = box.map((n) => n * at.scale);
    Object.assign(outline.style, { left: `${at.left + x}px`, top: `${at.top + y}px`, width: `${width}px`, height: `${height}px` });
  }
}
