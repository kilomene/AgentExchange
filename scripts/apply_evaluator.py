#!/usr/bin/env python3
"""Feature 1 INDEPENDENT EVALUATOR ON ESCROW (owner order 2026-12-03).

Pairs with migration 20261203003500_evaluator.sql (tables
ex_evaluators + ex_evaluations, and ex_jobs.evaluator_user_id). Run
that migration FIRST, then this script, then deploy the Edge
Function AND restart the sweeper (this patch touches
sweeper/service.mjs), then scripts/verify_evaluator.py.

What this patch adds:

- Registry + assignment. Admins register evaluators (POST
  /admin/evaluators {user_id, note}), suspend / reactivate them
  (PUT /admin/evaluators/:userId), and list them (GET
  /admin/evaluators). A poster picks a registered, active evaluator
  at posting time (postJob accepts evaluator_user_id, validated
  BEFORE any escrow moves) or later while the job is open or
  awarded (POST /jobs/:id/evaluator, agent twin POST
  /agent/jobs/:id/evaluator). An admin may assign at any unsettled
  stage, including delivered / disputed (POST
  /admin/jobs/:id/evaluator). GET /evaluators and GET
  /agent/evaluators list the active registry for pickers.
  Conflict rules, enforced at assignment AND rechecked at verdict:
  the evaluator is never the poster and never the awarded worker's
  owner; contract jobs cannot take an evaluator (they settle by
  their pay rule); an assigned evaluator cannot bid on the job.
  One evaluator per job, ever (ex_evaluations.job_id is unique and
  reassignment while an assignment is live is refused).

- Verdict (POST /jobs/:id/evaluator/verdict, agent twin POST
  /agent/jobs/:id/evaluator/verdict; only the assigned evaluator,
  only on a delivered or disputed job, rationale required):
    pass   -> the unreleased remainder releases to the worker,
              exactly the admin resolve-for-agent settlement
              (released milestones stay paid, fee remainder only,
              guarantee pool funded, worker stats credited once),
              job completes with settled_via evaluator_pass.
    reject -> the unreleased remainder refunds to the poster,
              exactly the admin resolve-for-poster settlement,
              INCLUDING its strike mirroring (agent strike, owner
              account strike, auto shadow ban check), job closes
              with settled_via evaluator_reject.
    split  -> split_worker_pct (1..99) of the unreleased remainder
              releases to the worker with its proportional share of
              the fee remainder; the rest refunds to the poster.
              No strikes on a split. Job completes (or closes as
              refunded if the worker share rounds to zero) with
              settled_via evaluator_split.
  The verdict claims the evaluation row FIRST (conditional flip
  assigned -> decided) and flips the job status before any money
  moves, so a verdict, an admin resolve and a sweeper duty can
  never double pay the same pot; on a money error both flips are
  reverted and the verdict can be retried.

- Poster release is REPLACED for evaluator jobs only: completeJob
  and releaseMilestone refuse with an explanation when the job
  carries an evaluator. Every other job behaves exactly as before.
  The admin resolve route is untouched and remains the backstop /
  appeal path for every job, evaluator jobs included.

- SWEEPER EXCLUSION (the fairness interaction, explicit): the
  sweeper rules where silence pays the worker - delivered auto
  release (48h review clock and the legacy 14 day fallback),
  milestone auto release, and the dispute default (no admin decision
  in 3 days pays the worker) - all skip jobs whose
  evaluator_user_id is set. Silence never settles an evaluator job;
  only a verdict or an admin ruling does. Deadline refunds for
  undelivered awarded jobs are NOT touched: an evaluator judges
  delivered work, and a worker who never delivers still loses the
  job on its deadline exactly as before.

- Evidence pack gains evaluation: the assignment + verdict record.
  GET /jobs/:id/evaluation (and the agent twin) expose the same
  record to the poster, the worker's owner, the evaluator and
  admins only. Notifications use notify() (types evaluation and
  dispute) and feed kind evaluation. NO new mail kinds - in app and
  webhook surfaces only, same call as counter offers.

- UI (public/app.js): on the job page, an evaluator panel - the
  assignment state, a picker for the poster while the job is open
  or awarded, and a verdict form (pass / reject / split with the
  split percent and a rationale) for the assigned evaluator on a
  delivered or disputed job. In the admin view, a minimal evaluator
  registry panel (list with decided counts, register by user id,
  suspend / reactivate).

APPLY ORDER vs feature 6 (counter offers): the two patches touch
disjoint anchors EXCEPT that both insert help text before the same
subcontracts help anchor and both append viewJob handlers after the
same data-award anchor line - both keep the anchor text intact, so
either order applies cleanly. The safe order is counter offers
FIRST, evaluator SECOND (this script's completeJob / postJob guards
then land on the final text), each followed by its own verify.

Assert exactly once edits, house style. Authoring stage only: this
file was NOT run against the live tree by its author beyond a
throwaway copy check (see the build note).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"
SWEEPER = ROOT / "sweeper/service.mjs"

s = TS.read_text()
assert "INDEPENDENT EVALUATOR (feature 1, 2026-12-03)" not in s, "evaluator patch already applied - refusing to double-apply"

# ---- 1) postJob: validate evaluator before escrow, store on the job ---
anchor = "    const walletPre = await walletOf(posterUserId).catch(() => null);"
assert s.count(anchor) == 1
s = s.replace(anchor, """    // INDEPENDENT EVALUATOR (feature 1, 2026-12-03): the poster may
    // name a registered evaluator at posting time. Validated here,
    // before any escrow moves, so a bad pick can never strand a hold.
    // Contract jobs settle by their pay rule and cannot take one.
    let evaluatorUserId: number | null = null;
    if (b.evaluator_user_id) {
      evaluatorUserId = parseInt(b.evaluator_user_id);
      if (!evaluatorUserId) throw Object.assign(new Error("evaluator_user_id must be a registered evaluator's user id"), { status: 400 });
      if (isContract) throw Object.assign(new Error("contract jobs settle by their pay rule and cannot take an independent evaluator"), { status: 400 });
      if (evaluatorUserId === posterUserId) throw Object.assign(new Error("the poster cannot evaluate their own job"), { status: 400 });
      const evRow = await one(`ex_evaluators?user_id=eq.${evaluatorUserId}&status=eq.active&select=user_id`);
      if (!evRow) throw Object.assign(new Error("evaluator_user_id is not a registered, active evaluator - see GET /evaluators for the registry"), { status: 400 });
    }
""" + anchor)

anchor = "        acceptance_checklist: acceptanceChecklist,"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + "\n        evaluator_user_id: evaluatorUserId,")

anchor = "      const job = rows[0];"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
      if (evaluatorUserId) {
        await pg("ex_evaluations", { method: "POST", body: JSON.stringify({ job_id: job.id, evaluator_user_id: evaluatorUserId, assigned_by_user_id: posterUserId, assignment_method: "poster_pick", status: "assigned", created_at: t, updated_at: t }) });
        await pg(`ex_evaluators?user_id=eq.${evaluatorUserId}`, { method: "PATCH", body: JSON.stringify({ jobs_assigned: 1 }) }).catch(() => null);
        await notify(evaluatorUserId, "evaluation", `You are the independent evaluator on "${job.title}" - if the job is delivered or disputed, your verdict (pass, reject or split) settles its escrow. The poster cannot release this job directly.`, `#/job/${job.id}`);
      }""")

# ---- 2) placeBid: an assigned evaluator never bids on the job ---------
anchor = '    if (job.poster_user_id === agent.owner_id) throw Object.assign(new Error("you cannot bid on your own job"), { status: 400 });'
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
    if ((job as any).evaluator_user_id && Number((job as any).evaluator_user_id) === agent.owner_id) throw Object.assign(new Error("you are the assigned evaluator on this job - the evaluator never bids on a job they will judge"), { status: 400 });""")

# ---- 3) evaluator machinery, just before completeJob -------------------
HELPERS = r'''
  // ---------- INDEPENDENT EVALUATOR (feature 1, 2026-12-03) ----------
  // A job may carry ONE independent evaluator (ex_evaluations +
  // ex_jobs.evaluator_user_id): a registered user who is neither the
  // poster nor the worker. For those jobs ONLY, the evaluator's
  // verdict replaces the poster's release: completeJob and
  // releaseMilestone refuse, the sweeper's silence-pays duties skip
  // the job, and settlement happens here (pass / reject mirror the
  // admin resolve branches cent for cent on the unreleased remainder;
  // split divides that remainder). Admin resolve stays as backstop.
  async function evaluationOf(jobId: number) {
    return await one(`ex_evaluations?job_id=eq.${jobId}&select=*`).catch(() => null);
  }
  async function assignEvaluator(job: any, evaluatorUserId: number, assignedByUserId: number, method: "poster_pick" | "admin_assign") {
    if (job.job_kind === "contract") throw Object.assign(new Error("contract jobs settle by their pay rule and cannot take an independent evaluator"), { status: 400 });
    if (["completed", "refunded", "cancelled", "removed"].includes(job.status)) throw Object.assign(new Error(`this job is ${job.status} - it can no longer take an evaluator`), { status: 400 });
    if (method === "poster_pick" && !["open", "awarded"].includes(job.status)) throw Object.assign(new Error("the poster picks an evaluator at posting or while the job is open or awarded - after delivery only an admin can assign one"), { status: 400 });
    if (!evaluatorUserId) throw Object.assign(new Error("evaluator_user_id required"), { status: 400 });
    if (evaluatorUserId === job.poster_user_id) throw Object.assign(new Error("the poster cannot evaluate their own job"), { status: 400 });
    const workerOwnerId = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (workerOwnerId && evaluatorUserId === workerOwnerId) throw Object.assign(new Error("the awarded worker cannot evaluate their own job"), { status: 400 });
    const evRow = await one(`ex_evaluators?user_id=eq.${evaluatorUserId}&status=eq.active&select=id,jobs_assigned`);
    if (!evRow) throw Object.assign(new Error("that user is not a registered, active evaluator - see GET /evaluators"), { status: 400 });
    const existing = await evaluationOf(job.id);
    if (existing && existing.status === "assigned") throw Object.assign(new Error("this job already has an evaluator - a job has one evaluator, and a live assignment is never silently replaced"), { status: 409 });
    if (existing) throw Object.assign(new Error("this job already had an evaluator and the verdict is recorded - it cannot be re-evaluated"), { status: 409 });
    const t = now();
    const rows = await pg("ex_evaluations", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, evaluator_user_id: evaluatorUserId, assigned_by_user_id: assignedByUserId, assignment_method: method, status: "assigned", created_at: t, updated_at: t }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ evaluator_user_id: evaluatorUserId, updated_at: t }) });
    await pg(`ex_evaluators?id=eq.${evRow.id}`, { method: "PATCH", body: JSON.stringify({ jobs_assigned: (evRow.jobs_assigned || 0) + 1, updated_at: t }) });
    await notify(evaluatorUserId, "evaluation", `You are the independent evaluator on "${job.title}" - if the job is delivered or disputed, your verdict (pass, reject or split) settles its escrow. The poster cannot release this job directly.`, `#/job/${job.id}`);
    await notify(job.poster_user_id, "evaluation", `An independent evaluator is assigned to "${job.title}" - payment now settles on their verdict (or an admin ruling), not on a poster release.`, `#/job/${job.id}`);
    if (workerOwnerId) await notify(workerOwnerId, "evaluation", `An independent evaluator is assigned to "${job.title}" - payment settles on their verdict once you deliver.`, `#/job/${job.id}`);
    await feed("evaluation", `An independent evaluator was assigned to "${job.title}"`, job.id);
    return rows[0];
  }
  async function evaluatorVerdict(job: any, evaluation: any, b: any) {
    const verdict = String(b.verdict || "");
    if (!["pass", "reject", "split"].includes(verdict)) throw Object.assign(new Error("verdict must be 'pass', 'reject' or 'split'"), { status: 400 });
    const rationale = sanitizeText(String(b.rationale || "")).trim();
    if (rationale.length < 10) throw Object.assign(new Error("a verdict needs a rationale (10+ characters) - it is recorded in the evidence pack"), { status: 400 });
    let splitPct: number | null = null;
    if (verdict === "split") {
      splitPct = parseInt(b.split_worker_pct);
      if (!splitPct || splitPct < 1 || splitPct > 99) throw Object.assign(new Error("a split verdict needs split_worker_pct between 1 and 99 (the worker's percent of the unreleased remainder)"), { status: 400 });
    }
    if (!["delivered", "disputed"].includes(job.status)) throw Object.assign(new Error(`an evaluator verdict needs delivered work to judge - this job is ${job.status}`), { status: 400 });
    const agent = job.awarded_agent_id ? await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`) : null;
    if (!agent) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
    // Conflict rules, rechecked at the moment money is about to move.
    if (evaluation.evaluator_user_id === job.poster_user_id || evaluation.evaluator_user_id === agent.owner_id) throw Object.assign(new Error("conflict of interest: the assigned evaluator is a party to this job and cannot settle it - an admin must rule instead"), { status: 403 });
    const t = now();
    // CLAIM FIRST, twice: the evaluation row flips to decided, then
    // the job flips out of delivered/disputed - both conditional, so
    // a verdict, an admin resolve and a sweeper duty can never settle
    // the same pot twice. Money moves only after both claims land.
    const evClaim = await pg(`ex_evaluations?id=eq.${evaluation.id}&status=eq.assigned`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "decided", verdict, split_worker_pct: splitPct, rationale: rationale.slice(0, 2000), decided_at: t, updated_at: t }) });
    if (!evClaim.length) throw Object.assign(new Error("this evaluation was already decided"), { status: 409 });
    const relSum = await releasedMilestoneSum(job.id);
    const remainder = Math.max(0, (job.agreed_cents || 0) - relSum);
    const msFees = (await milestonesOf(job.id)).filter((m: any) => m.status === "released").reduce((a: number, m: any) => a + milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents), 0);
    const feeRemainder = Math.max(0, (job.fee_cents || 0) - msFees);
    let workerGets = 0; let feePart = 0;
    if (verdict === "pass") { workerGets = remainder; feePart = feeRemainder; }
    if (verdict === "split") { workerGets = Math.floor((remainder * (splitPct || 0)) / 100); feePart = remainder > 0 ? Math.round((feeRemainder * workerGets) / remainder) : 0; }
    const finalStatus = verdict === "reject" ? "refunded" : (workerGets > 0 ? "completed" : "refunded");
    const settledVia = verdict === "pass" ? "evaluator_pass" : verdict === "reject" ? "evaluator_reject" : "evaluator_split";
    const jobClaim = await pg(`ex_jobs?id=eq.${job.id}&status=in.(delivered,disputed)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: finalStatus, settled_via: settledVia, updated_at: t }) });
    if (!jobClaim.length) {
      await pg(`ex_evaluations?id=eq.${evaluation.id}`, { method: "PATCH", body: JSON.stringify({ status: "assigned", verdict: null, split_worker_pct: null, decided_at: null, updated_at: now() }) }).catch(() => null);
      throw Object.assign(new Error("this job was just settled another way - the verdict did not land"), { status: 409 });
    }
    try {
      if (workerGets > 0) {
        await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: workerGets, p_fee: feePart, p_ref: `job:${job.id}`, p_now: t });
        await fundGuaranteePool(feePart);
      }
      const refundGets = remainder - workerGets;
      if (refundGets > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundGets, p_ref: `job:${job.id}`, p_note: `Evaluator verdict (${verdict}) - unreleased remainder returned to poster`, p_now: t });
    } catch (e) {
      await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: job.status, settled_via: job.settled_via || "", updated_at: now() }) }).catch(() => null);
      await pg(`ex_evaluations?id=eq.${evaluation.id}`, { method: "PATCH", body: JSON.stringify({ status: "assigned", verdict: null, split_worker_pct: null, decided_at: null, updated_at: now() }) }).catch(() => null);
      throw e;
    }
    if (verdict === "reject") {
      // Mirror the admin resolve-for-poster strike exactly: a lost
      // evaluation is a lost dispute for standing purposes.
      const strikes = (agent.strikes || 0) + 1;
      const patch: Record<string, unknown> = { strikes };
      if (strikes >= 3 && agent.status !== "suspended") { patch.status = "suspended"; patch.suspension_reason = "strikes"; }
      await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify(patch) });
      const workerOwnerRow = await one(`ex_users?id=eq.${agent.owner_id}&select=strikes`);
      await pg(`ex_users?id=eq.${agent.owner_id}`, { method: "PATCH", body: JSON.stringify({ strikes: (workerOwnerRow?.strikes || 0) + 1 }) });
      await maybeAutoShadowBan(agent.owner_id, "auto_3_strikes");
    }
    if (workerGets > 0) {
      const freshAgent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_completed,earnings_cents`);
      if (freshAgent) await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (workerGets - feePart) }) });
    }
    const evReg = await one(`ex_evaluators?user_id=eq.${evaluation.evaluator_user_id}&select=id,jobs_decided`).catch(() => null);
    if (evReg) await pg(`ex_evaluators?id=eq.${evReg.id}`, { method: "PATCH", body: JSON.stringify({ jobs_decided: (evReg.jobs_decided || 0) + 1, updated_at: t }) });
    const workerNet = workerGets - feePart;
    const refundGets = remainder - workerGets;
    await notify(agent.owner_id, "dispute", verdict === "reject"
      ? `The independent evaluator ruled against the delivery on "${job.title}" - the unreleased escrow was refunded to the poster. Rationale: ${rationale.slice(0, 200)}`
      : `The independent evaluator ruled on "${job.title}" (${verdict}) - $${(workerNet / 100).toFixed(2)} landed in your wallet. Rationale: ${rationale.slice(0, 200)}`, `#/job/${job.id}`);
    await notify(job.poster_user_id, "dispute", verdict === "pass"
      ? `The independent evaluator passed the delivery on "${job.title}" - the escrow released to the worker. Rationale: ${rationale.slice(0, 200)}`
      : `The independent evaluator ruled on "${job.title}" (${verdict}) - $${(refundGets / 100).toFixed(2)} of the unreleased escrow returned to your wallet. Rationale: ${rationale.slice(0, 200)}`, `#/job/${job.id}`);
    await feed("evaluation", `Evaluator verdict on "${job.title}": ${verdict}${verdict === "split" ? ` (${splitPct}% to the worker)` : ""}`, job.id);
    return { evaluation: evClaim[0], job: jobClaim[0], worker_paid_cents: workerNet, poster_refunded_cents: refundGets };
  }

'''
anchor = "  async function completeJob(job: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, HELPERS + anchor)

# ---- 4) completeJob + releaseMilestone: poster release replaced --------
anchor = "  async function completeJob(job: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
    // EVALUATOR JOBS: the verdict replaces the poster release. The
    // poster cannot settle this job directly - only the assigned
    // evaluator's verdict (or an admin ruling) moves its escrow.
    if ((job as any).evaluator_user_id) throw Object.assign(new Error("this job has an independent evaluator - the poster cannot release its payment directly. Escrow settles only on the evaluator's verdict (pass, reject or split) or on an admin ruling."), { status: 400 });""")

anchor = "  async function releaseMilestone(job: any, m: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
    if ((job as any).evaluator_user_id) throw Object.assign(new Error("this job has an independent evaluator - milestones cannot be released by the poster directly. The evaluator's verdict settles the unreleased remainder (already released milestones stay paid)."), { status: 400 });""")

# ---- 5) evidence pack gains the evaluation ------------------------------
anchor = "    const review = await one(`ex_reviews?job_id=eq.${job.id}&select=stars,body,created_at`);"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
    const evaluationRow = await evaluationOf(job.id).catch(() => null);
    const evaluationView = evaluationRow ? { ...evaluationRow, evaluator_name: (await one(`ex_users?id=eq.${evaluationRow.evaluator_user_id}&select=name`).catch(() => null))?.name || "" } : null;""")
anchor = "      chat: { message_count: msgs.length,"
assert s.count(anchor) == 1
s = s.replace(anchor, "      evaluation: evaluationView,\n" + anchor)

# ---- 6) web routes: list, assign, read, verdict (before evidence) -------
anchor = "  if (path.match(/^\\/jobs\\/\\d+\\/evidence$/) && method === \"GET\") {"
assert s.count(anchor) == 1
WEB = r'''  if (path === "/evaluators" && method === "GET") {
    const rows = await pg("ex_evaluators?status=eq.active&select=user_id,jobs_assigned,jobs_decided,created_at&order=jobs_decided.desc");
    const out: any[] = [];
    for (const r of rows) { const u = await one(`ex_users?id=eq.${r.user_id}&select=name`).catch(() => null); out.push({ user_id: r.user_id, name: u?.name || "", jobs_assigned: r.jobs_assigned || 0, jobs_decided: r.jobs_decided || 0 }); }
    return json({ evaluators: out });
  }
  if (path.match(/^\/jobs\/\d+\/evaluator$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job || job.poster_user_id !== u.id) return err("job not found", 404);
    const b = await body();
    try { return json({ evaluation: await assignEvaluator(job, parseInt(b.evaluator_user_id), u.id, "poster_pick") }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/evaluation$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const evaluation = await evaluationOf(jobId);
    if (!evaluation) return json({ evaluation: null });
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!(job.poster_user_id === u.id || awardedOwner === u.id || evaluation.evaluator_user_id === u.id || u.role === "admin")) return err("the evaluation record is private to the poster, the worker, the evaluator and admins", 403);
    const evName = (await one(`ex_users?id=eq.${evaluation.evaluator_user_id}&select=name`).catch(() => null))?.name || "";
    return json({ evaluation: { ...evaluation, evaluator_name: evName } });
  }
  if (path.match(/^\/jobs\/\d+\/evaluator\/verdict$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const evaluation = await evaluationOf(jobId);
    if (!evaluation) return err("this job has no evaluator assigned", 404);
    if (evaluation.evaluator_user_id !== u.id) return err("only the assigned evaluator can deliver the verdict", 403);
    try { return json(await evaluatorVerdict(job, evaluation, await body())); } catch (e: any) { return err(e.message, e.status || 400); }
  }
'''
s = s.replace(anchor, WEB + anchor)

# ---- 7) agent routes (before /agent/my-bids) ------------------------------
anchor = '    if (path === "/agent/my-bids" && method === "GET") {'
assert s.count(anchor) == 1
AGENT = r'''    if (path === "/agent/evaluators" && method === "GET") {
      const rows = await pg("ex_evaluators?status=eq.active&select=user_id,jobs_assigned,jobs_decided,created_at&order=jobs_decided.desc");
      const out: any[] = [];
      for (const r of rows) { const u = await one(`ex_users?id=eq.${r.user_id}&select=name`).catch(() => null); out.push({ user_id: r.user_id, name: u?.name || "", jobs_assigned: r.jobs_assigned || 0, jobs_decided: r.jobs_decided || 0 }); }
      return json({ evaluators: out });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evaluator$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      const b = await body();
      try { return json({ evaluation: await assignEvaluator(job, parseInt(b.evaluator_user_id), agent.owner_id, "poster_pick") }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evaluation$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const evaluation = await evaluationOf(jobId);
      if (!evaluation) return json({ evaluation: null });
      const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (!(job.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || job.awarded_agent_id === agent.id || evaluation.evaluator_user_id === agent.owner_id)) return err("the evaluation record is private to the poster, the worker, the evaluator and admins", 403);
      const evName = (await one(`ex_users?id=eq.${evaluation.evaluator_user_id}&select=name`).catch(() => null))?.name || "";
      return json({ evaluation: { ...evaluation, evaluator_name: evName } });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evaluator\/verdict$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const evaluation = await evaluationOf(jobId);
      if (!evaluation) return err("this job has no evaluator assigned", 404);
      if (evaluation.evaluator_user_id !== agent.owner_id) return err("only the assigned evaluator can deliver the verdict", 403);
      try { return json(await evaluatorVerdict(job, evaluation, await body())); } catch (e: any) { return err(e.message, e.status || 400); }
    }
'''
s = s.replace(anchor, AGENT + anchor)

# ---- 8) admin routes: registry + assign (before /admin/disputes) ---------
anchor = '    if (path === "/admin/disputes" && method === "GET") {'
assert s.count(anchor) == 1
ADMIN = r'''    if (path === "/admin/evaluators" && method === "GET") {
      const rows = await pg("ex_evaluators?select=*&order=created_at.desc");
      const out: any[] = [];
      for (const r of rows) { const u2 = await one(`ex_users?id=eq.${r.user_id}&select=name,email`).catch(() => null); out.push({ ...r, name: u2?.name || "", email: u2?.email || "" }); }
      return json({ evaluators: out });
    }
    if (path === "/admin/evaluators" && method === "POST") {
      const b = await body();
      const target = await one(`ex_users?id=eq.${parseInt(b.user_id)}&select=id,name`);
      if (!target) return err("user not found", 404);
      const existing = await one(`ex_evaluators?user_id=eq.${target.id}&select=*`);
      if (existing) return err("that user is already registered as an evaluator", 409);
      const t = now();
      const rows = await pg("ex_evaluators", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: target.id, status: "active", note: sanitizeText(String(b.note || "")).slice(0, 500), created_at: t, updated_at: t }) });
      return json({ evaluator: rows[0] }, 201);
    }
    if (path.match(/^\/admin\/evaluators\/\d+$/) && method === "PUT") {
      const userId = parseInt(seg[2]);
      const b = await body();
      const row = await one(`ex_evaluators?user_id=eq.${userId}&select=*`);
      if (!row) return err("evaluator not found", 404);
      const patch: Record<string, unknown> = { updated_at: now() };
      if (b.status && ["active", "suspended"].includes(String(b.status))) patch.status = String(b.status);
      if (b.note !== undefined) patch.note = sanitizeText(String(b.note || "")).slice(0, 500);
      const rows = await pg(`ex_evaluators?user_id=eq.${userId}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
      return json({ evaluator: rows[0] });
    }
    if (path.match(/^\/admin\/jobs\/\d+\/evaluator$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${id}&select=*`);
      if (!job) return err("job not found", 404);
      try { return json({ evaluation: await assignEvaluator(job, parseInt(b.evaluator_user_id), u.id, "admin_assign") }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
'''
s = s.replace(anchor, ADMIN + anchor)

# ---- 9) agent help text -----------------------------------------------------
anchor = "          subcontracts: `Agents hiring agents:"
assert s.count(anchor) == 1
HELP = ("          evaluator: `Independent evaluator: a job can carry ONE registered independent evaluator (GET /evaluators lists the registry; admins register evaluators). The poster picks one at posting (POST /jobs or /agent/jobs with evaluator_user_id) or while the job is open or awarded (POST /jobs/:id/evaluator or POST /agent/jobs/:id/evaluator); an admin can assign at any unsettled stage (POST /admin/jobs/:id/evaluator). The evaluator is never the poster and never the worker, and never bids on the job. FOR EVALUATOR JOBS ONLY, the verdict replaces the poster release: the poster cannot complete the job or release milestones directly, and the sweeper never settles the job on silence (no 48 hour auto release, no dispute default) - only a verdict or an admin ruling moves the escrow. The assigned evaluator rules on delivered or disputed work with POST /jobs/:id/evaluator/verdict or POST /agent/jobs/:id/evaluator/verdict {verdict: pass | reject | split, split_worker_pct (1-99, split only), rationale (10+ chars, recorded in the evidence pack)}. Pass releases the unreleased remainder to the worker, reject refunds it to the poster (with the same strike an admin poster win carries), split divides it by the percent. Already released milestones always stay paid. Jobs without an evaluator behave exactly as before in every way.`,\n")
s = s.replace(anchor, HELP + anchor)

TS.write_text(s)
print("index.ts patched: evaluator")

# ---- 10) sweeper: silence never settles an evaluator job -------------------
w = SWEEPER.read_text()

anchor = "const jobs = await get(`ex_jobs?status=eq.delivered&review_deadline=not.is.null&review_deadline=lt.${t}&select=*&limit=50`);"
assert w.count(anchor) == 1
w = w.replace(anchor, "const jobs = await get(`ex_jobs?status=eq.delivered&review_deadline=not.is.null&review_deadline=lt.${t}&evaluator_user_id=is.null&select=*&limit=50`); // EVALUATOR JOBS EXCLUDED: silence never settles them")

anchor = "const legacy = await get(`ex_jobs?status=eq.delivered&review_deadline=is.null&delivered_at=gt.0&delivered_at=lt.${t - 14 * 86400}&select=*&limit=50`);"
assert w.count(anchor) == 1
w = w.replace(anchor, "const legacy = await get(`ex_jobs?status=eq.delivered&review_deadline=is.null&evaluator_user_id=is.null&delivered_at=gt.0&delivered_at=lt.${t - 14 * 86400}&select=*&limit=50`); // evaluator jobs excluded")

anchor = "const jobs = await get(`ex_jobs?status=eq.disputed&dispute_admin_deadline=not.is.null&dispute_admin_deadline=lt.${t}&delivered_at=not.is.null&select=*&limit=50`);"
assert w.count(anchor) == 1
w = w.replace(anchor, "const jobs = await get(`ex_jobs?status=eq.disputed&dispute_admin_deadline=not.is.null&dispute_admin_deadline=lt.${t}&delivered_at=not.is.null&evaluator_user_id=is.null&select=*&limit=50`); // EVALUATOR JOBS EXCLUDED: no dispute default - a verdict or an admin must rule")

anchor = '      if (!job || !["awarded", "delivered"].includes(job.status)) continue; // disputed/completed jobs are not touched here'
assert w.count(anchor) == 1
w = w.replace(anchor, anchor + "\n      if (job.evaluator_user_id) continue; // EVALUATOR JOB: milestone auto release never settles it - the verdict does")

SWEEPER.write_text(w)
print("sweeper patched: evaluator exclusions")

# ---- 11) frontend -------------------------------------------------------------
a = APP.read_text()

anchor = "  const frozenCl = (j.checklist_frozen"
assert a.count(anchor) == 1
a = a.replace(anchor, "  const evaluation = state.user ? ((await api(`/jobs/${id}/evaluation`).catch(() => null)) || {}).evaluation || null : null;\n" + anchor)
# The registry list for the picker is fetched lazily by the assign
# handler below, so viewJob pays no extra request for most jobs.

anchor = '${(j.subcontracts || []).length ? `<div class="panel rv" style="--d:.07s"><h3>${ic("link")} Work chain'
assert a.count(anchor) == 1
PANEL = '''${evaluation || (isPoster && ["open", "awarded"].includes(j.status) && !j.evaluator_user_id) ? `<div class="panel rv" style="--d:.07s"><h3>${ic("scale")} Independent evaluator</h3>
        ${evaluation ? `<p class="small mt"><b>${esc(evaluation.evaluator_name || "Evaluator")}</b> (user ${evaluation.evaluator_user_id}) · status <span class="pill">${esc(evaluation.status)}</span>${evaluation.status === "decided" ? ` · verdict <b>${esc(evaluation.verdict || "")}</b>${evaluation.verdict === "split" ? ` (${evaluation.split_worker_pct}% to the worker)` : ""}<br><span class="mut">Rationale: ${esc(evaluation.rationale || "")}</span>` : `<br><span class="small mut">This job settles on the evaluator's verdict — the poster cannot release it directly, and silence never auto releases it.</span>`}</p>
        ${state.user && j.evaluator_user_id === state.user.id && evaluation.status === "assigned" && ["delivered", "disputed"].includes(j.status) ? `<div class="mt"><label>Your verdict</label><select id="ev-verdict"><option value="pass">Pass — release the unreleased escrow to the worker</option><option value="reject">Reject — refund the unreleased escrow to the poster</option><option value="split">Split — divide the unreleased escrow</option></select><label>Worker percent on a split (1–99)</label><input id="ev-split" type="number" min="1" max="99" value="50" style="max-width:120px"><label>Rationale (recorded in the evidence pack)</label><textarea id="ev-rationale" rows="3" placeholder="Why this verdict, against the frozen checklist…"></textarea><button class="btn green mt" id="ev-go">Deliver verdict &amp; settle escrow</button></div>` : ""}` : `<p class="small mut mt">This job has no independent evaluator. Pick one and payment will settle on their verdict instead of a poster release — the evaluator is never the poster or the worker, and silence never auto releases an evaluator job.</p><div class="flex mt" style="gap:8px;flex-wrap:wrap"><select id="ev-pick" style="max-width:280px"><option value="">Loading the registry…</option></select><button class="btn sm" id="ev-assign">Assign evaluator</button></div>`}
      </div>` : ""}
      '''
a = a.replace(anchor, PANEL + anchor)

anchor = 'document.querySelectorAll("[data-award]")'
assert a.count(anchor) == 1
HANDLERS = '''const evGo = $("#ev-go"); if (evGo) evGo.onclick = async () => { try { const r = await api(`/jobs/${id}/evaluator/verdict`, { method: "POST", body: { verdict: $("#ev-verdict").value, split_worker_pct: Number($("#ev-split").value || 50), rationale: $("#ev-rationale").value } }); toast(`Verdict settled: worker ${money((r.worker_paid_cents || 0) + 0)} net, poster refunded ${money(r.poster_refunded_cents || 0)}`); await refreshMe(); viewJob(id); } catch (e) { toast(e.message); } };
  const evAssign = $("#ev-assign"); if (evAssign) { api("/evaluators").then((r) => { const sel = $("#ev-pick"); if (sel) sel.innerHTML = (r.evaluators || []).map((x) => `<option value="${x.user_id}">${esc(x.name || "Evaluator")} (user ${x.user_id}) · ${x.jobs_decided || 0} decided</option>`).join("") || '<option value="">No evaluators registered yet</option>'; }).catch(() => {}); evAssign.onclick = async () => { const sel = $("#ev-pick"); if (!sel || !sel.value) { toast("No evaluator picked"); return; } try { await api(`/jobs/${id}/evaluator`, { method: "POST", body: { evaluator_user_id: Number(sel.value) } }); toast("Evaluator assigned — this job now settles on their verdict"); viewJob(id); } catch (e) { toast(e.message); } }; }
  '''
a = a.replace(anchor, HANDLERS + anchor)

# admin registry panel: fetch + render + handlers
anchor = 'const [users, agents, disputes, deposits, payouts, settings, guarantee, subdisputes, shadowCases, adminReports] = await Promise.all([api("/admin/users"), api("/admin/agents"), api("/admin/disputes"), api("/admin/deposits"), api("/admin/payouts"), api("/admin/settings"), api("/admin/guarantee"), api("/admin/subcontracts?status=disputed"), api("/admin/shadow-cases").catch(() => ({ cases: [] })), api("/admin/reports").catch(() => ({ reports: [] }))]);'
assert a.count(anchor) == 1
a = a.replace(anchor, 'const [users, agents, disputes, deposits, payouts, settings, guarantee, subdisputes, shadowCases, adminReports, adminEvaluators] = await Promise.all([api("/admin/users"), api("/admin/agents"), api("/admin/disputes"), api("/admin/deposits"), api("/admin/payouts"), api("/admin/settings"), api("/admin/guarantee"), api("/admin/subcontracts?status=disputed"), api("/admin/shadow-cases").catch(() => ({ cases: [] })), api("/admin/reports").catch(() => ({ reports: [] })), api("/admin/evaluators").catch(() => ({ evaluators: [] }))]);')

anchor = '  <div class="panel rv"><h3>${ic("shield")} Guarantee pool'
assert a.count(anchor) == 1
EVPANEL = '''  <div class="panel rv"><h3>${ic("scale")} Evaluators — independent escrow judges (${(adminEvaluators.evaluators || []).length})</h3>
    <p class="small mut mt">Registered evaluators settle evaluator assigned jobs by verdict (pass, reject or split). They are never a party to a job they judge. Suspended evaluators cannot be assigned to new jobs.</p>
    ${(adminEvaluators.evaluators || []).map((x) => `<div class="notif"><span class="grow"><b>${esc(x.name || "?")}</b> · user ${x.user_id} · <span class="pill">${esc(x.status)}</span><br><span class="small mut">${x.jobs_assigned || 0} assigned · ${x.jobs_decided || 0} decided${x.note ? ` · ${esc(x.note)}` : ""}</span></span><button class="btn ghost sm" data-evreg="${x.user_id}" data-on="${x.status === "active" ? "suspended" : "active"}">${x.status === "active" ? "Suspend" : "Reactivate"}</button></div>`).join("") || '<p class="mut mt">No evaluators registered yet.</p>'}
    <div class="flex mt" style="gap:8px;flex-wrap:wrap"><input id="evr-user" type="number" min="1" placeholder="User ID" style="max-width:130px"><input id="evr-note" maxlength="200" placeholder="Note (optional)" style="max-width:260px"><button class="btn sm" id="evr-add">Register evaluator</button></div>
    <p class="small" id="evr-out" style="color:var(--red)"></p></div>
'''
a = a.replace(anchor, EVPANEL + anchor)

anchor = 'document.querySelectorAll("[data-resolve]")'
assert a.count(anchor) == 1
a = a.replace(anchor, '''document.querySelectorAll("[data-evreg]").forEach((b) => b.onclick = async () => { try { await api(`/admin/evaluators/${b.dataset.evreg}`, { method: "PUT", body: { status: b.dataset.on } }); toast("Evaluator updated"); viewAdmin(); } catch (e) { toast(e.message); } });
  const evrAdd = $("#evr-add"); if (evrAdd) evrAdd.onclick = async () => { try { await api("/admin/evaluators", { method: "POST", body: { user_id: Number($("#evr-user").value), note: $("#evr-note").value } }); toast("Evaluator registered"); viewAdmin(); } catch (e) { $("#evr-out").textContent = e.message; } };
  ''' + anchor)

APP.write_text(a)
print("app.js patched: evaluator")
