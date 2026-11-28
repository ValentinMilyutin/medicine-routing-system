// @vitest-environment node
import { get } from "@vercel/blob";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  claimWorkshopJob,
  failWorkshopJob,
  finishWorkshopJob,
  getLeasedWorkshopJob,
  getWorkshopJobResult,
  renewWorkshopJob,
} from "../../api/_lib/workshop-jobs-store";
import handler from "../../api/admin/document-jobs";
import { adminSessionTestUtils } from "../../api/admin/session";
import { workshopPath } from "../../src/documents/workshop-files";
import { workshopResultPath, type WorkshopJobSpec } from "../../src/documents/workshop-jobs";

const sql = vi.hoisted(() => {
  const query = vi.fn();
  const transaction = vi.fn(async (...[build]: [(tx: { query: typeof query }) => unknown[], unknown?]) => Promise.all(build({ query })));
  return { query, transaction };
});

vi.mock("@neondatabase/serverless", () => ({ neon: () => sql }));
vi.mock("@vercel/blob", async (importOriginal) => ({
  ...await importOriginal<typeof import("@vercel/blob")>(),
  get: vi.fn(),
}));

const ORIGIN = "https://medicine.example";
const ENDPOINT = `${ORIGIN}/api/admin/document-jobs`;
const SECRET = "synthetic-jobs-admin-session-secret";
const WORKER_TOKEN = "synthetic_worker_key_at_least_32_chars";
const BLOB_TOKEN = "vercel_blob_rw_testworkshop_fake-only";
const ID = "b6b5a2d2-fc73-4e12-9c70-76b92d9cf1e4";
const LEASE = "11c444a1-aa5c-4655-bba8-334f34b7b92c";
const PDF_PATH = workshopPath("b382a29b-ba78-433e-ac49-ff21b18fe295", "Приказ.pdf")!;
const SPEC: WorkshopJobSpec = {
  documents: [{ path: PDF_PATH, kind: "revision", documentDate: null }],
  comparisons: [], recognition: "local", maxRequests: 0,
};
const RESULT_PATH = workshopResultPath(ID, LEASE);
const ZIP = "PK example";
const RESULT = { files: 2, reviewPages: 0, sizeBytes: ZIP.length, requestsAttempted: 0 };
const CREATED = "2026-11-28T11:11:11.000Z";

function adminRequest(query = "", options: RequestInit = {}) {
  const headers = new Headers(options.headers);
  headers.set("cookie", `mr_admin_session=${adminSessionTestUtils.createSessionToken(SECRET)}`);
  if (!headers.has("origin")) headers.set("origin", ORIGIN);
  return new Request(`${ENDPOINT}${query}`, { ...options, headers });
}

function post(value: unknown) {
  return adminRequest("", { method: "POST", body: JSON.stringify(value), headers: { "content-type": "application/json" } });
}

function jobRecord(extra: Record<string, unknown> = {}) {
  return {
    id: ID, status: "queued", spec: SPEC, result: null, error: null,
    created_at: new Date(CREATED), started_at: null, finished_at: null, ...extra,
  };
}

function blobResult(host = "testworkshop.private.blob.vercel-storage.com", size = ZIP.length) {
  return {
    statusCode: 200 as const,
    headers: new Headers({ "X-Upstream": "do not forward", "Content-Disposition": "inline" }),
    stream: new Response(ZIP).body!,
    blob: {
      url: `https://${host}/${RESULT_PATH}`, downloadUrl: `https://${host}/${RESULT_PATH}?download=1`, pathname: RESULT_PATH,
      size, contentType: "application/zip", contentDisposition: "inline", cacheControl: "public", uploadedAt: new Date(CREATED), etag: "test",
    },
  };
}

beforeEach(() => {
  vi.stubEnv("ADMIN_PASSWORD", "synthetic-password");
  vi.stubEnv("ADMIN_SESSION_SECRET", SECRET);
  vi.stubEnv("WORKSHOP_WORKER_TOKEN", WORKER_TOKEN);
  vi.stubEnv("WORKSHOP_BLOB_READ_WRITE_TOKEN", BLOB_TOKEN);
  vi.stubEnv("BLOB_READ_WRITE_TOKEN", "vercel_blob_rw_archive_fake-only");
  vi.stubEnv("DATABASE_URL", "postgresql://synthetic.invalid/jobs");
  sql.query.mockReset().mockResolvedValue([]);
  sql.transaction.mockClear();
  vi.mocked(get).mockReset();
});

afterEach(() => vi.unstubAllEnvs());

describe("административный API заданий мастерской", () => {
  it("отказывает анонимным и запросам с чужого origin до обращения к хранилищу", async () => {
    expect((await handler.fetch(new Request(ENDPOINT))).status).toBe(401);
    expect((await handler.fetch(new Request(ENDPOINT, { method: "POST" }))).status).toBe(401);
    expect((await handler.fetch(adminRequest("", { method: "POST", headers: { origin: "https://other.example" } }))).status).toBe(403);
    expect((await handler.fetch(adminRequest(`?result=${ID}`, { headers: { origin: "https://other.example" } }))).status).toBe(403);
    expect(sql.query).not.toHaveBeenCalled();
    expect(get).not.toHaveBeenCalled();
  });

  it("выдаёт статусы без lease, путей результатов или секретов", async () => {
    sql.query.mockResolvedValueOnce([]).mockResolvedValueOnce([
      jobRecord({ status: "review", started_at: CREATED, finished_at: CREATED, result: RESULT, result_path: RESULT_PATH, lease: LEASE }),
    ]);
    const response = await handler.fetch(adminRequest());
    expect(response.status).toBe(200);
    expect(response.headers.get("Cache-Control")).toContain("no-store");
    expect(await response.json()).toEqual({ jobs: [{
      id: ID, spec: SPEC, status: "review", error: null, result: RESULT, createdAt: CREATED, startedAt: CREATED, finishedAt: CREATED,
    }], workerConfigured: true });
    expect(sql.query.mock.calls[0][0]).toContain("worker_interrupted");
    expect(sql.query.mock.calls[1][0]).toContain("LIMIT $1");
  });

  it("показывает несобранный контур, не добавляя задание в очередь", async () => {
    vi.stubEnv("WORKSHOP_WORKER_TOKEN", undefined);
    const withoutWorker = await handler.fetch(post(SPEC));
    expect(withoutWorker.status).toBe(503);
    expect(await withoutWorker.json()).toEqual({ error: "worker_not_configured" });
    expect(await (await handler.fetch(adminRequest())).json()).toEqual({ jobs: [], workerConfigured: false });
    sql.query.mockClear();
    vi.stubEnv("WORKSHOP_WORKER_TOKEN", WORKER_TOKEN);
    vi.stubEnv("WORKSHOP_BLOB_READ_WRITE_TOKEN", undefined);
    const withoutStorage = await handler.fetch(post(SPEC));
    expect(withoutStorage.status).toBe(503);
    expect(await withoutStorage.json()).toEqual({ error: "workshop_not_configured" });
    expect(sql.query).not.toHaveBeenCalled();
  });

  it("отличает отсутствие настройки БД и миграции без технических подробностей", async () => {
    sql.query.mockRejectedValueOnce({ code: "42P01", details: "private details" });
    const uninitialized = await handler.fetch(adminRequest());
    expect(uninitialized.status).toBe(503);
    expect(await uninitialized.json()).toEqual({ error: "database_not_initialized" });
    vi.stubEnv("DATABASE_URL", undefined);
    const unconfigured = await handler.fetch(adminRequest());
    expect(unconfigured.status).toBe(503);
    expect(await unconfigured.json()).toEqual({ error: "database_not_configured" });
  });

  it("сохраняет только нормализованное задание под блокировкой лимитов", async () => {
    sql.query.mockResolvedValueOnce([]).mockResolvedValueOnce([]).mockResolvedValueOnce([jobRecord()]);
    const response = await handler.fetch(post({ ...SPEC, model: "client-model", instructions: "not accepted" }));
    expect(response.status).toBe(201);
    expect(await response.json()).toMatchObject({ job: { status: "queued", spec: SPEC, result: null } });
    expect(sql.transaction.mock.calls[0][1]).toEqual({ isolationLevel: "ReadCommitted" });
    expect(sql.query.mock.calls[0][0]).toContain("pg_advisory_xact_lock");
    const [query, params] = sql.query.mock.calls[2];
    expect(query).toContain("WHERE status IN ('queued', 'running')");
    expect(params).toEqual([expect.any(String), JSON.stringify(SPEC), 12, 4]);
  });

  it("сохраняет выбор автоматического сравнения или восстановления в JSON задания", async () => {
    const second = workshopPath(LEASE, "Приказ 2.pdf")!;
    for (const compareVersions of [true, false]) {
      const spec: WorkshopJobSpec = {
        ...SPEC, compareVersions,
        documents: [...SPEC.documents, { path: second, kind: "revision", documentDate: null }],
      };
      sql.query.mockClear();
      sql.query.mockResolvedValueOnce([]).mockResolvedValueOnce([]).mockResolvedValueOnce([jobRecord({ spec })]);
      const response = await handler.fetch(post(spec));
      expect(response.status).toBe(201);
      expect(await response.json()).toMatchObject({ job: { spec: { compareVersions } } });
      expect(JSON.parse(sql.query.mock.calls[2][1][1])).toEqual(spec);
    }
    sql.query.mockClear();
    for (const compareVersions of [true, "false", null]) {
      // The spec has only one document, so explicit auto-comparison is invalid.
      expect((await handler.fetch(post({ ...SPEC, compareVersions }))).status).toBe(400);
    }
    expect(sql.query).not.toHaveBeenCalled();
  });

  it("отклоняет произвольный источник, завышенный лимит и большой запрос", async () => {
    const remote = { ...SPEC, documents: [{ path: "https://other.example/document.pdf", kind: "revision", documentDate: null }] };
    const abusiveBudget = { ...SPEC, recognition: "openai", maxRequests: 101 };
    const oversized = { ...SPEC, unused: " ".repeat(65_536) };
    for (const candidate of [remote, abusiveBudget, oversized]) {
      expect((await handler.fetch(post(candidate))).status).toBe(400);
    }
    expect(sql.query).not.toHaveBeenCalled();
  });

  it("возвращает явную паузу при переполнении очереди или частых стартах", async () => {
    const response = await handler.fetch(post(SPEC));
    expect(response.status).toBe(429);
    expect(response.headers.get("Retry-After")).toBe("60");
    expect(await response.json()).toEqual({ error: "queue_full" });
  });

  it("не скачивает результат незавершённой работы, подменённый ID или произвольный URL", async () => {
    expect((await handler.fetch(adminRequest(`?result=${ID}`))).status).toBe(404);
    expect(sql.query.mock.calls[0][0]).toContain("status IN ('complete', 'review')");
    expect((await handler.fetch(adminRequest("?result=https%3A%2F%2Fother.example%2Fa.zip"))).status).toBe(400);
    expect((await handler.fetch(adminRequest(`?result=${ID}&result=${ID}`))).status).toBe(400);
    expect(get).not.toHaveBeenCalled();
  });

  it("скачивает ZIP потоком только из приватного Blob, без внешних заголовков", async () => {
    sql.query.mockResolvedValueOnce([{ result: RESULT, result_path: RESULT_PATH }]);
    vi.mocked(get).mockResolvedValueOnce(blobResult());
    const response = await handler.fetch(adminRequest(`?result=${ID}`));
    expect(response.status).toBe(200);
    expect(get).toHaveBeenCalledWith(RESULT_PATH, expect.objectContaining({ access: "private", token: BLOB_TOKEN }));
    expect(response.headers.get("Content-Type")).toBe("application/zip");
    expect(response.headers.get("Content-Disposition")).toBe('attachment; filename="result.zip"');
    expect(response.headers.get("Cache-Control")).toContain("no-store");
    expect(response.headers.get("X-Upstream")).toBeNull();
    expect(await response.text()).toBe(ZIP);
  });

  it("не отдаёт ZIP с неверным размером или из другого Blob-хранилища", async () => {
    sql.query.mockResolvedValue([{ result: RESULT, result_path: RESULT_PATH }]);
    for (const blob of [blobResult("other.private.blob.vercel-storage.com"), blobResult(undefined, ZIP.length + 1)]) {
      vi.mocked(get).mockResolvedValueOnce(blob);
      const response = await handler.fetch(adminRequest(`?result=${ID}`));
      expect(response.status).toBe(502);
      expect(await response.json()).toEqual({ error: "workshop_storage_error" });
    }
  });
});

describe("аренда задания рабочим процессом", () => {
  it("атомарно захватывает только старейшее ожидающее задание и завершает истёкшие", async () => {
    sql.query.mockResolvedValueOnce([{ id: ID, lease: LEASE, spec: SPEC }]);
    expect(await claimWorkshopJob()).toEqual({ id: ID, lease: LEASE, spec: SPEC });
    expect(sql.query).toHaveBeenCalledTimes(1);
    const [query, params] = sql.query.mock.calls[0];
    expect(query).toContain("status = 'failed', error = 'worker_interrupted'");
    expect(query).toContain("WHERE status = 'queued'");
    expect(query).toContain("ORDER BY created_at, id");
    expect(query).toContain("FOR UPDATE SKIP LOCKED");
    expect(query).toContain("interval '2 minutes'");
    expect(params[0]).toMatch(/^[a-f0-9-]{36}$/);
    expect(await claimWorkshopJob()).toBeNull();
  });

  it("проверяет живую аренду для чтения, продления и завершения", async () => {
    sql.query.mockResolvedValueOnce([{ id: ID, lease: LEASE, spec: SPEC }]).mockResolvedValueOnce([{ id: ID }]);
    expect(await getLeasedWorkshopJob(ID, LEASE)).toEqual({ id: ID, lease: LEASE, spec: SPEC });
    expect(await renewWorkshopJob(ID, LEASE)).toBe(true);
    expect(await finishWorkshopJob(ID, LEASE, { ...RESULT, path: RESULT_PATH, status: "complete" })).toBe(false);
    expect(await failWorkshopJob(ID, LEASE, "processing_failed")).toBe(false);
    for (const [query, params] of sql.query.mock.calls) {
      expect(query).toContain("lease = $2::uuid AND status = 'running' AND lease_expires_at > clock_timestamp()");
      expect(params.slice(0, 2)).toEqual([ID, LEASE]);
    }
    expect(sql.query.mock.calls[2][0]).toContain("jsonb_array_length(spec->'documents') + 1");
    expect(sql.query.mock.calls[2][0]).toContain("(spec->>'maxRequests')::integer");
  });

  it("не позволяет прикрепить чужой результат или некорректный объём", async () => {
    expect(await finishWorkshopJob(ID, LEASE, { ...RESULT, path: "workshop/other.zip", status: "complete" })).toBe(false);
    expect(await finishWorkshopJob(ID, LEASE, { ...RESULT, path: RESULT_PATH, sizeBytes: 50_000_001, status: "complete" })).toBe(false);
    expect(await getLeasedWorkshopJob(ID, "invalid")).toBeNull();
    expect(sql.query).not.toHaveBeenCalled();
    sql.query.mockResolvedValueOnce([{ result: RESULT, result_path: `https://other.example/${RESULT_PATH}` }]);
    await expect(getWorkshopJobResult(ID)).rejects.toThrow("Invalid workshop job record");
  });
});
