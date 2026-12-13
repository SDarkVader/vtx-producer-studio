import assert from 'node:assert/strict';
import { formatCueCsv, formatDescriptBrief } from '../src/handoff.mjs';

const project = {
  name: 'Cut test', notes: 'Keep the cue',
  tracks: [{ id: 'track', name: 'Picture', muted: true }],
  clips: [{ id: 'clip', trackId: 'track', assetId: 'asset', start: 1, in: 2, duration: 3, look: 'film-noir', effect: 'dry' }],
  markers: [{ time: .5, label: 'Hit', note: 'soft' }],
};
const assets = new Map([['asset', { id: 'asset', name: '=clip.mov', driveUrl: 'https://drive.google.com/file/d/abcdefghijklmnop/view' }]]);
const brief = formatDescriptBrief(project, assets);
for (const value of ['Cut test', 'Keep the cue', '00:00:00.500 Hit — soft', '00:00:01.000–00:00:04.000',
  'Source 00:00:02.000–00:00:05.000', 'film-noir', 'Muted in VTX', 'https://drive.google.com/file/d/abcdefghijklmnop/view']) {
  assert.ok(brief.includes(value), `Missing brief value: ${value}`);
}
assert.ok(formatCueCsv(project, assets).includes("'=clip.mov"), 'CSV must escape spreadsheet formulas');
console.log('Editing brief timings, sources, effects and CSV escaping passed.');
