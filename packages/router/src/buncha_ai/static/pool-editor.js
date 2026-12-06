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
    syncPool(pool);
  });
})();
