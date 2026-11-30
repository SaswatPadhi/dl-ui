// Applied before first paint (classic script in <head>) to avoid a flash.
(function () {
  let mode = "auto";
  try { mode = JSON.parse(localStorage.getItem("dlui.theme")) || "auto"; } catch (e) { /* storage off */ }
  const dark = mode === "dark" || (mode === "auto" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-bs-theme", dark ? "dark" : "light");
  document.documentElement.dataset.themeMode = mode;
})();
