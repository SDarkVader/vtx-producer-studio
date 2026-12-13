const maxTime = 21600;
const unit = .001;
const ms = (value) => Math.round(value * 1000) / 1000;
const floorMs = (value) => Math.floor((value + 1e-9) * 1000) / 1000;
const numberOr = (value, fallback) => Number.isFinite(value) ? value : fallback;
const clamp = (value, minimum, maximum) => Math.max(minimum, Math.min(maximum, value));
const audioRoles = [
  ['', 'General'],
  ['dialogue', 'Dialogue'],
  ['music', 'Music'],
  ['foley', 'Foley'],
  ['ambience', 'Ambience'],
  ['effects', 'Sound effects'],
  ['voiceover', 'Voiceover'],
];
const pictureRoles = [
  ['', 'General'],
  ['picture', 'Picture'],
  ['broll', 'B-roll'],
  ['titles', 'Titles and graphics'],
  ['reference', 'Reference'],
];

function formatTime(seconds) {
  const total = Math.max(0, Math.round(seconds * 1000));
  return String(Math.floor(total / 60000)).padStart(2, '0') + ':'
    + String(Math.floor(total / 1000) % 60).padStart(2, '0') + '.'
    + String(total % 1000).padStart(3, '0');
}

function rememberGroup(ui, expanded, label, ...fields) {
  const details = ui.group(label, expanded?.has(label) ?? label === 'Timing', ...fields);
  details.addEventListener('toggle', () => {
    if (details.open) expanded?.add(label);
    else expanded?.delete(label);
  });
  return details;
}

function assetsActions(ui, asset, clip, { onPrepare, onPitch, onExtract }) {
  if (!asset || asset.source === 'drive' || !(asset.url || asset.proxyUrl || asset.audioUrl)) return null;
  const { kind } = asset;
  const buttons = [];
  if (kind === 'audio') {
    if (onPrepare) buttons.push(ui.button('Prepare audio', () => onPrepare(asset, clip)));
    if (onPitch) buttons.push(ui.button('Analyze pitch', () => onPitch(asset, clip)));
  }
  if (kind === 'video' && onExtract) {
    buttons.push(ui.button('Extract audio', () => onExtract(asset, clip)));
  }
  return buttons.length ? ui.row(...buttons) : null;
}

function drawAsset(ui, node, asset, actions) {
  node.append(ui.el('strong', 'selection', asset.name || 'Media'));
  let kind = 'Reference file';
  if (asset.kind === 'video') kind = 'Video';
  else if (asset.kind === 'audio') kind = 'Audio';
  else if (asset.kind === 'image') kind = 'Image';
  const details = [kind];
  if (Number.isFinite(asset.duration) && asset.duration > 0) details.push(formatTime(asset.duration));
  node.append(ui.el('small', 'muted', details.join(' · ')));
  const tools = assetsActions(ui, asset, null, actions);
  if (tools) node.append(tools);
}

function drawTrack(ui, node, { project, track, expanded, onTrack, onMoveTrack, onRemoveTrack }) {
  const tracks = project?.tracks ?? [];
  const index = tracks.findIndex((item) => item.id === track.id);
  const label = Object.assign(ui.el('input'), { type: 'text', value: track.name, maxLength: 100 });
  label.addEventListener('change', () => {
    const name = label.value.trim();
    if (name && name !== track.name) onTrack({ name });
    else label.value = track.name;
  });
  const roles = track.kind === 'audio' ? audioRoles : pictureRoles;
  const roleChoices = track.role && !roles.some(([id]) => id === track.role) ? [...roles, [track.role, track.role]] : roles;
  const trackFields = ui.el('div', 'controls');
  trackFields.append(
    ui.field('Track name', label),
    ui.choice('Role', roleChoices, track.role || '', (role) => onTrack({ role })),
  );
  node.append(ui.el('strong', 'selection', track.kind === 'video' ? 'Picture track' : 'Audio track'), trackFields);

  const processing = track.processing ?? {};
  const set = (field, value) => onTrack({ processing: { ...track.processing, [field]: value } });
  const processingFields = [
    ['High-pass (Hz)', 'highPass', 0, 0, 240, 5],
    ['Low EQ (dB)', 'low', 0, -18, 18, .5],
    ['Mid EQ (dB)', 'mids', 0, -18, 18, .5],
    ['High EQ (dB)', 'high', 0, -18, 18, .5],
    ['Threshold (dB)', 'threshold', -18, -60, 0, .5],
    ['Compression ratio', 'ratio', 1, 1, 12, .25],
  ];
  node.append(rememberGroup(ui, expanded, 'Audio processing', ...processingFields.map(([
    name, field, fallback, low, high, step,
  ]) => ui.number(name, clamp(numberOr(processing[field], fallback), low, high), low, high, step,
    (value) => set(field, value)))));

  const up = ui.button('Move up', () => onMoveTrack(-1));
  const down = ui.button('Move down', () => onMoveTrack(1));
  up.disabled = index <= 0 || tracks[index - 1].kind !== track.kind;
  down.disabled = index < 0 || tracks[index + 1]?.kind !== track.kind;
  node.append(ui.row(up, down, ui.button('Remove track', () => onRemoveTrack(track))));
}

function clipTiming(ui, clip, asset, onClip) {
  const sourceIn = Math.max(0, numberOr(clip.in, 0));
  const duration = Math.max(0, numberOr(clip.duration, 0));
  const rate = clamp(numberOr(clip.rate, 1), .25, 4);
  const still = asset?.kind === 'image';
  let limit = sourceIn + duration * rate;
  if (still) limit = maxTime;
  else if (asset?.duration > 0) limit = asset.duration;
  const minLength = Math.min(unit, duration || unit);
  const available = (offset, speed) => Math.min(maxTime, Math.max(0, (limit - offset) / speed));
  const boundedLength = (length, offset, speed) => {
    const bound = available(offset, speed);
    return Math.max(0, Math.min(floorMs(Math.min(length, bound)) || Math.min(length, bound), bound));
  };
  const trim = (length, scale = 1) => ({
    duration: length,
    fadeIn: Math.min(length, ms(numberOr(clip.fadeIn, 0) * scale)),
    fadeOut: Math.min(length, ms(numberOr(clip.fadeOut, 0) * scale)),
  });
  const fields = [
    ui.number('Timeline start (s)', clip.start, 0, maxTime, unit, (value) => onClip({ start: ms(value) })),
  ];
  if (!still) {
    const maximumIn = Math.min(maxTime, Math.max(0, floorMs(limit - minLength * rate)));
    fields.push(ui.number('Source in (s)', sourceIn, 0, maximumIn, unit, (value) => {
      const offset = ms(value);
      onClip({ in: offset, ...trim(boundedLength(duration, offset, rate)) });
    }));
  }
  const maxLength = still ? maxTime : Math.max(minLength, floorMs(available(sourceIn, rate)));
  fields.push(ui.number('Duration (s)', duration, minLength, maxLength, unit, (value) => {
    onClip(trim(still ? ms(value) : boundedLength(value, sourceIn, rate)));
  }));
  if (!still) {
    fields.push(ui.number('Playback speed', rate, .25, 4, .01, (value) => {
      const next = Math.round(value * 1000) / 1000;
      if (next === rate) return;
      const factor = rate / next;
      const patch = { rate: next, ...trim(boundedLength(duration * factor, sourceIn, next), factor) };
      if (Array.isArray(clip.keyframes)) {
        patch.keyframes = clip.keyframes.map((key) => ({ ...key, time: ms(key.time * factor) }));
      }
      onClip(patch);
    }));
  }
  fields.push(
    ui.number('Fade in (s)', numberOr(clip.fadeIn, 0), 0, duration, unit,
      (value) => onClip({ fadeIn: Math.min(duration, ms(value)) })),
    ui.number('Fade out (s)', numberOr(clip.fadeOut, 0), 0, duration, unit,
      (value) => onClip({ fadeOut: Math.min(duration, ms(value)) })),
  );
  return fields;
}

function drawClip(ui, node, input) {
  const { track, clip, asset, expanded, looks, effects, onClip, onKeyframe, onRemoveClip, onDuplicateClip } = input;
  const picture = track?.kind === 'video' || asset?.kind === 'video' || asset?.kind === 'image';
  const title = asset?.name || clip.sourceName || 'Media unavailable';
  const set = (key) => (value) => onClip({ [key]: value });
  node.append(ui.el('strong', 'selection', title), rememberGroup(ui, expanded, 'Timing', ...clipTiming(ui, clip, asset, onClip)));

  if (picture) {
    node.append(rememberGroup(ui, expanded, 'Picture',
      ui.choice('Cinematic look', looks, clip.look || 'original', set('look')),
      ui.number('Opacity', numberOr(clip.opacity, 1), 0, 1, .01, set('opacity')),
      ui.number('Scale', numberOr(clip.scale, 1), .25, 3, .01, set('scale')),
      ui.number('X position (%)', numberOr(clip.positionX, 0), -150, 150, .1, set('positionX')),
      ui.number('Y position (%)', numberOr(clip.positionY, 0), -150, 150, .1, set('positionY')),
      ui.check('Flip horizontally', clip.flip, set('flip')),
    ));
  }
  if (asset?.kind !== 'image') {
    const fields = [
      ui.choice('Foley effect', effects, clip.effect || 'dry', set('effect')),
      ui.number('Gain', numberOr(clip.gain, 1), 0, 4, .05, set('gain')),
      ui.number('Pan', numberOr(clip.pan, 0), -1, 1, .05, set('pan')),
      ui.number('Effect strength', numberOr(clip.intensity, .65), 0, 1, .05, set('intensity')),
      ui.check(picture?'Hide picture and sound':'Mute clip', clip.muted, set('muted')),
    ];
    if (asset?.kind === 'video') fields.push(ui.check('Mute source audio',clip.audioMuted,set('audioMuted')));
    if (asset?.kind === 'audio') fields.push(ui.check('Reverse audio', clip.reverse, set('reverse')));
    node.append(rememberGroup(ui, expanded, 'Sound', ...fields));
  }

  const add = ui.button('Add at playhead', () => onKeyframe(clip), { primary: true, title: 'Add or edit a keyframe at the playhead' });
  const keyframes = (clip.keyframes ?? []).filter((key) => Number.isFinite(key?.time) && key.time >= 0 && key.time <= clip.duration)
    .sort((first, second) => first.time - second.time);
  const keyed = keyframes.map((key) => ui.button(formatTime(key.time), () => onKeyframe(clip, key.time),
    { title: 'Edit keyframe at ' + formatTime(key.time) + ' in this clip' }));
  node.append(rememberGroup(ui, expanded, 'Keyframes', ui.row(add, ...keyed)));

  const tools = assetsActions(ui, asset, clip, input);
  if (tools) node.append(tools);
  node.append(ui.row(ui.button('Duplicate clip', () => onDuplicateClip(clip)),
    ui.button('Remove clip', () => onRemoveClip(clip))));
}

export function drawInspector(input) {
  const { ui, track, clip, asset, source } = input;
  const node = ui.el('div', 'inspector-content');
  if (clip) drawClip(ui, node, input);
  else if (source?.asset) drawAsset(ui, node, source.asset, input);
  else if (track) drawTrack(ui, node, input);
  else if (asset) drawAsset(ui, node, asset, input);
  else node.append(ui.el('p', 'muted', 'Select a clip, track or source to view its controls.'));
  return node;
}
