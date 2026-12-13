import { includeMedia, makeTrack, makeClip } from './production-state.mjs';

const validId = value => typeof value === 'string' && /^[\w-]{1,100}$/.test(value);
const ids = value => Array.isArray(value) ? [...new Set(value.filter(validId))] : [];
const number = (value, fallback = 0) => Number.isFinite(value) ? value : fallback;
const bounded = (value, low, high, fallback = 0) => Math.min(high, Math.max(low, number(value, fallback)));
const millis = value => Math.round(number(value) * 1000);
const linear = value => value <= -79.9 ? 0 : Math.min(4, 10 ** (number(value) / 20));
const decibels = value => value > .0001 ? 20 * Math.log10(value) : -80;
const playableAudio = asset => asset?.kind === 'audio' || asset?.type?.startsWith('audio/');
const rows = payload => Array.isArray(payload) ? payload : [];

function takeForAudio(clip, assetId, offset, duration) {
  return {
    id:clip.id, sourceClipId:clip.id, nativeClipId:clip.radioClipId, assetId,
    start:Math.max(0,number(clip.start)), offset, duration,
    gain:decibels(number(clip.gain,1)), pan:bounded(clip.pan,-1,1),
    fadeIn:bounded(clip.fadeIn,0,duration), fadeOut:bounded(clip.fadeOut,0,duration),
    rate:bounded(clip.rate,.25,4,1), reverse:!!clip.reverse, muted:!!clip.muted,
  };
}

function selectAudioSources({project,assets,clipId,trackId,assetId,sourceRange,playhead}) {
  const clip=project.clips.find(item=>item.id===clipId);
  const selectedTrack=!clip && !assetId ? project.tracks.find(item=>item.id===trackId) : null;
  let sources=[];
  if (clip) sources=[clip];
  else if (selectedTrack) sources=project.clips.filter(item=>item.trackId===selectedTrack.id);
  let fallbackTrack;
  if (!sources.length && assetId) {
    const asset=assets.get(assetId);
    if (asset) {
      const start=Math.max(0,number(playhead));
      const offset=Math.max(0,number(sourceRange?.in));
      const duration=Math.max(0,number(sourceRange?.out,asset.duration)-offset);
      const stem=asset.id.slice(0,54);
      fallbackTrack={id:'source-'+asset.id.slice(0,85),name:asset.name,kind:'audio',gain:1};
      sources.push({id:'source-'+stem+'-'+millis(start)+'-'+millis(offset)+'-'+millis(duration),
        trackId:fallbackTrack.id,assetId,start,in:offset,duration,gain:1,rate:1});
    }
  }
  return {sources,fallbackTrack};
}

async function resolveAudioTake(item,asset,{resolveVideoAudio,onMissing}) {
  const duration=number(item.duration);
  if (duration<.02 || (!playableAudio(asset) && asset.kind!=='video')) return null;
  const offset=Math.max(0,number(item.in));
  let resolution={assetId:asset.id,offset};
  if (!playableAudio(asset)) {
    try {
      resolution=await resolveVideoAudio?.(asset,{offset,duration:duration*bounded(item.rate,.25,4,1),clip:item});
    } catch (error) {
      if (error?.name==='AbortError') throw error;
      onMissing?.(asset.name,error);
      return null;
    }
  }
  if (!validId(resolution?.assetId)) { onMissing?.(asset.name); return null; }
  const take=takeForAudio(item,resolution.assetId,Math.max(0,number(resolution.offset,offset)),duration);
  take.name=asset.name;
  return take;
}

function audioTrackForVideo(track) {
  return {id:track.id,sourceTrackId:track.id,nativeTrackId:track.radioTrackId,name:track.kind==='video'?track.name+' audio':track.name,
    gain:decibels(number(track.gain,1)),pan:bounded(track.pan,-1,1),muted:!!track.muted,solo:!!track.solo,clips:[]};
}

export async function tracksForAudio({project,assets,clipId,trackId,assetId,sourceRange,playhead,resolveVideoAudio,onMissing}) {
  const {sources,fallbackTrack}=selectAudioSources({project,assets,clipId,trackId,assetId,sourceRange,playhead});
  if (!sources.length) throw new Error('Select a clip, a track with audio, or a source in the Media Bin.');
  const byTrack=new Map();
  for (const item of sources) {
    const asset=assets.get(item.assetId);
    const track=project.tracks.find(entry=>entry.id===item.trackId) || fallbackTrack;
    if (!asset || !track) { onMissing?.(asset?.name || item.sourceName || item.assetId); continue; }
    const take=await resolveAudioTake(item,asset,{resolveVideoAudio,onMissing});
    if (!take) continue;
    if (!byTrack.has(track.id)) byTrack.set(track.id,audioTrackForVideo(track));
    byTrack.get(track.id).clips.push(take);
  }
  if (!byTrack.size) throw new Error('The selection does not contain editable audio.');
  return [...byTrack.values()];
}

function arrangementClip(clip, asset) {
  const rate=bounded(clip.rate,.25,4,1);
  const offset=Math.max(0,number(clip.offset));
  const duration=Math.max(0,number(clip.duration));
  const remaining=number(asset.duration)>0 ? Math.max(0,asset.duration-offset)/rate : duration;
  const span=Math.min(remaining,duration);
  if (span<.02) return null;
  return {assetId:asset.id,start:Math.max(0,number(clip.start)),in:offset,duration:span,
    gain:linear(clip.gain),pan:bounded(clip.pan,-1,1),fadeIn:bounded(clip.fadeIn,0,span),
    fadeOut:bounded(clip.fadeOut,0,span),rate,reverse:!!clip.reverse,muted:!!clip.muted};
}

function incomingArrangementClips(incoming, trackIndex, assets, project, missing) {
  return rows(incoming?.clips).slice(0,1500).flatMap((clip,clipIndex)=>{
    const asset=assets.get(clip?.assetId);
    if (!playableAudio(asset)) {
      if (validId(clip?.assetId)) missing.add(clip.name || clip.assetId);
      return [];
    }
    const settings=arrangementClip(clip,asset);
    if (!settings) return [];
    const linkedSource=validId(clip.linkedId) && project.clips.find(item=>item.id===clip.linkedId &&
      assets.get(item.assetId)?.kind==='video');
    if (linkedSource) settings.audioSourceClipId=linkedSource.id;
    return [{id:validId(clip.id)?clip.id:'legacy-clip-'+trackIndex+'-'+clipIndex,
      linkedId:validId(clip.linkedId)?clip.linkedId:null,asset,settings}];
  });
}

function returnedAudioTrack(project, incoming, nativeTrackId, result) {
  let track=project.tracks.find(item=>item.kind==='audio' && item.radioTrackId===nativeTrackId);
  if (!track && validId(incoming.linkedId)) {
    track=project.tracks.find(item=>item.id===incoming.linkedId && item.kind==='audio' &&
      (!item.radioTrackId || item.radioTrackId===nativeTrackId));
    if (track) { track.radioTrackId=nativeTrackId; result.changed=true; }
  }
  const settings={name:typeof incoming.name==='string'&&incoming.name.trim()?incoming.name.trim().slice(0,100):null,
    gain:linear(incoming.gain),pan:bounded(incoming.pan,-1,1),muted:!!incoming.muted,solo:!!incoming.solo};
  const signature=JSON.stringify(settings);
  if (!track) {
    track=makeTrack(project,'audio',settings.name);
    track.radioTrackId=nativeTrackId;
    project.tracks.push(track);
    result.tracksAdded++;
  }
  if (track.radioSignature!==signature) {
    Object.assign(track,{...settings,name:settings.name||track.name,radioSignature:signature});
    result.changed=true;
  }
  return track;
}

function replaceSourceAudio(project, clip, sourceClipId) {
  if (!sourceClipId) return;
  const paired=project.clips.find(item=>item.audioSourceClipId===sourceClipId);
  const source=project.clips.find(item=>item.id===sourceClipId);
  const video=project.tracks.find(track=>track.id===source.trackId);
  if (paired) clip.audioMuted=Boolean(paired.audioMuted);
  else {
    clip.audioMuted=Boolean(source.audioMuted || source.muted || video?.audioMuted || video?.muted);
    source.audioMuted=true;
  }
}

function applyReturnedClip(project, entry, nativeTrackId, track, result, available, touched) {
  const {id,linkedId,asset,settings}=entry;
  available.add(asset.id);
  const signature=JSON.stringify({trackId:nativeTrackId,...settings});
  const existing=project.clips.find(clip=>clip.radioClipId===id &&
    project.tracks.some(row=>row.id===clip.trackId && row.kind==='audio')) ||
    project.clips.find(clip=>clip.id===linkedId && clip.trackId===track.id &&
      (!clip.radioClipId || clip.radioClipId===id));
  if (existing) {
    if (existing.radioSignature!==signature) {
      Object.assign(existing,settings,{trackId:track.id,radioClipId:id,radioSignature:signature});
      result.updated++;
    }
    touched.add(existing.id);
    return;
  }
  const clip=makeClip({...asset,duration:settings.in+settings.duration*settings.rate},track.id,settings.start,
    {in:settings.in,duration:settings.duration});
  Object.assign(clip,settings,{radioClipId:id,radioSignature:signature});
  // Returned edits replace their source in the mix while retaining mute choices.
  replaceSourceAudio(project,clip,settings.audioSourceClipId);
  project.clips.push(clip);
  touched.add(clip.id);
  result.added++;
}

function appendReturnedArrangement(project, assets, payload, result, available, missing, touched) {
  for (const [trackIndex,incoming] of rows(payload.tracks).slice(0,100).entries()) {
    const nativeTrackId=validId(incoming?.id)?incoming.id:'legacy-track-'+trackIndex;
    const clips=incomingArrangementClips(incoming,trackIndex,assets,project,missing);
    if (!clips.length) continue;
    const track=returnedAudioTrack(project,incoming,nativeTrackId,result);
    for (const clip of clips) applyReturnedClip(project,clip,nativeTrackId,track,result,available,touched);
  }
}

function ensureReturnedRangesAreFree(project,touched) {
  for (const clip of project.clips.filter(item=>touched.has(item.id))) {
    const occupied=project.clips.some(other=>other.id!==clip.id && other.trackId===clip.trackId &&
      clip.start<other.start+other.duration-0.001 && other.start<clip.start+clip.duration-0.001);
    if (occupied) throw new Error('Returned audio overlaps another clip on the same track. Move or trim it before sending.');
  }
}

export function audioToVideo(project,assets,payload) {
  const next=structuredClone(project);
  const missing=new Set(rows(payload?.missing).filter(name=>typeof name==='string'));
  const result={project:next,added:0,updated:0,tracksAdded:0,assetIds:[],missing:[],changed:false};
  const available=new Set();
  const touched=new Set();
  for (const id of ids(payload?.assetIds)) {
    if (playableAudio(assets.get(id))) available.add(id);
    else missing.add(id);
  }
  if (payload?.mode==='arrangement') {
    appendReturnedArrangement(next,assets,payload,result,available,missing,touched);
    ensureReturnedRangesAreFree(next,touched);
  }
  result.assetIds=[...available];
  result.missing=[...missing];
  result.changed ||= !!(result.added || result.updated || result.tracksAdded ||
    result.assetIds.some(id=>!project.mediaIds?.includes(id)));
  if (result.changed) includeMedia(next,result.assetIds);
  else result.project=project;
  return result;
}

export function createRadioVideoBridge({frame,getProjectId,onHandoff,onCatalog,onReady,onSaved,onTransport,onError}) {
  const origin=window.location.origin;
  const waiters=new Set(), requests=new Map(), seenInstances=new Set();
  let projectId=null, connected=false, closed=false;
  function post(type,data) {
    frame.contentWindow?.postMessage({...data,type,projectId},origin);
  }
  function callback(action,data) {
    if (!action) return;
    Promise.resolve().then(()=>action(data)).catch(error=>onError?.(error));
  }
  function reset() {
    connected=false;
    seenInstances.clear();
    const error=new Error('Audio changed to a different project.');
    for (const waiter of waiters) waiter.reject(error);
    for (const request of requests.values()) request.reject(error);
  }
  function ping() {
    if (!closed && projectId && projectId===getProjectId()) post('vtx-classic:ping');
  }
  function receiveReady(data) {
    const instanceId=validId(data.instanceId)?data.instanceId:null;
    if (connected) {
      if (!instanceId || seenInstances.has(instanceId)) return;
      const error=new Error('Audio reloaded during the operation. Try again.');
      for (const request of requests.values()) request.reject(error);
    }
    if (instanceId) seenInstances.add(instanceId);
    connected=true;
    for (const waiter of waiters) waiter.resolve();
    callback(onReady,data);
  }
  function receiveResult(data) {
    const request=requests.get(data.requestId);
    if (data.ok===true) request?.resolve(data);
    else request?.reject(new Error(typeof data.error==='string'?data.error:'The audio operation failed.'));
  }
  function receive(event) {
    const data=event.data;
    if (closed || event.origin!==origin || !frame.contentWindow || event.source!==frame.contentWindow ||
        !projectId || projectId!==getProjectId() || data?.projectId!==projectId) return;
    switch (data.type) {
      case 'vtx-classic:ready': receiveReady(data); break;
      case 'vtx-classic:result': receiveResult(data); break;
      case 'vtx-classic:handoff':
        if (['assets','arrangement','mix'].includes(data.mode)) callback(onHandoff,{...data,assetIds:ids(data.assetIds)});
        break;
      case 'vtx-classic:catalog': callback(onCatalog,{...data,assetIds:data.added===true?ids(data.assetIds):[]}); break;
      case 'vtx-classic:saved': callback(onSaved,data); break;
      case 'vtx-classic:transport':
        if (['seek','play','pause','stop','range','audio-ready','loop'].includes(data.action)) callback(onTransport,data);
        break;
    }
  }
  window.addEventListener('message',receive);
  frame.addEventListener('load',ping);
  function activate(id) {
    if (!validId(id) || id.length>90) throw new Error('Open a project before using Audio.');
    if (closed || id===projectId) return;
    reset();
    projectId=id;
    frame.src='/classic?embedded=1&dock=1&project='+encodeURIComponent(id);
  }
  function deactivate() {
    if (closed || !projectId) return;
    post('vtx-classic:pause');
    reset();
    projectId=null;
    frame.src='about:blank';
  }
  function settle(action,timer,collection,key,value) {
    clearTimeout(timer);
    collection.delete(key);
    action(value);
  }
  function ready({timeout=20000}={}) {
    if (closed || !projectId || projectId!==getProjectId()) return Promise.reject(new Error('Open the Audio workspace first.'));
    if (connected) return Promise.resolve();
    return new Promise((resolve,reject)=>{
      const waiter={resolve:value=>settle(resolve,timer,waiters,waiter,value),reject:value=>settle(reject,timer,waiters,waiter,value)};
      const timer=setTimeout(()=>waiter.reject(new Error('The Audio workspace is still opening. Try again.')),timeout);
      waiters.add(waiter);
      ping();
    });
  }
  async function command(type,data,{timeout=90000}={}) {
    const owner=projectId;
    await ready();
    if (projectId!==owner || getProjectId()!==owner) throw new Error('Audio changed to a different project.');
    const requestId=crypto.randomUUID();
    return new Promise((resolve,reject)=>{
      const request={resolve:value=>settle(resolve,timer,requests,requestId,value),reject:value=>settle(reject,timer,requests,requestId,value)};
      const timer=setTimeout(()=>request.reject(new Error('Audio is still processing this operation.')),timeout);
      requests.set(requestId,request);
      post(type,{...data,requestId});
    });
  }
  function notify(type,data) {
    if (closed || !connected || projectId!==getProjectId()) return false;
    post(type,data);
    return true;
  }
  return {activate,deactivate,ready,ping,command,notify,pause:()=>notify('vtx-classic:pause'),dispose(){
    closed=true;reset();
    window.removeEventListener('message',receive);
    frame.removeEventListener('load',ping);
  }};
}
