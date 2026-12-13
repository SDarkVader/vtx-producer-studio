# VTX Producer Studio

Source for the existing [VTX Producer Studio](https://vtx-producer-studio.tawnyzinnia4.chatgpt.site/). This repository is the development copy of the site. It does not publish or deploy on a GitHub push.

## What is here

- The video editor, program monitor, transport, timeline, tracks, mixer, effects, project management, and exports.
- The original Classic audio studio, embedded below the video workspace, with its Tracks, Mix, Music, Vehicle, Scene, and Takes tools.
- Shared project media and handoff between the video editor and Classic audio studio, including audio extracted from video and linked playheads.
- The Cloudflare Worker API, database schema, build scripts, and local preview checks.
- The existing Sites project identity and its `DB` and `BUCKET` storage binding names in `.openai/hosting.json`.

## Work locally

Requires a recent Node.js version with `node:sqlite` support.

```powershell
npm run dev
```

Open `http://127.0.0.1:4173`. The standalone preview saves projects and media in the current browser profile using local storage. Reopen it using the same browser and address. This storage does not sync with the hosted site or VTX, and clearing browser site data removes it.

The Media Bin keeps imported sources independently of their timeline clips. Place a source at the playhead on a selected compatible track; if the range is occupied, choose a clear range or another track. In the Audio controller, importing multiple clips places them at the playhead on separate tracks. Sending tracks to Video updates their existing links rather than duplicating them.

Playback and import depend on the formats and codecs supported by the browser. A container extension alone does not guarantee that its video or audio streams can be decoded. If a file cannot be previewed or its audio cannot be extracted, keep the original and use a compatible editing copy.

To build the site bundle without publishing it:

```powershell
npm run build
```

To check the local API, start the preview and run:

```powershell
node scripts/check-preview.mjs
```

## Source layout

| Path | Purpose |
| --- | --- |
| `src/index.html`, `src/editor.mjs`, `src/production*.mjs`, `src/production.css` | Video workspace and project editing |
| `src/classic.html`, `src/classic-sync.js`, `src/radio-video.mjs` | Original audio studio and video handoff |
| `src/media-engine.mjs`, `src/waveforms.mjs`, `src/upload.mjs` | Playback, waveform, and media handling |
| `worker/index.js`, `drizzle/` | Site API and persistent storage schema |
| `scripts/` | Build, local preview, checks, and media utilities |

The generated `dist/` directory, local `media/` directory, and personal project files are ignored by Git. Projects and uploaded media in the live site remain in its database and media storage; they are not part of this source repository. There is no GitHub Actions deployment workflow in this repository.
