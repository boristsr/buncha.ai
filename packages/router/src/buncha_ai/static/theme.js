// #153's theme bootstrap, moved out of `base.html`'s inline `<script>` by #281 so a strict
// `script-src 'self'` can be served without `'unsafe-inline'`. It is loaded in `<head>` *before* the
// stylesheet link, and the load order is the behaviour: a script blocks parsing where it sits, so the
// `data-theme` attribute is on the document before the CSS is applied and the page never flashes the
// wrong theme. Making this file deferred would reintroduce exactly the flash #153 removed.
//
// Three tiers, and this is the top two: an explicit per-browser choice (localStorage `lr-theme`)
// beats the browser's `prefers-color-scheme`, which is handled in CSS and therefore needs nothing
// here, which beats the dark default on `:root`. Marking the document `html.js` is what lets CSS
// reveal the theme control in `base.js`; without JavaScript the auto-detect stands alone and no dead
// control is shown.
(function () {
  "use strict";
  var t = null;
  try { t = localStorage.getItem("lr-theme"); } catch (e) {}   // private mode: no storage, no error
  if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
  document.documentElement.classList.add("js");
})();
