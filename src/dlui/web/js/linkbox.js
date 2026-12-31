// The links box (form.js): a list of rows, a line a row (a link's lines, as it's wrapped, close; rows
// further apart, light rules between them), each link's button a cell in its margin, in the color of the
// tool it goes to (gray until Auto has picked one), a dot on its icon if it has a tool or options of its
// own; or yellow, a triangle in it, if it's there twice (Queue leaves it out). A textarea can only space
// its lines evenly: this is an element whose text can be edited (contenteditable), kept a row a line:
// what's put in it is plain text (pasted, dropped), several links pasted on a line a row each; a new
// line, a new row (Shift+Enter too); what the browser leaves outside a row (the first line typed into an
// emptied box, say) put in one, in place, the caret where it was; formatting (Ctrl+B, say) none. The box
// grows with its rows, from 3 to 12, then scrolls.

import { endsWithLink, startsWithLink } from "./links.js";

/** ``box``, a links box (in a wrap of its own): ``button(text, row)`` says what the button of a line shows
 * ({tool, own, twice, label, title}; none for a line without a link), ``open(line)`` is called as one is
 * tapped (its line's number), ``apart(line)`` says a pasted line's links if it has several (each then on
 * a row of its own). Its ``lines()``, ``set(lines)``, ``drop(lines)`` (those that still say so, and the
 * empty ones; the others stay as they are, with the caret), ``caretLine()`` (null: not in it); ``paint()``
 * as what its buttons show changes. */
export function linkBox(box, { button, open, apart: several }) {
  const layer = document.createElement("div");
  layer.className = "urls-layer";
  layer.innerHTML = '<div class="urls-track"></div>';
  const track = layer.firstElementChild;
  box.parentElement.append(layer);
  document.execCommand("defaultParagraphSeparator", false, "div"); // (a new line: a row, in every browser)

  let rows = []; // each row's [top, height] in the box (below its rule), as laid out
  let laid = false; // whether they're as the box is now
  const cells = new Map(); // the buttons drawn, by their row
  let frame = 0;
  let dragging = false; // text dragged from the box (moved in it as the browser does)

  const row = (text) => {
    const el = document.createElement("div");
    el.append(text || document.createElement("br")); // (an empty one's height: a line's)
    return el;
  };
  /** The row ``node`` is in (or is), if it's in the box. */
  const rowOf = (node) => {
    while (node && node.parentNode !== box) node = node.parentNode;
    return node;
  };

  /** A line a row, as the browser left them. In place: what's outside a row put in one (the nodes as they
   * are, the caret in them as it was); a row with lines in it (from a drop, say), a row a line (the caret
   * at its last); a row left empty (by an undo), gone. */
  function tidy() {
    const sel = getSelection();
    const at = sel.rangeCount && box.contains(sel.anchorNode)
      ? [sel.anchorNode, sel.anchorOffset, sel.focusNode, sel.focusOffset] : null;
    let moved = false;
    let run = null;
    for (const node of [...box.childNodes]) {
      if (node.nodeName === "DIV") {
        run = null;
        continue;
      }
      if (!run) box.insertBefore(run = document.createElement("div"), node);
      run.append(node);
      moved = true;
    }
    let caret = null;
    for (const el of [...box.children]) {
      const plain = [...el.childNodes].every((n) => n.nodeType === Node.TEXT_NODE && !n.data.includes("\n")
        || n.nodeName === "BR" && !n.nextSibling);
      if (!el.firstChild && box.children.length > 1 && !el.contains(at?.[2])) el.remove();
      else if (!el.textContent && el.lastChild?.nodeName !== "BR") el.append(document.createElement("br"));
      else if (!plain) {
        const lines = el.innerText.replace(/\n$/, "").split("\n");
        const made = lines.map(row);
        if (el.contains(at?.[2])) caret = made.at(-1);
        el.replaceWith(...made);
      } else continue;
      moved = true;
    }
    if (!box.firstChild) box.append(row(""));
    // (a place in the box itself, between rows: in the row there, or at the end of the last)
    const inRow = (node, offset) => node !== box ? [node, offset] : offset < box.children.length
      ? [box.children[offset], 0] : [box.lastChild, box.lastChild.childNodes.length];
    if (caret) sel.setBaseAndExtent(caret, caret.childNodes.length, caret, caret.childNodes.length);
    else if (moved && at && box.contains(at[0]) && box.contains(at[2])) {
      sel.setBaseAndExtent(...inRow(at[0], at[1]), ...inRow(at[2], at[3]));
    }
    box.parentElement.toggleAttribute("data-empty", box.children.length === 1 && !box.textContent);
  }

  /** Text put in the box (pasted, dropped), plain, where the caret is: as it comes (on a row of its own,
   * ``apart``), a link put just after a link or before one on a row of its own; but where a line it makes
   * has several links, the rows it goes into put again, a link a row (the words between them left out:
   * only links are taken from such a line). One edit, undone at once. */
  function put(text, apart = false) {
    const sel = getSelection();
    if (!sel.rangeCount || !box.contains(sel.anchorNode)) return;
    const range = sel.getRangeAt(0);
    const [first, last] = [rowOf(range.startContainer === box ? box.childNodes[range.startOffset] || box.lastChild
      : range.startContainer), rowOf(range.endContainer === box ? box.childNodes[Math.max(range.endOffset - 1, 0)]
      : range.endContainer)];
    const part = (from, to) => {
      const r = document.createRange();
      r.setStart(...from);
      r.setEnd(...to);
      return r.toString();
    };
    const head = part([first, 0], [range.startContainer, range.startOffset]);
    const tail = part([range.endContainer, range.endOffset], [last, last.childNodes.length]);
    text = text.replace(/\r\n?/g, "\n");
    if (apart && head || startsWithLink(text) && endsWithLink(head) && !/^\S/.test(tail)) text = `\n${text}`;
    if (endsWithLink(text) && startsWithLink(tail) && !/\S$/.test(head)) text = `${text}\n`;
    const lines = (head + text + tail).split("\n");
    const split = lines.map((line) => several(line)?.join("\n") ?? line);
    if (split.every((line, i) => line === lines[i])) {
      document.execCommand("insertText", false, text);
      return;
    }
    sel.setBaseAndExtent(first, 0, last, last.childNodes.length); // (those rows, whole)
    document.execCommand("insertText", false, split.join("\n"));
  }

  /** Where each row is: its top (below the rule above it) and height, in the box (as if not scrolled). */
  function lay() {
    const top = box.getBoundingClientRect().top + box.clientTop - box.scrollTop;
    rows = [...box.children].map((el) => {
      const r = el.getBoundingClientRect();
      return [r.top - top + el.clientTop, r.height - el.clientTop];
    });
    laid = true;
  }

  /** The buttons of the rows in view (and a box's height around them), as it's scrolled. Those there
   * already stay, brought up to date: one pressed as its link's tool is found is still the one let go of. */
  function paint() {
    const top = box.scrollTop;
    const seen = box.clientHeight;
    const els = box.children;
    track.style.transform = `translateY(${-top}px)`;
    const drawn = new Set();
    let last = null;
    rows.forEach(([y, height], i) => {
      if (y + height < top - seen || y > top + 2 * seen || !els[i]) return;
      const b = button(els[i].textContent.replace(/\u00a0/g, " "), els[i]);
      if (!b) return;
      drawn.add(i);
      let cell = cells.get(i);
      if (!cell) {
        cell = document.createElement("button");
        cell.type = "button";
        cell.tabIndex = -1;
        cell.dataset.line = i;
        cell.innerHTML = '<i aria-hidden="true"></i>';
        cells.set(i, cell);
        if (last) last.after(cell); // (in the rows' order)
        else track.prepend(cell);
      }
      cell.className = `link-opts tool${b.tool ? ` tool-${b.tool}` : ""}${b.own ? " own" : ""}${b.twice ? " twice" : ""}`;
      cell.firstChild.className = `bi bi-${b.twice ? "exclamation-triangle-fill" : "sliders"}`;
      cell.style.top = `${y}px`;
      cell.style.height = `${height}px`;
      cell.title = b.title;
      cell.setAttribute("aria-label", b.label);
      last = cell;
    });
    for (const [i, cell] of cells) {
      if (drawn.has(i)) continue;
      cell.remove();
      cells.delete(i);
    }
  }

  const schedule = () => {
    frame ||= requestAnimationFrame(() => {
      frame = 0;
      if (!laid) lay();
      paint();
    });
  };
  const draw = () => {
    laid = false;
    schedule();
  };

  box.addEventListener("beforeinput", (ev) => {
    if (ev.inputType.startsWith("format")) ev.preventDefault(); // (plain text)
    else if (ev.inputType === "insertLineBreak" && document.execCommand("insertParagraph")) { // (Shift+Enter: a row, too)
      ev.preventDefault();
    }
  });
  box.addEventListener("input", (ev) => {
    if (!ev.isComposing) tidy();
    draw();
  });
  box.addEventListener("compositionend", () => { // (its last input was while composing: untidied)
    box.dispatchEvent(new InputEvent("input", { inputType: "insertCompositionText" }));
  });
  box.addEventListener("paste", (ev) => {
    ev.preventDefault();
    const text = ev.clipboardData?.getData("text/plain");
    if (text) put(text);
  });
  box.addEventListener("dragstart", () => { dragging = true; });
  box.addEventListener("dragend", () => { dragging = false; });
  // Dropped from elsewhere: its text, plain (its links, where it has them), after the row it's dropped on
  box.addEventListener("drop", (ev) => {
    if (dragging) return;
    ev.preventDefault();
    const uris = ev.dataTransfer.getData("text/uri-list").split(/\r?\n/).filter((line) => line && !line.startsWith("#"));
    const text = uris.length ? uris.join("\n") : ev.dataTransfer.getData("text/plain");
    const at = document.caretPositionFromPoint?.(ev.clientX, ev.clientY);
    const range = at ? null : document.caretRangeFromPoint?.(ev.clientX, ev.clientY);
    const [node, offset] = at ? [at.offsetNode, at.offset] : [range?.startContainer, range?.startOffset];
    if (!text || !box.contains(node)) return;
    const on = rowOf(node === box ? box.childNodes[offset] || box.lastChild : node);
    const walk = document.createTreeWalker(on, NodeFilter.SHOW_TEXT);
    let end = null;
    while (walk.nextNode()) end = walk.currentNode;
    box.focus({ preventScroll: true });
    if (end) getSelection().setBaseAndExtent(end, end.length, end, end.length);
    else getSelection().setBaseAndExtent(on, 0, on, 0);
    put(text, true);
  });
  layer.addEventListener("click", (ev) => {
    const tapped = ev.target.closest("[data-line]");
    if (tapped) open(Number(tapped.dataset.line));
  });
  // Scrolled over a button, the box scrolls (as it would beside it)
  layer.addEventListener("wheel", (ev) => {
    const was = box.scrollTop;
    const unit = [1, parseFloat(getComputedStyle(box).lineHeight), box.clientHeight][ev.deltaMode] || 1;
    box.scrollTop += ev.deltaY * unit;
    if (box.scrollTop !== was) ev.preventDefault();
  }, { passive: false });
  box.addEventListener("scroll", schedule);
  new ResizeObserver(draw).observe(box); // (wrapped anew as it's wider or narrower, or shown)
  document.fonts?.ready.then(draw);
  tidy();
  draw();

  const says = (el) => el.textContent.replace(/\u00a0/g, " ");
  const caretRow = () => {
    const sel = getSelection();
    return sel.rangeCount && box.contains(sel.focusNode) ? rowOf(sel.focusNode) : null;
  };
  return {
    lines: () => [...box.children].map(says),
    set(lines) {
      box.replaceChildren(...(lines.length ? lines : [""]).map(row));
      tidy();
      draw();
    },
    drop(lines) {
      const gone = new Set(lines), here = caretRow();
      for (const el of [...box.children]) if (gone.has(says(el)) || !(says(el).trim() || el === here)) el.remove();
      tidy();
      draw();
    },
    caretLine() {
      const el = caretRow();
      return el ? [...box.children].indexOf(el) : null;
    },
    paint: schedule,
  };
}
