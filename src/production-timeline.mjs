import { sequenceEnd } from './production-state.mjs';
import { drawWaveform } from './waveforms.mjs';

const MEDIA_DRAG = 'text/vtx-source';
const FRAME = 1 / 30;
const ms = value => Math.round(value * 1000) / 1000;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const positive = value => Number.isFinite(value) && value > 0 ? value : 0;

function clock(value, digits = 3) {
  const millis = Math.max(0, Math.round(value * 1000));
  const minutes = String(Math.floor(millis / 60000)).padStart(2, '0');
  const seconds = String(Math.floor(millis / 1000) % 60).padStart(2, '0');
  return `${minutes}:${seconds}${digits ? '.' + String(millis % 1000).padStart(3, '0').slice(0, digits) : ''}`;
}

function tickStep(scale, zoom) {
  const wanted = scale / clamp(8 * zoom, 8, 160);
  const multiplier = 10 ** Math.floor(Math.log10(wanted));
  return ([1, 2, 5, 10].find(step => step * multiplier >= wanted) ?? 10) * multiplier;
}

function position(node, start, scale, duration) {
  node.style.setProperty('--x', `${start / scale * 100}%`);
  if (duration != null) node.style.setProperty('--w', `${duration / scale * 100}%`);
}

function nearestTime(time, points, tolerance) {
  let nearest = time;
  let distance = tolerance;
  for (const point of points) {
    const delta = Math.abs(point - time);
    if (delta <= distance) { nearest = point; distance = delta; }
  }
  return distance < tolerance ? nearest : null;
}

function snapTime(value, points, width, scale, enabled, duration = 0) {
  const time = Math.max(0, value);
  if (!enabled) return ms(time);
  const tolerance = clamp(8 * scale / Math.max(width, 1), .025, .35);
  const start = nearestTime(time, points, tolerance);
  const end = duration ? nearestTime(time + duration, points, tolerance) : null;
  const atEnd = end == null ? null : end - duration;
  if (atEnd != null && atEnd >= 0 && (start == null || Math.abs(atEnd - time) < Math.abs(start - time))) return ms(atEnd);
  return ms(start ?? Math.round(time / FRAME) * FRAME);
}

function absoluteTime(event, rect, scale) {
  if (!rect.width) return 0;
  return clamp((event.clientX - rect.left) / rect.width * scale, 0, scale);
}

function dragPointer(element, initial, onMove, onFinish, onCancel = () => {}) {
  if (initial.isPrimary === false || initial.button !== 0) return;
  initial.preventDefault();
  const controller = new AbortController();
  const owner = element.ownerDocument;
  const { pointerId } = initial;
  const signal = controller.signal;
  const cleanup = () => {
    controller.abort();
    if (element.hasPointerCapture?.(pointerId)) element.releasePointerCapture(pointerId);
  };
  owner.addEventListener('pointermove', event => {
    if (event.pointerId === pointerId) onMove(event);
  }, { signal });
  owner.addEventListener('pointerup', event => {
    if (event.pointerId !== pointerId) return;
    cleanup();
    onFinish(event);
  }, { signal });
  owner.addEventListener('pointercancel', event => {
    if (event.pointerId !== pointerId) return;
    cleanup();
    onCancel();
  }, { signal });
  owner.defaultView?.addEventListener('blur', () => { cleanup(); onCancel(); }, { signal });
  try { element.setPointerCapture(pointerId); }
  catch { /* Document listeners keep handling the gesture if native capture is unavailable. */ }
}

function createRuler(ui, scale, step, markers, onSeek, onCue) {
  const ruler = ui.el('div', 'ruler');
  const lane = ui.el('div', 'ruler-lane');
  let digits = 0;
  if (step < 1) digits = step < .1 ? 2 : 1;
  for (let tick = 0; tick * step < scale; tick += 1) {
    const value = ms(tick * step);
    const label = ui.el('span', 'tick', clock(value, digits));
    position(label, value, scale);
    lane.append(label);
  }
  for (const cue of markers) {
    const name = `${clock(cue.time)} · ${cue.label}`;
    const button = ui.button('◆', () => onCue ? onCue(cue) : onSeek?.(cue.time), { title: name });
    button.classList.add('cue');
    position(button, cue.time, scale);
    lane.append(button);
  }
  lane.addEventListener('pointerdown', event => {
    if (event.button !== 0 || event.isPrimary === false || event.target.closest('button')) return;
    const initial = lane.getBoundingClientRect();
    let last;
    const scrub = pointer => {
      const rect = lane.isConnected ? lane.getBoundingClientRect() : initial;
      const at = ms(absoluteTime(pointer, rect, scale));
      if (at !== last) { last = at; onSeek?.(at); }
    };
    dragPointer(lane, event, scrub, scrub);
    scrub(event);
  });
  ruler.append(ui.el('div', 'track-title', 'Tracks'), lane);
  return { ruler, lane };
}

function trimRange(clip, edge, rawTime, sourceLength) {
  const rate = positive(clip.rate) || 1;
  const duration = positive(clip.duration);
  const minimum = Math.min(FRAME, duration);
  const high = clip.in + duration * rate;
  if (edge === 'left') {
    const before = Math.max(0, clip.reverse ? sourceLength - high : clip.in) / rate;
    const start = clamp(rawTime, Math.max(0, clip.start - before), clip.start + duration - minimum);
    const delta = start - clip.start;
    return { start: ms(start), in: clip.reverse ? clip.in : ms(Math.max(0, clip.in + delta * rate)), duration: ms(duration - delta) };
  }
  const maximum = (clip.reverse ? high : Math.max(0, sourceLength - clip.in)) / rate;
  const length = clamp(rawTime - clip.start, minimum, Math.max(duration, maximum));
  return { start: clip.start, in: clip.reverse ? ms(Math.max(0, clip.in + (duration - length) * rate)) : clip.in, duration: ms(length) };
}

function dragClip({ event, node, lane, clip, asset, scale, points, snap, lanes, onSelectClip, onEditClip }) {
  if (event.isPrimary === false || event.button !== 0) return;
  const edge = event.target.closest('.edge');
  let trimming = null;
  if (edge) trimming = edge.classList.contains('right') ? 'right' : 'left';
  const bounds = lane.getBoundingClientRect();
  if (!bounds.width) return;
  let kind = lane.dataset.kind;
  if (asset) kind = asset.kind === 'audio' ? 'audio' : 'video';
  const length = kind === 'video' && asset?.kind === 'image' ? Infinity : positive(asset?.duration) || Infinity;
  const excludeSelf = points.filter(point => point.clip !== clip.id).map(point => point.time);
  const wasSelected = node.dataset.selected;
  const style = node.style;
  let proposal = { start: clip.start, in: clip.in, duration: clip.duration, trackId: clip.trackId };
  let target = null;
  let moved = false;

  function chooseLane(pointer) {
    const row = node.ownerDocument.elementFromPoint?.(pointer.clientX, pointer.clientY)?.closest('.track-row');
    const candidate = lanes.get(row?.dataset.track);
    return candidate?.dataset.kind === kind ? candidate : null;
  }

  function setTarget(next) {
    if (target === next) return;
    target?.classList.remove('target');
    target = next;
    if (target && target !== lane) target.classList.add('target');
  }

  function preview(pointer) {
    const px = pointer.clientX - event.clientX;
    const py = pointer.clientY - event.clientY;
    if (!moved && Math.hypot(px, py) < 3) return;
    moved = true;
    const pointerSnap = snap && !pointer.altKey;
    const scroll = lane.isConnected ? bounds.left - lane.getBoundingClientRect().left : 0;
    const delta = (px + scroll) * scale / bounds.width;
    if (trimming) {
      const boundary = trimming === 'left' ? clip.start : clip.start + clip.duration;
      const next = snapTime(boundary + delta, excludeSelf, bounds.width, scale, pointerSnap);
      proposal = { ...trimRange(clip, trimming, next, length), trackId: clip.trackId };
    } else {
      style.pointerEvents = 'none';
      setTarget(chooseLane(pointer));
      style.transform = target ? `translateY(${target.getBoundingClientRect().top - lane.getBoundingClientRect().top}px)` : '';
      proposal.start = snapTime(clip.start + delta, excludeSelf, bounds.width, scale, pointerSnap, clip.duration);
      proposal.trackId = target?.dataset.track ?? clip.trackId;
    }
    position(node, proposal.start, scale, proposal.duration);
  }

  function reset() {
    setTarget(null);
    style.transform = '';
    style.pointerEvents = '';
    node.dataset.selected = wasSelected;
    position(node, clip.start, scale, clip.duration);
  }

  node.dataset.selected = 'true';
  node.focus({ preventScroll: true });
  dragPointer(node, event, preview, pointer => {
    preview(pointer);
    reset();
    onSelectClip?.(clip.id);
    if (moved && Object.keys(proposal).some(key => proposal[key] !== clip[key])) onEditClip?.(clip.id, proposal);
  }, reset);
}

function trackTitle({track, clips, assets, ui, onSelectTrack, onTrackControls}) {
  const title = ui.el('div', 'track-title');
  const icon=ui.button((track.kind==='video'?'V':'A')+' ▾',event=>onTrackControls?.(track.id,event.currentTarget),{title:`Mixer controls for ${track.name}`});
  icon.className='track-icon';
  icon.setAttribute('aria-controls','track-menu');
  let isolation = '';
  if (track.audioSolo || track.solo) isolation = 'solo';
  else if (track.audioMuted || track.muted) isolation = 'mute';
  icon.dataset.isolate = isolation;
  const label=ui.button(track.name,()=>onSelectTrack?.(track.id),{title:`Select ${track.name}`});
  label.className='track-label';
  const names=[...new Set(clips.map(clip=>assets?.get(clip.assetId)?.name || clip.sourceName).filter(Boolean))];
  if (names.length) {
    const source=ui.el('small','track-source',names[0]+(names.length>1?' +'+(names.length-1):''));
    source.title=names.join('\n');
    label.append(source);
  }
  title.append(icon,label);
  return title;
}

function timelineClip({clip, track, asset, selectedClip, ui, lane, scale, points, snap, lanes, onSelectClip, onEditClip, onSeek}) {
  const label = asset?.name || clip.sourceName || 'Media unavailable';
  const node = ui.el('div', 'clip');
  node.tabIndex = 0;
  node.setAttribute('role', 'button');
  node.setAttribute('aria-label', `${label}, ${clock(clip.start)}, length ${clock(clip.duration)}`);
  node.setAttribute('aria-pressed', String(clip.id === selectedClip));
  node.dataset.clip = clip.id;
  node.dataset.kind = asset?.kind || track.kind;
  node.dataset.selected = String(clip.id === selectedClip);
  node.dataset.muted = String(Boolean(clip.muted || track.muted));
  node.title = `${label} · ${clock(clip.duration)}`;
  position(node, clip.start, scale, clip.duration);
  if (asset?.kind === 'audio' && (asset.proxyUrl || asset.url)) {
    const canvas = ui.el('canvas', 'waveform');
    canvas.setAttribute('aria-hidden', 'true');
    if (clip.reverse) canvas.style.transform = 'scaleX(-1)';
    node.append(canvas);
    requestAnimationFrame(() => {
      if (canvas.isConnected) drawWaveform(canvas, { ...asset, url: asset.proxyUrl || asset.url }, {
        in: clip.in, duration: clip.duration * (positive(clip.rate) || 1),
      });
    });
  }
  node.append(ui.el('span', 'edge'), ui.el('strong', '', label), ui.el('span', 'edge right'));
  for (const key of clip.keyframes ?? []) {
    if (key.time < 0 || key.time > clip.duration || !clip.duration) continue;
    const diamond = ui.el('span', 'clip-key', '◆');
    diamond.style.left = `${key.time / clip.duration * 100}%`;
    diamond.setAttribute('aria-hidden', 'true');
    node.append(diamond);
  }
  node.addEventListener('pointerdown', event => dragClip({ event, node, lane, clip, asset, scale, points, snap, lanes, onSelectClip, onEditClip }));
  node.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();event.stopPropagation();onSelectClip?.(clip.id);
  });
  node.addEventListener('dblclick', () => onSeek?.(clip.start));
  return node;
}

export function drawTimeline({ project, assets, selectedTrack, selectedClip, time = 0, zoom = 1, snap = true,
  ui, onSeek, onSelectTrack, onSelectClip, onPlace, onDropFiles, onEditClip, onCue, onTrackControls }) {
  const magnification = Math.max(1, Number(zoom) || 1);
  const scale = Math.max(15, Math.ceil((Math.max(sequenceEnd(project), positive(time)) + 1) / 5) * 5);
  const step = tickStep(scale, magnification);
  const markers = project.markers ?? [];
  const tracks = project.tracks ?? [];
  const clips = project.clips ?? [];
  const lanes = new Map();
  const byTrack = new Map(tracks.map(track => [track.id, []]));
  const points = [{ time: 0 }, { time: positive(time) }, ...markers.map(cue => ({ time: cue.time }))];
  for (const clip of clips) {
    byTrack.get(clip.trackId)?.push(clip);
    points.push({ time: clip.start, clip: clip.id }, { time: clip.start + clip.duration, clip: clip.id });
  }

  const content = ui.el('div', 'timeline-content');
  content.style.position = 'relative';
  content.style.minWidth = `${Math.round(magnification * 100)}%`;
  content.style.setProperty('--tick', `${step / scale * 100}%`);
  const ruler = createRuler(ui, scale, step, markers, onSeek, onCue);
  content.append(ruler.ruler);

  for (const track of tracks) {
    const row = ui.el('div', 'track-row');
    row.dataset.track = track.id;
    row.dataset.selected = String(track.id === selectedTrack);
    const title = trackTitle({track, clips:byTrack.get(track.id), assets, ui, onSelectTrack, onTrackControls});
    const lane = ui.el('div', 'lane');
    lane.dataset.track = track.id;
    lane.dataset.kind = track.kind;
    lanes.set(track.id, lane);
    lane.addEventListener('pointerdown', event => {
      if (event.button !== 0 || event.target !== lane) return;
      const at = ms(absoluteTime(event, lane.getBoundingClientRect(), scale));
      onSelectTrack?.(track.id);
      onSeek?.(at);
    });

    for (const clip of byTrack.get(track.id)) lane.append(timelineClip({clip, track, asset:assets?.get(clip.assetId), selectedClip,
      ui, lane, scale, points, snap, lanes, onSelectClip, onEditClip, onSeek}));
    row.append(title, lane);
    content.append(row);
  }

  if (!tracks.length) content.append(ui.el('div', 'timeline-empty', 'Drag a source from the Media Bin, or add a track.'));
  let dragLane = null;
  function highlight(lane) {
    if (lane === dragLane) return;
    dragLane?.classList.remove('target');
    dragLane = lane;
    dragLane?.classList.add('target');
  }
  content.addEventListener('dragover', event => {
    const types = Array.from(event.dataTransfer?.types ?? []);
    if (!types.includes('Files') && !types.includes(MEDIA_DRAG)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    highlight(types.includes('Files') ? null : event.target.closest('.lane'));
  });
  content.addEventListener('dragleave', event => {
    if (!event.relatedTarget || !content.contains(event.relatedTarget)) highlight(null);
  });
  content.addEventListener('drop', event => {
    const transfer = event.dataTransfer;
    const files = [...(transfer?.files ?? [])];
    const assetId = transfer?.getData(MEDIA_DRAG);
    highlight(null);
    if (!files.length && !assetId) return;
    event.preventDefault();
    event.stopPropagation();
    if (files.length) { onDropFiles?.(files); return; }
    const lane = event.target.closest('.lane');
    const bounds = (lane ?? ruler.lane).getBoundingClientRect();
    const at = snapTime(absoluteTime(event, bounds, scale), points.map(point => point.time), bounds.width, scale, snap && !event.altKey);
    onPlace?.(assetId, lane?.dataset.track ?? null, at);
  });

  const overlay = ui.el('div', 'cursor-zone');
  overlay.setAttribute('aria-hidden', 'true');
  const cursor = ui.el('div', 'cursor');
  position(cursor, clamp(positive(time), 0, scale), scale);
  overlay.append(cursor);
  content.append(overlay);
  return { content, scale, cursor };
}
