// #140: shared server-card UI wiring, progressive enhancement only (every control it touches
// has a no-JS fallback):
//
// 1. "?" tooltips (the #76 affordance, first shipped inline on the Settings page): each
//    .tip[data-tip] badge reveals its description on hover (desktop), focus (keyboard), and tap
//    (touch) through one shared fixed-position #tooltip element, so long explanations never sit
//    as greyed paragraphs inside the form. The native title attribute is dropped once JS runs
//    (no double tooltip); without JS the title still shows.
//
// 2. Collapsible settings subsections: details[data-section] (Connection settings / Sharing
//    settings / Model availability on the server card) remember their open/closed state per
//    section name in localStorage, so how the operator left the sections open survives reloads.
//    Fields inside a closed <details> still submit, so collapsing never drops a setting.
(function () {
  "use strict";

  var tip = document.getElementById("tooltip");
  if (tip) {
    var open = null;
    function show(el) {
      var text = el.getAttribute("data-tip");
      if (!text) return;
      tip.textContent = text;
      tip.hidden = false;
      var r = el.getBoundingClientRect();
      var t = tip.getBoundingClientRect();
      var left = r.left + r.width / 2 - t.width / 2;
      left = Math.max(8, Math.min(left, window.innerWidth - t.width - 8));
      var top = r.top - t.height - 8;
      if (top < 8) top = r.bottom + 8;   // flip below when there is no room above
      tip.style.left = left + "px";
      tip.style.top = top + "px";
      el.setAttribute("aria-describedby", "tooltip");
      open = el;
    }
    function hide() {
      tip.hidden = true;
      if (open) open.removeAttribute("aria-describedby");
      open = null;
    }
    var badges = document.querySelectorAll(".tip");
    for (var i = 0; i < badges.length; i++) {
      (function (el) {
        el.removeAttribute("title");   // the JS tooltip replaces the native one (no double-up)
        el.addEventListener("mouseenter", function () { show(el); });
        el.addEventListener("mouseleave", hide);
        el.addEventListener("focus", function () { show(el); });
        el.addEventListener("blur", hide);
        el.addEventListener("click", function (e) {
          e.preventDefault();          // a badge must never submit or toggle anything
          if (open === el) hide(); else show(el);
        });
      })(badges[i]);
    }
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") hide(); });
  }

  document.querySelectorAll("details[data-section]").forEach(function (d) {
    var key = "lr-section:" + d.getAttribute("data-section");
    var saved = null;
    try { saved = window.localStorage.getItem(key); } catch (e) { return; }   // private mode
    if (saved === "open") d.open = true;
    else if (saved === "closed") d.open = false;
    d.addEventListener("toggle", function () {
      try { window.localStorage.setItem(key, d.open ? "open" : "closed"); } catch (e) {}
    });
  });
})();
