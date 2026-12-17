/* The Economics tab's hashrate chart: crosshair and readout over the SVG
   the server drew (templates/partials/economics_chart.html).

   The chart is whole without this script; it adds the reading of one point
   at a time. A pointer reads the point nearest it in time, and a key reads
   from the newest point back (Left, Right, Home, End; Escape stops). Each
   point comes with its place, its values and its time as the axis writes
   it, so the readout never formats a time and always agrees with the axis.

   The mining section is swapped whole by its 60 s poll and by each range
   pick. A reading being taken when that happens is shown again on the new
   chart at the point nearest the same time, and focus stays on the chart:
   htmx puts it back by the chart's id, and this does it if htmx did not. */
(function () {
  var UNITS = ["H/s", "KH/s", "MH/s", "GH/s", "TH/s", "PH/s", "EH/s"];
  var HINT_POINTER = "Point at the chart, or focus it and use the arrow keys, to read a value";
  var HINT_TOUCH = "Touch the chart to read a value";
  // A point's row: [x, y, at, hs, device hs, device y, time label].
  var X = 0, Y = 1, AT = 2, HS = 3, WORKER_HS = 4, WORKER_Y = 5, LABEL = 6;
  // What each chart (by its element's id) is reading: {at, by}, by being
  // "pointer", "touch" or "key". It outlives the element a swap replaces.
  var readings = {};
  // The chart that had focus when a swap began, to give it back after.
  var focusedId = null;

  function finePointer() {
    return !!window.matchMedia && window.matchMedia("(hover: hover) and (pointer: fine)").matches;
  }

  function isNumber(value) {
    return typeof value === "number" && isFinite(value);
  }

  function parsePoints(text) {
    var rows;
    try {
      rows = JSON.parse(text || "[]");
    } catch (error) {
      return [];
    }
    if (!Array.isArray(rows)) return [];
    return rows.filter(function (row) {
      return Array.isArray(row) && isNumber(row[X]) && isNumber(row[Y]) && isNumber(row[AT]) && isNumber(row[HS]);
    });
  }

  // The SVG's own box (its viewBox), which the points' x and y are in.
  function box(svg) {
    var parts = ((svg && svg.getAttribute("viewBox")) || "").split(/[\s,]+/).map(Number);
    var ok = parts.length === 4 && parts[2] > 0 && parts[3] > 0;
    return { width: ok ? parts[2] : 640, height: ok ? parts[3] : 164 };
  }

  // A value in the chart's unit, as the server rounds them: whole H/s, else
  // two decimals.
  function format(chart, hs) {
    if (chart.unit <= 0) return Math.round(hs) + " H/s";
    return (hs / Math.pow(1000, chart.unit)).toFixed(2) + " " + UNITS[chart.unit];
  }

  function readoutText(chart, point) {
    var text = format(chart, point[HS]) + " · " + (point[LABEL] || "");
    if (!chart.worker) return text;
    var own = isNumber(point[WORKER_HS]) ? format(chart, point[WORKER_HS]) : "no reading";
    return text + " · " + chart.worker + ": " + own;
  }

  // `quiet` text is shown and not spoken: the hint (the chart's own label
  // says how to read it, and a poll would repeat it every minute) and a
  // reading put back after a swap.
  function write(chart, text, quiet, hint) {
    var readout = chart.readout;
    if (!readout) return;
    if (!quiet) {
      readout.textContent = text;
      return;
    }
    var span = document.createElement("span");
    span.setAttribute("aria-hidden", "true");
    if (hint) span.className = "econ-chart-hint";
    span.textContent = text;
    readout.textContent = "";
    readout.appendChild(span);
  }

  function place(chart, dot, x, y) {
    if (!dot || !dot.style) return;
    dot.style.left = (x / chart.width) * 100 + "%";
    dot.style.top = (y / chart.height) * 100 + "%";
  }

  function show(chart, index, by, quiet) {
    var point = chart.points[index];
    if (!point) return;
    var same = index === chart.index;
    chart.index = index;
    readings[chart.el.id] = { at: point[AT], by: by };
    if (same && !quiet) return; // the pointer moved within the same point
    chart.el.classList.add("is-reading");
    if (chart.cross) {
      chart.cross.setAttribute("x1", point[X]);
      chart.cross.setAttribute("x2", point[X]);
    }
    place(chart, chart.dot, point[X], point[Y]);
    if (chart.workerDot) {
      var read = isNumber(point[WORKER_Y]);
      chart.workerDot.hidden = !read;
      if (read) place(chart, chart.workerDot, point[X], point[WORKER_Y]);
    }
    write(chart, readoutText(chart, point), quiet, false);
  }

  function clear(chart) {
    chart.index = -1;
    delete readings[chart.el.id];
    chart.el.classList.remove("is-reading");
    write(chart, finePointer() ? HINT_POINTER : HINT_TOUCH, true, true);
  }

  function nearest(points, column, value) {
    var best = -1;
    var gap = Infinity;
    for (var i = 0; i < points.length; i += 1) {
      var d = Math.abs(points[i][column] - value);
      if (d < gap) {
        gap = d;
        best = i;
      }
    }
    return best;
  }

  function onPointer(chart, event) {
    if (!chart.points.length) return;
    var rect = (chart.svg || chart.el).getBoundingClientRect();
    if (!rect || !(rect.width > 0) || !isNumber(event.clientX)) return;
    var x = ((event.clientX - rect.left) / rect.width) * chart.width;
    show(chart, nearest(chart.points, X, x), event.pointerType === "touch" ? "touch" : "pointer", false);
  }

  // A mouse leaving takes its reading with it; a touch keeps its reading
  // until the next touch elsewhere, and a key's until Escape. A chart a
  // swap took out is not left: the new one shows the reading.
  function onLeave(chart) {
    var reading = readings[chart.el.id];
    if (chart.el.isConnected === false || !reading || reading.by !== "pointer") return;
    clear(chart);
  }

  function onKey(chart, event) {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    var last = chart.points.length - 1;
    var at = chart.index;
    var next;
    if (last < 0) return;
    switch (event.key) {
      case "ArrowLeft": next = at < 0 ? last : Math.max(0, at - 1); break;
      case "ArrowRight": next = at < 0 ? last : Math.min(last, at + 1); break;
      case "Home": next = 0; break;
      case "End": next = last; break;
      case "Escape":
        if (at < 0) return; // nothing to stop: Escape is someone else's
        event.preventDefault();
        clear(chart);
        return;
      default: return;
    }
    event.preventDefault();
    show(chart, next, "key", false);
  }

  // Tabbing on to something else ends a reading taken with keys. A swap
  // that takes the chart out moves focus nowhere (relatedTarget null).
  function onFocusOut(chart, event) {
    var reading = readings[chart.el.id];
    var to = event.relatedTarget;
    if (!reading || reading.by !== "key" || !to || (chart.el.contains && chart.el.contains(to))) return;
    clear(chart);
  }

  function wire(el) {
    if (!el || el.econChart) return; // wired already: one set of handlers
    var svg = el.querySelector("svg");
    var size = box(svg);
    var chart = {
      el: el,
      svg: svg,
      width: size.width,
      height: size.height,
      points: parsePoints(el.getAttribute("data-points")),
      unit: UNITS.indexOf(el.getAttribute("data-unit") || ""),
      worker: el.getAttribute("data-worker") || "",
      readout: el.id ? document.getElementById(el.id + "-readout") : null,
      cross: el.querySelector("[data-econ-cross]"),
      dot: el.querySelector('[data-econ-dot="total"]'),
      workerDot: el.querySelector('[data-econ-dot="worker"]'),
      index: -1,
    };
    el.econChart = chart;
    el.addEventListener("pointermove", function (event) { onPointer(chart, event); });
    el.addEventListener("pointerdown", function (event) { onPointer(chart, event); });
    el.addEventListener("pointerleave", function () { onLeave(chart); });
    el.addEventListener("keydown", function (event) { onKey(chart, event); });
    el.addEventListener("focusout", function (event) { onFocusOut(chart, event); });

    var kept = el.id ? readings[el.id] : null;
    if (kept && chart.points.length) show(chart, nearest(chart.points, AT, kept.at), kept.by, true);
    else clear(chart);

    if (focusedId && focusedId === el.id) {
      var active = document.activeElement;
      if (!active || active === document.body) el.focus({ preventScroll: true });
    }
  }

  function wireAll() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-econ-chart]"), wire);
    focusedId = null;
    // A chart that went (its source removed, or nothing left to draw) takes
    // its reading with it, so a chart that comes back later starts afresh.
    Object.keys(readings).forEach(function (id) {
      if (!document.getElementById(id)) delete readings[id];
    });
  }

  // A touch (or a click) anywhere but on a chart ends that chart's reading.
  document.addEventListener("pointerdown", function (event) {
    Array.prototype.forEach.call(document.querySelectorAll("[data-econ-chart]"), function (el) {
      var chart = el.econChart;
      if (!chart || chart.index < 0 || (el.contains && el.contains(event.target))) return;
      clear(chart);
    });
  });

  document.addEventListener("htmx:beforeSwap", function () {
    var active = document.activeElement;
    focusedId = active && active.hasAttribute && active.hasAttribute("data-econ-chart") ? active.id || null : null;
  });

  document.addEventListener("htmx:afterSettle", wireAll);
  document.addEventListener("DOMContentLoaded", wireAll);
  if (document.readyState && document.readyState !== "loading") wireAll();
})();
