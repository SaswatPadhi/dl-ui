// Applied before first paint (classic script in <head>) to avoid a flash.
// main.js reuses dluiTheme() for the theme picker in Settings.
window.dluiTheme = (mode) => {
  const dark = mode === "dark" || (mode === "auto" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.bsTheme = dark ? "dark" : "light";
  document.documentElement.dataset.themeMode = mode;
};
try { dluiTheme(JSON.parse(localStorage.getItem("dlui.theme")) || "auto"); } catch { dluiTheme("auto"); }
