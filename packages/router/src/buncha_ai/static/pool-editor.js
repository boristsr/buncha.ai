// The per-model pool editor (#36), moved out of `virtual.html`'s inline <script> by #281 so a strict
// `script-src 'self'` needs no 'unsafe-inline'. The code is byte-identical to the block it replaced,
// apart from this header and the four spaces of template indentation it no longer needs: nothing about
// the editor changed, because the ticket is about where the script lives, not what it does.
//
// It stays page-specific rather than joining ui.js because it is 190 lines that drive one widget, and
// ui.js is loaded on every page — a page that has no pool would download and run an editor for nothing.
//
// Everything it touches has a no-JS path: the pool is server-rendered as a list with a hidden
// `textarea.pool-data` mirror, so without this script the form submits the pool the template wrote,
// and adding or removing a model is done by the textarea. The visible list is the source of truth and
// the mirror is what the server-side handler parses, which is why `syncPool` runs after every edit.
//
// Two drag paths, because HTML5 drag-and-drop never fires on touch input: mouse uses dragstart /
// dragover, touch and pen use pointer events on the handle (#219's tablet work is the reason this is
// worth keeping separate — an iPad operator reorders a pool by dragging it).
// Per-model pool editor (#36): remove one model, drag to reorder, add from the picker.
// The visible list is the source of truth; a hidden textarea mirrors it in list order so the
// existing server-side handler (which parses `entries` line by line) is unchanged.
//
// #711 added the searchable picker: a box that filters the already-rendered catalogue by
// case-insensitive substring, ranked exact → prefix → substring. It filters, it does not replace —
// the `<select>` keeps every option and stays what a no-JS browser submits, and what this file reads
// to tell a known model from a typed id.
(function () {
  function modelsIn(pool) {
    var list = pool.querySelector('[data-pool-list]');
    return Array.prototype.map.call(list.querySelectorAll('li[data-model]'), function (li) {
      return li.getAttribute('data-model');
    });
  }
  function syncPool(pool) {
    var ta = pool.querySelector('textarea.pool-data');
    if (ta) ta.value = modelsIn(pool).join('\n');
  }
  function makeItem(model, status) {
    var li = document.createElement('li');
    li.className = 'pool-item' + (status === 'offline' ? ' is-offline' : status === 'unknown' ? ' is-unknown' : '');
    li.setAttribute('draggable', 'true');
    li.setAttribute('data-model', model);

    var handle = document.createElement('span');
    handle.className = 'pool-handle';
    handle.setAttribute('aria-hidden', 'true');
    handle.title = 'Drag to reorder';
    handle.textContent = '\u2806';
    li.appendChild(handle);

    var code = document.createElement('code');
    code.className = 'pool-model copyable';
    code.textContent = model;
    li.appendChild(code);

    if (status && status !== 'ok') {
      var flag = document.createElement('span');
      flag.className = 'status ' + (status === 'offline' ? 'status-offline' : 'status-degraded');
      flag.textContent = status;
      li.appendChild(flag);
    }

    // Move up / down buttons: a reliable reorder path for touch, keyboard, and mouse.
    var group = document.createElement('span');
    group.className = 'pool-move-group';
    var up = document.createElement('button');
    up.type = 'button';
    up.className = 'pool-move pool-move-up';
    up.title = 'Move ' + model + ' up';
    up.setAttribute('aria-label', 'Move ' + model + ' up');
    up.textContent = '\u2191';
    group.appendChild(up);
    var down = document.createElement('button');
    down.type = 'button';
    down.className = 'pool-move pool-move-down';
    down.title = 'Move ' + model + ' down';
    down.setAttribute('aria-label', 'Move ' + model + ' down');
    down.textContent = '\u2193';
    group.appendChild(down);
    li.appendChild(group);

    var rm = document.createElement('button');
    rm.type = 'button';
    rm.className = 'pool-remove';
    rm.title = 'Remove ' + model;
    rm.setAttribute('aria-label', 'Remove ' + model);
    rm.textContent = '\u2715';
    li.appendChild(rm);
    return li;
  }
  function addModel(pool, model, status) {
    model = (model || '').trim();
    if (!model) return;
    if (modelsIn(pool).indexOf(model) !== -1) return;   // no duplicates
    pool.querySelector('[data-pool-list]').appendChild(makeItem(model, status));
    syncPool(pool);
  }

  // Reorder helpers. moveItem swaps a row with its neighbour (the ↑ / ↓ buttons);
  // afterElement finds the insertion point used by both drag paths.
  function moveItem(li, dir) {
    var list = li.closest('[data-pool-list]');
    if (!list) return;
    if (dir < 0) {
      var prev = li.previousElementSibling;
      if (prev && prev.matches('li[data-model]')) list.insertBefore(li, prev);
      else return;
    } else {
      var next = li.nextElementSibling;
      if (next && next.matches('li[data-model]')) list.insertBefore(next, li);
      else return;
    }
    syncPool(list.closest('.pool'));
  }
  function afterElement(list, draggingEl, y) {
    var els = Array.prototype.filter.call(
      list.querySelectorAll('li[data-model]'), function (li) { return li !== draggingEl; });
    var closest = null, closestOffset = Number.NEGATIVE_INFINITY;
    els.forEach(function (li) {
      var box = li.getBoundingClientRect();
      var offset = y - box.top - box.height / 2;
      if (offset < 0 && offset > closestOffset) { closestOffset = offset; closest = li; }
    });
    return closest;
  }

  // Mouse reorder via HTML5 drag-and-drop.
  function wireMouseDrag(list) {
    var dragEl = null;
    list.addEventListener('dragstart', function (e) {
      dragEl = e.target.closest('li[data-model]');
      if (dragEl) { dragEl.classList.add('pool-dragging'); e.dataTransfer.effectAllowed = 'move'; }
    });
    list.addEventListener('dragend', function () {
      if (dragEl) { dragEl.classList.remove('pool-dragging'); dragEl = null; }
      syncPool(list.closest('.pool'));
    });
    list.addEventListener('dragover', function (e) {
      e.preventDefault();
      if (!dragEl) return;
      var after = afterElement(list, dragEl, e.clientY);
      if (after == null) list.appendChild(dragEl);
      else if (after !== dragEl) list.insertBefore(dragEl, after);
    });
  }

  // Touch / pen reorder via pointer events on the handle. HTML5 drag-and-drop never fires
  // on touch input, so this is what makes dragging work on an iPad or phone.
  function wireTouchDrag(list) {
    var dragEl = null;
    list.addEventListener('pointerdown', function (e) {
      if (e.pointerType === 'mouse') return;   // mouse is handled by HTML5 drag above
      var handle = e.target.closest('.pool-handle');
      if (!handle) return;
      dragEl = handle.closest('li[data-model]');
      if (!dragEl) return;
      dragEl.classList.add('pool-dragging');
      handle.setPointerCapture(e.pointerId);
      e.preventDefault();
    });
    list.addEventListener('pointermove', function (e) {
      if (!dragEl) return;
      e.preventDefault();
      var after = afterElement(list, dragEl, e.clientY);
      if (after == null) list.appendChild(dragEl);
      else if (after !== dragEl) list.insertBefore(dragEl, after);
    });
    function end() {
      if (!dragEl) return;
      dragEl.classList.remove('pool-dragging');
      dragEl = null;
      syncPool(list.closest('.pool'));
    }
    list.addEventListener('pointerup', end);
    list.addEventListener('pointercancel', end);
  }

  // #711: the searchable picker. The catalogue arrives fully rendered as the `<select>`'s options, so
  // this is a filter over what the browser already has — no endpoint, no second copy of the list.
  // The select stays the control of record (see the template's note): hiding an `<option>` is not
  // something a browser will do reliably, so the matches are rebuilt into a listbox below the box
  // and the select keeps every option, filtered or not. Choosing a match sets `sel.value`, which is
  // what makes the Add button record it as a *known* model rather than a typed id.
  //
  // Ranking mirrors `rankOf()` in share-picker.js and `_share_candidates()` (#241): exact, then
  // prefix, then substring, alphabetical within a rank. It is the difference between a 200-model
  // catalogue where "qwen" puts `qwen3-32b` first and one where it puts whichever the server
  // happened to sort first.
  function rankModel(model, q) {
    // -1 = no match; 0 = the query *is* the id; 1 = the id starts with it; 2 = substring.
    if (!q) return 0;
    var id = model.toLowerCase();
    if (id === q) return 0;
    if (id.indexOf(q) === 0) return 1;
    if (id.indexOf(q) !== -1) return 2;
    return -1;
  }

  function wireModelSearch(pool) {
    var box = pool.querySelector('[data-model-picker]');
    var search = pool.querySelector('input.model-search');
    var sel = pool.querySelector('select.model-add');
    var count = pool.querySelector('[data-model-match-count]');
    if (!box || !search || !sel) return;

    // Read the catalogue once: it is rendered from `available_models` and does not change while the
    // form is open. Values only — the placeholder option carries an empty value and is not a model.
    var catalogue = Array.prototype.map.call(sel.options, function (o) { return o.value; })
      .filter(function (v) { return v !== ''; });
    if (!catalogue.length) return;

    var listEl = document.createElement('ul');
    listEl.className = 'model-matches';
    listEl.id = 'model-match-list';
    listEl.hidden = true;
    search.setAttribute('aria-controls', listEl.id);
    search.setAttribute('aria-expanded', 'false');
    // After the button, so the listbox does not push the controls it filters apart.
    box.appendChild(listEl);
    // The select becomes a mirror rather than a second control once this runs. The class is added
    // here and never by the template, so a page served without the script keeps its dropdown.
    sel.classList.add('is-filtered');

    var shown = [];

    function choose(model) {
      sel.value = model;
      search.value = '';
      close();
      search.focus();
    }
    function close() {
      listEl.hidden = true;
      shown = [];
      search.setAttribute('aria-expanded', 'false');
      search.removeAttribute('aria-activedescendant');
    }
    function render() {
      var q = search.value.trim().toLowerCase();
      listEl.textContent = '';
      shown = catalogue
        .map(function (m) { return { model: m, rank: rankModel(m, q) }; })
        .filter(function (hit) { return hit.rank >= 0; })
        .sort(function (a, b) {
          return a.rank - b.rank || a.model.localeCompare(b.model);
        })
        .map(function (hit) { return hit.model; });

      if (!q) { close(); if (count) count.hidden = true; return; }

      listEl.hidden = false;
      search.setAttribute('aria-expanded', 'true');
      if (count) {
        count.hidden = false;
        count.textContent = shown.length
          ? shown.length + (shown.length === 1 ? ' match' : ' matches')
          : '';
      }
      if (!shown.length) {
        var none = document.createElement('li');
        none.className = 'model-matches-empty';
        // Not an error: the box below the search takes any id, known or not, and says so.
        none.textContent = 'No known model matches that — type the id below to add it anyway.';
        listEl.appendChild(none);
        return;
      }
      shown.forEach(function (m, i) {
        var li = document.createElement('li');
        li.className = 'model-match';
        li.id = 'model-match-' + i;
        li.setAttribute('role', 'option');
        li.setAttribute('aria-selected', 'false');
        var code = document.createElement('code');
        code.textContent = m;
        li.appendChild(code);
        // mousedown, not click: the list closes when the box loses focus, and a click fires after
        // that, so a click handler would never see the event.
        li.addEventListener('mousedown', function (e) {
          e.preventDefault();
          choose(m);
        });
        listEl.appendChild(li);
      });
    }

    search.addEventListener('input', render);
    search.addEventListener('focus', function () { if (search.value.trim()) render(); });
    search.addEventListener('blur', function () {
      // Past the mousedown on a match, so picking one is not cancelled by the blur that precedes it.
      window.setTimeout(function () { if (document.activeElement !== search) close(); }, 120);
    });
    search.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { close(); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        if (!shown.length) return;
        e.preventDefault();
        var at = shown.indexOf(search.getAttribute('data-cursor') || '');
        if (e.key === 'ArrowDown') at = at + 1 >= shown.length ? 0 : at + 1;
        else at = at <= 0 ? shown.length - 1 : at - 1;
        var id = 'model-match-' + at;
        search.setAttribute('data-cursor', shown[at]);
        search.setAttribute('aria-activedescendant', id);
        var node = listEl.querySelector('#' + id);
        if (node) {
          Array.prototype.forEach.call(listEl.children, function (c) {
            c.setAttribute('aria-selected', c === node ? 'true' : 'false');
          });
          node.scrollIntoView({ block: 'nearest' });
        }
        return;
      }
      if (e.key === 'Enter') {
        e.preventDefault();
        var picked = search.getAttribute('data-cursor');
        // Enter takes the highlighted match; with nothing highlighted it takes the best-ranked one,
        // which is the id the operator can see at the top of the list.
        if (picked && shown.indexOf(picked) !== -1) choose(picked);
        else if (shown.length) choose(shown[0]);
        else {
          var typed = search.value.trim();
          if (typed) {
            var custom = pool.querySelector('input.model-add-custom');
            if (custom) { custom.value = typed; custom.focus(); }
          }
        }
        search.removeAttribute('data-cursor');
      }
    });
  }

  // #817: toggle to show/hide unavailable models in the picker.
  // The unavailable models are rendered with class="model-unavailable" and a "(unavailable)" suffix.
  // When the toggle is off, those options are hidden; when on, they're shown.
  function wireUnavailableToggle(pool) {
    var toggle = pool.querySelector('[data-show-unavailable]');
    var sel = pool.querySelector('select.model-add');
    if (!toggle || !sel) return;

    function updateVisibility() {
      var show = toggle.checked;
      var unavailableOptions = sel.querySelectorAll('option.model-unavailable');
      Array.prototype.forEach.call(unavailableOptions, function (opt) {
        opt.hidden = !show;
      });
    }

    toggle.addEventListener('change', updateVisibility);
    // Initialize on load
    updateVisibility();
  }

  document.querySelectorAll('.pool').forEach(function (pool) {
    var list = pool.querySelector('[data-pool-list]');
    if (list) {
      wireMouseDrag(list);
      wireTouchDrag(list);
      // Delegation covers server-rendered rows and JS-added rows alike.
      list.addEventListener('click', function (e) {
        var li = e.target.closest('li[data-model]');
        if (!li) return;
        if (e.target.closest('.pool-remove')) { li.remove(); syncPool(pool); }
        else if (e.target.closest('.pool-move-up')) moveItem(li, -1);
        else if (e.target.closest('.pool-move-down')) moveItem(li, 1);
      });
    }

    var sel = pool.querySelector('select.model-add');
    var custom = pool.querySelector('input.model-add-custom');
    var btn = pool.querySelector('button.btn-add-model');
    if (btn) {
      btn.addEventListener('click', function () {
        if (sel && sel.value) { addModel(pool, sel.value, 'ok'); sel.value = ''; }
        else if (custom && custom.value) { addModel(pool, custom.value, 'unknown'); custom.value = ''; }
      });
    }
    if (custom) {
      custom.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (custom.value) { addModel(pool, custom.value, 'unknown'); custom.value = ''; }
        }
      });
    }
    wireModelSearch(pool);
    wireUnavailableToggle(pool);
    syncPool(pool);
  });
})();
