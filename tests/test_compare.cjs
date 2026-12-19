const {test} = require('node:test');
const assert = require('node:assert/strict');
const {
  clampZoom,
  gridColumns,
  clampPan,
  zoomAtPoint,
  pairSlots,
  stepPairSlot,
  pickPairItem,
  removeAt,
  restoreAt,
} = require('../web/compare.js');

test('gridColumns picks clean side-by-side column counts for 1 to many photos', () => {
  assert.equal(gridColumns(1, 'all'), 1);
  assert.equal(gridColumns(2, 'all'), 2);
  assert.equal(gridColumns(3, 'all'), 3);
  assert.equal(gridColumns(4, 'all'), 2);
  assert.equal(gridColumns(5, 'all'), 3);
  assert.equal(gridColumns(6, 'all'), 3);
  assert.equal(gridColumns(9, 'all'), 3);
  assert.equal(gridColumns(5, 'pair'), 2);
  assert.equal(gridColumns(1, 'pair'), 1);
});

test('clampZoom bounds values between 1 and 6', () => {
  assert.equal(clampZoom(0.5), 1);
  assert.equal(clampZoom(1.005), 1);
  assert.equal(clampZoom(NaN), 1);
  assert.equal(clampZoom(2.5), 2.5);
  assert.equal(clampZoom(20), 6);
});

test('clampPan respects aspect-ratio letterboxing and disables pan at 1x', () => {
  assert.deepEqual(clampPan(0.3, -0.3, 1, 600, 600, 600, 600), {x: 0, y: 0});

  // Square image in square stage at 2x: max pan is ±0.5 in both axes.
  assert.deepEqual(clampPan(1, -1, 2, 600, 600, 1200, 1200), {x: 0.5, y: -0.5});

  // 3:2 landscape image in 600x600 stage fits at 600x400.
  // At 2x it becomes 1200x800: maxX = 0.5, maxY = (800 - 600) / 1200 = 1/6.
  const landscape2x = clampPan(1, 1, 2, 600, 600, 1500, 1000);
  assert.ok(Math.abs(landscape2x.x - 0.5) < 1e-9);
  assert.ok(Math.abs(landscape2x.y - 1 / 6) < 1e-9);

  // At 1.25x, fitted height 400 * 1.25 = 500 <= 600, so vertical pan must be 0.
  const landscape125 = clampPan(1, 1, 1.25, 600, 600, 1500, 1000);
  assert.ok(Math.abs(landscape125.x - 0.125) < 1e-9);
  assert.equal(landscape125.y, 0);
});

test('zoomAtPoint keeps the cursor image point stationary when zooming in', () => {
  const zoomed = zoomAtPoint(1, 0, 0, 2, 0.25, -0.1);
  assert.equal(zoomed.zoom, 2);
  // Point u = 0.25 under zoom 2 lands at panX + u * 2 == 0.25 -> panX = -0.25.
  assert.ok(Math.abs(zoomed.x - (-0.25)) < 1e-9);
  assert.ok(Math.abs(zoomed.y - 0.1) < 1e-9);

  // Zooming back to 1 resets pan to origin.
  assert.deepEqual(zoomAtPoint(2, -0.25, 0.1, 1, 0.25, -0.1), {zoom: 1, x: 0, y: 0});
});

test('pairSlots and stepPairSlot avoid duplicate photos in 2-up mode', () => {
  assert.deepEqual(pairSlots(0, [0, 1]), []);
  assert.deepEqual(pairSlots(1, [0, 1]), [0]);
  assert.deepEqual(pairSlots(4, [2, 2]), [2, 3]);

  // 4 photos, left=0, right=1, stepping right pane forward: 1 -> 2 -> 3 -> 1 (skips 0).
  let slots = [0, 1];
  slots = stepPairSlot(4, slots, 1, 1);
  assert.deepEqual(slots, [0, 2]);
  slots = stepPairSlot(4, slots, 1, 1);
  assert.deepEqual(slots, [0, 3]);
  slots = stepPairSlot(4, slots, 1, 1);
  assert.deepEqual(slots, [0, 1]);

  // Stepping left pane forward from [0, 1]: 0 -> 2 (skips 1).
  assert.deepEqual(stepPairSlot(4, [0, 1], 0, 1), [2, 1]);
  // Stepping left pane backward from [0, 1]: 0 -> 3.
  assert.deepEqual(stepPairSlot(4, [0, 1], 0, -1), [3, 1]);
});

test('pickPairItem focuses an already-visible item or loads into the active slot', () => {
  assert.deepEqual(pickPairItem(4, [0, 2], 1, 0), {slots: [0, 2], activeSlot: 0});
  assert.deepEqual(pickPairItem(4, [0, 2], 0, 2), {slots: [0, 2], activeSlot: 1});
  assert.deepEqual(pickPairItem(4, [0, 2], 1, 3), {slots: [0, 3], activeSlot: 1});
});

test('removeAt and restoreAt preserve valid focus, pair slots, and undo order', () => {
  const items = [{key: 'a'}, {key: 'b'}, {key: 'c'}, {key: 'd'}];
  const afterRemove = removeAt(items, 1, [0, 1], 1, 1);
  assert.deepEqual(afterRemove.items.map((x) => x.key), ['a', 'c', 'd']);
  assert.deepEqual(afterRemove.slots, [0, 1]);
  assert.equal(afterRemove.focus, 1);

  // Removing the left slot keeps the right photo in the right slot.
  const afterLeft = removeAt(items, 0, [0, 2], 0, 0);
  assert.deepEqual(afterLeft.items.map((x) => x.key), ['b', 'c', 'd']);
  assert.equal(afterLeft.slots[1], 1); // 'c' shifted from index 2 to 1
  assert.notEqual(afterLeft.slots[0], afterLeft.slots[1]);

  // Undo restores 'b' at index 1 and is idempotent.
  const restored = restoreAt(afterRemove.items, {key: 'b'}, 1);
  assert.deepEqual(restored.map((x) => x.key), ['a', 'b', 'c', 'd']);
  assert.deepEqual(restoreAt(restored, {key: 'b'}, 1).map((x) => x.key), ['a', 'b', 'c', 'd']);

  // Removing the last remaining item empties cleanly.
  assert.deepEqual(removeAt([{key: 'only'}], 0, [0], 0, 0), {items: [], slots: [], activeSlot: 0, focus: 0});
});
