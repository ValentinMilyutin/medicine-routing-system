// @vitest-environment node
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { makeManifest, resultSummary, runNextWorkshopJob, workerEndpoint } from "../../scripts/workshop-worker.mjs";
import { workshopPath } from "../../src/documents/workshop-files";
import { parseWorkshopJobSpec, type WorkshopJobSpec } from "../../src/documents/workshop-jobs";

const id = "11111111-2222-4333-8444-555555555555";
const lease = "11111111-2222-4333-9444-666666666666";
const before = workshopPath(id, "Демо до.pdf")!;
const after = workshopPath(lease, "Демо изменения.docx")!;
const spec: WorkshopJobSpec = {
  documents: [
    { path: before, kind: "revision", documentDate: "2024-02-29" },
    { path: after, kind: "amendment", documentDate: null },
  ],
  comparisons: [{ before, after, mode: "amendment" }], recognition: "local", maxRequests: 0,
};

function fakeBrowserApi(inputs: Uint8Array[], selected = spec) {
  const events: { body: Record<string, unknown>; url: string; headers: Headers }[] = [];
  const config = {
    endpoint: workerEndpoint("https://test.example"), token: "test-only-not-a-credential".repeat(2),
    python: "not invoked", processor: "not invoked", model: "not invoked",
    async fetchImpl(url: URL, init: RequestInit) {
      const body = init.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      events.push({ url: url.toString(), body, headers: new Headers(init.headers) });
      if (body.action === "claim") return Response.json({ job: { id, lease, spec: selected } });
      if (body.type === "blob.generate-client-token") return Response.json({ clientToken: "temporary-fake-client-token" });
      if (url.searchParams.has("source")) {
        const bytes = inputs[Number(url.searchParams.get("source"))];
        const stream = new ReadableStream({ start(controller) {
          controller.enqueue(bytes.slice(0, 2)); controller.enqueue(bytes.slice(2)); controller.close();
        } });
        return new Response(stream, { headers: { "X-Workshop-Size": String(bytes.length) } });
      }
      return Response.json({ ok: true });
    },
  };
  return { events, config };
}

describe("document workshop jobs", () => {
  it("validates explicit amendment pair, genuine dates and bounded OpenAI opt-in", () => {
    expect(parseWorkshopJobSpec(spec)).toEqual(spec);
    expect(parseWorkshopJobSpec({ ...spec, maxRequests: 1 })).toBeNull();
    expect(parseWorkshopJobSpec({ ...spec, recognition: "openai", maxRequests: 21 })).toBeNull();
    expect(parseWorkshopJobSpec({ ...spec, recognition: "openai", maxRequests: 1, documents: [spec.documents[1]], comparisons: [] })).toBeNull();
    expect(parseWorkshopJobSpec({ ...spec, documents: [{ ...spec.documents[0], documentDate: "2025-02-29" }] })).toBeNull();
    expect(parseWorkshopJobSpec({ ...spec, comparisons: [{ before: after, after: before, mode: "revision" }] })).toBeNull();
  });

  it("maps server-selected files to safe local names and explicit comparison IDs", () => {
    expect(makeManifest(spec)).toEqual({
      documents: [
        { file: "sources/D01.pdf", label: "Демо до.pdf", document_date: "2024-02-29", kind: "revision" },
        { file: "sources/D02.docx", label: "Демо изменения.docx", document_date: null, kind: "amendment" },
      ], comparisons: [{ before: "D01", after: "D02", mode: "amendment" }],
    });
    expect(() => workerEndpoint("http://remote.example")).toThrow();
    expect(() => workerEndpoint("https://wrong.example/surprise")).toThrow();
    expect(workerEndpoint("http://127.0.0.1:4175").pathname).toBe("/api/internal/document-worker");
  });

  it("never marks an ambiguous OCR or comparison as complete", () => {
    expect(resultSummary({ mode: "openai", archive: "results.zip", documents: [{ pages: [{ status: "vision" }] }], comparisons: [], requests_attempted: 1 }, 1, 2))
      .toEqual({ status: "review", requestsAttempted: 1, reviewPages: 1, files: 2 });
    expect(() => resultSummary({ mode: "openai", archive: "results.zip", documents: [{ pages: [{ status: "native" }] }], comparisons: [], requests_attempted: 3 }, 1, 2)).toThrow();
    expect(resultSummary({ mode: "local-only", archive: "results.zip", documents: [{ pages: [{ status: "native" }] }], comparisons: [{ status: "requires_review" }] }, 1, 0).status).toBe("review");
  });

  it("streams only the claimed sources and publishes only the leased ZIP", async () => {
    const inputs = [Buffer.from("%PDF-demo"), Buffer.from("PK\u0003\u0004demo")];
    const { config, events } = fakeBrowserApi(inputs);
    let uploadCalls = 0;
    const result = await runNextWorkshopJob({ ...config,
      async processImpl(_config: unknown, actual: WorkshopJobSpec, root: string) {
        expect(actual.recognition).toBe("local");
        expect(await readFile(join(root, "sources/D01.pdf"))).toEqual(inputs[0]);
        expect(await readFile(join(root, "sources/D02.docx"))).toEqual(inputs[1]);
        await mkdir(join(root, "output"));
        await writeFile(join(root, "output/results.zip"), Buffer.from([0x50, 0x4b, 3, 4, 0]));
        await writeFile(join(root, "output/run_summary.json"), JSON.stringify({
          mode: "local-only", archive: "results.zip", documents: [{ pages: [{ status: "native" }] }, { pages: [{ status: "native" }] }], comparisons: [{ status: "requires_review" }],
        }));
      },
      async putImpl(path: string, archive: Buffer, options: { access: string; contentType: string }) {
        uploadCalls++;
        expect(path).toBe(`workshop-results/${id}/${lease}/result.zip`);
        expect(archive.subarray(0, 4)).toEqual(Buffer.from([0x50, 0x4b, 3, 4]));
        expect(options).toMatchObject({ access: "private", contentType: "application/zip" });
      },
    });
    expect(result).toEqual({ status: "review", requestsAttempted: 0 });
    expect(uploadCalls).toBe(1);
    expect(events.filter((event) => new URL(event.url).searchParams.has("source")).map((event) => new URL(event.url).searchParams.get("source"))).toEqual(["0", "1"]);
    expect(events.slice(1).every((event) => event.headers.get("X-Workshop-Lease") === lease && !event.url.includes(lease))).toBe(true);
    expect(events.at(-1)?.body).toEqual({ action: "finish", status: "review", files: 3, reviewPages: 0, requestsAttempted: 0 });
  });

  it("records a single failure when a source cannot be read and never starts the processor", async () => {
    const { config, events } = fakeBrowserApi([]);
    const result = await runNextWorkshopJob({ ...config,
      async processImpl() { throw new Error("unexpected processor launch"); },
    });
    expect(result).toEqual({ status: "failed", error: "input_unavailable" });
    expect(events.at(-1)?.body).toEqual({ action: "fail", error: "input_unavailable" });
  });

  it.runIf(Boolean(process.env.WORKSHOP_SMOKE_PYTHON && process.env.WORKSHOP_SMOKE_PDF && process.env.WORKSHOP_SMOKE_DOCX))(
    "runs a real local PDF and DOCX job through the installed processor without cloud calls", async () => {
      const paths = [process.env.WORKSHOP_SMOKE_PDF!, process.env.WORKSHOP_SMOKE_DOCX!];
      const { config } = fakeBrowserApi(await Promise.all(paths.map((path) => readFile(path))));
      let saved = false;
      const result = await runNextWorkshopJob({
        ...config, python: process.env.WORKSHOP_SMOKE_PYTHON,
        processor: resolve("../minzdrav-docs-prototype/process_batch.py"),
        async putImpl(_path: string, bytes: Buffer) {
          for (const name of ["D01_recovered.docx", "D02_recovered.docx", "comparison_report.docx"]) {
            expect(bytes.includes(Buffer.from(name))).toBe(true);
          }
          saved = true;
        },
      });
      expect(saved).toBe(true);
      expect(result).toEqual({ status: "review", requestsAttempted: 0 });
    }, 60_000,
  );
});
