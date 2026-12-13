import assert from 'node:assert/strict';
import { PitchTracker, segmentNotes } from '../src/production-pitch.mjs';

for (const [rate, frequency] of [[44100, 220], [48000, 440], [48000, 880]]) {
  const frames = [];
  const tracker = new PitchTracker(rate, frame => frames.push(frame));
  const samples = Float32Array.from({ length: rate }, (_, i) => .4 * Math.sin(2 * Math.PI * frequency * i / rate));
  for (let i = 0; i < samples.length; i += 1024) tracker.push(samples.subarray(i, i + 1024));
  const detected = frames.filter(frame => frame.hz != null);
  assert.ok(detected.length > 20, `Expected stable frames for ${frequency} Hz`);
  assert.ok(detected.every(frame => Math.abs(frame.hz - frequency) < 2), `Unexpected pitch for ${frequency} Hz`);
  assert.ok(segmentNotes(frames).length >= 1, 'Expected at least one stable note');
}
const silent = [];
const silenceTracker = new PitchTracker(48000, frame => silent.push(frame));
silenceTracker.push(new Float32Array(48000));
assert.ok(silent.length > 0 && silent.every(frame => frame.hz === null));
console.log('Pitch tracking passed for silence and 220, 440 and 880 Hz tones.');
