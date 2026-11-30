// Resize boxes on the modal spectrogram from their edges and corners at any
// zoom. Plotly's shape editing (edits.shapePosition) ignores drags under 8 px
// and will not make a box 10 px wide or less, so a box under about 18 px on
// screen (a 2 s call on a 5-minute page) could not be tightened at all, and a
// press on a box of 10 px or less moved it instead. This takes over presses
// in a box's outer thirds (Plotly's resize zones) or just outside its edges,
// and reports the new size the way Plotly does (shapes[i].x1 ...), so
// bbox_clientside.js records it like any other resize. Only the dragged edges
// are reported. A press in a box's middle third still moves it (Plotly).
//
// The other spectrograms in the modal (modal_range_panels.js) have no shape
// editing of their own, so there this handles both: a press on a box's edges
// resizes it and a press in its middle moves it, as on the main plot. The
// result goes to the box list (bbox_list.js updateBox) as the edges that
// moved, in seconds and Hz, so the rest of the box keeps its values.
//
// A box can reach above or below the band a spectrogram shows (it was drawn
// on a wider one). There it is drawn cut off at the plot's edge. That edge is
// not an edge of the box, so it cannot be dragged; a press on the box away
// from its other edges moves the whole box, hidden part included, on the main
// plot too.
(function () {
  'use strict';

  // Reach beyond a box's edges, in screen pixels.
  const OUTSIDE_PX = 5;
  // Smallest box a resize leaves on screen.
  const MIN_PX = 2;
  // A press that moves less than this is a click, not a resize.
  const CLICK_PX = 1;
  // A box moved on another spectrogram keeps at least this much inside it.
  const KEEP_PX = 8;
  const CURSOR_CLASSES = {
    ew: 'bbox-edge-ew',
    ns: 'bbox-edge-ns',
    nwse: 'bbox-edge-nwse',
    nesw: 'bbox-edge-nesw',
    move: 'bbox-edge-move',
  };
  // Boxes on the main plot (bbox_clientside.js) and on the other spectrograms
  // (modal_range_panels.js), named by their place in the box list.
  const BOX_SHAPE = /^(?:bbox|panel-box)-(\d+)$/;
  const PANEL_GRAPH = '.spectrogram-modal-range-graph';

  let drag = null;

  // The edges of rect (client pixels) a press at (x, y) would take: each side's
  // outer third of the box, or up to OUTSIDE_PX beyond it. Null in the middle
  // third (a move) and away from the box.
  function edgesAt(rect, x, y) {
    if (x < rect.left - OUTSIDE_PX || x > rect.right + OUTSIDE_PX ||
        y < rect.top - OUTSIDE_PX || y > rect.bottom + OUTSIDE_PX) {
      return null;
    }
    const thirdX = (rect.right - rect.left) / 3;
    const thirdY = (rect.bottom - rect.top) / 3;
    const edges = {
      left: x <= rect.left + thirdX,
      right: x >= rect.right - thirdX,
      top: y <= rect.top + thirdY,
      bottom: y >= rect.bottom - thirdY,
    };
    if (edges.left && edges.right) {
      edges.left = Math.abs(x - rect.left) <= Math.abs(x - rect.right);
      edges.right = !edges.left;
    }
    if (edges.top && edges.bottom) {
      edges.top = Math.abs(y - rect.top) <= Math.abs(y - rect.bottom);
      edges.bottom = !edges.top;
    }
    return edges.left || edges.right || edges.top || edges.bottom ? edges : null;
  }

  // How far (x, y) is from the nearest of the given edges of rect.
  function edgeDistance(rect, edges, x, y) {
    const distances = [];
    if (edges.left) distances.push(Math.abs(x - rect.left));
    if (edges.right) distances.push(Math.abs(x - rect.right));
    if (edges.top) distances.push(Math.abs(y - rect.top));
    if (edges.bottom) distances.push(Math.abs(y - rect.bottom));
    return Math.min.apply(null, distances);
  }

  // Of boxes [{ name, rect }], the one whose edge is nearest to the press,
  // with the edges it would take; the smaller box on a tie. Edges outside
  // area (the plot, client pixels) are not offered. A box cut off at the top
  // or bottom of the plot also carries `hit` (the part that shows, which the
  // press is judged on) and `cut` ({ top, bottom }: edges that are the plot's,
  // not the box's, and are not offered either).
  function pickEdge(boxes, x, y, area) {
    let best = null;
    (Array.isArray(boxes) ? boxes : []).forEach(function (box) {
      const shown = box.hit || box.rect;
      const edges = edgesAt(shown, x, y);
      if (!edges) {
        return;
      }
      if (box.cut) {
        edges.top = edges.top && !box.cut.top;
        edges.bottom = edges.bottom && !box.cut.bottom;
      }
      if (area) {
        edges.left = edges.left && shown.left >= area.left - OUTSIDE_PX;
        edges.right = edges.right && shown.right <= area.right + OUTSIDE_PX;
        edges.top = edges.top && shown.top >= area.top - OUTSIDE_PX;
        edges.bottom = edges.bottom && shown.bottom <= area.bottom + OUTSIDE_PX;
      }
      if (!edges.left && !edges.right && !edges.top && !edges.bottom) {
        return;
      }
      const distance = edgeDistance(shown, edges, x, y);
      const size = (shown.right - shown.left) * (shown.bottom - shown.top);
      if (!best || distance < best.distance || (distance === best.distance && size < best.size)) {
        best = { box: box, edges: edges, distance: distance, size: size };
      }
    });
    return best ? { name: best.box.name, rect: best.box.rect, edges: best.edges } : null;
  }

  function cursorFor(edges) {
    if (!edges) {
      return null;
    }
    const horizontal = edges.left || edges.right;
    const vertical = edges.top || edges.bottom;
    if (horizontal && vertical) {
      return (edges.left && edges.top) || (edges.right && edges.bottom) ? 'nwse' : 'nesw';
    }
    return horizontal ? 'ew' : 'ns';
  }

  function clamp(value, low, high) {
    return Math.max(low, Math.min(high, value));
  }

  // The box after moving its edges by (dx, dy) pixels, kept inside bounds
  // (the plot) and at least MIN_PX across.
  function resizeRect(rect, edges, dx, dy, bounds) {
    const next = { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
    if (edges.left) next.left = clamp(rect.left + dx, Math.min(bounds.left, rect.left), rect.right - MIN_PX);
    if (edges.right) next.right = clamp(rect.right + dx, rect.left + MIN_PX, Math.max(bounds.right, rect.right));
    if (edges.top) next.top = clamp(rect.top + dy, Math.min(bounds.top, rect.top), rect.bottom - MIN_PX);
    if (edges.bottom) next.bottom = clamp(rect.bottom + dy, rect.top + MIN_PX, Math.max(bounds.bottom, rect.bottom));
    return next;
  }

  // The box after moving it whole by (dx, dy) pixels. It stays inside the
  // clip (limits.left to limits.right) and keeps KEEP_PX inside the plot
  // (limits.top to limits.bottom), so it can still be reached there; the rest
  // may leave this spectrogram's band.
  function moveRect(rect, dx, dy, limits) {
    const width = rect.right - rect.left;
    const height = rect.bottom - rect.top;
    const keep = Math.min(KEEP_PX, height);
    const lowX = Math.min(limits.left, rect.left);
    const highX = Math.max(limits.right - width, rect.left);
    const lowY = Math.min(limits.top + keep - height, rect.top);
    const highY = Math.max(limits.bottom - keep, rect.top);
    const left = clamp(rect.left + dx, lowX, Math.max(lowX, highX));
    const top = clamp(rect.top + dy, lowY, Math.max(lowY, highY));
    return { left: left, right: left + width, top: top, bottom: top + height };
  }

  // Of boxes [{ name, rect }], the smallest one under (x, y): the box a press
  // there moves.
  function boxAt(boxes, x, y) {
    let best = null;
    (Array.isArray(boxes) ? boxes : []).forEach(function (box) {
      const rect = box.hit || box.rect;
      if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) {
        return;
      }
      const size = (rect.right - rect.left) * (rect.bottom - rect.top);
      if (!best || size < best.size) {
        best = { box: box, size: size };
      }
    });
    return best ? best.box : null;
  }

  // The edges that differ between rect and next (client pixels), in seconds
  // and Hz: what a move or resize on another spectrogram changed. An edge
  // that stayed where it was is left out, so it keeps its value.
  function extentEdges(rect, next, geometry, xToSeconds) {
    const edges = {};
    const seconds = Number(xToSeconds) || 1;
    const forwards = geometry.fromClientX(geometry.area.left) <= geometry.fromClientX(geometry.area.right);
    const upwards = geometry.fromClientY(geometry.area.top) >= geometry.fromClientY(geometry.area.bottom);
    if (next.left !== rect.left) {
      edges[forwards ? 'time_start_sec' : 'time_end_sec'] = geometry.fromClientX(next.left) * seconds;
    }
    if (next.right !== rect.right) {
      edges[forwards ? 'time_end_sec' : 'time_start_sec'] = geometry.fromClientX(next.right) * seconds;
    }
    if (next.top !== rect.top) {
      edges[upwards ? 'freq_max_hz' : 'freq_min_hz'] = geometry.fromClientY(next.top);
    }
    if (next.bottom !== rect.bottom) {
      edges[upwards ? 'freq_min_hz' : 'freq_max_hz'] = geometry.fromClientY(next.bottom);
    }
    return edges;
  }

  // The place in the box list of the box a shape stands for.
  function boxIndexOf(name) {
    const match = BOX_SHAPE.exec(String(name || ''));
    return match ? Number(match[1]) : null;
  }

  // The relayout Plotly would report for the resized shape at position: only
  // the moved edges, in axis units. geometry maps client pixels to axis units.
  function updateFor(position, shape, edges, next, geometry) {
    const update = {};
    const leftKey = geometry.toClientX(shape.x0) <= geometry.toClientX(shape.x1) ? 'x0' : 'x1';
    const rightKey = leftKey === 'x0' ? 'x1' : 'x0';
    const topKey = geometry.toClientY(shape.y0) <= geometry.toClientY(shape.y1) ? 'y0' : 'y1';
    const bottomKey = topKey === 'y0' ? 'y1' : 'y0';
    const key = function (name) { return 'shapes[' + position + '].' + name; };
    if (edges.left) update[key(leftKey)] = geometry.fromClientX(next.left);
    if (edges.right) update[key(rightKey)] = geometry.fromClientX(next.right);
    if (edges.top) update[key(topKey)] = geometry.fromClientY(next.top);
    if (edges.bottom) update[key(bottomKey)] = geometry.fromClientY(next.bottom);
    return update;
  }

  // The relayout Plotly would report for the shape at position after a move
  // by (dx, dy) pixels: its edges as drawn, shifted. Only the axis that moved
  // is reported, so the other one keeps its values exactly.
  function moveUpdateFor(position, shape, dx, dy, geometry) {
    const update = {};
    const key = function (name) { return 'shapes[' + position + '].' + name; };
    if (dx) {
      update[key('x0')] = geometry.fromClientX(geometry.toClientX(shape.x0) + dx);
      update[key('x1')] = geometry.fromClientX(geometry.toClientX(shape.x1) + dx);
    }
    if (dy) {
      update[key('y0')] = geometry.fromClientY(geometry.toClientY(shape.y0) + dy);
      update[key('y1')] = geometry.fromClientY(geometry.toClientY(shape.y1) + dy);
    }
    return update;
  }

  function plotOf(graph) {
    return (graph && graph.querySelector && graph.querySelector('.js-plotly-plot')) || graph;
  }

  function canEdit() {
    return Boolean(window.bboxPanel && typeof window.bboxPanel.canEdit === 'function' && window.bboxPanel.canEdit());
  }

  // Client-pixel <-> axis-unit conversions for a plot, and its area.
  function geometryOf(gd) {
    const full = gd && gd._fullLayout;
    const xa = full && full.xaxis;
    const ya = full && full.yaxis;
    const cover = gd && gd.querySelector && (gd.querySelector('.nsewdrag[data-subplot="xy"]') || gd.querySelector('.nsewdrag'));
    if (!xa || !ya || typeof xa.d2p !== 'function' || typeof ya.d2p !== 'function') {
      return null;
    }
    let area = cover ? cover.getBoundingClientRect() : null;
    if (!area || !(area.width > 0) || !(area.height > 0)) {
      // No drag cover to measure: the plot area from the axes.
      const frame = gd.getBoundingClientRect();
      const left = frame.left + Number(xa._offset);
      const top = frame.top + Number(ya._offset);
      area = { left: left, top: top, right: left + Number(xa._length), bottom: top + Number(ya._length), width: Number(xa._length), height: Number(ya._length) };
    }
    if (!(area.width > 0) || !(area.height > 0)) {
      return null;
    }
    return {
      area: area,
      toClientX: function (value) { return area.left + xa.d2p(value); },
      toClientY: function (value) { return area.top + ya.d2p(value); },
      fromClientX: function (pixel) { return xa.p2d(pixel - area.left); },
      fromClientY: function (pixel) { return ya.p2d(pixel - area.top); },
    };
  }

  // The band of frequencies a plot shows and the factor from its frequency
  // axis to Hz: the main plot (figure meta y_min, y_max, y_to_hz) or another
  // spectrogram (meta freq_min_hz, freq_max_hz, in Hz).
  function bandOf(gd) {
    const meta = (gd.layout && gd.layout.meta) || {};
    const band = isPanel(gd)
      ? { low: Number(meta.freq_min_hz), high: Number(meta.freq_max_hz), toHz: 1 }
      : { low: Number(meta.y_min), high: Number(meta.y_max), toHz: Number(meta.y_to_hz) || 1 };
    return Number.isFinite(band.low) && Number.isFinite(band.high) && band.high > band.low ? band : null;
  }

  // Where a box really ends when the plot cuts it off (`rect` is the box as
  // drawn, `band` from bandOf, `extent` the stored box): { rect, hit, cut }.
  // rect is the whole box in client pixels, hit the part of it inside the
  // plot, and cut says which of top and bottom are the plot's edge.
  function wholeBox(rect, extent, band, geometry) {
    const whole = { rect: rect, hit: rect, cut: { top: false, bottom: false } };
    const hasFreq = extent && (extent.type === 'time_freq_box' || extent.type === 'freq_range');
    const upwards = geometry.fromClientY(geometry.area.top) >= geometry.fromClientY(geometry.area.bottom);
    if (!hasFreq || !band || !upwards) {
      return whole;
    }
    const low = Number(extent.freq_min_hz) / band.toHz;
    const high = Number(extent.freq_max_hz) / band.toHz;
    if (!Number.isFinite(low) || !Number.isFinite(high)) {
      return whole;
    }
    const slack = 1e-9 * (band.high - band.low);
    const cut = { top: high > band.high + slack, bottom: low < band.low - slack };
    if (!cut.top && !cut.bottom) {
      return whole;
    }
    // Far outside when the axis has no place for it (0 Hz on a log axis).
    const far = 1e5;
    const pixel = function (value, fallback) {
      const at = geometry.toClientY(value);
      return Number.isFinite(at) ? at : fallback;
    };
    const top = cut.top ? Math.min(rect.top, pixel(high, geometry.area.top - far)) : rect.top;
    const bottom = cut.bottom ? Math.max(rect.bottom, pixel(low, geometry.area.bottom + far)) : rect.bottom;
    return {
      rect: { left: rect.left, right: rect.right, top: top, bottom: bottom },
      hit: { left: rect.left, right: rect.right, top: Math.max(top, geometry.area.top), bottom: Math.min(bottom, geometry.area.bottom) },
      cut: cut,
    };
  }

  function boxRects(gd, geometry) {
    const shapes = gd.layout && Array.isArray(gd.layout.shapes) ? gd.layout.shapes : [];
    const list = window.bboxPanel;
    const stored = list && typeof list.boxes === 'function' ? list.boxes() : [];
    const band = bandOf(gd);
    const boxes = [];
    shapes.forEach(function (shape) {
      if (!shape || shape.type !== 'rect' || !BOX_SHAPE.test(String(shape.name || ''))) {
        return;
      }
      const xs = [geometry.toClientX(shape.x0), geometry.toClientX(shape.x1)];
      const ys = [geometry.toClientY(shape.y0), geometry.toClientY(shape.y1)];
      if (xs.concat(ys).some(function (value) { return !Number.isFinite(value); })) {
        return;
      }
      const rect = { left: Math.min(xs[0], xs[1]), right: Math.max(xs[0], xs[1]), top: Math.min(ys[0], ys[1]), bottom: Math.max(ys[0], ys[1]) };
      const box = stored[boxIndexOf(shape.name)];
      boxes.push(Object.assign({ name: shape.name }, wholeBox(rect, box && box.annotation_extent, band, geometry)));
    });
    return boxes;
  }

  // The shown × and ✎ handles take their own clicks (bbox_hover_affordances.js).
  function overHandle(gd, x, y) {
    return Array.from(gd.querySelectorAll('.modal-bbox-handle-trace .point.is-visible')).some(function (node) {
      const r = node.getBoundingClientRect();
      return x >= r.left - 3 && x <= r.right + 3 && y >= r.top - 3 && y <= r.bottom + 3;
    });
  }

  function inside(area, x, y) {
    return x >= area.left && x <= area.right && y >= area.top && y <= area.bottom;
  }

  // The box edge a press at the event would resize, if any.
  function targetAt(gd, event) {
    const geometry = geometryOf(gd);
    if (!geometry || !inside(geometry.area, event.clientX, event.clientY) || overHandle(gd, event.clientX, event.clientY)) {
      return null;
    }
    const boxes = boxRects(gd, geometry);
    const hit = pickEdge(boxes, event.clientX, event.clientY, geometry.area);
    if (hit) {
      return Object.assign(hit, { geometry: geometry });
    }
    // The main plot leaves a box's middle to Plotly, which moves it there. A
    // box cut off at the plot's edge is moved here instead, so the hidden
    // part moves with it and Plotly never drags the cut-off edge.
    const box = boxAt(boxes, event.clientX, event.clientY);
    return box && (isPanel(gd) || box.cut.top || box.cut.bottom)
      ? { name: box.name, rect: box.rect, edges: null, move: true, geometry: geometry }
      : null;
  }

  function isPanel(gd) {
    return Boolean(gd && typeof gd.closest === 'function' && gd.closest(PANEL_GRAPH));
  }

  // What a spectrogram other than the main plot shows (view_callbacks.py).
  function panelMeta(gd) {
    const meta = (gd.layout && gd.layout.meta) || {};
    return {
      fmin: Number(meta.freq_min_hz),
      fmax: Number(meta.freq_max_hz),
      xMin: Number(meta.x_min),
      xMax: Number(meta.x_max),
      xToSeconds: Number(meta.x_to_seconds) || 1,
    };
  }

  // Where a box moved on a panel may go: inside the clip, and partly inside the plot.
  function moveLimits(gd, geometry) {
    const meta = panelMeta(gd);
    const area = geometry.area;
    const edges = [meta.xMin, meta.xMax].map(function (value) {
      return Number.isFinite(value) ? geometry.toClientX(value) : NaN;
    });
    const clip = edges.every(Number.isFinite) ? [Math.min(edges[0], edges[1]), Math.max(edges[0], edges[1])] : [area.left, area.right];
    return { left: clip[0], right: clip[1], top: area.top, bottom: area.bottom };
  }

  function setCursor(gd, kind) {
    Object.keys(CURSOR_CLASSES).forEach(function (name) {
      gd.classList.toggle(CURSOR_CLASSES[name], name === kind);
    });
  }

  function shapePaths(gd, position) {
    return Array.from(gd.querySelectorAll('.shapelayer path[data-index="' + position + '"]'));
  }

  function drawRect(paths, rect) {
    paths.forEach(function (path) {
      const svg = path.ownerSVGElement;
      const origin = svg ? svg.getBoundingClientRect() : { left: 0, top: 0 };
      const x0 = rect.left - origin.left;
      const x1 = rect.right - origin.left;
      const y0 = rect.bottom - origin.top;
      const y1 = rect.top - origin.top;
      path.setAttribute('d', 'M' + x0 + ',' + y0 + 'H' + x1 + 'V' + y1 + 'H' + x0 + 'Z');
    });
  }

  function positionOf(gd, name) {
    const shapes = gd.layout && Array.isArray(gd.layout.shapes) ? gd.layout.shapes : [];
    return shapes.findIndex(function (shape) { return shape && shape.name === name; });
  }

  function swallowNextClick() {
    const until = Date.now() + 500;
    window.addEventListener('click', function (event) {
      if (Date.now() <= until) {
        event.stopPropagation();
        event.preventDefault();
      }
    }, { capture: true, once: true });
  }

  function stopDrag() {
    window.removeEventListener('mousemove', onDragMove, true);
    window.removeEventListener('mouseup', onDragEnd, true);
    window.removeEventListener('keydown', onDragKey, true);
    if (drag) {
      drag.gd.classList.remove('bbox-edge-dragging');
      setCursor(drag.gd, null);
    }
    drag = null;
  }

  function onDragMove(event) {
    if (!drag) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (!drag.moved && Math.abs(dx) < CLICK_PX && Math.abs(dy) < CLICK_PX) {
      return;
    }
    drag.moved = true;
    drag.next = drag.move
      ? moveRect(drag.rect, dx, dy, drag.limits)
      : resizeRect(drag.rect, drag.edges, dx, dy, drag.geometry.area);
    drawRect(shapePaths(drag.gd, drag.position), drag.next);
  }

  // A box moved or resized on another spectrogram: send its new extent to the
  // box list, which redraws it on every spectrogram. Nothing sent (not
  // editable any more, or no real change) puts the box back as it was.
  function finishOnPanel(finished) {
    const index = boxIndexOf(finished.name);
    const list = window.bboxPanel;
    const shared = window.bboxGeometry;
    const boxes = list && typeof list.boxes === 'function' ? list.boxes() : [];
    const box = index === null ? null : boxes[index];
    const meta = panelMeta(finished.gd);
    let sent = false;
    if (box && shared && typeof shared.editedExtent === 'function' && typeof list.updateBox === 'function') {
      const extent = shared.editedExtent(
        box.annotation_extent,
        extentEdges(finished.rect, finished.next, finished.geometry, meta.xToSeconds),
        { time: [meta.xMin * meta.xToSeconds, meta.xMax * meta.xToSeconds], freq: [meta.fmin, meta.fmax] }
      );
      sent = Boolean(extent) && list.updateBox(index, extent);
    }
    if (!sent) {
      finished.paths.forEach(function (path, position) {
        path.setAttribute('d', finished.originalPaths[position]);
      });
    }
    // The box list's update redraws the panels; make sure of it either way.
    const panels = window.modalRangePanels;
    if (panels && typeof panels.redraw === 'function') {
      window.setTimeout(panels.redraw, sent ? 400 : 0);
    }
  }

  function onDragEnd(event) {
    if (!drag) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    const finished = drag;
    stopDrag();
    swallowNextClick();
    if (!finished.moved || !finished.next) {
      return;
    }
    if (isPanel(finished.gd)) {
      finishOnPanel(finished);
      return;
    }
    // A redraw while dragging can renumber the shapes; find the box again.
    const position = positionOf(finished.gd, finished.name);
    const shape = position >= 0 ? finished.gd.layout.shapes[position] : null;
    if (!shape || !window.Plotly || typeof window.Plotly.relayout !== 'function') {
      return;
    }
    const update = finished.move
      ? moveUpdateFor(position, shape, finished.next.left - finished.rect.left, finished.next.top - finished.rect.top, finished.geometry)
      : updateFor(position, shape, finished.edges, finished.next, finished.geometry);
    if (!Object.keys(update).length) {
      return;
    }
    Promise.resolve(window.Plotly.relayout(finished.gd, update)).catch(function () {
      // The next redraw shows the box as it is.
    });
  }

  function onDragKey(event) {
    if (!drag || event.key !== 'Escape') {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    drag.paths.forEach(function (path, index) {
      path.setAttribute('d', drag.originalPaths[index]);
    });
    stopDrag();
  }

  function onMouseDown(event) {
    if (drag || event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || !canEdit()) {
      return;
    }
    const gd = plotOf(event.currentTarget);
    const target = targetAt(gd, event);
    if (!target) {
      return;
    }
    // Plotly starts its own drags from mousedown on its layers below.
    event.preventDefault();
    event.stopPropagation();
    const position = positionOf(gd, target.name);
    const paths = shapePaths(gd, position);
    drag = {
      gd: gd,
      name: target.name,
      position: position,
      rect: target.rect,
      edges: target.edges,
      move: Boolean(target.move),
      limits: target.move ? moveLimits(gd, target.geometry) : null,
      geometry: target.geometry,
      startX: event.clientX,
      startY: event.clientY,
      moved: false,
      next: null,
      paths: paths,
      originalPaths: paths.map(function (path) { return path.getAttribute('d'); }),
    };
    gd.classList.add('bbox-edge-dragging');
    setCursor(gd, target.move ? 'move' : cursorFor(target.edges));
    window.addEventListener('mousemove', onDragMove, true);
    window.addEventListener('mouseup', onDragEnd, true);
    window.addEventListener('keydown', onDragKey, true);
  }

  // Show a resize cursor where a press would resize.
  function onHover(event) {
    if (drag || event.buttons) {
      return;
    }
    const gd = plotOf(event.currentTarget);
    const target = canEdit() ? targetAt(gd, event) : null;
    setCursor(gd, target ? (target.move ? 'move' : cursorFor(target.edges)) : null);
  }

  function onLeave(event) {
    if (!drag) {
      setCursor(plotOf(event.currentTarget), null);
    }
  }

  function bindGraph(graph) {
    if (!graph || !graph.dataset || graph.dataset.bboxEdgeResizeBound === 'true') {
      return;
    }
    graph.dataset.bboxEdgeResizeBound = 'true';
    graph.addEventListener('mousedown', onMouseDown, true);
    graph.addEventListener('mousemove', onHover, true);
    graph.addEventListener('mouseleave', onLeave);
  }

  // The main plot, and the other spectrograms, which Dash makes anew with
  // each clip and range change.
  function bind() {
    bindGraph(document.getElementById('modal-image-graph'));
    if (typeof document.querySelectorAll === 'function') {
      Array.prototype.forEach.call(document.querySelectorAll(PANEL_GRAPH), bindGraph);
    }
  }

  if (typeof document !== 'undefined' && document.documentElement && typeof MutationObserver !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', bind, { once: true });
    } else {
      bind();
    }
    // The graph mounts when the modal opens.
    new MutationObserver(bind).observe(document.documentElement, { childList: true, subtree: true });
  }

  window.bboxEdgeResize = {
    // For tests.
    edgesAt: edgesAt,
    pickEdge: pickEdge,
    cursorFor: cursorFor,
    resizeRect: resizeRect,
    moveRect: moveRect,
    boxAt: boxAt,
    extentEdges: extentEdges,
    boxIndexOf: boxIndexOf,
    wholeBox: wholeBox,
    updateFor: updateFor,
    moveUpdateFor: moveUpdateFor,
    OUTSIDE_PX: OUTSIDE_PX,
    MIN_PX: MIN_PX,
  };
}());
