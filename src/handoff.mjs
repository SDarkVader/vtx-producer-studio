export const descriptHome = 'https://web.descript.com/';

export function validateDescriptUrl(input) {
  if (!input || typeof input !== 'string') return null;
  let url;
  try {
    url = new URL(input.trim());
  } catch {
    return null;
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.port) return null;
  const path = url.pathname.replace(/\/$/, '');
  const uuid = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}';
  const projectPath = new RegExp('^/(?:project/)?' + uuid + '(?:/[a-z0-9_-]{1,64})?$', 'i');
  if (url.hostname === 'web.descript.com' && projectPath.test(path)) return url.href;
  if (['share.descript.com', 'www.descript.com', 'descript.com'].includes(url.hostname)
      && /^\/view\/[\w-]{3,128}\/?$/i.test(url.pathname)) return url.href;
  return null;
}

function seconds(value) {
  const numeric = Number(value);
  return Number.isFinite(numeric) ? Math.round(Math.max(0, numeric) * 1000) / 1000 : 0;
}

function timecode(value) {
  const ms = Math.round(seconds(value) * 1000);
  const parts = [
    Math.floor(ms / 3600000),
    Math.floor(ms / 60000) % 60,
    Math.floor(ms / 1000) % 60,
  ];
  return parts.map((part) => String(part).padStart(2, '0')).join(':') + '.' + String(ms % 1000).padStart(3, '0');
}

function makeCueList(project, assets) {
  const library = assets instanceof Map ? assets : new Map((assets ?? []).map((asset) => [asset.id, asset]));
  const tracks = new Map((project.tracks ?? []).map((track) => [track.id, track]));
  const clips = (project.clips ?? []).map((clip) => {
    const asset = library.get(clip.assetId);
    const start = seconds(clip.start);
    const sourceIn = seconds(clip.in);
    const duration = seconds(clip.duration);
    return {
      type: 'Clip', title: clip.label || clip.name || asset?.name || 'Media clip',
      start, end: seconds(start + duration), duration, sourceIn, sourceOut: seconds(sourceIn + duration),
      track: tracks.get(clip.trackId), asset, clip,
    };
  });
  const markers = (project.markers ?? []).map((marker) => ({
    type: 'Cue', title: marker.label || 'Cue', start: seconds(marker.time), note: marker.notes ?? marker.note,
  }));
  return [...markers, ...clips].sort((a, b) => a.start - b.start);
}

function driveSource(asset) {
  if (!asset) return '';
  for (const candidate of [asset.driveUrl, asset.webViewLink, asset.sourceUrl, asset.url]) {
    if (typeof candidate !== 'string') continue;
    try {
      const url = new URL(candidate);
      if (url.protocol === 'https:' && url.hostname === 'drive.google.com'
          && !url.username && !url.password && !url.port && /^\/file\/d\/[\w-]+(?:\/|$)/.test(url.pathname)) {
        return url.href;
      }
    } catch {
      // Local library paths cannot be opened by Descript.
    }
  }
  const id = asset.driveId ?? (asset.source === 'drive' || asset.group === 'bearing' ? asset.id : null);
  return typeof id === 'string' && /^[\w-]{15,150}$/.test(id)
    ? 'https://drive.google.com/file/d/' + id + '/view'
    : '';
}

function csvCell(value) {
  if (value == null) return '';
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '';
  let cell = String(value);
  if (/^[\s\uFEFF]*[=+\-@]/.test(cell) || /^[\t\r\n]/.test(cell)) cell = "'" + cell;
  return /[",\r\n]/.test(cell) ? '"' + cell.replaceAll('"', '""') + '"' : cell;
}

export function formatCueCsv(project, assets) {
  const rows = [[
    'Type', 'Start timecode', 'End timecode', 'Start seconds', 'End seconds', 'Duration seconds',
    'Track', 'Label', 'Asset', 'Source in seconds', 'Source out seconds', 'Fade in seconds',
    'Fade out seconds', 'Cinematic look', 'Foley effect', 'Effect intensity', 'Source link', 'Notes',
  ]];
  for (const cue of makeCueList(project, assets)) {
    const { start, end, duration, track, title, asset, sourceIn, sourceOut, clip, note } = cue;
    rows.push([
      cue.type, timecode(start), end == null ? '' : timecode(end), start, end, duration,
      track?.name, title, asset?.name, sourceIn, sourceOut, clip?.fadeIn,
      clip?.fadeOut, clip?.look, clip?.effect, clip?.intensity, driveSource(asset), note ?? clip?.notes,
    ]);
  }
  return '\uFEFF' + rows.map((row) => row.map(csvCell).join(',')).join('\r\n') + '\r\n';
}

const oneLine = (value) => String(value ?? '').replace(/\s+/g, ' ').trim();

function describeTimelineClip(cue) {
  const effects = [cue.clip.look, cue.clip.effect].filter((value) => value && value !== 'original' && value !== 'dry');
  const source = timecode(cue.sourceIn) + '–' + timecode(cue.sourceOut);
  let line = '- ' + timecode(cue.start) + '–' + timecode(cue.end) + ' | '
    + oneLine(cue.track?.name || 'Track') + ' | ' + oneLine(cue.title) + ' | Source ' + source;
  if (effects.length) line += ' | VTX effects ' + effects.join(', ');
  if (cue.track?.muted) line += ' | Muted in VTX';
  return line;
}

function appendBriefSources(dossier, clips) {
  const sources = new Map(clips.filter((cue) => cue.asset).map((cue) => [cue.asset.id, cue.asset]));
  if (!sources.size) return;
  dossier.push('', 'Source media');
  for (const asset of sources.values()) {
    const source = driveSource(asset);
    dossier.push('- ' + oneLine(asset.name || 'Media') + (source ? ' — ' + source : ' — stored in VTX Studio'));
  }
  dossier.push('', 'If a Drive link is private, import that source through the Google Drive picker in Descript for Web. For media stored in VTX, use a film or WAV export from Studio.');
}

export function formatDescriptBrief(project, assets) {
  const title = oneLine(project.name) || 'Untitled production';
  const cues = makeCueList(project, assets);
  const dossier = ['VTX Producer editing brief', title];
  const open = validateDescriptUrl(project.descriptUrl ?? project.descriptProjectUrl);
  if (open) dossier.push('Descript project: ' + open);
  dossier.push(
    '',
    'Use this brief with the connected Descript app. Use the listed timings as editing references. Keep the project private and wait for my instructions before publishing.',
  );
  const notes = String(project.notes ?? '').trim();
  if (notes) dossier.push('', 'Project notes', notes);

  if (cues.some((cue) => cue.type === 'Cue')) {
    dossier.push('', 'Cues');
    for (const cue of cues.filter((entry) => entry.type === 'Cue')) {
      const note = oneLine(cue.note);
      dossier.push('- ' + timecode(cue.start) + ' ' + oneLine(cue.title) + (note ? ' — ' + note : ''));
    }
  }
  const clips = cues.filter((cue) => cue.type === 'Clip');
  if (clips.length) {
    dossier.push('', 'Timeline');
    for (const cue of clips) dossier.push(describeTimelineClip(cue));
    appendBriefSources(dossier, clips);
  }
  return dossier.join('\n');
}

export function downloadBlob(blob, filename) {
  const link = document.createElement('a');
  const url = URL.createObjectURL(blob);
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
