import assert from 'node:assert/strict';
import { createRadioVideoBridge } from '../src/radio-video.mjs';

const listeners = new Map();
globalThis.window = {
  location: { origin: 'http://127.0.0.1:4173' },
  addEventListener: (type, handler) => listeners.set(type, handler),
  removeEventListener: type => listeners.delete(type),
};
const sent = [];
const child = { postMessage: (message, origin) => sent.push({ message, origin }) };
const frame = { contentWindow: child, addEventListener() {}, removeEventListener() {}, src: '' };
let project = 'test-project';
let readyCount = 0;
const handoffs = [];
const bridge = createRadioVideoBridge({ frame, getProjectId: () => project,
  onReady: () => readyCount++, onHandoff: data => handoffs.push(data) });
const receive = (data, origin = window.location.origin, source = child) => listeners.get('message')({ origin, source, data });
bridge.activate(project);
assert.match(frame.src, /project=test-project/);
const opening = bridge.ready({ timeout: 1000 });
receive({ type: 'vtx-classic:ready', projectId: project, instanceId: 'instance-one' }, 'https://wrong.example');
receive({ type: 'vtx-classic:ready', projectId: 'wrong-project', instanceId: 'instance-one' });
receive({ type: 'vtx-classic:ready', projectId: project, instanceId: 'instance-one' });
await opening;
await Promise.resolve();
assert.equal(readyCount, 1);

const pending = bridge.command('vtx-classic:sequence', { tracks: [] }, { timeout: 1000 });
await Promise.resolve();
const request = sent.findLast(entry => entry.message.type === 'vtx-classic:sequence').message;
let settled = false;
pending.then(() => { settled = true; }, () => { settled = true; });
receive({ type: 'vtx-classic:result', projectId: project, requestId: request.requestId, ok: true }, 'https://wrong.example');
await Promise.resolve();
assert.equal(settled, false);
receive({ type: 'vtx-classic:result', projectId: project, requestId: request.requestId, ok: true, clipCount: 1 });
assert.equal((await pending).clipCount, 1);

receive({ type: 'vtx-classic:handoff', projectId: project, mode: 'arrangement', assetIds: ['asset-1', 'asset-1', '../bad'] });
await Promise.resolve();
assert.deepEqual(handoffs[0].assetIds, ['asset-1']);
const interrupted = bridge.command('vtx-classic:mix', {}, { timeout: 1000 });
await Promise.resolve();
receive({ type: 'vtx-classic:ready', projectId: project, instanceId: 'instance-two' });
await assert.rejects(interrupted, /Audio reloaded/);
project = 'different-project';
assert.equal(bridge.notify('vtx-classic:pause'), false);
bridge.dispose();
assert.equal(listeners.has('message'), false);
console.log('Audio bridge validates origin and project, handles results and rejects interrupted requests.');
