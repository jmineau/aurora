// Set the theme before first paint (saved choice, else the system setting).
// A file, not an inline script, so the pages' Content-Security-Policy needs no 'unsafe-inline'.
(function () {
  var t = null;
  try { t = localStorage.getItem("aurora-theme"); } catch (e) {}
  if (t !== "light" && t !== "dark") {
    t = window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  document.documentElement.dataset.theme = t;
})();
