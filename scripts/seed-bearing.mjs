import { createReadStream } from "node:fs";
import { open, realpath, stat } from "node:fs/promises";
import { isAbsolute, relative, resolve, sep } from "node:path";
import { stdin } from "node:process";
import { createInterface } from "node:readline";
import {
  bearingAssets,
  bearingPackPaths,
  bearingPackSizes,
} from "../src/bearing.mjs";

const uploadConcurrency = 3;
const referenceVideo = bearingAssets[0];

async function readConfiguration() {
  if (stdin.isTTY) stdin.setRawMode(true);
  const input = createInterface({ input: stdin, terminal: false });
  if (stdin.isTTY) console.error('Ready for import configuration on stdin (input is hidden).');
  let configuration;
  try {
    const { value, done } = await input[Symbol.asyncIterator]().next();
    if (!done) configuration = JSON.parse(value);
  } catch {
    throw new Error("Expected one JSON object with origin, token, and packDir on standard input.");
  } finally {
    input.close();
    if (stdin.isTTY) stdin.setRawMode(false);
  }

  const { origin, token, packDir } = configuration ?? {};
  if (typeof origin !== "string" || typeof token !== "string" || typeof packDir !== "string") {
    throw new Error("Provide origin, token, and packDir on standard input.");
  }
  if (!token || /\s/.test(token)) {
    throw new Error("The authorization token is missing or invalid.");
  }

  let url;
  try {
    url = new URL(origin);
  } catch {
    throw new Error("The deployment origin is invalid.");
  }
  const isLoopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  const isSecure = url.protocol === "https:" || (url.protocol === "http:" && isLoopback);
  if (!isSecure || url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("Provide the HTTPS deployment origin or a local loopback origin.");
  }

  return { origin: url.origin, token, packDir };
}

async function verifyPack(packDir) {
  const root = await realpath(packDir).catch(() => null);
  if (!root || !(await stat(root)).isDirectory()) {
    throw new Error("packDir must be the extracted Bearing_Production_Pack directory.");
  }
  return Promise.all(bearingAssets.map(async (asset) => {
    const path = bearingPackPaths[asset.id];
    const file = await realpath(resolve(root, path)).catch(() => null);
    const location = file && relative(root, file);
    if (!location || location === ".." || location.startsWith(`..${sep}`) || isAbsolute(location)) {
      throw new Error(`Missing or invalid pack file: ${path}`);
    }
    const info = await stat(file);
    if (!info.isFile() || info.size !== bearingPackSizes[asset.id]) {
      throw new Error(`Unexpected size or type for pack file: ${path}`);
    }
    return { asset, file, size: info.size };
  }));
}

async function seed() {
  const { origin, token, packDir } = await readConfiguration();
  const files = await verifyPack(packDir);
  const authorization = { "OAI-Sites-Authorization": `Bearer ${token}` };
  const assetPath = (id) => `/api/assets/${encodeURIComponent(id)}`;

  async function request(path, { authenticated = true, ...options } = {}) {
    try {
      return await fetch(`${origin}${path}`, {
        ...options,
        headers: { ...(authenticated ? authorization : {}), ...options.headers },
        redirect: authenticated ? "error" : "manual",
        signal: AbortSignal.timeout(180_000),
      });
    } catch {
      throw new Error(`Request failed for ${path}.`);
    }
  }

  async function upload({ asset, file, size }) {
    const headers = {
      "Content-Type": asset.type,
      "Content-Length": String(size),
      "X-Asset-Name": encodeURIComponent(asset.name),
      "X-Asset-Group": "bearing",
    };
    if (asset.duration) headers["X-Asset-Duration"] = String(asset.duration);
    const body = createReadStream(file);
    let response;
    try {
      response = await request(assetPath(asset.id), {
        method: "PUT",
        headers,
        body,
        duplex: "half",
      });
      if (!response.ok) throw new Error(`Upload failed for ${asset.name} (HTTP ${response.status}).`);
    } finally {
      body.destroy();
      await response?.body?.cancel();
    }
  }

  for (let offset = 0; offset < files.length; offset += uploadConcurrency) {
    const results = await Promise.allSettled(files.slice(offset, offset + uploadConcurrency).map(upload));
    const failures = results.filter((result) => result.status === "rejected");
    if (failures.length) throw new Error(failures.map((failure) => failure.reason.message).join("\n"));
  }

  const listing = await request("/api/assets");
  if (!listing.ok) {
    await listing.body?.cancel();
    throw new Error(`Library verification failed (HTTP ${listing.status}).`);
  }
  const data = await listing.json().catch(() => null);
  const listedAssets = Array.isArray(data) ? data : data?.assets;
  const byId = new Map(Array.isArray(listedAssets) ? listedAssets.map((asset) => [asset.id, asset]) : []);
  const mismatches = files.filter(({ asset, size }) => {
    const copy = byId.get(asset.id);
    return !copy || copy.size !== size || copy.type !== asset.type || copy.group !== "bearing" ||
      (asset.duration && copy.duration !== asset.duration);
  });
  if (mismatches.length) {
    throw new Error(`Library verification failed for ${mismatches.map(({ asset }) => asset.name).join(", ")}.`);
  }

  const sampleLength = 256;
  const response = await request(assetPath(referenceVideo.id), {
    headers: { Range: `bytes=0-${sampleLength - 1}` },
  });
  const expectedRange = `bytes 0-${sampleLength - 1}/${bearingPackSizes[referenceVideo.id]}`;
  if (response.status !== 206 || response.headers.get("Content-Range") !== expectedRange) {
    await response.body?.cancel();
    throw new Error("The continuity video failed byte-range verification.");
  }
  const sample = Buffer.from(await response.arrayBuffer());
  const video = await open(files[0].file);
  try {
    const { buffer } = await video.read(Buffer.alloc(sampleLength), 0, sampleLength, 0);
    if (!sample.equals(buffer) || sample.toString("ascii", 4, 8) !== "ftyp") {
      throw new Error("The continuity video did not return the original MP4 byte range.");
    }
  } finally {
    await video.close();
  }

  for (const path of ["/api/assets", assetPath(referenceVideo.id)]) {
    const anonymous = await request(path, { authenticated: false, headers: { Range: "bytes=0-0" } });
    await anonymous.body?.cancel();
    const login = anonymous.headers.get("Location") ?? "";
    const loginRedirect = anonymous.status >= 300 && anonymous.status < 400 &&
      /auth|login|signin|sign-in|accounts/i.test(login);
    if (![401, 403, 404].includes(anonymous.status) && !loginRedirect) {
      throw new Error(`Anonymous access is not blocked for ${path} (HTTP ${anonymous.status}).`);
    }
  }

  console.log(`Verified ${files.length} Bearing assets, the continuity cut's byte ranges, and private access.`);
}

try {
  await seed();
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
