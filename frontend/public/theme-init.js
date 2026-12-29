// Synchronous FOUC-prevention script (kept external so CSP stays script-src 'self').
// Defaults to Space Grey dark theme; respects explicit user toggle in localStorage.
(function () {
  try {
    var stored = localStorage.getItem("color-scheme");
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute("content", stored === "light" ? "light" : "dark");
    }
  } catch (_err) {
    // Ignore storage denial; default remains dark Space Grey.
  }
})();
