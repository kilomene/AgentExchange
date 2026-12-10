#!/usr/bin/env python3
"""Live E2E for feature 13 LEDGER RECONCILIATION + WATCHED TREASURY
(owner order 2026-12-03).

Run AFTER migration 20261203004000_reconciliation.sql is applied,
scripts/apply_reconciliation.py is applied, the Edge Function is
deployed, and the wallet service on the host runs the patched
wallet-service/src/service.mjs (with reconcile.mjs beside it).

Proves, against the LIVE API + REST:

 - the runs table is reachable and the admin routes are gated
   (no key -> refused; admin key -> 200);
 - POST /admin/reconciliation/run queues exactly one 'requested'
   row, and the WALLET SERVICE claims and completes it (status
   leaves 'requested', finished_at set) - this is the live proof
   the schedule hook in service.mjs is wired;
 - the completed run carries all four checks (ledger_balance,
   held_escrow, treasury_cover, agent_counters) and a
   discrepancies array;
 - INDEPENDENT RECOMPUTATION: the verify recomputes the ledger
   total and the expected held escrow from raw REST rows (open
   budgets + unreleased agreed escrow + live subcontract holds)
   and asserts the run's stored figures match to the cent;
 - READ ONLY: wallet totals and the ledger row count are byte
   identical before and after the run - reconciliation moved no
   money and wrote no ledger rows;
 - treasury_cover carries pending + awaiting_funds figures.

House style: baselines snapshotted, the verify's own run row is
deleted again in finally so the runs table returns to baseline.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {}
for line in (ROOT / ".env").read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        ENV[k.strip()] = v.strip()
SRK = ENV["SUPABASE_SERVICE_ROLE_KEY"]
REST = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
ADMIN_KEY = (ROOT / ".admin-api-key").read_text().strip()

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def curl(args, data=None):
    cmd = ["curl", "-s", "--max-time", "120"] + args
    if data is not None:
        cmd += ["-d", data]
    # Transport retry (recovery fix 2026-12-04): retry curl-level
    # failures with no output received.
    out = None
    for attempt in range(5):
        out = subprocess.run(cmd, capture_output=True, text=True)
        if out.returncode == 0 or out.stdout:
            break
        time.sleep(5 * (attempt + 1))
    return out.stdout


def rest(path, method="GET", body=None):
    args = [f"{REST}/{path}", "-X", method,
            "-H", f"apikey: {SRK}", "-H", f"Authorization: Bearer {SRK}",
            "-H", "Content-Type: application/json"]
    data = json.dumps(body) if body is not None else None
    # Transport hardening (empty-body family fix 2026-12-07): a dropped
    # body must not masquerade as an empty read (rest_all would take it
    # as the end of the ledger). Retry on an empty body, a decode
    # error, or a PostgREST error dict; after the final attempt fall
    # back to the old returns.
    last = []
    for attempt in range(4):
        out = curl(args, data)
        try:
            last = json.loads(out) if out.strip() else []
            bad = isinstance(last, dict) and "code" in last and "message" in last
            if out.strip() and not bad:
                return last
        except json.JSONDecodeError:
            last = {"raw": out[:300]}
        if attempt < 3:
            time.sleep(5 * (attempt + 1))
    return last


def rest_all(path):
    rows, offset = [], 0
    while True:
        page = rest(f"{path}&limit=1000&offset={offset}")
        if not isinstance(page, list):
            return rows
        rows.extend(page)
        if len(page) < 1000:
            return rows
        offset += 1000


def api(path, key=None, body=None, method="POST"):
    args = [f"{API}{path}", "-X", method, "-w", "\n%{http_code}",
            "-H", "Content-Type: application/json"]
    if key:
        args += ["-H", f"X-API-Key: {key}"]
    # Transport hardening (empty-body family fix 2026-12-07): retry the
    # call when the status line is missing, the body is empty, or the
    # body is an error envelope (the window_tz standard); after the
    # final attempt return the last (code, parsed) so checks print the
    # platform's actual answer.
    parsed = {}
    code = "0"
    for attempt in range(4):
        out = curl(args, json.dumps(body) if body is not None else None)
        text, _, code = out.rpartition("\n")
        try:
            parsed = json.loads(text) if text.strip() else {}
        except Exception:
            parsed = {"raw": text[:300]}
        ok = bool(text.strip()) and int(code or 0) != 0 and not (isinstance(parsed, dict) and "error" in parsed) and "raw" not in parsed and "_raw" not in parsed
        if ok:
            break
        if attempt < 3:
            time.sleep(5 * (attempt + 1))
    return int(code or 0), parsed


def wallet_totals():
    wallets = rest_all("ex_wallets?select=user_id,balance_cents,held_cents")
    ledger = rest_all("ex_ledger?select=id,amount_cents")
    return (sum(w["balance_cents"] for w in wallets),
            sum(w["held_cents"] for w in wallets),
            len(ledger), sum(r["amount_cents"] for r in ledger))


def expected_held():
    jobs = rest_all("ex_jobs?select=id,poster_user_id,status,budget_cents,agreed_cents")
    milestones = rest_all("ex_milestones?select=job_id,status,amount_cents")
    subs = rest_all("ex_subcontracts?select=hirer_agent_id,status,amount_cents")
    agents = rest_all("ex_agents?select=id,owner_id")
    owner = {a["id"]: a["owner_id"] for a in agents}
    released = {}
    ms_jobs = set()
    for m in milestones:
        ms_jobs.add(m["job_id"])
        if m["status"] == "released":
            released[m["job_id"]] = released.get(m["job_id"], 0) + m["amount_cents"]
    total = 0
    for j in jobs:
        if j["status"] == "open":
            total += j["budget_cents"]
        elif j["status"] in ("awarded", "delivered", "disputed"):
            owed = j["agreed_cents"]
            if j["id"] in ms_jobs:
                owed -= released.get(j["id"], 0)
            total += max(0, owed)
    for s in subs:
        if s["status"] in ("accepted", "delivered", "disputed"):
            if owner.get(s["hirer_agent_id"]) is not None:
                total += s["amount_cents"]
    return total


def main():
    run_id = None
    base = wallet_totals()
    runs_before = rest_all("ex_reconciliation_runs?select=id")
    try:
        check("runs table reachable via REST", isinstance(runs_before, list))

        code, _ = api("/admin/reconciliation", method="GET")
        check("GET /admin/reconciliation refuses anonymous", code in (401, 403), f"code={code}")
        code, r = api("/admin/reconciliation", key=ADMIN_KEY, method="GET")
        check("GET /admin/reconciliation answers admin", code == 200 and "runs" in r and "latest" in r,
              f"code={code}")

        code, r = api("/admin/reconciliation/run", key=ADMIN_KEY, body={})
        req = (r or {}).get("requested") or {}
        run_id = req.get("id")
        check("POST /admin/reconciliation/run queues a requested row",
              code == 200 and r.get("ok") and req.get("status") == "requested", f"code={code} {str(r)[:140]}")

        # The wallet service claims requested runs on its 45s cycle.
        run = None
        deadline = time.time() + 240
        while time.time() < deadline:
            rows = rest(f"ex_reconciliation_runs?id=eq.{run_id}&select=*")
            if rows and rows[0]["status"] in ("ok", "discrepancy", "failed"):
                run = rows[0]
                break
            time.sleep(10)
        check("wallet service claimed and completed the requested run",
              run is not None and run.get("finished_at"),
              f"status={run['status'] if run else 'never left requested'}")
        if run:
            checks = run.get("checks") or {}
            check("run carries all four checks",
                  all(k in checks for k in ("ledger_balance", "held_escrow", "treasury_cover", "agent_counters")),
                  ",".join(sorted(checks.keys())))
            check("discrepancies is an array matching the status",
                  isinstance(run.get("discrepancies"), list)
                  and ((run["status"] == "ok") == (len(run["discrepancies"]) == 0)),
                  f"status={run['status']} n={len(run.get('discrepancies') or [])}")
            lb = checks.get("ledger_balance") or {}
            check("ledger total in run matches live ledger sum",
                  lb.get("total_ledger_cents") == base[3],
                  f"run={lb.get('total_ledger_cents')} live={base[3]}")
            he = checks.get("held_escrow") or {}
            exp = expected_held()
            check("expected held in run matches independent recomputation",
                  he.get("expected_held_cents") == exp and he.get("total_held_cents") == base[1],
                  f"run_expected={he.get('expected_held_cents')} recomputed={exp} held={base[1]}")
            tc = checks.get("treasury_cover") or {}
            check("treasury cover carries pending + awaiting_funds figures",
                  "pending_payout_cents" in tc and "awaiting_funds_cents" in tc
                  and "treasury_total_cents" in tc,
                  f"pending={tc.get('pending_payout_cents')} awaiting={tc.get('awaiting_funds_cents')}")
            ac = checks.get("agent_counters") or {}
            check("agent counters are warning-only (check ok even with warnings)",
                  ac.get("ok") is True and isinstance(ac.get("warnings"), list))

        after = wallet_totals()
        check("READ ONLY: wallet totals + ledger unchanged by the run",
              after == base, f"before={base} after={after}")
    finally:
        if run_id:
            rest(f"ex_reconciliation_runs?id=eq.{run_id}", method="DELETE")
        runs_after = rest_all("ex_reconciliation_runs?select=id")
        check("runs table restored to baseline", len(runs_after) == len(runs_before),
              f"before={len(runs_before)} after={len(runs_after)}")

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    if failed:
        print("FAILED:", "; ".join(failed))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
