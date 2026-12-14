// Sharing hours (#693): show a server's sharing schedule in the viewer's clock, and send it back so the
// router can store UTC.
//
// The ruling (24662 ¶1) is "the UI should expose the local time to everyone, but the server should work in
// UTC. So an owner sets in their own time, but then the server converts to UTC to store it. When rendered,
// its back to local time for the viewer." The server therefore renders **UTC** — the stored value, the same
// one the admission door reads — and this file rewrites it into the browser's zone. A browser that runs no
// JavaScript keeps the UTC form, which is correct on its own terms: it submits UTC times and no zone, and
// UTC with no zone is what they mean. This is the same shape as `base.js`'s timestamp rewriting (#40), and
// the same reason: the page must not need this script to be truthful.
//
// The arithmetic is deliberately mirrored from `share_windows._shift_window`, and the mirror is exact
// because both sides take the offset **now**: the browser uses `Date.prototype.getTimezoneOffset()` for the
// instant the form is open, and the server uses `ZoneInfo(name).utcoffset(now)`. A recurring weekly window
// has no date attached to it, so there is no instant whose DST rule could be looked up other than the
// present, and picking anything else (the next Monday, say) would make a save and a render disagree about
// the same window. The consequence — a saved window is a fixed UTC interval, so it moves on a wall clock
// across a DST change — is the ruling's, and it is written in `share_windows`'s module docstring.
//
// Days move with the times. "22:00–02:00 UTC on Tuesday" is "08:00–12:00 on Wednesday" in UTC+10, and a
// builder that re-labelled the hours but left Tuesday ticked would show a window that shares a day nobody
// meant. A row's length never changes, so only the day its first minute falls on can move.
(function () {
  "use strict";

  var MINUTES_IN_DAY = 1440;
  var LOCAL_NAME = "share_window_tz";
  var LOCAL_OFFSET = "share_window_offset";

  function mod(value, m) {
    return ((value % m) + m) % m;
  }

  function hhmm(minutes) {
    return String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0");
  }

  function parseHHMM(text) {
    var parts = String(text || "").split(":");
    if (parts.length !== 2) return null;
    var mins = (parseInt(parts[0], 10) || 0) * 60 + (parseInt(parts[1], 10) || 0);
    return isNaN(mins) ? null : mins;
  }

  // One row: UTC in the inputs, local out, with the day ticks moved by the same number of days.
  function localizeRow(row, offset) {
    var days = Array.prototype.slice.call(row.querySelectorAll('input[type="checkbox"][name="share_window_day"]'));
    var starts = row.querySelectorAll('input[type="time"][name="share_window_start"]');
    var ends = row.querySelectorAll('input[type="time"][name="share_window_end"]');
    if (!starts.length || !ends.length) return;
    var utcStart = parseHHMM(starts[0].getAttribute("data-hours-utc"));
    var utcEnd = parseHHMM(ends[0].getAttribute("data-hours-utc"));
    if (utcStart === null || utcEnd === null) return; // the spare row: nothing to show

    var localStart = utcStart - offset;
    var dayShift = Math.floor(localStart / MINUTES_IN_DAY);
    var checked = {};
    days.forEach(function (box) {
      var parts = box.value.split(":");
      var day = parseInt(parts[1], 10);
      if (box.checked && !isNaN(day)) checked[mod(day + dayShift, 7)] = true;
      box.checked = false;
    });
    days.forEach(function (box) {
      var day = parseInt(box.value.split(":")[1], 10);
      if (checked[day]) box.checked = true;
    });
    starts[0].value = hhmm(mod(localStart, MINUTES_IN_DAY));
    ends[0].value = hhmm(mod(utcEnd - offset, MINUTES_IN_DAY));
  }

  function localize(block) {
    if (block.hasAttribute("data-hours-local")) return;
    var offset = new Date().getTimezoneOffset();
    if (offset === 0) {
      // The browser is already on UTC: the rendered form is the right one, and the only change worth
      // making is the sentence that says so.
      noteSwitch(block, true);
      return;
    }
    block.setAttribute("data-hours-local", "1");
    block.querySelectorAll("[data-hour-row]").forEach(function (row) { localizeRow(row, offset); });
    noteSwitch(block, true);
  }

  // Two sentences are rendered, because both have to be in a catalog: the UTC one the server wrote, and the
  // local one this script earns the right to say. Which is on screen is a `hidden` toggle, so no prose is
  // assembled in JavaScript (#281's reason for no inline scripts, carried onto text).
  function noteSwitch(block, localized) {
    var utcNote = block.querySelector("[data-hours-note-utc]");
    var localNote = block.querySelector("[data-hours-note-local]");
    if (utcNote) utcNote.hidden = localized;
    if (localNote) localNote.hidden = !localized;
  }

  // Send the clock the times were typed in. The zone name is what the server prefers; the numeric offset is
  // the fallback for a name this router's tz database does not know, and without it an unknown name means
  // the wall-clock times are stored as UTC and the owner's hours slide by the difference.
  function stampClock(form) {
    var block = form.querySelector("[data-share-hours]");
    if (!block) return;
    var existingTz = form.querySelector('input[type="hidden"][name="' + LOCAL_NAME + '"]');
    if (!existingTz) {
      existingTz = document.createElement("input");
      existingTz.type = "hidden";
      existingTz.name = LOCAL_NAME;
      form.appendChild(existingTz);
    }
    var existingOffset = form.querySelector('input[type="hidden"][name="' + LOCAL_OFFSET + '"]');
    if (!existingOffset) {
      existingOffset = document.createElement("input");
      existingOffset.type = "hidden";
      existingOffset.name = LOCAL_OFFSET;
      form.appendChild(existingOffset);
    }
    var zone = "";
    try {
      zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
    } catch (e) {
      zone = ""; // no Intl (or a browser that hides it): the numeric offset still says what this clock is
    }
    existingTz.value = zone;
    existingOffset.value = String(-new Date().getTimezoneOffset());
  }

  // The row number lives in the day tick's value, because the two time lists are positional and this form's
  // field names are bound server-side. So appending a row means renumbering them all: cheap, and it keeps
  // the numbering whatever order the rows end up in.
  function renumber(block) {
    var rows = block.querySelectorAll("[data-hour-row]");
    Array.prototype.forEach.call(rows, function (row, index) {
      row.querySelectorAll('input[type="checkbox"][name="share_window_day"]').forEach(function (box) {
        box.value = index + ":" + box.value.split(":")[1];
      });
    });
  }

  function addRow(block) {
    var rows = block.querySelectorAll("[data-hour-row]");
    if (!rows.length) return;
    var fresh = rows[rows.length - 1].cloneNode(true);
    fresh.querySelectorAll('input[type="checkbox"]').forEach(function (box) { box.checked = false; });
    fresh.querySelectorAll('input[type="time"]').forEach(function (box) {
      box.value = "";
      box.setAttribute("data-hours-utc", "");
    });
    block.querySelector("[data-hours-rows]").appendChild(fresh);
    renumber(block);
  }

  function init(block) {
    if (block.hasAttribute("data-hours-ready")) return;
    block.setAttribute("data-hours-ready", "1");
    var form = block.closest("form");
    var add = block.querySelector("[data-hours-add]");
    if (add) add.addEventListener("click", function () { addRow(block); });
    if (form) form.addEventListener("submit", function () { stampClock(form); });
    localize(block);
  }

  function run() {
    document.querySelectorAll("[data-share-hours]").forEach(init);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run);
  else run();
})();
