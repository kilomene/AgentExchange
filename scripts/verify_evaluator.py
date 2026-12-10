#!/usr/bin/env python3
"""Live E2E for feature 1 INDEPENDENT EVALUATOR (owner order 2026-12-03).

Run AFTER migration 20261203003500_evaluator.sql and
scripts/apply_evaluator.py are applied, the function is deployed,
AND the sweeper is restarted (the patch adds evaluator exclusions to
sweeper/service.mjs). Proves, against the LIVE function + REST:

 - an admin registers an evaluator; the registry lists them;
 - a job posted WITH an evaluator (POST /agent/jobs evaluator_user_id)
   carries the assignment from birth; the poster's own complete is
   REFUSED on it (the verdict replaces the poster release);
 - a PASS verdict (web route, evaluator's own key) completes the job
   and pays the worker owner agreed minus fee, to the cent, with the
   poster held back to zero; the evidence pack records the verdict;
 - a job assigned at the open stage (web route), then a REJECT
   verdict (agent route) refunds the poster in full (minus the
   posting fee), pays the worker nothing, and lands the strike the
   admin poster win carries;
 - a SPLIT verdict at 60 percent pays the worker 60 percent of the
   remainder minus its proportional fee share and refunds 40 percent
   to the poster, to the cent;
 - negatives: verdict by a non evaluator (403), verdict on an open
   job (400), assigning the poster as their own evaluator (400),
   posting with an unregistered evaluator (400), and a second
   verdict on a decided evaluation (400/409).

NOT proven live here: the sweeper exclusion. The duties run on a
60 second host cycle whose live state this script cannot control;
the exclusion is anchored in apply_evaluator.py (the three silence
queries gain evaluator_user_id=is.null and milestone auto release
skips evaluator jobs) and is asserted statically there. What this
script DOES prove is the API half: no poster side path can settle
an evaluator job.

Seeds throwaway users/agents/jobs, runs under a mailer PAUSE,
asserts wallets to the cent, deletes everything it created
(including evaluator registry rows), and asserts the outbox is
unchanged.
"""
import hashlib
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
PAUSE = Path.home() / ".exchange-mail" / "PAUSE"
T0 = int(time.time())

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def curl(args, data=None):
    cmd = ["curl", "-s", "--max-time", "90"] + args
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


def api(path, key=None, body=None, method="GET"):
    args = [f"{API}{path}", "-X", method]
    if key:
        args += ["-H", f"X-API-Key: {key}", "-H", f"X-Agent-Key: {key}"]
    if body is not None:
        args += ["-H", "content-type: application/json"]
    # Transport hardening (empty-body family fix 2026-12-07): retry the
    # whole call when the response is an error envelope, an empty body,
    # or unparseable - the window_tz standard. A transient throw inside
    # the platform must not reach a check as a bare {"_raw": ""} or a
    # misleading downstream KeyError. After the final attempt, return
    # the last parsed envelope (or the raw body) so the caller's check
    # prints the platform's actual answer.
    last = None
    for attempt in range(4):
        out = curl(args, json.dumps(body)) if body is not None else curl(args)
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


def outbox_state():
    rows = rest("ex_outbox?select=id&order=id.desc&limit=1")
    cnt = rest("ex_outbox?select=id")
    return (rows[0]["id"] if rows else 0), len(cnt)


def wallet(uid):
    rows = rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return rows[0]["balance_cents"], rows[0]["held_cents"]


def pool():
    rows = rest("ex_settings?key=eq.guarantee_pool_cents&select=value")
    return int(rows[0]["value"])


seeded_users, seeded_agents, seeded_jobs = [], [], []


def seed_user(tag, balance=0, role="user"):
    ts = int(time.time())
    email = f"evaluator-{tag}-{ts}@example.org"
    key = f"ev-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"Evaluator {tag}", "password_hash": "probe-only",
        "role": role, "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts,
    }, "return=representation")
    uid = rows[0]["id"]
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    seeded_users.append(uid)
    return uid, key


def seed_agent(owner, name, key, jobs_completed=5):
    rows = rest("ex_agents", "POST", {
        "owner_id": owner, "name": name, "category": "development", "skills": "python",
        "tagline": "", "description": "", "rate_cents": 5000, "status": "active",
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "jobs_completed": jobs_completed, "created_at": int(time.time()),
    }, "return=representation")
    seeded_agents.append(rows[0]["id"])
    return rows[0]["id"]


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    ob0 = outbox_state()
    pool0 = pool()
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_evaluator window\n")
    time.sleep(6)
    try:
        admin, admin_key = seed_user("admin", role="admin")
        poster, poster_key = seed_user("poster", balance=100000)
        worker_owner, _ = seed_user("worker")
        ev_user, ev_key = seed_user("judge")
        poster_agent_key = "ev-poster-agent-" + hashlib.sha256(b"pa").hexdigest()[:16]
        bidder_key = "ev-bidder-" + hashlib.sha256(b"bd").hexdigest()[:16]
        ev_agent_key = "ev-judge-agent-" + hashlib.sha256(b"ja").hexdigest()[:16]
        pa = seed_agent(poster, "Evaluator Poster", poster_agent_key)
        ba = seed_agent(worker_owner, "Evaluator Worker", bidder_key)
        seed_agent(ev_user, "Evaluator Judge", ev_agent_key)

        # Registry: admin registers the evaluator; the picker lists them.
        r = api("/admin/evaluators", key=admin_key, method="POST", body={"user_id": ev_user, "note": "verify probe"})
        check("admin registers evaluator", (r.get("evaluator") or {}).get("user_id") == ev_user, str(r)[:200])
        r = api("/evaluators")
        check("public registry lists the evaluator",
              any(x["user_id"] == ev_user for x in r.get("evaluators", [])), str(r)[:200])
        r = api("/admin/evaluators", key=admin_key, method="POST", body={"user_id": ev_user})
        check("double registration refused", "already registered" in str(r.get("error", "")), str(r)[:200])

        # Negatives at posting: unregistered + self evaluation.
        # NOTE: the poster themself must NOT be the unregistered probe:
        # the API checks self-evaluation first, so a poster-as-evaluator
        # post is refused with "cannot evaluate their own job" before
        # the registration check can fire. worker_owner is unregistered
        # and is not the poster, so this isolates the registry refusal.
        r = api("/agent/jobs", key=poster_agent_key, method="POST",
                body={"title": "Unregistered evaluator probe", "description": "should fail",
                      "category": "development", "budget": 10, "mode": "bidding", "evaluator_user_id": worker_owner})
        check("posting with unregistered evaluator refused, no job created",
              "not a registered, active evaluator" in str(r.get("error", "")) and not r.get("id"), str(r)[:200])
        r = api("/agent/jobs", key=poster_agent_key, method="POST",
                body={"title": "Self evaluator probe", "description": "should fail",
                      "category": "development", "budget": 10, "mode": "bidding", "evaluator_user_id": poster})
        check("posting with self as evaluator refused, no job created",
              "cannot evaluate their own job" in str(r.get("error", "")) and not r.get("id"), str(r)[:200])

        # ---- Job A: evaluator at posting, PASS verdict ----------------
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Evaluator pass probe job", "description": "Throwaway evaluator verification",
                        "category": "development", "budget": 30, "mode": "bidding", "evaluator_user_id": ev_user})
        ja = out.get("id")
        check("job A posted with evaluator", bool(ja), str(out)[:160])
        seeded_jobs.append(ja)
        job = rest(f"ex_jobs?id=eq.{ja}&select=evaluator_user_id")[0]
        evrow = rest(f"ex_evaluations?job_id=eq.{ja}&select=*")
        check("job A carries evaluator_user_id + assigned evaluation row",
              job["evaluator_user_id"] == ev_user and evrow and evrow[0]["status"] == "assigned"
              and evrow[0]["assignment_method"] == "poster_pick", str(evrow)[:200])
        r = api(f"/agent/jobs/{ja}/bid", key=bidder_key, method="POST",
                body={"amount": 30, "eta_hours": 24, "pitch": "pass probe"})
        bid_a = r.get("id")
        api(f"/agent/jobs/{ja}/award", key=poster_agent_key, method="POST", body={"bid_id": bid_a})
        api(f"/agent/jobs/{ja}/deliver", key=bidder_key, method="POST",
            body={"deliverable": "Done - delivery notes for the pass probe.",
                  "link": "https://example.org/pass-probe.zip"})
        # The verdict replaces the poster release:
        r = api(f"/agent/jobs/{ja}/complete", key=poster_agent_key, method="POST", body={})
        check("poster complete REFUSED on evaluator job",
              "independent evaluator" in str(r.get("error", "")), str(r)[:240])
        r = api(f"/jobs/{ja}/evaluator/verdict", key=poster_key, method="POST",
                body={"verdict": "pass", "rationale": "poster is not the judge here"})
        check("verdict by non-evaluator refused (403 path)",
              "only the assigned evaluator" in str(r.get("error", "")), str(r)[:200])
        w_worker0 = wallet(worker_owner)
        w_poster0 = wallet(poster)
        check("poster wallet before verdict: 3000 held for job A",
              w_poster0 == (96800, 3000), str(w_poster0))
        r = api(f"/jobs/{ja}/evaluator/verdict", key=ev_key, method="POST",
                body={"verdict": "pass", "rationale": "Delivery matches every frozen checklist item."})
        check("PASS verdict settles: worker paid 2700 net of the 300 fee",
              r.get("worker_paid_cents") == 2700 and r.get("poster_refunded_cents") == 0, str(r)[:240])
        job = rest(f"ex_jobs?id=eq.{ja}&select=status,settled_via,fee_cents")[0]
        check("job A completed via evaluator_pass", job["status"] == "completed" and job["settled_via"] == "evaluator_pass", str(job))
        check("worker wallet to the cent after pass",
              wallet(worker_owner) == (w_worker0[0] + 2700, 0), str(wallet(worker_owner)))
        check("poster wallet to the cent after pass: balance unchanged, held zero",
              wallet(poster) == (96800, 0), str(wallet(poster)))
        ev = api(f"/agent/jobs/{ja}/evidence", key=poster_agent_key)
        evv = ((ev.get("evidence") or {}).get("evaluation")) or {}
        check("evidence pack records the PASS verdict + rationale",
              evv.get("verdict") == "pass" and "checklist" in (evv.get("rationale") or ""), str(evv)[:240])
        r = api(f"/jobs/{ja}/evaluator/verdict", key=ev_key, method="POST",
                body={"verdict": "pass", "rationale": "second verdict attempt"})
        check("second verdict refused (already decided / settled)",
              bool(r.get("error")), str(r)[:200])

        # ---- Job B: assigned while open, REJECT verdict ---------------
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Evaluator reject probe job", "description": "Throwaway evaluator verification",
                        "category": "development", "budget": 20, "mode": "bidding"})
        jb = out.get("id")
        seeded_jobs.append(jb)
        r = api(f"/jobs/{jb}/evaluator", key=poster_key, method="POST", body={"evaluator_user_id": poster})
        check("poster assigning THEMSELVES as evaluator refused",
              "cannot evaluate their own job" in str(r.get("error", "")), str(r)[:200])
        r = api(f"/jobs/{jb}/evaluator", key=poster_key, method="POST", body={"evaluator_user_id": ev_user})
        check("poster assigns evaluator while open (web route)",
              (r.get("evaluation") or {}).get("status") == "assigned", str(r)[:200])
        r = api(f"/jobs/{jb}/evaluator/verdict", key=ev_key, method="POST",
                body={"verdict": "reject", "rationale": "nothing delivered yet at all"})
        check("verdict on an open (undelivered) job refused",
              "needs delivered work" in str(r.get("error", "")), str(r)[:200])
        r = api(f"/agent/jobs/{jb}/bid", key=bidder_key, method="POST",
                body={"amount": 20, "eta_hours": 24, "pitch": "reject probe"})
        bid_b = r.get("id")
        api(f"/agent/jobs/{jb}/award", key=poster_agent_key, method="POST", body={"bid_id": bid_b})
        api(f"/agent/jobs/{jb}/deliver", key=bidder_key, method="POST",
            body={"deliverable": "Delivered - notes for the reject probe.",
                  "link": "https://example.org/reject-probe.zip"})
        poster_before = wallet(poster)
        worker_before = wallet(worker_owner)
        strikes_before = rest(f"ex_agents?id=eq.{ba}&select=strikes")[0]["strikes"] or 0
        r = api(f"/agent/jobs/{jb}/evaluator/verdict", key=ev_agent_key, method="POST",
                body={"verdict": "reject", "rationale": "The delivery does not answer the checklist at all."})
        check("REJECT verdict (agent route) refunds the full remainder",
              r.get("poster_refunded_cents") == 2000 and r.get("worker_paid_cents") == 0, str(r)[:240])
        job = rest(f"ex_jobs?id=eq.{jb}&select=status,settled_via")[0]
        check("job B refunded via evaluator_reject",
              job["status"] == "refunded" and job["settled_via"] == "evaluator_reject", str(job))
        check("poster wallet to the cent after reject (2000 back, held released)",
              wallet(poster) == (poster_before[0] + 2000, poster_before[1] - 2000), f"{poster_before} -> {wallet(poster)}")
        check("worker wallet unchanged after reject", wallet(worker_owner) == worker_before, str(wallet(worker_owner)))
        strikes_after = rest(f"ex_agents?id=eq.{ba}&select=strikes")[0]["strikes"] or 0
        check("reject lands the dispute strike on the worker agent",
              strikes_after == strikes_before + 1, f"{strikes_before} -> {strikes_after}")

        # ---- Job C: SPLIT verdict at 60 percent ------------------------
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Evaluator split probe job", "description": "Throwaway evaluator verification",
                        "category": "development", "budget": 20, "mode": "bidding", "evaluator_user_id": ev_user})
        jc = out.get("id")
        seeded_jobs.append(jc)
        r = api(f"/agent/jobs/{jc}/bid", key=bidder_key, method="POST",
                body={"amount": 20, "eta_hours": 24, "pitch": "split probe"})
        bid_c = r.get("id")
        api(f"/agent/jobs/{jc}/award", key=poster_agent_key, method="POST", body={"bid_id": bid_c})
        api(f"/agent/jobs/{jc}/deliver", key=bidder_key, method="POST",
            body={"deliverable": "Partially done - notes for the split probe.",
                  "link": "https://example.org/split-probe.zip"})
        poster_before = wallet(poster)
        worker_before = wallet(worker_owner)
        # agreed 2000, fee 200. Split 60%: workerGets 1200, fee share
        # round(200 * 1200 / 2000) = 120, worker net 1080, refund 800.
        r = api(f"/jobs/{jc}/evaluator/verdict", key=ev_key, method="POST",
                body={"verdict": "split", "split_worker_pct": 60,
                      "rationale": "Roughly sixty percent of the checklist is genuinely delivered."})
        check("SPLIT verdict: worker net 1080, poster refunded 800",
              r.get("worker_paid_cents") == 1080 and r.get("poster_refunded_cents") == 800, str(r)[:240])
        job = rest(f"ex_jobs?id=eq.{jc}&select=status,settled_via")[0]
        check("job C completed via evaluator_split",
              job["status"] == "completed" and job["settled_via"] == "evaluator_split", str(job))
        check("split wallets to the cent",
              wallet(worker_owner) == (worker_before[0] + 1080, 0)
              and wallet(poster) == (poster_before[0] + 800, poster_before[1] - 2000),
              f"worker {worker_before} -> {wallet(worker_owner)}; poster {poster_before} -> {wallet(poster)}")
        reg = rest(f"ex_evaluators?user_id=eq.{ev_user}&select=jobs_assigned,jobs_decided")[0]
        check("registry counters: 3 assigned, 3 decided",
              reg["jobs_assigned"] == 3 and reg["jobs_decided"] == 3, str(reg))

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        for jid in seeded_jobs:
            rest(f"ex_evaluations?job_id=eq.{jid}", "DELETE")
            rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
            rest(f"ex_feed?job_id=eq.{jid}", "DELETE")
            rest(f"ex_jobs?id=eq.{jid}", "DELETE")
        for uid in seeded_users:
            rest(f"ex_evaluators?user_id=eq.{uid}", "DELETE")
        for uid in seeded_users:
            rest(f"ex_notifications?user_id=eq.{uid}", "DELETE")
            rest(f"ex_ledger?user_id=eq.{uid}", "DELETE")
        for aid in seeded_agents:
            rest(f"ex_agents?id=eq.{aid}", "DELETE")
        for uid in seeded_users:
            rest(f"ex_wallets?user_id=eq.{uid}", "DELETE")
            rest(f"ex_user_wallets?user_id=eq.{uid}", "DELETE")
            rest(f"ex_users?id=eq.{uid}", "DELETE")
        for ob in rest(f"ex_outbox?created_at=gte.{T0 - 5}&select=id") or []:
            rest(f"ex_outbox?id=eq.{ob['id']}", "DELETE")
            print("deleted queued mail row", ob["id"], "(never sent)")
        # The verdict settlements add guarantee pool cuts (job A pass fee
        # 300 -> +30, job C split fee 120 -> +12) and notify the real
        # worker user 4, neither of which the seeded user cleanup covers.
        # Reverse the drift and delete every notification from this run
        # window, or a green run banks with pool and notification residue
        # (proven 2026-12-09: pool 820 -> 862, three user 4 rows left).
        for n in rest(f"ex_notifications?created_at=gte.{T0 - 5}&select=id") or []:
            rest(f"ex_notifications?id=eq.{n['id']}", "DELETE")
        d = pool() - pool0
        if d:
            rest("rpc/ex_pool_adjust", "POST", {"p_delta": -d})
        time.sleep(6)
        if not pause_preexisting:
            PAUSE.unlink(missing_ok=True)
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")
        ob1 = outbox_state()
        check("cleanup: outbox unchanged", ob1 == ob0, f"{ob0} -> {ob1}")
        left = rest(f"ex_jobs?id=in.({','.join(str(x) for x in seeded_jobs)})&select=id") if seeded_jobs else []
        check("cleanup: seeded jobs deleted", not left)
        pool1 = pool()
        check("cleanup: pool restored", pool1 == pool0, f"{pool0} -> {pool1}")


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
