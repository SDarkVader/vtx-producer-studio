(() => {
  'use strict';

  if (location.protocol === 'file:') return;

  const QUEUE = 'vtx-classic-cloud-1';
  const META = QUEUE + CLASSIC_LOCAL_SUFFIX;
  const projectPath = '/api/projects/classic' + (CLASSIC_PROJECT ? '_' + CLASSIC_PROJECT : '');
  const PROJECT = CLASSIC_BAD_PROJECT ? null : projectPath;
  const DEVICE_PREFS = ['tab', 'musicView', 'haptics', 'clicks', 'wake', 'fine', 'keepSongs', 'keepTakes'];
  const GROUPS = { song: 'classic-songs', take: 'classic-takes' };
  const MIME = {
    mp3: 'audio/mpeg', mpeg: 'audio/mpeg', m4a: 'audio/mp4', aac: 'audio/aac',
    ogg: 'audio/ogg', opus: 'audio/ogg', wav: 'audio/wav', flac: 'audio/flac',
    aif: 'audio/aiff', aiff: 'audio/aiff',
  };
  const status = $('cloudStatus');
  const selectShared = $('cloudSharedAudio');
  const instanceId = CLASSIC_WORKSPACE ? crypto.randomUUID() : null;
  const assets = new Map();
  const inMemory = new Map();
  const stagedFileIds = new WeakMap();
  const pendingIds = new Set();
  const completedCommands = new Map();
  const persisted = readLocal(META, {});
  let version = Number(persisted.version) || 0;
  let pending = persisted.pending || null;
  let removed = new Set(persisted.removed || []);
  let links = { song: new Set(persisted.links?.song || []), take: new Set(persisted.links?.take || []) };
  let takeNames = Object.assign(Object.create(null), persisted.takeNames);
  let projectMedia = new Set();
  let conflict = null;
  let projectStatus = 'Checking project';
  let mediaStatus = 'Checking media';
  let projectRead;
  let catalogReady;
  let saving;
  let uploading;
  let refreshing;
  let reloading = false;
  let commandQueue = Promise.resolve();
  let rackPlaying = false;
  let projectTimer;
  let lastRefresh = 0;
  let lastSerialized = JSON.stringify(makeProject(collect()));

  function readLocal(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) || fallback; }
    catch { return fallback; }
  }

  function writeMeta(extra = {}) {
    try {
      localStorage.setItem(META, JSON.stringify({ version, removed: [...removed], links: linkData(), takeNames, pending, ...extra }));
    } catch {
      projectStatus = 'This browser cannot save pending changes locally';
    }
  }

  function compareText(a, b) {
    if (a < b) return -1;
    if (a > b) return 1;
    return 0;
  }

  function linkData() {
    return { song: [...links.song].sort(compareText), take: [...links.take].sort(compareText) };
  }

  function usedTakeNames(state) {
    return new Set([
      ...state.arr.tracks.flatMap(track => track.clips.map(clip => clip.take)),
      ...state.scenes.flatMap(scene => scene.layers.map(layer => layer.take)),
      ...Object.values(state.veh).map(part => part.source),
      ...Object.keys(state.edits),
    ]);
  }

  function makeProject(state) {
    const settings = { ...state.prefs };
    for (const name of DEVICE_PREFS) delete settings[name];
    if (CLASSIC_WORKSPACE) {
      for (const name of usedTakeNames(state)) {
        const file = takes.get(name)?.file;
        const id = file?.assetId || stagedFileIds.get(file);
        if (id) links.take.add(id);
      }
    }
    return {
      studio: { ...state, prefs: settings },
      savePoints: savePoints(),
      removedTakes: [...removed].sort(compareText),
      links: linkData(),
      takeNames,
    };
  }

  function renderStatus() {
    status.textContent = `${projectStatus}. ${mediaStatus}.`;
    let summary = 'Sync status';
    if (conflict) summary = 'Choose a version';
    else if (pendingIds.size) summary = `${pendingIds.size} pending`;
    else if (projectStatus === 'Saved' && mediaStatus.startsWith('Ready')) summary = 'Synced';
    $('cloudSummary').textContent = summary;
    $('cloudConflict').hidden = !conflict;
    if (CLASSIC_RACK) $('rackMediaStatus').textContent = projectStatus === 'Saved' ? mediaStatus : `${projectStatus}. ${mediaStatus}.`;
  }

  async function request(path, options = {}) {
    if (!options.method && typeof AbortSignal.timeout === 'function') options.signal = AbortSignal.timeout(12000);
    const response = await fetch(path, { cache: 'no-store', ...options });
    const body = await response.json().catch(() => null);
    if (!response.ok || !body) {
      let detail = '';
      if (typeof body?.error === 'string') detail = body.error;
      else if (typeof body?.message === 'string') detail = body.message;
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
    takeNames = Object.assign(Object.create(null), data.takeNames);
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
    if (!PROJECT) {
      projectStatus = 'Open this workbench from a Film & Foley project to sync';
      renderStatus();
      return;
    }
    try {
      const { project } = await request(PROJECT);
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
    if (!PROJECT || saving || conflict || !pending) return;
    const outgoing = pending;
    projectStatus = 'Saving project';
    renderStatus();
    saving = request(PROJECT, {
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
      if (CLASSIC_EMBED && !CLASSIC_RACK) post('vtx-classic:saved', { version });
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
      const connection = indexedDB.open(CLASSIC_PROJECT ? QUEUE + ':' + CLASSIC_PROJECT : QUEUE, 1);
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
    stagedFileIds.set(file, id);
    if (CLASSIC_PROJECT && !links[kind].has(id)) {
      links[kind].add(id);
      observe(collect());
      if (assets.has(id)) post('vtx-classic:catalog', { assetIds: [id], added: true });
    }
    if (assets.has(id) || pendingIds.has(id)) return id;
    const entry = { id, kind, name: file.name, path: where(file), type: mimeFor(file), size: file.size, file, projectId: CLASSIC_PROJECT };
    pendingIds.add(id);
    inMemory.set(id, entry);
    try { await queue('readwrite', store => store.put(entry)); } catch { /* keep the upload in this open session */ }
    renderStatus();
    return id;
  }

  function keepMedia(kind, file) {
    if (kind === 'take' && removed.delete(file.name)) observe(collect());
    if (file.remoteUrl) return;
    stageMedia(kind, file).then(flushMedia).catch(() => {
      mediaStatus = 'This browser could not queue the media. Use Sync now to retry';
      renderStatus();
    });
  }

  function remoteFile(asset, name = asset.name) {
    const url = '/api/assets/' + encodeURIComponent(asset.id);
    return {
      assetId: asset.id,
      name,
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

  function catalogEntries() {
    const songFiles = [], takeFiles = [], shared = [];
    const autoTakes = CLASSIC_WORKSPACE ? [...projectMedia].map(id => assets.get(id)).filter(isAudioAsset) : [];
    if (autoTakes.length) reserveTakeNames(autoTakes);
    for (const asset of assets.values()) {
      if (!isAudioAsset(asset)) continue;
      const name = takeNames[asset.id] || asset.name;
      if ((!CLASSIC_PROJECT && asset.group === GROUPS.song) || links.song.has(asset.id)) songFiles.push(remoteFile(asset));
      if (((!CLASSIC_PROJECT && asset.group === GROUPS.take) || links.take.has(asset.id) || projectMedia.has(asset.id)) && !removed.has(name)) {
        takeFiles.push(remoteFile(asset, name));
      }
      if (CLASSIC_EMBED || (asset.group !== GROUPS.song && asset.group !== GROUPS.take)) shared.push(asset);
    }
    return { songFiles, takeFiles, shared };
  }

  function updateCatalog() {
    const { songFiles, takeFiles, shared } = catalogEntries();
    const existingSongs = new Set(songs.map(({ file }) => `${file.name}|${file.size}`));
    const newSongs = songFiles.filter(file => !existingSongs.has(`${file.name}|${file.size}`));
    const newTakes = takeFiles.filter(file => !takes.has(file.name));
    if (newSongs.length) addSongs(newSongs, { keep: false });
    if (newTakes.length) { addTakes(newTakes, { keep: false, quiet: true }); renderTracks(); }
    shared.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    const selected = selectShared.value;
    function group(label, entries) {
      const options = entries.map(asset => el('option', { value: asset.id, textContent: asset.name }));
      return options.length ? el('optgroup', { label }, ...options) : null;
    }
    const lists = CLASSIC_EMBED && !CLASSIC_RACK ? [
      group('This project', shared.filter(asset => projectMedia.has(asset.id))),
      group('Shared library', shared.filter(asset => !projectMedia.has(asset.id))),
    ].filter(Boolean) : shared.map(asset => el('option', { value: asset.id, textContent: asset.name }));
    selectShared.replaceChildren(...lists);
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
    if (!await catalogReady) return;
    if (uploading) return uploading;
    uploading = drainMediaQueue().finally(() => { uploading = null; renderStatus(); });
    return uploading;
  }

  async function saveQueuedAsset(id, entry) {
    if (!assets.has(id)) {
      const headers = {
        'Content-Type': entry.type,
        'X-Asset-Name': encodeURIComponent(entry.name),
        'X-Asset-Group': GROUPS[entry.kind],
      };
      const duration = entry.kind === 'take' ? takes.get(entry.name)?.seconds : null;
      if (Number.isFinite(duration)) headers['X-Asset-Duration'] = String(duration);
      const { asset } = entry.file.size > 32 * 1024 * 1024
        ? await (await import('./upload.mjs')).uploadMedia(id,entry.file,{name:entry.name,type:entry.type,group:GROUPS[entry.kind],duration})
        : await request('/api/assets/' + encodeURIComponent(id), { method: 'PUT', headers, body: entry.file });
      if (!asset || asset.id !== id) throw new Error('Missing saved media');
      assets.set(id, asset);
      post('vtx-classic:catalog', { assetIds: [id], added: true });
    }
    await queue('readwrite', store => store.delete(id)).catch(() => {});
    inMemory.delete(id);
    pendingIds.delete(id);
  }

  async function drainMediaQueue() {
    const fromDisk = await queue('readonly', store => store.getAll()).catch(() => []);
    for (const entry of fromDisk) {
      if ((entry.projectId ?? null) === CLASSIC_PROJECT && !inMemory.has(entry.id)) inMemory.set(entry.id, entry);
    }
    const failed = new Set();
    let failedMessage = '';
    for (const [id, entry] of inMemory) {
      if (failed.has(id)) continue;
      pendingIds.add(id);
      mediaStatus = `Saving ${entry.name}`;
      renderStatus();
      try { await saveQueuedAsset(id, entry); }
      catch (error) {
        failed.add(id);
        failedMessage = error.status === 413 ? `${entry.name} exceeds the upload size limit` : `Could not sync ${entry.name}`;
      }
    }
    const count = updateCatalog();
    mediaStatus = failed.size ? `${failedMessage} · ${pendingIds.size} waiting` : `Ready · ${count} cloud audio files`;
  }

  async function addShared(kind) {
    const asset = assets.get(selectShared.value);
    if (!asset) return;
    try { await importFromFilm([asset.id], kind === 'song' ? 'songs' : 'takes'); }
    catch (error) { say(error.message, 7500); }
  }

  function isAudioAsset(asset) {
    return Boolean(asset && asset.kind !== 'video' && isAudioFile(asset));
  }

  function post(type, data = {}) {
    window.parent.postMessage({ type, projectId: CLASSIC_PROJECT, ...data }, location.origin);
  }

  async function resolveFilmAssets(assetIds, kind, max = 100) {
    await catalogReady;
    if (reloading) throw new Error('The audio project is still opening. Try again once it is ready.');
    const ids = [...new Set(assetIds.filter(id => typeof id === 'string' && /^[a-zA-Z0-9_-]{1,100}$/.test(id)))].slice(0, max);
    if (!ids.length) throw new Error('Choose audio in Video first.');
    if (ids.some(id => !assets.has(id))) await loadCatalog();
    const ready = ids.map(id => assets.get(id)).filter(isAudioAsset);
    if (!ready.length) throw new Error('The selection has no audio available in the studio library.');
    const missing = ids.filter(id => !isAudioAsset(assets.get(id)));
    if (kind === 'take') reserveTakeNames(ready);
    return { ready, missing };
  }

  function reserveTakeNames(incoming) {
    const used = new Map([...takes].map(([name, take]) => [name, take.file]));
    for (const id of links.take) {
      const asset = assets.get(id);
      if (asset) used.set(takeNames[id] || asset.name, { assetId: id });
    }
    for (const asset of incoming) {
      let name = takeNames[asset.id] || asset.name;
      const extAt = asset.name.lastIndexOf('.');
      const base = extAt > 0 ? asset.name.slice(0, extAt) : asset.name;
      const ext = extAt > 0 ? asset.name.slice(extAt) : '';
      let n = 2;
      while (takeSourceMismatch(used.get(name), asset)) {
        name = `${base} (${n})${ext}`;
        n++;
      }
      if (name !== asset.name) takeNames[asset.id] = name;
      used.set(name, { assetId: asset.id });
    }
  }

  function linkFilmAssets(ready, kind) {
    for (const asset of ready) {
      links[kind].add(asset.id);
      if (kind === 'take') removed.delete(takeNames[asset.id] || asset.name);
    }
    updateCatalog();
  }

  function selectImportedMedia(ready, kind) {
    if (ready.length !== 1) return;
    const asset = ready[0];
    if (kind === 'take') {
      const name = takeNames[asset.id] || asset.name;
      if (takes.has(name)) openEditor(name);
    } else if (kind === 'song') {
      const index = songs.findIndex(({ file }) => file.assetId === asset.id || !takeSourceMismatch(file, asset) && file.name === asset.name);
      if (index >= 0) select(index, false, false, false);
    }
  }

  async function importFromFilm(assetIds, mode) {
    if (!['songs', 'takes', 'stems'].includes(mode) || !Array.isArray(assetIds)) throw new Error('Choose a media import mode.');
    const kind = mode === 'songs' ? 'song' : 'take';
    const { ready, missing } = await resolveFilmAssets(assetIds, kind);
    linkFilmAssets(ready, kind);
    let tab = kind === 'song' ? 'music' : 'takes';
    if (mode === 'stems') tab = 'tracks';
    showTab(tab);
    if (mode === 'stems') await importFiles(ready.map(asset => remoteFile(asset, takeNames[asset.id] || asset.name)), { stems: true });
    else {
      selectImportedMedia(ready, kind);
      say(ready.length === 1 ? `Added ${ready[0].name}.` : `Added ${ready.length} audio files.`);
    }
    observe(collect());
    await flushProject();
    return { assetIds: ready.map(asset => asset.id), missing };
  }

  function takeSourceMismatch(existing, asset) {
    if (!existing) return false;
    return (existing.assetId || stagedFileIds.get(existing)) !== asset.id;
  }

  function numeric(value, fallback = 0) {
    return Number.isFinite(value) ? value : fallback;
  }

  function transferId(id) {
    return typeof id === 'string' && /^[A-Za-z0-9_-]{1,100}$/.test(id) ? id : undefined;
  }

  function createFilmTrack(source, name, sourceId) {
    const track = newTrackQuiet(name || `Track ${arr.tracks.length + 1}`);
    track.sourceTrackId = sourceId;
    Object.assign(mixState.strips[track.id], {
      fader: clamp(numeric(source.gain), -80, 24), pan: clamp(numeric(source.pan), -1, 1),
      mute: Boolean(source.muted), solo: Boolean(source.solo),
    });
    return track;
  }

  function createFilmClip(clip, clipId, byId) {
    const duration = numeric(clip.duration);
    const rate = Math.max(0.25, numeric(clip.rate, 1));
    const take = takeNames[clip.assetId] || byId.get(clip.assetId).name;
    return {
      id: uid(), take, sourceClipId: clipId,
      start: Math.max(0, numeric(clip.start)), offset: Math.max(0, numeric(clip.offset)),
      dur: duration, gain: clamp(numeric(clip.gain), -48, 24), pan: clamp(numeric(clip.pan), -1, 1),
      fadeIn: clamp(numeric(clip.fadeIn), 0, duration) * 1000,
      fadeOut: clamp(numeric(clip.fadeOut), 0, duration) * 1000,
      semi: clamp(12 * Math.log2(rate), -24, 24), rev: Boolean(clip.reverse), mute: Boolean(clip.muted),
    };
  }

  function appendFilmSource(source, byId, linkedClips, state) {
    const name = typeof source.name === 'string' ? source.name.trim().slice(0, 30) : '';
    const sourceId = transferId(source.sourceTrackId || source.id);
    const nativeId = transferId(source.nativeTrackId);
    let track = nativeId && trackOf(nativeId) || sourceId && arr.tracks.find(item => item.sourceTrackId === sourceId);
    for (const clip of source.clips) {
      const clipId = transferId(clip.sourceClipId || clip.id);
      const nativeClipId = transferId(clip.nativeClipId);
      const existing = nativeClipId && clipOf(nativeClipId) || clipId && linkedClips.get(clipId);
      if (existing) { state.selected ||= existing; continue; }
      if (!state.added) checkpoint();
      if (!track) track = createFilmTrack(source, name, sourceId);
      const placed = createFilmClip(clip, clipId, byId);
      track.clips.push(placed);
      if (clipId) linkedClips.set(clipId, { track, clip: placed });
      state.selected ||= { track, clip: placed };
      state.added++;
    }
  }

  async function importFilmSequence(tracks, mode) {
    if (mode !== 'append' || !Array.isArray(tracks)) throw new Error('Choose audio tracks to add to Classic.');
    const sources = tracks.slice(0, 100).filter(track => Array.isArray(track?.clips)).map(track => ({
      ...track,
      clips: track.clips.slice(0, 1000).filter(clip => Number.isFinite(clip?.duration) && clip.duration >= 0.02),
    }));
    const ids = sources.flatMap(track => track.clips.map(clip => clip.assetId));
    const { ready, missing } = await resolveFilmAssets(ids, 'take', 1500);
    const byId = new Map(ready.map(asset => [asset.id, asset]));
    const incoming = sources.map(track => ({ ...track, clips: track.clips.filter(clip => byId.has(clip.assetId)) }))
      .filter(track => track.clips.length);
    if (!incoming.length) throw new Error('Video has no editable audio clips to transfer.');
    const clipCount = incoming.reduce((total, track) => total + track.clips.length, 0);
    if (clipCount > 1500) throw new Error('Transfer 1,500 audio clips or fewer at a time.');

    linkFilmAssets(ready, 'take');
    arrPause();
    const state = { selected: null, added: 0 };
    const linkedClips = new Map(arr.tracks.flatMap(track =>
      track.clips.filter(clip => clip.sourceClipId).map(clip => [clip.sourceClipId, { track, clip }])));
    for (const source of incoming) appendFilmSource(source, byId, linkedClips, state);
    const { selected, added } = state;
    sel.track = selected.track.id;
    sel.clip = selected.clip.id;
    TR.view = 'clip';
    if (!sharedTransport.linked) arrSeek(selected.clip.start);
    remix();
    changed();
    showTab('tracks');
    const clipLabel = added === 1 ? 'clip' : 'clips';
    say(added ? `Added ${added} audio ${clipLabel} from Video.` : 'Opened the linked audio clip.');
    observe(collect());
    await flushProject();
    return { assetIds: ready.map(asset => asset.id), missing, trackCount: incoming.length, clipCount: added, linkedCount: clipCount - added };
  }

  async function arrangementForFilm() {
    await catalogReady;
    const snapshot = arr.tracks.map(track => ({
      id: track.id, linkedId: track.sourceTrackId, name: track.name,
      strip: { ...mixState.strips[track.id] }, clips: track.clips.map(clip => ({ ...clip })),
    }));
    const used = new Set(snapshot.flatMap(track => track.clips.map(clip => clip.take)));
    const ids = new Map();
    for (const name of used) {
      const file = takes.get(name)?.file;
      if (!file) continue;
      const baseId = file.assetId || await stageMedia('take', file);
      if (!isEdited(name)) { ids.set(name, baseId); continue; }
      const bits = wavBits();
      const recipe = new TextEncoder().encode(JSON.stringify([baseId, fullEdit(name), bits]));
      const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', recipe));
      const editId = 'classic-edit-' + [...digest.slice(0, 16)].map(value => value.toString(16).padStart(2, '0')).join('');
      if (!assets.has(editId)) {
        const audio = await bufferOf(name);
        const wav = encodeWav(audio, bits);
        await storeRenderedAsset(safe(takeLabel(name)).slice(0, 100) + ' - Edited.wav', wav, audio.duration, 'classic-mixes', editId);
      }
      ids.set(name, editId);
    }
    await flushMedia();
    const missing = [...used].filter(name => !assets.has(ids.get(name)));
    const tracks = snapshot.map(track => {
      const strip = track.strip;
      return {
        id: track.id, linkedId: track.linkedId, name: track.name,
        gain: (strip?.trim || 0) + (strip?.fader || 0),
        pan: strip?.pan || 0,
        muted: Boolean(strip?.mute),
        solo: Boolean(strip?.solo),
        clips: track.clips.filter(clip => assets.has(ids.get(clip.take))).map(clip => ({
          id: clip.id, linkedId: clip.sourceClipId, assetId: ids.get(clip.take), name: clip.take, start: clip.start, offset: clip.offset,
          duration: clip.dur, gain: clip.gain, pan: clip.pan, fadeIn: clip.fadeIn / 1000, fadeOut: clip.fadeOut / 1000,
          rate: rateOf(clip), reverse: Boolean(clip.rev), muted: Boolean(clip.mute),
        })),
      };
    }).filter(track => track.clips.length);
    if (!tracks.length) throw new Error(missing.length ? 'The arrangement has audio that still needs to sync.' : 'Add clips to Classic Tracks first.');
    return { tracks, missing, assetIds: [...new Set(tracks.flatMap(track => track.clips.map(clip => clip.assetId)))] };
  }

  async function selectedForFilm() {
    await catalogReady;
    let file = null;
    if (activeTab === 'music') file = songs[current]?.file;
    else if (activeTab === 'takes') file = takes.get(editor.name)?.file;
    else if (activeTab === 'tracks') file = takes.get(clipOf(sel.clip)?.clip.take)?.file;
    if (!file) throw new Error('Select a clip in Tracks, open a take, or play a song first.');
    const assetId = file.assetId || await stageMedia(activeTab === 'music' ? 'song' : 'take', file);
    await flushMedia();
    if (!assets.has(assetId)) throw new Error('The selected audio needs to finish syncing first.');
    return { assetIds: [assetId] };
  }

  async function mixForFilm() {
    await catalogReady;
    const to = songEnd();
    const tail = 2;
    if (!to) throw new Error('Add audible clips to Classic Tracks first.');
    if ((to + tail) * 48000 * 2 * (wavBits() / 8) + 44 > 95 * 1024 * 1024) {
      throw new Error('This WAV mix exceeds 95 MiB. Send the editable tracks or bounce a shorter range.');
    }
    if (arr.tracks.some(track => track.clips.some(clip => !clip.mute && !takes.has(clip.take)))) {
      throw new Error('Add the missing takes before rendering a mix.');
    }
    say('Rendering WAV mix…', 60000);
    const rendered = await renderArr({ to, tail });
    const wav = encodeWav(rendered, wavBits());
    const date = new Date().toISOString().replace(/[:.]/g, '-');
    const asset = await storeRenderedAsset(fileBase() + ' mix ' + date + '.wav', wav, rendered.duration, 'classic-mixes');
    return { assetIds: [asset.id] };
  }

  async function storeRenderedAsset(name, wav, duration, group, assetId = 'sound-' + crypto.randomUUID()) {
    const { asset } = await (await import('./upload.mjs')).uploadMedia(assetId, wav,
      { type: 'audio/wav', name, group, duration });
    if (!isAudioAsset(asset)) throw new Error('The studio did not save the rendered WAV.');
    assets.set(asset.id, asset);
    updateCatalog();
    return asset;
  }

  async function sendRenderedToFilm(name, wav, duration) {
    await catalogReady;
    const asset = await storeRenderedAsset(name, wav, duration, 'classic-mixes');
    post('vtx-classic:handoff', { mode: 'assets', assetIds: [asset.id] });
    say('WAV added to the Video Media Bin.');
  }

  function sendToFilm(buttonId, mode, prepare) {
    const button = $(buttonId);
    button.onclick = async () => {
      button.disabled = true;
      try {
        const payload = await prepare();
        post('vtx-classic:handoff', { mode, ...payload });
        say(mode === 'arrangement' ? 'Tracks sent to Video.' : 'Audio added to the Video Media Bin.');
      } catch (error) { say(error.message || 'Could not send audio to Video.', 7500); }
      finally { button.disabled = false; }
    };
  }

  async function acceptCommand(command) {
    const { type, mode, requestId } = command;
    if (completedCommands.has(requestId)) { post('vtx-classic:result', completedCommands.get(requestId)); return; }
    let resultMode = mode;
    if (type === 'vtx-classic:arrangement') resultMode = 'arrangement';
    else if (type === 'vtx-classic:mix') resultMode = 'mix';
    let response;
    try {
      let result;
      switch (type) {
        case 'vtx-classic:save': result = await saveAudioProject(); break;
        case 'vtx-classic:import': result = await importFromFilm(command.assetIds, mode); break;
        case 'vtx-classic:sequence': result = await importFilmSequence(command.tracks, mode); break;
        case 'vtx-classic:mix': result = await mixForFilm(); break;
        default: result = await arrangementForFilm();
      }
      response = { requestId, mode: resultMode, ok: true, ...result };
      completedCommands.set(requestId, response);
      if (completedCommands.size > 20) completedCommands.delete(completedCommands.keys().next().value);
    } catch (error) {
      response = { requestId, mode: resultMode, ok: false, error: error.message };
    }
    post('vtx-classic:result', response);
  }

  async function saveAudioProject() {
    clearTimeout(persist.t);
    const state = collect();
    try { localStorage.setItem(KEY, JSON.stringify(state)); } catch {}
    observe(state);
    await flushProject();
    if (saving) await saving;
    if (pending && !conflict) await flushProject();
    if (conflict) throw new Error('Choose the audio project version in the Audio workspace before saving.');
    if (pending) throw new Error('The audio project is saved on this device and waiting for cloud sync.');
    return { version };
  }

  function receiveProjectMedia(ids) {
    const incoming = new Set(ids.filter(transferId));
    const changed = [...projectMedia].filter(id => !incoming.has(id));
    projectMedia = incoming;
    if (changed.length) {
      const references = usedTakeNames(collect());
      const removedIds = new Set(changed.filter(id => !links.take.has(id)));
      let pruned = false;
      for (const [name, take] of takes) {
        if (!removedIds.has(take.file.assetId) || references.has(name) || editor.name === name) continue;
        stopPad(name);
        takes.delete(name);
        pruned = true;
      }
      if (pruned) { renderTakes(); renderTracks(); renderParts(); renderScene(); }
    }
    if ([...incoming].some(id => !assets.has(id))) {
      catalogReady.then(() => { if (!reloading) loadCatalog(); });
    } else updateCatalog();
  }

  function connectFilm() {
    if (!CLASSIC_EMBED || CLASSIC_BAD_PROJECT || CLASSIC_RACK) return;
    $('classicBridge').hidden = false;
    sendToFilm('classicSendTracks', 'arrangement', arrangementForFilm);
    sendToFilm('classicSendMix', 'assets', mixForFilm);
    sendToFilm('classicSendAudio', 'assets', selectedForFilm);
    $('radioSendVideo').hidden = false;
    $('radioSendVideo').onclick = event => busy(event.currentTarget, 'Rendering…', async () => {
      const song = songs[current];
      if (!song) throw new Error('Choose a song in the Music deck or send a source to Music first.');
      await outputSound(safe(title(song)) + '_radio', await renderRadio(song.file), true);
    });
    window.addEventListener('message', event => {
      if (event.source !== window.parent || event.origin !== location.origin || !event.data || reloading) return;
      const message = event.data;
      if (message.projectId !== CLASSIC_PROJECT) return;
      if (message.type === 'vtx-classic:transport-state') {
        applySharedTransport(message);
        return;
      }
      if (message.type === 'vtx-classic:pause' || message.type === 'vtx-classic:stop') {
        setClassicWorkspaceVisible(false);
        return;
      }
      if (message.type === 'vtx-classic:resume') {
        setClassicWorkspaceVisible(true);
        return;
      }
      if (message.type === 'vtx-classic:project-media') {
        if (!Array.isArray(message.assetIds)) return;
        receiveProjectMedia(message.assetIds);
        return;
      }
      if (message.type === 'vtx-classic:ping') {
        catalogReady.then(announceReady);
        return;
      }
      if (!['vtx-classic:import', 'vtx-classic:sequence', 'vtx-classic:arrangement', 'vtx-classic:mix', 'vtx-classic:save'].includes(message.type) ||
          !['number', 'string'].includes(typeof message.requestId)) return;
      commandQueue = commandQueue.then(() => acceptCommand(message));
    });
    function announceReady() {
      if (reloading) return;
      post('vtx-classic:ready', { instanceId });
      publishTransportRange(true);
    }
    catalogReady.then(announceReady);
  }

  function rackPlacement(asset, mode) {
    post('vtx-rack:place', { assetId: asset.id, name: asset.name, mode });
    say(`Sent ${asset.name} to the timeline.`);
  }

  async function placeRackSource(kind, file) {
    if (!file) throw new Error('Choose audio to add to the timeline.');
    await catalogReady;
    const assetId = file.assetId || await stageMedia(kind, file);
    await flushMedia();
    const asset = assets.get(assetId);
    if (!asset) throw new Error('This source needs to finish syncing first.');
    rackPlacement(asset, 'source');
  }

  async function placeRackRender(name, wav, duration) {
    await catalogReady;
    const asset = await storeRenderedAsset(name, wav, duration, 'designed-audio');
    rackPlacement(asset, 'rendered');
  }

  function stopRackAudition() {
    setRackAudible(false);
    player.pause();
    stopAllVehicle();
    stopAllPads();
    for (const handle of [...running.values()]) stopHandle(handle, 0.02);
  }

  function updateRackState(message) {
    const playing = Boolean(message.playing);
    if (playing && !rackPlaying) stopRackAudition();
    rackPlaying = playing;
    const clock = $('rackClock');
    const millis = Math.round(Math.max(0, numeric(message.time)) * 1000);
    clock.textContent = `${String(Math.floor(millis / 60000)).padStart(2, '0')}:${String(Math.floor(millis / 1000) % 60).padStart(2, '0')}.${String(millis % 1000).padStart(3, '0')}`;
    clock.title = message.selectedTrackId ? 'Current timeline position, with a track selected' : 'Current timeline position';
  }

  function connectRack() {
    if (!CLASSIC_RACK || CLASSIC_BAD_PROJECT) return;
    $('rackHeader').hidden = false;
    $('rackShared').append($('cloudConflict'), $('cloudShared'));
    $('cloudSharedSong').textContent = 'Use in radio';
    $('cloudSharedTake').textContent = 'Use as take';
    $('rackRadioTools').hidden = false;
    $('musicSeg').after($('rackRadioTools'));
    $('rackPanel').onchange = event => showTab(event.target.value);
    $('rackStop').onclick = () => { stopRackAudition(); say('Audition stopped.'); };
    $('rackRefresh').onclick = () => void loadCatalog();
    $('rackShared').ontoggle = event => { if (event.target.open) void loadCatalog(); };
    $('rackRadioPlay').onclick = toggle;
    $('rackRadioSource').onclick = event => busy(event.currentTarget, 'Adding…', () => placeRackSource('song', songs[current]?.file));
    $('rackRadioPrint').onclick = event => busy(event.currentTarget, 'Rendering…', async () => {
      const song = songs[current];
      if (!song) throw new Error('Choose a song in the Music deck first.');
      await outputSound(safe(title(song)) + '_radio', await renderRadio(song.file));
    });
    window.addEventListener('message', event => {
      if (event.source !== window.parent || event.origin !== location.origin || !event.data || reloading) return;
      const { type, projectId } = event.data;
      if (projectId !== CLASSIC_PROJECT) return;
      if (type === 'vtx-rack:state') updateRackState(event.data);
      if (type === 'vtx-rack:stop') stopRackAudition();
      if (type === 'vtx-rack:refresh') void loadCatalog();
    });
    catalogReady.then(() => { if (!reloading) post('vtx-rack:ready'); });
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
    audition: () => { if (CLASSIC_RACK) post('vtx-rack:audition'); },
    primeTransport: () => { if (CLASSIC_DOCK) audio(); },
    transport: (action, data) => { if (CLASSIC_DOCK) post('vtx-classic:transport', { action, ...data }); },
    placeSource: placeRackSource,
    placeRendered: placeRackRender,
    sendRendered: sendRenderedToFilm,
  };
  if (persisted.reset) observe(collect(), true);
  refresh();
  connectFilm();
  connectRack();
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
