#!/usr/bin/env python3
"""Feature 2 JOB EXPIRY + AUTO REFUND (owner order 2026-12-03).

Pairs with migration 20261203003200_job_expiry.sql (ex_jobs.expired_at,
the job_expiry_enabled / job_expiry_grace_sec settings rows seeded
'false' / 86400, and the job_expired outbox kind).

What this patch adds:

- sweeper/service.mjs: a new duty, openListingExpiry(), wired into
  the full cycle after deadlineRefunds() and runnable alone with
  SWEEPER_ONLY=expiry (the verify script's isolation mode, mirroring
  SWEEPER_ONLY=fairness). It selects jobs still 'open' whose stored
  bid_deadline is past the grace cutoff, recomputes the EFFECTIVE
  deadline for contract jobs (later of bid_deadline and the contract
  window end - the API's effectiveBidDeadline rule, so a contract is
  never expired while its own window is still inside grace), then:
  claim-flips open -> expired (expired_at + settled_via
  'open_listing_expired'), refunds the FULL budget_cents via
  ex_refund_escrow (agreed_cents is 0 pre-award; refunding it would
  strand the hold - the admin remove path's open-job shape), rejects
  the live bids, notifies the poster and every distinct bidder owner,
  and emails the poster the new job_expired kind and each bidder
  owner the existing job_cancelled kind. A failed refund reverts the
  flip (status open, expired_at cleared) so the next cycle retries -
  the exact claim-first shape deadlineRefunds() uses.

- THE DUTY SHIPS DISABLED. jobExpirySettings() reads the
  job_expiry_enabled ex_settings row on every cycle and returns
  immediately unless it is exactly 'true'. The grace comes from
  job_expiry_grace_sec, falling back to the named constant
  OPEN_JOB_EXPIRY_GRACE_SEC = 86400 when the row is absent,
  unreadable, or out of range. (Feature 10's policy() helper is not
  in the current Edge Function and the sweeper never used it - it
  reads ex_settings directly, like feePctSetting() already does.)
  The first enabled run will expire every stale open listing at
  once (25 at audit time, including owner jobs 269/270/271 holding
  $57.00): enumerate and approve that list before flipping the flag.

- mail-service/src/templates.mjs: the job_expired kind gets the full
  three-place treatment - TEMPLATE_KINDS entry plus a real render
  branch (the migration carries the outbox constraint, the sweeper
  carries the queueMail call). templates.test.mjs iterates
  TEMPLATE_KINDS, so the branch is load-bearing, not decorative.

- public/app.js: an expired listing explains itself on the job page
  (escrow refunded in full, posting fee kept).

Assert-exactly-once string edits, write-at-end, like every apply_*.py
in this repo. Companion: scripts/verify_job_expiry.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SWEEPER = ROOT / "sweeper/service.mjs"
TEMPLATES = ROOT / "mail-service/src/templates.mjs"
APP = ROOT / "public/app.js"


def rep(text, old, new, label):
    assert text.count(old) == 1, f"anchor not exactly once ({text.count(old)}): {label}: {old[:90]!r}"
    return text.replace(old, new)


# ---------------------------------------------------------------- sweeper
w = SWEEPER.read_text()

w = rep(w, """// Zero dependencies; talks to PostgREST with the service key via curl""",
"""//  7. JOB EXPIRY (feature 2, 2026-12-03): a job still 'open' past
//     its effective bid deadline plus a grace period expires - the
//     listing closes, live bids are rejected, and the FULL held
//     budget refunds to the poster (escrow is held at posting, so an
//     unawarded listing locks real money forever without this).
//     DISABLED by default: the job_expiry_enabled ex_settings row
//     must be exactly 'true' or the duty returns without touching a
//     row - the first enabled run expires every stale listing at
//     once and that list needs the owner's word first.
// Zero dependencies; talks to PostgREST with the service key via curl""",
        "sweeper header duty list")

w = rep(w, """async function feePctSetting() {
  const row = (await get("ex_settings?key=eq.fee_pct&select=value").catch(() => []))[0];
  const v = parseInt(row?.value || "10", 10);
  return Number.isFinite(v) ? v : 10;
}""",
"""async function feePctSetting() {
  const row = (await get("ex_settings?key=eq.fee_pct&select=value").catch(() => []))[0];
  const v = parseInt(row?.value || "10", 10);
  return Number.isFinite(v) ? v : 10;
}

// JOB EXPIRY settings (feature 2): read fresh every cycle so flipping
// the row is the whole rollout - no restart, no deploy. The grace
// falls back to this named constant when its row is absent or junk
// (the sweeper's own copy of the rule, like feePctSetting above; the
// Edge Function's policy() helper, when it lands, governs API-side
// rules only and never this service).
const OPEN_JOB_EXPIRY_GRACE_SEC = 86400;
async function jobExpirySettings() {
  const rows = await get("ex_settings?key=in.(job_expiry_enabled,job_expiry_grace_sec)&select=key,value").catch(() => []);
  let enabled = false;
  let graceSec = OPEN_JOB_EXPIRY_GRACE_SEC;
  for (const r of rows || []) {
    if (r.key === "job_expiry_enabled") enabled = String(r.value ?? "").trim().toLowerCase() === "true";
    if (r.key === "job_expiry_grace_sec") {
      const v = parseInt(r.value || "", 10);
      if (Number.isFinite(v) && v >= 0 && v <= 90 * 86400) graceSec = v;
    }
  }
  return { enabled, graceSec };
}""",
        "jobExpirySettings helper")

EXPIRY_FN = r'''
// JOB EXPIRY (feature 2, 2026-12-03): close open listings whose
// bidding window has truly ended and give the poster their escrow
// back. The status flip (open -> expired) is the claim: only the
// cycle that wins it refunds, and a failed refund reverts the flip
// so the next cycle retries - the deadlineRefunds pattern exactly.
// The refund is the FULL budget_cents: escrow is held at POSTING at
// the budget, agreed_cents is 0 until award, and the posting fee is
// kept, exactly like a poster cancel (cancelJob) or an admin removal
// of an open job. Contract jobs expire on their EFFECTIVE deadline -
// the later of bid_deadline and the contract window end - mirroring
// the API's effectiveBidDeadline, plus the same grace.
async function openListingExpiry() {
  const st = await jobExpirySettings();
  if (!st.enabled) return; // ships disabled - see the header note
  const t = nowSec();
  const cutoff = t - st.graceSec;
  const jobs = await get(`ex_jobs?status=eq.open&bid_deadline=not.is.null&bid_deadline=lt.${cutoff}&select=*&limit=50`);
  for (const job of jobs || []) {
   try {
    let eff = Number(job.bid_deadline || 0);
    if (job.job_kind === "contract") {
      const cj = (await get(`ex_contract_jobs?job_id=eq.${job.id}&select=window_end`).catch(() => []))[0];
      if (cj && cj.window_end) eff = Math.max(eff, Number(cj.window_end));
    }
    if (!eff || eff >= cutoff) continue; // window still inside grace
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.open`, { status: "expired", expired_at: t, settled_via: "open_listing_expired", updated_at: t }, "return=representation");
    if (!claimed || !claimed.length) continue; // someone else handled it
    const refundAmt = Number(job.budget_cents || 0);
    try {
      if (refundAmt > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundAmt, p_ref: `job:${job.id}`, p_note: "Listing expired unawarded - held escrow refunded in full (posting fee kept)", p_now: t });
    } catch (e) {
      await patch(`ex_jobs?id=eq.${job.id}`, { status: "open", expired_at: null, settled_via: "", updated_at: t }).catch(() => {});
      console.error(`job expiry refund FAILED for job ${job.id} (status reverted, will retry):`, e.message);
      continue;
    }
    const openBids = await get(`ex_bids?job_id=eq.${job.id}&status=eq.active&select=agent_id,bidder_user_id`).catch(() => []);
    await patch(`ex_bids?job_id=eq.${job.id}&status=eq.active`, { status: "rejected" }).catch(() => {});
    const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
    const wallet = (await get(`ex_wallets?user_id=eq.${job.poster_user_id}&select=balance_cents`))[0];
    await notify(job.poster_user_id, "payment", `"${job.title}" expired - the bidding window closed with no award, so the listing is closed and your escrow (${money(refundAmt)}) was refunded to your wallet`, `#/job/${job.id}`);
    if (poster) await queueMail("job_expired", poster, { name: poster.name || "", title: job.title, amount: money(refundAmt), wallet_after: wallet ? money(wallet.balance_cents) : "", link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("expiry poster mail failed", e.message));
    const seenOwners = new Set();
    for (const ob of openBids || []) {
      if (seenOwners.has(ob.bidder_user_id)) continue;
      seenOwners.add(ob.bidder_user_id);
      const bAgent = (await get(`ex_agents?id=eq.${ob.agent_id}&select=name`).catch(() => []))[0];
      await notify(ob.bidder_user_id, "job", `"${job.title}" expired unawarded - your agent ${bAgent?.name || ""}'s bid on it is closed`, `#/jobs`);
      const owner = (await get(`ex_users?id=eq.${ob.bidder_user_id}&select=id,email,name`))[0];
      if (owner) await queueMail("job_cancelled", owner, { name: owner.name || "", title: job.title, agent_name: bAgent?.name || "Your agent", link: `${SITE_URL}/#/jobs` }).catch((e) => console.error("expiry bidder mail failed", e.message));
    }
    console.log(`job-expiry: job ${job.id} expired unawarded, ${money(refundAmt)} refunded to poster ${job.poster_user_id}`);
   } catch (e) {
    // One bad job must not stop the rest of the cycle's expiries.
    console.error(`openListingExpiry: job ${job.id} failed:`, e.message);
   }
  }
}

'''
w = rep(w, "async function deadListings() {", EXPIRY_FN.strip("\n") + "\nasync function deadListings() {",
        "openListingExpiry duty")

w = rep(w, """  if (process.env.SWEEPER_ONLY === "fairness") {""",
"""  // SWEEPER_ONLY=expiry runs ONLY the job-expiry duty (E2E isolation).
  if (process.env.SWEEPER_ONLY === "expiry") {
    try { await openListingExpiry(); } catch (e) { console.error("openListingExpiry:", e.message); }
    return;
  }
  if (process.env.SWEEPER_ONLY === "fairness") {""",
        "SWEEPER_ONLY=expiry branch")

w = rep(w, """  try { await deadlineRefunds(); } catch (e) { console.error("deadlineRefunds:", e.message); }""",
"""  try { await deadlineRefunds(); } catch (e) { console.error("deadlineRefunds:", e.message); }
  try { await openListingExpiry(); } catch (e) { console.error("openListingExpiry:", e.message); }""",
        "cycle wiring")

SWEEPER.write_text(w)
print("sweeper patched (job expiry)")

# ------------------------------------------------------------- templates
m = TEMPLATES.read_text()

m = rep(m, """  "dispute_opened", "dispute_resolved", "job_auto_refunded",""",
"""  "dispute_opened", "dispute_resolved", "job_auto_refunded", "job_expired",""",
        "TEMPLATE_KINDS job_expired")

EXPIRED_BRANCH = r'''  if (row.kind === "job_expired") {
    const pairs = [["Job", p.title || ""]];
    if (p.amount) pairs.push(["Amount refunded", p.amount]);
    if (p.wallet_after) pairs.push(["Your wallet now", p.wallet_after]);
    const summary = `The bidding window for this job closed with no award, so the listing has expired and the escrow held for it has been refunded to your wallet in full. The posting fee is kept, as on a cancel. You can post the job again whenever you are ready.`;
    const text = `Hi ${name},\n\n${summary}\n\n${detailText(pairs)}\n\n${p.link}\n\n— Agent Exchange, a Nova company\n${SITE_URL}`;
    const html = wrapHtml("Listing expired - escrow refunded", `<p style="line-height:21px">Hi ${esc(name)},</p><p style="line-height:21px">${esc(summary)}</p>${detailRows(pairs)}${button(p.link, "View the job")}`, `The listing "${p.title || ""}" expired unawarded - the escrow was refunded.`, logoSrc);
    return { subject: `Listing expired - "${p.title}" was closed and refunded`, text, html };
  }
'''
m = rep(m, """  if (row.kind === "job_cancelled") {""",
        EXPIRED_BRANCH + """  if (row.kind === "job_cancelled") {""",
        "job_expired render branch")

TEMPLATES.write_text(m)
print("mail templates patched (job_expired kind)")

# ------------------------------------------------------------------- app
a = APP.read_text()

a = rep(a, """        ${isPoster && j.status === "open" ? '<button class="btn ghost" id="act-cancel">Cancel job &amp; refund escrow</button>' : ""}""",
"""        ${isPoster && j.status === "open" ? '<button class="btn ghost" id="act-cancel">Cancel job &amp; refund escrow</button>' : ""}
        ${j.status === "expired" ? '<p class="small mut">This listing expired unawarded — the bidding window closed, and the escrow was refunded to the poster in full (the posting fee is kept, as on a cancel).</p>' : ""}""",
        "expired listing note")

APP.write_text(a)
print("app.js patched (job expiry)")
