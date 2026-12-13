import assert from 'node:assert/strict';
import { makeClip, makeProject, makeTrack } from '../src/production-state.mjs';
import { audioToVideo } from '../src/radio-video.mjs';

const project = makeProject('Handoff check');
const picture = { id: 'picture', kind: 'video', duration: 10 };
const sound = { id: 'sound', kind: 'audio', type: 'audio/wav', duration: 10 };
const videoTrack = makeTrack(project, 'video');
const videoClip = makeClip(picture, videoTrack.id, 0, { duration: 10 });
project.tracks.push(videoTrack);
project.clips.push(videoClip);
project.mediaIds.push(picture.id);
const assets = new Map([[picture.id, picture], [sound.id, sound]]);
const payload = { mode: 'arrangement', assetIds: ['sound'], tracks: [{ id: 'audio-track', clips: [
  { id: 'audio-clip', assetId: 'sound', linkedId: videoClip.id, start: 0, offset: 0, duration: 10, gain: 0, rate: 1 },
] }] };
const first = audioToVideo(project, assets, payload);
assert.equal(first.added, 1);
assert.equal(first.project.clips.find(clip => clip.id === videoClip.id).audioMuted, true);
assert.equal(first.project.clips.find(clip => clip.radioClipId === 'audio-clip').audioMuted, false);
assert.equal(project.clips[0].audioMuted, undefined);
const again = audioToVideo(first.project, assets, payload);
assert.equal(again.added, 0);
assert.equal(again.project.clips.length, 2);
console.log('Audio handoff preserves picture, selects edited audio and avoids duplicate clips.');
