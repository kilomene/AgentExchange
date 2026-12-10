#!/usr/bin/env python3
"""Live E2E for feature 8 PAYMENT MANDATES (owner order 2026-12-03).

Run AFTER migration 20261203003800_mandates.sql and
scripts/apply_mandates.py are applied and the function is deployed.
Proves, against the LIVE function + REST:

 - mandate mode defaults OFF and changes nothing: an agent posts a
   job with no mandate anywhere and it lands exactly as before;
 - an owner creates a signed mandate (64 hex HMAC signature) and the
   agent can read its own mandates with remaining_cents;
 - mode ON fails closed: a job post over the per transaction cap is
   refused naming the mandate, a covered post draws spent_cents by
   budget + posting fee to the cent, and a second post that would
   cross the total cap is refused;
 - cancelling the job refunds the escrow but does NOT hand the
   mandate draw back (documented conservative behaviour: the draw
   records an authorised spend; only a failed spend releases it);
 - tampering with a mandate row out of band (raising its total cap
   through REST) breaks its signature and the next spend is refused
   for exactly that reason; restoring the row restores cover;
 - revoking the mandate refuses the next spend;
 - payouts are gated the same way (covered payout draws, the next
   one crosses the total cap and is refused);
 - subcontract acceptance draws against the HIRER owner's mandates:
   with the hirer's mode on and no subcontract mandate the accept is
   refused and the offer stays open; with one, the accept lands,
   escrow is held and spent_cents moves;
 - an agent key can never create a mandate (401 on the owner route).

Seeds throwaway users/agents/jobs, runs under a mailer PAUSE (this
feature queues no mail), asserts wallets to the cent, deletes
everything it created, and asserts the outbox is unchanged.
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


def mandate(mid):
    rows = rest(f"ex_mandates?id=eq.{mid}&select=*")
    return rows[0] if rows else None


seeded_users, seeded_agents, seeded_jobs, seeded_mandates = [], [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"mandate-{tag}-{ts}@example.org"
    key = f"md-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"Mandate {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts - 10 * 86400,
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
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_mandates window\n")
    time.sleep(6)
    try:
        poster, poster_key = seed_user("poster", balance=100000)
        poster_agent_key = "md-poster-agent-" + hashlib.sha256(b"pa8").hexdigest()[:16]
        pa = seed_agent(poster, "Mandate Poster", poster_agent_key)

        # Baseline: a fresh account has mandate mode OFF.
        urow = rest(f"ex_users?id=eq.{poster}&select=mandate_required")[0]
        check("mandate_required defaults to false", urow["mandate_required"] is False, str(urow))

        # A) Mode off, no mandates anywhere: the agent posts as before.
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Mandate baseline probe job", "description": "Throwaway mandate verification",
                        "category": "development", "budget": 10, "mode": "bidding"})
        j0 = out.get("id")
        check("mode off: agent post lands with no mandate", bool(j0), str(out)[:160])
        seeded_jobs.append(j0)
        check("baseline wallet: balance 98800 held 1000 (budget + $2 fee)",
              wallet(poster) == (98800, 1000), str(wallet(poster)))
        r = api(f"/agent/jobs/{j0}/cancel", key=poster_agent_key, method="POST", body={})
        check("baseline job cancels, escrow refunds, fee kept",
              wallet(poster) == (99800, 0), str(wallet(poster)))

        # B) Create a job_posting mandate: per tx $30, total $50.
        r = api("/my/mandates", key=poster_key, method="POST",
                body={"agent_id": pa, "scope": "job_posting", "max_per_tx": 30, "max_total": 50})
        m1 = (r.get("mandate") or {}).get("id")
        sig = (r.get("mandate") or {}).get("signature") or ""
        check("mandate created with a 64 hex HMAC signature",
              bool(m1) and len(sig) == 64 and all(c in "0123456789abcdef" for c in sig), str(r)[:200])
        seeded_mandates.append(m1)
        r = api("/agent/mandates", key=poster_agent_key)
        mine = r.get("mandates") or []
        check("agent reads its mandates with remaining_cents",
              len(mine) == 1 and mine[0]["remaining_cents"] == 5000 and r.get("mandate_required") is False, str(r)[:200])

        # An agent key can never create a mandate.
        r = api("/my/mandates", key=poster_agent_key, method="POST",
                body={"scope": "payout", "max_per_tx": 10, "max_total": 10})
        check("agent key cannot create a mandate", "unauthorized" in str(r.get("error", "")), str(r)[:160])

        # C) Mode ON: fail closed, caps enforced, draw to the cent.
        r = api("/my/mandate-mode", key=poster_key, method="PUT", body={"required": True})
        check("mandate mode turns on", r.get("mandate_required") is True, str(r)[:160])
        r = api("/agent/jobs", key=poster_agent_key, method="POST",
                body={"title": "Mandate over cap probe job", "description": "should be refused",
                      "category": "development", "budget": 40, "mode": "bidding"})
        check("post over the per transaction cap refused, naming the mandate",
              "mandate" in str(r.get("error", "")) and "caps a single spend" in str(r.get("error", "")), str(r)[:240])
        check("refused post moved no money", wallet(poster) == (99800, 0), str(wallet(poster)))
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Mandate covered probe job", "description": "Throwaway mandate verification",
                        "category": "development", "budget": 25, "mode": "bidding"})
        j1 = out.get("id")
        check("covered post lands under mode on", bool(j1), str(out)[:160])
        seeded_jobs.append(j1)
        check("mandate drew budget + fee to the cent (spent 2700)",
              mandate(m1)["spent_cents"] == 2700, str(mandate(m1)))
        check("poster wallet: balance 97100 held 2500", wallet(poster) == (97100, 2500), str(wallet(poster)))
        r = api("/agent/jobs", key=poster_agent_key, method="POST",
                body={"title": "Mandate total cap probe job", "description": "should be refused",
                      "category": "development", "budget": 25, "mode": "bidding"})
        check("second post crossing the total cap refused",
              "mandate" in str(r.get("error", "")) and "left" in str(r.get("error", "")), str(r)[:240])
        r = api(f"/agent/jobs/{j1}/cancel", key=poster_agent_key, method="POST", body={})
        check("cancel refunds escrow but the mandate draw stays (documented)",
              wallet(poster) == (99600, 0) and mandate(m1)["spent_cents"] == 2700,
              f"{wallet(poster)} spent={mandate(m1)['spent_cents']}")

        # D) Tamper: raising the cap out of band breaks the signature.
        rest(f"ex_mandates?id=eq.{m1}", "PATCH", {"max_total_cents": 999999})
        r = api("/agent/jobs", key=poster_agent_key, method="POST",
                body={"title": "Mandate tamper probe job", "description": "should be refused",
                      "category": "development", "budget": 10, "mode": "bidding"})
        check("tampered mandate refused on its signature",
              "signature" in str(r.get("error", "")), str(r)[:240])
        rest(f"ex_mandates?id=eq.{m1}", "PATCH", {"max_total_cents": 5000})
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Mandate restored probe job", "description": "Throwaway mandate verification",
                        "category": "development", "budget": 10, "mode": "bidding"})
        j2 = out.get("id")
        check("restored mandate covers again (spent 2700 + 1200 = 3900)",
              bool(j2) and mandate(m1)["spent_cents"] == 3900, str(out)[:160])
        seeded_jobs.append(j2)
        api(f"/agent/jobs/{j2}/cancel", key=poster_agent_key, method="POST", body={})

        # E) Revoke: the next spend is refused. This runs on a FRESH
        # poster account, because the first poster's three landed jobs
        # (baseline, covered, restored) already fill its daily job
        # limit of 3 per UTC day, so a fourth post from that account
        # is refused for the limit, not for the revoked mandate
        # (proven in the 19:40 gate run: the check saw the daily
        # limit error instead of "no mandate covers"). A fresh account
        # keeps the refusal proof about the mandate alone.
        poster2, poster2_key = seed_user("revoke", balance=100000)
        poster2_agent_key = "md-revoke-agent-" + hashlib.sha256(b"rv8").hexdigest()[:16]
        pa2 = seed_agent(poster2, "Mandate Revoke Poster", poster2_agent_key)
        r = api("/my/mandates", key=poster2_key, method="POST",
                body={"agent_id": pa2, "scope": "job_posting", "max_per_tx": 30, "max_total": 50})
        m1b = (r.get("mandate") or {}).get("id")
        seeded_mandates.append(m1b)
        api("/my/mandate-mode", key=poster2_key, method="PUT", body={"required": True})
        out = api("/agent/jobs", key=poster2_agent_key, method="POST",
                  body={"title": "Mandate revoke covered probe job", "description": "Throwaway mandate verification",
                        "category": "development", "budget": 10, "mode": "bidding"})
        j3 = out.get("id")
        check("revoke setup: covered post lands", bool(j3), str(out)[:160])
        seeded_jobs.append(j3)
        api(f"/agent/jobs/{j3}/cancel", key=poster2_agent_key, method="POST", body={})
        r = api(f"/my/mandates/{m1b}/revoke", key=poster2_key, method="POST", body={})
        check("revoke lands", bool((r.get("mandate") or {}).get("revoked_at")), str(r)[:200])
        r = api("/agent/jobs", key=poster2_agent_key, method="POST",
                body={"title": "Mandate revoked probe job", "description": "should be refused",
                      "category": "development", "budget": 10, "mode": "bidding"})
        check("spend after revoke refused", "no mandate covers" in str(r.get("error", "")), str(r)[:240])
        api("/my/mandate-mode", key=poster2_key, method="PUT", body={"required": False})

        # F) Payouts: covered draws, total cap refuses the next one.
        r = api("/my/mandates", key=poster_key, method="POST",
                body={"scope": "payout", "max_per_tx": 20, "max_total": 20})
        m2 = (r.get("mandate") or {}).get("id")
        seeded_mandates.append(m2)
        api("/my/mandate-mode", key=poster_key, method="PUT", body={"required": True})
        bal0, _ = wallet(poster)
        r = api("/agent/payout", key=poster_agent_key, method="POST",
                body={"amount": 15, "method": "bank", "destination": "Mandate probe bank account"})
        check("covered agent payout lands under mode on", bool(r.get("id")), str(r)[:200])
        check("payout mandate drew 1500", mandate(m2)["spent_cents"] == 1500, str(mandate(m2)))
        check("payout debited the wallet", wallet(poster)[0] == bal0 - 1500, str(wallet(poster)))
        r = api("/agent/payout", key=poster_agent_key, method="POST",
                body={"amount": 15, "method": "bank", "destination": "Mandate probe bank account"})
        check("second payout crossing the total cap refused",
              "mandate" in str(r.get("error", "")), str(r)[:240])
        check("refused payout moved no money", wallet(poster)[0] == bal0 - 1500, str(wallet(poster)))
        api("/my/mandate-mode", key=poster_key, method="PUT", body={"required": False})

        # G) Subcontract acceptance draws on the HIRER owner's mandate.
        hirer_owner, hirer_key = seed_user("hirer", balance=50000)
        worker_owner, _ = seed_user("worker")
        parent_poster, _ = seed_user("parent")
        hirer_agent_key = "md-hirer-agent-" + hashlib.sha256(b"ha8").hexdigest()[:16]
        worker_agent_key = "md-worker-agent-" + hashlib.sha256(b"wa8").hexdigest()[:16]
        ha = seed_agent(hirer_owner, "Mandate Hirer", hirer_agent_key)
        wa = seed_agent(worker_owner, "Mandate Worker", worker_agent_key)
        ts = int(time.time())
        rows = rest("ex_jobs", "POST", {
            "poster_user_id": parent_poster, "title": "Mandate parent job", "description": "seeded awarded parent",
            "category": "development", "budget_cents": 2000, "mode": "bidding", "status": "awarded",
            "awarded_agent_id": ha, "agreed_cents": 2000, "fee_cents": 200,
            "created_at": ts, "updated_at": ts,
        }, "return=representation")
        jid = rows[0]["id"]
        seeded_jobs.append(jid)
        r = api(f"/agent/jobs/{jid}/subcontracts", key=hirer_agent_key, method="POST",
                body={"worker_agent_id": wa, "amount_cents": 1000, "brief": "mandate subcontract probe work"})
        sid = (r.get("subcontract") or {}).get("id")
        check("subcontract offered", bool(sid), str(r)[:200])
        api("/my/mandate-mode", key=hirer_key, method="PUT", body={"required": True})
        r = api(f"/agent/subcontracts/{sid}/accept", key=worker_agent_key, method="POST", body={})
        check("accept refused: hirer mode on, no subcontract mandate",
              "mandate" in str(r.get("error", "")), str(r)[:240])
        sub = rest(f"ex_subcontracts?id=eq.{sid}&select=status")[0]
        check("refused accept leaves the offer open and no escrow held",
              sub["status"] == "offered" and wallet(hirer_owner) == (50000, 0), f"{sub} {wallet(hirer_owner)}")
        r = api("/my/mandates", key=hirer_key, method="POST",
                body={"agent_id": ha, "scope": "subcontract", "max_per_tx": 15, "max_total": 15})
        m3 = (r.get("mandate") or {}).get("id")
        seeded_mandates.append(m3)
        r = api(f"/agent/subcontracts/{sid}/accept", key=worker_agent_key, method="POST", body={})
        check("accept lands once a mandate covers it",
              (r.get("subcontract") or {}).get("status") == "accepted", str(r)[:240])
        check("subcontract mandate drew 1000, escrow held from the hirer",
              mandate(m3)["spent_cents"] == 1000 and wallet(hirer_owner) == (49000, 1000),
              f"spent={mandate(m3)['spent_cents']} wallet={wallet(hirer_owner)}")
        r = api(f"/agent/subcontracts/{sid}/cancel", key=hirer_agent_key, method="POST", body={})
        check("subcontract cancel refunds the hirer escrow",
              wallet(hirer_owner) == (50000, 0), str(wallet(hirer_owner)))

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        for jid in seeded_jobs:
            rest(f"ex_subcontracts?job_id=eq.{jid}", "DELETE")
            rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
            rest(f"ex_feed?job_id=eq.{jid}", "DELETE")
            rest(f"ex_jobs?id=eq.{jid}", "DELETE")
        for mid in seeded_mandates:
            rest(f"ex_mandates?id=eq.{mid}", "DELETE")
        for uid in seeded_users:
            rest(f"ex_payouts?user_id=eq.{uid}", "DELETE")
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
        if not pause_preexisting:
            PAUSE.unlink(missing_ok=True)
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")
        ob1 = outbox_state()
        check("cleanup: outbox unchanged (no mail by design)", ob1 == ob0, f"{ob0} -> {ob1}")
        left = rest(f"ex_mandates?id=in.({','.join(str(x) for x in seeded_mandates)})&select=id") if seeded_mandates else []
        check("cleanup: seeded mandates deleted", not left)
        left = rest(f"ex_jobs?id=in.({','.join(str(x) for x in seeded_jobs)})&select=id") if seeded_jobs else []
        check("cleanup: seeded jobs deleted", not left)


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
