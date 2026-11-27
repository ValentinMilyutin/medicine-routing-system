// @vitest-environment node
import { BlobAccessError, get, list } from "@vercel/blob";
import { getPayloadFromClientToken } from "@vercel/blob/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import workshop from "../../api/admin/document-workshop";
import { adminSessionTestUtils } from "../../api/admin/session";
import { WORKSHOP_MAX_FILE_BYTES, workshopPath } from "../../src/documents/workshop-files";

vi.mock("@vercel/blob", async (importOriginal) => ({
  ...await importOriginal<typeof import("@vercel/blob")>(),
  get: vi.fn(),
  list: vi.fn(),
}));

const ORIGIN = "https://medicine.example";
const ENDPOINT = `${ORIGIN}/api/admin/document-workshop`;
const SESSION_SECRET = "workshop-tests-admin-session-key-minimum-length";
const WORKSHOP_TOKEN = "vercel_blob_rw_testworkshop_fake-test-workshop-secret";
const ARCHIVE_TOKEN = "vercel_blob_rw_testarchive_fake-test-archive-secret";
const PRIVATE_HOST = "testworkshop.private.blob.vercel-storage.com";
const PDF_NAME = "Приказ № 792-Д (копия).pdf";
const PDF_PATH = workshopPath("11c444a1-aa5c-4655-bba8-334f34b7b92c", PDF_NAME)!;
const WORD_PATH = workshopPath("21c444a1-aa5c-4655-bba8-334f34b7b92c", "Таблица.DOCX")!;

const listMock = vi.mocked(list);
const getMock = vi.mocked(get);

function adminRequest(suffix = "", init: RequestInit = {}): Request {
  const headers = new Headers(init.headers);
  if (!headers.has("origin")) headers.set("origin", ORIGIN);
  headers.set("cookie", `mr_admin_session=${adminSessionTestUtils.createSessionToken(SESSION_SECRET)}`);
  return new Request(`${ENDPOINT}${suffix}`, { ...init, headers });
}

function handshake(pathname: string, clientPayload?: unknown): Request {
  return adminRequest("", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ type: "blob.generate-client-token", payload: { pathname, multipart: true, clientPayload } }),
  });
}

function stored(pathname: string, date: string, hostname = PRIVATE_HOST) {
  return {
    url: `https://${hostname}/${pathname}`,
    downloadUrl: `https://${hostname}/${pathname}?download=1`,
    pathname,
    size: 100,
    uploadedAt: new Date(date),
    etag: "test-blob-etag",
  };
}

function storedPdf(hostname = PRIVATE_HOST, contentType = "application/pdf") {
  const contents = "%PDF-demo file";
  return {
    statusCode: 200 as const,
    headers: new Headers({ "x-upstream": "do not forward" }),
    stream: new Response(contents).body!,
    blob: {
      ...stored(PDF_PATH, "2026-06-01T10:00:00Z", hostname),
      contentType,
      size: contents.length,
      contentDisposition: "inline; filename=untrusted.exe",
      cacheControl: "public, max-age=3600",
    },
  };
}

beforeEach(() => {
  vi.stubEnv("ADMIN_PASSWORD", "synthetic-test-password");
  vi.stubEnv("ADMIN_SESSION_SECRET", SESSION_SECRET);
  vi.stubEnv("WORKSHOP_BLOB_READ_WRITE_TOKEN", WORKSHOP_TOKEN);
  vi.stubEnv("BLOB_READ_WRITE_TOKEN", ARCHIVE_TOKEN);
  listMock.mockReset();
  getMock.mockReset();
});

afterEach(() => vi.unstubAllEnvs());

describe("приватное хранилище мастерской документов", () => {
  it("не раскрывает данные и токен без административной сессии", async () => {
    for (const method of ["GET", "POST"]) {
      const response = await workshop.fetch(new Request(ENDPOINT, { method }));
      expect(response.status).toBe(401);
      expect(await response.json()).toEqual({ error: "unauthorized" });
    }
    expect(listMock).not.toHaveBeenCalled();
    expect(getMock).not.toHaveBeenCalled();
  });

  it("отклоняет чужой origin, даже при действующей сессии", async () => {
    for (const method of ["GET", "POST"]) {
      const response = await workshop.fetch(adminRequest("", { method, headers: { origin: "https://other.example" } }));
      expect(response.status).toBe(403);
      expect(await response.json()).toEqual({ error: "forbidden_origin" });
    }
    expect(listMock).not.toHaveBeenCalled();
  });

  it("не подставляет ключ публичного архива и не принимает другой ключ того же хранилища", async () => {
    for (const token of [undefined, "invalid-token", ARCHIVE_TOKEN, "vercel_blob_rw_testarchive_new-key-same-store"]) {
      vi.stubEnv("WORKSHOP_BLOB_READ_WRITE_TOKEN", token);
      const response = await workshop.fetch(adminRequest());
      expect(response.status).toBe(503);
      expect(await response.json()).toEqual({ error: "workshop_not_configured" });
    }
    expect(listMock).not.toHaveBeenCalled();
  });

  it("выпускает короткоживущий токен только для точного пути и MIME", async () => {
    for (const [path, mime] of [
      [PDF_PATH, "application/pdf"],
      [WORD_PATH, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
    ] as const) {
      const response = await workshop.fetch(handshake(path, null));
      expect(response.status).toBe(200);
      expect(response.headers.get("cache-control")).toContain("no-store");
      const json = await response.json() as { type: string; clientToken: string };
      expect(json.type).toBe("blob.generate-client-token");
      expect(json.clientToken.startsWith("vercel_blob_client_testworkshop_")).toBe(true);
      expect(json.clientToken).not.toContain(WORKSHOP_TOKEN);
      const token = getPayloadFromClientToken(json.clientToken);
      expect(token).toMatchObject({
        pathname: path,
        allowedContentTypes: [mime],
        maximumSizeInBytes: WORKSHOP_MAX_FILE_BYTES,
        allowOverwrite: false,
        addRandomSuffix: false,
      });
      expect(token.validUntil).toBeGreaterThan(Date.now());
      expect(token.validUntil).toBeLessThanOrEqual(Date.now() + 5 * 60_000);
      expect(token).not.toHaveProperty("onUploadCompleted");
    }
  });

  it("не выдаёт токен для публичного пути, произвольного clientPayload или URL", async () => {
    for (const request of [
      handshake("normative/1/order.pdf"),
      handshake("https://other.example/order.pdf"),
      handshake(PDF_PATH, "arbitrary client payload"),
      handshake("workshop/../../order.pdf"),
    ]) {
      const response = await workshop.fetch(request);
      expect(response.status).toBe(400);
      expect(await response.json()).toEqual({ error: "invalid_request" });
    }
  });

  it("принимает только компактный JSON запроса токена, не файлы и не webhook", async () => {
    for (const [type, body] of [
      ["application/json", JSON.stringify({ type: "blob.upload-completed", payload: {} })],
      ["application/json", " ".repeat(5000)],
      ["application/pdf", "%PDF-synthetic"],
    ]) {
      const response = await workshop.fetch(adminRequest("", { method: "POST", headers: { "content-type": type }, body }));
      expect(response.status).toBe(400);
    }
    expect(getMock).not.toHaveBeenCalled();
    expect(listMock).not.toHaveBeenCalled();
  });

  it("выдаёт отсортированную страницу только мастерской без Blob URL", async () => {
    listMock.mockResolvedValue({
      hasMore: true,
      cursor: "page-2==",
      blobs: [
        stored(PDF_PATH, "2026-06-01T10:00:00Z"),
        stored("normative/1/order.pdf", "2026-06-15T10:00:00Z", "testarchive.public.blob.vercel-storage.com"),
        stored(WORD_PATH, "2026-06-02T10:00:00Z"),
      ],
    });
    const response = await workshop.fetch(adminRequest("?cursor=page-1%3D%3D"));
    expect(response.status).toBe(200);
    expect(listMock).toHaveBeenCalledWith(expect.objectContaining({ token: WORKSHOP_TOKEN, prefix: "workshop/", limit: 30, cursor: "page-1==" }));
    expect(await response.json()).toEqual({
      cursor: "page-2==",
      files: [
        { path: WORD_PATH, name: "Таблица.DOCX", size: 100, uploadedAt: "2026-06-02T10:00:00.000Z" },
        { path: PDF_PATH, name: PDF_NAME, size: 100, uploadedAt: "2026-06-01T10:00:00.000Z" },
      ],
    });
  });

  it("не проксирует произвольные URL и отклоняет некорректный курсор", async () => {
    for (const query of ["?file=https%3A%2F%2Fother.example%2Ftest.pdf", "?file=normative/1/order.pdf", "?cursor=", "?cursor=%0A", "?cursor=x&cursor=y"]) {
      expect((await workshop.fetch(adminRequest(query))).status).toBe(400);
    }
    expect(listMock).not.toHaveBeenCalled();
    expect(getMock).not.toHaveBeenCalled();
  });

  it("скачивает приватный файл потоком с безопасными заголовками", async () => {
    getMock.mockResolvedValue(storedPdf());
    const response = await workshop.fetch(adminRequest(`?file=${encodeURIComponent(PDF_PATH)}`));
    expect(response.status).toBe(200);
    expect(getMock).toHaveBeenCalledWith(PDF_PATH, expect.objectContaining({ access: "private", token: WORKSHOP_TOKEN }));
    expect(response.headers.get("cache-control")).toContain("no-store");
    expect(response.headers.get("x-content-type-options")).toBe("nosniff");
    expect(response.headers.get("content-disposition")).toContain("attachment; filename=\"document.pdf\"; filename*=UTF-8''");
    const encodedName = response.headers.get("content-disposition")!.split("''")[1];
    expect(decodeURIComponent(encodedName)).toBe(PDF_NAME);
    expect(response.headers.get("x-upstream")).toBeNull();
    expect(await response.text()).toBe("%PDF-demo file");
  });

  it("закрывается при публичном Blob, неправильном MIME или недоступном хранилище", async () => {
    listMock.mockResolvedValueOnce({ hasMore: false, blobs: [stored(PDF_PATH, "2026-06-01T10:00:00Z", "testworkshop.public.blob.vercel-storage.com")] });
    let response = await workshop.fetch(adminRequest());
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: "workshop_not_configured" });

    getMock.mockResolvedValueOnce(storedPdf(PRIVATE_HOST, "text/html"));
    response = await workshop.fetch(adminRequest(`?file=${encodeURIComponent(PDF_PATH)}`));
    expect(response.status).toBe(415);

    listMock.mockRejectedValueOnce(new BlobAccessError());
    response = await workshop.fetch(adminRequest());
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ error: "workshop_not_configured" });
  });
});
