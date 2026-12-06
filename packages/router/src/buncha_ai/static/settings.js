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
  //
  // #372 adds the other half of what "changed" means: the same snapshot of the page decides which
  // fields a Save posts. The page is one form over all 18 cards, so a plain submit sends 99 fields
  // and the server read the rest of the document as writes — one keystroke in the instance name
  // answered `updated 3 setting(s), reset 96 to env default` and re-created rows nobody had touched.
  (function () {
    var form = document.querySelector(".settings-form");
    var bar = document.getElementById("save-bar");
    if (!form || !bar) return;

    var fields = Array.prototype.slice.call(
      form.querySelectorAll("input, select, textarea"));
    // What each control held when this page was rendered, grouped by the settings key it writes.
    // Grouped, because a checkbox posts two inputs under one name — a hidden `false` beside the
    // box — so taking the box off counts as a change to the *key* even though the hidden input
    // never moved, and disabling that hidden input would post nothing at all.
    var initial = [];
    var byName = {};
    fields.forEach(function (el, index) {
      initial[index] = el.type === "checkbox" || el.type === "radio" ? el.checked : el.value;
      var name = el.name || "";
      if (name && byName[name] === undefined) byName[name] = [];
      if (name) byName[name].push(index);
    });

    function holds(key) {
      var group = byName[key];
      if (!group) return true;
      return group.every(function (index) {
        var el = fields[index];
        var value = el.type === "checkbox" || el.type === "radio" ? el.checked : el.value;
        return value === initial[index];
      });
    }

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

    // Take the untouched keys out of the submit: a disabled control is not submitted, so this is the
    // browser's own mechanism rather than a hand-built payload. `csrf_token` always goes, and the
    // no-JS path still posts the whole document — `apply_runtime_settings` (#372) writes, applies and
    // reports only the keys that actually moved, so both paths say the same thing.
    //
    // #208's pair rule does not need its partner field: `_stage` merges the posted keys onto the live
    // settings before it checks the pair, so turning keyless access on beside an unchanged cap is
    // refused on the cap's current value exactly as it was when both keys were posted.
    form.addEventListener("submit", function () {
      Object.keys(byName).forEach(function (name) {
        if (name === "csrf_token" || !holds(name)) return;
        byName[name].forEach(function (index) { fields[index].disabled = true; });
      });
    });
  })();

  // #76 / #205: the "?" badges are wired by /static/ui.js, mounted for every page in
  // base.html (#219) — hover, focus and tap through the shared fixed-position tooltip, with
  // data-id as the identifier line above the prose. Without JS the description still shows as
  // a native title tooltip and the "?" still signals that more info is available. #144's
  // collapsed blocks keep their per-browser open/closed state through the same script.
})();
