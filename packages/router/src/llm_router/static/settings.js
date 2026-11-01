// The Settings page's own behaviour, moved out of `settings.html`'s inline `<script>` by #281 so a
// strict `script-src 'self'` needs no `'unsafe-inline'`. Loaded only by that page, because nothing
// here is shared: the reset form and the floating Save bar both belong to the settings form.
//
// Both are progressive enhancement and keep their no-JS path. Every row already has its own inline
// Save button, so the Save bar is an addition rather than the only way to save; and a Reset button is
// a real POST form with a CSRF token underneath, so with JavaScript off it does nothing at all rather
// than doing something unexpected.
(function () {
  "use strict";

  // Reset one setting to its environment default. Which key a button resets is in the markup
  // (`data-reset-setting`), so the page still says what it will do — only the sentence asking is
  // here, because an inline `onclick` is the thing a strict policy refuses.
  var resetForm = document.getElementById("reset-one");
  document.querySelectorAll("[data-reset-setting]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var key = btn.getAttribute("data-reset-setting");
      if (!key || !resetForm) return;
      if (!window.confirm("Reset " + key + " to its environment default?")) return;
      resetForm.action = "/settings/reset/" + key;
      resetForm.submit();
    });
  });

  // #74: reveal a floating Save bar the first time any setting changes, so an unsaved edit
  // is obvious and stays reachable at the bottom of the viewport. Progressive enhancement —
  // the inline Save button above is the no-JS path.
  (function () {
    var form = document.querySelector(".settings-form");
    var bar = document.getElementById("save-bar");
    if (!form || !bar) return;
    var dirty = false;
    function markDirty() {
      if (dirty) return;
      dirty = true;
      bar.hidden = false;
      // Lift the page so the fixed bar never covers the last row of content.
      document.body.classList.add("has-save-bar");
    }
    form.addEventListener("input", markDirty);
    form.addEventListener("change", markDirty);
  })();

  // #76 / #205: the "?" badges are wired by /static/ui.js, mounted for every page in
  // base.html (#219) — hover, focus and tap through the shared fixed-position tooltip, with
  // data-id as the identifier line above the prose. Without JS the description still shows as
  // a native title tooltip and the "?" still signals that more info is available. #144's
  // collapsed blocks keep their per-browser open/closed state through the same script.
})();
