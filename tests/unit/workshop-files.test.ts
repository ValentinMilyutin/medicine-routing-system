import { beforeEach, describe, expect, it, vi } from "vitest";
import { upload } from "@vercel/blob/client";
import { listWorkshopFiles, uploadWorkshopFile, workshopDownloadUrl } from "../../src/admin/admin-workshop-api";
import { parseWorkshopPath, workshopPath, WORKSHOP_MAX_FILE_BYTES } from "../../src/documents/workshop-files";

vi.mock("@vercel/blob/client", () => ({ upload: vi.fn() }));

const id = "11111111-2222-4333-8444-555555555555";

function testFile(name: string, head: number[], size = head.length): File {
  return {
    name, size,
    slice: () => ({ arrayBuffer: async () => Uint8Array.from(head).buffer }),
  } as unknown as File;
}

describe("private workshop files", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("round trips the original Cyrillic name and makes only same-origin download URLs", () => {
    const name = "Приказ № 792-Д (копия) 100%.PDF";
    const path = workshopPath(id, name)!;
    expect(path.startsWith(`workshop/${id}/`)).toBe(true);
    expect(parseWorkshopPath(path)).toEqual({ name, mimeType: "application/pdf" });
    const url = new URL(workshopDownloadUrl(path), "https://routing.example");
    expect(url.origin).toBe("https://routing.example");
    expect(url.pathname).toBe("/api/admin/document-workshop");
    expect(url.searchParams.get("file")).toBe(path);
  });

  it("rejects archive paths, unsafe names, unsupported file types and malformed encodings", () => {
    for (const name of ["../order.pdf", "path\\order.pdf", "order\r.pdf", "archive.docm", "document.doc", ".pdf"]) {
      expect(workshopPath(id, name)).toBeNull();
    }
    for (const path of [`workshop/${id}/%2e%2e%2forder.pdf`, `workshop/${id}/%E0`, `normative/${id}/order.pdf`]) {
      expect(parseWorkshopPath(path)).toBeNull();
    }
  });

  it("directly uploads a valid PDF to private storage without an OpenAI request", async () => {
    const file = testFile("Демо.pdf", [0x25, 0x50, 0x44, 0x46, 0x2d], 5_000_000);
    await uploadWorkshopFile(file);
    expect(upload).toHaveBeenCalledOnce();
    const [path, body, options] = vi.mocked(upload).mock.calls[0];
    expect(parseWorkshopPath(path)).toEqual({ name: file.name, mimeType: "application/pdf" });
    expect(body).toBe(file);
    expect(options).toMatchObject({ access: "private", handleUploadUrl: "/api/admin/document-workshop", multipart: true });
  });

  it("won't start an upload for a wrong signature or oversized file", async () => {
    await expect(uploadWorkshopFile(testFile("bad.pdf", [1, 2, 3, 4]))).rejects.toMatchObject({ code: "invalid_request" });
    await expect(uploadWorkshopFile(testFile("large.docx", [0x50, 0x4b, 0x03, 0x04], WORKSHOP_MAX_FILE_BYTES + 1)))
      .rejects.toMatchObject({ code: "invalid_request" });
    expect(upload).not.toHaveBeenCalled();
  });

  it("reports an unconfigured backend and rejects foreign paths returned by a malformed list", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    try {
      fetchMock.mockResolvedValueOnce(Response.json({ error: "workshop_not_configured" }, { status: 503 }));
      await expect(listWorkshopFiles()).rejects.toMatchObject({ code: "workshop_not_configured" });
      fetchMock.mockResolvedValueOnce(Response.json({ files: [{ path: "normative/secret.pdf" }], cursor: null }));
      await expect(listWorkshopFiles()).rejects.toMatchObject({ code: "list_failed" });
    } finally {
      fetchMock.mockRestore();
    }
  });
});
