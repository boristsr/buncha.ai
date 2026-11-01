// The chrome every page shares, moved out of `base.html`'s four inline `<script>` blocks by #281 so a
// strict `script-src 'self'` needs no `'unsafe-inline'`. Each block is the same code with the same
// comments — this is a move, not a rewrite — and the order below is the order they ran in: the theme
// bootstrap is a separate file loaded in `<head>` (see theme.js), and `ui.js` is still loaded last,
// because it binds markup this file may have moved (the `.table-scroll` wrapping) and stamps titles
// that `ui.js` reads at reveal time rather than at load time (#40, #219).
//
// Everything here is progressive enhancement: the drawer is a checkbox a label drives, the UTC text
// a table cell already carries is what a browser without JavaScript keeps, and the theme control is
// hidden by CSS until `theme.js` has marked the document.
(function () {
  "use strict";

  // Progressive enhancement: close the drawer on Escape or after picking a link.
  (function () {
    var toggle = document.getElementById("nav-toggle");
    if (!toggle) return;
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") toggle.checked = false;
    });
    document.querySelectorAll(".sidenav a").forEach(function (a) {
      a.addEventListener("click", function () { toggle.checked = false; });
    });
  })();

  // Mobile table overflow (#68): wrap any data table that is not already in a scroll container
  // so wide tables (settings routing, analytics, users, keys) scroll horizontally on narrow
  // screens instead of overflowing the page. Purely presentational; tables already wrapped
  // (e.g. the request log) are left alone.
  (function () {
    function run() {
      document.querySelectorAll("table.data").forEach(function (t) {
        if (t.closest(".table-scroll")) return;
        var wrap = document.createElement("div");
        wrap.className = "table-scroll";
        t.parentNode.insertBefore(wrap, t);
        wrap.appendChild(t);
      });
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run);
    else run();
  })();

  // Localize timestamps (#40): the server renders UTC in a machine-readable attribute and a
  // UTC fallback; here we rewrite each to the viewer's local time. Without JS the UTC text stays.
  (function () {
    function local(iso) {
      var d = new Date(iso);
      if (isNaN(d.getTime())) return null;
      return d.toLocaleString(undefined, {
        year: "numeric", month: "short", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
      });
    }
    function run() {
      document.querySelectorAll("time.ts").forEach(function (el) {
        var iso = el.getAttribute("datetime");
        var s = local(iso);
        if (s) { el.textContent = s; el.setAttribute("title", iso); }
      });
      document.querySelectorAll("[data-utc]").forEach(function (el) {
        var iso = el.getAttribute("data-utc");
        var s = local(iso);
        if (s) {
          var suffix = el.getAttribute("data-suffix");
          el.setAttribute("title", s + (suffix ? " — " + suffix : ""));
        }
      });
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run);
    else run();
  })();

  // Theme control (#153): cycles Auto -> Light -> Dark -> Auto. Light/Dark override the
  // browser's prefers-color-scheme by setting <html data-theme>; Auto clears the attribute
  // so the media query applies again. The choice is remembered per browser in localStorage
  // (lr-theme); the head bootstrap in theme.js re-applies it before paint on the next load.
  (function () {
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    function next(mode) { return mode === "" ? "light" : mode === "light" ? "dark" : ""; }
    function paint() {
      var mode = document.documentElement.getAttribute("data-theme") || "";
      btn.textContent = "◐ " + (mode === "" ? "Auto" : mode === "light" ? "Light" : "Dark");
      btn.title = mode === ""
        ? "Theme: auto — following the browser's prefers-color-scheme. Click to force light."
        : "Theme: " + mode + " — overriding the browser. Click for "
          + (next(mode) === "" ? "auto" : next(mode)) + ".";
    }
    btn.addEventListener("click", function () {
      var mode = next(document.documentElement.getAttribute("data-theme") || "");
      try {
        if (mode) localStorage.setItem("lr-theme", mode);
        else localStorage.removeItem("lr-theme");
      } catch (e) {}
      if (mode) document.documentElement.setAttribute("data-theme", mode);
      else document.documentElement.removeAttribute("data-theme");
      paint();
    });
    paint();
  })();
})();
