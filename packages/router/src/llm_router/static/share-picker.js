// Selective-sharing picker (#65): a searchable user picker that replaces the flat checkbox list.
// #102 scale fix, sharpened by #140: candidates are search-driven and never preloaded. With the
// search box empty the picker lists no candidates at all (only a "type to search" hint and the
// server-counted remainder); typing fetches the closest matches from GET /users/search, capped
// at MAX_CANDIDATES. Server-side, ?share_q= narrows the no-JS fallback to a ≤CANDIDATE_LIMIT
// match shortlist, and the picker's search box starts pre-filled from share_q so a JS user who
// searched via the URL keeps seeing those matches after the chips are built. A router with
// hundreds of users costs the same DOM as one with ten.
//
// Progressive enhancement. The server renders a plain checkbox list (`.user-picker-fallback`) so
// the form works with no JavaScript at all: grantees (always checked — a submit must never drop
// them), the share_q match shortlist, and a noscript GET search form (?share_q= re-renders a ≤5
// match shortlist server-side). When JS runs we read those checkboxes, remove them, and rebuild
// the selection as a search box + candidate list + removable chips. Each chip carries a hidden
// `share_user_ids` input, so the submitted form contract (a repeated `share_user_ids` key) is
// identical to the checkbox version and the server-side handlers are unchanged.
//
// Used by both the Servers page (server sharing) and the Virtual Models page (profile sharing).
(function () {
  var MAX_CANDIDATES = 5; // mirrors CANDIDATE_LIMIT in admin/web.py
  var SEARCH_DEBOUNCE_MS = 150;

  function initSharePicker(root) {
    var fallback = root.querySelector(".user-picker-fallback");
    if (!fallback) return;

    var endpoint = root.getAttribute("data-users-endpoint") || null;
    var ownerId = root.getAttribute("data-owner-id") || "";
    // "N further users" for the empty-box shortlist, as counted server-side.
    var remainingSeed = parseInt(root.getAttribute("data-remaining") || "0", 10) || 0;

    // Seed the user set from the no-JS checkboxes (grantees checked, shortlisted candidates not).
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
    var byId = {};
    users.forEach(function (u) { byId[u.id] = u; });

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

    function rankOf(u, q) {
      // -1 = hidden; 0 = starts with the query; 1 = matches at a word start; 2 = substring match.
      // Mirrors _rank_share_users() in admin/web.py, used for the optimistic/fallback rendering.
      if (!q) return 0;
      var name = u.name.toLowerCase();
      var idx = name.indexOf(q);
      if (idx === 0) return 0;
      if (idx === -1) return -1;
      if (!/[a-z0-9]/.test(name.charAt(idx - 1))) return 1;
      return 2;
    }

    function renderCandidateList(cands, extra, note) {
      candidateList.innerHTML = "";
      cands.slice(0, MAX_CANDIDATES).forEach(function (u) {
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

      if (!cands.length) {
        var empty = document.createElement("li");
        empty.className = "user-candidates-empty muted";
        empty.textContent = note || ((search.value || "").trim()
          ? "No matching users." : "No users left to add.");
        candidateList.appendChild(empty);
      } else if (extra > 0) {
        var more = document.createElement("li");
        more.className = "user-candidates-more muted";
        more.textContent = extra + " more " + (extra === 1 ? "user" : "users") +
          " available — keep typing to narrow";
        candidateList.appendChild(more);
      }
    }

    // Local rendering: the seeded pool (grantees removed from candidate view), ranked the same way
    // the server ranks. Used while a remote search is in flight, before the endpoint exists, or
    // when a fetch fails (then it only covers the users the page already loaded).
    // #140: candidates are search-driven — an empty box lists NONE, even users the page already
    // seeded (an empty box listing everyone is exactly what a hundreds-of-users instance must
    // not do); the server-counted remainder tells the operator what a search could find.
    function renderLocal(note) {
      var q = (search.value || "").trim().toLowerCase();
      if (!q) {
        renderCandidateList([], 0, note || (remainingSeed
          ? remainingSeed + " other " + (remainingSeed === 1 ? "user" : "users") +
            " available — type a username to search"
          : "Type a username to search for users to share with."));
        return;
      }
      var pool = users.filter(function (u) { return !u.selected && u.id !== ownerId; });
      pool = pool
        .filter(function (u) { return rankOf(u, q) >= 0; })
        .sort(function (a, b) {
          return rankOf(a, q) - rankOf(b, q) || a.name.localeCompare(b.name);
        });
      var extra = remainingSeed + Math.max(pool.length - MAX_CANDIDATES, 0);
      renderCandidateList(pool, extra, note);
    }

    var lastRemote = null; // { q, data } of the newest successful search, for chip-only re-renders

    function renderRemote(data) {
      var cands = [];
      data.users.forEach(function (raw) {
        var id = String(raw.id);
        if (id === ownerId) return;
        var u = byId[id];
        if (!u) {
          u = byId[id] = { id: id, name: raw.name, admin: !!raw.admin, selected: false };
        }
        if (!u.selected) cands.push(u);
      });
      renderCandidateList(cands, data.remaining);
    }

    var requestToken = 0;
    function searchRemote(q) {
      var token = ++requestToken;
      var params = new URLSearchParams();
      params.set("q", q);
      if (ownerId) params.append("exclude", ownerId);
      users.forEach(function (u) {
        if (u.selected && u.id !== ownerId) params.append("exclude", u.id);
      });
      fetch(endpoint + "?" + params.toString(), { credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok) throw new Error("search failed: " + r.status);
          return r.json();
        })
        .then(function (data) {
          if (token !== requestToken) return; // a newer query is in flight — drop this response
          lastRemote = { q: q, data: data };
          renderRemote(data);
        })
        .catch(function () {
          if (token !== requestToken) return;
          renderLocal("Search unavailable — showing only the users already listed.");
        });
    }

    function renderAll() {
      renderSelected();
      var q = (search.value || "").trim().toLowerCase();
      if (endpoint && q && lastRemote && lastRemote.q === q) {
        renderRemote(lastRemote.data); // chip add/remove with the same query: no refetch needed
      } else {
        renderLocal();
      }
    }

    var debounceTimer = null;
    search.addEventListener("input", function () {
      var q = (search.value || "").trim();
      if (!q) {
        lastRemote = null;
        renderLocal();
        return;
      }
      if (!endpoint) {
        renderLocal();
        return;
      }
      renderLocal(); // optimistic from the seeded pool while the request is in flight
      if (debounceTimer) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(function () { searchRemote(q.toLowerCase()); }, SEARCH_DEBOUNCE_MS);
    });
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
