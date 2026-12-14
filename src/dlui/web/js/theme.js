// Applied before first paint (classic script in <head>) to avoid a flash.
// main.js reuses dluiTheme() for the theme picker in Settings.

// iOS zooms into a field with text under 16px when it's tapped, as the links box and the
// proxy's and browser's lists (12px), unless the page can't zoom; pinching still zooms.
if (CSS.supports("-webkit-touch-callout", "none")) {
  document.querySelector("meta[name=viewport]").content += ", maximum-scale=1";
}

window.dluiTheme = (mode) => {
  const dark = mode === "dark" || (mode === "auto" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.bsTheme = dark ? "dark" : "light";
  document.documentElement.dataset.themeMode = mode;
};
try { dluiTheme(JSON.parse(localStorage.getItem("dlui.theme")) || "auto"); } catch { dluiTheme("auto"); }
