const {test} = require('node:test');
const assert = require('node:assert/strict');
const {
  defaultCrop,
  defaultQuickEdit,
  clampCrop,
  normalizeQuickEdit,
  isIdentityCrop,
  isIdentityQuickEdit,
  quickEditsEqual,
  brightnessFactor,
  contrastFactor,
  cssToneFilter,
  orientedSize,
  rotateCrop90,
  inverseGeometryMatrix,
  inscribedCrop,
  applyAspectToCrop,
  resizeCrop,
} = require('../web/quick_edit.js');

test('normalizeQuickEdit clamps out-of-range values and identifies defaults', () => {
  const identity = normalizeQuickEdit({});
  assert.deepEqual(identity, defaultQuickEdit());
  assert.equal(isIdentityQuickEdit(identity), true);
  assert.equal(isIdentityQuickEdit(null), true);

  const clamped = normalizeQuickEdit({
    brightness: 250,
    contrast: -180,
    rotate90: -90,
    angle: 90,
    shear_x: -60,
    shear_y: 45,
    crop: {x: -0.2, y: 0.99, w: 0.01, h: 2},
  });
  assert.equal(clamped.brightness, 100);
  assert.equal(clamped.contrast, -100);
  assert.equal(clamped.rotate90, 270);
  assert.equal(clamped.angle, 45);
  assert.equal(clamped.shear_x, -30);
  assert.equal(clamped.shear_y, 30);
  assert.ok(clamped.crop.x >= 0 && clamped.crop.x + clamped.crop.w <= 1 + 1e-5);
  assert.ok(clamped.crop.y >= 0 && clamped.crop.y + clamped.crop.h <= 1 + 1e-5);
  assert.ok(clamped.crop.w >= 0.05 && clamped.crop.h >= 0.05);
  assert.equal(isIdentityQuickEdit(clamped), false);
});

test('quickEditsEqual compares adjustments within floating-point epsilon', () => {
  const a = normalizeQuickEdit({brightness: 20, angle: -2.5, crop: {x: 0.1, y: 0.2, w: 0.6, h: 0.5}});
  const b = normalizeQuickEdit({brightness: 20, angle: -2.5, crop: {x: 0.10001, y: 0.2, w: 0.6, h: 0.5}});
  const c = normalizeQuickEdit({brightness: 21, angle: -2.5, crop: {x: 0.1, y: 0.2, w: 0.6, h: 0.5}});
  assert.equal(quickEditsEqual(a, b), true);
  assert.equal(quickEditsEqual(a, c), false);
});

test('brightnessFactor, contrastFactor, and cssToneFilter follow EV / mid-gray scaling', () => {
  assert.equal(brightnessFactor(0), 1);
  assert.equal(brightnessFactor(50), 2);
  assert.equal(brightnessFactor(-50), 0.5);
  assert.equal(brightnessFactor(100), 4);
  assert.equal(brightnessFactor(-100), 0.25);

  assert.equal(contrastFactor(0), 1);
  assert.equal(contrastFactor(100), 2);
  assert.equal(contrastFactor(-100), 0.5);

  assert.equal(cssToneFilter(defaultQuickEdit()), '');
  assert.equal(cssToneFilter({brightness: 50, contrast: 0}), 'brightness(2.0000) contrast(1.0000)');
});

test('orientedSize and rotateCrop90 rotate dimensions and crops cleanly in both directions', () => {
  assert.deepEqual(orientedSize(1600, 1000, 0), {width: 1600, height: 1000});
  assert.deepEqual(orientedSize(1600, 1000, 90), {width: 1000, height: 1600});
  assert.deepEqual(orientedSize(1600, 1000, 180), {width: 1600, height: 1000});
  assert.deepEqual(orientedSize(1600, 1000, 270), {width: 1000, height: 1600});

  const start = {x: 0.1, y: 0.2, w: 0.3, h: 0.4};
  // Four clockwise rotations return to start.
  let c = start;
  for (let i = 0; i < 4; i++) c = rotateCrop90(c, 1);
  assert.ok(Math.abs(c.x - start.x) < 1e-4);
  assert.ok(Math.abs(c.y - start.y) < 1e-4);
  assert.ok(Math.abs(c.w - start.w) < 1e-4);
  assert.ok(Math.abs(c.h - start.h) < 1e-4);

  // Clockwise then counter-clockwise cancels out.
  const back = rotateCrop90(rotateCrop90(start, 1), -1);
  assert.deepEqual(back, clampCrop(start));
});

test('inscribedCrop finds the exact largest interior rectangle for rotation and shear', () => {
  // Identity returns full frame.
  assert.equal(isIdentityCrop(inscribedCrop(1500, 1000, 0, 0, 0)), true);

  // 45° rotation of a square gives inscribed square of side 1 / sqrt(2).
  const rot45 = inscribedCrop(1000, 1000, 45, 0, 0, 1);
  assert.ok(Math.abs(rot45.w - Math.SQRT1_2) < 1e-3);
  assert.ok(Math.abs(rot45.h - Math.SQRT1_2) < 1e-3);
  assert.ok(Math.abs(rot45.x - (1 - rot45.w) / 2) < 1e-4);

  // Verify every corner of the inscribed crop for combined angle + shear maps inside [-W/2, W/2] x [-H/2, H/2].
  const w = 1500;
  const h = 1000;
  const angle = 12;
  const sx = 15;
  const sy = -10;
  const crop = inscribedCrop(w, h, angle, sx, sy);
  const [a, b, c, d] = inverseGeometryMatrix(angle, sx, sy);
  const u = (crop.w * w) / 2;
  const v = (crop.h * h) / 2;
  for (const [qx, qy] of [[-u, -v], [u, -v], [u, v], [-u, v]]) {
    const ix = a * qx + b * qy;
    const iy = c * qx + d * qy;
    assert.ok(Math.abs(ix) <= w / 2 + 1e-2, `ix=${ix} out of bounds`);
    assert.ok(Math.abs(iy) <= h / 2 + 1e-2, `iy=${iy} out of bounds`);
  }
});

test('applyAspectToCrop and resizeCrop respect bounds and locked aspect ratios', () => {
  // 1:1 crop on 3:2 landscape photo: normalized w should be 2/3, h should be 1.
  const sq = applyAspectToCrop(defaultCrop(), 1, 1.5);
  assert.ok(Math.abs(sq.w - 2 / 3) < 1e-4);
  assert.ok(Math.abs(sq.h - 1) < 1e-4);
  assert.ok(Math.abs(sq.x - 1 / 6) < 1e-4);

  // Move stays clamped inside [0, 1].
  const moved = resizeCrop({x: 0.2, y: 0.2, w: 0.5, h: 0.5}, 'move', 0.9, -0.9);
  assert.deepEqual(moved, {x: 0.5, y: 0, w: 0.5, h: 0.5});

  // Free corner resize respects minimum crop size.
  const tiny = resizeCrop({x: 0.1, y: 0.1, w: 0.5, h: 0.5}, 'se', -0.9, -0.9);
  assert.equal(tiny.w, 0.05);
  assert.equal(tiny.h, 0.05);
  assert.equal(tiny.x, 0.1);
  assert.equal(tiny.y, 0.1);

  // Locked 4:3 aspect resize on a 3:2 image preserves pixel aspect ratio on corner and edge drags.
  const imgAspect = 1.5;
  const target = 4 / 3;
  const lockedStart = applyAspectToCrop({x: 0.1, y: 0.1, w: 0.8, h: 0.8}, target, imgAspect);
  for (const [handle, dx, dy] of [
    ['se', -0.2, -0.1],
    ['nw', 0.15, 0.1],
    ['ne', -0.1, 0.15],
    ['sw', 0.1, -0.15],
    ['e', -0.2, 0],
    ['s', 0, -0.15],
  ]) {
    const resized = resizeCrop(lockedStart, handle, dx, dy, target, imgAspect);
    const actualAspect = (resized.w * imgAspect) / resized.h;
    assert.ok(Math.abs(actualAspect - target) < 1e-3, `handle=${handle} aspect=${actualAspect}`);
    assert.ok(resized.x >= 0 && resized.y >= 0);
    assert.ok(resized.x + resized.w <= 1 + 1e-4);
    assert.ok(resized.y + resized.h <= 1 + 1e-4);
  }
});
