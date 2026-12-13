// Browser-local storage for the standalone preview.
(() => {
  if (!['127.0.0.1', 'localhost'].includes(location.hostname)) return;
  window.__vtxLocalStorage = true;
  const original = window.fetch.bind(window);
  // The hosted project and library stores are replaced with versioned, per-profile
  // IndexedDB records. Media bytes stay in the profile, never in a shared server.
  const database = new Promise((resolve,reject)=>{
    const req=indexedDB.open('vtx-producer-local',1);
    req.onupgradeneeded=()=>['assets','projects'].forEach(k=>req.result.createObjectStore(k));
    req.onsuccess=()=>resolve(req.result);
    req.onerror=()=>reject(req.error);
  });
  const access = async (store,id,change) => {
    const db=await database;
    return new Promise((resolve,reject)=>{
      const tx=db.transaction(store,change?'readwrite':'readonly');
      const table=tx.objectStore(store);
      const req=id?table.get(id):table.getAll();
      let result;
      req.onsuccess=()=>{
        result=req.result;
        if(change){
          const updated=change(result);
          if(updated){table.put(updated,id);result=updated;}
        }
      };
      tx.oncomplete=()=>resolve(result);
      tx.onabort=()=>reject(tx.error);
    });
  };
  const urls=new Map();
  async function missingAsset(data) {
    const ids=new Set([...(data.mediaIds||[]),...(data.clips||[]).map(c=>c.assetId)]);
    if(!ids.size)return false;
    // The asset store is append-only. Checking keys keeps large media out of JS memory.
    const db=await database;
    const table=db.transaction('assets','readonly').objectStore('assets');
    const present=await Promise.all(Array.from(ids,id=>new Promise((resolve,reject)=>{
      const request=table.getKey(id);
      request.onsuccess=()=>resolve(request.result===id);
      request.onerror=()=>reject(request.error);
    })));
    return present.includes(false);
  }
  function describe({file,...data}){
    if(!urls.has(data.id)) urls.set(data.id,URL.createObjectURL(file));
    return {...data,url:urls.get(data.id)};
  }
  window.fetch=async(path,init={})=>{
    if(typeof path!=='string'||!path.startsWith('/api/')) return original(path,init);
    const [,,kind,key]=path.split('?')[0].split('/');
    const id=key && decodeURIComponent(key);
    try {
      if(kind==='projects'){
        if(!id) {
          // The embedded audio editor owns classic_<id>. Keep it addressable by
          // exact key without exposing it as a second, unnamed video project.
          const projects=(await access(kind))
            .filter(p=>!(p.data?.studio && /^classic(?:_|$)/.test(p.id)))
            .map(p=>({id:p.id,name:p.data.name,updatedAt:p.updatedAt,version:p.version}))
            .sort((a,b)=>b.updatedAt.localeCompare(a.updatedAt));
          return Response.json({projects});
        }
        if(init.method!=='PUT')return Response.json({project:await access(kind,id) || null});
        const {version,data}=JSON.parse(init.body);
        if(await missingAsset(data)) return Response.json({error:'Relink missing media before saving.'},{status:422});
        let conflict=false;
        const project=await access(kind,id,prior=>{
          if((prior?.version||0)!==version){conflict=true;return;}
          return {id,data,version:version+1,updatedAt:new Date().toISOString()};
        });
        return Response.json({project,error:conflict?'A newer revision exists.':undefined},{status:conflict?409:200});
      }
      if(kind==='assets'){
        if(!id)return Response.json({assets:(await access(kind)).map(describe)});
        if(init.method!=='PUT'){
          const item=await access(kind,id);
          return item?new Response(item.file):new Response(null,{status:404});
        }
        const h=new Headers(init.headers);
        const file=init.body, type=h.get('Content-Type')||file.type;
        const item=await access(kind,id,prior=>prior||{id,file,type,size:file.size,
          name:decodeURIComponent(h.get('X-Asset-Name')||id),group:h.get('X-Asset-Group')||'studio',
          kind:type.split('/')[0],duration:Number(h.get('X-Asset-Duration'))||0,createdAt:new Date().toISOString()});
        return Response.json({asset:describe(item)}, {status:201});
      }
    } catch(error) {
      if (error?.name === 'QuotaExceededError') {
        return Response.json({error:'Browser storage is full. Free space or use a smaller media file, then retry.'},{status:507});
      }
      return Response.json({error:error.message || 'Local storage is unavailable.'},{status:500});
    }
    return Response.json({error:'Unavailable offline'},{status:404});
  };
})();
