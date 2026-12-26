// In Settings: which tool Auto picks where yt-dlp and gallery-dl both know a site, and the sites where it
// picks the other one (domains, each with its subdomains), as site chips, each with × to take it away,
// and a field to add one, or several (typed apart, or pasted: a line each, say). The choice and the
// sites are saved as they change, written as dl-ui keeps them (tiktok.com of
// "https://www.TikTok.com/@someone", each once). Sites that can't be saved (one that isn't a domain)
// stay in the field, marked, to put right; Esc there clears it.

import { numeric, on, state } from "./state.js";
import { $, api, toast } from "./util.js";

const prefer = $("#auto-prefer");
const sites = $("#auto-except");
const add = $("#auto-add");
let adding = false; // (Enter and the change it makes: one save)

const same = (a, b) => a.length === b.length && a.every((site, i) => site === b[i]);
const apart = (text) => text.split(/[\s,]+/).filter(Boolean);

/** What's saved, shown; what's being typed stays as it is. */
function show() {
  const auto = state.auto;
  if (!auto) return;
  prefer.value = auto.prefer;
  const chips = auto.except.map((site) => {
    const chip = document.createElement("span");
    chip.className = `badge rounded-pill site${numeric(site) ? " number" : ""}`;
    chip.append(Object.assign(document.createElement("span"), { textContent: site }));
    const away = document.createElement("button");
    away.type = "button";
    away.dataset.site = site;
    away.title = `Not ${site}`;
    away.setAttribute("aria-label", `Remove ${site}`);
    away.innerHTML = '<i class="bi bi-x" aria-hidden="true"></i>';
    chip.append(away);
    return chip;
  });
  for (const old of sites.querySelectorAll(".site")) old.remove();
  add.before(...chips); // (the field stays where it is, and keeps the focus)
  const { auto_defaults: initial } = state;
  $("#auto-defaults").disabled = !initial || (auto.prefer === initial.prefer && same(auto.except, initial.except));
  const summary = $("#auto-summary");
  if (summary) {
    const picked = auto.prefer === "gallerydl" ? "gallery-dl" : "yt-dlp";
    const more = auto.except.length ? ` (${auto.except.length} ${auto.except.length === 1 ? "exception" : "exceptions"})` : "";
    summary.textContent = `· prefer ${picked}${more}`;
  }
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

/** The sites in ``text`` added, after the others; if they can't be, they stay in the field, marked. */
async function more(text) {
  const added = apart(text);
  if (adding || !added.length) return;
  adding = true;
  try {
    const saved = await save({ except: [...state.auto.except, ...added] });
    add.value = saved ? "" : added.join(" ");
    add.classList.toggle("is-invalid", !saved);
    show();
  } finally {
    adding = false;
  }
}

prefer.addEventListener("change", async () => {
  await save({ prefer: prefer.value });
  show();
});

sites.addEventListener("click", async (ev) => {
  const away = ev.target.closest("button[data-site]");
  if (!away) return;
  const at = [...sites.querySelectorAll("button[data-site]")].indexOf(away);
  await save({ except: state.auto.except.filter((site) => site !== away.dataset.site) });
  show();
  (sites.querySelectorAll("button[data-site]")[at] || add).focus(); // (the next one's ×, else the field)
});

add.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    more(add.value);
  } else if (ev.key === "Escape" && add.value) {
    ev.stopPropagation(); // (not Settings' own Esc, which would close it)
    add.value = "";
    add.classList.remove("is-invalid");
  }
});
// Left with sites in it: added, as Enter does (but those that couldn't be, again)
add.addEventListener("change", () => add.classList.contains("is-invalid") || more(add.value));
add.addEventListener("input", () => add.classList.remove("is-invalid"));
// Several pasted (a field would run their lines together): each added; one, as it's typed
add.addEventListener("paste", (ev) => {
  const text = ev.clipboardData?.getData("text") || "";
  if (apart(text).length < 2) return;
  ev.preventDefault();
  more(`${add.value} ${text}`);
});

$("#auto-defaults").addEventListener("click", async () => {
  if (await save({ prefer: null, except: null })) {
    add.value = "";
    add.classList.remove("is-invalid");
    toast("Back to the defaults", "success");
  }
  show();
});

on("auto", show);
