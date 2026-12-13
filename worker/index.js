const types = {html:'text/html', css:'text/css', js:'text/javascript', mjs:'text/javascript'};
const keyPattern = /^[a-zA-Z0-9_-]{1,100}$/;
const uploadLimit = 95 * 1024 * 1024;
const partSize = 16 * 1024 * 1024;
const multipartLimit = 2 * 1024 * 1024 * 1024;
const mediaTypes = /^(audio|video|image)\/[a-z0-9.+-]+$/i;
const documentTypes = new Set(['text/plain','text/markdown','text/csv','application/pdf','application/zip','application/json','application/octet-stream','application/vnd.openxmlformats-officedocument.wordprocessingml.document']);
const json = (body, status = 200) => Response.json(body, {status, headers:{'Cache-Control':'private, no-store'}});
const failure = (error, status) => json({error}, status);
const keyFor = id => 'library/' + id;

function assetFor(object) {
  const id = object.key.slice('library/'.length);
  const metadata = object.customMetadata ?? {};
  let name = metadata.name || id;
  try { name = decodeURIComponent(name); } catch {}
  return {id, name, kind:metadata.kind || 'document', type:object.httpMetadata?.contentType || 'application/octet-stream',
    size:metadata.dataKey ? Number(metadata.size) : object.size,
    url:'/api/assets/' + id, group:metadata.group || '', duration:Number(metadata.duration) || 0,
    createdAt:object.uploaded.toISOString()};
}

function byteRange(value, size) {
  if (!value) return {valid:true, range:null};
  const match = /^bytes=(\d*)-(\d*)$/.exec(value);
  if (!match || (!match[1] && !match[2]) || !size) return {valid:false, range:null};
  const start = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
  const end = match[1] && match[2] ? Math.min(size - 1, Number(match[2])) : size - 1;
  if (!Number.isSafeInteger(start) || start > end) return {valid:false, range:null};
  return {valid:true, range:{offset:start, length:end - start + 1}};
}

async function readAsset(request, bucket, id) {
  const key = keyFor(id);
  const object = await bucket.head(key);
  if (!object) return failure('Media file not found.', 404);
  const asset = assetFor(object);
  const parsedRange = byteRange(request.headers.get('Range'), asset.size);
  if (!parsedRange.valid) return new Response(null, {status:416, headers:{'Content-Range':'bytes */' + asset.size}});
  const range = parsedRange.range;
  const headers = new Headers({'Content-Type':asset.type,'Accept-Ranges':'bytes','X-Content-Type-Options':'nosniff',
    'Content-Length':range?.length ?? asset.size,'Cache-Control':'private, no-cache','ETag':object.customMetadata?.dataEtag || object.httpEtag});
  if (asset.kind === 'document' || asset.type === 'image/svg+xml') {
    const extensions = {'application/pdf':'.pdf','text/markdown':'.md','text/plain':'.txt','text/csv':'.csv',
      'application/json':'.json','application/zip':'.zip','image/svg+xml':'.svg'};
    const extension = extensions[asset.type];
    const filename = extension && !asset.name.toLowerCase().endsWith(extension) ? asset.name + extension : asset.name;
    headers.set('Content-Disposition', "attachment; filename*=UTF-8''" + encodeURIComponent(filename).replaceAll("'", '%27'));
  }
  if (range) headers.set('Content-Range', `bytes ${range.offset}-${range.offset + range.length - 1}/${asset.size}`);
  if (request.method === 'HEAD') return new Response(null, {status:range ? 206 : 200, headers});
  const body = await bucket.get(object.customMetadata?.dataKey || key, range ? {range} : undefined);
  return body ? new Response(body.body, {status:range ? 206 : 200, headers}) : failure('Media file not found.', 404);
}

function assetOptions(request, id) {
  const type = request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() || 'application/octet-stream';
  const name = request.headers.get('X-Asset-Name') || encodeURIComponent(id);
  const group = request.headers.get('X-Asset-Group') || 'studio';
  const duration = Number(request.headers.get('X-Asset-Duration')) || 0;
  if (name.length > 900 || !keyPattern.test(group) || duration < 0 || !Number.isFinite(duration)) return failure('Invalid media information.', 400);
  if (!(mediaTypes.test(type) || documentTypes.has(type))) return failure('This file format is not supported by the library.', 415);
  return {httpMetadata:{contentType:type}, customMetadata:{
    name,group,kind:mediaTypes.test(type) ? type.split('/')[0] : 'document',duration:String(duration)}};
}

async function uploadBody(request, length) {
  if (!request.body) return null;
  const contentLength = request.headers.get('Content-Length');
  if (contentLength !== null) return Number(contentLength) === length ? request.body : null;
  if (typeof FixedLengthStream === 'function') {
    const stream = new FixedLengthStream(length);
    request.body.pipeTo(stream.writable).catch(() => {});
    return stream.readable;
  }
  const bytes = await request.arrayBuffer();
  return bytes.byteLength === length ? bytes : null;
}

async function uploadAsset(request, bucket, id) {
  const length = Number(request.headers.get('Content-Length') ?? request.headers.get('X-Asset-Size'));
  if (!Number.isSafeInteger(length) || length <= 0) return failure('Select a non-empty media file.', 400);
  if (length > uploadLimit) return failure('This upload exceeds 95 MiB. Reopen the Studio to use large-file upload.', 413);
  const options = assetOptions(request, id);
  if (options instanceof Response) return options;
  const body = await uploadBody(request, length);
  if (!body) return failure('The file length did not match the upload.', 400);
  const object = await bucket.put(keyFor(id), body, {onlyIf:{etagDoesNotMatch:'*'}, ...options});
  const asset = object || await bucket.head(keyFor(id));
  if (!asset) return failure('Retry this upload.', 409);
  return json({asset:assetFor(asset)}, object ? 201 : 200);
}

function matchingAsset(object, options, size) {
  return assetFor(object).size === size && object.httpMetadata?.contentType === options.httpMetadata.contentType &&
    object.customMetadata?.name === options.customMetadata.name;
}

async function beginMultipart({request,bucket,id,current,session,sessionKey,dataKey}) {
  const size = Number(request.headers.get('X-Asset-Size'));
  if (!Number.isSafeInteger(size) || size <= 0) return failure('Select a non-empty media file.', 400);
  if (size > multipartLimit) return failure('Choose a file up to 2 GiB or create a smaller proxy.', 413);
  const options = assetOptions(request, id);
  if (options instanceof Response) return options;
  if (current) return matchingAsset(current, options, size) ? json({asset:assetFor(current)}) : failure('A file already uses this address.', 409);
  if (session) return Number(session.customMetadata?.size) === size ? json({partSize}) : failure('Restart the upload for this file.', 409);
  const upload = await bucket.createMultipartUpload(dataKey, {httpMetadata:options.httpMetadata});
  let reserved;
  try {
    reserved = await bucket.put(sessionKey, '', {onlyIf:{etagDoesNotMatch:'*'},...options,
      customMetadata:{...options.customMetadata,size:String(size),uploadId:upload.uploadId}});
  } finally {
    if (!reserved) await upload.abort().catch(() => {});
  }
  return json({partSize}, reserved ? 201 : 200);
}

async function putMultipartPart(request, upload, action, size) {
  const count = Math.ceil(size / partSize);
  const index = Number(action);
  if (!Number.isSafeInteger(index) || index < 1 || index > count) return failure('Invalid upload part.', 400);
  const expected = Math.min(partSize, size - (index - 1) * partSize);
  const body = await uploadBody(request, expected);
  if (!body) return failure('The upload part has an unexpected size.', 400);
  return json({part:await upload.uploadPart(index,body)});
}

async function finishMultipart({request,bucket,current,session,key,sessionKey,dataKey,upload,size,storedSize,customMetadata}) {
  if (current) return failure('A file already uses this address.', 409);
  const count = Math.ceil(size / partSize);
  let parts;
  try {
    const raw = await request.text();
    if (raw.length < 32_768) parts = JSON.parse(raw).parts;
  } catch {}
  if (!Array.isArray(parts) || parts.length !== count || !parts.every((part,index) =>
    part?.partNumber === index + 1 && typeof part.etag === 'string' && part.etag.length > 0 && part.etag.length <= 128)) {
    return failure('The upload is incomplete.', 400);
  }
  const assembled = await bucket.head(dataKey) || await upload.complete(parts).catch(async error => {
    const completed = await bucket.head(dataKey);
    if (!completed) throw error;
    return completed;
  });
  if (assembled.size !== size) return failure('The uploaded file has an unexpected size.', 400);
  const published = await bucket.put(key, '', {onlyIf:{etagDoesNotMatch:'*'},httpMetadata:session.httpMetadata,
    customMetadata:{...customMetadata,size:storedSize,dataKey,dataEtag:assembled.httpEtag}});
  const result = published || await bucket.head(key);
  await bucket.delete(sessionKey).catch(() => {});
  if (result?.customMetadata?.dataKey !== dataKey) {
    if (result) await bucket.delete(dataKey).catch(() => {});
    return failure('A file already uses this address.', 409);
  }
  return json({asset:assetFor(result)}, published ? 201 : 200);
}

async function multipartAsset(request, bucket, id, token, action) {
  const key = keyFor(id);
  const sessionKey = 'upload-sessions/' + id + '/' + token;
  const dataKey = 'upload-media/' + id + '/' + token;
  const current = await bucket.head(key);
  const session = await bucket.head(sessionKey);
  if (!action && request.method === 'PUT') return beginMultipart({request,bucket,id,current,session,sessionKey,dataKey});
  if (action === 'complete' && request.method === 'PUT') {
    // Another request may have committed and removed the session between the two reads.
    const existing = current || (!session && await bucket.head(key));
    if (existing?.customMetadata?.dataKey === dataKey) return json({asset:assetFor(existing)});
  }
  if (!session) {
    if (!action && request.method === 'DELETE') return new Response(null, {status:204});
    return failure('This upload expired. Start the file upload again.', 404);
  }
  const {size:storedSize,uploadId,...customMetadata} = session.customMetadata;
  const size = Number(storedSize);
  const upload = bucket.resumeMultipartUpload(dataKey, uploadId);
  if (!action && request.method === 'DELETE') {
    // Never remove media already published by a concurrent completion.
    await upload.abort().catch(() => {});
    await bucket.delete(sessionKey);
    return new Response(null, {status:204});
  }
  if (request.method !== 'PUT') return failure('Method not allowed.', 405);
  if (action !== 'complete') return putMultipartPart(request,upload,action,size);
  return finishMultipart({request,bucket,current,session,key,sessionKey,dataKey,upload,size,storedSize,customMetadata});
}

function projectFor(row) {
  return row ? {id:row.id,version:row.version,data:JSON.parse(row.data),updatedAt:row.updated_at} : null;
}

async function projects(request, db, id) {
  if (!id && request.method === 'GET') {
    const {results} = await db.prepare("SELECT id,version,updated_at,json_extract(data,'$.name') AS name FROM projects WHERE id!='classic' AND id NOT GLOB 'classic_*' ORDER BY updated_at DESC LIMIT 250").all();
    return json({projects:results.map(row => ({id:row.id,version:row.version,updatedAt:row.updated_at,name:row.name || 'Untitled project'}))});
  }
  if (!id) return failure('Project ID required.', 400);
  const select = () => db.prepare('SELECT * FROM projects WHERE id=?').bind(id).first();
  if (request.method === 'GET') return json({project:projectFor(await select())});
  if (request.method !== 'PUT') return failure('Method not allowed.', 405);
  const raw = await request.text();
  if (raw.length > 1_500_000) return failure('Project data is too large.', 413);
  let input;
  try { input = JSON.parse(raw); } catch { return failure('Invalid project data.',400); }
  if (!(input?.data && typeof input.data === 'object' && !Array.isArray(input.data) &&
    (input.version == null || (Number.isSafeInteger(input.version) && input.version >= 0)))) {
    return failure('Invalid project or revision.', 400);
  }
  const version = input.version || 0, data = JSON.stringify(input.data), now = new Date().toISOString();
  const write = version === 0
    ? db.prepare('INSERT OR IGNORE INTO projects(id,version,data,updated_at) VALUES(?,1,?,?)').bind(id,data,now)
    : db.prepare('UPDATE projects SET version=version+1,data=?,updated_at=? WHERE id=? AND version=?').bind(data,now,id,version);
  const result = await write.run();
  if (!result.meta.changes) return json({error:'A newer revision exists.',project:projectFor(await select())}, 409);
  return json({project:{id,version:version + 1,data:input.data,updatedAt:now}});
}

function sitePage(request,path) {
  const page = path === '/classic' ? '/classic.html' : path;
  const content = Object.hasOwn(files, page) ? files[page] : null;
  if (content === null) return new Response('Page not found', {status:404});
  const ext = page === '/' ? 'html' : page.split('.').at(-1);
  return new Response(request.method === 'HEAD' ? null : content, {headers:{
    'Content-Type':(types[ext] ?? 'text/plain') + '; charset=utf-8','X-Content-Type-Options':'nosniff',
    'Cache-Control':'private, no-cache','Referrer-Policy':'same-origin'}});
}

async function listAssets(bucket) {
  const assets = [];
  let cursor;
  do {
    const page = await bucket.list({prefix:'library/',limit:250,cursor,include:['customMetadata','httpMetadata']});
    assets.push(...page.objects.map(assetFor));
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor && assets.length < 3000);
  return json({assets});
}

async function apiRoute(request,env,url) {
  const path=url.pathname;
  // Browser writes must originate from this Site; service imports use dispatch.
  const origin = request.headers.get('Origin');
  if (['PUT','DELETE'].includes(request.method) && ((origin && origin !== url.origin) || request.headers.get('Sec-Fetch-Site') === 'cross-site')) {
    return failure('Open the Studio to save changes.',403);
  }
  if (path === '/api/assets' && request.method === 'GET') return listAssets(env.BUCKET);
  const multipart = /^\/api\/assets\/([\w-]+)\/multipart\/([\w-]+)(?:\/(complete|\d+))?$/.exec(path);
  if (multipart && keyPattern.test(multipart[1]) && keyPattern.test(multipart[2])) {
    return multipartAsset(request, env.BUCKET, ...multipart.slice(1));
  }
  const asset = /^\/api\/assets\/([\w-]+)$/.exec(path);
  if (asset && keyPattern.test(asset[1])) {
    if (request.method === 'PUT') return uploadAsset(request, env.BUCKET, asset[1]);
    if (request.method === 'GET' || request.method === 'HEAD') return readAsset(request, env.BUCKET, asset[1]);
  }
  const project = /^\/api\/projects(?:\/([\w-]+))?$/.exec(path);
  if (project && (!project[1] || keyPattern.test(project[1]))) return projects(request, env.DB, project[1]);
  return failure('Route not found.',404);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url), path = url.pathname;
    try {
      if (!path.startsWith('/api/')) return sitePage(request,path);
      return await apiRoute(request,env,url);
    } catch (error) {
      console.error('Studio request failed', path, error?.message);
      return failure('Studio storage is temporarily unavailable. Try again in a moment.',503);
    }
  }
};
