const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

function load() {
  // No document: the script only exposes its geometry for these tests.
  const sandbox = { window: {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../app/assets/bbox_edge_resize.js'), 'utf8'), sandbox);
  return sandbox.window.bboxEdgeResize;
}

const plain = value => (value ? JSON.parse(JSON.stringify(value)) : value);
const edges = (list) => ({ left: list.includes('left'), right: list.includes('right'), top: list.includes('top'), bottom: list.includes('bottom') });

test('a press in a box\'s outer thirds or just outside an edge takes that edge; the middle is left to Plotly', () => {
  const { edgesAt } = load();
  const box = { left: 100, right: 190, top: 50, bottom: 110 };
  assert.deepEqual(plain(edgesAt(box, 101, 80)), edges(['left']));
  assert.deepEqual(plain(edgesAt(box, 189, 80)), edges(['right']));
  assert.deepEqual(plain(edgesAt(box, 145, 51)), edges(['top']));
  assert.deepEqual(plain(edgesAt(box, 145, 109)), edges(['bottom']));
  assert.deepEqual(plain(edgesAt(box, 101, 51)), edges(['left', 'top']));
  assert.deepEqual(plain(edgesAt(box, 96, 80)), edges(['left']), '4 px outside');
  assert.equal(edgesAt(box, 145, 80), null, 'middle third moves the box');
  assert.equal(edgesAt(box, 94, 80), null, '6 px outside is the plot');
});

test('a box a few pixels wide can still be taken by either edge', () => {
  // A 2.3 s call on a 300 s page is about 7 px wide.
  const { edgesAt } = load();
  const narrow = { left: 100, right: 106, top: 50, bottom: 110 };
  assert.deepEqual(plain(edgesAt(narrow, 97, 80)), edges(['left']));
  assert.deepEqual(plain(edgesAt(narrow, 110, 80)), edges(['right']));
  assert.deepEqual(plain(edgesAt(narrow, 105, 80)), edges(['right']));
  assert.equal(edgesAt(narrow, 103, 80), null, 'its middle still moves it');
  const flat = { left: 100, right: 100, top: 50, bottom: 110 };
  assert.deepEqual(plain(edgesAt(flat, 100, 80)), edges(['left']), 'one edge, not both');
});

test('the nearest edge wins between neighbouring boxes, and edges off the plot are not offered', () => {
  const { pickEdge } = load();
  const a = { name: 'bbox-0', rect: { left: 100, right: 106, top: 50, bottom: 110 } };
  const b = { name: 'bbox-1', rect: { left: 109, right: 115, top: 50, bottom: 110 } };
  assert.equal(pickEdge([a, b], 106.5, 80).name, 'bbox-0');
  assert.equal(pickEdge([a, b], 108.5, 80).name, 'bbox-1');
  assert.deepEqual(plain(pickEdge([a, b], 108.5, 80).edges), edges(['left']));
  const area = { left: 0, right: 150, top: 0, bottom: 200 };
  const clipped = { name: 'bbox-2', rect: { left: -50, right: 148, top: 50, bottom: 110 } };
  assert.equal(pickEdge([clipped], 5, 80, area), null, 'its left edge is off the plot');
  assert.deepEqual(plain(pickEdge([clipped], 145, 80, area).edges), edges(['right']));
  const pastPage = { name: 'bbox-3', rect: { left: 120, right: 160, top: 50, bottom: 110 } };
  assert.equal(pickEdge([pastPage], 148, 80, area), null, 'its right edge is on the next page');
});

test('cursors point along the edges being dragged', () => {
  const { cursorFor } = load();
  assert.equal(cursorFor(edges(['left'])), 'ew');
  assert.equal(cursorFor(edges(['bottom'])), 'ns');
  assert.equal(cursorFor(edges(['left', 'top'])), 'nwse');
  assert.equal(cursorFor(edges(['right', 'bottom'])), 'nwse');
  assert.equal(cursorFor(edges(['right', 'top'])), 'nesw');
  assert.equal(cursorFor(null), null);
});

test('a resized box stays at least 2 px across and inside the plot', () => {
  const { resizeRect } = load();
  const box = { left: 100, right: 190, top: 50, bottom: 110 };
  const bounds = { left: 0, right: 300, top: 0, bottom: 200 };
  assert.deepEqual(plain(resizeRect(box, edges(['right']), -60, 0, bounds)), { left: 100, right: 130, top: 50, bottom: 110 });
  assert.equal(resizeRect(box, edges(['right']), -500, 0, bounds).right, 102);
  assert.equal(resizeRect(box, edges(['right']), 500, 0, bounds).right, 300);
  assert.equal(resizeRect(box, edges(['left']), 500, 0, bounds).left, 188);
  assert.deepEqual(plain(resizeRect(box, edges(['right', 'top']), -10, 10, bounds)), { left: 100, right: 180, top: 60, bottom: 110 });
});

test('only the dragged edges are reported, in axis units, as Plotly reports a resize', () => {
  const { updateFor } = load();
  // 10 px per second from x = 100; 2 px per Hz, higher frequencies up.
  const geometry = {
    toClientX: v => 100 + v * 10, fromClientX: p => (p - 100) / 10,
    toClientY: v => 300 - v * 2, fromClientY: p => (300 - p) / 2,
  };
  const shape = { x0: 1, x1: 3, y0: 20, y1: 40 };
  assert.deepEqual(plain(updateFor(2, shape, edges(['right']), { left: 110, right: 125, top: 220, bottom: 260 }, geometry)),
    { 'shapes[2].x1': 2.5 });
  assert.deepEqual(plain(updateFor(2, shape, edges(['top']), { left: 110, right: 130, top: 230, bottom: 260 }, geometry)),
    { 'shapes[2].y1': 35 });
  assert.deepEqual(plain(updateFor(2, shape, edges(['left', 'bottom']), { left: 105, right: 130, top: 220, bottom: 250 }, geometry)),
    { 'shapes[2].x0': 0.5, 'shapes[2].y0': 25 });
  const reversed = { x0: 3, x1: 1, y0: 40, y1: 20 };
  assert.deepEqual(plain(updateFor(4, reversed, edges(['right', 'top']), { left: 110, right: 125, top: 230, bottom: 260 }, geometry)),
    { 'shapes[4].x0': 2.5, 'shapes[4].y0': 35 });
});

// Another spectrogram in the modal: 10 px per second from x = 100, and 8-96 kHz over 220 px (400 Hz per px),
// higher frequencies up, plot area 100-300 px across and 80-300 px down.
const PANEL = {
  area: { left: 100, right: 300, top: 80, bottom: 300 },
  toClientX: v => 100 + v * 10, fromClientX: p => (p - 100) / 10,
  toClientY: v => 300 - (v - 8000) / 400, fromClientY: p => 8000 + (300 - p) * 400,
};

test('on another spectrogram a box moved whole keeps its size, stays in the clip and stays reachable', () => {
  const { moveRect } = load();
  const box = { left: 140, right: 180, top: 100, bottom: 160 };
  const limits = { left: 100, right: 300, top: 80, bottom: 300 };
  assert.deepEqual(plain(moveRect(box, 30, -10, limits)), { left: 170, right: 210, top: 90, bottom: 150 });
  assert.deepEqual(plain(moveRect(box, 500, 0, limits)), { left: 260, right: 300, top: 100, bottom: 160 }, 'not past the end of the clip');
  assert.deepEqual(plain(moveRect(box, -500, 0, limits)), { left: 100, right: 140, top: 100, bottom: 160 });
  // Up and down it may leave the band, but 8 px of it stay in the plot.
  assert.deepEqual(plain(moveRect(box, 0, -500, limits)), { left: 140, right: 180, top: 28, bottom: 88 });
  assert.deepEqual(plain(moveRect(box, 0, 500, limits)), { left: 140, right: 180, top: 292, bottom: 352 });
  // A box that already reaches above the plot is not pushed back into it.
  const tall = { left: 140, right: 180, top: -400, bottom: 160 };
  assert.deepEqual(plain(moveRect(tall, 20, 0, limits)), { left: 160, right: 200, top: -400, bottom: 160 });
});

test('a press inside a box on another spectrogram takes the smallest box under it', () => {
  const { boxAt, boxIndexOf } = load();
  const big = { name: 'panel-box-0', rect: { left: 100, right: 250, top: 90, bottom: 250 } };
  const small = { name: 'panel-box-3', rect: { left: 150, right: 180, top: 120, bottom: 160 } };
  assert.equal(boxAt([big, small], 160, 130).name, 'panel-box-3');
  assert.equal(boxAt([big, small], 110, 100).name, 'panel-box-0');
  assert.equal(boxAt([big, small], 280, 100), null);
  assert.equal(boxIndexOf('panel-box-3'), 3);
  assert.equal(boxIndexOf('bbox-12'), 12);
  assert.equal(boxIndexOf('ref-box-1'), null);
});

test('only the edges that moved on another spectrogram are reported, in seconds and Hz', () => {
  const { extentEdges } = load();
  const box = { left: 140, right: 180, top: 100, bottom: 160 };
  // The right edge 15 px later.
  assert.deepEqual(plain(extentEdges(box, { ...box, right: 195 }, PANEL, 1)), { time_end_sec: 9.5 });
  // The bottom edge 10 px down: 4 kHz lower.
  assert.deepEqual(plain(extentEdges(box, { ...box, bottom: 170 }, PANEL, 1)), { freq_min_hz: 60000 });
  // Moved 20 px right only: no frequency is reported, so the box keeps its own.
  assert.deepEqual(plain(extentEdges(box, { left: 160, right: 200, top: 100, bottom: 160 }, PANEL, 1)), { time_start_sec: 6, time_end_sec: 10 });
  // Moved up 10 px as well: both frequency edges, 4 kHz higher.
  assert.deepEqual(plain(extentEdges(box, { left: 160, right: 200, top: 90, bottom: 150 }, PANEL, 1)),
    { time_start_sec: 6, time_end_sec: 10, freq_max_hz: 92000, freq_min_hz: 68000 });
  // Plot units of minutes.
  assert.deepEqual(plain(extentEdges(box, { ...box, left: 130 }, PANEL, 60)), { time_start_sec: 180 });
  assert.deepEqual(plain(extentEdges(box, box, PANEL, 1)), {});
});

test('a box cut off at the top of a plot offers its other edges and moves whole from anywhere else', () => {
  const { wholeBox, pickEdge, boxAt } = load();
  // Drawn 60-88 kHz as it shows (top at the plot's top, 100 px down to 170 px), but it ends at 120 kHz.
  const drawn = { left: 140, right: 200, top: 80, bottom: 150 };
  const extent = { type: 'time_freq_box', time_start_sec: 4, time_end_sec: 10, freq_min_hz: 68000, freq_max_hz: 120000 };
  const whole = wholeBox(drawn, extent, { low: 8000, high: 96000, toHz: 1 }, PANEL);
  assert.deepEqual(plain(whole.cut), { top: true, bottom: false });
  assert.deepEqual(plain(whole.rect), { left: 140, right: 200, top: 20, bottom: 150 }, 'the whole box: 120 kHz is 60 px above the plot');
  assert.deepEqual(plain(whole.hit), { left: 140, right: 200, top: 80, bottom: 150 }, 'the part that shows');
  const boxes = [{ name: 'bbox-0', ...whole }];
  // Near the cut-off top: no edge to drag, so the press moves the box.
  assert.equal(pickEdge(boxes, 170, 82, PANEL.area), null);
  assert.equal(boxAt(boxes, 170, 82).name, 'bbox-0');
  // The top-left corner takes the left edge only; the bottom edge is the box's own.
  assert.deepEqual(plain(pickEdge(boxes, 142, 82, PANEL.area).edges), edges(['left']));
  assert.deepEqual(plain(pickEdge(boxes, 170, 149, PANEL.area).edges), edges(['bottom']));
  assert.deepEqual(plain(pickEdge(boxes, 170, 149, PANEL.area).rect), { left: 140, right: 200, top: 20, bottom: 150 }, 'resized as the whole box');
  // A box inside the band is judged as before.
  const inside = wholeBox(drawn, { ...extent, freq_max_hz: 96000 }, { low: 8000, high: 96000, toHz: 1 }, PANEL);
  assert.deepEqual(plain(inside.cut), { top: false, bottom: false });
  assert.equal(inside.hit, inside.rect);
  // The main plot counts in kHz; 0 Hz on a log axis has no place and lies far below.
  const logAxis = { ...PANEL, toClientY: v => (v > 0 ? 300 - Math.log10(v / 8) * 200 : NaN), fromClientY: p => 8 * 10 ** ((300 - p) / 200) };
  const bottomless = wholeBox({ left: 140, right: 200, top: 200, bottom: 300 }, { type: 'time_freq_box', time_start_sec: 4, time_end_sec: 10, freq_min_hz: 0, freq_max_hz: 25000 },
    { low: 8, high: 96, toHz: 1000 }, logAxis);
  assert.deepEqual(plain(bottomless.cut), { top: false, bottom: true });
  assert.ok(bottomless.rect.bottom > 10000);
  assert.equal(bottomless.hit.bottom, 300);
});

test('a whole move on the main plot is reported as the drawn shape shifted, one axis at a time', () => {
  const { moveUpdateFor } = load();
  // The shape as drawn: cut off at 96 kHz (the plot's top).
  const shape = { x0: 4, x1: 10, y0: 68000, y1: 96000 };
  assert.deepEqual(plain(moveUpdateFor(1, shape, 20, 0, PANEL)), { 'shapes[1].x0': 6, 'shapes[1].x1': 12 });
  assert.deepEqual(plain(moveUpdateFor(1, shape, 0, -10, PANEL)), { 'shapes[1].y0': 72000, 'shapes[1].y1': 100000 });
  assert.deepEqual(Object.keys(moveUpdateFor(1, shape, 5, 5, PANEL)).length, 4);
  assert.deepEqual(plain(moveUpdateFor(1, shape, 0, 0, PANEL)), {});
});
