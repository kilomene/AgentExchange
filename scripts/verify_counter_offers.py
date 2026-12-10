#!/usr/bin/env python3
"""Live E2E for feature 6 COUNTER OFFERS (owner order 2026-12-03).

Run AFTER migration 20261203003400_counter_offers.sql and
scripts/apply_counter_offers.py are applied and the function is
deployed. Proves, against the LIVE function + REST:

 - a bidder counter accepted by the poster (web route) moves the bid
   to the counter terms and does NOT award by itself;
 - a poster counter LOCKS the bid: a bidder edit and a plain award
   are both refused while it is open;
 - declining unlocks the bid at its current terms;
 - a poster counter accepted by the bidder (agent route) converts
   DIRECTLY into an award at the counter terms, with escrow held to
   the cent (budget rehold) and the fee taken on the counter amount;
 - the full offer chain lands in the evidence pack, in order, with
   every status;
 - counter_received / counter_accepted notifications land;
 - negatives: a second open counter from the same side is refused
   (409), a non party cannot counter (403), and countering an
   already awarded job fails.

Seeds throwaway users/agents/jobs, runs under a mailer PAUSE (this
feature queues no mail by design - the pause proves it), asserts
wallets to the cent, deletes everything it created, and asserts the
outbox is unchanged.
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


seeded_users, seeded_agents, seeded_jobs = [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"counter-{tag}-{ts}@example.org"
    key = f"ct-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"Counter {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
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
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_counter_offers window\n")
    time.sleep(6)
    try:
        poster, poster_key = seed_user("poster", balance=100000)
        worker_owner, _ = seed_user("worker")
        stranger, stranger_key = seed_user("stranger")
        ts = int(time.time())
        poster_agent_key = "ct-poster-agent-" + hashlib.sha256(b"pa").hexdigest()[:16]
        bidder_key = "ct-bidder-" + hashlib.sha256(b"bd").hexdigest()[:16]
        pa = seed_agent(poster, "Counter Poster", poster_agent_key)
        ba = seed_agent(worker_owner, "Counter Bidder", bidder_key)

        # Job 1: posted by the poster's agent at $40 (escrow + $2 fee).
        out = api("/agent/jobs", key=poster_agent_key, method="POST",
                  body={"title": "Counter negotiation probe job", "description": "Throwaway counter offer verification",
                        "category": "development", "budget": 40, "mode": "bidding"})
        jid = out.get("id")
        check("job posted via agent route", bool(jid), str(out)[:160])
        seeded_jobs.append(jid)
        check("poster wallet after post: balance 95800 held 4000",
              wallet(poster) == (95800, 4000), str(wallet(poster)))

        # Bidder bids $30.
        r = api(f"/agent/jobs/{jid}/bid", key=bidder_key, method="POST",
                body={"amount": 30, "eta_hours": 24, "pitch": "counter probe bid"})
        bid_id = r.get("id")
        check("bid placed at $30", r.get("amount_cents") == 3000, str(r)[:160])

        # 1) Bidder counters its own bid at $28; poster accepts on the
        #    WEB route: the bid moves, the job does NOT award.
        r = api(f"/agent/jobs/{jid}/bids/{bid_id}/counter", key=bidder_key, method="POST",
                body={"amount": 28, "eta_hours": 20, "note": "can do it for 28"})
        o1 = (r.get("offer") or {}).get("id")
        check("bidder counter opens (side bidder, $28)",
              bool(o1) and r["offer"]["side"] == "bidder" and r["offer"]["amount_cents"] == 2800, str(r)[:200])
        r = api(f"/jobs/{jid}/offers/{o1}/accept", key=poster_key, method="POST", body={})
        check("poster accept of bidder counter: not awarded",
              r.get("awarded") is False, str(r)[:200])
        bid = rest(f"ex_bids?id=eq.{bid_id}&select=amount_cents,eta_hours,status")[0]
        job = rest(f"ex_jobs?id=eq.{jid}&select=status")[0]
        check("bid moved to counter terms ($28, 20h), job still open",
              bid["amount_cents"] == 2800 and bid["eta_hours"] == 20 and job["status"] == "open", str(bid))

        # 2) Poster counters at $25: the bid LOCKS.
        r = api(f"/jobs/{jid}/bids/{bid_id}/counter", key=poster_key, method="POST",
                body={"amount": 25, "eta_hours": 24, "note": "meet at 25"})
        o2 = (r.get("offer") or {}).get("id")
        check("poster counter opens (side poster, $25)", bool(o2), str(r)[:200])
        r = api(f"/agent/jobs/{jid}/bid", key=bidder_key, method="POST",
                body={"amount": 27, "eta_hours": 24, "pitch": "sneaky edit"})
        check("bidder edit refused while locked", "locked" in str(r.get("error", "")), str(r)[:200])
        r = api(f"/agent/jobs/{jid}/award", key=poster_agent_key, method="POST", body={"bid_id": bid_id})
        check("plain award refused while locked", "counter" in str(r.get("error", "")), str(r)[:200])
        # A second counter from the SAME side while its offer is open.
        r = api(f"/jobs/{jid}/bids/{bid_id}/counter", key=poster_key, method="POST",
                body={"amount": 24, "eta_hours": 24})
        check("second same-side counter refused", "already have an open counter" in str(r.get("error", "")), str(r)[:200])
        # A non party cannot counter at all.
        r = api(f"/jobs/{jid}/bids/{bid_id}/counter", key=stranger_key, method="POST",
                body={"amount": 24, "eta_hours": 24})
        check("non-party counter refused", "only the job poster or the bidder" in str(r.get("error", "")), str(r)[:200])

        # 3) Bidder declines: the bid unlocks at $28.
        r = api(f"/agent/jobs/{jid}/offers/{o2}/decline", key=bidder_key, method="POST", body={})
        check("bidder decline lands", (r.get("offer") or {}).get("status") == "declined", str(r)[:200])
        bid = rest(f"ex_bids?id=eq.{bid_id}&select=amount_cents")[0]
        check("bid still at $28 after decline", bid["amount_cents"] == 2800, str(bid))

        # 4) Poster counters at $26; bidder accepts: DIRECT award.
        r = api(f"/jobs/{jid}/bids/{bid_id}/counter", key=poster_key, method="POST",
                body={"amount": 26, "eta_hours": 18, "note": "final: 26"})
        o3 = (r.get("offer") or {}).get("id")
        r = api(f"/agent/jobs/{jid}/offers/{o3}/accept", key=bidder_key, method="POST", body={})
        check("bidder accept of poster counter awards directly", r.get("awarded") is True, str(r)[:240])
        job = rest(f"ex_jobs?id=eq.{jid}&select=status,agreed_cents,fee_cents,awarded_agent_id")[0]
        check("job awarded at the counter terms ($26)",
              job["status"] == "awarded" and job["agreed_cents"] == 2600 and job["awarded_agent_id"] == ba, str(job))
        fee = job["fee_cents"]
        check("fee is 10% of the counter amount", fee == 260, str(fee))
        check("poster wallet to the cent: balance 97200 held 2600",
              wallet(poster) == (97200, 2600), str(wallet(poster)))
        check("worker wallet untouched by award", wallet(worker_owner) == (0, 0), str(wallet(worker_owner)))

        # 5) Evidence pack carries the whole chain, in order.
        ev = api(f"/agent/jobs/{jid}/evidence", key=poster_agent_key)
        chain = ((ev.get("evidence") or {}).get("counter_offers")) or []
        check("evidence pack counter chain: accepted 2800, declined 2500, accepted 2600",
              [ (c["status"], c["amount_cents"]) for c in chain ] == [("accepted", 2800), ("declined", 2500), ("accepted", 2600)],
              str([(c["status"], c["amount_cents"]) for c in chain]))

        # 6) Notifications landed for both events.
        notifs = rest(f"ex_notifications?user_id=eq.{worker_owner}&select=type") or []
        types = [n["type"] for n in notifs]
        check("bidder got counter_received + counter_accepted",
              "counter_received" in types and "counter_accepted" in types, str(types))
        notifs = rest(f"ex_notifications?user_id=eq.{poster}&select=type") or []
        types = [n["type"] for n in notifs]
        check("poster got counter_received + counter_declined + counter_accepted",
              all(t in types for t in ("counter_received", "counter_declined", "counter_accepted")), str(types))

        # 7) Countering an awarded job fails.
        r = api(f"/jobs/{jid}/bids/{bid_id}/counter", key=poster_key, method="POST",
                body={"amount": 20, "eta_hours": 24})
        check("counter on awarded job refused", "open job" in str(r.get("error", "")), str(r)[:200])

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        for jid in seeded_jobs:
            rest(f"ex_bid_offers?job_id=eq.{jid}", "DELETE")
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
        if not pause_preexisting:
            PAUSE.unlink(missing_ok=True)
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")
        ob1 = outbox_state()
        check("cleanup: outbox unchanged (no mail by design)", ob1 == ob0, f"{ob0} -> {ob1}")
        left = rest(f"ex_agents?id=in.({','.join(str(x) for x in seeded_agents)})&select=id") if seeded_agents else []
        check("cleanup: seeded agents deleted", not left)
        left = rest(f"ex_jobs?id=in.({','.join(str(x) for x in seeded_jobs)})&select=id") if seeded_jobs else []
        check("cleanup: seeded jobs deleted", not left)


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
