import {makeProject,normalizeProject,assertProjectFile,includeMedia,removeFromBin,occupiedRange,placementTarget,makeTrack,makeClip,sequenceEnd,splitClip,copyTracks,relinkClassicMedia,mergeClassicSettings,withoutRadioLink} from './production-state.mjs';
import {createMediaEngine,looks,effects,keyframeValues} from './media-engine.mjs';
import {bearingAssets} from './bearing.mjs';
import {makeProject as sampleProject,projectPresets} from './templates.mjs';
import {getPending,keepPending,dropPending} from './pending-media.mjs';
import {uploadMedia,maxMediaUploadSize} from './upload.mjs';
import {soundPresets,renderSound,prepareAudio} from './production-audio.mjs';
import {analyzePitch,watchPitch} from './production-pitch.mjs';
import {drawTimeline} from './production-timeline.mjs';
import {drawInspector} from './production-inspector.mjs';
import {openProductionExport} from './production-export.mjs';
import {createRadioVideoBridge,tracksForAudio,audioToVideo} from './radio-video.mjs';

const $ = id => document.getElementById(id);
const click = (id,handler) => $(id).addEventListener('click',handler);
const clamp = (number,min,max) => Math.max(min,Math.min(max,number));
const ms = value => Math.round(value*1000)/1000;
const frame = 1/30;
const copy = structuredClone;
const uuid = () => crypto.randomUUID();
const bearing = new Map(bearingAssets.map(asset=>[asset.id,asset]));
const route = id => '/api/projects/'+encodeURIComponent(id);
const finalWindow = 4;
const ui = (() => {
  function el(tag,cls,text) {
    const node=document.createElement(tag);
    if (cls) node.className=cls;
    if (text!=null) node.textContent=text;
    return node;
  }
  function button(text,action,{title,primary=false}={}) {
    const node=el('button',primary?'primary':'',text);
    node.type='button';
    if (title) {node.title=title;node.setAttribute('aria-label',title);}
    node.addEventListener('click',action);
    return node;
  }
  function select(options,value) {
    const node=el('select');
    node.append(...options.map(([id,name])=>new Option(name,id)));
    if (value!=null) node.value=value;
    return node;
  }
  function field(label,control) {
    const node=el('label','field');
    node.append(el('span',null,label),control);
    return node;
  }
  function number(label,value,min,max,step,update) {
    const input=Object.assign(el('input'),{type:'number',min,max,step,value});
    input.addEventListener('change',()=>{
      if (Number.isFinite(input.valueAsNumber)) update(clamp(input.valueAsNumber,min,max));
      else input.value=value;
    });
    return field(label,input);
  }
  function choice(label,options,value,update) {
    const control=select(options,value);
    control.addEventListener('change',()=>update(control.value));
    return field(label,control);
  }
  function check(label,value,update) {
    const input=Object.assign(el('input'),{type:'checkbox',checked:!!value});
    input.addEventListener('change',()=>update(input.checked));
    return field(label,input);
  }
  function group(label,open,...fields) {
    const details=Object.assign(el('details'),{open});
    const controls=el('div','controls'); controls.append(...fields);
    details.append(el('summary',null,label),controls);
    return details;
  }
  function row(...controls) { const node=el('div','actions');node.append(...controls);return node; }
  function flip(text,pressed,fn,title) {
    const control=button(text,fn,{title});control.setAttribute('aria-pressed',pressed);
    return control;
  }
  return {el,button,select,field,number,choice,check,group,row,flip};
})();
const {el,button,select,field,number,choice,check,group,row,flip}=ui;

let project=makeProject(), version=0, dirty=false, revision=0, saving, saveTimer, conflict, loading=false;
let projects=[], assets=new Map(), pending=new Map(), imports=false, past=[], future=[];
let selectedTrack=null, selectedClip=null, selectedAsset=null, expanded=new Set(['Timing']);
let dockStarted=false, radioReadyFor=null, radioMediaSignature='', radioTransfer=false, videoAudioJob=null;
const videoAudioTasks=new Map();
const failedVideoAudio=new Map();
let time=0, source=null, cursor, scale=15, snap=true, loop=false, playback={}, error='', waiting=false;
let toastTimer, viewTimer, recorder=null, openingMic=false, pitchResult=null, pitchLabel='', recordFrame=0, exportBusy=false;
let audioTimelineEnd=0, audioLinkedSources=new Set(), audioLinkedClips=new Set(), audioMonitorReady=false;
let playTicket=0, transportSequence=0, transportPass=0, lastClockSent=0, loopRange=null, loopQueued=false;
let deferredAudioPosition=null;

function clock(seconds) {
  const n=Math.max(0,Math.round((Number(seconds)||0)*1000));
  return String(Math.floor(n/60000)).padStart(2,'0')+':'+String(Math.floor(n/1000)%60).padStart(2,'0')+'.'+String(n%1000).padStart(3,'0');
}
function parseClock(value) {
  const text=value.trim().replace(',','.');
  if (/^\d+(\.\d+)?$/.test(text)) return Number(text);
  if (/^\d+:\d{1,2}(\.\d+)?$/.test(text)) {
    const [minutes,seconds]=text.split(':').map(Number);
    return minutes*60+seconds;
  }
  return NaN;
}
function note(message) {
  clearTimeout(toastTimer); const toast=$('toast');
  toast.textContent=message; toast.hidden=false;
  toastTimer=setTimeout(()=>{toast.hidden=true;},finalWindow*1000);
}
function status(state,text) { const node=$('save-status');node.dataset.state=state;node.textContent=text; }
function dialog(title,...body) {
  $('dialog-body').replaceChildren(el('h2',null,title),...body);
  if (!$('dialog').open) $('dialog').showModal();
}
const close = () => { if ($('dialog').open) $('dialog').close(); };
const safeName = name => (name || 'Untitled project').trim().replace(/[\s\S]/g, c => c.charCodeAt(0) < 32 ? '-' : c).replace(/[<>:"/\\|?*]/g,'-').slice(0,100) || 'Untitled project';
const sourceLabel = item => assets.get(item?.assetId)?.name || item?.sourceName || 'Media unavailable';
const local = {
  get(key) { try{return JSON.parse(localStorage.getItem('vtx-production:'+key));}catch{return null;} },
  set(key,value) { try{localStorage.setItem('vtx-production:'+key,JSON.stringify(value));}catch{} },
  remove(key) { try{localStorage.removeItem('vtx-production:'+key);}catch{} },
};
const locate = id => {
  const url=new URL(location.href);
  if (id) url.searchParams.set('project',id);
  else url.searchParams.delete('project');
  history.replaceState(null,'',url);
};
async function api(path,init) {
  const response=await fetch(path,{cache:'no-store',...init});
  let result;
  try { result=await response.json(); } catch { throw new Error('Open the private Studio and sign in to sync.'); }
  if (!response.ok) throw Object.assign(new Error(result.error || 'Cloud request failed.'),{status:response.status,result});
  return result;
}
const projectBin = () => new Set(project.mediaIds);
const missingInProject = () => project.mediaIds.some(id=>!assets.has(id));
const pendingInProject = () => missingInProject() || project.mediaIds.some(id=>pending.has(id));
function mediaStatus() {
  if (missingInProject()) status('error','Relink missing media');
  else if (project.mediaIds.some(id=>pending.get(id)?.error)) status('error','Retry failed media');
  else status('working',pendingInProject()?'Saving media…':'Saving…');
}
const resolveUrl = asset => asset?.source!=='drive' ? asset?.proxyUrl || asset?.url || null : null;
const activeClip = () => project.clips.find(clip=>clip.id===selectedClip);
const activeTrack = () => project.tracks.find(track=>track.id===selectedTrack);
const activeAsset = () => assets.get(source?.asset.id || activeClip()?.assetId || selectedAsset);
const workingSequence = () => source?.sequence || {...project,duration:Math.max(sequenceEnd(project),recorder ? recorder.at+3600 : 0)};
const programEnd = () => Math.max(sequenceEnd(project),audioTimelineEnd);
const monitorTime = () => source?.at ?? time;
const monitorEnd = () => source?.sequence.duration ?? programEnd();

const engine=createMediaEngine({
  video:$('decoder'),canvas:$('canvas'),getProject:workingSequence,getAssets:()=>assets,resolveUrl,
  getTransportDuration:()=>source?0:audioTimelineEnd,
  onTime(at,running) {
    if (source) source.at=at;
    else time=at;
    renderTime();
    if (!source && running) {
      publishTransport('clock');
      if (loop && loopRange && at>=loopRange.end && !recorder && !exportBusy) restartLoop();
    }
  },
  onState(state) {
    const wasRunning=!!playback.running;
    const ended=wasRunning && !state.playing && monitorTime()>=monitorEnd()-.005;
    playback=state;
    if (state.error) error=String(state.error.message || state.error);
    renderTransport();
    if (!source && wasRunning!==!!state.running) {
      if (!state.running) resetAudioMonitor();
      publishTransport(state.running?'play':'pause');
    }
    if (ended && loop && !recorder && !exportBusy) restartLoop();
  },
});
function publishTransport(intent,force=false) {
  if (radioReadyFor!==project.id) return;
  const now=performance.now();
  if (intent==='clock' && !force && now-lastClockSent<90) return;
  lastClockSent=now;
  radio.notify('vtx-classic:transport-state',{
    intent,time,duration:programEnd(),sequence:++transportSequence,pass:transportPass,
    playing:!source && !!playback.running,
    starting:!source && (waiting||!!playback.playing) && !playback.running,
    sampledAt:performance.timeOrigin+now,
    loop:{enabled:loop,start:loopRange?.start ?? 0,end:loopRange?.end ?? programEnd()},
  });
}
function alignAudioMonitor() {
  const excluded=audioMonitorReady && playback.running && !source ?
    project.clips.filter(clip=>audioLinkedSources.has(clip.id)||audioLinkedClips.has(clip.radioClipId)).map(clip=>clip.id) : [];
  engine.setMonitorExclusions(new Set(excluded));
}
function resetAudioMonitor() {
  audioMonitorReady=false;
  alignAudioMonitor();
}
function restartLoop() {
  if (loopQueued) return;
  loopQueued=true;
  const ticket=playTicket;
  queueMicrotask(()=>{
    loopQueued=false;
    if (ticket===playTicket && loop) void play(source?0:loopRange?.start ?? 0,{restart:true});
  });
}
function primeClassicTransport() {
  if (source || radioReadyFor!==project.id) return;
  try { $('audio-frame').contentWindow?.vtxClassicSync?.primeTransport?.(); }
  catch { /* The audio pane can change projects during a transport gesture. */ }
}
function renderTime() {
  if (document.activeElement!==$('time')) $('time').value=clock(monitorTime());
  $('duration').value=clock(monitorEnd());
  if (cursor) cursor.style.setProperty('--x',clamp(time/scale*100,0,100)+'%');
  const sourceRange=$('source-position');
  if (sourceRange && document.activeElement!==sourceRange) sourceRange.value=source.at;
}
function renderTransport() {
  const busy=waiting || playback.buffering;
  let playText=playback.playing?'Ⅱ':'▶';
  if (waiting&&!playback.playing) playText='…';
  $('play').textContent=playText;
  $('play').setAttribute('aria-label',playback.playing || waiting?'Pause':'Play');
  $('play').disabled=exportBusy || (!monitorEnd() && !recorder);
  $('export').disabled=exportBusy || !!recorder;
  $('record').disabled=openingMic || exportBusy;
  let recordText='● Record';
  if (openingMic) recordText='Opening input…';
  else if (recorder) recordText=recorder.started?'■ Finish take':'Cancel take';
  $('record').textContent=recordText;
  $('record').setAttribute('aria-pressed',!!recorder);
  let msg=error || (busy?'Preparing media…':playback.mediaWarning || '');
  if (openingMic) msg='Opening microphone…';
  else if (recorder) msg=recorder.started?'Recording · '+(pitchLabel || clock(time-recorder.at)):'Arming microphone…';
  const banner=$('playback-status');banner.hidden=!msg;banner.value=msg;
}
function showProgram() {
  if (!source) return;
  pauseMonitor();
  source=null; error='';
  $('source-controls').hidden=true;
  $('source-controls').replaceChildren();
  $('program').hidden=true;
  $('monitor-title').textContent='Program';
  engine.seek(time);
  renderMonitor();
  publishTransport('seek');
}
function renderMonitor() {
  const pictured=source?.asset ? ['video','image'].includes(source.asset.kind) :
    project.clips.some(clip=>['video','image'].includes(assets.get(clip.assetId)?.kind)&&project.tracks.some(track=>track.id===clip.trackId&&track.kind==='video'));
  const empty=$('blank-screen');empty.hidden=pictured;
  empty.textContent=source || programEnd()?'Audio monitor · use Play to listen':'Place media from the bin to start the timeline.';
  engine.renderVideo();renderTime();renderTransport();
}
function seek(at,which='program',keepPlaying=true) {
  if (recorder || exportBusy) return;
  if (which==='program') deferredAudioPosition=null;
  const wasPlaying=which==='program'&&!source&&(waiting||playback.playing);
  if (which==='program') showProgram();
  const target=clamp(at,0,monitorEnd());
  error='';
  if (keepPlaying && wasPlaying && target<monitorEnd()) {
    primeClassicTransport();
    void play(target,{restart:true});
  } else {
    pauseMonitor(false);
    engine.seek(target);
    if (!source) publishTransport('seek');
  }
  renderTime();
  if (!source && version) {
    clearTimeout(viewTimer);
    viewTimer=setTimeout(()=>local.set('position:'+project.id,time),260);
  }
}
async function play(at=monitorTime(),{restart=false}={}) {
  if ((!restart&&waiting) || exportBusy || !monitorEnd()) return;
  const ticket=++playTicket, program=!source;
  if (program) {
    deferredAudioPosition=null;
    transportPass++;
    resetAudioMonitor();
  }
  const limit=program && loop && loopRange ? loopRange : null;
  let position=at;
  if (limit && (at<limit.start || at>=limit.end)) position=limit.start;
  else if (at>=monitorEnd()-.005) position=0;
  error='';waiting=true;renderTransport();
  try {
    const started=engine.play(position);
    if (program) publishTransport('seek');
    await started;
  }
  catch(reason) {error=reason.message;}
  finally {
    if (ticket===playTicket) {
      waiting=false;renderTransport();
      if (program && !playback.playing) publishTransport('pause');
    }
  }
}
function pauseMonitor(publish=true) {
  playTicket++;waiting=false;
  if (!source) {
    transportPass++;
    resetAudioMonitor();
  }
  engine.pause();
  if (!source && publish) publishTransport('pause');
}
function togglePlay() {
  if (recorder) return;
  if (waiting || playback.playing) pauseMonitor();
  else {
    primeClassicTransport();
    void play();
  }
}

function updateProjectList() {
  const list=[['','Open project…'],...projects.map(item=>[item.id,item.name])];
  $('projects').replaceChildren(...list.map(([id,name])=>new Option(name,id)));
  $('projects').value=projects.some(item=>item.id===project.id)?project.id:'';
}
async function refreshProjects() {
  try { projects=(await api('/api/projects')).projects;updateProjectList(); }
  catch(error) { if (!projects.length) note(error.message); }
}
function registerProject() {
  const record={id:project.id,name:project.name,version,updatedAt:new Date().toISOString()};
  projects=[record,...projects.filter(item=>item.id!==record.id)];
  updateProjectList();
}
function markDirty() {
  revision++; dirty=true;
  locate(project.id);
  local.set('draft:'+project.id,{project,version});
  if (!conflict) mediaStatus();
  clearTimeout(saveTimer);
  saveTimer=setTimeout(()=>void save(),580);
}
function modify(mutator,{history=true,draw=true}={}) {
  if (recorder || openingMic || exportBusy) {note('Finish the current operation first.');return false;}
  if (history) {past.push(copy(project));past=past.slice(-60);future=[];}
  mutator(project);
  includeMedia(project,project.clips.map(clip=>clip.assetId));
  markDirty();
  if (draw) render();
  return true;
}
function restore(redo=false) {
  if (recorder || exportBusy) return;
  const stack=redo?future:past;
  if (!stack.length) return;
  engine.pause();
  (redo?past:future).push(copy(project));
  const bin=project.mediaIds.slice();
  project=stack.pop();
  project.mediaIds=bin;
  includeMedia(project,project.clips.map(clip=>clip.assetId));
  markDirty();render();
}
function showConflict() {
  dialog(window.__vtxLocalStorage?'A newer revision exists in this browser':'Another device saved this project',el('p',null,'Open its current revision or keep your edits as a new project.'),
    row(button(window.__vtxLocalStorage?'Open saved revision':'Open cloud revision',()=>{
      const remote=conflict;
      local.remove('draft:'+project.id);
      activate(normalizeProject(remote.data,remote.id),remote.version);
      close();
    }),button('Keep my edits as a new project',async event=>{
      const owner=project.id;
      const priorDraft=local.get('draft:'+owner);
      const draft=copy(project);draft.id=uuid();draft.name=project.name.slice(0,84)+' · Recovered';
      const control=event.currentTarget;
      control.disabled=true;
      try {
        if (!await flushRadio()) return;
        await copyAudioSession(owner,draft.id);
        if (project.id!==owner) return;
        activate(draft);markDirty();close();
        if (await save() && JSON.stringify(local.get('draft:'+owner))===JSON.stringify(priorDraft)) {
          local.remove('draft:'+owner);
        }
      } catch(error) {
        note('Could not copy the Audio session. '+error.message);
      } finally { control.disabled=false; }
    },{primary:true})));
}
function reportSaveFailure(error,force) {
  if (error.status===409 && error.result.project) {conflict=error.result.project;status('conflict','Save conflict');if(force)showConflict();}
  else { status('error','Draft on this device'); if(force)note(error.message); }
}
async function save(force=false) {
  clearTimeout(saveTimer);
  for (;;) {
    const inFlight = saving;
    if (!inFlight) break;
    await inFlight;
  }
  if (conflict) {if(force) { showConflict(); } return false;}
  if (pendingInProject()) {
    mediaStatus();
    if (force) note('Wait for uploads or retry, relink or remove missing media in the bin.');
    return false;
  }
  if (!dirty && (!force || version)) return true;
  const snapshot=copy(project), sequence=revision, base=version;
  status('working','Saving…');
  const task=(async()=>{
    try {
      const {project:saved}=await api(route(snapshot.id),{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({version:base,data:snapshot})});
      if (project.id!==snapshot.id) return true;
      version=saved.version;
      locate(project.id);
      registerProject();
      if (sequence===revision) {dirty=false;local.remove('draft:'+project.id);status('saved',window.__vtxLocalStorage?'Saved locally':'Saved to cloud');}
      else {
        local.set('draft:'+project.id,{project,version});
        saveTimer=setTimeout(()=>void save(),180);
      }
      return true;
    } catch(error) {reportSaveFailure(error,force);return false;}
  })();
  saving=task;
  try { return await task; } finally { if(saving===task) saving=null; }
}
function activate(next,versionNumber=0) {
  showProgram();pauseMonitor();
  if (project.id!==next.id) {
    radio.deactivate();
    radioReadyFor=null;radioMediaSignature='';
    audioTimelineEnd=0;audioLinkedSources.clear();audioLinkedClips.clear();
    loopRange=null;resetAudioMonitor();
    $('audio-link-state').textContent='';
  }
  project=next;version=versionNumber;dirty=false;conflict=null;past=[];future=[];
  selectedTrack=null;selectedClip=null;selectedAsset=null;pitchResult=null;
  $('bin-scope').value='project';$('bin-search').value='';
  const restored=version ? Number(local.get('position:'+project.id)) || 0 : 0;
  deferredAudioPosition=restored>programEnd()?restored:null;
  time=clamp(restored,0,programEnd());
  locate(version?project.id:null);
  $('project-name').value=project.name;
  engine.seek(time);
  if (pendingInProject()) mediaStatus();
  else {
    let message='New project';
    if (version) message=window.__vtxLocalStorage?'Saved locally':'Saved to cloud';
    status('saved',message);
  }
  render();
  if (dockStarted) radio.activate(project.id);
}
async function restoreClassicSettings(next,id,remote) {
  if (!remote || next.classicMediaChecked) return;
  const legacy=await api(route('classic_'+id)).catch(()=>null);
  if (legacy) {
    mergeClassicSettings(next,legacy.project?.data);
    next.classicMediaChecked=true;
  }
}
function activateOpenedProject(next,draft,remote) {
  if (draft && (!remote || draft.version===remote.version)) {
    activate(next,draft.version);
    markDirty();
  } else if (draft) {
    activate(next,draft.version);
    conflict=remote;dirty=true;status('conflict','Save conflict');
  } else activate(next,remote.version);
}
async function openProject(id,{initial=false}={}) {
  if (!id || loading || recorder || openingMic || imports || exportBusy || radioTransfer) {updateProjectList();return;}
  loading=true;
  $('projects').disabled=true;
  try {
    if (!initial && !await flushRadio()) return;
    if (!initial && dirty && !await save(true)) return;
    status('working','Opening…');
    const draft=local.get('draft:'+id);
    const {project:remote}=await api(route(id)).catch(error=>{
      if (draft && error.status==null) return {project:null};
      throw error;
    });
    if (!remote && !draft) throw new Error('That project is unavailable.');
    const next=normalizeProject(draft?.project || remote.data,id);
    await restoreClassicSettings(next,id,remote);
    activateOpenedProject(next,draft,remote);
  } catch(error) {status('error','Project unavailable');note(error.message);}
  finally {loading=false;$('projects').disabled=false;updateProjectList();}
}
async function startProject(next,shouldSave=true,copyFrom=null) {
  if (recorder || openingMic || exportBusy || imports || loading || radioTransfer) {note('Finish the current operation first.');return;}
  if (!await flushRadio() || (dirty && !await save(true))) return;
  if (copyFrom) {
    try {
      await copyAudioSession(copyFrom,next.id);
    } catch(error) {note('Could not copy the Audio session. '+error.message);return;}
  }
  activate(normalizeProject(next,next.id));
  close();
  if (shouldSave) {markDirty();await save();}
}

async function copyAudioSession(sourceId,destinationId) {
  const {project:audio}=await api(route('classic_'+sourceId));
  if (audio) await api(route('classic_'+destinationId),{
    method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({version:0,data:audio.data}),
  });
}

function hydrateAssets(list) {
  const linked=new Map();
  const sidecars=[];
  for (const entry of list) {
    if (!/^(proxy|sound|video-audio)-/.test(entry.group || '')) continue;
    if (entry.group.startsWith('video-audio-')) {
      const key=entry.group.slice('video-audio-'.length), prior=linked.get(key)||{};
      linked.set(key,{...prior,audioId:entry.id});
      continue;
    }
    const [type,...id]=entry.group.split('-');
    const key=id.join('-'), prior=linked.get(key)||{};
    linked.set(key,type==='proxy'?{...prior,proxyUrl:entry.url}:{...prior,audioId:prior.audioId||entry.id,audioUrl:entry.url,audioSize:entry.size});
    if (type==='sound') sidecars.push(entry);
  }
  const next=new Map(list.filter(entry=>!/^(proxy|sound)-/.test(entry.group || '')).map(entry=>{
    const known=bearing.get(entry.id);
    return [entry.id,{...entry,...linked.get(entry.id),...(known?{driveUrl:known.url,group:known.group}:{}),source:'cloud'}];
  }));
  for (const item of sidecars) next.set(item.id,{...item,hiddenFromShared:true,source:'cloud'});
  return next;
}
async function refreshAssets() {
  const {assets:list}=await api('/api/assets');
  const next=hydrateAssets(list);
  for (const item of pending.values()) {
    if (next.has(item.id)) { pending.delete(item.id);void dropPending(item.id); }
    else next.set(item.id,item);
  }
  assets=next;
  render();
}
const extensionTypes={mp4:'video/mp4',m4v:'video/mp4',mov:'video/quicktime',webm:'video/webm',mkv:'video/x-matroska',avi:'video/x-msvideo',mxf:'video/mxf',wav:'audio/wav',mp3:'audio/mpeg',m4a:'audio/mp4',aac:'audio/aac',aif:'audio/aiff',aiff:'audio/aiff',flac:'audio/flac',ogg:'audio/ogg',opus:'audio/ogg',png:'image/png',jpg:'image/jpeg',jpeg:'image/jpeg',gif:'image/gif',webp:'image/webp',pdf:'application/pdf',md:'text/markdown'};
function guessType(file) {
  const guess=extensionTypes[file.name.split('.').at(-1).toLowerCase()];
  return (file.type && file.type!=='application/octet-stream'?file.type:guess || 'application/octet-stream').split(';')[0];
}
function readDuration(url,kind) {
  if (kind==='image') return Promise.resolve(5);
  if (!['audio','video'].includes(kind)) return Promise.resolve(0);
  return new Promise(resolve=>{
    const media=el(kind);
    const close=value=>{clearTimeout(timer);media.onloadedmetadata=null;media.onerror=null;media.removeAttribute('src');media.load();resolve(value);};
    const timer=setTimeout(()=>close(0),6000);
    media.preload='metadata';
    media.onloadedmetadata=()=>close(Number.isFinite(media.duration)?media.duration:0);
    media.onerror=()=>close(0);
    media.src=url;
  });
}
async function stage(file,duration,id=uuid()) {
  const type=guessType(file), family=type.split('/')[0];
  const kind=['audio','video','image'].includes(family)?family:'document';
  const url=URL.createObjectURL(file);
  const item={id,name:file.name,kind,type,url,file,size:file.size,group:'studio',source:'local',
    createdAt:new Date().toISOString(),duration:duration || await readDuration(url,kind)};
  local.set('import:'+item.id,{name:item.name,size:item.size,type:item.type});
  pending.set(item.id,item);assets.set(item.id,item);
  if (item.size<=256*1024*1024) void keepPending(item);
  return item;
}
async function upload(item) {
  if (!item || item.uploading) return false;
  item.uploading=true;item.error='';
  renderBin();
  try {
    const {asset}=await uploadMedia(item.id,item.file,{name:item.name,type:item.type,duration:item.duration,group:'studio',
      onProgress:(n,total)=>{$('bin-status').textContent=item.name+' · '+Math.floor(n/total*100)+'%';}});
    pending.delete(item.id);
    assets.set(item.id,{...asset,source:'cloud'});
    local.remove('import:'+item.id);
    await dropPending(item.id);
    setTimeout(()=>URL.revokeObjectURL(item.url),30000);
    return true;
  } catch(error) {item.error=error.message;mediaStatus();note(item.name+' · '+error.message);return false;}
  finally {
    item.uploading=false;
    renderBin();
    if (!imports && dirty && !pendingInProject()) void save();
  }
}
async function importMediaFile(file,owner,videos) {
  if (!file.size || file.size>maxMediaUploadSize) {note(file.name+' is empty or exceeds the upload limit.');return {added:0,saved:0};}
  const item=await stage(file);
  const added=owner===project.id ? 1 : 0;
  if (added) {includeMedia(project,[item.id]);markDirty();}
  renderBin();
  const saved=await upload(item) ? 1 : 0;
  if (saved && item.kind==='video') videos.push(item.id);
  return {added,saved};
}
async function importFiles(files) {
  if (!files.length || imports || recorder || openingMic || exportBusy) return;
  imports=true;$('import').disabled=true;
  const owner=project.id;
  let added=0, saved=0;
  const videos=[];
  $('bin-scope').value='project';$('bin-search').value='';
  try {
    for (const file of files) {
      const result=await importMediaFile(file,owner,videos);
      added+=result.added;saved+=result.saved;
    }
  } finally {
    imports=false;$('import').disabled=false;$('media-file').value='';
    if (dirty && !pendingInProject()) await save();
    render();
  }
  if (added) {
    const noun=added===1?'source added':'sources added';
    note(saved===added?added+' '+noun+' to Media Bin.':saved+' saved · '+(added-saved)+' pending in Media Bin.');
  }
  if (owner===project.id && videos.length) void syncProjectVideoAudio(videos);
}

function addToBin(asset) {
  if (projectBin().has(asset.id)) return;
  if(!modify(data=>includeMedia(data,[asset.id]),{history:false})) return;
  note('Added to this project’s Media Bin.');
}
function removeBin(asset) {
  if (project.clips.some(clip=>clip.assetId===asset.id)) {note('Remove its timeline clips before removing this source from the bin.');return;}
  if (modify(data=>{removeFromBin(data,asset.id);},{history:false})) local.remove('import:'+asset.id);
}
function binItem(asset,shared,bin) {
  const item=el('div','asset'); item.dataset.kind=asset.kind; item.dataset.active=selectedAsset===asset.id;
  let uploadStatus=null;
  if (asset.error) uploadStatus='Upload failed';
  else if (asset.uploading) uploadStatus='Uploading';
  else if (asset.source==='local') uploadStatus='Pending';
  const meta=[asset.kind,asset.duration?clock(asset.duration):null,asset.proxyUrl?'edit copy':null,uploadStatus].filter(Boolean).join(' · ');
  const main=el('div','asset-main');
  main.append(button(asset.name,()=>void openSource(asset),{title:'Preview '+asset.name}),el('small',null,meta));
  const ops=el('div','asset-actions');
  if (asset.source==='local' && !asset.uploading) ops.append(button('Retry',()=>void upload(asset),{title:'Retry '+asset.name}));
  if (shared && !bin.has(asset.id)) ops.append(button('Keep',()=>addToBin(asset),{title:'Add '+asset.name+' to project bin'}));
  if (asset.kind!=='document' && resolveUrl(asset)) {
    ops.append(button('Place',()=>void place(asset),{title:'Place '+asset.name+' at playhead'}));
    item.draggable=true;
    item.addEventListener('dragstart',event=>{event.dataTransfer.setData('text/vtx-source',asset.id);event.dataTransfer.effectAllowed='copy';});
  }
  if (!shared && !project.clips.some(clip=>clip.assetId===asset.id)) ops.append(button('−',()=>removeBin(asset),{title:'Remove '+asset.name+' from bin'}));
  item.append(el('span','asset-type',{video:'V',audio:'A',image:'I',document:'D'}[asset.kind]||'·'),main,ops);
  return item;
}

async function relinkDuration(file,family,referenced) {
  if (!referenced.length || !['audio','video'].includes(family)) return 0;
  const url=URL.createObjectURL(file);
  let duration;
  try { duration=await readDuration(url,family); } finally { URL.revokeObjectURL(url); }
  const required=Math.max(...referenced.map(clip=>clip.in+clip.duration*(clip.rate || 1)));
  if (!duration || duration+.05<required) {note('Choose media long enough to cover the edited clip.');return null;}
  return duration;
}

async function relinkMissing(file,id,owner,original) {
  if (!file || owner!==project.id || !projectBin().has(id) || assets.has(id) || imports) return;
  if (!file.size || file.size>maxMediaUploadSize ||
      (original && (file.size!==original.size || guessType(file)!==original.type))) {
    note('Choose the original file with the same format and size.');return;
  }
  const family=guessType(file).split('/')[0];
  const referenced=project.clips.filter(clip=>clip.assetId===id);
  const expected=new Set(referenced.map(clip=>project.tracks.find(track=>track.id===clip.trackId)?.kind).filter(Boolean));
  if ((expected.has('audio') && family!=='audio') || (expected.has('video') && !['video','image'].includes(family))) {
    note('Choose media compatible with the missing clip’s track.');return;
  }
  imports=true;
  try {
    const duration=await relinkDuration(file,family,referenced);
    if (duration===null) return;
    const replacement=await stage(file,duration,id);
    markDirty();
    if (await upload(replacement) && replacement.kind==='video') void syncProjectVideoAudio([id]);
  } finally {
    imports=false;
    render();
    if (!pendingInProject()) void save();
  }
}

function missingBinItem(id) {
  const original=local.get('import:'+id);
  const name=original?.name || project.clips.find(c=>c.assetId===id)?.sourceName || id;
  const item=el('div','asset');
  item.dataset.kind='missing';
  const main=el('div','asset-main');
  main.append(el('strong',null,name),el('small',null,'Missing media'));
  const owner=project.id;
  const relink=button('Relink',()=>{
    const picker=Object.assign(el('input'),{type:'file'});
    picker.onchange=()=>void relinkMissing(picker.files[0],id,owner,original);
    picker.click();
  });
  const actions=el('div','asset-actions');
  actions.append(relink,button('Remove',()=>removeBin({id})));
  item.append(el('span','asset-type','!'),main,actions);
  return item;
}

function binMatches(bin,shared,search) {
  const matches=[...assets.values()].filter(asset=>(shared ? !asset.hiddenFromShared : bin.has(asset.id)) && (!search || (asset.name+' '+asset.group).toLowerCase().includes(search)));
  if (!shared) matches.sort((a,b)=>project.mediaIds.indexOf(a.id)-project.mediaIds.indexOf(b.id));
  else matches.sort((a,b)=>(b.createdAt||'').localeCompare(a.createdAt||''));
  return matches;
}
function binEmptyMessage(search,shared) {
  if (search) return 'No files match your search.';
  if (shared) return 'The shared library is empty.';
  return 'Import files here or select Shared library. Place a source when you want it on the timeline.';
}
function renderBin() {
  const bin=projectBin(), shared=$('bin-scope').value==='shared', search=$('bin-search').value.trim().toLowerCase();
  const matches=binMatches(bin,shared,search);
  const list=document.createDocumentFragment();
  for (const asset of matches) list.append(binItem(asset,shared,bin));

  // Assets too large for the temporary store can leave a durable draft ID without
  // a file. Never invent media or attach another file with a matching name.
  if (!shared) for (const id of bin) if (!assets.has(id)) list.append(missingBinItem(id));
  if (!matches.length && !list.childNodes.length) list.append(el('p','hint',binEmptyMessage(search,shared)));
  $('bin-items').replaceChildren(list);
  if (![...pending.values()].some(item=>item.uploading)) $('bin-status').textContent=matches.length+' '+(matches.length===1?'source':'sources')+(shared?' in shared library':' in this project');
}

async function openSource(asset) {
  if (recorder || exportBusy) return;
  if (asset.kind==='document') { if(resolveUrl(asset)) { window.open(resolveUrl(asset),'_blank','noopener'); } return; }
  const duration=asset.duration || await readDuration(resolveUrl(asset),asset.kind);
  if (!duration) {note('This browser could not preview '+asset.name+'. Import a compatible playback copy.');return;}
  pauseMonitor();error='';selectedAsset=asset.id;selectedClip=null;selectedTrack=null;
  const kind=asset.kind==='audio'?'audio':'video';
  const track=makeTrack(project,kind);
  const take=makeClip({...asset,duration},track.id,0);
  source={asset,at:0,in:0,out:duration,sequence:{tracks:[track],clips:[take],duration}};
  $('monitor-title').textContent=asset.name;
  $('program').hidden=false;
  const range=Object.assign(el('input'),{id:'source-position',type:'range',min:0,max:duration,step:.02,value:0});
  range.setAttribute('aria-label','Source position');range.addEventListener('input',()=>seek(+range.value,'source'));
  const marks=el('small',null,clock(0)+' → '+clock(duration));
  const mark=key=>{
    if (key==='in') source.in=clamp(source.at,0,Math.max(0,source.out-frame));
    else source.out=clamp(source.at,Math.min(duration,source.in+frame),duration);
    marks.textContent=clock(source.in)+' → '+clock(source.out);
  };
  const options=[range,button('Mark in',()=>mark('in')),button('Mark out',()=>mark('out'))];
  if (asset.kind==='image') options.splice(0,3);
  options.push(button('Place range',()=>void place(asset,{in:source.in,duration:source.out-source.in}),{primary:true}),marks);
  $('source-controls').replaceChildren(...options);$('source-controls').hidden=false;
  engine.seek(0);renderMonitor();renderBin();renderInspector();
}

function insertTrack(track) {
  if (track.kind==='video') project.tracks.unshift(track);else project.tracks.push(track);
}
function addTrack(kind) {
  const track=makeTrack(project,kind);
  if (!modify(()=>{insertTrack(track);selectedTrack=track.id;selectedClip=null;})) return null;
  reveal(track.id);
  return track;
}
async function place(asset,{trackId,time:at=time,in:offset=0,duration,useSelection=true}={}) {
  if (!resolveUrl(asset) || asset.kind==='document' || recorder || exportBusy) return;
  const owner=project.id;
  const preferredId=trackId || (useSelection?selectedTrack:null);
  const hadPreferred=project.tracks.some(track=>track.id===preferredId);
  const length=asset.duration || await readDuration(resolveUrl(asset),asset.kind);
  if (!length || project.id!==owner) {if(!length) { note('Use a browser-compatible copy of '+asset.name+'.'); } return;}
  if (hadPreferred && !project.tracks.some(track=>track.id===preferredId)) {note('The selected track no longer exists. Choose a track and try again.');return;}
  const kind=asset.kind==='audio'?'audio':'video';
  const span=Math.max(frame,Math.min(duration ?? length-offset,length-offset));
  const target=placementTarget(project,kind,at,span,preferredId,Boolean(trackId));
  if (target.error==='incompatible') {note(kind==='audio'?'Drop this source on an audio track.':'Drop this source on a video track.');return;}
  if (target.error==='occupied') {note('This range is occupied. Move the clip or choose an empty lane.');return;}
  const found=target.track;
  const track=found || makeTrack(project,kind);
  const clip=makeClip({...asset,duration:length},track.id,Math.max(0,at),{in:offset,duration:span});
  if (!clip) {note('Choose a non-empty source range.');return;}
  showProgram();
  if(!modify(()=>{if(!found) { insertTrack(track); } project.clips.push(clip);selectedTrack=track.id;selectedClip=clip.id;selectedAsset=asset.id;}))return;
  seek(clip.start);reveal(track.id,clip.start);
  return clip;
}

function reveal(trackId,at) {
  requestAnimationFrame(()=>{
    const scrolling=$('timeline-scroll'), row=scrolling.querySelector('.track-row[data-track="'+CSS.escape(trackId)+'"]');
    if (!row) return;
    const viewport=scrolling.getBoundingClientRect(), rect=row.getBoundingClientRect();
    if (rect.top<viewport.top+31) scrolling.scrollTop+=rect.top-viewport.top-31;
    else if (rect.bottom>viewport.bottom) scrolling.scrollTop+=rect.bottom-viewport.bottom;
    if (at==null) return;
    const lane=row.querySelector('.lane');
    const x=lane.offsetLeft+lane.clientWidth*at/scale;
    if(x>scrolling.scrollLeft+scrolling.clientWidth-45 || x<scrolling.scrollLeft+lane.offsetLeft)
      scrolling.scrollLeft=Math.max(0,x-lane.offsetLeft-35);
  });
}
function selectTrack(id) {
  selectedTrack=id;
  selectedClip=null;
  selectedAsset=null;
  renderSelection();
}
function selectClip(id) {
  const clip=project.clips.find(clip=>clip.id===id);
  if (!clip) return;
  showProgram();
  selectedClip=id;selectedTrack=clip.trackId;selectedAsset=clip.assetId;
  renderSelection();
}
function renderSelection() {
  $('timeline-grid').querySelectorAll('.track-row').forEach(node=>{node.dataset.selected=node.dataset.track===selectedTrack;});
  $('timeline-grid').querySelectorAll('.clip').forEach(node=>{
    const selected=node.dataset.clip===selectedClip;
    node.dataset.selected=selected;
    node.setAttribute('aria-pressed',selected);
  });
  $('split').disabled=!activeClip();
  renderBin();renderInspector();
  $('mixer-channels').querySelectorAll('.mix-strip').forEach(node=>{node.dataset.selected=node.dataset.track===selectedTrack;});
}
function keyOffset(clip,delta) {
  if (!delta || !clip.keyframes?.length) return {};
  if (delta<0) return {keyframes:clip.keyframes.map(key=>({...key,time:ms(key.time-delta)}))};
  return {...keyframeValues(clip,delta),keyframes:clip.keyframes.filter(key=>key.time>delta).map(key=>({...key,time:ms(key.time-delta)}))};
}
function editClip(id,patch) {
  const clip=project.clips.find(clip=>clip.id===id);
  if (!clip) return;
  if ((patch.start!=null || patch.duration!=null || patch.trackId!=null) &&
      occupiedRange(project,patch.trackId ?? clip.trackId,patch.start ?? clip.start,patch.duration ?? clip.duration,id)) {
    note('This range is occupied. Move the clip or choose an empty lane.');
    renderInspector();
    return;
  }
  const trim=patch.duration!=null && patch.duration!==clip.duration && patch.start!=null && patch.start!==clip.start;
  const keys=trim?keyOffset(clip,patch.start-clip.start):{};
  const resume=playback.playing&&!source;
  engine.pause();
  if (modify(()=>{Object.assign(clip,keys,patch);selectedTrack=clip.trackId;})) {
    if (resume) void play();
    else if (!source) engine.seek(clamp(time,0,sequenceEnd(project)));
  }
}
function editTrack(id,patch) {
  const track=project.tracks.find(track=>track.id===id);
  if (!track) return;
  const resume=playback.playing&&!source;
  engine.pause();
  if (modify(()=>{Object.assign(track,patch);}) && resume) void play();
}
function split() {
  if (!activeClip()) {note('Select a clip to split at the playhead.');return;}
  const clip=activeClip();
  if(time<=clip.start+frame/2 || time>=clip.start+clip.duration-frame/2) {note('Put the playhead inside the clip.');return;}
  engine.pause();
  modify(()=>{
    const result=splitClip(project,clip.id,time);
    if (result) selectedClip=result.right.id;
  });
}
function removeClip() {
  if (!activeClip()) return;
  engine.pause();
  modify(()=>{project.clips=project.clips.filter(clip=>clip.id!==selectedClip);selectedClip=null;});
  seek(Math.min(time,sequenceEnd(project)));
}
function duplicateClip() {
  const clip=activeClip();
  if (!clip) return;
  const clone={...withoutRadioLink(clip),id:uuid(),start:ms(clip.start+clip.duration)};
  if (occupiedRange(project,clone.trackId,clone.start,clone.duration)) {
    note('The next range is occupied. Move the clip or choose an empty lane.');
    return;
  }
  if (modify(()=>{project.clips.push(clone);selectedClip=clone.id;})) seek(clone.start);
}
function removeTrack() {
  const track=activeTrack();
  if (!track) return;
  const clips=project.clips.filter(clip=>clip.trackId===track.id);
  dialog('Remove '+track.name+'?',el('p',null,clips.length?'This removes its timeline clips. Their source files stay in the Media Bin.':'This removes the empty track.'),
    row(button('Remove track',()=>{
      engine.pause();
      if (modify(()=>{project.tracks=project.tracks.filter(item=>item.id!==track.id);project.clips=project.clips.filter(item=>item.trackId!==track.id);selectedTrack=null;selectedClip=null;})) {
        close();seek(Math.min(time,sequenceEnd(project)));
      }
    },{primary:true})));
}
function moveTrack(offset) {
  const track=activeTrack(), index=project.tracks.indexOf(track), other=project.tracks[index+offset];
  if (!track || !other || other.kind!==track.kind) return;
  modify(()=>{project.tracks.splice(index,1);project.tracks.splice(index+offset,0,track);});
}
function renderTimeline() {
  const result=drawTimeline({project:{...project,duration:programEnd()},assets,selectedTrack,selectedClip,time,zoom:+$('zoom').value,snap,ui,
    onSeek:seek,onSelectTrack:selectTrack,onSelectClip:selectClip,
    onPlace:(id,trackId,at)=>void place(assets.get(id),{trackId,time:at}),
    onDropFiles:()=>note('Import the files into the Media Bin, then place each source on the timeline.'),
    onEditClip:editClip,onCue:cue=>seek(cue.time),onTrackControls:openTrackControls});
  scale=result.scale;cursor=result.cursor;
  $('timeline-grid').replaceChildren(result.content);
  $('timeline-status').textContent=project.tracks.length+(project.tracks.length===1?' track · ':' tracks · ')+project.clips.length+(project.clips.length===1?' clip':' clips');
  $('undo').disabled=!past.length;
  $('redo').disabled=!future.length;
  $('split').disabled=!activeClip();
  renderTime();
}
function keyframeDialog(clip,at=ms(time-clip.start)) {
  if (at<0 || at>clip.duration) {note('Set the playhead inside the clip.');return;}
  const picture=['video','image'].includes(assets.get(clip.assetId)?.kind);
  const data={time:at,gain:keyframeValues(clip,at).gain};
  if (picture) for (const name of ['opacity','scale','positionX','positionY']) data[name]=keyframeValues(clip,at)[name];
  const bounds={gain:['Gain',0,3,.05],opacity:['Opacity',0,1,.05],scale:['Scale',.25,3,.05],
    positionX:['Horizontal (%)',-150,150,1],positionY:['Vertical (%)',-150,150,1]};
  const controls=Object.keys(data).filter(key=>key!=='time').map(key=>{
    const [label,min,max,step]=bounds[key];
    const input=Object.assign(el('input'),{type:'number',min,max,step,value:data[key]});
    return [key,field(label,input),input];
  });
  const actions=row(button('Set keyframe',()=>{
    for (const [key,,input] of controls) if(Number.isFinite(input.valueAsNumber)) data[key]=clamp(input.valueAsNumber,+input.min,+input.max);
    editClip(clip.id,{keyframes:[...(clip.keyframes||[]).filter(key=>key.time!==at),data].sort((a,b)=>a.time-b.time)});
    close();
  },{primary:true}));
  if(clip.keyframes?.some(key=>key.time===at)) actions.append(button('Remove keyframe',()=>{
    editClip(clip.id,{keyframes:clip.keyframes.filter(key=>key.time!==at)});close();
  }));
  dialog('Keyframe at '+clock(at)+' in clip',...controls.map(entry=>entry[1]),actions);
}
function renderInspector() {
  const clip=activeClip(), track=activeTrack(), asset=activeAsset();
  let selection='';
  if (clip) selection='Clip';
  else if (track) selection='Track';
  else if (asset) selection='Source';
  $('selection-label').textContent=selection;
  const panel=drawInspector({ui,project,track,clip,asset,source,expanded,time,looks,effects,
    onClip:patch=>editClip(clip.id,patch),onTrack:patch=>editTrack(track.id,patch),onKeyframe:keyframeDialog,
    onRemoveClip:removeClip,onRemoveTrack:removeTrack,onDuplicateClip:duplicateClip,onMoveTrack:moveTrack,
    onPrepare:prepareDialog,onPitch:pitchDialog,onExtract:extractDialog});
  if (canEditAudio(asset) || (track && project.clips.some(item=>item.trackId===track.id&&canEditAudio(assets.get(item.assetId))))) {
    let label='Edit in Audio';
    if (clip) label='Edit clip audio';
    else if (track) label='Edit track audio';
    const transfer=button(label,()=>{
      let request;
      if (clip) request={clipId:clip.id};
      else if (track) request={trackId:track.id};
      else request={assetId:asset.id,sourceRange:source?.asset.id===asset.id?{in:source.in,out:source.out}:undefined};
      void sendToAudio(request);
    });
    transfer.className='edit-audio';panel.append(transfer);
  }
  if (clip && asset?.kind==='video') {
    const paired=project.clips.filter(item=>item.audioSourceClipId===clip.id);
    if (paired.length) {
      const useEdited=useEdit=>{
        const resume=playback.playing&&!source;
        engine.pause();
        if (modify(()=>{clip.audioMuted=useEdit;for(const item of paired)item.audioMuted=!useEdit;}) && resume) void play();
      };
      panel.append(row(button('Use edited audio',()=>useEdited(true)),button('Use source audio',()=>useEdited(false))));
    }
  }
  $('inspector-body').replaceChildren(panel);
}
const decibels = value => value>.001 ? Math.round(20*Math.log10(value)*10)/10 : -60;
const linear = db => db<=-60 ? 0 : Math.pow(10,db/20);
function trackSourceNames(id) {
  return [...new Set(project.clips.filter(clip=>clip.trackId===id).map(sourceLabel))];
}
function mixControls(track,includePicture=false) {
  const {id}=track, picture=track.kind==='video';
  const muteKey=picture?'audioMuted':'muted', soloKey=picture?'audioSolo':'solo';
  const gain=Object.assign(el('input'),{type:'range',min:-60,max:12,step:.5,value:decibels(track.gain??1)});
  gain.setAttribute('aria-label','Gain for '+track.name);
  const value=el('output',null,gain.value+' dB'), gainField=field('Gain',gain);
  gainField.append(value);
  gain.addEventListener('input',()=>{value.value=gain.value+' dB';});
  gain.addEventListener('change',()=>editTrack(id,{gain:linear(+gain.value)}));
  const pan=Object.assign(el('input'),{type:'range',min:-1,max:1,step:.05,value:track.pan || 0});
  pan.setAttribute('aria-label','Pan for '+track.name);
  pan.addEventListener('change',()=>editTrack(id,{pan:+pan.value}));
  const toggle=(label,key)=>{
    const control=flip(label,!!track[key],()=>{
      editTrack(id,{[key]:!track[key]});
      control.setAttribute('aria-pressed',!!track[key]);
    },label+' for '+track.name);
    return control;
  };
  const actions=row(toggle('Mute audio',muteKey),toggle('Solo audio',soloKey));
  if (picture && includePicture) actions.append(toggle('Hide picture','videoHidden'),toggle('Solo picture','videoSolo'));
  return [actions,gainField,field('Pan',pan)];
}
function renderVideoMixer() {
  const fragment=document.createDocumentFragment();
  for (const track of project.tracks) {
    const strip=el('section','mix-strip');
    strip.dataset.track=track.id;strip.dataset.selected=track.id===selectedTrack;
    const sources=trackSourceNames(track.id);
    const name=button(track.name,()=>{selectTrack(track.id);reveal(track.id);},{title:'Select '+track.name+' in timeline'});
    name.className='mix-label';
    const description=el('small',null,sources.length?sources.join(' · '):'Empty track');
    description.title=sources.join('\n');
    strip.append(name,description,...mixControls(track));
    fragment.append(strip);
  }
  if(!project.tracks.length)fragment.append(el('p','hint','Track controls appear here when you add tracks.'));
  $('mixer-channels').replaceChildren(fragment);
}
function openTrackControls(id,anchor) {
  const track=project.tracks.find(item=>item.id===id);
  if (!track) return;
  const popup=$('track-menu'),sources=el('ul');
  sources.append(...trackSourceNames(id).map(name=>el('li',null,name)));
  popup.replaceChildren(el('h3',null,track.name),sources,...mixControls(track,true));
  const bounds=anchor.getBoundingClientRect();
  popup.hidden=false;
  if (popup.showPopover && !popup.matches(':popover-open')) popup.showPopover();
  popup.style.left=Math.max(6,Math.min(bounds.left,innerWidth-popup.offsetWidth-6))+'px';
  popup.style.top=Math.max(6,bounds.bottom+popup.offsetHeight<innerHeight-40?bounds.bottom:bounds.top-popup.offsetHeight)+'px';
}
function render() {
  if (document.activeElement!==$('project-name')) $('project-name').value=project.name;
  $('project-summary').textContent=project.mediaIds.length+(project.mediaIds.length===1?' source':' sources')+' · '+clock(sequenceEnd(project));
  renderBin();renderTimeline();renderInspector();renderVideoMixer();renderMonitor();renderAudioSources();sendAudioMedia();alignAudioMonitor();
}

function wireSplit(divider,panel,{min,max,apply,persist}) {
  const height=()=>Math.round(panel.getBoundingClientRect().height);
  const updateAria=()=>{
    divider.setAttribute('aria-valuemin',min());
    divider.setAttribute('aria-valuenow',height());
    divider.setAttribute('aria-valuemax',max());
  };
  const adjust=value=>{
    apply(clamp(Math.round(value),min(),max()));
    updateAria();
  };
  new ResizeObserver(updateAria).observe(panel);
  divider.addEventListener('pointerdown',event=>{
    if(event.button!==0)return;
    const start=event.clientY, original=height(), pointer=event.pointerId;
    divider.setPointerCapture(pointer);
    const drag=move=>{if(move.pointerId===pointer)adjust(original+start-move.clientY);};
    const done=end=>{
      if(end.pointerId!==pointer)return;
      divider.removeEventListener('pointermove',drag);
      divider.removeEventListener('lostpointercapture',done);
      persist(height());
    };
    divider.addEventListener('pointermove',drag);
    divider.addEventListener('lostpointercapture',done);
  });
  divider.addEventListener('keydown',event=>{
    const values={ArrowUp:height()+14,ArrowDown:height()-14,Home:min(),End:max()};
    if(!(event.key in values))return;
    event.preventDefault();event.stopPropagation();adjust(values[event.key]);persist(height());
  });
}

function setupWorkspace() {
  const root=$('production-workspace'), video=$('video-workspace'), splitter=$('audio-divider');
  const compact=matchMedia('(max-width:730px)');
  const variant=()=>compact.matches?'compact':'wide';
  const px=(name)=>parseFloat(getComputedStyle(root).getPropertyValue(name))||0;
  const setSize=(node,name,value)=>node.style.setProperty(name,value+'px');
  for(const size of ['compact','wide']) {
    const saved=local.get('size:audio-'+size);
    if(Number.isFinite(saved))setSize(root,'--audio-size-'+size,saved);
  }
  wireSplit(splitter,$('audio-workspace'),{
    min:()=>px('--audio-min'),
    max:()=>Math.max(px('--audio-min'),Math.floor(root.clientHeight-px('padding-bottom')-splitter.offsetHeight-px('--video-min'))),
    apply:value=>setSize(root,'--audio-size-'+variant(),value),
    persist:value=>local.set('size:audio-'+variant(),value),
  });
  const timelineSize=local.get('size:timeline');
  if(Number.isFinite(timelineSize)) setSize(video,'--timeline-size',timelineSize);
  const compactTimelineSize=local.get('size:timeline-compact');
  if(Number.isFinite(compactTimelineSize)) setSize(video,'--timeline-size-compact',compactTimelineSize);
  const showMixer=open=>{
    video.dataset.mixer=open?'open':'closed';
    $('show-video-mixer').setAttribute('aria-expanded',open);
  };
  showMixer(local.get('video-mixer')===true);
  click('show-video-mixer',()=>{
    const open=video.dataset.mixer!=='open';
    showMixer(open);local.set('video-mixer',open);
  });
  const timelineMin=()=>{
    if (compact.matches) return 96;
    return video.dataset.mixer==='open'?66:68;
  };
  const timelineMax=()=>{
    let fraction=.40;
    if (compact.matches) fraction=.65;
    else if (video.dataset.mixer==='open') fraction=.36;
    return Math.max(timelineMin(),Math.floor(video.clientHeight*fraction));
  };
  wireSplit($('timeline-divider'),$('timeline-pane'),{
    min:timelineMin,
    max:timelineMax,
    apply:value=>setSize(video,compact.matches?'--timeline-size-compact':'--timeline-size',value),
    persist:value=>local.set(compact.matches?'size:timeline-compact':'size:timeline',value),
  });
}
function cueDialog(marker) {
  const label=Object.assign(el('input'),{value:marker?.label || '',placeholder:'Describe this cue',maxLength:140});
  const when=Object.assign(el('input'),{value:clock(marker?.time ?? time)});
  const actions=row(button('Save cue',()=>{
    const value=parseClock(when.value), name=label.value.trim();
    if (!name || !Number.isFinite(value)) {note('Enter a cue label and a valid time.');return;}
    if (modify(()=>{
      const cue={id:marker?.id || uuid(),time:ms(value),label:name};
      project.markers=[...project.markers.filter(item=>item.id!==cue.id),cue].sort((a,b)=>a.time-b.time);
    })) close();
  },{primary:true}));
  if (marker) actions.append(button('Remove cue',()=>{
    modify(()=>{project.markers=project.markers.filter(item=>item.id!==marker.id);});close();
  }));
  dialog(marker?'Edit cue':'Add cue',field('Label',label),field('Time',when),actions);
}
function notesDialog() {
  const text=Object.assign(el('textarea'),{rows:5,maxLength:20000,value:project.notes||''});
  const cues=el('div','result-list');
  for(const cue of project.markers) {
    const line=el('div','result-row');
    line.append(button(clock(cue.time),()=>{close();seek(cue.time);}),el('span',null,cue.label),button('Edit',()=>cueDialog(cue)));
    cues.append(line);
  }
  dialog('Notes and cues',field('Project notes',text),row(button('Save notes',()=>{
    if(modify(()=>{project.notes=text.value;}))close();
  },{primary:true}),button('Add cue',()=>cueDialog())),cues);
}
function newDialog() {
  const name=Object.assign(el('input'),{maxLength:100,placeholder:'Untitled project'});
  const templates=select([['blank','Empty project'],...projectPresets.filter(([id])=>id!=='blank')],'blank');
  dialog('New project',field('Name',name),field('Start from',templates),row(button('Create project',()=>{
    const next=templates.value==='blank'?makeProject():sampleProject(templates.value);
    next.name=name.value.trim()||next.name;
    void startProject(next);
  },{primary:true})));
}
function reuseDialog() {
  const candidates=projects.filter(item=>item.id!==project.id);
  if (!candidates.length) {note('There is no other saved project to copy from.');return;}
  const source=select(candidates.map(row=>[row.id,row.name]));
  const kind=select([['all','All tracks'],['audio','Audio tracks'],['video','Video tracks']],'all');
  dialog('Copy tracks from a project',field('Project',source),field('Tracks',kind),row(button('Copy tracks',async()=>{
    const destination=project.id;
    try {
      const {project:remote}=await api(route(source.value));
      if (!remote || destination!==project.id) return;
      const data=normalizeProject(remote.data,remote.id);
      const merged=copyTracks(data,project,kind.value==='all'?['audio','video']:[kind.value]);
      if(merged.tracks.length===project.tracks.length) {note('There are no matching tracks.');return;}
      if(modify(()=>{project=merged;}))close();
    } catch(error) {note(error.message);}
  },{primary:true})));
}
function legacyDialog() {
  const sessions=select([['classic_'+project.id,'Classic session attached to this project'],['classic','Original standalone Classic session']]);
  dialog('Recover Classic tracks',el('p',null,'Copy its saved tracks into this timeline. Existing source files stay in the shared library.'),
    field('Session',sessions),row(button('Recover tracks',async()=>{
      const destination=project.id;
      try {
        const {project:remote}=await api(route(sessions.value));
        if (destination!==project.id) return;
        if (!remote) {note('That Classic session has no cloud save. You can import an old project JSON from Project options.');return;}
        const data=normalizeProject(remote.data);
        relinkClassicMedia(data,assets);
        if (!data.tracks.length && !data.mediaIds.length) {note('That session has no saved tracks or linked media.');return;}
        const merged=copyTracks(data,project,['audio']);
        if(modify(()=>{
          project=merged;
          mergeClassicSettings(project,remote.data);
          project.legacyClassic=data.legacyClassic || project.legacyClassic;
        })) {
          close();
          if (!data.tracks.length) note('Linked media is available in the Media Bin.');
        }
      } catch(error) {note(error.message);}
    },{primary:true})));
}

async function addRenderedSound(result,message='Sound added to Media Bin.') {
  const name=safeName((result.name || 'Audio').replace(/\.wav$/i,''))+'.wav';
  const file=new File([result.blob],name,{type:'audio/wav'});
  const owner=project.id;
  const asset=await stage(file,result.duration);
  if (project.id===owner) {
    includeMedia(project,[asset.id]);markDirty();
    $('bin-scope').value='project';$('bin-search').value='';
    selectedAsset=asset.id;
  }
  renderBin();
  const synced=await upload(asset);
  if (synced) note(message);
  return asset;
}
async function processSound(title,action) {
  dialog(title,el('p',null,'Rendering audio…'));
  try {await action();close();}
  catch(error) {dialog(title,el('p',null,error.message));}
}
function soundDialog() {
  const presets=select(soundPresets.map(item=>[item.id,item.category+' · '+item.name]));
  const length=Object.assign(el('input'),{type:'number',min:.1,max:60,step:.1,value:soundPresets[0].duration});
  const strength=Object.assign(el('input'),{type:'range',min:0,max:1,step:.05,value:.6});
  const tone=Object.assign(el('input'),{type:'range',min:0,max:1,step:.05,value:.55});
  presets.addEventListener('change',()=>{
    const preset=soundPresets.find(item=>item.id===presets.value);
    length.value=preset.duration;
    if (preset.category==='Vehicle' && Number.isFinite(project.vehicleTone)) tone.value=project.vehicleTone;
  });
  const launch=button('Create sound in Media Bin',()=>{
    if(!length.reportValidity()) return;
    void processSound('Creating sound',async()=>{
      const result=await renderSound({preset:presets.value,duration:length.valueAsNumber,intensity:+strength.value,tone:+tone.value});
      await addRenderedSound(result);
    });
  },{primary:true});
  dialog('Design sound',field('Preset',presets),field('Duration in seconds',length),field('Intensity',strength),field('Tone',tone),row(launch));
}
function audioRange(asset,clip) {
  const at=clip?.in ?? (source?.asset.id===asset.id ? source.in : 0);
  let length=asset.duration;
  if (clip) length=clip.duration*(clip.rate||1);
  else if (source?.asset.id===asset.id) length=source.out-source.in;
  return {start:at,end:Math.min(at+(length||120),at+120)};
}
function soundUrl(asset) {
  if (asset?.audioUrl) return asset.audioUrl;
  return resolveUrl(asset);
}
function prepareDialog(asset,clip) {
  if (!asset || !soundUrl(asset)) return;
  const {start,end}=audioRange(asset,clip);
  const controls={};
  const numeric=(name,label,value,min,max,step)=>{
    const input=Object.assign(el('input'),{type:'number',min,max,step,value});controls[name]=input;return field(label,input);
  };
  const fields=[numeric('start','Source in (s)',start,0,21600,.001),numeric('end','Source out (s)',end,0,21600,.001),
    numeric('gainDb','Gain (dB)',0,-36,18,.5),numeric('fadeIn','Fade in (s)',0,0,15,.01),numeric('fadeOut','Fade out (s)',0,0,15,.01),
    numeric('highPass','High-pass (Hz)',0,0,16000,1),numeric('lowPass','Low-pass (Hz)',0,0,20000,1),numeric('noiseGate','Gate (dB)',0,-90,0,1)];
  const toggles=['normalize','reverse'].map(key=>{
    controls[key]=Object.assign(el('input'),{type:'checkbox'});
    return field(key==='normalize'?'Normalize peaks':'Reverse',controls[key]);
  });
  const grid=el('div','controls');grid.append(...fields,...toggles);
  dialog('Prepare a sound copy',el('p',null,asset.name+' · Choose up to two minutes of source audio.'),grid,
    row(button('Create WAV in Media Bin',()=>{
      const values=Object.fromEntries(Object.entries(controls).map(([key,input])=>[key,input.type==='checkbox'?input.checked:input.valueAsNumber]));
      if(values.end<=values.start){note('Source out must come after source in.');return;}
      if(!values.noiseGate) delete values.noiseGate;
      if(!values.lowPass) delete values.lowPass;
      void processSound('Preparing audio',async()=>{
        const result=await prepareAudio(soundUrl(asset),values);
        await addRenderedSound({...result,name:safeName(asset.name.replace(/\.[^.]+$/,''))+' - prepared.wav'});
      });
    },{primary:true})));
}
function pitchDialog(asset,clip) {
  if (!asset || !soundUrl(asset)) return;
  const range=audioRange(asset,clip);
  dialog('Analysing pitch',el('p',null,asset.name));
  void analyzePitch(soundUrl(asset),range).then(result=>{
    pitchResult=result;
    const list=el('div','result-list');
    for (const found of result.notes.slice(0,130)) {
      const line=el('div','result-row');
      line.append(el('span',null,clock(found.start_s)),el('strong',null,found.note),
        el('span','muted',Number.isFinite(found.hz)?found.hz.toFixed(1)+' Hz':''));
      list.append(line);
    }
    let text='No stable monophonic pitch was detected.';
    if (result.notes.length) text=result.notes.length+' stable '+(result.notes.length===1?'note':'notes')+' detected. Export the analysis from Export.';
    dialog('Pitch analysis',el('p',null,text),list);
  }).catch(error=>dialog('Pitch analysis',el('p',null,error.message)));
}
function extractDialog(asset,clip) {
  if (!asset || asset.kind!=='video') return;
  const range=audioRange(asset,clip);
  void processSound('Extracting source audio',async()=>{
    const blob=await engine.extractAudio(asset,{in:range.start,duration:range.end-range.start});
    await addRenderedSound({blob,duration:range.end-range.start,name:safeName(asset.name.replace(/\.[^.]+$/,''))+' - audio.wav'});
  });
}

function endRecordingState(state) {
  if (recorder===state) recorder=null;
  state.stopPitch?.();
  state.stream.getTracks().forEach(track=>track.stop());
  state.context?.close().catch(()=>{});
  cancelAnimationFrame(recordFrame);
  pitchLabel='';
  engine.pause();
  renderTransport();
}
async function saveRecordedTake(state) {
  const elapsed=Math.max(frame,(performance.now()-state.clock)/1000);
  endRecordingState(state);
  const type=(state.capture.mimeType || 'audio/webm').split(';')[0];
  let suffix='webm';
  if (type.includes('mp4')) suffix='m4a';
  else if (type.includes('ogg')) suffix='ogg';
  const file=new File(state.parts,'Take '+new Date().toISOString().replace(/[:.]/g,'-')+'.'+suffix,{type});
  if(!file.size){note('No audio was captured.');return;}
  const asset=await stage(file,elapsed);
  let placed=false;
  if (project.id===state.owner) {
    includeMedia(project,[asset.id]);
    markDirty();
    const target=project.tracks.find(track=>track.id===state.trackId);
    if (target || !state.trackId) placed=!!await place(asset,{trackId:target?.id,time:state.at,useSelection:false});
  }
  if(await upload(asset)) {
    if (project.id!==state.owner) note('Take saved to the shared media library.');
    else note(placed?'Take saved to the project.':'Take saved to the Media Bin. Choose a free track to place it.');
  }
}
function monitorRecordingPitch(state) {
  const Audio=globalThis.AudioContext || globalThis.webkitAudioContext;
  if (!Audio) return;
  try {
    state.context=new Audio();
    state.context.resume().catch(()=>{});
    state.stopPitch=watchPitch(state.context,state.stream,reading=>{
      if (recorder===state) pitchLabel=reading.note?reading.note+' · '+Math.round(reading.hz)+' Hz':'';
    });
  } catch {}
}
function startRecordingCapture(state,at) {
  if (recorder!==state || state.started) return;
  state.at=at;state.clock=performance.now();state.started=true;
  state.capture.start();
  const update=()=>{if(recorder===state){renderTransport();recordFrame=requestAnimationFrame(update);}};
  update();
}
async function toggleRecord() {
  if (recorder) {
    if (recorder.started && recorder.capture.state!=='inactive') recorder.capture.stop();
    else endRecordingState(recorder);
    return;
  }
  if (openingMic || imports || exportBusy) return;
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {note('Microphone recording is unavailable in this browser.');return;}
  showProgram();engine.pause();
  openingMic=true;renderTransport();
  let stream;
  try {
    stream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,autoGainControl:false,noiseSuppression:false}});
    const capture=new MediaRecorder(stream);
    const state={capture,stream,owner:project.id,at:time,trackId:activeTrack()?.kind==='audio'?selectedTrack:null,parts:[],started:false};
    recorder=state;
    monitorRecordingPitch(state);
    capture.ondataavailable=event=>{if(event.data.size)state.parts.push(event.data);};
    capture.onerror=()=>{endRecordingState(state);note('The recording input was interrupted.');};
    capture.onstop=()=>{saveRecordedTake(state).catch(error=>note(error.message || 'Could not save the recorded take.'));};
    await engine.play(state.at,{onStart:at=>startRecordingCapture(state,at)});
    if (recorder===state && !playback.playing && !state.started) startRecordingCapture(state,state.at);
  } catch(error) {
    if(recorder) endRecordingState(recorder);
    else stream?.getTracks().forEach(track=>track.stop());
    note(error.message || 'Microphone permission is needed to record.');
  } finally {openingMic=false;renderTransport();}
}

function canEditAudio(asset) {
  return asset?.kind==='audio' || asset?.kind==='video';
}
function renderAudioSources() {
  const select=$('audio-source'), previous=select.value;
  const choices=[new Option('From Video…','')];
  const group=(label,options)=>{
    if (!options.length) return;
    const node=Object.assign(el('optgroup'),{label});
    node.append(...options);
    choices.push(node);
  };
  group('Video timeline',project.tracks.flatMap(track=>{
    const names=[...new Set(project.clips.filter(clip=>clip.trackId===track.id)
      .map(clip=>assets.get(clip.assetId)).filter(canEditAudio).map(asset=>asset.name))];
    return names.length?[new Option(track.name+' · '+names.join(', '),'track:'+track.id)]:[];
  }));
  group('Media Bin',project.mediaIds.map(id=>assets.get(id)).filter(canEditAudio)
    .filter(asset=>!asset.group?.startsWith('video-audio-')&&!asset.hiddenFromShared)
    .map(asset=>new Option(asset.name,'source:'+asset.id)));
  select.replaceChildren(...choices);
  select.value=previous;
  if (select.selectedIndex<0) select.selectedIndex=0;
  $('audio-open-source').disabled=!select.value || radioTransfer;
}
function sendAudioMedia() {
  if (radioReadyFor!==project.id) return;
  const assetIds=project.mediaIds.filter(id=>assets.get(id)?.kind==='audio');
  const signature=assetIds.join(',');
  if (signature!==radioMediaSignature && radio.notify('vtx-classic:project-media',{assetIds})) radioMediaSignature=signature;
}
async function flushRadio() {
  if (radioReadyFor!==project.id) return true;
  try {
    await radio.command('vtx-classic:save',{}, {timeout:30000});
    return true;
  } catch(error) {note(error.message);return false;}
}
async function saveWorkspace() {
  if (await flushRadio()) await save(true);
}
const projectAudioId = async videoId => {
  const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(videoId));
  return 'video-sound-'+[...new Uint8Array(digest).slice(0,16)].map(value=>value.toString(16).padStart(2,'0')).join('');
};
async function getVideoAudio(video) {
  if (video.audioId && assets.has(video.audioId)) return assets.get(video.audioId);
  if (videoAudioTasks.has(video.id)) return videoAudioTasks.get(video.id);
  const task=(async()=>{
    const id=await projectAudioId(video.id);
    if (assets.has(id)) return assets.get(id);
    const wav=await engine.extractAudio(video);
    const url=URL.createObjectURL(wav);
    const duration=await readDuration(url,'audio');
    URL.revokeObjectURL(url);
    if (!duration) throw new Error('No readable audio stream in '+video.name+'.');
    const name=safeName(video.name.replace(/\.[^.]+$/,'')).slice(0,85)+' - Audio.wav';
    const {asset}=await uploadMedia(id,wav,{name,type:'audio/wav',duration,group:('video-audio-'+video.id).slice(0,100)});
    const result={...asset,source:'cloud'};
    assets.set(id,result);
    if (assets.has(video.id)) assets.get(video.id).audioId=id;
    return result;
  })();
  videoAudioTasks.set(video.id,task);
  try {return await task;}
  finally {if(videoAudioTasks.get(video.id)===task)videoAudioTasks.delete(video.id);}
}
async function syncVideoAudioItem(id,owner,skipped) {
  if (project.id!==owner) return false;
  const video=assets.get(id);
  if (video?.kind!=='video' || video.source!=='cloud') return true;
  if (video.audioId && project.mediaIds.includes(video.audioId)) return true;
  if (failedVideoAudio.has(id)) {skipped.push(video.name);return true;}
  $('audio-link-state').textContent='Preparing video audio…';
  try {
    const audio=await getVideoAudio(video);
    if (project.id===owner && project.mediaIds.includes(id) && !project.mediaIds.includes(audio.id)) {
      includeMedia(project,[audio.id]);markDirty();render();
    }
  } catch(error) {failedVideoAudio.set(id,error.message);skipped.push(video.name);}
  return true;
}
async function syncProjectVideoAudio(ids=project.mediaIds) {
  const owner=project.id;
  if (videoAudioJob?.owner===owner) {
    ids.forEach(id=>videoAudioJob.ids.add(id));
    return videoAudioJob.promise;
  }
  const job={owner,ids:new Set(ids)};
  videoAudioJob=job;
  job.promise=(async()=>{
    const skipped=[];
    for (const id of job.ids) if (!await syncVideoAudioItem(id,owner,skipped)) return;
    if (project.id===owner) $('audio-link-state').textContent=skipped.length?'Audio could not be read from '+skipped.join(', ')+'.':'';
  })();
  try {await job.promise;}
  finally {if(videoAudioJob===job)videoAudioJob=null;}
}
async function sendToAudio(selection) {
  if (radioTransfer || recorder || openingMic || exportBusy || loading) return;
  const owner=project.id, missing=[];
  radioTransfer=true;
  renderAudioSources();
  try {
    const tracks=await tracksForAudio({project,assets,...selection,playhead:time,
      resolveVideoAudio:async(video,{offset})=>{
        const audio=await getVideoAudio(video);
        if (project.id!==owner) throw new DOMException('Project changed','AbortError');
        return {assetId:audio.id,offset};
      },
      onMissing:(name)=>missing.push(name)});
    if (project.id!==owner) return;
    radio.activate(owner);
    const used=[...new Set(tracks.flatMap(track=>track.clips.map(clip=>clip.assetId)))];
    if (used.some(id=>!project.mediaIds.includes(id))) {
      includeMedia(project,used);markDirty();render();
    }
    const result=await radio.command('vtx-classic:sequence',{mode:'append',tracks});
    note([...missing,...(result.missing||[])].length?'Opened available audio. Some sources could not be read.':'Audio ready to edit in Tracks.');
  } catch(error) {note(missing.length?'No readable audio in '+missing.join(', ')+'.':error.message);}
  finally {radioTransfer=false;renderAudioSources();}
}
async function receiveAudio(data,returned) {
  const owner=project.id;
  if (data.projectId!==owner || !data.assetIds?.length) return;
  await refreshAssets();
  if (project.id!==owner) return;
  const result=audioToVideo(project,assets,data);
  if (result.changed && !modify(()=>{project=result.project;},{history:data.mode==='arrangement'})) return;
  if (!returned) return;
  $('bin-scope').value='project';$('bin-search').value='';
  renderBin();
  if (result.missing.length) note('Some audio sources could not be opened.');
  else if (data.mode==='arrangement') note(result.added || result.updated?'Audio tracks are on the Video timeline. Select the picture clip to switch its audio.':'Audio tracks are already on the Video timeline.');
  else note('Audio is ready in the Video Media Bin.');
}
function setProgramLoop(enabled,range=null) {
  loop=enabled;loopRange=enabled?range:null;
  $('loop').setAttribute('aria-pressed',loop);
  publishTransport('clock',true);
}
function receiveAudioRange(data) {
  const ids=value=>new Set(Array.isArray(value)?value.slice(0,20000).filter(id=>typeof id==='string'&&id.length<=100):[]);
  const prior=programEnd();
  audioTimelineEnd=Number.isFinite(data.duration)?clamp(data.duration,0,86400):0;
  audioLinkedSources=ids(data.sourceClipIds);
  audioLinkedClips=ids(data.radioClipIds);
  alignAudioMonitor();
  const restored=deferredAudioPosition;
  deferredAudioPosition=null;
  if (!source && !playback.playing && !waiting && (restored!==null || time>programEnd())) {
    engine.seek(clamp(restored??time,0,programEnd()));
  }
  if (programEnd()!==prior) {renderTimeline();renderMonitor();}
  publishTransport('clock',true);
}
function receiveAudioCommand(data) {
  switch (data.action) {
    case 'seek':
      if (Number.isFinite(data.time)) seek(data.time);
      break;
    case 'play':
      showProgram();
      if (!waiting && !playback.playing) {primeClassicTransport();void play(time);}
      else publishTransport('clock',true);
      break;
    case 'pause': showProgram();pauseMonitor();break;
    case 'stop': seek(0,'program',false);break;
    case 'loop': {
      const request=data.loop || data;
      const start=Number.isFinite(request.start)?clamp(request.start,0,programEnd()):0;
      const end=Number.isFinite(request.end)?clamp(request.end,0,programEnd()):programEnd();
      setProgramLoop(request.enabled===true,end-start>.05?{start,end}:null);
      break;
    }
  }
}
function receiveAudioTransport(data) {
  if (data.projectId!==project.id) return;
  if (data.action==='range') {receiveAudioRange(data);return;}
  if (data.action==='audio-ready') {
    if (data.pass!=null && data.pass!==transportPass) return;
    audioMonitorReady=data.playing===true;
    alignAudioMonitor();
    return;
  }
  if (recorder || openingMic || exportBusy || loading) {publishTransport('clock',true);return;}
  deferredAudioPosition=null;
  receiveAudioCommand(data);
}
const radio=createRadioVideoBridge({frame:$('audio-frame'),getProjectId:()=>project.id,
  onReady({projectId}) {
    if (project.id!==projectId) return;
    radioReadyFor=projectId;radioMediaSignature='';sendAudioMedia();
    radio.notify('vtx-classic:resume');
    publishTransport(playback.running&&!source?'play':'seek');
    void syncProjectVideoAudio();
  },
  onCatalog:data=>receiveAudio(data,false),onHandoff:data=>receiveAudio(data,true),
  onSaved({projectId}) {if (projectId===project.id && !version) void save(true);},
  onTransport:receiveAudioTransport,
  onError:error=>note(error.message),
});
setupWorkspace();
$('audio-source').addEventListener('change',()=>{$('audio-open-source').disabled=!$('audio-source').value || radioTransfer;});
click('audio-open-source',()=>{
  const [kind,id]=$('audio-source').value.split(':');
  if(id)void sendToAudio(kind==='track'?{trackId:id}:{assetId:id});
});

click('import',()=>{if(!recorder&&!exportBusy)$('media-file').click();});
click('new-project',newDialog);
click('duplicate',()=>{
  const next=copy(project);next.id=uuid();next.name=project.name.slice(0,90)+' · Copy';
  void startProject(next,true,project.id);
});
click('reuse',reuseDialog);
click('legacy',legacyDialog);
click('notes',notesDialog);
click('import-project',()=>$('project-file').click());
click('save',()=>void saveWorkspace());
click('export',()=>{
  showProgram();engine.pause();
  openProductionExport({ui,project,trackId:selectedTrack,engine,assets,dialog,close,pitchResult,
    setBusy:busy=>{exportBusy=busy;if (busy) { error=''; } renderTransport();},
    onProjectUpdate:patch=>modify(()=>{Object.assign(project,patch);})});
});
click('program',showProgram);
click('focus',()=>{
  const next=document.body.dataset.focus!=='true';
  document.body.dataset.focus=next;$('focus').setAttribute('aria-pressed',next);
});
click('fullscreen',async()=>{
  const monitor=document.querySelector('.viewer');
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if(monitor.requestFullscreen) await monitor.requestFullscreen();
    else monitor.classList.toggle('fullwindow');
  } catch {monitor.classList.toggle('fullwindow');}
});
click('first',()=>seek(0,source?'source':'program'));
click('last',()=>seek(monitorEnd(),source?'source':'program'));
click('previous',()=>seek(monitorTime()-frame,source?'source':'program'));
click('next',()=>seek(monitorTime()+frame,source?'source':'program'));
click('stop',()=>{if(!recorder)seek(0,source?'source':'program',false);});
click('loop',()=>setProgramLoop(!loop));
click('play',togglePlay);
click('record',()=>void toggleRecord());
click('video-track',()=>addTrack('video'));
click('audio-track',()=>addTrack('audio'));
click('split',split);
click('cue',()=>cueDialog());
click('undo',()=>restore());
click('redo',()=>restore(true));
click('snap',()=>{snap=!snap;$('snap').setAttribute('aria-pressed',snap);renderTimeline();});
click('create-sound',soundDialog);
$('projects').addEventListener('change',event=>void openProject(event.target.value));
function commitProjectName(input) {
  const name=input.value.trim() || project.name;
  if(name!==project.name)modify(()=>{project.name=name;},{history:false});
  input.value=project.name;
}
$('project-name').addEventListener('change',event=>commitProjectName(event.currentTarget));
$('project-name').addEventListener('keydown',event=>{
  if(event.key!=='Enter')return;
  event.preventDefault();
  commitProjectName(event.currentTarget);
  event.currentTarget.blur();
});
function commitTimecode(input) {
  const expected=clock(monitorTime());
  if (input.value===expected) return;
  const at=parseClock(input.value);
  if(Number.isFinite(at))seek(at,source?'source':'program');
  else note('Enter seconds or mm:ss.mmm.');
  input.value=clock(monitorTime());
}
$('time').addEventListener('change',event=>commitTimecode(event.currentTarget));
$('time').addEventListener('keydown',event=>{
  if(event.key!=='Enter')return;
  event.preventDefault();
  commitTimecode(event.currentTarget);
  event.currentTarget.blur();
});
$('zoom').addEventListener('input',renderTimeline);
document.body.dataset.panel=$('panel-pick').value;
$('panel-pick').addEventListener('change',event=>{document.body.dataset.panel=event.currentTarget.value;});
$('bin-scope').addEventListener('change',renderBin);
$('bin-search').addEventListener('input',renderBin);
$('media-file').addEventListener('change',event=>void importFiles([...event.target.files]));
$('project-file').addEventListener('change',async event=>{
  const file=event.target.files[0];event.target.value='';
  if(!file)return;
  try {
    const data=assertProjectFile(JSON.parse(await file.text()),uuid());
    relinkClassicMedia(data,assets);
    await startProject(data);
  } catch(error) {note(error.message);}
});
$('project-menu').querySelector('.menu').addEventListener('click',()=>{$('project-menu').open=false;});
document.addEventListener('pointerdown',event=>{
  const popup=$('track-menu');
  if (!popup.showPopover && !event.target.closest('#track-menu,.track-icon')) popup.hidden=true;
});
document.addEventListener('pointerdown',event=>{if(!event.target.closest('#project-menu'))$('project-menu').open=false;});
const mediaPanel=document.querySelector('.media');
mediaPanel.addEventListener('dragover',event=>{
  if (event.dataTransfer.types.includes('Files')) {event.preventDefault();mediaPanel.classList.add('bin-drop');}
});
mediaPanel.addEventListener('dragleave',()=>mediaPanel.classList.remove('bin-drop'));
mediaPanel.addEventListener('drop',event=>{
  mediaPanel.classList.remove('bin-drop');
  if(event.dataTransfer.files.length){event.preventDefault();void importFiles([...event.dataTransfer.files]);}
});
document.querySelector('.brand').addEventListener('click',event=>{
  event.preventDefault();
  void startProject(makeProject(),false);
});
document.addEventListener('keydown',event=>{
  const key=event.key.toLowerCase(), command=event.metaKey || event.ctrlKey;
  if(command&&key==='s'){event.preventDefault();document.activeElement?.blur();void saveWorkspace();return;}
  if(event.target.closest('input,select,textarea,summary,dialog') || $('dialog').open)return;
  if(event.target.closest('button') && (!event.target.closest('.clip') || [' ','enter'].includes(key)))return;
  if(command&&key==='z'){event.preventDefault();restore(event.shiftKey);return;}
  if(command)return;
  const actions={' ':togglePlay,'s':split,'m':()=>cueDialog(),delete:removeClip,
    arrowleft:()=>seek(monitorTime()-(event.shiftKey?1:frame),source?'source':'program'),
    arrowright:()=>seek(monitorTime()+(event.shiftKey?1:frame),source?'source':'program'),
    home:()=>seek(0,source?'source':'program'),end:()=>seek(monitorEnd(),source?'source':'program')};
  if(actions[key]){event.preventDefault();actions[key]();}
});
window.addEventListener('online',()=>{
  void refreshAssets().catch(()=>{});
  if(dirty&&!pendingInProject())void save();
});
window.addEventListener('pagehide',()=>{
  if(!source&&version)local.set('position:'+project.id,time);
  if(dirty)local.set('draft:'+project.id,{project,version});
});

status('saved','New project');
render();
for (const item of await getPending()) {
  const asset={id:item.id,name:item.name,kind:item.kind,type:item.type,file:item.file,size:item.size,
    url:URL.createObjectURL(item.file),duration:item.duration,createdAt:item.createdAt,group:'studio',source:'local'};
  pending.set(asset.id,asset);assets.set(asset.id,asset);
}
const projectId=new URL(location.href).searchParams.get('project');
await refreshAssets().catch(error=>note(error.message));
await Promise.allSettled([refreshProjects(),
  projectId && /^[a-zA-Z0-9_-]{1,100}$/.test(projectId) ? openProject(projectId,{initial:true}) : Promise.resolve()]);
dockStarted=true;
radio.activate(project.id);
