/* Runs before the page is drawn, so that a dark page never flashes light. app.js has the rest of the theme code. */
(() => {
  let theme = "system";
  try { theme = JSON.parse(localStorage.getItem("audiofp:theme")) || "system"; } catch { /* private mode */ }
  const dark = theme === "dark" || (theme === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
})();
