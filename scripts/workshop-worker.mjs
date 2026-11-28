import { spawn } from "node:child_process";
import { constants } from "node:fs";
import { access, mkdir, mkdtemp, open, readFile, rm, stat, writeFile } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL, fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { put } from "@vercel/blob/client";

const MAX_FILE_BYTES = 25_000_000;
const MAX_INPUT_BYTES = 60_000_000;
const MAX_RESULT_BYTES = 50_000_000;
const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const PREFIX = "routing-workshop-";
export const DEFAULT_WORKSHOP_PROCESSOR = fileURLToPath(new URL("../document-processor/process_batch.py", import.meta.url));

class JobError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

export function workerEndpoint(site) {
  const parsed = new URL(site);
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname);
  if (parsed.username || parsed.password || parsed.pathname !== "/" || parsed.search || parsed.hash ||
      (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && loopback))) {
    throw new Error("Use the site's HTTPS origin (plain HTTP is for local testing only).");
  }
  return new URL("/api/internal/document-worker", parsed);
}

function sourceName(path) {
  const pieces = typeof path === "string" ? path.split("/") : [];
  const match = /^([A-Za-z0-9_-]{1,240})\.(pdf|docx)$/.exec(pieces[2] ?? "");
  if (pieces.length !== 3 || pieces[0] !== "workshop" || !ID.test(pieces[1]) || !match) throw new JobError("invalid_input");
  const bytes = Buffer.from(match[1], "base64url");
  const label = bytes.toString("utf8");
  if (bytes.toString("base64url") !== match[1] || !label.toLowerCase().endsWith(`.${match[2]}`) ||
      label.trim() !== label || [...label].some((char) => char.charCodeAt(0) < 32)) throw new JobError("invalid_input");
  return { label, ext: match[2] };
}

export function makeManifest(spec) {
  if (!Array.isArray(spec?.documents) || !Array.isArray(spec.comparisons) ||
      spec.documents.length < 1 || spec.documents.length > 10 || spec.comparisons.length > 10 ||
      (spec.compareVersions !== undefined && typeof spec.compareVersions !== "boolean") ||
      (spec.compareVersions === true && spec.documents.length < 2) ||
      (spec.compareVersions === false && spec.comparisons.length > 0) ||
      !["local", "openai"].includes(spec.recognition) ||
      (spec.recognition === "local" ? spec.maxRequests !== 0 :
        !Number.isInteger(spec.maxRequests) || spec.maxRequests < 1 || spec.maxRequests > 20)) throw new JobError("invalid_input");
  const ids = new Map();
  const documents = spec.documents.map((doc, index) => {
    if (ids.has(doc.path) || !["revision", "amendment"].includes(doc.kind)) throw new JobError("invalid_input");
    const id = `D${String(index + 1).padStart(2, "0")}`;
    const { label, ext } = sourceName(doc.path);
    ids.set(doc.path, { id, kind: doc.kind });
    return { file: `sources/${id}.${ext}`, label, kind: doc.kind, document_date: doc.documentDate };
  });
  const comparisons = spec.comparisons.map((pair) => {
    const before = ids.get(pair.before);
    const after = ids.get(pair.after);
    if (before?.kind !== "revision" || !after || after.kind !== pair.mode || before.id === after.id) throw new JobError("invalid_input");
    return { before: before.id, after: after.id, mode: pair.mode };
  });
  return { documents, comparisons };
}

export function resultSummary(summary, count, requestLimit) {
  const pages = Array.isArray(summary?.documents) && summary.documents.length === count &&
    summary.documents.every((item) => Array.isArray(item?.pages)) ? summary.documents.flatMap((item) => item.pages) : null;
  if (!pages?.length || summary.archive !== "results.zip" || !Array.isArray(summary.comparisons) ||
      (requestLimit ? summary.mode !== "openai" : summary.mode !== "local-only")) throw new JobError("processing_failed");
  const requestsAttempted = summary.requests_attempted ?? 0;
  if (!Number.isInteger(requestsAttempted) || requestsAttempted < 0 || requestsAttempted > requestLimit) throw new JobError("processing_failed");
  const reviewPages = pages.filter((page) => page?.status !== "native").length;
  const comparisonReview = summary.comparisons.some((pair) => pair?.status !== "complete");
  const orderingReview = summary.comparison_selection?.mode === "automatic" &&
    summary.comparison_selection.requires_review === true;
  return { status: reviewPages || comparisonReview || orderingReview ? "review" : "complete", requestsAttempted, reviewPages, files: count + 1 };
}

async function request(config, { body, source, job, signal } = {}) {
  const url = new URL(config.endpoint);
  if (source !== undefined) url.searchParams.set("source", String(source));
  const headers = { Authorization: `Bearer ${config.token}` };
  if (job) Object.assign(headers, { "X-Workshop-Job": job.id, "X-Workshop-Lease": job.lease });
  if (body) headers["Content-Type"] = "application/json";
  const timeout = AbortSignal.timeout(source === undefined ? 20_000 : 90_000);
  const response = await (config.fetchImpl ?? fetch)(url, {
    method: body ? "POST" : "GET", headers, body: body ? JSON.stringify(body) : undefined,
    redirect: "error", signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  });
  if (source !== undefined && response.ok) return response;
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload) {
    // Status only; never print header values, signed URLs or remote error bodies.
    const error = new Error(`Worker request failed (HTTP ${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

async function writeSource(config, job, source, target, remaining, signal) {
  let response;
  try { response = await request(config, { job, source, signal }); }
  catch { throw new JobError("input_unavailable"); }
  const expected = Number(response.headers.get("x-workshop-size"));
  if (!response.body || !Number.isSafeInteger(expected) || expected < 1 || expected > Math.min(remaining, MAX_FILE_BYTES)) {
    await response.body?.cancel().catch(() => {});
    throw new JobError("invalid_input");
  }
  const file = await open(target, "wx");
  const reader = response.body.getReader();
  let bytes = 0;
  try {
    while (true) {
      const item = await reader.read();
      if (item.done) break;
      bytes += item.value.byteLength;
      if (bytes > expected) throw new JobError("invalid_input");
      await file.writeFile(item.value);
    }
    if (bytes !== expected) throw new JobError("input_unavailable");
    return bytes;
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
    await file.close();
  }
}

export function workshopProcessorArgs(config, spec, root) {
  const args = [config.processor, join(root, "manifest.json"), "--output", join(root, "output"), "--zip"];
  if (spec.compareVersions === true && spec.comparisons.length === 0) args.push("--auto-compare");
  if (spec.recognition === "openai") {
    args.push("--live", "--model", config.model, "--max-requests", String(spec.maxRequests));
    if (config.openaiKeyFile) args.push("--key-file", config.openaiKeyFile);
  }
  return args;
}

async function invokeProcessor(config, spec, root, signal) {
  if (spec.recognition === "openai") {
    if (!config.openaiKeyFile && !process.env.OPENAI_API_KEY) throw new JobError("api_not_configured");
    if (config.openaiKeyFile && !(await access(config.openaiKeyFile, constants.R_OK).then(() => true, () => false))) {
      throw new JobError("api_not_configured");
    }
  }
  const args = workshopProcessorArgs(config, spec, root);
  const childEnv = { ...process.env };
  for (const name of Object.keys(childEnv)) {
    if (/^(?:WORKSHOP_|VERCEL_|ADMIN_|BLOB_READ_WRITE_TOKEN$|DATABASE_URL$)/i.test(name) ||
        (/^OPENAI_API_KEY$/i.test(name) && (spec.recognition !== "openai" || config.openaiKeyFile))) delete childEnv[name];
  }
  await new Promise((resolveExit, reject) => {
    const child = spawn(config.python, args, {
      cwd: dirname(config.processor), windowsHide: true, stdio: "ignore", signal, env: childEnv,
    });
    child.once("error", () => reject(new JobError("processing_failed")));
    child.once("exit", (code) => code === 0 ? resolveExit() : reject(new JobError("processing_failed")));
  });
}

export async function runNextWorkshopJob(config) {
  const { job } = await request(config, { body: { action: "claim" }, signal: config.signal });
  if (job === null) return null;
  if (!ID.test(job?.id ?? "") || !ID.test(job?.lease ?? "")) throw new Error("Invalid assignment from worker server.");

  const controller = new AbortController();
  const sources = [controller.signal, AbortSignal.timeout(45 * 60_000)];
  if (config.signal) sources.push(config.signal);
  const signal = AbortSignal.any(sources);
  let inFlight = false;
  let lastRenewed = Date.now();
  const pulse = setInterval(async () => {
    if (inFlight || signal.aborted) return;
    inFlight = true;
    try {
      await request(config, { job, body: { action: "heartbeat" }, signal });
      lastRenewed = Date.now();
    } catch (error) {
      if (error.status === 409 || Date.now() - lastRenewed > 65_000) controller.abort();
    } finally { inFlight = false; }
  }, 15_000);
  pulse.unref();

  const spool = resolve(tmpdir());
  let root;
  try {
    const manifest = makeManifest(job.spec);
    root = await mkdtemp(join(spool, PREFIX));
    await mkdir(join(root, "sources"));
    let remaining = MAX_INPUT_BYTES;
    for (const [index, doc] of manifest.documents.entries()) {
      remaining -= await writeSource(config, job, index, join(root, doc.file), remaining, signal);
    }
    await writeFile(join(root, "manifest.json"), JSON.stringify(manifest), { encoding: "utf8", flag: "wx" });
    await (config.processImpl ?? invokeProcessor)(config, job.spec, root, signal);
    signal.throwIfAborted();
    const output = join(root, "output");
    const summaryFile = join(output, "run_summary.json");
    if ((await stat(summaryFile)).size > 2_000_000) throw new JobError("processing_failed");
    const summary = resultSummary(JSON.parse(await readFile(summaryFile, "utf8")), manifest.documents.length, job.spec.maxRequests);
    const archiveFile = join(output, "results.zip");
    const size = (await stat(archiveFile)).size;
    if (!size || size > MAX_RESULT_BYTES) throw new JobError("result_too_large");
    const archive = await readFile(archiveFile);
    if (archive.length !== size || archive.readUInt32LE(0) !== 0x04034b50) throw new JobError("processing_failed");
    const pathname = `workshop-results/${job.id}/${job.lease}/result.zip`;
    const multipart = size > 4_000_000;
    const { clientToken } = await request(config, { job, signal, body: {
      type: "blob.generate-client-token", payload: { pathname, clientPayload: null, multipart },
    } });
    if (typeof clientToken !== "string" || !clientToken) throw new JobError("processing_failed");
    await (config.putImpl ?? put)(pathname, archive, {
      token: clientToken, access: "private", contentType: "application/zip", multipart, abortSignal: signal,
    });
    await request(config, { job, signal, body: { action: "finish", ...summary } });
    return { status: summary.status, requestsAttempted: summary.requestsAttempted };
  } catch (error) {
    const code = signal.aborted ? "worker_interrupted" : error instanceof JobError ? error.code : "processing_failed";
    await request(config, { job, body: { action: "fail", error: code } }).catch(() => {});
    return { status: "failed", error: code };
  } finally {
    clearInterval(pulse);
    controller.abort();
    // Cleanup is limited to the exact temporary directory this job created, never originals.
    if (root && dirname(resolve(root)) === spool && basename(root).startsWith(PREFIX)) {
      await rm(root, { recursive: true, force: true }).catch(() => {});
    }
  }
}

async function loadWorkerToken(file) {
  if (!file) return process.env.WORKSHOP_WORKER_TOKEN?.trim() ?? "";
  const path = resolve(file);
  if (path.startsWith("\\\\")) throw new Error("Invalid local worker token file.");
  const item = await stat(path);
  if (!item.isFile() || item.size < 1 || item.size > 1024) throw new Error("Invalid local worker token file.");
  const handle = await open(path, "r");
  try {
    const bytes = Buffer.alloc(1025);
    const { bytesRead } = await handle.read(bytes);
    if (bytesRead > 1024) throw new Error("Invalid local worker token file.");
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(0, bytesRead)).trim();
  } finally { await handle.close(); }
}

async function main() {
  const { values } = parseArgs({ options: {
    site: { type: "string" }, "token-file": { type: "string" }, "openai-key-file": { type: "string" },
    processor: { type: "string" }, python: { type: "string" }, model: { type: "string" }, watch: { type: "boolean" },
    help: { type: "boolean" },
  } });
  if (values.help || !values.site) {
    console.log("node scripts/workshop-worker.mjs --site <HTTPS origin> [--token-file <file>] [--openai-key-file <file>] [--watch]");
    return values.help ? 0 : 1;
  }
  let token;
  try { token = await loadWorkerToken(values["token-file"]); }
  catch { throw new Error("Cannot read the local worker token file."); }
  if (!/^[A-Za-z0-9_-]{32,256}$/.test(token)) throw new Error("Provide WORKSHOP_WORKER_TOKEN or --token-file (32–256 ASCII characters).");
  const bundledWindowsPython = join(homedir(), ".cache", "codex-runtimes", "codex-primary-runtime", "dependencies", "python", "python.exe");
  const hasBundle = process.platform === "win32" && await access(bundledWindowsPython).then(() => true, () => false);
  const stop = new AbortController();
  const config = {
    token, endpoint: workerEndpoint(values.site), model: values.model ?? "gpt-5.4-mini", signal: stop.signal,
    openaiKeyFile: values["openai-key-file"] ? resolve(values["openai-key-file"]) : undefined,
    processor: resolve(values.processor ?? DEFAULT_WORKSHOP_PROCESSOR),
    python: values.python ?? (hasBundle ? bundledWindowsPython : process.platform === "win32" ? "python" : "python3"),
  };
  if (!await access(config.processor).then(() => true, () => false)) throw new Error("Document processor not found. Restore document-processor/process_batch.py or supply --processor.");
  const interrupt = () => stop.abort();
  process.once("SIGINT", interrupt);
  process.once("SIGTERM", interrupt);
  let result;
  let idleDelay = 4_000;
  try {
    do {
      try {
        result = await runNextWorkshopJob(config);
        if (result) console.log(`Workshop job: ${result.status}${result.error ? ` (${result.error})` : `; API attempts: ${result.requestsAttempted}`}`);
        else if (!values.watch) console.log("No queued workshop jobs.");
      } catch (error) {
        if (stop.signal.aborted) break;
        const suffix = Number.isInteger(error?.status) ? ` (HTTP ${error.status})` : "";
        console.error(`Workshop server is unavailable${suffix}.`);
        result = { status: "failed" };
        if ([401, 403, 404, 503].includes(error?.status)) return 1;
      }
      if (values.watch && !stop.signal.aborted) {
        // Less traffic while the office computer is idle; an active job has its separate heartbeat.
        idleDelay = result?.status === "complete" || result?.status === "review" ? 1_000 : Math.min(60_000, idleDelay * 2);
        await delay(idleDelay, undefined, { signal: stop.signal }).catch(() => {});
      }
    } while (values.watch && !stop.signal.aborted);
    return stop.signal.aborted ? 130 : result?.status === "failed" ? 1 : 0;
  } finally {
    process.off("SIGINT", interrupt);
    process.off("SIGTERM", interrupt);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main().then((code) => { process.exitCode = code; }).catch((error) => {
    console.error(error?.code?.startsWith?.("ERR_PARSE_ARGS") ? "Invalid command-line options." : error.message);
    process.exitCode = 1;
  });
}
