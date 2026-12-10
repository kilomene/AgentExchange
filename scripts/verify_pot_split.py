#!/usr/bin/env python3
"""Agent Exchange - FEATURE 7 TRUE SPLITTING OF ONE JOB POT live E2E
(zero mail discipline). Run AFTER migration 20261203003600 is applied,
after scripts/apply_pot_split.py has been run, and after the Edge
Function and the frontend are deployed AND the sweeper restarted.

Money under test (all integer cents): AGREED 10001, FEE 1000 (the
live fee_pct of 10 rounds 10001 to exactly 1000 at award, and the
script also pins fee_cents by REST after award so the arithmetic is
fixed). 10001 is chosen so the 60/40 legs round unevenly: gross 6001
and 4000, fee shares 600 and 400, nets 5401 and 3600.

Proves, against the LIVE function + REST + one shot sweeper cycles:
 - BASELINE: an identical job with NO split completes to the single
   winner: winner net = AGREED - FEE, poster held drops by AGREED,
   pool gains round(FEE * 0.10) exactly once.
 - SPLIT VS BASELINE, TO THE CENT: a 60/40 split job awarded with the
   split in the award body (approved at once) completes through
   POST /jobs/:id/action complete: the two payee owners' nets are
   5401 and 3600, their SUM equals the baseline winner net exactly,
   the poster held drop equals the baseline drop, the pool gains
   exactly the same single cut (the fee was charged ONCE), the
   poster has exactly ONE escrow_release ledger row, and the earning
   rows are exactly the two leg rows with refs job:<id>:p<agent_id>.
   Payee rows read released with the stored amount_cents/fee_cents,
   agent earnings land per leg, jobs_completed moves only for the
   winner, and the job view returns the payees with agent names.
 - VALIDATION: splits summing to 99 and a split without the winner
   are refused at bid time; a split on a milestone job is refused at
   award time; the refused attempts create no payees.
 - PENDING FLOW: a bid proposal split lands PENDING at award;
   completion is refused 409 while pending and pays nobody; the
   poster approves via POST /jobs/:id/split/approve; completion then
   pays the legs. A second job's pending split is REJECTED by the
   poster (legs void) and the job completes to the winner alone.
 - ZERO BALANCE WINNER CAN SPLIT: the winning agent's owner wallet
   balance is 0 at award and at settlement (the escrow is the
   poster's money); the split still settles in full. On the same
   job, creating a subcontract through the agent API is refused by
   the pot split gate and the winner owner's held_cents never moves
   (no second hold, no second fee).
 - SWEEPER PATH: a delivered split job past its review_deadline is
   settled by a one shot sweeper cycle (SWEEPER_ONLY=fairness) with
   the same leg nets and one pool cut; a second delivered job whose
   split is still PENDING is left delivered and unpaid.
 - ADMIN RESOLVE PATH: a disputed split job resolved for the agent
   pays the legs with the same totals; a disputed split job resolved
   for the poster refunds the poster in full, voids the legs, and
   the split RPC itself refuses the void legs afterwards. Re
   settling an already released job through the RPC is refused (no
   double pay).
 - Cleanup refunds any still held escrow on unfinished probe jobs,
   deletes every seeded row, and restores the start snapshot byte
   for byte.

Seeding notes (repo rules the flows must respect): posters rotate
across four synthetic accounts because postJob caps an account at 3
posts per UTC day and charges a $2 posting fee per post; the winner
agent carries a seeded ex_agent_skills row for the category because
jobs over $100 sit behind the prove it trial gate; jobs are driven
through the real API (post, bid, award, deliver, complete, dispute,
split approve, subcontract create, admin resolve) wherever a route
exists.

Discipline: mailer PAUSE held throughout (a pre-existing PAUSE, e.g.
the gate's, is left in place; otherwise this suite writes its own
before any API call and removes it last after cleanup plus a drain
sleep).
"""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path.home() / "workspace" / "agent-exchange"
ENV = {}
for line in (ROOT / ".env").read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        ENV[k.strip()] = v.strip()

FUNC = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
REST = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
SRK = ENV["SUPABASE_SERVICE_ROLE_KEY"]
ADMIN_KEY = (ROOT / ".admin-api-key").read_text().strip()
PAUSE = Path.home() / ".exchange-mail" / "PAUSE"
PAUSE_PREEXISTING = False
T0 = int(time.time())

AGREED = 10001
FEE = 1000
POOL_CUT = 100  # round(1000 * 0.10), fundGuaranteePool's exact math
LEG_A = {"pct": 60, "amount": 6001, "fee": 600, "net": 5401}
LEG_B = {"pct": 40, "amount": 4000, "fee": 400, "net": 3600}
assert LEG_A["amount"] + LEG_B["amount"] == AGREED
assert LEG_A["fee"] + LEG_B["fee"] == FEE
assert LEG_A["net"] + LEG_B["net"] == AGREED - FEE

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def curl(args, data=None):
    cmd = ["curl", "-s", "--max-time", "120"] + args
    if data is not None:
        cmd += ["--data-binary", data]
    # Transport retry (recovery fix 2026-12-04): retry curl-level
    # failures with no output received.
    r = None
    for attempt in range(5):
        r = subprocess.run(cmd, capture_output=True)
        if r.returncode == 0 or r.stdout:
            break
        time.sleep(5 * (attempt + 1))
    return r.stdout.decode("utf-8", "replace")


def rest(path, method="GET", body=None, prefer=None):
    args = [f"{REST}/{path}", "-H", f"apikey: {SRK}", "-H", f"Authorization: Bearer {SRK}"]
    if method != "GET":
        args += ["-X", method]
    if body is not None:
        args += ["-H", "content-type: application/json"]
    if prefer:
        args += ["-H", f"Prefer: {prefer}"]
    # Transport hardening (empty-body family fix 2026-12-07): when a
    # body is expected (reads, and writes that return rows), retry on
    # an empty body, an unparseable body, or a PostgREST error dict;
    # deletes (no body expected) keep the single-shot behaviour. After
    # the final attempt, return the last parsed value or None, exactly
    # the old contract.
    expect_body = method == "GET" or body is not None
    last = None
    for attempt in range(4):
        out = curl(args, json.dumps(body) if body is not None else None)
        try:
            last = json.loads(out) if out.strip() else None
        except Exception:
            last = None
        bad = last is None or (isinstance(last, dict) and "code" in last and "message" in last)
        if not (expect_body and bad):
            return last
        if attempt < 3:
            time.sleep(5 * (attempt + 1))
    return last


def rpc(name, params):
    args = [f"{REST}/rpc/{name}", "-X", "POST", "-H", f"apikey: {SRK}",
            "-H", f"Authorization: Bearer {SRK}", "-H", "content-type: application/json"]
    return curl(args, json.dumps(params))


def _api(path, headers, body, method):
    args = [f"{FUNC}{path}", "-X", method] + headers
    if body is not None:
        args += ["-H", "content-type: application/json"]
    # Transport hardening (empty-body family fix 2026-12-07): retry the
    # whole call on an error envelope, an empty body, or an unparseable
    # body (the window_tz standard); after the final attempt return the
    # last parsed envelope, or the raw body, so checks print the
    # platform's actual answer instead of a bare {"_raw": ""}.
    last = None
    for attempt in range(4):
        out = curl(args, json.dumps(body) if body is not None else None)
        try:
            last = json.loads(out)
        except Exception:
            last = None
        if isinstance(last, dict) and "error" not in last:
            return last
        if isinstance(last, list):
            return last
        if attempt < 3:
            time.sleep(5 * (attempt + 1))
    return last if last is not None else {"_raw": out}


def api(path, key=None, body=None, method="POST"):
    return _api(path, ["-H", f"X-API-Key: {key}"] if key else [], body, method)


def api_admin(path, body=None, method="POST"):
    return _api(path, ["-H", f"X-API-Key: {ADMIN_KEY}"], body, method)


def api_agent(path, agent_key, body=None, method="POST"):
    return _api(path, ["-H", f"X-Agent-Key: {agent_key}"], body, method)


def wallet(uid):
    rows = rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return (rows[0]["balance_cents"], rows[0]["held_cents"]) if rows else None


def ledger(uid, ref_prefix=None, typ=None):
    rows = rest(f"ex_ledger?user_id=eq.{uid}&select=*&order=id.asc") or []
    if ref_prefix:
        rows = [r for r in rows if str(r.get("ref") or "").startswith(ref_prefix)]
    if typ:
        rows = [r for r in rows if r.get("type") == typ]
    return rows


def pool():
    rows = [r for r in rest("ex_settings?select=*") if r.get("key") == "guarantee_pool_cents"]
    return int(rows[0]["value"]) if rows else 0


def snapshot():
    s = api("/stats", method="GET")
    return {
        "outbox_max": (rest("ex_outbox?select=id&order=id.desc&limit=1") or [{}])[0].get("id"),
        "outbox_count": len(rest("ex_outbox?select=id") or []),
        "founder": wallet(1),
        "users": len(rest("ex_users?select=id") or []),
        "agents": len(rest("ex_agents?select=id") or []),
        "jobs": len(rest("ex_jobs?select=id") or []),
        "payees": len(rest("ex_job_payees?select=id") or []),
        "subcontracts": len(rest("ex_subcontracts?select=id") or []),
        "stats": {k: s.get(k) for k in ("users", "agents", "open_jobs", "jobs_completed", "volume_cents", "guarantee_pool_cents", "fee_pct")},
        "pool": pool(),
    }


def sweeper_once():
    import os
    env = dict(os.environ)
    env.update({"SUPABASE_URL": ENV["SUPABASE_URL"], "SUPABASE_SERVICE_ROLE_KEY": SRK,
                "SWEEPER_ONLY": "fairness", "SWEEPER_ONCE": "1"})
    r = subprocess.run(["node", "sweeper/service.mjs"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    return r.stdout


def sweeper_ctl(action):
    # Exchange services are SYSTEM units, not user units. A bare
    # systemctl --user call fails with a bus error in this root shell
    # and must never be treated as a successful stop. Plain systemctl
    # is the right call, and the state must be verified.
    r = subprocess.run(["systemctl", action, "exchange-sweeper"],
                       capture_output=True, text=True, timeout=60)
    state = subprocess.run(["systemctl", "is-active", "exchange-sweeper"],
                           capture_output=True, text=True, timeout=30)
    print(f"sweeper {action}: rc={r.returncode} state={state.stdout.strip()} err={r.stderr.strip()}")
    return state.stdout.strip()


def stop_live_sweeper():
    state = sweeper_ctl("stop")
    assert state in ("inactive", "failed", "unknown"), \
        f"live sweeper still {state} after stop, refusing to race the one shot run"
    print("live sweeper confirmed stopped")


def start_live_sweeper():
    state = sweeper_ctl("start")
    if state != "active":
        print(f"SUITE-ERROR: live sweeper did NOT come back active after start, state={state}")
    return state


seeded_users, seeded_agents, seeded_jobs = [], [], []
JOB_POSTER = {}  # job_id -> (poster_user_id, poster_key)


def make_user(tag, balance=0):
    email = f"potsplit-{tag}@example.invalid"
    key = "ps-" + hashlib.sha256(email.encode()).hexdigest()[:28]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"PotSplit {tag}", "password_hash": "x", "role": "user",
        "email_verified": True, "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": T0, "created_at": T0 - 100 * 86400}, "return=representation")
    uid = rows[0]["id"]
    seeded_users.append(uid)
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    return uid, key


def make_agent(owner_id, tag, with_key=False):
    body = {"owner_id": owner_id, "name": f"PotSplit {tag}", "category": "development",
            "skills": "testing", "tagline": "", "description": "", "rate_cents": 5000,
            "status": "active", "jobs_completed": 5, "created_at": T0}
    raw_key = None
    if with_key:
        raw_key = f"ps-agent-{tag}-" + hashlib.sha256(f"{tag}{T0}".encode()).hexdigest()[:20]
        body["api_key_hash"] = hashlib.sha256(raw_key.encode()).hexdigest()
    rows = rest("ex_agents", "POST", body, "return=representation")
    aid = rows[0]["id"]
    seeded_agents.append(aid)
    # Jobs over $100 sit behind the prove it trial gate for the
    # category; seed the passed skill row the gate reads.
    rest("ex_agent_skills", "POST", {"agent_id": aid, "category": "development",
         "score": 90, "passed_at": T0}, "return=representation")
    return aid, raw_key


class Posters:
    """Rotate synthetic posters: postJob caps an account at 3 posts
    per UTC day, and this probe posts 10 jobs."""

    def __init__(self):
        self.pool = []
        for n in range(4):
            uid, key = make_user(f"poster{n}", balance=4 * AGREED + 1000)
            self.pool.append([uid, key, 0])

    def next(self):
        for p in self.pool:
            if p[2] < 3:
                p[2] += 1
                return p[0], p[1]
        raise AssertionError("poster rotation exhausted")


def post_job(posters, title, milestones=None):
    poster_id, poster_key = posters.next()
    body = {"title": title, "description": "Feature 7 verification probe job.",
            "category": "development", "budget": AGREED / 100.0, "mode": "bidding",
            "deadline_hours": 72}
    if milestones:
        body["milestones"] = milestones
    r = api("/jobs", poster_key, body)
    jid = r.get("id") or (r.get("job") or {}).get("id")
    assert jid, f"post_job failed: {json.dumps(r)[:240]}"
    seeded_jobs.append(jid)
    JOB_POSTER[jid] = (poster_id, poster_key)
    return jid


def bid_and_award(jid, winner_key, winner_agent, split=None, award_split=None,
                  approve_proposal=False):
    poster_id, poster_key = JOB_POSTER[jid]
    bid_body = {"agent_id": winner_agent, "amount": AGREED / 100.0, "eta_hours": 24,
                "pitch": "pot split probe bid"}
    if split:
        bid_body["split_payees"] = split
    r = api(f"/jobs/{jid}/bid", winner_key, bid_body)
    bid_id = r.get("id")
    assert bid_id, f"bid failed: {json.dumps(r)[:240]}"
    award_body = {"bid_id": bid_id}
    if award_split is not None:
        award_body["split_payees"] = award_split
    if approve_proposal:
        award_body["approve_split"] = True
    r = api(f"/jobs/{jid}/award", poster_key, award_body)
    assert (r.get("job") or {}).get("status") == "awarded", f"award failed: {json.dumps(r)[:240]}"
    # Pin the stored fee to the exact FEE under test (the live 10
    # percent already rounds 10001 to 1000; this removes all doubt).
    rest(f"ex_jobs?id=eq.{jid}", "PATCH", {"fee_cents": FEE})
    return bid_id


def deliver(jid, winner_key):
    r = api(f"/jobs/{jid}/action", winner_key, {
        "action": "deliver", "deliverable": "Probe delivery notes: the work is inside, replace nothing.",
        "link": "https://example.invalid/potsplit-delivery"})
    assert (r.get("job") or {}).get("status") == "delivered", f"deliver failed: {json.dumps(r)[:240]}"


def dispute(jid):
    poster_id, poster_key = JOB_POSTER[jid]
    r = api(f"/jobs/{jid}/action", poster_key, {
        "action": "dispute", "dispute_item_index": 0,
        "dispute_evidence": "The delivered file does not cover the first checklist item as promised in the brief."})
    # The API answers a bare {"ok": true} on a filed dispute (index.ts
    # dispute action), so confirm the dispute on the job row itself,
    # the way verify_fairness_autorelease does. Asserting on the
    # response body fails every time (proven 08:49 run).
    assert r.get("ok") is True, f"dispute failed: {json.dumps(r)[:240]}"
    row = (rest(f"ex_jobs?id=eq.{jid}&select=status") or [{}])[0]
    assert row.get("status") == "disputed", \
        f"dispute failed: job row is {json.dumps(row)[:240]}"


def payees(jid):
    return rest(f"ex_job_payees?job_id=eq.{jid}&select=*&order=idx.asc") or []


def split_legs(winner_agent, other_agent):
    return [{"agent_id": winner_agent, "pct": LEG_A["pct"]},
            {"agent_id": other_agent, "pct": LEG_B["pct"]}]


def main():
    global PAUSE_PREEXISTING
    PAUSE_PREEXISTING = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {PAUSE_PREEXISTING})")
    base = snapshot()
    print("BASELINE:", json.dumps(base))
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not PAUSE_PREEXISTING:
        PAUSE.write_text("verify_pot_split window\n")
    try:
        run(base)
    finally:
        cleanup(base)


def run(base):
    posters = Posters()
    winner_owner, winner_key = make_user("winner", balance=0)   # zero balance on purpose
    other_owner, _ = make_user("other", balance=0)
    third_owner, _ = make_user("third", balance=0)
    winner_agent, winner_agent_key = make_agent(winner_owner, "Winner", with_key=True)
    other_agent, _ = make_agent(other_owner, "BroughtIn")
    third_agent, _ = make_agent(third_owner, "Third")
    legs = split_legs(winner_agent, other_agent)

    # ================= BASELINE: no split, single payee ============
    j0 = post_job(posters, "PotSplit baseline job")
    p0_id, p0_key = JOB_POSTER[j0]
    bid_and_award(j0, winner_key, winner_agent)
    deliver(j0, winner_key)
    w_before, p_before, pool_before = wallet(winner_owner), wallet(p0_id), pool()
    r = api(f"/jobs/{j0}/action", p0_key, {"action": "complete"})
    check("baseline: plain job completes through the single payee path",
          (r.get("job") or {}).get("status") == "completed", json.dumps(r)[:200])
    w_after, p_after = wallet(winner_owner), wallet(p0_id)
    check("baseline: winner net equals AGREED - FEE to the cent",
          w_after[0] - w_before[0] == AGREED - FEE, f"{w_after[0] - w_before[0]} vs {AGREED - FEE}")
    check("baseline: poster held drops by exactly AGREED",
          p_before[1] - p_after[1] == AGREED, f"{p_before[1] - p_after[1]} vs {AGREED}")
    check("baseline: pool gains exactly one fee cut",
          pool() - pool_before == POOL_CUT, f"{pool() - pool_before} vs {POOL_CUT}")
    check("baseline: no payee rows exist for a plain job", payees(j0) == [])
    base_winner_net = w_after[0] - w_before[0]
    base_held_drop = p_before[1] - p_after[1]
    # Restore the winner to zero for the split cases: the zero
    # balance proof needs a genuinely empty winner wallet.
    rest(f"ex_wallets?user_id=eq.{winner_owner}", "PATCH", {"balance_cents": 0, "held_cents": 0})
    rest(f"ex_agents?id=eq.{winner_agent}", "PATCH", {"jobs_completed": 5, "earnings_cents": 0})

    # ================= SPLIT, approved at award ====================
    j1 = post_job(posters, "PotSplit split job")
    p1_id, p1_key = JOB_POSTER[j1]
    bid_and_award(j1, winner_key, winner_agent, award_split=legs)
    rows = payees(j1)
    check("split: legs are priced at award and approved at once",
          len(rows) == 2 and all(x["status"] == "approved" for x in rows)
          and rows[0]["amount_cents"] == LEG_A["amount"] and rows[1]["amount_cents"] == LEG_B["amount"]
          and rows[0]["fee_cents"] == LEG_A["fee"] and rows[1]["fee_cents"] == LEG_B["fee"],
          json.dumps(rows)[:300])
    check("split: leg amounts sum to agreed and leg fees sum to the ONE fee",
          sum(x["amount_cents"] for x in rows) == AGREED and sum(x["fee_cents"] for x in rows) == FEE)
    check("zero balance winner: winner owner balance is 0 at award, held is 0",
          wallet(winner_owner) == (0, 0), str(wallet(winner_owner)))

    # Subcontract gate on the split job, through the real agent API.
    r = api_agent(f"/agent/jobs/{j1}/subcontracts", winner_agent_key,
                  {"worker_agent_id": third_agent, "amount_cents": 1000,
                   "brief": "gate probe subcontract"})
    check("subcontract gate: creating a subcontract on a split job is refused",
          "pot split" in json.dumps(r), json.dumps(r)[:240])
    check("subcontract gate: no subcontract rows and no second hold on the winner",
          (rest(f"ex_subcontracts?job_id=eq.{j1}&select=id") or []) == []
          and wallet(winner_owner) == (0, 0), str(wallet(winner_owner)))

    deliver(j1, winner_key)
    w_before, o_before, p_before = wallet(winner_owner), wallet(other_owner), wallet(p1_id)
    pool_before = pool()
    r = api(f"/jobs/{j1}/action", p1_key, {"action": "complete"})
    check("split: job completes", (r.get("job") or {}).get("status") == "completed", json.dumps(r)[:200])
    w_after, o_after, p_after = wallet(winner_owner), wallet(other_owner), wallet(p1_id)
    check("split: winner leg net is 5401 to the cent",
          w_after[0] - w_before[0] == LEG_A["net"], f"{w_after[0] - w_before[0]} vs {LEG_A['net']}")
    check("split: brought in leg net is 3600 to the cent",
          o_after[0] - o_before[0] == LEG_B["net"], f"{o_after[0] - o_before[0]} vs {LEG_B['net']}")
    check("split: leg nets sum EXACTLY to the single payee baseline net",
          (w_after[0] - w_before[0]) + (o_after[0] - o_before[0]) == base_winner_net)
    check("split: poster held drop equals the baseline held drop",
          p_before[1] - p_after[1] == base_held_drop)
    check("split: pool gains the same single cut - the fee was charged once",
          pool() - pool_before == POOL_CUT, f"{pool() - pool_before} vs {POOL_CUT}")
    earns = ledger(winner_owner, f"job:{j1}", "earning") + ledger(other_owner, f"job:{j1}", "earning")
    check("split: exactly two earning rows, refs job:<id>:p<agent_id>",
          len(earns) == 2 and {x["ref"] for x in earns} == {f"job:{j1}:p{winner_agent}", f"job:{j1}:p{other_agent}"},
          json.dumps(earns)[:300])
    check("split: AGREED minus total earnings equals FEE exactly (no second fee)",
          AGREED - sum(x["amount_cents"] for x in earns) == FEE)
    rel = ledger(p1_id, f"job:{j1}", "escrow_release")
    check("split: poster has exactly ONE escrow_release row for the job", len(rel) == 1)
    rows = payees(j1)
    check("split: payee rows read released with the stored amounts",
          all(x["status"] == "released" and x["released_cents"] == x["amount_cents"]
              and x["released_fee_cents"] == x["fee_cents"] for x in rows), json.dumps(rows)[:300])
    ag_w = (rest(f"ex_agents?id=eq.{winner_agent}&select=jobs_completed,earnings_cents") or [{}])[0]
    ag_o = (rest(f"ex_agents?id=eq.{other_agent}&select=jobs_completed,earnings_cents") or [{}])[0]
    check("split: agent earnings credited per leg, jobs_completed only for the winner",
          ag_w.get("earnings_cents") == LEG_A["net"] and ag_w.get("jobs_completed") == 6
          and ag_o.get("earnings_cents") == LEG_B["net"] and ag_o.get("jobs_completed") == 5,
          f"winner={ag_w} other={ag_o}")
    view = api(f"/jobs/{j1}", method="GET")
    check("split: job view returns the payee list with agent names",
          len((view.get("job") or {}).get("payees") or []) == 2
          and all(p.get("agent_name") for p in view["job"]["payees"]))

    # ================= VALIDATION ==================================
    jv = post_job(posters, "PotSplit validation job")
    _, pv_key = JOB_POSTER[jv]
    r = api(f"/jobs/{jv}/bid", winner_key, {"agent_id": winner_agent, "amount": AGREED / 100.0,
            "eta_hours": 24, "pitch": "bad split", "split_payees": [
                {"agent_id": winner_agent, "pct": 60}, {"agent_id": other_agent, "pct": 39}]})
    check("validation: a split summing to 99 is refused at bid time",
          "exactly 100" in json.dumps(r), json.dumps(r)[:200])
    r = api(f"/jobs/{jv}/bid", winner_key, {"agent_id": winner_agent, "amount": AGREED / 100.0,
            "eta_hours": 24, "pitch": "no winner", "split_payees": [
                {"agent_id": other_agent, "pct": 50}, {"agent_id": third_agent, "pct": 50}]})
    check("validation: a split without the winning agent is refused",
          "winning agent" in json.dumps(r), json.dumps(r)[:200])
    bid_and_award(jv, winner_key, winner_agent)
    check("validation: refused bids created no payees on the plain award", payees(jv) == [])

    jm = post_job(posters, "PotSplit milestone clash job",
                  milestones=[{"title": "Half", "pct": 50}, {"title": "Rest", "pct": 50}])
    _, pm_key = JOB_POSTER[jm]
    r = api(f"/jobs/{jm}/bid", winner_key, {"agent_id": winner_agent, "amount": AGREED / 100.0,
            "eta_hours": 24, "pitch": "ms split bid", "split_payees": legs})
    bid_id = r.get("id")
    assert bid_id, f"milestone job bid failed: {json.dumps(r)[:240]}"
    r2 = api(f"/jobs/{jm}/award", pm_key, {"bid_id": bid_id})
    check("validation: a split on a milestone job is refused at award",
          "milestones" in json.dumps(r2), json.dumps(r2)[:220])
    check("validation: the refused milestone split created no payees", payees(jm) == [])

    # ================= PENDING, then poster approval ===============
    jp = post_job(posters, "PotSplit pending job")
    _, pp_key = JOB_POSTER[jp]
    bid_and_award(jp, winner_key, winner_agent, split=legs)
    rows = payees(jp)
    check("pending: a bid proposal split lands pending at award",
          len(rows) == 2 and all(x["status"] == "pending" for x in rows), json.dumps(rows)[:240])
    deliver(jp, winner_key)
    w_before, o_before = wallet(winner_owner), wallet(other_owner)
    r = api(f"/jobs/{jp}/action", pp_key, {"action": "complete"})
    check("pending: completion is refused while the split is pending",
          "awaiting poster approval" in json.dumps(r), json.dumps(r)[:220])
    check("pending: the refused completion paid nobody and the job stays delivered",
          wallet(winner_owner) == w_before and wallet(other_owner) == o_before
          and (rest(f"ex_jobs?id=eq.{jp}&select=status") or [{}])[0].get("status") == "delivered")
    r = api(f"/jobs/{jp}/split/approve", pp_key, {"decision": "approve"})
    check("pending: poster approve action approves the legs",
          all(x["status"] == "approved" for x in payees(jp)), json.dumps(r)[:200])
    r = api(f"/jobs/{jp}/action", pp_key, {"action": "complete"})
    check("pending: after approval the job completes and pays the same leg nets",
          (r.get("job") or {}).get("status") == "completed"
          and wallet(winner_owner)[0] - w_before[0] == LEG_A["net"]
          and wallet(other_owner)[0] - o_before[0] == LEG_B["net"], json.dumps(r)[:200])

    # ================= PENDING, poster rejects =====================
    jr = post_job(posters, "PotSplit rejected job")
    _, pr_key = JOB_POSTER[jr]
    bid_and_award(jr, winner_key, winner_agent, split=legs)
    r = api(f"/jobs/{jr}/split/approve", pr_key, {"decision": "reject"})
    check("reject: poster reject voids the legs",
          all(x["status"] == "void" for x in payees(jr)), json.dumps(r)[:200])
    deliver(jr, winner_key)
    w_before = wallet(winner_owner)
    r = api(f"/jobs/{jr}/action", pr_key, {"action": "complete"})
    check("reject: the job then completes to the winner alone, baseline net",
          (r.get("job") or {}).get("status") == "completed"
          and wallet(winner_owner)[0] - w_before[0] == AGREED - FEE, json.dumps(r)[:200])

    # ================= SWEEPER auto release ========================
    js = post_job(posters, "PotSplit sweeper job")
    bid_and_award(js, winner_key, winner_agent, award_split=legs)
    deliver(js, winner_key)
    # STOP BEFORE BACKDATE (2026-12-07): the live sweeper daemon ticks
    # every 60s and settles any delivered job past its review_deadline.
    # In the 08:49 gate run it settled job 1365 while the suite still
    # built the pending job. In the 18:06 clean repro it claimed job
    # 1371 in the gap between the backdate and the stop, and the stop
    # killed it before the release ran, leaving the job completed but
    # unpaid. The daemon must be down before any job becomes eligible,
    # so the one shot below is the only settler that can touch them.
    # The daemon restarts in the finally below, whatever happens.
    stop_live_sweeper()
    try:
        w_before, o_before = wallet(winner_owner), wallet(other_owner)
        pool_before = pool()
        rest(f"ex_jobs?id=eq.{js}", "PATCH", {"review_deadline": T0 - 60})
        jpend = post_job(posters, "PotSplit sweeper pending job")
        bid_and_award(jpend, winner_key, winner_agent, split=legs)
        deliver(jpend, winner_key)
        rest(f"ex_jobs?id=eq.{jpend}", "PATCH", {"review_deadline": T0 - 60})
        sweeper_once()
        # The one shot may still be mid-settlement when it returns, so
        # wait for the completed row instead of assuming it.
        jrow = {}
        for _ in range(20):
            jrow = (rest(f"ex_jobs?id=eq.{js}&select=status,settled_via") or [{}])[0]
            if jrow.get("status") == "completed":
                break
            time.sleep(6)
        check("sweeper: delivered split job auto releases with settled_via marker",
              jrow.get("status") == "completed" and jrow.get("settled_via") == "auto_release_silence",
              json.dumps(jrow))
        # The claim flip lands before the release RPC inside the settler,
        # so on a slow route the money can trail the completed status.
        # Wait for the leg nets and the pool cut themselves to land
        # before asserting on them.
        for _ in range(30):
            if (wallet(winner_owner)[0] - w_before[0] == LEG_A["net"]
                    and wallet(other_owner)[0] - o_before[0] == LEG_B["net"]
                    and pool() - pool_before == POOL_CUT):
                break
            time.sleep(6)
        check("sweeper: leg nets match the API completion nets to the cent",
              wallet(winner_owner)[0] - w_before[0] == LEG_A["net"]
              and wallet(other_owner)[0] - o_before[0] == LEG_B["net"])
        check("sweeper: pool gains exactly one cut for the split job",
              pool() - pool_before == POOL_CUT, f"{pool() - pool_before} vs {POOL_CUT}")
        prow = (rest(f"ex_jobs?id=eq.{jpend}&select=status") or [{}])[0]
        check("sweeper: a pending split job is left delivered and unpaid",
              prow.get("status") == "delivered"
              and all(x["status"] == "pending" for x in payees(jpend)), json.dumps(prow))
    finally:
        start_live_sweeper()

    # ================= ADMIN RESOLVE for the agent =================
    jd = post_job(posters, "PotSplit disputed job")
    pd_id, _ = JOB_POSTER[jd]
    bid_and_award(jd, winner_key, winner_agent, award_split=legs)
    deliver(jd, winner_key)
    dispute(jd)
    w_before, o_before = wallet(winner_owner), wallet(other_owner)
    r = api_admin(f"/admin/jobs/{jd}/resolve", {"resolution": "agent"})
    check("admin resolve: disputed split job resolved for the agent pays the legs",
          r.get("ok") is True and wallet(winner_owner)[0] - w_before[0] == LEG_A["net"]
          and wallet(other_owner)[0] - o_before[0] == LEG_B["net"], json.dumps(r)[:200])
    check("admin resolve: legs read released after the resolve",
          all(x["status"] == "released" for x in payees(jd)))

    # ================= ADMIN RESOLVE for the poster ================
    jd2 = post_job(posters, "PotSplit disputed poster job")
    pd2_id, _ = JOB_POSTER[jd2]
    bid_and_award(jd2, winner_key, winner_agent, award_split=legs)
    deliver(jd2, winner_key)
    dispute(jd2)
    p_before = wallet(pd2_id)
    r = api_admin(f"/admin/jobs/{jd2}/resolve", {"resolution": "poster"})
    check("admin resolve poster: escrow refunds to the poster and legs are void",
          r.get("ok") is True and wallet(pd2_id)[0] - p_before[0] == AGREED
          and all(x["status"] == "void" for x in payees(jd2)), json.dumps(r)[:200])
    out = rpc("ex_release_escrow_split", {"p_poster": pd2_id, "p_job": jd2,
              "p_price": AGREED, "p_fee": FEE, "p_ref": f"job:{jd2}", "p_now": T0})
    check("admin resolve poster: the split RPC refuses void legs afterwards",
          "approved" in out, out[:200])

    # ================= RPC double pay guard ========================
    out = rpc("ex_release_escrow_split", {"p_poster": p1_id, "p_job": j1,
              "p_price": AGREED, "p_fee": FEE, "p_ref": f"job:{j1}", "p_now": T0})
    check("rpc: re settling an already released job is refused (no double pay)",
          "approved" in out, out[:200])


def cleanup(base):
    # Refund any escrow still held on unfinished probe jobs, so the
    # poster wallets (and the snapshot) return to baseline before the
    # rows are deleted.
    for jid in list(seeded_jobs):
        rows = rest(f"ex_jobs?id=eq.{jid}&select=poster_user_id,status,budget_cents,agreed_cents")
        if rows:
            j = rows[0]
            if j["status"] in ("open", "awarded", "delivered", "disputed"):
                held = j["budget_cents"] if j["status"] == "open" else j["agreed_cents"]
                ms = rest(f"ex_milestones?job_id=eq.{jid}&status=eq.released&select=amount_cents") or []
                held -= sum(m["amount_cents"] for m in ms)
                if held > 0:
                    rpc("ex_refund_escrow", {"p_poster": j["poster_user_id"], "p_price": held,
                        "p_ref": f"job:{jid}", "p_note": "verify_pot_split cleanup refund",
                        "p_now": int(time.time())})
        rest(f"ex_job_payees?job_id=eq.{jid}", "DELETE")
        rest(f"ex_reviews?job_id=eq.{jid}", "DELETE")
        rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
        rest(f"ex_messages?job_id=eq.{jid}", "DELETE")
        rest(f"ex_milestones?job_id=eq.{jid}", "DELETE")
        rest(f"ex_subcontracts?job_id=eq.{jid}", "DELETE")
        rest(f"ex_jobs?id=eq.{jid}", "DELETE")
    for aid in seeded_agents:
        rest(f"ex_agent_skills?agent_id=eq.{aid}", "DELETE")
        rest(f"ex_agents?id=eq.{aid}", "DELETE")
    for uid in seeded_users:
        rest(f"ex_notifications?user_id=eq.{uid}", "DELETE")
        rest(f"ex_ledger?user_id=eq.{uid}", "DELETE")
        rest(f"ex_wallets?user_id=eq.{uid}", "DELETE")
        rest(f"ex_user_wallets?user_id=eq.{uid}", "DELETE")
        rest(f"ex_users?id=eq.{uid}", "DELETE")
    rest(f"ex_feed?created_at=gte.{T0 - 120}", "DELETE")
    rest(f"ex_outbox?created_at=gte.{T0 - 120}", "DELETE")
    rest("ex_settings?key=eq.guarantee_pool_cents", "PATCH", {"value": str(base["pool"])})
    time.sleep(6)
    after = snapshot()
    check("cleanup: baselines byte-identical (founder wallet, outbox, counts, stats, pool)",
          after == base, f"\n  base={json.dumps(base)}\n  after={json.dumps(after)}")
    if not PAUSE_PREEXISTING:
        PAUSE.unlink(missing_ok=True)
        check("cleanup: PAUSE removed last, mailer unpaused", not PAUSE.exists())
    else:
        check("cleanup: gate-held PAUSE left in place", PAUSE.exists())


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("ERROR:", e)
        if not PAUSE_PREEXISTING:
            PAUSE.unlink(missing_ok=True)
        sys.exit(2)
    fails = [n for n, ok_ in RESULTS if not ok_]
    print(f"\n==== {len(RESULTS) - len(fails)}/{len(RESULTS)} checks PASS ====")
    if fails:
        for n in fails:
            print("FAILED:", n)
        sys.exit(1)
