// Selective-sharing picker (#65): a searchable user picker that replaces the flat checkbox list.
//
// Progressive enhancement. The server renders a plain checkbox list (`.user-picker-fallback`) so the
// form works with no JavaScript at all. When JS runs we read those checkboxes, remove them, and rebuild
// the selection as a search box + candidate list + removable chips. Each chip carries a hidden
// `share_user_ids` input, so the submitted form contract (a repeated `share_user_ids` key) is identical
// to the checkbox version and the server-side handlers are unchanged.
//
// Used by both the Servers page (server sharing) and the Virtual Models page (profile sharing).
(function () {
  function initSharePicker(root) {
    var fallback = root.querySelector(".user-picker-fallback");
    if (!fallback) return;

    // Seed the user set from the no-JS checkboxes (id / name / admin / currently-granted).
    var boxes = Array.prototype.slice.call(
      fallback.querySelectorAll('input[type="checkbox"][name="share_user_ids"]')
    );
    var users = boxes.map(function (cb) {
      return {
        id: cb.value,
        name: cb.getAttribute("data-name") || cb.closest("label").textContent.trim(),
        admin: cb.getAttribute("data-admin") === "1",
        selected: cb.checked,
      };
    });

    // Drop the fallback so only the chip picker's hidden inputs are submitted (no duplicates).
    fallback.remove();

    var picker = root.querySelector(".user-picker");
    if (!picker) return;
    var search = picker.querySelector(".user-search");
    var selectedList = picker.querySelector(".user-selected");
    var candidateList = picker.querySelector(".user-candidates");

    function labelWithAdmin(node, u) {
      node.textContent = u.name;
      if (u.admin) {
        var tag = document.createElement("span");
        tag.className = "muted";
        tag.textContent = " \u00b7 admin";
        node.appendChild(tag);
      }
    }

    function renderSelected() {
      selectedList.innerHTML = "";
      users.forEach(function (u) {
        if (!u.selected) return;
        var li = document.createElement("li");
        li.className = "user-chip";

        var input = document.createElement("input");
        input.type = "hidden";
        input.name = "share_user_ids";
        input.value = u.id;
        li.appendChild(input);

        var name = document.createElement("span");
        name.className = "user-chip-name";
        labelWithAdmin(name, u);
        li.appendChild(name);

        var rm = document.createElement("button");
        rm.type = "button";
        rm.className = "user-chip-remove";
        rm.setAttribute("aria-label", "Remove " + u.name);
        rm.title = "Remove " + u.name;
        rm.textContent = "\u2715";
        rm.addEventListener("click", function () {
          u.selected = false;
          renderAll();
        });
        li.appendChild(rm);
        selectedList.appendChild(li);
      });
    }

    function renderCandidates() {
      candidateList.innerHTML = "";
      var q = (search.value || "").trim().toLowerCase();
      var shown = 0;
      users.forEach(function (u) {
        if (u.selected) return; // already shared → not a candidate
        if (q && u.name.toLowerCase().indexOf(q) === -1) return;
        shown++;
        var li = document.createElement("li");
        li.className = "user-candidate";
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "user-add";
        labelWithAdmin(btn, u);
        btn.addEventListener("click", function () {
          u.selected = true;
          renderAll();
        });
        li.appendChild(btn);
        candidateList.appendChild(li);
      });
      if (!shown) {
        var empty = document.createElement("li");
        empty.className = "user-candidates-empty muted";
        empty.textContent = q ? "No matching users." : "No users left to add.";
        candidateList.appendChild(empty);
      }
    }

    function renderAll() {
      renderSelected();
      renderCandidates();
    }

    search.addEventListener("input", renderCandidates);
    renderAll();
  }

  // Show the picker only when the share scope is "specific" (mirrors the old inline behaviour).
  function wireScopeToggle(form) {
    var sel = form.querySelector('select[name="share_scope"]');
    var box = form.querySelector(".share-users");
    if (!sel || !box) return;
    function sync() {
      box.hidden = sel.value !== "specific";
    }
    sel.addEventListener("change", sync);
    sync();
  }

  function run() {
    document.querySelectorAll("form").forEach(function (form) {
      var box = form.querySelector(".share-users[data-share-picker]");
      if (box) initSharePicker(box);
      wireScopeToggle(form);
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run);
  else run();
})();
