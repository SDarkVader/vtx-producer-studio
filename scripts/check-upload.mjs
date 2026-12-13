import assert from 'node:assert/strict';

globalThis.window = { __vtxLocalStorage: false };
const { uploadMedia } = await import('../src/upload.mjs');
const response = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const small = new Blob(['audio'], { type: 'audio/wav' });
let calls = [];
globalThis.fetch = async (path, options) => { calls.push({ path, options }); return response({ asset: { id: 'small' } }); };
const progress = [];
assert.equal((await uploadMedia('small', small, { name: 'small.wav', onProgress: (done, total) => progress.push([done, total]) })).asset.id, 'small');
assert.equal(calls.length, 1);
assert.deepEqual(progress, [[0, 5], [5, 5]]);

calls = [];
globalThis.fetch = async (path, options) => { calls.push({ path, options }); return response({ error: 'Sign in required' }, 403); };
await assert.rejects(uploadMedia('private', small), error => error.status === 403 && error.message === 'Sign in required');
assert.equal(calls.length, 1);

calls = [];
globalThis.fetch = async (path, options) => {
  calls.push({ path, options });
  if (path.endsWith('/complete')) return response({ asset: { id: 'large' } });
  const part = /\/(\d+)$/.exec(path);
  if (part) return response({ part: { partNumber: Number(part[1]), etag: 'part-' + part[1] } });
  return response({ partSize: 16 * 1024 * 1024 });
};
const large = new Blob([new Uint8Array(33 * 1024 * 1024)], { type: 'audio/wav' });
const largeProgress = [];
assert.equal((await uploadMedia('large', large, { onProgress: (done, total) => largeProgress.push([done, total]) })).asset.id, 'large');
assert.equal(calls.length, 5, 'Expected setup, three parts and completion');
assert.deepEqual(largeProgress.at(-1), [large.size, large.size]);
console.log('Direct upload, authorization errors and multipart upload passed.');
