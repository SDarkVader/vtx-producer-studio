# VTX Producer Studio

VTX Producer Studio is a desktop-oriented video and audio production workspace. The standalone project brings a video timeline and the original Classic audio studio together, so you can edit sound against picture without leaving the project.

![Video timeline and Audio controller in the same workspace](docs/images/workspace.jpg)

*The screenshots use generated test media. The silent test video has no soundtrack, so the audio extraction notice is expected.*

## What you can do

- **Edit picture and sound together:** arrange video and audio on tracks, split and trim clips, adjust timing, and use the program monitor and transport. Track menus provide mute and solo controls; the inspector exposes clip settings, picture controls and keyframes.
- **Work in the original audio suite:** the Audio controller sits beneath the video workspace. Its Tracks, Mix, Music, Vehicle, Scene and Takes benches provide the existing sound creation and mixing tools. Resize the panes to make room for the task at hand.
- **Move audio between the panes:** select a timeline clip and choose **Edit clip audio**, or select a source or track in **From Video**. Video soundtracks can be extracted when the browser can decode them. Edit in Tracks, then use **Send tracks to Video** or send a WAV mix. Linked transport follows play, pause and scrubbing across the panes.
- **Keep projects and media organised:** create, save and reopen projects. The Media Bin holds sources independently of timeline clips. A source can be placed at the playhead on a compatible track; if the range is occupied, choose a free range or another track. Missing media can be relinked to a compatible replacement.
- **Export:** choose video, a WAV mix or track, project JSON, cue sheet CSV or a Descript handoff from the Export dialog. Available video formats depend on the browser; rendering happens in real time and the window should remain visible.

![Audio controller showing the Mix bench below the video timeline](docs/images/audio-mix.jpg)

## Quick start

Requires a recent Node.js version with `node:sqlite` support.

```powershell
npm run dev
```

Open `http://127.0.0.1:4173` on a desktop browser, then:

1. Create a project and select **Import files** in the Media Bin.
2. Place a source at the playhead, add tracks as needed, and select clips to edit them in the inspector. Deleting a timeline clip does not delete its source from the bin.
3. Select a clip and choose **Edit clip audio** to work on it in the Audio controller. After editing, send tracks back to Video and check the resulting mix.
4. Save the project. Use **Export** to render or create an interchange file.

The standalone preview saves projects and media in the current browser profile. Reopen them using the same browser and address. Browser site-data clearing can remove this local data; it does not automatically sync with another device, the hosted site or VTX. Keep backups of source media and important project exports.

Playback, import, audio extraction and export depend on the browser's supported codecs. A file extension alone does not guarantee that its streams can be decoded. If a file cannot be previewed or its audio cannot be extracted, keep the original and use a compatible editing copy. Silent video has no audio to extract.

## Development and verification

Build the bundle locally without publishing it:

```powershell
npm run build
```

With the preview running, check the local API and run the editing regressions:

```powershell
node scripts/check-preview.mjs
node scripts/check-timeline-editing.mjs
node scripts/check-audio-handoff.mjs
node scripts/check-audio-bridge.mjs
node scripts/check-hosted-isolation.mjs
```

Additional checks in `scripts/` cover pitch detection, uploads and editing-brief export. The standalone preview and its storage are separate from the hosted site and VTX.

## Source layout

| Path | Purpose |
| --- | --- |
| `src/index.html`, `src/editor.mjs`, `src/production*.mjs`, `src/production.css` | Video workspace and project editing |
| `src/classic.html`, `src/classic-sync.js`, `src/radio-video.mjs` | Original audio studio and video handoff |
| `src/media-engine.mjs`, `src/waveforms.mjs`, `src/upload.mjs` | Playback, waveform and media handling |
| `worker/index.js`, `drizzle/` | Site API and persistent storage schema |
| `scripts/` | Build, local preview, checks and media utilities |
| `docs/images/` | Screenshots captured using test media |

The generated `dist/` directory, local `media/` directory and personal project files are ignored by Git. This repository retains the existing Sites project identity and `DB` and `BUCKET` binding names in `.openai/hosting.json`. Projects and uploaded media in the live site remain in its own storage and are not included here. There is no GitHub Actions deployment workflow in this repository; the README update does not publish the site.
