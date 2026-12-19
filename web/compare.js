/* Pure layout, zoom, pan, and 2-up navigation helpers for side-by-side photo comparison. */
(function (root) {
  'use strict';

  const MIN_ZOOM = 1;
  const MAX_ZOOM = 6;

  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

  function clampZoom(zoom) {
    const numeric = Number(zoom);
    if (!Number.isFinite(numeric) || numeric <= MIN_ZOOM + 0.01) return MIN_ZOOM;
    return Math.min(MAX_ZOOM, numeric);
  }

  function gridColumns(count, layout = 'all') {
    if (count <= 1) return 1;
    if (layout === 'pair') return 2;
    if (count === 2 || count === 4) return 2;
    return 3;
  }

  function clampPan(panX, panY, zoom, stageW = 0, stageH = 0, imgW = 0, imgH = 0) {
    const z = clampZoom(zoom);
    if (z <= 1) return {x: 0, y: 0};
    let maxX = (z - 1) / 2;
    let maxY = (z - 1) / 2;
    if (stageW > 0 && stageH > 0 && imgW > 0 && imgH > 0) {
      const imgRatio = imgW / imgH;
      const stageRatio = stageW / stageH;
      const fitW = imgRatio > stageRatio ? stageW : stageH * imgRatio;
      const fitH = imgRatio > stageRatio ? stageW / imgRatio : stageH;
      maxX = Math.max(0, (fitW * z - stageW) / (2 * stageW));
      maxY = Math.max(0, (fitH * z - stageH) / (2 * stageH));
    }
    return {
      x: clamp(Number(panX) || 0, -maxX, maxX),
      y: clamp(Number(panY) || 0, -maxY, maxY),
    };
  }

  function zoomAtPoint(currentZoom, panX, panY, nextZoom, relX = 0, relY = 0) {
    const z1 = clampZoom(currentZoom);
    const z2 = clampZoom(nextZoom);
    if (z2 <= 1) return {zoom: 1, x: 0, y: 0};
    const rx = clamp(Number(relX) || 0, -0.5, 0.5);
    const ry = clamp(Number(relY) || 0, -0.5, 0.5);
    const ratio = z2 / z1;
    const nx = rx - (rx - (Number(panX) || 0)) * ratio;
    const ny = ry - (ry - (Number(panY) || 0)) * ratio;
    const clamped = clampPan(nx, ny, z2);
    return {zoom: z2, x: clamped.x, y: clamped.y};
  }

  function pairSlots(count, slots = [0, 1]) {
    if (count <= 0) return [];
    if (count === 1) return [0];
    let left = clamp(Number.isInteger(slots[0]) ? slots[0] : 0, 0, count - 1);
    let right = clamp(Number.isInteger(slots[1]) ? slots[1] : (left === 0 ? 1 : 0), 0, count - 1);
    if (left === right) right = (left + 1) % count;
    return [left, right];
  }

  function stepPairSlot(count, slots, activeSlot, delta) {
    const normalized = pairSlots(count, slots);
    if (count <= 2) return normalized;
    const slot = activeSlot === 1 ? 1 : 0;
    const other = normalized[1 - slot];
    const step = delta < 0 ? -1 : 1;
    let candidate = (normalized[slot] + step + count) % count;
    if (candidate === other) candidate = (candidate + step + count) % count;
    const next = [...normalized];
    next[slot] = candidate;
    return next;
  }

  function pickPairItem(count, slots, activeSlot, itemIndex) {
    const normalized = pairSlots(count, slots);
    if (itemIndex < 0 || itemIndex >= count) return {slots: normalized, activeSlot: activeSlot === 1 ? 1 : 0};
    if (normalized[0] === itemIndex) return {slots: normalized, activeSlot: 0};
    if (normalized[1] === itemIndex) return {slots: normalized, activeSlot: 1};
    const slot = activeSlot === 1 ? 1 : 0;
    const next = [...normalized];
    next[slot] = itemIndex;
    return {slots: next, activeSlot: slot};
  }

  function removeAt(items, index, slots, activeSlot, focus) {
    if (index < 0 || index >= items.length) {
      return {items: [...items], slots: pairSlots(items.length, slots), activeSlot, focus};
    }
    const nextItems = items.filter((_, i) => i !== index);
    const count = nextItems.length;
    if (!count) return {items: [], slots: [], activeSlot: 0, focus: 0};
    const adjust = (idx) => (idx > index ? idx - 1 : Math.min(idx, count - 1));
    const nextFocus = adjust(focus);
    let nextSlots = pairSlots(count, slots.map(adjust));
    let nextActive = count === 1 ? 0 : (activeSlot === 1 ? 1 : 0);
    if (count >= 2 && slots[0] === index && slots[1] !== index) {
      const kept = adjust(slots[1]);
      const replacement = kept === Math.min(index, count - 1) ? (kept + 1) % count : Math.min(index, count - 1);
      nextSlots = [replacement, kept];
    } else if (count >= 2 && slots[1] === index && slots[0] !== index) {
      const kept = adjust(slots[0]);
      const replacement = kept === Math.min(index, count - 1) ? (kept + 1) % count : Math.min(index, count - 1);
      nextSlots = [kept, replacement];
    }
    return {items: nextItems, slots: nextSlots, activeSlot: nextActive, focus: nextFocus};
  }

  function restoreAt(items, entry, index) {
    if (items.some((item) => item.key === entry.key)) return [...items];
    const next = [...items];
    next.splice(clamp(index, 0, next.length), 0, entry);
    return next;
  }

  const exported = {
    MIN_ZOOM,
    MAX_ZOOM,
    clampZoom,
    gridColumns,
    clampPan,
    zoomAtPoint,
    pairSlots,
    stepPairSlot,
    pickPairItem,
    removeAt,
    restoreAt,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = exported;
  else root.KiraCompare = exported;
})(typeof globalThis !== 'undefined' ? globalThis : this);
