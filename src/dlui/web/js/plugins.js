// Config editor, opened from a tool's Config button in Settings (settings.js): the tool's config files (api/configs.py),
// GLOBAL, which each download gets, and each proxy profile's, which its downloads get over it; and its plugins
// (api/plugins.py), if it takes some. They're listed on the left, or in a menu on phones, a profile's in its color,
// and the selected one is edited. The editor is a textarea with transparent text under a syntax-highlighted copy of it
// (Prism, vendored, loaded when the editor first opens). The copy wraps like the textarea, numbers its lines and marks
// some: in a plugin, a "# dl-ui: until <issue>" line (amber, with the issue linked); in a config, lines that may tell a
// site who the user is, and those with a setting that the tool doesn't know (amber), and those that dl-ui's own options
// go over (gray, struck out); in either, the line an error message names (red, until the text changes). Files that the
// tool doesn't load, and profiles without a config, are grayed out in the list. The server validates a save (a tool is
// run on its config; Python must compile, a file host's plugin must be a JSON object); why a save failed, or a file
// isn't loaded, is shown below the editor, and so is how a file host's plugin does on the recordings saved of its host,
// as it's typed (tried.js). Also: creating a plugin by name, deleting with Undo, GLOBAL's defaults, a save prompt when
// closing with unsaved changes, and Tab inserting two spaces.

import { choose } from "./ask.js";
import { opened, still } from "./back.js";
import { fadeAfterNames } from "./form.js";
import { closes } from "./sheet.js";
import { proxyBadge, state, toolBadge } from "./state.js";
import { Tried } from "./tried.js";
import { $, api, debounce, esc, toast, undoable } from "./util.js";

const sheet = $("#plugins-sheet");
const list = $("#plugins-list");
const menu = $("#plugins-menu");
const chosen = $("#plugins-chosen");
const typed = $("#plugins-text");
const shown = sheet.querySelector(".code-shown");
const code = sheet.querySelector(".code");
const said = $("#plugins-said");
const tried = new Tried($("#plugins-tried"), () => tryIt());
const saveBtn = $("#plugins-save");
const deleteBtn = $("#plugins-delete");
const defaultsBtn = $("#plugins-defaults");
const useGlobal = $("#plugins-global");
const shut = Object.getPrototypeOf(sheet).close; // The native close; sheet.close is overridden below.
// Path of a new plugin file for each plugin kind, and the file's initial text
const PATHS = {
  modules: (name) => `${name}.py`,
  packages: (name) => `${name}/yt_dlp_plugins/extractor/${name}.py`,
  hosts: (name) => `${name}.json`,
};
const FIRST = { modules: "", packages: "", hosts: "{\n}\n" };
const INDENT = "  "; // Inserted by Tab, in every language
// A line naming the upstream issue that a plugin works around (mirrors UNTIL in downloaders/upstream.py; group 1 is
// the issue URL), and the line number at the end of an error message ("SyntaxError: invalid syntax (line 4)")
const TICKET = /^[ \t]*#[ \t]*dl-ui:[ \t]*until[ \t]+(https:\/\/(?:github\.com|codeberg\.org)\/[\p{L}\p{N}_.-]+\/[\p{L}\p{N}_.-]+\/issues\/\p{Nd}+)(?![\p{L}\p{N}_/.-])/u;
const NAMED_LINE = /\(line (\d+)\)$/;
// A config's setting that may tell a site who the user is, or let another in as them: by words that all of the tools use
// in such options' names (a hint, not a guarantee); not a comment, nor one that's set to nothing
const SENSITIVE = new RegExp(String.raw`^(?![ \t]*"?[#;]).*(?<![a-z])(?:user(?:name)?|pass(?:word|wd|phrase)?|two-?factor|netrc|login|token`
  + String.raw`|secret|bearer|(?:api|auth)[-_]?key|cookies?|session|sid|auth(?:entication|orization)?|headers?|referr?er|user-?agent`
  + String.raw`|client[-_](?:certificate|id))(?![a-z])(?!["']?[ \t]*[:=][ \t]*(?:null|""|'')?,?[ \t]*$)`, "i");

// Editor state: the tool; its config files and its plugins from the API, as the files of one list (``files``: each with
// its path, or its profile; whether it's editable, or the reason it's locked; why the tool doesn't load it; and its
// text, if it's known); whether plugins can be written (``writable``); the open file's path; its saved text (null for a
// new plugin not saved yet); and the error from the last failed save
let tool = null;
let files = [];
let writable = false;
let first = ""; // The text that dl-ui writes in GLOBAL first
let path = null;
let saved = null;
let wrong = "";
let flagged = null; // The line an error names and the text it refers to; marked only while that text is unchanged
let digits = 3; // Width of the line-number gutter in digits (--digits), at least 3
let picked = 0; // Number of the file, or tool, last picked: what comes later than that of another isn't shown
let opens = 0; // How many times it was opened
let given = null; // What the editor was opened with, to be changed and saved: its path, its text, and what's called then
let prism = null; // Promise for Prism, once loading has started
let under = null; // Promise for the save under way: a config's takes as long as its tool does to check it
let trying = null; // AbortController for the live check request in flight, if any

/** Open the editor for tool t (as in the state), with GLOBAL selected. */
export const openConfigs = (t) => open(t);

/** Open it with text for the plugin at path, not saved yet (review.js): saved() is called once it is. */
export const openPlugins = (t, unsaved) => open(t, unsaved);

async function open(t, unsaved = null) {
  const mine = ++picked, here = still();
  opens++;
  tool = t;
  files = [];
  path = null;
  $("#plugins-tool").innerHTML = toolBadge(t.id);
  try {
    const [configs, plugins] = await Promise.all([
      t.config ? api(`/tools/${t.id}/configs`) : null, t.plugin_kind ? api(`/tools/${t.id}/plugins`) : null]);
    if (mine !== picked || !here()) return;
    if (configs) took(configs);
    if (plugins) took(plugins);
  } catch (e) {
    toast(e);
    return;
  }
  if (unsaved && !files.some((file) => file.path === unsaved.path)) files.push(fresh(unsaved.path, unsaved.text));
  sheet.showModal();
  opened(sheet);
  loadPrism().then(paint, () => {}); // Without Prism, the text stays plain.
  if (!await show(unsaved?.path ?? files[0]?.path ?? null) || !unsaved) return;
  given = unsaved;
  typed.value = unsaved.text;
  paint();
  draw();
  tryIt();
}

/** A new plugin, not saved yet. */
const fresh = (path, text) => ({ path, text, editable: true, why: null, fresh: true,
  language: tool.plugin_kind === "hosts" ? "json" : "python" });

/** Take a listing from the API, of the tool's config files or of its plugins, in place of the last one. */
function took(listing) {
  if (listing.configs) {
    first = listing.first;
    const configs = [["", null], ...state.proxies.profiles.map((p) => [p.id, p])].filter(([id]) => listing.configs[id]).map(([id, p]) => {
      const it = listing.configs[id];
      const editable = !it.locked && listing.writable;
      const { language, writable } = listing;
      return { path: `config ${id}`, config: true, profile: p, ...it, editable, writable, why: it.problem, language };
    });
    files = [...configs, ...files.filter((file) => !file.config)];
  } else {
    writable = listing.writable;
    files = [...files.filter((file) => file.config), ...listing.files.map((file) => ({ ...file, language: listing.language }))];
  }
}

// Config files as Prism colors them: an option or a setting's name, then its value. (Greedy: the start of a line is
// looked for in the whole text, not in what the other patterns left.)
const lines = (pattern) => ({ pattern, greedy: true });
const GRAMMARS = {
  flags: { comment: lines(/^[ \t]*#.*/m), property: lines(/^[ \t]*-{0,2}[\w-]+/m), operator: /^[ \t]*[:=](?=[ \t])/, string: /\S.*/ },
  ini: { comment: lines(/^[ \t]*[#;].*/m), keyword: lines(/^[ \t]*\[.*\]/m), property: lines(/^[ \t]*[^\s=][^=\n]*?(?=[ \t]*=)/m), operator: /=/, string: /\S.*/ },
  yaml: { comment: lines(/(?:^|[ \t])#.*/m), property: lines(/^(?: |- )*["']?[\w-]+["']?(?=[ \t]*:(?:[ \t]|$))/m), punctuation: /[:\-[\]{},](?=\s|$)/m,
    boolean: /\b(?:true|false|null)\b/, number: /(?:^|(?<=[ \t]))[\d.]+(?=\s|$)/, string: /[^\s:].*/ },
};

export function loadPrism() {
  prism ??= new Promise((resolve, reject) => {
    window.Prism = { manual: true }; // Keep Prism from highlighting the page by itself.
    const script = Object.assign(document.createElement("script"), { src: "vendor/prism/prism.min.js" });
    script.addEventListener("load", () => {
      Object.assign(window.Prism.languages, GRAMMARS);
      window.Prism.languages.insertBefore("json", "property", { comment: lines(/^[ \t]*"#.*/m) }); // (gallery-dl's own way)
      resolve(window.Prism);
    });
    script.addEventListener("error", reject);
    document.head.append(script);
  });
  return prism;
}

/** A file's name, for the reader. */
const named = (file) => (file.config ? `the ${file.profile?.name ?? "GLOBAL"} config` : file.path.split("/").at(-1));
/** API path of a file, each part of a plugin's path URL-encoded (a name may contain a space or a #). */
const address = (t, file) => (file.config ? `/tools/${t.id}/config${file.profile ? `?profile=${encodeURIComponent(file.profile.id)}` : ""}`
  : `/tools/${t.id}/plugins/${file.path.split("/").map(encodeURIComponent).join("/")}`);
const current = () => files.find((file) => file.path === path) ?? null;
/** Whether the text differs from the saved text (for a new file, from its initial text), or a profile's config is to be
 * used with GLOBAL now, or without. */
const changed = () => path !== null && (typed.value !== (current()?.fresh ? current().text : saved)
  || Boolean(current()?.profile && useGlobal.checked !== current().use_global));
const editable = () => Boolean(current()?.editable && (current().config || writable));

/** Enable Save if the file is editable and has changes, or is new and not saved yet (as it's saved: a spinner in it);
 * and GLOBAL's Defaults, if it has others. */
const saving = () => {
  saveBtn.disabled = Boolean(under) || !editable() || !(changed() || current()?.fresh);
  saveBtn.innerHTML = `${under ? '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span> ' : ""}Save`;
  defaultsBtn.disabled = !editable() || typed.value === first;
};

/** A config as the list and the menu have it: GLOBAL, or its profile. */
const whose = (file) => (file.profile ? proxyBadge(file.profile) : '<span class="badge proxy turns"><i class="bi bi-asterisk"></i> GLOBAL</span>');
/** A plugin's name, as the menu has it. */
const plain = (file) => esc(named(file).replace(/\.(py|json)$/, ""));
/** Classes of its item: whether it's a config, and whether there's nothing of it, or the tool doesn't load it. */
const itsClass = (file) => `${file.config ? " config" : ""}${(file.config ? !file.exists && file.profile : file.why) ? " unloaded" : ""}`;

/** Render the file list (the open file selected), the menu, the status line and the buttons' enabled states. */
function draw() {
  const at = current();
  const groups = [["Config", files.filter((file) => file.config)], ["Plugins", files.filter((file) => !file.config)]]
    .filter(([name, its]) => its.length || (name === "Plugins" && tool.plugin_kind));
  list.innerHTML = groups.map(([name, its]) => `<div class="plugins-kind">${name}</div>${its.map((file) => `<button type="button"
      class="plugin${itsClass(file)}" data-path="${esc(file.path)}" aria-current="${file.path === path}"
      title="${esc(file.why || (file.config ? "" : file.path))}">${file.config ? whose(file) : esc(named(file))}</button>`).join("")}`).join("")
    + (tool.plugin_kind && writable ? `<div class="plugins-new"><button type="button" class="btn btn-sm btn-outline-secondary" data-new><i
      class="bi bi-plus-lg" aria-hidden="true"></i> New plugin</button></div>` : "");
  menu.innerHTML = groups.map(([name, its]) => `<li><h6 class="dropdown-header">${name}</h6></li>${its.map((file) => `<li><button type="button"
      class="dropdown-item${itsClass(file)}" data-path="${esc(file.path)}"
      aria-current="${file.path === path}">${file.config ? whose(file) : plain(file)}</button></li>`).join("")}`).join("");
  chosen.innerHTML = at ? `${at.config ? "Config" : "Plugin"} <span class="plugins-dot">·</span> ${
    at.config ? whose(at) : `<span class="fw-semibold">${plain(at)}</span>`}` : "Plugins";
  fade();
  const adds = sheet.querySelector(".plugins-pick [data-new]");
  adds.hidden = !tool.plugin_kind;
  adds.disabled = !writable;
  typed.readOnly = !editable();
  typed.setAttribute("aria-label", at ? named(at) : "Source");
  const defaults = Boolean(at?.config && !at.profile);
  defaultsBtn.hidden = !defaults;
  deleteBtn.hidden = defaults;
  useGlobal.closest("label").hidden = !at?.profile;
  useGlobal.disabled = !editable();
  saving();
  deleteBtn.disabled = !editable() || Boolean(at.config && !at.exists);
  tell();
}

/** Fade the profiles' colors out past their names, where those are laid out (the list, or on a phone the menu and its
 * button). */
function fade() {
  for (const el of [list, menu]) if (el.offsetWidth) fadeAfterNames(el, el.querySelectorAll(".config"));
  if (chosen.offsetWidth) fadeAfterNames(chosen, [chosen]);
}

/** "Line 6", "Lines 2 and 3"; past five, how many. */
const linesOf = (at) => (at.length > 5 ? `${at.length} lines` : at.length === 1 ? `Line ${at[0]}`
  : `Lines ${at.slice(0, -1).join(", ")} and ${at.at(-1)}`);

/** The status line: why the last save failed; else what's to be said of the file, and of the lines marked in it. */
function tell() {
  const at = current();
  const host = Boolean(at && !at.config && tool?.plugin_kind === "hosts");
  const closed = at && !(at.config ? at.writable : writable) && `Read-only: ${at.config ? "config" : "plugin"} folder is not writable`;
  const why = closed || (!at?.editable && at?.locked) || (host && tried.problem ? "" : at?.why) || "";
  const lines = (what, kind) => {
    const its = [...shown.children].flatMap((line, n) => (line.classList.contains(kind) ? [n + 1] : []));
    return its.length ? `<div class="${kind}">${linesOf(its)} ${what(its)}</div>` : "";
  };
  said.innerHTML = (wrong ? `<div>${esc(wrong)}</div>` : "")
    + (wrong && !closed ? "" : (why && `<div>${esc(why)}</div>`))
    + lines(() => `may be unknown to ${esc(tool.name)}`, "unknown")
    + lines(() => "may contain sensitive information", "sensitive")
    + lines((its) => `${its.length === 1 ? "is" : "are"} overridden by dl-ui`, "beaten");
  said.hidden = !said.innerHTML;
  said.classList.toggle("wrong", Boolean(wrong || (at?.config && at.why)));
}

/** Show how the open file, as it's typed, does: a Python plugin compiled, a file-host plugin validated
 * (max size -> JSON -> schema) then tried on its host's saved recordings (errors shown in red with the
 * offending line highlighted); of a config, the lines that do nothing. */
async function tryIt() {
  stopTrying();
  const [t, at, file, text] = [tool, path, current(), typed.value];
  if (!file || (!file.config && !file.editable)) return;
  const host = !file.config && t.plugin_kind === "hosts";
  const ctrl = new AbortController();
  trying = ctrl;
  let answer = null;
  let problem = "";
  let checked = false;
  try {
    const of = file.config ? `/tools/${t.id}/configs`
      : host ? `/plugins/${encodeURIComponent(at.replace(/\.json$/, ""))}`
        : `/tools/${t.id}/plugins`;
    answer = await api(`${of}/check`, { method: "POST", body: { text }, signal: ctrl.signal });
    checked = true;
  } catch (e) {
    if (e?.name === "AbortError") return;
    if (!file.config && e?.status === 422) {
      problem = e.message;
      checked = true;
    }
  } finally {
    if (trying === ctrl) trying = null;
  }
  if (ctrl.signal.aborted || t !== tool || at !== path || text !== typed.value) return;
  if (file.config) {
    const now = current();
    for (const kind of ["beaten", "unknown"]) now[kind] = answer?.[kind] ?? file[kind];
    paint();
    return;
  }
  if (!host) {
    if (!checked) return;
    wrong = problem;
    flagged = problem ? flag(problem, text) : null;
    paint();
    return;
  }
  wrong = "";
  if (problem) {
    flagged = flag(problem, text);
    tried.el.classList.remove("stale");
    tried.error(problem);
    paint();
    return;
  }
  flagged = null;
  tried.el.classList.toggle("stale", !answer);
  if (answer) tried.show(answer);
  paint();
}
const tryConfig = debounce(tryIt, 300);
const tryPlugin = debounce(tryIt, 800);
function stopTrying() {
  tryConfig.cancel();
  tryPlugin.cancel();
  trying?.abort();
  trying = null;
}
function tryLater() {
  stopTrying();
  const file = current();
  if (!file) return;
  if (file.config) tryConfig();
  else if (file.editable) tryPlugin();
}

/** Render the highlighted copy of the text (plain until Prism loads), one element per line, numbered by CSS and
 * wrapped like the textarea. Marks a plugin's ticket lines, linking their issue, a config's sensitive, unknown and
 * overridden lines, and the line an error names, then aligns the copy with the textarea's scroll position. */
function paint() {
  const text = typed.value;
  const at = current();
  const language = at?.language;
  const [beaten, unknown] = [at?.beaten, at?.unknown].map((its) => new Set(its));
  const grammar = window.Prism?.languages?.[language];
  const lines = text.split("\n");
  const rows = rowsOf(grammar ? window.Prism.highlight(text, grammar, language) : esc(text));
  const named = flagged && flagged.text === text ? flagged.line - 1 : -1;
  shown.innerHTML = rows.map((row, i) => {
    const issue = !at?.config && language === "python" ? TICKET.exec(lines[i])?.[1] : null;
    const mark = i === named ? " wrong" : beaten.has(lines[i]) ? " beaten" : unknown.has(lines[i]) ? " unknown"
      : at?.config && SENSITIVE.test(lines[i]) ? " sensitive" : "";
    const linked = issue ? row.replace(issue, () => `<a href="${issue}" target="_blank" rel="noopener noreferrer"
      tabindex="-1">${issue}</a>`) : row; // The URL has no characters that escaping changes, so it appears as is.
    return `<div class="code-line${issue ? " ticket" : ""}${mark}">${linked}</div>`;
  }).join("");
  for (const link of shown.querySelectorAll("a")) link.addEventListener("wheel", wheeled, { passive: false });
  const room = Math.max(3, String(lines.length).length);
  if (room !== digits) code.style.setProperty("--digits", digits = room);
  follow();
  tell();
}

/** Split Prism's HTML into one string per line. A token that spans lines (a multi-line string, say) is closed at the
 * end of each line and reopened at the start of the next. Prism's output is only spans and escaped text. */
export function rowsOf(html) {
  const rows = [];
  const open = [];
  let row = "";
  for (const part of html.split(/(<span[^>]*>|<\/span>|\n)/)) {
    if (part === "\n") {
      rows.push(row + "</span>".repeat(open.length));
      row = open.join("");
    } else {
      if (part.startsWith("<span")) open.push(part);
      else if (part === "</span>") open.pop();
      row += part;
    }
  }
  rows.push(row + "</span>".repeat(open.length));
  return rows;
}

/** Wheel over a ticket link: scroll the textarea as a wheel anywhere else would. Done manually because browsers
 * differ: some don't scroll at all, others also scroll the element under the link. Ctrl+wheel is left for zooming. */
function wheeled(ev) {
  if (ev.ctrlKey) return;
  ev.preventDefault();
  const by = [1, parseFloat(getComputedStyle(typed).lineHeight), typed.clientHeight][ev.deltaMode] ?? 1;
  typed.scrollBy(ev.deltaX * by, ev.deltaY * by);
}

/** Align the highlighted copy with the textarea's scroll position (vertical only, since lines wrap). */
function follow() {
  shown.style.transform = `translateY(${-typed.scrollTop}px)`;
}

/** The line number at the end of message said, with the text it refers to; null if the message names no line. */
const flag = (said, text) => {
  const line = NAMED_LINE.exec(said ?? "")?.[1];
  return line ? { line: Number(line), text } : null;
};

/** Open file to (null for none), loading its current text (a new file's initial text), after resolving unsaved
 * changes in the open file, which stays open until then, read-only. Returns false if the user cancels, and the open
 * file stays open, or if another was picked, or the editor closed, before the text was there. */
async function show(to) {
  if (!await settled()) return false;
  stopTrying();
  const mine = ++picked;
  const at = files.find((file) => file.path === to) ?? null;
  let text = at?.text ?? "";
  if (at?.editable && !at.config && !at.fresh) {
    typed.readOnly = true;
    let failed = null;
    try {
      text = (await api(address(tool, at))).text;
    } catch (e) {
      failed = e.message;
    }
    if (mine !== picked) return false;
    if (failed) Object.assign(at, { editable: false, locked: failed }); // Never overwrite a file that failed to load.
  }
  path = to;
  wrong = "";
  saved = at?.fresh ? null : text;
  useGlobal.checked = at?.use_global ?? true;
  typed.value = text;
  typed.scrollTop = 0;
  flagged = flag(at?.why, text);
  tried.el.classList.remove("stale");
  tried.show([]);
  paint();
  draw();
  tryIt();
  return true;
}

/** Resolve unsaved changes in the open file by asking whether to save them, once a save under way has ended. Returns
 * false if the user cancels. */
async function settled() {
  await under;
  if (!changed()) return true;
  const answer = await choose(`Save changes to ${named(current())}?`, { ok: "Save", also: "Don't save" });
  if (answer === "ok") return save();
  if (answer === "also" && current()?.fresh) files = files.filter((file) => file.path !== path);
  return answer === "also";
}

/** Save the text. Returns true on success; otherwise shows the error, marks the line it names and returns false. */
function save() {
  under ??= put().finally(() => {
    under = null;
    saving();
  });
  saving();
  return under;
}

async function put() {
  const at = current();
  if (!at) return false;
  stopTrying();
  const text = typed.value;
  try {
    took(await api(address(tool, at), { method: "PUT", body: { text, ...(at.profile && { use_global: useGlobal.checked }) } }));
  } catch (e) {
    if (!at.config && tool?.plugin_kind === "hosts" && e?.status === 422) {
      wrong = "";
      tried.el.classList.remove("stale");
      tried.error(e.message);
    } else {
      wrong = e.message;
    }
    flagged = flag(e.message, text);
    paint();
    draw();
    return false;
  }
  saved = text;
  wrong = "";
  flagged = null;
  if (!at.config && tool?.plugin_kind === "hosts") tryIt();
  paint();
  draw();
  if (given?.path === at.path) {
    given.saved();
    given = null;
  }
  return true;
}

/** Delete the open file, with Undo, which writes back its saved text. A new file that isn't saved is discarded. A
 * profile stays open without its config; without a plugin, the first of the others is. */
async function remove() {
  await under;
  const at = current();
  if (!at) return;
  const others = () => (files.find((file) => !file.config) ?? files[0])?.path ?? null;
  if (at.fresh) {
    files = files.filter((file) => file.path !== at.path);
    path = null;
    typed.value = ""; // Nothing left to save.
    await show(others());
    return;
  }
  const [text, t, mine] = [saved ?? "", tool, opens];
  let now;
  try {
    now = await api(address(t, at), { method: "DELETE" });
  } catch (e) {
    toast(e);
    return;
  }
  if (tool?.id === t.id) { // Otherwise, the editor was closed meanwhile.
    took(now);
    if (path === at.path && (mine === opens || !changed())) {
      path = null;
      typed.value = "";
      await show(at.config ? at.path : others());
    } else draw(); // Another file was picked meanwhile, or this one again and typed in: it stays open.
  }
  undoable(`Deleted ${named(at)}`, async () => {
    try {
      const now = await api(address(t, at), { method: "PUT", body: { text, ...(at.profile && { use_global: at.use_global }) } });
      if (sheet.open && tool?.id === t.id && !changed()) {
        took(now);
        path = null; // Nothing unsaved.
        await show(at.path);
      }
    } catch (e) {
      toast(e);
    }
  }, '<i class="bi bi-trash" aria-hidden="true"></i>');
}

/** Ask for a new plugin's name in an input that replaces slot's contents, then open a new, unsaved file at the path
 * that the tool's plugin kind uses, with its initial text (an empty object for a file host's). If the file exists, it is
 * opened instead. */
function name(slot) {
  const input = Object.assign(document.createElement("input"), {
    className: "form-control form-control-sm plugins-name", placeholder: "Name", spellcheck: false, autocapitalize: "off",
  });
  input.setAttribute("aria-label", "New plugin name");
  const there = [...slot.children];
  for (const el of there) el.hidden = true;
  slot.append(input);
  input.focus();
  let over = false;
  const done = async (made) => {
    if (over) return;
    over = true;
    input.remove();
    for (const el of there) el.hidden = false;
    const given = made && input.value.trim().replace(/\.(py|json)$/, "");
    if (!given) return;
    const file = PATHS[tool.plugin_kind](given);
    if (!files.some((it) => it.path === file)) {
      if (!await settled()) return draw();
      files.push(fresh(file, FIRST[tool.plugin_kind]));
      path = null; // Unsaved changes were resolved above.
    }
    await show(file);
    typed.focus();
  };
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault(); // Keep Enter from adding a line in the editor, which gets the focus next.
      done(true);
    } else if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation(); // Keep Escape from closing the sheet.
      done(false);
    }
  });
  input.addEventListener("blur", () => done(true));
}

// Closing (✕, Esc, a click outside, Back) with unsaved changes asks whether to save them first. If the user cancels,
// the sheet stays open and Back is armed again to close it.
sheet.close = async function close(value) {
  if (await settled()) {
    shut.call(sheet, value);
    tool = null;
    return;
  }
  if (!sheet.open) return;
  opened(sheet);
};
closes(sheet);
sheet.addEventListener("cancel", (ev) => {
  ev.preventDefault(); // Handle Esc like ✕.
  sheet.close();
});
sheet.addEventListener("close", () => {
  stopTrying();
  picked++;
  path = null;
  saved = null;
  given = null;
  typed.value = "";
});

/** Another file's picked; or the one that's open, which stays then, whatever else is being loaded. */
function pick(to) {
  if (to !== path) return show(to);
  picked++;
  return draw();
}

list.addEventListener("click", (ev) => {
  const file = ev.target.closest("[data-path]");
  if (file) pick(file.dataset.path);
  else if (ev.target.closest("[data-new]")) name(ev.target.closest(".plugins-new"));
});
menu.addEventListener("click", (ev) => {
  const file = ev.target.closest("[data-path]");
  if (file) pick(file.dataset.path);
});
chosen.addEventListener("shown.bs.dropdown", fade);
sheet.querySelector(".plugins-pick [data-new]").addEventListener("click", () => name(sheet.querySelector(".plugins-pick")));
saveBtn.addEventListener("click", () => save());
deleteBtn.addEventListener("click", () => remove());
useGlobal.addEventListener("change", saving);
defaultsBtn.addEventListener("click", () => {
  typed.select();
  // (undoable, as typing is)
  if (!document.execCommand("insertText", false, first)) typed.setRangeText(first, 0, typed.value.length, "end");
  typed.dispatchEvent(new Event("input"));
  typed.scrollTop = 0;
});
typed.addEventListener("input", () => {
  paint();
  saving();
  tryLater();
});
typed.addEventListener("scroll", follow);
// Make the highlighted copy as wide as the textarea minus its scrollbar (--bar), so both wrap at the same width
new ResizeObserver(() => code.style.setProperty("--bar", `${typed.offsetWidth - typed.clientWidth}px`)).observe(typed);
typed.addEventListener("keydown", (ev) => {
  if (ev.key === "Tab" && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey && !ev.altKey && !typed.readOnly) {
    ev.preventDefault(); // Insert spaces instead of moving the focus.
    if (document.execCommand("insertText", false, INDENT)) return; // Undoable, like typing.
    typed.setRangeText(INDENT, typed.selectionStart, typed.selectionEnd, "end");
    typed.dispatchEvent(new Event("input"));
  }
});
