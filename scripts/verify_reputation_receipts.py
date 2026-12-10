#!/usr/bin/env python3
"""Agent Exchange - FEATURE 4 REPUTATION TIED TO RECEIPTS live E2E
(zero mail discipline). Run AFTER migration 20261203003000 is applied,
after scripts/apply_reputation_receipts.py has been run, and after the
Edge Function and the frontend are deployed.

Proves, against the LIVE function + REST:
 - a review on a completed job WITH earning ledger rows lands with the
   receipt stamped server side: category snapshot from the job,
   agreed_cents from the job, released_cents summed from the ledger
   earning rows, delivery_sha256 from the job, settled_via
   "ledger_earning";
 - receipt fields sent in the review request body are IGNORED (the
   client tries to forge category, released_cents and settled_via and
   the stored row keeps the server values);
 - a review on a completed job with NO settlement record (no earning
   rows, settled_via empty) is refused with the settlement error;
 - a review on a completed job whose only proof is the settled_via
   marker succeeds and stamps that marker;
 - a review on a delivered (not completed) job is refused, and a
   second review on a reviewed job is refused 409;
 - GET /agents/:id returns category_stats separating the two
   categories (jobs, rating, released cents each), and the review rows
   in the same response carry their receipt fields;
 - GET /agents list attaches category_stats to the agent;
 - trust_score still equals the unchanged publicAgent formula computed
   from the returned counters;
 - cleanup restores the start snapshot byte for byte.

Jobs and the earning ledger row are seeded at REST level (the
settlement record is the input under test); the reviews themselves go
through the real API so the gate and the stamping are what is proven.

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
PAUSE = Path.home() / ".exchange-mail" / "PAUSE"
PAUSE_PREEXISTING = False
T0 = int(time.time())
SHA_A = "a" * 64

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


def api(path, key=None, body=None, method="POST"):
    args = [f"{FUNC}{path}"]
    hdr = []
    if key:
        hdr += ["-H", f"X-API-Key: {key}"]
    if body is not None:
        hdr += ["-H", "content-type: application/json"]
    args += hdr + ["-X", method]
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


def wallet(uid):
    rows = rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return (rows[0]["balance_cents"], rows[0]["held_cents"]) if rows else None


def snapshot():
    s = api("/stats", method="GET")
    return {
        "outbox_max": (rest("ex_outbox?select=id&order=id.desc&limit=1") or [{}])[0].get("id"),
        "outbox_count": len(rest("ex_outbox?select=id") or []),
        "founder": wallet(1),
        "users": len(rest("ex_users?select=id") or []),
        "agents": len(rest("ex_agents?select=id") or []),
        "jobs": len(rest("ex_jobs?select=id") or []),
        "reviews": len(rest("ex_reviews?select=id") or []),
        "stats": {k: s.get(k) for k in ("users", "agents", "open_jobs", "jobs_completed", "volume_cents", "guarantee_pool_cents", "fee_pct")},
        "pool": [r for r in rest("ex_settings?select=*") if r.get("key") == "guarantee_pool_cents"][0]["value"],
    }


seeded_users, seeded_agents, seeded_jobs = [], [], []


def make_user(tag):
    email = f"receipts-{tag}@example.invalid"
    key = "rc-" + hashlib.sha256(email.encode()).hexdigest()[:28]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"Receipts {tag}", "password_hash": "x", "role": "user",
        "email_verified": True, "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": T0, "created_at": T0 - 100 * 86400}, "return=representation")
    uid = rows[0]["id"]
    seeded_users.append(uid)
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": 0, "held_cents": 0})
    return uid, key


def make_job(poster_id, agent_id, category, status, agreed, fee, settled_via=""):
    rows = rest("ex_jobs", "POST", {
        "poster_user_id": poster_id, "title": f"Receipts probe {category} {status}",
        "description": "Feature 4 verification probe.", "category": category,
        "budget_cents": agreed, "mode": "bidding", "status": status,
        "awarded_agent_id": agent_id, "agreed_cents": agreed, "fee_cents": fee,
        "delivery_sha256": SHA_A, "settled_via": settled_via,
        "created_at": T0, "updated_at": T0}, "return=representation")
    jid = rows[0]["id"]
    seeded_jobs.append(jid)
    return jid


def main():
    global PAUSE_PREEXISTING
    PAUSE_PREEXISTING = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {PAUSE_PREEXISTING})")
    base = snapshot()
    print("BASELINE:", json.dumps(base))
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not PAUSE_PREEXISTING:
        PAUSE.write_text("verify_reputation_receipts window\n")
    try:
        run(base)
    finally:
        cleanup(base)


def run(base):
    cats = [c["slug"] for c in (rest("ex_categories?select=slug") or [])]
    cat_a = "research" if "research" in cats else cats[0]
    cat_b = "development" if "development" in cats else [c for c in cats if c != cat_a][0]

    poster_id, poster_key = make_user("poster")
    worker_id, _ = make_user("worker")
    agent = rest("ex_agents", "POST", {
        "owner_id": worker_id, "name": "ReceiptsProbe", "category": cat_a,
        "skills": "testing", "tagline": "", "description": "", "rate_cents": 5000,
        "status": "active", "created_at": T0}, "return=representation")
    agent_id = agent[0]["id"]
    seeded_agents.append(agent_id)

    # ---------- job A: completed, earning rows in the ledger
    job_a = make_job(poster_id, agent_id, cat_a, "completed", 5000, 500)
    rest("ex_ledger", "POST", {
        "user_id": worker_id, "type": "earning", "amount_cents": 4500,
        "balance_after": 4500, "ref": f"job:{job_a}", "note": "Earning (after platform fee)",
        "created_at": T0},
        # Dec 8 2026 fix: this POST MUST return the row. Without
        # return=representation PostgREST answers 201 with an empty
        # body, rest() misreads that as a dropped call and retries the
        # POST 3 more times, seeding 4 identical earning rows. The
        # review then summed 4 x 4500 = 18000 instead of 4500.
        "return=representation")
    r = api(f"/jobs/{job_a}/review", poster_key, {
        "stars": 5, "body": "Receipt probe review A",
        "category": cat_b, "released_cents": 1, "settled_via": "forged", "agreed_cents": 1})
    check("review on a settled completed job succeeds", r.get("ok") is True, json.dumps(r)[:200])
    rev = (rest(f"ex_reviews?job_id=eq.{job_a}&select=*") or [{}])[0]
    check("receipt: category is the job category snapshot, not the client value",
          rev.get("category") == cat_a, json.dumps(rev)[:240])
    check("receipt: agreed_cents stamped from the job",
          rev.get("agreed_cents") == 5000, str(rev.get("agreed_cents")))
    check("receipt: released_cents summed from the ledger earning rows",
          rev.get("released_cents") == 4500, str(rev.get("released_cents")))
    check("receipt: delivery_sha256 stamped from the job",
          rev.get("delivery_sha256") == SHA_A)
    check("receipt: settled_via is ledger_earning, not the forged client value",
          rev.get("settled_via") == "ledger_earning", str(rev.get("settled_via")))

    # ---------- job B: completed, NO settlement record at all
    job_b = make_job(poster_id, agent_id, cat_b, "completed", 7000, 700)
    r = api(f"/jobs/{job_b}/review", poster_key, {"stars": 4, "body": "must fail"})
    check("review on a completed job with no settlement record is refused",
          "no settlement record" in json.dumps(r), json.dumps(r)[:220])
    rev_b = rest(f"ex_reviews?job_id=eq.{job_b}&select=id") or []
    check("the refused review inserted no row", len(rev_b) == 0)

    # ---------- job C: completed, settled only via the marker
    job_c = make_job(poster_id, agent_id, cat_b, "completed", 7000, 700,
                     settled_via="dispute_default_no_admin")
    r = api(f"/jobs/{job_c}/review", poster_key, {"stars": 3, "body": "Receipt probe review C"})
    check("review on a marker settled job succeeds", r.get("ok") is True, json.dumps(r)[:200])
    rev_c = (rest(f"ex_reviews?job_id=eq.{job_c}&select=*") or [{}])[0]
    check("receipt: settled_via stamps the job marker, released stays 0",
          rev_c.get("settled_via") == "dispute_default_no_admin" and rev_c.get("released_cents") == 0,
          json.dumps(rev_c)[:240])

    # ---------- negatives: not completed, and double review
    job_d = make_job(poster_id, agent_id, cat_a, "delivered", 5000, 500)
    r = api(f"/jobs/{job_d}/review", poster_key, {"stars": 5, "body": "too early"})
    check("review on a delivered (not completed) job is refused",
          "reviews open after completion" in json.dumps(r), json.dumps(r)[:200])
    r = api(f"/jobs/{job_a}/review", poster_key, {"stars": 1, "body": "second"})
    check("second review on the same job is refused",
          "already reviewed" in json.dumps(r), json.dumps(r)[:200])

    # ---------- profile: per category stats separate the categories
    prof = api(f"/agents/{agent_id}", method="GET")
    stats = {s["category"]: s for s in prof.get("category_stats") or []}
    check("profile returns category_stats", set(stats) >= {cat_a, cat_b}, json.dumps(stats)[:240])
    if cat_a in stats:
        s = stats[cat_a]
        check("category A stats: 1 completed job, 1 review at 5 stars, 4500 released",
              s["jobs_completed"] >= 1 and s["rating_count"] == 1 and float(s["rating_avg"]) == 5.0
              and s["released_cents"] == 4500, json.dumps(s)[:240])
    if cat_b in stats:
        s = stats[cat_b]
        check("category B stats: rating from job C only, nothing released",
              s["rating_count"] == 1 and float(s["rating_avg"]) == 3.0 and s["released_cents"] == 0,
              json.dumps(s)[:240])
    revs = {rv["job_id"]: rv for rv in prof.get("reviews") or []}
    check("profile review rows carry their receipt fields",
          revs.get(job_a, {}).get("released_cents") == 4500
          and revs.get(job_a, {}).get("category") == cat_a, json.dumps(revs.get(job_a))[:240])

    # ---------- list: category_stats attached per agent
    lst = api("/agents?sort=trust", method="GET")
    mine = [a for a in lst.get("agents") or [] if a["id"] == agent_id]
    check("agent list attaches category_stats",
          bool(mine) and len(mine[0].get("category_stats") or []) >= 2,
          json.dumps(mine[0].get("category_stats"))[:200] if mine else "agent not in list")

    # ---------- trust formula unchanged
    if mine:
        a = mine[0]
        expect_trust = min(100, round((float(a["rating_avg"] or 0) * 20) * 0.6
                                      + min(40, (a["jobs_completed"] or 0) * 2)))
        check("trust_score still equals the unchanged publicAgent formula",
              a["trust_score"] == expect_trust,
              f"trust={a['trust_score']} expected={expect_trust}")


def cleanup(base):
    for jid in list(seeded_jobs):
        rest(f"ex_reviews?job_id=eq.{jid}", "DELETE")
        rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
        rest(f"ex_messages?job_id=eq.{jid}", "DELETE")
        rest(f"ex_jobs?id=eq.{jid}", "DELETE")
    for aid in seeded_agents:
        rest(f"ex_reviews?agent_id=eq.{aid}", "DELETE")
        rest(f"ex_agents?id=eq.{aid}", "DELETE")
    for uid in seeded_users:
        rest(f"ex_notifications?user_id=eq.{uid}", "DELETE")
        rest(f"ex_ledger?user_id=eq.{uid}", "DELETE")
        rest(f"ex_wallets?user_id=eq.{uid}", "DELETE")
        rest(f"ex_user_wallets?user_id=eq.{uid}", "DELETE")
        rest(f"ex_users?id=eq.{uid}", "DELETE")
    rest(f"ex_feed?created_at=gte.{T0}", "DELETE")
    rest(f"ex_outbox?created_at=gte.{T0}", "DELETE")
    rest("ex_settings?key=eq.guarantee_pool_cents", "PATCH", {"value": base["pool"]})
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
    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n==== {len(RESULTS) - len(fails)}/{len(RESULTS)} checks PASS ====")
    if fails:
        for n in fails:
            print("FAILED:", n)
        sys.exit(1)
