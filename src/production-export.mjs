import {
  descriptHome,
  downloadBlob,
  formatCueCsv,
  formatDescriptBrief,
  validateDescriptUrl,
} from './handoff.mjs';

const pictureSizes = {
  '540': { width: 854, height: 480 },
  '720': { width: 1280, height: 720 },
  '1080': { width: 1920, height: 1080 },
};
const modes = [
  ['video', 'Video'],
  ['wav', 'WAV mix or track'],
  ['project', 'Project JSON'],
  ['cues', 'Cue sheet CSV'],
  ['pitch', 'Pitch analysis JSON'],
  ['descript', 'Descript handoff'],
];

function safeBase(value) {
  const base = String(value || '').trim().replace(/[\s\S]/g, c => c.charCodeAt(0) < 32 ? '-' : c).replace(/[<>:"/\\|?*]/g, '-')
    .slice(0, 110).replace(/[. ]+$/, '') || 'VTX export';
  return /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(base) ? '_' + base : base;
}

function fileName(value, suffix) {
  const base = safeBase(value);
  const extension = suffix.slice(suffix.lastIndexOf('.'));
  if (base.toLowerCase().endsWith(extension)) return base;
  const name = ['.mp4', '.webm'].includes(extension) ? base.replace(/\.(mp4|webm)$/i, '') : base;
  return name + suffix;
}

function saveText(value, name, type) {
  downloadBlob(new Blob([value], { type }), name);
}

function saveJson(value, name) {
  saveText(JSON.stringify(value, null, 2) + '\n', name, 'application/json');
}

function keepDialogOpen(body) {
  const modal = body.closest('dialog');
  const dismiss = modal?.querySelector('button.close');
  const previous = dismiss?.disabled;
  const preventClosing = (event) => event.preventDefault();
  if (dismiss) dismiss.disabled = true;
  modal?.addEventListener('cancel', preventClosing);
  return () => {
    modal?.removeEventListener('cancel', preventClosing);
    if (dismiss) dismiss.disabled = previous;
  };
}

export function openProductionExport({
  ui, project, trackId, engine, assets, dialog, close,
  setBusy = () => {}, onProjectUpdate, pitchResult,
}) {
  const { el, button, select, field, row } = ui;
  const lookup = assets instanceof Map ? assets : new Map((assets ?? []).map(asset => [asset.id, asset]));
  const tracks = project.tracks ?? [];
  const trackById = new Map(tracks.map(track => [track.id, track]));
  const usable = (project.clips ?? []).filter(clip => clip.duration > 0 && trackById.has(clip.trackId));
  const picture = usable.some(clip => {
    const kind = lookup.get(clip.assetId)?.kind;
    return trackById.get(clip.trackId).kind === 'video' && (!kind || kind === 'video' || kind === 'image');
  });
  const soundTracks = new Set(usable.flatMap(clip => {
    const asset = lookup.get(clip.assetId);
    const kind = asset?.kind ?? trackById.get(clip.trackId).kind;
    return asset?.hasAudio !== false && (kind === 'audio' || kind === 'video') ? [clip.trackId] : [];
  }));
  const stemTracks = tracks.filter(track => soundTracks.has(track.id));
  const hasPitch = Array.isArray(pitchResult?.frames) && Array.isArray(pitchResult?.notes);
  let initialOutput = 'project';
  if (picture) initialOutput = 'video';
  else if (stemTracks.length) initialOutput = 'wav';
  const output = select(modes.filter(([key]) => key !== 'pitch' || hasPitch), initialOutput);
  const resolution = select([['540', '480p proxy · 854×480'], ['720', 'HD · 1280×720'], ['1080', 'Full HD · 1920×1080']], '720');
  const frameRate = select([['24', '24 fps'], ['25', '25 fps'], ['30', '30 fps'], ['60', '60 fps']], '30');
  const format = select([['auto', 'Auto · MP4 preferred'], ['mp4', 'MP4'], ['webm', 'WebM']], 'auto');
  const channel = select([['', 'Full stereo mix'], ...stemTracks.map(track => [track.id,
    track.kind === 'video' ? track.name + ' · Source audio' : track.name])], soundTracks.has(trackId) ? trackId : '');
  const filename = Object.assign(el('input'), { type: 'text', value: safeBase(project.name), maxLength: 120 });
  const descriptUrl = Object.assign(el('input'), {
    type: 'url',
    value: project.descriptUrl || '',
    placeholder: 'https://web.descript.com/…',
    maxLength: 500,
  });
  const wrapper = el('div', 'dialog-body');
  const status = el('p');
  status.setAttribute('role', 'status');
  let running = false;

  function report(message = '') {
    status.textContent = message;
    status.hidden = !message;
  }

  function requestedLink() {
    const input = descriptUrl.value.trim();
    const valid = validateDescriptUrl(input);
    if (input && !valid) throw new Error('Paste a Descript project or share link.');
    return valid || '';
  }

  function descriptFields() {
    const open = Object.assign(el('a', null, 'Open Descript ↗'), {
      href: validateDescriptUrl(descriptUrl.value) || descriptHome,
      target: '_blank',
      rel: 'noopener noreferrer',
    });
    const fallback = el('div', 'dialog-body');
    descriptUrl.oninput = () => {
      open.href = validateDescriptUrl(descriptUrl.value) || descriptHome;
      fallback.replaceChildren();
      report();
    };
    const save = button('Save project link', async () => {
      try {
        const url = requestedLink();
        save.disabled = true;
        const updated = await onProjectUpdate({ descriptUrl: url });
        if (updated === false) throw new Error('The project link could not be saved.');
        if (output.value === 'descript') report(url ? 'Descript link added to the project.' : 'Descript link cleared from the project.');
      } catch (error) {
        if (output.value === 'descript') report(error.message);
      } finally {
        save.disabled = false;
      }
    });
    save.disabled = typeof onProjectUpdate !== 'function';
    const copy = button('Copy brief', async () => {
      let brief;
      try {
        brief = formatDescriptBrief({ ...project, descriptUrl: requestedLink() }, lookup);
      } catch (error) {
        report(error.message);
        return;
      }
      try {
        await navigator.clipboard.writeText(brief);
        if (output.value !== 'descript') return;
        fallback.replaceChildren();
        report('Brief copied.');
      } catch {
        if (output.value !== 'descript') return;
        const text = Object.assign(el('textarea'), { value: brief, readOnly: true, rows: 6 });
        fallback.replaceChildren(field('Editing brief', text),
          row(button('Download brief', () => saveText(brief, fileName(filename.value, '-descript.txt'), 'text/plain;charset=utf-8'))));
        text.focus();
        text.select();
        report('Clipboard access was blocked. Copy the selected brief or download it.');
      }
    }, { primary: true });
    return [field('Descript project link', descriptUrl), row(copy, save, open), status, fallback];
  }

  function fileFields(key) {
    const fields = [];
    if (key === 'video') {
      fields.push(field('Format', format), field('Resolution', resolution), field('Frame rate', frameRate));
    } else if (key === 'wav') {
      fields.push(field('Audio source', channel));
    }
    fields.push(field('Filename', filename));
    return fields;
  }

  function showOptions(message = '') {
    const key = output.value;
    if (key === 'descript') {
      wrapper.replaceChildren(...descriptFields());
      report(message);
      return;
    }
    const media = key === 'video' || key === 'wav';
    const primary = button(media ? 'Render' : 'Download', () => {
      if (media) void renderMedia(key);
      else exportFile(key);
    }, { primary: true });
    let unavailable = '';
    if (key === 'video' && !picture) unavailable = 'Add a picture clip to render video.';
    else if (key === 'wav' && !stemTracks.length) unavailable = 'Add an audio clip or a video with source sound.';
    primary.disabled = !!unavailable;
    wrapper.replaceChildren(...fileFields(key), status, row(primary, button('Close', close)));
    report(message || unavailable);
  }

  function exportFile(key) {
    try {
      if (key === 'project') saveJson({ format: 'vtx-studio', version: 1, project }, fileName(filename.value, '.vtx.json'));
      if (key === 'cues') saveText(formatCueCsv(project, lookup), fileName(filename.value, '-cues.csv'), 'text/csv;charset=utf-8');
      if (key === 'pitch' && hasPitch) saveJson(pitchResult, fileName(filename.value, '-pitch.json'));
    } catch (error) {
      report(error.message || 'The export could not be prepared.');
    }
  }

  async function renderMedia(key) {
    if (running) return;
    running = true;
    output.disabled = true;
    const unlock = keepDialogOpen(wrapper);
    const options = key === 'video'
      ? { ...pictureSizes[resolution.value], fps: Number(frameRate.value), format: format.value }
      : { trackId: channel.value || undefined };
    const requestedName = filename.value;
    try {
      setBusy(true);
      wrapper.replaceChildren(status);
      report(key === 'video' ? 'Rendering video in real time. Keep this window visible.' : 'Rendering 48 kHz stereo WAV.');
      const blob = key === 'video' ? await engine.exportVideo(options) : await engine.exportWave(options);
      if (!blob?.size) throw new Error('The renderer did not produce a file.');
      let suffix = '.webm';
      if (key === 'wav') suffix = '.wav';
      else if (blob.type.startsWith('video/mp4') || !blob.type && options.format === 'mp4') suffix = '.mp4';
      const stem = key === 'wav' && requestedName === safeBase(project.name) ? trackById.get(options.trackId) : null;
      const name = fileName(stem ? requestedName + ' - ' + stem.name : requestedName, suffix);
      const download = button('Download file', () => downloadBlob(blob, name), { primary: true });
      wrapper.replaceChildren(status, row(download, button('Back to options', () => showOptions()), button('Close', close)));
      report(name + ' is ready.');
      download.focus();
    } catch (error) {
      showOptions(error?.message || 'The render could not finish.');
    } finally {
      running = false;
      output.disabled = false;
      unlock();
      setBusy(false);
    }
  }

  output.addEventListener('change', () => showOptions());
  showOptions();
  dialog('Export', field('Output', output), wrapper);
}
