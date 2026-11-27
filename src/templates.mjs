import { bearingAssets, bearingMarkers, bearingShortMarkers } from "./bearing.mjs";

const shortCut = bearingAssets.find((asset) => asset.group === "Reference cuts" && asset.duration === 15);
const animatic = bearingAssets.find((asset) => asset.group === "Reference cuts" && asset.duration === 300);
const foleyStems = bearingAssets.filter((asset) => asset.kind === "audio" && asset.group === "Foley stems");

const templates = {
  blank: {
    label: "Blank sequence",
    name: "Untitled sequence",
    picture: "Picture",
    sound: ["Dialogue", "Foley", "Music"],
  },
  song: {
    label: "Song session",
    name: "Untitled song",
    sound: ["Lead vocals", "Backing vocals", "Drums and percussion", "Bass", "Instruments", "Samples and effects"],
  },
  foley: {
    label: "Foley session",
    name: "Untitled Foley session",
    picture: "Picture reference",
    sound: ["Guide audio", "Dialogue", "Footsteps", "Cloth and movement", "Props", "Room tone", "Ambience"],
  },
  bearing15: {
    label: "Bearing · 15-second continuity",
    name: "Bearing · 15-second continuity",
    notes: "Four isolated 48 kHz stems start together at 00:00. The continuity video’s baked audio is muted. Canyon wind continues over black and cuts to silence at 00:14.625.",
    picture: "Picture reference",
    sound: foleyStems.map((asset) => asset.name),
    assets: [shortCut, ...foleyStems],
    duration: 15,
    markers: bearingShortMarkers,
  },
  bearing300: {
    label: "Bearing · Five-minute Foley edit",
    name: "Bearing · Five-minute Foley edit",
    notes: "The supplied silent animatic places the return to her desk at 03:40. The timeline cues follow Paper Edit 02, which moves it to 03:12. Match Foley to the picture version you are cutting. Keep the final canyon wind on its own track so it can carry through black and cut hard at 04:58.",
    picture: "Silent timing animatic",
    sound: [
      "Production dialogue",
      "Phone return",
      "Private voice",
      "Interior room beds",
      "Vehicles, street and threshold",
      "Prop and gear Foley",
      "Body and breath",
      "Rock contact",
      "Canyon wind",
      "Distant basin",
      "Final wind tail",
      "Score",
    ],
    assets: [animatic],
    duration: 300,
    markers: bearingMarkers,
  },
};

export const projectPresets = Object.entries(templates).map(([id, { label }]) => [id, label]);

function track(name, kind) {
  return { id: crypto.randomUUID(), name, kind, muted: false, solo: false, gain: 1, pan: 0 };
}

export function makeProject(preset = "blank") {
  const template = Object.hasOwn(templates, preset) ? templates[preset] : templates.blank;
  const tracks = [
    ...(template.picture ? [track(template.picture, "video")] : []),
    ...template.sound.map((name) => track(name, "audio")),
  ];
  const clips = (template.assets ?? []).map((asset, index) => ({
    id: crypto.randomUUID(),
    trackId: tracks[index].id,
    assetId: asset.id,
    start: 0,
    in: 0,
    duration: asset.duration,
    gain: asset === shortCut ? 0 : 1,
    pan: 0,
    fadeIn: 0,
    fadeOut: 0,
    look: "original",
    effect: "dry",
    intensity: 0.65,
  }));
  return {
    id: crypto.randomUUID(),
    name: template.name,
    notes: template.notes ?? "",
    descriptUrl: "",
    duration: template.duration ?? 15,
    tracks,
    clips,
    markers: (template.markers ?? []).map((marker) => ({ ...marker })),
  };
}
