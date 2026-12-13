const visualPresets = {
  original: { label: 'Original' },
  'teal-orange': {
    label: 'Teal and Orange', filter: [1.03, 1.18, 1.22], vignette: 0.42,
    shadow: '#007e98', light: '#f59543',
  },
  'cold-steel': {
    label: 'Cold Steel', filter: [0.96, 1.17, 0.60], vignette: 0.30,
    shadow: '#304975', light: '#8eafdb',
  },
  'golden-hour': {
    label: 'Golden Hour', filter: [1.11, 1.06, 1.16], vignette: 0.20,
    shadow: '#8a4828', light: '#ffc673',
  },
  noir: {
    label: 'Film Noir', filter: [0.94, 1.44, 0], vignette: 0.75,
    tint: '#777777',
  },
  'bleach-bypass': {
    label: 'Bleach Bypass', filter: [1.01, 1.50, 0.43], vignette: 0.34,
    shadow: '#44515b', light: '#b9b29e',
  },
  'day-for-night': {
    label: 'Day for Night', filter: [0.48, 1.16, 0.72], vignette: 0.50,
    shadow: '#112953', light: '#7d9de4', darken: 0.24,
  },
  'anamorphic-matte': { label: 'Anamorphic Matte', bars: true },
};

const soundPresets = {
  dry: 'Dry',
  'foley-focus': 'Foley Focus',
  'dialogue-clean': 'Dialogue EQ',
  radio: 'Radio',
  'through-wall': 'Through the Wall',
  underwater: 'Underwater',
  room: 'Small Room',
  hall: 'Cinematic Hall',
  slapback: 'Slapback',
  echo: 'Wide Echo',
  'sub-impact': 'Sub Impact',
};

export const looks = Object.entries(visualPresets).map(([id, { label }]) => [id, label]);
export const effects = Object.entries(soundPresets);

const sampleRate = 48000;
const outputTypes = [
  'video/mp4;codecs=avc1.42001E,mp4a.40.2',
  'video/webm;codecs=vp9,opus',
  'video/webm;codecs=vp8,opus',
  'video/mp4',
  'video/webm',
];

const number = (value, fallback = 0) => value == null || value === '' || !Number.isFinite(Number(value))
  ? fallback
  : Number(value);
const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const mix = (value, target, strength) => value + (target - value) * strength;
const sourceKind = (asset) => asset?.kind ?? asset?.type?.split('/')[0];
const audioContextClass = () => globalThis.AudioContext ?? globalThis.webkitAudioContext;
const offlineContextClass = () => globalThis.OfflineAudioContext ?? globalThis.webkitOfflineAudioContext;

class VideoEncoderError extends Error {
  constructor(error) {
    super(error?.message || 'The native encoder did not produce a video.', { cause: error });
  }
}

function makeVideoTrack(surface, fps) {
  const modern = globalThis.VideoTrackGenerator;
  const legacy = globalThis.MediaStreamTrackGenerator;
  if (globalThis.VideoFrame && (modern || legacy)) {
    try {
      const generator = modern ? new modern() : new legacy({ kind: 'video' });
      const track = generator.track ?? generator;
      const writer = generator.writable.getWriter();
      const stream = new MediaStream([track]);
      let error = null;
      let sent = 0;
      return {
        stream,
        get error() { return error; },
        get sent() { return sent; },
        push() {
          if (!(writer.desiredSize > 0)) return;
          const frame = new VideoFrame(surface, {
            timestamp: Math.round(performance.now() * 1000),
            duration: Math.round(1000000 / fps),
          });
          writer.write(frame).then(() => { sent += 1; }, (cause) => {
            error = new VideoEncoderError(cause);
          }).finally(() => frame.close());
        },
        close() {
          writer.close().catch(() => {}).finally(() => writer.releaseLock());
        },
      };
    } catch {
      // Some embedded browsers expose the generator API without an implementation.
    }
  }

  let stream = surface.captureStream(0);
  let track = stream.getVideoTracks()[0];
  if (typeof track?.requestFrame !== 'function') {
    track?.stop();
    stream = surface.captureStream(fps);
    track = null;
  }
  let sent = 0;
  return {
    stream,
    get sent() { return sent; },
    beforeDraw() { track?.requestFrame(); },
    push() { sent += 1; },
    close() {},
  };
}
const keyframeLimits = {
  opacity: [1, 0, 1],
  scale: [1, 0.25, 3],
  positionX: [0, -150, 150],
  positionY: [0, -150, 150],
  gain: [1, 0, 4],
};

function baseValue(clip, property) {
  const [fallback, min, max] = keyframeLimits[property];
  return clamp(number(clip?.[property], fallback), min, max);
}

function keyframeChannels(clip) {
  const channels = {};
  const frames = Array.isArray(clip?.keyframes) ? clip.keyframes : [];
  for (const [property, [, min, max]] of Object.entries(keyframeLimits)) {
    const points = new Map([[0, baseValue(clip, property)]]);
    for (const frame of frames) {
      const time = number(frame?.time, -1);
      const value = number(frame?.[property], NaN);
      if (time >= 0 && Number.isFinite(value)) points.set(time, clamp(value, min, max));
    }
    channels[property] = [...points.entries()].sort(([a], [b]) => a - b);
  }
  return channels;
}

function channelValue(points, time) {
  let low = 0;
  let high = points.length - 1;
  if (time <= points[low][0]) return points[low][1];
  if (time >= points[high][0]) return points[high][1];
  while (high - low > 1) {
    const midpoint = (low + high) >>> 1;
    if (points[midpoint][0] <= time) low = midpoint;
    else high = midpoint;
  }
  const [[from, start], [until, end]] = [points[low], points[high]];
  return mix(start, end, (time - from) / (until - from));
}

function valuesAt(channels, elapsed) {
  return Object.fromEntries(Object.entries(channels).map(([property, points]) => [
    property,
    channelValue(points, elapsed),
  ]));
}

/** Evaluate each animated property at clip-relative time in seconds. */
export function keyframeValues(clip, elapsed) {
  return valuesAt(keyframeChannels(clip), Math.max(0, number(elapsed)));
}

function snapshot(project, assets, resolveUrl) {
  const library = assets instanceof Map ? assets : new Map((assets ?? []).map((asset) => [asset.id, asset]));
  const tracks = new Map((project?.tracks ?? []).map((track, index) => [
    track.id,
    {
      ...track,
      index,
      gain: clamp(number(track.gain, 1), 0, 4),
      pan: clamp(number(track.pan), -1, 1),
    },
  ]));
  const clips = (project?.clips ?? []).map((clip) => {
    const asset = library.get(clip.assetId);
    return {
      ...clip,
      asset,
      kind: sourceKind(asset),
      url: asset ? resolveUrl(asset) : null,
      track: tracks.get(clip.trackId),
      start: Math.max(0, number(clip.start)),
      in: Math.max(0, number(clip.in)),
      duration: Math.max(0, number(clip.duration)),
      rate: clamp(number(clip.rate ?? clip.playbackRate, 1), 0.25, 4),
      reverse: sourceKind(asset) === 'audio' && Boolean(clip.reverse ?? clip.rev),
      gain: baseValue(clip, 'gain'),
      pan: clamp(number(clip.pan), -1, 1),
      fadeIn: Math.max(0, number(clip.fadeIn)),
      fadeOut: Math.max(0, number(clip.fadeOut)),
      intensity: clamp(number(clip.intensity, 0.65), 0, 1),
      opacity: baseValue(clip, 'opacity'),
      scale: baseValue(clip, 'scale'),
      positionX: baseValue(clip, 'positionX'),
      positionY: baseValue(clip, 'positionY'),
      flip: Boolean(clip.flip),
      animation: Array.isArray(clip.keyframes) && clip.keyframes.length ? keyframeChannels(clip) : null,
    };
  }).filter((clip) => clip.duration > 0 && clip.track);
  const duration = Math.max(0, number(project?.duration), ...clips.map((clip) => clip.start + clip.duration));
  const solo = [...tracks.values()].some((track) => track.solo || track.audioSolo);
  const visualSolo = [...tracks.values()].some((track) => track.kind === 'video' && (track.solo || track.videoSolo));
  const picture = clips.filter((clip) =>
    !clip.muted && clip.track.kind === 'video' && !clip.track.muted && !clip.track.videoHidden &&
    (!visualSolo || clip.track.solo || clip.track.videoSolo)
    && ['video', 'image'].includes(clip.kind));
  const sound = clips.filter((clip) =>
    !clip.muted && !clip.audioMuted && !clip.track.muted && !clip.track.audioMuted &&
    (!solo || clip.track.solo || clip.track.audioSolo) && ['audio', 'video'].includes(clip.kind));
  return { clips, duration, picture, sound };
}

function envelope(clip, elapsed) {
  const fades = [clip.fadeIn, clip.fadeOut].map((value) => Math.min(value, clip.duration));
  const attack = fades[0] ? elapsed / fades[0] : 1;
  const release = fades[1] ? (clip.duration - elapsed) / fades[1] : 1;
  return clamp(Math.min(attack, release), 0, 1);
}

function setEnvelope(parameter, clip, from, until, when) {
  const attack = Math.min(clip.fadeIn, clip.duration);
  const release = Math.min(clip.fadeOut, clip.duration);
  const crossover = attack + release > clip.duration
    ? clip.duration * attack / (attack + release)
    : null;
  const points = crossover === null ? [attack, clip.duration - release] : [crossover];
  parameter.setValueAtTime(envelope(clip, from), when);
  for (const point of [...new Set([...points, until])].sort((a, b) => a - b)) {
    if (point > from && point <= until) {
      parameter.linearRampToValueAtTime(envelope(clip, point), when + point - from);
    }
  }
}

function setAutomation(parameter, points, from, until, when) {
  if (!points) return;
  parameter.setValueAtTime(channelValue(points, from), when);
  for (const [time, value] of points) {
    if (time > from && time < until) parameter.linearRampToValueAtTime(value, when + time - from);
  }
  parameter.linearRampToValueAtTime(channelValue(points, until), when + until - from);
}

function makeVideo() {
  const media = document.createElement('video');
  media.muted = true;
  media.playsInline = true;
  media.preload = 'auto';
  return media;
}

function drawGrade(context, box, preset, strength) {
  if (!strength || !preset) return;
  const { x, y, width, height } = box;
  if (preset.tint) {
    context.globalCompositeOperation = 'color';
    context.globalAlpha = strength;
    context.fillStyle = preset.tint;
    context.fillRect(x, y, width, height);
  }
  if (preset.shadow) {
    const shade = context.createLinearGradient(x, y + height, x + width, y);
    shade.addColorStop(0, preset.shadow);
    shade.addColorStop(1, preset.light);
    context.globalCompositeOperation = 'soft-light';
    context.globalAlpha = strength * 0.7;
    context.fillStyle = shade;
    context.fillRect(x, y, width, height);
  }
  context.globalCompositeOperation = 'source-over';
  if (preset.darken) {
    context.globalAlpha = strength * preset.darken;
    context.fillStyle = '#000';
    context.fillRect(x, y, width, height);
  }
  if (preset.vignette) {
    const radius = Math.hypot(width, height) / 2;
    const shade = context.createRadialGradient(x + width / 2, y + height / 2, radius * 0.34,
      x + width / 2, y + height / 2, radius);
    shade.addColorStop(0, 'transparent');
    shade.addColorStop(1, '#000');
    context.globalAlpha = strength * preset.vignette;
    context.fillStyle = shade;
    context.fillRect(x, y, width, height);
  }
}

function drawSource(context, element, { x, y, width, height }, flip) {
  if (flip) {
    context.translate(x + width, y);
    context.scale(-1, 1);
    context.drawImage(element, 0, 0, width, height);
  } else {
    context.drawImage(element, x, y, width, height);
  }
}

function createPictureRenderer(canvas, suppliedVideo, onDecodeError, onBufferState) {
  const context = canvas.getContext('2d', { alpha: false });
  const scratch = document.createElement('canvas');
  const layer = scratch.getContext('2d');
  const videoHost = canvas.parentElement;
  const decoders = new Map();
  let suppliedOwner = null;
  let latestActiveError = null;
  let lastFrame = null;
  let redrawQueued = false;
  let destroyed = false;

  function repaintSoon() {
    if (redrawQueued || !lastFrame || destroyed) return;
    redrawQueued = true;
    queueMicrotask(() => {
      redrawQueued = false;
      if (!destroyed && lastFrame && !lastFrame.playing) render(lastFrame);
    });
  }

  function load(clip) {
    const prior = decoders.get(clip.id);
    if (prior?.url === clip.url) return prior;
    if (prior) release(clip.id, prior);
    if (!clip.url) return null;

    const isImage = clip.kind === 'image';
    const shared = !isImage && suppliedVideo && !suppliedOwner;
    let element;
    if (isImage) element = document.createElement('img');
    else element = shared ? suppliedVideo : makeVideo();
    element.crossOrigin = 'anonymous';
    if (!isImage) {
      element.muted = true;
      element.playsInline = true;
      element.preload = 'auto';
    }
    const events = isImage ? ['load', 'error'] : ['loadedmetadata', 'loadeddata', 'canplay', 'seeked', 'error'];
    const decoder = { element, shared, isImage, url: clip.url, events, playPending: false, wanted: false,
      failed: false, hadFrame: false, manual: false, retried: false };
    decoder.changed = (event) => {
      if (event.type === 'error') decoder.failed = true;
      repaintSoon();
    };
    for (const event of events) element.addEventListener(event, decoder.changed);
    if (shared) suppliedOwner = decoder;
    decoders.set(clip.id, decoder);
    if (!isImage && !shared && videoHost) {
      element.setAttribute('aria-hidden', 'true');
      element.style.cssText = 'position:absolute;inset:0;width:8px;height:8px;opacity:.01;pointer-events:none';
      videoHost.append(element);
    }
    element.src = clip.url;
    return decoder;
  }

  function release(id, decoder) {
    const { element, shared, events, isImage } = decoder;
    decoder.wanted = false;
    for (const event of events) element.removeEventListener(event, decoder.changed);
    if (!isImage) element.pause();
    element.removeAttribute('src');
    if (!isImage) element.load();
    if (!isImage && !shared && videoHost) element.remove();
    if (shared) suppliedOwner = null;
    decoders.delete(id);
  }

  function requestPlay(decoder, priming = false) {
    const { element } = decoder;
    if (decoder.playPending || decoder.manual || !element.paused) return;
    decoder.playPending = true;
    decoder.priming = priming;
    Promise.resolve(element.play()).then(() => {
      if (!decoder.wanted && (!decoder.shared || suppliedOwner === decoder)) element.pause();
    }, (error) => {
      if (error?.name !== 'AbortError') decoder.manual = true;
    }).finally(() => {
      decoder.playPending = false;
      decoder.priming = false;
    });
  }

  function prime(picture, time) {
    for (const clip of picture) {
      if (clip.kind !== 'video' || time < clip.start || time >= clip.start + clip.duration) continue;
      const decoder = load(clip);
      if (decoder && !decoder.failed) requestPlay(decoder, true);
    }
  }

  function rememberFrame(decoder) {
    const { element } = decoder;
    if (!element.videoWidth || !element.videoHeight || decoder.frameTime === element.currentTime) return;
    const saved = decoder.frame ??= document.createElement('canvas');
    const scale = Math.min(1, canvas.width / element.videoWidth, canvas.height / element.videoHeight);
    const width = Math.max(1, Math.round(element.videoWidth * scale));
    const height = Math.max(1, Math.round(element.videoHeight * scale));
    if (saved.width !== width) saved.width = width;
    if (saved.height !== height) saved.height = height;
    saved.getContext('2d')?.drawImage(element, 0, 0, width, height);
    decoder.frameTime = element.currentTime;
  }

  function syncManualFrame(decoder, target, playing) {
    const { element } = decoder;
    if (!element.paused) element.pause();
    if (element.readyState >= 2 && !element.seeking) {
      rememberFrame(decoder);
      decoder.hadFrame = true;
    }
    if (Math.abs(element.currentTime - target) > (playing ? 0.024 : 0.012) && !element.seeking) {
      element.currentTime = target;
    }
    return Boolean(decoder.frame);
  }

  function syncPlayingFrame(decoder, target, playing, rate) {
    const { element } = decoder;
    const tolerance = playing && !element.paused ? Math.max(0.065, 0.13 * rate) : 0.012;
    if (Math.abs(element.currentTime - target) > tolerance && !element.seeking) element.currentTime = target;
    if (decoder.wanted) requestPlay(decoder);
    if (!decoder.wanted && !decoder.priming && !element.paused) element.pause();
    const ready = element.readyState >= 2 && (playing || !element.seeking);
    decoder.hadFrame ||= ready;
    return ready;
  }

  function sync(decoder, sourceTime, playing, rate) {
    const { element, isImage } = decoder;
    if (isImage) return element.complete && element.naturalWidth > 0;
    if (element.readyState < 1) return Boolean(decoder.frame);
    if (element.playbackRate !== rate) {
      try { element.playbackRate = rate; } catch { decoder.manual = true; }
    }
    const atEnd = Number.isFinite(element.duration) && sourceTime >= element.duration - 0.015;
    const target = atEnd ? Math.max(0, element.duration - 0.015) : sourceTime;
    decoder.wanted = playing && !atEnd;
    if (decoder.manual) return syncManualFrame(decoder, target, playing);
    return syncPlayingFrame(decoder, target, playing, rate);
  }

  function draw(decoder, clip, visual, opacity) {
    const { element, isImage, frame } = decoder;
    const sourceWidth = frame?.width ?? (isImage ? element.naturalWidth : element.videoWidth);
    const sourceHeight = frame?.height ?? (isImage ? element.naturalHeight : element.videoHeight);
    const drawable = frame ?? element;
    if (!sourceWidth || !sourceHeight || !opacity) return;
    const scale = Math.min(canvas.width / sourceWidth, canvas.height / sourceHeight) * visual.scale;
    const width = sourceWidth * scale;
    const height = sourceHeight * scale;
    const x = (canvas.width - width) / 2 + (visual.positionX / 100) * canvas.width;
    const y = (canvas.height - height) / 2 + (visual.positionY / 100) * canvas.height;
    const box = { x, y, width, height };
    const preset = visualPresets[clip.look];
    const strength = clip.intensity;
    context.save();
    context.globalAlpha = opacity;
    if (!preset || clip.look === 'original' || !strength) {
      drawSource(context, drawable, box, clip.flip);
      context.restore();
      return;
    }

    layer.clearRect(0, 0, scratch.width, scratch.height);
    layer.save();
    if (preset.filter && 'filter' in layer) {
      const [brightness, contrast, saturation] = preset.filter.map((amount) => mix(1, amount, strength));
      layer.filter = 'brightness(' + brightness + ') contrast(' + contrast + ') saturate(' + saturation + ')';
    }
    drawSource(layer, drawable, box, clip.flip);
    layer.restore();
    layer.save();
    drawGrade(layer, box, preset, strength);
    layer.restore();
    if (preset.bars) {
      const thickness = Math.max(0, (canvas.height - canvas.width / 2.39) / 2);
      layer.save();
      layer.globalAlpha = strength;
      layer.fillStyle = '#000';
      layer.fillRect(0, 0, canvas.width, thickness);
      layer.fillRect(0, canvas.height - thickness, canvas.width, thickness);
      layer.restore();
    }
    context.drawImage(scratch, 0, 0);
    context.restore();
  }

  function retryPictureDecoder(decoder) {
    if (decoder.isImage || !(decoder.failed || decoder.element.error) || !decoder.hadFrame || decoder.retried) return;
    decoder.retried = true;
    decoder.manual = true;
    decoder.failed = false;
    decoder.element.load();
  }

  function collectPicture(clip, time, playing, state) {
    const elapsed = time - clip.start;
    if (elapsed < -1 || elapsed >= clip.duration + 0.4) return;
    const decoder = load(clip);
    if (!decoder) return;
    state.retained.add(clip.id);
    const isActive = elapsed >= 0 && elapsed < clip.duration;
    retryPictureDecoder(decoder);
    if (decoder.failed || decoder.element.error) {
      const message = 'This browser could not play ' + (clip.asset?.name ?? 'a source picture') + '.';
      state.decodeError ??= message;
      if (isActive) state.activeError ??= message;
      return;
    }
    const ready = sync(decoder, clip.in + clamp(elapsed, 0, clip.duration) * clip.rate, playing && isActive, clip.rate);
    if (!ready && isActive) state.waitingForFrame = true;
    if (ready && isActive) {
      const visual = clip.animation ? valuesAt(clip.animation, elapsed) : clip;
      state.visible.push({ clip, decoder, visual, opacity: envelope(clip, elapsed) * visual.opacity });
    }
  }

  function render(frame) {
    if (destroyed || !context || !layer) return;
    lastFrame = frame;
    const { picture, time, playing } = frame;
    if (scratch.width !== canvas.width || scratch.height !== canvas.height) {
      scratch.width = canvas.width;
      scratch.height = canvas.height;
    }
    const state = { retained:new Set(), visible:[], decodeError:null, activeError:null, waitingForFrame:false };
    for (const clip of picture) collectPicture(clip, time, playing, state);
    const { retained, visible, decodeError, activeError, waitingForFrame } = state;
    for (const [id, decoder] of decoders) {
      if (!retained.has(id)) release(id, decoder);
    }
    onBufferState?.(waitingForFrame);
    if (visible.length || !waitingForFrame) {
      context.fillStyle = '#080911';
      context.fillRect(0, 0, canvas.width, canvas.height);
    }
    // Upper timeline lanes appear above lower ones. Later clips win when a lane overlaps itself.
    visible.sort((a, b) => b.clip.track.index - a.clip.track.index || a.clip.start - b.clip.start);
    for (const { decoder, clip, visual, opacity } of visible) draw(decoder, clip, visual, opacity);
    if (activeError !== latestActiveError) {
      latestActiveError = activeError;
      if (activeError) onDecodeError?.(activeError);
    }
    return decodeError;
  }

  async function prepare(picture) {
    // Load the first frame and its source in-point before recording starts.
    const first = picture.filter((clip) => clip.start < 1).map((clip) => ({ clip, decoder: load(clip) }));
    await Promise.all(first.map(({ clip, decoder }) => new Promise((resolve, reject) => {
      if (!decoder) {
        reject(new Error('Media is unavailable for ' + (clip.asset?.name ?? 'a video clip') + '.'));
        return;
      }
      const { element, isImage } = decoder;
      const readyEvent = isImage ? 'load' : 'loadeddata';
      const timer = setTimeout(() => finish(new Error('Timed out loading ' + (clip.asset?.name ?? 'video') + '.')), 20000);
      function finish(error) {
        clearTimeout(timer);
        element.removeEventListener(readyEvent, ready);
        element.removeEventListener('seeked', ready);
        element.removeEventListener('error', failed);
        if (error) reject(error);
        else resolve();
      }
      function failed() {
        finish(new Error('This browser could not play ' + (clip.asset?.name ?? 'a source video') + '.'));
      }
      function ready() {
        if (isImage) {
          if (element.complete && element.naturalWidth) finish();
          return;
        }
        if (sync(decoder, clip.in, false, clip.rate)) finish();
      }
      element.addEventListener(readyEvent, ready);
      element.addEventListener('seeked', ready);
      element.addEventListener('error', failed);
      if (decoder.failed || element.error) failed();
      else ready();
    })));
  }

  function destroy() {
    destroyed = true;
    lastFrame = null;
    for (const [id, decoder] of decoders) release(id, decoder);
  }

  return { render, prime, prepare, destroy };
}

const impulses = new WeakMap();
const reversedBuffers = new WeakMap();

function reverseBuffer(context, buffer) {
  if (reversedBuffers.has(buffer)) return reversedBuffers.get(buffer);
  const result = context.createBuffer(buffer.numberOfChannels, buffer.length, buffer.sampleRate);
  for (let channel = 0; channel < buffer.numberOfChannels; channel += 1) {
    const input = buffer.getChannelData(channel);
    const output = result.getChannelData(channel);
    for (let sample = 0; sample < input.length; sample += 1) output[sample] = input[input.length - 1 - sample];
  }
  reversedBuffers.set(buffer, result);
  return result;
}

function makeImpulse(context, seconds) {
  if (!impulses.has(context)) impulses.set(context, new Map());
  const cached = impulses.get(context);
  if (cached.has(seconds)) return cached.get(seconds);
  const size = Math.ceil(context.sampleRate * seconds);
  const buffer = context.createBuffer(2, size, context.sampleRate);
  let seed = 1944;
  for (let channel = 0; channel < buffer.numberOfChannels; channel += 1) {
    const samples = buffer.getChannelData(channel);
    for (let index = 0; index < size; index += 1) {
      seed = (1664525 * seed + 1013904223) >>> 0;
      const fraction = index / size;
      samples[index] = (seed / 2147483648 - 1) * (1 - fraction) ** 3;
    }
  }
  cached.set(seconds, buffer);
  return buffer;
}

function makeMixer(context, destination, monitorExclusions) {
  const master = context.createDynamicsCompressor();
  master.threshold.value = -3;
  master.knee.value = 6;
  master.ratio.value = 8;
  master.attack.value = 0.004;
  master.release.value = 0.16;
  master.connect(destination);
  const tracks = new Map();
  const nodes = [master];
  const voices = [];
  const monitorGains = new Map();

  function retain(node) {
    nodes.push(node);
    return node;
  }

  function volume(value) {
    const node = retain(context.createGain());
    node.gain.value = value;
    return node;
  }

  function filter(input, type, frequency, gain = 0, q = 0.707) {
    const node = retain(context.createBiquadFilter());
    node.type = type;
    node.frequency.value = frequency;
    node.gain.value = gain;
    node.Q.value = q;
    input.connect(node);
    return node;
  }

  function pan(input, value) {
    if (!value || !context.createStereoPanner) return input;
    const node = retain(context.createStereoPanner());
    node.pan.value = value;
    input.connect(node);
    return node;
  }

  function reverbEffect(input, effect, intensity) {
    const output = volume(1);
    const dry = volume(1 - intensity * 0.31);
    const wet = volume(intensity * (effect === 'hall' ? 0.82 : 0.57));
    const reverb = retain(context.createConvolver());
    reverb.buffer = makeImpulse(context, effect === 'hall' ? 2.8 : 0.42);
    input.connect(dry).connect(output);
    filter(input, 'lowpass', effect === 'hall' ? 5700 : 7100).connect(reverb).connect(wet).connect(output);
    return output;
  }

  function echoEffect(input, effect, intensity) {
    const wide = effect === 'echo';
    const output = volume(1);
    const dry = volume(1 - intensity * 0.19);
    const wet = volume(intensity * (wide ? 0.56 : 0.36));
    const feedback = volume(intensity * (wide ? 0.46 : 0.16));
    const delay = retain(context.createDelay(1));
    delay.delayTime.value = wide ? 0.31 : 0.094;
    input.connect(dry).connect(output);
    input.connect(delay);
    filter(delay, 'lowpass', wide ? 3900 : 5500).connect(wet);
    delay.connect(feedback).connect(delay);
    pan(wet, wide ? 0.42 : 0).connect(output);
    return output;
  }

  function applyEffect(input, { effect, intensity }) {
    if (!intensity || !effect || effect === 'dry') return input;
    switch (effect) {
      case 'foley-focus':
        return filter(filter(input, 'highpass', mix(20, 120, intensity)), 'peaking', 2400, 6 * intensity, 0.9);
      case 'dialogue-clean': {
        const high = filter(input, 'highpass', mix(20, 115, intensity));
        const box = filter(high, 'peaking', 330, -7 * intensity, 1.1);
        return filter(box, 'peaking', 2850, 4.5 * intensity, 0.85);
      }
      case 'radio':
        return filter(filter(input, 'highpass', mix(30, 730, intensity)), 'lowpass', mix(17000, 2500, intensity));
      case 'through-wall':
        return filter(filter(input, 'lowpass', mix(15000, 390, intensity)), 'lowshelf', 220, 5 * intensity);
      case 'underwater':
        return filter(filter(input, 'lowpass', mix(13000, 215, intensity), 0, 1.35), 'lowshelf', 105, 6 * intensity);
      case 'sub-impact':
        return filter(filter(input, 'lowshelf', 115, 10 * intensity), 'lowpass', mix(17500, 3400, intensity));
      case 'room':
      case 'hall': return reverbEffect(input, effect, intensity);
      case 'slapback':
      case 'echo': return echoEffect(input, effect, intensity);
      default:
        return input;
    }
  }

  function trackOutput(track) {
    if (tracks.has(track.id)) return tracks.get(track.id);
    const input = volume(1);
    let output = input;
    const processing = track.processing ?? {};
    const highPass = clamp(number(processing.highPass), 0, 240);
    if (highPass) output = filter(output, 'highpass', highPass);
    for (const [field, type, frequency] of [
      ['low', 'lowshelf', 120],
      ['mids', 'peaking', 1600],
      ['high', 'highshelf', 7500],
    ]) {
      const gain = clamp(number(processing[field]), -18, 18);
      if (gain) output = filter(output, type, frequency, gain, 0.95);
    }
    const ratio = clamp(number(processing.ratio, 1), 1, 12);
    if (ratio > 1) {
      const compressor = retain(context.createDynamicsCompressor());
      compressor.threshold.value = clamp(number(processing.threshold, -18), -60, 0);
      compressor.ratio.value = ratio;
      compressor.knee.value = 12;
      compressor.attack.value = 0.008;
      compressor.release.value = 0.15;
      output.connect(compressor);
      output = compressor;
    }
    const fader = volume(track.gain);
    output.connect(fader);
    pan(fader, track.pan).connect(master);
    tracks.set(track.id, input);
    return input;
  }

  function connectClip(clip, source, position, until, when) {
    const fades = volume(0);
    setEnvelope(fades.gain, clip, position, until, when);
    const input = volume(clip.gain);
    setAutomation(input.gain, clip.animation?.gain, position, until, when);
    source.connect(fades).connect(input);
    const output = pan(applyEffect(input, clip), clip.pan);
    if (monitorExclusions) {
      const gate = volume(monitorExclusions.has(clip.id) ? 0 : 1);
      if (!monitorGains.has(clip.id)) monitorGains.set(clip.id, new Set());
      monitorGains.get(clip.id).add(gate);
      output.connect(gate).connect(trackOutput(clip.track));
    } else output.connect(trackOutput(clip.track));
    return fades;
  }

  function schedule(clip, buffer, startAt, clockStart) {
    const position = Math.max(0, startAt - clip.start);
    const until = Math.min(clip.duration, (buffer.duration - clip.in) / clip.rate);
    if (position >= until) return;
    const when = clockStart + Math.max(0, clip.start - startAt);
    const source = retain(context.createBufferSource());
    source.buffer = clip.reverse ? reverseBuffer(context, buffer) : buffer;
    source.playbackRate.value = clip.rate;
    connectClip(clip, source, position, until, when);
    const offset = clip.reverse ? Math.max(0, buffer.duration - clip.in - until * clip.rate) : clip.in;
    source.start(when, offset + position * clip.rate, (until - position) * clip.rate);
    voices.push(source);
  }

  function connectStream(clip, source, startAt, clockStart) {
    const position = Math.max(0, startAt - clip.start);
    if (position >= clip.duration) return () => {};
    const when = clockStart + Math.max(0, clip.start - startAt);
    const fades = connectClip(clip, source, position, clip.duration, when);
    fades.gain.setValueAtTime(0, when + clip.duration - position + 0.001);
    return () => source.disconnect(fades);
  }

  function stop() {
    for (const voice of voices) {
      try { voice.stop(); } catch { /* The source has already ended. */ }
    }
    for (const node of nodes) node.disconnect();
  }

  function updateMonitor(exclusions) {
    monitorExclusions = exclusions;
    for (const [id, gates] of monitorGains) {
      for (const gate of gates) gate.gain.setTargetAtTime(exclusions.has(id) ? 0 : 1, context.currentTime, .004);
    }
  }

  return { schedule, connectStream, stop, updateMonitor };
}

const isAudible = (clip) => clip.track.gain > 0 && clip.asset?.hasAudio !== false
  && (clip.animation ? clip.animation.gain.some(([, value]) => value > 0) : clip.gain > 0);
const shouldStream = (clip) => clip.kind === 'video' || (!clip.reverse && clip.asset?.size >= 32 * 1024 * 1024);

function createStreamingDeck(context, onError) {
  const sources = new Map();

  function stage(clip) {
    const url = clip.asset?.audioUrl || clip.url;
    const previous = sources.get(clip.id);
    if (previous?.url === url) return previous;
    if (previous) remove(clip.id, previous);
    if (!url) return null;
    const element = document.createElement('audio');
    element.crossOrigin = 'anonymous';
    element.preload = 'auto';
    try { element.playbackRate = clip.rate; } catch { /* Use the native supported rate. */ }
    element.preservesPitch = false;
    const node = context.createMediaElementSource(element);
    const source = { element, node, url, priming: false, pending: false, wanted: false,
      disconnect: null, failed: false };
    source.fail = (error) => {
      if (error?.name === 'AbortError' || sources.get(clip.id) !== source || source.failed) return;
      source.failed = true;
      if (clip.kind === 'audio' || clip.asset?.hasAudio === true || clip.asset?.audioId || clip.asset?.audioUrl) {
        onError?.('Could not stream audio from ' + (clip.asset?.name || 'this file') + '.');
      }
    };
    element.addEventListener('error', source.fail);
    sources.set(clip.id, source);
    element.src = url;
    return source;
  }

  function remove(id, source) {
    sources.delete(id);
    source.wanted = false;
    source.element.pause();
    source.element.removeAttribute('src');
    source.element.load();
    source.disconnect?.();
  }

  function request(source, priming = false) {
    if (source.failed || source.pending || !source.element.paused) return;
    source.pending = true;
    source.priming = priming;
    Promise.resolve(source.element.play()).then(() => {
      if (!source.wanted) source.element.pause();
    }, source.fail).finally(() => {
      source.pending = false;
      source.priming = false;
    });
  }

  function prime(clips, time) {
    for (const clip of clips) {
      if (time < clip.start || time >= clip.start + clip.duration) continue;
      const source = stage(clip);
      if (source) request(source, true);
    }
  }

  function advanceSource(clip, time, playing, mixer, scheduledTime, current) {
    const elapsed = time - clip.start;
    if (elapsed < -2 || elapsed >= clip.duration) return;
    const source = stage(clip);
    if (!source) return;
    current.add(clip.id);
    if (source.failed) return;
    if (!source.disconnect) source.disconnect = mixer.connectStream(clip, source.node, time, scheduledTime);
    const { element } = source;
    const target = clip.in + Math.max(0, elapsed) * clip.rate;
    const atEnd = Number.isFinite(element.duration) && target >= element.duration - 0.01;
    source.wanted = playing && elapsed >= 0 && !atEnd;
    if (element.readyState && !element.seeking
        && Math.abs(element.currentTime - target) > (element.paused ? 0.015 : Math.max(0.06, 0.12 * clip.rate))) {
      element.currentTime = atEnd ? Math.max(0, element.duration - 0.01) : target;
    }
    if (source.wanted) request(source);
    else if (!source.priming && !element.paused) element.pause();
  }

  function advance(clips, time, playing, mixer, scheduledTime) {
    const current = new Set();
    for (const clip of clips) advanceSource(clip, time, playing, mixer, scheduledTime, current);
    for (const [id, source] of sources) {
      if (!current.has(id)) remove(id, source);
    }
  }

  function stop() {
    for (const [id, source] of sources) remove(id, source);
  }

  return { prime, advance, stop };
}

function encodeWave(buffer) {
  const frameCount = buffer.length;
  const channels = buffer.numberOfChannels;
  const dataBytes = frameCount * channels * 2;
  if (dataBytes > 0xFFFFFFFF - 36) throw new Error('This mix is too large for a standard WAV file.');
  const header = new ArrayBuffer(44);
  const view = new DataView(header);
  const tag = (offset, value) => [...value].forEach((letter, index) => view.setUint8(offset + index, letter.charCodeAt(0)));
  tag(0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  tag(8, 'WAVE');
  tag(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, channels, true);
  view.setUint32(24, buffer.sampleRate, true);
  view.setUint32(28, buffer.sampleRate * channels * 2, true);
  view.setUint16(32, channels * 2, true);
  view.setUint16(34, 16, true);
  tag(36, 'data');
  view.setUint32(40, dataBytes, true);

  const samples = Array.from({ length: channels }, (_, channel) => buffer.getChannelData(channel));
  const parts = [header];
  const blockFrames = 65536;
  for (let start = 0; start < frameCount; start += blockFrames) {
    const size = Math.min(blockFrames, frameCount - start);
    const block = new DataView(new ArrayBuffer(size * channels * 2));
    let offset = 0;
    for (let frame = start; frame < start + size; frame += 1) {
      for (const channel of samples) {
        const value = clamp(channel[frame], -1, 1);
        block.setInt16(offset, value < 0 ? value * 32768 : value * 32767, true);
        offset += 2;
      }
    }
    parts.push(block.buffer);
  }
  return new Blob(parts, { type: 'audio/wav' });
}

/**
 * Create a transport for a seconds-based project. Export methods resolve to a Blob.
 * Video source elements remain muted because the mix is routed through Web Audio.
 */
export function createMediaEngine({
  video, canvas, onTime = () => {}, onState = () => {}, getProject, getAssets, resolveUrl,
  getTransportDuration = () => 0,
}) {
  const picture = createPictureRenderer(canvas, video, notify, (value) => {
    if (frameWaiting === value) return;
    frameWaiting = value;
    notify();
  });
  const decoded = new Map();
  let decoder;
  let context;
  let mixer;
  let liveStreams;
  let transport;
  let recorderCleanup;
  let timer = 0;
  let current = 0;
  let pending = 0;
  let playing = false;
  let frameWaiting = false;
  let starting = false;
  let exporting = false;
  let destroyed = false;
  let mediaWarning = null;
  let monitorExclusions = new Set();

  const read = () => snapshot(getProject(), getAssets(), resolveUrl);
  const readTransport = () => {
    const current = read();
    current.duration = Math.max(current.duration, getTransportDuration());
    return current;
  };
  const liveContext = () => {
    const Audio = audioContextClass();
    if (!Audio) throw new Error('Web Audio is unavailable in this browser.');
    context ??= new Audio();
    return context;
  };

  function notify(error = null) {
    if (!destroyed) onState({ playing, running: Boolean(transport?.started), exporting, buffering: starting || frameWaiting, error, mediaWarning,
      duration: transport?.project.duration ?? readTransport().duration });
  }

  function reportWarning(message) {
    if (mediaWarning === message) return;
    mediaWarning = message;
    notify(message);
  }

  function setTime(time, running = false) {
    current = time;
    if (!destroyed) onTime(time, running);
  }

  function decode(clip) {
    const url = clip.asset?.audioUrl || clip.url;
    const size = clip.asset?.audioUrl ? clip.asset.audioSize : clip.asset?.size;
    if (!url) return Promise.reject(new Error('Media is unavailable for ' + (clip.asset?.name ?? 'a clip') + '.'));
    if (size > 512 * 1024 * 1024) {
      return Promise.reject(new Error('This file is too large to decode into one audio buffer.'));
    }
    if (decoded.has(url)) return decoded.get(url);
    const task = (async () => {
      const OfflineAudio = offlineContextClass();
      decoder ??= OfflineAudio ? new OfflineAudio(2, 1, sampleRate) : liveContext();
      const response = await fetch(url);
      if (!response.ok) throw new Error('The media could not be loaded (HTTP ' + response.status + ').');
      return decoder.decodeAudioData(await response.arrayBuffer());
    })();
    decoded.set(url, task);
    task.catch(() => decoded.delete(url));
    return task;
  }

  async function prepareAudio(clips, onWarning) {
    // Decode once for repeated uses of the same media. Some video files contain no audio stream.
    const audible = clips.filter(isAudible);
    const results = await Promise.allSettled(audible.map(async (clip) => ({ clip, buffer: await decode(clip) })));
    const audio = [];
    const unsupportedAudio = [];
    for (const [index, result] of results.entries()) {
      if (result.status === 'fulfilled') audio.push(result.value);
      else if (audible[index].kind === 'audio' || !audible[index].url || audible[index].asset?.hasAudio === true
          || audible[index].asset?.audioUrl || audible[index].asset?.size > 512 * 1024 * 1024) {
        unsupportedAudio.push(audible[index].asset?.name ?? audible[index].asset?.label ?? 'an audio source');
      }
    }
    if (unsupportedAudio.length) {
      const message = 'Could not decode ' + [...new Set(unsupportedAudio)].join(', ') + '. Try WAV, MP3 or AAC.';
      if (onWarning) onWarning(message);
      else throw new Error(message);
    }
    return audio;
  }

  function renderVideo() {
    const next = readTransport();
    if (transport) {
      transport.project.duration = next.duration;
      transport.picture = next.picture;
      transport.streamed = next.sound.filter((clip) => isAudible(clip) && shouldStream(clip));
      transport.buffered = next.sound.filter((clip) => isAudible(clip) && !shouldStream(clip));
    }
    picture.render({ picture: next.picture, time: current, playing: Boolean(transport?.started) });
  }

  function stopPlayback() {
    pending += 1;
    if (timer) cancelAnimationFrame(timer);
    timer = 0;
    liveStreams?.stop();
    liveStreams = null;
    mixer?.stop();
    mixer = null;
    transport = null;
    playing = false;
    starting = false;
  }

  function queueBuffered(active, time) {
    for (const clip of active.buffered) {
      if (clip.start > time + 3 || clip.start + clip.duration <= time || active.queued.has(clip.id)) continue;
      active.queued.add(clip.id);
      decode(clip).then((buffer) => {
        if (transport !== active || destroyed) return;
        const at = Math.max(context.currentTime + 0.01, active.clockStart);
        mixer.schedule(clip, buffer, active.from + at - active.clockStart, at);
      }).catch(() => {
        if (transport === active) reportWarning('Could not decode ' + (clip.asset?.name ?? 'an audio source') + '.');
      });
    }
  }

  function advance() {
    if (!playing || !transport || destroyed) return;
    const active = transport;
    const { project, from, clockStart } = active;
    const started = context.currentTime >= clockStart;
    const time = Math.min(project.duration, from + Math.max(0, context.currentTime - clockStart));
    if (started && !active.started) {
      active.started = true;
      try {
        active.onStart?.(from);
      } catch (error) {
        stopPlayback();
        renderVideo();
        notify(error?.message || String(error));
        return;
      }
      if (transport !== active) return;
      setTime(time);
      notify();
    } else {
      setTime(time, started);
    }
    if (time >= project.duration) {
      stopPlayback();
      renderVideo();
      notify();
      return;
    }
    picture.render({ picture: active.picture, time, playing: started });
    liveStreams?.advance(active.streamed, time, started, mixer, Math.max(clockStart, context.currentTime));
    queueBuffered(active, time);
    timer = requestAnimationFrame(advance);
  }

  async function play(time, { onStart } = {}) {
    if (exporting || destroyed) return;
    if (playing && time == null) return;
    stopPlayback();
    mediaWarning = null;
    const generation = pending;
    const project = readTransport();
    const target = clamp(number(time, current), 0, project.duration);
    const from = target >= project.duration ? 0 : target;
    setTime(from);
    renderVideo();
    if (!project.duration) {
      notify();
      return;
    }
    try {
      const audio = liveContext();
      const resume = audio.resume();
      picture.prime(project.picture, from);
      const audible = project.sound.filter(isAudible);
      const streamed = audible.filter(shouldStream);
      const buffered = audible.filter((clip) => !shouldStream(clip));
      const streams = createStreamingDeck(audio, reportWarning);
      liveStreams = streams;
      streams.prime(streamed, from);
      starting = true;
      notify();
      const first = buffered.filter((clip) => clip.start <= from + 0.5 && clip.start + clip.duration > from);
      const preroll = new Promise((resolve) => {
        const limit = setTimeout(resolve, 550);
        prepareAudio(first, (message) => {
          if (generation === pending) reportWarning(message);
        }).finally(() => { clearTimeout(limit); resolve(); });
      });
      await Promise.all([resume, preroll]);
      if (generation !== pending || destroyed) return;
      const clockStart = audio.currentTime + 0.045;
      mixer = makeMixer(audio, audio.destination, monitorExclusions);
      project.duration = readTransport().duration;
      transport = { project, picture: read().picture, from, clockStart, onStart, streamed, buffered,
        queued: new Set(), started: false };
      playing = true;
      starting = false;
      notify();
      advance();
    } catch (error) {
      if (generation !== pending || destroyed) return;
      stopPlayback();
      notify(error.message);
    }
  }

  function pause() {
    if (destroyed) return;
    stopPlayback();
    renderVideo();
    notify();
  }

  function seek(time) {
    if (destroyed) return;
    if (playing) return play(time);
    pending += 1;
    setTime(clamp(number(time), 0, readTransport().duration));
    renderVideo();
  }

  function setMonitorExclusions(ids) {
    monitorExclusions = ids;
    mixer?.updateMonitor(ids);
  }

  async function extractAudio(asset, { in: start = 0, duration } = {}) {
    if (destroyed) throw new Error('The media engine is closed.');
    const url = asset && (asset.audioUrl || resolveUrl(asset));
    if (!url || !['audio', 'video'].includes(sourceKind(asset))) {
      throw new Error('Select an available audio or video file.');
    }
    let input;
    try {
      input = await decode({ asset, url });
    } catch {
      throw new Error('This browser could not extract a readable audio stream from ' + (asset.name || 'this file') + '.');
    }
    if (destroyed) throw new Error('Audio extraction was cancelled.');

    const offset = Math.round(clamp(number(start), 0, input.duration) * input.sampleRate);
    const remaining = input.length - offset;
    const length = Math.round(clamp(number(duration) * input.sampleRate, 0, remaining));
    const frames = duration == null ? remaining : length;
    if (!frames) throw new Error('The selected range contains no audio frames.');

    if (input.sampleRate === sampleRate && input.numberOfChannels <= 2) {
      return encodeWave({
        sampleRate, length: frames, numberOfChannels: input.numberOfChannels,
        getChannelData: (channel) => input.getChannelData(channel).subarray(offset, offset + frames),
      });
    }

    const OfflineAudio = offlineContextClass();
    if (!OfflineAudio) throw new Error('48 kHz audio extraction is unavailable in this browser.');
    const outputFrames = Math.max(1, Math.round(frames * sampleRate / input.sampleRate));
    const offline = new OfflineAudio(2, outputFrames, sampleRate);
    const source = offline.createBufferSource();
    source.buffer = input;
    source.connect(offline.destination);
    source.start(0, offset / input.sampleRate, frames / input.sampleRate);
    return encodeWave(await offline.startRendering());
  }

  async function exportWave({ trackId } = {}) {
    if (destroyed || exporting) throw new Error('The media engine is busy.');
    const project = read();
    if (!project.duration) throw new Error('Add clips before exporting a mix.');
    const OfflineAudio = offlineContextClass();
    if (!OfflineAudio) throw new Error('Offline WAV export is unavailable in this browser.');
    exporting = true;
    notify();
    let failure = null;
    try {
      const clips = trackId
        ? project.clips.filter((clip) => clip.trackId === trackId && !clip.muted && !clip.audioMuted &&
          !clip.track.muted && !clip.track.audioMuted && ['audio', 'video'].includes(clip.kind))
        : project.sound;
      const audio = await prepareAudio(clips);
      const length = Math.ceil(project.duration * sampleRate);
      if (length * 4 > 0xFFFFFFFF - 36) throw new Error('This mix is too large for a standard WAV file.');
      const offline = new OfflineAudio(2, length, sampleRate);
      const mixdown = makeMixer(offline, offline.destination);
      for (const { clip, buffer } of audio) mixdown.schedule(clip, buffer, 0, 0);
      const buffer = await offline.startRendering();
      if (destroyed) throw new Error('Export was cancelled.');
      return encodeWave(buffer);
    } catch (error) {
      failure = error.message;
      throw error;
    } finally {
      exporting = false;
      notify(failure);
    }
  }

  async function exportVideo(options = {}) {
    if (destroyed || exporting) throw new Error('The media engine is busy.');
    const Recorder = globalThis.MediaRecorder;
    const generator = globalThis.VideoFrame && (globalThis.VideoTrackGenerator || globalThis.MediaStreamTrackGenerator);
    if (!Recorder || (!generator && !globalThis.HTMLCanvasElement?.prototype.captureStream)) {
      throw new Error('Video export is unavailable in this browser.');
    }
    const requested = options.format === 'mp4' || options.format === 'webm' ? options.format : null;
    const types = outputTypes.filter((type) => (!requested || type.startsWith('video/' + requested))
      && Recorder.isTypeSupported?.(type));
    if (!types.length && requested) {
      throw new Error(requested.toUpperCase() + ' export is unavailable in this browser. Choose Auto or another format.');
    }
    if (!types.length) types.push(undefined);
    let lastError;
    for (const mimeType of types) {
      try {
        return await recordVideo(options, mimeType, Recorder);
      } catch (error) {
        if (!(error instanceof VideoEncoderError)) throw error;
        lastError = error;
      }
    }
    const format = requested ? requested.toUpperCase() : 'Video';
    throw new Error(format + ' encoding failed in this browser. ' + lastError?.message, { cause: lastError });
  }

  async function recordVideo({ width = 1280, height = 720, fps = 30 }, mimeType, Recorder) {
    const project = read();
    if (!project.duration || !project.picture.length) throw new Error('Add a video clip before exporting a sequence.');
    if (project.picture.some((clip) => !clip.url)) throw new Error('Reconnect missing video before exporting.');
    const surface = document.createElement('canvas');
    surface.width = Math.round(clamp(number(width, 1280), 16, 3840));
    surface.height = Math.round(clamp(number(height, 720), 16, 2160));
    const framesPerSecond = clamp(number(fps, 30), 1, 60);
    const exportHost = document.createElement('div');
    exportHost.setAttribute('aria-hidden', 'true');
    const dialog = document.querySelector('dialog[open]:last-of-type');
    exportHost.style.cssText = dialog
      ? 'position:relative;width:100%;max-height:260px;margin-top:12px;overflow:hidden;pointer-events:none'
      : 'position:fixed;right:0;bottom:0;width:8px;height:8px;overflow:hidden;opacity:.01;pointer-events:none';
    surface.style.cssText = 'display:block;width:100%;max-height:260px;object-fit:contain';
    exportHost.append(surface);
    (dialog ?? document.body).append(exportHost);
    const renderer = createPictureRenderer(surface);
    const audio = liveContext();
    const resume = audio.resume();
    renderer.prime(project.picture, 0);
    const audible = project.sound.filter(isAudible);
    const streamed = audible.filter(shouldStream);
    let streamError;
    const streams = createStreamingDeck(audio, (message) => { streamError = message; });
    streams.prime(streamed, 0);
    pause();
    exporting = true;
    notify();
    let failure = null;
    let capture;
    let frames;
    let recording;
    let mixdown;
    let exportFrame = 0;
    try {
      const [, sources] = await Promise.all([resume,
        prepareAudio(audible.filter((clip) => !shouldStream(clip))), renderer.prepare(project.picture)]);
      if (destroyed) throw new Error('Export was cancelled.');
      const destination = audio.createMediaStreamDestination();
      mixdown = makeMixer(audio, destination);
      frames = makeVideoTrack(surface, framesPerSecond);
      capture = frames.stream;
      for (const streamTrack of destination.stream.getAudioTracks()) capture.addTrack(streamTrack);
      try {
        recording = new Recorder(capture, mimeType ? { mimeType } : undefined);
      } catch (error) {
        throw new VideoEncoderError(error);
      }
      const firstError = renderer.render({ picture: project.picture, time: 0, playing: false });
      if (firstError) throw new Error(firstError);
      const blob = await new Promise((resolve, reject) => {
        const parts = [];
        recording.ondataavailable = ({ data }) => { if (data.size) parts.push(data); };
        recording.onstop = () => {
          if (!parts.length) reject(new VideoEncoderError());
          else resolve(new Blob(parts, { type: recording.mimeType || parts[0].type || 'video/webm' }));
        };
        recording.onerror = (event) => reject(new VideoEncoderError(event.error));
        recorderCleanup = () => reject(new Error('Export was cancelled.'));
        try {
          recording.start(1000);
        } catch (error) {
          reject(new VideoEncoderError(error));
          return;
        }
        const start = audio.currentTime + 0.045;
        for (const { clip, buffer } of sources) mixdown.schedule(clip, buffer, 0, start);
        function frame() {
          try {
            const time = Math.max(0, audio.currentTime - start);
            if (frames.error) throw frames.error;
            if (streamError) throw new Error(streamError);
            if (time >= project.duration) {
              if (frames.sent < Math.min(3, Math.floor(project.duration * framesPerSecond / 2))) {
                throw new VideoEncoderError(new Error('The browser did not deliver enough video frames.'));
              }
              if (recording.state !== 'inactive') recording.stop();
              return;
            }
            frames.beforeDraw?.();
            const error = renderer.render({ picture: project.picture, time, playing: audio.currentTime >= start });
            if (error) throw new Error(error);
            streams.advance(streamed, time, audio.currentTime >= start, mixdown, Math.max(start, audio.currentTime));
            frames.push();
            exportFrame = setTimeout(frame, 1000 / framesPerSecond);
          } catch (error) {
            reject(error);
          }
        }
        frame();
      });
      return blob;
    } catch (error) {
      failure = error instanceof VideoEncoderError ? null : error.message;
      throw error;
    } finally {
      recorderCleanup = null;
      if (exportFrame) clearTimeout(exportFrame);
      if (recording && recording.state !== 'inactive') recording.stop();
      frames?.close();
      for (const streamTrack of capture?.getTracks() ?? []) streamTrack.stop();
      renderer.destroy();
      exportHost.remove();
      streams.stop();
      mixdown?.stop();
      exporting = false;
      notify(failure);
    }
  }

  function destroy() {
    if (destroyed) return;
    destroyed = true;
    stopPlayback();
    recorderCleanup?.();
    picture.destroy();
    decoded.clear();
    context?.close().catch(() => {});
  }

  return { play, pause, seek, setMonitorExclusions, renderVideo, extractAudio, exportWave, exportVideo, destroy };
}
