import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { bearingAssets } from "../src/bearing.mjs";

const origin = new URL(process.env.VTX_PREVIEW_URL || "http://127.0.0.1:4173");
assert.ok(origin.protocol === "http:" && ["127.0.0.1", "localhost"].includes(origin.hostname),
  "Run the regression check against the loopback preview.");

function request(path, options) {
  return fetch(new URL(path, origin), { ...options, signal: AbortSignal.timeout(10_000) });
}

async function json(path, status, options) {
  const response = await request(path, options);
  assert.equal(response.status, status, path);
  return response.json();
}

const assetId = `qa-${randomUUID()}`;
const assetPath = `/api/assets/${assetId}`;
const bytes = "0123456789";
const uploaded = await json(assetPath, 201, {
  method: "PUT",
  body: bytes,
  headers: {
    "Content-Type": "text/plain",
    "X-Asset-Name": encodeURIComponent("Preview check"),
    "X-Asset-Group": "qa",
  },
});
assert.equal(uploaded.asset.name, "Preview check");
assert.equal(uploaded.asset.size, bytes.length);

const list = await json("/api/assets", 200);
assert.ok(list.assets.some((asset) => asset.id === assetId));
const cut = list.assets.find((asset) => asset.id === bearingAssets[0].id);
if (cut) {
  assert.equal(list.assets.filter((asset) => asset.group === "bearing").length, bearingAssets.length);
  assert.equal(cut.duration, 15);
  const cutResponse = await request(cut.url, { headers: { Range: "bytes=0-255" } });
  assert.equal(cutResponse.status, 206);
  assert.equal(cutResponse.headers.get("Content-Range"), `bytes 0-255/${cut.size}`);
  assert.equal(Buffer.from(await cutResponse.arrayBuffer()).toString("ascii", 4, 8), "ftyp");
}

const ranged = await request(assetPath, { headers: { Range: "bytes=2-4" } });
assert.equal(ranged.status, 206);
assert.equal(ranged.headers.get("Content-Range"), "bytes 2-4/10");
assert.equal(await ranged.text(), "234");
const suffixRange = await request(assetPath, { headers: { Range: "bytes=-3" } });
assert.equal(suffixRange.status, 206);
assert.equal(suffixRange.headers.get("Content-Range"), "bytes 7-9/10");
assert.equal(await suffixRange.text(), "789");
const openRange = await request(assetPath, { method: "HEAD", headers: { Range: "bytes=4-" } });
assert.equal(openRange.status, 206);
assert.equal(openRange.headers.get("Content-Range"), "bytes 4-9/10");
assert.equal(openRange.headers.get("Content-Length"), "6");
const invalidRange = await request(assetPath, { headers: { Range: "bytes=99-100" } });
assert.equal(invalidRange.status, 416);
assert.equal(invalidRange.headers.get("Content-Range"), "bytes */10");
assert.equal((await request(assetPath, { headers: { Range: "bytes=0-1,4-5" } })).status, 416);

const multipartId = `qa-${randomUUID()}`;
const multipartRoot = `/api/assets/${multipartId}/multipart/${randomUUID()}`;
const multipartHeaders = { "Content-Type": "audio/wav", "X-Asset-Name": "take.wav", "X-Asset-Group": "qa", "X-Asset-Size": String(bytes.length) };
const setup = await json(multipartRoot, 201, { method: "PUT", headers: multipartHeaders });
assert.ok(setup.partSize >= bytes.length);
assert.equal((await request(multipartRoot + "/2", { method: "PUT", body: bytes })).status, 400);
const part = await json(multipartRoot + "/1", 200, { method: "PUT", body: bytes });
assert.equal((await request(multipartRoot + "/complete", { method: "PUT", body: JSON.stringify({ parts: [] }) })).status, 400);
const completion = { method: "PUT", body: JSON.stringify({ parts: [part.part] }) };
assert.equal((await json(multipartRoot + "/complete", 201, completion)).asset.size, bytes.length);
assert.equal((await json(multipartRoot + "/complete", 200, completion)).asset.id, multipartId);
assert.equal(await (await request(`/api/assets/${multipartId}`)).text(), bytes);
const abortedRoot = `/api/assets/qa-${randomUUID()}/multipart/${randomUUID()}`;
await json(abortedRoot, 201, { method: "PUT", headers: multipartHeaders });
assert.equal((await request(abortedRoot, { method: "DELETE" })).status, 204);
assert.equal((await request(abortedRoot + "/1", { method: "PUT", body: bytes })).status, 404);
assert.equal((await request(assetPath, { method: "PUT", headers: { Origin: "https://untrusted.example" }, body: bytes })).status, 403);

const projectId = `qa-${randomUUID()}`;
const projectPath = `/api/projects/${projectId}`;
function update(version, name, status) {
  return json(projectPath, status, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ version, data: { name, tracks: [] } }),
  });
}

assert.equal((await update(0, "First revision", 200)).project.version, 1);
assert.equal((await update(1, "Second revision", 200)).project.version, 2);
assert.equal((await update(1, "Stale revision", 409)).project.data.name, "Second revision");
assert.equal((await json(projectPath, 200)).project.version, 2);
assert.ok((await json("/api/projects", 200)).projects.some((project) => project.id === projectId));

const classic = await request("/classic", { method: "HEAD" });
assert.equal(classic.status, 200);
assert.match(classic.headers.get("Content-Type"), /^text\/html/);
console.log(`Preview API passed upload, listing, range, Classic, and project revision checks${cut ? " with all Bearing media fixtures" : ""}.`);
