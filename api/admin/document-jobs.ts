import { BlobAccessError, BlobStoreNotFoundError, BlobStoreSuspendedError, get } from "@vercel/blob";
import { isWorkshopJobId, parseWorkshopJobSpec } from "../../src/documents/workshop-jobs.js";
import {
  createWorkshopJob,
  getWorkshopJobResult,
  listWorkshopJobs,
  WorkshopJobQueueFullError,
  WorkshopJobsDatabaseNotConfiguredError,
} from "../_lib/workshop-jobs-store.js";
import { isWorkshopPrivateUrl, workshopStorageConfig, workshopWorkerToken } from "../_lib/workshop-storage.js";
import { adminRequestOriginAllowed, hasAuthenticatedAdminSession } from "./session.js";

const MAX_BODY_BYTES = 65_536;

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

async function boundedJson(request: Request): Promise<unknown> {
  const contentType = request.headers.get("content-type")?.split(";")[0]?.trim().toLowerCase();
  const length = request.headers.get("content-length");
  if (contentType !== "application/json" || !request.body ||
      (length !== null && (!/^\d{1,10}$/.test(length) || Number(length) > MAX_BODY_BYTES))) return null;
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      size += chunk.value.byteLength;
      if (size > MAX_BODY_BYTES) {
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

async function downloadJobResult(request: Request, id: string): Promise<Response> {
  const config = workshopStorageConfig();
  if (!config) return json({ error: "workshop_not_configured" }, 503);
  const record = await getWorkshopJobResult(id);
  if (!record) return json({ error: "result_not_found" }, 404);
  // Store lookup only: the admin never supplies or receives a Blob URL/path.
  const result = await get(record.path, { access: "private", token: config.token, abortSignal: request.signal });
  if (!result || result.statusCode !== 200) return json({ error: "result_not_found" }, 404);
  if (!isWorkshopPrivateUrl(result.blob.url, config.hostname) || result.blob.pathname !== record.path ||
      result.blob.contentType !== "application/zip" || result.blob.size !== record.sizeBytes) {
    void result.stream.cancel().catch(() => {});
    return json({ error: "workshop_storage_error" }, 502);
  }
  return new Response(result.stream, {
    headers: {
      ...PRIVATE_HEADERS,
      "Content-Type": "application/zip",
      "Content-Disposition": 'attachment; filename="result.zip"',
      "Content-Security-Policy": "sandbox",
    },
  });
}

function errorResponse(reason: unknown): Response {
  if (reason instanceof WorkshopJobsDatabaseNotConfiguredError) return json({ error: "database_not_configured" }, 503);
  if (reason instanceof WorkshopJobQueueFullError) return json({ error: "queue_full" }, 429, { "Retry-After": "60" });
  if (typeof reason === "object" && reason !== null && "code" in reason && reason.code === "42P01") {
    return json({ error: "database_not_initialized" }, 503);
  }
  if (reason instanceof BlobAccessError || reason instanceof BlobStoreNotFoundError || reason instanceof BlobStoreSuspendedError) {
    return json({ error: "workshop_storage_error" }, 502);
  }
  // Never reflect the database error, object path, connection details or token.
  return json({ error: "internal_error" }, 500);
}

export default {
  async fetch(request: Request): Promise<Response> {
    if (request.method !== "GET" && request.method !== "POST") {
      return json({ error: "method_not_allowed" }, 405, { Allow: "GET, POST" });
    }
    if (!hasAuthenticatedAdminSession(request)) return json({ error: "unauthorized" }, 401);
    if (!adminRequestOriginAllowed(request)) return json({ error: "forbidden_origin" }, 403);

    try {
      const results = new URL(request.url).searchParams.getAll("result");
      if (request.method === "POST") {
        if (results.length) return json({ error: "invalid_request" }, 400);
        if (!workshopWorkerToken()) return json({ error: "worker_not_configured" }, 503);
        if (!workshopStorageConfig()) return json({ error: "workshop_not_configured" }, 503);
        const spec = parseWorkshopJobSpec(await boundedJson(request));
        if (!spec) return json({ error: "invalid_request" }, 400);
        return json({ job: await createWorkshopJob(spec) }, 201);
      }

      if (results.length > 0) {
        if (results.length !== 1 || !isWorkshopJobId(results[0])) return json({ error: "invalid_request" }, 400);
        return await downloadJobResult(request, results[0]);
      }
      return json({ jobs: await listWorkshopJobs(), workerConfigured: Boolean(workshopWorkerToken() && workshopStorageConfig()) });
    } catch (reason) {
      return errorResponse(reason);
    }
  },
};
