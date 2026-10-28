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
//
// 3. Regenerate a server name (#220): the Servers page renders a dice button (`[data-roll-name]`)
//    beside every name box, `hidden` until this script can answer a click. Each click asks the
//    router for a fresh, free `<Verb>-<Creature>` (GET its `data-endpoint`) rather than generating
//    one here: the word list lives in Python and "is this name free?" is a database question that
//    covers both halves of the shared `<prefix>/<rest>` namespace and the `-2` counter walk, so a
//    browser-side copy would drift from the rules the submit paths enforce. The answer only writes
//    into the Name box and reveals that card's warning with the new prefix — the operator sees that
//    clients must move to `<new name>/<model>` before saving, and saving a changed name asks for a
//    deliberate confirm. The server-rendered rename form (`form.roll-name-fallback`) is this action
//    without JavaScript, so once the dice works that form is removed and each card keeps one
//    control.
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

  // #220: the Regenerate dice. The no-JS rename form is only a fallback for browsers that never
  // run this script — with the dice working, a card must show one control, not two ways to rename.
  document.querySelectorAll("form.roll-name-fallback").forEach(function (form) {
    form.remove();
  });

  document.querySelectorAll("[data-roll-name]").forEach(function (btn) {
    var input = document.getElementById(btn.getAttribute("data-target") || "");
    if (!input) return;
    btn.hidden = false;
    var warn = btn.getAttribute("data-warning")
      ? document.getElementById(btn.getAttribute("data-warning")) : null;
    // Present only on a server card: a registration form has no clients to break, so re-rolling
    // its suggestion before submit needs no confirm.
    var current = input.getAttribute("data-current-name");
    var form = input.closest("form");

    btn.addEventListener("click", function () {
      btn.disabled = true;
      fetch(btn.getAttribute("data-endpoint"), { credentials: "same-origin" })
        .then(function (res) {
          if (!res.ok) throw new Error("no name available");
          return res.json();
        })
        .then(function (body) {
          if (!body || !body.name) throw new Error("no name available");
          input.value = body.name;
          if (warn) {
            var slot = warn.querySelector("[data-new-name]");
            if (slot) slot.textContent = body.name;
            warn.hidden = false;
          }
        })
        .catch(function () {
          if (!warn) return;
          warn.hidden = false;
          var note = warn.querySelector(".roll-name-error");
          if (!note) {
            note = document.createElement("small");
            note.className = "roll-name-error";
            warn.appendChild(note);
          }
          note.textContent = " Could not roll a name — the router refused the request.";
        })
        .then(function () { btn.disabled = false; });
    });

    // Renaming rewrites ids clients already have in their config, so an accidental Save on a
    // changed name must not slip through.
    if (form && current !== null && current !== undefined) {
      form.addEventListener("submit", function (e) {
        if (input.value === current) return;
        var message = "Rename " + current + " to " + input.value + "? Every model id clients "
          + "address as " + current + "/<model> changes to " + input.value + "/<model>.";
        if (!window.confirm(message)) e.preventDefault();
      });
    }
  });
})();
