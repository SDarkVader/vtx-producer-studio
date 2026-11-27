import {bearingAssets,bearingFolderUrl} from './bearing.mjs';
import {makeProject,projectPresets} from './templates.mjs';
import {createMediaEngine,looks,effects,keyframeValues} from './media-engine.mjs';
import {formatCueCsv,formatDescriptBrief,validateDescriptUrl,descriptHome,downloadBlob} from './handoff.mjs';
import {drawWaveform} from './waveforms.mjs';
import {uploadMedia,maxMediaUploadSize} from './upload.mjs';
import {keepPending,dropPending,getPending} from './pending-media.mjs';

const $ = id => document.getElementById(id);
const set = (id, fn) => $(id).addEventListener('click', fn);
const make = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
};
const button = (text, fn, title, cls) => {
  const node = make('button', cls, text);
  node.type = 'button';
  if (title) node.title = title;
  node.addEventListener('click', fn);
  return node;
};
const link = (text,url) => Object.assign(make('a',null,text),{href:url,target:'_blank',rel:'noopener'});
const option = ([value,text]) => new Option(text,value);
const select = (entries,value) => {
  const node = make('select');
  node.append(...entries.map(option));
  if (value != null) node.value = value;
  return node;
};
const clamp = (value,min,max) => Math.max(min,Math.min(max,value));
const ms = value => Math.round(value * 1000) / 1000;
const fps = 30;
const frame = 1 / fps;
const milliseconds = value => String(Math.floor(value)).padStart(3,'0');
const timecode = value => {
  const total = Math.max(0,Math.round(value*1000));
  return String(Math.floor(total/60000)).padStart(2,'0') + ':' + String(Math.floor(total/1000)%60).padStart(2,'0') + '.' + milliseconds(total%1000);
};
const clone = value => structuredClone(value);
const uid = () => crypto.randomUUID();
const startId = 'bearing-continuity';
const starter = () => ({...makeProject('bearing15'),id:startId});
const classicAsset = file => !file.type && (/\.(wav|mp3|m4a|aac|flac|aiff?|ogg|opus|mp4|mov|mkv|webm)$/i.test(file.name));
const bearing = new Map(bearingAssets.map(asset=>[asset.id,asset]));
let project = makeProject('blank'), revision = 0, epoch = 0, dirty = false, saving = null, saveTimer, conflict, switching = false;
let projectList = [], assets = new Map(bearing), localUploads = new Map(), selectedClip, selectedTrack;
let step = 'edit', elapsed = 0, playing = false, waitingForPlay = false, loop = false, snap = true, exporting = false, sourceOpen = null, focal = false;
let past = [], future = [], playhead, scaleSeconds = 15, recordState = null, importing = false, importTarget;
let inspectorTab = 'Trim & placement';
let viewTimer, classicProjectId, classicReady = false;
let recordingDevices=[], recordingInput='', captureMeter, captureBusy=false, classicCommand=null;
let utility='', legacyFrame, statusError='';
let lastRackUpdate=0;
let toastTimer;
const local = {
  get(key) { try { return JSON.parse(localStorage.getItem('vtx-studio:' + key)); } catch { return null; } },
  set(key,value) { try { localStorage.setItem('vtx-studio:' + key,JSON.stringify(value)); } catch {} },
  remove(key) { try { localStorage.removeItem('vtx-studio:' + key); } catch {} }
};
const projectPath = id => '/api/projects/' + encodeURIComponent(id);
const resolveUrl = asset => asset?.source === 'drive' ? null : asset?.proxyUrl || asset?.url || null;
const sequenceEnd = () => Math.max(0,project.duration || 0,...project.clips.map(clip=>clip.start+clip.duration),...project.markers.map(marker=>marker.time));
const projectRead = () => sourceOpen ? sourceOpen.sequence : ({...project,duration:Math.max(sequenceEnd(),recordState ? recordState.start+3600 : 0)});
const previewEnd = () => sourceOpen ? sourceOpen.sequence.duration : sequenceEnd();
const viewKey = id => 'view:'+id;
const rememberView = () => {
  const key=viewKey(project.id);
  local.set(key,{time:elapsed,step,track:selectedTrack,clip:selectedClip});
};
const assetPending = () => project.clips.some(clip=>localUploads.has(clip.assetId));

function toast(message) {
  clearTimeout(toastTimer);
  const node = $('toast');
  node.textContent = message;
  node.hidden = false;
  toastTimer = setTimeout(()=>{ node.hidden = true; },4400);
}
function cloud(state,text) {
  $('cloud').dataset.state = state;
  $('cloud').textContent = text;
}
async function api(path,init) {
  const result = await fetch(path,{cache:'no-store',...init});
  let data;
  try { data = await result.json(); } catch { throw new Error('Sign in to the private Studio to sync.'); }
  if (!result.ok) throw Object.assign(new Error(data.error || 'Cloud request failed.'),{status:result.status,data});
  return data;
}

const engine = createMediaEngine({
  video:$('decoder'),canvas:$('canvas'),getProject:projectRead,getAssets:()=>assets,resolveUrl,
  onTime(time) {
    if (sourceOpen) sourceOpen.at=time;
    else elapsed = time;
    updateTime();
  },
  onState(state) {
    const finished = playing && !state.playing && (sourceOpen?.at ?? elapsed) >= previewEnd() - .05;
    playing = state.playing;
    exporting = state.exporting;
    $('play').textContent = state.buffering && !playing ? '…' : playing ? 'Ⅱ' : '▶';
    $('play').ariaLabel = playing || state.buffering ? 'Pause' : 'Play';
    $('export').disabled = exporting;
    if (state.error) statusError=state.error?.message || String(state.error);
    showPlaybackStatus(state.buffering ? 'Preparing media…' : statusError || state.mediaWarning || '');
    postRackState(true);
    if (finished && loop && !exporting && !recordState) queueMicrotask(()=>startPlayback(0));
  }
});

function showPlaybackStatus(message) {
  const status=$('playback-status');
  status.hidden=!message;
  status.textContent=message;
}
function stopSource() {
  if (!sourceOpen) return;
  engine.pause();
  sourceOpen = null;
  statusError='';
  showPlaybackStatus('');
  $('source').replaceChildren();
  $('source').hidden = true;
  $('preview-close').hidden = true;
  document.body.dataset.monitor='program';
  $('monitor-label').textContent = 'Program monitor';
  engine.seek(elapsed);
  monitorState();
}
function seek(time) {
  stopSource();
  statusError='';
  engine.pause();
  elapsed = clamp(time,0,sequenceEnd());
  engine.seek(elapsed);
  updateTime();
  clearTimeout(viewTimer);
  viewTimer=setTimeout(rememberView,250);
}
function seekMonitor(time) {
  if (!sourceOpen) { seek(time); return; }
  statusError='';
  engine.pause();
  engine.seek(clamp(time,0,previewEnd()));
}
async function startPlayback(time = sourceOpen?.at ?? elapsed, options) {
  if (waitingForPlay || exporting) return;
  statusError='';
  postRack('vtx-rack:stop');
  waitingForPlay = true;
  showPlaybackStatus('Preparing media…');
  try {
    await engine.play(time >= previewEnd() - .003 ? 0 : time,options);
  } catch (error) {
    statusError=error.message;
  } finally {
    waitingForPlay = false;
    if (statusError) showPlaybackStatus(statusError);
  }
}
function togglePlay() { if (playing || waitingForPlay) engine.pause(); else void startPlayback(); }
function updateTime() {
  $('timecode').value = timecode(sourceOpen?.at ?? elapsed);
  $('sequence-duration').textContent = timecode(previewEnd());
  if (playhead) playhead.style.setProperty('--clip-left', Math.min(100,elapsed / scaleSeconds * 100) + '%');
  if (sourceOpen) {
    const position=$('source-position');
    if (position && document.activeElement!==position) position.value=String(sourceOpen.at);
  } else postRackState();
}
function monitorState() {
  const screen=$('monitor-empty');
  const picture=sourceOpen ? sourceOpen.asset.kind!=='audio' : project.clips.some(clip=>{
    const asset=assets.get(clip.assetId);
    return ['video','image'].includes(asset?.kind) && project.tracks.find(track=>track.id===clip.trackId)?.kind==='video' && resolveUrl(asset);
  });
  screen.hidden=picture;
  const audio=sourceOpen || project.clips.length;
  screen.querySelector('strong').textContent=audio?'Audio monitor':'Program monitor';
  screen.querySelector('span:last-child').textContent=audio?'Use the transport to listen.':'Import media or add a clip from the library.';
}
function projectOptions() {
  const rows = new Map();
  for (const row of projectList) rows.set(row.id,row.name);
  rows.set(project.id,project.name);
  $('projects').replaceChildren(...Array.from(rows,option));
  $('projects').value = project.id;
}
async function refreshProjects() {
  try { projectList = (await api('/api/projects')).projects; projectOptions(); } catch {}
}
async function refreshAssets() {
  const response = await api('/api/assets');
  const merged = new Map(bearing);
  const proxies=new Map(response.assets.filter(item=>item.group?.startsWith('proxy-')).map(item=>[item.group.slice(6),item]));
  const soundtracks=new Map(response.assets.filter(item=>item.group?.startsWith('sound-')).map(item=>[item.group.slice(6),item]));
  for (const asset of response.assets) {
    if (asset.group?.startsWith('proxy-') || asset.group?.startsWith('sound-')) continue;
    const reference = bearing.get(asset.id);
    merged.set(asset.id,{...asset,...(reference ? {group:reference.group,driveUrl:reference.url,bearing:true} : {}),
      ...(asset.id.startsWith('vaderland-') ? {group:'Vaderland songs'} : {}),
      ...(proxies.has(asset.id) ? {proxyUrl:proxies.get(asset.id).url,proxyType:proxies.get(asset.id).type} : {}),
      ...(soundtracks.has(asset.id) ? {audioUrl:soundtracks.get(asset.id).url,audioSize:soundtracks.get(asset.id).size} : {}),
      source:'cloud'});
  }
  for (const item of localUploads.values()) {
    if (merged.get(item.id)?.source==='cloud') {
      localUploads.delete(item.id);
      void dropPending(item.id);
      setTimeout(()=>URL.revokeObjectURL(item.url),30000);
    } else merged.set(item.id,item);
  }
  assets = merged;
  renderMedia();
  renderTimeline();
  monitorState();
  engine.renderVideo();
}

function saveDraft() { local.set('draft:'+project.id,{data:project,revision}); }
function change(fn,{draw=true}={}) {
  engine.pause();
  past.push(clone(project));
  if (past.length > 70) past.shift();
  future = [];
  fn();
  modified();
  if (draw) render();
}
function modified() {
  epoch++;
  dirty = true;
  saveDraft();
  if (!conflict) cloud('working',assetPending()?'Waiting for media…':'Saving…');
  clearTimeout(saveTimer);
  saveTimer = setTimeout(()=>void saveProject(),750);
}
function undo(redo=false) {
  const stack = redo ? future : past;
  if (!stack.length) return;
  engine.pause();
  (redo ? past : future).push(clone(project));
  project = stack.pop();
  modified();
  render();
}
async function saveProject(force=false) {
  clearTimeout(saveTimer);
  if (saving) await saving;
  if (conflict) {
    if (force) showConflict();
    return false;
  }
  if (assetPending()) {
    cloud('working','Waiting for media…');
    if (force) toast('Finish saving pending media before saving the sequence to the cloud.');
    return false;
  }
  if (!dirty && !force) return true;
  const id = project.id, current = epoch, pending = clone(project);
  cloud('working','Saving…');
  const task = (async ()=>{
    try {
      const result = await api(projectPath(id),{method:'PUT',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({version:revision,data:pending})});
      revision = result.project.version;
      if (current === epoch) {
        dirty = false;
        local.set('last',id);
        local.remove('draft:'+id);
        cloud('ready','Saved to cloud');
      } else {
        saveDraft();
        saveTimer = setTimeout(()=>void saveProject(),200);
      }
      void refreshProjects();
      return true;
    } catch (error) {
      if (error.status === 409 && error.data.project) {
        conflict = error.data.project;
        cloud('error','Save conflict');
        if (force) showConflict();
      } else {
        cloud('error','Draft on this device');
        if (force) toast(error.message);
      }
      return false;
    }
  })();
  saving = task;
  try { return await task; } finally { if (saving === task) saving = null; }
}
function showConflict() {
  showDialog('Two versions of this project',make('p',null,'Another device saved a newer revision. Open that revision or save your edits as a separate project.'),
    actions(button('Open cloud revision',()=>{
      local.remove('draft:'+project.id);
      adopt(conflict.data,conflict.version);
      closeDialog();
    }),button('Save my edits as a copy',async()=>{
      const copy = clone(project);
      copy.id = uid();
      copy.name += ' · Recovered';
      adopt(copy);
      modified();
      closeDialog();
      await saveProject();
    },null,'primary')));
}
function adopt(data,version=0) {
  engine.pause();
  project = data;
  revision = version;
  dirty = false;
  conflict = null;
  past = [];
  future = [];
  const view=local.get(viewKey(data.id));
  selectedClip = data.clips.some(clip=>clip.id===view?.clip) ? view.clip : null;
  selectedTrack = data.tracks.some(track=>track.id===view?.track) ? view.track : data.tracks[0]?.id;
  local.set('last',project.id);
  seek(Number(view?.time) || 0);
  if (step==='classic') attachClassic();
  render();
  cloud('ready',version ? 'Saved to cloud' : 'Ready');
}
async function openProject(id) {
  if (switching) return;
  if (recordState) { toast('Stop the recording before opening another project.'); projectOptions(); return; }
  switching = true;
  try {
    if (dirty && !(await saveProject(true))) { projectOptions(); return; }
    clearTimeout(viewTimer);
    rememberView();
    cloud('working','Opening…');
    const recovered = local.get('draft:'+id);
    const result = await api(projectPath(id));
    if (recovered && (!result.project || recovered.revision === result.project.version)) {
      adopt(recovered.data,recovered.revision);
      modified();
    } else if (result.project) {
      adopt(result.project.data,result.project.version);
      if (recovered) {
        const newer = result.project;
        adopt(recovered.data,recovered.revision);
        conflict = newer;
        dirty = true;
        cloud('error','Save conflict');
      }
    } else if (id === startId) adopt(starter());
    else { toast('The project could not be found.'); cloud('error','Project unavailable'); }
  } catch (error) {
    const draft = local.get('draft:'+id);
    if (draft) { adopt(draft.data,draft.revision); dirty = true; }
    cloud('error',draft ? 'Draft on this device' : 'Cloud unavailable');
    toast(error.message);
  } finally { switching = false; projectOptions(); }
}
async function createProject(data) {
  if (recordState) { toast('Stop the recording before changing projects.'); return; }
  if (dirty && !(await saveProject(true))) return;
  adopt(data);
  modified();
  setStep('edit');
  await saveProject();
}

function renderMedia() {
  const query = $('search').value.trim().toLowerCase(), filter = $('asset-filter').value;
  const projectAssets=new Set(project.clips.map(clip=>clip.assetId));
  const list = [...assets.values()].filter(asset=>{
    const isBearing = bearing.has(asset.id);
    return (!query || (asset.name+' '+asset.group).toLowerCase().includes(query)) &&
      (filter==='all' || filter===asset.kind || (filter==='project' && projectAssets.has(asset.id)) ||
        (filter==='bearing' && isBearing) || (filter==='studio' && !isBearing && !asset.id.startsWith('vaderland-')) ||
        (filter==='vaderland' && asset.id.startsWith('vaderland-')));
  }).sort((a,b)=>Number(b.source==='local')-Number(a.source==='local') || Number(b.group==='studio')-Number(a.group==='studio') ||
    (b.createdAt || '').localeCompare(a.createdAt || ''));
  $('media-count').textContent = list.length+' files';
  const fragment = document.createDocumentFragment();
  for (const asset of list) {
    const row = make('div','asset');
    row.dataset.kind = asset.kind;
    const playable = resolveUrl(asset), add = playable && ['video','audio','image'].includes(asset.kind);
    const icon = make('span','asset-icon',{video:'▣',audio:'≋',image:'▧',document:'≡'}[asset.kind] || '·');
    const text = make('button','asset-title',asset.name);
    text.type = 'button';
    text.title = 'Preview ' + asset.name;
    text.addEventListener('click',()=>preview(asset));
    const meta = make('small',null,[asset.group === 'studio' ? asset.kind : asset.group,asset.proxyUrl?'1080p edit copy':'',
      asset.duration ? timecode(asset.duration).slice(0,5) : '',asset.source==='local' ? (asset.uploading ? 'Saving' : asset.error || 'Pending upload') : ''].filter(Boolean).join(' · '));
    const label = make('div','asset-info'); label.append(text,meta);
    const controls = make('div','asset-actions');
    if (add) {
      const addButton = button('+',()=>void place(asset,null,elapsed),'Add ' + asset.name + ' at playhead');
      addButton.ariaLabel = addButton.title;
      controls.append(addButton);
      row.draggable = true;
      row.addEventListener('dragstart',event=>event.dataTransfer.setData('text/vtx-asset',asset.id));
    }
    if (asset.source==='local' && !asset.uploading) controls.append(button('Retry',()=>void transfer(asset.id),'Retry cloud upload'));
    row.append(icon,label,controls);
    fragment.append(row);
  }
  if (!list.length) fragment.append(make('p','empty',filter==='project' && !query
    ? 'Add media to the timeline or choose All shared media.' : 'No media matches this filter.'));
  $('assets').replaceChildren(fragment);
}
async function preview(asset) {
  const url = resolveUrl(asset);
  if (!url || asset.kind==='document') {
    window.open(url || asset.url,'_blank','noopener');
    return;
  }
  const duration=asset.duration || (asset.kind==='image'?5:await readDuration(url,asset.kind));
  if (!duration) { showPlaybackStatus(asset.name+' could not be decoded by this browser. Import a compatible copy.'); return; }
  engine.pause();
  statusError='';
  showPlaybackStatus('');
  const source = $('source');
  const track=makeTrack(asset.name,asset.kind==='audio'?'audio':'video');
  const item={id:'source-'+asset.id,trackId:track.id,assetId:asset.id,start:0,in:0,duration,gain:1,pan:0};
  sourceOpen={asset,at:0,sequence:{tracks:[track],clips:[item],duration}};
  const controls=make('div','source-controls');
  if (asset.kind!=='image') {
    let markIn=0,markOut=duration;
    const marks=make('small',null,timecode(markIn)+' → '+timecode(markOut));
    const setMark=(isOut)=>{
      if (isOut) markOut=clamp(sourceOpen.at,markIn+Math.min(frame,duration),duration);
      else markIn=clamp(sourceOpen.at,0,Math.max(0,markOut-frame));
      marks.textContent=timecode(markIn)+' → '+timecode(markOut);
    };
    const range=Object.assign(make('input'),{id:'source-position',type:'range',min:0,max:duration,step:.02,value:0});
    range.setAttribute('aria-label','Source position');
    range.addEventListener('input',()=>seekMonitor(+range.value));
    controls.append(range,button('Mark in',()=>setMark(false)),button('Mark out',()=>setMark(true)),
      button('Add marked range',()=>void place(asset,null,elapsed,{in:markIn,out:markOut}),null,'primary'),marks);
    if (asset.kind==='video') controls.append(button('Extract audio',()=>void extractSound(asset,markIn,markOut)));
  } else controls.append(button('Add still at playhead',()=>void place(asset,null,elapsed),null,'primary'));
  source.replaceChildren(controls);
  source.hidden = false;
  document.body.dataset.monitor='source';
  $('preview-close').hidden = false;
  $('monitor-label').textContent = asset.name;
  engine.seek(0);
  monitorState();
}
const typeByExtension = {
  mp4:'video/mp4',mov:'video/quicktime',mkv:'video/x-matroska',webm:'video/webm',m4v:'video/mp4',
  avi:'video/x-msvideo',mxf:'video/mxf',mpeg:'video/mpeg',mpg:'video/mpeg',ts:'video/mp2t',
  wav:'audio/wav',mp3:'audio/mpeg',m4a:'audio/mp4',aac:'audio/aac',ogg:'audio/ogg',opus:'audio/ogg',
  flac:'audio/flac',aif:'audio/aiff',aiff:'audio/aiff',png:'image/png',jpg:'image/jpeg',jpeg:'image/jpeg',
  gif:'image/gif',webp:'image/webp',pdf:'application/pdf',md:'text/markdown'
};
function mediaType(file) {
  return (!file.type || file.type === 'application/octet-stream' || classicAsset(file))
    ? typeByExtension[file.name.split('.').at(-1).toLowerCase()] || file.type || 'application/octet-stream'
    : file.type.split(';')[0];
}
function readDuration(url,kind) {
  if (kind!== 'video' && kind!=='audio') return Promise.resolve(0);
  return new Promise(resolve=>{
    const media=make(kind);
    const finish=value=>{ clearTimeout(timer); media.onloadedmetadata=null;media.onerror=null;media.removeAttribute('src'); media.load(); resolve(value); };
    const timer=setTimeout(()=>finish(0),8000);
    media.preload='metadata';
    media.onloadedmetadata=()=>finish(Number.isFinite(media.duration)?media.duration:0);
    media.onerror=()=>finish(0);
    media.src=url;
  });
}
async function stage(file,knownDuration=0) {
  const type = mediaType(file), kind = /^audio|^video|^image/.test(type) ? type.split('/')[0] : 'document';
  const id=uid(), url=URL.createObjectURL(file);
  const duration=knownDuration || await readDuration(url,kind);
  const asset={id,name:file.name,kind,type,url,source:'local',group:'studio',duration,size:file.size,file,createdAt:new Date().toISOString()};
  localUploads.set(id,asset);
  assets.set(id,asset);
  if (asset.size <= 256 * 1024 * 1024) void keepPending(asset);
  return asset;
}
async function transfer(id) {
  const localAsset = localUploads.get(id);
  if (!localAsset || localAsset.uploading) return;
  localAsset.uploading = true;
  localAsset.error = null;
  try {
    const {asset} = await uploadMedia(id,localAsset.file,{
      type:localAsset.type,name:localAsset.name,group:'studio',duration:localAsset.duration,
      onProgress:(uploaded,total)=>{$('library-state').textContent=localAsset.name+' · '+Math.floor(uploaded/total*100)+'%';}
    });
    localUploads.delete(id);
    assets.set(id,{...asset,source:'cloud'});
    await dropPending(id);
    setTimeout(()=>URL.revokeObjectURL(localAsset.url),30000);
    renderTimeline();
    engine.renderVideo();
    pingClassic();
    if (dirty && !assetPending()) void saveProject();
    return assets.get(id);
  } catch (error) {
    localAsset.error = 'Upload failed';
    toast(localAsset.name + ' · ' + error.message);
  } finally { localAsset.uploading=false; $('library-state').textContent=''; renderMedia(); }
}
async function restorePending() {
  for (const row of await getPending()) {
    if (localUploads.has(row.id)) continue;
    const asset={...row,url:URL.createObjectURL(row.file),source:'local',group:'studio'};
    localUploads.set(asset.id,asset);
    assets.set(asset.id,asset);
  }
}
async function importFiles(files,target=null) {
  if (!files.length) return;
  if (importing) { toast('An import is already running.'); return; }
  importing=true;
  if (!target && $('asset-filter').value==='project') $('asset-filter').value='studio';
  const owner=project.id;
  let insertion=target?.time ?? elapsed, placed=0, saved=0, unplaced=0;
  $('import').disabled=true;
  try {
    for (const file of files) {
      if (!file.size || file.size > maxMediaUploadSize) {
        toast(file.name + ' · Choose a non-empty file within the upload size limit.');
        continue;
      }
      const asset=await stage(file);
      renderMedia();
      if (target && owner===project.id) {
        const clip=await place(asset,target.trackId,insertion,null,{reveal:true,findCompatible:true});
        if (clip) { placed++; insertion=clip.start+clip.duration; }
        else if (asset.kind!=='document') unplaced++;
      }
      if (await transfer(asset.id)) saved++;
    }
    if (unplaced) {
      $('asset-filter').value='studio';
      renderMedia();
      toast(placed+' placed · '+unplaced+' need a browser-compatible copy. Find the sources in My uploads.');
    } else if (placed) toast(placed+' '+(placed===1?'clip added':'clips added')+' to the timeline.');
    else if (saved) toast(saved+' '+(saved===1?'file saved':'files saved')+' to your library.');
  } finally { importing=false; $('import').disabled=false; $('files').value=''; }
}
function makeTrack(name,kind) { return {id:uid(),name,kind,muted:false,solo:false,gain:1,pan:0}; }
function compatible(track,asset) { return track && (asset.kind==='audio' ? track.kind==='audio' : track.kind==='video'); }
function insertTrack(track) {
  if (track.kind==='video') project.tracks.unshift(track);
  else project.tracks.push(track);
}
function revealTrack(trackId,clipStart) {
  requestAnimationFrame(()=>{
    const scroller=$('timeline-scroll');
    const row=scroller.querySelector('[data-track="'+CSS.escape(trackId)+'"]');
    if (!row || !scroller.clientHeight) return;
    const viewport=scroller.getBoundingClientRect(), rect=row.getBoundingClientRect();
    if (rect.top < viewport.top+36) scroller.scrollTop+=rect.top-viewport.top-36;
    else if (rect.bottom > viewport.bottom) scroller.scrollTop+=rect.bottom-viewport.bottom;
    if (clipStart!=null) {
      const lane=row.querySelector('.track-lane');
      const x=lane.offsetLeft + lane.offsetWidth*clipStart/scaleSeconds;
      if (x<scroller.scrollLeft+lane.offsetLeft || x>scroller.scrollLeft+scroller.clientWidth-45)
        scroller.scrollLeft=Math.max(0,x-lane.offsetLeft-45);
    }
  });
}
async function place(asset,trackId,time,range,{reveal=true,findCompatible=false,retainWorkspace=false}={}) {
  if (!resolveUrl(asset) || asset.kind==='document') return;
  const owner=project.id;
  const duration = asset.duration || (asset.kind==='image' ? 5 : await readDuration(asset.url,asset.kind));
  if (owner!==project.id) return;
  if (!duration) { toast('This browser could not open the source. Try a WAV, H.264 MP4 or browser-compatible version.'); return; }
  const selection=trackId || selectedTrack;
  const preferred=project.tracks.find(track=>track.id===selection);
  if (trackId && !compatible(preferred,asset) && !findCompatible) { toast('Choose a compatible picture or sound track.'); return; }
  const target=compatible(preferred,asset) ? preferred : project.tracks.find(track=>compatible(track,asset));
  const kind=asset.kind==='audio'?'audio':'video';
  const track=target || makeTrack(trackName(kind),kind);
  const sourceIn=clamp(range?.in || 0,0,Math.max(0,duration-frame));
  const sourceOut=clamp(range?.out || duration,sourceIn+Math.min(frame,duration),duration);
  const clip={id:uid(),trackId:track.id,assetId:asset.id,start:ms(time),in:ms(sourceIn),duration:ms(sourceOut-sourceIn),gain:1,pan:0,fadeIn:0,fadeOut:0,look:'original',effect:'dry',intensity:.65};
  change(()=>{
    if (!target) insertTrack(track);
    project.clips.push(clip);
    selectedClip=clip.id;
    selectedTrack=track.id;
  });
  if (!retainWorkspace && step!=='mix') setStep('edit');
  seek(clip.start);
  if (reveal) revealTrack(track.id,clip.start);
  return clip;
}

function snapTime(time,clipId) {
  const frameTime=Math.max(0,ms(Math.round(time/frame)*frame));
  if (!snap) return frameTime;
  const points=[0,elapsed,...project.markers.map(item=>item.time)];
  for (const clip of project.clips) if (clip.id!==clipId) points.push(clip.start,clip.start+clip.duration);
  const px=($('timeline-grid').clientWidth-150)/scaleSeconds;
  const tolerance=clamp(8/Math.max(1,px),.06,.35);
  const nearest=points.reduce((best,point)=>Math.abs(point-time)<Math.abs(best-time)?point:best,Infinity);
  return Math.abs(nearest-time)<=tolerance?ms(nearest):frameTime;
}
function position(node,time,duration) {
  node.style.setProperty('--clip-left',time / scaleSeconds * 100 + '%');
  if (duration != null) node.style.setProperty('--clip-width',duration / scaleSeconds * 100 + '%');
}
function renderTimeline() {
  const grid=$('timeline-grid'), zoom=Number($('zoom').value);
  scaleSeconds=Math.max(15,Math.ceil(sequenceEnd()/5)*5);
  grid.style.minWidth = Math.round(zoom*100)+'%';
  const content=document.createDocumentFragment();
  const ruler=make('div','ruler'), ticks=make('div','ruler-ticks');
  const tick=Math.max(1,Math.ceil(scaleSeconds/(10*zoom)));
  for (let time=0; time<scaleSeconds; time+=tick) {
    const mark=make('span','ruler-label',timecode(time).slice(0,5));
    position(mark,time); ticks.append(mark);
  }
  ticks.addEventListener('pointerdown',event=>{
    if (event.target.closest('button')) return;
    const rect=ticks.getBoundingClientRect();
    const scrub=ev=>seek((ev.clientX-rect.left)/rect.width*scaleSeconds);
    ticks.setPointerCapture(event.pointerId);
    scrub(event);
    ticks.onpointermove=scrub;
    ticks.onlostpointercapture=()=>{ticks.onpointermove=null;};
  });
  for (const cue of project.markers) {
    const pin=button('◆',()=>seek(cue.time),timecode(cue.time)+' · '+cue.label,'cue-pin');
    pin.ariaLabel=pin.title;
    position(pin,cue.time);
    ticks.append(pin);
  }
  ruler.append(make('div','ruler-head','TRACKS'),ticks);
  content.append(ruler);
  for (const track of project.tracks) {
    const row=make('div','track-row'), head=make('div','track-head'), lane=make('div','track-lane');
    row.dataset.kind=track.kind;
    row.dataset.track=track.id;
    row.classList.toggle('track-selected',selectedTrack===track.id);
    head.classList.toggle('active',selectedTrack===track.id);
    const name=button(track.name,()=>selectTrack(track),'Track controls for '+track.name,'track-name');
    const tools=make('div','track-controls');
    for (const [field,label,word] of [['muted','M','Mute'],['solo','S','Solo']]) {
      const toggle=button(label,()=>change(()=>{track[field]=!track[field];}),word+' '+track.name);
      toggle.setAttribute('aria-pressed',track[field]);
      toggle.ariaLabel=toggle.title;
      tools.append(toggle);
    }
    const indicator=make('span','track-kind',track.kind==='video'?'V':'A');
    indicator.title=track.kind==='video'?'Video track':'Audio track';
    head.append(indicator,name,tools);
    lane.addEventListener('pointerdown',event=>{
      if (event.target===lane) { selectTrack(track); seek(laneTime(event,lane)); }
    });
    lane.addEventListener('dragover',event=>{event.preventDefault();lane.classList.add('drop-target');});
    lane.addEventListener('dragleave',()=>lane.classList.remove('drop-target'));
    lane.addEventListener('drop',event=>{
      event.preventDefault();
      lane.classList.remove('drop-target');
      const asset=assets.get(event.dataTransfer.getData('text/vtx-asset'));
      const time=snapTime(laneTime(event,lane));
      if (asset) void place(asset,track.id,time,null,{findCompatible:true});
      else if (event.dataTransfer.files.length) void importFiles([...event.dataTransfer.files],{trackId:track.id,time});
    });
    if (!project.clips.some(clip=>clip.trackId===track.id)) {
      const blank=button('Add media',()=>{
        selectTrack(track);
        chooseFiles({trackId:track.id,time:elapsed});
      },'Add files to '+track.name,'lane-add');
      lane.append(blank);
    }
    for (const clip of project.clips.filter(item=>item.trackId===track.id)) {
      const asset=assets.get(clip.assetId);
      const node=make('div','clip');
      node.tabIndex=0; node.role='button';
      node.classList.toggle('selected',clip.id===selectedClip);
      node.dataset.kind=asset?.kind || track.kind;
      node.dataset.clip=clip.id;
      node.title=(asset?.name || 'Missing media')+' · '+timecode(clip.duration);
      node.ariaLabel=node.title;
      position(node,clip.start,clip.duration);
      const label=make('span','clip-label',asset?.name || 'Missing media');
      const length=make('small','clip-length',timecode(clip.duration).slice(0,5));
      if (asset?.kind==='audio' && resolveUrl(asset)) {
        const wave=make('canvas','waveform');
        wave.setAttribute('aria-hidden','true');
        node.append(wave);
        if (clip.reverse) wave.classList.add('reverse');
        requestAnimationFrame(()=>{ if(wave.isConnected) void drawWaveform(wave,asset,{...clip,duration:clip.duration*(clip.rate || 1)}); });
      }
      node.append(make('span','edge in'),label,length,make('span','edge out'));
      node.classList.toggle('pending-clip',localUploads.has(clip.assetId));
      for (const key of clip.keyframes || []) {
        if (key.time > clip.duration) continue;
        const diamond=make('span','clip-key','◆');
        diamond.title='Keyframe '+timecode(key.time);
        diamond.style.left=key.time/clip.duration*100+'%';
        node.append(diamond);
      }
      node.addEventListener('pointerdown',event=>dragClip(event,node,lane,clip));
      node.addEventListener('keydown',event=>{ if (event.key==='Enter') { event.stopPropagation();selectClip(clip); } });
      node.addEventListener('dblclick',()=>seek(clip.start));
      lane.append(node);
    }
    row.append(head,lane);
    content.append(row);
  }
  const overlay=make('div','playhead-area');
  playhead=make('div','playhead');
  overlay.append(playhead);
  content.append(overlay);
  grid.replaceChildren(content);
  const num=kind=>project.tracks.filter(track=>track.kind===kind).length;
  $('timeline-count').textContent=num('video')+' video · '+num('audio')+' audio · '+project.clips.length+(project.clips.length===1?' clip':' clips');
  updateTime();
}
function laneTime(event,lane) {
  const rect=lane.getBoundingClientRect();
  return Math.max(0,(event.clientX-rect.left)/rect.width*scaleSeconds);
}
function selectClip(clip) {
  selectedClip=clip.id;
  selectedTrack=clip.trackId;
  drawSelection();
  if (step!=='edit') setStep('edit');
  renderInspector();
  renderMix();
  rememberView();
}
function selectTrack(track) {
  selectedClip=null; selectedTrack=track.id;
  drawSelection();
  renderInspector();
  renderMix();
  rememberView();
  postRackState(true);
}
function drawSelection() {
  document.querySelectorAll('.clip').forEach(node=>node.classList.toggle('selected',node.dataset.clip===selectedClip));
  document.querySelectorAll('.track-row').forEach(node=>{
    const active=node.dataset.track===selectedTrack;
    node.classList.toggle('track-selected',active);
    node.querySelector('.track-head').classList.toggle('active',active);
  });
}
function offsetKeys(clip,offset) {
  if (!offset || !clip.keyframes?.length) return {};
  if (offset<0) return {keyframes:clip.keyframes.map(key=>({...key,time:ms(key.time-offset)}))};
  return {...keyframeValues(clip,offset),keyframes:clip.keyframes.filter(key=>key.time>offset).map(key=>({...key,time:ms(key.time-offset)}))};
}
function dragClip(event,node,lane,clip) {
  if (event.button!==0) return;
  event.preventDefault();
  selectClip(clip);
  node.focus({preventScroll:true});
  node.setPointerCapture(event.pointerId);
  const edge=event.target.classList.contains('edge') ? (event.target.classList.contains('in')?'in':'out') : '';
  const width=lane.clientWidth, x=event.clientX;
  let start=clip.start, duration=clip.duration, moved=false;
  const maximum=assets.get(clip.assetId)?.duration || Infinity, rate=clip.rate || 1;
  node.onpointermove=ev=>{
    if (Math.abs(ev.clientX-x)<3 && !moved) return;
    moved=true;
    const delta=(ev.clientX-x)*scaleSeconds/width;
    if (edge==='in') {
      start=clamp(snapTime(clip.start+delta,clip.id),Math.max(0,clip.start-(clip.reverse?maximum-clip.in-clip.duration*rate:clip.in)/rate),clip.start+clip.duration-frame);
      duration=clip.duration+clip.start-start;
    } else if (edge==='out') duration=clamp(snapTime(clip.start+clip.duration+delta,clip.id)-clip.start,frame,clip.reverse?(clip.in+clip.duration*rate)/rate:(maximum-clip.in)/rate);
    else start=snapTime(clip.start+delta,clip.id);
    position(node,start,duration);
  };
  node.onpointerup=ev=>{
    if (!moved) return;
    const destination=document.elementFromPoint(ev.clientX,ev.clientY)?.closest('.track-row')?.dataset.track;
    const track=project.tracks.find(item=>item.id===destination);
    change(()=>{
      if (edge==='in') {
        const offset=start-clip.start;
        Object.assign(clip,offsetKeys(clip,offset));
        if (!clip.reverse) clip.in=ms(clip.in+offset*rate);
      }
      if (edge==='out' && clip.reverse) clip.in=ms(clip.in+(clip.duration-duration)*rate);
      clip.start=ms(start);
      clip.duration=ms(duration);
      if (!edge && compatible(track,assets.get(clip.assetId) || {kind:'document'})) {
        clip.trackId=track.id; selectedTrack=track.id;
      }
    });
  };
  node.onpointercancel=()=>position(node,clip.start,clip.duration);
  node.onlostpointercapture=()=>{ node.onpointermove=null; node.onpointerup=null; };
}
function split() {
  const clip=project.clips.find(item=>item.id===selectedClip);
  if (!clip) { toast('Select a clip to split.'); return; }
  const offset=ms(elapsed-clip.start);
  if (offset < frame || offset > clip.duration-frame) { toast('Move the playhead inside the selected clip.'); return; }
  change(()=>{
    const sourceOffset=offset*(clip.rate || 1);
    const right={...clone(clip),...offsetKeys(clip,offset),id:uid(),start:ms(elapsed),in:clip.reverse?clip.in:ms(clip.in+sourceOffset),
      duration:ms(clip.duration-offset),fadeIn:0};
    if (clip.reverse) clip.in=ms(clip.in+right.duration*(clip.rate || 1));
    clip.duration=offset;
    clip.fadeOut=0;
    project.clips.push(right);
    selectedClip=right.id;
  });
}

function field(label,control) {
  const wrapper=make('label','field');
  wrapper.append(make('span',null,label),control);
  return wrapper;
}
function numeric(label,value,min,max,stepSize,update) {
  const input=Object.assign(make('input'),{type:'number',min,max,step:stepSize,value});
  input.addEventListener('change',()=>{
    if (Number.isFinite(input.valueAsNumber)) update(clamp(input.valueAsNumber,min,max));
    else input.value=value;
  });
  return field(label,input);
}
function choice(label,entries,value,update) {
  const control=select(entries,value);
  control.addEventListener('change',()=>update(control.value));
  return field(label,control);
}
function textField(label,value,update,limit=100) {
  const input=Object.assign(make('input'),{type:'text',value,maxLength:limit});
  input.addEventListener('change',()=>update(input.value.trim()));
  return field(label,input);
}
function group(title,...fields) {
  const wrapper=make('section','inspector-group');
  const controls=make('div','control-grid'); controls.append(...fields);
  wrapper.append(make('h3',null,title),controls);
  return wrapper;
}
function actions(...nodes) { const row=make('div','dialog-actions'); row.append(...nodes); return row; }
function section(title,...children) { const node=make('section','step-card'); node.append(make('h2',null,title),...children); return node; }
function dialogText(title,message) { return showDialog(title,make('p',null,message)); }
function showDialog(title,...nodes) {
  $('dialog-content').replaceChildren(make('h2',null,title),...nodes);
  if (!$('dialog').open) $('dialog').showModal();
}
function closeDialog() { if ($('dialog').open) $('dialog').close(); }
function removeClip() {
  if (!selectedClip) return;
  change(()=>{ project.clips = project.clips.filter(clip=>clip.id!==selectedClip); selectedClip=null; });
}
function renderInspector() {
  const wrapper=make('div','inspector-body');
  const clip=project.clips.find(item=>item.id===selectedClip);
  const track=project.tracks.find(item=>item.id===selectedTrack);
  $('selection-type').textContent=clip?'Clip':track?'Track':'';
  $('keyframe').disabled=!clip;
  if (!clip && !track) {
    wrapper.append(make('p','empty','Select a clip or track to open its controls.'));
    $('inspector').replaceChildren(wrapper);
    return;
  }
  if (!clip) {
    const roles=[['','General'],['dialogue','Dialogue'],['music','Music'],['foley','Foley'],['effects','Sound effects'],['ambience','Ambience']];
    wrapper.append(group('Track controls',
      textField('Track name',track.name,name=>{if(name) change(()=>{track.name=name;});}),
      ...(track.kind==='audio' ? [choice('Track role',roles,track.role || '',value=>change(()=>{track.role=value;}))] : []),
      numeric('Gain',track.gain,0,3,.05,value=>change(()=>{track.gain=value;})),
      numeric('Pan',track.pan,-1,1,.05,value=>change(()=>{track.pan=value;}))),
      actions(button('Move up',()=>moveTrack(track,-1)),button('Move down',()=>moveTrack(track,1))),
      actions(button('Export track WAV',()=>void renderFile('wav',{trackId:track.id})),button('Remove track',()=>removeTrack(track))));
    $('inspector').replaceChildren(wrapper);
    return;
  }
  const asset=assets.get(clip.assetId);
  const picture=track?.kind==='video';
  const sourceDuration=asset?.duration || 21600, rate=clip.rate || 1;
  const update=(name,value)=>change(()=>{clip[name]=value;});
  wrapper.append(make('h3','clip-title',asset?.name || 'Media unavailable'),group('Trim & placement',
    numeric('Timeline start (s)',clip.start,0,21600,.001,value=>update('start',ms(value))),
    numeric('Source in (s)',clip.in,0,Math.max(0,sourceDuration-frame),.001,value=>change(()=>{
      const delta=(value-clip.in)/rate;
      Object.assign(clip,offsetKeys(clip,delta));
      clip.in=ms(value); clip.duration=ms(Math.min(clip.duration,(sourceDuration-clip.in)/rate));
    })),
    numeric('Duration (s)',clip.duration,frame,Math.max(frame,(sourceDuration-clip.in)/rate),.001,value=>update('duration',ms(value))),
    numeric('Speed',rate,.25,4,.05,value=>change(()=>{
      clip.duration=ms(Math.min(clip.duration*rate/value,(sourceDuration-clip.in)/value));
      if (clip.keyframes) clip.keyframes.forEach(key=>{key.time=ms(key.time*rate/value);});
      clip.rate=value;
    })),
    numeric('Fade in (s)',clip.fadeIn,0,clip.duration,.05,value=>update('fadeIn',value)),
    numeric('Fade out (s)',clip.fadeOut,0,clip.duration,.05,value=>update('fadeOut',value))));
  const reverse=Object.assign(make('input'),{type:'checkbox',checked:!!clip.reverse});
  reverse.addEventListener('change',()=>update('reverse',reverse.checked));
  wrapper.append(group('Sound',
    numeric('Gain',clip.gain,0,3,.05,value=>update('gain',value)),
    numeric('Pan',clip.pan,-1,1,.05,value=>update('pan',value)),
    choice('Effect',effects,clip.effect,value=>update('effect',value)),
    numeric('Effect strength',clip.intensity ?? .65,0,1,.05,value=>update('intensity',value)),
    ...(asset?.kind==='audio' ? [field('Reverse audio',reverse)] : [])));
  if (picture) {
    const flip=make('input'); flip.type='checkbox'; flip.checked=!!clip.flip;
    flip.addEventListener('change',()=>update('flip',flip.checked));
    wrapper.append(group('Picture',
      choice('Cinematic look',looks,clip.look,value=>update('look',value)),
      numeric('Opacity',clip.opacity ?? 1,0,1,.05,value=>update('opacity',value)),
      numeric('Scale',clip.scale ?? 1,.25,3,.05,value=>update('scale',value)),
      numeric('X position (%)',clip.positionX ?? 0,-150,150,1,value=>update('positionX',value)),
      numeric('Y position (%)',clip.positionY ?? 0,-150,150,1,value=>update('positionY',value)),
      field('Flip horizontally',flip)));
  }
  const keybar=actions(button('◆ At playhead',()=>editKeyframe(clip,picture),'Add or edit a keyframe','primary'));
  const keys=make('div','keyframe-list');
  for (const key of clip.keyframes || []) {
    if (key.time>clip.duration) continue;
    keys.append(button('◆ '+timecode(key.time),()=>{
      seek(clip.start+key.time);
      editKeyframe(clip,picture,key.time);
    }));
  }
  keybar.append(keys);
  wrapper.append(group('Keyframes',keybar),
    actions(button('Duplicate clip',()=>change(()=>{
      const copy={...clone(clip),id:uid(),start:ms(clip.start+clip.duration)};
      project.clips.push(copy); selectedClip=copy.id;
    })),...(picture && asset?.kind==='video' ? [button('Separate source audio',()=>separateAudio(clip))] : []),
    button('Remove clip',removeClip)));
  const groups=[...wrapper.querySelectorAll('.inspector-group')];
  const titles=groups.map(item=>item.querySelector('h3').textContent);
  if (!titles.includes(inspectorTab)) inspectorTab=titles[0];
  function chooseInspector(value) {
    inspectorTab=value;
    for (let i=0;i<groups.length;i++) groups[i].hidden=titles[i]!==value;
  }
  const tabs=choice('Clip controls',titles.map(title=>[title,title]),inspectorTab,chooseInspector);
  wrapper.children[0].after(tabs);
  chooseInspector(inspectorTab);
  $('inspector').replaceChildren(wrapper);
}
function editKeyframe(clip,picture,at=ms(elapsed-clip.start)) {
  if (at<0 || at>clip.duration) { toast('Set the playhead within the selected clip first.'); return; }
  const flattened=keyframeValues(clip,at);
  const data={time:at,gain:flattened.gain};
  if (picture) Object.assign(data,{opacity:flattened.opacity,scale:flattened.scale,positionX:flattened.positionX,positionY:flattened.positionY});
  const controls=Object.entries(data).filter(([key])=>key!=='time').map(([key,value])=>{
    const specs={gain:['Gain',0,3,.05],opacity:['Opacity',0,1,.05],scale:['Scale',.25,3,.05],
      positionX:['X position (%)',-150,150,1],positionY:['Y position (%)',-150,150,1]}[key];
    const fieldNode=numeric(specs[0],value,...specs.slice(1),number=>{data[key]=number;});
    fieldNode.dataset.key=key; return fieldNode;
  });
  const save=button('Set keyframe',()=>{
    for (const fieldNode of controls) {
      const input=fieldNode.querySelector('input'), number=input.valueAsNumber;
      if (Number.isFinite(number)) data[fieldNode.dataset.key]=clamp(number,Number(input.min),Number(input.max));
    }
    change(()=>{
      clip.keyframes=[...(clip.keyframes || []).filter(key=>key.time!==at),data].sort((a,b)=>a.time-b.time);
    });
    closeDialog();
  },null,'primary');
  const acts=actions(save);
  if (clip.keyframes?.some(key=>key.time===at)) acts.prepend(button('Remove keyframe',()=>{
    change(()=>{clip.keyframes=clip.keyframes.filter(key=>key.time!==at);});
    closeDialog();
  }));
  showDialog('Keyframe · '+timecode(at)+' in clip',group('Animated properties',...controls),acts);
}
function moveTrack(track,direction) {
  const at=project.tracks.indexOf(track);
  if (at+direction<0 || at+direction>=project.tracks.length) return;
  change(()=>{project.tracks.splice(at,1);project.tracks.splice(at+direction,0,track);});
}
function removeTrack(track) {
  const total=project.clips.filter(clip=>clip.trackId===track.id).length;
  showDialog('Remove '+track.name+'?',make('p',null,total?total+' clips will also be removed. You can undo the edit.':'You can undo this edit.'),
    actions(button('Remove track',()=>{
      change(()=>{
        project.tracks=project.tracks.filter(item=>item.id!==track.id);
        project.clips=project.clips.filter(clip=>clip.trackId!==track.id);
        selectedTrack=null;
      });
      closeDialog();
    },null,'primary')));
}
function trackName(kind) {
  const base=kind==='video'?'Video':'Audio';
  let number=1;
  const names=new Set(project.tracks.map(track=>track.name.toLowerCase()));
  while (names.has((base+' '+number).toLowerCase())) number++;
  return base+' '+number;
}
function addTrack(kind) {
  const track=makeTrack(trackName(kind),kind);
  change(()=>{
    insertTrack(track); selectedTrack=track.id; selectedClip=null;
  });
  revealTrack(track.id);
  toast(track.name+' added.');
  return track;
}
async function separateAudio(clip) {
  const source=assets.get(clip.assetId), owner=project.id;
  if (!source || !engine.extractAudio) return;
  const duration=clip.duration*(clip.rate || 1);
  showDialog('Separating source audio',make('p',null,source.name));
  try {
    const wave=await engine.extractAudio(source,{in:clip.in,duration});
    if (project.id!==owner || !project.clips.includes(clip)) throw new Error('Open the original clip to separate its audio.');
    const stamp=new Date().toISOString().slice(11,23).replaceAll(':','-');
    const staged=await stage(new File([wave],safeName(source.name.replace(/\.[^.]+$/,''))+' - audio '+stamp+'.wav',{type:'audio/wav'}),duration);
    if (project.id!==owner || !project.clips.includes(clip)) { void transfer(staged.id); return; }
    const track=makeTrack(trackName('audio'),'audio');
    change(()=>{
      insertTrack(track);
      const copy={...clone(clip),id:uid(),assetId:staged.id,trackId:track.id,in:0,look:'original',gain:clip.gain || 1,
        keyframes:clip.keyframes?.filter(key=>Number.isFinite(key.gain)).map(({time,gain})=>({time,gain}))};
      clip.gain=0;
      if (clip.keyframes) clip.keyframes.forEach(key=>{ if ('gain' in key) key.gain=0; });
      project.clips.push(copy);
      selectedTrack=track.id;
      selectedClip=copy.id;
    });
    closeDialog();
    revealTrack(track.id,clip.start);
    await transfer(staged.id);
  } catch(error) { dialogText('Source audio could not be separated',error.message); }
}
function cueDialog(existing) {
  const name=Object.assign(make('input'),{value:existing?.label || '',placeholder:'Footstep, music in, picture cut…',maxLength:140});
  const time=Object.assign(make('input'),{type:'number',step:.001,min:0,max:21600,value:existing?.time ?? ms(elapsed)});
  const save=button(existing?'Save cue':'Add cue',()=>{
    if (!name.value.trim()) { name.focus(); return; }
    if (!Number.isFinite(time.valueAsNumber)) return;
    change(()=>{
      const cue={id:existing?.id || uid(),time:ms(clamp(time.valueAsNumber,0,21600)),label:name.value.trim()};
      project.markers=[...project.markers.filter(item=>item.id!==cue.id),cue].sort((a,b)=>a.time-b.time);
    });
    closeDialog();
  },null,'primary');
  const acts=actions(save);
  if (existing) acts.prepend(button('Remove cue',()=>{
    change(()=>{project.markers=project.markers.filter(cue=>cue.id!==existing.id);});
    closeDialog();
  }));
  showDialog(existing?'Edit cue':'Cue at '+timecode(elapsed),field('Cue label',name),field('Timeline time (s)',time),acts);
  name.focus();
  name.addEventListener('keydown',event=>{if(event.key==='Enter') save.click();});
}
function setStep(value) {
  if (!['edit','mix','classic'].includes(value)) value='edit';
  if (step==='classic' && value!=='classic') postRack('vtx-rack:stop');
  step=value;
  document.body.dataset.step=value;
  $('inspector-panel').hidden=value!=='edit';
  $('mixer').hidden=value!=='mix';
  $('classic-panel').hidden=value!=='classic';
  document.querySelectorAll('[data-workspace]').forEach(tab=>{
    if (tab.dataset.workspace===value) tab.setAttribute('aria-current','page');
    else tab.removeAttribute('aria-current');
  });
  if (value==='mix') { renderMix(); void enumerateInputs(); }
  if (value==='classic') { attachClassic(); postRackState(true); }
  rememberView();
}
function openUtility(type) {
  utility=type;
  renderStep();
  if (!$('utility').open) $('utility').showModal();
}
function renderStep() {
  if (utility!=='deliver' && utility!=='cues') return;
  const panel=$('step-panel');
  if (utility==='cues') {
    const notes=Object.assign(make('textarea'),{rows:7,value:project.notes || '',placeholder:'Scene intentions, Foley notes, revision details…',maxLength:20000});
    notes.addEventListener('change',()=>change(()=>{project.notes=notes.value;},{draw:false}));
    const list=make('div','cue-list');
    for (const cue of project.markers) {
      const row=make('div','cue-row');
      row.append(button(timecode(cue.time),()=>{$('utility').close();seek(cue.time);},'Jump to '+cue.label),
        make('span',null,cue.label),button('Edit',()=>cueDialog(cue),'Edit '+cue.label));
      list.append(row);
    }
    if (!project.markers.length) list.append(make('p','empty','No cues in this sequence.'));
    const refs=make('div','cue-list');
    for (const asset of [...assets.values()].filter(item=>item.kind==='document' && bearing.has(item.id))) {
      refs.append(link(asset.name,resolveUrl(asset) || asset.url));
    }
    const cards=[section('Cue sheet',actions(button('Add cue at playhead',()=>cueDialog(),null,'primary'),
      button('Download cue CSV',downloadCues)),list),section('Project notes',field('Notes',notes))];
    if (project.clips.some(clip=>bearing.has(clip.assetId))) cards.push(section('Bearing production references',refs,link('Original production pack ↗',bearingFolderUrl)));
    panel.replaceChildren(...cards);
    return;
  }
  const resolution=select([['1280','HD · 1280×720'],['1920','Full HD · 1920×1080'],['854','540p proxy · 854×480']],'1280');
  const rate=select([['24','24 fps'],['25','25 fps'],['30','30 fps'],['60','60 fps']],'30');
  const format=select([['auto','Auto · MP4 preferred'],['mp4','MP4'],['webm','WebM']],'auto');
  const wavTrack=select([['','Full stereo mix'],...project.tracks.map(track=>[track.id,track.name])],'');
  const filename=Object.assign(make('input'),{value:project.name,placeholder:'Export filename',maxLength:100});
  const saveLink=Object.assign(make('input'),{type:'url',value:project.descriptUrl || '',placeholder:'https://web.descript.com/…'});
  const open=link('Open in Descript ↗',validateDescriptUrl(project.descriptUrl) || descriptHome);
  saveLink.addEventListener('change',()=>{
    const value=saveLink.value.trim(), parsed=validateDescriptUrl(value);
    if (value && !parsed) { toast('Paste a Descript project link from web.descript.com.'); return; }
    change(()=>{project.descriptUrl=parsed || '';},{draw:false});
    open.href=parsed || descriptHome;
  });
  const chooseImport=Object.assign(make('input'),{type:'file',accept:'.json,application/json',hidden:true});
  chooseImport.addEventListener('change',()=>void importProject(chooseImport.files[0]));
  panel.replaceChildren(
    section('Video',make('p',null,'The export runs in real time. Keep this tab visible. Available formats depend on your browser.'),
      field('Filename',filename),field('Resolution',resolution),field('Frame rate',rate),field('Video format',format),
      actions(button('Render video',()=>void renderFile('video',{width:+resolution.value,height:{854:480,1280:720,1920:1080}[resolution.value],fps:+rate.value,format:format.value},filename.value),null,'primary'))),
    section('Audio',make('p',null,'48 kHz stereo WAV for the full mix or an individual timeline track.'),
      field('Audio source',wavTrack),actions(button('Export WAV',()=>void renderFile('wav',{trackId:wavTrack.value || undefined},filename.value),null,'primary'))),
    section('Project files',actions(button('Download project JSON',saveProjectFile),button('Import project JSON',()=>chooseImport.click()),button('Download cue CSV',downloadCues)),chooseImport),
    section('Descript',make('p',null,'Open your Descript project and use the handoff brief to share the cue timings, notes, and Drive source links with Underlord.'),
      field('Descript project link',saveLink),actions(open,button('Copy handoff brief',copyDescript),button('Download brief',()=>downloadBlob(new Blob([formatDescriptBrief(project,assets)],{type:'text/plain'}),safeName(project.name)+'-Descript.txt')))));
}
function chooseFiles(target) {
  importTarget=target;
  $('files').click();
}

const toDb = gain => gain <= .0001 ? -80 : Math.round(20*Math.log10(gain)*10)/10;
const fromDb = gain => gain <= -80 ? 0 : Math.pow(10,clamp(gain,-80,18)/20);
function toggleState(text,pressed,fn,title) {
  const node=button(text,fn,title);
  node.setAttribute('aria-pressed',pressed);
  return node;
}
function mixChange(update) {
  const resume=playing, at=sourceOpen?.at ?? elapsed;
  change(update);
  if (resume) void startPlayback(at);
}
function renderMix() {
  if (step!=='mix') return;
  const recording=recordState || captureBusy;
  const panel=$('mixer');
  const head=make('div','panel-head'); head.append(make('h2',null,'Mixer'));
  const targets=project.tracks.filter(track=>track.kind==='audio');
  const selected=targets.find(track=>track.id===selectedTrack) || targets[0];
  const targetInput=select(targets.length?targets.map(track=>[track.id,track.name]):[['','Create an audio track']],selected?.id || '');
  targetInput.disabled=!!recording;
  targetInput.addEventListener('change',()=>{ const track=targets.find(item=>item.id===targetInput.value); if(track) selectTrack(track); });
  const device=select([['','System default'],...recordingDevices.map((input,i)=>[input.deviceId,input.label || 'Input '+(i+1)])],recordingInput);
  device.disabled=!!recording;
  device.addEventListener('change',()=>{recordingInput=device.value;local.set('input',recordingInput);});
  const levels=make('div','capture-level');
  const meter=make('meter'); meter.min=-60; meter.max=0; meter.low=-42; meter.high=-6; meter.optimum=-16; meter.value=-60; meter.setAttribute('aria-label','Microphone level in decibels');
  meter.id='input-level';
  levels.append(meter,make('span',null,'Input level'));
  const perform=recordState ? (recordState.waiting ? 'Cancel armed take' : '■ Finish take') : captureBusy ? 'Opening input…' : '● Record take';
  const recordButton=button(perform,()=>void toggleRecording(selected?.id),null,recordState?'record':'primary record');
  recordButton.disabled=captureBusy && !recordState;
  recordButton.setAttribute('aria-pressed',!!recordState);
  const tools=make('div','recording-deck');
  tools.append(field('Input',device),field('Target track',targetInput),levels,
    actions(recordButton),
    make('small','record-status',recordState?(recordState.waiting?'Preparing transport…':'Recording against picture'):'Starts at the playhead. Use headphones when recording against playback.'));
  const list=make('div','mix-channels');
  for (const track of project.tracks) {
    const row=make('section','mix-channel');
    row.dataset.kind=track.kind;
    row.classList.toggle('active',track.id===selectedTrack);
    const controls=make('div','mix-channel-controls');
    const gain=Object.assign(make('input'),{type:'range',min:-60,max:9.5,step:.5,value:clamp(toDb(track.gain),-60,9.5)});
    gain.setAttribute('aria-label',track.name+' level');
    const amount=make('output','mix-db',toDb(track.gain)+' dB');
    gain.addEventListener('input',()=>{amount.value=gain.value+' dB';});
    gain.addEventListener('change',()=>mixChange(()=>{track.gain=fromDb(Number(gain.value));}));
    controls.append(gain,amount,toggleState('M',track.muted,()=>mixChange(()=>{track.muted=!track.muted;}),'Mute '+track.name),
      toggleState('S',track.solo,()=>mixChange(()=>{track.solo=!track.solo;}),'Solo '+track.name));
    const pan=Object.assign(make('input'),{type:'range',min:-1,max:1,step:.05,value:track.pan || 0});
    pan.setAttribute('aria-label',track.name+' pan');
    pan.addEventListener('change',()=>mixChange(()=>{track.pan=Number(pan.value);}));
    const title=button(track.name,()=>{selectTrack(track);revealTrack(track.id);},'Select '+track.name,'mix-channel-name');
    row.append(title,controls,field('Pan',pan));
    list.append(row);
  }
  if (!project.tracks.length) list.append(make('p','empty','Add a track to start mixing.'));
  const channel=project.tracks.find(track=>track.id===selectedTrack);
  if (!channel) { panel.replaceChildren(head,tools,list); return; }
  const processing=channel.processing || {};
  const update=(key,value)=>mixChange(()=>{channel.processing={...channel.processing,[key]:value};});
  const strip=make('details','channel-processing');
  strip.open=!!channel.processing;
  strip.append(make('summary',null,channel.name+' · EQ & dynamics'),
    group('Channel processing',
      numeric('High-pass (Hz)',processing.highPass ?? 0,0,240,1,value=>update('highPass',value)),
      numeric('Low (dB)',processing.low ?? 0,-18,18,.5,value=>update('low',value)),
      numeric('Mid (dB)',processing.mids ?? 0,-18,18,.5,value=>update('mids',value)),
      numeric('High (dB)',processing.high ?? 0,-18,18,.5,value=>update('high',value)),
      numeric('Threshold (dB)',processing.threshold ?? -18,-60,0,1,value=>update('threshold',value)),
      numeric('Compression ratio',processing.ratio ?? 1,1,12,.25,value=>update('ratio',value))),
    button('Reset channel processing',()=>mixChange(()=>{delete channel.processing;})));
  panel.replaceChildren(head,tools,list,strip);
}
async function enumerateInputs() {
  try {
    const inputs=(await navigator.mediaDevices?.enumerateDevices() || []).filter(device=>device.kind==='audioinput' && device.deviceId && device.deviceId!=='default');
    if (JSON.stringify(inputs.map(x=>[x.deviceId,x.label]))===JSON.stringify(recordingDevices.map(x=>[x.deviceId,x.label]))) return;
    recordingDevices=inputs;
    if (recordingInput && !inputs.some(input=>input.deviceId===recordingInput)) recordingInput='';
    renderMix();
  } catch {}
}

function attachClassic() {
  $('classic-context').textContent='Sound design';
  if (classicProjectId===project.id) return;
  classicReady=false;
  classicCommand=null;
  classicProjectId=project.id;
  $('rack-status').textContent='Loading tools…';
  $('classic-frame').src='/classic?embedded=1&rack=1&project='+encodeURIComponent(project.id);
}
function postRack(type,payload={}) {
  if (!classicReady || classicProjectId!==project.id) return;
  $('classic-frame').contentWindow.postMessage({type,projectId:project.id,...payload},location.origin);
}
function postRackState(force=false) {
  if (!classicReady || step!=='classic') return;
  const now=performance.now();
  if (!force && now-lastRackUpdate<150) return;
  lastRackUpdate=now;
  postRack('vtx-rack:state',{time:elapsed,duration:sequenceEnd(),playing:playing && !sourceOpen,selectedTrackId:selectedTrack});
}
function postClassic(type,payload={}) {
  if (!legacyFrame || classicCommand) return;
  const requestId=uid();
  const ticket={requestId,projectId:project.id};
  classicCommand=ticket;
  legacyFrame.contentWindow.postMessage({type,requestId,...payload},location.origin);
  setTimeout(()=>{
    if (classicCommand!==ticket) return;
    classicCommand=null;
    toast('The saved Classic session is still processing. Check its status before retrying.');
  },60000);
}
function openLegacy() {
  engine.pause();
  const panel=$('step-panel');
  const frame=Object.assign(make('iframe','legacy-frame'),{title:'Saved Classic session',src:'/classic?embedded=1&project='+encodeURIComponent(project.id),allow:'autoplay; microphone; fullscreen'});
  legacyFrame=frame;
  classicCommand=null;
  const arrangement=button('Recover editable tracks',()=>postClassic('vtx-classic:arrangement'));
  const mix=button('Recover rendered mix',()=>postClassic('vtx-classic:mix'));
  arrangement.disabled=mix.disabled=true;
  frame.addEventListener('load',()=>{arrangement.disabled=mix.disabled=false;});
  panel.replaceChildren(section('Saved Classic session',actions(arrangement,mix,link('Standalone Classic projects ↗','/classic'))),frame);
  utility='legacy';
  $('utility').showModal();
}
async function getClassicResult(data,destination=project.id) {
  if (!data.ok && data.type==='vtx-classic:result') { toast(data.error || 'Audio Workbench could not finish.'); return; }
  await refreshAssets().catch(()=>{});
  if (project.id!==destination) return;
  if (Array.isArray(data.tracks) && data.tracks.length) {
    let added=0, last;
    change(()=>{
      for (const row of data.tracks) {
        const track={...makeTrack(row.name || trackName('audio'),'audio'),gain:fromDb(Number(row.gain ?? 0)),
          pan:clamp(Number(row.pan)||0,-1,1),muted:!!row.muted,solo:!!row.solo};
        const clips=[];
        for (const item of row.clips || []) {
          const asset=assets.get(item.assetId);
          const values=[item.start,item.offset,item.duration];
          if (!asset || asset.kind!=='audio' || !values.every(value=>Number.isFinite(value)&&value>=0) || !item.duration) continue;
          clips.push({id:uid(),trackId:track.id,assetId:asset.id,start:item.start,in:item.offset,duration:item.duration,
            gain:fromDb(Number(item.gain ?? 0)),pan:clamp(Number(item.pan)||0,-1,1),fadeIn:Number(item.fadeIn)||0,
            fadeOut:Number(item.fadeOut)||0,look:'original',effect:'dry',intensity:.65,rate:clamp(Number(item.rate)||1,.25,4),
            reverse:!!item.reverse,muted:!!item.muted});
        }
        if (!clips.length) continue;
        insertTrack(track);
        project.clips.push(...clips);
        added+=clips.length;
        last=track.id;
      }
      if (last) { selectedTrack=last; selectedClip=null; }
    });
    if (added) { $('utility').close(); setStep('edit'); revealTrack(last); toast(added+(added===1?' audio clip recovered.':' audio clips recovered.')); }
    else toast('The Workbench has no available audio clips.');
    return;
  }
  const sources=(data.assetIds || []).map(id=>assets.get(id)).filter(asset=>asset?.kind==='audio');
  if (!sources.length) { toast(data.missing?.length?'Some source files still need to sync.':'No audio was returned from the Workbench.'); return; }
  const track=addTrack('audio');
  let at=data.mode==='mix' ? 0 : elapsed;
  for (const asset of sources) {
    const clip=await place(asset,track.id,at,null,{retainWorkspace:true});
    if (clip) at+=clip.duration;
  }
  $('utility').close();
  setStep('edit');
  revealTrack(track.id);
  toast(sources.length+(sources.length===1?' audio file':' audio files')+' added to the sequence.');
}
async function extractSound(asset,from,to) {
  if (!engine.extractAudio) return;
  const at=Number(from)||0;
  showDialog('Extracting source audio',make('p',null,asset.name));
  try {
    const wave=await engine.extractAudio(asset,{in:at,duration:to>at?to-at:undefined});
    const file=new File([wave],safeName(asset.name.replace(/\.[^.]+$/,''))+' - audio.wav',{type:'audio/wav'});
    const item=await stage(file);
    if (!await transfer(item.id)) throw new Error('Audio is prepared. Retry saving it from the media library.');
    pingClassic();
    closeDialog();
    toast('Extracted audio is now available in the shared library.');
  } catch (error) { dialogText('Audio extraction could not finish',error.message); }
}
window.addEventListener('message',event=>{
  if (event.origin!==location.origin) return;
  const data=event.data;
  if (!data || typeof data.type!=='string' || (data.projectId && data.projectId!==project.id)) return;
  if (legacyFrame && event.source===legacyFrame.contentWindow) {
    if (data.type==='vtx-classic:result' && data.requestId===classicCommand?.requestId) {
      const destination=classicCommand.projectId;
      classicCommand=null;
      void getClassicResult(data,destination);
    } else if (data.type==='vtx-classic:handoff') void getClassicResult(data,project.id);
    return;
  }
  if (event.source!==$('classic-frame').contentWindow || project.id!==classicProjectId) return;
  if (data.type==='vtx-rack:ready') { classicReady=true; $('rack-status').textContent='';postRackState(true); }
  else if (data.type==='vtx-rack:audition') engine.pause();
  else if (data.type==='vtx-classic:catalog') void refreshAssets().catch(()=>{});
  else if (data.type==='vtx-rack:place' && typeof data.assetId==='string') {
    const destination=project.id;
    const at=elapsed;
    void refreshAssets().then(async()=>{
      if (project.id!==destination) return;
      const asset=assets.get(data.assetId);
      if (asset?.kind!=='audio') return;
      const result=await place(asset,selectedTrack,at,null,{findCompatible:true,retainWorkspace:true});
      if (result) toast('Sound added at '+timecode(at)+'.');
    }).catch(error=>toast(error.message));
  }
});
function safeName(name) { return (name || project.name || 'VTX export').trim().replace(/[<>:"/\\|?*\x00-\x1f]/g,'-').slice(0,120) || 'VTX export'; }
function textDownload(text,filename,type) { downloadBlob(new Blob([text],{type}),filename); }
function downloadCues() { textDownload(formatCueCsv(project,assets),safeName(project.name)+'-cues.csv','text/csv;charset=utf-8'); }
function saveProjectFile() { textDownload(JSON.stringify({format:'vtx-studio',version:1,project},null,2),safeName(project.name)+'.vtx.json','application/json'); }
async function importProject(file) {
  if (!file) return;
  try {
    const data=JSON.parse(await file.text());
    if (data.format!=='vtx-studio' || !validProject(data.project)) throw new Error('Choose a VTX Studio project JSON. For the original version, use Import project in Classic Producer.');
    await createProject({...data.project,id:uid()});
  } catch (error) { toast(error.message); }
}
function validProject(data) {
  return data && typeof data.name==='string' && data.name.length<=150 && data.name.length>0 &&
    Number.isFinite(data.duration) && data.duration>=0 && data.duration<=21600 &&
    Array.isArray(data.tracks) && data.tracks.length<=150 && data.tracks.every(track=>typeof track?.id==='string' && typeof track.name==='string' && ['video','audio'].includes(track.kind)) &&
    Array.isArray(data.clips) && data.clips.length<=4000 && data.clips.every(clip=>typeof clip?.id==='string' && typeof clip.assetId==='string' && data.tracks.some(track=>track.id===clip.trackId) && [clip.start,clip.in,clip.duration].every(value=>Number.isFinite(value) && value>=0 && value<=21600) && (!clip.keyframes || Array.isArray(clip.keyframes) && clip.keyframes.every(key=>Number.isFinite(key?.time) && key.time>=0))) &&
    Array.isArray(data.markers) && data.markers.length<=4000 && data.markers.every(cue=>Number.isFinite(cue?.time) && cue.time>=0 && cue.time<=21600 && typeof cue.label==='string');
}
async function copyDescript() {
  const value=formatDescriptBrief(project,assets);
  try { await navigator.clipboard.writeText(value); toast('Descript handoff brief copied.'); }
  catch { const area=Object.assign(make('textarea'),{value,rows:12,readOnly:true}); showDialog('Descript handoff brief',area); area.select(); }
}
async function renderFile(kind,options,name) {
  if (exporting) return;
  if (!project.clips.length) { toast('Add clips before exporting.'); return; }
  const needs=project.clips.filter(clip=>(!options?.trackId || options.trackId===clip.trackId) && !resolveUrl(assets.get(clip.assetId)));
  if (needs.length) { toast('Reconnect missing media before exporting.'); return; }
  stopSource();
  engine.pause();
  const status=make('p',null,kind==='video'?'Rendering video in real time. Keep this tab visible.':'Mixing audio to a 48 kHz WAV.');
  showDialog('Export in progress',status);
  try {
    const blob=kind==='video' ? await engine.exportVideo(options) : await engine.exportWave(options);
    const extension=kind==='wav' ? 'wav' : blob.type.includes('mp4') ? 'mp4' : 'webm';
    const track=options?.trackId ? project.tracks.find(item=>item.id===options.trackId)?.name : '';
    const filename=safeName(name)+(track?'-'+safeName(track):'')+'.'+extension;
    showDialog('Export ready',make('p',null,filename),actions(button('Download',()=>downloadBlob(blob,filename),null,'primary'),button('Done',closeDialog)));
  } catch(error) { dialogText('Export could not finish',error.message); }
}

function stopInputMeter() {
  if (!captureMeter) return;
  cancelAnimationFrame(captureMeter.id);
  void captureMeter.context.close().catch(()=>{});
  captureMeter=null;
}
function startInputMeter(stream) {
  const Audio=window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  try {
    const context=new Audio();
    const analyser=context.createAnalyser();
    context.createMediaStreamSource(stream).connect(analyser);
    const samples=new Float32Array(analyser.fftSize);
    const meterState={context,id:0};
    captureMeter=meterState;
    const draw=()=>{
      if (captureMeter!==meterState) return;
      analyser.getFloatTimeDomainData(samples);
      let peak=0;
      for (const sample of samples) peak=Math.max(peak,Math.abs(sample));
      const view=$('input-level');
      if (view) view.value=Math.max(-60,toDb(peak));
      meterState.id=requestAnimationFrame(draw);
    };
    void context.resume().catch(()=>{});
    draw();
  } catch {}
}
async function toggleRecording(targetId) {
  if (recordState) {
    const state=recordState;
    if (state.recorder.state==='recording') state.recorder.stop();
    else if (state.waiting) {
      recordState=null;
      state.stream.getTracks().forEach(track=>track.stop());
      stopInputMeter(); engine.pause(); renderMix();
    }
    return;
  }
  if (captureBusy) return;
  if (!window.MediaRecorder || !navigator.mediaDevices?.getUserMedia) { toast('Microphone recording is unavailable in this browser.'); return; }
  stopSource();
  captureBusy=true;
  renderMix();
  let stream;
  try {
    stream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,autoGainControl:false,noiseSuppression:false,
      ...(recordingInput?{deviceId:{exact:recordingInput}}:{})}});
    const recorder=new MediaRecorder(stream), chunks=[];
    const initial=ms(elapsed);
    const state={recorder,stream,start:initial,waiting:true,clock:0,owner:project.id,targetId};
    recordState=state;
    renderMix();
    startInputMeter(stream);
    void enumerateInputs();
    recorder.ondataavailable=event=>{if(event.data.size) chunks.push(event.data);};
    recorder.onstop=async()=>{
      stream.getTracks().forEach(track=>track.stop());
      recordState=null;
      stopInputMeter();
      engine.pause();
      renderMix();
      const duration=Math.max(frame,(performance.now()-state.clock)/1000);
      const type=recorder.mimeType.split(';')[0] || 'audio/webm';
      const file=new File(chunks,'Take '+new Date().toISOString().replace(/[:.]/g,'-')+(type.includes('mp4')?'.m4a':type.includes('ogg')?'.ogg':'.webm'),{type});
      if (!file.size) { toast('No audio was captured.'); return; }
      const asset=await stage(file,duration);
      if (state.owner===project.id) await place(asset,state.targetId,state.start,null,{findCompatible:true,retainWorkspace:true});
      const saved=await transfer(asset.id);
      if (saved) { pingClassic(); toast('Take saved to the shared library.'); }
    };
    recorder.onerror=()=>{
      if (recordState===state) recordState=null;
      stopInputMeter();stream.getTracks().forEach(track=>track.stop());engine.pause();renderMix();
      toast('The input was interrupted.');
    };
    const start=time=>{
      if (recordState!==state || !state.waiting) return;
      state.start=time;
      state.clock=performance.now();
      state.waiting=false;
      recorder.start();
      renderMix();
    };
    engine.pause();
    await engine.play(initial,{onStart:start});
    if (!playing && recordState===state) start(initial);
  } catch (error) {
    stream?.getTracks().forEach(track=>track.stop());
    recordState=null;
    stopInputMeter();
    toast(error.message || 'Microphone permission was not granted.');
  } finally { captureBusy=false;renderMix(); }
}
function newDialog() {
  const preset=select(projectPresets,'blank');
  const name=Object.assign(make('input'),{maxLength:100,placeholder:'Project name (optional)'});
  showDialog('Create a project',field('Template',preset),field('Name',name),
    actions(button('Create project',()=>{
      const data=makeProject(preset.value);
      data.name=name.value.trim() || data.name;
      closeDialog();
      void createProject(data);
    },null,'primary')));
}
function reuseDialog() {
  const rows=projectList.filter(row=>row.id!==project.id);
  if (!rows.length) { toast('Save another project before reusing its tracks.'); return; }
  const source=select(rows.map(row=>[row.id,row.name]));
  const mode=select([['audio','Audio tracks'],['video','Video tracks'],['all','All tracks']]);
  const add=button('Copy tracks',async()=>{
    add.disabled=true;
    const destination=project.id;
    try {
      const data=(await api(projectPath(source.value))).project?.data;
      if (!validProject(data)) throw new Error('That project has no compatible sequence.');
      if (destination!==project.id) return;
      const tracks=data.tracks.filter(track=>mode.value==='all' || mode.value===track.kind);
      if (!tracks.length) { toast('The selected project has no matching tracks.');return; }
      const identities=new Map(tracks.map(track=>[track.id,uid()]));
      change(()=>{
        for (const original of tracks.slice().reverse().filter(track=>track.kind==='video')) insertTrack({...original,id:identities.get(original.id)});
        for (const original of tracks.filter(track=>track.kind==='audio')) insertTrack({...original,id:identities.get(original.id)});
        for (const clip of data.clips.filter(item=>identities.has(item.trackId))) {
          project.clips.push({...clone(clip),id:uid(),trackId:identities.get(clip.trackId)});
        }
        selectedTrack=identities.get(tracks[0].id);
        selectedClip=null;
      });
      closeDialog();
      setStep('edit');
      revealTrack(selectedTrack);
      toast(tracks.length+' '+(tracks.length===1?'track copied.':'tracks copied.'));
    } catch (error) { toast(error.message); }
    finally { add.disabled=false; }
  },null,'primary');
  showDialog('Reuse tracks from a project',make('p',null,'Adds a copy of the editing decisions and uses the existing shared media.'),
    field('Source project',source),field('Tracks to copy',mode),actions(add));
}
async function fullscreen(target) {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if (target.requestFullscreen) await target.requestFullscreen();
    else if (target===document.documentElement) document.body.classList.toggle('theatre');
    else if ($('source').querySelector('video')?.webkitEnterFullscreen) $('source').querySelector('video').webkitEnterFullscreen();
    else { document.body.classList.toggle('monitor-theatre'); }
  } catch { if (target.closest('.viewer')) document.body.classList.toggle('monitor-theatre'); }
}
function render() {
  if (document.activeElement!==$('project-name')) $('project-name').value=project.name;
  projectOptions();
  renderTimeline();
  renderMedia();
  renderInspector();
  renderStep();
  renderMix();
  monitorState();
  engine.renderVideo();
  $('undo').disabled=!past.length;
  $('redo').disabled=!future.length;
}

$('project-name').addEventListener('change',()=>{
  const value=$('project-name').value.trim();
  if (value && value!==project.name) change(()=>{project.name=value;});
  $('project-name').value=project.name;
});
$('projects').addEventListener('change',()=>void openProject($('projects').value));
document.querySelectorAll('[data-workspace]').forEach(tab=>tab.addEventListener('click',()=>setStep(tab.dataset.workspace)));
$('utility').addEventListener('close',()=>{
  utility='';
  if (legacyFrame) { legacyFrame.remove(); legacyFrame=null; classicCommand=null; }
});
$('project-menu').querySelector('.project-actions').addEventListener('click',()=>{$('project-menu').open=false;});
document.addEventListener('pointerdown',event=>{if (!event.target.closest('#project-menu')) $('project-menu').open=false;});
$('search').addEventListener('input',renderMedia);
$('asset-filter').addEventListener('change',renderMedia);
$('files').addEventListener('change',()=>{
  const target=importTarget;
  importTarget=null;
  void importFiles([...$('files').files],target);
});
$('zoom').addEventListener('input',renderTimeline);
document.querySelector('.bin').addEventListener('dragover',event=>{if(event.dataTransfer.types.includes('Files')) event.preventDefault();});
document.querySelector('.bin').addEventListener('drop',event=>{if(event.dataTransfer.files.length){event.preventDefault();void importFiles([...event.dataTransfer.files]);}});
set('fullscreen',()=>void fullscreen(document.documentElement));
set('monitor-fullscreen',()=>void fullscreen(document.querySelector('.viewer')));
set('monitor-focus',()=>{
  focal=!focal;
  document.body.dataset.focus=focal?'monitor':'';
  $('monitor-focus').textContent=focal?'Restore panels':'Focus';
  $('monitor-focus').setAttribute('aria-pressed',focal);
});
set('save',()=>void saveProject(true));
set('export',()=>openUtility('deliver'));
set('project-notes',()=>openUtility('cues'));
set('legacy-open',openLegacy);
set('new-project',newDialog);
set('reuse-tracks',reuseDialog);
set('duplicate',()=>{
  const data=clone(project);
  data.id=uid(); data.name=data.name.slice(0,90)+' · Copy';
  void createProject(data);
});
set('import',()=>chooseFiles({trackId:selectedTrack,time:elapsed}));
set('library-import',()=>chooseFiles(null));
set('video-track',()=>addTrack('video'));
set('audio-track',()=>addTrack('audio'));
set('preview-close',stopSource);
set('play',togglePlay);
set('stop',()=>seekMonitor(0));
set('head',()=>seekMonitor(0));
set('back',()=>seekMonitor((sourceOpen?.at ?? elapsed)-frame));
set('forward',()=>seekMonitor((sourceOpen?.at ?? elapsed)+frame));
set('tail',()=>seekMonitor(previewEnd()));
set('loop',()=>{loop=!loop;$('loop').setAttribute('aria-pressed',loop);});
set('undo',()=>undo());
set('redo',()=>undo(true));
set('split',split);
set('keyframe',()=>{
  const clip=project.clips.find(item=>item.id===selectedClip);
  if (clip) {
    inspectorTab='Keyframes';
    renderInspector();
    editKeyframe(clip,project.tracks.find(track=>track.id===clip.trackId)?.kind==='video');
  }
});
set('marker',()=>cueDialog());
set('snap',()=>{snap=!snap;$('snap').setAttribute('aria-pressed',snap);});
document.addEventListener('keydown',event=>{
  const command=event.ctrlKey || event.metaKey, key=event.key.toLowerCase();
  if (command && key==='s') { event.preventDefault(); document.activeElement?.blur(); void saveProject(true); return; }
  if (event.target.closest('input, textarea, select, button, a, dialog') || $('dialog').open || $('utility').open) return;
  const at=sourceOpen?.at ?? elapsed;
  const handlers={ ' ':togglePlay, k:()=>engine.pause(), l:()=>void startPlayback(), j:()=>seekMonitor(at-1), home:()=>seekMonitor(0),end:()=>seekMonitor(previewEnd()),
    arrowleft:()=>seekMonitor(at-(event.shiftKey?1:frame)),arrowright:()=>seekMonitor(at+(event.shiftKey?1:frame)),
    delete:removeClip,s:split,m:()=>cueDialog(),f:()=>void fullscreen(document.querySelector('.viewer')) };
  const run=command && key==='z' ? ()=>undo(event.shiftKey) : command ? null : handlers[key];
  if (run) { event.preventDefault(); run(); }
});
function pingClassic() {
  postRack('vtx-rack:refresh');
}
window.addEventListener('online',()=>{void refreshAssets().catch(()=>{}); if(dirty) void saveProject();});
document.addEventListener('visibilitychange',()=>{
  if(document.visibilityState==='hidden') {rememberView();if(dirty) saveDraft();}
});

recordingInput=local.get('input') || '';
await restorePending();
setStep('edit');
render();
renderMedia();
const last=local.get('last');
const workspace=last ? local.get(viewKey(last))?.step : null;
await Promise.allSettled([refreshProjects(),refreshAssets().catch(error=>{toast(error.message);cloud('error','Cloud unavailable');}),
  last ? openProject(last) : Promise.resolve(cloud('ready','Ready'))]);
if (last===project.id && ['mix','classic'].includes(workspace)) setStep(workspace);
