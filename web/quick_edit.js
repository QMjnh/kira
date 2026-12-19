/* Pure geometry, tone, and interactive crop helpers for Kira Quick Edit. */
(function (root) {
  'use strict';

  const BRIGHTNESS_MIN = -100;
  const BRIGHTNESS_MAX = 100;
  const CONTRAST_MIN = -100;
  const CONTRAST_MAX = 100;
  const ANGLE_MIN = -45;
  const ANGLE_MAX = 45;
  const SHEAR_MIN = -30;
  const SHEAR_MAX = 30;
  const MIN_CROP_SIZE = 0.05;
  const EPSILON = 1e-4;

  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  const roundTo = (value, places = 1) => {
    const scale = 10 ** places;
    const rounded = Math.round(value * scale) / scale;
    return Math.abs(rounded) < 1 / scale ? 0 : rounded;
  };

  function defaultCrop() {
    return {x: 0, y: 0, w: 1, h: 1};
  }

  function defaultQuickEdit() {
    return {
      brightness: 0,
      contrast: 0,
      rotate90: 0,
      angle: 0,
      shear_x: 0,
      shear_y: 0,
      crop: defaultCrop(),
    };
  }

  function clampCrop(crop) {
    const raw = crop || {};
    let x = Number(raw.x);
    let y = Number(raw.y);
    let w = Number(raw.w);
    let h = Number(raw.h);
    if (!Number.isFinite(x)) x = 0;
    if (!Number.isFinite(y)) y = 0;
    if (!Number.isFinite(w)) w = 1;
    if (!Number.isFinite(h)) h = 1;

    x = clamp(x, 0, 1 - MIN_CROP_SIZE);
    y = clamp(y, 0, 1 - MIN_CROP_SIZE);
    w = clamp(w, MIN_CROP_SIZE, 1);
    h = clamp(h, MIN_CROP_SIZE, 1);
    if (x + w > 1) {
      w = Math.max(MIN_CROP_SIZE, 1 - x);
      if (x + w > 1) x = Math.max(0, 1 - w);
    }
    if (y + h > 1) {
      h = Math.max(MIN_CROP_SIZE, 1 - y);
      if (y + h > 1) y = Math.max(0, 1 - h);
    }
    return {
      x: roundTo(x, 5),
      y: roundTo(y, 5),
      w: roundTo(w, 5),
      h: roundTo(h, 5),
    };
  }

  function normalizeQuickEdit(raw) {
    if (!raw || typeof raw !== 'object') return defaultQuickEdit();
    const num = (value, fallback = 0) => {
      const n = Number(value);
      return Number.isFinite(n) ? n : fallback;
    };
    const rotRaw = num(raw.rotate90, 0);
    const rotate90 = (((Math.round(rotRaw / 90) * 90) % 360) + 360) % 360;
    return {
      brightness: roundTo(clamp(num(raw.brightness, 0), BRIGHTNESS_MIN, BRIGHTNESS_MAX), 1),
      contrast: roundTo(clamp(num(raw.contrast, 0), CONTRAST_MIN, CONTRAST_MAX), 1),
      rotate90,
      angle: roundTo(clamp(num(raw.angle, 0), ANGLE_MIN, ANGLE_MAX), 1),
      shear_x: roundTo(clamp(num(raw.shear_x, 0), SHEAR_MIN, SHEAR_MAX), 1),
      shear_y: roundTo(clamp(num(raw.shear_y, 0), SHEAR_MIN, SHEAR_MAX), 1),
      crop: clampCrop(raw.crop),
    };
  }

  function isIdentityCrop(crop) {
    const c = clampCrop(crop);
    return (
      Math.abs(c.x) < EPSILON
      && Math.abs(c.y) < EPSILON
      && Math.abs(c.w - 1) < EPSILON
      && Math.abs(c.h - 1) < EPSILON
    );
  }

  function isIdentityQuickEdit(raw) {
    const qe = normalizeQuickEdit(raw);
    return (
      Math.abs(qe.brightness) < EPSILON
      && Math.abs(qe.contrast) < EPSILON
      && qe.rotate90 === 0
      && Math.abs(qe.angle) < EPSILON
      && Math.abs(qe.shear_x) < EPSILON
      && Math.abs(qe.shear_y) < EPSILON
      && isIdentityCrop(qe.crop)
    );
  }

  function quickEditsEqual(left, right) {
    const a = normalizeQuickEdit(left);
    const b = normalizeQuickEdit(right);
    return (
      Math.abs(a.brightness - b.brightness) < EPSILON
      && Math.abs(a.contrast - b.contrast) < EPSILON
      && a.rotate90 === b.rotate90
      && Math.abs(a.angle - b.angle) < EPSILON
      && Math.abs(a.shear_x - b.shear_x) < EPSILON
      && Math.abs(a.shear_y - b.shear_y) < EPSILON
      && Math.abs(a.crop.x - b.crop.x) < EPSILON
      && Math.abs(a.crop.y - b.crop.y) < EPSILON
      && Math.abs(a.crop.w - b.crop.w) < EPSILON
      && Math.abs(a.crop.h - b.crop.h) < EPSILON
    );
  }

  function brightnessFactor(brightness) {
    return 2 ** (clamp(Number(brightness) || 0, BRIGHTNESS_MIN, BRIGHTNESS_MAX) / 50);
  }

  function contrastFactor(contrast) {
    return 2 ** (clamp(Number(contrast) || 0, CONTRAST_MIN, CONTRAST_MAX) / 100);
  }

  function cssToneFilter(qe) {
    const norm = normalizeQuickEdit(qe);
    if (Math.abs(norm.brightness) < EPSILON && Math.abs(norm.contrast) < EPSILON) return '';
    return `brightness(${brightnessFactor(norm.brightness).toFixed(4)}) contrast(${contrastFactor(norm.contrast).toFixed(4)})`;
  }

  function orientedSize(width, height, rotate90) {
    const rot = (((Math.round((Number(rotate90) || 0) / 90) * 90) % 360) + 360) % 360;
    if (rot === 90 || rot === 270) return {width: height, height: width};
    return {width, height};
  }

  function rotateCrop90(crop, direction) {
    const c = clampCrop(crop);
    if (direction >= 0) {
      // 90° clockwise: (x, y) -> (1 - y, x)
      return clampCrop({x: 1 - (c.y + c.h), y: c.x, w: c.h, h: c.w});
    }
    // 90° counter-clockwise: (x, y) -> (y, 1 - x)
    return clampCrop({x: c.y, y: 1 - (c.x + c.w), w: c.h, h: c.w});
  }

  function inverseGeometryMatrix(angle, shearX, shearY) {
    const theta = ((Number(angle) || 0) * Math.PI) / 180;
    const cosT = Math.cos(theta);
    const sinT = Math.sin(theta);
    const sx = Math.tan(((Number(shearX) || 0) * Math.PI) / 180);
    const sy = Math.tan(((Number(shearY) || 0) * Math.PI) / 180);

    const m00 = cosT + sx * sinT;
    const m01 = -sinT + sx * cosT;
    const m10 = sy * cosT + sinT;
    const m11 = -sy * sinT + cosT;
    const det = m00 * m11 - m01 * m10;
    if (Math.abs(det) < 1e-9) return [1, 0, 0, 1];
    return [m11 / det, -m01 / det, -m10 / det, m00 / det];
  }

  function inscribedCrop(width, height, angle, shearX, shearY, targetAspect = null) {
    const w = Number(width);
    const h = Number(height);
    if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return defaultCrop();
    const [a, b, c, d] = inverseGeometryMatrix(angle, shearX, shearY);
    const ratio = (Number.isFinite(targetAspect) && targetAspect > 0) ? targetAspect : (w / h);
    const halfW = w / 2;
    const halfH = h / 2;
    const denomX = Math.abs(a) * ratio + Math.abs(b);
    const denomY = Math.abs(c) * ratio + Math.abs(d);
    const candidates = [halfH, halfW / ratio];
    if (denomX > 1e-9) candidates.push(halfW / denomX);
    if (denomY > 1e-9) candidates.push(halfH / denomY);
    const vMax = Math.max(0, Math.min(...candidates));
    const uMax = ratio * vMax;
    const cw = clamp((2 * uMax) / w, MIN_CROP_SIZE, 1);
    const ch = clamp((2 * vMax) / h, MIN_CROP_SIZE, 1);
    return clampCrop({
      x: (1 - cw) / 2,
      y: (1 - ch) / 2,
      w: cw,
      h: ch,
    });
  }

  function applyAspectToCrop(crop, targetAspect, imgAspect) {
    const c = clampCrop(crop);
    if (!Number.isFinite(targetAspect) || targetAspect <= 0 || !Number.isFinite(imgAspect) || imgAspect <= 0) {
      return c;
    }
    const normRatio = targetAspect / imgAspect;
    const cx = c.x + c.w / 2;
    const cy = c.y + c.h / 2;
    // Fit the requested aspect ratio inside the existing crop bounds first; if too tiny, grow slightly.
    let w = c.w;
    let h = w / normRatio;
    if (h > c.h) {
      h = c.h;
      w = h * normRatio;
    }
    const minW = Math.max(MIN_CROP_SIZE, MIN_CROP_SIZE * normRatio);
    const minH = minW / normRatio;
    if (w < minW) {
      w = minW;
      h = minH;
    }
    if (w > 1) {
      w = 1;
      h = w / normRatio;
    }
    if (h > 1) {
      h = 1;
      w = h * normRatio;
    }
    const x = clamp(cx - w / 2, 0, 1 - w);
    const y = clamp(cy - h / 2, 0, 1 - h);
    return clampCrop({x, y, w, h});
  }

  function resizeCrop(startCrop, handle, dx, dy, targetAspect = null, imgAspect = 1) {
    const start = clampCrop(startCrop);
    if (handle === 'move') {
      return clampCrop({
        x: clamp(start.x + dx, 0, 1 - start.w),
        y: clamp(start.y + dy, 0, 1 - start.h),
        w: start.w,
        h: start.h,
      });
    }

    const left = start.x;
    const top = start.y;
    const right = start.x + start.w;
    const bottom = start.y + start.h;

    if (!Number.isFinite(targetAspect) || targetAspect <= 0 || !Number.isFinite(imgAspect) || imgAspect <= 0) {
      let x1 = left;
      let y1 = top;
      let x2 = right;
      let y2 = bottom;
      if (handle.includes('w')) x1 = clamp(left + dx, 0, right - MIN_CROP_SIZE);
      if (handle.includes('e')) x2 = clamp(right + dx, left + MIN_CROP_SIZE, 1);
      if (handle.includes('n')) y1 = clamp(top + dy, 0, bottom - MIN_CROP_SIZE);
      if (handle.includes('s')) y2 = clamp(bottom + dy, top + MIN_CROP_SIZE, 1);
      return clampCrop({x: x1, y: y1, w: x2 - x1, h: y2 - y1});
    }

    // Aspect-locked resizing: w / h === normRatio.
    const normRatio = targetAspect / imgAspect;
    const minW = Math.max(MIN_CROP_SIZE, MIN_CROP_SIZE * normRatio);
    const minH = minW / normRatio;

    if (handle.length === 2) {
      // Corner handle: anchor the opposite corner.
      const anchorX = handle.includes('w') ? right : left;
      const anchorY = handle.includes('n') ? bottom : top;
      const signX = handle.includes('w') ? -1 : 1;
      const signY = handle.includes('n') ? -1 : 1;
      const maxW = signX < 0 ? anchorX : 1 - anchorX;
      const maxH = signY < 0 ? anchorY : 1 - anchorY;
      const boundW = Math.min(maxW, maxH * normRatio);

      const candW = Math.max(0, start.w + signX * dx);
      const candH = Math.max(0, start.h + signY * dy);
      const deltaW = Math.abs(candW - start.w);
      const deltaH = Math.abs(candH * normRatio - start.w);
      let w = deltaW >= deltaH ? candW : candH * normRatio;
      w = clamp(w, Math.min(minW, boundW), boundW);
      const h = w / normRatio;
      const x = signX < 0 ? anchorX - w : anchorX;
      const y = signY < 0 ? anchorY - h : anchorY;
      return clampCrop({x, y, w, h});
    }

    // Edge handle with locked aspect: anchor opposite edge and center along perpendicular axis.
    const cx = (left + right) / 2;
    const cy = (top + bottom) / 2;
    if (handle === 'w' || handle === 'e') {
      const anchorX = handle === 'w' ? right : left;
      const signX = handle === 'w' ? -1 : 1;
      const maxW = Math.min(signX < 0 ? anchorX : 1 - anchorX, normRatio);
      let w = clamp(start.w + signX * dx, Math.min(minW, maxW), maxW);
      const h = w / normRatio;
      const x = signX < 0 ? anchorX - w : anchorX;
      const y = clamp(cy - h / 2, 0, 1 - h);
      return clampCrop({x, y, w, h});
    }
    const anchorY = handle === 'n' ? bottom : top;
    const signY = handle === 'n' ? -1 : 1;
    const maxH = Math.min(signY < 0 ? anchorY : 1 - anchorY, 1 / normRatio);
    let h = clamp(start.h + signY * dy, Math.min(minH, maxH), maxH);
    const w = h * normRatio;
    const y = signY < 0 ? anchorY - h : anchorY;
    const x = clamp(cx - w / 2, 0, 1 - w);
    return clampCrop({x, y, w, h});
  }

  const exported = {
    BRIGHTNESS_MIN,
    BRIGHTNESS_MAX,
    CONTRAST_MIN,
    CONTRAST_MAX,
    ANGLE_MIN,
    ANGLE_MAX,
    SHEAR_MIN,
    SHEAR_MAX,
    MIN_CROP_SIZE,
    EPSILON,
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
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = exported;
  else root.KiraQuickEdit = exported;
})(typeof globalThis !== 'undefined' ? globalThis : this);
