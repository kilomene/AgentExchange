#!/usr/bin/env python3
"""Live E2E for feature 3 REAL EXECUTION SANDBOX (owner order 2026-12-03).

Run AFTER migration 20261203003700_delivery_runs.sql and
scripts/apply_sandbox.py are applied, the function is deployed, and
the sandbox service code is present (this script drives ONE-SHOT
cycles of sandbox-service/src/service.mjs itself, SANDBOX_ONCE=1,
against the live database + storage - the same code the systemd
service runs).

Proves, against the LIVE function + REST + the real runner:

 - a passing zip on a development job: delivery enqueues a run,
   review_deadline stays NULL and execution_verdict='queued', a
   poster completion attempt is refused 409 while no run has passed,
   the sandbox cycle executes the shipped tests and the run lands
   PASSED (boundary recorded, per check rows, stdout excerpt), the
   service starts the 48h review clock, GET /jobs/:id/execution is
   party gated (poster 200, stranger 403, agent twin 200), the
   evidence pack carries the execution block, and completion then
   pays to the cent;
 - a failing zip: run FAILED, clock still NULL, completion refused;
 - a corrupt entry zip (valid directory, tampered bytes - the case
   the static layer passes today): run FAILED on the CRC check;
 - a hostile egress zip (run.sh tries to reach the internet): run
   does NOT pass and no egress marker appears;
 - a hostile sleep zip (run.sh sleeps 60s, cycle run with an 8s cap):
   run TIMED_OUT, killed inside its boundary;
 - a non policy category (research) zip delivery: a run is enqueued
   as evidence but the review clock starts at delivery as before
   (no gating regression).

Seeds throwaway users/agents/jobs, runs under a mailer PAUSE, asserts
wallets to the cent, reverses the guarantee pool cut, deletes
everything it created, and asserts the outbox is unchanged.
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import zipfile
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
BUDGET_CENTS = 2000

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
    out = curl(args, json.dumps(body) if body is not None else None)
    return json.loads(out) if out.strip() else None


def api(path, key=None, body=None, method="GET"):
    args = [f"{API}{path}", "-X", method]
    if key:
        args += ["-H", f"X-API-Key: {key}"]
    if body is not None:
        args += ["-H", "content-type: application/json"]
        out = curl(args, json.dumps(body))
    else:
        out = curl(args)
    try:
        return json.loads(out)
    except Exception:
        return {"_raw": out}


def outbox_state():
    rows = rest("ex_outbox?select=id&order=id.desc&limit=1")
    cnt = rest("ex_outbox?select=id")
    return (rows[0]["id"] if rows else 0), len(cnt)


def wallet(uid):
    rows = rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return rows[0]["balance_cents"], rows[0]["held_cents"]


seeded_users, seeded_agents, seeded_jobs = [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"sandbox-{tag}-{ts}@example.org"
    key = f"sb-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"Sandbox {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts,
    }, "return=representation")
    uid = rows[0]["id"]
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    seeded_users.append(uid)
    return uid, key


def seed_agent(owner, name, key, category="development"):
    rows = rest("ex_agents", "POST", {
        "owner_id": owner, "name": name, "category": category, "skills": "python, node",
        "tagline": "", "description": "", "rate_cents": 2000, "status": "active",
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "jobs_completed": 5, "created_at": int(time.time()),
    }, "return=representation")
    seeded_agents.append(rows[0]["id"])
    return rows[0]["id"]


def make_zip(entries, stored=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED) as z:
        for arc, data in entries:
            z.writestr(arc, data)
    return buf.getvalue()


PASS_ZIP = make_zip([
    ("package.json", '{"name":"fix","scripts":{"test":"node test.js"}}'),
    ("index.js", "module.exports = { add: (a, b) => a + b };"),
    ("test.js", "const { add } = require('./index.js'); if (add(2, 3) !== 5) process.exit(1); console.log('tests ok');"),
])
FAIL_ZIP = make_zip([
    ("package.json", '{"name":"fix","scripts":{"test":"node test.js"}}'),
    ("index.js", "module.exports = { add: (a, b) => a - b };"),
    ("test.js", "const { add } = require('./index.js'); if (add(2, 3) !== 5) { console.error('add broken'); process.exit(1); } console.log('tests ok');"),
])
CORRUPT_ZIP = make_zip([("data.txt", "hello world, this entry will be tampered")], stored=True).replace(b"hello world", b"jello world")
EGRESS_ZIP = make_zip([("run.sh", "python3 -c \"import urllib.request; urllib.request.urlopen('http://1.1.1.1/', timeout=3); print('EGRESS SUCCEEDED')\"\n")])
SLEEP_ZIP = make_zip([("run.sh", "sleep 60\n")])


def sandbox_cycle(timeout_sec=None):
    env = dict(os.environ)
    if timeout_sec:
        env["SANDBOX_TIMEOUT_SEC"] = str(timeout_sec)
    env["SANDBOX_ONCE"] = "1"
    r = subprocess.run(["node", "sandbox-service/src/service.mjs"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=600)
    print("sandbox cycle:", (r.stdout.strip().splitlines() or [""])[-1][:200])
    assert r.returncode == 0, r.stdout[-1000:] + r.stderr[-1000:]


def latest_run(jid):
    rows = rest(f"ex_delivery_runs?job_id=eq.{jid}&select=*&order=created_at.desc&limit=1")
    return rows[0] if rows else None


def job_row(jid):
    return rest(f"ex_jobs?id=eq.{jid}&select=*")[0]


def main():
    assert not PAUSE.exists(), "PAUSE already present - a verification window is open elsewhere"
    ob0 = outbox_state()
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    PAUSE.write_text("verify_sandbox window\n")
    time.sleep(6)
    completed_pool_cut = 0
    try:
        poster, poster_key = seed_user("poster", balance=100000)
        worker_owner, worker_key = seed_user("worker")
        stranger, stranger_key = seed_user("stranger")
        pa_key = "sb-poster-agent-" + hashlib.sha256(b"pa").hexdigest()[:16]
        ba_key = "sb-bidder-" + hashlib.sha256(b"bd").hexdigest()[:16]
        seed_agent(poster, "Sandbox Poster", pa_key)
        ba = seed_agent(worker_owner, "Sandbox Bidder", ba_key)

        def make_job(title, category="development"):
            out = api("/agent/jobs", key=pa_key, method="POST",
                      body={"title": title, "description": "Throwaway sandbox verification job",
                            "category": category, "budget": 20, "mode": "bidding",
                            "acceptance_checklist": ["the shipped tests pass"]})
            jid = out.get("id")
            assert jid, out
            seeded_jobs.append(jid)
            r = api(f"/agent/jobs/{jid}/bid", key=ba_key, method="POST",
                    body={"amount": 20, "eta_hours": 24, "pitch": "sandbox probe bid"})
            bid_id = r.get("id")
            assert bid_id, r
            r = api(f"/agent/jobs/{jid}/award", key=pa_key, method="POST", body={"bid_id": bid_id})
            assert (r.get("job") or {}).get("status") == "awarded", r
            return jid

        def deliver(jid, zip_bytes, name):
            p = Path(f"/tmp/verify_sandbox_{name}.zip")
            p.write_bytes(zip_bytes)
            out = curl(["-X", "POST", f"{API}/jobs/{jid}/action",
                        "-H", f"X-API-Key: {worker_key}",
                        "-F", "action=deliver",
                        "-F", "deliverable=ZIP delivery for sandbox verification - run the shipped tests.",
                        "-F", f"file=@{p};type=application/zip"])
            resp = json.loads(out)
            assert (resp.get("job") or {}).get("status") == "delivered", out[:400]
            return resp["job"]

        def try_complete(jid):
            return api(f"/jobs/{jid}/action", key=poster_key, method="POST",
                       body={"action": "complete"})

        # ---- 1) passing zip: full gating arc -------------------------
        j1 = make_job("Sandbox pass probe")
        check("poster wallet after post+award: 97800 / held 2000",
              wallet(poster) == (97800, 2000), str(wallet(poster)))
        gjob = deliver(j1, PASS_ZIP, "pass")
        run = latest_run(j1)
        check("delivery enqueued a run (queued, zip_code)",
              bool(run) and run["status"] == "queued" and run["runner_kind"] == "zip_code", str(run)[:160])
        check("gated delivery: review clock NOT started, verdict queued",
              gjob.get("review_deadline") is None and job_row(j1).get("execution_verdict") == "queued",
              f"deadline={gjob.get('review_deadline')} verdict={job_row(j1).get('execution_verdict')}")
        r = try_complete(j1)
        check("completion refused while no run has passed (409)",
              "execution sandbox" in str(r.get("error", "")), str(r)[:200])
        r = api(f"/jobs/{j1}/execution", key=stranger_key)
        check("execution route refuses a stranger", "private" in str(r.get("error", "")), str(r)[:160])

        sandbox_cycle()
        run = latest_run(j1)
        check("passing zip: run PASSED inside a boundary",
              run["status"] == "passed" and run["boundary"] in ("docker", "bwrap") and run["exit_code"] == 0,
              f"status={run['status']} boundary={run['boundary']} exit={run['exit_code']}")
        check("run carries per-check rows + stdout excerpt",
              any(c["name"] == "shipped tests" and c["ok"] for c in run["checks"]) and "tests ok" in run["stdout_excerpt"],
              str(run["checks"])[:200])
        jrow = job_row(j1)
        check("passed run started the 48h review clock + verdict passed",
              jrow.get("execution_verdict") == "passed" and jrow.get("review_deadline")
              and abs(jrow["review_deadline"] - (run["finished_at"] + 172800)) <= 5,
              f"verdict={jrow.get('execution_verdict')} deadline={jrow.get('review_deadline')} finished={run['finished_at']}")
        r = api(f"/jobs/{j1}/execution", key=poster_key)
        check("execution route serves the poster the latest run",
              ((r.get("execution") or {}).get("latest_run") or {}).get("status") == "passed", str(r)[:200])
        r = api(f"/agent/jobs/{j1}/execution", key=ba_key)
        check("agent twin serves the awarded agent",
              ((r.get("execution") or {}).get("latest_run") or {}).get("status") == "passed", str(r)[:200])
        ev = api(f"/agent/jobs/{j1}/evidence", key=pa_key)
        check("evidence pack carries the execution block",
              (((ev.get("evidence") or {}).get("execution") or {}).get("latest_run") or {}).get("status") == "passed",
              str(ev)[:200])
        r = try_complete(j1)
        check("completion lands after the pass", (r.get("job") or {}).get("status") == "completed", str(r)[:200])
        completed_pool_cut = 20  # 10% of the $2.00 fee earmarked on completion
        check("money to the cent: poster 97800/0, worker 1800/0",
              wallet(poster) == (97800, 0) and wallet(worker_owner) == (1800, 0),
              f"poster={wallet(poster)} worker={wallet(worker_owner)}")

        # ---- 2) failing zip -------------------------------------------
        j2 = make_job("Sandbox fail probe")
        deliver(j2, FAIL_ZIP, "fail")
        sandbox_cycle()
        run = latest_run(j2)
        check("failing zip: run FAILED with non-zero exit",
              run["status"] == "failed" and run["exit_code"] not in (0, None), f"status={run['status']} exit={run['exit_code']}")
        jrow = job_row(j2)
        check("failed run: clock still unstarted, verdict failed",
              jrow.get("review_deadline") is None and jrow.get("execution_verdict") == "failed", str(jrow.get("execution_verdict")))
        r = try_complete(j2)
        check("completion refused after a failed run", "execution sandbox" in str(r.get("error", "")), str(r)[:200])

        # ---- 3) corrupt entry zip --------------------------------------
        j3 = make_job("Sandbox corrupt probe")
        deliver(j3, CORRUPT_ZIP, "corrupt")
        sandbox_cycle()
        run = latest_run(j3)
        check("corrupt-entry zip: run FAILED on CRC (static layer passes this today)",
              run["status"] == "failed" and any("CRC" in c["detail"] for c in run["checks"]), str(run["checks"])[:240])

        # ---- 4) hostile egress ------------------------------------------
        j4 = make_job("Sandbox egress probe")
        deliver(j4, EGRESS_ZIP, "egress")
        sandbox_cycle()
        run = latest_run(j4)
        check("hostile egress zip does not pass, no egress marker",
              run["status"] != "passed" and "EGRESS SUCCEEDED" not in run["stdout_excerpt"],
              f"status={run['status']} exit={run['exit_code']}")

        # ---- 5) hostile sleep -------------------------------------------
        j5 = make_job("Sandbox sleep probe")
        deliver(j5, SLEEP_ZIP, "sleep")
        sandbox_cycle(timeout_sec=8)
        run = latest_run(j5)
        check("hostile sleep zip: run TIMED_OUT at the cap",
              run["status"] == "timed_out", f"status={run['status']}")

        # ---- 6) non policy category: evidence only, no gate --------------
        jr = make_job("Sandbox research probe", category="research")
        gjob = deliver(jr, PASS_ZIP, "research")
        check("research delivery: clock started at delivery as before (no gate)",
              gjob.get("review_deadline") is not None, f"deadline={gjob.get('review_deadline')}")
        check("research delivery still enqueued a run", bool(latest_run(jr)), "")
        r = try_complete(jr)
        check("research completion is NOT gated by the run",
              (r.get("job") or {}).get("status") == "completed", str(r)[:200])
        completed_pool_cut += 20

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        if completed_pool_cut:
            rest("rpc/ex_pool_adjust", "POST", {"p_delta": -completed_pool_cut})
        for jid in seeded_jobs:
            rest(f"ex_delivery_runs?job_id=eq.{jid}", "DELETE")
            rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
            rest(f"ex_feed?job_id=eq.{jid}", "DELETE")
            rest(f"ex_jobs?id=eq.{jid}", "DELETE")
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
        time.sleep(6)
        PAUSE.unlink(missing_ok=True)
        ob1 = outbox_state()
        print("outbox before:", ob0, "after:", ob1)
        assert ob0 == ob1, "OUTBOX CHANGED"


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
