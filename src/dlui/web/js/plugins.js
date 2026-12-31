// Plugin editor, opened from a tool's Plugins button in Settings (settings.js). Lists the tool's plugin files
// (api/plugins.py) on the left, or in a menu on phones, and edits the selected one. The editor is a textarea with
// transparent text under a syntax-highlighted copy of it (Prism, vendored, loaded when the editor first opens). The
// copy wraps like the textarea, numbers its lines and marks two kinds of line: a "# dl-ui: until <issue>" line
// (amber, with the issue linked) and the line an error message names (red, until the text changes). Plugins that the
// tool doesn't load are grayed out in the list. The server validates a save (Python must compile, a file host's must be a
// JSON object); the reason a save failed, or a plugin isn't loaded, is shown below the editor, and so is how a file
// host's plugin does on the recordings saved of its host, as it's typed (tried.js). Also: creating a
// plugin by name, deleting with Undo, a save prompt when closing with unsaved changes, and Tab inserting two spaces.

import { choose } from "./ask.js";
import { opened } from "./back.js";
import { closes } from "./sheet.js";
import { toolBadge } from "./state.js";
import { Tried } from "./tried.js";
import { $, api, debounce, esc, toast, undoable } from "./util.js";

const sheet = $("#plugins-sheet");
const list = $("#plugins-list");
const menu = $("#plugins-menu");
const typed = $("#plugins-text");
const shown = sheet.querySelector(".code-shown");
const code = sheet.querySelector(".code");
const said = $("#plugins-said");
const tried = new Tried($("#plugins-tried"), () => tryIt());
const saveBtn = $("#plugins-save");
const deleteBtn = $("#plugins-delete");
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

// Editor state: the tool; its plugin listing from the API (folder: files, each with path, editable, locked and why;
// writable; language); the open file's path; its saved text (null for a new file not saved yet); and the error from
// the last failed save
let tool = null;
let folder = null;
let path = null;
let saved = null;
let wrong = "";
let flagged = null; // The line an error names and the text it refers to; marked only while that text is unchanged
let digits = 3; // Width of the line-number gutter in digits (--digits), at least 3
let given = null; // What the editor was opened with, to be changed and saved: its path, its text, and what's called then
let prism = null; // Promise for Prism, once loading has started

/** Open the editor for tool t (as in the state), with its first plugin selected; or with text for the plugin at path,
 * not saved yet (review.js): saved() is called once it is. */
export async function openPlugins(t, unsaved = null) {
  tool = t;
  folder = null;
  path = null;
  $("#plugins-tool").innerHTML = toolBadge(t.id);
  try {
    folder = await api(`/tools/${t.id}/plugins`);
  } catch (e) {
    toast(e);
    return;
  }
  if (unsaved && !folder.files.some((file) => file.path === unsaved.path)) {
    folder.files.push({ path: unsaved.path, editable: true, why: null, fresh: true, text: unsaved.text });
  }
  sheet.showModal();
  opened(sheet);
  loadPrism().then(paint, () => {}); // Without Prism, the text stays plain.
  await show(unsaved?.path ?? folder.files[0]?.path ?? null);
  if (!unsaved) return;
  given = unsaved;
  typed.value = unsaved.text;
  paint();
  draw();
  tryIt();
}

export function loadPrism() {
  prism ??= new Promise((resolve, reject) => {
    window.Prism = { manual: true }; // Keep Prism from highlighting the page by itself.
    const script = Object.assign(document.createElement("script"), { src: "vendor/prism/prism.min.js" });
    script.addEventListener("load", () => resolve(window.Prism));
    script.addEventListener("error", reject);
    document.head.append(script);
  });
  return prism;
}

const named = (file) => file.path.split("/").at(-1);
/** API path of a plugin file, each path segment URL-encoded (a name may contain a space or a #). */
const address = (t, file) => `/tools/${t.id}/plugins/${file.split("/").map(encodeURIComponent).join("/")}`;
const current = () => folder?.files.find((file) => file.path === path) ?? null;
/** Whether the text differs from the saved text (for a new file, from its initial text). */
const changed = () => path !== null && typed.value !== (current()?.fresh ? current().text : saved);
const editable = () => Boolean(current()?.editable && folder?.writable);

/** Enable Save if the file is editable and has changes, or is new and not saved yet. */
const saving = () => { saveBtn.disabled = !editable() || !(changed() || current()?.fresh); };

/** Render the file list (the open file selected, unloaded ones grayed out), the status line and the buttons'
 * enabled states. */
function draw() {
  const at = current();
  list.innerHTML = folder.files.map((file) => `<button type="button" class="plugin${file.why ? " unloaded" : ""}"
      data-path="${esc(file.path)}" aria-current="${file.path === path}" title="${esc(file.why || file.path)}">${esc(file.path)}</button>`).join("")
    + (folder.writable ? `<div class="plugins-new"><button type="button" class="btn btn-sm btn-outline-secondary" data-new><i
      class="bi bi-plus-lg" aria-hidden="true"></i> New plugin</button></div>` : "");
  menu.innerHTML = folder.files.map((file) => `<option value="${esc(file.path)}"${file.path === path ? " selected" : ""}>${esc(named(file))}</option>`).join("");
  menu.disabled = !folder.files.length;
  sheet.querySelector(".plugins-pick [data-new]").disabled = !folder.writable;
  typed.readOnly = !editable();
  typed.setAttribute("aria-label", at ? named(at) : "Plugin source");
  saving();
  deleteBtn.disabled = !editable();
  const words = wrong || (!folder.writable && "Read-only: plugin folder is not writable")
    || (!at?.editable && at?.locked) || at?.why || "";
  said.textContent = words;
  said.hidden = !words;
  said.classList.toggle("wrong", Boolean(wrong));
}

/** Show how the open plugin, as it's typed, does on its host's saved recordings. Text that isn't a plugin just now (it's
 * being typed) leaves what there was, grayed out. */
async function tryIt() {
  const [at, text] = [path, typed.value];
  if (tool?.plugin_kind !== "hosts" || !at) return tried.show([]);
  const plugin = encodeURIComponent(at.replace(/\.json$/, ""));
  let saved = null;
  try {
    saved = await api(`/plugins/${plugin}/check`, { method: "POST", body: { text } });
  } catch {
    // (not a plugin)
  }
  if (at !== path || text !== typed.value) return undefined; // (typed on meanwhile)
  tried.el.classList.toggle("stale", !saved);
  if (saved) tried.show(saved);
  return undefined;
}
const tryLater = debounce(tryIt, 300);

/** Render the highlighted copy of the text (plain until Prism loads), one element per line, numbered by CSS and
 * wrapped like the textarea. Marks ticket lines, linking their issue, and the line an error names, then aligns the
 * copy with the textarea's scroll position. */
function paint() {
  const text = typed.value;
  const language = folder?.language;
  const grammar = window.Prism?.languages?.[language];
  const lines = text.split("\n");
  const rows = rowsOf(grammar ? window.Prism.highlight(text, grammar, language) : esc(text));
  const named = flagged && flagged.text === text ? flagged.line - 1 : -1;
  shown.innerHTML = rows.map((row, i) => {
    const issue = language === "python" ? TICKET.exec(lines[i])?.[1] : null;
    const linked = issue ? row.replace(issue, () => `<a href="${issue}" target="_blank" rel="noopener noreferrer"
      tabindex="-1">${issue}</a>`) : row; // The URL has no characters that escaping changes, so it appears as is.
    return `<div class="code-line${issue ? " ticket" : ""}${i === named ? " wrong" : ""}">${linked}</div>`;
  }).join("");
  for (const link of shown.querySelectorAll("a")) link.addEventListener("wheel", wheeled, { passive: false });
  const room = Math.max(3, String(lines.length).length);
  if (room !== digits) code.style.setProperty("--digits", digits = room);
  follow();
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
 * changes in the open file. Returns false if the user cancels, and the open file stays open. */
async function show(to) {
  if (!await settled()) return false;
  path = to;
  wrong = "";
  saved = null;
  let text = "";
  const at = current();
  if (at && !at.fresh && at.editable) {
    try {
      text = (await api(address(tool, at.path))).text;
    } catch (e) {
      Object.assign(at, { editable: false, locked: e.message }); // Never overwrite a file that failed to load.
      text = "";
    }
    saved = text;
  } else if (at?.fresh) text = at.text;
  typed.value = text;
  typed.scrollTop = 0;
  flagged = flag(at?.why, text);
  paint();
  draw();
  tried.show([]);
  tryIt();
  return true;
}

/** Resolve unsaved changes in the open file by asking whether to save them. Returns false if the user cancels. */
async function settled() {
  if (!changed()) return true;
  const answer = await choose(`Save your changes to ${named(current())}?`, { ok: "Save", also: "Don't save" });
  if (answer === "ok") return save();
  if (answer === "also" && current()?.fresh) folder.files = folder.files.filter((file) => file.path !== path);
  return answer === "also";
}

/** Save the text. Returns true on success; otherwise shows the error, marks the line it names and returns false. */
async function save() {
  const at = current();
  if (!at) return false;
  const text = typed.value;
  try {
    folder = await api(address(tool, at.path), { method: "PUT", body: { text } });
  } catch (e) {
    wrong = e.message;
    flagged = flag(wrong, text);
    paint();
    draw();
    return false;
  }
  saved = text;
  wrong = "";
  flagged = null;
  paint();
  draw();
  if (given?.path === at.path) {
    given.saved();
    given = null;
  }
  return true;
}

/** Delete the open file, with Undo, which writes back its saved text. A new file that isn't saved is discarded. */
async function remove() {
  const at = current();
  if (!at) return;
  if (at.fresh) {
    folder.files = folder.files.filter((file) => file.path !== at.path);
    path = null;
    typed.value = ""; // Nothing left to save.
    await show(folder.files[0]?.path ?? null);
    return;
  }
  const [gone, text, t] = [at.path, saved ?? "", tool];
  try {
    folder = await api(address(t, gone), { method: "DELETE" });
  } catch (e) {
    toast(e);
    return;
  }
  path = null;
  typed.value = "";
  await show(folder.files[0]?.path ?? null);
  undoable(`Deleted ${gone.split("/").at(-1)}`, async () => {
    try {
      const now = await api(address(t, gone), { method: "PUT", body: { text } });
      if (sheet.open && tool === t && !changed()) {
        folder = now;
        await show(gone);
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
    if (!folder.files.some((it) => it.path === file)) {
      if (!await settled()) return draw();
      folder.files.push({ path: file, editable: true, why: null, fresh: true, text: FIRST[tool.plugin_kind] });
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
  path = null;
  saved = null;
  given = null;
  typed.value = "";
});

list.addEventListener("click", (ev) => {
  const file = ev.target.closest("[data-path]");
  if (file && file.dataset.path !== path) show(file.dataset.path);
  else if (ev.target.closest("[data-new]")) name(ev.target.closest(".plugins-new"));
});
menu.addEventListener("change", async () => {
  if (!await show(menu.value)) menu.value = path ?? "";
});
sheet.querySelector(".plugins-pick [data-new]").addEventListener("click", () => name(sheet.querySelector(".plugins-pick")));
saveBtn.addEventListener("click", () => save());
deleteBtn.addEventListener("click", () => remove());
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
