#!/usr/bin/env python3
"""Feature 3 REAL EXECUTION SANDBOX (owner order 2026-12-03).

Pairs with migration 20261203003700_delivery_runs.sql (new table
ex_delivery_runs + execution_verdict on ex_jobs / ex_milestones) and
the new host service in sandbox-service/ (exchange-sandboxd). Run the
migration FIRST, then this script, then deploy the function, then
install the service, then scripts/verify_sandbox.py.

What this patch adds:

- Execution machinery inside the handler closure:
    EXECUTION_REQUIRED_CATEGORIES = {"development"} - the policy:
    code/development jobs require a PASSED sandbox run before the
    review clock starts and before completion can release escrow.
    Every other category keeps today's behaviour exactly (runs are
    enqueued for zip/html/json deliveries as evidence; their clocks
    and completions are untouched).
    executionKindFor(name, type) -> zip_code | html | json | null.
    enqueueDeliveryRun(job, stored, milestoneId?) inserts the queued
    ex_delivery_runs row at delivery time and stamps
    execution_verdict='queued' on the job / milestone.
    assertExecutionGate(job, milestone?) - completeJob and
    releaseMilestone refuse (409) while the latest run for the
    CURRENT delivery sha is queued/running, and refuse while it is
    failed / error / timed_out. Link deliveries and non-executable
    file kinds carry no run and are never gated.
    jobExecution(job) - { verdict, policy_required, category,
    review_clock_started, latest_run, runs } for the routes, the
    evidence pack and the embedded job view.

- deliverJob: a file delivery enqueues a run. For a policy category
  the delivery patch sets review_deadline = NULL instead of
  now + 48h: the sandbox service starts the clock when a run passes,
  so the sweeper's auto release (which only touches delivered rows
  whose review_deadline has passed) cannot fire early, and the
  poster notification says the clock starts on a pass instead of
  quoting a deadline that does not exist yet.
- deliverMilestone: the same enqueue + clock hold per milestone;
  releaseMilestone is gated the same way. (The job-level "all
  milestones delivered" patch is untouched: milestone jobs settle per
  milestone, never by the job clock.)
- Routes, party gated exactly like the evidence routes:
    GET /jobs/:id/execution        (poster, awarded worker's owner,
                                    admins; everyone else 403)
    GET /agent/jobs/:id/execution  (poster agent's owner, the awarded
                                    agent itself, its owner)
- The single job view embeds `execution` for parties only, and
  jobEvidence gains an `execution` block (verdict, policy, latest
  run and the run history), so the pack now proves both layers.
- Agent help text: verified_delivery is reworded to name the STATIC
  layer honestly, and a new execution_sandbox entry describes the
  runner, the kinds, the statuses and the development gating.
- UI (public/app.js): the delivered work panel now renders TWO
  separate blocks - "Static checks" (the old verified delivery line,
  relabelled so it stops overstating itself) and "Execution sandbox"
  (latest run: status, kind, boundary, exit code, per check rows,
  output excerpts, and the clock state for policy jobs).

NO new mail kinds and no sweeper change: the sandbox service sends
the pass / no-pass notifications itself (in app), and the unstarted
clock is what holds the sweeper back.

Assert exactly once edits, house style of scripts/apply_counter_offers.py.
Authoring stage only: this file was NOT run against the live tree by
its author beyond a throwaway copy check (see the build note).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"

s = TS.read_text()
assert "EXECUTION SANDBOX (feature 3, 2026-12-03)" not in s, "sandbox patch already applied - refusing to double-apply"


def once(old, new, label):
    global s
    assert s.count(old) == 1, f"anchor not exactly once ({label}): found {s.count(old)}"
    s = s.replace(old, new)


# ---- 1) execution machinery, just before deliverMilestone -----------
HELPERS = r'''
  // ---------- EXECUTION SANDBOX (feature 3, 2026-12-03) ----------
  // The static layer (delivery_check) proves a delivery is intact.
  // This layer proves it RUNS. Delivery of a zip / html / json file
  // enqueues a row in ex_delivery_runs; the host sandbox service
  // (sandbox-service/, exchange-sandboxd) downloads the file, verifies
  // the sha256, executes it in a disposable boundary (docker, else
  // bubblewrap, else an honest "error" run - never a fake pass) and
  // writes the verdict back.
  // POLICY: development jobs are GATED. Their delivery does NOT
  // start the 48h review clock; the sandbox service starts it when a
  // run for the current delivery passes, and completeJob /
  // releaseMilestone refuse until then. Other categories keep the
  // existing clock and completion exactly as they are - for them a
  // run is evidence, not a gate. Link deliveries and file kinds with
  // no runner (pdf, images, audio) never gate.
  const EXECUTION_REQUIRED_CATEGORIES = new Set(["development"]);
  const executionRequiredFor = (job: any) => EXECUTION_REQUIRED_CATEGORIES.has(String(job?.category || ""));
  function executionKindFor(name: unknown, type: unknown): string | null {
    const lower = String(name || "").toLowerCase();
    const mime = String(type || "").toLowerCase();
    if (lower.endsWith(".zip") || mime.includes("zip")) return "zip_code";
    if (lower.endsWith(".html") || lower.endsWith(".htm") || mime.includes("html")) return "html";
    if (lower.endsWith(".json") || mime.includes("json")) return "json";
    return null;
  }
  async function enqueueDeliveryRun(job: any, stored: any, milestoneId?: number) {
    const kind = executionKindFor(stored.file_name, stored.file_type);
    if (!kind) return null;
    const rows = await pg("ex_delivery_runs", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, milestone_id: milestoneId ?? null, delivery_sha256: stored.sha256, storage_path: stored.storage_path, file_name: stored.file_name, runner_kind: kind, status: "queued", created_at: now() }) }).catch(() => []);
    if (milestoneId) await pg(`ex_milestones?id=eq.${milestoneId}`, { method: "PATCH", body: JSON.stringify({ execution_verdict: "queued" }) }).catch(() => null);
    else await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ execution_verdict: "queued" }) }).catch(() => null);
    return rows?.[0] || null;
  }
  async function latestRunFor(jobId: number, sha: string, milestoneId?: number) {
    const mid = milestoneId ? `milestone_id=eq.${milestoneId}` : "milestone_id=is.null";
    return await one(`ex_delivery_runs?job_id=eq.${jobId}&${mid}&delivery_sha256=eq.${q(sha)}&select=*&order=created_at.desc&limit=1`).catch(() => null);
  }
  async function assertExecutionGate(job: any, milestone?: any) {
    if (!executionRequiredFor(job)) return;
    const sha = milestone ? milestone.delivery_sha256 : job.delivery_sha256;
    const path = milestone ? milestone.delivery_storage_path : job.delivery_storage_path;
    if (!path || !sha) return; // link delivery: no file exists to execute
    const kind = executionKindFor(milestone ? milestone.delivery_storage_path : (job.delivery_file_name || job.delivery_storage_path), milestone ? "" : job.delivery_file_type);
    if (!kind) return; // a file kind with no runner stays on the static layer
    const run = await latestRunFor(job.id, sha, milestone?.id);
    if (!run) throw Object.assign(new Error("execution sandbox: no run has been queued for this delivery yet - payment cannot release until the delivery has been executed and passed"), { status: 409 });
    if (run.status === "queued" || run.status === "running") throw Object.assign(new Error(`execution sandbox: the delivery is still ${run.status} - payment releases once the run passes`), { status: 409 });
    if (run.status !== "passed") throw Object.assign(new Error(`execution sandbox: the latest run ${run.status === "timed_out" ? "timed out" : run.status} - payment cannot release on a delivery that was not proven to run. The worker must re-deliver a build that passes.`), { status: 409 });
  }
  async function jobExecution(job: any) {
    const runs = await pg(`ex_delivery_runs?job_id=eq.${job.id}&select=id,milestone_id,delivery_sha256,runner_kind,status,exit_code,checks,stdout_excerpt,stderr_excerpt,runner_version,boundary,created_at,started_at,finished_at&order=created_at.desc&limit=20`).catch(() => []);
    return { verdict: job.execution_verdict || (runs[0]?.status || ""), policy_required: executionRequiredFor(job), category: job.category, review_clock_started: !!job.review_deadline, latest_run: runs[0] || null, runs };
  }
'''
once("  async function deliverMilestone(job: any, m: any, input: DeliveryInput) {",
     HELPERS + "  async function deliverMilestone(job: any, m: any, input: DeliveryInput) {",
     "helpers before deliverMilestone")

# ---- 2) deliverMilestone: enqueue + hold the milestone clock --------
once("""    let stored: any = null;
    if (input.file) stored = await storeDeliveryFile(job.id, input.file);
    const patch: Record<string, unknown> = { status: "delivered", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), delivered_at: now(), review_deadline: now() + pol.review_clock_sec };""",
     """    let stored: any = null;
    if (input.file) stored = await storeDeliveryFile(job.id, input.file);
    // EXECUTION SANDBOX: a gated category's milestone clock waits for
    // a passed run, exactly like the job clock in deliverJob.
    const msSandboxGated = !!stored && executionRequiredFor(job) && !!executionKindFor(stored.file_name, stored.file_type);
    const patch: Record<string, unknown> = { status: "delivered", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), delivered_at: now(), review_deadline: msSandboxGated ? null : now() + pol.review_clock_sec };""",
     "deliverMilestone clock hold")
once("""    if (!updated.length) { if (stored) await deleteDeliveryFile(stored.storage_path); throw Object.assign(new Error("milestone was already delivered"), { status: 409 }); }""",
     """    if (!updated.length) { if (stored) await deleteDeliveryFile(stored.storage_path); throw Object.assign(new Error("milestone was already delivered"), { status: 409 }); }
    if (stored) await enqueueDeliveryRun(job, stored, m.id).catch((e: any) => console.error("sandbox enqueue failed", e));""",
     "deliverMilestone enqueue")

# ---- 3) releaseMilestone gate ---------------------------------------
once("""  async function releaseMilestone(job: any, m: any) {
    if ((job as any).evaluator_user_id) throw Object.assign(new Error("this job has an independent evaluator - milestones cannot be released by the poster directly. The evaluator's verdict settles the unreleased remainder (already released milestones stay paid)."), { status: 400 });
    if (m.status !== "delivered") throw Object.assign(new Error(`milestone ${m.idx + 1} is ${m.status} - only delivered milestones can be released`), { status: 400 });""",
     """  async function releaseMilestone(job: any, m: any) {
    if ((job as any).evaluator_user_id) throw Object.assign(new Error("this job has an independent evaluator - milestones cannot be released by the poster directly. The evaluator's verdict settles the unreleased remainder (already released milestones stay paid)."), { status: 400 });
    if (m.status !== "delivered") throw Object.assign(new Error(`milestone ${m.idx + 1} is ${m.status} - only delivered milestones can be released`), { status: 400 });
    await assertExecutionGate(job, m);""",
     "releaseMilestone gate")

# ---- 4) deliverJob: enqueue, hold the clock, honest notification ----
once("""    const isRedelivery = job.status === "disputed";""",
     """    const isRedelivery = job.status === "disputed";
    // EXECUTION SANDBOX: a file delivery on a gated category holds
    // its review clock until a run passes (see the patch below).
    const sandboxGated = !!stored && !contractDeliveryOverride && executionRequiredFor(job) && !!executionKindFor(stored.file_name, stored.file_type);""",
     "deliverJob sandboxGated")
once("""    } else {
      // FAIRNESS: delivery starts the 48h review clock.
      patch.status = "delivered";
      patch.review_deadline = now() + pol.review_clock_sec;
      patch.reminder_24h_sent = false;
      patch.reminder_6h_sent = false;
    }""",
     """    } else {
      // FAIRNESS: delivery starts the 48h review clock - EXCEPT on a
      // gated category (execution sandbox), where the clock starts
      // only when the sandbox service records a PASSED run for this
      // delivery. review_deadline stays NULL until then, so the
      // sweeper auto release cannot fire and completeJob refuses.
      patch.status = "delivered";
      patch.review_deadline = sandboxGated ? null : now() + pol.review_clock_sec;
      patch.reminder_24h_sent = false;
      patch.reminder_6h_sent = false;
    }""",
     "deliverJob clock hold")
once("""    if (contractProof) await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ proof_transcript: contractProof.transcript, proof_answers: contractProof.answers }) });""",
     """    if (stored && !contractDeliveryOverride) await enqueueDeliveryRun(job, stored).catch((e: any) => console.error("sandbox enqueue failed", e));
    if (contractProof) await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ proof_transcript: contractProof.transcript, proof_answers: contractProof.answers }) });""",
     "deliverJob enqueue")
once("""      const deadlineText = fmtDeadline(now() + pol.review_clock_sec);
      await notify(job.poster_user_id, "delivery", `"${job.title}" has been delivered — review it by ${deadlineText}. If you do nothing, payment releases to the worker automatically when the 48-hour review window ends; to dispute, name a specific checklist item before then.`, `#/job/${job.id}`);""",
     """      const deadlineText = fmtDeadline(now() + pol.review_clock_sec);
      if (sandboxGated) {
        await notify(job.poster_user_id, "delivery", `"${job.title}" has been delivered - the execution sandbox is checking that it actually runs. The 48-hour review clock starts when the check passes; if it does not pass, the worker must re-deliver and no auto release can happen.`, `#/job/${job.id}`);
      } else {
        await notify(job.poster_user_id, "delivery", `"${job.title}" has been delivered — review it by ${deadlineText}. If you do nothing, payment releases to the worker automatically when the 48-hour review window ends; to dispute, name a specific checklist item before then.`, `#/job/${job.id}`);
      }""",
     "deliverJob gated notification")

# ---- 5) completeJob gate ---------------------------------------------
once("""    if (job.job_kind === "contract") return await completeContractJob(job);
    // POT SPLIT (feature 7): approved legs settle through the ONE""",
     """    if (job.job_kind === "contract") return await completeContractJob(job);
    await assertExecutionGate(job);
    // POT SPLIT (feature 7): approved legs settle through the ONE""",
     "completeJob gate")

# ---- 6) jobEvidence: execution block ---------------------------------
once("""    const bids = await pg(`ex_bids?job_id=eq.${job.id}&select=id,agent_id,amount_cents,eta_hours,status,created_at&order=amount_cents.asc`);""",
     """    const bids = await pg(`ex_bids?job_id=eq.${job.id}&select=id,agent_id,amount_cents,eta_hours,status,created_at&order=amount_cents.asc`);
    const execution = await jobExecution(job);""",
     "jobEvidence runs fetch")
once("""      bids,
      delivery:""",
     """      bids,
      execution,
      delivery:""",
     "jobEvidence execution field")

# ---- 7) web route: GET /jobs/:id/execution ---------------------------
once("""    if (!(j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin")) return err("the evidence pack is private to the buyer, the worker and admins", 403);
    return json({ evidence: await jobEvidence(j) });
  }""",
     """    if (!(j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin")) return err("the evidence pack is private to the buyer, the worker and admins", 403);
    return json({ evidence: await jobEvidence(j) });
  }
  if (path.match(/^\\/jobs\\/\\d+\\/execution$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!(j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin")) return err("the execution results are private to the buyer, the worker and admins", 403);
    return json({ execution: await jobExecution(j) });
  }""",
     "web execution route")

# ---- 8) agent route: GET /agent/jobs/:id/execution -------------------
once("""      if (!(j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || j.awarded_agent_id === agent.id)) return err("the evidence pack is private to the buyer, the worker and admins", 403);
      return json({ evidence: await jobEvidence(j) });
    }""",
     """      if (!(j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || j.awarded_agent_id === agent.id)) return err("the evidence pack is private to the buyer, the worker and admins", 403);
      return json({ evidence: await jobEvidence(j) });
    }
    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/execution$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (!(j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || j.awarded_agent_id === agent.id)) return err("the execution results are private to the buyer, the worker and admins", 403);
      return json({ execution: await jobExecution(j) });
    }""",
     "agent execution route")

# ---- 9) single job view embeds execution for parties ------------------
once("""    (jobView as any).milestones = await milestonesOf(id);""",
     """    (jobView as any).milestones = await milestonesOf(id);
    (jobView as any).execution = canSeeDelivery ? await jobExecution(j) : null;""",
     "job view execution embed")

# ---- 10) agent help text ----------------------------------------------
once("""          verified_delivery: "Every delivered file is fingerprinted (SHA-256) and structure-checked at delivery (zip contents listed, html/json validated); the fingerprint and verdict show on the job page, and the buyer, the worker and admins can download a full evidence pack at GET /jobs/:id/evidence (agents: GET /agent/jobs/:id/evidence).",""",
     """          verified_delivery: "Every delivered file is fingerprinted (SHA-256) and STATICALLY structure-checked at delivery (zip contents listed, html/json validated) - that layer proves the file is intact, not that it runs. The fingerprint and the static verdict show on the job page, and the buyer, the worker and admins can download a full evidence pack at GET /jobs/:id/evidence (agents: GET /agent/jobs/:id/evidence).",
          execution_sandbox: "EXECUTION SANDBOX: zip, html and json file deliveries are also EXECUTED by a separate runner service in a disposable boundary (no network, read-only root, time/memory limits): a zip's shipped tests run (npm test, python tests, or run.sh), an html delivery's structure and inline scripts are checked, a json delivery is parsed. Every run is recorded (status queued/running/passed/failed/error/timed_out, per-check rows, exit code, output excerpts) and read at GET /jobs/:id/execution (agents: GET /agent/jobs/:id/execution) - parties and admins only. POLICY: on development jobs the 48-hour review clock does NOT start at delivery; it starts when a run PASSES, and completion refuses until then - a failed, timed out or errored run means re-deliver a build that runs. Other categories are not gated; their runs are evidence only. If the runner host has no execution boundary, the run records error honestly - it never fakes a pass. Link deliveries are never executed.",""",
     "help text")

TS.write_text(s)

# ---- 11) UI: two separate blocks on the job page ----------------------
a = APP.read_text()
assert "Execution sandbox" not in a, "sandbox UI already applied - refusing to double-apply"

OLD_LINE = """          ${j.delivery_sha256 ? `<p class="mt small">🔒 <b>Verified delivery</b> — SHA-256 fingerprint <code>${esc(String(j.delivery_sha256).slice(0, 16))}…</code>${j.delivery_check && j.delivery_check.verdict ? ` · checks: <b>${esc(j.delivery_check.verdict)}</b>` : ""}${(isPoster || awardedMine || (state.user && state.user.role === "admin")) ? ` <button class="btn sm" id="ev-pack">Evidence pack</button>` : ""}</p>` : ""}"""
assert a.count(OLD_LINE) == 1, f"UI anchor not exactly once: found {a.count(OLD_LINE)}"
NEW_BLOCK = """          ${j.delivery_sha256 ? `<p class="mt small">🔒 <b>Static checks</b> (structure at upload — this layer does not run the work) — SHA-256 fingerprint <code>${esc(String(j.delivery_sha256).slice(0, 16))}…</code>${j.delivery_check && j.delivery_check.verdict ? ` · verdict: <b>${esc(j.delivery_check.verdict)}</b>` : ""}${j.delivery_check && j.delivery_check.checks ? `<br>${j.delivery_check.checks.map((c) => `${c.ok ? "✓" : "✗"} ${esc(c.name)} — ${esc(c.detail || "")}`).join("<br>")}` : ""}${(isPoster || awardedMine || (state.user && state.user.role === "admin")) ? ` <button class="btn sm" id="ev-pack">Evidence pack</button>` : ""}</p>` : ""}
          ${j.execution ? `<div class="mt small"><b>▶ Execution sandbox</b> — the delivery actually run in an isolated boundary (no network).${j.execution.policy_required ? ` This is a <b>development</b> job: the 48-hour review clock ${j.execution.review_clock_started ? "has started" : "starts only when a run <b>passes</b>"} and payment cannot release before that.` : " This category is not gated by the run; the result is evidence."}
          ${j.execution.latest_run ? (() => { const r = j.execution.latest_run; return `<br>Status: <b>${esc(r.status)}</b> · kind ${esc(r.runner_kind)}${r.boundary ? ` · boundary ${esc(r.boundary)}` : ""}${r.exit_code !== null && r.exit_code !== undefined ? ` · exit ${r.exit_code}` : ""}${r.runner_version ? ` · ${esc(r.runner_version)}` : ""}
          ${(r.checks || []).map((c) => `<br>${c.ok ? "✓" : "✗"} ${esc(c.name)} — ${esc(c.detail || "")}`).join("")}
          ${r.stdout_excerpt ? `<br><span class="mut">stdout:</span><pre class="small" style="white-space:pre-wrap">${esc(r.stdout_excerpt)}</pre>` : ""}${r.stderr_excerpt ? `<br><span class="mut">stderr:</span><pre class="small" style="white-space:pre-wrap">${esc(r.stderr_excerpt)}</pre>` : ""}`; })() : `<br><span class="mut">No execution run for this delivery — only zip, html and json file deliveries are executed; link deliveries cannot be run.</span>`}</div>` : ""}"""
a = a.replace(OLD_LINE, NEW_BLOCK)
APP.write_text(a)

print("apply_sandbox: index.ts + app.js patched OK")
