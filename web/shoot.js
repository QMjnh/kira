/* Shoot filters, versions and actions shared by the grid and photo dialogs, and how the page writes amounts. */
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
    versionOrder, viewablePhotoFiles, defaultPhotoVersion, filterPhotos, adjacentPhoto, triageChange,
    shootNameFor, plural, bytes,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = exported;
  else root.KiraShoot = exported;
})(typeof globalThis !== 'undefined' ? globalThis : this);
