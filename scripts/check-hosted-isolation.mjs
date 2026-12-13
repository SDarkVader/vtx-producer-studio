import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';

const source = await readFile(new URL('../src/local-storage.js', import.meta.url), 'utf8');
const original = () => {};
const window = { fetch: original };
runInNewContext(source, { window, location: { hostname: 'vtx-producer-studio.tawnyzinnia4.chatgpt.site' } });
assert.equal(window.fetch, original);
assert.equal(window.__vtxLocalStorage, undefined);
console.log('Hosted-site requests do not use standalone browser storage.');
