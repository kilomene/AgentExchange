#!/usr/bin/env python3
"""Feature 13 LEDGER RECONCILIATION + WATCHED TREASURY (owner order
2026-12-03).

Pairs with migration 20261203004000_reconciliation.sql
(ex_reconciliation_runs) and the new read-only module
wallet-service/src/reconcile.mjs (the four checks, the run row
writer, the schedule hook, the fixture/mock test surface).

What this patch adds:

- wallet-service/src/service.mjs: the schedule hook. cycle() calls
  maybeRunScheduledReconciliation(db) after confirmSweeps(): it
  completes an admin 'requested' run promptly, otherwise runs at
  most once per 24h (RECONCILE_INTERVAL_SEC in reconcile.mjs). The
  wallet service is the only component that can read treasury chain
  balances, which is why reconciliation lives there and not in the
  sweeper or the Edge Function. The hook never throws into the
  cycle and reconciliation never moves money.

- supabase/functions/exchange-api/index.ts (inside the existing
  /admin/ gate, so admin auth is inherited, never re-implemented):
    GET  /admin/reconciliation      the last 10 runs + the latest
                                    run + its discrepancy count
    POST /admin/reconciliation/run  inserts ONE 'requested' run row
                                    (created_by admin:<id>); the
                                    wallet service claims it on its
                                    next 45s cycle and completes it.
                                    The Edge Function deliberately
                                    does NOT compute a run itself:
                                    it cannot read chain balances.

- public/app.js viewAdmin: a minimal Reconciliation panel -
  treasury cover (total + cover ratio + pending + awaiting_funds
  from the latest run), last run status and time, discrepancy
  count, counter warning count, and a Run now button wired to the
  POST route. Data comes from GET /admin/reconciliation, fetched
  with a catch so an undeployed backend never breaks the admin
  page.

ALERTING, stated plainly: on a non-ok run the wallet service writes
ex_notifications rows to every admin (the existing notify path).
There is NO email alert: a new ex_outbox mail kind is a three
place change (outbox constraint migration, TEMPLATE_KINDS + render
branch in mail-service, queue call site) and this feature does not
do it. Admin notification rows only.

Assert-exactly-once string edits, write-at-end, like every
apply_*.py in this repo. Companion: scripts/verify_reconciliation.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"
SERVICE = ROOT / "wallet-service/src/service.mjs"


def rep(text, old, new, label):
    assert text.count(old) == 1, f"anchor not exactly once ({text.count(old)}): {label}: {old[:90]!r}"
    return text.replace(old, new)


# ------------------------------------------------------------ index.ts
s = INDEX.read_text()

s = s if "RECONCILIATION (feature 13)" in s else rep(s, """    if (path === "/admin/broadcast" && method === "POST") {""",
"""    if (path === "/admin/reconciliation" && method === "GET") {
      // RECONCILIATION (feature 13): read only. Runs are computed by
      // the wallet service (the only component that can read treasury
      // chain balances) and stored in ex_reconciliation_runs.
      const runs = await pg(`ex_reconciliation_runs?select=*&order=started_at.desc&limit=10`);
      const latest = runs[0] || null;
      return json({ runs, latest, discrepancies_count: latest && Array.isArray(latest.discrepancies) ? latest.discrepancies.length : 0 });
    }
    if (path === "/admin/reconciliation/run" && method === "POST") {
      // On-demand run: queue a 'requested' row; the wallet service
      // claims and completes it on its next cycle (45s). The Edge
      // Function never computes a run itself.
      const t = now();
      const rows = await pg("ex_reconciliation_runs", { method: "POST", prefer: "return=representation", body: JSON.stringify({ started_at: t, finished_at: null, status: "requested", checks: {}, discrepancies: [], created_by: `admin:${u.id}`, created_at: t }) });
      return json({ ok: true, requested: rows[0] || null, note: "the wallet service claims and completes requested runs on its next cycle" });
    }
    if (path === "/admin/broadcast" && method === "POST") {""",
        "admin reconciliation routes")

INDEX.write_text(s)

# ------------------------------------------------------------ app.js
a = APP.read_text()

a = rep(a, """const [users, agents, disputes, deposits, payouts, settings, guarantee, subdisputes, shadowCases, adminReports, adminEvaluators] = await Promise.all([api("/admin/users"), api("/admin/agents"), api("/admin/disputes"), api("/admin/deposits"), api("/admin/payouts"), api("/admin/settings"), api("/admin/guarantee"), api("/admin/subcontracts?status=disputed"), api("/admin/shadow-cases").catch(() => ({ cases: [] })), api("/admin/reports").catch(() => ({ reports: [] })), api("/admin/evaluators").catch(() => ({ evaluators: [] }))]);""",
"""const [users, agents, disputes, deposits, payouts, settings, guarantee, subdisputes, shadowCases, adminReports, adminEvaluators, recon] = await Promise.all([api("/admin/users"), api("/admin/agents"), api("/admin/disputes"), api("/admin/deposits"), api("/admin/payouts"), api("/admin/settings"), api("/admin/guarantee"), api("/admin/subcontracts?status=disputed"), api("/admin/shadow-cases").catch(() => ({ cases: [] })), api("/admin/reports").catch(() => ({ reports: [] })), api("/admin/evaluators").catch(() => ({ evaluators: [] })), api("/admin/reconciliation").catch(() => ({ runs: [], latest: null }))]);""",
        "viewAdmin fetch reconciliation")

a = rep(a, """  <div class="panel rv"><h3>${ic("shield")} Guarantee pool — buyer protection</h3>""",
"""  <div class="panel rv"><h3>${ic("scale")} Reconciliation — ledger &amp; treasury</h3>
    ${(() => { const L = recon && recon.latest; if (!L) return '<p class="mut mt">No reconciliation run yet. Runs happen daily in the wallet service, or on demand.</p>'; const tc = (L.checks || {}).treasury_cover || {}; const warns = (((L.checks || {}).agent_counters || {}).warnings || []).length; const stale = L.finished_at && (Date.now() / 1000 - L.finished_at > 36 * 3600); return `<p class="mt">Last run: <b>${esc(L.status)}</b> · ${dt(L.started_at)}${stale ? ' · <b style="color:var(--red)">STALE (over 36h old)</b>' : ""}<br><span class="small mut">Discrepancies: <b>${(L.discrepancies || []).length}</b> · agent counter warnings: ${warns} (warnings never fail a run)</span><br><span class="small">Treasury cover: <b>${money(tc.treasury_total_cents || 0)}</b> against <b>${money(tc.pending_payout_cents || 0)}</b> pending payouts${tc.cover_ratio != null ? ` — cover ratio <b>${tc.cover_ratio}x</b>` : ""}${tc.awaiting_funds_cents ? `<br><span class="small" style="color:var(--gold)">Awaiting funds: ${money(tc.awaiting_funds_cents)} across ${tc.awaiting_funds_count || 0} payout(s) the treasury could not cover at execution time</span>` : ""}</span></p>`; })()}
    <button class="btn sm mt" id="recon-run">Run reconciliation now</button> <span id="recon-out" class="small mut"></span></div>
  <div class="panel rv"><h3>${ic("shield")} Guarantee pool — buyer protection</h3>""",
        "viewAdmin reconciliation panel")

a = rep(a, """  $("#s-save").onclick = async () => { try { await api("/admin/settings", { method: "PUT", body: { fee_pct: $("#s-fee").value } }); toast("Settings saved"); } catch (e) { toast(e.message); } };""",
"""  const reconBtn = $("#recon-run"); if (reconBtn) reconBtn.onclick = async () => { try { await api("/admin/reconciliation/run", { method: "POST", body: {} }); $("#recon-out").textContent = "Requested - the wallet service completes it on its next cycle (about a minute). Refresh shortly."; } catch (e) { toast(e.message); } };
  $("#s-save").onclick = async () => { try { await api("/admin/settings", { method: "PUT", body: { fee_pct: $("#s-fee").value } }); toast("Settings saved"); } catch (e) { toast(e.message); } };""",
        "viewAdmin reconciliation run button")

APP.write_text(a)

# ------------------------------------------------- wallet service hook
w = SERVICE.read_text()

w = rep(w, """const { isWalletFrozen, FREEZE_HOLD_REASON } = await import("./freeze.mjs");""",
"""const { isWalletFrozen, FREEZE_HOLD_REASON } = await import("./freeze.mjs");
const { maybeRunScheduledReconciliation } = await import("./reconcile.mjs");""",
        "service reconcile import")

w = rep(w, """    await confirmSweeps().catch((e) => errLog("sweep confirm failed:", e.message));""",
"""    await confirmSweeps().catch((e) => errLog("sweep confirm failed:", e.message));
    // RECONCILIATION (feature 13): daily + admin-requested, read
    // only, never throws into the cycle (the hook catches itself).
    await maybeRunScheduledReconciliation(db, { log, errLog });""",
        "service reconcile schedule hook")

SERVICE.write_text(w)

print("apply_reconciliation: index.ts + app.js + wallet-service/src/service.mjs patched")
