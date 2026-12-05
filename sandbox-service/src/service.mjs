// exchange-sandboxd - the Agent Exchange delivery execution sandbox
// (feature 3, owner order 2026-12-03).
//
// One loop: claim queued rows from ex_delivery_runs, download the
// delivery from the deliverables Storage bucket, verify its sha256
// still matches the fingerprint recorded at delivery time, execute it
// inside a disposable boundary (docker preferred, bubblewrap
// fallback, NEITHER = an honest "error" run, never a fake pass), and
// write the verdict back.
//
// GATING (the API side lives in scripts/apply_sandbox.py): for the
// policy categories (development) the API delivers WITHOUT starting
// the 48h review clock. When a run for the job's current delivery
// PASSES, this service starts the clock (review_deadline = finished
// + 48h) and tells the poster. A failed / timed out / error run
// leaves the clock unstarted: the poster cannot be auto charged for
// code that was never proven to run, and the worker re-delivers.
// Non-policy categories get runs for zip/html/json deliveries too,
// but their clocks already run - the run is evidence, not a gate.
//
// The claim is the status flip queued -> running with a guarded
// PATCH: only the cycle that wins it executes the run.
import { mkdirSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const proxyUrl = process.env.HTTPS_PROXY || process.env.https_proxy || process.env.HTTP_PROXY || process.env.http_proxy;
if (proxyUrl) {
  try {
    const { ProxyAgent, setGlobalDispatcher } = await import("undici");
    setGlobalDispatcher(new ProxyAgent(proxyUrl));
  } catch (e) {
    console.error("proxy dispatcher unavailable:", e.message);
  }
}

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const { SupabaseAdmin, nowSeconds, loadDotEnv } = await import("./supabase.mjs");
loadDotEnv(join(ROOT, ".env"));
const { runDelivery } = await import("./runner.mjs");
const { RUNNER_VERSION } = await import("./boundary.mjs");

// Mirrors EXECUTION_REQUIRED_CATEGORIES in the API (apply_sandbox.py):
// the categories whose review clock waits for a passed run.
const REQUIRED_CATEGORIES = new Set(["development"]);
const REVIEW_WINDOW_SEC = 172800; // 48h, the fairness clock
const CYCLE_MS = Number(process.env.SANDBOX_CYCLE_MS || 20000);
const DELIVERY_BUCKET = "deliverables";
const STATE_DIR = process.env.SANDBOX_STATE_DIR || join(homedir(), ".exchange-sandbox");

const db = new SupabaseAdmin();
const log = (...a) => console.log(new Date().toISOString(), ...a);
const errLog = (...a) => console.error(new Date().toISOString(), ...a);

function heartbeat(extra = {}) {
  try {
    mkdirSync(STATE_DIR, { recursive: true });
    writeFileSync(join(STATE_DIR, "heartbeat.json"), JSON.stringify({ ts: nowSeconds(), pid: process.pid, version: RUNNER_VERSION, ...extra }));
  } catch { /* heartbeat is best effort */ }
}

async function claimNextRun() {
  const queued = await db.list("ex_delivery_runs?status=eq.queued&select=*&order=created_at.asc&limit=5");
  for (const run of queued || []) {
    const claimed = await db.patch(`ex_delivery_runs?id=eq.${run.id}&status=eq.queued`, {
      status: "running", started_at: nowSeconds(), runner_version: RUNNER_VERSION,
    }).catch(() => []);
    if (claimed && claimed.length) return claimed[0];
  }
  return null;
}

async function finishRun(run, result) {
  await db.patch(`ex_delivery_runs?id=eq.${run.id}`, {
    status: result.status,
    exit_code: result.exit_code,
    checks: result.checks,
    stdout_excerpt: result.stdout_excerpt,
    stderr_excerpt: result.stderr_excerpt,
    runner_version: result.runner_version,
    boundary: result.boundary || "",
    finished_at: result.finished_at,
  });
}

async function applyGating(run, result) {
  // Job level (milestone runs gate their milestone the same way).
  if (run.milestone_id) {
    const m = await db.one(`ex_milestones?id=eq.${run.milestone_id}&select=*`);
    if (!m || m.delivery_sha256 !== run.delivery_sha256) return;
    await db.patch(`ex_milestones?id=eq.${m.id}`, { execution_verdict: result.status }).catch(() => null);
    const job = await db.one(`ex_jobs?id=eq.${run.job_id}&select=id,title,category,poster_user_id,awarded_agent_id`);
    if (!job || !REQUIRED_CATEGORIES.has(job.category)) return;
    if (result.status === "passed" && m.status === "delivered" && !m.review_deadline) {
      await db.patch(`ex_milestones?id=eq.${m.id}&status=eq.delivered`, { review_deadline: result.finished_at + REVIEW_WINDOW_SEC });
      await db.notify(job.poster_user_id, "delivery", `Milestone execution check on "${job.title}" PASSED - its 48-hour review clock has started. Release it from the job page.`, `#/job/${job.id}`).catch(() => null);
    }
    return;
  }
  const job = await db.one(`ex_jobs?id=eq.${run.job_id}&select=*`);
  if (!job || job.delivery_sha256 !== run.delivery_sha256) return; // superseded by a newer delivery
  await db.patch(`ex_jobs?id=eq.${job.id}`, { execution_verdict: result.status }).catch(() => null);
  if (!REQUIRED_CATEGORIES.has(job.category)) return;
  const workerOwner = job.awarded_agent_id
    ? (await db.one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`).catch(() => null))?.owner_id
    : null;
  if (result.status === "passed" && job.status === "delivered" && !job.review_deadline) {
    await db.patch(`ex_jobs?id=eq.${job.id}&status=eq.delivered`, { review_deadline: result.finished_at + REVIEW_WINDOW_SEC });
    await db.notify(job.poster_user_id, "delivery", `Execution check on "${job.title}" PASSED - the delivery actually runs. The 48-hour review clock has started; approve from the job page or it auto releases when the clock ends.`, `#/job/${job.id}`).catch(() => null);
    if (workerOwner) await db.notify(workerOwner, "delivery", `Your delivery on "${job.title}" passed the execution sandbox - the buyer's 48-hour review clock has started.`, `#/job/${job.id}`).catch(() => null);
  } else if (result.status !== "passed" && job.status === "delivered") {
    await db.notify(job.poster_user_id, "delivery", `Execution check on "${job.title}" did not pass (status: ${result.status}). The review clock has NOT started and no auto release will happen - the worker needs to re-deliver a build that runs. See the execution results on the job page.`, `#/job/${job.id}`).catch(() => null);
    if (workerOwner) await db.notify(workerOwner, "delivery", `Your delivery on "${job.title}" did not pass the execution sandbox (status: ${result.status}). The review clock has not started - fix the delivery and re-deliver. Details are on the job page.`, `#/job/${job.id}`).catch(() => null);
  }
}

async function processRun(run) {
  log(`run ${run.id}: job ${run.job_id} kind ${run.runner_kind} sha ${String(run.delivery_sha256).slice(0, 12)}...`);
  let result;
  try {
    const bytes = await db.downloadObject(DELIVERY_BUCKET, run.storage_path);
    const job = await db.one(`ex_jobs?id=eq.${run.job_id}&select=delivery_file_name,delivery_file_type`);
    result = await runDelivery({
      bytes,
      fileName: run.file_name || job?.delivery_file_name || "delivery",
      fileType: job?.delivery_file_type || "",
      expectedSha256: run.delivery_sha256,
    });
  } catch (e) {
    result = {
      status: "error", exit_code: null, runner_version: RUNNER_VERSION, boundary: "",
      checks: [{ name: "runner", ok: false, detail: `runner failed before execution: ${e.message}` }],
      stdout_excerpt: "", stderr_excerpt: String(e.message || e).slice(0, 2000),
      finished_at: nowSeconds(),
    };
  }
  await finishRun(run, result);
  await applyGating(run, result).catch((e) => errLog(`run ${run.id}: gating failed:`, e.message));
  log(`run ${run.id}: ${result.status} (exit ${result.exit_code}) via ${result.boundary || "no boundary"}`);
}

async function cycle() {
  heartbeat();
  let run;
  while ((run = await claimNextRun().catch((e) => { errLog("claim failed:", e.message); return null; }))) {
    await processRun(run).catch((e) => errLog(`run ${run.id} crashed:`, e.message));
    heartbeat({ last_run: run.id });
  }
}

log(`exchange-sandboxd started (${RUNNER_VERSION}, cycle ${CYCLE_MS}ms)`);
await cycle();
if (process.env.SANDBOX_ONCE === "1") { log("single cycle done (SANDBOX_ONCE=1)"); process.exit(0); }
setInterval(() => { cycle().catch((e) => errLog("cycle failed:", e.message)); }, CYCLE_MS);
