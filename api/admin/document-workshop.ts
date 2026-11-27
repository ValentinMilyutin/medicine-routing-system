import {
  BlobAccessError,
  BlobStoreNotFoundError,
  BlobStoreSuspendedError,
  get,
  list,
} from "@vercel/blob";
import { handleUpload } from "@vercel/blob/client";
import {
  WORKSHOP_MAX_FILE_BYTES,
  WORKSHOP_PREFIX,
  parseWorkshopPath,
  type WorkshopFile,
  type WorkshopFileList,
} from "../../src/documents/workshop-files.js";
import {
  adminRequestOriginAllowed,
  hasAuthenticatedAdminSession,
} from "./session.js";

const PAGE_SIZE = 30;
const TOKEN_TTL_MS = 5 * 60_000;
const MAX_TOKEN_REQUEST_BYTES = 4096;
const MAX_CURSOR_LENGTH = 2048;

const PRIVATE_HEADERS = {
  "Cache-Control": "private, no-store, max-age=0",
  "X-Content-Type-Options": "nosniff",
};

function json(body: unknown, status = 200, headers?: Record<string, string>) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...PRIVATE_HEADERS, "Content-Type": "application/json; charset=utf-8", ...headers },
  });
}

function invalidRequest() {
  return json({ error: "invalid_request" }, 400);
}

function notConfigured() {
  return json({ error: "workshop_not_configured" }, 503);
}

function storeId(token: string): string | undefined {
  // The Blob SDK takes the store ID from the same fourth segment of a read-write token.
  return /^vercel_blob_rw_([a-z0-9]+)_[a-z0-9_+/=-]+$/i.exec(token)?.[1]?.toLowerCase();
}

function workshopConfig(): { token: string; hostname: string } | null {
  const token = process.env.WORKSHOP_BLOB_READ_WRITE_TOKEN?.trim() ?? "";
  const archiveToken = process.env.BLOB_READ_WRITE_TOKEN?.trim() ?? "";
  const store = storeId(token);
  if (!store || token === archiveToken || store === storeId(archiveToken)) return null;
  return { token, hostname: `${store}.private.blob.vercel-storage.com` };
}

function isPrivateBlob(value: string, hostname: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && url.hostname === hostname &&
      !url.username && !url.password && !url.port;
  } catch {
    return false;
  }
}

function validCursor(value: string): boolean {
  return value.length > 0 && value.length <= MAX_CURSOR_LENGTH && !/[^\x21-\x7E]/.test(value);
}

function object(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

async function smallJson(request: Request): Promise<unknown> {
  const contentType = request.headers.get("content-type")?.split(";")[0]?.trim().toLowerCase();
  if (contentType !== "application/json") return null;
  const length = request.headers.get("content-length");
  if (length !== null && (!/^\d{1,10}$/.test(length) || Number(length) > MAX_TOKEN_REQUEST_BYTES)) return null;
  if (!request.body) return null;

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      size += chunk.value.byteLength;
      if (size > MAX_TOKEN_REQUEST_BYTES) {
        void reader.cancel().catch(() => {});
        return null;
      }
      chunks.push(chunk.value);
    }
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks, size)));
  } catch {
    return null;
  } finally {
    reader.releaseLock();
  }
}

async function issueUploadToken(request: Request, token: string) {
  const body = object(await smallJson(request));
  if (body?.type !== "blob.generate-client-token") return invalidRequest();
  const payload = object(body.payload);
  if (!payload || typeof payload.pathname !== "string" ||
      (payload.clientPayload !== undefined && payload.clientPayload !== null) ||
      (payload.multipart !== undefined && typeof payload.multipart !== "boolean")) return invalidRequest();
  const path = parseWorkshopPath(payload.pathname);
  if (!path) return invalidRequest();

  const result = await handleUpload({
    token,
    request,
    body: {
      type: "blob.generate-client-token",
      payload: { pathname: payload.pathname, clientPayload: null, multipart: payload.multipart ?? false },
    },
    // The configured store must itself be Private. The client token is scoped
    // to one path; no completion callback or alternate upload destination is used.
    onBeforeGenerateToken: async () => ({
      allowedContentTypes: [path.mimeType],
      maximumSizeInBytes: WORKSHOP_MAX_FILE_BYTES,
      validUntil: Date.now() + TOKEN_TTL_MS,
      allowOverwrite: false,
      addRandomSuffix: false,
    }),
  });
  return json(result);
}

async function listFiles(request: Request, config: { token: string; hostname: string }, cursor?: string) {
  const page = await list({
    token: config.token,
    prefix: WORKSHOP_PREFIX,
    limit: PAGE_SIZE,
    cursor,
    abortSignal: request.signal,
  });
  const files: WorkshopFile[] = [];
  for (const blob of page.blobs) {
    const path = parseWorkshopPath(blob.pathname);
    if (!path) continue;
    if (!isPrivateBlob(blob.url, config.hostname)) return notConfigured();
    if (!Number.isSafeInteger(blob.size) || blob.size <= 0 || blob.size > WORKSHOP_MAX_FILE_BYTES ||
        !Number.isFinite(blob.uploadedAt.valueOf())) continue;
    files.push({
      path: blob.pathname,
      name: path.name,
      size: blob.size,
      uploadedAt: blob.uploadedAt.toISOString(),
    });
  }
  files.sort((a, b) => b.uploadedAt.localeCompare(a.uploadedAt) || a.path.localeCompare(b.path));
  const result: WorkshopFileList = {
    files,
    cursor: page.hasMore && page.cursor && validCursor(page.cursor) ? page.cursor : null,
  };
  return json(result);
}

function attachmentName(name: string, mimeType: string): string {
  const fallback = mimeType === "application/pdf" ? "document.pdf" : "document.docx";
  const encoded = encodeURIComponent(name).replace(/[!'()*]/g, (char) =>
    `%${char.charCodeAt(0).toString(16).toUpperCase()}`);
  return `attachment; filename="${fallback}"; filename*=UTF-8''${encoded}`;
}

async function downloadFile(request: Request, config: { token: string; hostname: string }, pathname: string) {
  const path = parseWorkshopPath(pathname);
  if (!path) return invalidRequest();
  const result = await get(pathname, {
    access: "private",
    token: config.token,
    abortSignal: request.signal,
  });
  if (!result || result.statusCode !== 200) return json({ error: "file_not_found" }, 404);
  if (!isPrivateBlob(result.blob.url, config.hostname)) {
    void result.stream.cancel().catch(() => {});
    return notConfigured();
  }
  if (result.blob.contentType !== path.mimeType || !Number.isSafeInteger(result.blob.size) || result.blob.size <= 0 ||
      result.blob.size > WORKSHOP_MAX_FILE_BYTES) {
    void result.stream.cancel().catch(() => {});
    return json({ error: "invalid_stored_file" }, 415);
  }
  return new Response(result.stream, {
    headers: {
      ...PRIVATE_HEADERS,
      "Content-Type": "application/octet-stream",
      "Content-Disposition": attachmentName(path.name, path.mimeType),
      "Content-Security-Policy": "sandbox",
    },
  });
}

export default {
  async fetch(request: Request): Promise<Response> {
    if (request.method !== "GET" && request.method !== "POST") {
      return json({ error: "method_not_allowed" }, 405, { Allow: "GET, POST" });
    }
    if (!hasAuthenticatedAdminSession(request)) return json({ error: "unauthorized" }, 401);
    if (!adminRequestOriginAllowed(request)) return json({ error: "forbidden_origin" }, 403);
    const config = workshopConfig();
    if (!config) return notConfigured();

    try {
      if (request.method === "POST") return await issueUploadToken(request, config.token);

      const params = new URL(request.url).searchParams;
      const paths = params.getAll("file");
      const cursors = params.getAll("cursor");
      if (paths.length > 1 || cursors.length > 1 || (paths.length && cursors.length) ||
          (cursors.length && !validCursor(cursors[0]))) return invalidRequest();
      if (paths.length) return await downloadFile(request, config, paths[0]);
      return await listFiles(request, config, cursors[0]);
    } catch (reason) {
      if (reason instanceof BlobAccessError || reason instanceof BlobStoreNotFoundError ||
          reason instanceof BlobStoreSuspendedError) return notConfigured();
      // Never echo errors or headers from the Blob SDK to the client.
      return json({ error: "workshop_storage_error" }, 502);
    }
  },
};
