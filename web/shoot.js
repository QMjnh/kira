/* Shoot filters, versions, actions and previews shared by the grid and photo dialogs, and how the page writes amounts. */
(function (root) {
  'use strict';

  const plural = (count, word, many = `${word}s`) => `${count} ${count === 1 ? word : many}`;
  const bytes = (value) => {
    if (!value) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    const index = Math.min(units.length - 1, Math.floor(Math.log(value) / Math.log(1024)));
    return `${(value / 1024 ** index).toFixed(index ? 1 : 0)} ${units[index]}`;
  };

  const isVideoName = (name) => /\.(3g2|3gp|avi|m2ts|m4v|mkv|mov|mp4|mpe?g|mts|webm|wmv)$/i.test(name);
  const TO_EDIT_TAG = 'to-edit';
  const VERSION_ORDER = {original: 0, live: 1, edit: 2, project: 3, sidecar: 4, copy: 5};
  const isToEdit = (photo) => (photo.tags || []).some((tag) => tag.toLowerCase() === TO_EDIT_TAG);
  const photoFormats = (photo) => [...new Set(photo.files.filter((f) => f.role === 'original').map((f) => f.name.split('.').pop().toUpperCase()))].join('+');
  const canQuickEditFile = (photo, file) => Boolean(file && !file.missing && photo.kind !== 'video' && !isVideoName(file.name));
  const finalButtonState = (photo, file) => {
    const finalable = Boolean(file && ['original', 'edit'].includes(file.role) && photo.kind !== 'video');
    const isPinnedFinal = Boolean(file && photo.final === file.name && photo.final_pinned);
    const hasEdits = photo.files.some((f) => f.role === 'edit' && !f.missing);
    const label = isPinnedFinal
      ? (hasEdits ? 'Unpin Final' : 'Remove Final')
      : (photo.final === file?.name ? 'Keep as Final' : 'Make Final');
    return {finalable, isPinnedFinal, label, className: isPinnedFinal ? 'quiet-button small' : 'primary-button small'};
  };

  const versionOrder = (a, b) => (VERSION_ORDER[a.role] ?? 9) - (VERSION_ORDER[b.role] ?? 9) || (a.edit || 0) - (b.edit || 0);
  const viewablePhotoFiles = (photo) => photo.files
    .filter((f) => ['original', 'live', 'edit', 'copy'].includes(f.role))
    .sort(versionOrder);
  const defaultPhotoVersion = (photo) => photo.final || photo.cover || viewablePhotoFiles(photo)[0]?.name || photo.files[0]?.name;

  function filterPhotos(photos, filter) {
    return photos.filter((photo) => {
      if (filter === 'rejected') return photo.rejected;
      if (photo.rejected) return false;
      if (filter === 'to-edit') return isToEdit(photo);
      if (filter === 'edited' || filter === 'unedited') {
        return photo.files.some((f) => f.role === 'edit') === (filter === 'edited');
      }
      return true;
    });
  }

  function adjacentPhoto(photos, photo, step, skipVideos = false) {
    let index = photos.indexOf(photo);
    if (index < 0) return;
    for (index += step; photos[index]; index += step) {
      if (!skipVideos || photos[index].kind !== 'video') return photos[index];
    }
  }

  // The two stills on each side, nearest first and the way the user is going before the way back.
  function nearbyPhotos(photos, photo, step) {
    const found = [];
    let ahead = photo;
    let behind = photo;
    for (let distance = 0; distance < 2; distance += 1) {
      ahead = ahead && adjacentPhoto(photos, ahead, step, true);
      behind = behind && adjacentPhoto(photos, behind, -step, true);
      found.push(ahead, behind);
    }
    return found.filter(Boolean);
  }

  // Keeps the preview on screen and the ones around it in memory, since Kira tells browsers not to store them.
  // ``mayWarm`` says whether previews that are not on screen may load right now.
  function previewWindow({
    mayWarm = () => true,
    request = (url, options) => fetch(url, options),
    createUrl = (blob) => URL.createObjectURL(blob),
    revokeUrl = (src) => URL.revokeObjectURL(src),
  } = {}) {
    const held = new Map();
    let current = '';
    let nearby = [];
    let turn = 0;

    function drop(url) {
      const entry = held.get(url);
      held.delete(url);
      entry.abort.abort();
      if (entry.src) revokeUrl(entry.src);
    }

    function load(url, ahead) {
      const entry = {src: '', ahead, abort: new AbortController()};
      const {signal} = entry.abort;
      entry.ready = (async () => {
        const response = await request(ahead ? `${url}&prefetch=1` : url, {signal, priority: ahead ? 'low' : 'high'});
        if (!response.ok) throw new Error('No preview for this file.');
        const blob = await response.blob();
        signal.throwIfAborted();
        entry.src = createUrl(blob);
        return entry.src;
      })();
      entry.ready.catch(() => { if (held.get(url) === entry) held.delete(url); });
      held.set(url, entry);
      return entry;
    }

    async function open(url) {
      const entry = held.get(url);
      if (entry?.ahead) {
        try { return await entry.ready; } catch (error) {
          // Loading it ahead failed, so ask again now that it is on screen.
          if (entry.abort.signal.aborted || current !== url) throw error;
        }
      }
      return (held.get(url) || load(url, false)).ready;
    }

    // One at a time, so the nearest come first and the drive stays free for the photo on screen.
    async function warm(ready) {
      const mine = ++turn;
      try { await ready; } catch { /* the viewer says so */ }
      for (const url of nearby) {
        if (mine !== turn || !mayWarm()) return;
        try { await (held.get(url) || load(url, true)).ready; } catch { /* asked again once it is on screen */ }
      }
    }

    function pause() {
      turn += 1;
      for (const url of [...held.keys()]) if (url !== current) drop(url);
    }

    return {
      // Resolves to an image source for ``url``. Without one, as for a video, only the photos around it load.
      show(url, urls) {
        current = url;
        nearby = urls;
        const waiting = url && !held.get(url)?.src;
        for (const [other, entry] of [...held]) {
          if (other !== url && (!urls.includes(other) || (waiting && !entry.src))) drop(other);
        }
        const ready = url ? open(url) : null;
        warm(ready);
        return ready;
      },
      // Leaves only the photo on screen until ``resume``.
      pause,
      resume() { warm(held.get(current)?.ready); },
      clear() {
        current = '';
        nearby = [];
        pause();
      },
    };
  }

  // Advance only if the action removes the current photo from the grid.
  function triageChange(photo, action, filter) {
    if (action === 'reject') {
      const value = !photo.rejected;
      return {value, leavesFilter: (filter === 'rejected') !== value};
    }
    const value = !isToEdit(photo);
    return {value, leavesFilter: filter === 'to-edit' && !value};
  }

  // A name for a new shoot from its first and last day ("2026-12-24"), exact only when they are close together.
  function shootNameFor(first, last) {
    if (!first || first === last) return first || '';
    const [from, to] = [first.slice(0, 7), last.slice(0, 7)];
    return from === to ? from : `${from} to ${to}`;
  }

  const isRaw = (name) => /\.(3fr|arw|cr2|cr3|crw|dng|erf|iiq|kdc|mef|mos|mrw|nef|nrw|orf|pef|raf|rw2|rwl|sr2|srf|srw|x3f)$/i.test(name);
  const isMedia = (file) => ['photo', 'video'].includes(file.kind);

  // One card per capture, like a shoot: IMG_1234.HEIC, .MOV and .AAE side by side are one item.
  function driveGroups(files) {
    const groups = new Map();
    for (const file of files) {
      const stem = file.name.replace(/\.[^.]+$/, '');
      const key = `${file.folder || ''}/${stem}`.toLowerCase();
      if (!groups.has(key)) groups.set(key, {stem, folder: file.folder || '', files: []});
      groups.get(key).files.push(file);
    }
    const rank = (file) => (file.kind === 'photo' ? (isRaw(file.name) ? 1 : 0) : file.kind === 'video' ? 2 : 3);
    return [...groups.values()].map((group) => {
      const media = group.files.filter(isMedia);
      const cover = [...group.files].sort((a, b) => rank(a) - rank(b))[0];
      return {
        ...group,
        cover: isMedia(cover) ? cover : null,
        video: media.length > 0 && media.every((file) => file.kind === 'video'),
        size: group.files.reduce((total, file) => total + file.size, 0),
        inLibrary: media.filter((file) => file.library),
        missing: media.filter((file) => file.checked && !file.library),
        duplicates: group.files.filter((file) => file.duplicate_of),
        copies: Math.max(0, ...group.files.map((file) => file.copies || 0)),
        unchecked: group.files.some((file) => !file.checked),
      };
    });
  }

  const exported = {
    TO_EDIT_TAG, isMedia, driveGroups, isToEdit, photoFormats, isVideoName, canQuickEditFile, finalButtonState,
    versionOrder, viewablePhotoFiles, defaultPhotoVersion, filterPhotos, adjacentPhoto, nearbyPhotos, previewWindow,
    triageChange, shootNameFor, plural, bytes,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = exported;
  else root.KiraShoot = exported;
})(typeof globalThis !== 'undefined' ? globalThis : this);
