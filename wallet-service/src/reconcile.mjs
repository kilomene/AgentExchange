// Agent Exchange reconciliation (feature 13, owner order 2026-12-03).
//
// READ ONLY against money. This module proves, on a schedule and on
// admin demand, that four things agree, writes ONE row per run to
// ex_reconciliation_runs, and alerts admins (notification rows only -
// no mail kind, see the migration header) when they do not. It never
// calls an ex_* money RPC and never patches a wallet, job, milestone,
// subcontract or payout row.
//
// ------------------------------------------------------------------
// LEDGER SEMANTICS (derived from supabase/schema.sql + the money
// RPCs as amended by migration 20261026001500_fixall.sql, and cited
// at every use below):
//
// ex_wallets(user_id, balance_cents, held_cents) - schema.sql:21-25.
// ex_ledger(user_id, type, amount_cents, balance_after, ref, note,
// created_at) - schema.sql:27-37. balance_after is the wallet's
// balance_cents AFTER the row's own movement; held_cents is never
// represented in balance_after.
//
// Every money movement writes ledger rows whose amount_cents is
// EXACTLY the delta to balance_cents (never to held_cents):
//   ex_hold_escrow (schema.sql:198-209): balance -= amount,
//     held += amount, row amount = -amount,
//     balance_after = old balance - amount.
//   ex_release_escrow (schema.sql:211-226, fixall version identical
//     in ledger shape): poster held -= price, poster row
//     'escrow_release' amount = 0 (poster balance unchanged); seller
//     balance += price - fee, seller row 'earning'
//     amount = price - fee. The platform fee is retained by the
//     platform: it leaves the seller's credit, it is NOT debited
//     from any user wallet and has no ledger row of its own.
//   ex_refund_escrow (schema.sql:228-238): poster held -= price,
//     balance += price, row 'refund' amount = +price.
//   ex_move_balance (schema.sql:240-249): balance += amount, row of
//     the caller's type with amount = amount. This is the funnel for
//     deposits ('deposit', incl. chain deposits via
//     ex_credit_chain_deposit, migration 20261023000100), payout
//     debits ('payout', -amount at REQUEST time - index.ts
//     requestPayout), posting fees ('posting_fee'), admin credits
//     ('admin_credit'), fines, forfeiture and guarantee rows.
//   ex_release_escrow_split (migration 20261203003600): same shape -
//     poster 'escrow_release' amount 0, one 'earning' row per payee
//     leg of (leg amount - leg fee).
//   ex_pool_adjust (schema.sql:251-262): moves NO wallet money and
//     writes NO ledger row. The guarantee pool is an earmark counter
//     in ex_settings, so it is excluded from every sum here.
//
// CONSEQUENCE (check a): for every user, from a zero starting
// balance at wallet creation (walletOf, index.ts:259-269 creates
// the row at 0/0), balance_cents == sum(ex_ledger.amount_cents),
// and the newest ledger row's balance_after == balance_cents.
// ------------------------------------------------------------------

export const RECONCILE_INTERVAL_SEC = 86400; // daily

const sum = (rows, f) => rows.reduce((a, r) => a + (Number(f(r)) || 0), 0);

// ----------------------------------------------------------------
// Pure computation. dataset = { wallets, ledger, jobs, milestones,
// subcontracts, agents, payouts } (plain row arrays, DB column
// names); treasuryCentsByAsset = { BTC: cents, ETH: cents, ... }
// already converted from chain raw units by the caller.
// ----------------------------------------------------------------
export function computeReconciliation(dataset, treasuryCentsByAsset = {}) {
  const wallets = dataset.wallets || [];
  const ledger = dataset.ledger || [];
  const jobs = dataset.jobs || [];
  const milestones = dataset.milestones || [];
  const subcontracts = dataset.subcontracts || [];
  const agents = dataset.agents || [];
  const payouts = dataset.payouts || [];
  const discrepancies = [];

  // ---- (a) wallet balance == ledger sum, per user ----------------
  const ledgerByUser = new Map();
  for (const row of ledger) {
    const list = ledgerByUser.get(row.user_id) || [];
    list.push(row);
    ledgerByUser.set(row.user_id, list);
  }
  let ledgerDriftUsers = 0;
  for (const w of wallets) {
    const rows = (ledgerByUser.get(w.user_id) || []).slice().sort((x, y) =>
      (Number(x.created_at) - Number(y.created_at)) || (Number(x.id || 0) - Number(y.id || 0)));
    const expected = sum(rows, (r) => r.amount_cents);
    const actual = Number(w.balance_cents) || 0;
    const lastAfter = rows.length ? Number(rows[rows.length - 1].balance_after) : null;
    if (expected !== actual || (lastAfter !== null && lastAfter !== actual)) {
      ledgerDriftUsers += 1;
      discrepancies.push({
        check: "ledger_balance", user_id: w.user_id,
        expected_cents: expected, actual_cents: actual,
        delta_cents: actual - expected,
        last_balance_after: lastAfter,
        detail: "balance_cents must equal sum(ex_ledger.amount_cents) and the newest row balance_after (schema.sql money RPCs)",
      });
    }
  }
  // Ledger rows for a user with no wallet row are drift too.
  for (const [userId, rows] of ledgerByUser) {
    if (!wallets.some((w) => w.user_id === userId) && sum(rows, (r) => r.amount_cents) !== 0) {
      ledgerDriftUsers += 1;
      discrepancies.push({
        check: "ledger_balance", user_id: userId,
        expected_cents: sum(rows, (r) => r.amount_cents), actual_cents: 0,
        delta_cents: -sum(rows, (r) => r.amount_cents), last_balance_after: null,
        detail: "ledger rows exist but no ex_wallets row",
      });
    }
  }

  // ---- (b) held_cents == escrow still owed ------------------------
  // Owed formula, derived state by state from the code:
  // JOBS (hold taken in postJob, index.ts postJob: ex_hold_escrow of
  // the full budget_cents at posting):
  //   open                                  -> budget_cents
  //     (agreed_cents is 0 pre-award; audit-money.md section 2)
  //   awarded | delivered | disputed        -> agreed_cents, because
  //     awardJob reprices the hold to the agreed price (top-up hold
  //     when the winning bid is above budget; refund + re-hold at
  //     the agreed price when below). MINUS, on milestone jobs, the
  //     sum of amount_cents of milestones in status 'released'
  //     (releasedMilestoneSum, index.ts:3188-3191; each release calls
  //     ex_release_escrow for exactly that milestone's amount).
  //     'disputed' is included: a dispute moves no escrow until an
  //     admin resolve, evaluator verdict or the sweeper default
  //     settles the remainder.
  //   completed | cancelled | expired | refunded | removed | any
  //     other terminal status                 -> 0
  // SUBCONTRACTS (a SECOND hold, from the HIRER agent's owner
  // wallet, at acceptance only - acceptSubcontract calls
  // ex_hold_escrow with ref sub:<id>; createSubcontract holds
  // nothing while 'offered'):
  //   accepted | delivered | disputed       -> amount_cents
  //   offered | declined | cancelled | completed -> 0
  //     (completion releases via ex_release_escrow, dispute-for-
  //     hirer refunds via ex_refund_escrow, cancel of an accepted
  //     subcontract refunds - index.ts subcontract routes and
  //     POST /admin/subcontracts/:id/resolve)
  const releasedByJob = new Map();
  for (const m of milestones) {
    if (m.status === "released") {
      releasedByJob.set(m.job_id, (releasedByJob.get(m.job_id) || 0) + (Number(m.amount_cents) || 0));
    }
  }
  const jobsWithMilestones = new Set(milestones.map((m) => m.job_id));
  const ownerOfAgent = new Map(agents.map((a) => [a.id, a.owner_id]));
  const expectedHeldByUser = new Map();
  const addHeld = (userId, cents) => {
    if (userId == null) return;
    expectedHeldByUser.set(userId, (expectedHeldByUser.get(userId) || 0) + cents);
  };
  for (const j of jobs) {
    if (j.status === "open") addHeld(j.poster_user_id, Number(j.budget_cents) || 0);
    else if (["awarded", "delivered", "disputed"].includes(j.status)) {
      let owed = Number(j.agreed_cents) || 0;
      if (jobsWithMilestones.has(j.id)) owed -= releasedByJob.get(j.id) || 0;
      addHeld(j.poster_user_id, Math.max(0, owed));
    }
  }
  for (const s of subcontracts) {
    if (["accepted", "delivered", "disputed"].includes(s.status)) {
      addHeld(ownerOfAgent.get(s.hirer_agent_id), Number(s.amount_cents) || 0);
    }
  }
  let heldMismatchUsers = 0;
  let totalHeldActual = 0;
  let totalHeldExpected = 0;
  const walletIds = new Set(wallets.map((w) => w.user_id));
  for (const w of wallets) {
    const expected = expectedHeldByUser.get(w.user_id) || 0;
    const actual = Number(w.held_cents) || 0;
    totalHeldActual += actual;
    totalHeldExpected += expected;
    if (expected !== actual) {
      heldMismatchUsers += 1;
      discrepancies.push({
        check: "held_escrow", user_id: w.user_id,
        expected_cents: expected, actual_cents: actual,
        delta_cents: actual - expected,
        detail: "held_cents must equal open budgets + unreleased agreed escrow + live subcontract holds for this user",
      });
    }
  }
  for (const [userId, expected] of expectedHeldByUser) {
    if (!walletIds.has(userId) && expected !== 0) {
      heldMismatchUsers += 1;
      totalHeldExpected += expected;
      discrepancies.push({
        check: "held_escrow", user_id: userId,
        expected_cents: expected, actual_cents: 0, delta_cents: -expected,
        detail: "escrow owed but no ex_wallets row",
      });
    }
  }

  // ---- (c) treasury cover -----------------------------------------
  // Outstanding payout liabilities: every ex_payouts row still in
  // status 'pending'. The user's balance was already debited at
  // request time (requestPayout -> ex_move_balance -amount), so a
  // pending payout is money the platform owes out the door. The
  // wallet service parks a payout as execution_status =
  // 'awaiting_funds' when the treasury chain balance cannot cover
  // it (service.mjs executePayouts); those rows are a SUBSET of
  // pending, reported separately, never double counted.
  const pending = payouts.filter((p) => p.status === "pending");
  const awaiting = pending.filter((p) => p.execution_status === "awaiting_funds");
  const pendingByAsset = {};
  for (const p of pending) {
    const asset = p.asset || "USDT";
    pendingByAsset[asset] = (pendingByAsset[asset] || 0) + (Number(p.amount_cents) || 0);
  }
  const treasuryTotal = Object.values(treasuryCentsByAsset).reduce((a, v) => a + (Number(v) || 0), 0);
  const pendingTotal = sum(pending, (p) => p.amount_cents);
  const perAsset = {};
  for (const asset of new Set([...Object.keys(pendingByAsset), ...Object.keys(treasuryCentsByAsset)])) {
    const have = Number(treasuryCentsByAsset[asset]) || 0;
    const owe = pendingByAsset[asset] || 0;
    perAsset[asset] = { treasury_cents: have, pending_cents: owe, covered: have >= owe };
    if (have < owe) {
      discrepancies.push({
        check: "treasury_cover", asset,
        expected_cents: owe, actual_cents: have, delta_cents: have - owe,
        detail: "treasury chain balance for this asset is below its pending payout liabilities",
      });
    }
  }

  // ---- (d) agent counters (WARNING ONLY, never a discrepancy) -----
  // jobs_completed is incremented by hand at every settlement site
  // (completeJob, completeContractJob, finalizeMilestoneJob, admin
  // job resolve, the sweeper completion duties - and ALSO
  // completeSubcontract and admin subcontract resolve for the
  // subcontract worker). Expected value is therefore:
  //   count(ex_jobs status='completed' with awarded_agent_id = a)
  // + count(ex_subcontracts status='completed' with
  //         worker_agent_id = a)
  // Drift here is cosmetic (leaderboard / trust inputs), so it is a
  // warning inside the check, never a run discrepancy.
  const completedJobsByAgent = new Map();
  for (const j of jobs) {
    if (j.status === "completed" && j.awarded_agent_id != null) {
      completedJobsByAgent.set(j.awarded_agent_id, (completedJobsByAgent.get(j.awarded_agent_id) || 0) + 1);
    }
  }
  const completedSubsByAgent = new Map();
  for (const s of subcontracts) {
    if (s.status === "completed") {
      completedSubsByAgent.set(s.worker_agent_id, (completedSubsByAgent.get(s.worker_agent_id) || 0) + 1);
    }
  }
  const counterWarnings = [];
  for (const a of agents) {
    const expected = (completedJobsByAgent.get(a.id) || 0) + (completedSubsByAgent.get(a.id) || 0);
    if (expected !== (Number(a.jobs_completed) || 0)) {
      counterWarnings.push({ agent_id: a.id, recorded: Number(a.jobs_completed) || 0, expected });
    }
  }

  const checks = {
    ledger_balance: {
      ok: ledgerDriftUsers === 0,
      users_checked: wallets.length,
      drift_users: ledgerDriftUsers,
      total_balance_cents: sum(wallets, (w) => w.balance_cents),
      total_ledger_cents: sum(ledger, (r) => r.amount_cents),
    },
    held_escrow: {
      ok: heldMismatchUsers === 0,
      users_checked: wallets.length,
      mismatch_users: heldMismatchUsers,
      total_held_cents: totalHeldActual,
      expected_held_cents: totalHeldExpected,
    },
    treasury_cover: {
      ok: !discrepancies.some((d) => d.check === "treasury_cover"),
      treasury_cents_by_asset: treasuryCentsByAsset,
      treasury_total_cents: treasuryTotal,
      pending_payout_cents: pendingTotal,
      awaiting_funds_cents: sum(awaiting, (p) => p.amount_cents),
      awaiting_funds_count: awaiting.length,
      pending_by_asset: pendingByAsset,
      per_asset: perAsset,
      cover_ratio: pendingTotal > 0 ? Math.round((treasuryTotal / pendingTotal) * 10000) / 10000 : null,
    },
    agent_counters: {
      ok: true, // warning only by design
      warnings: counterWarnings,
      agents_checked: agents.length,
    },
  };
  return { status: discrepancies.length ? "discrepancy" : "ok", checks, discrepancies };
}

// ----------------------------------------------------------------
// DB access (SupabaseAdmin from ./supabase.mjs: list / insert /
// patch / notify). Reads are paged: PostgREST silently caps a
// response, so every table is walked with limit + offset.
// ----------------------------------------------------------------
async function listAll(db, base) {
  const out = [];
  const PAGE = 1000;
  for (let offset = 0; ; offset += PAGE) {
    const rows = await db.list(`${base}${base.includes("?") ? "&" : "?"}limit=${PAGE}&offset=${offset}`);
    out.push(...(rows || []));
    if (!rows || rows.length < PAGE) return out;
  }
}

export async function fetchDataset(db) {
  const [wallets, ledger, jobs, milestones, subcontracts, agents, payouts] = await Promise.all([
    listAll(db, "ex_wallets?select=user_id,balance_cents,held_cents&order=user_id.asc"),
    listAll(db, "ex_ledger?select=id,user_id,amount_cents,balance_after,created_at&order=id.asc"),
    listAll(db, "ex_jobs?select=id,poster_user_id,status,budget_cents,agreed_cents,awarded_agent_id&order=id.asc"),
    listAll(db, "ex_milestones?select=id,job_id,status,amount_cents&order=id.asc"),
    listAll(db, "ex_subcontracts?select=id,job_id,hirer_agent_id,worker_agent_id,status,amount_cents&order=id.asc"),
    listAll(db, "ex_agents?select=id,owner_id,jobs_completed&order=id.asc"),
    listAll(db, "ex_payouts?select=id,user_id,amount_cents,asset,status,execution_status&order=id.asc"),
  ]);
  return { wallets, ledger, jobs, milestones, subcontracts, agents, payouts };
}

// Chain balances for the treasury, converted to USD cents with the
// wallet service's own exact conversion (prices.mjs: half-up on the
// way in). Injectable for tests; the default reads the live chains
// through chains.mjs exactly like executePayouts does (BTC uses the
// confirmed UTXO balance, the same figure the payout cover check
// uses in service.mjs).
export async function defaultTreasuryCents(db) {
  const chains = await import("./chains.mjs");
  const { ASSETS } = chains;
  const { rawToUsdCents, getUsdRate } = await import("./prices.mjs");
  const rows = await db.list("ex_treasury?select=btc_address,evm_address&limit=1");
  const treasury = rows?.[0];
  if (!treasury) return {};
  const out = {};
  const btcRaw = await chains.btcConfirmedUtxoBalance(treasury.btc_address);
  out.BTC = rawToUsdCents(btcRaw.toString(), ASSETS.BTC.decimals, await getUsdRate("BTC"));
  const ethRaw = await chains.evmNativeBalance(treasury.evm_address);
  out.ETH = rawToUsdCents(ethRaw.toString(), ASSETS.ETH.decimals, await getUsdRate("ETH"));
  for (const asset of ["USDT", "USDC"]) {
    const raw = await chains.evmTokenBalance(ASSETS[asset].contract, treasury.evm_address);
    out[asset] = rawToUsdCents(raw.toString(), ASSETS[asset].decimals, "1");
  }
  return out;
}

const nowSec = () => Math.floor(Date.now() / 1000);

// Run one reconciliation and persist exactly one run row (or claim
// and complete the given 'requested' row). Alerts admins with
// notification rows when the run is not ok. No mail is queued: no
// reconciliation mail kind exists (see migration header).
export async function runReconciliation(db, { createdBy = "schedule", requestedRunId = null, treasuryCents = null, log = console.log } = {}) {
  const started = nowSec();
  let runId = requestedRunId;
  if (runId) {
    const claimed = await db.patch(`ex_reconciliation_runs?id=eq.${runId}&status=eq.requested`, { status: "running", started_at: started });
    if (!claimed?.length) return null; // someone else claimed it
  } else {
    const rows = await db.insert("ex_reconciliation_runs", {
      started_at: started, finished_at: null, status: "running",
      checks: {}, discrepancies: [], created_by: createdBy, created_at: started,
    });
    runId = rows?.[0]?.id;
  }
  try {
    const dataset = await fetchDataset(db);
    const treasury = treasuryCents ?? (await defaultTreasuryCents(db));
    const result = computeReconciliation(dataset, treasury);
    await db.patch(`ex_reconciliation_runs?id=eq.${runId}`, {
      status: result.status, finished_at: nowSec(),
      checks: result.checks, discrepancies: result.discrepancies,
    });
    if (result.status !== "ok") {
      const admins = await db.list("ex_users?role=eq.admin&select=id").catch(() => []);
      for (const a of admins || []) {
        await db.notify(a.id, "reconciliation",
          `Reconciliation run ${runId} found ${result.discrepancies.length} discrepanc${result.discrepancies.length === 1 ? "y" : "ies"} - see Admin > Reconciliation.`,
          "#/admin").catch(() => {});
      }
    }
    log(`reconciliation run ${runId}: ${result.status} (${result.discrepancies.length} discrepancies, ${result.checks.agent_counters.warnings.length} counter warnings)`);
    return { runId, ...result };
  } catch (e) {
    await db.patch(`ex_reconciliation_runs?id=eq.${runId}`, {
      status: "failed", finished_at: nowSec(),
      discrepancies: [{ check: "run", detail: String(e.message || e).slice(0, 500) }],
    }).catch(() => {});
    throw e;
  }
}

// Schedule hook for the wallet service cycle: run at most once per
// RECONCILE_INTERVAL_SEC, and promptly when an admin has requested
// a run (a 'requested' row exists). Never throws into the cycle.
export async function maybeRunScheduledReconciliation(db, { log = console.log, errLog = console.error } = {}) {
  try {
    const requested = await db.list("ex_reconciliation_runs?status=eq.requested&select=id&order=started_at.asc&limit=1").catch(() => []);
    if (requested?.length) {
      return await runReconciliation(db, { createdBy: "admin", requestedRunId: requested[0].id, log });
    }
    const last = await db.list("ex_reconciliation_runs?status=in.(ok,discrepancy,failed)&select=finished_at&order=finished_at.desc&limit=1").catch(() => []);
    const lastFinished = Number(last?.[0]?.finished_at || 0);
    if (nowSec() - lastFinished >= RECONCILE_INTERVAL_SEC) {
      return await runReconciliation(db, { createdBy: "schedule", log });
    }
    return null;
  } catch (e) {
    errLog("reconciliation failed:", e.message);
    return null;
  }
}

// ----------------------------------------------------------------
// CLI:
//   node reconcile.mjs --fixture <file.json>   pure compute against
//     a fixture dataset ({...dataset, treasury_cents_by_asset}),
//     prints the report JSON, writes nothing, touches no network.
//   node reconcile.mjs --once                  one real run against
//     the configured database (used by hand / by verify scripts).
// ----------------------------------------------------------------
if (import.meta.url === `file://${process.argv[1]}`) {
  const args = process.argv.slice(2);
  if (args[0] === "--fixture" && args[1]) {
    const { readFileSync } = await import("node:fs");
    const fixture = JSON.parse(readFileSync(args[1], "utf8"));
    const { treasury_cents_by_asset: treasury, ...dataset } = fixture;
    const result = computeReconciliation(dataset, treasury || {});
    console.log(JSON.stringify({ status: result.status, checks: result.checks, discrepancies: result.discrepancies }, null, 2));
  } else if (args[0] === "--once") {
    const { SupabaseAdmin } = await import("./supabase.mjs");
    const db = new SupabaseAdmin();
    await runReconciliation(db, { createdBy: "manual" });
  } else {
    console.error("usage: reconcile.mjs --fixture <file.json> | --once");
    process.exit(2);
  }
}
