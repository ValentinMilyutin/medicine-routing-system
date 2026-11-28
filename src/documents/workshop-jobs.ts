import { parseWorkshopPath } from "./workshop-files.js";

export const WORKSHOP_JOB_MAX_DOCUMENTS = 10;
export const WORKSHOP_JOB_MAX_PAIRS = 10;
export const WORKSHOP_JOB_MAX_REQUESTS = 20;
export const WORKSHOP_JOB_MAX_RESULT_BYTES = 50_000_000;
export const WORKSHOP_JOB_MAX_INPUT_BYTES = 60_000_000;
const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export type WorkshopDocumentKind = "revision" | "amendment";
export type WorkshopJobStatus = "queued" | "running" | "complete" | "review" | "failed";

export type WorkshopJobSpec = {
  documents: { path: string; kind: WorkshopDocumentKind; documentDate: string | null }[];
  comparisons: { before: string; after: string; mode: WorkshopDocumentKind }[];
  // Absent on older jobs: use only the pairs explicitly supplied in comparisons.
  compareVersions?: boolean;
  recognition: "local" | "openai";
  maxRequests: number;
};

export type WorkshopJobResult = {
  requestsAttempted: number;
  reviewPages: number;
  files: number;
  sizeBytes: number;
};

export const WORKSHOP_JOB_ERRORS = [
  "input_unavailable", "invalid_input", "api_not_configured", "processing_failed",
  "result_too_large", "worker_interrupted",
] as const;
export type WorkshopJobError = (typeof WORKSHOP_JOB_ERRORS)[number];

export type WorkshopJob = {
  id: string;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  status: WorkshopJobStatus;
  spec: WorkshopJobSpec;
  result: WorkshopJobResult | null;
  error: WorkshopJobError | null;
};

export type WorkshopWorkerJob = { id: string; lease: string; spec: WorkshopJobSpec };

export function isWorkshopJobId(value: unknown): value is string {
  return typeof value === "string" && ID.test(value);
}

export function workshopResultPath(id: string, lease: string): string {
  if (!isWorkshopJobId(id) || !isWorkshopJobId(lease)) throw new Error("Invalid workshop job identity");
  return `workshop-results/${id}/${lease}/result.zip`;
}

export function isWorkshopJobError(value: unknown): value is WorkshopJobError {
  return typeof value === "string" && (WORKSHOP_JOB_ERRORS as readonly string[]).includes(value);
}

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function kind(value: unknown): value is WorkshopDocumentKind {
  return value === "revision" || value === "amendment";
}

function validDate(value: unknown): value is string | null {
  if (value === null) return true;
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith("0000")) return false;
  const parsed = new Date(`${value}T00:00:00.000Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}

export function parseWorkshopJobSpec(value: unknown): WorkshopJobSpec | null {
  const spec = record(value);
  if (!spec || !Array.isArray(spec.documents) || !Array.isArray(spec.comparisons) ||
      spec.documents.length < 1 || spec.documents.length > WORKSHOP_JOB_MAX_DOCUMENTS ||
      spec.comparisons.length > WORKSHOP_JOB_MAX_PAIRS ||
      (spec.compareVersions !== undefined && typeof spec.compareVersions !== "boolean") ||
      (spec.compareVersions === true && spec.documents.length < 2) ||
      (spec.compareVersions === false && spec.comparisons.length > 0) ||
      (spec.recognition !== "local" && spec.recognition !== "openai") ||
      typeof spec.maxRequests !== "number" || !Number.isInteger(spec.maxRequests) ||
      (spec.recognition === "local" ? spec.maxRequests !== 0 : spec.maxRequests < 1 || spec.maxRequests > WORKSHOP_JOB_MAX_REQUESTS)) {
    return null;
  }
  const documents: WorkshopJobSpec["documents"] = [];
  const byPath = new Map<string, WorkshopDocumentKind>();
  for (const item of spec.documents) {
    const doc = record(item);
    if (!doc || typeof doc.path !== "string" || !kind(doc.kind) || !validDate(doc.documentDate) || byPath.has(doc.path)) return null;
    if (!parseWorkshopPath(doc.path)) return null;
    byPath.set(doc.path, doc.kind);
    documents.push({ path: doc.path, kind: doc.kind, documentDate: doc.documentDate });
  }

  const comparisons: WorkshopJobSpec["comparisons"] = [];
  const seen = new Set<string>();
  for (const item of spec.comparisons) {
    const pair = record(item);
    if (!pair || typeof pair.before !== "string" || typeof pair.after !== "string" || !kind(pair.mode) ||
        pair.before === pair.after || byPath.get(pair.before) !== "revision" || byPath.get(pair.after) !== pair.mode) return null;
    const key = `${pair.before}\n${pair.after}`;
    if (seen.has(key)) return null;
    seen.add(key);
    comparisons.push({ before: pair.before, after: pair.after, mode: pair.mode });
  }
  return {
    documents, comparisons, recognition: spec.recognition, maxRequests: spec.maxRequests,
    ...(typeof spec.compareVersions === "boolean" ? { compareVersions: spec.compareVersions } : {}),
  };
}
