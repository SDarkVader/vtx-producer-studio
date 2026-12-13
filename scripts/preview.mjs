import { createReadStream } from "node:fs";
import { randomUUID } from "node:crypto";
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
const multipartUploads = new Map();
function compareText(a, b) {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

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

function store(key, bytes, { httpMetadata, customMetadata }) {
  const object = {
    key,
    bytes,
    size: bytes.byteLength,
    uploaded: new Date(),
    httpEtag: `"${randomUUID()}"`,
    httpMetadata,
    customMetadata,
  };
  storage.set(key, object);
  return object;
}

const bucket = {
  async list({ prefix, limit, cursor }) {
    const keys = [...storage.keys()].filter((key) => key.startsWith(prefix)).sort(compareText);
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

  async put(key, source, options = {}) {
    const bytes = new Uint8Array(await new Response(source).arrayBuffer());
    if (options.onlyIf?.etagDoesNotMatch === "*" && storage.has(key)) return null;
    return store(key, bytes, options);
  },

  async delete(key) {
    storage.delete(key);
  },

  async createMultipartUpload(key, options) {
    const uploadId = randomUUID();
    multipartUploads.set(uploadId, { key, options, parts: new Map() });
    return this.resumeMultipartUpload(key, uploadId);
  },

  resumeMultipartUpload(key, uploadId) {
    const getUpload = () => {
      const upload = multipartUploads.get(uploadId);
      if (upload?.key !== key) throw new Error("Upload is no longer available.");
      return upload;
    };
    return {
      uploadId,
      async uploadPart(partNumber, source) {
        const bytes = new Uint8Array(await new Response(source).arrayBuffer());
        const etag = randomUUID();
        getUpload().parts.set(partNumber, { bytes, etag });
        return { partNumber, etag };
      },
      async complete(parts) {
        const upload = getUpload();
        const bytes = Buffer.concat(parts.map(({ partNumber, etag }) => {
          const part = upload.parts.get(partNumber);
          if (part?.etag !== etag) throw new Error("Upload part is missing or was replaced.");
          return part.bytes;
        }));
        multipartUploads.delete(uploadId);
        return store(key, bytes, upload.options);
      },
      async abort() {
        getUpload();
        multipartUploads.delete(uploadId);
      },
    };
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
  console.log("Standalone projects and media are stored in your browser profile.");
});
