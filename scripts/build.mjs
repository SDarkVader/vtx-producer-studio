import {mkdir, readFile, readdir, writeFile} from 'node:fs/promises';

const read = path => readFile(new URL('../' + path, import.meta.url), 'utf8');
const names = await readdir(new URL('../src/', import.meta.url));
const assets = {};
for (const name of names) {
  const path = name === 'index.html' ? '/' : '/' + name;
  assets[path] = await read('src/' + name);
}
for (const path of ['dist/server/', 'dist/.openai/']) {
  await mkdir(new URL('../' + path, import.meta.url), {recursive: true});
}
await writeFile(new URL('../dist/server/index.js', import.meta.url),
  'const files = ' + JSON.stringify(assets) + ';\n' + await read('worker/index.js'));
await writeFile(new URL('../dist/.openai/hosting.json', import.meta.url), await read('.openai/hosting.json'));
console.log('Bundled ' + names.length + ' studio files.');
