import { randomUUID } from "node:crypto";
import { neon } from "@neondatabase/serverless";
import {
  isWorkshopJobId,
  isWorkshopJobError,
  parseWorkshopJobSpec,
  workshopResultPath,
  WORKSHOP_JOB_MAX_RESULT_BYTES,
  type WorkshopJob,
  type WorkshopJobError,
  type WorkshopJobResult,
  type WorkshopJobSpec,
  type WorkshopWorkerJob,
} from "../../src/documents/workshop-jobs.js";

export class WorkshopJobsDatabaseNotConfiguredError extends Error {}
export class WorkshopJobQueueFullError extends Error {}

const JOBS_PER_LIST = 40;
const MAX_ACTIVE_JOBS = 12;
const MAX_NEW_JOBS_PER_MINUTE = 4;
const PUBLIC_FIELDS = "id, status, spec, result, error, created_at, started_at, finished_at";
const EXPIRE_LEASES = `
  UPDATE workshop_document_jobs
     SET status = 'failed', error = 'worker_interrupted', finished_at = clock_timestamp(),
         lease = NULL, lease_expires_at = NULL
   WHERE status = 'running' AND lease_expires_at <= clock_timestamp()
`;
const ACTIVE_LEASE = "id = $1::uuid AND lease = $2::uuid AND status = 'running' AND lease_expires_at > clock_timestamp()";
const STATUSES = new Set<WorkshopJob["status"]>(["queued", "running", "complete", "review", "failed"]);

function database() {
  if (!process.env.DATABASE_URL) throw new WorkshopJobsDatabaseNotConfiguredError();
  return neon(process.env.DATABASE_URL);
}

function invalidRow(): never {
  throw new Error("Invalid workshop job record.");
}

function timestamp(value: unknown): string {
  if (!(value instanceof Date) && typeof value !== "string") return invalidRow();
  const parsed = value instanceof Date ? value : new Date(value);
  if (!Number.isFinite(parsed.getTime())) return invalidRow();
  return parsed.toISOString();
}

function integer(value: unknown, minimum: number, maximum = 2_147_483_647): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= minimum && value <= maximum;
}

function resultFromRecord(value: unknown): WorkshopJobResult | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const item = value as Record<string, unknown>;
  const { requestsAttempted, reviewPages, files, sizeBytes } = item;
  if (!integer(requestsAttempted, 0) || !integer(reviewPages, 0) || !integer(files, 1) ||
      !integer(sizeBytes, 1, WORKSHOP_JOB_MAX_RESULT_BYTES)) return null;
  return { requestsAttempted, reviewPages, files, sizeBytes };
}

function publicJob(row: Record<string, unknown>): WorkshopJob {
  const id = row.id;
  const spec = parseWorkshopJobSpec(row.spec);
  const status = row.status as WorkshopJob["status"];
  const error = row.error as WorkshopJobError | null;
  const result = row.result === null ? null : resultFromRecord(row.result);
  if (!isWorkshopJobId(id) || !spec || !STATUSES.has(status) ||
      (error !== null && !isWorkshopJobError(error)) || (row.result !== null && !result)) return invalidRow();
  return {
    id, status, spec, result, error,
    createdAt: timestamp(row.created_at),
    startedAt: row.started_at === null ? null : timestamp(row.started_at),
    finishedAt: row.finished_at === null ? null : timestamp(row.finished_at),
  };
}

function workerJob(row: Record<string, unknown>): WorkshopWorkerJob {
  const { id, lease } = row;
  const spec = parseWorkshopJobSpec(row.spec);
  if (!isWorkshopJobId(id) || !isWorkshopJobId(lease) || !spec) return invalidRow();
  return { id, lease, spec };
}

export async function listWorkshopJobs(): Promise<WorkshopJob[]> {
  const sql = database();
  const [, rows] = await sql.transaction((tx) => [
    tx.query(EXPIRE_LEASES),
    tx.query(`SELECT ${PUBLIC_FIELDS} FROM workshop_document_jobs ORDER BY created_at DESC, id DESC LIMIT $1`, [JOBS_PER_LIST]),
  ]);
  return rows.map(publicJob);
}

export async function createWorkshopJob(spec: WorkshopJobSpec): Promise<WorkshopJob> {
  const sql = database();
  // Serialize admission only. READ COMMITTED gives the following INSERT the
  // latest queue counts after the advisory lock is acquired.
  const [, , rows] = await sql.transaction((tx) => [
    tx.query("SELECT pg_advisory_xact_lock(725193, 604)"),
    tx.query(EXPIRE_LEASES),
    tx.query(`
      INSERT INTO workshop_document_jobs (id, spec)
           SELECT $1::uuid, $2::jsonb
            WHERE (SELECT count(*) FROM workshop_document_jobs WHERE status IN ('queued', 'running')) < $3
              AND (SELECT count(*) FROM workshop_document_jobs WHERE created_at >= statement_timestamp() - interval '1 minute') < $4
        RETURNING ${PUBLIC_FIELDS}
    `, [randomUUID(), JSON.stringify(spec), MAX_ACTIVE_JOBS, MAX_NEW_JOBS_PER_MINUTE]),
  ], { isolationLevel: "ReadCommitted" });
  if (!rows[0]) throw new WorkshopJobQueueFullError();
  return publicJob(rows[0]);
}

export async function claimWorkshopJob(): Promise<WorkshopWorkerJob | null> {
  const rows = await database().query(`
    WITH expired AS (${EXPIRE_LEASES} RETURNING id),
         next_job AS (
           SELECT id FROM workshop_document_jobs
            WHERE status = 'queued'
            ORDER BY created_at, id
            LIMIT 1 FOR UPDATE SKIP LOCKED
         )
    UPDATE workshop_document_jobs AS job
       SET status = 'running', started_at = clock_timestamp(), lease = $1::uuid,
           lease_expires_at = clock_timestamp() + interval '2 minutes'
      FROM next_job
     WHERE job.id = next_job.id
     RETURNING job.id, job.lease, job.spec
  `, [randomUUID()]);
  return rows[0] ? workerJob(rows[0]) : null;
}

export async function getLeasedWorkshopJob(id: string, lease: string): Promise<WorkshopWorkerJob | null> {
  if (!isWorkshopJobId(id) || !isWorkshopJobId(lease)) return null;
  const rows = await database().query(`SELECT id, lease, spec FROM workshop_document_jobs WHERE ${ACTIVE_LEASE}`, [id, lease]);
  return rows[0] ? workerJob(rows[0]) : null;
}

export async function renewWorkshopJob(id: string, lease: string): Promise<boolean> {
  if (!isWorkshopJobId(id) || !isWorkshopJobId(lease)) return false;
  const rows = await database().query(`
    UPDATE workshop_document_jobs SET lease_expires_at = clock_timestamp() + interval '2 minutes'
     WHERE ${ACTIVE_LEASE} RETURNING id
  `, [id, lease]);
  return rows.length === 1;
}

export async function finishWorkshopJob(
  id: string, lease: string,
  result: WorkshopJobResult & { path: string; status: "complete" | "review" },
): Promise<boolean> {
  const stats = resultFromRecord(result);
  if (!isWorkshopJobId(id) || !isWorkshopJobId(lease) || !stats ||
      (result.status !== "complete" && result.status !== "review") ||
      result.path !== workshopResultPath(id, lease)) return false;
  const rows = await database().query(`
    UPDATE workshop_document_jobs
       SET status = $3, result = $4::jsonb, result_path = $5, finished_at = clock_timestamp(),
           lease = NULL, lease_expires_at = NULL
     WHERE ${ACTIVE_LEASE} AND $6::integer <= (spec->>'maxRequests')::integer
       AND $7::integer = jsonb_array_length(spec->'documents') + 1
     RETURNING id
  `, [id, lease, result.status, JSON.stringify(stats), result.path, stats.requestsAttempted, stats.files]);
  return rows.length === 1;
}

export async function failWorkshopJob(id: string, lease: string, error: WorkshopJobError): Promise<boolean> {
  if (!isWorkshopJobId(id) || !isWorkshopJobId(lease) || !isWorkshopJobError(error)) return false;
  const rows = await database().query(`
    UPDATE workshop_document_jobs
       SET status = 'failed', error = $3, finished_at = clock_timestamp(), lease = NULL, lease_expires_at = NULL
     WHERE ${ACTIVE_LEASE} RETURNING id
  `, [id, lease, error]);
  return rows.length === 1;
}

export async function getWorkshopJobResult(id: string): Promise<{ path: string; sizeBytes: number } | null> {
  if (!isWorkshopJobId(id)) return null;
  const rows = await database().query(`
    SELECT result, result_path FROM workshop_document_jobs
     WHERE id = $1::uuid AND status IN ('complete', 'review')
  `, [id]);
  const row = rows[0];
  if (!row) return null;
  const result = resultFromRecord(row.result);
  const path = row.result_path;
  if (typeof path !== "string" || !result) return invalidRow();
  const segments = path.split("/");
  if (!isWorkshopJobId(segments[2]) || path !== workshopResultPath(id, segments[2])) return invalidRow();
  return { path, sizeBytes: result.sizeBytes };
}
