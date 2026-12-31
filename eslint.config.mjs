// ESLint, for the page's code and the browser's extension's, as ruff is for Python's: names that aren't
// there, what's never used, and its other sure mistakes. Nothing of style. (docs/DEVELOPMENT.md)
import js from "@eslint/js";

// What they use of the browser's. Not the usual list, which has `name`, `open`, `status` and `top` too:
// a variable of ours called so, lost as code moves, would pass for the browser's.
const NAMES = `AbortController addEventListener Blob cancelAnimationFrame clearInterval clearTimeout createImageBitmap CSS
  CustomEvent devicePixelRatio document DOMParser Element Event EventSource fetch getComputedStyle getSelection history Image innerHeight
  innerWidth InputEvent localStorage location matchMedia MutationObserver navigator Node NodeFilter
  performance removeEventListener requestAnimationFrame ResizeObserver scrollBy scrollX scrollY setInterval
  setTimeout TextDecoder TextEncoder URL URLSearchParams window
  bootstrap dluiTheme SwaggerUIBundle browser mozInnerScreenX mozInnerScreenY`;

export default [
  { ignores: ["src/dlui/web/vendor/"] },
  js.configs.recommended,
  { languageOptions: { globals: Object.fromEntries(NAMES.split(/\s+/).map((name) => [name, "readonly"])) } },
  { files: ["src/dlui_browser/extension/*"], languageOptions: { sourceType: "script" } }, // (scripts that share their names)
];
