const {test} = require('node:test');
const assert = require('node:assert/strict');
const {syncRows, areaOf, attention, headline, progressLabel} = require('../web/sync.js');

const now = Date.parse('2026-12-24T12:00:00Z');
const context = {network: true, now, when: () => 'yesterday'};
const settled = {
  library: {online: true, root: 'G:\\photos', changes: [], missing: 0, restorable: 0, review: 0},
  drives: {found: []},
  ipad: {to_send: 0, waiting: 0, out: 0, replace: 0, seen_at: '2026-12-24T11:59:30Z'},
  drive: {connected: true, signed_out: false, pending: 0, pending_bytes: 0, backed_up: 3},
  photos: {connected: true, signed_out: false, web: true, web_expired: false, finals: 9, pending: 0, albums: 0, waiting_for_ipad: 0, indexing: 0, unconfirmed: 0, unsupported: 0, phone_missing: 0, missing: 0, new: 0},
};
const rowsFor = (changes = {}, extra = {}) => {
  const report = structuredClone(settled);
  for (const [area, facts] of Object.entries(changes)) Object.assign(report[area], facts);
  return syncRows(report, {...context, ...extra});
};
const rowFor = (id, changes, extra) => rowsFor(changes, extra).find((row) => row.id === id);
const textOf = (row) => [...row.steps.map((step) => step.text), ...row.lines.map((line) => line.text)].join(' ');

test('everything settled reads as in sync, and an unplugged card slot is no problem', () => {
  const rows = rowsFor();
  assert.deepEqual(rows.map((row) => row.state), ['ok', 'off', 'ok', 'ok', 'ok']);
  assert.equal(headline(rows), 'Everything is in sync.');
  assert.equal(attention(rows), 0);
  assert.match(textOf(rows[2]), /Connected now/);
  assert.match(textOf(rows[2]), /cannot look inside the paired device/);
});

test('before a check nothing claims to be in sync', () => {
  assert.ok(syncRows({}, context).every((row) => row.state === 'unknown'));
});

test('new edits in a folder also bring up the backup and upload they lead to', () => {
  const edits = {library: {changes: [{shoot_id: 's', name: 'NYC', added: 2, changed: 1, missing: 0, gone: false}]}};
  const rows = rowsFor(edits);
  assert.deepEqual(rows.flatMap((row) => row.steps.map((step) => step.step)), ['folders', 'drive', 'photos']);
  assert.equal(rows[0].steps[0].detail, 'NYC: 2 new, 1 changed');
  assert.match(headline(rows), /^Kira can sync 3 things\.$/);
  const offline = rowsFor({...edits, drive: {connected: false}, photos: {connected: false, web: false}});
  assert.deepEqual(offline.flatMap((row) => row.steps.map((step) => step.step)), ['folders']);
});

test('missing files are offered for restoring but never ticked for the user', () => {
  const lost = {library: {missing: 3, restorable: 2}};
  const row = rowFor('library', lost);
  assert.equal(row.state, 'you');
  assert.deepEqual(row.steps.map(({step, optional}) => [step, optional]), [['restore', true]]);
  assert.match(textOf(row), /1 file is missing here/);
  const disconnected = rowFor('library', {...lost, drive: {connected: false}});
  assert.equal(disconnected.steps.length, 0);
  assert.match(textOf(disconnected), /3 files are missing here/);
});

test('each plugged-in drive has its own row, with a shoot name suggested for new photos', () => {
  const found = [
    {path: 'E:\\', name: 'SONY (E:)', photos: {total: 9, new: 4, first: '2026-12-20', last: '2026-12-24'}, backups: [{all_jpegs: false, behind: 1}]},
    {path: 'F:\\', name: 'Old (F:)', photos: {total: 7, new: 0, first: null, last: null}, backups: []},
    {path: 'H:\\', name: 'Bad (H:)', photos: {error: 'Could not read H:\\'}, backups: []},
    {path: 'I:\\', name: 'Disk (I:)', photos: null, backups: [{all_jpegs: true, behind: 0}]},
  ];
  const rows = rowsFor({drives: {found}}).filter((row) => areaOf(row) === 'drives');
  assert.deepEqual(rows.map((row) => row.state), ['todo', 'ok', 'failed', 'ok']);
  assert.deepEqual(rows[0].steps.map(({step, path, name}) => [step, path, name]), [['card', 'E:\\', '2026-12'], ['backup', 'E:\\', undefined]]);
  assert.match(textOf(rows[1]), /imported everything on it, 7 photos and videos/);
  assert.match(headline(rows), /Could not check Bad \(H:\)\./);
  assert.equal(new Set(rows.flatMap((row) => row.steps.map((step) => step.key))).size, 2);
});

test('what only the device can do is asked of the user, not offered as a step', () => {
  const row = rowFor('ipad', {ipad: {waiting: 2, replace: 1, out: 4, seen_at: '2026-12-23T08:00:00Z'}});
  assert.deepEqual([row.state, row.steps.length], ['you', 0]);
  assert.match(textOf(row), /2 photos are ready.*1 edit can replace.*4 photos have no edit back yet.*Last connected yesterday/);
  assert.equal(rowFor('ipad', {ipad: {to_send: 3}}).steps[0].text, 'Queue 3 photos marked To edit');
  assert.equal(rowFor('ipad', {}, {network: false}).state, 'off');
  assert.equal(rowFor('ipad', {ipad: {waiting: 1}}, {network: false}).state, 'you');
  assert.equal(rowFor('ipad', {ipad: {seen_at: ''}}).state, 'off');
});

test('Google rows tell never connected, signed out and out of reach apart', () => {
  for (const id of ['drive', 'photos']) {
    assert.equal(rowFor(id, {[id]: {connected: false, web: false}}).state, 'off');
    assert.equal(rowFor(id, {[id]: {connected: false, signed_out: true, error: 'Google signed Kira out.'}}).state, 'you');
    const failed = rowFor(id, {[id]: {error: 'Could not reach Google', pending: 2}});
    assert.deepEqual([failed.state, failed.steps.length], ['failed', 0]);
  }
  assert.equal(rowFor('drive', {drive: {pending: 2, pending_bytes: 3 * 1024 ** 3}}).steps[0].text, 'Back up 2 shoot ZIPs (3.0 GB)');
});

test('Google Photos separates uploads, albums and what is the user’s to decide', () => {
  const step = (facts) => rowFor('photos', {photos: facts}).steps[0]?.text;
  assert.equal(step({pending: 1, albums: 2}), 'Upload 1 Final and update 2 albums');
  assert.equal(step({albums: 1}), 'Update 1 album');
  const fresh = rowFor('photos', {photos: {new: 2, missing: 30}});
  assert.deepEqual([fresh.state, fresh.steps.length, fresh.lines.at(-1).href], ['you', 0, '#import/google']);
  // Phone photos the user never meant to import are worth knowing about, but not a task.
  assert.equal(rowFor('photos', {photos: {new: 0, missing: 30}}).state, 'ok');
  const readOnly = rowFor('photos', {photos: {connected: false, pending: 3}});
  assert.deepEqual([readOnly.state, readOnly.steps.length], ['you', 0]);
  const expired = rowFor('photos', {photos: {web: false, web_expired: true, pending: 1}});
  assert.deepEqual([expired.state, expired.steps.length], ['todo', 1]);
  assert.match(textOf(expired), /sign-in ran out/);
  assert.match(textOf(rowFor('photos', {photos: {web: false}})), /cannot see whether they are still there/);
  const indexing = rowFor('photos', {photos: {indexing: 1}});
  assert.equal(indexing.state, 'ok');
  assert.match(textOf(indexing), /has 8 Finals.*1 new upload does not show there yet/);
});

test('an unplugged library drive says so and leaves the rest unchecked', () => {
  const rows = syncRows({library: {online: false, root: 'G:\\photos'}}, context);
  assert.deepEqual(rows.map((row) => row.state), ['you', 'unknown', 'unknown', 'unknown', 'unknown']);
  assert.match(textOf(rows[0]), /Connect the drive with G:\\photos/);
});

test('a run marks each row waiting, then done, and leaves unticked ones as they were', () => {
  const changes = [{shoot_id: 's', name: 'NYC', added: 1, changed: 0, missing: 0, gone: false}];
  const row = rowFor('library', {library: {missing: 1, restorable: 1, changes}});
  const ticked = (step) => !step.optional;
  assert.equal(progressLabel(row, ticked, new Set()), 'Waiting');
  assert.equal(progressLabel(row, () => true, new Set(['folders'])), 'Waiting');
  assert.equal(progressLabel(row, ticked, new Set(['folders'])), 'Done');
  assert.equal(progressLabel(row, () => false, new Set()), 'To sync');
});
