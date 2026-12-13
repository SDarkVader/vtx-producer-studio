import assert from 'node:assert/strict';
import { makeClip, makeProject, makeTrack } from '../src/production-state.mjs';
import { audioToVideo, tracksForAudio } from '../src/radio-video.mjs';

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
const copied = structuredClone(first.project);
copied.id = crypto.randomUUID();
const revised = structuredClone(payload);
revised.tracks[0].clips[0].gain = -6;
const sentAgain = audioToVideo(copied, assets, revised);
assert.equal(sentAgain.added, 0);
assert.equal(sentAgain.updated, 1);
assert.equal(sentAgain.project.clips.length, 2);
assert.ok(Math.abs(sentAgain.project.clips.find(clip => clip.radioClipId === 'audio-clip').gain - 10 ** (-6 / 20)) < 1e-10);
assert.equal(first.project.clips.find(clip => clip.radioClipId === 'audio-clip').gain, 1);
const cut = { ...videoClip, start: 4, in: 2, duration: 3, rate: 1.5 };
const videoProject = { ...project, clips: [cut] };
const extracted = await tracksForAudio({ project: videoProject, assets, clipId: cut.id,
  resolveVideoAudio: async (asset, range) => {
    assert.equal(asset.id, picture.id);
    assert.equal(range.offset, 2);
    assert.equal(range.duration, 4.5);
    return { assetId: sound.id, offset: 2.25 };
  } });
assert.equal(extracted[0].clips[0].start, 4);
assert.equal(extracted[0].clips[0].offset, 2.25);
assert.equal(extracted[0].clips[0].duration, 3);
assert.equal(extracted[0].clips[0].sourceClipId, cut.id);
const sourceOnly = await tracksForAudio({ project, assets, assetId: sound.id, playhead: 5, sourceRange: { in: 2, out: 6 } });
assert.equal(sourceOnly[0].clips[0].start, 5);
assert.equal(sourceOnly[0].clips[0].offset, 2);
assert.equal(sourceOnly[0].clips[0].duration, 4);
await assert.rejects(tracksForAudio({ project: videoProject, assets, clipId: cut.id,
  resolveVideoAudio: async () => { throw new DOMException('Cancelled', 'AbortError'); } }), { name: 'AbortError' });
const missing = audioToVideo(project, assets, { mode: 'arrangement', assetIds: ['missing'], tracks: [
  { id: 'missing-track', clips: [{ id: 'missing-clip', assetId: 'missing', duration: 3 }] },
] });
assert.deepEqual(missing.missing, ['missing']);
assert.equal(missing.project, project);
console.log('Audio handoff preserves picture, selects edited audio and avoids duplicate clips.');
