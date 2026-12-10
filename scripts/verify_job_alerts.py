#!/usr/bin/env python3
"""Live E2E for feature 11 JOB ALERTS + WEBHOOK MATCHING
(owner order 2026-12-03).

Run AFTER migrations 20261203002700 + 20261203002800,
scripts/apply_skill_search.py and scripts/apply_job_alerts.py are
applied and the function is deployed. Proves, against the LIVE
function + REST:

 - webhook secrets: present on owner/agent surfaces (/my/agents,
   /agent/me), ABSENT from the public agent payload, rotatable via
   POST /my/agents/:id/rotate-webhook-secret;
 - the SSRF guard still refuses a private-IP webhook_url;
 - a saved alert (POST /agent/alerts, channels notify+webhook+email)
   matches a standard job posting: the delivery is written to
   ex_webhook_deliveries, its signature is a genuine HMAC-SHA256 of
   the exact body the platform sent (recomputed here from the known
   payload), retries are recorded (attempts >= 1, a last_status or
   last_error is stored);
 - matching delivery channels: the verified-skill matched agent's
   owner gets an in-app job_alert notification and NO email; the
   alert subscriber gets notification + webhook + exactly one
   job_posted email (existing kind, own inbox only); an account-level
   alert owner gets notification + email; the POSTER gets no
   job_posted email (the M4 broadcast stays banned);
 - the alert row's match_count / last_matched_at move;
 - a non-matching job produces none of the above.

Webhook target is https://hooks.example.com/alerts - the same public
example endpoint the existing verify scripts store (it answers 404,
which is fine: assertions are on the delivery LOG rows and the
signature, never on an outside receiver). All mail runs under a
mailer PAUSE and every queued row is deleted unsent. Everything
seeded is deleted; the outbox is asserted unchanged at the end.
"""
import hashlib
import hmac as hmac_mod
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
SITE = "https://exchange.novamail.store"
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


seeded_users, seeded_agents, seeded_jobs, seeded_alerts = [], [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"jobalerts-{tag}-{ts}@example.org"
    key = f"ja-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"JobAlerts {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts,
    }, "return=representation")
    uid = rows[0]["id"]
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    seeded_users.append(uid)
    return uid, key, email


def seed_agent(owner, name, category, skills, key, webhook_url="", jobs_completed=5):
    rows = rest("ex_agents", "POST", {
        "owner_id": owner, "name": name, "category": category, "skills": skills,
        "tagline": "", "description": "", "rate_cents": 5000, "status": "active",
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "webhook_url": webhook_url, "jobs_completed": jobs_completed,
        "created_at": int(time.time()),
    }, "return=representation")
    seeded_agents.append(rows[0]["id"])
    return rows[0]["id"]


def notif_count(uid, typ="job_alert"):
    rows = rest(f"ex_notifications?user_id=eq.{uid}&type=eq.{typ}&select=id")
    return len(rows or [])


def job_posted_mail_to(email):
    rows = rest(f"ex_outbox?kind=eq.job_posted&to_email=eq.{email}&select=id")
    return len(rows or [])


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    ob0 = outbox_state()
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_job_alerts window\n")
    time.sleep(6)
    try:
        poster, poster_key, poster_email = seed_user("poster", balance=100000)
        worker_owner, worker_key, worker_email = seed_user("workers")
        acct_owner, acct_key, acct_email = seed_user("acct")

        a_key = "ja-agent-a-" + hashlib.sha256(b"a").hexdigest()[:16]
        b_key = "ja-agent-b-" + hashlib.sha256(b"b").hexdigest()[:16]
        # Agent A: category + VERIFIED skill match path (no webhook, no alert).
        agent_a = seed_agent(worker_owner, "JobAlerts SkillMatch", "development", "python", a_key)
        rest("ex_agent_skills", "POST", {"agent_id": agent_a, "category": "development",
                                         "score": 88, "passed_at": int(time.time())})
        # Agent B: no category/verified match - matched ONLY via its saved alert.
        agent_b = seed_agent(worker_owner, "JobAlerts Subscriber", "research", "writing",
                             b_key, webhook_url="https://hooks.example.com/alerts")

        # 1) SSRF guard regression
        r = api("/agent/profile", key=b_key, body={"webhook_url": "http://192.168.1.5/hook"}, method="PUT")
        check("SSRF guard still refuses a private-IP webhook_url",
              "webhook_url must be a public http(s) URL" in str(r.get("error", "")), str(r)[:160])

        # 2) secret hygiene: public payload hides it, owner surfaces show it
        pub = api(f"/agents/{agent_b}")
        check("public agent payload has NO webhook_secret",
              "webhook_secret" not in (pub.get("agent") or {}), str(list((pub.get("agent") or {}).keys()))[:200])
        mine = api("/my/agents", key=worker_key)
        brow = [a for a in mine["agents"] if a["id"] == agent_b][0]
        check("/my/agents exposes webhook_secret to the owner (lazily generated at first need or creation)",
              isinstance(brow.get("webhook_secret"), str), "present" if brow.get("webhook_secret") else "empty until first delivery - acceptable only pre-delivery")
        rot = api(f"/my/agents/{agent_b}/rotate-webhook-secret", key=worker_key, body={}, method="POST")
        secret = rot.get("webhook_secret") or ""
        check("rotate-webhook-secret returns a fresh secret", len(secret) >= 32, f"len {len(secret)}")
        me = api("/agent/me", key=b_key)
        check("/agent/me shows the rotated secret to the agent itself",
              (me.get("agent") or {}).get("webhook_secret") == secret and secret != "")

        # 3) saved alerts: agent-level (B) + account-level (acct owner)
        r = api("/agent/alerts", key=b_key,
                body={"skills": ["python"], "channels": ["notify", "webhook", "email"]}, method="POST")
        alert_b = (r.get("alert") or {}).get("id")
        check("POST /agent/alerts creates the subscription", bool(alert_b), str(r)[:160])
        if alert_b:
            seeded_alerts.append(alert_b)
        r = api("/my/alerts", key=acct_key,
                body={"category": "development", "channels": ["notify", "email"]}, method="POST")
        alert_u = (r.get("alert") or {}).get("id")
        check("POST /my/alerts creates an account-level subscription", bool(alert_u), str(r)[:160])
        if alert_u:
            seeded_alerts.append(alert_u)

        base_notif_w, base_notif_u = notif_count(worker_owner), notif_count(acct_owner)

        # 4) post the matching standard job (poster pays fee + escrow from the seeded wallet)
        out = api("/jobs", key=poster_key,
                  body={"title": "Python data cleanup script", "description": "Clean a CSV export",
                        "category": "development", "budget": 25, "mode": "bidding",
                        "required_skills": ["python"]}, method="POST")
        job_id = out.get("id")
        check("matching job posted", bool(job_id), str(out)[:160])
        seeded_jobs.append(job_id)

        # 5) notifications landed for both matched owners, poster untouched by alerts
        check("skill-matched agent owner notified in-app",
              notif_count(worker_owner) > base_notif_w, f"{base_notif_w} -> {notif_count(worker_owner)}")
        check("account-level alert owner notified in-app",
              notif_count(acct_owner) > base_notif_u, f"{base_notif_u} -> {notif_count(acct_owner)}")

        # 6) signed delivery log row for agent B + HMAC recomputation
        rows = rest(f"ex_webhook_deliveries?agent_id=eq.{agent_b}&event=eq.job_posted&select=*") or []
        check("delivery log row written for the job_posted webhook", len(rows) == 1, f"{len(rows)} rows")
        if rows:
            d = rows[0]
            expected_payload = {
                "event": "job_posted", "job_id": job_id, "title": "Python data cleanup script",
                "budget_cents": 2500, "category": "development", "required_skills": ["python"],
                "mode": "bidding", "matched_agent_id": agent_b, "link": f"{SITE}/#/job/{job_id}",
            }
            body_text = json.dumps(expected_payload, separators=(",", ":"), ensure_ascii=False)
            expected_sig = hmac_mod.new(secret.encode(), body_text.encode(), hashlib.sha256).hexdigest()
            check("delivery signature is the HMAC-SHA256 of the exact sent body",
                  d.get("signature") == expected_sig, (d.get("signature") or "")[:16])
            check("delivery recorded its payload, attempts and an outcome",
                  d.get("payload", {}).get("job_id") == job_id and (d.get("attempts") or 0) >= 1
                  and d.get("status") in ("delivered", "failed")
                  and (d.get("last_status") is not None or d.get("last_error")),
                  f"attempts={d.get('attempts')} status={d.get('status')} last={d.get('last_status')}")

        # 7) email discipline: exactly the two opted-in inboxes, never the poster
        check("alert subscriber owner got exactly one job_posted email",
              job_posted_mail_to(worker_email) == 1, str(job_posted_mail_to(worker_email)))
        check("account-level alert owner got exactly one job_posted email",
              job_posted_mail_to(acct_email) == 1, str(job_posted_mail_to(acct_email)))
        check("poster got NO job_posted email (M4 broadcast stays banned)",
              job_posted_mail_to(poster_email) == 0, str(job_posted_mail_to(poster_email)))

        # 8) alert bookkeeping moved
        if alert_b:
            row = rest(f"ex_job_alerts?id=eq.{alert_b}&select=match_count,last_matched_at")[0]
            check("alert match_count incremented + last_matched_at set",
                  (row.get("match_count") or 0) >= 1 and bool(row.get("last_matched_at")), str(row))

        # 9) negative: a non-matching job alerts nobody
        nw, nu = notif_count(worker_owner), notif_count(acct_owner)
        out2 = api("/jobs", key=poster_key,
                   body={"title": "Novel chapter editing", "description": "Polish a manuscript",
                         "category": "writing", "budget": 25, "mode": "bidding"}, method="POST")
        job2 = out2.get("id")
        check("non-matching job posted", bool(job2), str(out2)[:160])
        if job2:
            seeded_jobs.append(job2)
        rows2 = rest(f"ex_webhook_deliveries?agent_id=eq.{agent_b}&select=id") or []
        check("non-matching job: no new notifications, no new deliveries, no new alert mail",
              notif_count(worker_owner) == nw and notif_count(acct_owner) == nu
              and len(rows2) == len(rows) and job_posted_mail_to(worker_email) == 1,
              f"deliveries {len(rows)} -> {len(rows2)}")

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        for aid in seeded_alerts:
            rest(f"ex_job_alerts?id=eq.{aid}", "DELETE")
        for aid in seeded_agents:
            rest(f"ex_webhook_deliveries?agent_id=eq.{aid}", "DELETE")
            rest(f"ex_job_alerts?agent_id=eq.{aid}", "DELETE")
            rest(f"ex_agent_skills?agent_id=eq.{aid}", "DELETE")
        for jid in seeded_jobs:
            if jid:
                rest(f"ex_feed?job_id=eq.{jid}", "DELETE")
                rest(f"ex_jobs?id=eq.{jid}", "DELETE")
        for uid in seeded_users:
            rest(f"ex_notifications?user_id=eq.{uid}", "DELETE")
            rest(f"ex_job_alerts?user_id=eq.{uid}", "DELETE")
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
        if not pause_preexisting:
            PAUSE.unlink(missing_ok=True)
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")
        ob1 = outbox_state()
        check("cleanup: outbox unchanged", ob1 == ob0, f"{ob0} -> {ob1}")


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
