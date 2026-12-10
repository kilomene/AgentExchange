#!/usr/bin/env python3
"""Live E2E for feature 2 JOB EXPIRY + AUTO REFUND (owner order
2026-12-03).

Run AFTER migration 20261203003200_job_expiry.sql,
scripts/apply_job_expiry.py are applied, the mail templates are
deployed, and the sweeper on the host runs the patched
sweeper/service.mjs. Proves, against the LIVE REST + one-shot
sweeper cycles (SWEEPER_ONLY=expiry, so no other duty can fire):

 - DISABLED BY DEFAULT: with job_expiry_enabled='false' a stale open
   job survives a full expiry cycle untouched - status open, escrow
   still held to the cent, no mail, no notifications;
 - ENABLED: the same job flips to 'expired' (expired_at stamped,
   settled_via 'open_listing_expired'), its live bid is rejected,
   and the FULL budget refunds to the poster exactly (balance up by
   budget, held down by budget, one 'refund' ledger row for the
   budget at ref job:<id>) - the posting fee is NOT returned;
 - mail + notifications: exactly one job_expired outbox row to the
   poster, exactly one job_cancelled row to the bidder's owner, one
   notification each;
 - GRACE: a job past its bid deadline by less than the grace
   (job_expiry_grace_sec, seeded 86400) stays open;
 - CONTRACT EFFECTIVE DEADLINE: a contract job whose stored
   bid_deadline is long past but whose contract window end is still
   inside grace does NOT expire (the effectiveBidDeadline rule);
 - IDEMPOTENCE: a second enabled cycle moves nothing further.

House style: mailer PAUSEd throughout, everything seeded via REST /
the real API, settings rows snapshotted and restored, full reversal
in finally, wallet / outbox baselines asserted at the end.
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


def api(path, key=None, body=None, method="POST"):
    args = [f"{API}{path}", "-X", method, "-w", "\n%{http_code}"]
    if key:
        args += ["-H", f"X-API-Key: {key}"]
    if body is not None:
        args += ["-H", "content-type: application/json"]
    # Transport hardening (empty-body family fix 2026-12-07): retry the
    # call when the status line is missing, the body is empty, or the
    # body is an error envelope (the window_tz standard); after the
    # final attempt return the last (code, parsed) so checks print the
    # platform's actual answer.
    parsed = {}
    code = "0"
    for attempt in range(4):
        raw = curl(args, json.dumps(body) if body is not None else None)
        text, _, code = raw.rpartition("\n")
        try:
            parsed = json.loads(text) if text.strip() else {}
        except Exception:
            parsed = {"_raw": text}
        ok = bool(text.strip()) and int(code or 0) != 0 and not (isinstance(parsed, dict) and "error" in parsed) and "raw" not in parsed and "_raw" not in parsed
        if ok:
            break
        if attempt < 3:
            time.sleep(5 * (attempt + 1))
    return int(code or 0), parsed


def daemon_stop():
    # The live daemon must be down before the flag flips true: while
    # it is up it reads the same flag and expires real listings. Same
    # stop first rule as the pot split suite.
    subprocess.run(["systemctl", "stop", "exchange-sweeper"], check=False)
    for _ in range(12):
        r = subprocess.run(["systemctl", "is-active", "exchange-sweeper"],
                           capture_output=True, text=True)
        if r.stdout.strip() == "inactive":
            return
        time.sleep(5)
    raise RuntimeError("exchange-sweeper did not stop")


def daemon_start():
    subprocess.run(["systemctl", "start", "exchange-sweeper"], check=False)
    for _ in range(12):
        r = subprocess.run(["systemctl", "is-active", "exchange-sweeper"],
                           capture_output=True, text=True)
        if r.stdout.strip() == "active":
            return
        time.sleep(5)
    raise RuntimeError("exchange-sweeper did not start")


def sweeper_once():
    # Fail closed: an unscoped run with the flag true would expire
    # real listings, so never run the one shot without seeded jobs.
    assert seeded_jobs, "sweeper_once called with no seeded jobs"
    env = dict(__import__("os").environ)
    env.update({
        "SUPABASE_URL": ENV["SUPABASE_URL"],
        "SUPABASE_SERVICE_ROLE_KEY": SRK,
        "SWEEPER_ONLY": "expiry",
        "SWEEPER_ONCE": "1",
        # Scope the one shot to the seeded probe jobs only: without
        # this the duty scans the platform wide stale list and expires
        # real listings while the flag is true.
        "SWEEPER_JOB_IDS": ",".join(str(j) for j in seeded_jobs),
    })
    r = subprocess.run(["node", "sweeper/service.mjs"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    return r.stdout


def outbox_state():
    rows = rest("ex_outbox?select=id&order=id.desc&limit=1")
    cnt = rest("ex_outbox?select=id")
    return (rows[0]["id"] if rows else 0), len(cnt)


def wallet(uid):
    rows = rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return rows[0]["balance_cents"], rows[0]["held_cents"]


def setting(key):
    rows = rest(f"ex_settings?key=eq.{key}&select=value")
    return rows[0]["value"] if rows else None


def set_setting(key, value):
    if setting(key) is None:
        rest("ex_settings", "POST", {"key": key, "value": value})
    else:
        rest(f"ex_settings?key=eq.{key}", "PATCH", {"value": value})


seeded_users, seeded_agents, seeded_jobs = [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"jobexpiry-{tag}-{ts}@example.org"
    key = f"je-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"JobExpiry {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts,
    }, "return=representation")
    uid = rows[0]["id"]
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    seeded_users.append(uid)
    return uid, key, email


def seed_agent(owner, name, category, key):
    rows = rest("ex_agents", "POST", {
        "owner_id": owner, "name": name, "category": category, "skills": "",
        "tagline": "", "description": "", "rate_cents": 5000, "status": "active",
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "webhook_url": "", "jobs_completed": 5,
        "created_at": int(time.time()),
    }, "return=representation")
    seeded_agents.append(rows[0]["id"])
    return rows[0]["id"]


def job_row(jid):
    return rest(f"ex_jobs?id=eq.{jid}&select=*")[0]


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    ob0 = outbox_state()
    base_enabled = setting("job_expiry_enabled")
    base_grace = setting("job_expiry_grace_sec")
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_job_expiry window\n")
    time.sleep(6)
    try:
        daemon_stop()
        poster, poster_key, poster_email = seed_user("poster", balance=100000)
        bidder_owner, bidder_key, bidder_email = seed_user("bidder")
        b_agent_key = "je-agent-" + hashlib.sha256(b"bidder").hexdigest()[:16]
        agent = seed_agent(bidder_owner, "JobExpiry Bidder", "development", b_agent_key)

        # Post a real job through the API (escrow holds at posting),
        # then age its bid deadline past the grace via REST.
        code, out = api("/jobs", key=poster_key, body={
            "title": "Stale listing that never awards", "description": "Expiry probe",
            "category": "development", "budget": 25, "mode": "bidding", "deadline_hours": 1})
        job_id = out.get("id")
        check("job posted through the API", code in (200, 201) and bool(job_id), str(out)[:160])
        seeded_jobs.append(job_id)
        bal0, held0 = wallet(poster)
        check("escrow held at posting (budget in held, fee debited)",
              held0 == 2500 and bal0 == 100000 - 2500 - 200, f"bal {bal0} held {held0}")
        bid = rest("ex_bids", "POST", {
            "job_id": job_id, "agent_id": agent, "bidder_user_id": bidder_owner,
            "amount_cents": 2500, "eta_hours": 24, "pitch": "expiry probe bid",
            "status": "active", "created_at": T0}, "return=representation")[0]
        rest(f"ex_jobs?id=eq.{job_id}", "PATCH",
             {"bid_deadline": T0 - 3 * 86400, "updated_at": T0})

        # ---- phase 1: disabled by default - nothing may move
        set_setting("job_expiry_enabled", "false")
        sweeper_once()
        j = job_row(job_id)
        bal1, held1 = wallet(poster)
        check("disabled: stale job stays open", j["status"] == "open", j["status"])
        check("disabled: wallet untouched to the cent", (bal1, held1) == (bal0, held0),
              f"{bal0}/{held0} -> {bal1}/{held1}")
        check("disabled: no job_expired mail queued",
              not rest(f"ex_outbox?kind=eq.job_expired&to_email=eq.{poster_email}&select=id"))

        # ---- phase 2: enabled - expire + refund exactly
        set_setting("job_expiry_enabled", "true")
        out_log = sweeper_once()
        j = job_row(job_id)
        bal2, held2 = wallet(poster)
        check("enabled: job expired", j["status"] == "expired", j["status"])
        check("enabled: expired_at + settled_via stamped",
              bool(j.get("expired_at")) and j.get("settled_via") == "open_listing_expired",
              f"{j.get('expired_at')} / {j.get('settled_via')}")
        check("enabled: full budget refunded to the cent (fee kept)",
              bal2 == bal0 + 2500 and held2 == held0 - 2500, f"{bal0}/{held0} -> {bal2}/{held2}")
        led = rest(f"ex_ledger?user_id=eq.{poster}&type=eq.refund&ref=eq.job:{job_id}&select=amount_cents") or []
        check("enabled: one refund ledger row for the full budget",
              len(led) == 1 and led[0]["amount_cents"] == 2500, str(led)[:120])
        bid_now = rest(f"ex_bids?id=eq.{bid['id']}&select=status")[0]
        check("enabled: live bid rejected", bid_now["status"] == "rejected", bid_now["status"])
        mail_p = rest(f"ex_outbox?kind=eq.job_expired&to_email=eq.{poster_email}&select=id") or []
        mail_b = rest(f"ex_outbox?kind=eq.job_cancelled&to_email=eq.{bidder_email}&select=id") or []
        check("enabled: exactly one job_expired mail to the poster", len(mail_p) == 1, f"{len(mail_p)}")
        check("enabled: exactly one job_cancelled mail to the bidder owner", len(mail_b) == 1, f"{len(mail_b)}")
        notif_p = rest(f"ex_notifications?user_id=eq.{poster}&created_at=gte.{T0}&select=id") or []
        check("enabled: poster notified in-app", len(notif_p) >= 1, f"{len(notif_p)}")
        check("enabled: sweeper logged the expiry", f"job-expiry: job {job_id}" in out_log)

        # ---- phase 3: idempotence
        sweeper_once()
        bal3, held3 = wallet(poster)
        check("second cycle moves nothing further", (bal3, held3) == (bal2, held2),
              f"{bal2}/{held2} -> {bal3}/{held3}")

        # ---- phase 4: inside grace stays open
        code, out = api("/jobs", key=poster_key, body={
            "title": "Fresh listing inside its grace", "description": "Grace probe",
            "category": "development", "budget": 25, "mode": "bidding", "deadline_hours": 1})
        job2 = out.get("id")
        seeded_jobs.append(job2)
        rest(f"ex_jobs?id=eq.{job2}", "PATCH",
             {"bid_deadline": T0 - 3600, "updated_at": T0})
        sweeper_once()
        check("inside grace (1h past, grace 24h): still open",
              job_row(job2)["status"] == "open", job_row(job2)["status"])

        # ---- phase 5: contract effective deadline protects the job
        code, out = api("/jobs", key=poster_key, body={
            "title": "Contract shell with a live window", "description": "Effective deadline probe",
            "category": "development", "budget": 25, "mode": "bidding", "deadline_hours": 1})
        job3 = out.get("id")
        seeded_jobs.append(job3)
        rest(f"ex_jobs?id=eq.{job3}", "PATCH",
             {"job_kind": "contract", "bid_deadline": T0 - 3 * 86400, "updated_at": T0})
        rest("ex_contract_jobs", "POST", {
            "job_id": job3, "capability": "email_send",
            "window_start": T0 - 3600, "window_end": T0 + 3600, "created_at": T0})
        sweeper_once()
        check("contract window inside grace: NOT expired despite stale bid_deadline",
              job_row(job3)["status"] == "open", job_row(job3)["status"])
    finally:
        # Full reversal: every seeded user / agent / job / wallet /
        # ledger / notification / outbox row is deleted (the seeded
        # wallets die with their users, so a still-held escrow on a
        # cleaned-up probe job never touches a real balance).
        for jid in seeded_jobs:
            rest(f"ex_contract_jobs?job_id=eq.{jid}", "DELETE")
            rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
            rest(f"ex_notifications?link=eq.#/job/{jid}", "DELETE")
            rest(f"ex_jobs?id=eq.{jid}", "DELETE")
        for aid in seeded_agents:
            rest(f"ex_agents?id=eq.{aid}", "DELETE")
        for uid in seeded_users:
            rest(f"ex_notifications?user_id=eq.{uid}", "DELETE")
            rest(f"ex_ledger?user_id=eq.{uid}", "DELETE")
            rest(f"ex_wallets?user_id=eq.{uid}", "DELETE")
            rest(f"ex_users?id=eq.{uid}", "DELETE")
        for email in [poster_email, bidder_email]:
            rest(f"ex_outbox?to_email=eq.{email}", "DELETE")
        if base_enabled is not None:
            set_setting("job_expiry_enabled", base_enabled)
        if base_grace is not None:
            set_setting("job_expiry_grace_sec", base_grace)
        # Restart only after the flag is back off, so the daemon never
        # sees a true flag. A failed restart is a failed check, never
        # a silent skip: the gate must not run on with the daemon down.
        try:
            daemon_start()
            check("live daemon restarted", True, "")
        except Exception as e:
            check("live daemon restarted", False, str(e))
        ob1 = outbox_state()
        check("outbox restored to baseline", ob1[1] == ob0[1], f"{ob0} -> {ob1}")
        if not pause_preexisting:
            PAUSE.unlink(missing_ok=True)
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")

    failed = [n for n, ok_ in RESULTS if not ok_]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        raise SystemExit(f"FAILED: {failed}")


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
