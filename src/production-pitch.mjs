const RATE = 12000;
const WINDOW = 840;
const HOP = 240;
const MIN_LAG = Math.floor(RATE / 1000);
const MAX_LAG = Math.ceil(RATE / 55);
export const FRAME_SECONDS = HOP / RATE;
const round = (value, places = 3) => Number(value.toFixed(places));

export function noteName(pitch) {
  const n = Math.round(pitch);
  const names = ['C', 'C♯', 'D', 'D♯', 'E', 'F', 'F♯', 'G', 'G♯', 'A', 'A♯', 'B'];
  return names[((n % 12) + 12) % 12] + (Math.floor(n / 12) - 1);
}

function differenceAtLag(samples, position, lag, length) {
  let error = 0;
  let a = position;
  let b = (a + lag) % WINDOW;
  for (let i = 0; i < length; i++) {
    const delta = samples[a] - samples[b];
    error += delta * delta;
    if (++a === WINDOW) a = 0;
    if (++b === WINDOW) b = 0;
  }
  return error;
}

export class PitchTracker {
  constructor(sampleRate, onFrame) {
    if (sampleRate < RATE) throw new Error('Audio sample rate below 12 kHz.');
    this.sampleRate = sampleRate;
    this.onFrame = onFrame;
    this.ring = new Float32Array(WINDOW);
    this.difference = new Float64Array(MAX_LAG + 1);
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.position = 0;
    this.samples = 0;
  }

  push(input) {
    for (const sample of input) {
      this.sum += sample;
      this.count++;
      this.phase += RATE;
      if (this.phase < this.sampleRate) continue;
      this.phase -= this.sampleRate;
      this.ring[this.position] = this.sum / this.count;
      this.sum = 0;
      this.count = 0;
      this.position = (this.position + 1) % WINDOW;
      this.samples++;
      if (this.samples >= WINDOW && (this.samples - WINDOW) % HOP === 0) this.measure();
    }
  }

  measure() {
    const x = this.ring;
    let sum = 0;
    let square = 0;
    for (const sample of x) {
      sum += sample;
      square += sample * sample;
    }
    const variance = square / WINDOW - (sum / WINDOW) ** 2;
    const db = 10 * Math.log10(Math.max(variance, 1e-12));
    const t = (this.samples - WINDOW / 2) / RATE;
    const pitch = db >= -64 ? this.estimate() : null;
    this.onFrame({
      t: round(t),
      hz: pitch ? round(pitch.hz, 2) : null,
      midi: pitch ? round(69 + 12 * Math.log2(pitch.hz / 440), 2) : null,
      db: round(db, 1),
      confidence: pitch ? round(1 - pitch.error) : null,
    });
  }

  estimate() {
    const x = this.ring;
    const d = this.difference;
    const length = WINDOW - MAX_LAG;
    let running = 0;
    let best = MIN_LAG;
    for (let lag = 1; lag <= MAX_LAG; lag++) {
      const error = differenceAtLag(x, this.position, lag, length);
      running += error;
      d[lag] = running > 0 ? (error * lag) / running : 1;
      if (lag >= MIN_LAG && d[lag] < d[best]) best = lag;
      if (lag > MIN_LAG && d[lag] > d[lag - 1] && d[lag - 1] < 0.18) {
        best = lag - 1;
        break;
      }
    }
    if (best === MIN_LAG || best === MAX_LAG || d[best] > 0.22) return null;
    const left = d[best - 1];
    const middle = d[best];
    const right = d[best + 1];
    const curvature = left - 2 * middle + right;
    const offset = curvature > 0 ? Math.max(-0.5, Math.min(0.5, (left - right) / (2 * curvature))) : 0;
    return { hz: RATE / (best + offset), error: middle };
  }
}

function median(values) {
  values.sort((a, b) => a - b);
  const mid = Math.floor(values.length / 2);
  return values.length % 2 ? values[mid] : (values[mid - 1] + values[mid]) / 2;
}

export function segmentNotes(frames) {
  const notes = [];
  let active = [];
  let pending = [];
  let missing = 0;
  let centre = null;
  const stableFrames = 4;
  const tolerance = 0.72;

  function finish() {
    if (!active.length) return;
    const pitch = median(active.map(frame => frame.midi));
    const start = Math.max(0, active[0].t - FRAME_SECONDS / 2);
    const end = active.at(-1).t + FRAME_SECONDS / 2;
    const midi = Math.round(pitch);
    notes.push({
      start_s: round(start), end_s: round(end), duration_s: round(end - start),
      note: noteName(midi), midi, hz: round(440 * 2 ** ((pitch - 69) / 12), 2),
      from_first: midi - (notes[0]?.midi ?? midi),
      step: notes.length ? midi - notes.at(-1).midi : null,
    });
    active = [];
    centre = null;
  }

  for (const frame of frames) {
    if (frame.midi === null) {
      pending = [];
      if (++missing >= 5) finish();
      continue;
    }
    missing = 0;
    if (active.length && Math.abs(frame.midi - centre) <= tolerance) {
      active.push(frame);
      pending = [];
      continue;
    }
    if (pending.length && Math.abs(frame.midi - pending[0].midi) > tolerance) pending = [];
    pending.push(frame);
    if (pending.length === stableFrames) {
      finish();
      active = pending;
      centre = median(active.map(value => value.midi));
      pending = [];
    }
  }
  finish();
  return notes;
}

export const pitchAnalysisLimitSeconds = 120;
const maxEncodedBytes = 64 * 1024 * 1024;

function checkAbort(signal) {
  if (signal?.aborted) throw signal.reason ?? new DOMException('Pitch analysis cancelled.', 'AbortError');
}

async function encodedBytes(source, signal) {
  if (typeof source?.arrayBuffer === 'function' && Number.isFinite(source.size)) {
    if (source.size > maxEncodedBytes) throw new Error('Use an audio file up to 64 MiB for pitch analysis.');
    return { bytes: await source.arrayBuffer(), source: 'file' };
  }
  if (typeof source !== 'string' && !(source instanceof URL)) {
    throw new TypeError('Select an audio file, address or decoded recording.');
  }
  const response = await fetch(source, { signal });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error('Could not open this source for pitch analysis.');
  }
  const sizeLimitMessage = 'This media is too large for pitch analysis. Choose its audio copy or an extracted take.';
  if (Number(response.headers.get('Content-Length')) > maxEncodedBytes) {
    await response.body?.cancel();
    throw new Error(sizeLimitMessage);
  }
  const reader = response.body?.getReader();
  if (!reader) throw new Error('This source did not return any audio.');
  const parts = [];
  let size = 0;
  try {
    for (;;) {
      checkAbort(signal);
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maxEncodedBytes) {
        await reader.cancel();
        throw new Error(sizeLimitMessage);
      }
      parts.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const part of parts) {
    bytes.set(part, offset);
    offset += part.byteLength;
  }
  return { bytes: bytes.buffer, source: 'library' };
}

async function decodeSource(source, signal) {
  if (typeof source?.getChannelData === 'function') return { audio: source, source: 'audio' };
  const encoded = await encodedBytes(source, signal);
  checkAbort(signal);
  if (!encoded.bytes.byteLength) throw new Error('The audio source is empty.');
  const Offline = globalThis.OfflineAudioContext ?? globalThis.webkitOfflineAudioContext;
  const Audio = globalThis.AudioContext ?? globalThis.webkitAudioContext;
  if (!Offline && !Audio) throw new Error('This browser cannot decode audio for pitch analysis.');
  // Request the analysis rate so long, compressed sources do not need a full-rate PCM copy.
  const context = Offline ? new Offline(1, 1, RATE) : new Audio();
  try {
    const audio = await context.decodeAudioData(encoded.bytes);
    checkAbort(signal);
    return { audio, source: encoded.source };
  } catch (error) {
    checkAbort(signal);
    throw new Error('Could not decode the audio. Use WAV, MP3 or AAC.', { cause: error });
  } finally {
    if (!Offline) await context.close().catch(() => {});
  }
}

function analyzeChannel(channels, from, to) {
  if (channels.length === 1) return channels[0];
  // Use the strongest channel. Summing stereo can cancel out-of-phase voices.
  let selected = channels[0], strongest = -Infinity;
  const step = Math.max(1, Math.floor((to - from) / 4800));
  for (const channel of channels) {
    let energy = 0;
    for (let i = from; i < to; i += step) energy += channel[i] * channel[i];
    if (energy > strongest) {
      selected = channel;
      strongest = energy;
    }
  }
  return selected;
}

/**
 * Estimate monophonic pitch in up to 120 seconds. Frame and note timings are
 * relative to the start of the source, including when a selection is analyzed.
 */
export async function analyzePitch(source, { start = 0, end, signal } = {}) {
  if (!Number.isFinite(start) || start < 0 || (end != null && (!Number.isFinite(end) || end < start))) {
    throw new RangeError('Choose a valid range for pitch analysis.');
  }
  checkAbort(signal);
  const decoded = await decodeSource(source, signal);
  checkAbort(signal);
  const { sampleRate, length, numberOfChannels } = decoded.audio;
  if (!Number.isFinite(sampleRate) || sampleRate < RATE || !Number.isSafeInteger(length) || length < 0 ||
      !Number.isSafeInteger(numberOfChannels) || numberOfChannels < 1) {
    throw new Error('The decoded source does not have usable audio for pitch analysis.');
  }
  const first = Math.min(length, Math.round(start * sampleRate));
  const last = Math.min(length, Math.round(Math.min(end ?? Infinity, start + pitchAnalysisLimitSeconds) * sampleRate));
  const frames = [];
  if (last > first) {
    const channels = Array.from({ length: numberOfChannels }, (_, index) => decoded.audio.getChannelData(index));
    const samples = analyzeChannel(channels, first, last);
    const sourceOffset = first / sampleRate;
    const tracker = new PitchTracker(sampleRate, (frame) => {
      frames.push({ ...frame, t: round(sourceOffset + frame.t) });
    });
    const batch = Math.ceil(sampleRate * 2);
    for (let position = first; position < last; position += batch) {
      checkAbort(signal);
      tracker.push(samples.subarray(position, Math.min(last, position + batch)));
      if (position + batch < last) await new Promise((resolve) => setTimeout(resolve, 0));
    }
  }
  checkAbort(signal);
  return { source: decoded.source, frame_seconds: FRAME_SECONDS, frames, notes: segmentNotes(frames) };
}

/**
 * Read live pitch from the MediaStream already owned by the take recorder.
 * Stopping the watcher leaves the recorder, microphone stream and context open.
 */
export function watchPitch(context, stream, onReading) {
  if (!context?.createMediaStreamSource || !stream?.getAudioTracks?.().length || typeof onReading !== 'function') {
    throw new TypeError('Pitch monitoring needs an active microphone stream and audio context.');
  }
  const { sampleRate } = context;
  if (!Number.isFinite(sampleRate) || sampleRate < RATE) throw new Error('Audio sample rate below 12 kHz.');
  const source = context.createMediaStreamSource(stream);
  const analyser = context.createAnalyser();
  const silent = context.createGain();
  const windowSamples = Math.ceil(WINDOW * sampleRate / RATE);
  analyser.fftSize = 2 ** Math.ceil(Math.log2(windowSamples));
  const samples = new Float32Array(analyser.fftSize);
  silent.gain.value = 0;
  source.connect(analyser);
  analyser.connect(silent);
  silent.connect(context.destination);
  const tick = () => {
    if (context.state === 'closed') { stop(); return; }
    analyser.getFloatTimeDomainData(samples);
    const tracker = new PitchTracker(sampleRate, (frame) => onReading({
      note: frame.midi == null ? null : noteName(frame.midi),
      hz: frame.hz,
      clarity: frame.confidence ?? 0,
    }));
    tracker.push(samples.subarray(samples.length - windowSamples));
  };
  const timer = setInterval(tick, 100);
  function stop() {
    clearInterval(timer);
    source.disconnect();
    analyser.disconnect();
    silent.disconnect();
  }
  return stop;
}
