(() => {
  'use strict';

  const state = {
    token: localStorage.getItem('kira-token') || '',
    desktop: false,
    bootstrap: null,
    library: null,
    shoot: null,
    filter: 'kept',
    selected: new Set(),
    gridPhotos: [],
    photoId: null,
    get photo() { return photoById(this.photoId); },
    photoShowQuickEdit: true,
    anchor: null,
    version: null,
    cleanup: [],
    cleanupChosen: new Set(),
    watched: new Map(),
    browseTarget: null,
    browsePath: '',
    drive: null,
    drivePath: localStorage.getItem('kira-drive') || '',
    driveFilter: 'all',
    driveDeep: localStorage.getItem('kira-drive-deep') === '1',
    driveLimit: 0,
    gp: null,
    gpMonth: '',
    gpFilter: '',
    gpLimit: 0,
    update: null,
    compare: {
      source: 'shoot',
      shootId: null,
      items: [],
      layout: 'all',
      slots: [0, 1],
      activeSlot: 0,
      focus: 0,
      sync: true,
      showQuickEdits: true,
      view: {zoom: 1, x: 0, y: 0},
    },
    quickEdit: {
      shootId: null,
      photoId: null,
      version: null,
      draft: null,
      saved: null,
      img: null,
      loadToken: 0,
      showOriginal: false,
      previewCrop: false,
      aspectMode: 'free',
      aspectFlipped: false,
      saveTimer: null,
      savePromise: null,
    },
  };

  const el = (id) => document.getElementById(id);
  const topmostDialog = () => [...document.querySelectorAll('dialog[open]')].at(-1) || null;
  const {
    TO_EDIT_TAG, isMedia, driveGroups, isToEdit, photoFormats, isVideoName, canQuickEditFile, finalButtonState,
    versionOrder, viewablePhotoFiles, defaultPhotoVersion, filterPhotos, adjacentPhoto, nearbyPhotos, previewWindow,
    triageChange, shootNameFor, plural, bytes,
  } = KiraShoot;
  const photoById = (id) => state.shoot?.byId.get(id);
  const views = ['pair', 'setup', 'library', 'sync', 'shoot', 'import', 'drives', 'review', 'ipad', 'received', 'cloud'];
  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const when = (iso) => (iso ? new Date(iso).toLocaleString() : 'never');
  // Capture times come in camera format ("2026:07:04 10:00:00", local time); timestamps come as ISO 8601.
  const captureDate = (value) => {
    const match = /^(\d{4})[:-](\d\d)[:-](\d\d)[ T](\d\d):(\d\d):(\d\d)/.exec(value || '');
    if (!match) return null;
    const [, y, mo, d, h, mi, sec] = match.map(Number);
    // Preserve camera wall time even during a DST gap on the viewing device.
    return new Date(Date.UTC(y, mo - 1, d, h, mi, sec));
  };
  const day = (value) => captureDate(value)?.toLocaleDateString(undefined, {timeZone: 'UTC'}) ?? '';
  const captureLabel = (value) => captureDate(value)?.toLocaleString(undefined, {timeZone: 'UTC'});

  // ``action`` ({label, run}) adds a button, such as Undo, and keeps the toast up longer.
  function toast(message, isError = false, action = null) {
    const node = el('toast');
    // An open modal dialog makes the rest of the page inert, so the toast goes inside the topmost one.
    (topmostDialog() || document.body).append(node);
    node.textContent = message;
    if (action) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'toast-action';
      button.textContent = action.label;
      button.addEventListener('click', () => { node.classList.add('hidden'); guarded(null, action.run); });
      node.append(button);
    }
    node.classList.toggle('error', isError);
    node.classList.remove('hidden');
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => node.classList.add('hidden'), isError || action ? 7000 : 3500);
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (state.token) headers.set('X-Kira-Token', state.token);
    if (options.body && typeof options.body === 'string' && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
    const response = await fetch(path, {...options, headers});
    const text = await response.text();
    let payload = {};
    try { payload = text ? JSON.parse(text) : {}; } catch { payload = {error: text}; }
    if (!response.ok) {
      const error = new Error(payload.error || `Request failed (${response.status})`);
      error.status = response.status;
      error.suggestion = payload.suggestion;
      throw error;
    }
    return payload;
  }
  const post = (path, body = {}) => api(path, {method: 'POST', body: JSON.stringify(body)});
  const withToken = (path) => `${path}${path.includes('?') ? '&' : '?'}token=${encodeURIComponent(state.token)}`;
  const fileUrl = (shootId, photoId, name, suffix = '') => withToken(`/api/shoots/${shootId}/photos/${photoId}/${encodeURIComponent(name)}${suffix}`);
  const previewUrl = (shootId, photoId, name, size = 480, qe = '') => fileUrl(shootId, photoId, name, `/preview?size=${size}${qe ? `&qe=${encodeURIComponent(qe)}` : ''}`);

  async function guarded(button, work) {
    if (button) button.disabled = true;
    try { return await work(); } catch (error) { toast(error.message, true); return null; } finally { if (button) button.disabled = false; }
  }

  // -- Navigation -------------------------------------------------------------------

  function show(view) {
    views.forEach((name) => el(`view-${name}`).classList.toggle('hidden', name !== view));
    const section = {shoot: 'library', received: 'ipad'}[view] || view;
    document.querySelectorAll('#nav a').forEach((link) => link.classList.toggle('active', link.dataset.view === section));
  }

  async function route() {
    if (!state.token) return show('pair');
    if (!state.library) await loadLibrary();
    el('nav').classList.toggle('hidden', !state.library.configured);
    if (!state.library.configured) return showSetup();
    // Keep existing Google Photos bookmarks on the unified Import page.
    if (location.hash === '#gphotos') history.replaceState(null, '', '#import/google');
    const [view, arg] = (location.hash.slice(1) || 'library').split('/');
    if (view === 'shoot' && arg) { show('shoot'); return openShoot(arg); }
    if (!views.includes(view) || view === 'pair' || view === 'setup') return show('library');
    show(view);
    if (view === 'library') renderLibrary();
    if (view === 'sync') return showSync(arg);
    if (view === 'import') return showImport(arg);
    if (view === 'drives') loadDrive();
    if (view === 'review') loadReview();
    if (view === 'ipad') return guarded(null, loadIpad);
    if (view === 'received') return guarded(null, loadReceived);
    if (view === 'cloud') loadCloud();
  }

  // -- Start-up and pairing --------------------------------------------------------------

  function useBootstrap(bootstrap) {
    state.bootstrap = bootstrap;
    document.body.classList.toggle('photos-web', bootstrap.photos_web);
    el('photos-web-toggle').textContent = bootstrap.photos_web ? 'Turn off' : 'Turn on';
  }

  async function start() {
    const pairingSecret = new URLSearchParams(location.search).get('pair');
    try {
      const response = await fetch('/api/bootstrap');
      if (response.ok) {
        useBootstrap(await response.json());
        state.desktop = true;
        state.token = state.bootstrap.token;
        localStorage.setItem('kira-token', state.token);
      }
    } catch { /* remote devices cannot reach bootstrap */ }
    document.body.classList.toggle('is-desktop', state.desktop);
    document.body.classList.toggle('is-remote', !state.desktop);
    if (pairingSecret && !state.desktop) {
      try {
        const response = await api('/api/pair', {method: 'POST', body: JSON.stringify({secret: pairingSecret})});
        state.token = response.token;
        localStorage.setItem('kira-token', state.token);
        history.replaceState(null, '', '/#ipad');
      } catch {
        el('pair-error').textContent = 'That QR link has expired. Scan the current code shown on the desktop.';
      }
    }
    if (state.token) {
      try { await loadLibrary(); } catch (error) {
        if (error.status === 401) { localStorage.removeItem('kira-token'); state.token = ''; }
      }
    }
    setConnected(Boolean(state.token));
    await route();
    setInterval(refreshBadges, 15000);
  }

  function setConnected(connected) {
    const node = el('connection-state');
    node.classList.toggle('connected', connected);
    node.lastChild.textContent = connected ? (state.desktop ? 'This PC' : 'Paired') : 'Not paired';
  }

  el('pair-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    el('pair-error').textContent = '';
    try {
      const response = await api('/api/pair', {method: 'POST', body: JSON.stringify({code: el('pair-code').value})});
      state.token = response.token;
      localStorage.setItem('kira-token', state.token);
      setConnected(true);
      await loadLibrary();
      location.hash = 'ipad';
      route();
    } catch (error) {
      el('pair-error').textContent = error.message;
    }
  });

  window.addEventListener('hashchange', route);

  // -- Library ---------------------------------------------------------------------------

  async function loadLibrary() {
    state.library = await api('/api/library');
    updateBadges();
    return state.library;
  }

  function updateBadges() {
    const lib = state.library || {};
    setBadge('review-badge', lib.review_count);
    setBadge('ipad-badge', lib.outbox_waiting);
  }

  function setBadge(id, count) {
    const node = el(id);
    node.textContent = count || '';
    node.classList.toggle('hidden', !count);
  }

  async function refreshBadges() {
    if (!state.token || document.hidden) return;
    const previousWaiting = state.library?.outbox_waiting;
    try {
      const library = await loadLibrary();
      if (library.outbox_waiting !== previousWaiting && !el('view-ipad').classList.contains('hidden')) await loadIpad();
      if (!el('view-received').classList.contains('hidden') && !el('received-dialog').open) await loadReceived();
      if (!el('view-sync').classList.contains('hidden')) await loadSync();
      if (el('previews-dialog').open) await loadPreviewCache();
    } catch { /* offline */ }
  }

  function showSetup() {
    show('setup');
    el('setup-existing').classList.toggle('hidden', !state.bootstrap?.installed);
    const suggested = state.bootstrap?.suggested_library;
    if (!suggested || el('setup-path').value) return;
    el('setup-path').value = suggested.path;
    el('setup-space').textContent = suggested.existing
      ? 'There is already a Kira library here. Kira will open it.'
      : `Suggested because ${suggested.drive} has the most free space, ${bytes(suggested.free)}.`;
  }
  ['input', 'change'].forEach((type) => el('setup-path').addEventListener(type, () => { el('setup-space').textContent = ''; }));

  let folderInUse = ''; // the last one Kira advised against; choosing it again means the user wants it
  el('setup-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    el('setup-error').textContent = '';
    const path = el('setup-path').value;
    try {
      await post('/api/library/root', {path, anyway: path === folderInUse});
      const empty = !(await loadLibrary()).shoots.length;
      if (empty) localStorage.setItem('kira-welcome', '1');
      location.hash = empty ? 'import' : 'library';
      route();
    } catch (error) {
      el('setup-error').textContent = error.message;
      if (!error.suggestion) return;
      folderInUse = path;
      el('setup-path').value = error.suggestion;
      el('setup-space').textContent = '';
    }
  });

  el('existing-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    el('existing-error').textContent = '';
    el('existing-use').disabled = true;
    try {
      const {data_dir: folder} = await post('/api/data-folder', {path: el('existing-path').value});
      // Kira restarts on that folder, which has its own token, so load the page again once it answers.
      for (let attempt = 0; attempt < 60; attempt += 1) {
        await new Promise((resolve) => setTimeout(resolve, 500));
        const next = await fetch('/api/bootstrap').then((response) => response.json()).catch(() => null);
        if (next?.data_dir === folder) return location.reload();
      }
      throw new Error('Kira did not come back. Close it and start it again.');
    } catch (error) {
      el('existing-error').textContent = error.message;
      el('existing-use').disabled = false;
    }
  });

  function renderLibrary() {
    const lib = state.library;
    el('library-root').textContent = lib.root;
    el('library-offline').classList.toggle('hidden', lib.online);
    const welcome = state.desktop && Boolean(localStorage.getItem('kira-welcome'));
    el('next-steps').classList.toggle('hidden', !welcome);
    if (welcome) guarded(null, renderNextSteps);
    el('library-empty').classList.toggle('hidden', welcome || lib.shoots.length > 0);
    el('empty-trash').classList.toggle('hidden', !lib.trash_count);
    el('empty-trash').textContent = `Empty trash (${plural(lib.trash_count || 0, 'file')})`;
    el('shoot-grid').innerHTML = lib.shoots.map((shoot) => {
      const cover = shoot.cover ? `<img loading="lazy" src="${previewUrl(shoot.id, shoot.cover.photo_id, shoot.cover.file, 480, shoot.cover.quick_edit_hash)}" alt="">` : '<div class="no-cover"></div>';
      const dates = shoot.first_capture ? `${day(shoot.first_capture)}${day(shoot.last_capture) !== day(shoot.first_capture) ? ` – ${day(shoot.last_capture)}` : ''}` : shoot.year;
      return `<a class="shoot-card" href="#shoot/${shoot.id}">${cover}<div class="shoot-card-body"><b>${escapeHtml(shoot.name)}</b><span class="muted">${escapeHtml(dates)}</span><span class="muted">${plural(shoot.photo_count, 'photo')}${shoot.to_edit_count ? ` · ${shoot.to_edit_count} to edit` : ''} · ${shoot.edited_count} edited</span></div></a>`;
    }).join('');
  }

  // What a new user can do next. It goes away once everything is done, or when they hide it.
  async function renderNextSteps() {
    const {account} = await api('/api/google/status');
    const done = {import: state.library.shoots.length > 0, ipad: state.bootstrap.network, cloud: account.connected};
    document.querySelectorAll('[data-step]').forEach((step) => {
      step.classList.toggle('done', done[step.dataset.step]);
      step.classList.toggle('hidden', step.dataset.step === 'cloud' && !account.configured);
    });
    if (document.querySelector('[data-step]:not(.done):not(.hidden)')) return;
    localStorage.removeItem('kira-welcome');
  }
  el('next-steps-hide').addEventListener('click', () => {
    localStorage.removeItem('kira-welcome');
    renderLibrary();
  });

  el('empty-trash').addEventListener('click', () => guarded(el('empty-trash'), async () => {
    if (!confirm(`Permanently erase ${plural(state.library.trash_count, 'file')} in the library's _trash folder? This cannot be undone.`)) return;
    const result = await post('/api/trash/empty', {confirm: true});
    toast(`Erased ${plural(result.removed, 'file')}`);
    await loadLibrary();
    renderLibrary();
  }));

  // Saved previews: four caches on the library drive, each managed on its own.
  const PREVIEW_BUCKETS = {
    grid: {name: 'Grid tiles', refill: 'Refills while the drive is idle'},
    large: {name: 'Large previews', refill: 'Refills as you open photos'},
    google_grid: {name: 'Google Photos grid', refill: 'Refills as you browse'},
    google_large: {name: 'Google Photos large previews', refill: 'Refills as you open photos'},
  };
  let previewCacheRequest = 0;
  let previewCacheBusy = false;

  function renderPreviewCache(cache) {
    el('previews-path').textContent = cache?.path || '';
    el('previews-offline').classList.toggle('hidden', !cache || cache.online);
    el('previews-list').querySelectorAll('li').forEach((row) => {
      const {bucket} = row.dataset;
      const stats = cache?.buckets[bucket];
      row.querySelector('.preview-usage').textContent = !stats ? 'Loading…'
        : cache.online ? `${plural(stats.count, 'preview')} · ${bytes(stats.bytes)}` : 'Not available';
      row.querySelector('.preview-refill').textContent = stats && !stats.enabled ? 'Not saving new ones' : PREVIEW_BUCKETS[bucket].refill;
      const save = row.querySelector('input');
      save.checked = Boolean(stats?.enabled);
      save.disabled = !stats;
      row.querySelectorAll('button').forEach((button) => { button.disabled = !stats || !cache.online; });
    });
  }

  async function loadPreviewCache() {
    if (previewCacheBusy) return;
    const request = ++previewCacheRequest;
    const cache = await api('/api/preview-cache');
    if (request === previewCacheRequest) renderPreviewCache(cache);
  }

  async function changePreviewCache(row, action) {
    const {bucket} = row.dataset;
    previewCacheRequest += 1; // an answer still on its way is out of date
    previewCacheBusy = true;
    el('previews-list').querySelectorAll('input, button').forEach((control) => { control.disabled = true; });
    if (action === 'clear' || action === 'rebuild') row.querySelector('.preview-usage').textContent = 'Clearing…';
    try {
      renderPreviewCache(await post('/api/preview-cache', {bucket, action}));
      if (bucket === 'grid' && action === 'rebuild') renderLibrary();
    } catch (error) {
      toast(error.message, true);
      // It may have stopped halfway, so show what is there now.
      renderPreviewCache(await api('/api/preview-cache').catch(() => null));
    } finally {
      previewCacheBusy = false;
    }
  }

  el('previews-list').innerHTML = Object.entries(PREVIEW_BUCKETS).map(([bucket, {name}]) => `
    <li data-bucket="${bucket}">
      <div><b>${name}</b><span class="preview-usage"></span><span class="preview-refill muted small-text"></span></div>
      <label class="row gp-organize"><input type="checkbox" role="switch" aria-label="Save ${name}"> Save</label>
      <button type="button" class="quiet-button small" data-preview-action="rebuild" aria-label="Rebuild ${name}">Rebuild</button>
      <button type="button" class="danger-button small" data-preview-action="clear" aria-label="Clear ${name}">Clear</button>
    </li>`).join('');

  el('open-previews').addEventListener('click', () => {
    if (!previewCacheBusy) renderPreviewCache(null);
    el('previews-dialog').showModal();
    guarded(null, loadPreviewCache);
  });
  el('previews-list').addEventListener('change', (event) => {
    changePreviewCache(event.target.closest('li'), event.target.checked ? 'enable' : 'disable');
  });
  el('previews-list').addEventListener('click', (event) => {
    const button = event.target.closest('[data-preview-action]');
    if (!button) return;
    const row = button.closest('li');
    const {name, refill} = PREVIEW_BUCKETS[row.dataset.bucket];
    const action = button.dataset.previewAction;
    const question = action === 'clear'
      ? `Clear “${name}” and stop saving them? Your photos stay as they are.`
      : `Clear “${name}” and save them again? ${refill}. Your photos stay as they are.`;
    if (confirm(question)) changePreviewCache(row, action);
  });

  el('new-shoot').addEventListener('click', async () => {
    const name = prompt('Name the shoot, for example "2026-07 NYC"');
    if (!name) return;
    await guarded(el('new-shoot'), async () => {
      const shoot = await post('/api/shoots', {name});
      await loadLibrary();
      location.hash = `shoot/${shoot.id}`;
    });
  });

  // -- Shoot -----------------------------------------------------------------------------

  const editChecks = new Set();
  async function checkEdits(shoot) {
    if (editChecks.has(shoot.id)) return;
    editChecks.add(shoot.id);
    try {
      const checked = await api(`/api/shoots/${shoot.id}`);
      // Leave any open comparison or editing session intact.
      while (topmostDialog()) {
        await new Promise((resolve) => topmostDialog().addEventListener('close', resolve, {once: true}));
      }
      if (state.shoot?.id === shoot.id && state.shoot.checking_edits) {
        // Only update the version lists, preserving selections and any local changes.
        for (const photo of checked.photos) {
          const current = photoById(photo.id);
          if (current && current.final === photo.final) current.files = photo.files;
        }
        state.shoot.checking_edits = false;
        renderShoot();
      }
    } finally {
      editChecks.delete(shoot.id);
    }
  }

  let shootRequest = 0;
  async function openShoot(shootId, keepSelection = false) {
    const request = ++shootRequest;
    try {
      const shoot = await api(`/api/shoots/${shootId}?defer=1`);
      if (request !== shootRequest) return;
      shoot.byId = new Map();
      for (const photo of shoot.photos) shoot.byId.set(photo.id, photo);
      state.shoot = shoot;
      if (shoot.checking_edits) guarded(null, () => checkEdits(shoot));
    } catch (error) {
      toast(error.message, true);
      location.hash = 'library';
      return;
    }
    if (!keepSelection) {
      state.selected.clear();
      state.anchor = null;
    } else {
      for (const id of state.selected) if (!photoById(id)) state.selected.delete(id);
    }
    renderShoot();
  }

  function renderShoot() {
    const shoot = state.shoot;
    el('shoot-title').textContent = shoot.name;
    el('shoot-meta').textContent = `${plural(shoot.photo_count, 'photo')} · ${shoot.to_edit_count || 0} to edit · ${shoot.edited_count} edited · ${shoot.rejected_count} rejected · ${shoot.path}`;
    if (shoot.checking_edits) el('shoot-meta').textContent += ' · Checking for duplicate edits…';
    const photos = filterPhotos(shoot.photos, state.filter);
    state.gridPhotos = photos;
    el('shoot-empty').classList.toggle('hidden', photos.length > 0);
    el('photo-grid').innerHTML = photos.map((photo) => {
      const edits = photo.files.filter((f) => f.role === 'edit').length;
      const formats = photoFormats(photo);
      const qeHash = photo.kind !== 'video' ? (photo.quick_edit_hash || '') : '';
      const image = photo.cover ? `<img id="thumb-${photo.id}" loading="lazy" src="${previewUrl(shoot.id, photo.id, photo.cover, 480, qeHash)}" alt="">` : `<div class="no-cover">${escapeHtml(formats || photo.kind)}</div>`;
      const badges = [
        isToEdit(photo) ? '<span class="pill to-edit">To edit</span>' : '',
        qeHash ? '<span class="pill quick-edit">Quick edit</span>' : '',
        edits ? `<span class="pill edited">${edits === 1 ? 'Edited' : `${edits} edits`}</span>` : '',
        photo.kind === 'video' ? '<span class="pill">Video</span>' : '',
      ].join('');
      return `<div class="photo-card ${state.selected.has(photo.id) ? 'selected' : ''}" data-id="${photo.id}">
        <button type="button" class="select-box" aria-label="Select ${escapeHtml(photo.stem)}" data-select="${photo.id}"></button>
        <button type="button" class="photo-open" data-open="${photo.id}">${image}</button>
        <div class="photo-caption"><span>${escapeHtml(photo.stem)}</span><span class="muted">${escapeHtml(formats)}</span></div>
        <div class="photo-badges">${badges}</div>
      </div>`;
    }).join('');
    updateSelectionControls();
  }

  function shouldRemoveToEdit() {
    if (state.filter === 'to-edit') return true;
    for (const id of state.selected) if (!isToEdit(photoById(id))) return false;
    return state.selected.size > 0;
  }

  function updateSelectionControls() {
    const count = state.selected.size;
    el('selection-count').textContent = count ? `${count} selected` : '';
    el('compare-selected').disabled = count < 2;
    el('to-edit-selected').disabled = !count || state.filter === 'rejected';
    el('to-edit-selected').textContent = shouldRemoveToEdit() ? 'Remove from To edit' : 'To edit';
    el('send-ipad').disabled = !count;
    el('move-selected').disabled = !count;
    el('reject-selected').disabled = !count;
    el('reject-selected').textContent = state.filter === 'rejected' ? 'Restore' : 'Reject';
  }

  function updateSelection() {
    updateSelectionControls();
    el('photo-grid').querySelectorAll('.photo-card').forEach((card) => card.classList.toggle('selected', state.selected.has(card.dataset.id)));
  }

  document.querySelectorAll('[data-filter]').forEach((button) => button.addEventListener('click', () => {
    state.filter = button.dataset.filter;
    state.anchor = null;
    document.querySelectorAll('[data-filter]').forEach((item) => item.classList.toggle('active', item === button));
    state.selected.clear();
    renderShoot();
  }));

  // Shift-click selects every photo between the last one clicked and this one.
  function clickSelect(card, range) {
    const id = card.dataset.id;
    const photos = state.gridPhotos;
    const from = range ? photos.findIndex((p) => p.id === state.anchor) : -1;
    state.anchor = id;
    if (from < 0) {
      state.selected.has(id) ? state.selected.delete(id) : state.selected.add(id);
      card.classList.toggle('selected', state.selected.has(id));
      updateSelectionControls();
    } else {
      const to = photos.findIndex((p) => p.id === id);
      photos.slice(Math.min(from, to), Math.max(from, to) + 1).forEach((p) => state.selected.add(p.id));
      updateSelection();
    }
  }

  // Keeps shift-click from also selecting the captions' text.
  el('photo-grid').addEventListener('mousedown', (event) => { if (event.shiftKey) event.preventDefault(); });

  el('photo-grid').addEventListener('click', (event) => {
    const select = event.target.closest('[data-select]');
    if (select) return clickSelect(select.closest('.photo-card'), event.shiftKey);
    const open = event.target.closest('[data-open]');
    if (open) {
      if (event.shiftKey || event.ctrlKey || event.metaKey) return clickSelect(open.closest('.photo-card'), event.shiftKey);
      openPhoto(open.dataset.open);
    }
  });

  el('select-all').addEventListener('click', () => {
    const photos = state.gridPhotos;
    const all = photos.every((p) => state.selected.has(p.id));
    photos.forEach((p) => (all ? state.selected.delete(p.id) : state.selected.add(p.id)));
    updateSelection();
  });

  el('send-ipad').addEventListener('click', () => guarded(el('send-ipad'), async () => {
    const body = {shoot_id: state.shoot.id, photo_ids: [...state.selected], format: el('send-format').value};
    let result = await post('/api/ipad/send', body);
    // Everything picked was sent before. The iPad may have deleted them, so ask instead of doing nothing.
    if (!result.queued && result.on_ipad.length && confirm(`${plural(result.on_ipad.length, 'photo is', 'photos are')} already on your device. Send again?`)) {
      result = await post('/api/ipad/send', {...body, resend: true});
    }
    const notes = [
      result.on_ipad.length ? `${result.on_ipad.length} already on your device` : '',
      result.skipped.length ? `${result.skipped.length} skipped` : '',
    ].filter(Boolean);
    toast(`${plural(result.queued, 'photo')} waiting for your device${notes.length ? ` (${notes.join(', ')})` : ''}`);
    state.selected.clear();
    updateSelection();
    loadLibrary();
  }));

  // Keep the shoot and IDs from the original action, even if the user navigates before Undo.
  async function changeTriage(photoIds, action, value, onUndo = null) {
    const shootId = state.shoot.id;
    const reject = action === 'reject';
    const send = (enabled) => reject
      ? post(`/api/shoots/${shootId}/reject`, {photo_ids: photoIds, rejected: enabled})
      : post(`/api/shoots/${shootId}/tags`, {
          photo_ids: photoIds,
          add: enabled ? [TO_EDIT_TAG] : [],
          remove: enabled ? [] : [TO_EDIT_TAG],
        });
    await send(value);
    const message = reject
      ? (value ? 'rejected' : 'restored')
      : (value ? 'marked to edit' : 'removed from To edit');
    toast(`${plural(photoIds.length, 'photo')} ${message}`, false, {
      label: 'Undo',
      run: async () => {
        await send(!value);
        if (state.shoot?.id !== shootId) return;
        await openShoot(shootId, true);
        if (el('photo-dialog').open && state.photo) renderPhoto();
        if (el('quick-edit-dialog').open) updateQuickEditPhoto();
        if (onUndo) onUndo();
      },
    });
  }

  el('compare-selected').addEventListener('click', openCompareShoot);

  el('to-edit-selected').addEventListener('click', () => guarded(el('to-edit-selected'), async () => {
    await changeTriage([...state.selected], 'to-edit', !shouldRemoveToEdit());
    await openShoot(state.shoot.id);
  }));

  el('reject-selected').addEventListener('click', () => guarded(el('reject-selected'), async () => {
    await changeTriage([...state.selected], 'reject', state.filter !== 'rejected');
    await openShoot(state.shoot.id);
  }));

  let moveIds = [];

  function otherShoots() {
    return (state.library?.shoots || []).filter((shoot) => shoot.id !== state.shoot?.id);
  }

  function updateMoveDest() {
    const isNew = el('move-dest').value === 'new';
    el('move-new').classList.toggle('hidden', !isNew);
    el('move-name').required = isNew;
    el('move-year').required = isNew;
    if (isNew && !el('move-year').value) el('move-year').value = state.shoot?.year || String(new Date().getFullYear());
  }

  function fillMoveDest() {
    const others = otherShoots();
    el('move-dest').innerHTML = [
      '<option value="">Choose a shoot…</option>',
      ...others.map((shoot) => `<option value="${shoot.id}">${escapeHtml(shoot.year)} / ${escapeHtml(shoot.name)}</option>`),
      '<option value="new">New shoot…</option>',
    ].join('');
    if (!others.length) el('move-dest').value = 'new';
    updateMoveDest();
  }

  async function openMoveDialog(photoIds) {
    moveIds = [...photoIds];
    if (!moveIds.length) return;
    await loadLibrary();
    el('move-title').textContent = `Move ${plural(moveIds.length, 'photo')}`;
    el('move-name').value = '';
    el('move-year').value = state.shoot?.year || String(new Date().getFullYear());
    fillMoveDest();
    el('move-dialog').showModal();
    el('move-dest').focus();
  }

  el('move-selected').addEventListener('click', () => guarded(el('move-selected'), () => openMoveDialog([...state.selected])));
  el('move-dest').addEventListener('change', updateMoveDest);

  el('move-form').addEventListener('submit', (event) => {
    event.preventDefault();
    guarded(el('move-confirm'), async () => {
      const ids = [...moveIds];
      const sourceId = state.shoot.id;
      const choice = el('move-dest').value;
      if (!ids.length || !choice) return;
      let destId = choice;
      let destName = el('move-dest').selectedOptions[0]?.textContent || '';
      if (choice === 'new') {
        const created = await post('/api/shoots', {name: el('move-name').value.trim(), year: el('move-year').value.trim()});
        destId = created.id;
        destName = created.name;
      } else {
        destName = destName.split(' / ').slice(1).join(' / ') || destName;
      }
      const result = await post(`/api/shoots/${sourceId}/move`, {photo_ids: ids, dest_shoot_id: destId});
      el('move-dialog').close();
      ids.forEach((id) => state.selected.delete(id));
      if (el('photo-dialog').open && ids.includes(state.photo?.id)) el('photo-dialog').close();
      if (el('compare-dialog').open && state.compare.items.some((item) => ids.includes(item.photoId))) {
        el('compare-dialog').close();
      }
      await Promise.all([openShoot(sourceId, true), loadLibrary()]);
      toast(`${plural(result.moved, 'photo')} moved to ${destName}`, false, {
        label: 'Undo',
        run: async () => {
          await post(`/api/shoots/${destId}/move`, {photo_ids: ids, dest_shoot_id: sourceId});
          if (state.shoot?.id === destId || state.shoot?.id === sourceId) await openShoot(state.shoot.id, true);
          await loadLibrary();
        },
      });
    });
  });

  el('shoot-rename').addEventListener('click', async () => {
    const name = prompt('New name for this shoot', state.shoot.name);
    if (!name || name === state.shoot.name) return;
    await guarded(el('shoot-rename'), async () => {
      await post(`/api/shoots/${state.shoot.id}/rename`, {name});
      await Promise.all([openShoot(state.shoot.id), loadLibrary()]);
    });
  });

  el('shoot-rescan').addEventListener('click', () => guarded(el('shoot-rescan'), async () => {
    const report = await post(`/api/shoots/${state.shoot.id}/rescan`);
    const parts = [];
    if (report.regrouped?.length) parts.push(`${report.regrouped.length} older items regrouped to match the current rules`);
    if (report.added.length) parts.push(`${report.added.length} added`);
    if (report.changed.length) parts.push(`${report.changed.length} changed (kept as new versions)`);
    if (report.missing.length) parts.push(`${report.missing.length} missing`);
    if (report.waiting.length) parts.push(`${report.waiting.length} still being written`);
    toast(parts.length ? parts.join(', ') : 'Everything is up to date');
    await openShoot(state.shoot.id, true);
  }));

  el('shoot-reveal').addEventListener('click', () => guarded(el('shoot-reveal'), () => post(`/api/shoots/${state.shoot.id}/reveal`)));

  el('shoot-trash').addEventListener('click', async () => {
    const count = state.shoot.photos.length;
    if (!confirm(`Delete “${state.shoot.name}”${count ? ` and its ${plural(count, 'photo')}` : ''}? The folder moves to the library trash; nothing is erased until you empty the trash.`)) return;
    await guarded(el('shoot-trash'), async () => {
      const result = await post(`/api/shoots/${state.shoot.id}/trash`);
      toast(`Moved ${plural(result.trashed, 'file')} to the trash`);
      await loadLibrary();
      location.hash = '#library';
    });
  });

  // Drag and drop into a shoot
  const dropZone = el('drop-zone');
  ['dragenter', 'dragover'].forEach((type) => document.addEventListener(type, (event) => {
    if (el('view-shoot').classList.contains('hidden')) return;
    event.preventDefault();
    dropZone.classList.add('active');
  }));
  ['dragleave', 'drop'].forEach((type) => document.addEventListener(type, (event) => {
    if (type === 'dragleave' && event.relatedTarget) return;
    dropZone.classList.remove('active');
  }));
  document.addEventListener('drop', async (event) => {
    if (el('view-shoot').classList.contains('hidden')) return;
    event.preventDefault();
    const files = [...event.dataTransfer.files];
    if (!files.length) return;
    const counts = {};
    for (const [index, file] of files.entries()) {
      dropZone.textContent = `Adding ${index + 1} of ${files.length}: ${file.name}`;
      try {
        const result = await uploadFile(`/api/shoots/${state.shoot.id}/upload`, file);
        counts[result.status] = (counts[result.status] || 0) + 1;
        if (result.small) counts['small (2048 px)'] = (counts['small (2048 px)'] || 0) + 1;
      } catch (error) {
        counts.failed = (counts.failed || 0) + 1;
        toast(`${file.name}: ${error.message}`, true);
      }
    }
    dropZone.textContent = 'Drop files here to add them';
    toast(Object.entries(counts).map(([status, n]) => `${n} ${status}`).join(', '));
    await Promise.all([openShoot(state.shoot.id, true), loadLibrary()]);
  });

  async function uploadFile(path, file, onProgress = () => {}) {
    const sha256 = await KiraHash.fileSHA256(file, (done) => onProgress(done / file.size / 2));
    const headers = {'X-Kira-Sha256': sha256, 'Content-Type': 'application/octet-stream'};
    return api(`${path}?name=${encodeURIComponent(file.name)}`, {method: 'POST', body: file, headers});
  }

  // How a file arrived. Kira files everything from a paired device as ``ipad``.
  const sourceLabel = (source) => (source === 'ipad' ? 'mobile' : source);

  // -- Photo detail -----------------------------------------------------------------------

  const roleLabel = (file) => ({original: 'Original', edit: `Edit ${file.edit || ''}`.trim(), copy: 'Copy', live: 'Live Photo video', sidecar: 'Sidecar', project: 'Project file'}[file.role] || file.role);


  // Shows a still, or plays a video with its frame as the poster. Browsers that can't decode the
  // video (HEVC without the Windows extension) keep the frame and say so. ``ready`` resolves to where the still
  // is held in memory, if it is.
  function setViewer(viewer, image, video = '', thumbnail = null, ready = null) {
    const previous = viewer.querySelector('img');
    const player = viewer.querySelector('video');
    const none = viewer.querySelector('.viewer-none');
    if (!video && !player.hasAttribute('src') && previous.dataset.image === image && previous.naturalWidth) return;

    // A reused img can display the last photo until the next request finishes.
    const img = new Image();
    img.alt = '';
    img.fetchPriority = 'high';
    img.dataset.image = image;
    previous.replaceWith(img);
    previous.removeAttribute('src');
    player.pause();
    player.onerror = null;
    const showStill = (message) => {
      player.onerror = null;
      player.classList.add('hidden');
      player.removeAttribute('src');
      none.textContent = message || 'Loading…';
      none.classList.toggle('hidden', !message && Boolean(thumbnail));
      img.classList.toggle('hidden', !thumbnail);
      if (!image) return;
      if (thumbnail) img.style.background = `center / contain no-repeat url("${thumbnail.src}")`;
      img.onload = () => {
        if (!img.isConnected) return;
        img.style.background = '';
        img.classList.remove('hidden');
        none.classList.toggle('hidden', !message);
      };
      img.onerror = () => {
        if (!img.isConnected) return;
        img.classList.add('hidden');
        none.textContent = 'No preview for this file.';
        none.classList.remove('hidden');
      };
      if (ready) showWhenReady(img, ready);
      else img.src = image;
    };
    if (!video) {
      const wasVideo = player.hasAttribute('src');
      showStill(image ? '' : 'No preview for this file.');
      if (wasVideo) player.load();
      return;
    }
    img.classList.add('hidden');
    none.classList.add('hidden');
    player.classList.remove('hidden');
    player.onerror = () => showStill("This browser can't play this video. Download it to watch.");
    player.poster = image;
    player.src = video;
  }

  document.querySelectorAll('dialog').forEach((dialog) => dialog.addEventListener('close', () => {
    dialog.querySelectorAll('video').forEach((player) => player.pause());
    // A toast shown inside the dialog, such as Undo after rejecting the last photo, stays on screen.
    if (dialog.contains(el('toast'))) (topmostDialog() || document.body).append(el('toast'));
  }));

  const viewerVersion = (photo) => photo.final || photo.cover || photo.files[0]?.name;

  // The photo viewer and Quick Edit share the previews around the photo on screen.
  const previews = previewWindow({
    mayWarm: () => !document.hidden && !navigator.connection?.saveData
      && ['photo-dialog', 'quick-edit-dialog'].includes(topmostDialog()?.id),
  });
  let previewStep = 1; // the way the user is going

  function nearbyPreviews(photo, quickEdit = false) {
    return nearbyPhotos(state.gridPhotos, photo, previewStep).flatMap((next) => {
      const version = quickEdit ? defaultPhotoVersion(next) : viewerVersion(next);
      const file = next.files.find((f) => f.name === version);
      if (!canQuickEditFile(next, file)) return [];
      return previewUrl(state.shoot.id, next.id, version, 1600, quickEdit ? '' : next.quick_edit_hash);
    });
  }

  function showWhenReady(img, ready) {
    ready.then((src) => { img.src = src; }, (error) => {
      if (error.name !== 'AbortError') img.onerror();
    });
  }

  document.addEventListener('visibilitychange', () => (document.hidden ? previews.pause() : previews.resume()));
  el('photo-dialog').addEventListener('close', () => {
    if (el('photo-dialog').open) return;
    const img = el('photo-viewer').querySelector('img');
    img.removeAttribute('src');
    img.style.background = '';
    if (!el('quick-edit-dialog').open) previews.clear();
  });

  function showPhoto(photoId, step = 1) {
    previewStep = step;
    state.photoId = photoId;
    state.photoShowQuickEdit = true;
    state.version = viewerVersion(state.photo);
    if (!el('quick-edit-dialog').open) renderPhoto();
  }

  function openPhoto(photoId) {
    showPhoto(photoId);
    el('photo-dialog').showModal();
  }

  // Left/right arrows step through the photos the grid is showing; Q quick-edits; E, X, U and F mark To edit,
  // reject, restore and toggle Final. Clicking the buttons keeps their disabled state and error handling.
  document.addEventListener('keydown', (event) => {
    if (!el('photo-dialog').open || el('compare-dialog').open || el('quick-edit-dialog').open || event.ctrlKey || event.metaKey || event.altKey) return;
    const step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
    if (step) {
      // A visible video player keeps the arrows for seeking; the hidden one can still hold focus.
      if (event.target.closest('video:not(.hidden)')) return;
      const next = adjacentPhoto(state.gridPhotos, state.photo, step);
      if (!next) return;
      event.preventDefault();
      showPhoto(next.id, step);
      return;
    }
    // Holding a key down should not reject a run of photos.
    if (event.repeat) return;
    const key = event.key.toLowerCase();
    if ((key === 'x' && !state.photo.rejected) || (key === 'u' && state.photo.rejected)) el('toggle-reject').click();
    else if (key === 'q') el('open-quick-edit').click();
    else if (key === 'e') el('toggle-to-edit').click();
    else if (key === 'f') el('make-final').click();
  });

  function renderPhoto() {
    const photo = state.photo;
    const toEdit = isToEdit(photo);
    const hasQe = Boolean(photo.quick_edit_hash && photo.kind !== 'video');
    el('photo-title').textContent = photo.stem;
    el('photo-to-edit-badge').classList.toggle('hidden', !toEdit);
    el('photo-qe-badge').classList.toggle('hidden', !hasQe);
    el('photo-meta').textContent = [captureLabel(photo.capture_time) ?? '', photo.model, photo.origin !== 'other' ? photo.origin : ''].filter(Boolean).join(' · ');
    const files = [...photo.files].sort(versionOrder);
    el('version-list').innerHTML = files.map((file) => `
      <li class="${file.name === state.version ? 'current' : ''} ${file.missing ? 'missing' : ''}" data-version="${escapeHtml(file.name)}">
        <span class="version-role">${escapeHtml(roleLabel(file))}${file.name === photo.final ? ' <span class="pill final">Final</span>' : ''}${photo.small.includes(file.name) ? ' <span class="pill warn" title="2048 px on the long side">Small</span>' : ''}</span>
        <span class="version-name">${escapeHtml(file.name)}</span>
        ${file.duplicates?.length ? `<span class="muted">${plural(file.duplicates.length, 'identical file')} hidden</span>` : ''}
        <span class="muted">${bytes(file.size)}${file.source ? ` · from ${escapeHtml(sourceLabel(file.source))}` : ''}${file.missing ? ' · missing' : ''}</span>
      </li>`).join('');
    const file = photo.files.find((f) => f.name === state.version);
    const playable = file && !file.missing && isVideoName(file.name);
    const canQuickEdit = canQuickEditFile(photo, file);
    const qeParam = hasQe && state.photoShowQuickEdit && canQuickEdit ? photo.quick_edit_hash : '';
    const still = previewUrl(state.shoot.id, photo.id, state.version, 1600, qeParam);
    const video = playable ? fileUrl(state.shoot.id, photo.id, state.version, '?inline=1') : '';
    const thumb = el(`thumb-${photo.id}`);
    const matches = thumb?.complete && thumb.naturalWidth
      && thumb.getAttribute('src') === previewUrl(state.shoot.id, photo.id, state.version, 480, qeParam);
    const ready = previews.show(playable ? '' : still, nearbyPreviews(photo));
    setViewer(el('photo-viewer'), still, video, matches ? thumb : null, ready);
    el('open-quick-edit').disabled = !canQuickEdit;
    el('toggle-qe-preview').classList.toggle('hidden', !hasQe || !canQuickEdit);
    el('toggle-qe-preview').textContent = state.photoShowQuickEdit ? 'Show original' : 'Show quick edit';
    const finalBtn = finalButtonState(photo, file);
    el('make-final').disabled = !finalBtn.finalable;
    el('make-final').className = finalBtn.className;
    el('make-final').textContent = finalBtn.label;
    el('compare-versions').classList.toggle('hidden', viewablePhotoFiles(photo).length < 2);
    el('toggle-to-edit').disabled = photo.rejected;
    el('toggle-to-edit').textContent = toEdit ? 'Remove from To edit' : 'To edit';
    el('toggle-reject').textContent = photo.rejected ? 'Restore' : 'Reject';
  }

  async function togglePhotoFinal(photo, version) {
    const unpin = photo.final === version && photo.final_pinned;
    const updated = await post(`/api/shoots/${state.shoot.id}/final`, {
      photo_id: photo.id,
      name: unpin ? null : version,
    });
    // Unpinning can make a different file represent the same edit.
    const visibleName = (name) => updated.files.find((f) => f.duplicates?.includes(name))?.name || name;
    if (state.photoId === photo.id) state.version = visibleName(state.version);
    for (const item of state.compare.items) {
      if (item.photoId === photo.id) item.version = visibleName(item.version);
    }
    syncPhotoInState(updated);
    if (el('photo-dialog').open && state.photo?.id === photo.id) renderPhoto();
    if (el('compare-dialog').open) renderCompare();
    await openShoot(state.shoot.id, true);
  }

  el('open-quick-edit').addEventListener('click', () => {
    if (!state.photo || !state.version) return;
    openQuickEdit(state.photo.id, state.version);
  });

  el('toggle-qe-preview').addEventListener('click', () => {
    state.photoShowQuickEdit = !state.photoShowQuickEdit;
    renderPhoto();
  });

  el('version-list').addEventListener('click', (event) => {
    const item = event.target.closest('[data-version]');
    if (!item) return;
    state.version = item.dataset.version;
    renderPhoto();
  });

  el('make-final').addEventListener('click', () => guarded(el('make-final'), () => togglePhotoFinal(state.photo, state.version)));

  el('download-version').addEventListener('click', () => {
    window.location.href = fileUrl(state.shoot.id, state.photo.id, state.version);
  });

  async function triageViewer(action, quickEdit = false) {
    const photo = quickEdit ? qeCurrentPhoto() : state.photo;
    if (!photo || (action === 'to-edit' && photo.rejected)) return;
    const dialog = el(quickEdit ? 'quick-edit-dialog' : 'photo-dialog');
    const shootId = state.shoot.id;
    const {value, leavesFilter} = triageChange(photo, action, state.filter);
    let next;
    if (leavesFilter) {
      next = adjacentPhoto(state.gridPhotos, photo, 1, quickEdit) || adjacentPhoto(state.gridPhotos, photo, -1, quickEdit);
    }
    if (quickEdit) await flushQuickEditSave();
    await changeTriage([photo.id], action, value);
    await openShoot(shootId, true);
    if (!dialog.open) return;
    if (!leavesFilter) {
      if (quickEdit) updateQuickEditPhoto();
      else renderPhoto();
    } else if (!next || !photoById(next.id)) {
      dialog.close();
    } else if (quickEdit) {
      loadQuickEditPhoto(next.id);
    } else {
      showPhoto(next.id);
    }
  }

  el('toggle-to-edit').addEventListener('click', () => guarded(el('toggle-to-edit'), () => triageViewer('to-edit')));
  el('toggle-reject').addEventListener('click', () => guarded(el('toggle-reject'), () => triageViewer('reject')));

  el('move-photo').addEventListener('click', () => {
    if (state.photo) guarded(el('move-photo'), () => openMoveDialog([state.photo.id]));
  });

  el('delete-version').addEventListener('click', async () => {
    const duplicates = state.photo.files.find((file) => file.name === state.version)?.duplicates?.length;
    const whole = state.photo.files.length === 1;
    const message = duplicates
      ? `Move only ${state.version} to the library trash? An identical file will remain visible.`
      : whole ? `Move ${state.photo.stem} to the library trash?` : `Move ${state.version} to the library trash? Other versions stay.`;
    if (!confirm(message)) return;
    await guarded(el('delete-version'), async () => {
      await post(`/api/shoots/${state.shoot.id}/delete`, {photo_id: state.photo.id, name: state.version});
      el('photo-dialog').close();
      await openShoot(state.shoot.id, true);
    });
  });

  document.querySelectorAll('dialog [data-close]').forEach((button) => button.addEventListener('click', () => button.closest('dialog').close()));

  // -- Side-by-side comparison ----------------------------------------------------------------

  function resetCompareState(source, items, focus = 0) {
    state.compare = {
      source,
      shootId: source === 'gphotos' ? null : state.shoot?.id || null,
      items,
      layout: 'all',
      slots: KiraCompare.pairSlots(items.length, [0, 1]),
      activeSlot: 0,
      focus: Math.max(0, Math.min(focus, Math.max(0, items.length - 1))),
      sync: true,
      showQuickEdits: true,
      view: {zoom: 1, x: 0, y: 0},
    };
  }

  function openCompareShoot() {
    if (!state.shoot || state.selected.size < 2) return;
    let photos = state.gridPhotos.filter((p) => state.selected.has(p.id));
    if (photos.length < 2) photos = state.shoot.photos.filter((p) => state.selected.has(p.id));
    if (photos.length < 2) return;
    resetCompareState('shoot', photos.map((photo) => ({
      key: `photo:${photo.id}`,
      photoId: photo.id,
      version: defaultPhotoVersion(photo),
      view: {zoom: 1, x: 0, y: 0},
    })));
    renderCompare();
    el('compare-dialog').showModal();
  }

  function openCompareVersions() {
    if (!state.shoot || !state.photo) return;
    const files = viewablePhotoFiles(state.photo);
    if (files.length < 2) return;
    const items = files.map((file) => ({
      key: `version:${state.photo.id}:${file.name}`,
      photoId: state.photo.id,
      version: file.name,
      view: {zoom: 1, x: 0, y: 0},
    }));
    const currentIdx = Math.max(0, files.findIndex((f) => f.name === state.version));
    resetCompareState('versions', items, currentIdx);
    renderCompare();
    el('compare-dialog').showModal();
  }

  function openCompareGPhotos() {
    if (gpChosen.size < 2) return;
    const ordered = [];
    const seen = new Set();
    for (const item of state.gpShown || []) {
      if (gpChosen.has(item.media_key)) { ordered.push(gpChosen.get(item.media_key)); seen.add(item.media_key); }
    }
    for (const [key, item] of gpChosen) {
      if (!seen.has(key)) ordered.push(item);
    }
    if (ordered.length < 2) return;
    resetCompareState('gphotos', ordered.map((item) => ({
      key: `gp:${item.media_key}`,
      gpItem: item,
      view: {zoom: 1, x: 0, y: 0},
    })));
    renderCompare();
    el('compare-dialog').showModal();
  }

  el('compare-versions').addEventListener('click', openCompareVersions);
  el('gp-compare').addEventListener('click', openCompareGPhotos);

  function compareEffectiveLayout() {
    return state.compare.items.length >= 3 && state.compare.layout === 'pair' ? 'pair' : 'all';
  }

  function compareFocusedIndex() {
    const cmp = state.compare;
    if (!cmp.items.length) return -1;
    if (compareEffectiveLayout() === 'pair') {
      cmp.slots = KiraCompare.pairSlots(cmp.items.length, cmp.slots);
      return cmp.slots[cmp.activeSlot === 1 ? 1 : 0] ?? cmp.slots[0];
    }
    cmp.focus = Math.max(0, Math.min(cmp.focus, cmp.items.length - 1));
    return cmp.focus;
  }

  function compareViewFor(index) {
    if (state.compare.sync) return state.compare.view;
    return state.compare.items[index]?.view || {zoom: 1, x: 0, y: 0};
  }

  function compareStageBounds(stage, zoom) {
    const img = stage.querySelector('img:not(.hidden)');
    if (!img) return {maxX: 0, maxY: 0};
    const rect = stage.getBoundingClientRect();
    const clamped = KiraCompare.clampPan(1e6, 1e6, zoom, rect.width, rect.height, img.naturalWidth, img.naturalHeight);
    return {maxX: clamped.x, maxY: clamped.y};
  }

  function applyCompareTransformForStage(stage) {
    const index = Number(stage.dataset.compareIndex);
    const view = compareViewFor(index);
    const img = stage.querySelector('img:not(.hidden)');
    const isVideo = Boolean(stage.querySelector('video:not(.hidden)'));
    stage.classList.toggle('can-zoom', Boolean(img) && !isVideo && view.zoom <= 1);
    stage.classList.toggle('zoomed', Boolean(img) && !isVideo && view.zoom > 1);
    if (!img) return;
    const rect = stage.getBoundingClientRect();
    const pan = KiraCompare.clampPan(view.x, view.y, view.zoom, rect.width, rect.height, img.naturalWidth, img.naturalHeight);
    img.style.transform = view.zoom <= 1
      ? ''
      : `translate(${(pan.x * 100).toFixed(3)}%, ${(pan.y * 100).toFixed(3)}%) scale(${view.zoom.toFixed(4)})`;
  }

  function applyCompareTransforms() {
    el('compare-grid').querySelectorAll('.compare-stage').forEach(applyCompareTransformForStage);
  }

  function updateCompareControls() {
    const cmp = state.compare;
    const layout = compareEffectiveLayout();
    el('compare-layout').classList.toggle('hidden', cmp.items.length < 3);
    document.querySelectorAll('[data-compare-layout]').forEach((btn) => btn.classList.toggle('active', btn.dataset.compareLayout === layout));
    const focused = compareFocusedIndex();
    const activeView = focused >= 0 ? compareViewFor(focused) : cmp.view;
    const z = KiraCompare.clampZoom(activeView.zoom);
    document.querySelectorAll('[data-compare-zoom]').forEach((btn) => {
      const target = Number(btn.dataset.compareZoom);
      btn.classList.toggle('active', Math.abs(z - target) < 0.05);
    });
    const readout = el('compare-zoom-readout');
    const customZoom = z > 1 && ![2, 4].some((preset) => Math.abs(z - preset) < 0.05);
    readout.classList.toggle('hidden', !customZoom);
    if (customZoom) readout.textContent = `${z.toFixed(1)}×`;
    const hasAnyQe = cmp.source === 'shoot' && cmp.items.some((item) => {
      const p = photoById(item.photoId);
      return Boolean(p && p.kind !== 'video' && p.quick_edit_hash);
    });
    el('compare-qe-toggle').classList.toggle('hidden', !hasAnyQe);
    el('compare-qe-toggle').classList.toggle('active', Boolean(cmp.showQuickEdits));
    el('compare-qe-toggle').setAttribute('aria-pressed', String(Boolean(cmp.showQuickEdits)));
    el('compare-sync').classList.toggle('active', cmp.sync);
    el('compare-sync').setAttribute('aria-pressed', String(cmp.sync));
  }

  function updateCompareFocus() {
    const cmp = state.compare;
    const layout = compareEffectiveLayout();
    const focused = compareFocusedIndex();
    el('compare-grid').querySelectorAll('.compare-pane').forEach((pane) => {
      const idx = Number(pane.dataset.compareIndex);
      const slot = Number(pane.dataset.compareSlot);
      const isFocused = layout === 'pair' ? slot === cmp.activeSlot : idx === focused;
      pane.classList.toggle('focused', isFocused);
    });
    el('compare-strip').querySelectorAll('.compare-thumb').forEach((thumb) => {
      const idx = Number(thumb.dataset.compareThumb);
      thumb.classList.toggle('active-slot', layout === 'pair' && idx === focused);
    });
    updateCompareControls();
  }

  function clampCompareViewToStages(view, targetIndex = null) {
    if (view.zoom <= 1) { view.x = 0; view.y = 0; return; }
    const selector = targetIndex === null ? '.compare-stage' : `.compare-stage[data-compare-index="${targetIndex}"]`;
    let maxX = 0;
    let maxY = 0;
    let measured = false;
    el('compare-grid').querySelectorAll(selector).forEach((stage) => {
      const img = stage.querySelector('img:not(.hidden)');
      if (!img || !img.naturalWidth) return;
      const b = compareStageBounds(stage, view.zoom);
      maxX = Math.max(maxX, b.maxX);
      maxY = Math.max(maxY, b.maxY);
      measured = true;
    });
    if (measured) {
      view.x = Math.max(-maxX, Math.min(maxX, view.x));
      view.y = Math.max(-maxY, Math.min(maxY, view.y));
    }
  }

  function setCompareZoom(nextZoom, relX = 0, relY = 0, targetIndex = null) {
    const cmp = state.compare;
    if (cmp.sync) {
      cmp.view = KiraCompare.zoomAtPoint(cmp.view.zoom, cmp.view.x, cmp.view.y, nextZoom, relX, relY);
      clampCompareViewToStages(cmp.view, null);
    } else {
      const idx = targetIndex ?? compareFocusedIndex();
      if (idx < 0 || !cmp.items[idx]) return;
      const v = cmp.items[idx].view;
      cmp.items[idx].view = KiraCompare.zoomAtPoint(v.zoom, v.x, v.y, nextZoom, relX, relY);
      clampCompareViewToStages(cmp.items[idx].view, idx);
    }
    applyCompareTransforms();
    updateCompareControls();
  }

  function renderComparePane(item, index, slotIndex, layout) {
    const cmp = state.compare;
    const canRemove = cmp.items.length > 1;
    const stepControls = layout === 'pair' && cmp.items.length > 2
      ? `<button type="button" class="quiet-button small" data-compare-step="-1" data-compare-slot="${slotIndex}" aria-label="Previous photo" title="Previous photo">‹</button><button type="button" class="quiet-button small" data-compare-step="1" data-compare-slot="${slotIndex}" aria-label="Next photo" title="Next photo">›</button>`
      : '';
    const removeBtn = canRemove
      ? `<button type="button" class="quiet-button small" data-compare-remove="${index}" aria-label="Remove from comparison" title="Remove from comparison">✕</button>`
      : '';

    let title = '';
    let pills = '';
    let meta = '';
    let actions = '';
    let still = '';
    let video = '';
    let rejected = false;
    let preload = 'metadata';

    if (cmp.source === 'gphotos') {
      const gp = item.gpItem;
      title = gp.file_name || 'Unnamed';
      pills = [
        gp.pending_review ? '<span class="pill">In review</span>' : gpStatus[gp.status] || '',
        gp.video ? '<span class="pill">Video</span>' : '',
      ].join('');
      meta = [
        captureLabel(gp.local_time) || '',
        gp.width && gp.height ? `${gp.width}×${gp.height}` : '',
        gp.size ? bytes(gp.size) : '',
      ].filter(Boolean).join(' · ');
      still = gp.thumbnail ? gpThumb(gp.media_key, 1600) : '';
      video = gp.video && gp.thumbnail && state.gp?.web?.connected
        ? withToken(`/api/gphotos/video?key=${encodeURIComponent(gp.media_key)}`) : '';
      preload = 'none';
      actions = `${stepControls}<button type="button" class="quiet-button small" data-compare-gp-deselect="${index}">Deselect</button>${removeBtn}`;
    } else {
      const photo = photoById(item.photoId);
      if (!photo) return '';
      rejected = photo.rejected;
      const files = viewablePhotoFiles(photo);
      const file = photo.files.find((f) => f.name === item.version) || files[0] || photo.files[0];
      if (file) item.version = file.name;
      const toEdit = isToEdit(photo);
      const hasQe = Boolean(cmp.source === 'shoot' && photo.quick_edit_hash && photo.kind !== 'video');
      still = file ? previewUrl(state.shoot.id, photo.id, file.name, 1600, hasQe && cmp.showQuickEdits ? photo.quick_edit_hash : '') : '';
      video = file && !file.missing && isVideoName(file.name)
        ? fileUrl(state.shoot.id, photo.id, file.name, '?inline=1') : '';

      if (cmp.source === 'versions') {
        title = file ? roleLabel(file) : photo.stem;
        pills = [
          file?.name === photo.final ? '<span class="pill final">Final</span>' : '',
          file?.missing ? '<span class="pill warn">Missing</span>' : '',
        ].join('');
        meta = [file?.name || '', file ? bytes(file.size) : '', file?.source ? `from ${sourceLabel(file.source)}` : ''].filter(Boolean).join(' · ');
        const finalBtn = finalButtonState(photo, file);
        actions = `${stepControls}<button type="button" class="${finalBtn.className}" data-photo-action="final" ${finalBtn.finalable ? '' : 'disabled'}>${finalBtn.label}</button>${removeBtn}`;
      } else {
        title = photo.stem;
        pills = [
          toEdit ? '<span class="pill to-edit">To edit</span>' : '',
          hasQe ? '<span class="pill quick-edit">Quick edit</span>' : '',
          photo.rejected ? '<span class="pill warn">Rejected</span>' : '',
          photo.kind === 'video' ? '<span class="pill">Video</span>' : '',
        ].join('');
        const formats = photoFormats(photo);
        meta = [captureLabel(photo.capture_time) || '', photo.model, formats, file ? bytes(file.size) : ''].filter(Boolean).join(' · ');
        const versionSelect = files.length > 1
          ? `<select class="compare-version" data-compare-version="${index}" aria-label="Version for ${escapeHtml(photo.stem)}">${files.map((f) => `<option value="${escapeHtml(f.name)}" ${f.name === item.version ? 'selected' : ''}>${escapeHtml(roleLabel(f))}${f.name === photo.final ? ' (Final)' : ''}</option>`).join('')}</select>`
          : '';
        const quickEditBtn = canQuickEditFile(photo, file)
          ? `<button type="button" class="quiet-button small" data-photo-action="quick-edit" title="Quick edit this photo (Q)">Edit</button>`
          : '';
        actions = `${stepControls}${versionSelect}${quickEditBtn}<button type="button" class="quiet-button small ${toEdit ? 'active' : ''}" data-photo-action="to-edit" aria-pressed="${toEdit}" ${photo.rejected ? 'disabled' : ''}>To edit</button><button type="button" class="quiet-button small" data-photo-action="reject">${photo.rejected ? 'Restore' : 'Reject'}</button>${removeBtn}`;
      }
    }

    const media = video
      ? `<video controls playsinline preload="${preload}" poster="${escapeHtml(still)}" src="${escapeHtml(video)}"></video><img class="hidden" alt="" draggable="false"><p class="viewer-none hidden"></p>`
      : still
        ? `<img alt="${escapeHtml(title)}" draggable="false" src="${escapeHtml(still)}"><p class="viewer-none hidden"></p>`
        : '<p class="viewer-none">No preview for this file.</p>';

    const focused = layout === 'pair' ? slotIndex === cmp.activeSlot : index === cmp.focus;
    return `<section class="compare-pane ${focused ? 'focused' : ''} ${rejected ? 'rejected' : ''}" data-compare-index="${index}" data-compare-slot="${slotIndex}">
      <div class="compare-stage" data-compare-index="${index}" data-compare-slot="${slotIndex}" data-still="${escapeHtml(still)}">${media}</div>
      <div class="compare-foot">
        <div class="compare-info">
          <div class="compare-name"><span title="${escapeHtml(title)}">${escapeHtml(title)}</span>${pills}</div>
          <div class="compare-meta" title="${escapeHtml(meta)}">${escapeHtml(meta)}</div>
        </div>
        <div class="compare-actions">${actions}</div>
      </div>
    </section>`;
  }

  function renderCompare() {
    const cmp = state.compare;
    if (!cmp.items.length) {
      if (el('compare-dialog').open) el('compare-dialog').close();
      return;
    }
    const layout = compareEffectiveLayout();
    cmp.slots = KiraCompare.pairSlots(cmp.items.length, cmp.slots);
    cmp.focus = Math.max(0, Math.min(cmp.focus, cmp.items.length - 1));
    if (layout === 'pair' && cmp.slots.length < 2) cmp.activeSlot = 0;

    if (cmp.source === 'versions' && state.photo) {
      el('compare-title').textContent = `Compare versions · ${state.photo.stem}`;
      el('compare-count').textContent = plural(cmp.items.length, 'version');
    } else if (cmp.source === 'gphotos') {
      el('compare-title').textContent = 'Compare Google Photos';
      el('compare-count').textContent = plural(cmp.items.length, 'item');
    } else {
      el('compare-title').textContent = 'Compare';
      el('compare-count').textContent = plural(cmp.items.length, 'photo');
    }

    const visibleIndices = layout === 'pair' ? cmp.slots : cmp.items.map((_, i) => i);
    const grid = el('compare-grid');
    grid.style.setProperty('--compare-cols', String(KiraCompare.gridColumns(visibleIndices.length, layout)));
    grid.classList.toggle('single', visibleIndices.length <= 1);
    grid.classList.toggle('scroll-rows', layout === 'all' && visibleIndices.length > 6);
    grid.innerHTML = visibleIndices.map((itemIndex, slotIndex) => renderComparePane(cmp.items[itemIndex], itemIndex, slotIndex, layout)).join('');

    grid.querySelectorAll('.compare-stage').forEach((stage) => {
      const img = stage.querySelector('img');
      const player = stage.querySelector('video');
      const none = stage.querySelector('.viewer-none');
      if (img && !player) {
        img.addEventListener('load', () => applyCompareTransformForStage(stage));
        img.addEventListener('error', () => {
          img.classList.add('hidden');
          if (none) { none.textContent = 'No preview for this file.'; none.classList.remove('hidden'); }
          applyCompareTransformForStage(stage);
        });
      }
      if (player) {
        player.addEventListener('error', () => {
          player.classList.add('hidden');
          player.removeAttribute('src');
          if (none) { none.textContent = "This browser can't play this video."; none.classList.remove('hidden'); }
          const still = stage.dataset.still;
          if (img && still) { img.src = still; img.classList.remove('hidden'); }
        });
      }
    });

    const strip = el('compare-strip');
    strip.classList.toggle('hidden', layout !== 'pair');
    if (layout === 'pair') {
      const focused = compareFocusedIndex();
      strip.innerHTML = cmp.items.map((item, idx) => {
        let thumbUrl = '';
        let label = '';
        if (cmp.source === 'gphotos') {
          thumbUrl = item.gpItem.thumbnail ? gpThumb(item.gpItem.media_key, 200) : '';
          label = item.gpItem.file_name || 'Item';
        } else {
          const photo = photoById(item.photoId);
          const qeParam = cmp.source === 'shoot' && cmp.showQuickEdits && photo?.kind !== 'video' ? (photo?.quick_edit_hash || '') : '';
          thumbUrl = photo && item.version ? previewUrl(state.shoot.id, photo.id, item.version, 480, qeParam) : '';
          label = cmp.source === 'versions' ? (photo?.files.find((f) => f.name === item.version)?.name || item.version) : (photo?.stem || '');
        }
        const badge = cmp.slots[0] === idx ? '<span class="compare-thumb-badge">L</span>' : cmp.slots[1] === idx ? '<span class="compare-thumb-badge">R</span>' : '';
        const inPair = cmp.slots.includes(idx);
        return `<button type="button" class="compare-thumb ${inPair ? 'in-pair' : ''} ${idx === focused ? 'active-slot' : ''}" data-compare-thumb="${idx}" title="${escapeHtml(label)}">${thumbUrl ? `<img loading="lazy" src="${escapeHtml(thumbUrl)}" alt="${escapeHtml(label)}">` : escapeHtml(label.slice(0, 4))}${badge}</button>`;
      }).join('');
    } else {
      strip.replaceChildren();
    }

    const keys = [];
    keys.push(layout === 'pair' ? '← → step pane · 1/2 switch pane' : '← → focus');
    if (cmp.source === 'shoot') keys.push('Q quick edit · E to edit · X reject · U restore');
    else if (cmp.source === 'versions') keys.push('F toggle Final');
    keys.push('Z zoom · +/− step · 0 fit · S sync · double-click to zoom');
    el('compare-keys').textContent = `Keys: ${keys.join(' · ')}`;

    applyCompareTransforms();
    updateCompareControls();
  }

  function removeCompareItem(index) {
    const cmp = state.compare;
    const next = KiraCompare.removeAt(cmp.items, index, cmp.slots, cmp.activeSlot, cmp.focus);
    cmp.items = next.items;
    cmp.slots = next.slots;
    cmp.activeSlot = next.activeSlot;
    cmp.focus = next.focus;
    if (!cmp.items.length) el('compare-dialog').close();
    else renderCompare();
  }

  // Layout, zoom preset, and sync toolbar controls
  document.querySelectorAll('[data-compare-layout]').forEach((button) => button.addEventListener('click', () => {
    state.compare.layout = button.dataset.compareLayout;
    renderCompare();
  }));

  document.querySelectorAll('[data-compare-zoom]').forEach((button) => button.addEventListener('click', () => {
    setCompareZoom(Number(button.dataset.compareZoom));
  }));

  el('compare-qe-toggle').addEventListener('click', () => {
    state.compare.showQuickEdits = !state.compare.showQuickEdits;
    renderCompare();
  });

  el('compare-sync').addEventListener('click', () => {
    const cmp = state.compare;
    if (cmp.sync) {
      // Switching to independent zoom/pan: snapshot the shared view into each item so nothing jumps.
      cmp.items.forEach((item) => { item.view = {...cmp.view}; });
      cmp.sync = false;
    } else {
      // Switching back to synced zoom/pan: adopt the focused pane's view across all panes.
      const focused = compareFocusedIndex();
      cmp.view = {...(cmp.items[focused]?.view || {zoom: 1, x: 0, y: 0})};
      cmp.sync = true;
    }
    applyCompareTransforms();
    updateCompareControls();
  });

  // Filmstrip clicks in 2-up mode
  el('compare-strip').addEventListener('click', (event) => {
    const thumb = event.target.closest('[data-compare-thumb]');
    if (!thumb) return;
    const cmp = state.compare;
    const picked = KiraCompare.pickPairItem(cmp.items.length, cmp.slots, cmp.activeSlot, Number(thumb.dataset.compareThumb));
    cmp.slots = picked.slots;
    cmp.activeSlot = picked.activeSlot;
    renderCompare();
  });

  // Per-pane actions
  el('compare-grid').addEventListener('change', (event) => {
    const select = event.target.closest('[data-compare-version]');
    if (!select) return;
    const idx = Number(select.dataset.compareVersion);
    if (!state.compare.items[idx]) return;
    state.compare.items[idx].version = select.value;
    renderCompare();
  });

  el('compare-grid').addEventListener('click', (event) => {
    const pane = event.target.closest('.compare-pane');
    if (pane) {
      const idx = Number(pane.dataset.compareIndex);
      const slot = Number(pane.dataset.compareSlot);
      if (compareEffectiveLayout() === 'pair') state.compare.activeSlot = slot;
      else state.compare.focus = idx;
      updateCompareFocus();
    }

    const stepBtn = event.target.closest('[data-compare-step]');
    if (stepBtn) {
      const cmp = state.compare;
      const slot = Number(stepBtn.dataset.compareSlot);
      cmp.activeSlot = slot;
      cmp.slots = KiraCompare.stepPairSlot(cmp.items.length, cmp.slots, slot, Number(stepBtn.dataset.compareStep));
      renderCompare();
      return;
    }

    const removeBtn = event.target.closest('[data-compare-remove]');
    if (removeBtn) {
      removeCompareItem(Number(removeBtn.dataset.compareRemove));
      return;
    }

    const gpDeselect = event.target.closest('[data-compare-gp-deselect]');
    if (gpDeselect) {
      const idx = Number(gpDeselect.dataset.compareGpDeselect);
      const item = state.compare.items[idx];
      if (!item) return;
      gpChosen.delete(item.gpItem.media_key);
      updateGPSelection();
      removeCompareItem(idx);
      return;
    }

    const button = event.target.closest('[data-photo-action]');
    if (!button || !pane) return;
    const idx = Number(pane.dataset.compareIndex);
    const entry = state.compare.items[idx];
    const photo = entry && photoById(entry.photoId);
    if (!photo) return;
    const action = button.dataset.photoAction;
    if (action === 'quick-edit') return openQuickEdit(photo.id, entry.version);
    if (action === 'final') return guarded(button, () => togglePhotoFinal(photo, entry.version));
    if (action === 'to-edit' && photo.rejected) return;
    guarded(button, () => triageCompareItem(idx, photo, action));
  });

  async function triageCompareItem(idx, photo, action) {
    const cmp = state.compare;
    const entry = cmp.items[idx];
    const {value, leavesFilter} = triageChange(photo, action, state.filter);
    await changeTriage([photo.id], action, value, () => {
      if (leavesFilter) {
        state.selected.add(photo.id);
        updateSelection();
      }
      if (!el('compare-dialog').open || state.compare !== cmp) return;
      if (leavesFilter) cmp.items = KiraCompare.restoreAt(cmp.items, entry, idx);
      renderCompare();
    });
    if (leavesFilter) state.selected.delete(photo.id);
    await openShoot(cmp.shootId, true);
    if (!el('compare-dialog').open || state.compare !== cmp) return;
    const current = cmp.items.indexOf(entry);
    if (leavesFilter && current >= 0) removeCompareItem(current);
    else renderCompare();
  }

  // Pointer drag-to-pan, double-click zoom, and wheel zoom on compare stages
  let compareDrag = null;

  el('compare-grid').addEventListener('pointerdown', (event) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    const stage = event.target.closest('.compare-stage');
    if (!stage || event.target.closest('video, button, select, a')) return;
    const idx = Number(stage.dataset.compareIndex);
    const slot = Number(stage.dataset.compareSlot);
    if (compareEffectiveLayout() === 'pair') state.compare.activeSlot = slot;
    else state.compare.focus = idx;
    updateCompareFocus();

    const img = stage.querySelector('img:not(.hidden)');
    const view = compareViewFor(idx);
    if (!img || view.zoom <= 1) return;
    event.preventDefault();
    stage.setPointerCapture(event.pointerId);
    stage.classList.add('dragging');
    compareDrag = {pointerId: event.pointerId, stage, index: idx, lastX: event.clientX, lastY: event.clientY};
  });

  el('compare-grid').addEventListener('pointermove', (event) => {
    if (!compareDrag || event.pointerId !== compareDrag.pointerId) return;
    const rect = compareDrag.stage.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const dx = (event.clientX - compareDrag.lastX) / rect.width;
    const dy = (event.clientY - compareDrag.lastY) / rect.height;
    compareDrag.lastX = event.clientX;
    compareDrag.lastY = event.clientY;
    const cmp = state.compare;
    const target = cmp.sync ? cmp.view : cmp.items[compareDrag.index]?.view;
    if (!target) return;
    target.x += dx;
    target.y += dy;
    clampCompareViewToStages(target, cmp.sync ? null : compareDrag.index);
    applyCompareTransforms();
  });

  const stageRelPoint = (stage, event) => {
    const rect = stage.getBoundingClientRect();
    return {
      relX: rect.width ? (event.clientX - rect.left) / rect.width - 0.5 : 0,
      relY: rect.height ? (event.clientY - rect.top) / rect.height - 0.5 : 0,
    };
  };

  const endCompareDrag = (event) => {
    if (!compareDrag || (event && event.pointerId !== compareDrag.pointerId)) return;
    if (event && compareDrag.stage.hasPointerCapture?.(event.pointerId)) {
      compareDrag.stage.releasePointerCapture(event.pointerId);
    }
    compareDrag.stage.classList.remove('dragging');
    compareDrag = null;
  };
  el('compare-grid').addEventListener('pointerup', endCompareDrag);
  el('compare-grid').addEventListener('pointercancel', endCompareDrag);

  el('compare-grid').addEventListener('dblclick', (event) => {
    const stage = event.target.closest('.compare-stage');
    if (!stage || event.target.closest('video, button, select, a')) return;
    if (!stage.querySelector('img:not(.hidden)')) return;
    const idx = Number(stage.dataset.compareIndex);
    const {relX, relY} = stageRelPoint(stage, event);
    const view = compareViewFor(idx);
    setCompareZoom(view.zoom > 1.05 ? 1 : 2, relX, relY, idx);
  });

  el('compare-grid').addEventListener('wheel', (event) => {
    const stage = event.target.closest('.compare-stage');
    if (!stage || event.target.closest('video')) return;
    if (!stage.querySelector('img:not(.hidden)')) return;
    const idx = Number(stage.dataset.compareIndex);
    const view = compareViewFor(idx);
    const grid = el('compare-grid');
    if (grid.scrollHeight > grid.clientHeight + 2 && view.zoom <= 1 && !event.ctrlKey) return;
    event.preventDefault();
    const {relX, relY} = stageRelPoint(stage, event);
    const factor = event.deltaY < 0 ? 1.25 : 1 / 1.25;
    setCompareZoom(view.zoom * factor, relX, relY, idx);
  }, {passive: false});

  window.addEventListener('resize', () => {
    if (el('compare-dialog').open) applyCompareTransforms();
  });

  el('compare-dialog').addEventListener('close', () => {
    compareDrag = null;
    if (state.compare.source === 'gphotos') {
      el('compare-grid').querySelectorAll('video').forEach((player) => {
        if (player.hasAttribute('src')) {
          player.onerror = null;
          player.removeAttribute('src');
          player.load();
        }
      });
    }
    if (el('photo-dialog').open && state.photo) renderPhoto();
  });

  // Keyboard shortcuts for Compare (and C in shoot view to launch Compare)
  document.addEventListener('keydown', (event) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target.closest('input, select, textarea')) return;
    if (el('quick-edit-dialog').open) return;

    if (!el('compare-dialog').open) {
      if (event.repeat || document.querySelector('dialog[open]')) return;
      if (!el('view-shoot').classList.contains('hidden') && event.key.toLowerCase() === 'c' && state.selected.size >= 2) {
        event.preventDefault();
        openCompareShoot();
      }
      return;
    }

    const cmp = state.compare;
    const layout = compareEffectiveLayout();
    const focused = compareFocusedIndex();
    const step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
    if (step) {
      if (event.target.closest('video:not(.hidden)')) return;
      event.preventDefault();
      if (layout === 'pair') {
        cmp.slots = KiraCompare.stepPairSlot(cmp.items.length, cmp.slots, cmp.activeSlot, step);
        renderCompare();
      } else if (cmp.items.length > 1) {
        cmp.focus = (cmp.focus + step + cmp.items.length) % cmp.items.length;
        updateCompareFocus();
      }
      return;
    }

    if (event.repeat) return;
    const key = event.key.toLowerCase();
    if (/^[1-9]$/.test(key)) {
      const n = Number(key) - 1;
      if (layout === 'pair' && n < 2) { cmp.activeSlot = n; updateCompareFocus(); }
      else if (layout === 'all' && n < cmp.items.length) { cmp.focus = n; updateCompareFocus(); }
      return;
    }
    if (key === '0') { event.preventDefault(); setCompareZoom(1); return; }
    if (key === 'z') {
      event.preventDefault();
      const v = focused >= 0 ? compareViewFor(focused) : cmp.view;
      setCompareZoom(v.zoom > 1.05 ? 1 : 2);
      return;
    }
    if (key === '+' || key === '=') {
      event.preventDefault();
      const v = focused >= 0 ? compareViewFor(focused) : cmp.view;
      setCompareZoom(v.zoom * 1.5);
      return;
    }
    if (key === '-') {
      event.preventDefault();
      const v = focused >= 0 ? compareViewFor(focused) : cmp.view;
      setCompareZoom(v.zoom / 1.5);
      return;
    }
    if (key === 's') { event.preventDefault(); el('compare-sync').click(); return; }
    if (focused < 0) return;

    const pane = el('compare-grid').querySelector(`.compare-pane[data-compare-index="${focused}"]`);
    if (!pane) return;
    if (cmp.source === 'shoot') {
      const photo = photoById(cmp.items[focused]?.photoId);
      if (!photo) return;
      if ((key === 'x' && !photo.rejected) || (key === 'u' && photo.rejected)) pane.querySelector('[data-photo-action="reject"]')?.click();
      else if (key === 'q') pane.querySelector('[data-photo-action="quick-edit"]')?.click();
      else if (key === 'e') pane.querySelector('[data-photo-action="to-edit"]')?.click();
    } else if (cmp.source === 'versions' && key === 'f') {
      pane.querySelector('[data-photo-action="final"]')?.click();
    }
  });

  // -- Quick Edit -----------------------------------------------------------------------------

  const QE_ASPECT_MAP = {'1:1': 1, '4:3': 4 / 3, '3:2': 3 / 2, '16:9': 16 / 9};
  let qeRenderRaf = 0;
  let qeCropDrag = null;
  let qeHoldOriginal = false;

  function qeCurrentPhoto() {
    return photoById(state.quickEdit.photoId) || null;
  }

  function qeOrientedDimensions() {
    const img = state.quickEdit.img;
    if (!img || !img.naturalWidth || !img.naturalHeight) return {width: 0, height: 0};
    return KiraQuickEdit.orientedSize(img.naturalWidth, img.naturalHeight, state.quickEdit.draft?.rotate90 || 0);
  }

  function qeTargetAspect() {
    const qe = state.quickEdit;
    if (qe.aspectMode === 'free') return null;
    const {width, height} = qeOrientedDimensions();
    if (!width || !height) return null;
    if (qe.aspectMode === 'original') {
      const base = width / height;
      return qe.aspectFlipped ? 1 / base : base;
    }
    const base = QE_ASPECT_MAP[qe.aspectMode];
    if (!base) return null;
    if (base === 1) return 1;
    // Match the photo's natural orientation by default, inverted when flipped.
    const natural = width >= height ? base : 1 / base;
    return qe.aspectFlipped ? 1 / natural : natural;
  }

  function qeFormatSigned(value, unit = '') {
    const n = Number(value) || 0;
    if (Math.abs(n) < 0.05) return `0${unit}`;
    const text = Number.isInteger(n) ? String(n) : n.toFixed(1);
    return `${n > 0 ? '+' : ''}${text}${unit}`;
  }

  function qeFormatBrightness(value) {
    const n = Number(value) || 0;
    if (Math.abs(n) < 0.05) return '0';
    const ev = (n / 50).toFixed(2).replace(/\.?0+$/, '');
    return `${n > 0 ? '+' : ''}${Math.round(n)} (${n > 0 ? '+' : ''}${ev} EV)`;
  }

  // Navigation depends on the shoot, not the sliders or crop handles.
  function updateQuickEditPhoto() {
    const photo = qeCurrentPhoto();
    el('qe-prev').disabled = !adjacentPhoto(state.gridPhotos, photo, -1, true);
    el('qe-next').disabled = !adjacentPhoto(state.gridPhotos, photo, 1, true);
    el('qe-title').textContent = photo ? photo.stem : 'Quick edit';
    const toEdit = photo ? isToEdit(photo) : false;
    el('qe-to-edit-badge').classList.toggle('hidden', !toEdit);
    el('qe-to-edit').disabled = !photo || photo.rejected;
    el('qe-to-edit').classList.toggle('active', toEdit);
    el('qe-to-edit').setAttribute('aria-pressed', String(toEdit));
    el('qe-reject').disabled = !photo;
    el('qe-reject').textContent = photo?.rejected ? 'Restore' : 'Reject';
  }

  function updateQuickEditControls() {
    const qe = state.quickEdit;
    const draft = qe.draft || KiraQuickEdit.defaultQuickEdit();
    const showingOriginal = qe.showOriginal || qeHoldOriginal;
    el('qe-original').classList.toggle('active', showingOriginal);
    el('qe-original').setAttribute('aria-pressed', String(showingOriginal));
    el('qe-preview-crop').classList.toggle('active', qe.previewCrop);
    el('qe-preview-crop').setAttribute('aria-pressed', String(qe.previewCrop));

    el('qe-brightness').value = String(draft.brightness);
    el('qe-brightness-val').textContent = qeFormatBrightness(draft.brightness);
    el('qe-contrast').value = String(draft.contrast);
    el('qe-contrast-val').textContent = qeFormatSigned(draft.contrast);
    el('qe-angle').value = String(draft.angle);
    el('qe-angle-val').textContent = qeFormatSigned(draft.angle, '°');
    el('qe-shear-x').value = String(draft.shear_x);
    el('qe-shear-x-val').textContent = qeFormatSigned(draft.shear_x, '°');
    el('qe-shear-y').value = String(draft.shear_y);
    el('qe-shear-y-val').textContent = qeFormatSigned(draft.shear_y, '°');

    const hasAffine = Math.abs(draft.angle) >= KiraQuickEdit.EPSILON
      || Math.abs(draft.shear_x) >= KiraQuickEdit.EPSILON
      || Math.abs(draft.shear_y) >= KiraQuickEdit.EPSILON;
    el('qe-trim-corners').disabled = !hasAffine;

    const cropPctW = Math.round(draft.crop.w * 100);
    const cropPctH = Math.round(draft.crop.h * 100);
    el('qe-crop-val').textContent = (cropPctW === 100 && cropPctH === 100) ? '100%' : `${cropPctW}% × ${cropPctH}%`;
    document.querySelectorAll('[data-qe-aspect]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.qeAspect === qe.aspectMode);
    });
    el('qe-aspect-flip').disabled = qe.aspectMode === 'free' || qe.aspectMode === '1:1';
    el('qe-crop-reset').disabled = KiraQuickEdit.isIdentityCrop(draft.crop) && qe.aspectMode === 'free';

    const isIdentity = KiraQuickEdit.isIdentityQuickEdit(draft);
    el('qe-reset-all').disabled = isIdentity;
    el('qe-save-edit').disabled = isIdentity || !state.library?.online;
  }

  function updateQuickEditCropBox() {
    const qe = state.quickEdit;
    const overlay = el('qe-crop-overlay');
    const canvas = el('qe-canvas');
    const draft = qe.draft;
    const showingOriginal = qe.showOriginal || qeHoldOriginal;
    if (!qe.img || !draft || showingOriginal || qe.previewCrop) {
      overlay.classList.add('hidden');
      return;
    }
    overlay.style.left = `${canvas.offsetLeft}px`;
    overlay.style.top = `${canvas.offsetTop}px`;
    overlay.style.width = `${canvas.offsetWidth}px`;
    overlay.style.height = `${canvas.offsetHeight}px`;
    overlay.classList.remove('hidden');
    const box = overlay.querySelector('.qe-crop-box');
    box.style.left = `${(draft.crop.x * 100).toFixed(4)}%`;
    box.style.top = `${(draft.crop.y * 100).toFixed(4)}%`;
    box.style.width = `${(draft.crop.w * 100).toFixed(4)}%`;
    box.style.height = `${(draft.crop.h * 100).toFixed(4)}%`;
  }

  function applyQuickEditTone() {
    const qe = state.quickEdit;
    const canvas = el('qe-canvas');
    const showingOriginal = qe.showOriginal || qeHoldOriginal;
    canvas.style.filter = showingOriginal ? '' : KiraQuickEdit.cssToneFilter(qe.draft);
  }

  function renderQuickEditCanvas() {
    qeRenderRaf = 0;
    const qe = state.quickEdit;
    const stage = el('qe-stage');
    const canvas = el('qe-canvas');
    const note = el('qe-stage-note');
    const img = qe.img;
    if (!img || !img.naturalWidth || !img.naturalHeight || !qe.draft) {
      el('qe-crop-overlay').classList.add('hidden');
      return;
    }

    const stageRect = stage.getBoundingClientRect();
    const pad = 40;
    const availW = Math.max(80, stageRect.width - pad);
    const availH = Math.max(80, stageRect.height - pad);
    const dpr = Math.min(window.devicePixelRatio || 1, 2);

    const w0 = img.naturalWidth;
    const h0 = img.naturalHeight;
    const draft = qe.draft;
    const showingOriginal = qe.showOriginal || qeHoldOriginal;
    const {width: ow, height: oh} = KiraQuickEdit.orientedSize(w0, h0, draft.rotate90);

    let targetAspect;
    if (showingOriginal) targetAspect = w0 / h0;
    else if (qe.previewCrop) targetAspect = (draft.crop.w * ow) / (draft.crop.h * oh);
    else targetAspect = ow / oh;

    let dispW;
    let dispH;
    if (availW / availH > targetAspect) {
      dispH = availH;
      dispW = dispH * targetAspect;
    } else {
      dispW = availW;
      dispH = dispW / targetAspect;
    }
    dispW = Math.max(1, Math.round(dispW));
    dispH = Math.max(1, Math.round(dispH));

    const pixelW = Math.max(1, Math.round(dispW * dpr));
    const pixelH = Math.max(1, Math.round(dispH * dpr));
    if (canvas.width !== pixelW || canvas.height !== pixelH) {
      canvas.width = pixelW;
      canvas.height = pixelH;
    }
    canvas.style.width = `${dispW}px`;
    canvas.style.height = `${dispH}px`;

    const ctx = canvas.getContext('2d');
    ctx.save();
    ctx.fillStyle = '#101512';
    ctx.fillRect(0, 0, pixelW, pixelH);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';

    if (showingOriginal) {
      ctx.drawImage(img, 0, 0, pixelW, pixelH);
      note.textContent = 'Original';
      note.classList.remove('hidden');
    } else {
      const totalRad = ((draft.rotate90 + draft.angle) * Math.PI) / 180;
      const sx = Math.tan((draft.shear_x * Math.PI) / 180);
      const sy = Math.tan((draft.shear_y * Math.PI) / 180);
      if (qe.previewCrop) {
        const scaleX = pixelW / (draft.crop.w * ow);
        const scaleY = pixelH / (draft.crop.h * oh);
        ctx.translate((0.5 - draft.crop.x) * ow * scaleX, (0.5 - draft.crop.y) * oh * scaleY);
        ctx.scale(scaleX, scaleY);
        note.textContent = 'Cropped preview';
        note.classList.remove('hidden');
      } else {
        const scale = pixelW / ow;
        ctx.translate(pixelW / 2, pixelH / 2);
        ctx.scale(scale, scale);
        note.classList.add('hidden');
      }
      ctx.transform(1, sy, sx, 1, 0, 0);
      ctx.rotate(totalRad);
      ctx.drawImage(img, -w0 / 2, -h0 / 2, w0, h0);
    }
    ctx.restore();

    applyQuickEditTone();
    updateQuickEditCropBox();
  }

  function scheduleQuickEditRender() {
    if (!qeRenderRaf) qeRenderRaf = requestAnimationFrame(renderQuickEditCanvas);
  }

  function syncPhotoInState(updated) {
    const target = photoById(updated.id);
    if (target) Object.assign(target, updated);
  }

  async function persistQuickEditNow(shootId, photoId, draftSnapshot) {
    const payload = KiraQuickEdit.isIdentityQuickEdit(draftSnapshot) ? null : draftSnapshot;
    const qe = state.quickEdit;
    if (qe.shootId === shootId && qe.photoId === photoId) {
      el('qe-status').textContent = 'Saving…';
    }
    try {
      const updated = await post(`/api/shoots/${shootId}/quick-edit`, {photo_id: photoId, quick_edit: payload});
      syncPhotoInState(updated);
      if (qe.shootId === shootId && qe.photoId === photoId) {
        qe.saved = KiraQuickEdit.normalizeQuickEdit(updated.quick_edit);
        el('qe-status').textContent = KiraQuickEdit.quickEditsEqual(qe.draft, qe.saved)
          ? (updated.quick_edit ? 'Saved' : '')
          : 'Unsaved';
      }
      return updated;
    } catch (error) {
      if (qe.shootId === shootId && qe.photoId === photoId) el('qe-status').textContent = 'Not saved';
      toast(error.message, true);
      return null;
    }
  }

  function scheduleQuickEditSave() {
    const qe = state.quickEdit;
    clearTimeout(qe.saveTimer);
    if (!qe.shootId || !qe.photoId || !qe.draft) return;
    if (KiraQuickEdit.quickEditsEqual(qe.draft, qe.saved)) {
      el('qe-status').textContent = qe.saved && !KiraQuickEdit.isIdentityQuickEdit(qe.saved) ? 'Saved' : '';
      return;
    }
    el('qe-status').textContent = 'Unsaved';
    const shootId = qe.shootId;
    const photoId = qe.photoId;
    qe.saveTimer = setTimeout(() => {
      qe.saveTimer = null;
      if (qe.shootId !== shootId || qe.photoId !== photoId) return;
      const snap = KiraQuickEdit.normalizeQuickEdit(qe.draft);
      qe.savePromise = persistQuickEditNow(shootId, photoId, snap);
    }, 450);
  }

  async function flushQuickEditSave() {
    const qe = state.quickEdit;
    if (qe.saveTimer) {
      clearTimeout(qe.saveTimer);
      qe.saveTimer = null;
    }
    if (qe.shootId && qe.photoId && qe.draft && !KiraQuickEdit.quickEditsEqual(qe.draft, qe.saved)) {
      const snap = KiraQuickEdit.normalizeQuickEdit(qe.draft);
      qe.savePromise = persistQuickEditNow(qe.shootId, qe.photoId, snap);
    }
    if (qe.savePromise) {
      try { await qe.savePromise; } finally { qe.savePromise = null; }
    }
  }

  function loadQuickEditPhoto(photoId, version = null, step = previewStep) {
    const photo = photoById(photoId);
    if (!photo || photo.kind === 'video') return;
    const chosen = version || defaultPhotoVersion(photo);
    const file = photo.files.find((f) => f.name === chosen) || viewablePhotoFiles(photo)[0];
    if (!canQuickEditFile(photo, file)) return;

    const qe = state.quickEdit;
    qe.shootId = state.shoot.id;
    qe.photoId = photo.id;
    qe.version = file.name;
    qe.draft = KiraQuickEdit.normalizeQuickEdit(photo.quick_edit);
    qe.saved = KiraQuickEdit.normalizeQuickEdit(photo.quick_edit);
    qe.showOriginal = false;
    qe.previewCrop = false;
    qe.aspectMode = 'free';
    qe.aspectFlipped = false;
    qe.img = null;
    qeHoldOriginal = false;
    previewStep = step;
    const token = ++qe.loadToken;

    el('qe-status').textContent = photo.quick_edit ? 'Saved' : '';
    el('qe-crop-overlay').classList.add('hidden');
    el('qe-canvas').classList.add('hidden');
    el('qe-stage-note').textContent = 'Loading…';
    el('qe-stage-note').classList.remove('hidden');
    updateQuickEditPhoto();
    updateQuickEditControls();

    const img = new Image();
    img.fetchPriority = 'high';
    img.onload = () => {
      if (qe.loadToken !== token) return;
      qe.img = img;
      el('qe-canvas').classList.remove('hidden');
      renderQuickEditCanvas();
      updateQuickEditControls();
    };
    img.onerror = () => {
      if (qe.loadToken !== token) return;
      el('qe-stage-note').textContent = 'No preview available for this file.';
      el('qe-stage-note').classList.remove('hidden');
    };
    // Always load the untouched 1600px base preview so all edits happen live in canvas.
    showWhenReady(img, previews.show(previewUrl(state.shoot.id, photo.id, file.name, 1600), nearbyPreviews(photo, true)));
  }

  function openQuickEdit(photoId, version = null) {
    loadQuickEditPhoto(photoId, version);
    if (!el('quick-edit-dialog').open) el('quick-edit-dialog').showModal();
    requestAnimationFrame(renderQuickEditCanvas);
  }

  async function stepQuickEdit(delta) {
    await flushQuickEditSave();
    const next = adjacentPhoto(state.gridPhotos, qeCurrentPhoto(), delta, true);
    if (!next) return;
    if (el('photo-dialog').open) showPhoto(next.id, delta);
    loadQuickEditPhoto(next.id, null, delta);
  }

  el('qe-prev').addEventListener('click', () => stepQuickEdit(-1));
  el('qe-next').addEventListener('click', () => stepQuickEdit(1));

  el('qe-done').addEventListener('click', async () => {
    await flushQuickEditSave();
    el('quick-edit-dialog').close();
  });

  el('quick-edit-dialog').addEventListener('close', async () => {
    if (el('quick-edit-dialog').open) return;
    // Revoking a blob URL alone leaves its decoded pixels and canvas allocated.
    state.quickEdit.loadToken += 1;
    state.quickEdit.img = null;
    const canvas = el('qe-canvas');
    canvas.width = canvas.height = 0;
    qeCropDrag = null;
    qeHoldOriginal = false;
    el('qe-stage').classList.remove('aligning');
    if (!el('photo-dialog').open) previews.clear();
    await flushQuickEditSave();
    if (state.shoot) renderShoot();
    if (el('photo-dialog').open && state.photo) renderPhoto();
    if (el('compare-dialog').open) renderCompare();
  });

  function commitQuickEditDraft(mode = 'canvas') {
    if (mode === 'tone') applyQuickEditTone();
    else if (mode === 'crop') (state.quickEdit.previewCrop ? renderQuickEditCanvas() : updateQuickEditCropBox());
    else if (mode === 'raf') scheduleQuickEditRender();
    else renderQuickEditCanvas();
    updateQuickEditControls();
    scheduleQuickEditSave();
  }

  function resetQuickEditField(field) {
    if (!state.quickEdit.draft) return;
    state.quickEdit.draft[field] = 0;
    commitQuickEditDraft(field === 'brightness' || field === 'contrast' ? 'tone' : 'raf');
  }

  function applyQuickEditAspect() {
    const qe = state.quickEdit;
    const {width, height} = qeOrientedDimensions();
    const target = qeTargetAspect();
    if (target && width && height) {
      qe.draft.crop = KiraQuickEdit.applyAspectToCrop(qe.draft.crop, target, width / height);
    }
    commitQuickEditDraft('crop');
  }

  // Tone sliders: GPU-accelerated filter update without canvas redraw.
  ['brightness', 'contrast'].forEach((field) => {
    const input = el(`qe-${field}`);
    input.addEventListener('input', () => {
      if (!state.quickEdit.draft) return;
      state.quickEdit.draft[field] = Number(input.value);
      commitQuickEditDraft('tone');
    });
    input.addEventListener('dblclick', () => resetQuickEditField(field));
  });

  // Geometry sliders: live canvas redraw + alignment grid while dragging.
  [['angle', 'qe-angle'], ['shear_x', 'qe-shear-x'], ['shear_y', 'qe-shear-y']].forEach(([field, id]) => {
    const input = el(id);
    input.addEventListener('input', () => {
      if (!state.quickEdit.draft) return;
      el('qe-stage').classList.add('aligning');
      state.quickEdit.draft[field] = Number(input.value);
      commitQuickEditDraft('raf');
    });
    const finishAlign = () => el('qe-stage').classList.remove('aligning');
    input.addEventListener('change', finishAlign);
    input.addEventListener('pointerup', finishAlign);
    input.addEventListener('blur', finishAlign);
    input.addEventListener('dblclick', () => resetQuickEditField(field));
  });

  // Double-click any slider label to reset that control to 0.
  el('quick-edit-dialog').addEventListener('dblclick', (event) => {
    const label = event.target.closest('[data-qe-reset]');
    if (label) resetQuickEditField(label.dataset.qeReset);
  });

  // 90° rotation buttons (rotates existing crop along with the image).
  function rotateQuickEdit90(direction) {
    const draft = state.quickEdit.draft;
    if (!draft) return;
    draft.rotate90 = (draft.rotate90 + (direction > 0 ? 90 : 270)) % 360;
    draft.crop = KiraQuickEdit.rotateCrop90(draft.crop, direction);
    commitQuickEditDraft('canvas');
  }
  el('qe-rot-ccw').addEventListener('click', () => rotateQuickEdit90(-1));
  el('qe-rot-cw').addEventListener('click', () => rotateQuickEdit90(1));

  // Trim corners: largest inscribed rectangle inside rotated/sheared image.
  el('qe-trim-corners').addEventListener('click', () => {
    const draft = state.quickEdit.draft;
    const {width, height} = qeOrientedDimensions();
    if (!draft || !width || !height) return;
    const target = qeTargetAspect() || ((draft.crop.w * width) / (draft.crop.h * height));
    draft.crop = KiraQuickEdit.inscribedCrop(width, height, draft.angle, draft.shear_x, draft.shear_y, target);
    commitQuickEditDraft('canvas');
  });

  // Aspect ratio presets and flip.
  document.querySelectorAll('[data-qe-aspect]').forEach((btn) => btn.addEventListener('click', () => {
    const qe = state.quickEdit;
    if (!qe.draft) return;
    qe.aspectMode = btn.dataset.qeAspect;
    qe.aspectFlipped = false;
    applyQuickEditAspect();
  }));

  el('qe-aspect-flip').addEventListener('click', () => {
    const qe = state.quickEdit;
    if (!qe.draft || qe.aspectMode === 'free' || qe.aspectMode === '1:1') return;
    qe.aspectFlipped = !qe.aspectFlipped;
    applyQuickEditAspect();
  });

  el('qe-crop-reset').addEventListener('click', () => {
    const qe = state.quickEdit;
    if (!qe.draft) return;
    qe.aspectMode = 'free';
    qe.aspectFlipped = false;
    qe.draft.crop = KiraQuickEdit.defaultCrop();
    commitQuickEditDraft('crop');
  });

  el('qe-original').addEventListener('click', () => {
    state.quickEdit.showOriginal = !state.quickEdit.showOriginal;
    renderQuickEditCanvas();
    updateQuickEditControls();
  });

  el('qe-preview-crop').addEventListener('click', () => {
    state.quickEdit.previewCrop = !state.quickEdit.previewCrop;
    renderQuickEditCanvas();
    updateQuickEditControls();
  });

  el('qe-reset-all').addEventListener('click', () => {
    const qe = state.quickEdit;
    if (!qe.draft) return;
    qe.draft = KiraQuickEdit.defaultQuickEdit();
    qe.aspectMode = 'free';
    qe.aspectFlipped = false;
    qe.showOriginal = false;
    commitQuickEditDraft('canvas');
  });

  el('qe-to-edit').addEventListener('click', () => guarded(el('qe-to-edit'), () => triageViewer('to-edit', true)));
  el('qe-reject').addEventListener('click', () => guarded(el('qe-reject'), () => triageViewer('reject', true)));

  // Optional: bake adjustments into a real read-only _editN.jpg file in the shoot.
  el('qe-save-edit').addEventListener('click', () => guarded(el('qe-save-edit'), async () => {
    const qe = state.quickEdit;
    const photo = qeCurrentPhoto();
    if (!photo || !qe.draft || KiraQuickEdit.isIdentityQuickEdit(qe.draft)) return;
    if (qe.saveTimer) { clearTimeout(qe.saveTimer); qe.saveTimer = null; }
    const result = await post(`/api/shoots/${qe.shootId}/quick-edit/save`, {
      photo_id: photo.id,
      quick_edit: qe.draft,
      source: qe.version,
    });
    qe.draft = KiraQuickEdit.defaultQuickEdit();
    qe.saved = KiraQuickEdit.defaultQuickEdit();
    await openShoot(qe.shootId, true);
    if (result.file && state.photo?.id === photo.id) state.version = result.file;
    toast(result.file ? `Saved as ${result.file}` : 'Saved edit');
    el('quick-edit-dialog').close();
  }));

  // Interactive pointer drag on the crop box and 8 handles.
  el('qe-crop-overlay').addEventListener('pointerdown', (event) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    const target = event.target.closest('[data-qe-handle]');
    if (!target || !state.quickEdit.draft) return;
    const rect = el('qe-crop-overlay').getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    event.preventDefault();
    target.setPointerCapture(event.pointerId);
    qeCropDrag = {
      pointerId: event.pointerId,
      target,
      handle: target.dataset.qeHandle,
      startX: event.clientX,
      startY: event.clientY,
      startCrop: {...state.quickEdit.draft.crop},
      rect,
    };
  });

  el('qe-crop-overlay').addEventListener('pointermove', (event) => {
    if (!qeCropDrag || event.pointerId !== qeCropDrag.pointerId || !state.quickEdit.draft) return;
    const dx = (event.clientX - qeCropDrag.startX) / qeCropDrag.rect.width;
    const dy = (event.clientY - qeCropDrag.startY) / qeCropDrag.rect.height;
    const {width, height} = qeOrientedDimensions();
    const imgAspect = width && height ? width / height : 1;
    state.quickEdit.draft.crop = KiraQuickEdit.resizeCrop(
      qeCropDrag.startCrop,
      qeCropDrag.handle,
      dx,
      dy,
      qeTargetAspect(),
      imgAspect,
    );
    updateQuickEditCropBox();
    updateQuickEditControls();
    scheduleQuickEditSave();
  });

  const endQuickEditDrag = (event) => {
    if (!qeCropDrag || (event && event.pointerId !== qeCropDrag.pointerId)) return;
    if (event && qeCropDrag.target.hasPointerCapture?.(event.pointerId)) {
      qeCropDrag.target.releasePointerCapture(event.pointerId);
    }
    qeCropDrag = null;
  };
  el('qe-crop-overlay').addEventListener('pointerup', endQuickEditDrag);
  el('qe-crop-overlay').addEventListener('pointercancel', endQuickEditDrag);

  window.addEventListener('resize', () => {
    if (el('quick-edit-dialog').open) scheduleQuickEditRender();
  });

  // Keyboard shortcuts inside Quick Edit.
  document.addEventListener('keydown', (event) => {
    if (!el('quick-edit-dialog').open || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === '\\') {
      if (!qeHoldOriginal) {
        qeHoldOriginal = true;
        renderQuickEditCanvas();
        updateQuickEditControls();
      }
      return;
    }
    const inInput = Boolean(event.target.closest('input, select, textarea'));
    const step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
    if (step) {
      if (inInput) return;
      event.preventDefault();
      stepQuickEdit(step);
      return;
    }
    if (event.repeat || inInput) return;
    const key = event.key.toLowerCase();
    if (key === 'p') { event.preventDefault(); el('qe-preview-crop').click(); }
    else if (key === '[') { event.preventDefault(); rotateQuickEdit90(-1); }
    else if (key === ']') { event.preventDefault(); rotateQuickEdit90(1); }
    else if (key === 'e') { event.preventDefault(); el('qe-to-edit').click(); }
    else if ((key === 'x' && !qeCurrentPhoto()?.rejected) || (key === 'u' && qeCurrentPhoto()?.rejected)) {
      event.preventDefault();
      el('qe-reject').click();
    }
  });

  document.addEventListener('keyup', (event) => {
    if (event.key === '\\' && qeHoldOriginal) {
      qeHoldOriginal = false;
      if (el('quick-edit-dialog').open) {
        renderQuickEditCanvas();
        updateQuickEditControls();
      }
    }
  });

  // -- Folder browser -------------------------------------------------------------------------

  // Only the Windows app has this; it shows the Windows folder picker. A browser gets Kira's own.
  const windowsApp = window.chrome?.webview;
  windowsApp?.addEventListener('message', ({data}) => {
    if (data.type === 'folder') useFolder(data.path);
    if (data.type === 'update') offerUpdate(data);
    if (data.type === 'update-failed') { toast(data.message, true); offerUpdate(state.update); }
  });

  document.querySelectorAll('[data-browse]').forEach((button) => button.addEventListener('click', () => {
    state.browseTarget = button.dataset.browse;
    const start = el(state.browseTarget).value || '';
    if (windowsApp) return windowsApp.postMessage({type: 'pick-folder', start});
    browse(start);
    el('browse-dialog').showModal();
  }));

  function useFolder(path) {
    el(state.browseTarget).value = path;
    el(state.browseTarget).dispatchEvent(new Event('change'));
  }

  async function browse(path) {
    try {
      const result = await api(`/api/browse?path=${encodeURIComponent(path)}`);
      state.browsePath = result.current;
      el('browse-current').textContent = result.current || 'Choose a drive';
      el('browse-choose').disabled = !result.current;
      el('browse-crumbs').innerHTML = result.breadcrumbs.map((crumb) => `<button type="button" data-path="${escapeHtml(crumb.path)}">${escapeHtml(crumb.name)}</button>`).join('<span>›</span>');
      const up = result.parent !== null && result.current ? `<li><button type="button" data-path="${escapeHtml(result.parent)}">↑ Up</button></li>` : (result.current ? '<li><button type="button" data-path="">↑ Local drives</button></li>' : '');
      el('browse-list').innerHTML = up + result.directories.map((dir) => `<li><button type="button" data-path="${escapeHtml(dir.path)}">${escapeHtml(dir.name || dir.path)}</button></li>`).join('');
    } catch (error) {
      if (path) return browse('');
      toast(error.message, true);
    }
  }

  el('browse-dialog').addEventListener('click', (event) => {
    const target = event.target.closest('[data-path]');
    if (target) browse(target.dataset.path);
  });
  el('browse-choose').addEventListener('click', () => {
    useFolder(state.browsePath);
    el('browse-dialog').close();
  });

  // -- Updates (Windows app) ------------------------------------------------------------------

  const UPDATE_CHECK_MS = 12 * 60 * 60 * 1000;
  if (windowsApp) {
    const findUpdate = () => windowsApp.postMessage({type: 'find-update'});
    findUpdate();
    setInterval(findUpdate, UPDATE_CHECK_MS);
  }

  function offerUpdate(update) {
    state.update = update;
    el('update').classList.remove('hidden');
    el('update-text').textContent = `Kira ${update.version} is ready to install.`;
    el('update-notes').href = update.notes;
    el('update-install').disabled = false;
  }
  el('update-install').addEventListener('click', () => {
    el('update-install').disabled = true;
    el('update-text').textContent = `Downloading Kira ${state.update.version}. Kira closes for a moment and opens again.`;
    windowsApp.postMessage({type: 'install-update'});
  });

  // -- Import ---------------------------------------------------------------------------------

  el('import-from').addEventListener('change', (event) => {
    localStorage.setItem('kira-import', event.target.value);
    location.hash = `import/${event.target.value}`;
  });

  function showImport(source = localStorage.getItem('kira-import')) {
    const folder = source !== 'google' || !state.bootstrap?.photos_web;
    el('import-from').value = folder ? 'folder' : 'google';
    el('import-folder').classList.toggle('hidden', !folder);
    el('import-google').classList.toggle('hidden', folder);
    el('gp-source-actions').classList.toggle('hidden', folder);
    if (!folder) return loadGPhotos();
    renderImport();
    guarded(null, async () => { if (!(await findCards())) await describeSource(); });
  }

  // Memory cards show up while the page is open. True when that changed the folder to import from.
  let cards = [];
  async function findCards() {
    const found = (await api('/api/import/cards')).cards;
    if (JSON.stringify(found) === JSON.stringify(cards)) return false;
    const input = el('import-source');
    const removed = cards.some((card) => card.path === input.value) && !found.some((card) => card.path === input.value);
    cards = found;
    renderCards();
    if (input.value && !removed) return false;
    input.value = cards[0]?.path || '';
    await describeSource();
    return true;
  }
  setInterval(() => {
    if (!state.desktop || document.hidden || !el('import-folder').checkVisibility()) return;
    findCards().catch(() => { /* offline */ });
  }, 4000);

  function renderCards() {
    el('import-cards').innerHTML = cards.map((card) => `<button type="button" class="quiet-button small ${card.path === el('import-source').value ? 'active' : ''}" data-card="${escapeHtml(card.path)}">${escapeHtml(card.name)}</button>`).join('');
  }
  el('import-cards').addEventListener('click', (event) => {
    const card = event.target.closest('[data-card]');
    if (!card) return;
    el('import-source').value = card.dataset.card;
    describeSource();
  });
  el('import-source').addEventListener('change', () => describeSource());

  let sourceRequest = 0;
  let suggestedName = '';
  async function describeSource() {
    const request = ++sourceRequest;
    const path = el('import-source').value.trim();
    renderCards();
    let found = {};
    let message = 'Plug in a memory card, or choose a folder.';
    if (path) {
      el('import-found').textContent = 'Looking for photos…';
      try {
        found = await api(`/api/import/source?path=${encodeURIComponent(path)}`);
        const fresh = found.new === found.total ? '' : found.new ? ` · ${found.new} new` : ' · all imported';
        message = found.total ? `${plural(found.total, 'photo or video', 'photos and videos')}${fresh}` : 'No photos or videos here.';
      } catch (error) {
        message = error.message;
      }
      if (request !== sourceRequest) return;
    }
    el('import-found').textContent = message;
    // Only replace a name the user has not touched.
    const name = el('import-shoot-name');
    if (name.value && name.value !== suggestedName) return;
    suggestedName = shootNameFor(found.first, found.last);
    name.value = suggestedName;
  }

  function shootOptions(select) {
    const current = select.value;
    select.innerHTML = '<option value="">New shoot…</option>' + state.library.shoots.map((shoot) => `<option value="${shoot.id}">${escapeHtml(shoot.name)}</option>`).join('');
    select.value = state.library.shoots.some((s) => s.id === current) ? current : '';
  }

  function renderImport() {
    shootOptions(el('import-shoot'));
    el('import-shoot-name').classList.toggle('hidden', Boolean(el('import-shoot').value));
  }
  el('import-shoot').addEventListener('change', renderImport);

  function shootChoice(select, input) {
    return select.value ? {shoot_id: select.value} : {shoot_name: input.value.trim()};
  }

  function describeImport(report) {
    const counts = report.counts || {};
    const labels = {new: 'new items', original: 'extra originals (RAW/JPEG pairs)', edit: 'edits filed with their originals', copy: 'lower-quality copies set aside', duplicate: 'already in the library', review: 'waiting for review', sidecar: 'sidecars', project: 'project files', loose: 'loose files', ignored: 'ignored'};
    const lines = Object.entries(counts).map(([key, value]) => `<li>${value} ${escapeHtml(labels[key] || key)}</li>`);
    if (report.recognised) lines.push(`<li class="muted">${report.recognised} recognised without copying them</li>`);
    if (report.failed?.length) lines.push(`<li class="error-text">${report.failed.length} failed: ${escapeHtml(report.failed.slice(0, 3).map((f) => `${f.name} (${f.error})`).join(', '))}</li>`);
    return `<ul>${lines.join('') || '<li>Nothing new.</li>'}</ul>`;
  }

  el('import-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const button = event.submitter;
    guarded(button, async () => {
      const task = await post('/api/import', {source: el('import-source').value, ...shootChoice(el('import-shoot'), el('import-shoot-name'))});
      el('import-result').innerHTML = '<p class="muted">Importing… you can keep working.</p>';
      watchTask(task, async (done) => {
        await loadLibrary();
        renderImport();
        describeSource();
        if (done.state === 'done') {
          el('import-result').innerHTML = describeImport(done.result) + `<a href="#shoot/${done.result.shoot_id}">Open the shoot →</a>`;
        } else {
          el('import-result').innerHTML = `<p class="error-text">${escapeHtml(done.error || done.state)}</p>`;
        }
      });
    });
  });

  el('import-check').addEventListener('click', () => guarded(el('import-check'), async () => {
    const result = await post('/api/import/check', {source: el('import-source').value});
    const verdict = result.safe_to_wipe
      ? '<p class="notice ok">Safe to wipe: every file is in the library and backed up.</p>'
      : `<p class="notice warn">Not yet safe to wipe.</p>`;
    el('import-result').innerHTML = `${verdict}<ul><li>${result.imported} of ${result.total} files are in the library</li><li>${result.backed_up} backed up to Drive or Google Photos</li>${result.not_imported.length ? `<li>Not imported: ${escapeHtml(result.not_imported.slice(0, 8).join(', '))}${result.not_imported.length > 8 ? '…' : ''}</li>` : ''}</ul>`;
  }));

  // -- Sync -------------------------------------------------------------------------------------

  const {syncRows, areaOf, attention, headline, progressLabel} = KiraSync;
  const savedChoices = () => JSON.parse(localStorage.getItem('kira-sync') || '{}');
  let syncRequest = 0;
  let syncTimer = null;
  let syncShown = '';
  // Steps the user ticked or unticked. Cards and missing files are a new question every time.
  const ASK_EACH_TIME = ['card', 'restore'];
  let syncChoices = savedChoices();
  const syncNames = new Map();
  state.syncRows = [];

  const syncSteps = () => state.syncRows.flatMap((item) => item.steps);
  const isChosen = (step) => syncChoices[step.key] ?? !step.optional;

  async function showSync(arg) {
    if (arg !== 'check') return guarded(null, loadSync);
    history.replaceState(null, '', '#sync'); // so a reload or the back button does not check again
    await guarded(null, checkSync);
  }

  async function checkSync() {
    syncNames.clear();
    watchSync(await post('/api/sync/check'));
    await loadSync();
  }

  function watchSync(task) {
    if (state.watched.has(task.id)) return;
    watchTask(task, async () => {
      if (task.kind === 'sync-run') syncChoices = savedChoices();
      await loadLibrary();
      await loadSync();
    });
  }

  async function loadSync() {
    const request = ++syncRequest;
    const result = await api('/api/sync');
    if (request !== syncRequest) return;
    clearTimeout(syncTimer);
    if (result.task) {
      watchSync(result.task);
      syncTimer = setTimeout(() => {
        if (!el('view-sync').classList.contains('hidden')) loadSync().catch(() => { /* offline */ });
      }, 1000);
    }
    const typing = document.activeElement?.closest('#sync-rows input[list]');
    const shown = JSON.stringify([result, state.bootstrap.network]);
    if (shown === syncShown || typing) return;
    syncShown = shown;
    renderSync(result);
  }

  function renderSync({report, checked_at: checkedAt, outcomes, busy, task}) {
    const rows = syncRows(report, {network: state.bootstrap.network, now: Date.now(), when});
    state.syncRows = rows;
    const checked = Boolean(checkedAt);
    el('sync-headline').textContent = task ? `${task.kind === 'sync-check' ? 'Checking' : task.current || 'Syncing'}…`
      : checked ? headline(rows)
        : 'See in one go what is out of step between your shoot folders, cards, mobile, Google Drive and Google Photos.';
    el('sync-checked').textContent = checked && !task ? `Checked ${when(checkedAt)}` : '';
    el('sync-stop').classList.toggle('hidden', !task);
    el('sync-check').disabled = Boolean(task);
    el('sync-check').textContent = checked ? 'Check again' : 'Check everything';
    setBadge('sync-badge', checked ? attention(rows) : 0);
    el('sync-shoots').innerHTML = state.library.shoots.map((shoot) => `<option value="${escapeHtml(shoot.name)}"></option>`).join('');
    renderOutcomes(outcomes, Boolean(task));
    const running = task?.kind === 'sync-run';
    const done = new Set(outcomes.map((outcome) => outcome.key));
    el('sync-rows').innerHTML = rows.map((item) => {
      const job = busy[areaOf(item)];
      const label = job ? (running && item.state !== 'unknown' ? 'Syncing…' : 'Checking…')
        : running ? progressLabel(item, isChosen, done) : item.label;
      const color = {ok: 'ok', todo: 'warn', you: 'warn', failed: 'failed'}[item.state] || '';
      const pill = label === 'Done' ? 'ok' : label === item.label ? color : '';
      const lines = item.lines.map((line) =>
        `<p class="${line.needs ? '' : 'muted'}">${escapeHtml(line.text)}${line.href ? ` <a href="${escapeHtml(line.href)}">${escapeHtml(line.label)} →</a>` : ''}</p>`).join('');
      return `<div class="card stack sync-row">
        <div class="row spread"><h2>${escapeHtml(item.title)}</h2><span class="pill ${pill}">${escapeHtml(label)}</span></div>
        ${item.steps.map((step) => syncStep(step, task)).join('')}${lines}
        ${job?.total ? `<div class="bar"><span style="width:${Math.round((job.done / job.total) * 100)}%"></span></div>` : ''}
        ${job?.current ? `<p class="muted small-text task-current">${escapeHtml(job.current)}</p>` : ''}
      </div>`;
    }).join('');
    updateSyncButton(Boolean(task));
  }

  function syncStep(step, task) {
    const id = `sync-step-${escapeHtml(step.key)}`;
    const disabled = task ? 'disabled' : '';
    const name = step.step === 'card'
      ? `<input type="text" list="sync-shoots" data-sync-name="${escapeHtml(step.path)}" value="${escapeHtml(syncNames.get(step.path) ?? step.name)}" placeholder="Shoot name" aria-label="Shoot for the new photos" title="A new shoot, or one you already have" ${disabled}>` : '';
    return `<div class="sync-step">
      <input type="checkbox" id="${id}" data-sync-step="${escapeHtml(step.key)}" ${isChosen(step) ? 'checked' : ''} ${disabled}>
      <div class="row wrap"><label for="${id}">${escapeHtml(step.text)}</label>${name}</div>
      ${step.detail ? `<span class="muted small-text">${escapeHtml(step.detail)}</span>` : ''}
    </div>`;
  }

  function updateSyncButton(busy) {
    const steps = syncSteps();
    const count = steps.filter(isChosen).length;
    el('sync-run').textContent = `Sync now (${count})`;
    el('sync-run').disabled = busy || !count;
    el('sync-run').classList.toggle('hidden', !steps.length);
    el('sync-check').classList.toggle('primary-button', !steps.length);
    el('sync-check').classList.toggle('quiet-button', steps.length > 0);
  }

  // One line when all went well, opened when something did not.
  function renderOutcomes(outcomes, busy) {
    const node = el('sync-outcomes');
    const failed = outcomes.filter((outcome) => outcome.error || outcome.result?.failed?.length).length;
    node.classList.toggle('hidden', !outcomes.length);
    node.querySelector('summary').textContent = `${busy ? 'So far' : 'Last sync'}: ${plural(outcomes.length - failed, 'step')} done${failed ? `, ${failed} with problems` : ''}`;
    node.querySelector('div').innerHTML = outcomes.map(describeOutcome).join('');
    if (failed) node.open = true;
  }

  function describeOutcome({step, title, path, result, error}) {
    const body = error ? `<p class="error-text">${escapeHtml(error)}</p>` : {
      card: (r) => `${describeImport(r)}<a href="#shoot/${r.shoot_id}">Open the shoot →</a>`,
      folders: describeFolders,
      restore: describeRestore,
      ipad: (r) => `<p class="notice ok">${plural(r.queued, 'photo')} waiting for the device. Open Kira there to import.</p>`,
      drive: describeBackup,
      backup: describeCardBackup,
      photos: describeFinals,
    }[step](result);
    return `<div><b>${escapeHtml(title)}${path ? ` · ${escapeHtml(path)}` : ''}</b>${body}</div>`;
  }

  function describeFolders(r) {
    const labels = {
      edit: ['new edit', 'new edits'],
      new: ['new photo', 'new photos'],
      original: ['extra original', 'extra originals'],
      copy: ['copy set aside', 'copies set aside'],
      duplicate: ['exact duplicate moved to the trash', 'exact duplicates moved to the trash'],
      review: ['file waiting in Review', 'files waiting in Review'],
      sidecar: ['sidecar', 'sidecars'],
      project: ['project file', 'project files'],
      loose: ['other file', 'other files'],
      changed: ['file changed in place', 'files changed in place'],
      missing: ['file gone from its folder', 'files gone from their folders'],
    };
    const parts = Object.entries(r.counts).map(([key, count]) => plural(count, ...(labels[key] || [key, key])));
    return `<p class="notice ${r.failed.length ? 'warn' : 'ok'}">${escapeHtml(parts.join(', ') || 'Nothing to file')}.</p>
      ${r.waiting.length ? `<p class="notice warn">Still being written or in use: ${escapeHtml(r.waiting.slice(0, 3).join(', '))}${r.waiting.length > 3 ? '…' : ''}</p>` : ''}${failures(r)}`;
  }

  el('sync-check').addEventListener('click', () => guarded(null, checkSync));
  el('sync-stop').addEventListener('click', () => guarded(el('sync-stop'), async () => {
    const {task} = await api('/api/sync');
    if (task) await post(`/api/tasks/${task.id}/cancel`);
    el('sync-headline').textContent = 'Stopping…';
  }));
  el('sync-run').addEventListener('click', () => guarded(null, async () => {
    const steps = syncSteps().filter(isChosen).map(({step, key, path, all_jpegs: allJpegs, name}) => ({
      step, key, path, all_jpegs: allJpegs, shoot_name: step === 'card' ? (syncNames.get(path) ?? name).trim() : undefined,
    }));
    watchSync(await post('/api/sync/run', {steps}));
    await loadSync();
  }));
  el('sync-rows').addEventListener('change', (event) => {
    const step = syncSteps().find((item) => item.key === event.target.dataset.syncStep);
    if (!step) return;
    syncChoices[step.key] = event.target.checked;
    const kept = Object.entries(syncChoices).filter(([key]) => !ASK_EACH_TIME.includes(key.split(' ')[0]));
    localStorage.setItem('kira-sync', JSON.stringify(Object.fromEntries(kept)));
    updateSyncButton(false);
  });
  el('sync-rows').addEventListener('input', (event) => {
    if (event.target.dataset.syncName) syncNames.set(event.target.dataset.syncName, event.target.value);
  });

  // -- Review -----------------------------------------------------------------------------------

  async function loadReview() {
    const {items} = await api('/api/review');
    el('review-empty').classList.toggle('hidden', items.length > 0);
    el('review-list').innerHTML = items.map((item) => `
      <div class="card review-item" data-review="${item.id}">
        <img loading="lazy" src="${withToken(`/api/review/${item.id}/preview?size=480`)}" alt="" onerror="this.classList.add('hidden')">
        <div class="stack">
          <b>${escapeHtml(item.name)}</b>
          <span class="muted">${escapeHtml(item.reason)} · from ${escapeHtml(sourceLabel(item.source))}${item.capture_time ? ` · taken ${escapeHtml(day(item.capture_time))}` : ''}</span>
          <div class="candidates">${item.candidates.map((c) => `
            <div class="candidate">
              ${c.cover ? `<img loading="lazy" src="${previewUrl(c.shoot_id, c.photo_id, c.cover)}" alt="">` : '<div class="no-cover"></div>'}
              <span>${escapeHtml(c.stem)}<br><span class="muted">${escapeHtml(c.shoot_name)}</span></span>
              <button class="primary-button small" type="button" data-action="edit" data-shoot="${c.shoot_id}" data-photo="${c.photo_id}">Edit of this</button>
              <button class="quiet-button small" type="button" data-action="copy" data-shoot="${c.shoot_id}" data-photo="${c.photo_id}">Copy of this</button>
            </div>`).join('')}</div>
          <div class="row">
            <button class="quiet-button small" type="button" data-action="new">It's a new photo</button>
            <button class="danger-button small" type="button" data-action="discard">Discard</button>
          </div>
        </div>
      </div>`).join('');
  }

  el('review-list').addEventListener('click', (event) => {
    const button = event.target.closest('[data-action]');
    if (!button) return;
    const id = button.closest('[data-review]').dataset.review;
    guarded(button, async () => {
      await post(`/api/review/${id}`, {action: button.dataset.action, shoot_id: button.dataset.shoot, photo_id: button.dataset.photo});
      await Promise.all([loadReview(), loadLibrary()]);
    });
  });

  // -- Recently received -------------------------------------------------------------------------

  let receivedLimit = 120;
  let receivedRequest = 0;
  let received = [];
  let receivedIndex = 0;
  const dimensions = (item) => item.width && item.height ? `${item.width} × ${item.height}` : '';
  const backupLabel = (item) => item.drive_backup ? 'On Google Drive' : 'Not on Google Drive';

  async function loadReceived() {
    const request = ++receivedRequest;
    if (!received.length) el('received-summary').textContent = 'Checking for duplicate edits…';
    const {items, total, review_count} = await api(`/api/ipad/received?limit=${receivedLimit}`);
    if (request !== receivedRequest || el('received-dialog').open) return;
    el('received-offline').classList.toggle('hidden', state.library?.online !== false);
    el('received-review').classList.toggle('hidden', !review_count);
    el('received-review').querySelector('a').textContent = `Match ${plural(review_count, 'more file')} in Review →`;
    el('received-more').classList.toggle('hidden', items.length >= total);
    el('received-summary').textContent = !total ? 'Nothing received yet.'
      : items.length === total ? plural(total, 'file') : `Latest ${items.length} of ${total} files`;
    if (JSON.stringify(items) === JSON.stringify(received)) return;
    received = items;
    const groups = new Map();
    items.forEach((item, index) => {
      const date = item.added_at ? new Date(item.added_at).toLocaleDateString(undefined, {dateStyle: 'long'}) : 'Earlier';
      if (!groups.has(date)) groups.set(date, []);
      groups.get(date).push(index);
    });
    el('received-groups').innerHTML = [...groups].map(([date, indices]) => {
      const backed = indices.filter((index) => items[index].drive_backup).length;
      return `<section class="received-day">
        <h2>${escapeHtml(date)} · ${plural(indices.length, 'file')}</h2>
        <p class="muted small-text">${backed} of ${indices.length} on Google Drive</p>
        <div class="photo-grid">${indices.map((index) => {
          const item = items[index];
          const title = escapeHtml(`${item.name} · ${when(item.added_at)} · ${backupLabel(item)}`);
          return `<div class="photo-card" title="${title}">
            <button type="button" class="photo-open" data-received="${index}" aria-label="View ${escapeHtml(item.name)}">
              <img loading="lazy" src="${previewUrl(item.shoot_id, item.photo_id, item.name)}" alt="">
            </button>
            <div class="photo-badges"><span class="pill edited">${escapeHtml(roleLabel(item))}</span></div>
            <div class="photo-caption"><span><b>${escapeHtml(item.shoot_name)}</b> · ${dimensions(item)}</span>
              <span class="muted">${escapeHtml(item.name)}</span></div>
          </div>`;
        }).join('')}</div>
      </section>`;
    }).join('');
  }

  function viewReceived(index) {
    const item = received[index];
    if (!item) return;
    receivedIndex = index;
    const {shoot_id, photo_id, name} = item;
    const video = isVideoName(name) ? fileUrl(shoot_id, photo_id, name, '?inline=1') : '';
    setViewer(el('received-viewer'), previewUrl(shoot_id, photo_id, name, 1600), video);
    el('received-name').textContent = name;
    el('received-meta').textContent = [roleLabel(item), dimensions(item), when(item.added_at), backupLabel(item)].filter(Boolean).join(' · ');
    el('received-shoot').textContent = `Open ${item.shoot_name} →`;
    el('received-shoot').href = `#shoot/${shoot_id}`;
    el('received-prev').disabled = index === 0;
    el('received-next').disabled = index === received.length - 1;
    if (!el('received-dialog').open) el('received-dialog').showModal();
  }

  el('received-refresh').onclick = (event) => guarded(event.currentTarget, loadReceived);
  el('received-more').onclick = (event) => guarded(event.currentTarget, async () => {
    receivedLimit += 120;
    await loadReceived();
  });
  el('received-groups').addEventListener('click', (event) => {
    const button = event.target.closest('[data-received]');
    if (button) viewReceived(Number(button.dataset.received));
  });
  el('received-shoot').onclick = () => el('received-dialog').close();
  el('received-prev').onclick = () => viewReceived(receivedIndex - 1);
  el('received-next').onclick = () => viewReceived(receivedIndex + 1);
  el('received-dialog').addEventListener('keydown', (event) => {
    if (event.target.closest('video')) return;
    if (event.key === 'ArrowLeft') viewReceived(receivedIndex - 1);
    if (event.key === 'ArrowRight') viewReceived(receivedIndex + 1);
  });

  // -- iPad --------------------------------------------------------------------------------------

  const runShortcut = (name, text) => `shortcuts://run-shortcut?name=${encodeURIComponent(name)}&input=text&text=${encodeURIComponent(text)}`;

  function renderShortcuts(shortcuts) {
    const point = (link, shortcut) => {
      link.href = shortcut.url;
      link.textContent = `${shortcut.outdated ? 'Update' : 'Get'} ${shortcut.name}`;
    };
    document.querySelectorAll('[data-shortcut]').forEach((link) => point(link, shortcuts.find(({name}) => name === link.dataset.shortcut)));
    const has = (name) => shortcuts.some((shortcut) => shortcut.name === name && shortcut.installed);
    // Open for someone who has yet to set them up, once, so it stays the way they leave it.
    if (!renderShortcuts.shown) el('ipad-shortcuts').open = !shortcuts.some(({installed}) => installed);
    renderShortcuts.shown = true;
    const outdated = shortcuts.filter((shortcut) => shortcut.outdated);
    el('ipad-updates').classList.toggle('hidden', !outdated.length);
    el('ipad-updates-title').textContent = `${plural(outdated.length, 'shortcut')} on this device ${outdated.length === 1 ? 'is' : 'are'} out of date`;
    el('ipad-updates-setup').classList.toggle('hidden', has('Kira Installer'));
    el('ipad-updates-links').replaceChildren(...outdated.map((shortcut) => {
      const link = document.createElement('a');
      link.className = 'quiet-button small';
      point(link, shortcut);
      return link;
    }));
  }

  let ipadRequest = 0;
  async function loadIpad() {
    const request = ++ipadRequest;
    const {items, import_url, photos_count, replace_url, replace_mode, replacement_counts, ipad_auto_backup, shortcuts} = await api('/api/ipad/outbox');
    if (request !== ipadRequest) return;
    renderShortcuts(shortcuts);
    const modeSelect = el('ipad-replace-mode');
    // Google Photos on the iPad has to back up the exact file, so there is nothing to choose then.
    el('ipad-replace-option').classList.toggle('hidden', !!ipad_auto_backup);
    modeSelect.value = replace_mode === 'fast' ? 'fast' : 'exact';
    modeSelect.onchange = () => guarded(modeSelect, async () => {
      await post('/api/ipad/replace/mode', {mode: modeSelect.value});
    });
    const update = el('ipad-run-cleanup');
    const counts = replacement_counts || {};
    const pending = counts.pending || 0;
    const labels = {
      verified: 'matched', present: 'already in Photos', missing: 'not found in Photos',
      changed: 'with a different original', ambiguous: 'with several matches', saved: 'saved, not confirmed',
      checking: 'not finished', failed: 'not confirmed',
      waiting_full_size: 'waiting for a larger export or a pinned Final',
    };
    const results = Object.entries(labels).filter(([key]) => counts[key]).map(([key, label]) => `${counts[key]} ${label}`);
    el('ipad-replacement-status').textContent = [pending && `${pending} to replace`, ...results].filter(Boolean).join(' · ') || 'Nothing to replace';
    el('ipad-retry-cleanup').classList.toggle('hidden', pending > 0 || !Object.keys(labels).some(key => key !== 'waiting_full_size' && counts[key]));
    update.classList.toggle('hidden', !replace_url || pending === 0);
    el('ipad-get-cleanup').classList.toggle('hidden', !pending || shortcuts.some(({name, installed}) => name === 'Kira Cleanup' && installed));
    if (replace_url && pending) {
      update.textContent = `Update Photos (${Math.min(200, pending)})`;
      update.href = runShortcut('Kira Cleanup', replace_url);
    }
    const visible = items.filter((item) => item.state === 'waiting' || !item.returned);
    el('outbox-empty').classList.toggle('hidden', visible.length > 0);
    el('outbox-list').innerHTML = visible.map((item) => `
      <div class="outbox-item">
        <img loading="lazy" src="${previewUrl(item.shoot_id, item.photo_id, item.file_name)}" alt="" onerror="this.classList.add('hidden')">
        <div><b>${escapeHtml(item.file_name)}</b><br><span class="muted">${escapeHtml(item.shoot_name)} · ${bytes(item.size)} · ${item.state === 'waiting' ? 'waiting' : item.returned ? 'edit received' : 'on your device'}</span></div>
        ${state.desktop ? '' : `<a class="quiet-button small link-button" href="${escapeHtml(item.url)}" download>Download</a>`}
        <button class="quiet-button small" type="button" data-remove="${item.id}" aria-label="Remove">✕</button>
      </div>`).join('');
    const waiting = items.filter((item) => item.state === 'waiting');
    const waitingBytes = waiting.reduce((total, item) => total + item.size, 0);
    setBadge('ipad-badge', waiting.length);
    el('ipad-waiting').textContent = waiting.length
      ? `${plural(waiting.length, 'photo')} waiting · ${bytes(waitingBytes)}`
      : 'No photos waiting';
    const destination = el('ipad-destination');
    destination.value = localStorage.getItem('kira-ipad-destination') === 'photos' ? 'photos' : 'lightroom';
    const shortcutLink = (key, value) => {
      const url = new URL(import_url);
      url.searchParams.set(key, value);
      return runShortcut(destination.value === 'photos' ? 'Kira Photos' : 'Kira Import', url.href);
    };
    const batchSize = el('ipad-batch-size');
    const updateImport = () => {
      const photos = destination.value === 'photos';
      const available = photos ? photos_count : waiting.length;
      const count = Math.min(Number(batchSize.value) || available, available);
      el('ipad-get-photos').classList.toggle('hidden', !photos);
      el('ipad-get-lightroom').classList.toggle('hidden', photos);
      el('ipad-raw-only').classList.toggle('hidden', !photos || photos_count === waiting.length);
      el('ipad-connect').href = shortcutLink('connect', '1');
      el('ipad-connect').classList.remove('hidden');
      el('ipad-import').textContent = photos ? `Save ${count} to Photos` : `Import ${count} into Lightroom`;
      el('ipad-import').href = shortcutLink('limit', batchSize.value);
      el('ipad-batch-download').classList.toggle('hidden', !available);
    };
    destination.onchange = () => {
      localStorage.setItem('kira-ipad-destination', destination.value);
      updateImport();
    };
    batchSize.onchange = updateImport;
    updateImport();
    el('ipad-download-all').href = withToken('/api/ipad/outbox.zip');
    el('ipad-download-all').classList.toggle('hidden', !waiting.length);
    if (state.desktop && state.bootstrap) renderPairing();
  }

  function renderPairing() {
    const {network, network_fixed: fixed, pair_qr_url: qr, ipad_url: url, pair_code: code} = state.bootstrap;
    el('network-closed').classList.toggle('hidden', network);
    el('network-open').classList.toggle('hidden', !network);
    el('network-off').classList.toggle('hidden', !network || fixed);
    if (!network) return;
    el('pair-qr').src = qr;
    el('ipad-url').textContent = url;
    el('pair-code-display').textContent = code;
  }

  const setNetwork = (enabled) => async () => {
    useBootstrap(await post('/api/network', {enabled}));
    renderPairing();
  };
  el('network-on').addEventListener('click', () => guarded(el('network-on'), setNetwork(true)));
  el('network-off').addEventListener('click', () => {
    if (!confirm('Turn off mobile access? Your device stays paired, but it cannot reach Kira until you turn this on again.')) return;
    guarded(el('network-off'), setNetwork(false));
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && state.token && !el('view-ipad').classList.contains('hidden')) guarded(null, loadIpad);
    if (!document.hidden && state.token && !el('view-received').classList.contains('hidden')) guarded(null, loadReceived);
  });

  el('ipad-retry-cleanup').onclick = (event) => guarded(event.currentTarget, async () => {
    await post('/api/ipad/replace/retry', {});
    await loadIpad();
  });

  el('outbox-list').addEventListener('click', (event) => {
    const button = event.target.closest('[data-remove]');
    if (button) guarded(button, async () => { await api(`/api/ipad/outbox/${button.dataset.remove}`, {method: 'DELETE'}); await Promise.all([loadIpad(), loadLibrary()]); });
  });
  el('outbox-clear').addEventListener('click', () => guarded(el('outbox-clear'), async () => {
    if (!confirm('Clear the mobile outbox? This cancels photos waiting to download and removes sent entries from the list. Your library photos stay in place.')) return;
    const {cleared} = await api('/api/ipad/outbox', {method: 'DELETE'});
    await Promise.all([loadIpad(), loadLibrary()]);
    toast(cleared ? `Cleared ${plural(cleared, 'outbox entry', 'outbox entries')}` : 'The mobile outbox is already empty');
  }));

  el('ipad-upload').addEventListener('change', async (event) => {
    const files = [...event.target.files];
    const out = el('ipad-upload-result');
    const lines = [];
    for (const [index, file] of files.entries()) {
      out.innerHTML = `<p class="muted">Sending ${index + 1} of ${files.length}: ${escapeHtml(file.name)}</p>`;
      try {
        const result = await uploadFile('/api/ipad/receive', file);
        lines.push(`<li>${escapeHtml(file.name)}: ${escapeHtml(result.detail || result.status)}${result.small ? ' · Small copy (2048 px)' : ''}</li>`);
      } catch (error) {
        lines.push(`<li class="error-text">${escapeHtml(file.name)}: ${escapeHtml(error.message)}</li>`);
      }
    }
    out.innerHTML = `<ul>${lines.join('')}</ul>`;
    event.target.value = '';
    loadIpad();
    loadLibrary();
  });

  // -- Cloud --------------------------------------------------------------------------------------

  let cloudRequest = 0;
  async function loadCloud() {
    const request = ++cloudRequest;
    const [status, plan] = await Promise.all([
      api('/api/google/status'),
      api('/api/photos/cleanup').catch(() => null),
    ]);
    if (request !== cloudRequest) return;
    const account = status.account;
    el('google-notice').classList.toggle('hidden', account.configured && !account.signed_out);
    el('google-notice').textContent = account.configured ? 'Google signed Kira out. Connect again to continue.'
      : state.bootstrap?.installed ? 'This copy of Kira comes without Google sign-in. The README explains how to add your own under “Google Setup”.'
      : `To enable backup and uploads, save your Google OAuth credentials as google-oauth-client.json in ${state.bootstrap?.data_dir || 'Kira’s data folder'}.`;
    document.querySelectorAll('[data-google]').forEach((button) => { button.disabled = !account.configured; });
    el('google-account').classList.toggle('hidden', !account.connected);
    el('google-account-state').textContent = `Connected to ${[account.drive && 'Drive', account.photos && 'Photos'].filter(Boolean).join(' and ')}`;
    const drive = status.drive;
    el('drive-connect').classList.toggle('hidden', drive.connected);
    el('drive-backup').classList.toggle('hidden', !drive.connected);
    el('drive-facts').classList.toggle('hidden', !drive.connected && !drive.last_run);
    const uploadSize = drive.pending_bytes >= 1e9 ? `${(drive.pending_bytes / 1e9).toFixed(2)} GB` : bytes(drive.pending_bytes);
    el('drive-facts').innerHTML = `
      <dt>Up to date</dt><dd>${plural(drive.backed_up ?? 0, 'shoot')}</dd>
      <dt>To upload</dt><dd>${plural(drive.pending ?? 0, 'shoot')}${drive.pending_bytes ? ` (about ${uploadSize})` : ''}</dd>
      <dt>Last run</dt><dd>${escapeHtml(when(drive.last_run))}</dd>
      ${drive.last_error ? `<dt>Last problem</dt><dd class="error-text">${escapeHtml(drive.last_error)}</dd>` : ''}
      ${status.missing ? `<dt>Missing locally</dt><dd class="error-text">${status.missing} files · ${status.restorable} restorable</dd>` : ''}`;
    const zipSupport = Number.isInteger(drive.finals);
    el('card-zip-options').classList.toggle('hidden', !zipSupport);
    el('drive-backup').disabled = !drive.connected || !zipSupport;
    if (!zipSupport) {
      el('drive-facts').innerHTML = '<dt>Update needed</dt><dd>Restart Kira and reload to enable ZIP backups.</dd>';
    }
    el('drive-restore').classList.toggle('hidden', !status.restorable || !drive.connected);
    const photos = status.photos;
    const web = state.bootstrap.photos_web;
    el('photos-connect').classList.toggle('hidden', photos.upload_connected);
    el('photos-upload').classList.toggle('hidden', !photos.upload_connected);
    el('photos-facts').innerHTML = `
      <dt>To upload</dt><dd>${photos.pending_finals}${photos.skipped_finals ? ` · ${photos.skipped_finals} unsupported` : ''}</dd>
      ${photos.ipad_auto_backup ? `<dt>Waiting for mobile</dt><dd>${photos.waiting_for_ipad}</dd>` : ''}
      ${web ? `<dt>Photos web</dt><dd>${photos.web_signed_in ? escapeHtml(photos.web.account || 'Signed in') : 'Not signed in'}</dd>
      <dt>Last check</dt><dd>${escapeHtml(when(photos.last_check))}</dd>` : ''}
      ${web && photos.phone_not_in_photos ? `<dt>Phone photos without an exact copy</dt><dd>${photos.phone_not_in_photos}</dd>` : ''}`;
    el('photos-upload').disabled = !photos.web_signed_in && !photos.pending_finals;
    el('photos-upload').textContent = photos.web_signed_in ? 'Sync Finals' : 'Upload Finals';
    el('photos-facts').classList.toggle('hidden', !web && !photos.upload_connected);
    el('photos-check').disabled = !photos.web_signed_in;
    // It keeps iPad edits from uploading even without Photos web, so it stays in reach while it is on.
    el('photos-ipad-backup-option').classList.toggle('web-on', !photos.ipad_auto_backup);
    el('photos-ipad-backup').checked = !!photos.ipad_auto_backup;
    el('photos-ipad-backup').disabled = typeof photos.ipad_auto_backup !== 'boolean';
    el('photos-ipad-archive').checked = !!photos.ipad_archive;
    el('photos-ipad-archive').disabled = typeof photos.ipad_archive !== 'boolean' ||
      (!photos.ipad_archive && (!photos.web_signed_in || !photos.web.account));
    el('cleanup-plan').disabled = !photos.web_signed_in;
    el('web-signin').textContent = photos.web_signed_in ? 'Sign out of Photos web' : 'Sign in to Photos web';
    const warn = (drive.pending || 0) + (status.missing || 0);
    setBadge('cloud-badge', warn);
    // A backup or upload can refresh Cloud while the user is choosing what to archive.
    const listed = new Set(state.cleanup.map((item) => item.media_key));
    state.cleanup = plan?.items || [];
    state.cleanupChosen = new Set(state.cleanup.map((item) => item.media_key)
      .filter((key) => !listed.has(key) || state.cleanupChosen.has(key)));
    renderCleanup();
    if (!plan) el('cleanup-list').textContent = 'Could not load the saved selection. Click Find copies to try again.';
  }

  const cleanupActions = {trash: 'Trash', archive: 'Archive', reject: 'Rejects album'};

  function renderCleanup() {
    const items = state.cleanup;
    el('cleanup-actions').classList.toggle('hidden', !items.length);
    el('cleanup-list').innerHTML = items.length ? items.map((item) => `
      <label class="cleanup-item">
        <input type="checkbox" data-key="${escapeHtml(item.media_key)}" ${state.cleanupChosen.has(item.media_key) ? 'checked' : ''}>
        <img loading="lazy" src="${previewUrl(item.shoot_id, item.photo_id, item.name)}" alt="" onerror="this.classList.add('hidden')">
        <span><b>${escapeHtml(item.name)}</b><br><span class="muted">${escapeHtml(item.shoot_name)} · ${escapeHtml(item.reason_text)} → ${cleanupActions[item.action]}</span></span>
      </label>`).join('') : '';
    el('cleanup-apply').textContent = `Tidy up ${state.cleanupChosen.size}`;
    el('cleanup-apply').disabled = !state.cleanupChosen.size;
    el('cleanup-toggle').textContent = state.cleanupChosen.size === items.length ? 'Select none' : 'Select all';
  }

  el('cleanup-list').addEventListener('change', (event) => {
    const key = event.target.dataset.key;
    if (!key) return;
    event.target.checked ? state.cleanupChosen.add(key) : state.cleanupChosen.delete(key);
    renderCleanup();
  });
  el('cleanup-toggle').addEventListener('click', () => {
    state.cleanupChosen = state.cleanupChosen.size === state.cleanup.length ? new Set() : new Set(state.cleanup.map((item) => item.media_key));
    renderCleanup();
  });

  document.querySelectorAll('[data-google]').forEach((button) => button.addEventListener('click', () => guarded(button, async () => {
    const {google: service} = button.dataset;
    const {url} = await post('/api/google/connect', {service});
    window.open(url, '_blank');
    const poll = setInterval(async () => {
      const status = await api('/api/google/status');
      if (status.account[service]) { clearInterval(poll); loadCloud(); }
    }, 3000);
    setTimeout(() => clearInterval(poll), 300000);
  })));
  el('google-disconnect').addEventListener('click', () => guarded(el('google-disconnect'), async () => { await post('/api/google/disconnect'); loadCloud(); }));

  el('web-signin').addEventListener('click', () => guarded(el('web-signin'), async () => {
    const status = await api('/api/google/status');
    if (status.photos.web_signed_in) {
      if (!confirm('Sign Kira out of the Google Photos web session?')) return;
      await api('/api/google/web-session', {method: 'DELETE'});
      return loadCloud();
    }
    if (await webSignIn('photos-result')) loadCloud();
  }));

  el('photos-web-toggle').addEventListener('click', () => guarded(el('photos-web-toggle'), async () => {
    const enabled = !state.bootstrap.photos_web;
    if (!enabled && !confirm('Turn this off? Kira signs out of Photos web. Your library and Google Photos stay as they are.')) return;
    useBootstrap(await post('/api/photos/web', {enabled}));
    if (enabled) toast('Turned on. Next, sign in to Photos web.');
    else setBadge('gphotos-badge', 0);
    await loadCloud();
  }));

  // Opens the Google Photos web sign-in window and reports progress in `output`; true once signed in.
  async function webSignIn(output) {
    await post('/api/google/web-signin');
    el(output).innerHTML = '<p class="muted">Sign in to Google Photos in the window that opened. When your photos appear, close that window.</p>';
    for (let attempt = 0; attempt < 400; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, 2500));
      const web = await api('/api/google/web-signin');
      const signin = web.sign_in || {};
      if (signin.status === 'verifying') el(output).innerHTML = '<p class="muted">Checking the sign-in…</p>';
      // Only a finished, verified sign-in counts; an older saved session may still be on file.
      if (signin.status === 'completed' && web.connected) { el(output).innerHTML = `<p class="notice ok">Signed in${web.account ? ` as ${escapeHtml(web.account)}` : ''}.</p>`; return true; }
      if (['failed', 'cancelled'].includes(signin.status)) { el(output).innerHTML = `<p class="error-text">${escapeHtml(signin.error || 'Sign-in was cancelled')}</p>`; return false; }
    }
    return false;
  }

  function cloudTask(button, path, output, describe, payload) {
    button.addEventListener('click', () => guarded(button, async () => {
      const task = await post(path, payload?.());
      el(output).innerHTML = `<p class="muted">${escapeHtml(task.title)}…</p>`;
      watchTask(task, async (done) => {
        el(output).innerHTML = done.state === 'done' ? describe(done.result) : `<p class="error-text">${escapeHtml(done.error || done.state)}</p>`;
        loadCloud();
      });
    }));
  }

  const failures = (result) => (result.failed?.length ? `<p class="error-text">${result.failed.length} failed, e.g. ${escapeHtml(result.failed[0].file)}: ${escapeHtml(result.failed[0].error)}</p>` : '');
  const describeBackup = (r) => `<p class="notice ${r.failed.length ? 'warn' : 'ok'}">${plural(r.uploaded, 'new ZIP')}, ${r.updated} updated, ${r.unchanged} unchanged.</p>${failures(r)}`;
  const describeCardBackup = (r) => `<p class="notice ${r.failed.length ? 'warn' : 'ok'}">${plural(r.written, 'ZIP')} saved, ${r.unchanged} unchanged. ${escapeHtml(r.folder)}</p>${failures(r)}`;
  const describeRestore = (r) => `<p class="notice ok">${r.restored} files restored from Drive.</p>${failures(r)}`;
  cloudTask(el('drive-backup'), '/api/backup/run', 'drive-result', describeBackup);
  el('card-destination').addEventListener('change', () => {
    el('card-backup').disabled = !el('card-destination').value;
    el('card-result').textContent = '';
  });
  cloudTask(el('card-backup'), '/api/backup/card', 'card-result', describeCardBackup,
    () => ({folder: el('card-destination').value, all_jpegs: el('card-all').checked}));
  cloudTask(el('drive-restore'), '/api/backup/restore', 'drive-result', describeRestore);
  const withAlbums = () => state.bootstrap.photos_web;
  const describeFinals = (r) => `
    <p class="notice ${r.failed.length || (withAlbums() && r.album_warning) ? 'warn' : 'ok'}">${plural(r.uploaded, 'new upload')}${withAlbums() ? ` · ${plural(r.albums, 'album')} synced` : ''}</p>
    ${r.added || r.removed ? `<p>Album entries added: ${r.added} · removed: ${r.removed}</p>` : ''}
    ${withAlbums() && r.album_warning ? `<p class="notice warn">${escapeHtml(r.album_warning)}</p>` : ''}
    ${r.waiting_for_ipad?.length ? `<details class="notice warn"><summary>${plural(r.waiting_for_ipad.length, 'mobile edit')} awaiting an exact match in Google Photos</summary>
      <p>Save the final export to Apple Photos once. After Google Photos finishes backing up, sync again to update the albums.</p>
      <ul>${r.waiting_for_ipad.map(item => `<li>${escapeHtml(item.shoot)} · ${escapeHtml(item.file)}</li>`).join('')}</ul></details>` : ''}
    ${r.skipped.length ? `<p class="muted">${r.skipped.length} skipped: ${escapeHtml(r.skipped.slice(0, 3).map((s) => `${s.file} (${s.reason})`).join(', '))}</p>` : ''}
    ${failures(r)}`;
  cloudTask(el('photos-upload'), '/api/photos/upload-finals', 'photos-result', describeFinals);
  cloudTask(el('photos-check'), '/api/photos/check', 'photos-result', (r) => `<p class="notice ok">Google Photos matched ${r.present} of ${r.checked} files exactly.</p>${r.phone_not_in_photos ? `<p class="notice warn">${plural(r.phone_not_in_photos, 'phone original')} without an exact match. Drive only includes originals paired with a Final.</p>` : ''}`);

  el('photos-ipad-backup').addEventListener('change', async (event) => {
    const checkbox = event.currentTarget;
    const enabled = checkbox.checked;
    const result = await guarded(checkbox, () => post('/api/photos/ipad-auto-backup', {enabled}));
    checkbox.checked = result ? result.enabled : !enabled;
    if (result) await guarded(null, loadCloud);
  });

  el('photos-ipad-archive').addEventListener('change', async (event) => {
    const checkbox = event.currentTarget;
    const enabled = checkbox.checked;
    const result = await guarded(checkbox, () => post('/api/photos/ipad-archive', {enabled}));
    checkbox.checked = result ? result.enabled : !enabled;
  });

  el('cleanup-plan').addEventListener('click', () => guarded(el('cleanup-plan'), async () => {
    const task = await post('/api/photos/cleanup/plan');
    el('cleanup-list').innerHTML = '<p class="muted">Looking up copies in Google Photos…</p>';
    watchTask(task, (done) => {
      if (done.state !== 'done') { el('cleanup-list').innerHTML = `<p class="error-text">${escapeHtml(done.error)}</p>`; return; }
      state.cleanup = done.result.items || [];
      state.cleanupChosen = new Set(state.cleanup.map((item) => item.media_key));
      if (!state.cleanup.length) { el('cleanup-list').innerHTML = '<p class="notice ok">Nothing to tidy up.</p>'; el('cleanup-actions').classList.add('hidden'); return; }
      renderCleanup();
    });
  }));

  el('cleanup-apply').addEventListener('click', () => guarded(el('cleanup-apply'), async () => {
    const count = (action) => state.cleanup.filter((item) => item.action === action && state.cleanupChosen.has(item.media_key)).length;
    const steps = [
      [count('trash'), 'to the trash (you can restore them for 30 days)'],
      [count('archive'), 'to the archive'],
      [count('reject'), 'to the Rejects album and the archive'],
    ].filter(([number]) => number).map(([number, where]) => `${number} ${where}`);
    if (!confirm(`Move in Google Photos:\n\n${steps.join('\n')}`)) return;
    const task = await post('/api/photos/cleanup/apply', {media_keys: [...state.cleanupChosen]});
    watchTask(task, (done) => {
      const {trash = 0, archive = 0, reject = 0} = done.result || {};
      toast(done.state === 'done' ? `${plural(trash + archive + reject, 'photo')} tidied up` : done.error, done.state !== 'done');
      loadCloud();
    });
  }));

  // -- Drives -----------------------------------------------------------------------------------

  const sourcePreview = (path, size = 480) => withToken(`/api/source/preview?size=${size}&path=${encodeURIComponent(path)}`);
  const sourceFile = (path) => withToken(`/api/source/file?path=${encodeURIComponent(path)}`);
  const extension = (name) => (name.includes('.') ? name.split('.').pop().toUpperCase() : '');
  // A thumbnail that fails to load becomes the same placeholder a file without one gets.
  const noCover = (label = '') => `this.outerHTML='<div class=&quot;no-cover&quot;>${escapeHtml(label)}</div>'`;

  function folderCard(dir) {
    const isDrive = dir.media === undefined;
    const cover = dir.cover
      ? `<img loading="lazy" src="${sourcePreview(dir.cover)}" alt="" onerror="${noCover()}">`
      : `<div class="no-cover folder">${isDrive ? 'Drive' : ''}</div>`;
    const counts = isDrive
      ? dir.path
      : [dir.media ? plural(dir.media, 'photo or video', 'photos and videos') : '', dir.folders ? plural(dir.folders, 'folder') : ''].filter(Boolean).join(' · ') || 'No photos';
    return `<a class="shoot-card" href="#drives" data-drive-path="${escapeHtml(dir.path)}">${cover}<div class="shoot-card-body"><b>${escapeHtml(dir.name || dir.path)}</b><span class="muted">${escapeHtml(counts)}</span></div></a>`;
  }

  async function loadDrive(path = state.drivePath) {
    el('drive-path').value = path;
    if (!path) {
      const roots = await api('/api/browse?path=');
      state.drive = null;
      el('drive-crumbs').innerHTML = '';
      el('drive-title').textContent = 'Local drives';
      el('drive-summary').textContent = '';
      el('drive-folders').innerHTML = roots.directories.map((dir) => folderCard({name: dir.name, path: dir.path})).join('');
      el('drive-grid').innerHTML = '';
      el('drive-empty').classList.add('hidden');
      el('drive-toolbar').classList.add('hidden');
      el('drive-more-row').classList.add('hidden');
      ['drive-scan', 'drive-links', 'drive-trash-copies', 'drive-import'].forEach((id) => el(id).classList.add('hidden'));
      return;
    }
    try {
      state.drive = await api(`/api/source?path=${encodeURIComponent(path)}${state.driveDeep ? '&recursive=1' : ''}`);
    } catch (error) {
      toast(error.message, true);
      return loadDrive('');
    }
    state.drivePath = state.drive.current;
    localStorage.setItem('kira-drive', state.drivePath);
    renderDrive();
  }

  function openDrive(path) {
    el('drives-result').innerHTML = '';
    state.driveLimit = DRIVE_PAGE;
    state.drivePath = path;
    if (!path) localStorage.removeItem('kira-drive');
    return loadDrive(path);
  }

  // Every file below a big card runs to thousands; draw them a page at a time.
  const DRIVE_PAGE = 600;

  function renderDrive() {
    const drive = state.drive;
    const sum = drive.summary;
    el('drive-path').value = drive.current;
    const parents = [{name: '← Local drives', path: ''}, ...drive.breadcrumbs.slice(0, -1)];
    el('drive-crumbs').innerHTML = parents.map((crumb) => `<button type="button" data-drive-path="${escapeHtml(crumb.path)}">${escapeHtml(crumb.name)}</button>`).join('<span>›</span>');
    el('drive-title').textContent = drive.breadcrumbs.at(-1)?.name || drive.current;
    const unchecked = sum.files - sum.checked;
    const whole = drive.drive.copies ? ` Whole drive: ${plural(drive.drive.copies, 'extra copy', 'extra copies')} of ${plural(drive.drive.groups, 'file')} (${bytes(drive.drive.copy_bytes)}).` : '';
    const counts = sum.files ? `${plural(sum.files, 'file')} · ${sum.in_library} in the library · ${sum.not_in_library} not in the library · ${plural(sum.duplicates, 'duplicate')}${unchecked ? ` · ${unchecked} not checked yet` : ''} · ` : '';
    el('drive-summary').textContent = drive.library === 'inside'
      ? 'This folder is inside the library. Open it from the Library page instead.'
      : `${counts}${drive.current}${whole}`;
    el('drive-scan').classList.toggle('hidden', drive.library === 'inside');
    el('drive-import').classList.toggle('hidden', drive.library !== 'other-drive');
    el('drive-links').classList.toggle('hidden', drive.library !== 'other-drive' || !drive.drive.copies);
    el('drive-trash-copies').classList.toggle('hidden', drive.library !== 'same-drive');
    el('drive-folders').innerHTML = drive.recursive ? '' : drive.directories.map(folderCard).join('');
    const groups = driveGroups(drive.files);
    const shown = groups.filter((group) => {
      if (state.driveFilter === 'missing') return group.missing.length > 0;
      if (state.driveFilter === 'duplicates') return group.duplicates.length > 0 || group.copies > 0;
      return true;
    });
    state.driveShown = shown;
    const limit = state.driveLimit || DRIVE_PAGE;
    el('drive-toolbar').classList.toggle('hidden', !groups.length && !drive.directories.length);
    el('drive-count').textContent = groups.length ? plural(shown.length, 'item') : '';
    el('drive-empty').classList.toggle('hidden', shown.length > 0 || (!groups.length && !drive.recursive && drive.directories.length > 0));
    el('drive-empty').textContent = state.driveFilter === 'all' ? 'No photos or videos here.' : drive.summary.checked < drive.summary.files ? 'Nothing found among the checked files. Click Check files to check the rest.' : 'Nothing found.';
    el('drive-more-row').classList.toggle('hidden', shown.length <= limit);
    el('drive-more').textContent = `Show more (${shown.length - limit} left)`;
    el('drive-grid').innerHTML = shown.slice(0, limit).map((group, index) => {
      const formats = [...new Set(group.files.map((file) => extension(file.name)))].join('+');
      const image = group.cover
        ? `<img loading="lazy" src="${sourcePreview(group.cover.path)}" alt="" onerror="${noCover(formats)}">`
        : `<div class="no-cover">${escapeHtml(formats)}</div>`;
      const shoots = [...new Set(group.inLibrary.map((file) => file.library.shoot_name))].join(', ');
      const badges = [
        group.missing.length ? '<span class="pill warn">Not in library</span>' : group.inLibrary.length ? `<span class="pill ok" title="In ${escapeHtml(shoots)}">In library</span>` : '',
        group.duplicates.length ? '<span class="pill warn">Duplicate</span>' : '',
        group.copies ? `<span class="pill" title="Kept; the same bytes appear ${plural(group.copies, 'more time')} on this drive">+${group.copies}</span>` : '',
        group.unchecked ? '<span class="pill">Not checked</span>' : '',
        group.video ? '<span class="pill">Video</span>' : '',
      ].join('');
      const why = group.duplicates.length ? `<div class="photo-why">Same bytes as ${escapeHtml(group.duplicates[0].duplicate_of)}</div>` : '';
      return `<div class="photo-card">
        <button type="button" class="photo-open" data-drive-group="${index}">${image}</button>
        <div class="photo-caption"><span title="${escapeHtml(group.stem)}">${escapeHtml(group.stem)}</span><span class="muted">${escapeHtml(formats)}</span></div>
        ${group.folder ? `<div class="photo-folder" title="${escapeHtml(group.folder)}">${escapeHtml(group.folder)}</div>` : ''}${why}<div class="photo-badges">${badges}</div>
      </div>`;
    }).join('');
  }

  function openSource(group, path) {
    state.sourceGroup = group;
    const file = group.files.find((item) => item.path === path) || group.cover || group.files[0];
    el('source-title').textContent = group.stem;
    el('source-meta').textContent = [group.folder, plural(group.files.length, 'file'), bytes(group.size)].filter(Boolean).join(' · ');
    el('source-list').innerHTML = group.files.map((item) => {
      const status = [
        bytes(item.size),
        item.library ? `in ${item.library.shoot_name}` : item.checked && isMedia(item) ? 'not in the library' : '',
        item.duplicate_of ? `same bytes as ${item.duplicate_of}` : '',
        item.checked ? '' : 'not checked',
      ].filter(Boolean).join(' · ');
      return `<li class="${item === file ? 'current' : ''}" data-source-file="${escapeHtml(item.path)}"><span class="version-name">${escapeHtml(item.name)}</span><span class="muted">${escapeHtml(status)}</span></li>`;
    }).join('');
    const still = isMedia(file) ? sourcePreview(file.path, 1600) : '';
    setViewer(el('source-viewer'), still, file.kind === 'video' ? sourceFile(file.path) : '');
    if (!el('source-dialog').open) el('source-dialog').showModal();
  }

  el('source-list').addEventListener('click', (event) => {
    const item = event.target.closest('[data-source-file]');
    if (item) openSource(state.sourceGroup, item.dataset.sourceFile);
  });

  el('view-drives').addEventListener('click', (event) => {
    const folder = event.target.closest('[data-drive-path]');
    if (folder) {
      event.preventDefault();
      return openDrive(folder.dataset.drivePath);
    }
    const open = event.target.closest('[data-drive-group]');
    if (open) openSource(state.driveShown[Number(open.dataset.driveGroup)]);
  });
  document.querySelectorAll('[data-drive-scope]').forEach((button) => {
    button.classList.toggle('active', (button.dataset.driveScope === 'deep') === state.driveDeep);
    button.addEventListener('click', () => {
      state.driveDeep = button.dataset.driveScope === 'deep';
      localStorage.setItem('kira-drive-deep', state.driveDeep ? '1' : '0');
      document.querySelectorAll('[data-drive-scope]').forEach((item) => item.classList.toggle('active', item === button));
      if (state.drivePath) openDrive(state.drivePath);
    });
  });
  el('drive-more').addEventListener('click', () => {
    state.driveLimit = (state.driveLimit || DRIVE_PAGE) + DRIVE_PAGE;
    renderDrive();
  });
  el('drive-path').addEventListener('change', () => openDrive(el('drive-path').value.trim()));
  document.querySelectorAll('[data-drive-filter]').forEach((button) => button.addEventListener('click', () => {
    state.driveFilter = button.dataset.driveFilter;
    state.driveLimit = DRIVE_PAGE;
    document.querySelectorAll('[data-drive-filter]').forEach((item) => item.classList.toggle('active', item === button));
    if (state.drive) renderDrive();
  }));

  el('drive-scan').addEventListener('click', () => guarded(el('drive-scan'), async () => {
    const task = await post('/api/source/scan', {path: state.drivePath});
    el('drives-result').innerHTML = '<p class="muted">Checking files… you can keep browsing.</p>';
    watchTask(task, async (done) => {
      if (done.state === 'done') {
        const r = done.result;
        el('drives-result').innerHTML = `<p class="notice ok">Checked ${plural(r.total, 'file')}.</p>${r.failed.length ? `<p class="error-text">${r.failed.length} could not be read, e.g. ${escapeHtml(r.failed[0].name)}</p>` : ''}`;
      } else {
        el('drives-result').innerHTML = `<p class="error-text">${escapeHtml(done.error || done.state)}</p>`;
      }
      await loadDrive();
    });
  }));

  el('drive-links').addEventListener('click', () => guarded(el('drive-links'), async () => {
    const r = await post('/api/source/links', {path: state.drivePath});
    el('drives-result').innerHTML = `<p class="notice ok">Wrote ${plural(r.links, 'shortcut')} for ${plural(r.groups, 'duplicated file')} to <code>${escapeHtml(r.folder)}</code>.</p>`;
    await loadDrive();
  }));

  el('drive-trash-copies').addEventListener('click', () => guarded(el('drive-trash-copies'), async () => {
    if (!confirm('Move every checked file under this folder whose exact bytes are already in the library into the library trash? A WHY.txt in the trash records where each came from.')) return;
    const r = await post('/api/source/trash-copies', {path: state.drivePath});
    el('drives-result').innerHTML = `<p class="notice ok">Moved ${plural(r.moved, 'file')} to <code>${escapeHtml(r.trash_folder || 'the trash')}</code>.</p>${r.failed.length ? `<p class="error-text">${r.failed.length} could not be moved, e.g. ${escapeHtml(r.failed[0].name)}: ${escapeHtml(r.failed[0].error)}</p>` : ''}`;
    await loadLibrary();
    await loadDrive();
  }));

  el('drive-import').addEventListener('click', () => {
    el('import-source').value = state.drivePath;
    location.hash = 'import/folder';
  });

  // -- Google Photos ----------------------------------------------------------------------------

  // Google refuses its thumbnail links without the signed-in session, so Kira fetches and caches them.
  const gpThumb = (mediaKey, size = 400) => withToken(`/api/gphotos/thumbnail?size=${size}&key=${encodeURIComponent(mediaKey)}`);
  const gpStatus = {
    missing: '<span class="pill warn">Not in library</span>',
    similar: '<span class="pill" title="The library has this shot under the same name, as a different file">Same shot</span>',
    library: '<span class="pill ok">In library</span>',
    skipped: '<span class="pill" title="Set aside as not for the library">Skipped</span>',
  };
  const monthName = (month) => {
    const [year, number] = month.split('-').map(Number);
    return number ? new Date(year, number - 1, 1).toLocaleDateString(undefined, {month: 'long', year: 'numeric'}) : 'No date';
  };
  const gpCounts = (counts) => [
    counts.missing ? `${counts.missing} not in library` : '',
    counts.similar ? `${counts.similar} same shot, other file` : '',
    counts.library ? `${counts.library} in library` : '',
    counts.skipped ? `${counts.skipped} skipped` : '',
  ].filter(Boolean).join(' · ');

  // Selection spans months and filters. Only the explicit selection goes to the server.
  const gpChosen = new Map();

  // Skipped items (screenshots, receipts) drop out of the default view and the badge, and stay skipped across rescans.
  async function skipGP(keys, skipped = true) {
    await post('/api/gphotos/skip', {media_keys: keys, skipped});
    for (const key of keys) gpChosen.delete(key);
    gpAnchor = null;
    const message = skipped ? `Skipped ${plural(keys.length, 'item')}` : `${plural(keys.length, 'item')} back in view`;
    toast(message, false, skipped ? {label: 'Undo', run: () => skipGP(keys, false)} : null);
    await loadGPhotos();
  }

  function describeGoogleFiling(google) {
    if (!google) return '';
    const parts = [];
    if (google.archived) parts.push(`<p class="notice ok">${plural(google.archived, 'item')} filed in “${escapeHtml(google.album)}” and archived in Google Photos.</p>`);
    if (google.error) parts.push(`<p class="error-text">Google Photos filing: ${escapeHtml(google.error)}</p>`);
    return parts.join('');
  }

  let gpAnchor = null;
  let gpDownload = null;
  let gpRetryShoot = '';
  let gpRequest = 0;
  async function loadGPhotos() {
    const request = ++gpRequest;
    // Keep Select all from acting on the previous filter while the next grid loads.
    el('gp-select-all').disabled = true;
    el('gp-grid').inert = true;
    const params = new URLSearchParams({month: state.gpMonth, status: state.gpFilter, kind: el('gp-kind').value});
    try {
      const result = await api(`/api/gphotos/index?${params}`);
      if (request !== gpRequest) return;
      state.gp = result;
      gpAnchor = null;
      for (const item of result.items) {
        if (!gpChosen.has(item.media_key)) continue;
        if (item.selectable) gpChosen.set(item.media_key, item);
        else gpChosen.delete(item.media_key);
      }
    } catch (error) {
      if (request !== gpRequest) return;
      el('gp-grid').replaceChildren();
      el('gp-months').replaceChildren();
      el('gp-more-row').classList.add('hidden');
      el('gp-summary').textContent = 'Could not load this view. Refresh the grid or change the filters to try again.';
      return toast(error.message, true);
    }
    renderGPhotos();
    el('gp-select-all').disabled = false;
    el('gp-grid').inert = false;
  }

  function openGPMonth(month) {
    state.gpMonth = month;
    state.gpLimit = DRIVE_PAGE;
    document.querySelectorAll('[data-gp-scope]').forEach((item) => item.classList.toggle('active', (item.dataset.gpScope === 'all') === (month === 'all')));
    return loadGPhotos();
  }

  function renderGPhotos() {
    const gp = state.gp;
    const scanned = Boolean(gp.scanned_at);
    el('gp-signin').classList.toggle('hidden', gp.web.connected);
    el('gp-scan').classList.toggle('hidden', !gp.web.connected);
    el('gp-scan').classList.toggle('primary-button', !scanned);
    el('gp-scan').classList.toggle('quiet-button', scanned);
    el('gp-scan').textContent = scanned ? 'Refresh grid' : 'Scan Google Photos';
    setBadge('gphotos-badge', gp.total_missing ?? gp.totals.missing);
    const inMonth = state.gpMonth && state.gpMonth !== 'all';
    el('gp-crumbs').innerHTML = inMonth ? '<button type="button" data-gp-month="">← Google Photos</button>' : '';
    el('gp-title').classList.toggle('hidden', !inMonth);
    el('gp-title').textContent = inMonth ? monthName(state.gpMonth) : '';
    const month = gp.months.find((item) => item.month === state.gpMonth);
    const totals = inMonth ? month || {items: 0} : gp.totals;
    el('gp-summary').textContent = !gp.web.connected
      ? (scanned ? 'Sign in to Photos web to download from this grid.' : 'Sign in to Photos web to scan for photos and videos.')
      : !scanned
        ? 'Scan to see which Google Photos items are missing from Kira.'
        : `${plural(totals.items, 'item')}${gpCounts(totals) ? ` · ${gpCounts(totals)}` : ''} · scanned ${when(gp.scanned_at)}`;
    el('gp-filters').classList.toggle('hidden', !scanned);

    // Month cards when nothing narrower is open; a filter hides months without such items.
    const months = state.gpMonth ? [] : gp.months.filter((item) => state.gpFilter ? item[state.gpFilter] : item.items > item.skipped);
    el('gp-months').innerHTML = months.map((item) => {
      const cover = item.cover ? `<img loading="lazy" src="${escapeHtml(gpThumb(item.cover))}" alt="" onerror="${noCover()}">` : '<div class="no-cover"></div>';
      return `<a class="shoot-card" href="#import/google" data-gp-month="${escapeHtml(item.month)}">${cover}<div class="shoot-card-body"><b>${escapeHtml(monthName(item.month))}</b><span class="muted">${escapeHtml(plural(item.items, 'item'))}</span><span class="muted">${escapeHtml(gpCounts(item))}</span></div></a>`;
    }).join('');

    const items = state.gpMonth ? gp.items : [];
    const limit = state.gpLimit || DRIVE_PAGE;
    state.gpShown = items;
    el('gp-count').textContent = state.gpMonth ? plural(items.length, 'item') : plural(months.length, 'month');
    el('gp-more-row').classList.toggle('hidden', items.length <= limit);
    el('gp-more').textContent = `Show more (${items.length - limit} left)`;
    el('gp-grid').innerHTML = items.slice(0, limit).map((item, index) => {
      const label = item.file_name.includes('.') ? item.file_name.split('.').pop().toUpperCase() : '';
      const image = item.thumbnail ? `<img loading="lazy" src="${escapeHtml(gpThumb(item.media_key))}" alt="" onerror="${noCover(label)}">` : `<div class="no-cover">${escapeHtml(label)}</div>`;
      const badges = [item.pending_review ? '<span class="pill">In review</span>' : gpStatus[item.status] || '', item.video ? '<span class="pill">Video</span>' : '', item.archived ? '<span class="pill" title="Archived in Google Photos">Archived</span>' : ''].join('');
      const select = item.selectable ? `<button type="button" class="select-box" data-gp-select="${index}" aria-label="Select ${escapeHtml(item.file_name)}"></button>` : '';
      return `<div class="photo-card">
        ${select}
        <button type="button" class="photo-open" data-gp-item="${index}" aria-label="Preview ${escapeHtml(item.file_name)}">${image}</button>
        <div class="photo-caption"><span title="${escapeHtml(item.file_name)}">${escapeHtml(item.file_name || 'Unnamed')}</span><span class="muted">${escapeHtml(day(item.local_time))}</span></div>
        <div class="photo-badges">${badges}</div>
      </div>`;
    }).join('');
    updateGPSelection();
    const nothing = state.gpMonth ? !items.length : !months.length;
    el('gp-empty').classList.toggle('hidden', !scanned || !nothing);
    el('gp-empty').textContent = state.gpFilter || el('gp-kind').value ? 'No items match these filters.' : 'Nothing here.';
  }

  function updateGPSelection() {
    const busy = Boolean(gpDownload);
    const count = gpChosen.size;
    el('gp-toolbar').classList.toggle('hidden', !state.gp.scanned_at && !count && !busy);
    el('gp-count').classList.toggle('hidden', !state.gp.totals.items);
    const available = state.gpShown.filter((item) => item.selectable);
    const all = available.every((item) => gpChosen.has(item.media_key));
    const selectAll = el('gp-select-all');
    selectAll.classList.toggle('hidden', busy || !available.length);
    selectAll.textContent = `${all ? 'Deselect' : 'Select'} all (${available.length})`;
    selectAll.title = 'All available photos and videos in this filtered view, including those below Show more';
    el('gp-clear').classList.toggle('hidden', busy || !count);
    el('gp-compare').classList.toggle('hidden', busy || count < 2);
    el('gp-skip').classList.toggle('hidden', busy || !count);
    el('gp-skip').textContent = `Skip (${count})`;
    el('gp-stop').classList.toggle('hidden', !busy);
    el('gp-add').disabled = busy || !count || !state.gp.web.connected;
    el('gp-add').classList.toggle('hidden', !count && !busy);
    el('gp-add').textContent = busy ? 'Downloading…' : `Review import (${count})`;
    el('gp-scan').disabled = busy || !state.gp.web.connected;
    el('gp-grid').querySelectorAll('[data-gp-select]').forEach((button) => {
      const selected = gpChosen.has(state.gpShown[Number(button.dataset.gpSelect)].media_key);
      button.closest('.photo-card').classList.toggle('selected', selected);
      button.setAttribute('aria-pressed', String(selected));
      button.disabled = busy;
    });
  }

  function toggleGP(item, range = false) {
    if (!item.selectable || gpDownload) return;
    const from = range && gpAnchor ? state.gpShown.indexOf(gpAnchor) : -1;
    const to = state.gpShown.indexOf(item);
    if (from >= 0 && to >= 0) {
      for (const photo of state.gpShown.slice(Math.min(from, to), Math.max(from, to) + 1)) {
        if (photo.selectable) gpChosen.set(photo.media_key, photo);
      }
    } else if (gpChosen.has(item.media_key)) gpChosen.delete(item.media_key);
    else gpChosen.set(item.media_key, item);
    gpAnchor = item;
    updateGPSelection();
  }

  el('gp-select-all').addEventListener('click', () => {
    const available = state.gpShown.filter((item) => item.selectable);
    const all = available.every((item) => gpChosen.has(item.media_key));
    for (const item of available) {
      if (all) gpChosen.delete(item.media_key);
      else gpChosen.set(item.media_key, item);
    }
    gpAnchor = null;
    updateGPSelection();
  });
  el('gp-skip').addEventListener('click', () => guarded(el('gp-skip'), () => skipGP([...gpChosen.keys()])));
  el('gp-clear').addEventListener('click', () => {
    gpChosen.clear();
    gpRetryShoot = '';
    gpAnchor = null;
    updateGPSelection();
  });

  function gpDestination() {
    const existing = Boolean(el('gp-target').value);
    el('gp-new').classList.toggle('hidden', existing);
    el('gp-name').disabled = existing;
    el('gp-year').disabled = existing;
  }
  el('gp-target').addEventListener('change', gpDestination);
  el('gp-add').addEventListener('click', () => guarded(el('gp-add'), async () => {
    await loadLibrary();
    if (!state.library.online) throw new Error('Connect your library drive before downloading.');
    const chosen = [...gpChosen.values()];
    if (!chosen.length) return;
    const years = new Set(chosen.map((item) => item.local_time.slice(0, 4)).filter(Boolean));
    const videos = chosen.filter((item) => item.video).length;
    const photos = chosen.length - videos;
    const similar = chosen.filter((item) => item.status === 'similar').length;
    const size = chosen.reduce((sum, item) => sum + item.size, 0);
    const estimated = chosen.some((item) => item.video && !item.original_quality);
    el('gp-import-summary').textContent = [
      photos && plural(photos, 'photo'),
      videos && plural(videos, 'video'),
      estimated ? `About ${bytes(size)} (Storage saver video sizes may vary)` : bytes(size),
      similar && plural(similar, 'alternate version'),
    ].filter(Boolean).join(' · ');
    el('gp-import-files').innerHTML = chosen.map((item) =>
      `<li>${escapeHtml(item.file_name)} · ${item.video ? 'Video' : 'Photo'} · ${escapeHtml(day(item.local_time))}</li>`
    ).join('');
    el('gp-organize').checked = false;
    el('gp-organize').disabled = !state.gp.web.connected;
    el('gp-organize-hint').textContent = state.gp.web.connected
      ? '' : 'Sign in to Photos web first.';
    const target = el('gp-target');
    target.innerHTML = '<option value="">New shoot…</option>' + state.library.shoots.map((shoot) =>
      `<option value="${shoot.id}">${escapeHtml(shoot.year)} / ${escapeHtml(shoot.name)}</option>`).join('');
    if (gpRetryShoot && state.library.shoots.some((s) => s.id === gpRetryShoot)) target.value = gpRetryShoot;
    el('gp-name').value = '';
    el('gp-year').value = years.size === 1 ? [...years][0] : String(new Date().getFullYear());
    gpDestination();
    el('gp-import-dialog').showModal();
  }));

  el('gp-import-form').addEventListener('submit', (event) => {
    event.preventDefault();
    if (gpDownload) return;
    guarded(el('gp-confirm'), async () => {
      const choice = shootChoice(el('gp-target'), el('gp-name'));
      if (!choice.shoot_id) choice.year = el('gp-year').value;
      if (el('gp-organize').checked) choice.organize = true;
      const task = await post('/api/gphotos/import', {...choice, media_keys: [...gpChosen.keys()]});
      gpDownload = task.id;
      el('gp-import-dialog').close();
      el('gp-stop').disabled = false;
      const result = el('gp-import-result');
      result.innerHTML = '<p class="muted">Downloading to your library… You can keep using Kira.</p>';
      updateGPSelection();
      watchTask(task, async (done) => {
        gpDownload = null;
        const report = done.result;
        for (const key of report?.completed || []) gpChosen.delete(key);
        const remaining = gpChosen.size;
        gpRetryShoot = remaining ? report?.shoot_id || '' : '';
        const error = done.error || report?.error || (done.state === 'cancelled' ? 'Download stopped.' : '');
        result.innerHTML = (error ? `<p class="error-text">${escapeHtml(error)}</p>` : '') +
          (report ? describeImport(report) + describeGoogleFiling(report.google) : '') +
          Object.entries(report?.shoots || {}).map(([id, name]) =>
            `<a href="#shoot/${encodeURIComponent(id)}">Open ${escapeHtml(name)} →</a> `).join('') +
          (report?.counts?.review ? '<a href="#review">Review matches →</a>' : '') +
          (remaining ? '<p class="muted">Unfinished items are still selected for retry.</p>' : '');
        updateGPSelection();
        toast(error || report?.google?.error || (remaining ? 'Some items need a retry.' : 'Download complete'), Boolean(error || remaining || report?.google?.error));
        await Promise.all([loadLibrary(), loadGPhotos()]);
      });
    });
  });
  el('gp-stop').addEventListener('click', () => guarded(el('gp-stop'), async () => {
    if (gpDownload) await post(`/api/tasks/${gpDownload}/cancel`);
  }));

  function openGPItem(item) {
    el('gp-item-title').textContent = item.file_name || 'Unnamed';
    const where = item.match;
    const status = {
      library: `In the library: ${where?.shoot_name} / ${where?.file}`,
      similar: `Same shot as ${where?.shoot_name} / ${where?.file}, but a different file (for example a converted or edited copy).`,
      missing: 'Not in the library.',
      skipped: 'Skipped: set aside as not for the library.',
    }[item.status] || 'Not compared yet.';
    el('gp-item-facts').innerHTML = `
      <dt>Status</dt><dd>${escapeHtml(status)}</dd>
      <dt>Taken</dt><dd>${escapeHtml(captureLabel(item.local_time) ?? 'unknown')}</dd>
      <dt>File</dt><dd>${item.size ? bytes(item.size) : 'size unknown'} · ${item.width}×${item.height}${item.video ? ' · video' : ''}</dd>
      <dt>Stored as</dt><dd>${item.original_quality ? 'Original quality' : 'Storage saver (compressed by Google)'}${item.archived ? ' · archived' : ''}${item.owned ? '' : ' · shared with you'}</dd>`;
    const poster = item.thumbnail ? gpThumb(item.media_key, 1600) : '';
    const video = item.video && item.thumbnail && state.gp.web.connected
      ? withToken(`/api/gphotos/video?key=${encodeURIComponent(item.media_key)}`) : '';
    setViewer(el('gp-viewer'), poster, video);
    el('gp-open').href = `https://photos.google.com/photo/${encodeURIComponent(item.media_key)}`;
    el('gp-shoot').classList.toggle('hidden', !where);
    if (where) el('gp-shoot').href = `#shoot/${where.shoot_id}`;
    const toggle = el('gp-toggle');
    toggle.classList.toggle('hidden', !item.selectable || Boolean(gpDownload));
    toggle.textContent = `${gpChosen.has(item.media_key) ? 'Deselect' : 'Select'} ${item.video ? 'video' : 'photo'}`;
    toggle.onclick = () => { toggleGP(item); el('gp-dialog').close(); };
    const skip = el('gp-skip-one');
    const skipped = item.status === 'skipped';
    skip.classList.toggle('hidden', item.status === 'library' || item.pending_review || Boolean(gpDownload));
    skip.textContent = skipped ? "Don't skip" : 'Skip';
    skip.onclick = () => guarded(skip, async () => { await skipGP([item.media_key], !skipped); el('gp-dialog').close(); });
    el('gp-hint').textContent = item.pending_review ? 'Already downloaded. Finish filing it in Review.'
      : item.selectable || skipped || item.status === 'library' ? ''
        : 'Kira cannot import this file. Try refreshing the grid.';
    el('gp-dialog').showModal();
  }

  el('gp-dialog').addEventListener('close', () => {
    const player = el('gp-viewer').querySelector('video');
    if (player.hasAttribute('src')) {
      player.onerror = null;
      player.removeAttribute('src');
      player.load();
    }
  });
  el('gp-shoot').addEventListener('click', () => el('gp-dialog').close());

  el('gp-grid').addEventListener('mousedown', (event) => { if (event.shiftKey) event.preventDefault(); });
  el('import-google').addEventListener('click', (event) => {
    const select = event.target.closest('[data-gp-select]');
    if (select) return toggleGP(state.gpShown[Number(select.dataset.gpSelect)], event.shiftKey);
    const month = event.target.closest('[data-gp-month]');
    if (month) {
      event.preventDefault();
      return openGPMonth(month.dataset.gpMonth);
    }
    const item = event.target.closest('[data-gp-item]');
    if (item) {
      const photo = state.gpShown[Number(item.dataset.gpItem)];
      if (event.shiftKey || event.ctrlKey || event.metaKey) return toggleGP(photo, event.shiftKey);
      openGPItem(photo);
    }
  });
  el('gp-kind').addEventListener('change', () => {
    state.gpLimit = DRIVE_PAGE;
    loadGPhotos();
  });
  document.querySelectorAll('[data-gp-scope]').forEach((button) => button.addEventListener('click', () => openGPMonth(button.dataset.gpScope === 'all' ? 'all' : '')));
  document.querySelectorAll('[data-gp-filter]').forEach((button) => button.addEventListener('click', () => {
    state.gpFilter = button.dataset.gpFilter;
    state.gpLimit = DRIVE_PAGE;
    document.querySelectorAll('[data-gp-filter]').forEach((item) => item.classList.toggle('active', item === button));
    loadGPhotos();
  }));
  el('gp-more').addEventListener('click', () => {
    state.gpLimit = (state.gpLimit || DRIVE_PAGE) + DRIVE_PAGE;
    renderGPhotos();
  });
  el('gp-signin').addEventListener('click', () => guarded(el('gp-signin'), async () => {
    if (await webSignIn('gp-result')) loadGPhotos();
  }));
  el('gp-scan').addEventListener('click', () => guarded(el('gp-scan'), async () => {
    const task = await post('/api/gphotos/scan');
    el('gp-result').innerHTML = '<p class="muted">Reading Google Photos… you can keep using Kira.</p>';
    watchTask(task, async (done) => {
      if (done.state === 'done' && !done.result.cancelled) {
        const r = done.result;
        el('gp-result').innerHTML = `<p class="notice ok">Compared ${plural(r.items, 'item')}.</p>`;
      } else {
        el('gp-result').innerHTML = `<p class="error-text">${escapeHtml(done.error || done.state)}</p>`;
      }
      await loadGPhotos();
      // The saved session can expire while still on file; offer a fresh sign-in after any failure.
      if (done.state !== 'done') el('gp-signin').classList.remove('hidden');
    });
  }));

  // -- Background tasks -----------------------------------------------------------------------

  function watchTask(task, onDone) {
    state.watched.set(task.id, {task, onDone});
    renderTasks();
    if (!watchTask.timer) watchTask.timer = setInterval(pollTasks, 1200);
  }

  async function pollTasks() {
    if (!state.watched.size) { clearInterval(watchTask.timer); watchTask.timer = null; return; }
    for (const [id, entry] of [...state.watched]) {
      try {
        const task = await api(`/api/tasks/${id}`);
        if (!state.watched.has(id)) continue;
        entry.task = task;
        if (task.state !== 'running') {
          state.watched.delete(id);
          if (task.state === 'failed') toast(`${task.title}: ${task.error}`, true);
          await entry.onDone(task);
        }
      } catch (error) {
        if (!state.watched.has(id)) continue;
        if (!error.status || error.status >= 500) continue;
        state.watched.delete(id);
        await entry.onDone({...entry.task, state: 'failed', error: error.message});
      }
    }
    renderTasks();
  }

  function renderTasks() {
    // The Sync page shows its own progress.
    const onSync = !el('view-sync').classList.contains('hidden');
    const tasks = [...state.watched.values()].filter(({task}) => !(onSync && task.kind.startsWith('sync-')));
    el('tasks').innerHTML = tasks.map(({task}) => {
      const percent = task.total ? Math.round((task.done / task.total) * 100) : 0;
      return `<div class="task"><div class="row spread"><b>${escapeHtml(task.title)}</b><span class="muted">${task.total ? `${task.done}/${task.total}` : ''}</span></div>
        <div class="bar"><span style="width:${percent}%"></span></div><span class="muted task-current">${escapeHtml(task.current || '')}</span></div>`;
    }).join('');
  }

  start();
})();
