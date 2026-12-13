import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';

const source = await readFile(new URL('../src/local-storage.js', import.meta.url), 'utf8');
const original = () => {};
const window = { fetch: original };
runInNewContext(source, { window, location: { hostname: 'vtx-producer-studio.tawnyzinnia4.chatgpt.site' } });
assert.equal(window.fetch, original);
assert.equal(window.__vtxLocalStorage, undefined);
const local = { fetch: original };
const indexedDB = { open() {
  const request = { error: new DOMException('Quota exceeded', 'QuotaExceededError') };
  queueMicrotask(() => request.onerror());
  return request;
} };
runInNewContext(source, { window: local, location: { hostname: '127.0.0.1' }, indexedDB, Response, Headers });
const response = await local.fetch('/api/assets');
assert.equal(response.status, 507);
assert.match((await response.json()).error, /storage is full/i);
console.log('Hosted-site requests do not use standalone browser storage.');
