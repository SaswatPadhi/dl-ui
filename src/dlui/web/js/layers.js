// A file's copies, as an icon: a stack of layers, one for each copy (the file itself among them), up
// to four; the copies downloaded black, at the bottom, the others white. Past four copies, the share
// downloaded, rounded, but never all or none unless it is. Each layer under another shows as a band
// below it, with a gap between them that's left unpainted (what's behind shows through); a white one,
// as its lower edges alone. Tapped, it opens them (dupes.js).

const W = 7; // a layer's half-width, of the 16 square
const H = 3.1; // its half-height
const LINE = 1.05;
const GAP = 0.75; // between a layer and the band of the one under it

/** [how many layers, how many of them black]. */
export function shares(copies, downloaded) {
  const got = Math.max(0, Math.min(downloaded, copies));
  const n = Math.min(copies, 4);
  if (copies <= 4) return [n, got];
  const black = Math.round((got * n) / copies);
  return [n, got > 0 && got < copies ? Math.min(Math.max(black, 1), n - 1) : black];
}

/** The stack (an SVG, its lines and black layers in currentColor, its white ones in --dup-white). */
export function layers(copies, downloaded) {
  const [n, black] = shares(copies, downloaded);
  const d = n < 4 ? 3.6 : 2.9; // (four: as far apart as fits)
  const top = (16 - (2 * H + (n - 1) * d)) / 2;
  const k = ((LINE + GAP) * Math.hypot(W, H)) / W; // how far below a layer's bottom corner the band under it starts
  const u = (d - k) / (2 * H); // where that band's top meets its own layer's upper edges
  const at = (points) => points.map(([x, y]) => `${+x.toFixed(3)},${+y.toFixed(3)}`).join(" ");
  const drawn = [];
  for (let i = 0; i < n; i++) {
    const c = top + H + i * d; // (its middle's height)
    const solid = i >= n - black;
    if (i === 0) {
      drawn.push(`<polygon points="${at([[8 - W, c], [8, c - H], [8 + W, c], [8, c + H]])}" fill="${solid ? "currentColor" : "var(--dup-white)"}"/>`);
      continue;
    }
    const left = [8 - W + u * W, c - u * H];
    const right = [8 + W - u * W, c - u * H];
    drawn.push(solid
      ? `<polygon points="${at([[8 - W, c], left, [8, c - d + H + k], right, [8 + W, c], [8, c + H]])}" fill="currentColor"/>`
      : `<polyline points="${at([left, [8 - W, c], [8, c + H], [8 + W, c], right])}" fill="none"/>`);
  }
  return `<svg class="layers" viewBox="0 0 16 16" aria-hidden="true" stroke="currentColor" stroke-width="${LINE}"
    stroke-linejoin="round">${drawn.join("")}</svg>`;
}

/** "4 items, 3 downloaded" ("none", "all"): a file and its copies, as the page counts them. */
export function copiesOf(copies, downloaded) {
  const got = downloaded === 0 ? "none" : downloaded === copies ? "all" : downloaded.toLocaleString();
  return `${copies.toLocaleString()} items, ${got} downloaded`;
}

/** The icon of a file that has copies, as a button that opens them. */
export function dupesButton(copies, downloaded) {
  const said = `Duplicates: ${copiesOf(copies, downloaded)}`;
  return `<button type="button" class="dupes" data-dupes title="${said}" aria-label="${said}">${layers(copies, downloaded)}</button>`;
}
