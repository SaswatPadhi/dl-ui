// In Settings: which tool Auto picks where yt-dlp and gallery-dl both know a site, and the sites
// where it picks the other one (domains, each with its subdomains). The choice is saved as it's
// made; the sites as their box is left, written as dl-ui keeps them (tiktok.com of
// "https://www.TikTok.com/@someone", each once). Sites that can't be saved (a line that isn't a
// domain) stay as they were typed, to put right; Esc in the box puts back what's saved.

import { on, state } from "./state.js";
import { $, api, toast } from "./util.js";

const prefer = $("#auto-prefer");
const sites = $("#auto-except");

const lines = (text) => text.split("\n").map((line) => line.trim()).filter(Boolean);
const same = (a, b) => a.length === b.length && a.every((site, i) => site === b[i]);

/** What's saved, shown; sites being typed, or that couldn't be saved, stay as they are. */
function show() {
  const auto = state.auto;
  if (!auto) return;
  prefer.value = auto.prefer;
  if (document.activeElement !== sites && !sites.classList.contains("is-invalid")) {
    sites.value = auto.except.join("\n");
  }
  const { auto_defaults: initial } = state;
  $("#auto-defaults").disabled = !initial || (auto.prefer === initial.prefer && same(auto.except, initial.except));
}

/** Whether a change was saved (else it says why). */
async function save(body) {
  try {
    const { auto } = await api("/settings", { method: "PUT", body: { auto: body } });
    state.auto = auto;
    return true;
  } catch (e) {
    toast(e.message);
    return false;
  }
}

/** Sites as saved, again: what was typed is let go. */
function reset() {
  sites.classList.remove("is-invalid");
  sites.value = state.auto.except.join("\n");
}

prefer.addEventListener("change", async () => {
  await save({ prefer: prefer.value });
  show();
});

sites.addEventListener("input", () => sites.classList.remove("is-invalid"));

sites.addEventListener("change", async () => {
  if (same(lines(sites.value), state.auto.except)) return;
  const saved = await save({ except: lines(sites.value) });
  sites.classList.toggle("is-invalid", !saved);
  if (saved) toast("Saved", "success");
  show();
});

sites.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape" || (same(lines(sites.value), state.auto.except) && !sites.classList.contains("is-invalid"))) return;
  ev.stopPropagation(); // (not Settings' own Esc, which would close it)
  reset();
});

$("#auto-defaults").addEventListener("click", async () => {
  if (await save({ prefer: null, except: null })) {
    reset();
    toast("Back to the defaults", "success");
  }
  show();
});

on("auto", show);
