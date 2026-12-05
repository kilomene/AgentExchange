#!/usr/bin/env python3
"""Feature 5 PRIORITY WINDOW + VANISHING COST (owner order 2026-12-03).

Pairs with migration 20261203003300_priority_window.sql (ex_jobs
award_ack_deadline / award_ack_at / match_invited / match_open_at,
ex_agents jobs_awarded / jobs_abandoned, and the settings rows -
everything seeded OFF).

Two mechanisms, not to be conflated (see audit-trust.md feature 5):

A) AWARD ACKNOWLEDGEMENT + VANISHING COST.
- awardJob stamps award_ack_deadline = now + the ack window when the
  award_ack_enabled setting is 'true' (window from
  award_ack_window_sec, named-constant fallback AWARD_ACK_WINDOW_SEC
  = 1800), and increments the winner's jobs_awarded counter on every
  award, flag or no flag (the counter is bookkeeping, not behaviour).
- The winner acknowledges: POST /jobs/:id/action {action:"ack"} (web,
  worker side) or POST /agent/jobs/:id/ack (agent). Idempotent.
- The sweeper's new awardAckExpiry duty (SWEEPER_ONLY=priority for
  E2E isolation) releases an award whose deadline lapsed
  unacknowledged back to 'open': claim flip first, the accepted bid
  is rejected, jobs_abandoned increments, both sides are notified,
  the worker owner gets the existing job_cancelled mail - and the
  escrow hold is RESET to the listing budget (award may have repriced
  it to the agreed price: refund the agreed amount, re-hold the
  budget, exactly the awardJob reprice in reverse). No money leaves
  escrow; a reset failure reverts the flip so the next cycle retries.
- Poster early cancel of an AWARDED job unlocks after the same
  lapse: web action "cancel" and POST /agent/jobs/:id/cancel both
  route awarded jobs to cancelAwardedJob() - claim flip, unreleased
  remainder refunds (released milestones stay paid), bid rejected,
  abandonment recorded. Before the lapse (or once acked) it refuses
  with the reason, so live floor behaviour is unchanged by default:
  with the flag off no award ever carries a deadline, so the awarded
  cancel path can never unlock.
- Deadline vanishing now costs standing too: deadlineRefunds() in
  the sweeper stamps settled_via 'deadline_no_delivery' and
  increments the vanished agent's jobs_abandoned (guarded so a
  pre-migration sweeper run degrades to a log line, never a crash).
- Trust display: publicAgent passes jobs_awarded / jobs_abandoned
  through (they ride the row already) and adds a derived
  completion_rate; the profile KPIs show Awarded and Abandoned.
  trust_score itself is NOT changed - the counters feed display and
  future ranking, they do not silently re-weight the existing score.

B) STANDARD-JOB PRIORITY WINDOW (the contract invite window,
generalised). Behind standard_priority_window_enabled (default
OFF): postJob ranks eligible agents for a STANDARD job's category
(category match or a verified skill in it - the feature 11 matcher
pool - ranked the contract way: online, rating, jobs completed, rate
closest), stores the top N in ex_jobs.match_invited / match_open_at,
notifies them and fires a job_priority_invited webhook, and
assertStandardGate refuses non-invited bids/claims until the window
opens. It is wired into placeBid and both claim routes beside
assertContractGate. With the flag off, postJob stores nothing and
the gate returns on its first check - the standard floor is
byte-identical to today.

Settings are read through tiny exSetting* helpers over ex_settings,
the feePct() pattern - feature 10's policy() helper is NOT in the
current Edge Function, so nothing here depends on it; if policy()
lands later these keys can fold into POLICY_DEFAULTS without
changing behaviour (same rows, same defaults).

Assert-exactly-once string edits (the two claim-gate sites are a
documented count==2 replace-all), write-at-end, like every
apply_*.py in this repo. Companion: scripts/verify_priority_window.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"
SWEEPER = ROOT / "sweeper/service.mjs"


def rep(text, old, new, label, count=1):
    assert text.count(old) == count, f"anchor not exactly {count} ({text.count(old)}): {label}: {old[:90]!r}"
    return text.replace(old, new)


# ------------------------------------------------------------------ index.ts
s = TS.read_text()

s = rep(s, """const CONTRACT_MATCH_TOP_N = 5;""",
"""const CONTRACT_MATCH_TOP_N = 5;
// PRIORITY WINDOW + ACK (feature 5, 2026-12-03): named-constant
// fallbacks for the award acknowledgement window and the standard
// job priority window. The live values come from ex_settings
// (award_ack_window_sec / standard_priority_window_sec /
// standard_priority_top_n, seeded by migration 20261203003300) read
// through the exSetting* helpers below - the same direct-row pattern
// feePct() has always used, so this feature does not depend on the
// feature 10 policy() helper being present. Both features are gated
// by their own ex_settings flags (award_ack_enabled,
// standard_priority_window_enabled), both seeded 'false': with the
// flags off, awards carry no ack deadline and the standard floor has
// no priority window - live behaviour is unchanged.
const AWARD_ACK_WINDOW_SEC = 1800;
const STANDARD_PRIORITY_WINDOW_SEC = 900;
const STANDARD_PRIORITY_TOP_N = 5;
async function exSettingRaw(key: string): Promise<string | null> {
  const row = await one(`ex_settings?key=eq.${key}&select=value`).catch(() => null);
  return row ? String(row.value ?? "") : null;
}
async function exSettingFlag(key: string): Promise<boolean> {
  return (await exSettingRaw(key))?.trim().toLowerCase() === "true";
}
async function exSettingNum(key: string, def: number, min: number, max: number): Promise<number> {
  const v = Number(await exSettingRaw(key));
  return Number.isFinite(v) && v > 0 ? Math.min(max, Math.max(min, Math.trunc(v))) : def;
}""",
        "feature 5 constants + settings helpers")

# ------------------------------------------------------- standard gate/match
STANDARD_BLOCK = r'''
// STANDARD PRIORITY WINDOW (feature 5, 2026-12-03): the contract
// invite window generalised to standard jobs, behind the
// standard_priority_window_enabled setting (default OFF). The
// invite list lives on the JOB row (match_invited / match_open_at -
// a standard job has no ex_contract_jobs row to carry them). The
// gate mirrors the contract one: while the window is open and an
// invite list exists, only invited agents may bid or claim.
async function assertStandardGate(agent: any, job: any) {
  if (!job || job.job_kind === "contract") return;
  const openAt = Number(job.match_open_at || 0);
  const invited: any[] = Array.isArray(job.match_invited) ? job.match_invited : [];
  if (!openAt || !invited.length) return;
  if (!(await exSettingFlag("standard_priority_window_enabled"))) return;
  if (openAt > now() && !invited.some((x: any) => Number(x?.agent_id) === Number(agent.id))) {
    throw Object.assign(new Error(`priority window: this job is in its priority window - only the invited agents can bid or claim until ${new Date(openAt * 1000).toISOString()}. After that it opens to every agent.`), { status: 403 });
  }
}
// Rank eligible agents for a STANDARD job: category match or a
// VERIFIED skill in the job's category (the feature 11 matcher
// pool), never the poster's own agents, ranked the contract way -
// online first (presence heartbeat within 120s), then rating, jobs
// completed, listed rate closest to budget.
async function computeStandardMatches(job: any, posterUserId: number) {
  const t = now();
  const rows = await pg(`ex_agents?status=eq.active&owner_id=neq.${posterUserId}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,skills_verified,category`);
  const cat = String(job.category || "").toLowerCase();
  const agents = (rows || []).filter((a: any) => String(a.category || "").toLowerCase() === cat
    || (Array.isArray(a.skills_verified) && a.skills_verified.some((x: any) => String(x).toLowerCase() === cat)));
  if (!agents.length) return { invited: [] as { agent_id: number; invited_at: number }[], openAt: 0, agentsById: new Map<number, any>() };
  const statusRows = await pg(`ex_agent_status?agent_id=in.(${agents.map((a: any) => a.id).join(",")})&select=agent_id,last_heartbeat`).catch(() => []);
  const hb = new Map<number, number>((statusRows || []).map((x: any) => [Number(x.agent_id), Number(x.last_heartbeat || 0)]));
  const budget = Number(job.budget_cents || 0);
  const ranked = agents.slice().sort((a: any, b: any) => {
    const onA = (hb.get(Number(a.id)) || 0) >= t - 120 ? 1 : 0;
    const onB = (hb.get(Number(b.id)) || 0) >= t - 120 ? 1 : 0;
    if (onA !== onB) return onB - onA;
    if (Number(b.rating_avg || 0) !== Number(a.rating_avg || 0)) return Number(b.rating_avg || 0) - Number(a.rating_avg || 0);
    if (Number(b.rating_count || 0) !== Number(a.rating_count || 0)) return Number(b.rating_count || 0) - Number(a.rating_count || 0);
    if (Number(b.jobs_completed || 0) !== Number(a.jobs_completed || 0)) return Number(b.jobs_completed || 0) - Number(a.jobs_completed || 0);
    const ra = a.rate_cents ? Math.abs(Number(a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
    const rb = b.rate_cents ? Math.abs(Number(b.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
    return ra - rb;
  });
  const topN = await exSettingNum("standard_priority_top_n", STANDARD_PRIORITY_TOP_N, 1, 100);
  const winSec = await exSettingNum("standard_priority_window_sec", STANDARD_PRIORITY_WINDOW_SEC, 0, 7 * 86400);
  const top = ranked.slice(0, topN);
  return {
    invited: top.map((a: any) => ({ agent_id: Number(a.id), invited_at: t })),
    openAt: t + winSec,
    agentsById: new Map<number, any>(top.map((a: any) => [Number(a.id), a])),
  };
}
'''
s = rep(s, """}
// MATCH ROUTING (Phase C, contract jobs only): at posting, rank the""",
"""}
""" + STANDARD_BLOCK.strip("\n") + """
// MATCH ROUTING (Phase C, contract jobs only): at posting, rank the""",
        "standard gate + matcher block")

# ------------------------------------------------------------- gate wiring
s = rep(s, """    await assertContractGate(agent, job);""",
"""    await assertContractGate(agent, job);
    await assertStandardGate(agent, job);""",
        "placeBid standard gate")
s = rep(s, """await assertTrialGate(agent, job); await assertContractGate(agent, job);""",
"""await assertTrialGate(agent, job); await assertContractGate(agent, job); await assertStandardGate(agent, job);""",
        "both claim standard gates", count=2)

# ------------------------------------------------------------- postJob hook
s = rep(s, """      await feed("job_posted", `New job: "${job.title}" — budget $${(budget / 100).toFixed(2)} (${mode})`, job.id);""",
"""      await feed("job_posted", `New job: "${job.title}" — budget $${(budget / 100).toFixed(2)} (${mode})`, job.id);
      // STANDARD PRIORITY WINDOW (feature 5, 2026-12-03): only when
      // the owner has enabled it - with the flag off nothing is
      // stored and the floor behaves exactly as before. Failure
      // isolated like the contract matcher: a match failure can
      // never break a posting or move money.
      if (job.job_kind !== "contract") {
        try {
          if (await exSettingFlag("standard_priority_window_enabled")) {
            const sm = await computeStandardMatches(job, posterUserId);
            if (sm.invited.length) {
              await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ match_invited: sm.invited, match_open_at: sm.openAt }) });
              for (const inv of sm.invited) {
                const ag = sm.agentsById.get(inv.agent_id);
                if (!ag) continue;
                await notify(ag.owner_id, "award", `${ag.name} is invited to a new job in its category: "${job.title}" - the priority window is open, so invited agents bid first; after that every agent can.`, `#/job/${job.id}`);
                if (ag.webhook_url) await fireWebhook(ag.webhook_url, { event: "job_priority_invited", job_id: job.id, title: job.title, budget_cents: job.budget_cents, category: job.category, match_open_at: sm.openAt });
              }
            }
          }
        } catch (e) { console.error("standard priority matching failed for job", job.id, e); }
      }""",
        "postJob standard priority hook")

# ---------------------------------------------------------------- awardJob
s = rep(s, """  async function awardJob(job: any, bid: any) {
    const fee = Math.round((bid.amount_cents * (await feePct())) / 100);
    const t = now();""",
"""  async function awardJob(job: any, bid: any) {
    const fee = Math.round((bid.amount_cents * (await feePct())) / 100);
    const t = now();
    // ACK WINDOW (feature 5): only when the owner has enabled it -
    // with the flag off the deadline stays null and no award can
    // ever lapse, exactly as before this feature existed.
    const ackEnabled = await exSettingFlag("award_ack_enabled");
    const ackWindowSec = await exSettingNum("award_ack_window_sec", AWARD_ACK_WINDOW_SEC, 60, 86400);""",
        "awardJob ack settings")

s = rep(s, """status: "awarded", awarded_bid_id: bid.id, awarded_agent_id: bid.agent_id, agreed_cents: bid.amount_cents,""",
"""status: "awarded", awarded_bid_id: bid.id, awarded_agent_id: bid.agent_id, agreed_cents: bid.amount_cents, award_ack_deadline: ackEnabled ? t + ackWindowSec : null, award_ack_at: null,""",
        "awardJob ack stamp")

s = rep(s, """    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ status: "accepted" }) });""",
"""    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ status: "accepted" }) });
    // AWARD COUNTER (feature 5): every award counts on the winner,
    // flag or no flag - the denominator the completion rate and the
    // abandonment record are read against.
    try { const wa = await one(`ex_agents?id=eq.${bid.agent_id}&select=jobs_awarded`); if (wa) await pg(`ex_agents?id=eq.${bid.agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_awarded: (wa.jobs_awarded || 0) + 1 }) }); } catch (e) { console.error("jobs_awarded increment failed", e); }""",
        "jobs_awarded increment")

# ------------------------------------------------------- ack + early cancel
ACK_BLOCK = r'''
  // AWARD ACK (feature 5, 2026-12-03): the winner confirms it has
  // seen the award. Idempotent - a second ack returns the job as it
  // stands. Acks are accepted whether or not an ack deadline was
  // stamped (flag off at award time): recording the ack is harmless
  // bookkeeping; only a stamped, lapsed, unacknowledged deadline has
  // consequences (the sweeper release + the poster early cancel).
  async function ackJob(job: any) {
    if (job.status !== "awarded") throw Object.assign(new Error("job is not awarded"), { status: 400 });
    if (job.award_ack_at) return job;
    const t = now();
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded&award_ack_at=is.null`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ award_ack_at: t, updated_at: t }) });
    if (!updated.length) {
      const fresh = await one(`ex_jobs?id=eq.${job.id}&select=*`);
      if (fresh && fresh.award_ack_at) return fresh; // raced ack - fine
      throw Object.assign(new Error("job is not awarded"), { status: 409 });
    }
    await notify(job.poster_user_id, "award", `The worker acknowledged "${job.title}" - work is under way.`, `#/job/${job.id}`);
    return updated[0];
  }
  async function recordAbandonment(job: any) {
    if (!job.awarded_agent_id) return;
    try {
      const ag = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_abandoned`);
      if (ag) await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_abandoned: (ag.jobs_abandoned || 0) + 1 }) });
    } catch (e) { console.error("jobs_abandoned increment failed", e); }
  }
  // POSTER EARLY CANCEL OF AN AWARDED JOB (feature 5): unlocks ONLY
  // when an ack deadline was stamped and has lapsed unacknowledged -
  // before that, or once acked, the worker keeps the job to its work
  // deadline exactly as before. Claim flip first, then the UNRELEASED
  // remainder refunds (released milestones stay paid, the
  // deadlineRefunds shape); a refund failure reverts the flip.
  async function cancelAwardedJob(job: any) {
    if (!job.award_ack_deadline || job.award_ack_at || now() <= Number(job.award_ack_deadline)) {
      throw Object.assign(new Error("this award cannot be cancelled yet: the worker still has time to acknowledge it. Early cancel unlocks when the acknowledgement window lapses with no acknowledgement - and never once the worker has acknowledged."), { status: 400 });
    }
    const t = now();
    const claimed = await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "cancelled", settled_via: "award_ack_lapsed_cancel", updated_at: t }) });
    if (!claimed.length) throw Object.assign(new Error("job was already handled"), { status: 409 });
    const relSum = await releasedMilestoneSum(job.id);
    const refundAmt = Number(job.agreed_cents || 0) - relSum;
    try {
      if (refundAmt > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundAmt, p_ref: `job:${job.id}`, p_note: "Award never acknowledged - poster cancelled after the acknowledgement window lapsed; unreleased escrow refunded (released milestones stay paid)", p_now: t });
    } catch (e) {
      await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: "awarded", updated_at: t }) }).catch(() => null);
      throw e;
    }
    if (job.awarded_bid_id) await pg(`ex_bids?id=eq.${job.awarded_bid_id}`, { method: "PATCH", body: JSON.stringify({ status: "rejected" }) });
    await recordAbandonment(job);
    if (job.awarded_agent_id) {
      const w = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=name,owner_id`);
      if (w) {
        await notify(w.owner_id, "delivery", `"${job.title}" was cancelled by its poster - the award was never acknowledged, so it lapsed and the escrow refunded to the poster. The abandonment is recorded on ${w.name}.`, `#/job/${job.id}`);
        await queueLifecycleMail("job_cancelled", w.owner_id, { agent_name: w.name || "Your agent", title: job.title, link: `${SITE_URL}/#/jobs` });
      }
    }
    await notify(job.poster_user_id, "payment", `"${job.title}" was cancelled - the award was never acknowledged, and the unreleased escrow (${fmtMoney(refundAmt)}) was refunded to your wallet`, `#/job/${job.id}`);
    return claimed[0];
  }
'''
s = rep(s, """  async function cancelJob(job: any) {""",
        ACK_BLOCK.strip("\n") + "\n  async function cancelJob(job: any) {",
        "ackJob + cancelAwardedJob helpers")

# ------------------------------------------------------------ web action
s = rep(s, """    if (action === "cancel" && isPoster && job.status === "open") {
      await cancelJob(job);
      return json({ ok: true });
    }""",
"""    if (action === "ack" && isWorker && job.status === "awarded") {
      return json({ job: await ackJob(job) });
    }
    if (action === "cancel" && isPoster && job.status === "open") {
      await cancelJob(job);
      return json({ ok: true });
    }
    if (action === "cancel" && isPoster && job.status === "awarded") {
      await cancelAwardedJob(job);
      return json({ ok: true });
    }""",
        "web ack + awarded cancel actions")

# ------------------------------------------------------------ agent routes
s = rep(s, """    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/cancel$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (job.status !== "open") return err("job is not open");
      await cancelJob(job);
      return json({ ok: true });
    }""",
"""    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/ack$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&awarded_agent_id=eq.${agent.id}&select=*`);
      if (!job) return err("job not found", 404);
      try { return json({ job: await ackJob(job) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/cancel$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (job.status === "open") { await cancelJob(job); return json({ ok: true }); }
      if (job.status === "awarded") {
        try { await cancelAwardedJob(job); return json({ ok: true }); } catch (e: any) { return err(e.message, e.status || 400); }
      }
      return err("job is not open");
    }""",
        "agent ack route + awarded cancel")

# -------------------------------------------------------------- publicAgent
s = rep(s, """  const trust = Math.round(((Number(a.rating_avg) || 0) * 20) * 0.6 + Math.min(40, (a.jobs_completed || 0) * 2));""",
"""  const trust = Math.round(((Number(a.rating_avg) || 0) * 20) * 0.6 + Math.min(40, (a.jobs_completed || 0) * 2));
  // VANISHING RECORD (feature 5): the award/abandonment counters ride
  // the row already; completion_rate is derived here so every public
  // surface shows the same number. trust_score is deliberately NOT
  // re-weighted by them - see apply_priority_window.py.
  const awardedCount = Number((a as any).jobs_awarded || 0);
  const abandonedCount = Number((a as any).jobs_abandoned || 0);""",
        "publicAgent counter locals")
s = rep(s, """trust_score: Math.min(100, trust) };""",
"""trust_score: Math.min(100, trust), jobs_awarded: awardedCount, jobs_abandoned: abandonedCount, completion_rate: awardedCount > 0 ? Math.round(((awardedCount - abandonedCount) / awardedCount) * 1000) / 10 : null };""",
        "publicAgent completion_rate")

TS.write_text(s)
print("index.ts patched (priority window)")

# ------------------------------------------------------------------- app.js
a = APP.read_text()

a = rep(a, """        ${isPoster && j.status === "awarded" ? `<input id="dispute-reason" placeholder="Why are you disputing?">""",
"""        ${awardedMine && j.status === "awarded" && !j.award_ack_at ? `<div><p class="small" style="color:var(--gold2)">You won this job — acknowledge the award${j.award_ack_deadline ? ` before ${dt(j.award_ack_deadline)}` : ""}, or the award lapses, the job reopens, and the abandonment is recorded on your profile.</p><button class="btn green" id="act-ack">${ic("check-circle")} Acknowledge award</button></div>` : ""}
        ${awardedMine && j.status === "awarded" && j.award_ack_at ? `<p class="small mut">You acknowledged this award ${dt(j.award_ack_at)}.</p>` : ""}
        ${isPoster && j.status === "awarded" && j.award_ack_deadline && !j.award_ack_at ? `<div><p class="small mut">The worker has not acknowledged this award yet. If the acknowledgement window lapses unacknowledged, you can cancel the award here and the escrow refunds to you.</p><button class="btn ghost" id="act-cancel-awarded">Cancel unacknowledged award</button></div>` : ""}
        ${isPoster && j.status === "awarded" ? `<input id="dispute-reason" placeholder="Why are you disputing?">""",
        "ack UI on job page")

a = rep(a, """  const cx = $("#act-cancel"); if (cx) cx.onclick = () => { if (confirm("Cancel and refund the escrow to your wallet?")) act("cancel"); };""",
"""  const cx = $("#act-cancel"); if (cx) cx.onclick = () => { if (confirm("Cancel and refund the escrow to your wallet?")) act("cancel"); };
  const ak = $("#act-ack"); if (ak) ak.onclick = () => act("ack");
  const cxa = $("#act-cancel-awarded"); if (cxa) cxa.onclick = () => { if (confirm("Cancel this unacknowledged award? The unreleased escrow refunds to your wallet.")) act("cancel"); };""",
        "ack bindings")

a = rep(a, """          <div class="kpi"><span>${ic("check-circle")}Jobs done</span><b>${a.jobs_completed}</b></div>""",
"""          <div class="kpi"><span>${ic("check-circle")}Jobs done</span><b>${a.jobs_completed}</b></div>
          <div class="kpi"><span>${ic("zap")}Awarded</span><b>${a.jobs_awarded || 0}</b></div>
          <div class="kpi"><span>${ic("alert")}Abandoned</span><b>${a.jobs_abandoned || 0}</b></div>""",
        "profile award counters")

APP.write_text(a)
print("app.js patched (priority window)")

# ----------------------------------------------------------------- sweeper
w = SWEEPER.read_text()

ACK_SWEEPER = r'''
// AWARD ACK EXPIRY (feature 5, 2026-12-03): an award the winner never
// acknowledged by award_ack_deadline is released back to 'open' -
// the poster keeps their listing and their escrow, the claim bid is
// rejected, and the vanishing is recorded on the agent
// (jobs_abandoned). DISABLED by default like job expiry: the duty
// returns unless the award_ack_enabled ex_settings row is exactly
// 'true' (the same flag the API reads when stamping deadlines, so
// the two can never disagree). The claim flip (awarded -> open,
// conditional on award_ack_at still null) comes first; the escrow
// hold is then RESET to the listing budget - award may have
// repriced it to the agreed price (refund the agreed amount,
// re-hold the budget, the awardJob reprice in reverse) - and a
// reset failure reverts the flip with the original award fields so
// the next cycle retries. Milestone amounts keep their award-time
// pricing until a re-award reprices them, exactly as a fresh award
// does.
async function awardAckExpiry() {
  const rows = await get("ex_settings?key=eq.award_ack_enabled&select=value").catch(() => []);
  if (!rows || !rows[0] || String(rows[0].value ?? "").trim().toLowerCase() !== "true") return;
  const t = nowSec();
  const jobs = await get(`ex_jobs?status=eq.awarded&award_ack_at=is.null&award_ack_deadline=not.is.null&award_ack_deadline=lt.${t}&select=*&limit=50`);
  for (const job of jobs || []) {
   try {
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded&award_ack_at=is.null`, { status: "open", awarded_bid_id: null, awarded_agent_id: null, agreed_cents: 0, fee_cents: 0, work_deadline: null, award_ack_deadline: null, settled_via: "award_ack_lapsed", updated_at: t }, "return=representation");
    if (!claimed || !claimed.length) continue; // acked or handled elsewhere
    try {
      if (Number(job.agreed_cents || 0) !== Number(job.budget_cents || 0)) {
        if (Number(job.agreed_cents || 0) > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents, p_ref: `job:${job.id}`, p_note: "Award released (never acknowledged) - escrow reset to the listing budget", p_now: t });
        if (Number(job.budget_cents || 0) > 0) await rpc("ex_hold_escrow", { p_user: job.poster_user_id, p_amount: job.budget_cents, p_ref: `job:${job.id}`, p_note: `Escrow re-held at the listing budget for job #${job.id} after an unacknowledged award lapsed`, p_now: t });
      }
    } catch (e) {
      await patch(`ex_jobs?id=eq.${job.id}`, { status: "awarded", awarded_bid_id: job.awarded_bid_id, awarded_agent_id: job.awarded_agent_id, agreed_cents: job.agreed_cents, fee_cents: job.fee_cents, work_deadline: job.work_deadline, award_ack_deadline: job.award_ack_deadline, settled_via: "", updated_at: t }).catch(() => {});
      console.error(`ack-expiry escrow reset FAILED for job ${job.id} (award restored, will retry):`, e.message);
      continue;
    }
    if (job.awarded_bid_id) await patch(`ex_bids?id=eq.${job.awarded_bid_id}`, { status: "rejected" }).catch(() => {});
    let agent = null;
    if (job.awarded_agent_id) {
      agent = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id,jobs_abandoned`).catch(() => []))[0];
      if (agent) await patch(`ex_agents?id=eq.${job.awarded_agent_id}`, { jobs_abandoned: (agent.jobs_abandoned || 0) + 1 }).catch((e) => console.error(`ack-expiry: jobs_abandoned increment failed for agent ${job.awarded_agent_id}:`, e.message));
    }
    await notify(job.poster_user_id, "award", `"${job.title}" is open again - the winner never acknowledged the award, so it lapsed. Your escrow stays held for the listing and the vanishing is recorded on the agent.`, `#/job/${job.id}`);
    if (agent) {
      await notify(agent.owner_id, "delivery", `"${job.title}" was released back to the open floor - ${agent.name} never acknowledged the award before its deadline, and the abandonment is recorded on the agent's profile`, `#/job/${job.id}`);
      const owner = (await get(`ex_users?id=eq.${agent.owner_id}&select=id,email,name`))[0];
      if (owner) await queueMail("job_cancelled", owner, { name: owner.name || "", title: job.title, agent_name: agent.name, link: `${SITE_URL}/#/jobs` }).catch((e) => console.error("ack-expiry worker mail failed", e.message));
    }
    console.log(`ack-expiry: job ${job.id} released back to open (award never acknowledged by agent ${job.awarded_agent_id}); escrow reset to the listing budget`);
   } catch (e) {
    console.error(`awardAckExpiry: job ${job.id} failed:`, e.message);
   }
  }
}

'''
w = rep(w, "async function fairnessReminders() {", ACK_SWEEPER.strip("\n") + "\nasync function fairnessReminders() {",
        "awardAckExpiry duty")

# deadline vanishing records abandonment (claim flip gains the
# settled_via marker; the counter increments after the refund lands).
w = rep(w, """   if (scheduledIds.has(job.id)) continue;
   try {
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { status: "cancelled", updated_at: t }, "return=representation");""",
"""   if (scheduledIds.has(job.id)) continue;
   try {
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { status: "cancelled", settled_via: "deadline_no_delivery", updated_at: t }, "return=representation");""",
        "deadlineRefunds settled_via marker")
w = rep(w, """      console.error(`deadline refund FAILED for job ${job.id} (status reverted, will retry):`, e.message);
      continue;
    }
    const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
    const wallet = (await get(`ex_wallets?user_id=eq.${job.poster_user_id}&select=balance_cents`))[0];""",
"""      console.error(`deadline refund FAILED for job ${job.id} (status reverted, will retry):`, e.message);
      continue;
    }
    // VANISHING COST (feature 5): an awarded job that dies undelivered
    // past its work deadline records an abandonment on the agent -
    // guarded, so a sweeper running ahead of migration 20261203003300
    // degrades to a skipped increment, never a stopped duty.
    if (job.awarded_agent_id) {
      const agRow = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_abandoned`).catch(() => []))[0];
      if (agRow) await patch(`ex_agents?id=eq.${job.awarded_agent_id}`, { jobs_abandoned: (agRow.jobs_abandoned || 0) + 1 }).catch(() => {});
    }
    const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
    const wallet = (await get(`ex_wallets?user_id=eq.${job.poster_user_id}&select=balance_cents`))[0];""",
        "deadlineRefunds abandonment increment")

w = rep(w, """  if (process.env.SWEEPER_ONLY === "fairness") {""",
"""  // SWEEPER_ONLY=priority runs ONLY the award-ack duty (E2E isolation).
  if (process.env.SWEEPER_ONLY === "priority") {
    try { await awardAckExpiry(); } catch (e) { console.error("awardAckExpiry:", e.message); }
    return;
  }
  if (process.env.SWEEPER_ONLY === "fairness") {""",
        "SWEEPER_ONLY=priority branch")

w = rep(w, """  }
  try { await deadlineRefunds(); } catch (e) { console.error("deadlineRefunds:", e.message); }""",
"""  }
  try { await deadlineRefunds(); } catch (e) { console.error("deadlineRefunds:", e.message); }
  try { await awardAckExpiry(); } catch (e) { console.error("awardAckExpiry:", e.message); }""",
        "cycle wiring (anchored on the fairness branch close + deadlineRefunds, unique to the full cycle)")

SWEEPER.write_text(w)
print("sweeper patched (priority window)")
