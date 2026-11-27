import {bearingAssets,bearingFolderUrl} from './bearing.mjs';
import {makeProject,projectPresets} from './templates.mjs';
import {createMediaEngine,looks,effects,keyframeValues} from './media-engine.mjs';
import {formatCueCsv,formatDescriptBrief,validateDescriptUrl,descriptHome,downloadBlob} from './handoff.mjs';
import {drawWaveform} from './waveforms.mjs';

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
let project = starter(), revision = 0, epoch = 0, dirty = false, saving = null, saveTimer, conflict, switching = false;
let projectList = [], assets = new Map(bearing), localUploads = new Map(), selectedClip, selectedTrack;
let step = 'edit', elapsed = 0, playing = false, waitingForPlay = false, loop = false, snap = true, exporting = false, sourceOpen = false, focal = false;
let past = [], future = [], playhead, scaleSeconds = 15, recordState = null, uploadedOk = true;
let inspectorTab = 'Trim & placement';
let toastTimer;
const local = {
  get(key) { try { return JSON.parse(localStorage.getItem('vtx-studio:' + key)); } catch { return null; } },
  set(key,value) { try { localStorage.setItem('vtx-studio:' + key,JSON.stringify(value)); } catch {} },
  remove(key) { try { localStorage.removeItem('vtx-studio:' + key); } catch {} }
};
const projectPath = id => '/api/projects/' + encodeURIComponent(id);
const resolveUrl = asset => asset?.source === 'drive' ? null : asset?.url || null;
const sequenceEnd = () => Math.max(0,project.duration || 0,...project.clips.map(clip=>clip.start+clip.duration),...project.markers.map(marker=>marker.time));
const projectRead = () => ({...project,duration:sequenceEnd()});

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
    elapsed = time;
    updateTime();
  },
  onState(state) {
    const finished = playing && !state.playing && elapsed >= sequenceEnd() - .05;
    playing = state.playing;
    exporting = state.exporting;
    $('play').textContent = playing ? 'Ⅱ' : '▶';
    $('play').ariaLabel = playing ? 'Pause' : 'Play';
    $('export').disabled = exporting;
    if (state.error) toast(state.error?.message || String(state.error));
    if (finished && loop && !exporting) queueMicrotask(()=>startPlayback(0));
  }
});

function stopSource() {
  if (!sourceOpen) return;
  sourceOpen = false;
  $('source').replaceChildren();
  $('source').hidden = true;
  $('preview-close').hidden = true;
  $('monitor-label').textContent = 'Program monitor';
  $('canvas').hidden = false;
  engine.renderVideo();
  monitorState();
}
function seek(time) {
  stopSource();
  engine.pause();
  elapsed = clamp(time,0,sequenceEnd());
  engine.seek(elapsed);
  updateTime();
}
async function startPlayback(time = elapsed) {
  if (waitingForPlay || exporting) return;
  stopSource();
  waitingForPlay = true;
  try {
    await engine.play(time >= sequenceEnd() - .003 ? 0 : time);
  } catch (error) {
    toast(error.message);
  } finally { waitingForPlay = false; }
}
function togglePlay() { if (playing || waitingForPlay) engine.pause(); else void startPlayback(); }
function updateTime() {
  $('timecode').value = timecode(elapsed);
  $('sequence-duration').textContent = timecode(sequenceEnd());
  if (playhead) playhead.style.setProperty('--clip-left', Math.min(100,elapsed / scaleSeconds * 100) + '%');
}
function monitorState() {
  $('monitor-empty').hidden = sourceOpen || project.clips.some(clip=>project.tracks.find(track=>track.id===clip.trackId)?.kind==='video' && resolveUrl(assets.get(clip.assetId)));
}
function projectOptions() {
  const rows = new Map([[startId,'Bearing · 15-second Foley edit']]);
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
  for (const asset of response.assets) {
    const reference = bearing.get(asset.id);
    merged.set(asset.id,{...asset,...(reference ? {group:reference.group,driveUrl:reference.url,bearing:true} : {}),
      ...(asset.id.startsWith('vaderland-') ? {group:'Vaderland songs'} : {}),source:'cloud'});
  }
  for (const item of localUploads.values()) merged.set(item.id,item);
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
  if (!conflict) cloud('working','Saving…');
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
  selectedClip = null;
  selectedTrack = data.tracks[0]?.id;
  local.set('last',project.id);
  seek(0);
  render();
  cloud('ready',version ? 'Saved to cloud' : 'Ready');
}
async function openProject(id) {
  if (switching) return;
  if (recordState) { toast('Stop the recording before opening another project.'); projectOptions(); return; }
  switching = true;
  try {
    if (dirty && !(await saveProject(true))) { projectOptions(); return; }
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
  const list = [...assets.values()].filter(asset=>{
    const isBearing = bearing.has(asset.id);
    return (!query || (asset.name+' '+asset.group).toLowerCase().includes(query)) &&
      (filter==='all' || filter===asset.kind || (filter==='bearing' && isBearing) || (filter==='studio' && !isBearing) || (filter==='vaderland' && asset.id.startsWith('vaderland-')));
  });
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
    const meta = make('small',null,[asset.group === 'studio' ? asset.kind : asset.group,asset.duration ? timecode(asset.duration).slice(0,5) : ''].filter(Boolean).join(' · '));
    const label = make('div','asset-info'); label.append(text,meta);
    const controls = make('div','asset-actions');
    if (add) {
      const addButton = button('+',()=>void place(asset,null,elapsed),'Add ' + asset.name + ' at playhead');
      addButton.ariaLabel = addButton.title;
      controls.append(addButton);
      row.draggable = true;
      row.addEventListener('dragstart',event=>event.dataTransfer.setData('text/vtx-asset',asset.id));
    }
    if (asset.source==='local') controls.append(button('Retry',()=>void transfer(asset.id),'Retry cloud upload'));
    row.append(icon,label,controls);
    fragment.append(row);
  }
  if (!list.length) fragment.append(make('p','empty','No media matches this filter.'));
  $('assets').replaceChildren(fragment);
}
function preview(asset) {
  const url = resolveUrl(asset);
  if (!url || asset.kind==='document') {
    window.open(url || asset.url,'_blank','noopener');
    return;
  }
  engine.pause();
  const source = $('source');
  const node = make(asset.kind==='image'?'img':asset.kind,'source-media');
  node.src = url;
  if (asset.kind==='image') node.alt = asset.name;
  else { node.controls = true; node.playsInline = true; node.preload='metadata'; }
  const controls=make('div','source-controls');
  if (asset.kind!=='image') {
    let markIn=0,markOut=asset.duration || 0;
    node.addEventListener('loadedmetadata',()=>{ if (!markOut && Number.isFinite(node.duration)) markOut=node.duration; });
    const marks=make('small',null,'Use the source player to find your in and out points.');
    const setMark=(isOut)=>{
      if (isOut) markOut=Math.max(markIn+frame,node.currentTime);
      else markIn=Math.max(0,Math.min(node.currentTime,(markOut || node.duration)-frame));
      marks.textContent=timecode(markIn)+' → '+timecode(markOut);
    };
    controls.append(button('Mark in',()=>setMark(false)),button('Mark out',()=>setMark(true)),
      button('Add marked range',()=>void place(asset,null,elapsed,{in:markIn,out:markOut}),null,'primary'),marks);
  } else controls.append(button('Add still at playhead',()=>void place(asset,null,elapsed),null,'primary'));
  source.replaceChildren(node,controls);
  source.hidden = false;
  sourceOpen = true;
  $('canvas').hidden = true;
  $('preview-close').hidden = false;
  $('monitor-label').textContent = asset.name;
  monitorState();
}
const typeByExtension = {
  mp4:'video/mp4',mov:'video/quicktime',mkv:'video/x-matroska',webm:'video/webm',m4v:'video/mp4',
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
    const finish=value=>{ clearTimeout(timer); media.removeAttribute('src'); media.load(); resolve(value); };
    const timer=setTimeout(()=>finish(0),2800);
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
  const asset={id,name:file.name,kind,type,url,source:'local',group:'studio',duration,size:file.size,file};
  localUploads.set(id,asset);
  assets.set(id,asset);
  return asset;
}
async function transfer(id) {
  const localAsset = localUploads.get(id);
  if (!localAsset || localAsset.uploading) return;
  localAsset.uploading = true;
  try {
    const {asset} = await api('/api/assets/'+id,{method:'PUT',body:localAsset.file,headers:{
      'Content-Type':localAsset.type,'X-Asset-Name':encodeURIComponent(localAsset.name),
      'X-Asset-Group':'studio','X-Asset-Duration':String(localAsset.duration)}});
    localUploads.delete(id);
    assets.set(id,{...asset,source:'cloud'});
    // Current decode graphs may still read the original blob until transport stops.
    setTimeout(()=>URL.revokeObjectURL(localAsset.url),30000);
    return assets.get(id);
  } catch (error) {
    uploadedOk = false;
    toast(localAsset.name + ' · ' + error.message);
  } finally { localAsset.uploading=false; renderMedia(); }
}
async function importFiles(files) {
  if (!files.length) return;
  uploadedOk = true;
  $('import').disabled=true;
  try {
    for (const file of files) {
      if (!file.size || file.size > 95*1024*1024) {
        uploadedOk=false;
        toast(file.name + ' · Choose a non-empty file up to 95 MiB.');
        continue;
      }
      const asset=await stage(file);
      renderMedia();
      await transfer(asset.id);
    }
    if (uploadedOk) toast(files.length===1 ? 'Media saved to your library.' : files.length+' files saved to your library.');
  } finally { $('import').disabled=false; $('files').value=''; }
}
function makeTrack(name,kind) { return {id:uid(),name,kind,muted:false,solo:false,gain:1,pan:0}; }
function compatible(track,asset) { return track && (asset.kind==='audio' ? track.kind==='audio' : track.kind==='video'); }
async function place(asset,trackId,time,range) {
  if (!resolveUrl(asset) || asset.kind==='document') return;
  const duration = asset.duration || (asset.kind==='image' ? 5 : await readDuration(asset.url,asset.kind));
  if (!duration) { toast('This browser could not open the source. Try a WAV, H.264 MP4 or browser-compatible version.'); return; }
  const preferred=project.tracks.find(track=>track.id===(trackId || selectedTrack));
  if (trackId && !compatible(preferred,asset)) { toast('Choose a compatible picture or sound track.'); return; }
  const target=compatible(preferred,asset) ? preferred : project.tracks.find(track=>compatible(track,asset));
  const track=target || makeTrack(asset.kind==='audio'?'Audio':'Picture',asset.kind==='audio'?'audio':'video');
  const sourceIn=clamp(range?.in || 0,0,Math.max(0,duration-frame));
  const sourceOut=clamp(range?.out || duration,sourceIn+Math.min(frame,duration),duration);
  const clip={id:uid(),trackId:track.id,assetId:asset.id,start:ms(time),in:ms(sourceIn),duration:ms(sourceOut-sourceIn),gain:1,pan:0,fadeIn:0,fadeOut:0,look:'original',effect:'dry',intensity:.65};
  change(()=>{
    if (!target) project.tracks.push(track);
    project.clips.push(clip);
    selectedClip=clip.id;
    selectedTrack=track.id;
  });
  setStep('edit');
  seek(clip.start);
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
    head.classList.toggle('active',selectedTrack===track.id);
    const name=button(track.name,()=>selectTrack(track),'Track controls for '+track.name,'track-name');
    const tools=make('div','track-controls');
    for (const [field,label,word] of [['muted','M','Mute'],['solo','S','Solo']]) {
      const toggle=button(label,()=>change(()=>{track[field]=!track[field];}),word+' '+track.name);
      toggle.setAttribute('aria-pressed',track[field]);
      toggle.ariaLabel=toggle.title;
      tools.append(toggle);
    }
    head.append(name,tools);
    lane.addEventListener('pointerdown',event=>{
      if (event.target===lane) { selectTrack(track); seek(laneTime(event,lane)); }
    });
    lane.addEventListener('dragover',event=>event.preventDefault());
    lane.addEventListener('drop',event=>{
      event.preventDefault();
      const asset=assets.get(event.dataTransfer.getData('text/vtx-asset'));
      if (asset) void place(asset,track.id,snapTime(laneTime(event,lane)));
      else if (event.dataTransfer.files.length) void importFiles([...event.dataTransfer.files]);
    });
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
        requestAnimationFrame(()=>{ if(wave.isConnected) void drawWaveform(wave,asset,clip); });
      }
      node.append(make('span','edge in'),label,length,make('span','edge out'));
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
  updateTime();
}
function laneTime(event,lane) {
  const rect=lane.getBoundingClientRect();
  return Math.max(0,(event.clientX-rect.left)/rect.width*scaleSeconds);
}
function selectClip(clip) {
  selectedClip=clip.id;
  selectedTrack=clip.trackId;
  document.querySelectorAll('.clip').forEach(node=>node.classList.toggle('selected',node.dataset.clip===selectedClip));
  renderInspector();
}
function selectTrack(track) {
  selectedClip=null; selectedTrack=track.id;
  document.querySelectorAll('.clip.selected').forEach(node=>node.classList.remove('selected'));
  document.querySelectorAll('.track-head').forEach(node=>node.classList.toggle('active',node.parentElement.dataset.track===track.id));
  renderInspector();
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
  const maximum=assets.get(clip.assetId)?.duration || Infinity;
  node.onpointermove=ev=>{
    if (Math.abs(ev.clientX-x)<3 && !moved) return;
    moved=true;
    const delta=(ev.clientX-x)*scaleSeconds/width;
    if (edge==='in') {
      start=clamp(snapTime(clip.start+delta,clip.id),Math.max(0,clip.start-clip.in),clip.start+clip.duration-frame);
      duration=clip.duration+clip.start-start;
    } else if (edge==='out') duration=clamp(snapTime(clip.start+clip.duration+delta,clip.id)-clip.start,frame,maximum-clip.in);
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
        clip.in=ms(clip.in+offset);
      }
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
    const right={...clone(clip),...offsetKeys(clip,offset),id:uid(),start:ms(elapsed),in:ms(clip.in+offset),
      duration:ms(clip.duration-offset),fadeIn:0};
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
    wrapper.append(group('Track controls',
      textField('Track name',track.name,name=>{if(name) change(()=>{track.name=name;});}),
      numeric('Gain',track.gain,0,3,.05,value=>change(()=>{track.gain=value;})),
      numeric('Pan',track.pan,-1,1,.05,value=>change(()=>{track.pan=value;}))),
      actions(button('Move up',()=>moveTrack(track,-1)),button('Move down',()=>moveTrack(track,1))),
      actions(button('Export track WAV',()=>void renderFile('wav',{trackId:track.id})),button('Remove track',()=>removeTrack(track))));
    $('inspector').replaceChildren(wrapper);
    return;
  }
  const asset=assets.get(clip.assetId);
  const picture=track?.kind==='video';
  const sourceDuration=asset?.duration || 21600;
  const update=(name,value)=>change(()=>{clip[name]=value;});
  wrapper.append(make('h3','clip-title',asset?.name || 'Media unavailable'),group('Trim & placement',
    numeric('Timeline start (s)',clip.start,0,21600,.001,value=>update('start',ms(value))),
    numeric('Source in (s)',clip.in,0,Math.max(0,sourceDuration-frame),.001,value=>change(()=>{
      const delta=value-clip.in;
      Object.assign(clip,offsetKeys(clip,delta));
      clip.in=ms(value); clip.duration=ms(Math.min(clip.duration,sourceDuration-clip.in));
    })),
    numeric('Duration (s)',clip.duration,frame,Math.max(frame,sourceDuration-clip.in),.001,value=>update('duration',ms(value))),
    numeric('Fade in (s)',clip.fadeIn,0,clip.duration,.05,value=>update('fadeIn',value)),
    numeric('Fade out (s)',clip.fadeOut,0,clip.duration,.05,value=>update('fadeOut',value))));
  wrapper.append(group('Sound',
    numeric('Gain',clip.gain,0,3,.05,value=>update('gain',value)),
    numeric('Pan',clip.pan,-1,1,.05,value=>update('pan',value)),
    choice('Effect',effects,clip.effect,value=>update('effect',value)),
    numeric('Effect strength',clip.intensity ?? .65,0,1,.05,value=>update('intensity',value))));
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
    })),button('Remove clip',removeClip)));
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
function addTrack() {
  const type=select([['video','Picture / stills'],['audio','Audio / Foley']],'audio');
  const name=Object.assign(make('input'),{placeholder:'Track name',maxLength:60});
  showDialog('Add a track',field('Track type',type),field('Name',name),actions(button('Add track',()=>{
    change(()=>{
      const track=makeTrack(name.value.trim() || (type.value==='video'?'Picture':'Audio'),type.value);
      project.tracks.push(track); selectedTrack=track.id; selectedClip=null;
    });
    closeDialog();
  },null,'primary')));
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
  step=value;
  document.body.dataset.step=value;
  $('step').value=value;
  $('step-panel').hidden=value==='edit' || value==='media';
  if (value!=='media') stopSource();
  renderStep();
}
function renderStep() {
  if (step==='edit' || step==='media') return;
  const panel=$('step-panel');
  if (step==='cues') {
    const notes=Object.assign(make('textarea'),{rows:7,value:project.notes || '',placeholder:'Scene intentions, Foley notes, revision details…',maxLength:20000});
    notes.addEventListener('change',()=>change(()=>{project.notes=notes.value;},{draw:false}));
    const list=make('div','cue-list');
    for (const cue of project.markers) {
      const row=make('div','cue-row');
      row.append(button(timecode(cue.time),()=>{setStep('edit');seek(cue.time);},'Jump to '+cue.label),
        make('span',null,cue.label),button('Edit',()=>cueDialog(cue),'Edit '+cue.label));
      list.append(row);
    }
    if (!project.markers.length) list.append(make('p','empty','No cues in this sequence.'));
    const refs=make('div','cue-list');
    for (const asset of [...assets.values()].filter(item=>item.kind==='document' && bearing.has(item.id))) {
      refs.append(link(asset.name,resolveUrl(asset) || asset.url));
    }
    panel.replaceChildren(section('Cue sheet',actions(button('Add cue at playhead',()=>cueDialog(),null,'primary'),
      button('Download cue CSV',downloadCues)),list),section('Project notes',field('Notes',notes)),section('Bearing production references',refs));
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

async function toggleRecording() {
  if (recordState) { if (recordState.recorder.state==='recording') recordState.recorder.stop(); return; }
  if (!window.MediaRecorder || !navigator.mediaDevices?.getUserMedia) { toast('Microphone recording is unavailable in this browser.'); return; }
  let stream;
  try {
    stream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,autoGainControl:false,noiseSuppression:false}});
    const recorder=new MediaRecorder(stream), chunks=[], start=elapsed, clock=performance.now();
    const target=project.tracks.find(track=>track.id===selectedTrack && track.kind==='audio') ||
      project.tracks.find(track=>track.kind==='audio' && /foley/i.test(track.name));
    recordState={recorder};
    $('record').textContent='■ Finish Foley take';
    recorder.ondataavailable=event=>{if(event.data.size) chunks.push(event.data);};
    recorder.onstop=async()=>{
      stream.getTracks().forEach(track=>track.stop());
      recordState=null;
      $('record').textContent='● Record Foley';
      engine.pause();
      const duration=Math.max(frame,(performance.now()-clock)/1000);
      const type=recorder.mimeType.split(';')[0];
      const file=new File(chunks,'Foley '+new Date().toISOString().replace(/[:.]/g,'-')+(type.includes('mp4')?'.m4a':type.includes('ogg')?'.ogg':'.webm'),{type});
      if (!file.size) { toast('No audio was captured.'); return; }
      const asset=await stage(file,duration);
      await place(asset,target?.id,start);
      const saved=await transfer(asset.id);
      if (saved) toast('Foley take saved to the library.');
    };
    recorder.start();
    void startPlayback(start);
  } catch (error) {
    stream?.getTracks().forEach(track=>track.stop());
    toast(error.message || 'Microphone permission was not granted.');
  }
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
  renderInspector();
  renderStep();
  monitorState();
  engine.renderVideo();
  $('undo').disabled=!past.length;
  $('redo').disabled=!future.length;
}

$('drive-link').href=bearingFolderUrl;
$('project-name').addEventListener('change',()=>{
  const value=$('project-name').value.trim();
  if (value && value!==project.name) change(()=>{project.name=value;});
  $('project-name').value=project.name;
});
$('projects').addEventListener('change',()=>void openProject($('projects').value));
$('step').addEventListener('change',()=>setStep($('step').value));
$('search').addEventListener('input',renderMedia);
$('asset-filter').addEventListener('change',renderMedia);
$('files').addEventListener('change',()=>void importFiles([...$('files').files]));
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
set('mobile-inspect',()=>{
  const open=document.body.dataset.inspector!=='open';
  document.body.dataset.inspector=open?'open':'';
  $('mobile-inspect').setAttribute('aria-expanded',open);
});
set('save',()=>void saveProject(true));
set('export',()=>setStep('deliver'));
set('new-project',newDialog);
set('duplicate',()=>{
  const data=clone(project);
  data.id=uid(); data.name=data.name.slice(0,90)+' · Copy';
  void createProject(data);
});
set('import',()=>$('files').click());
set('preview-close',stopSource);
set('play',togglePlay);
set('stop',()=>seek(0));
set('head',()=>seek(0));
set('back',()=>seek(elapsed-frame));
set('forward',()=>seek(elapsed+frame));
set('tail',()=>seek(sequenceEnd()));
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
set('tracks',addTrack);
set('record',()=>void toggleRecording());
set('snap',()=>{snap=!snap;$('snap').setAttribute('aria-pressed',snap);});
document.addEventListener('keydown',event=>{
  const command=event.ctrlKey || event.metaKey, key=event.key.toLowerCase();
  if (command && key==='s') { event.preventDefault(); document.activeElement?.blur(); void saveProject(true); return; }
  if (event.target.closest('input, textarea, select, button, a, dialog') || $('dialog').open || step!=='edit') return;
  const handlers={ ' ':togglePlay, k:()=>engine.pause(), l:()=>void startPlayback(), j:()=>seek(elapsed-1), home:()=>seek(0),end:()=>seek(sequenceEnd()),
    arrowleft:()=>seek(elapsed-(event.shiftKey?1:frame)),arrowright:()=>seek(elapsed+(event.shiftKey?1:frame)),
    delete:removeClip,s:split,m:()=>cueDialog(),f:()=>void fullscreen(document.querySelector('.viewer')) };
  const run=command && key==='z' ? ()=>undo(event.shiftKey) : command ? null : handlers[key];
  if (run) { event.preventDefault(); run(); }
});
window.addEventListener('online',()=>{void refreshAssets().catch(()=>{}); if(dirty) void saveProject();});
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='hidden' && dirty) saveDraft();});

setStep('edit');
render();
renderMedia();
await Promise.allSettled([refreshProjects(),refreshAssets().catch(error=>toast(error.message)),openProject(local.get('last') || startId)]);
