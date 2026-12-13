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

export async function tracksForAudio({project,assets,clipId,trackId,assetId,sourceRange,playhead,resolveVideoAudio,onMissing}) {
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
  if (!sources.length) throw new Error('Select a clip, a track with audio, or a source in the Media Bin.');
  const byTrack=new Map();
  for (const item of sources) {
    const asset=assets.get(item.assetId);
    const track=project.tracks.find(entry=>entry.id===item.trackId) || fallbackTrack;
    const duration=number(item.duration);
    if (!asset || !track) { onMissing?.(asset?.name || item.sourceName || item.assetId); continue; }
    if (duration<.02 || (!playableAudio(asset) && asset.kind!=='video')) continue;
    const offset=Math.max(0,number(item.in));
    let resolution={assetId:asset.id,offset};
    if (!playableAudio(asset)) {
      try {
        resolution=await resolveVideoAudio?.(asset,{offset,duration:duration*bounded(item.rate,.25,4,1),clip:item});
      } catch (error) {
        if (error?.name==='AbortError') throw error;
        onMissing?.(asset.name,error);
        continue;
      }
    }
    if (!validId(resolution?.assetId)) { onMissing?.(asset.name); continue; }
    const take=takeForAudio(item,resolution.assetId,Math.max(0,number(resolution.offset,offset)),duration);
    take.name=asset.name;
    if (!byTrack.has(track.id)) {
      byTrack.set(track.id,{id:track.id,sourceTrackId:track.id,nativeTrackId:track.radioTrackId,name:track.kind==='video'?track.name+' audio':track.name,
        gain:decibels(number(track.gain,1)),pan:bounded(track.pan,-1,1),muted:!!track.muted,solo:!!track.solo,clips:[]});
    }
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

export function audioToVideo(project,assets,payload) {
  const next=structuredClone(project);
  const missing=new Set(rows(payload?.missing).filter(name=>typeof name==='string'));
  const result={project:next,added:0,updated:0,tracksAdded:0,assetIds:[],missing:[],changed:false};
  const available=new Set();
  for (const id of ids(payload?.assetIds)) {
    if (playableAudio(assets.get(id))) available.add(id);
    else missing.add(id);
  }
  if (payload?.mode==='arrangement') {
    for (const [trackIndex,incoming] of rows(payload.tracks).slice(0,100).entries()) {
      const nativeTrackId=validId(incoming?.id)?incoming.id:'legacy-track-'+trackIndex;
      const clips=rows(incoming?.clips).slice(0,1500).flatMap((clip,clipIndex)=>{
        const asset=assets.get(clip?.assetId);
        if (!playableAudio(asset)) {if (validId(clip?.assetId)) { missing.add(clip.name || clip.assetId); } return [];}
        const settings=arrangementClip(clip,asset);
        if (!settings) return [];
        const linkedSource=validId(clip.linkedId) && next.clips.find(item=>item.id===clip.linkedId &&
          assets.get(item.assetId)?.kind==='video');
        if (linkedSource) settings.audioSourceClipId=linkedSource.id;
        return [{id:validId(clip.id)?clip.id:'legacy-clip-'+trackIndex+'-'+clipIndex,asset,settings}];
      });
      if (!clips.length) continue;
      let track=next.tracks.find(item=>item.kind==='audio' && item.radioTrackId===nativeTrackId);
      const settings={name:typeof incoming.name==='string'&&incoming.name.trim()?incoming.name.trim().slice(0,100):null,
        gain:linear(incoming.gain),pan:bounded(incoming.pan,-1,1),muted:!!incoming.muted,solo:!!incoming.solo};
      const signature=JSON.stringify(settings);
      if (!track) {
        track=makeTrack(next,'audio',settings.name);
        track.radioTrackId=nativeTrackId;
        next.tracks.push(track);
        result.tracksAdded++;
      }
      if (track.radioSignature!==signature) {
        Object.assign(track,{...settings,name:settings.name||track.name,radioSignature:signature});
        result.changed=true;
      }
      for (const {id,asset,settings} of clips) {
        available.add(asset.id);
        const signature=JSON.stringify({trackId:nativeTrackId,...settings});
        const existing=next.clips.find(clip=>clip.radioClipId===id &&
          next.tracks.some(row=>row.id===clip.trackId && row.kind==='audio'));
        if (existing) {
          if (existing.radioSignature!==signature) {
            Object.assign(existing,settings,{trackId:track.id,radioSignature:signature});
            result.updated++;
          }
          continue;
        }
        const clip=makeClip({...asset,duration:settings.in+settings.duration*settings.rate},track.id,settings.start,
          {in:settings.in,duration:settings.duration});
        Object.assign(clip,settings,{radioClipId:id,radioSignature:signature});
        // A returned edit replaces its source in the mix. Keep existing mute choices
        // on repeat transfers and leave the source available for Use source audio.
        if (settings.audioSourceClipId) {
          const paired = next.clips.find(c=>c.audioSourceClipId===settings.audioSourceClipId);
          const source = next.clips.find(c=>c.id===settings.audioSourceClipId);
          const video = next.tracks.find(t=>t.id===source.trackId);
          if (paired) clip.audioMuted = Boolean(paired.audioMuted);
          else {
            clip.audioMuted = Boolean(source.audioMuted || source.muted || video?.audioMuted || video?.muted);
            source.audioMuted = true;
          }
        }
        next.clips.push(clip);
        result.added++;
      }
    }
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
  function receive(event) {
    const data=event.data;
    if (closed || event.origin!==origin || !frame.contentWindow || event.source!==frame.contentWindow ||
        !projectId || projectId!==getProjectId() || data?.projectId!==projectId) return;
    if (data.type==='vtx-classic:ready') {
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
    } else if (data.type==='vtx-classic:result') {
      const request=requests.get(data.requestId);
      if (data.ok===true) request?.resolve(data);
      else request?.reject(new Error(typeof data.error==='string'?data.error:'The audio operation failed.'));
    } else if (data.type==='vtx-classic:handoff' && ['assets','arrangement','mix'].includes(data.mode)) {
      callback(onHandoff,{...data,assetIds:ids(data.assetIds)});
    } else if (data.type==='vtx-classic:catalog') {
      callback(onCatalog,{...data,assetIds:data.added===true?ids(data.assetIds):[]});
    } else if (data.type==='vtx-classic:saved') {
      callback(onSaved,data);
    } else if (data.type==='vtx-classic:transport' && ['seek','play','pause','stop','range','audio-ready','loop'].includes(data.action)) {
      callback(onTransport,data);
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
  function ready({timeout=20000}={}) {
    if (closed || !projectId || projectId!==getProjectId()) return Promise.reject(new Error('Open the Audio workspace first.'));
    if (connected) return Promise.resolve();
    return new Promise((resolve,reject)=>{
      const end=action=>value=>{clearTimeout(timer);waiters.delete(waiter);action(value);};
      const waiter={resolve:end(resolve),reject:end(reject)};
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
      const end=action=>value=>{clearTimeout(timer);requests.delete(requestId);action(value);};
      const request={resolve:end(resolve),reject:end(reject)};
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
