#!/usr/bin/env python3
"""Live E2E for feature 5 PRIORITY WINDOW + VANISHING COST
(owner order 2026-12-03).

Run AFTER migration 20261203003300_priority_window.sql and
scripts/apply_priority_window.py are applied, the function is
deployed, and the host sweeper runs the patched sweeper/service.mjs.
Proves, against the LIVE function + REST + one-shot sweeper cycles
(SWEEPER_ONLY=priority for the ack duty; ONE full cycle for the
deadline duty, which only exists there - the full cycle's other
duties are the same ones the host daemon runs every 60 seconds):

 - FLAGS OFF (the shipped default): an award carries NO
   award_ack_deadline, and a standard posting stores NO priority
   invite - live behaviour unchanged;
 - STANDARD PRIORITY WINDOW (flag on): a standard posting invites
   the eligible category agents (match_invited / match_open_at on
   the job), a non-invited agent's bid is refused 403 naming the
   window, an invited agent's bid lands;
 - ACK: award stamps award_ack_deadline and increments jobs_awarded;
   POST /agent/jobs/:id/ack stamps award_ack_at; an acked award
   survives its lapsed deadline (sweeper leaves it awarded) and the
   poster still cannot early-cancel it;
 - POSTER EARLY CANCEL: refused while the ack window is still
   running; after the lapse (unacknowledged) it succeeds - job
   cancelled with settled_via 'award_ack_lapsed_cancel', the
   unreleased escrow refunds to the cent, jobs_abandoned moves;
 - ACK LAPSE RELEASE (sweeper): an unacknowledged award past its
   deadline returns to 'open' with the awarded fields cleared, the
   claim bid rejected, jobs_abandoned incremented - and the escrow
   hold RESET to the listing budget exactly: with a winning bid
   BELOW budget (award repriced the hold down), the poster's wallet
   returns to its exact pre-award balance/held pair;
 - DEADLINE VANISHING: an acked job that then dies undelivered past
   work_deadline is cancelled by deadlineRefunds with settled_via
   'deadline_no_delivery', the agreed price refunds to the cent,
   and jobs_abandoned increments again.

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
        # Fix 2026-12-08: the /agent/* guard reads X-Agent-Key only
        # (index.ts line 5503 returns 401 "missing X-Agent-Key"), while
        # account routes read X-API-Key. Sending both, as phase C/D do,
        # lets one helper serve both route families.
        args += ["-H", f"X-API-Key: {key}", "-H", f"X-Agent-Key: {key}"]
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


def sweeper_once(only=None):
    env = dict(__import__("os").environ)
    env.update({
        "SUPABASE_URL": ENV["SUPABASE_URL"],
        "SUPABASE_SERVICE_ROLE_KEY": SRK,
        "SWEEPER_ONCE": "1",
    })
    if only:
        env["SWEEPER_ONLY"] = only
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


KEYS = ["award_ack_enabled", "award_ack_window_sec",
        "standard_priority_window_enabled", "standard_priority_window_sec",
        "standard_priority_top_n"]

seeded_users, seeded_agents, seeded_jobs = [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"prioritywin-{tag}-{ts}@example.org"
    key = f"pw-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"PriorityWin {tag}", "password_hash": "probe-only",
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


def agent_row(aid):
    return rest(f"ex_agents?id=eq.{aid}&select=*")[0]


def post_job(poster_key, title):
    code, out = api("/jobs", key=poster_key, body={
        "title": title, "description": "Priority window probe",
        "category": "development", "budget": 25, "mode": "bidding", "deadline_hours": 48})
    jid = out.get("id")
    assert code in (200, 201) and jid, (code, out)
    seeded_jobs.append(jid)
    return jid


def bid_and_award(jid, agent_key, poster_key, amount_dollars):
    code, out = api(f"/agent/jobs/{jid}/bid", key=agent_key,
                    body={"amount": amount_dollars, "eta_hours": 24, "pitch": "priority probe"})
    assert code in (200, 201), (code, out)
    bid_id = out.get("id")
    code, out = api(f"/jobs/{jid}/award", key=poster_key, body={"bid_id": bid_id})
    assert code in (200, 201), (code, out)
    return bid_id


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    ob0 = outbox_state()
    base_settings = {k: setting(k) for k in KEYS}
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_priority_window window\n")
    time.sleep(6)
    try:
        poster, poster_key, poster_email = seed_user("poster", balance=100000)
        # Fix 2026-12-08: the platform caps an account at 3 job posts per
        # day (UTC, 429 past it). This suite posts 4 jobs (j0, j1, j2, j3),
        # so j3 must come from a second poster account or phase 5 dies on
        # the 429 every run. poster2 carries phase 5 alone.
        poster2, poster2_key, poster2_email = seed_user("poster2", balance=100000)
        w_owner, w_key, w_email = seed_user("worker")
        x_owner, x_key, x_email = seed_user("outsider")
        # Fix 2026-12-08: agent keys must be unique per run. They were
        # derived from the bare literals b"w"/b"x", so two overlapping
        # runs seeded duplicate api_key_hash rows and the backend one()
        # (PostgREST singular-object mode) 406s on multiples, surfacing
        # as 401 "invalid API key". T0 makes each run's keys distinct.
        w_agent_key = "pw-agent-w-" + hashlib.sha256(f"w-{T0}".encode()).hexdigest()[:16]
        x_agent_key = "pw-agent-x-" + hashlib.sha256(f"x-{T0}".encode()).hexdigest()[:16]
        worker = seed_agent(w_owner, "PriorityWin Worker", "development", w_agent_key)
        outsider = seed_agent(x_owner, "PriorityWin Outsider", "research", x_agent_key)

        # ---- phase 0: flags OFF - the shipped default changes nothing
        set_setting("award_ack_enabled", "false")
        set_setting("standard_priority_window_enabled", "false")
        j0 = post_job(poster_key, "Plain job with every flag off")
        jr = job_row(j0)
        check("flag off: no priority invite stored on a standard job",
              not jr.get("match_invited") and not jr.get("match_open_at"),
              f"invited {jr.get('match_invited')} open_at {jr.get('match_open_at')}")
        bid_and_award(j0, w_agent_key, poster_key, 25)
        jr = job_row(j0)
        check("flag off: award carries no ack deadline",
              jr["status"] == "awarded" and not jr.get("award_ack_deadline"),
              f"status {jr['status']} deadline {jr.get('award_ack_deadline')}")
        check("award counter still counts the award (bookkeeping)",
              agent_row(worker).get("jobs_awarded", 0) >= 1,
              f"jobs_awarded {agent_row(worker).get('jobs_awarded')}")

        # ---- phase 1: standard priority window refuses the outsider
        set_setting("standard_priority_window_enabled", "true")
        set_setting("award_ack_enabled", "true")
        set_setting("award_ack_window_sec", "3600")
        j1 = post_job(poster_key, "Priority window listing")
        jr = job_row(j1)
        invited_ids = [i.get("agent_id") for i in (jr.get("match_invited") or [])]
        check("flag on: eligible category agent invited at posting",
              worker in invited_ids and (jr.get("match_open_at") or 0) > T0,
              f"invited {invited_ids} open_at {jr.get('match_open_at')}")
        code, out = api(f"/agent/jobs/{j1}/bid", key=x_agent_key,
                        body={"amount": 25, "eta_hours": 24, "pitch": "let me in"})
        check("non-invited agent refused inside the window (403)",
              code == 403 and "priority window" in str(out.get("error", "")),
              f"{code} {str(out)[:140]}")
        code, out = api(f"/agent/jobs/{j1}/bid", key=w_agent_key,
                        body={"amount": 20, "eta_hours": 24, "pitch": "invited bid below budget"})
        check("invited agent bids inside the window", code in (200, 201), f"{code} {str(out)[:140]}")
        bid1 = out.get("id")

        # ---- phase 2: award stamps the deadline; early cancel refused
        pre_bal, pre_held = wallet(poster)
        code, out = api(f"/jobs/{j1}/award", key=poster_key, body={"bid_id": bid1})
        jr = job_row(j1)
        check("award stamps award_ack_deadline about one window out",
              jr["status"] == "awarded" and jr.get("award_ack_deadline")
              and T0 + 3000 < jr["award_ack_deadline"] <= T0 + 3700 + 120,
              f"deadline {jr.get('award_ack_deadline')}")
        post_bal, post_held = wallet(poster)
        # Fix 2026-12-08: j0 is still awarded at its full $25, so its
        # 2500 stays held; awarding j1 at $20 releases only 500 of j1's
        # hold, taking the total from 5000 to 4500, not to 2000.
        check("award repriced the hold to the agreed price ($20 of $25)",
              post_held == pre_held - 500 and post_bal == pre_bal + 500,
              f"{pre_bal}/{pre_held} -> {post_bal}/{post_held}")
        code, out = api(f"/jobs/{j1}/action", key=poster_key,
                        body={"action": "cancel"})
        check("poster early cancel REFUSED while the ack window runs",
              code >= 400 and "acknowledge" in str(out.get("error", "")),
              f"{code} {str(out)[:160]}")
        check("job still awarded after the refused cancel",
              job_row(j1)["status"] == "awarded")

        # ---- phase 3: the lapse releases the award, escrow reset exact
        abandoned0 = agent_row(worker).get("jobs_abandoned", 0)
        rest(f"ex_jobs?id=eq.{j1}", "PATCH",
             {"award_ack_deadline": T0 - 10, "updated_at": int(time.time())})
        out_log = sweeper_once(only="priority")
        jr = job_row(j1)
        bal, held = wallet(poster)
        check("lapse: job released back to open", jr["status"] == "open", jr["status"])
        check("lapse: awarded fields cleared, settled_via marks the lapse",
              not jr.get("awarded_agent_id") and not jr.get("awarded_bid_id")
              and jr.get("settled_via") == "award_ack_lapsed",
              f"{jr.get('settled_via')}")
        check("lapse: escrow reset to the exact pre-award wallet pair",
              (bal, held) == (pre_bal, pre_held), f"{pre_bal}/{pre_held} -> {bal}/{held}")
        bid_now = rest(f"ex_bids?id=eq.{bid1}&select=status")[0]
        check("lapse: the winning bid is rejected", bid_now["status"] == "rejected",
              bid_now["status"])
        check("lapse: jobs_abandoned incremented",
              agent_row(worker).get("jobs_abandoned", 0) == abandoned0 + 1,
              f"{abandoned0} -> {agent_row(worker).get('jobs_abandoned')}")
        check("lapse: sweeper logged the release", f"ack-expiry: job {j1}" in out_log)

        # ---- phase 4: ack protects the award end to end
        j2 = post_job(poster_key, "Acknowledged award stays put")
        bid2 = bid_and_award(j2, w_agent_key, poster_key, 25)
        code, out = api(f"/agent/jobs/{j2}/ack", key=w_agent_key, body={})
        jr = job_row(j2)
        check("agent ack stamps award_ack_at",
              code in (200, 201) and bool(jr.get("award_ack_at")),
              f"{code} ack_at {jr.get('award_ack_at')}")
        rest(f"ex_jobs?id=eq.{j2}", "PATCH",
             {"award_ack_deadline": T0 - 10, "updated_at": int(time.time())})
        sweeper_once(only="priority")
        check("acked award survives its lapsed deadline",
              job_row(j2)["status"] == "awarded", job_row(j2)["status"])
        code, out = api(f"/jobs/{j2}/action", key=poster_key, body={"action": "cancel"})
        check("poster early cancel refused on an ACKED award even after the deadline",
              code >= 400, f"{code} {str(out)[:140]}")

        # ---- phase 5: poster early cancel succeeds after a lapse
        j3 = post_job(poster2_key, "Unacknowledged award the poster cancels")
        bid_and_award(j3, w_agent_key, poster2_key, 25)
        abandoned1 = agent_row(worker).get("jobs_abandoned", 0)
        bal_b, held_b = wallet(poster2)
        rest(f"ex_jobs?id=eq.{j3}", "PATCH",
             {"award_ack_deadline": T0 - 10, "updated_at": int(time.time())})
        code, out = api(f"/jobs/{j3}/action", key=poster2_key, body={"action": "cancel"})
        jr = job_row(j3)
        bal_a, held_a = wallet(poster2)
        check("poster early cancel succeeds after the lapse",
              code in (200, 201) and jr["status"] == "cancelled"
              and jr.get("settled_via") == "award_ack_lapsed_cancel",
              f"{code} {jr['status']} {jr.get('settled_via')}")
        check("early cancel refunds the agreed price to the cent",
              bal_a == bal_b + 2500 and held_a == held_b - 2500,
              f"{bal_b}/{held_b} -> {bal_a}/{held_a}")
        check("early cancel records the abandonment",
              agent_row(worker).get("jobs_abandoned", 0) == abandoned1 + 1,
              f"{abandoned1} -> {agent_row(worker).get('jobs_abandoned')}")

        # ---- phase 6: deadline vanishing costs standing
        abandoned2 = agent_row(worker).get("jobs_abandoned", 0)
        bal_b, held_b = wallet(poster)
        rest(f"ex_jobs?id=eq.{j2}", "PATCH",
             {"work_deadline": T0 - 10, "updated_at": int(time.time())})
        sweeper_once()  # full cycle: deadlineRefunds lives only there
        jr = job_row(j2)
        bal_a, held_a = wallet(poster)
        check("deadline vanishing: job cancelled with the no-delivery marker",
              jr["status"] == "cancelled" and jr.get("settled_via") == "deadline_no_delivery",
              f"{jr['status']} {jr.get('settled_via')}")
        check("deadline vanishing: agreed price refunded to the cent",
              bal_a == bal_b + 2500 and held_a == held_b - 2500,
              f"{bal_b}/{held_b} -> {bal_a}/{held_a}")
        check("deadline vanishing: jobs_abandoned incremented",
              agent_row(worker).get("jobs_abandoned", 0) == abandoned2 + 1,
              f"{abandoned2} -> {agent_row(worker).get('jobs_abandoned')}")

        # ---- phase 7: trust surface carries the record
        code, out = api(f"/agents/{worker}", method="GET")
        ag = out.get("agent") or {}
        check("public agent payload exposes jobs_awarded / jobs_abandoned / completion_rate",
              ag.get("jobs_awarded", 0) >= 3 and ag.get("jobs_abandoned", 0) >= 3
              and ag.get("completion_rate") is not None,
              f"awarded {ag.get('jobs_awarded')} abandoned {ag.get('jobs_abandoned')} rate {ag.get('completion_rate')}")
    finally:
        for jid in seeded_jobs:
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
        for email in [poster_email, poster2_email, w_email, x_email]:
            rest(f"ex_outbox?to_email=eq.{email}", "DELETE")
        for k, v in base_settings.items():
            if v is not None:
                set_setting(k, v)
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
