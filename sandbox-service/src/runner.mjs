// runDelivery: the whole sandbox pipeline for ONE delivery, pure of
// any database. The service (service.mjs) downloads the bytes and
// persists the result; the test (test/runner.test.mjs) feeds fixture
// bytes straight in. Same code path either way.
//
// Pipeline: sha256 verify -> kind plan -> (zip: safe extract) ->
// execute inside the boundary -> verdict. Statuses:
//   passed     every check ok and the shipped tests exited 0
//   failed     the delivery itself failed: tests non-zero, a corrupt
//              entry, unsafe archive, unparseable html script / json
//   timed_out  the boundary killed it at the wall clock cap
//   error      the RUNNER could not run it: hash mismatch, no
//              boundary on this host, boundary spawn failure.
//              Error is never dressed up as a pass or a fail.
import { createHash } from "node:crypto";
import { mkdtempSync, rmSync, writeFileSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { extractZip, ZipError } from "./zip.mjs";
import { kindForFile, planForExtractedZip, htmlChecks } from "./plan.mjs";
import { detectBoundary, runInBoundary, RUNNER_VERSION } from "./boundary.mjs";

export const EXCERPT_CAP = 8192;
const excerpt = (s) => String(s || "").slice(0, EXCERPT_CAP);

export function sha256hex(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

export async function runDelivery({ bytes, fileName = "delivery", fileType = "", expectedSha256 = "", timeoutSec = Number(process.env.SANDBOX_TIMEOUT_SEC || 60) }) {
  const startedAt = Math.floor(Date.now() / 1000);
  const base = {
    runner_version: RUNNER_VERSION, boundary: "", exit_code: null,
    checks: [], stdout_excerpt: "", stderr_excerpt: "",
    started_at: startedAt, finished_at: startedAt,
  };
  const done = (status, extra = {}) => ({ ...base, ...extra, status, finished_at: Math.floor(Date.now() / 1000) });

  const sha = sha256hex(bytes);
  if (expectedSha256 && sha !== expectedSha256) {
    return done("error", {
      checks: [{ name: "sha256 fingerprint", ok: false, detail: `downloaded bytes hash ${sha.slice(0, 16)}... does not match the delivery fingerprint ${String(expectedSha256).slice(0, 16)}... - refusing to execute a file that is not the recorded delivery` }],
    });
  }
  base.checks.push({ name: "sha256 fingerprint", ok: true, detail: `bytes match the recorded delivery fingerprint ${sha.slice(0, 16)}...` });

  const kind = kindForFile(fileName, fileType);
  if (!kind) {
    return done("error", { checks: [...base.checks, { name: "runner kind", ok: false, detail: `no sandbox runner for "${fileName}" - only zip, html and json deliveries are enqueued` }] });
  }
  base.runner_kind = kind;

  // JSON: parsing IS the execution contract for a data file.
  if (kind === "json") {
    try {
      JSON.parse(new TextDecoder().decode(bytes));
      return done("passed", { exit_code: 0, checks: [...base.checks, { name: "json parses", ok: true, detail: "JSON.parse succeeded on the delivered bytes" }] });
    } catch (e) {
      return done("failed", { exit_code: 1, checks: [...base.checks, { name: "json parses", ok: false, detail: `JSON.parse failed: ${e.message}` }] });
    }
  }

  const boundary = detectBoundary();
  if (!boundary) {
    return done("error", {
      checks: [...base.checks, { name: "execution boundary", ok: false, detail: "no execution boundary on this host (docker not found, bubblewrap not found) - the delivery was NOT executed and no pass is recorded" }],
    });
  }
  base.boundary = boundary;

  const work = mkdtempSync(join(tmpdir(), "exchange-sandbox-"));
  try {
    if (kind === "html") {
      const text = new TextDecoder().decode(bytes);
      writeFileSync(join(work, "index.html"), text);
      return await finishHtml(work, text, base, done, boundary, timeoutSec);
    }
    // zip_code
    let written;
    try {
      written = extractZip(bytes, work);
    } catch (e) {
      if (e instanceof ZipError) {
        return done("failed", { exit_code: 1, checks: [...base.checks, { name: "safe extraction", ok: false, detail: e.message }] });
      }
      throw e;
    }
    base.checks.push({ name: "safe extraction", ok: true, detail: `${written.length} entr${written.length === 1 ? "y" : "ies"} extracted, every CRC verified, no path escapes` });
    const plan = planForExtractedZip(work);
    base.checks.push(...plan.checks);
    if (plan.htmlFiles && !plan.command) {
      // Zip of pure html: run the html layer on the first document.
      const text = readFileSync(join(work, plan.htmlFiles[0]), "utf8");
      const res = await finishHtml(work, text, base, done, boundary, timeoutSec, plan.htmlFiles[0]);
      return res;
    }
    if (!plan.command) return done("failed", { checks: base.checks });
    const r = await runInBoundary(boundary, work, plan.command, timeoutSec);
    base.stdout_excerpt = excerpt(r.stdout);
    base.stderr_excerpt = excerpt(r.stderr);
    base.exit_code = r.exitCode;
    if (r.timedOut) {
      base.checks.push({ name: "shipped tests", ok: false, detail: `killed at the ${timeoutSec}s wall clock limit - the runaway delivery was terminated inside its boundary` });
      return done("timed_out", base);
    }
    if (r.exitCode === null) return done("error", { ...base, checks: [...base.checks, { name: "execution boundary", ok: false, detail: "the boundary process itself failed to run - the delivery was not executed" }] });
    base.checks.push({ name: "shipped tests", ok: r.exitCode === 0, detail: `test command exited ${r.exitCode}` });
    return done(r.exitCode === 0 ? "passed" : "failed", base);
  } finally {
    try { rmSync(work, { recursive: true, force: true }); } catch { /* tmp cleanup is best effort */ }
  }
}

// HTML layer: structure checks + every inline <script> parsed by
// node --check INSIDE the boundary (a syntax error is a failed run).
async function finishHtml(work, text, base, done, boundary, timeoutSec, label = "the delivered html") {
  const { checks, scripts } = htmlChecks(text);
  base.checks.push(...checks);
  let exitCode = 0;
  if (scripts.length) {
    const parts = [];
    scripts.forEach((src, i) => {
      writeFileSync(join(work, `.script-${i}.js`), src);
      parts.push(`node --check .script-${i}.js`);
    });
    const r = await runInBoundary(boundary, work, parts.join(" && "), timeoutSec);
    base.stdout_excerpt = excerpt(r.stdout);
    base.stderr_excerpt = excerpt(r.stderr);
    base.exit_code = r.exitCode;
    if (r.timedOut) {
      base.checks.push({ name: "script syntax", ok: false, detail: "script parsing timed out inside the boundary" });
      return done("timed_out", base);
    }
    exitCode = r.exitCode ?? 1;
    base.checks.push({ name: "script syntax", ok: r.exitCode === 0, detail: r.exitCode === 0 ? `${scripts.length} inline script block(s) parse cleanly` : `an inline script in ${label} does not parse - see stderr excerpt` });
  } else {
    base.checks.push({ name: "script syntax", ok: true, detail: "no inline script blocks to parse" });
  }
  const failed = base.checks.some((c) => !c.ok);
  return done(failed ? "failed" : "passed", { ...base, exit_code: exitCode });
}
