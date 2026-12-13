import { keyframeValues } from './media-engine.mjs';

const KINDS = ['video', 'audio'];
const ANIMATED = ['opacity', 'scale', 'positionX', 'positionY', 'gain'];
const CLASSIC_APPS = new Set(['VTX Producer', 'VTX Sound Studio']);
const idPattern = /^[a-zA-Z0-9_-]{1,100}$/;
const uid = () => globalThis.crypto.randomUUID();
const clone = value => structuredClone(value);
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const list = value => Array.isArray(value) ? value : [];
const validId = value => typeof value === 'string' && idPattern.test(value);
const number = (value, fallback = 0) => Number.isFinite(value) ? value : fallback;
const positive = (value, fallback = 0) => Math.max(0, number(value, fallback));
const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const ms = value => Math.round(value * 1000) / 1000;

function label(value, fallback) {
  return typeof value === 'string' && value.trim() ? value.trim().slice(0, 150) : fallback;
}

function safeLink(value) {
  if (typeof value !== 'string') return '';
  try { return ['https:', 'http:'].includes(new URL(value).protocol) ? value : ''; }
  catch { return ''; }
}

export function makeProject(name = 'Untitled project') {
  return {
    id: uid(), name: label(name, 'Untitled project'), notes: '', descriptUrl: '', duration: 0,
    tracks: [], clips: [], markers: [], mediaIds: [],
  };
}

export function includeMedia(project, ids) {
  let requested = [];
  if (typeof ids === 'string') requested = [ids];
  else if (ids?.[Symbol.iterator]) requested = ids;
  project.mediaIds = [...new Set([...list(project.mediaIds), ...requested].filter(validId))];
  return project.mediaIds;
}

export function removeFromBin(project, id) {
  if (!list(project.mediaIds).includes(id) || list(project.clips).some(clip => clip.assetId === id)) return false;
  project.mediaIds = project.mediaIds.filter(assetId => assetId !== id);
  return true;
}

export function occupiedRange(project, trackId, start, duration, excludeId = null) {
  const toMillis = value => Math.round(value * 1000);
  const from = toMillis(start), end = toMillis(start + duration);
  return list(project?.clips).some(clip => clip.id !== excludeId && clip.trackId === trackId &&
    toMillis(clip.start) < end && toMillis(clip.start + clip.duration) > from);
}

// A selected compatible track is an explicit destination: do not quietly move
// the source to another lane when that range is already occupied.
export function placementTarget(project, kind, start, duration, preferredId = null, requirePreferred = false) {
  const tracks = list(project?.tracks);
  const preferred = tracks.find(track => track.id === preferredId);
  if (requirePreferred && preferred?.kind !== kind) return { error: 'incompatible' };
  if (preferred?.kind === kind) {
    if (occupiedRange(project, preferred.id, start, duration)) return { error: 'occupied' };
    return { track: preferred };
  }
  return { track: tracks.find(track => track.kind === kind && !occupiedRange(project, track.id, start, duration)) || null };
}

export function makeTrack(project, kind, name) {
  if (!KINDS.includes(kind)) throw new TypeError('Choose a video or audio track.');
  const prefix = kind === 'video' ? 'Video' : 'Audio';
  const tracks = list(project?.tracks);
  const used = new Set(tracks.map(track => String(track.name).toLowerCase()));
  let ordinal = tracks.filter(track => track.kind === kind).length + 1;
  while (used.has(`${prefix} ${ordinal}`.toLowerCase())) ordinal += 1;
  return { id: uid(), name: label(name, `${prefix} ${ordinal}`), kind, muted: false, solo: false, gain: 1, pan: 0 };
}

export function makeClip(asset, trackId, start, { in: sourceIn = 0, duration } = {}) {
  if (!validId(asset?.id) || !validId(trackId) || asset.kind === 'document') throw new TypeError('Choose playable media and a track.');
  const length = positive(asset.duration) || (asset.kind === 'image' ? 5 : Infinity);
  const offset = Math.min(positive(sourceIn), length);
  const remaining = length - offset;
  const measured = Math.min(positive(duration, remaining), remaining);
  if (!Number.isFinite(measured) || measured <= 0) throw new RangeError('The source needs a valid duration.');
  return {
    id: uid(), trackId, assetId: asset.id, start: ms(positive(start)), in: ms(offset), duration: ms(measured) || measured,
    gain: 1, pan: 0, fadeIn: 0, fadeOut: 0, rate: 1, reverse: false, muted: false,
    look: 'original', effect: 'dry', intensity: 0.65,
  };
}

function unwrap(value) {
  if (!record(value)) return null;
  if (value.format === 'vtx-studio') return record(value.project) ? value.project : null;
  if (record(value.project?.data)) return value.project.data;
  if (record(value.data) && !Array.isArray(value.tracks)) return value.data;
  return value;
}

function isFilm(data) {
  return record(data) && Array.isArray(data.tracks) && Array.isArray(data.clips);
}

function classicState(data) {
  if (CLASSIC_APPS.has(data?.app)) return data;
  if (record(data?.studio) && (Array.isArray(data.studio.arr?.tracks) || Number.isFinite(data.studio.v))) return data.studio;
  if (Array.isArray(data?.arr?.tracks) && Number.isFinite(data.v)) return data;
  return null;
}

function normalizeFilm(data, id) {
  const saved = clone(data);
  let projectId = id;
  if (!validId(projectId)) projectId = validId(saved.id) ? saved.id : uid();
  const project = {
    ...saved,
    id: projectId,
    name: label(saved.name, 'Untitled project'),
    notes: typeof saved.notes === 'string' ? saved.notes : '',
    descriptUrl: safeLink(saved.descriptUrl),
    duration: positive(saved.duration),
  };
  const trackIds = new Set();
  project.tracks = list(saved.tracks).filter(track => {
    if (!validId(track?.id) || trackIds.has(track.id) || !KINDS.includes(track.kind)) return false;
    trackIds.add(track.id);
    return true;
  }).map((track, index) => ({
    ...track, name: label(track.name, `${track.kind === 'video' ? 'Video' : 'Audio'} ${index + 1}`),
    gain: clamp(number(track.gain, 1), 0, 4), pan: clamp(number(track.pan), -1, 1),
    muted: track.kind==='audio' && Boolean(track.muted), solo: track.kind==='audio' && Boolean(track.solo),
    ...(track.kind==='video' ? {
      audioMuted: Boolean(track.audioMuted ?? track.muted), audioSolo: Boolean(track.audioSolo ?? track.solo),
      videoHidden: Boolean(track.videoHidden ?? track.muted), videoSolo: Boolean(track.videoSolo ?? track.solo),
    } : {}),
  }));
  const clipIds = new Set();
  project.clips = list(saved.clips).filter(clip => {
    if (!validId(clip?.id) || clipIds.has(clip.id) || !trackIds.has(clip.trackId) || !validId(clip.assetId)) return false;
    clipIds.add(clip.id);
    return true;
  }).map(clip => ({
    ...clip, start: positive(clip.start), in: positive(clip.in), duration: positive(clip.duration),
    gain: clamp(number(clip.gain, 1), 0, 4), pan: clamp(number(clip.pan), -1, 1),
    fadeIn: positive(clip.fadeIn), fadeOut: positive(clip.fadeOut), rate: clamp(number(clip.rate, 1), .25, 4),
    reverse: Boolean(clip.reverse), muted: Boolean(clip.muted),
    look: typeof clip.look === 'string' ? clip.look : 'original', effect: typeof clip.effect === 'string' ? clip.effect : 'dry',
    intensity: clamp(number(clip.intensity, .65), 0, 1),
    ...(clip.keyframes == null ? {} : { keyframes: list(clip.keyframes).filter(key => Number.isFinite(key?.time) && key.time >= 0) }),
  }));
  project.markers = list(saved.markers).filter(marker => Number.isFinite(marker?.time) && marker.time >= 0 && typeof marker.label === 'string')
    .map(marker => validId(marker.id) ? marker : { ...marker, id: uid() });
  includeMedia(project, project.clips.map(clip => clip.assetId));
  return project;
}

function classicGain(decibels) {
  return decibels <= -79.9 ? 0 : Math.min(4, 10 ** (decibels / 20));
}

export function mergeClassicSettings(project, data) {
  const payload = unwrap(data);
  const state = classicState(payload);
  if (!state) return;
  includeMedia(project, [...list(payload.links?.song), ...list(payload.links?.take)]);
  if (!Number.isFinite(project.vehicleTone) && Number.isFinite(state.macro?.rpm)) {
    project.vehicleTone = clamp(state.macro.rpm, 0, 1);
  }
}

function migrateClassic(data, state, id) {
  const arrangement = record(state.arr) ? state.arr : {};
  const project = makeProject(label(arrangement.name, 'Recovered Classic project'));
  if (validId(id)) project.id = id;
  project.legacyClassic = clone(data);
  mergeClassicSettings(project, data);
  const sources = new Map();
  for (const originalTrack of list(arrangement.tracks)) {
    if (!record(originalTrack)) continue;
    const strip = state.mix?.strips?.[originalTrack.id];
    const track = makeTrack(project, 'audio', originalTrack.name);
    track.gain = classicGain(number(strip?.fader) + number(strip?.trim));
    track.pan = clamp(number(strip?.pan), -1, 1);
    track.muted = Boolean(strip?.mute);
    track.solo = Boolean(strip?.solo);
    if (typeof originalTrack.color === 'string') track.color = originalTrack.color;
    project.tracks.push(track);
    for (const originalClip of list(originalTrack.clips)) {
      if (typeof originalClip?.take !== 'string' || !originalClip.take.trim() || positive(originalClip.dur) <= 0) continue;
      const sourceName = originalClip.take;
      if (!sources.has(sourceName)) sources.set(sourceName, `classic-source-${project.id.slice(0, 65)}-${sources.size + 1}`);
      project.clips.push({
        id: uid(), trackId: track.id, assetId: sources.get(sourceName), sourceName,
        start: positive(originalClip.start), in: positive(originalClip.offset), duration: originalClip.dur,
        gain: classicGain(number(originalClip.gain)), pan: clamp(number(originalClip.pan), -1, 1),
        fadeIn: positive(originalClip.fadeIn) / 1000, fadeOut: positive(originalClip.fadeOut) / 1000,
        rate: 2 ** (clamp(number(originalClip.semi), -24, 24) / 12),
        reverse: Boolean(originalClip.rev), muted: Boolean(originalClip.mute),
        look: 'original', effect: 'dry', intensity: .65,
      });
    }
  }
  includeMedia(project, sources.values());
  return project;
}

export function normalizeProject(data, id) {
  const payload = unwrap(data);
  if (isFilm(payload)) return normalizeFilm(payload, id);
  const classic = classicState(payload);
  if (classic) return migrateClassic(payload, classic, id);
  const project = makeProject();
  if (validId(id)) project.id = id;
  return project;
}

export function assertProjectFile(input, id) {
  let value = input;
  if (typeof input === 'string') {
    try { value = JSON.parse(input); }
    catch { throw new TypeError('Choose a valid VTX project JSON file.'); }
  }
  if (record(value) && 'format' in value && value.format !== 'vtx-studio') throw new TypeError('Choose a VTX Studio or Classic Producer project JSON file.');
  const payload = unwrap(value);
  if (!isFilm(payload) && !classicState(payload)) throw new TypeError('Choose a VTX Studio or Classic Producer project JSON file.');
  return normalizeProject(value, id);
}

export function relinkClassicMedia(project, assets) {
  const byName = new Map();
  for (const asset of assets instanceof Map ? assets.values() : assets ?? []) {
    if (!validId(asset?.id) || typeof asset.name !== 'string' || (asset.kind !== 'audio' && !asset.type?.startsWith('audio/'))) continue;
    const name = asset.name.toLowerCase();
    if (!byName.has(name)) byName.set(name, new Set());
    byName.get(name).add(asset.id);
  }
  const replacements = new Map();
  for (const clip of list(project.clips)) {
    if (typeof clip.sourceName !== 'string' || typeof clip.assetId !== 'string' || !clip.assetId.startsWith('classic-source-')) continue;
    const matches = byName.get(clip.sourceName.toLowerCase());
    if (matches?.size !== 1) continue;
    const resolved = matches.values().next().value;
    replacements.set(clip.assetId, resolved);
    clip.assetId = resolved;
  }
  if (replacements.size) {
    project.mediaIds = list(project.mediaIds).map(assetId => replacements.get(assetId) ?? assetId);
    includeMedia(project, replacements.values());
  }
  return replacements.size;
}

export function sequenceEnd(project) {
  let end = positive(project?.duration);
  for (const clip of list(project?.clips)) end = Math.max(end, positive(clip.start) + positive(clip.duration));
  for (const marker of list(project?.markers)) end = Math.max(end, positive(marker.time));
  return end;
}

export function withoutRadioLink(entry) {
  const copy=clone(entry);
  delete copy.radioTrackId;
  delete copy.radioClipId;
  delete copy.radioSignature;
  delete copy.audioSourceClipId;
  return copy;
}

export function splitClip(project, id, time) {
  const index = list(project.clips).findIndex(clip => clip.id === id);
  const clip = project.clips[index];
  if (!clip || !Number.isFinite(time)) return null;
  const cut = ms(time - clip.start);
  const rightDuration = ms(clip.duration - cut);
  if (cut < .001 || rightDuration < .001) return null;

  const rate = number(clip.rate, 1);
  const left = { ...clone(clip), duration: cut, fadeOut: 0 };
  const right = { ...withoutRadioLink(clip), id: uid(), start: ms(clip.start + cut), duration: rightDuration, fadeIn: 0 };
  if (clip.reverse) left.in = ms(clip.in + rightDuration * rate);
  else right.in = ms(clip.in + cut * rate);

  const keys = list(clip.keyframes);
  if (keys.length) {
    const atCut = keyframeValues(clip, cut);
    const properties = ANIMATED.filter(key => keys.some(frame => Number.isFinite(frame?.[key])));
    const boundary = Object.fromEntries(properties.map(key => [key, atCut[key]]));
    const existingBoundary = keys.find(frame => frame.time === cut);
    left.keyframes = keys.filter(frame => frame.time < cut).map(clone);
    if (properties.length || existingBoundary) left.keyframes.push({ ...existingBoundary, ...boundary, time: cut });
    Object.assign(right, boundary);
    right.keyframes = keys.filter(frame => frame.time > cut).map(frame => ({ ...clone(frame), time: ms(frame.time - cut) }));
    if (existingBoundary) right.keyframes.unshift({ ...existingBoundary, ...boundary, time: 0 });
  }
  project.clips.splice(index, 1, left, right);
  return { left, right };
}

export function copyTracks(source, target, kinds = KINDS) {
  const included = new Set(typeof kinds === 'string' ? [kinds] : kinds);
  const result = normalizeProject(target);
  const trackIds = new Map();
  for (const track of list(source?.tracks)) {
    if (!included.has(track.kind)) continue;
    const id = uid();
    trackIds.set(track.id, id);
    result.tracks.push({ ...withoutRadioLink(track), id });
  }
  const added = list(source?.clips).filter(clip => trackIds.has(clip.trackId)).map(clip => ({
    ...withoutRadioLink(clip), id: uid(), trackId: trackIds.get(clip.trackId),
  }));
  result.clips.push(...added);
  includeMedia(result, added.map(clip => clip.assetId));
  return result;
}
