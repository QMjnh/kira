const {test} = require('node:test');
const assert = require('node:assert/strict');
const {
  driveGroups, filterPhotos, adjacentPhoto, triageChange, viewablePhotoFiles, defaultPhotoVersion, canQuickEditFile, finalButtonState,
  shootNameFor, nearbyPhotos, previewWindow,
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

test('a drive shows one card per capture, not one per folder', () => {
  const file = (folder, name, kind, extra = {}) => ({folder, name, kind, size: 10, checked: true, library: null, ...extra});
  const library = {shoot_name: 'Trip'};
  const groups = driveGroups([
    file('DCIM', 'IMG_1.HEIC', 'photo', {library}),
    file('DCIM', 'IMG_1.MOV', 'video', {library}),
    file('DCIM', 'IMG_1.AAE', 'sidecar'),
    file('DCIM', 'IMG_2.CR3', 'photo'),
    file('DCIM', 'img_2.JPG', 'photo'),
    file('DCIM', 'CLIP.MP4', 'video'),
    file('Backup', 'IMG_1.HEIC', 'photo', {duplicate_of: 'DCIM/IMG_1.HEIC'}),
    file(undefined, 'IMG_1.HEIC', 'photo'),
  ]);
  assert.deepEqual(groups.map((group) => [group.folder, group.stem, group.files.length]), [
    ['DCIM', 'IMG_1', 3], ['DCIM', 'IMG_2', 2], ['DCIM', 'CLIP', 1], ['Backup', 'IMG_1', 1], ['', 'IMG_1', 1],
  ]);
  const [live, both, clip, copy] = groups;
  assert.equal(live.cover.name, 'IMG_1.HEIC');
  assert.deepEqual([live.missing.length, live.inLibrary.length, live.size], [0, 2, 30]);
  assert.equal(both.cover.name, 'img_2.JPG');
  assert.equal(both.missing.length, 2);
  assert.equal(clip.video, true);
  assert.equal(copy.duplicates.length, 1);
});

test('previews load nearest first, ahead before behind, past videos and never beyond two each way', () => {
  const photo = (id, kind = 'photo') => ({id, kind});
  const photos = [photo(0), photo(1), photo(2), photo(3), photo(4, 'video'), photo(5), photo(6)];
  const ids = (at, step) => nearbyPhotos(photos, photos[at], step).map((item) => item.id);
  assert.deepEqual(ids(3, 1), [5, 2, 6, 1]);
  assert.deepEqual(ids(3, -1), [2, 5, 1, 6]);
  assert.deepEqual(ids(0, 1), [1, 2]);
  assert.deepEqual(ids(4, 1), [5, 3, 6, 2]);
  assert.deepEqual(nearbyPhotos(photos, photo(9), 1), []);
});

// A preview window whose requests the test answers itself.
function fakePreviews(mayWarm = () => true) {
  const requests = [];
  const live = new Set();
  let made = 0;
  const previews = previewWindow({
    mayWarm,
    request: (url, {signal}) => new Promise((resolve, reject) => {
      const request = {
        url, signal,
        answer: async (ok = true) => { resolve({ok, blob: async () => url}); await settle(); },
      };
      signal.addEventListener('abort', () => reject(signal.reason));
      requests.push(request);
    }),
    createUrl: (blob) => { const src = `blob:${blob}#${made += 1}`; live.add(src); return src; },
    revokeUrl: (src) => assert.ok(live.delete(src), `${src} was released twice`),
  });
  return {previews, requests, live, urls: () => requests.map((request) => request.url)};
}
const settle = () => new Promise((resolve) => setImmediate(resolve));

test('previews around the photo load one at a time after it, and are reused when shown', async () => {
  const {previews, requests, live, urls} = fakePreviews();
  const first = previews.show('b', ['c', 'a']);
  await settle();
  assert.deepEqual(urls(), ['b']);
  await requests[0].answer();
  assert.equal(await first, 'blob:b#1');
  assert.deepEqual(urls(), ['b', 'c&prefetch=1']);
  await requests[1].answer();
  await requests[2].answer();
  assert.deepEqual(urls(), ['b', 'c&prefetch=1', 'a&prefetch=1']);

  assert.equal(await previews.show('c', ['d', 'b', 'a']), 'blob:c&prefetch=1#2');
  await settle();
  assert.deepEqual(urls().slice(3), ['d&prefetch=1']);
  await requests[3].answer();
  assert.equal(await previews.show('b', ['a', 'c', 'd']), 'blob:b#1');
  await settle();
  assert.equal(requests.length, 4);
  assert.equal(live.size, 4);

  previews.clear();
  assert.equal(live.size, 0);
});

test('moving on cancels what is no longer needed and frees what is out of reach', async () => {
  const {previews, requests, live} = fakePreviews();
  previews.show('a', ['b', 'c']);
  await requests[0].answer();
  // Its preview is on the way already, so it is not asked for again.
  const second = previews.show('b', ['c', 'a']);
  await requests[1].answer();
  assert.equal(await second, 'blob:b&prefetch=1#2');
  assert.equal(requests[2].url, 'c&prefetch=1');

  // Far away: everything before it goes, and loading stops.
  const skipped = previews.show('x', ['y']);
  assert.ok(requests[2].signal.aborted);
  assert.equal(live.size, 0);
  const last = previews.show('y', ['x', 'z']);
  await assert.rejects(skipped, {name: 'AbortError'});
  await requests.at(-1).answer();
  assert.equal(await last, 'blob:y#3');
  assert.deepEqual([...live], ['blob:y#3']);
});

test('a preview that failed ahead of time is asked for again once it is on screen', async () => {
  const {previews, requests, urls} = fakePreviews();
  previews.show('a', ['b']);
  await requests[0].answer();
  const shown = previews.show('b', []);
  await requests[1].answer(false);
  assert.deepEqual(urls(), ['a', 'b&prefetch=1', 'b']);
  await requests[2].answer(false);
  await assert.rejects(shown, /No preview/);
  // Nothing of it stays behind, so opening the photo again tries again.
  previews.show('b', []);
  assert.equal(requests.length, 4);
});

test('a hidden page keeps only the photo on screen and goes on when it is back', async () => {
  const {previews, requests, live, urls} = fakePreviews();
  previews.show('a', ['b', 'c']);
  await requests[0].answer();
  await requests[1].answer();
  previews.pause();
  assert.ok(requests[2].signal.aborted);
  assert.deepEqual([...live], ['blob:a#1']);
  await settle();
  assert.equal(requests.length, 3);
  previews.resume();
  await settle();
  assert.deepEqual(urls().slice(3), ['b&prefetch=1']);
  previews.clear();
  previews.resume();
  await settle();
  assert.equal(requests.length, 4);
});

test('saving data loads nothing ahead but keeps what was seen, and a video still warms its neighbors', async () => {
  let mayWarm = false;
  const {previews, requests, urls} = fakePreviews(() => mayWarm);
  previews.show('a', ['b']);
  await requests[0].answer();
  previews.show('b', ['a']);
  await requests[1].answer();
  assert.equal(await previews.show('a', ['b']), 'blob:a#1');
  assert.deepEqual(urls(), ['a', 'b']);
  mayWarm = true;
  assert.equal(previews.show('', ['b', 'c']), null);
  await settle();
  assert.deepEqual(urls().slice(2), ['c&prefetch=1']);
});
