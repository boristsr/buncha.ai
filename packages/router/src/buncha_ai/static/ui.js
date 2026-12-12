// #140: shared server-card UI wiring, progressive enhancement only (every control it touches
// has a no-JS fallback):
//
// 1. Tooltips (#76's affordance, generalised across the admin UI by #219): anything that explains
//    itself — a `.tip[data-tip]` badge, a `<th title="…">` column header, a figure's name in a
//    definition list, a status chip, a masked row's label, a stat tile's rate — reveals its prose on
//    hover (desktop), focus (keyboard) and tap (touch) through one shared fixed-position #tooltip
//    element, so long explanations never sit as greyed paragraphs inside the form and never get
//    clipped by a horizontally-scrolling table.
//    The element and this script are mounted once in `base.html`, which is what makes the
//    affordance available everywhere instead of on the three pages that shipped a copy of it
//    (#76 Settings, #140 server cards, #170 model params). A binding is delegated to the document,
//    because #40's local-time script writes titles after this script runs; `input`, `select` and
//    `textarea` are never a target, since a control's title is the validation text the browser
//    shows at submit. A header is a keyboard target only once this script runs (`tabindex="0"` is
//    added here, not in the template), and a title is moved aside only when it is first revealed,
//    so a browser that never runs this script keeps the native tooltip it always had.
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
//    control. #346: the dice is rendered for every name, hand-typed ones included, because it only
//    fills the box; the fallback form is rendered for a generated name alone, since that click
//    renames immediately and #207 leaves a chosen name the operator's to resolve.
//    #346's other half: the same button on the label boxes — the instance name on Settings → Branding
//    and a server's Display name. Those ask `/labels/name-suggestion`, which answers a space-joined
//    `<Verb> <Creature>` and consults no database, because a label is not a namespace prefix and
//    cannot collide. They carry no `data-warning` and their box has no `data-current-name`, so no
//    confirm fires: relabelling moves no public id.
//
// 4. Copy to clipboard (#281): `models.html` and `keys_config.html` each carried their own copy of
//    this — fifteen lines apiece, one copying a `data-copy` string and one a `data-copy-target`
//    block, with the same clipboard-with-select-fallback shape. One binding, both spellings, on every
//    page: a button that cannot copy says nothing, because the text beside it is already selectable.
//
// 5. Destructive actions ask first (#281): five pages put `onsubmit="return confirm('…')"` on a form,
//    which is an inline script and a strict `script-src` refuses it. The prose now sits in
//    `data-confirm` on the form — still in the markup, so it is still readable and still testable —
//    and this one delegated handler answers it. The no-JS path is unchanged: the attribute is inert
//    text and the form submits. Moving it was necessary, and a guard that silently stopped firing on
//    a revoke-or-delete button would have been worse than the inline script it replaced, so the
//    handler and the prose are both pinned by tests.
(function () {
  "use strict";

  var tip = document.getElementById("tooltip");
  if (tip) {
    var open = null;
    // A form control's `title` is validation text: the browser shows it in the bubble that
    // explains a failed `pattern` or `minlength` at submit time. Feeding that string into our own
    // tooltip would take it away exactly when the operator needs it, so controls keep theirs and
    // are never a tooltip target.
    var CONTROLS = "input, select, textarea";
    // A badge carries its prose in `data-tip`, a header or a chip in `title`; once a title has been
    // revealed it lives in `data-help`, so all three spellings are a target.
    var HELP = "[data-tip], [data-help], [title]";

    function target(node) {
      var el = node && node.closest ? node.closest(HELP) : null;
      if (!el || el.matches(CONTROLS)) return null;
      return el;
    }

    function show(el) {
      // Read the explanation here rather than at load: #40's local-time script writes `title` onto
      // the time cells *after* this script has run, so a snapshot taken now would miss them. The
      // native attribute is moved aside on the first reveal, which is what stops the browser
      // drawing its own tooltip underneath ours.
      var native = el.getAttribute("title");
      if (native) {
        el.setAttribute("data-help", native);
        el.removeAttribute("title");
      }
      // #205: a Settings badge's first line names the setting (key · env variable); a header or a
      // chip has no identifier, so it renders only the prose.
      var id = el.getAttribute("data-id");
      var text = el.getAttribute("data-tip") || el.getAttribute("data-help");
      if (!id && !text) return;
      tip.textContent = "";
      if (id) {
        var head = document.createElement("div");
        head.className = "tooltip-id";
        head.textContent = id;
        tip.appendChild(head);
      }
      if (text) {
        var body = document.createElement("div");
        body.textContent = text;
        tip.appendChild(body);
      }
      tip.hidden = false;
      // The dashboard's graph strips (#120) mark their own open state for the 5 s live poll. This
      // is a fallback, not the mechanism: the redraw replaces the strip node outright, so the class
      // on the old one is discarded with it — what keeps a still mouse highlighted is Chromium
      // re-firing `mouseover` on the replacement node, which lands back here. The class exists so a
      // browser that does *not* do that leaves the last hovered column visibly marked rather than
      // silently dark, and so `hide()` has something to strip when the tip closes.
      if (el.classList.contains("graph-hover")) el.classList.add("graph-hover-open");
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
      if (open && open.classList.contains("graph-hover")) open.classList.remove("graph-hover-open");
      open = null;
    }

    // #219: one delegated binding for the page, instead of a loop over one card's `.tip` badges.
    // #170 proved the affordance on model params by enumerating badges; everything else that
    // explains itself — a column header, a status chip, a masked-row label, a graph tile — carries
    // its prose in `title`, and those were the hover-only ones an iPad could not reach at all.
    document.querySelectorAll("th[title], dt[title]").forEach(function (el) {
      // A `<th>` is not focusable, so the keyboard path this affordance promises did not exist for
      // a header. Focusability is added by the script that can answer it, so a browser that never
      // runs this script keeps exactly the markup it had before (#76's no-JS contract: the native
      // title is still there, because nothing removed it). #219's tablet expansion puts a column's
      // definition on a `<dt>` instead of a header, so that name needs the same treatment.
      el.setAttribute("tabindex", "0");
    });

    document.addEventListener("mouseover", function (e) {
      var el = target(e.target);
      if (el && el !== open) show(el);
    });
    document.addEventListener("mouseout", function (e) {
      if (open === null) return;
      var next = e.relatedTarget;
      // Moving from a label to the badge inside it, or between two cells of one header, stays open.
      if (next && next.closest && next.closest(HELP) === open) return;
      hide();
    });
    document.addEventListener("focusin", function (e) {
      var el = target(e.target);
      if (el) show(el);
    });
    document.addEventListener("focusout", hide);
    // Tap is the touch path (#170): tapping the thing reveals what it means, and tapping anywhere
    // else dismisses it. A badge's tap must not reach the form it sits in, so only a badge is
    // preventDefault'ed — a header or a chip has no action to cancel.
    document.addEventListener("click", function (e) {
      var el = target(e.target);
      if (!el) { hide(); return; }
      if (el.classList.contains("tip")) e.preventDefault();
      if (el === open) hide(); else show(el);
    });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") hide(); });
    // The tooltip is fixed-position and pointed at the element, so any scroll — the page, or a
    // table inside its `.table-scroll` wrapper — must close it rather than leave it hanging over
    // the text it belonged to (#76). Capture, because the scrolling box is not the window.
    window.addEventListener("scroll", hide, true);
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
          // #346: writing `value` from script fires no event, and the Settings page reveals its #74
          // Save bar on an `input`/`change` that bubbles to the form. Without this the instance-name
          // dice fills the box and the page still says nothing has changed, so the only way to save
          // what was just rolled is to hunt for the inline button at the bottom.
          input.dispatchEvent(new Event("input", { bubbles: true }));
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

  // #281: one copy affordance for the two pages that each had their own. `data-copy` is the text
  // itself (a model id cell on the model browser); `data-copy-target` is the id of a block to copy
  // wholesale (a curl snippet on the Keys configuration page). Where the clipboard is unavailable or
  // refused, the text is selected instead so the operator can still copy it — which is why a button
  // that fails silently is not an acceptable fallback.
  document.addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest(".copy-btn") : null;
    if (!btn) return;
    var target = btn.getAttribute("data-copy-target");
    var block = target ? document.getElementById(target) : null;
    var text = target ? (block ? block.innerText : null) : btn.getAttribute("data-copy");
    if (text === null || text === undefined) return;

    function flashBtn() {
      var prev = btn.textContent;
      btn.textContent = "Copied";
      setTimeout(function () { btn.textContent = prev; }, 1200);
    }
    function select(node) {
      if (!node) return;
      var range = document.createRange();
      range.selectNodeContents(node);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(flashBtn, function () {});
    } else {
      // A snippet block selects as a whole; a model id selects the cell it is printed in, so the
      // text on the clipboard and the text the selection highlights are the same text.
      var row = btn.closest("tr");
      var node = block || (row ? row.querySelector("code") : null);
      select(node || btn);
    }
  });

  // #710: the mint-a-key warning describes the choice the privacy box is making, so the box owns its
  // visibility. The markup renders it **visible** on purpose — the box starts unticked, which is the
  // state a key is minted in, so a browser running no JavaScript reads the sentence before it submits
  // rather than after. This only hides it once the box is ticked, and shows it again if the box is
  // unticked; it adds no copy of its own, so nothing here needs a catalog entry.
  document.querySelectorAll("input[data-privacy-warning]").forEach(function (box) {
    var warn = document.getElementById(box.getAttribute("data-privacy-warning"));
    if (!warn) return;
    function sync() { warn.hidden = box.checked; }
    box.addEventListener("change", sync);
    sync();
  });

  // #281: the confirmation that used to be `onsubmit="return confirm('…')"`. Delegated from the
  // document so a form rendered later, or a form on a page no script of its own loads, is covered;
  // cancelling prevents the submit, which is what `return false` did.
  document.addEventListener("submit", function (e) {
    var form = e.target && e.target.closest ? e.target.closest("form[data-confirm]") : null;
    if (!form) return;
    var message = form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) e.preventDefault();
  });
})();
