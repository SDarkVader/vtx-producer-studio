const database = 'vtx-production-media';
const store = 'pending';
let connection;

function open() {
  if (!globalThis.indexedDB) return Promise.resolve(null);
  connection ??= new Promise(resolve=>{
    const request=indexedDB.open(database,1);
    request.onupgradeneeded=()=>request.result.createObjectStore(store,{keyPath:'id'});
    request.onsuccess=()=>resolve(request.result);
    request.onerror=()=>resolve(null);
    request.onblocked=()=>resolve(null);
  });
  return connection;
}

async function mutate(operation) {
  const db=await open();
  if (!db) return false;
  return new Promise(resolve=>{
    try {
      const tx=db.transaction(store,'readwrite');
      operation(tx.objectStore(store));
      tx.oncomplete=()=>resolve(true);
      tx.onabort=tx.onerror=()=>resolve(false);
    } catch { resolve(false); }
  });
}

export function keepPending({id,name,kind,type,duration,size,file,createdAt}) {
  return mutate(records=>records.put({id,name,kind,type,duration,size,file,createdAt}));
}

export function dropPending(id) { return mutate(records=>records.delete(id)); }

export async function getPending() {
  const db=await open();
  if (!db) return [];
  return new Promise(resolve=>{
    try {
      const request=db.transaction(store).objectStore(store).getAll();
      request.onsuccess=()=>resolve(request.result);
      request.onerror=()=>resolve([]);
    } catch { resolve([]); }
  });
}
