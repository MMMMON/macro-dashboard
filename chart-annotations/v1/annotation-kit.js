/*
 * ChartAnnotations v1 (rebuilt 2026-12-16)
 *
 * The original annotation-kit files were lost during the single-domain
 * consolidation; every board page still references
 * /chart-annotations/v1/annotation-kit.{css,js} and registers charts via
 * window.ChartAnnotations.registerChart({ id, root, adapter }). This rebuild
 * implements that contract: per-chart drawing toolbar (freehand / straight
 * line / eraser / clear / exit), drawings anchored to data coordinates via
 * the adapter (so they follow zoom, pan and resize), persisted per chart id
 * in localStorage. Nothing is uploaded.
 */
(function () {
  "use strict";
  if (window.ChartAnnotations) return;

  var instances = new Map();
  var STORAGE_PREFIX = "chart-annotations:v1:";
  var COLOR = "#d97706";
  var WIDTH = 2.25;
  var MAX_DRAWINGS = 200;
  var MAX_POINTS = 2000;

  function loadDrawings(id) {
    try {
      var raw = localStorage.getItem(STORAGE_PREFIX + id);
      var parsed = raw ? JSON.parse(raw) : [];
      if (!Array.isArray(parsed)) return [];
      return parsed.filter(function (d) {
        return d && (d.type === "free" || d.type === "line") &&
          Array.isArray(d.points) && d.points.length >= 1 &&
          d.points.every(function (p) { return p && p.time != null && Number.isFinite(Number(p.value)); });
      });
    } catch (e) { return []; }
  }

  function saveDrawings(id, drawings) {
    try {
      if (drawings.length) localStorage.setItem(STORAGE_PREFIX + id, JSON.stringify(drawings.slice(-MAX_DRAWINGS)));
      else localStorage.removeItem(STORAGE_PREFIX + id);
    } catch (e) { /* quota / private mode: drawing still works for the session */ }
  }

  function distToSegment(p, a, b) {
    var dx = b.x - a.x, dy = b.y - a.y;
    var len2 = dx * dx + dy * dy;
    var t = len2 ? Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / len2)) : 0;
    var x = a.x + t * dx, y = a.y + t * dy;
    return Math.hypot(p.x - x, p.y - y);
  }

  function registerChart(config) {
    if (!config || !config.root || !config.adapter) return { render: function () {}, destroy: function () {} };
    var id = String(config.id || "chart");
    var existing = instances.get(id);
    if (existing) {
      if (existing._root === config.root) { existing.render(); return existing; }
      existing.destroy();
    }

    var root = config.root;
    var adapter = config.adapter;
    var drawings = loadDrawings(id);
    var open = false;
    var mode = null; // "free" | "line" | "erase" | null
    var draft = null; // { type, seriesId, points:[data], screen:[{x,y}] }
    var erasing = false;
    var destroyed = false;
    var raf = 0;

    var layer = document.createElement("div");
    layer.className = "ca-root";
    layer.setAttribute("data-chart-annotations", id);
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "ca-svg");
    svg.setAttribute("aria-hidden", "true");
    var toolbar = document.createElement("div");
    toolbar.className = "ca-toolbar";
    toolbar.innerHTML =
      '<button type="button" class="ca-btn ca-toggle" title="在图上画线（保存在本机浏览器）">✎ 画线</button>' +
      '<span class="ca-tools" hidden>' +
      '<button type="button" class="ca-btn" data-tool="free">画笔</button>' +
      '<button type="button" class="ca-btn" data-tool="line">直线</button>' +
      '<button type="button" class="ca-btn" data-tool="erase">橡皮</button>' +
      '<button type="button" class="ca-btn" data-tool="clear">清除</button>' +
      '<button type="button" class="ca-btn" data-tool="exit">退出</button>' +
      "</span>";
    layer.append(svg, toolbar);

    var toggleBtn = toolbar.querySelector(".ca-toggle");
    var toolsEl = toolbar.querySelector(".ca-tools");
    var toolBtns = Array.prototype.slice.call(toolbar.querySelectorAll("[data-tool]"));

    function ensureLayer() {
      if (destroyed) return;
      try {
        if (getComputedStyle(root).position === "static") root.style.position = "relative";
      } catch (e) { /* ignore */ }
      if (layer.parentNode !== root) root.appendChild(layer);
    }

    function seriesList() {
      try {
        var list = adapter.getSeries ? adapter.getSeries() : [];
        return Array.isArray(list) ? list : [];
      } catch (e) { return []; }
    }

    function toScreen(point, seriesId) {
      var candidates = [seriesId];
      var list = seriesList();
      if (list.length && list[0].id !== seriesId) candidates.push(list[0].id);
      for (var i = 0; i < candidates.length; i++) {
        try {
          var p = adapter.dataToScreen(point, candidates[i]);
          if (p && Number.isFinite(p.x) && Number.isFinite(p.y)) return p;
        } catch (e) { /* try next */ }
      }
      return null;
    }

    function screenPoints(drawing) {
      var pts = [];
      for (var i = 0; i < drawing.points.length; i++) {
        var p = toScreen(drawing.points[i], drawing.seriesId);
        if (p) pts.push(p);
      }
      return pts;
    }

    function drawPolyline(pts, dashed) {
      if (!pts.length) return;
      if (pts.length === 1) {
        var c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        c.setAttribute("cx", pts[0].x); c.setAttribute("cy", pts[0].y);
        c.setAttribute("r", WIDTH); c.setAttribute("fill", COLOR);
        svg.appendChild(c);
        return;
      }
      var line = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
      line.setAttribute("points", pts.map(function (p) { return p.x.toFixed(1) + "," + p.y.toFixed(1); }).join(" "));
      line.setAttribute("fill", "none");
      line.setAttribute("stroke", COLOR);
      line.setAttribute("stroke-width", WIDTH);
      line.setAttribute("stroke-linecap", "round");
      line.setAttribute("stroke-linejoin", "round");
      if (dashed) line.setAttribute("stroke-dasharray", "5 4");
      svg.appendChild(line);
    }

    function render() {
      if (destroyed) return;
      ensureLayer();
      var w = root.clientWidth || 0, h = root.clientHeight || 0;
      svg.setAttribute("viewBox", "0 0 " + Math.max(1, w) + " " + Math.max(1, h));
      svg.setAttribute("width", w); svg.setAttribute("height", h);
      while (svg.firstChild) svg.removeChild(svg.firstChild);
      drawings.forEach(function (d) { drawPolyline(screenPoints(d), false); });
      if (draft) drawPolyline(draft.screen, draft.type === "line");
    }

    function scheduleRender() {
      if (raf) return;
      raf = requestAnimationFrame(function () { raf = 0; render(); });
    }

    function syncUi() {
      toolsEl.hidden = !open;
      toggleBtn.hidden = open;
      layer.classList.toggle("ca-active", !!mode);
      toolBtns.forEach(function (btn) {
        btn.classList.toggle("ca-on", btn.dataset.tool === mode);
      });
    }

    function setMode(next) {
      mode = next;
      draft = null;
      syncUi();
      render();
    }

    function close() {
      open = false;
      setMode(null);
    }

    toolbar.addEventListener("pointerdown", function (e) { e.stopPropagation(); });
    toolbar.addEventListener("click", function (e) {
      var btn = e.target.closest("button");
      if (!btn) return;
      e.stopPropagation();
      if (btn === toggleBtn) { open = true; setMode("free"); return; }
      var tool = btn.dataset.tool;
      if (tool === "clear") {
        drawings = [];
        saveDrawings(id, drawings);
        render();
      } else if (tool === "exit") {
        close();
      } else {
        setMode(tool);
      }
    });

    function pointerPos(e) {
      var rect = root.getBoundingClientRect();
      return { x: e.clientX - rect.left, y: e.clientY - rect.top };
    }

    // Anchor a new stroke to the series whose rendered points are nearest to
    // where the user starts drawing, so dual-axis charts keep the line glued
    // to the right scale. Falls back to the first series.
    function chooseSeries(pos) {
      var list = seriesList();
      if (!list.length) return null;
      if (list.length === 1 || !adapter.getPoints) return list[0].id;
      var best = list[0].id, bestDist = Infinity;
      list.forEach(function (s) {
        var pts;
        try { pts = adapter.getPoints(s.id) || []; } catch (e) { pts = []; }
        var stride = Math.max(1, Math.ceil(pts.length / 300));
        var prev = null;
        for (var i = 0; i < pts.length; i += stride) {
          var p = null;
          try { p = adapter.dataToScreen(pts[i], s.id); } catch (e) { p = null; }
          if (!p || !Number.isFinite(p.x) || !Number.isFinite(p.y)) { prev = null; continue; }
          var d = prev ? distToSegment(pos, prev, p) : Math.hypot(p.x - pos.x, p.y - pos.y);
          if (d < bestDist) { bestDist = d; best = s.id; }
          prev = p;
        }
      });
      return best;
    }

    function toData(pos, seriesId) {
      try {
        var p = adapter.screenToData(pos, seriesId);
        if (!p || p.time == null || !Number.isFinite(Number(p.value))) return null;
        return { time: p.time, value: Number(p.value) };
      } catch (e) { return null; }
    }

    function eraseAt(pos) {
      var hit = -1, best = 12; // px tolerance
      drawings.forEach(function (d, index) {
        var pts = screenPoints(d);
        for (var i = 0; i < pts.length; i++) {
          var dist = pts.length === 1
            ? Math.hypot(pos.x - pts[0].x, pos.y - pts[0].y)
            : (i < pts.length - 1 ? distToSegment(pos, pts[i], pts[i + 1]) : Infinity);
          if (dist < best) { best = dist; hit = index; }
        }
      });
      if (hit >= 0) {
        drawings.splice(hit, 1);
        saveDrawings(id, drawings);
        render();
      }
    }

    layer.addEventListener("pointerdown", function (e) {
      if (!mode || e.button > 0) return;
      e.preventDefault();
      e.stopPropagation();
      try { layer.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      var pos = pointerPos(e);
      if (mode === "erase") { erasing = true; eraseAt(pos); return; }
      var seriesId = chooseSeries(pos);
      var data = toData(pos, seriesId);
      if (!data) return;
      draft = { type: mode, seriesId: seriesId, points: [data], screen: [pos] };
      render();
    });

    layer.addEventListener("pointermove", function (e) {
      if (!mode) return;
      var pos = pointerPos(e);
      if (mode === "erase") { if (erasing) eraseAt(pos); return; }
      if (!draft) return;
      e.preventDefault();
      if (draft.type === "line") {
        var data = toData(pos, draft.seriesId);
        if (!data) return;
        draft.points = [draft.points[0], data];
        draft.screen = [draft.screen[0], pos];
      } else {
        var last = draft.screen[draft.screen.length - 1];
        if (Math.hypot(pos.x - last.x, pos.y - last.y) < 2) return;
        if (draft.points.length >= MAX_POINTS) return;
        var d = toData(pos, draft.seriesId);
        if (!d) return;
        draft.points.push(d);
        draft.screen.push(pos);
      }
      render();
    });

    function finishStroke() {
      erasing = false;
      if (!draft) return;
      var done = draft;
      draft = null;
      if (done.type === "line" && done.points.length < 2) { render(); return; }
      drawings.push({ type: done.type, seriesId: done.seriesId, points: done.points });
      if (drawings.length > MAX_DRAWINGS) drawings = drawings.slice(-MAX_DRAWINGS);
      saveDrawings(id, drawings);
      render();
    }
    layer.addEventListener("pointerup", finishStroke);
    layer.addEventListener("pointercancel", finishStroke);

    function onKeydown(e) {
      if (open && e.key === "Escape") close();
    }
    document.addEventListener("keydown", onKeydown);

    var unsubscribe = null;
    try {
      if (adapter.subscribeGeometryChange) unsubscribe = adapter.subscribeGeometryChange(scheduleRender);
    } catch (e) { unsubscribe = null; }
    var resizeObserver = null;
    if (typeof ResizeObserver !== "undefined") {
      resizeObserver = new ResizeObserver(scheduleRender);
      try { resizeObserver.observe(root); } catch (e) { resizeObserver = null; }
    }

    var instance = {
      _root: root,
      render: render,
      destroy: function () {
        destroyed = true;
        document.removeEventListener("keydown", onKeydown);
        if (typeof unsubscribe === "function") { try { unsubscribe(); } catch (e) { /* ignore */ } }
        if (resizeObserver) resizeObserver.disconnect();
        if (layer.parentNode) layer.parentNode.removeChild(layer);
        if (instances.get(id) === instance) instances.delete(id);
      },
    };
    instances.set(id, instance);
    ensureLayer();
    syncUi();
    render();
    return instance;
  }

  window.ChartAnnotations = {
    version: "1.0.0-rebuilt",
    registerChart: registerChart,
    _instances: instances,
  };
})();
