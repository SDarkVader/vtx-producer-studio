const directLimit = (window.__vtxLocalStorage ? 2048 : 32) * 1024 * 1024;
export const maxMediaUploadSize = 2 * 1024 * 1024 * 1024;

function uploadError(message, status) {
  return Object.assign(new Error(message), { status });
}

async function sendRequest(path, options) {
  const response = await fetch(path, { cache: "no-store", ...options });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (response.ok && data) return data;
  if (response.status === 401 || response.status === 403 || response.ok) {
    throw uploadError(data?.error || "Open the private Studio and sign in to save media.", response.status);
  }
  const message = response.status === 413
    ? "The upload is too large for this connection."
    : "Could not save the file to the shared library.";
  throw uploadError(data?.error || message, response.status);
}

async function request(path, options) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await sendRequest(path, options);
    } catch (error) {
      const retryable = !error.status || [408, 425, 429].includes(error.status) || error.status >= 500;
      if (!retryable || attempt === 2) {
        if (error.status) throw error;
        throw uploadError("The connection was interrupted. Retry when the Studio is back online.", 0);
      }
      await new Promise((resolve) => setTimeout(resolve, 500 * 2 ** attempt));
    }
  }
}

export async function uploadMedia(id, file, {
  type = file.type || "application/octet-stream",
  name = file.name || id,
  group = "studio",
  duration = 0,
  onProgress = () => {},
} = {}) {
  if (!file.size) throw uploadError("Select a non-empty media file.", 400);
  if (file.size > maxMediaUploadSize) {
    throw uploadError("Choose a file up to 2 GiB or create a smaller proxy.", 413);
  }
  const root = "/api/assets/" + encodeURIComponent(id);
  const headers = {
    "Content-Type": type,
    "X-Asset-Name": encodeURIComponent(name),
    "X-Asset-Group": group,
    "X-Asset-Duration": String(duration),
    "X-Asset-Size": String(file.size),
  };
  onProgress(0, file.size);
  if (file.size <= directLimit) {
    const result = await request(root, { method: "PUT", body: file, headers });
    onProgress(file.size, file.size);
    return result;
  }

  const session = root + "/multipart/" + crypto.randomUUID();
  try {
    const setup = await request(session, { method: "PUT", headers });
    if (setup.asset) {
      onProgress(file.size, file.size);
      return setup;
    }
    const { partSize } = setup;
    if (!Number.isSafeInteger(partSize) || partSize < 5 * 1024 * 1024 || partSize > directLimit) {
      throw uploadError("The Studio could not prepare the upload. Reload the page and retry.", 400);
    }
    const parts = [];
    for (let start = 0; start < file.size; start += partSize) {
      const end = Math.min(start + partSize, file.size);
      const { part } = await request(session + "/" + (parts.length + 1), {
        method: "PUT",
        body: file.slice(start, end),
      });
      parts.push(part);
      onProgress(end, file.size);
    }
    return await request(session + "/complete", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ parts }),
    });
  } catch (error) {
    if (error.status !== 401 && error.status !== 403) {
      void request(session, { method: "DELETE" }).catch(() => {});
    }
    throw error;
  }
}
