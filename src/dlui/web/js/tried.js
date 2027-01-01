// How a file host's plugin does on recordings of its host: a line under it, in Review plugin (review.js) and in the
// plugin editor (plugins.js). It says how many of the saved ones the plugin gets through, and opens a list of them:
// when each was made, where the plugin stops if it does, and a button that deletes it. In Review plugin it also says
// how the plugin does on the recording that it was learned from.

import { ask } from "./ask.js";
import { api, esc, stamp, toast } from "./util.js";

export class Tried {
  /** The line in ``el``. ``deleted()``: one of the saved recordings has been. */
  constructor(el, deleted) {
    Object.assign(this, { el, saved: [], check: null, problem: "", open: false });
    el.addEventListener("click", (ev) => {
      const one = this.saved[ev.target.closest("[data-delete]")?.dataset.delete];
      if (one) this.remove(one).then((done) => done && deleted(), toast);
      if (!ev.target.closest("[data-saved]")) return;
      this.open = !this.open;
      this.draw();
      el.querySelector("[data-saved]").focus({ preventScroll: true });
    });
  }

  /** ``saved``: the recordings, each with how the plugin does on it; ``check``: how it does on its own. */
  show(saved, check = null) {
    Object.assign(this, { saved, check, problem: "", open: this.open && saved.length > 0 });
    this.draw();
  }

  /** A JSON or plugin-schema error, shown in red in place of recording results. */
  error(message) {
    this.problem = message || "";
    this.draw();
  }

  draw() {
    const { el, saved, check, problem, open } = this;
    if (problem) {
      el.innerHTML = `<div class="line"><span class="wrong"><i class="bi bi-exclamation-circle-fill"
        aria-hidden="true"></i> ${esc(problem)}</span></div>`;
      el.hidden = false;
      return;
    }
    const works = saved.filter(({ why }) => !why).length, unsure = saved.find((one) => one.unsure);
    const count = unsure ? esc(unsure.why) : `Works on ${works} of ${saved.length} saved${check ? "" : " recordings"}`;
    const own = !check ? "" : `<button type="button" class="own ${check.why ? "bad" : "good"}" data-own>${
      check.where ? `Stops at ${esc(check.where)}` : esc(check.why ?? "Reaches the download link")}</button>`;
    const all = !saved.length ? "" : `<button type="button" class="${works < saved.length ? "bad" : ""}" data-saved
      aria-expanded="${open}">${count} <i class="bi bi-chevron-${open ? "down" : "up"}" aria-hidden="true"></i></button>`;
    const reason = ({ where, why }) => (where ? `Stops at ${where}: ${why[0].toLowerCase()}${why.slice(1)}` : why);
    const rows = saved.map((one, n) => `<div class="saved ${one.why ? "bad" : "good"}"><i class="bi ${
      one.why ? "bi-exclamation-circle-fill" : "bi-check-circle-fill"}" aria-hidden="true"></i>
      <div class="what">${esc(stamp(one.at))}${one.why ? `<small>${esc(reason(one))}</small>` : ""}</div>
      <button type="button" class="btn btn-sm" data-delete="${n}" title="Delete recording" aria-label="Delete recording"><i
        class="bi bi-trash" aria-hidden="true"></i></button></div>`);
    el.innerHTML = `${open ? `<div class="all">${rows.join("")}</div>` : ""}<div class="line">${own}${all}</div>`;
    el.hidden = !own && !all;
  }

  async remove({ host, name, at }) {
    if (!await ask(`Delete the recording from ${stamp(at)}?`, { ok: "Delete", danger: true })) return false;
    await api(`/plugins/${encodeURIComponent(host)}/recordings/${encodeURIComponent(name)}`, { method: "DELETE" });
    return true;
  }
}
