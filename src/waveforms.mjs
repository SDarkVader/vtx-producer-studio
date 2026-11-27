const previews = new Map();
const draws = new WeakMap();
let decoder;

async function audioPeaks(url) {
  const OfflineAudio = globalThis.OfflineAudioContext ?? globalThis.webkitOfflineAudioContext;
  if (!OfflineAudio) return null;
  decoder ??= new OfflineAudio(1, 1, 12000);
  const response = await fetch(url);
  if (!response.ok) return null;
  const audio = await decoder.decodeAudioData(await response.arrayBuffer());
  if (!audio.duration || !audio.length) return null;
  const peaks = new Float32Array(Math.min(1024, audio.length));
  for (let channel = 0; channel < audio.numberOfChannels; channel += 1) {
    const waveform = audio.getChannelData(channel);
    for (let bin = 0; bin < peaks.length; bin += 1) {
      const from = Math.floor(bin * waveform.length / peaks.length);
      const to = Math.floor((bin + 1) * waveform.length / peaks.length);
      let peak = peaks[bin];
      for (let sample = from; sample < to; sample += 1) {
        peak = Math.max(peak, Math.abs(waveform[sample]));
      }
      peaks[bin] = Math.min(1, peak);
    }
  }
  return { duration: audio.duration, peaks };
}

function waveformUrl(asset) {
  if (!asset?.url || (asset.kind ?? asset.type?.split('/')[0]) !== 'audio') return null;
  try {
    const url = new URL(asset.url, location.href);
    if (url.origin === location.origin && ['https:', 'http:', 'blob:'].includes(url.protocol)) return url.href;
  } catch {
    // A library entry can exist before its media is available.
  }
  return null;
}

function paint(canvas, { duration, peaks }, clip) {
  const box = canvas.getBoundingClientRect();
  if (!box.width || !box.height) return;
  const density = Math.min(2, globalThis.devicePixelRatio || 1);
  canvas.width = Math.max(1, Math.round(box.width * density));
  canvas.height = Math.max(1, Math.round(box.height * density));
  const context = canvas.getContext('2d');
  if (!context) return;
  const start = Math.max(0, Number(clip?.in) || 0);
  const length = Math.max(0, Number(clip?.duration ?? duration) || 0);
  if (!length || start >= duration) return;
  context.fillStyle = getComputedStyle(canvas).getPropertyValue('--waveform-color').trim() || 'rgba(225, 241, 245, 0.35)';
  const stride = Math.max(1, Math.floor(density));
  for (let x = 0; x < canvas.width; x += stride) {
    const time = start + length * x / canvas.width;
    if (time >= duration) break;
    const next = start + length * (x + stride) / canvas.width;
    const first = Math.floor(time * peaks.length / duration);
    const last = Math.min(peaks.length, Math.ceil(next * peaks.length / duration));
    let volume = 0;
    for (let bin = first; bin < last; bin += 1) volume = Math.max(volume, peaks[bin]);
    if (volume > 0.004) {
      const height = Math.max(1, canvas.height * volume * 0.85);
      context.fillRect(x, (canvas.height - height) / 2, stride, height);
    }
  }
}

export function drawWaveform(canvas, asset, clip) {
  if (!canvas) return;
  const ticket = Symbol();
  draws.set(canvas, ticket);
  const url = waveformUrl(asset);
  if (!url) return;
  const key = asset.id ?? url;
  if (previews.get(key)?.url !== url) {
    previews.set(key, { url, data: audioPeaks(url).catch(() => null) });
  }
  return previews.get(key).data.then((data) => {
    if (canvas.isConnected && draws.get(canvas) === ticket && data) paint(canvas, data, clip);
  });
}
