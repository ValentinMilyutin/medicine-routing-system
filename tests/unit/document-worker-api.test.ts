// @vitest-environment node
import { get } from "@vercel/blob";
import { getPayloadFromClientToken } from "@vercel/blob/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  claimWorkshopJob,
  failWorkshopJob,
  finishWorkshopJob,
  getLeasedWorkshopJob,
  renewWorkshopJob,
} from "../../api/_lib/workshop-jobs-store";
import handler from "../../api/internal/document-worker";
import { WORKSHOP_MAX_FILE_BYTES, workshopPath } from "../../src/documents/workshop-files";
import { WORKSHOP_JOB_MAX_RESULT_BYTES, workshopResultPath, type WorkshopWorkerJob } from "../../src/documents/workshop-jobs";

vi.mock("../../api/_lib/workshop-jobs-store", () => ({
  claimWorkshopJob: vi.fn(),
  failWorkshopJob: vi.fn(),
  finishWorkshopJob: vi.fn(),
  getLeasedWorkshopJob: vi.fn(),
  renewWorkshopJob: vi.fn(),
}));
vi.mock("@vercel/blob", async (importOriginal) => ({
  ...await importOriginal<typeof import("@vercel/blob")>(),
  get: vi.fn(),
}));

const ENDPOINT = "https://medicine.example/api/internal/document-worker";
const TOKEN = "synthetic_worker_token_at_least_32_characters";
const BLOB_TOKEN = "vercel_blob_rw_testworkshop_fake-only";
const HOSTNAME = "testworkshop.private.blob.vercel-storage.com";
const JOB_ID = "b6b5a2d2-fc73-4e12-9c70-76b92d9cf1e4";
const LEASE_ID = "11c444a1-aa5c-4655-bba8-334f34b7b92c";
const OTHER_ID = "c7947da7-2e10-4b64-8084-064c2df13188";
const PDF_PATH = workshopPath("b382a29b-ba78-433e-ac49-ff21b18fe295", "Тестовый приказ.pdf")!;
const DOCX_PATH = workshopPath("3b860a69-b775-40ba-8408-57f4a7b02eb3", "Тестовое изменение.docx")!;
const RESULT_PATH = workshopResultPath(JOB_ID, LEASE_ID);
const DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";

const JOB: WorkshopWorkerJob = {
  id: JOB_ID, lease: LEASE_ID,
  spec: {
    recognition: "openai", maxRequests: 3,
    documents: [
      { path: PDF_PATH, kind: "revision", documentDate: null },
      { path: DOCX_PATH, kind: "amendment", documentDate: "2026-11-28" },
    ],
    comparisons: [{ before: PDF_PATH, after: DOCX_PATH, mode: "amendment" }],
  },
};

function request(
  { query = "", action, token = `Bearer ${TOKEN}`, id = JOB_ID, lease = LEASE_ID }: {
    query?: string; action?: unknown; token?: string | null; id?: string | null; lease?: string | null;
  } = {},
) {
  const headers = new Headers({ "Content-Type": "application/json" });
  if (token) headers.set("Authorization", token);
  if (id) headers.set("X-Workshop-Job", id);
  if (lease) headers.set("X-Workshop-Lease", lease);
  return new Request(`${ENDPOINT}${query}`, {
    method: action === undefined ? "GET" : "POST", headers, body: action === undefined ? undefined : JSON.stringify(action),
  });
}

function blob(pathname: string, contentType: string, body: string, options: { host?: string; size?: number } = {}) {
  const url = `https://${options.host ?? HOSTNAME}/${pathname}`;
  return {
    statusCode: 200 as const,
    stream: new Response(body).body!,
    headers: new Headers({ "X-Upstream": "never forward", "Content-Disposition": "inline" }),
    blob: {
      url, downloadUrl: `${url}?download=1`, pathname, contentType,
      size: options.size ?? body.length, contentDisposition: "inline", cacheControl: "public",
      uploadedAt: new Date("2026-11-28T12:00:00Z"), etag: "synthetic",
    },
  };
}

function handshake(pathname: string, clientPayload: unknown = null) {
  return { type: "blob.generate-client-token", payload: { pathname, clientPayload, multipart: true } };
}

const FINISH = { action: "finish", status: "review", requestsAttempted: 3, reviewPages: 1, files: 3 };

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubEnv("WORKSHOP_WORKER_TOKEN", TOKEN);
  vi.stubEnv("WORKSHOP_BLOB_READ_WRITE_TOKEN", BLOB_TOKEN);
  vi.stubEnv("BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_archive_fake-only");
  vi.mocked(claimWorkshopJob).mockResolvedValue(JOB);
  vi.mocked(getLeasedWorkshopJob).mockImplementation(async (id, lease) => id === JOB_ID && lease === LEASE_ID ? JOB : null);
});

afterEach(() => vi.unstubAllEnvs());

describe("протокол рабочего процесса мастерской", () => {
  it("не принимает анонимный запрос, неверный, не Bearer и слишком длинный ключ", async () => {
    for (const token of [null, `Bearer ${TOKEN}x`, TOKEN, `Bearer ${"a".repeat(257)}`]) {
      const response = await handler.fetch(request({ token, action: { action: "claim" } }));
      expect(response.status).toBe(401);
      expect(await response.json()).toEqual({ error: "unauthorized" });
    }
    expect(claimWorkshopJob).not.toHaveBeenCalled();
    expect(getLeasedWorkshopJob).not.toHaveBeenCalled();
    expect(get).not.toHaveBeenCalled();
  });

  it("не захватывает работу без настроенного воркера и отдельного приватного Blob", async () => {
    vi.stubEnv("WORKSHOP_WORKER_TOKEN", undefined);
    let response = await handler.fetch(request({ action: { action: "claim" } }));
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: "worker_not_configured" });

    vi.stubEnv("WORKSHOP_WORKER_TOKEN", TOKEN);
    vi.stubEnv("WORKSHOP_BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_archive_fake-other-key");
    response = await handler.fetch(request({ action: { action: "claim" } }));
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: "workshop_not_configured" });
    expect(claimWorkshopJob).not.toHaveBeenCalled();
  });

  it("возвращает арендованное задание или пустую очередь без кэширования", async () => {
    let response = await handler.fetch(request({ action: { action: "claim" }, id: null, lease: null }));
    expect(response.status).toBe(200);
    expect(response.headers.get("Cache-Control")).toContain("no-store");
    expect(await response.json()).toEqual({ job: JOB });
    vi.mocked(claimWorkshopJob).mockResolvedValueOnce(null);
    response = await handler.fetch(request({ action: { action: "claim" } }));
    expect(await response.json()).toEqual({ job: null });
  });

  it("отклоняет просроченную или неверную аренду до чтения, выдачи токена и завершения", async () => {
    for (const candidate of [
      request({ query: "?source=0", lease: OTHER_ID }),
      request({ action: handshake(RESULT_PATH), lease: OTHER_ID }),
      request({ action: FINISH, id: OTHER_ID }),
      request({ action: { action: "heartbeat" }, lease: null }),
    ]) {
      const response = await handler.fetch(candidate);
      expect(response.status).toBe(409);
      expect(await response.json()).toEqual({ error: "lease_lost" });
    }
    expect(get).not.toHaveBeenCalled();
    expect(finishWorkshopJob).not.toHaveBeenCalled();
    expect(renewWorkshopJob).not.toHaveBeenCalled();
  });

  it("выбирает источник только по одному индексу текущего задания", async () => {
    for (const query of ["?source=https%3A%2F%2Fexample.test%2Fx.pdf", "?source=0&source=1", "?source=10", "?source=-1", "?source=2", "?path=x.pdf"]) {
      expect((await handler.fetch(request({ query }))).status).toBe(400);
    }
    expect(get).not.toHaveBeenCalled();

    vi.mocked(get).mockResolvedValueOnce(blob(DOCX_PATH, DOCX_MIME, "PK synthetic source"));
    const response = await handler.fetch(request({ query: "?source=1&path=https%3A%2F%2Fother.example" }));
    expect(response.status).toBe(200);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith(DOCX_PATH, expect.objectContaining({ access: "private", token: BLOB_TOKEN }));
    expect(response.headers.get("Content-Type")).toBe("application/octet-stream");
    expect(response.headers.get("X-Workshop-Size")).toBe(String("PK synthetic source".length));
    expect(response.headers.get("X-Upstream")).toBeNull();
    expect(response.headers.get("Cache-Control")).toContain("no-store");
    expect(await response.text()).toBe("PK synthetic source");
  });

  it("не отдаёт публичный, другой, неподходящий по MIME или размеру исходник", async () => {
    for (const candidate of [
      blob(PDF_PATH, "application/pdf", "%PDF", { host: "testworkshop.public.blob.vercel-storage.com" }),
      blob(DOCX_PATH, "application/pdf", "%PDF"),
      blob(PDF_PATH, "text/plain", "%PDF"),
      blob(PDF_PATH, "application/pdf", "%PDF", { size: WORKSHOP_MAX_FILE_BYTES + 1 }),
    ]) {
      vi.mocked(get).mockResolvedValueOnce(candidate);
      const response = await handler.fetch(request({ query: "?source=0" }));
      expect(response.status).toBe(404);
      expect(await response.json()).toEqual({ error: "input_unavailable" });
    }
  });

  it("выдаёт настоящий SDK-токен ровно для lease ZIP до 50 МБ", async () => {
    const response = await handler.fetch(request({ action: handshake(RESULT_PATH) }));
    expect(response.status).toBe(200);
    const result = await response.json() as { type: string; clientToken: string };
    expect(result.type).toBe("blob.generate-client-token");
    expect(result.clientToken).toMatch(/^vercel_blob_client_testworkshop_/);
    expect(result.clientToken).not.toContain(BLOB_TOKEN);
    const scope = getPayloadFromClientToken(result.clientToken);
    expect(scope).toMatchObject({ pathname: RESULT_PATH, allowedContentTypes: ["application/zip"],
      maximumSizeInBytes: WORKSHOP_JOB_MAX_RESULT_BYTES, allowOverwrite: false, addRandomSuffix: false });
    expect(scope.validUntil).toBeGreaterThan(Date.now());
    expect(scope.validUntil).toBeLessThanOrEqual(Date.now() + 120_000);
    expect(scope).not.toHaveProperty("onUploadCompleted");
  });

  it("не выпускает токен для другого файла, задания, аренды или непрозрачного payload", async () => {
    for (const action of [
      handshake(PDF_PATH), handshake(workshopResultPath(OTHER_ID, LEASE_ID)),
      handshake(workshopResultPath(JOB_ID, OTHER_ID)), handshake(`${RESULT_PATH}.pdf`),
      handshake(RESULT_PATH, "arbitrary"),
      { type: "blob.upload-completed", payload: { pathname: RESULT_PATH } },
    ]) {
      const response = await handler.fetch(request({ action }));
      expect(response.status).toBe(400);
      expect(await response.json()).toEqual({ error: "invalid_request" });
    }
  });

  it("не подменяет подсчёт N+1 и ограничивает оплату данным бюджетом", async () => {
    for (const action of [
      { ...FINISH, files: 2 }, { ...FINISH, files: 4 }, { ...FINISH, requestsAttempted: 4 },
      { ...FINISH, requestsAttempted: -1 }, { ...FINISH, requestsAttempted: 1.5 },
      { ...FINISH, status: "complete" }, { ...FINISH, status: "running" },
    ]) {
      expect((await handler.fetch(request({ action }))).status).toBe(400);
    }
    expect(get).not.toHaveBeenCalled();
    expect(finishWorkshopJob).not.toHaveBeenCalled();
  });

  it("подтверждает только существующий ZIP нужного MIME и из того же приватного Blob", async () => {
    for (const candidate of [
      null,
      blob(RESULT_PATH, "application/zip", "PK zip", { host: "another.private.blob.vercel-storage.com" }),
      blob(workshopResultPath(JOB_ID, OTHER_ID), "application/zip", "PK zip"),
      blob(RESULT_PATH, "application/pdf", "PK zip"),
      blob(RESULT_PATH, "application/zip", "PK zip", { size: WORKSHOP_JOB_MAX_RESULT_BYTES + 1 }),
    ]) {
      vi.mocked(get).mockResolvedValueOnce(candidate);
      const response = await handler.fetch(request({ action: FINISH }));
      expect(response.status).toBe(404);
      expect(await response.json()).toEqual({ error: "result_not_found" });
    }
    expect(finishWorkshopJob).not.toHaveBeenCalled();

    const body = "PK synthetic zip result";
    vi.mocked(get).mockResolvedValueOnce(blob(RESULT_PATH, "application/zip", body));
    vi.mocked(finishWorkshopJob).mockResolvedValueOnce(true);
    const response = await handler.fetch(request({ action: { ...FINISH, path: PDF_PATH, sizeBytes: 1 } }));
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ ok: true });
    expect(get).toHaveBeenLastCalledWith(RESULT_PATH, expect.objectContaining({ access: "private", token: BLOB_TOKEN }));
    expect(finishWorkshopJob).toHaveBeenCalledWith(JOB_ID, LEASE_ID, {
      path: RESULT_PATH, status: "review", files: 3, requestsAttempted: 3, reviewPages: 1, sizeBytes: body.length,
    });
  });

  it("повторно требует живую аренду при изменении состояния и не сохраняет свободный текст ошибок", async () => {
    vi.mocked(get).mockResolvedValueOnce(blob(RESULT_PATH, "application/zip", "PK zip"));
    vi.mocked(finishWorkshopJob).mockResolvedValueOnce(false);
    expect((await handler.fetch(request({ action: FINISH }))).status).toBe(409);

    vi.mocked(renewWorkshopJob).mockResolvedValueOnce(true);
    const heartbeat = await handler.fetch(request({ action: { action: "heartbeat" } }));
    expect(await heartbeat.json()).toEqual({ ok: true });
    expect(renewWorkshopJob).toHaveBeenCalledWith(JOB_ID, LEASE_ID);

    expect((await handler.fetch(request({ action: { action: "fail", error: "raw upstream data" } }))).status).toBe(400);
    expect(failWorkshopJob).not.toHaveBeenCalled();
    vi.mocked(failWorkshopJob).mockResolvedValueOnce(true);
    const failure = await handler.fetch(request({ action: { action: "fail", error: "input_unavailable" } }));
    expect(await failure.json()).toEqual({ ok: true });
    expect(failWorkshopJob).toHaveBeenCalledWith(JOB_ID, LEASE_ID, "input_unavailable");
  });

  it("не отражает детали сбоя верхнего уровня", async () => {
    vi.mocked(claimWorkshopJob).mockRejectedValueOnce(new Error("synthetic internal details"));
    const response = await handler.fetch(request({ action: { action: "claim" } }));
    expect(response.status).toBe(500);
    expect(await response.json()).toEqual({ error: "worker_request_failed" });
  });
});
