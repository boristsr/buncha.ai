// Live dashboard (#120): poll GET /admin/api/v1/analytics/dashboard and refresh the
// in-flight/queued tiles, the server table's live cells, and the last-hour graph. The SSR
// first paint already renders all of it (graph included) — this script is the enhancement.
// Geometry constants mirror _hour_graph_svg in admin/web.py; keep the two in sync.
(function () {
  var INTERVAL_MS = 5000;
  var W = 600, H = 170, BASE = 152.0, PLOT = 128.0, LAT = 124.0;

  var note = document.getElementById("live-note");
  if (note) {
    note.hidden = false;
  }

  function drawGraph(series) {
    var fig = document.getElementById("hour-graph");
    if (!fig || !series || !series.length) return;
    var n = series.length, slot = W / n, bw = slot * 0.7;
    var peakCount = 0, maxLat = 0;
    series.forEach(function (b) {
      if (b.count > peakCount) peakCount = b.count;
      if (b.avg_latency_ms != null && b.avg_latency_ms > maxLat) maxLat = b.avg_latency_ms;
    });
    var scale = peakCount || 1;
    var out = ['<text class="graph-peak" x="2" y="14">peak ' + peakCount + " req/min</text>"];
    if (maxLat) {
      out.push('<text class="graph-peak graph-peak-latency" x="' + (W / 2) +
        '" y="14" text-anchor="middle">latency \u2264 ' + Math.round(maxLat) + " ms</text>");
    }
    // #640: same label as the server-rendered graph, in plain words instead of an arrow.
    out.push('<text class="graph-axis" x="' + (W - 2) + '" y="14" text-anchor="end">last ' +
      n + " min, ending now</text>");
    series.forEach(function (b, i) {
      var x = i * slot + (slot - bw) / 2;
      var eh = 0;
      if (b.count) {
        var h = b.count / scale * PLOT;
        out.push('<rect class="graph-count" x="' + x.toFixed(1) + '" y="' + (BASE - h).toFixed(1) +
          '" width="' + bw.toFixed(1) + '" height="' + h.toFixed(1) + '" rx="1"/>');
      }
      if (b.errors) {
        eh = b.errors / scale * PLOT;
        out.push('<rect class="graph-error" x="' + x.toFixed(1) + '" y="' + (BASE - eh).toFixed(1) +
          '" width="' + bw.toFixed(1) + '" height="' + eh.toFixed(1) + '" rx="1"/>');
      }
      // #234: a route gap is not a fault. Same slice as the server-side SVG, stacked above the
      // red one, so the live poll and the first paint draw the same minute identically.
      var gaps = b.unsupported || 0;
      if (gaps) {
        var gh = gaps / scale * PLOT;
        out.push('<rect class="graph-gap" x="' + x.toFixed(1) + '" y="' + (BASE - eh - gh).toFixed(1) +
          '" width="' + bw.toFixed(1) + '" height="' + gh.toFixed(1) + '" rx="1"/>');
      }
      // The hover strip for this minute — identical to the server-side SVG's, so a refresh keeps
      // the same hover target and explanation per column. The prose is written twice, as the
      // server-side SVG writes it: `data-tip` is the shared tooltip's source (#219), `title` the
      // same text for a browser that never runs `ui.js`. Wording is the English source text:
      // scripts have no catalog access (the page's declared graph-labels gap covers it).
      var tip = [];
      if (b.minute) tip.push("at " + b.minute);
      tip.push(b.count + (b.count === 1 ? " request" : " requests"));
      if (b.errors) tip.push(b.errors + (b.errors === 1 ? " fault" : " faults"));
      if (gaps) tip.push(gaps + (gaps === 1 ? " unsupported route" : " unsupported routes"));
      if (b.avg_latency_ms != null) tip.push("latency " + Math.round(b.avg_latency_ms) + " ms");
      var tipText = tip.join(", ");
      out.push('<rect class="graph-hover" x="' + (i * slot).toFixed(1) +
        '" y="0" width="' + slot.toFixed(1) + '" height="' + BASE +
        '" data-tip="' + tipText + '" title="' + tipText + '"/>');
    });
    if (maxLat) {
      var pts = [];
      series.forEach(function (b, i) {
        if (b.avg_latency_ms == null) return;
        pts.push((i * slot + slot / 2).toFixed(1) + "," + (BASE - b.avg_latency_ms / maxLat * LAT).toFixed(1));
      });
      if (pts.length > 1) {
        out.push('<polyline class="graph-latency" fill="none" points="' + pts.join(" ") + '"/>');
      } else if (pts.length === 1) {
        var xy = pts[0].split(",");
        out.push('<circle class="graph-latency-dot" cx="' + xy[0] + '" cy="' + xy[1] + '" r="2.5"/>');
      }
    }
    var aria = "Requests per minute, faults, route gaps, and mean latency over the last " + n + " minutes";
    fig.innerHTML = '<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + aria + '">' +
      out.join("") + "</svg>";
  }

  function apply(data) {
    var el = document.getElementById("live-active-total");
    if (el) el.textContent = data.totals.active;
    el = document.getElementById("live-queued-total");
    if (el) el.textContent = data.totals.queued;
    // #270: realtime sockets are not scheduler state, so the two tiles above can read 0 while a key
    // holds several open. The per-key line is what makes the cap's effect readable.
    el = document.getElementById("live-realtime-total");
    if (el) el.textContent = data.totals.realtime == null ? 0 : data.totals.realtime;
    // #763: the viewer's own traffic, which is not the server-scoped figure above. A non-admin's
    // `active` excludes every engine they do not own; this tile is how they see their own load there.
    el = document.getElementById("live-mine-total");
    if (el) el.textContent = data.totals.yours == null ? 0 : data.totals.yours;
    var keys = document.getElementById("live-realtime-keys");
    var keysText = document.getElementById("live-realtime-keys-text");
    if (keys && keysText) {
      keysText.textContent = (data.realtime || [])
        .map(function (r) { return r.key_name + " (" + r.sessions + ")"; })
        .join(", ");
      keys.hidden = !(data.realtime || []).length;
    }
    (data.servers || []).forEach(function (s) {
      // #206: a server merely shared with this viewer carries no live figures. The SSR cell has
      // no id to find, so it keeps the page's own withheld-figure text; if a figure ever arrives
      // as null we leave that text standing rather than painting "null" over it.
      var cell = document.getElementById("live-active-" + s.id);
      if (cell && s.active != null) cell.textContent = s.active;
      cell = document.getElementById("live-queued-" + s.id);
      if (cell && s.queued != null) cell.textContent = s.queued;
      var st = document.getElementById("live-status-" + s.id);
      if (st) {
        // #537: both the word and its tooltip come from the payload, where the same two functions the
        // templates call build them in the page's language. The old code kept its own "unreachable"
        // mapping and its own copy of the sentence, so a translated page went half-English on the
        // first refresh — a screenshot taken before the poll would never have shown it.
        st.textContent = s.status_label;
        st.className = "status status-" + s.status;
        if (s.status_note) {
          st.setAttribute("title", s.status_note);
        } else {
          st.removeAttribute("title");
        }
      }
      // #348: the second badge beside it — the thing that says this engine is out of rotation,
      // because #245 settled that a disable leaves `status` untouched and a machine whose agent is
      // still connected reads `online` forever otherwise. The label and the tooltip arrive in the
      // payload as the same two sentences the Servers card renders (admin/engine_policy), so the
      // refresh cannot invent a third wording for the same row (#204). The span is rendered by the
      // SSR page and only hidden while the server is enabled, which is what lets a machine that
      // leaves rotation during a visit be said out loud without a reload.
      var badge = document.getElementById("live-enabled-" + s.id);
      if (badge) {
        if (s.enabled) {
          // Emptied as well as hidden: a stale label parked on a hidden element is a word the page
          // would still be holding about a machine that is back in rotation.
          badge.textContent = "";
          badge.removeAttribute("title");
          badge.hidden = true;
        } else {
          // No fallback word here on purpose: `"disabled"` was a second English copy of a badge the
          // catalog answers. A disabled row's payload always carries `disable_label` (#348), and a
          // row that arrived without one is a payload bug, not a wording choice.
          badge.textContent = s.disable_label;
          if (s.disable_note) badge.setAttribute("title", s.disable_note);
          badge.hidden = false;
        }
      }
    });
    drawGraph(data.series);
  }

  function tick() {
    if (document.hidden) return;  // do not poll a background tab
    fetch("/admin/api/v1/analytics/dashboard", { credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) throw new Error("status " + r.status);
        return r.json();
      })
      .then(apply)
      .catch(function () { /* keep the last snapshot; the next tick retries */ });
  }

  setInterval(tick, INTERVAL_MS);
})();
