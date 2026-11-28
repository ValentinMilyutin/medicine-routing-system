CREATE TABLE IF NOT EXISTS workshop_document_jobs (
  id uuid PRIMARY KEY,
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'complete', 'review', 'failed')),
  spec jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),
  result jsonb CHECK (result IS NULL OR jsonb_typeof(result) = 'object'),
  result_path text,
  error text CHECK (error IN ('input_unavailable', 'invalid_input', 'api_not_configured', 'processing_failed', 'result_too_large', 'worker_interrupted')),
  lease uuid,
  lease_expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  started_at timestamptz,
  finished_at timestamptz,
  CHECK ((status = 'queued') = (started_at IS NULL)),
  CHECK ((status IN ('complete', 'review', 'failed')) = (finished_at IS NOT NULL)),
  CHECK ((status = 'running') = (lease IS NOT NULL)),
  CHECK ((status = 'running') = (lease_expires_at IS NOT NULL)),
  CHECK ((status IN ('complete', 'review')) = (result IS NOT NULL)),
  CHECK ((status IN ('complete', 'review')) = (result_path IS NOT NULL)),
  CHECK ((status = 'failed') = (error IS NOT NULL)),
  CHECK (result_path IS NULL OR result_path ~ ('^workshop-results/' || id::text || '/[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}/result[.]zip$'))
);

CREATE INDEX IF NOT EXISTS workshop_jobs_created_idx
  ON workshop_document_jobs (created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS workshop_jobs_queue_idx
  ON workshop_document_jobs (created_at, id)
  WHERE status = 'queued';

CREATE INDEX IF NOT EXISTS workshop_jobs_lease_expiry_idx
  ON workshop_document_jobs (lease_expires_at)
  WHERE status = 'running';
