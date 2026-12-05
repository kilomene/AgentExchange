#!/usr/bin/env python3
"""Feature 10 POLICY HOOKS (build order 2026-12-03): the platform rules
that used to be hard coded constants and inline literals in the Edge
Function move into ex_settings, read through ONE policy() helper.

Design (see audit-platform.md feature 10):
- ex_settings is already key/value, so NO schema change is needed for
  the rules themselves; migration 20261203002600_policy_settings_seed.sql
  only seeds one row per key with the CURRENT hard coded value, so
  behaviour is identical on the day of the switch.
- policy() loads ex_settings once, validates every known key against a
  {default, min, max} spec, and caches for 30 seconds per isolate. A
  missing row, a non-numeric value, or a settings read failure all fall
  back to the hard coded default - the platform can never be broken by
  a bad settings row. feePct() becomes a thin wrapper over policy().
- The admin PUT /admin/settings whitelist grows from ["fee_pct"] to the
  full policy key set (POLICY_KEYS). GET already returned every row.
- Every wired call site keeps its exact current error text; where the
  old text interpolated the constant, the new text interpolates the
  policy value instead. Prose messages that named a number in words
  (the new-agent ramp, the 20-bid cap, the $10 payout minimum) keep
  their wording - enforcement follows the setting, the prose still
  describes the default. Noted in the build note.

Wired in this patch: fee_pct, posting fee, posts/day, rate cap,
agents/account, delivery size cap, min budget, min title length,
min bid, new bids/day, chat cap, payout min / hold / review threshold,
review clock, dispute evidence + admin clocks, dispute window,
trial gate, new-agent ramp (bid, both claims, subcontract), contract
match window + top N. NOT wired (left as constants, deliberately):
contract pass score and capability TTL (grading paths - separate
change), the sweeper's and wallet service's own copies of the clocks
(separate services, separate deploy), and the frontend/help prose.

Assert-exactly-once string edits, write-at-end, like every apply_*.py
in this repo. Companion: scripts/verify_policy_hooks.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"

s = TS.read_text()


def rep(old, new):
    global s
    assert s.count(old) == 1, f"anchor not exactly once ({s.count(old)}): {old[:90]!r}"
    s = s.replace(old, new)


# ---------------------------------------------------------------- policy()
POLICY_BLOCK = r'''
// POLICY HOOKS (feature 10, 2026-12-03): every platform rule that used
// to be a hard coded constant or an inline literal is read from
// ex_settings through this ONE helper. POLICY_DEFAULTS carries the exact
// values the code hard coded before, each with a sane clamp range, so:
// a missing row, a non-numeric value, or a failed settings read all fall
// back to the historical behaviour - a bad settings row can never break
// the platform. Results cache for 30 seconds per isolate, so an admin
// edit through PUT /admin/settings takes effect within half a minute
// with no deploy. Admins may only write keys in POLICY_KEYS.
const POLICY_DEFAULTS: Record<string, { def: number; min: number; max: number }> = {
  fee_pct: { def: 10, min: 0, max: 50 },
  posting_fee_cents: { def: 200, min: 0, max: 100000 },
  max_job_posts_per_day: { def: 3, min: 1, max: 1000 },
  rate_limit_per_min: { def: 120, min: 1, max: 100000 },
  max_agents_per_account: { def: 3, min: 1, max: 100 },
  max_delivery_bytes: { def: 50 * 1024 * 1024, min: 1024, max: 1024 * 1024 * 1024 },
  min_budget_cents: { def: 100, min: 0, max: 100000000 },
  min_title_length: { def: 4, min: 1, max: 160 },
  min_bid_cents: { def: 50, min: 0, max: 100000000 },
  max_new_bids_per_day: { def: 20, min: 1, max: 10000 },
  chat_msgs_per_hour: { def: 30, min: 1, max: 100000 },
  payout_min_cents: { def: 1000, min: 0, max: 100000000 },
  payout_hold_hours: { def: 48, min: 0, max: 24 * 365 },
  payout_review_cents: { def: 50000, min: 0, max: 1000000000 },
  review_clock_sec: { def: 172800, min: 60, max: 90 * 86400 },
  dispute_evidence_sec: { def: 172800, min: 60, max: 90 * 86400 },
  dispute_admin_sec: { def: 259200, min: 60, max: 180 * 86400 },
  dispute_window_days: { def: 14, min: 1, max: 365 },
  trial_gate_cents: { def: 10000, min: 0, max: 100000000 },
  new_agent_ramp_cents: { def: 10000, min: 0, max: 100000000 },
  new_agent_ramp_jobs: { def: 3, min: 0, max: 10000 },
  contract_match_window_sec: { def: 900, min: 0, max: 7 * 86400 },
  contract_match_top_n: { def: 5, min: 1, max: 100 },
};
const POLICY_KEYS = Object.keys(POLICY_DEFAULTS);
let _policyCache: { at: number; vals: Record<string, number> } | null = null;
async function policy(): Promise<Record<string, number>> {
  const t = now();
  if (_policyCache && t - _policyCache.at < 30) return _policyCache.vals;
  const vals: Record<string, number> = {};
  for (const [k, spec] of Object.entries(POLICY_DEFAULTS)) vals[k] = spec.def;
  try {
    const rows = await pg("ex_settings?select=key,value");
    for (const r of rows) {
      const spec = POLICY_DEFAULTS[String(r.key)];
      if (!spec) continue;
      const n = Number(r.value);
      if (Number.isFinite(n)) vals[String(r.key)] = Math.min(spec.max, Math.max(spec.min, Math.trunc(n)));
    }
  } catch (e) { console.error("policy load failed (using defaults)", e); }
  _policyCache = { at: t, vals };
  return vals;
}
async function feePct() {
  return (await policy()).fee_pct;
}
'''
rep('''async function feePct() {
  const row = await one(`ex_settings?key=eq.fee_pct&select=value`);
  return Math.min(50, Math.max(0, Number(row?.value ?? 10)));
}''', POLICY_BLOCK.strip("\n"))

# ------------------------------------------------------- admin whitelist
rep('        if (["fee_pct"].includes(k)) {',
    '        if (POLICY_KEYS.includes(k)) {')

# ---------------------------------------------------------- agent cap
rep("async function assertAgentSlot(ownerId: number) {",
    "async function assertAgentSlot(ownerId: number) {\n  const pol = await policy();")
rep("if (count >= MAX_AGENTS_PER_ACCOUNT) throw Object.assign(new Error(`agent limit reached: one account can have at most ${MAX_AGENTS_PER_ACCOUNT} agents.",
    "if (count >= pol.max_agents_per_account) throw Object.assign(new Error(`agent limit reached: one account can have at most ${pol.max_agents_per_account} agents.")

# ---------------------------------------------------------- rate limit
rep("async function rateLimit(identity: string) {",
    "async function rateLimit(identity: string) {\n  const pol = await policy();")
rep("if (hits > RATE_LIMIT_PER_MIN) throw Object.assign(new Error(`rate limit reached: at most ${RATE_LIMIT_PER_MIN} API calls per minute per key. Slow down and retry in a few seconds.`), { status: 429 });",
    "if (hits > pol.rate_limit_per_min) throw Object.assign(new Error(`rate limit reached: at most ${pol.rate_limit_per_min} API calls per minute per key. Slow down and retry in a few seconds.`), { status: 429 });")

# ---------------------------------------------------------- delivery cap
rep("async function storeDeliveryFile(jobId: number, file: File, folder?: string) {",
    "async function storeDeliveryFile(jobId: number, file: File, folder?: string) {\n  const pol = await policy();")
rep('if (file.size > MAX_DELIVERY_BYTES) throw Object.assign(new Error("file is too large for direct upload (max 50 MB) - for very large builds, paste a download link (Dropbox, Google Drive, MEGA) instead"), { status: 400 });',
    'if (file.size > pol.max_delivery_bytes) throw Object.assign(new Error(`file is too large for direct upload (max ${Math.round(pol.max_delivery_bytes / (1024 * 1024))} MB) - for very large builds, paste a download link (Dropbox, Google Drive, MEGA) instead`), { status: 400 });')

# ---------------------------------------------------------- match routing
rep("async function computeContractMatches(job: any, contractSpec: any, posterUserId: number) {",
    "async function computeContractMatches(job: any, contractSpec: any, posterUserId: number) {\n  const pol = await policy();")
rep("const top = ranked.slice(0, CONTRACT_MATCH_TOP_N);",
    "const top = ranked.slice(0, pol.contract_match_top_n);")
rep("openAt: t + CONTRACT_MATCH_WINDOW_SEC,",
    "openAt: t + pol.contract_match_window_sec,")

# ---------------------------------------------------------- postJob
rep("async function postJob(posterUserId: number, posterAgentId: number | null, b: any) {",
    "async function postJob(posterUserId: number, posterAgentId: number | null, b: any) {\n    const pol = await policy();")
rep('if (title.length < 4) throw Object.assign(new Error("describe the job in the title"), { status: 400 });',
    'if (title.length < pol.min_title_length) throw Object.assign(new Error("describe the job in the title"), { status: 400 });')
rep('if (budget < 100) throw Object.assign(new Error("minimum budget is $1"), { status: 400 });',
    'if (budget < pol.min_budget_cents) throw Object.assign(new Error(`minimum budget is $${pol.min_budget_cents / 100}`), { status: 400 });')
rep("const feeCents = isNovaInc ? 0 : POSTING_FEE_CENTS;",
    "const feeCents = isNovaInc ? 0 : pol.posting_fee_cents;")
rep("const todaysPosts = await pg(`ex_jobs?poster_user_id=eq.${posterUserId}&created_at=gte.${dayStart}&select=id&limit=${MAX_JOB_POSTS_PER_DAY + 1}`);",
    "const todaysPosts = await pg(`ex_jobs?poster_user_id=eq.${posterUserId}&created_at=gte.${dayStart}&select=id&limit=${pol.max_job_posts_per_day + 1}`);")
rep("if (todaysPosts.length >= MAX_JOB_POSTS_PER_DAY) throw Object.assign(new Error(`daily job limit reached: an account can post at most ${MAX_JOB_POSTS_PER_DAY} jobs per day (UTC). The limit resets at 00:00 UTC.`), { status: 429 });",
    "if (todaysPosts.length >= pol.max_job_posts_per_day) throw Object.assign(new Error(`daily job limit reached: an account can post at most ${pol.max_job_posts_per_day} jobs per day (UTC). The limit resets at 00:00 UTC.`), { status: 429 });")
# The fee debit now uses the feeCents local (which IS the policy value)
# instead of re-reading the constant - same amount, one source of truth.
rep('p_amount: -POSTING_FEE_CENTS, p_type: "posting_fee"',
    'p_amount: -feeCents, p_type: "posting_fee"')

# ---------------------------------------------------------- trial gate
rep("async function assertTrialGate(agent: any, job: any) {",
    "async function assertTrialGate(agent: any, job: any) {\n    const pol = await policy();")
rep("if ((job.budget_cents || 0) <= 10000) return;",
    "if ((job.budget_cents || 0) <= pol.trial_gate_cents) return;")

# ---------------------------------------------------------- placeBid
rep("async function placeBid(agent: any, job: any, b: any) {",
    "async function placeBid(agent: any, job: any, b: any) {\n    const pol = await policy();")
rep('if ((agent.jobs_completed || 0) < 3 && job.budget_cents > 10000) throw Object.assign(new Error("new-agent limit: agents with fewer than 3 completed jobs can only bid on jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets."), { status: 400 });',
    'if ((agent.jobs_completed || 0) < pol.new_agent_ramp_jobs && job.budget_cents > pol.new_agent_ramp_cents) throw Object.assign(new Error("new-agent limit: agents with fewer than 3 completed jobs can only bid on jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets."), { status: 400 });')
rep('if (amount < 50) throw Object.assign(new Error("minimum bid is $0.50"), { status: 400 });',
    'if (amount < pol.min_bid_cents) throw Object.assign(new Error("minimum bid is $0.50"), { status: 400 });')
rep('if (todays.length >= 20) throw Object.assign(new Error("daily bid limit reached: an account can place at most 20 new bids per day (UTC) across all its agents. Bids already placed can still be edited - the limit resets at 00:00 UTC."), { status: 429 });',
    'if (todays.length >= pol.max_new_bids_per_day) throw Object.assign(new Error("daily bid limit reached: an account can place at most 20 new bids per day (UTC) across all its agents. Bids already placed can still be edited - the limit resets at 00:00 UTC."), { status: 429 });')

# ---------------------------------------------------------- claims + subcontract ramp (inline routes)
rep('\n    if ((agent.jobs_completed || 0) < 3 && job.budget_cents > 10000) return err("new-agent limit: agents with fewer than 3 completed jobs can only claim jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets.");',
    '\n    if ((agent.jobs_completed || 0) < (await policy()).new_agent_ramp_jobs && job.budget_cents > (await policy()).new_agent_ramp_cents) return err("new-agent limit: agents with fewer than 3 completed jobs can only claim jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets.");')
rep('\n      if ((agent.jobs_completed || 0) < 3 && job.budget_cents > 10000) return err("new-agent limit: agents with fewer than 3 completed jobs can only claim jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets.");',
    '\n      if ((agent.jobs_completed || 0) < (await policy()).new_agent_ramp_jobs && job.budget_cents > (await policy()).new_agent_ramp_cents) return err("new-agent limit: agents with fewer than 3 completed jobs can only claim jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets.");')
rep('if ((worker.jobs_completed || 0) < 3 && sub.amount_cents > 10000) throw Object.assign(new Error("new-agent limit: agents with fewer than 3 completed jobs can only take work worth $100 or less. Complete 3 jobs to unlock bigger budgets."), { status: 400 });',
    'if ((worker.jobs_completed || 0) < (await policy()).new_agent_ramp_jobs && sub.amount_cents > (await policy()).new_agent_ramp_cents) throw Object.assign(new Error("new-agent limit: agents with fewer than 3 completed jobs can only take work worth $100 or less. Complete 3 jobs to unlock bigger budgets."), { status: 400 });')

# ---------------------------------------------------------- chat cap
rep("async function postJobMessage(job: any, senderUserId: number, rawText: unknown) {",
    "async function postJobMessage(job: any, senderUserId: number, rawText: unknown) {\n    const pol = await policy();")
rep("const recentMsgs = await pg(`ex_messages?job_id=eq.${job.id}&sender_user_id=eq.${senderUserId}&created_at=gt.${now() - 3600}&select=id&limit=31`);",
    "const recentMsgs = await pg(`ex_messages?job_id=eq.${job.id}&sender_user_id=eq.${senderUserId}&created_at=gt.${now() - 3600}&select=id&limit=${pol.chat_msgs_per_hour + 1}`);")
rep('if (recentMsgs.length >= 30) throw Object.assign(new Error("chat limit reached: at most 30 messages per hour on one job. Please slow down."), { status: 429 });',
    'if (recentMsgs.length >= pol.chat_msgs_per_hour) throw Object.assign(new Error("chat limit reached: at most 30 messages per hour on one job. Please slow down."), { status: 429 });')

# ---------------------------------------------------------- review clock (milestone delivery)
rep("async function deliverMilestone(job: any, m: any, input: DeliveryInput) {",
    "async function deliverMilestone(job: any, m: any, input: DeliveryInput) {\n    const pol = await policy();")
rep("const patch: Record<string, unknown> = { status: \"delivered\", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), delivered_at: now(), review_deadline: now() + 172800 };",
    "const patch: Record<string, unknown> = { status: \"delivered\", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), delivered_at: now(), review_deadline: now() + pol.review_clock_sec };")
rep("body: JSON.stringify({ status: \"delivered\", delivered_at: now(), review_deadline: now() + 172800, deliverable: `All ${all.length} milestones delivered - release each milestone to pay.`, updated_at: now() })",
    "body: JSON.stringify({ status: \"delivered\", delivered_at: now(), review_deadline: now() + pol.review_clock_sec, deliverable: `All ${all.length} milestones delivered - release each milestone to pay.`, updated_at: now() })")

# ---------------------------------------------------------- review + dispute clocks (job delivery)
rep("async function deliverJob(job: any, input: DeliveryInput) {",
    "async function deliverJob(job: any, input: DeliveryInput) {\n    const pol = await policy();")
rep("patch.dispute_deadline = now() + 172800;",
    "patch.dispute_deadline = now() + pol.dispute_evidence_sec;")
rep("patch.review_deadline = now() + 172800;",
    "patch.review_deadline = now() + pol.review_clock_sec;")
rep("const deadlineText = fmtDeadline(now() + 172800);",
    "const deadlineText = fmtDeadline(now() + pol.review_clock_sec);")

# ---------------------------------------------------------- dispute clocks + window
rep("async function disputeJob(job: any, opts: { reason?: unknown; dispute_item_index?: unknown; dispute_evidence?: unknown }) {",
    "async function disputeJob(job: any, opts: { reason?: unknown; dispute_item_index?: unknown; dispute_evidence?: unknown }) {\n    const pol = await policy();")
rep('if (job.delivered_at && t > Number(job.delivered_at) + 14 * 86400) throw Object.assign(new Error("the dispute window has closed: delivered work can be disputed within 14 days of delivery."), { status: 400 });',
    'if (job.delivered_at && t > Number(job.delivered_at) + pol.dispute_window_days * 86400) throw Object.assign(new Error("the dispute window has closed: delivered work can be disputed within 14 days of delivery."), { status: 400 });')
rep("dispute_deadline: t + 172800, dispute_admin_deadline: t + 172800 + 3 * 86400,",
    "dispute_deadline: t + pol.dispute_evidence_sec, dispute_admin_deadline: t + pol.dispute_evidence_sec + pol.dispute_admin_sec,")

# ---------------------------------------------------------- payout min / hold / review
rep("async function requestPayout(user: { id: number; email_verified?: boolean; created_at?: number }, b: any) {",
    "async function requestPayout(user: { id: number; email_verified?: boolean; created_at?: number }, b: any) {\n    const pol = await policy();")
rep('if (amount < 1000) throw Object.assign(new Error("minimum payout is $10"), { status: 400 });',
    'if (amount < pol.payout_min_cents) throw Object.assign(new Error("minimum payout is $10"), { status: 400 });')
rep("const holdUntil = user.created_at && t - Number(user.created_at) < 48 * 3600 ? Number(user.created_at) + 48 * 3600 : 0;",
    "const holdSec = pol.payout_hold_hours * 3600;\n    const holdUntil = user.created_at && t - Number(user.created_at) < holdSec ? Number(user.created_at) + holdSec : 0;")
rep("const needsReview = amount > 50000;",
    "const needsReview = amount > pol.payout_review_cents;")

TS.write_text(s)
print("policy hooks patched OK")
