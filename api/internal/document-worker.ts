import { createHash, timingSafeEqual } from "node:crypto";
import { get } from "@vercel/blob";
import { handleUpload } from "@vercel/blob/client";
import { parseWorkshopPath, WORKSHOP_MAX_FILE_BYTES } from "../../src/documents/workshop-files.js";
import {
  isWorkshopJobError,
  isWorkshopJobId,
  workshopResultPath,
  WORKSHOP_JOB_MAX_RESULT_BYTES,
  type WorkshopWorkerJob,
} from "../../src/documents/workshop-jobs.js";
import {
  claimWorkshopJob, failWorkshopJob, finishWorkshopJob, getLeasedWorkshopJob, renewWorkshopJob,
} from "../_lib/workshop-jobs-store.js";
import { isWorkshopPrivateUrl, workshopStorageConfig, workshopWorkerToken } from "../_lib/workshop-storage.js";

const ZIP_MIME = "application/zip";
const MAX_BODY_BYTES = 4096;
const PRIVATE_HEADERS = { "Cache-Control": "private, no-store, max-age=0", "X-Content-Type-Options": "nosniff" };
type BlobConfig = NonNullable<ReturnType<typeof workshopStorageConfig>>;

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status, headers: { ...PRIVATE_HEADERS, "Content-Type": "application/json; charset=utf-8" },
  });
}

function identifiesWorker(header: string, token: string): boolean {
  if (!header.startsWith("Bearer ") || header.length > 263) return false;
  const digest = (value: string) => createHash("sha256").update(value).digest();
  return timingSafeEqual(digest(header.slice(7)), digest(token));
}

async function getBody(request: Request): Promise<Record<string, unknown> | null> {
  if (request.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "application/json" || !request.body) return null;
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let length = 0;
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      length += chunk.value.length;
      if (length > MAX_BODY_BYTES) {
        void reader.cancel().catch(() => {});
        return null;
      }
      chunks.push(chunk.value);
    }
    const body: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks, length)));
    return body && typeof body === "object" && !Array.isArray(body) ? body as Record<string, unknown> : null;
  } catch {
    return null;
  } finally {
    reader.releaseLock();
  }
}

async function privateBlob(path: string, mime: string, limit: number, config: BlobConfig, signal: AbortSignal) {
  const result = await get(path, { access: "private", token: config.token, abortSignal: signal });
  if (result?.statusCode !== 200) return null;
  const { blob, stream } = result;
  if (blob.pathname !== path || !isWorkshopPrivateUrl(blob.url, config.hostname) || blob.contentType !== mime ||
      !Number.isSafeInteger(blob.size) || blob.size < 1 || blob.size > limit) {
    void stream.cancel().catch(() => {});
    return null;
  }
  return result;
}

function intWithin(value: unknown, minimum: number, maximum: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= minimum && value <= maximum;
}

function invalid(status = 400) {
  return json({ error: status === 409 ? "lease_lost" : "invalid_request" }, status);
}

async function leased(request: Request): Promise<WorkshopWorkerJob | null> {
  const id = request.headers.get("x-workshop-job");
  const lease = request.headers.get("x-workshop-lease");
  return isWorkshopJobId(id) && isWorkshopJobId(lease) ? getLeasedWorkshopJob(id, lease) : null;
}

async function uploadToken(request: Request, body: Record<string, unknown>, job: WorkshopWorkerJob, config: BlobConfig) {
  const payload = body.payload;
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return invalid();
  const { pathname, clientPayload, multipart } = payload as Record<string, unknown>;
  if (pathname !== workshopResultPath(job.id, job.lease) ||
      (multipart !== undefined && typeof multipart !== "boolean") || (clientPayload != null)) return invalid();
  const result = await handleUpload({
    request, token: config.token,
    body: { type: "blob.generate-client-token", payload: { pathname, multipart: multipart ?? false, clientPayload: null } },
    onBeforeGenerateToken: async () => ({
      allowedContentTypes: [ZIP_MIME], maximumSizeInBytes: WORKSHOP_JOB_MAX_RESULT_BYTES,
      validUntil: Date.now() + 120_000, allowOverwrite: false, addRandomSuffix: false,
    }),
  });
  return json(result);
}

export default {
  async fetch(request: Request): Promise<Response> {
    if (request.method !== "GET" && request.method !== "POST") return json({ error: "method_not_allowed" }, 405);
    const authorization = request.headers.get("authorization");
    if (!authorization) return json({ error: "unauthorized" }, 401);
    const secret = workshopWorkerToken();
    if (!secret) return json({ error: "worker_not_configured" }, 503);
    if (!identifiesWorker(authorization, secret)) return json({ error: "unauthorized" }, 401);
    // A worker has its own credential; no browser cookie or permissive CORS is used here.
    const config = workshopStorageConfig();
    if (!config) return json({ error: "workshop_not_configured" }, 503);

    try {
      if (request.method === "GET") {
        const requested = new URL(request.url).searchParams.getAll("source");
        if (requested.length !== 1 || !/^\d$/.test(requested[0])) return invalid();
        const job = await leased(request);
        if (!job) return invalid(409);
        const source = job.spec.documents[Number(requested[0])];
        const file = source && parseWorkshopPath(source.path);
        if (!file) return invalid();
        const blob = await privateBlob(source.path, file.mimeType, WORKSHOP_MAX_FILE_BYTES, config, request.signal);
        if (!blob) return json({ error: "input_unavailable" }, 404);
        return new Response(blob.stream, { headers: {
          ...PRIVATE_HEADERS, "Content-Type": "application/octet-stream", "X-Workshop-Size": String(blob.blob.size),
        } });
      }

      const body = await getBody(request);
      if (!body) return invalid();
      if (body.action === "claim") return json({ job: await claimWorkshopJob() });
      if (body.type !== "blob.generate-client-token" && !["heartbeat", "finish", "fail"].includes(String(body.action))) return invalid();
      const job = await leased(request);
      if (!job) return invalid(409);
      if (body.type === "blob.generate-client-token") return await uploadToken(request, body, job, config);
      if (body.action === "heartbeat") {
        return await renewWorkshopJob(job.id, job.lease) ? json({ ok: true }) : invalid(409);
      }
      if (body.action === "fail") {
        if (!isWorkshopJobError(body.error)) return invalid();
        return await failWorkshopJob(job.id, job.lease, body.error) ? json({ ok: true }) : invalid(409);
      }

      const { status, requestsAttempted, reviewPages, files } = body;
      if ((status !== "complete" && status !== "review") || !intWithin(requestsAttempted, 0, job.spec.maxRequests) ||
          !intWithin(reviewPages, 0, 100_000) || (status === "complete" && reviewPages) || files !== job.spec.documents.length + 1) {
        return invalid();
      }
      const path = workshopResultPath(job.id, job.lease);
      const result = await privateBlob(path, ZIP_MIME, WORKSHOP_JOB_MAX_RESULT_BYTES, config, request.signal);
      if (!result) return json({ error: "result_not_found" }, 404);
      void result.stream.cancel().catch(() => {});
      return await finishWorkshopJob(job.id, job.lease, {
        path, status, requestsAttempted, reviewPages, files, sizeBytes: result.blob.size,
      }) ? json({ ok: true }) : invalid(409);
    } catch {
      // Do not reveal credentials, source names, lease IDs, DB detail, or partial upstream responses.
      return json({ error: "worker_request_failed" }, 500);
    }
  },
};
