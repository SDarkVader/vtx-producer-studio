const sampleRate = 48000;
const maxSourceBytes = 128 * 1024 * 1024;
const maxPreparationSeconds = 120;
const maxSoundSeconds = 60;

const recipes = {
  'stone-steps': { name: 'Footsteps on stone', category: 'Foley', duration: 3.2, strike: [2.15, .075, 105, 720, .76, .68] },
  'gravel-steps': { name: 'Footsteps on gravel', category: 'Foley', duration: 3.2, strike: [2.05, .094, 86, 2540, .98, .40] },
  'cloth': { name: 'Cloth movement', category: 'Foley', duration: 2.5, strike: [3.0, .115, 48, 1400, .45, .035] },
  'paper': { name: 'Paper handling', category: 'Foley', duration: 2.6, strike: [4.2, .055, 95, 4200, .73, .055] },
  'small-metal': { name: 'Keys and small metal', category: 'Foley', duration: 2.2, strike: [4.6, .073, 385, 5800, .22, .56] },
  'wood-knock': { name: 'Wooden contact', category: 'Foley', duration: .75, strike: [.04, .091, 145, 2440, .55, .72] },
  'room-tone': { name: 'Interior room tone', category: 'Ambience', duration: 12, bed: [82, 680, .22, .04, .08, 52, .035] },
  'canyon-wind': { name: 'Canyon wind', category: 'Ambience', duration: 18, bed: [148, 710, .85, .12, .30, 43, .024] },
  'rain-glass': { name: 'Rain on glass', category: 'Ambience', duration: 14, bed: [360, 4100, .20, .58, .04, 93, .01], strike: [17, .014, 620, 6210, .19, .07] },
  'street-bed': { name: 'Distant street bed', category: 'Ambience', duration: 16, bed: [112, 1160, .73, .23, .14, 62, .11] },
  'cockpit-air': { name: 'Cockpit airflow', category: 'Vehicle', duration: 12, bed: [186, 2300, .65, .32, .12, 64, .055] },
  'road-rumble': { name: 'Tyre and road rumble', category: 'Vehicle', duration: 10, bed: [92, 690, .65, .21, .18, 72, .17] },
  'turbine-bed': { name: 'Engine turbine bed', category: 'Vehicle', duration: 10, bed: [148, 1260, .45, .16, .15, 112, .32] },
  'servo-motion': { name: 'Electric servo motion', category: 'Vehicle', duration: 2.9, tonal: [89, .36, 1.9, 30], strike: [.5, .043, 231, 2250, .18, .22] },
  'dark-drone': { name: 'Dark tonal bed', category: 'Tonal', duration: 12, bed: [105, 510, .22, .025, .12, 46, .11], tonal: [46, .26, .08, 9] },
  'tension-pulse': { name: 'Tension pulse', category: 'Tonal', duration: 8, tonal: [55, .46, .25, 20], strike: [1.85, .092, 52, 260, .1, .40] },
  'reverse-swell': { name: 'Reverse tonal swell', category: 'Tonal', duration: 4.5, bed: [155, 1500, .60, .24, .09, 58, .10], tonal: [67, .38, .5, 12] },
};

export const soundPresets = Object.freeze(Object.entries(recipes).map(([id, { name, category, duration }]) =>
  Object.freeze({ id, name, category, duration })));

const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const twoPi = Math.PI * 2;
const toAmplitude = (db) => 10 ** (db / 20);
const offlineClass = () => globalThis.OfflineAudioContext ?? globalThis.webkitOfflineAudioContext;
const waitForUi = () => new Promise((resolve) => setTimeout(resolve, 0));

function option(value, fallback, min, max, label) {
  if (value == null) return fallback;
  if (typeof value !== 'number' || !Number.isFinite(value) || value < min || value > max) {
    throw new RangeError(label + ' must be between ' + min + ' and ' + max + '.');
  }
  return value;
}

function outputName(name, fallback) {
  if (name == null) return fallback + '.wav';
  if (typeof name !== 'string' || !name.trim() || name.length > 160) {
    throw new TypeError('Give the output a name with up to 160 characters.');
  }
  return name.trim().replace(/[\s\S]/g, c => c.charCodeAt(0) < 32 ? '-' : c).replace(/[<>:"/\\|?*]/g, '-').replace(/\.wav$/i, '') + '.wav';
}

function soundSeed(seed) {
  if (seed == null || seed === '') {
    if (globalThis.crypto?.getRandomValues) return globalThis.crypto.getRandomValues(new Uint32Array(1))[0];
    return Math.floor(Math.random() * 0x100000000);
  }
  if (typeof seed === 'number' && Number.isSafeInteger(seed) && seed >= 0 && seed <= 0xFFFFFFFF) return seed;
  if (typeof seed === 'string' && seed.length <= 80) {
    let hash = 2166136261;
    for (let index = 0; index < seed.length; index += 1) hash = Math.imul(hash ^ seed.charCodeAt(index), 16777619);
    return hash >>> 0;
  }
  throw new TypeError('Use a whole-number seed or a short word.');
}

function randomFrom(seed) {
  let state = seed || 0x6d2b79f5;
  return () => {
    state ^= state << 13;
    state ^= state >>> 17;
    state ^= state << 5;
    return (state >>> 0) / 0xFFFFFFFF;
  };
}

function coefficient(hz) {
  return 1 - Math.exp(-twoPi * hz / sampleRate);
}

function paintBed(output, recipe, intensity, tone, noise) {
  const [lowCut, highCut, lowWeight, highWeight, contour, base, motor] = recipe.bed;
  const move = twoPi * contour / sampleRate;
  const hum = twoPi * base * (.88 + tone * .24) / sampleRate;
  const lowRate = coefficient(lowCut * (.75 + .6 * tone));
  const highRate = coefficient(highCut * (.68 + .72 * tone));
  const size = output[0].length;
  let low = 0;
  let mid = 0;
  let side = 0;
  for (let i = 0; i < size; i += 1) {
    const white = noise() * 2 - 1;
    low += (white - low) * lowRate;
    mid += (white - mid) * highRate;
    side += (noise() * 2 - 1 - side) * highRate * .75;
    const gust = .53 + Math.sin(i * move) * .18 + Math.sin(i * move * .391 + .8) * .15;
    const flutter = .72 + .23 * Math.sin(i * move * 2.19 + .5);
    const ring = Math.sin(i * hum) * .67 + Math.sin(i * hum * 2.03) * .24 + Math.sin(i * hum * 3.11) * .09;
    const core = (low * lowWeight * 2.8 + (mid - low) * highWeight * 1.42) * gust
      + motor * ring * flutter;
    const width = side * (.02 + highWeight * .135) * (.55 + intensity * .45);
    output[0][i] += core - width;
    output[1][i] += core + width;
  }
}

function paintTones(output, recipe, preset, intensity, tone, noise) {
  const [base, level, glide, modulation] = recipe.tonal;
  const size = output[0].length;
  const phase = noise() * twoPi;
  let angle = phase;
  for (let i = 0; i < size; i += 1) {
    const fraction = i / size;
    const seconds = i / sampleRate;
    const rise = preset === 'reverse-swell' ? fraction ** 2.2 : .59 + .41 * Math.sin(Math.PI * fraction);
    const movement = preset === 'servo-motion' ? Math.sin(Math.PI * fraction) ** 1.75 : fraction;
    const frequency = base * (.76 + tone * .48) * (1 + movement * glide);
    angle += frequency * twoPi / sampleRate;
    const beat = preset === 'tension-pulse' ? .19 + .81 * Math.max(0, Math.cos(seconds * twoPi * 1.85)) ** 1.6 : 1;
    const harmonics = Math.sin(angle) * .61 + Math.sin(angle * 2 + Math.sin(seconds * 2.1)) * .27;
    const third = Math.sin(angle * (preset === 'servo-motion' ? 3.025 : 1.498)) * .12;
    const modulationLevel = .7 + .3 * Math.sin(seconds * modulation);
    const sample = (harmonics + third) * level * rise * beat * modulationLevel * (.55 + intensity * .45);
    const width = Math.sin(angle * 1.006 + .83) * level * rise * beat * .12;
    output[0][i] += sample + width;
    output[1][i] += sample - width;
  }
}

function paintStrike(output, { start, span, brightness, phase, angle, decayRate, weight, pan, isStep, grit, impact }, noise) {
  let sound = 0;
  let envelope = 1;
  for (let index = 0; index < span; index += 1) {
    const white = noise() * 2 - 1;
    sound += (white - sound) * brightness;
    const attack = Math.min(1, index / (isStep ? 200 : 82));
    const scrape = isStep ? .69 + .31 * Math.sin(index * .0019) : .72 + .28 * Math.sin(index * .005 + phase);
    const knock = Math.sin(angle * index + phase) * .68 + Math.sin(angle * index * 2.661) * .32;
    const transient = (sound * grit * scrape + knock * impact * envelope) * envelope * attack * weight;
    output[0][start + index] += transient * pan;
    output[1][start + index] += transient * (1.8 - pan);
    envelope *= decayRate;
  }
}

function paintStrikes(output, recipe, preset, duration, intensity, tone, noise) {
  const [pace, decay, fundamental, gritCut, grit, impact] = recipe.strike;
  const size = output[0].length;
  const isStep = preset === 'stone-steps' || preset === 'gravel-steps';
  const room = 1 / sampleRate;
  let at = preset === 'rain-glass' ? noise() / 30 : Math.min(.085, duration * .13);
  let event = 0;
  while (at < duration) {
    const start = Math.floor(at * sampleRate);
    const tail = decay * (.72 + noise() * .53);
    const span = Math.min(size - start, Math.ceil(tail * 6 * sampleRate));
    const pitch = fundamental * (.78 + tone * .47) * (.83 + noise() * .36);
    const brightness = coefficient(gritCut * (.74 + tone * .58) * (.72 + noise() * .46));
    const weight = (.59 + noise() * .40) * (.42 + .58 * intensity);
    let pan;
    if (isStep) pan = event % 2 ? .60 : 1.14;
    else pan = .63 + noise() * .50;
    const phase = noise() * twoPi;
    const angle = pitch * twoPi / sampleRate;
    const decayRate = Math.exp(-room / tail);
    paintStrike(output, { start, span, brightness, phase, angle, decayRate, weight, pan, isStep, grit, impact }, noise);
    const variation = isStep ? .90 + noise() * .20 : .45 + noise() * 1.1;
    at += variation / (pace * (.70 + intensity * .6));
    event += 1;
  }
}

function finishSound(channels, fadeIn, fadeOut, master, name, extra = {}) {
  const frames = channels[0].length;
  const dataLength = frames * channels.length * 2;
  const bytes = new ArrayBuffer(44 + dataLength);
  const view = new DataView(bytes);
  const tag = (offset, value) => {
    for (let index = 0; index < value.length; index += 1) view.setUint8(offset + index, value.charCodeAt(index));
  };
  tag(0, 'RIFF');
  view.setUint32(4, 36 + dataLength, true);
  tag(8, 'WAVE');
  tag(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, channels.length, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * channels.length * 2, true);
  view.setUint16(32, channels.length * 2, true);
  view.setUint16(34, 16, true);
  tag(36, 'data');
  view.setUint32(40, dataLength, true);
  const fadeStart = Math.round(fadeIn * sampleRate);
  const fadeEnd = Math.round(fadeOut * sampleRate);
  let position = 44;
  let peak = 0;
  for (let frame = 0; frame < frames; frame += 1) {
    const envelope = Math.min(1, fadeStart ? frame / fadeStart : 1, fadeEnd ? (frames - 1 - frame) / fadeEnd : 1);
    for (const channel of channels) {
      const sample = clamp(channel[frame] * master * envelope, -1, 1);
      peak = Math.max(peak, Math.abs(sample));
      view.setInt16(position, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
      position += 2;
    }
  }
  return { blob: new Blob([bytes], { type: 'audio/wav' }), duration: frames / sampleRate,
    sampleRate, channels: channels.length, peak, name, ...extra };
}

export async function renderSound({ preset, duration, seed, intensity, tone, name } = {}) {
  if (typeof preset !== 'string' || !Object.hasOwn(recipes, preset)) throw new Error('Choose a sound preset.');
  const recipe = recipes[preset];
  const length = option(duration, recipe.duration, .1, maxSoundSeconds, 'Sound duration');
  const force = option(intensity, .65, 0, 1, 'Intensity');
  const color = option(tone, .5, 0, 1, 'Tone');
  const number = soundSeed(seed);
  const filename = outputName(name, recipe.name);
  const frames = Math.round(length * sampleRate);
  const output = [new Float32Array(frames), new Float32Array(frames)];
  await waitForUi();
  if (recipe.bed) paintBed(output, recipe, force, color, randomFrom(number ^ 0x85ebca6b));
  if (recipe.tonal) paintTones(output, recipe, preset, force, color, randomFrom(number ^ 0xc2b2ae35));
  if (recipe.strike) paintStrikes(output, recipe, preset, length, force, color, randomFrom(number ^ 0x9e3779b9));
  const peak = peakOf(output);
  const wanted = .54 + force * .37;
  const master = Math.min(.74 + force * .38, wanted / Math.max(.0001, peak));
  const fade = recipe.strike && !recipe.bed ? .006 : Math.min(.12, length * .12);
  return finishSound(output, fade, fade, master, filename, { seed: number, preset });
}

const fileDecodes = new WeakMap();
const urlDecodes = new Map();
let decoder;

async function readRemote(source) {
  const response = await fetch(source);
  if (!response.ok) throw new Error('The media source could not be opened (HTTP ' + response.status + ').');
  if (Number(response.headers.get('Content-Length')) > maxSourceBytes) throw new Error('Choose a smaller audio copy for source preparation.');
  if (!response.body?.getReader) return response.arrayBuffer();
  const reader = response.body.getReader();
  const parts = [];
  let total = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxSourceBytes) {
        await reader.cancel();
        throw new Error('Choose a smaller audio copy for source preparation.');
      }
      parts.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  return new Blob(parts).arrayBuffer();
}

async function decodeFresh(source) {
  const OfflineAudio = offlineClass();
  if (!OfflineAudio) throw new Error('Source preparation is unavailable in this browser.');
  const size = source instanceof Blob ? source.size : source?.byteLength;
  if (size > maxSourceBytes) throw new Error('Choose a smaller audio copy for source preparation.');
  let bytes;
  if (typeof source === 'string' && source.trim()) bytes = await readRemote(source);
  else if (source instanceof Blob) bytes = await source.arrayBuffer();
  else if (source instanceof ArrayBuffer) bytes = source.slice(0);
  else if (ArrayBuffer.isView(source)) bytes = source.buffer.slice(source.byteOffset, source.byteOffset + source.byteLength);
  else throw new TypeError('Select an audio file or a playable source.');
  if (!bytes.byteLength || bytes.byteLength > maxSourceBytes) throw new Error('Choose a nonempty audio source under 128 MiB.');
  decoder ??= new OfflineAudio(1, 1, sampleRate);
  let result;
  try { result = await decoder.decodeAudioData(bytes); } catch {
    throw new Error('This browser could not decode an audio stream from the selected source.');
  }
  if (!result.length) throw new Error('The source contains no audio.');
  return result;
}

function decodeSource(source) {
  let cache = null;
  if (source instanceof Blob) cache = fileDecodes;
  else if (typeof source === 'string') cache = urlDecodes;
  if (!cache) return decodeFresh(source);
  if (cache.has(source)) return cache.get(source);
  const pending = decodeFresh(source);
  cache.set(source, pending);
  pending.catch(() => { if (cache.get(source) === pending) cache.delete(source); });
  if (cache === urlDecodes && cache.size > 3) cache.delete(cache.keys().next().value);
  return pending;
}

export async function inspectAudio(source, { bins } = {}) {
  const requested = Math.round(option(bins, 512, 12, 4096, 'Waveform bins'));
  const buffer = await decodeSource(source);
  const samples = Array.from({ length: buffer.numberOfChannels }, (_, channel) => buffer.getChannelData(channel));
  const peaks = new Float32Array(Math.min(requested, buffer.length));
  const stride = Math.max(1, Math.floor(buffer.length / Math.max(1, requested * 300)));
  let peak = 0;
  let energy = 0;
  let count = 0;
  for (let bin = 0; bin < peaks.length; bin += 1) {
    const start = Math.floor(bin * buffer.length / peaks.length);
    const end = Math.floor((bin + 1) * buffer.length / peaks.length);
    let highest = 0;
    for (const channel of samples) {
      for (let index = start; index < end; index += stride) {
        const value = channel[index];
        highest = Math.max(highest, Math.abs(value));
        energy += value * value;
        count += 1;
      }
    }
    peaks[bin] = highest;
    peak = Math.max(peak, highest);
  }
  return { duration: buffer.duration, sampleRate: buffer.sampleRate, channels: buffer.numberOfChannels,
    peaks, peak, rms: Math.sqrt(energy / Math.max(1, count)) };
}

function peakOf(channels) {
  let peak = 0;
  for (const channel of channels) {
    for (const value of channel) peak = Math.max(peak, Math.abs(value));
  }
  return peak;
}

async function conditionedChannels(buffer, from, frames, highPass, lowPass) {
  if (!highPass && !lowPass && buffer.numberOfChannels <= 2 && buffer.sampleRate === sampleRate) {
    return Array.from({ length: buffer.numberOfChannels }, (_, channel) =>
      buffer.getChannelData(channel).slice(from, from + frames));
  }
  const OfflineAudio = offlineClass();
  const context = new OfflineAudio(Math.min(2, buffer.numberOfChannels), frames, sampleRate);
  const source = context.createBufferSource();
  source.buffer = buffer;
  let output = source;
  for (const [type, frequency] of [['highpass', highPass], ['lowpass', lowPass]]) {
    if (!frequency) continue;
    const filter = context.createBiquadFilter();
    filter.type = type;
    filter.frequency.value = frequency;
    filter.Q.value = .707;
    output.connect(filter);
    output = filter;
  }
  output.connect(context.destination);
  source.start(0, from / buffer.sampleRate, frames / sampleRate);
  const result = await context.startRendering();
  return Array.from({ length: result.numberOfChannels }, (_, channel) => result.getChannelData(channel));
}

function gate(channels, db) {
  const threshold = toAmplitude(db);
  const envelopeRelease = Math.exp(-1 / (.028 * sampleRate));
  const gainAttack = Math.exp(-1 / (.003 * sampleRate));
  const gainRelease = Math.exp(-1 / (.035 * sampleRate));
  let envelope = 0;
  let gain = 1;
  for (let frame = 0; frame < channels[0].length; frame += 1) {
    let peak = 0;
    for (const channel of channels) peak = Math.max(peak, Math.abs(channel[frame]));
    envelope = Math.max(peak, envelope * envelopeRelease);
    const desired = envelope >= threshold ? 1 : .045;
    const factor = desired > gain ? gainAttack : gainRelease;
    gain = desired + (gain - desired) * factor;
    for (const channel of channels) channel[frame] *= gain;
  }
}

function preparationSettings(options) {
  const start = option(options.start, 0, 0, 86400, 'Start time');
  const end = option(options.end, null, 0, 86400, 'End time');
  if (end !== null && end <= start) throw new Error('Choose an end time after the start time.');
  const gainDb = option(options.gainDb, 0, -48, 24, 'Gain');
  const fadeIn = option(options.fadeIn, 0, 0, maxPreparationSeconds, 'Fade in');
  const fadeOut = option(options.fadeOut, 0, 0, maxPreparationSeconds, 'Fade out');
  const highPass = option(options.highPass, 0, 0, 23500, 'High-pass cutoff');
  const lowPass = option(options.lowPass, 0, 0, 23500, 'Low-pass cutoff');
  if (highPass > 0 && lowPass > 0 && highPass >= lowPass) throw new Error('The high-pass cutoff must be below the low-pass cutoff.');
  const noiseGate = options.noiseGate == null || options.noiseGate === false
    ? null : option(options.noiseGate, null, -84, -6, 'Noise gate');
  let normalize = null;
  if (options.normalize === true) normalize = -1;
  else if (options.normalize !== false && options.normalize != null) normalize = option(options.normalize, null, -24, 0, 'Normalization target');
  if (options.reverse != null && typeof options.reverse !== 'boolean') throw new TypeError('Reverse must be on or off.');
  const filename = outputName(options.name, 'Prepared audio');
  return { start, end, gainDb, fadeIn, fadeOut, highPass, lowPass, noiseGate, normalize, filename, reverse: options.reverse };
}

export async function prepareAudio(source, options = {}) {
  const { start, end, gainDb, fadeIn, fadeOut, highPass, lowPass, noiseGate, normalize, filename, reverse } = preparationSettings(options);
  const buffer = await decodeSource(source);
  const from = Math.round(start * buffer.sampleRate);
  const to = Math.min(buffer.length, Math.round((end ?? buffer.duration) * buffer.sampleRate));
  if (to <= from) throw new Error('This range contains no audio.');
  const frames = Math.round((to - from) * sampleRate / buffer.sampleRate);
  const duration = frames / sampleRate;
  if (duration > maxPreparationSeconds) throw new Error('Select a range of up to 120 seconds for source preparation.');
  if (fadeIn > duration || fadeOut > duration) throw new Error('Fade times cannot exceed the prepared range.');
  const channels = await conditionedChannels(buffer, from, frames, highPass, lowPass);
  if (noiseGate !== null) gate(channels, noiseGate);
  if (reverse) for (const channel of channels) channel.reverse();
  const measured = normalize === null ? null : peakOf(channels);
  const master = toAmplitude(gainDb) * (measured > .000001 ? toAmplitude(normalize) / measured : 1);
  return finishSound(channels, fadeIn, fadeOut, master, filename);
}
