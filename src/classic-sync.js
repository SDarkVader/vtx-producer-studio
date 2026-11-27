(() => {
  'use strict';

  if (location.protocol === 'file:') return;

  const META = 'vtx-classic-cloud-1';
  const DEVICE_PREFS = ['tab', 'musicView', 'haptics', 'clicks', 'wake', 'fine', 'keepSongs', 'keepTakes'];
  const GROUPS = { song: 'classic-songs', take: 'classic-takes' };
  const MIME = {
    mp3: 'audio/mpeg', mpeg: 'audio/mpeg', m4a: 'audio/mp4', aac: 'audio/aac',
    ogg: 'audio/ogg', opus: 'audio/ogg', wav: 'audio/wav', flac: 'audio/flac',
    aif: 'audio/aiff', aiff: 'audio/aiff',
  };
  const status = $('cloudStatus');
  const selectShared = $('cloudSharedAudio');
  const assets = new Map();
  const inMemory = new Map();
  const pendingIds = new Set();
  const persisted = readLocal(META, {});
  let version = Number(persisted.version) || 0;
  let pending = persisted.pending || null;
  let removed = new Set(persisted.removed || []);
  let links = { song: new Set(persisted.links?.song || []), take: new Set(persisted.links?.take || []) };
  let conflict = null;
  let projectStatus = 'Checking project';
  let mediaStatus = 'Checking media';
  let projectRead;
  let catalogReady;
  let saving;
  let uploading;
  let refreshing;
  let reloading = false;
  let projectTimer;
  let lastRefresh = 0;
  let lastSerialized = JSON.stringify(makeProject(collect()));

  function readLocal(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) || fallback; }
    catch { return fallback; }
  }

  function writeMeta(extra = {}) {
    try {
      localStorage.setItem(META, JSON.stringify({ version, removed: [...removed], links: linkData(), pending, ...extra }));
    } catch {
      projectStatus = 'This browser cannot save pending changes locally';
    }
  }

  function linkData() {
    return { song: [...links.song].sort(), take: [...links.take].sort() };
  }

  function makeProject(state) {
    const settings = { ...state.prefs };
    for (const name of DEVICE_PREFS) delete settings[name];
    return {
      studio: { ...state, prefs: settings },
      savePoints: savePoints(),
      removedTakes: [...removed].sort(),
      links: linkData(),
    };
  }

  function renderStatus() {
    status.textContent = `${projectStatus}. ${mediaStatus}.`;
    $('cloudSummary').textContent = conflict ? 'Choose a version' : pendingIds.size ? `${pendingIds.size} pending` :
      projectStatus === 'Saved' && mediaStatus.startsWith('Ready') ? 'Synced' : 'Sync status';
    $('cloudConflict').hidden = !conflict;
  }

  async function request(path, options = {}) {
    if (!options.method && typeof AbortSignal.timeout === 'function') options.signal = AbortSignal.timeout(12000);
    const response = await fetch(path, { cache: 'no-store', ...options });
    const body = await response.json().catch(() => null);
    if (!response.ok || !body) {
      const detail = typeof body?.error === 'string' ? body.error : typeof body?.message === 'string' ? body.message : '';
      const error = new Error(detail || `Request failed (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return body;
  }

  function observe(state, force = false) {
    const serialized = JSON.stringify(makeProject(state));
    if (!force && serialized === lastSerialized) return;
    lastSerialized = serialized;
    pending = { version, data: JSON.parse(serialized) };
    writeMeta();
    projectStatus = conflict ? 'Another device saved a newer project' : 'Project changes waiting to sync';
    renderStatus();
    clearTimeout(projectTimer);
    projectTimer = setTimeout(flushProject, 850);
  }

  function useCloud(project) {
    if (!project.data?.studio || typeof project.data.studio !== 'object') throw new Error('Unrecognized studio project');
    const data = project.data;
    const settings = { ...data.studio.prefs };
    for (const name of DEVICE_PREFS) settings[name] = prefs[name];
    const state = { ...data.studio, prefs: settings };
    localStorage.setItem(KEY, JSON.stringify(state));
    localStorage.setItem(PKEY, JSON.stringify(data.savePoints || []));
    removed = new Set(data.removedTakes || []);
    links = { song: new Set(data.links?.song || []), take: new Set(data.links?.take || []) };
    version = Number(project.version) || 0;
    pending = null;
    conflict = null;
    writeMeta();
    // Reload the original studio so its existing initialization restores the full editing state.
    reloading = true;
    clearTimeout(persist.t);
    location.reload();
  }

  async function readProject() {
    try {
      const { project } = await request('/api/projects/classic');
      if (project && Number(project.version) !== version) {
        if (pending) {
          conflict = project;
          projectStatus = 'Another device saved a newer project. Choose which version to open';
        } else {
          useCloud(project);
          return;
        }
      } else {
        projectStatus = pending ? 'Project changes waiting to sync' : 'Saved';
      }
    } catch (error) {
      projectStatus = error.status === 401 || error.status === 403 ? 'Sign in to sync your project' : 'Project is available on this device while sync reconnects';
    }
    renderStatus();
  }

  async function flushProject() {
    await projectRead;
    if (saving || conflict || !pending) return;
    const outgoing = pending;
    projectStatus = 'Saving project';
    renderStatus();
    saving = request('/api/projects/classic', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(outgoing),
    }).then(({ project }) => {
      if (!project || !Number.isSafeInteger(Number(project.version))) throw new Error('Missing saved project version');
      version = Number(project.version);
      if (pending === outgoing) pending = null;
      else if (pending) pending.version = version;
      projectStatus = pending ? 'Project changes waiting to sync' : 'Saved';
      writeMeta();
    }).catch(async error => {
      if (error.status === 409 || error.status === 412) await readProject();
      if (!conflict) projectStatus = 'Project changes are saved on this device and waiting for cloud sync';
    }).finally(() => {
      saving = null;
      renderStatus();
      if (pending && pending !== outgoing && !conflict) setTimeout(flushProject, 450);
    });
    return saving;
  }

  function openQueue() {
    return new Promise((resolve, reject) => {
      const connection = indexedDB.open(META, 1);
      connection.onupgradeneeded = () => connection.result.createObjectStore('uploads', { keyPath: 'id' });
      connection.onerror = () => reject(connection.error);
      connection.onsuccess = () => resolve(connection.result);
    });
  }

  async function queue(mode, operation) {
    const db = await openQueue();
    return new Promise((resolve, reject) => {
      const transaction = db.transaction('uploads', mode);
      const result = operation(transaction.objectStore('uploads'));
      transaction.oncomplete = () => { db.close(); resolve(result.result); };
      transaction.onabort = transaction.onerror = () => { db.close(); reject(transaction.error); };
    });
  }

  function mimeFor(file) {
    return file.type?.startsWith('audio/') ? file.type : MIME[file.name.split('.').pop().toLowerCase()] || 'application/octet-stream';
  }

  async function stageMedia(kind, file) {
    const key = new TextEncoder().encode(JSON.stringify([file.name, file.size]));
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', key));
    const token = Array.from(digest.slice(0, 16), byte => byte.toString(16).padStart(2, '0')).join('');
    const id = `classic-${kind}-${token}`;
    if (assets.has(id) || pendingIds.has(id)) return;
    const entry = { id, kind, name: file.name, path: where(file), type: mimeFor(file), size: file.size, file };
    pendingIds.add(id);
    inMemory.set(id, entry);
    try { await queue('readwrite', store => store.put(entry)); } catch { /* keep the upload in this open session */ }
    renderStatus();
  }

  function keepMedia(kind, file) {
    if (kind === 'take' && removed.delete(file.name)) observe(collect());
    if (file.remoteUrl) return;
    stageMedia(kind, file).then(flushMedia).catch(() => {
      mediaStatus = 'This browser could not queue the media. Use Sync now to retry';
      renderStatus();
    });
  }

  function remoteFile(asset) {
    const url = '/api/assets/' + encodeURIComponent(asset.id);
    return {
      name: asset.name,
      size: Number(asset.size) || 0,
      type: asset.type,
      remoteUrl: url,
      duration: Number(asset.duration) > 0 ? Number(asset.duration) : undefined,
      async arrayBuffer() {
        const response = await fetch(url);
        if (!response.ok) throw new Error(`Could not read ${asset.name} (${response.status})`);
        return response.arrayBuffer();
      },
    };
  }

  function updateCatalog() {
    const songFiles = [], takeFiles = [], shared = [];
    for (const asset of assets.values()) {
      if (!AUDIO.test(asset.name || '')) continue;
      if (asset.group === GROUPS.song || links.song.has(asset.id)) songFiles.push(remoteFile(asset));
      if ((asset.group === GROUPS.take || links.take.has(asset.id)) && !removed.has(asset.name)) takeFiles.push(remoteFile(asset));
      if (asset.group !== GROUPS.song && asset.group !== GROUPS.take) shared.push(asset);
    }
    const existingSongs = new Set(songs.map(({ file }) => `${file.name}|${file.size}`));
    const newSongs = songFiles.filter(file => !existingSongs.has(`${file.name}|${file.size}`));
    const newTakes = takeFiles.filter(file => !takes.has(file.name));
    if (newSongs.length) addSongs(newSongs, { keep: false });
    if (newTakes.length) { addTakes(newTakes, { keep: false, quiet: true }); renderTracks(); }
    shared.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    const selected = selectShared.value;
    selectShared.replaceChildren(...shared.map(asset => el('option', { value: asset.id, textContent: asset.name })));
    if (shared.some(asset => asset.id === selected)) selectShared.value = selected;
    $('cloudShared').hidden = shared.length === 0;
    return songFiles.length + takeFiles.length;
  }

  async function loadCatalog() {
    try {
      const result = await request('/api/assets');
      if (!Array.isArray(result.assets)) throw new Error('Missing media library');
      assets.clear();
      for (const asset of result.assets) {
        if (typeof asset.id === 'string') assets.set(asset.id, asset);
      }
      mediaStatus = `Ready · ${updateCatalog()} cloud audio files`;
      return true;
    } catch (error) {
      mediaStatus = error.status === 401 || error.status === 403 ? 'Sign in to open your media library' : 'Cloud library unavailable. Cached audio is still available';
      return false;
    } finally {
      renderStatus();
    }
  }

  async function flushMedia() {
    if (!await catalogReady || uploading) return;
    uploading = (async () => {
      const fromDisk = await queue('readonly', store => store.getAll()).catch(() => []);
      for (const entry of fromDisk) if (!inMemory.has(entry.id)) inMemory.set(entry.id, entry);
      const failed = new Set();
      let failedMessage = '';
      for (const [id, entry] of inMemory) {
        if (failed.has(id)) continue;
        pendingIds.add(id);
        mediaStatus = `Saving ${entry.name}`;
        renderStatus();
        try {
          if (!assets.has(id)) {
            const headers = {
              'Content-Type': entry.type,
              'X-Asset-Name': encodeURIComponent(entry.name),
              'X-Asset-Group': GROUPS[entry.kind],
            };
            const duration = entry.kind === 'take' ? takes.get(entry.name)?.seconds : null;
            if (Number.isFinite(duration)) headers['X-Asset-Duration'] = String(duration);
            const { asset } = await request('/api/assets/' + encodeURIComponent(id), { method: 'PUT', headers, body: entry.file });
            if (!asset || asset.id !== id) throw new Error('Missing saved media');
            assets.set(id, asset);
          }
          await queue('readwrite', store => store.delete(id)).catch(() => {});
          inMemory.delete(id);
          pendingIds.delete(id);
        } catch (error) {
          failed.add(id);
          failedMessage = error.status === 413 ? `${entry.name} exceeds the upload size limit` : `Could not sync ${entry.name}`;
        }
      }
      const count = updateCatalog();
      mediaStatus = failed.size ? `${failedMessage} · ${pendingIds.size} waiting` : `Ready · ${count} cloud audio files`;
    })().finally(() => { uploading = null; renderStatus(); });
    return uploading;
  }

  function addShared(kind) {
    const asset = assets.get(selectShared.value);
    if (!asset) return;
    links[kind].add(asset.id);
    if (kind === 'take') removed.delete(asset.name);
    updateCatalog();
    observe(collect());
    showTab(kind === 'song' ? 'music' : 'takes');
    say(`Added ${asset.name} to ${kind === 'song' ? 'Music' : 'Takes'}.`);
  }

  async function refresh() {
    if (refreshing) return refreshing;
    lastRefresh = Date.now();
    refreshing = (async () => {
      projectRead = saving ? saving.then(readProject) : readProject();
      catalogReady = projectRead.then(loadCatalog);
      if (await catalogReady) {
        // Also pick up any previously cached media from this Site's browser storage.
        const cached = [...songs.map(item => ['song', item.file]), ...Array.from(takes.values(), item => ['take', item.file])];
        for (const [kind, file] of cached) if (!file.remoteUrl) await stageMedia(kind, file).catch(() => {});
      }
      await Promise.allSettled([flushProject(), flushMedia()]);
    })().finally(() => { refreshing = null; });
    return refreshing;
  }

  $('cloudToolbar').hidden = false;
  $('cloudRefresh').onclick = refresh;
  $('cloudDownload').onclick = event => saveProject(event.currentTarget);
  $('cloudImport').onchange = async event => {
    const [file] = event.target.files;
    if (!file) return;
    const data = await file.text().catch(() => '');
    let recognized = false;
    try { recognized = ['VTX Producer', 'VTX Sound Studio'].includes(JSON.parse(data)?.app); } catch {}
    if (recognized) applyProject(data);
    else { projectStatus = 'Choose a VTX Producer project JSON file'; renderStatus(); }
    event.target.value = '';
  };
  $('cloudUseRemote').onclick = () => {
    if (!conflict) return;
    try { useCloud(conflict); }
    catch { projectStatus = 'This browser could not open the cloud project'; renderStatus(); }
  };
  $('cloudUseDevice').onclick = () => {
    if (!conflict || !pending) return;
    version = Number(conflict.version);
    conflict = null;
    pending.version = version;
    writeMeta();
    flushProject();
  };
  $('cloudSharedSong').onclick = () => addShared('song');
  $('cloudSharedTake').onclick = () => addShared('take');
  window.vtxClassicSync = {
    observe,
    keepMedia,
    get catalogReady() { return catalogReady; },
    importProject: state => { observe(state, true); reloading = true; clearTimeout(persist.t); },
    markReset: () => { pending = null; writeMeta({ reset: true }); reloading = true; clearTimeout(persist.t); },
    removeTake: name => { removed.add(name); },
  };
  if (persisted.reset) observe(collect(), true);
  refresh();
  window.addEventListener('online', refresh);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && Date.now() - lastRefresh > 7000) refresh();
  });
  window.addEventListener('pagehide', () => {
    if (reloading) return;
    clearTimeout(persist.t);
    const state = collect();
    try { localStorage.setItem(KEY, JSON.stringify(state)); } catch {}
    observe(state);
  });
})();
