/* What the Sync page says about each place Kira keeps in step, from the facts of the last check. */
(function (root) {
  'use strict';

  const inNode = typeof module !== 'undefined' && module.exports;
  const {plural, bytes, shootNameFor} = inNode ? require('./shoot.js') : root.KiraShoot;

  const SEEN_NOW_MS = 90 * 1000; // an open Kira page on the paired device asks for news every 15 seconds, noted once a minute
  const STATES = {
    ok: 'In sync',
    todo: 'To sync',
    you: 'Needs you',
    off: 'Not connected',
    failed: 'Could not check',
    unknown: 'Not checked',
  };

  // A line is something to know, with ``needs`` when only the user can deal with it.
  const know = (text, href = '', label = '') => ({text, href, label});
  const needs = (text, href = '', label = '') => ({...know(text, href, label), needs: true});

  function row(id, title, lines, steps = [], state = '') {
    const settled = !steps.length && !lines.some((line) => line.needs);
    state ||= settled ? 'ok' : steps.some((step) => !step.optional) ? 'todo' : 'you';
    return {id, title, state, label: STATES[state], lines, steps};
  }

  function describeChange({name, added, changed, missing}) {
    const parts = [added && `${added} new`, changed && `${changed} changed`, missing && `${missing} gone`];
    return `${name}: ${parts.filter(Boolean).join(', ')}`;
  }

  function libraryRow({error, online, root: folder, changes = [], missing = 0, restorable = 0, review = 0}, drive) {
    const title = 'Library folder';
    if (!online) return row('library', title, [needs(`Connect the drive with ${folder}, then check again.`)]);
    if (error) return row('library', title, [know(error)], [], 'failed');
    const lines = [];
    const steps = [];
    const edited = changes.filter((change) => !change.gone);
    if (edited.length) {
      const more = edited.length > 3 ? ` and ${edited.length - 3} more` : '';
      steps.push({
        step: 'folders',
        key: 'folders',
        text: `File changes in ${plural(edited.length, 'shoot folder')}`,
        detail: edited.slice(0, 3).map(describeChange).join(' · ') + more,
      });
    }
    if (restorable && drive?.connected) {
      steps.push({
        step: 'restore',
        key: 'restore',
        optional: true,
        text: `Bring back ${plural(restorable, 'missing file')} from Google Drive`,
        detail: 'Leave this off if you deleted them on purpose.',
      });
    }
    const lost = missing - (drive?.connected ? restorable : 0);
    if (lost > 0) lines.push(know(`${plural(lost, 'file is', 'files are')} missing here and cannot be brought back from Drive.`));
    for (const change of changes.filter((item) => item.gone)) {
      lines.push(needs(`The folder of “${change.name}” is gone. Put it back, or delete the shoot in Kira.`, `#shoot/${change.shoot_id}`, 'Open'));
    }
    if (review) lines.push(needs(`${plural(review, 'file waits', 'files wait')} for you to say what they belong to.`, '#review', 'Review'));
    if (!lines.length && !steps.length) lines.push(know('Every shoot folder matches what Kira knows.'));
    return row('library', title, lines, steps);
  }

  function driveRows({error, found = []}) {
    if (error) return [row('drives', 'Memory cards', [know(error)], [], 'failed')];
    if (!found.length) {
      return [{...row('drives', 'Memory cards', [know('Plug in a card and check again to import from it.')], [], 'off'), label: 'None plugged in'}];
    }
    return found.map(({path, name, photos, backups}) => {
      const lines = [];
      const steps = [];
      if (photos?.new) {
        steps.push({
          step: 'card',
          key: `card ${path}`,
          path,
          text: `Import ${plural(photos.new, 'new photo or video', 'new photos and videos')} into`,
          name: shootNameFor(photos.first, photos.last),
        });
      } else if (photos && !photos.error) {
        lines.push(know(photos.total ? `Kira has imported everything on it, ${plural(photos.total, 'photo or video', 'photos and videos')}.` : 'No photos or videos on it.'));
      }
      for (const {all_jpegs: allJpegs, behind} of backups) {
        const zip = allJpegs ? 'backup ZIP with all JPEGs' : 'backup ZIP';
        const zips = allJpegs ? 'backup ZIPs with all JPEGs' : 'backup ZIPs';
        if (behind) steps.push({step: 'backup', key: `backup ${path} ${allJpegs}`, path, all_jpegs: allJpegs, text: `Update ${plural(behind, zip, zips)}`});
        else lines.push(know(`Its ${zips} are up to date.`));
      }
      if (photos?.error) return row(`drive ${path}`, name, [know(photos.error), ...lines], steps, 'failed');
      return row(`drive ${path}`, name, lines, steps);
    });
  }

  function ipadRow({to_send: toSend, waiting, out, replace, seen_at: seenAt}, {network, now, when}) {
    const title = 'Mobile';
    const off = (text, label) => row('ipad', title, [know(text, '#ipad', label)], [], 'off');
    if (!network) {
      return waiting
        ? row('ipad', title, [needs(`${plural(waiting, 'photo waits', 'photos wait')} for the device, but mobile access is off.`, '#ipad', 'Turn it on')])
        : off('Mobile access is off.', 'Turn it on');
    }
    if (!seenAt && !waiting && !out && !toSend) return off('No phone or tablet has connected yet.', 'Pair it');
    const lines = [];
    const steps = [];
    if (toSend) {
      steps.push({
        step: 'ipad',
        key: 'ipad',
        text: `Queue ${plural(toSend, 'photo')} marked To edit`,
        detail: 'No edit yet, and never sent to the device.',
      });
    }
    if (waiting) lines.push(needs(`${plural(waiting, 'photo is', 'photos are')} ready. On the device, open Kira and tap the import button.`));
    if (replace) lines.push(needs(`${plural(replace, 'edit')} can replace the original in Apple Photos. On the device, open Kira and tap Update Photos.`));
    if (out) lines.push(know(`${plural(out, 'photo has', 'photos have')} no edit back yet. Share finished ones to Send to Kira.`, '#ipad', 'See which'));
    const connected = seenAt && now - Date.parse(seenAt) < SEEN_NOW_MS;
    lines.push(know(connected ? 'Connected now.' : seenAt ? `Last connected ${when(seenAt)}.` : 'Not connected since Kira started keeping track.'));
    lines.push(know('Kira cannot look inside the paired device. Edits you have not sent yet do not show up here.'));
    const result = row('ipad', title, lines, steps);
    return result.state === 'ok' ? {...result, label: 'Nothing waiting'} : result;
  }

  // Edits still to be filed have to be uploaded afterwards, although nothing is pending yet.
  const FOLLOW_UP = 'Includes edits found in the shoot folders.';

  function googleDriveRow({error, connected, signed_out: signedOut, pending, pending_bytes: size, backed_up: done}, edits) {
    const title = 'Google Drive';
    if (signedOut) return row('drive', title, [needs('Google signed Kira out.', '#cloud', 'Connect again')]);
    if (error) return row('drive', title, [know(error)], [], 'failed');
    if (!connected) return row('drive', title, [know('Kira can keep a ZIP of each shoot’s Finals there.', '#cloud', 'Connect')], [], 'off');
    const lines = done ? [know(`${plural(done, 'shoot ZIP on Drive is', 'shoot ZIPs on Drive are')} up to date.`)] : [];
    const steps = [];
    if (pending || edits) {
      steps.push({
        step: 'drive',
        key: 'drive',
        text: pending ? `Back up ${plural(pending, 'shoot ZIP')} (${bytes(size)})` : 'Back up new edits',
        detail: edits ? FOLLOW_UP : '',
      });
    } else if (!done) {
      lines.push(know('Nothing to back up yet. Photos go there once they have a Final.'));
    }
    return row('drive', title, lines, steps);
  }

  function googlePhotosRow(facts, edits) {
    const title = 'Google Photos';
    const {error, connected, web, finals, pending, albums} = facts;
    if (facts.signed_out) return row('photos', title, [needs('Google signed Kira out.', '#cloud', 'Connect again')]);
    if (error) return row('photos', title, [know(error)], [], 'failed');
    if (!connected && !web && !facts.web_expired) {
      return row('photos', title, [know('Kira can add your Finals there.', '#cloud', 'Connect')], [], 'off');
    }
    const lines = [];
    const steps = [];
    if (facts.web_expired) lines.push(needs('The Photos web sign-in ran out, so albums and exact copies were not checked.', '#cloud', 'Sign in again'));
    if (connected && (pending || albums || edits)) {
      const parts = [pending && `Upload ${plural(pending, 'Final')}`, albums && `update ${plural(albums, 'album')}`].filter(Boolean).join(' and ');
      steps.push({
        step: 'photos',
        key: 'photos',
        text: parts ? parts[0].toUpperCase() + parts.slice(1) : 'Upload new edits',
        detail: edits ? FOLLOW_UP : '',
      });
    } else if (pending || albums) {
      lines.push(needs(`${plural(pending || albums, pending ? 'Final is' : 'album is', pending ? 'Finals are' : 'albums are')} behind. Kira needs permission to add photos.`, '#cloud', 'Connect'));
    } else if (finals) {
      lines.push(know(web ? `Google Photos has ${plural(finals - facts.waiting_for_ipad - facts.indexing - facts.unconfirmed, 'Final')}.` : `Kira uploaded ${plural(finals, 'Final')}. Without Photos web it cannot see whether they are still there.`));
    }
    if (facts.waiting_for_ipad) lines.push(needs(`${plural(facts.waiting_for_ipad, 'mobile edit is', 'mobile edits are')} not there yet. The device uploads an edit once you save it to Apple Photos.`));
    if (facts.indexing) lines.push(know(`${plural(facts.indexing, 'new upload does', 'new uploads do')} not show there yet. Check again later to add ${facts.indexing === 1 ? 'it' : 'them'} to the albums.`));
    if (facts.unconfirmed) lines.push(know(`${plural(facts.unconfirmed, 'Final was', 'Finals were')} there before and cannot be found now. Kira does not upload them again.`));
    if (facts.unsupported) lines.push(know(`${plural(facts.unsupported, 'Final is a RAW file or video', 'Finals are RAW files or videos')}, which Kira does not upload.`));
    if (facts.phone_missing) lines.push(know(`${plural(facts.phone_missing, 'phone photo')} in the library ${facts.phone_missing === 1 ? 'has' : 'have'} no copy in Google Photos.`));
    if (facts.new) lines.push(needs(`${plural(facts.new, 'new item')} in Google Photos ${facts.new === 1 ? 'is' : 'are'} not in Kira, ${facts.missing} in all.`, '#import/google', 'Choose what to import'));
    else if (facts.missing) lines.push(know(`${plural(facts.missing, 'item')} in Google Photos ${facts.missing === 1 ? 'is' : 'are'} not in Kira.`, '#import/google', 'Import'));
    if (!lines.length && !steps.length) lines.push(know('Nothing to upload yet. Photos go there once they have a Final.'));
    return row('photos', title, lines, steps);
  }

  // ``context`` has what the check itself cannot know: {network, now, when}.
  function syncRows(report, context) {
    const {library, drives, ipad, drive, photos} = report;
    const unknown = (id, title) => row(id, title, [], [], 'unknown');
    const edits = Boolean(library?.changes?.some((change) => !change.gone));
    return [
      library ? libraryRow(library, drive) : unknown('library', 'Library folder'),
      ...(drives ? driveRows(drives) : [unknown('drives', 'Memory cards')]),
      ipad ? ipadRow(ipad, context) : unknown('ipad', 'Mobile'),
      drive ? googleDriveRow(drive, edits) : unknown('drive', 'Google Drive'),
      photos ? googlePhotosRow(photos, edits) : unknown('photos', 'Google Photos'),
    ];
  }

  // Which part of a check or run a row belongs to. Each plugged-in drive has its own row.
  const areaOf = ({id}) => (id.startsWith('drive ') ? 'drives' : id);

  function attention(rows) {
    return rows.reduce((count, {lines, steps}) => count + steps.length + lines.filter((line) => line.needs).length, 0);
  }

  // How a row reads while a run works through the chosen steps. ``done`` holds the keys of finished ones.
  function progressLabel(item, chosen, done) {
    const steps = item.steps.filter(chosen);
    if (!steps.length) return item.label;
    return steps.every((step) => done.has(step.key)) ? 'Done' : 'Waiting';
  }

  function headline(rows) {
    const steps = rows.flatMap((item) => item.steps).length;
    const waiting = attention(rows) - steps;
    const failed = rows.filter((item) => item.state === 'failed').map((item) => item.title);
    const parts = [
      steps && `Kira can sync ${plural(steps, 'thing')}.`,
      waiting && `${plural(waiting, 'thing needs', 'things need')} you.`,
      failed.length && `Could not check ${failed.join(' and ')}.`,
    ].filter(Boolean);
    return parts.join(' ') || 'Everything is in sync.';
  }

  const exported = {syncRows, areaOf, attention, headline, progressLabel};
  if (inNode) module.exports = exported;
  else root.KiraSync = exported;
})(typeof globalThis !== 'undefined' ? globalThis : this);
