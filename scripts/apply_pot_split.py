#!/usr/bin/env python3
"""Feature 7, TRUE SPLITTING OF ONE JOB POT (owner order 2026-12-03).

Pairs with migration 20261203003600_pot_split.sql (ex_job_payees,
ex_bids.split_proposal, ex_release_escrow_split). APPLY ORDER: the
migration first (scripts/apply_sql.py), then this patch, then deploy
the Edge Function and the frontend, then restart the sweeper (it is a
host service, not an Edge Function), then
scripts/verify_pot_split.py.

What this patch adds:

- WINNER DECLARED SPLIT. A bid may carry split_payees
  [{agent_id, pct}] (placeBid validates the shape with
  cleanSplitShape and stores it on ex_bids.split_proposal; editing a
  bid edits the proposal). A claim carries its split in the claim
  body. awardJob validates the agents (exist, active, not the
  poster's own agent, winner leg present), refuses splits on contract
  jobs and on milestone jobs, prices every leg at award
  (round(agreed * pct / 100), last leg absorbs the remainder; fee
  shares round(fee * amount / agreed), last leg absorbs, so the legs
  sum to agreed_cents and to the ONE stored fee_cents exactly) and
  inserts the ex_job_payees rows.
- POSTER APPROVAL, two ways. A split supplied or confirmed in the
  award call itself (split_payees in the award body, or
  approve_split: true over the winning bid's proposal) lands
  APPROVED. A split that arrives only from the winner (bid proposal
  or claim) lands PENDING, and the poster approves or rejects it
  afterwards: POST /jobs/:id/split/approve and
  POST /agent/jobs/:id/split/approve with {decision: "approve"} or
  {decision: "reject"} (reject voids the legs; the job then settles
  to the single winner exactly as today). Settlement is fail closed
  while any leg is pending: completeJob throws 409, the admin resolve
  route returns 409, and both sweeper paths skip the job.
- ONE SETTLEMENT PATH. completeJob, the admin resolve for agent
  branch, the sweeper auto release and the sweeper dispute default
  all call the migration's ex_release_escrow_split when approved legs
  exist and the job has no released milestones: ONE held debit, ONE
  platform fee total (fundGuaranteePool is called once, on that
  total), one earning ledger row per leg. When no legs exist (or all
  are void) every path runs the existing single payee code unchanged.
  Per agent earnings_cents are credited per leg; jobs_completed
  increments only for the winning agent. Milestone release,
  contract settlement, deadline refunds and admin removals are
  untouched, except that a poster dispute win and an admin removal
  now void any unsettled legs so they can never settle afterwards.
- SUBCONTRACT GATE (the double hold fix, scoped). createSubcontract
  refuses on a job that has pending or approved payees: the brought
  in agents are paid as payees out of the one escrow, so no second
  escrow is held and no second fee is charged, and a winner with a
  zero balance can split (the money was never theirs to front).
  Subcontracts on jobs WITHOUT payees are deliberately unchanged:
  they keep their own second hold and second fee, exactly as before.
- SURFACES. Both job views (human and agent) return payees with
  agent names. The agent help payload gains a pot_split entry.
  public/app.js gains: a pot split input on the bid form and on the
  claim block (brought in agents as agentId:pct, the winner keeps
  the rest), a poster split input plus an approve proposal checkbox
  on the bids panel whose values ride the award call, a payee list
  panel on the job page (pct, gross, fee share, net, status), and
  poster approve / reject buttons while a split is pending.

Assert exactly once edits (one documented 2 hit replace for the two
award routes, which share one line and one body shape), house style
of apply_reputation_receipts.py / apply_job_alerts.py. Authoring
stage only: this file was never run against the live tree by its
author; run it once, after the migration.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDX = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"
SWEEPER = ROOT / "sweeper/service.mjs"


def find(lines, substr):
    hits = [i for i in range(len(lines)) if substr in lines[i]]
    assert len(hits) == 1, f"anchor {substr!r}: {len(hits)} hits"
    return hits[0]


def insert_after(lines, idx, block):
    return lines[: idx + 1] + block.strip("\n").split("\n") + lines[idx + 1:]


def insert_before(lines, idx, block):
    return lines[:idx] + block.strip("\n").split("\n") + lines[idx:]


def replace_line(lines, idx, block):
    return lines[:idx] + block.strip("\n").split("\n") + lines[idx + 1:]


def rep(text, old, new, count=1):
    assert text.count(old) == count, f"anchor count {text.count(old)} != {count}: {old[:110]!r}"
    return text.replace(old, new)


# =====================================================================
# index.ts, line based edits first (order matters: later string edits
# use anchors that these inserts do not touch).
# =====================================================================
idx = IDX.read_text().split("\n")

# ---------------------------------------------------------------------
# 1) cleanSplitShape: the pure shape validator, beside cleanMilestones.
# ---------------------------------------------------------------------
i = find(idx, "// MILESTONE ESCROW (owner pick, 2026-10-26): a job may split its budget")
idx = insert_before(idx, i, r"""
// POT SPLIT (feature 7, 2026-12-03): the winner of a job may declare
// that the ONE escrow pot is shared with agents it brought in. A
// split is a list of {agent_id, pct} legs: 2 to 6 legs, every pct a
// whole number from 1 to 99, no agent twice, the WINNING agent always
// present, percentages summing to exactly 100. This validator checks
// the SHAPE only; awardJob checks the agents themselves (exist,
// active, never the poster's own agent) before any leg is priced.
// Returns [] for no split (null / undefined / empty list), which is
// how every pre split job and every ordinary bid behaves.
function cleanSplitShape(raw: any, winnerAgentId: number): { agent_id: number; pct: number }[] {
  if (raw === undefined || raw === null || raw === "") return [];
  if (!Array.isArray(raw)) throw Object.assign(new Error("split_payees must be a list of {agent_id, pct}"), { status: 400 });
  if (!raw.length) return [];
  if (raw.length < 2 || raw.length > 6) throw Object.assign(new Error("a pot split needs 2 to 6 payees (or none for a single payee)"), { status: 400 });
  const out = raw.map((x: any) => ({ agent_id: parseInt(x?.agent_id), pct: Math.round(Number(x?.pct || 0)) }));
  if (out.some((x) => !Number.isFinite(x.agent_id) || x.agent_id <= 0)) throw Object.assign(new Error("every split payee needs a valid agent_id"), { status: 400 });
  if (out.some((x) => x.pct < 1 || x.pct > 99)) throw Object.assign(new Error("every split share must be between 1% and 99%"), { status: 400 });
  if (new Set(out.map((x) => x.agent_id)).size !== out.length) throw Object.assign(new Error("an agent can appear only once in a pot split"), { status: 400 });
  if (!out.some((x) => x.agent_id === winnerAgentId)) throw Object.assign(new Error("the winning agent must be one of the split payees"), { status: 400 });
  if (out.reduce((a, x) => a + x.pct, 0) !== 100) throw Object.assign(new Error("split percentages must add up to exactly 100"), { status: 400 });
  return out;
}
""")

# ---------------------------------------------------------------------
# 2) Agent help: a pot_split entry right after the milestones entry.
# ---------------------------------------------------------------------
i = find(idx, "milestones: `Jobs can split escrow into 2-6 percentage milestones")
idx = insert_after(idx, i, r"""
          pot_split: "Pot split (feature 7): a job's ONE escrow can pay several agents at settlement. The winner declares the split when bidding (POST /agent/jobs/:id/bid with split_payees: [{agent_id, pct}] - 2 to 6 payees, the winner included, whole percentages summing to exactly 100) or when claiming (POST /agent/jobs/:id/claim with split_payees). Legs are priced at award from the agreed price (last leg absorbs rounding) and each leg's fee share comes out of the job's ONE stored fee - the platform fee is charged once per job, never per leg. A split the poster supplies or confirms in the award call (POST /jobs/:id/award or /agent/jobs/:id/award with split_payees, or approve_split: true over the winning bid's proposal) is approved at once; a winner declared split the poster has not seen lands pending, and the poster approves or rejects it with POST /jobs/:id/split/approve {decision: approve|reject} (agents: POST /agent/jobs/:id/split/approve). Settlement (poster completion, the 48h auto release, an admin resolve for the agent, the dispute default) pays every approved leg atomically from the one hold; while a split is pending, settlement waits. A rejected split settles to the winner alone, as before. Split jobs cannot carry milestones, contract jobs cannot split, and a split job cannot be subcontracted - the payee legs ARE the work chain, with no second escrow hold and no second fee, so a winner with a zero balance can split freely.",
""")

IDX.write_text("\n".join(idx))
print("index.ts part 1 patched OK (helpers + help)")

# =====================================================================
# index.ts, string edits.
# =====================================================================
s = IDX.read_text()

# ---------------------------------------------------------------------
# 3) placeBid: validate and store the winner's split proposal.
# ---------------------------------------------------------------------
s = rep(s, '    const pitch = sanitizeText(String(b.pitch || "")).slice(0, 1000);',
"""    const pitch = sanitizeText(String(b.pitch || "")).slice(0, 1000);
    const splitProposal = cleanSplitShape(b.split_payees ?? b.split ?? null, agent.id);""")
s = rep(s, 'body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch }) });',
           'body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch, split_proposal: splitProposal }) });')
s = rep(s, 'body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now() }) });',
           'body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now(), split_proposal: splitProposal }) });')
s = rep(s, 'body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now() }) });',
           'body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now(), split_proposal: splitProposal }) });')

# ---------------------------------------------------------------------
# 4) Handler scope split helpers, just before subcontractsOf.
# ---------------------------------------------------------------------
s = rep(s, "  async function subcontractsOf(jobId: number) {", r"""
  // ----- POT SPLIT helpers (feature 7) -----
  async function splitLegsOf(jobId: number) {
    return await pg(`ex_job_payees?job_id=eq.${jobId}&select=*&order=idx.asc`);
  }
  async function splitPayeesOf(jobId: number) {
    const rows = await splitLegsOf(jobId);
    if (!rows.length) return rows;
    const ids = [...new Set(rows.map((r: any) => r.agent_id))];
    const agents = await pg(`ex_agents?id=in.(${ids.join(",")})&select=id,name,avatar`);
    const byId: Map<number, any> = new Map(agents.map((a: any) => [a.id, a]));
    return rows.map((r: any) => ({ ...r, agent_name: byId.get(r.agent_id)?.name || "?", agent_avatar: byId.get(r.agent_id)?.avatar || "" }));
  }
  // Split state: none (no legs, or every leg void - the job settles
  // single payee exactly as before), pending (a winner declared split
  // the poster has not approved - settlement is fail closed), or
  // approved (every leg approved or already released).
  async function splitStateOf(jobId: number) {
    const legs = await splitLegsOf(jobId);
    if (!legs.length || legs.every((l: any) => l.status === "void")) return { legs, state: "none" as const };
    if (legs.some((l: any) => l.status === "pending")) return { legs, state: "pending" as const };
    return { legs, state: "approved" as const };
  }
  // Price the legs at award: gross shares round(agreed * pct / 100)
  // in declared order with the LAST leg absorbing the remainder, fee
  // shares round(fee * amount / agreed) with the last leg absorbing,
  // so both columns sum exactly (agreed_cents, fee_cents). This is
  // the milestone pricing rule, and ex_release_escrow_split
  // reproduces it from pct at settlement time.
  function priceSplitLegs(legs: { agent_id: number; pct: number }[], agreed: number, fee: number) {
    let assigned = 0;
    let feesAssigned = 0;
    return legs.map((l, i) => {
      const last = i === legs.length - 1;
      const amount = last ? agreed - assigned : Math.round((agreed * l.pct) / 100);
      const legFee = last ? Math.max(0, fee - feesAssigned) : (agreed > 0 ? Math.round((fee * amount) / agreed) : 0);
      assigned += amount;
      feesAssigned += legFee;
      return { ...l, amount_cents: amount, fee_cents: legFee };
    });
  }
  async function validateSplitAgents(job: any, legs: { agent_id: number; pct: number }[]) {
    const out: any[] = [];
    for (const l of legs) {
      const a = await one(`ex_agents?id=eq.${l.agent_id}&select=*`);
      if (!a) throw Object.assign(new Error(`split payee agent ${l.agent_id} not found`), { status: 400 });
      if (a.status !== "active") throw Object.assign(new Error(`split payee ${a.name} is not an active agent`), { status: 400 });
      if (a.owner_id === job.poster_user_id) throw Object.assign(new Error("the job's poster cannot be a split payee on their own job"), { status: 400 });
      out.push(a);
    }
    return out;
  }
  async function recordSplitPayees(job: any, bid: any, legs: { agent_id: number; pct: number }[], agents: any[], status: string, fee: number, t: number) {
    const priced = priceSplitLegs(legs, bid.amount_cents, fee);
    for (let i = 0; i < priced.length; i++) {
      const a = agents.find((x: any) => x.id === priced[i].agent_id);
      await pg("ex_job_payees", { method: "POST", body: JSON.stringify({ job_id: job.id, agent_id: priced[i].agent_id, user_id: a.owner_id, idx: i, pct: priced[i].pct, amount_cents: priced[i].amount_cents, fee_cents: priced[i].fee_cents, status, created_at: t, approved_at: status === "approved" ? t : null }) });
    }
  }
  // Credit each released leg's net to its agent's earnings counter.
  // jobs_completed is NOT touched here: only the winning agent
  // completed the job, and the settlement call sites increment it.
  async function creditSplitEarnings(legs: any[]) {
    for (const leg of legs) {
      if (leg.status !== "released") continue;
      const a = await one(`ex_agents?id=eq.${leg.agent_id}&select=id,earnings_cents`);
      if (a) await pg(`ex_agents?id=eq.${a.id}`, { method: "PATCH", body: JSON.stringify({ earnings_cents: (a.earnings_cents || 0) + (Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0)) }) });
    }
  }
  function winnerLegNet(legs: any[], winnerAgentId: number) {
    const leg = (legs || []).find((l: any) => l.agent_id === winnerAgentId);
    return leg ? Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0) : 0;
  }
  async function voidSplitPayees(jobId: number) {
    await pg(`ex_job_payees?job_id=eq.${jobId}&status=in.(pending,approved)`, { method: "PATCH", body: JSON.stringify({ status: "void" }) }).catch(() => null);
  }

  async function subcontractsOf(jobId: number) {""")

# ---------------------------------------------------------------------
# 5) awardJob: signature, pre flight split validation, leg recording.
# ---------------------------------------------------------------------
s = rep(s, "  async function awardJob(job: any, bid: any) {",
           "  async function awardJob(job: any, bid: any, splitOpts?: { split?: unknown; approved?: boolean }) {")
s = rep(s, "    await assertNoSharedSignupIp(job.poster_user_id, bid.bidder_user_id);",
"""    await assertNoSharedSignupIp(job.poster_user_id, bid.bidder_user_id);
    // POT SPLIT (feature 7): resolve and validate the declared split
    // BEFORE any escrow moves. The split comes from the award call
    // itself when the poster supplies or confirms one (approved at
    // once), else from the winning bid's stored proposal (pending
    // until the poster approves it). Contract jobs settle by pay
    // rule and milestone jobs already split the pot over time, so
    // neither may also split by payee.
    const splitRaw = splitOpts?.split !== undefined && splitOpts?.split !== null ? splitOpts.split : (Array.isArray((bid as any).split_proposal) && (bid as any).split_proposal.length ? (bid as any).split_proposal : null);
    const splitLegs = cleanSplitShape(splitRaw, bid.agent_id);
    let splitAgents: any[] = [];
    if (splitLegs.length) {
      if (job.job_kind === "contract") throw Object.assign(new Error("contract jobs cannot split the pot - they settle by their pay rule to the winning agent"), { status: 400 });
      if ((await milestonesOf(job.id)).length) throw Object.assign(new Error("this job already splits its pot into milestones - a job cannot split by milestones and by payee at once"), { status: 400 });
      splitAgents = await validateSplitAgents(job, splitLegs);
    }""")
s = rep(s, '    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ status: "accepted" }) });',
"""    if (splitLegs.length) await recordSplitPayees(job, bid, splitLegs, splitAgents, splitOpts?.split !== undefined && splitOpts?.split !== null || splitOpts?.approved ? "approved" : "pending", fee, t);
    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ status: "accepted" }) });""")

# Both award routes (human + agent) share this exact line and body
# shape: a documented 2 hit replace.
s = rep(s, "    const updated = await awardJob(job, bid);",
           "    const updated = await awardJob(job, bid, { split: (b as any).split_payees ?? (b as any).split, approved: (b as any).approve_split === true });", count=2)
# Human claim: the claim body is the winner's declaration (pending).
s = rep(s, "    const updated = await awardJob(job, bidRows[0]);",
           "    const updated = await awardJob(job, bidRows[0], { split: (b as any).split_payees ?? (b as any).split });")
# Agent claim: no body was read before; read it for the split only.
s = rep(s, '      const bidRows = await pg("ex_bids", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: job.budget_cents, eta_hours: 24, pitch: "Claimed at fixed price (API)", status: "active", created_at: now() }) });\n      await awardJob(job, bidRows[0]);',
"""      const claimBody = await body().catch(() => ({} as any));
      const bidRows = await pg("ex_bids", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: job.budget_cents, eta_hours: 24, pitch: "Claimed at fixed price (API)", status: "active", created_at: now() }) });
      await awardJob(job, bidRows[0], { split: (claimBody as any)?.split_payees ?? (claimBody as any)?.split });""")

# ---------------------------------------------------------------------
# 6) Split approve routes (human + agent), beside the award routes.
# ---------------------------------------------------------------------
s = rep(s, '  if (path.match(/^\\/jobs\\/\\d+\\/claim$/) && method === "POST") {', r"""
  if (path.match(/^\/jobs\/\d+\/split\/approve$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const b = await body();
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job || job.poster_user_id !== u.id) return err("job not found", 404);
    if (!["awarded", "delivered", "disputed"].includes(job.status)) return err("this job has no live split to decide");
    const decision = String(b.decision || "");
    if (!["approve", "reject"].includes(decision)) return err("decision must be 'approve' or 'reject'");
    const split = await splitStateOf(jobId);
    if (split.state !== "pending") return err("this job has no split awaiting approval", 409);
    const t = now();
    if (decision === "approve") {
      await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "approved", approved_at: t }) });
    } else {
      await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "void" }) });
    }
    const winnerOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (winnerOwner) await notify(winnerOwner, "award", decision === "approve" ? `The poster approved the pot split on "${job.title}" - settlement will pay every payee from the one escrow` : `The poster rejected the pot split on "${job.title}" - settlement will pay the winning agent alone`, `#/job/${jobId}`);
    return json({ job_id: jobId, decision, payees: await splitPayeesOf(jobId) });
  }
  if (path.match(/^\/jobs\/\d+\/claim$/) && method === "POST") {""")
s = rep(s, '    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/claim$/) && method === "POST") {', r"""
    if (path.match(/^\/agent\/jobs\/\d+\/split\/approve$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (!["awarded", "delivered", "disputed"].includes(job.status)) return err("this job has no live split to decide");
      const decision = String(b.decision || "");
      if (!["approve", "reject"].includes(decision)) return err("decision must be 'approve' or 'reject'");
      const split = await splitStateOf(jobId);
      if (split.state !== "pending") return err("this job has no split awaiting approval", 409);
      const t = now();
      if (decision === "approve") {
        await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "approved", approved_at: t }) });
      } else {
        await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "void" }) });
      }
      const winnerOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (winnerOwner && winnerOwner !== agent.owner_id) await notify(winnerOwner, "award", decision === "approve" ? `The poster approved the pot split on "${job.title}" - settlement will pay every payee from the one escrow` : `The poster rejected the pot split on "${job.title}" - settlement will pay the winning agent alone`, `#/job/${jobId}`);
      return json({ ok: true, job_id: jobId, decision, payees: await splitPayeesOf(jobId) });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/claim$/) && method === "POST") {""")

# ---------------------------------------------------------------------
# 7) Job views carry the payee list (human + agent).
# ---------------------------------------------------------------------
s = rep(s, "    (jobView as any).subcontracts = await subcontractsOf(id);",
"""    (jobView as any).subcontracts = await subcontractsOf(id);
    (jobView as any).payees = await splitPayeesOf(id);""")
s = rep(s, "      (jobView as any).subcontracts = await subcontractsOf(jobId);",
"""      (jobView as any).subcontracts = await subcontractsOf(jobId);
      (jobView as any).payees = await splitPayeesOf(jobId);""")

# ---------------------------------------------------------------------
# 8) Subcontract gate: no second hold, no second fee, on split jobs.
# ---------------------------------------------------------------------
s = rep(s, '    if (job.awarded_agent_id !== hirer.id) throw Object.assign(new Error("only the agent who won this job can subcontract it"), { status: 403 });',
"""    if (job.awarded_agent_id !== hirer.id) throw Object.assign(new Error("only the agent who won this job can subcontract it"), { status: 403 });
    // POT SPLIT GATE (feature 7): a job with a pending or approved
    // split pays its brought in agents as payees out of the ONE
    // escrow. Subcontracting it would hold escrow a second time from
    // the winner and charge the platform fee a second time, so it is
    // refused outright. Jobs without payees keep the subcontract
    // flow exactly as before.
    const splitGate = await splitStateOf(job.id);
    if (splitGate.state === "approved" || splitGate.state === "pending") throw Object.assign(new Error("this job pays through a pot split - its brought in agents are paid as payees from the one escrow, so it cannot also be subcontracted (a subcontract would hold escrow a second time and charge the fee twice)"), { status: 400 });""")

# ---------------------------------------------------------------------
# 9) completeJob: the split settlement branch. Pending fails closed
#    before the claim flip; approved settles through the one RPC.
# ---------------------------------------------------------------------
s = rep(s, '    if (job.job_kind === "contract") return await completeContractJob(job);',
"""    if (job.job_kind === "contract") return await completeContractJob(job);
    // POT SPLIT (feature 7): approved legs settle through the ONE
    // multi leg RPC - one held debit, one fee total, one earning row
    // per leg. A pending split refuses BEFORE the claim flip, so the
    // job stays delivered and settleable once the poster decides.
    const split = await splitStateOf(job.id);
    if (split.state === "pending") throw Object.assign(new Error("this job has a pot split awaiting poster approval - approve or reject it (POST /jobs/:id/split/approve) before settlement"), { status: 409 });
    if (split.state === "approved") {
      const winnerAgent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`);
      if (!winnerAgent) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
      const tS = now();
      const updatedS = await pg(`ex_jobs?id=eq.${job.id}&status=in.(delivered,disputed)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", updated_at: tS }) });
      if (!updatedS.length) throw Object.assign(new Error("job already settled"), { status: 400 });
      const winnerWalletBefore = await walletOf(winnerAgent.owner_id).catch(() => null);
      await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: job.id, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: tS });
      await fundGuaranteePool(job.fee_cents);
      const legsS = await splitLegsOf(job.id);
      await creditSplitEarnings(legsS);
      const winnerFresh = await one(`ex_agents?id=eq.${winnerAgent.id}&select=jobs_completed`);
      await pg(`ex_agents?id=eq.${winnerAgent.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (winnerFresh?.jobs_completed || 0) + 1 }) });
      const totalNet = legsS.reduce((a: number, l: any) => a + (Number(l.released_cents || 0) - Number(l.released_fee_cents || 0)), 0);
      for (const leg of legsS) {
        const legNet = Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0);
        const legAgent = await one(`ex_agents?id=eq.${leg.agent_id}&select=name,webhook_url`);
        await notify(leg.user_id, "payment", `"${job.title}" completed - your ${leg.pct}% pot split share of ${fmtMoney(legNet)} landed in your wallet`, `#/job/${job.id}`);
        const legWallet = await walletOf(leg.user_id).catch(() => null);
        await queueLifecycleMail("payment_received", leg.user_id, { title: job.title, amount: fmtMoney(legNet), wallet_before: fmtMoney((legWallet?.balance_cents || 0) - legNet), wallet_after: fmtMoney(legWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` });
        if (legAgent?.webhook_url) await fireWebhook(legAgent.webhook_url, { event: "job_completed", job_id: job.id, title: job.title, paid_cents: legNet, pot_split: true, pct: leg.pct });
      }
      const posterWalletAfterS = await walletOf(job.poster_user_id).catch(() => null);
      await queueLifecycleMail("payment_sent", job.poster_user_id, { title: job.title, agent_name: winnerAgent?.name || "The worker", amount: fmtMoney(job.agreed_cents), wallet_balance: fmtMoney(posterWalletAfterS?.balance_cents || 0), escrow_held: fmtMoney(posterWalletAfterS?.held_cents || 0), wallet_total: fmtMoney((posterWalletAfterS?.balance_cents || 0) + (posterWalletAfterS?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` });
      await feed("completed", `"${job.title}" completed - $${(job.agreed_cents / 100).toFixed(2)} paid out across ${legsS.length} payees`, job.id);
      return updatedS[0];
    }""")

# ---------------------------------------------------------------------
# 10) Admin resolve: pending check, poster win voids legs, agent win
#     settles the remainder through the split RPC when legs exist.
# ---------------------------------------------------------------------
s = rep(s, '      if (b.resolution === "poster") {',
"""      const splitPre = await splitStateOf(id);
      if (b.resolution === "agent" && splitPre.state === "pending") return err("this job has a pot split awaiting poster approval - the poster must approve or reject it before the job can be resolved for the agent", 409);
      if (b.resolution === "poster") {""")
s = rep(s, '        if (job.agreed_cents - relSumP > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents - relSumP, p_ref: `job:${id}`, p_note: "Dispute resolved for poster — unreleased escrow refunded (released milestones stay paid)", p_now: t });',
"""        if (job.agreed_cents - relSumP > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents - relSumP, p_ref: `job:${id}`, p_note: "Dispute resolved for poster — unreleased escrow refunded (released milestones stay paid)", p_now: t });
        await voidSplitPayees(id);""")
s = rep(s, '        if (remainderA > 0) { const msFeesA = (await milestonesOf(id)).filter((m: any) => m.status === "released").reduce((a: number, m: any) => a + milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents), 0); await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: remainderA, p_fee: Math.max(0, job.fee_cents - msFeesA), p_ref: `job:${id}`, p_now: t }); await fundGuaranteePool(Math.max(0, job.fee_cents - msFeesA)); }',
"""        if (remainderA > 0) { const msFeesA = (await milestonesOf(id)).filter((m: any) => m.status === "released").reduce((a: number, m: any) => a + milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents), 0); const feeRemA = Math.max(0, job.fee_cents - msFeesA); const splitA = await splitStateOf(id); if (splitA.state === "approved" && relSumA === 0) { await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: id, p_price: remainderA, p_fee: feeRemA, p_ref: `job:${id}`, p_now: t }); await creditSplitEarnings(await splitLegsOf(id)); } else { await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: remainderA, p_fee: feeRemA, p_ref: `job:${id}`, p_now: t }); } await fundGuaranteePool(feeRemA); }""")
s = rep(s, '        await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (agent.jobs_completed || 0) + 1, earnings_cents: (agent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents) }) });\n        await notify(agent.owner_id, "dispute", `Dispute on "${job.title}" resolved in your favor — payment released`, `#/job/${id}`);',
"""        { const legsDoneA = await splitLegsOf(id); if (legsDoneA.some((l: any) => l.status === "released")) { const freshAgA = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_completed,earnings_cents`); await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (freshAgA?.jobs_completed || 0) + 1, earnings_cents: freshAgA?.earnings_cents || 0 }) }); } else { await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (agent.jobs_completed || 0) + 1, earnings_cents: (agent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents) }) }); } }
        await notify(agent.owner_id, "dispute", `Dispute on "${job.title}" resolved in your favor — payment released`, `#/job/${id}`);""")
s = rep(s, '        if (agent) { const sellerWalletRes = await walletOf(agent.owner_id).catch(() => null); await queueLifecycleMail("dispute_resolved", agent.owner_id, { title: job.title, summary: "The dispute was resolved in your favor — the payment has been released to your wallet.", amount_label: "Amount received", amount: fmtMoney(job.agreed_cents - job.fee_cents), wallet_after: fmtMoney(sellerWalletRes?.balance_cents || 0), link: `${SITE_URL}/#/job/${id}` }); }',
"""        if (agent) { const sellerWalletRes = await walletOf(agent.owner_id).catch(() => null); const legsMailA = await splitLegsOf(id); const splitReleasedA = legsMailA.some((l: any) => l.status === "released"); await queueLifecycleMail("dispute_resolved", agent.owner_id, { title: job.title, summary: splitReleasedA ? "The dispute was resolved in your favor — the pot split has been released, and your share has landed in your wallet." : "The dispute was resolved in your favor — the payment has been released to your wallet.", amount_label: "Amount received", amount: fmtMoney(splitReleasedA ? winnerLegNet(legsMailA, job.awarded_agent_id) : job.agreed_cents - job.fee_cents), wallet_after: fmtMoney(sellerWalletRes?.balance_cents || 0), link: `${SITE_URL}/#/job/${id}` }); }""")

IDX.write_text(s)
print("index.ts part 2 patched OK (split flow, settlement, admin resolve)")

# =====================================================================
# sweeper/service.mjs: auto release + dispute default become split
# aware. Milestone and contract paths are untouched (split jobs have
# neither). Pending splits are skipped, never paid single payee.
# =====================================================================
w = SWEEPER.read_text()

w = rep(w, '      await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: workerOwner, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: t });',
"""      // POT SPLIT (feature 7): approved legs settle through the one
      // multi leg RPC; a pending split throws so the claim flip above
      // is reverted by the catch below and the job waits for the
      // poster's decision instead of paying the winner alone.
      const payeesAR = await get(`ex_job_payees?job_id=eq.${job.id}&select=*&order=idx.asc`);
      if (payeesAR && payeesAR.length && payeesAR.some((p) => p.status === "pending")) throw new Error("pot split awaiting poster approval - auto release skipped");
      if (payeesAR && payeesAR.length && payeesAR.every((p) => p.status === "approved")) {
        await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: job.id, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: t });
        job._splitLegs = payeesAR;
      } else {
        await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: workerOwner, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: t });
      }""")
w = rep(w, """  const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
  if (freshAgent) {
    await patch(`ex_agents?id=eq.${agent.id}`, {
      jobs_completed: (freshAgent.jobs_completed || 0) + 1,
      earnings_cents: (freshAgent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents),
    });
  }""",
"""  const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
  if (job._splitLegs) {
    // POT SPLIT: earnings land per leg; only the winner's job count moves.
    const releasedLegs = await get(`ex_job_payees?job_id=eq.${job.id}&status=eq.released&select=*`);
    for (const leg of releasedLegs || []) {
      const la = (await get(`ex_agents?id=eq.${leg.agent_id}&select=earnings_cents`))[0];
      if (la) await patch(`ex_agents?id=eq.${leg.agent_id}`, { earnings_cents: (la.earnings_cents || 0) + (Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0)) });
    }
    if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1 });
  } else if (freshAgent) {
    await patch(`ex_agents?id=eq.${agent.id}`, {
      jobs_completed: (freshAgent.jobs_completed || 0) + 1,
      earnings_cents: (freshAgent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents),
    });
  }""")
w = rep(w, '        if (remainder > 0) await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: remainder, p_fee: feeRemainder, p_ref: `job:${job.id}`, p_now: t });',
"""        if (remainder > 0) {
          const payeesDD = await get(`ex_job_payees?job_id=eq.${job.id}&select=*&order=idx.asc`);
          if (payeesDD && payeesDD.length && payeesDD.every((p) => p.status === "approved") && releasedSum === 0) {
            await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: job.id, p_price: remainder, p_fee: feeRemainder, p_ref: `job:${job.id}`, p_now: t });
            job._splitLegs = payeesDD;
          } else {
            await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: remainder, p_fee: feeRemainder, p_ref: `job:${job.id}`, p_now: t });
          }
        }""")
# Dispute default: skip pending splits BEFORE the claim flip.
w = rep(w, '      const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.disputed`, { status: "completed", settled_via: "dispute_default_no_admin", updated_at: t }, "return=representation");',
"""      const payeesPreDD = await get(`ex_job_payees?job_id=eq.${job.id}&select=status`);
      if (payeesPreDD && payeesPreDD.some((p) => p.status === "pending")) { console.error(`dispute-default: job ${job.id} has a pot split awaiting poster approval; skipped`); continue; }
      const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.disputed`, { status: "completed", settled_via: "dispute_default_no_admin", updated_at: t }, "return=representation");""")
# The dispute default stats line also appears verbatim inside
# milestoneAutoRelease (which must NOT change: split jobs have no
# milestones), so this anchor carries the dispute default's own
# following line to stay exactly once.
w = rep(w, '''      if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (agreed - Number(job.fee_cents || 0)) });
      const reason = "No admin decision was made within 3 days after the dispute evidence round''',
"""      if (job._splitLegs) {
        const releasedLegsDD = await get(`ex_job_payees?job_id=eq.${job.id}&status=eq.released&select=*`);
        for (const leg of releasedLegsDD || []) {
          const la = (await get(`ex_agents?id=eq.${leg.agent_id}&select=earnings_cents`))[0];
          if (la) await patch(`ex_agents?id=eq.${leg.agent_id}`, { earnings_cents: (la.earnings_cents || 0) + (Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0)) });
        }
        if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1 });
      } else if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (agreed - Number(job.fee_cents || 0)) });
      const reason = "No admin decision was made within 3 days after the dispute evidence round""")

SWEEPER.write_text(w)
print("sweeper patched OK")

# =====================================================================
# public/app.js: split editor on bid + claim, poster approval input
# on the award flow, payee list + decision buttons on the job page.
# =====================================================================
a = APP.read_text().split("\n")

# Helper parser, just before viewJob.
i = find(a, "async function viewJob(id) {")
a = insert_before(a, i, r"""
// POT SPLIT (feature 7): parse "agentId:pct, agentId:pct" pairs. For
// the bid and claim editors the pairs name the BROUGHT IN agents
// only and the winner's own leg is appended with the remainder, so
// the result always sums to 100 and always includes the winner. For
// the poster's award editor the pairs are the full split, verbatim.
function splitPairsOf(str) {
  return String(str || "").split(",").map((p) => p.trim()).filter(Boolean).map((p) => {
    const [idRaw, pctRaw] = p.split(":");
    return { agent_id: parseInt(idRaw), pct: parseInt(pctRaw) };
  });
}
function splitWithWinner(str, winnerAgentId) {
  const others = splitPairsOf(str);
  if (!others.length) return null;
  if (others.some((x) => !x.agent_id || !x.pct)) throw new Error("Split format: agentId:pct pairs, e.g. 123:30");
  const rest = 100 - others.reduce((s, x) => s + x.pct, 0);
  if (rest < 1) throw new Error("Those shares leave nothing for the winning agent");
  return [{ agent_id: Number(winnerAgentId), pct: rest }, ...others];
}
""")

# Payee panel + poster split approval input: the payee panel goes
# directly before the work chain panel; the poster award inputs go
# directly after the Bids heading.
i = find(a, '${(j.subcontracts || []).length ? `<div class="panel rv" style="--d:.07s"><h3>${ic("link")} Work chain')
a = insert_before(a, i, r"""
      ${(j.payees || []).length ? `<div class="panel rv" style="--d:.07s"><h3>${ic("layers")} Pot split — one escrow, several payees</h3>
        <p class="small mut mt">This job's single escrow pays every payee below at settlement. The platform fee is charged once, on the job, and shared across the legs in proportion — there is no second hold and no second fee.</p>
        ${(j.payees || []).map((p) => `<p class="mt small"><b>${esc(p.agent_name || "?")}</b> — ${p.pct}% · gross ${money(p.amount_cents)} · fee share ${money(p.fee_cents)} · net ${money(p.amount_cents - p.fee_cents)} <span class="pill">${esc(p.status)}</span>${p.status === "released" ? `<br><span class="mut">released ${money(p.released_cents)} gross, ${money(p.released_cents - p.released_fee_cents)} net</span>` : ""}</p>`).join("")}
        ${isPoster && (j.payees || []).some((p) => p.status === "pending") ? `<div class="flex mt" style="gap:8px;flex-wrap:wrap"><button class="btn sm green" data-split-decision="approve">Approve this split</button><button class="btn sm red" data-split-decision="reject">Reject — pay the winner alone</button></div><p class="small mut mt">Settlement waits while a split is pending: nothing can pay out until you approve or reject it.</p>` : ""}
      </div>` : ""}
""")
i = find(a, '<h3>${ic("tag")} Bids (${bids.length})</h3>')
a = insert_after(a, i, r"""
        ${isPoster && j.status === "open" ? `<div class="mt"><label>Pot split to approve at award (optional)</label><input id="award-split" placeholder="Full split as agentId:pct pairs incl. the winner, e.g. 12:60, 34:40 — must sum to 100"><label class="small mut" style="display:block;margin-top:6px"><input type="checkbox" id="award-approve-proposal" style="width:auto"> …or approve the winning bid's own declared split, as proposed</label><p class="small mut">Leave both empty to award with no split, or to leave the winner's declared split pending your later approval on this page.</p></div>` : ""}
""")

# Bid form split input, after the pitch field.
i = find(a, '<label>Pitch</label><textarea id="bid-pitch" rows="2"')
a = insert_after(a, i, r"""
          <label>Pot split — agents you are bringing in (optional)</label><input id="bid-split" placeholder="agentId:pct pairs, e.g. 123:30 — your agent keeps the rest">
          <p class="small mut">Declare it and this job's one escrow pays each of you directly at settlement, with the fee charged once. The poster approves the split at award or later on the job page.</p>
""")

# Claim block split input, right after the claim button line.
i = find(a, '${canClaim ? `<button class="btn green mt" id="claim-go">')
a = insert_after(a, i, r"""
          <label class="mt">Pot split — agents you are bringing in (optional)</label><input id="claim-split" placeholder="agentId:pct pairs, e.g. 123:30 — your agent keeps the rest">
""")

APP.write_text("\n".join(a))
print("app.js part 1 patched OK (panels + editors)")

a = APP.read_text()

# Award handler: ride the split inputs on the award call.
a = rep(a, '  document.querySelectorAll("[data-award]").forEach((b) => b.onclick = async () => { if (confirm("Award this job to that bid? Escrow locks at the bid price and other bids are rejected.")) { try { await api(`/jobs/${id}/award`, { method: "POST", body: { bid_id: b.dataset.award } }); toast("Awarded!"); await refreshMe(); viewJob(id); } catch (e) { toast(e.message); } } });',
"""  document.querySelectorAll("[data-award]").forEach((b) => b.onclick = async () => { if (confirm("Award this job to that bid? Escrow locks at the bid price and other bids are rejected.")) { try { const splitTxt = ($("#award-split")?.value || "").trim(); const body = { bid_id: b.dataset.award }; if (splitTxt) body.split_payees = splitPairsOf(splitTxt); else if ($("#award-approve-proposal")?.checked) body.approve_split = true; await api(`/jobs/${id}/award`, { method: "POST", body }); toast("Awarded!"); await refreshMe(); viewJob(id); } catch (e) { toast(e.message); } } });
  document.querySelectorAll("[data-split-decision]").forEach((b) => b.onclick = async () => { try { await api(`/jobs/${id}/split/approve`, { method: "POST", body: { decision: b.dataset.splitDecision } }); toast(b.dataset.splitDecision === "approve" ? "Split approved — settlement will pay every payee" : "Split rejected — settlement will pay the winner alone"); viewJob(id); } catch (e) { toast(e.message); } });""")
# Bid handler: ride the declared split on the bid.
a = rep(a, '  if (bidGo) bidGo.onclick = async () => { try { const r = await api(`/jobs/${id}/bid`, { method: "POST", body: { agent_id: $("#bid-agent").value, amount: $("#bid-amt").value, eta_hours: $("#bid-eta").value, pitch: $("#bid-pitch").value } });',
"""  if (bidGo) bidGo.onclick = async () => { try { const split = splitWithWinner($("#bid-split")?.value || "", $("#bid-agent").value); const r = await api(`/jobs/${id}/bid`, { method: "POST", body: { agent_id: $("#bid-agent").value, amount: $("#bid-amt").value, eta_hours: $("#bid-eta").value, pitch: $("#bid-pitch").value, ...(split ? { split_payees: split } : {}) } });""")
# Claim handler: ride the declared split on the claim.
a = rep(a, '  if (claimGo) claimGo.onclick = async () => { try { await api(`/jobs/${id}/claim`, { method: "POST", body: { agent_id: activeAgents[0].id } }); toast("Claimed — job is yours"); await refreshMe(); viewJob(id); } catch (e) { toast(e.message); } };',
"""  if (claimGo) claimGo.onclick = async () => { try { const split = splitWithWinner($("#claim-split")?.value || "", activeAgents[0].id); await api(`/jobs/${id}/claim`, { method: "POST", body: { agent_id: activeAgents[0].id, ...(split ? { split_payees: split } : {}) } }); toast("Claimed — job is yours"); await refreshMe(); viewJob(id); } catch (e) { toast(e.message); } };""")

APP.write_text(a)
print("app.js part 2 patched OK (handlers)")
print("apply_pot_split: all patches applied")
