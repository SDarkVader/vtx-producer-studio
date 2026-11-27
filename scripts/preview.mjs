import { createReadStream } from "node:fs";
import { readFile, stat } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { bearingAssets, bearingPackPaths, bearingPackSizes } from "../src/bearing.mjs";

const host = "127.0.0.1";
const port = Number(process.env.VTX_PREVIEW_PORT || 4173);
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error("VTX_PREVIEW_PORT must be a port between 1 and 65535.");
}

await import("./build.mjs");
const { default: studio } = await import("../dist/server/index.js");

const bearingRoot = process.env.VTX_BEARING_PACK_DIR ||
  join(tmpdir(), "vtx-bearing-drive", "unpacked", "Bearing_Production_Pack");
const storage = new Map();

for (const asset of bearingAssets) {
  const file = join(bearingRoot, bearingPackPaths[asset.id]);
  const info = await stat(file).catch(() => null);
  if (!info?.isFile() || info.size !== bearingPackSizes[asset.id]) continue;
  const key = `library/${asset.id}`;
  storage.set(key, {
    key,
    file,
    size: info.size,
    uploaded: info.mtime,
    httpEtag: `"${info.size}-${Math.round(info.mtimeMs)}"`,
    httpMetadata: { contentType: asset.type },
    customMetadata: {
      name: encodeURIComponent(asset.name),
      group: "bearing",
      kind: asset.kind,
      duration: String(asset.duration ?? 0),
    },
  });
}

const bucket = {
  async list({ prefix, limit, cursor }) {
    const keys = [...storage.keys()].filter((key) => key.startsWith(prefix)).sort();
    const offset = Number(cursor || 0);
    const next = offset + limit;
    return {
      objects: keys.slice(offset, next).map((key) => storage.get(key)),
      truncated: next < keys.length,
      cursor: String(next),
    };
  },

  async head(key) {
    return storage.get(key) ?? null;
  },

  async get(key, { range } = {}) {
    const object = storage.get(key);
    if (!object) return null;
    if (object.file) {
      const options = range && { start: range.offset, end: range.offset + range.length - 1 };
      return { ...object, body: Readable.toWeb(createReadStream(object.file, options)) };
    }
    const body = range ? object.bytes.subarray(range.offset, range.offset + range.length) : object.bytes;
    return { ...object, body };
  },

  async put(key, source, { onlyIf, httpMetadata, customMetadata }) {
    const bytes = new Uint8Array(await new Response(source).arrayBuffer());
    if (onlyIf?.etagDoesNotMatch === "*" && storage.has(key)) return null;
    const uploaded = new Date();
    const object = {
      key,
      bytes,
      size: bytes.byteLength,
      uploaded,
      httpEtag: `"${bytes.byteLength}-${uploaded.valueOf()}"`,
      httpMetadata,
      customMetadata,
    };
    storage.set(key, object);
    return object;
  },
};

const sqlite = new DatabaseSync(":memory:");
const schema = await readFile(new URL("../drizzle/0000_studio.sql", import.meta.url), "utf8");
sqlite.exec(schema);
const database = {
  prepare(sql) {
    const statement = sqlite.prepare(sql);
    const bind = (...parameters) => ({
      async first() { return statement.get(...parameters) ?? null; },
      async all() { return { results: statement.all(...parameters) }; },
      async run() { return { meta: { changes: Number(statement.run(...parameters).changes) } }; },
    });
    return { ...bind(), bind };
  },
};

const allowedHosts = new Set([`${host}:${port}`, `localhost:${port}`]);
const server = createServer(async (incoming, outgoing) => {
  try {
    if (!allowedHosts.has(incoming.headers.host) || !incoming.url?.startsWith("/") ||
        incoming.url.startsWith("//")) {
      outgoing.writeHead(400).end("Open the Studio using the preview URL printed below.");
      return;
    }
    const options = { method: incoming.method, headers: incoming.headers };
    if (!["GET", "HEAD"].includes(incoming.method)) {
      options.body = Readable.toWeb(incoming);
      options.duplex = "half";
    }
    const request = new Request(`http://${incoming.headers.host}${incoming.url}`, options);
    const response = await studio.fetch(request, { BUCKET: bucket, DB: database });
    outgoing.writeHead(response.status, Object.fromEntries(response.headers));
    if (response.body) {
      await pipeline(Readable.fromWeb(response.body), outgoing);
    } else {
      outgoing.end();
    }
  } catch (error) {
    if (error.code === "ERR_STREAM_PREMATURE_CLOSE") return;
    console.error("Preview request failed:", error.message);
    if (outgoing.headersSent) {
      outgoing.destroy();
    } else {
      outgoing.writeHead(500).end("Preview request failed.");
    }
  }
});

server.listen(port, host, () => {
  console.log(`Studio preview at http://${host}:${port} with ${storage.size} Bearing fixtures.`);
  console.log("Preview edits and uploads last until this server stops.");
});
