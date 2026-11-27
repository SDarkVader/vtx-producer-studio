const types = {html:'text/html', css:'text/css', js:'text/javascript', mjs:'text/javascript'};
const keyPattern = /^[a-zA-Z0-9_-]{1,100}$/;
const uploadLimit = 95 * 1024 * 1024;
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
    size:object.size, url:'/api/assets/' + id, group:metadata.group || '', duration:Number(metadata.duration) || 0,
    createdAt:object.uploaded.toISOString()};
}

function byteRange(value, size) {
  if (!value) return null;
  const match = /^bytes=(\d*)-(\d*)$/.exec(value);
  if (!match || (!match[1] && !match[2]) || !size) return false;
  const start = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
  const end = match[1] && match[2] ? Math.min(size - 1, Number(match[2])) : size - 1;
  return Number.isSafeInteger(start) && start <= end ? {offset:start, length:end - start + 1} : false;
}

async function readAsset(request, bucket, id) {
  const key = keyFor(id);
  const object = await bucket.head(key);
  if (!object) return failure('Media file not found.', 404);
  const asset = assetFor(object);
  const range = byteRange(request.headers.get('Range'), object.size);
  if (range === false) return new Response(null, {status:416, headers:{'Content-Range':'bytes */' + object.size}});
  const headers = new Headers({'Content-Type':asset.type,'Accept-Ranges':'bytes','X-Content-Type-Options':'nosniff',
    'Content-Length':range?.length ?? object.size,'Cache-Control':'private, no-cache','ETag':object.httpEtag});
  if (asset.kind === 'document' || asset.type === 'image/svg+xml') {
    const extensions = {'application/pdf':'.pdf','text/markdown':'.md','text/plain':'.txt','text/csv':'.csv',
      'application/json':'.json','application/zip':'.zip','image/svg+xml':'.svg'};
    const extension = extensions[asset.type];
    const filename = extension && !asset.name.toLowerCase().endsWith(extension) ? asset.name + extension : asset.name;
    headers.set('Content-Disposition', "attachment; filename*=UTF-8''" + encodeURIComponent(filename).replaceAll("'", '%27'));
  }
  if (range) headers.set('Content-Range', `bytes ${range.offset}-${range.offset + range.length - 1}/${object.size}`);
  if (request.method === 'HEAD') return new Response(null, {status:range ? 206 : 200, headers});
  const body = await bucket.get(key, range ? {range} : undefined);
  return body ? new Response(body.body, {status:range ? 206 : 200, headers}) : failure('Media file not found.', 404);
}

async function uploadAsset(request, bucket, id) {
  const length = Number(request.headers.get('Content-Length'));
  if (!request.body || !length) return failure('Select a non-empty media file.', 400);
  if (length > uploadLimit) return failure('This upload exceeds 95 MiB. Use a smaller proxy or split the source into scenes.', 413);
  const type = request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() || 'application/octet-stream';
  const name = request.headers.get('X-Asset-Name') || encodeURIComponent(id);
  const group = request.headers.get('X-Asset-Group') || 'studio';
  const duration = Number(request.headers.get('X-Asset-Duration')) || 0;
  if (name.length > 900 || !keyPattern.test(group) || duration < 0 || !Number.isFinite(duration)) return failure('Invalid media information.', 400);
  if (!(mediaTypes.test(type) || documentTypes.has(type))) return failure('This file format is not supported by the library.', 415);
  const kind = mediaTypes.test(type) ? type.split('/')[0] : 'document';
  const object = await bucket.put(keyFor(id), request.body, {onlyIf:{etagDoesNotMatch:'*'},
    httpMetadata:{contentType:type}, customMetadata:{name,group,kind,duration:String(duration)}});
  const asset = object || await bucket.head(keyFor(id));
  return asset ? json({asset:assetFor(asset)}, object ? 201 : 200) : failure('Retry this upload.', 409);
}

function projectFor(row) {
  return row ? {id:row.id,version:row.version,data:JSON.parse(row.data),updatedAt:row.updated_at} : null;
}

async function projects(request, db, id) {
  if (!id && request.method === 'GET') {
    const {results} = await db.prepare("SELECT id,version,updated_at,json_extract(data,'$.name') AS name FROM projects WHERE id!='classic' ORDER BY updated_at DESC LIMIT 250").all();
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

export default {
  async fetch(request, env) {
    const url = new URL(request.url), path = url.pathname;
    try {
      if (!path.startsWith('/api/')) {
        const page = path === '/classic' ? '/classic.html' : path;
        const content = Object.hasOwn(files, page) ? files[page] : null;
        if (content === null) return new Response('Page not found', {status:404});
        const ext = page === '/' ? 'html' : page.split('.').at(-1);
        return new Response(request.method === 'HEAD' ? null : content, {headers:{
          'Content-Type':(types[ext] ?? 'text/plain') + '; charset=utf-8','X-Content-Type-Options':'nosniff',
          'Cache-Control':'private, no-cache','Referrer-Policy':'same-origin'}});
      }
      // This Studio is owner-only at Sites dispatch. A service import uses the
      // dispatch bearer; browser writes must also originate from this Site.
      const origin = request.headers.get('Origin');
      if (request.method === 'PUT' && ((origin && origin !== url.origin) || request.headers.get('Sec-Fetch-Site') === 'cross-site')) {
        return failure('Open the Studio to save changes.',403);
      }
      if (path === '/api/assets' && request.method === 'GET') {
        const assets = [];
        let cursor;
        do {
          const page = await env.BUCKET.list({prefix:'library/',limit:250,cursor,include:['customMetadata','httpMetadata']});
          assets.push(...page.objects.map(assetFor));
          cursor = page.truncated ? page.cursor : undefined;
        } while (cursor && assets.length < 3000);
        return json({assets});
      }
      const asset = /^\/api\/assets\/([\w-]+)$/.exec(path);
      if (asset && keyPattern.test(asset[1])) {
        if (request.method === 'PUT') return await uploadAsset(request, env.BUCKET, asset[1]);
        if (request.method === 'GET' || request.method === 'HEAD') return await readAsset(request, env.BUCKET, asset[1]);
      }
      const project = /^\/api\/projects(?:\/([\w-]+))?$/.exec(path);
      if (project && (!project[1] || keyPattern.test(project[1]))) return await projects(request, env.DB, project[1]);
      return failure('Route not found.',404);
    } catch (error) {
      console.error('Studio request failed', path, error?.message);
      return failure('Studio storage is temporarily unavailable. Try again in a moment.',503);
    }
  }
};
