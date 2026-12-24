const {test} = require('node:test');
const assert = require('node:assert/strict');
const {
  filterPhotos, adjacentPhoto, triageChange, viewablePhotoFiles, defaultPhotoVersion, canQuickEditFile, finalButtonState,
  shootNameFor,
} = require('../web/shoot.js');

const original = {role: 'original', name: 'IMG.JPG'};
const edit = {role: 'edit', name: 'IMG_edit1.jpg', edit: 1};
const still = {files: [original], tags: []};
const marked = {files: [original, edit], tags: ['To-Edit']};
const rejected = {...marked, rejected: true};

test('shoot filters keep grid order and exclude rejects from other views', () => {
  const photos = [marked, rejected, still];
  assert.deepEqual(filterPhotos(photos, 'kept'), [marked, still]);
  assert.deepEqual(filterPhotos(photos, 'rejected'), [rejected]);
  assert.deepEqual(filterPhotos(photos, 'to-edit'), [marked]);
  assert.deepEqual(filterPhotos(photos, 'edited'), [marked]);
  assert.deepEqual(filterPhotos(photos, 'unedited'), [still]);
});

test('triage advances only when the photo leaves the current filter', () => {
  assert.deepEqual(triageChange(marked, 'to-edit', 'to-edit'), {value: false, leavesFilter: true});
  assert.deepEqual(triageChange(marked, 'to-edit', 'kept'), {value: false, leavesFilter: false});
  assert.deepEqual(triageChange(still, 'to-edit', 'unedited'), {value: true, leavesFilter: false});
  assert.deepEqual(triageChange(still, 'reject', 'kept'), {value: true, leavesFilter: true});
  assert.deepEqual(triageChange(rejected, 'reject', 'rejected'), {value: false, leavesFilter: true});
});

test('navigation uses the filtered order, skips videos in Quick Edit and stops at the ends', () => {
  const video = {kind: 'video'};
  const photos = filterPhotos([marked, rejected, video, still], 'kept');
  assert.equal(adjacentPhoto(photos, marked, 1), video);
  assert.equal(adjacentPhoto(photos, marked, 1, true), still);
  assert.equal(adjacentPhoto(photos, still, -1, true), marked);
  assert.equal(adjacentPhoto(photos, still, 1), undefined);
  assert.equal(adjacentPhoto(photos, marked, -1), undefined);
  assert.equal(adjacentPhoto(photos, rejected, 1), undefined);
});

test('version choices respect Finals, exclude sidecars and leave the source array intact', () => {
  const live = {role: 'live', name: 'IMG.MOV'};
  const second = {...edit, name: 'IMG_edit2.jpg', edit: 2};
  const files = Object.freeze([second, {role: 'sidecar', name: 'IMG.xmp'}, live, edit, original]);
  const photo = {files, final: edit.name, cover: original.name};
  assert.deepEqual(viewablePhotoFiles(photo), [original, live, edit, second]);
  assert.equal(defaultPhotoVersion(photo), edit.name);
  assert.equal(canQuickEditFile(photo, live), false);
  assert.equal(canQuickEditFile(photo, {...original, missing: true}), false);
  assert.equal(canQuickEditFile(photo, original), true);
});

test('Final action distinguishes automatic, pinned and unedited versions', () => {
  const pinned = {final: original.name, final_pinned: true};
  assert.equal(finalButtonState({...still, ...pinned}, original).label, 'Remove Final');
  assert.equal(finalButtonState({...marked, ...pinned}, original).label, 'Unpin Final');
  assert.equal(finalButtonState({...marked, final: edit.name}, edit).label, 'Keep as Final');
  assert.equal(finalButtonState({...still, kind: 'video'}, original).finalable, false);
});

test('a new shoot is named after the days it was taken', () => {
  assert.equal(shootNameFor('2026-12-24', '2026-12-24'), '2026-12-24');
  assert.equal(shootNameFor('2026-12-20', '2026-12-24'), '2026-12');
  assert.equal(shootNameFor('2025-12-31', '2026-01-02'), '2025-12 to 2026-01');
  assert.equal(shootNameFor(null, null), '');
});
