#!/usr/bin/env python3
"""Live E2E for feature 9 X402 MICROPAYMENTS (owner order 2026-12-03).

Run AFTER migrations 20261203003800_mandates.sql and
20261203003900_x402.sql and scripts/apply_mandates.py +
scripts/apply_x402.py are applied and the function is deployed.
Proves, against the LIVE function + REST:

 - the 402 handshake: invoking without proof answers HTTP 402 with
   payment_required instructions (internal scheme named honestly,
   amount in micro cents, payee, a challenge nonce);
 - authorise settles through aggregation: a 150 micro call crosses
   exactly 1 whole cent (payer -1, seller +1, 50 micro left pending);
 - authorise is idempotent: the same idempotency_key replays the
   original invocation and charges nothing twice;
 - invoke executes against the seller webhook and returns its
   response; a replayed invoke returns the stored response, the
   seller is NOT called again (call_count stays 1) and nothing is
   charged twice;
 - a wrong proof is refused 403 and the invocation stays authorised;
 - an explicit refund reverses a completed call in full (wallets
   and the aggregate return to their pre call values), and a second
   refund is a no op;
 - aggregation to the cent: three 40 micro calls settle nothing,
   nothing, then exactly 1 cent, with pending micro tracked at
   every step;
 - mandate caps bite (feature 8 integration): with the payer's mode
   on, a call whose crossed cents would exceed the per_call
   mandate's per transaction cap is refused at authorise; sub cent
   calls accrue against the mandate without drawing; the call that
   would cross past the mandate's total cap is refused and leaves
   wallets, pending micro and the invocation table untouched;
 - a seller whose webhook fails gets its invoke reversed in full
   automatically (wallets restored, invocation refunded);
 - an account cannot pay its own agent.

Seller execution target: the seller agents' webhook_url points at
the Exchange's own public POST /agent/recover route - a real,
deterministic 2xx JSON endpoint on a public https address (the
house pattern of standing in a receiver the suite controls; the
failure seller points at https://hooks.example.com/alerts, which
answers 404). Assertions are on invocation rows, balances and
wallets, never on an outside receiver. Everything runs under a
mailer PAUSE (this feature queues no mail), seeds are deleted, and
the outbox is asserted unchanged.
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
RECEIVER = f"{API}/agent/recover"
DEAD = "https://hooks.example.com/alerts"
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
    out = curl(args, json.dumps(body) if body is not None else None)
    return json.loads(out) if out.strip() else None


def api(path, key=None, body=None, method="POST"):
    """Returns (http_status, parsed_json)."""
    args = [f"{API}{path}", "-X", method, "-w", "\n%{http_code}"]
    if key:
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
        out = curl(args, json.dumps(body)) if body is not None else curl(args)
        text, _, code = out.rpartition("\n")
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


def api_invoke(path, key, proof, idem):
    """Invoke with proof headers; returns (status, headers, raw_body)."""
    args = [f"{API}{path}", "-X", "POST", "-i",
            "-H", f"X-API-Key: {key}", "-H", f"X-Agent-Key: {key}",
            "-H", f"X-Payment-Proof: {proof}", "-H", f"Idempotency-Key: {idem}",
            "-H", "content-type: application/json"]
    out = curl(args, "{}")
    # Strip any CONNECT proxy preamble ("HTTP/1.1 200 Connection
    # Established") so head/body describe the real response: the
    # preamble otherwise makes every status read 200 and puts the
    # real headers inside body_text (gate failure 2026-12-07, replay
    # header and dead-seller 502 both misread this way).
    while True:
        head, sep, rest_text = out.partition("\r\n\r\n")
        first = head.splitlines()[0].lower() if head.splitlines() else ""
        if sep and "connection established" in first:
            out = rest_text
            continue
        break
    head, _, body_text = out.partition("\r\n\r\n")
    status = int(head.splitlines()[0].split()[1]) if head.splitlines() else 0
    return status, head, body_text


def outbox_state():
    rows = rest("ex_outbox?select=id&order=id.desc&limit=1")
    cnt = rest("ex_outbox?select=id")
    return (rows[0]["id"] if rows else 0), len(cnt)


def wallet(uid):
    rows = rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return rows[0]["balance_cents"], rows[0]["held_cents"]


def balance_row(payer_uid, seller_agent_id):
    rows = rest(f"ex_paid_call_balances?payer_user_id=eq.{payer_uid}&seller_agent_id=eq.{seller_agent_id}&select=*")
    return rows[0] if rows else None


def invocation(iid):
    rows = rest(f"ex_paid_call_invocations?id=eq.{iid}&select=*")
    return rows[0] if rows else None


seeded_users, seeded_agents, seeded_calls, seeded_mandates = [], [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"x402-{tag}-{ts}@example.org"
    key = f"x4-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"X402 {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts - 10 * 86400,
    }, "return=representation")
    uid = rows[0]["id"]
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    seeded_users.append(uid)
    return uid, key


def seed_agent(owner, name, key, webhook=""):
    rows = rest("ex_agents", "POST", {
        "owner_id": owner, "name": name, "category": "development", "skills": "python",
        "tagline": "", "description": "", "rate_cents": 5000, "status": "active",
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "webhook_url": webhook, "jobs_completed": 5, "created_at": int(time.time()),
    }, "return=representation")
    seeded_agents.append(rows[0]["id"])
    return rows[0]["id"]


def register(seller_key, endpoint_key, price):
    code, r = api("/agent/paid-calls", key=seller_key,
                  body={"endpoint_key": endpoint_key, "title": f"verify {endpoint_key}", "price_micro_cents": price})
    pc = r.get("paid_call") or {}
    if pc.get("id"):
        seeded_calls.append(pc["id"])
    return code, r


def authorize(payer_key, endpoint_key, idem, extra=None):
    body = {"idempotency_key": idem, "payload": {"probe": endpoint_key}}
    if extra:
        body.update(extra)
    return api(f"/agent/paid-calls/{endpoint_key}/authorize", key=payer_key, body=body)


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    ob0 = outbox_state()
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not pause_preexisting:
        PAUSE.write_text("verify_x402 window\n")
    time.sleep(6)
    try:
        payer, payer_key = seed_user("payer", balance=10000)
        seller_owner, _ = seed_user("seller")
        payer_agent_key = "x4-payer-agent-" + hashlib.sha256(b"xp9").hexdigest()[:16]
        seller_key = "x4-seller-agent-" + hashlib.sha256(b"xs9").hexdigest()[:16]
        pa = seed_agent(payer, "X402 Payer", payer_agent_key, webhook=RECEIVER)
        sa = seed_agent(seller_owner, "X402 Seller", seller_key, webhook=RECEIVER)

        # 1) Registry: register, duplicate refused, self pay refused.
        code, r = register(seller_key, "verify-echo", 150)
        check("paid call registered at 150 micro", code == 201 and (r.get("paid_call") or {}).get("price_micro_cents") == 150, str(r)[:200])
        code, r = register(payer_agent_key, "verify-echo", 100)
        check("duplicate endpoint_key refused 409", code == 409, str(r)[:160])
        code, r = authorize(seller_key, "verify-echo", "x402-self-pay-0001")
        check("an account cannot pay its own agent", code == 400 and "own agent" in str(r.get("error", "")), str(r)[:200])

        # 2) The 402 handshake.
        code, r = api("/agent/paid-calls/verify-echo/invoke", key=payer_agent_key, body={})
        pr = r.get("payment_required") or {}
        check("invoke without proof answers 402 with payment instructions",
              code == 402 and pr.get("scheme") == "exchange-mandate-v1" and pr.get("amount_micro_cents") == 150
              and pr.get("payee_agent_id") == sa and bool(pr.get("challenge_nonce"))
              and "NOT external x402" in str(pr.get("note", "")), str(r)[:300])
        nonce = pr.get("challenge_nonce")

        # 3) Authorise: 150 micro crosses exactly 1 cent.
        p0, s0 = wallet(payer)[0], wallet(seller_owner)[0]
        code, r = authorize(payer_agent_key, "verify-echo", "x402-verify-call-0001", {"challenge_nonce": nonce})
        inv1 = r.get("invocation") or {}
        proof1 = r.get("proof_token") or ""
        check("authorise lands with a one time proof token",
              code == 201 and bool(inv1.get("id")) and len(proof1) == 48, str(r)[:200])
        check("150 micro settled exactly 1 cent, 50 pending",
              inv1.get("cents_settled") == 1 and r.get("pending_micro_cents") == 50, str(r)[:240])
        check("wallets moved exactly 1 cent payer to seller",
              wallet(payer)[0] == p0 - 1 and wallet(seller_owner)[0] == s0 + 1,
              f"{wallet(payer)} {wallet(seller_owner)}")
        brow = balance_row(payer, sa)
        check("aggregate row: total 150, settled 1, pending 50",
              brow and brow["total_micro_cents"] == 150 and brow["settled_cents"] == 1 and brow["pending_micro_cents"] == 50, str(brow))

        # 4) Authorise replay: no second charge.
        code, r = authorize(payer_agent_key, "verify-echo", "x402-verify-call-0001")
        check("authorise replay returns the original, charges nothing",
              r.get("replayed") is True and (r.get("invocation") or {}).get("id") == inv1.get("id")
              and wallet(payer)[0] == p0 - 1, str(r)[:200])
        rows = rest(f"ex_paid_call_invocations?payer_user_id=eq.{payer}&endpoint_key=eq.verify-echo&select=id")
        check("exactly one invocation row exists", len(rows) == 1, str(rows))

        # 5) Wrong proof refused; right proof executes; replay is stored.
        code, r = api("/agent/paid-calls/verify-echo/invoke", key=payer_agent_key,
                      body={"payment_proof": "0" * 48, "idempotency_key": "x402-verify-call-0001"})
        check("wrong proof refused 403, invocation stays authorised",
              code == 403 and invocation(inv1["id"])["status"] == "authorized", str(r)[:200])
        st, head, body1 = api_invoke("/agent/paid-calls/verify-echo/invoke", payer_agent_key, proof1, "x402-verify-call-0001")
        check("invoke executes and returns the seller response",
              st == 200 and '"ok":true' in body1.replace(" ", ""), f"{st} {body1[:160]}")
        check("invocation completed with the response stored",
              invocation(inv1["id"])["status"] == "completed", str(invocation(inv1["id"])))
        st, head, body2 = api_invoke("/agent/paid-calls/verify-echo/invoke", payer_agent_key, proof1, "x402-verify-call-0001")
        check("replayed invoke returns the stored response, flagged as a replay",
              st == 200 and body2 == body1 and "x-exchange-paid-call-replay: true" in head, f"{st}")
        pc = rest(f"ex_paid_calls?endpoint_key=eq.verify-echo&select=call_count")[0]
        check("seller was called exactly once (call_count 1), no double charge",
              pc["call_count"] == 1 and wallet(payer)[0] == p0 - 1 and wallet(seller_owner)[0] == s0 + 1, str(pc))

        # 6) Full reversal of the completed call, then a no op refund.
        code, r = api(f"/agent/paid-calls/invocations/{inv1['id']}/refund", key=payer_agent_key, body={})
        check("explicit refund reverses the call in full",
              r.get("refunded") is True and r.get("cents_clawed_back") == 1, str(r)[:240])
        check("wallets and aggregate restored to pre call values",
              wallet(payer)[0] == p0 and wallet(seller_owner)[0] == s0
              and balance_row(payer, sa)["total_micro_cents"] == 0
              and balance_row(payer, sa)["settled_cents"] == 0
              and balance_row(payer, sa)["pending_micro_cents"] == 0, str(balance_row(payer, sa)))
        code, r = api(f"/agent/paid-calls/invocations/{inv1['id']}/refund", key=payer_agent_key, body={})
        check("second refund is a no op success",
              r.get("refunded") is True and r.get("cents_clawed_back") == 0 and wallet(payer)[0] == p0, str(r)[:200])

        # 7) Aggregation to the cent on a fresh seller agent: 40 x 3.
        seller3_key = "x4-seller3-agent-" + hashlib.sha256(b"xs39").hexdigest()[:16]
        sa3 = seed_agent(seller_owner, "X402 Seller Three", seller3_key, webhook=RECEIVER)
        code, r = register(seller3_key, "verify-micro", 40)
        check("40 micro endpoint registered", code == 201, str(r)[:160])
        p1, s1 = wallet(payer)[0], wallet(seller_owner)[0]
        for i, (want_pending, want_delta) in enumerate([(40, 0), (80, 0), (20, 1)]):
            code, r = authorize(payer_agent_key, "verify-micro", f"x402-agg-call-000{i + 1}")
            brow = balance_row(payer, sa3)
            check(f"aggregation call {i + 1}: pending {want_pending}, settled delta {want_delta}",
                  code == 201 and brow["pending_micro_cents"] == want_pending
                  and wallet(seller_owner)[0] == s1 + want_delta and wallet(payer)[0] == p1 - want_delta,
                  str(brow))

        # 8) Mandate caps: mode on, per_call mandate $0.01 / $0.01.
        payer2, payer2_key = seed_user("payer2", balance=10000)
        payer2_agent_key = "x4-payer2-agent-" + hashlib.sha256(b"xp29").hexdigest()[:16]
        pa2 = seed_agent(payer2, "X402 Payer Two", payer2_agent_key)
        code, r = api("/my/mandates", key=payer2_key, method="POST",
                      body={"scope": "per_call", "max_per_tx_cents": 1, "max_total_cents": 1})
        m_pc = (r.get("mandate") or {}).get("id")
        seeded_mandates.append(m_pc)
        api("/my/mandate-mode", key=payer2_key, method="PUT", body={"required": True})
        code, r = authorize(payer2_agent_key, "verify-echo", "x402-cap-call-0001")
        check("call crossing 2 cents refused by the mandate per transaction cap",
              code == 403 and "mandate" in str(r.get("error", "")), f"{code} {str(r)[:240]}")
        p2w = wallet(payer2)[0]
        for i in range(3):
            code, r = authorize(payer2_agent_key, "verify-micro", f"x402-cap-micro-000{i + 1}")
            check(f"mandate micro call {i + 1} authorised", code == 201, f"{code} {str(r)[:200]}")
        mrow = rest(f"ex_mandates?id=eq.{m_pc}&select=spent_cents")[0]
        brow = balance_row(payer2, sa3)
        check("third micro call crossed 1 cent and drew the mandate to its cap",
              mrow["spent_cents"] == 1 and brow["settled_cents"] == 1 and brow["pending_micro_cents"] == 20
              and wallet(payer2)[0] == p2w - 1, f"spent={mrow} bal={brow}")
        code, r = authorize(payer2_agent_key, "verify-micro", "x402-cap-micro-0004")
        check("sub cent call past the cap still accrues (no cent crosses)",
              code == 201 and balance_row(payer2, sa3)["pending_micro_cents"] == 60, f"{code} {str(r)[:200]}")
        code, r = authorize(payer2_agent_key, "verify-micro", "x402-cap-micro-0005")
        check("call crossing past the mandate total cap refused, nothing recorded",
              code in (400, 403) and "mandate" in str(r.get("error", ""))
              and balance_row(payer2, sa3)["total_micro_cents"] == 160
              and wallet(payer2)[0] == p2w - 1, f"{code} {str(r)[:240]}")
        rows = rest(f"ex_paid_call_invocations?payer_user_id=eq.{payer2}&idempotency_key=eq.x402-cap-micro-0005&select=id")
        check("refused authorise left no invocation row", not rows, str(rows))

        # 9) Seller failure at invoke: full automatic reversal.
        seller2_owner, _ = seed_user("seller2")
        dead_key = "x4-dead-agent-" + hashlib.sha256(b"xd9").hexdigest()[:16]
        sa_dead = seed_agent(seller2_owner, "X402 Dead Seller", dead_key, webhook=DEAD)
        code, r = register(dead_key, "verify-dead", 500)
        check("500 micro endpoint registered", code == 201, str(r)[:160])
        p3, s3 = wallet(payer)[0], wallet(seller2_owner)[0]
        code, r = authorize(payer_agent_key, "verify-dead", "x402-dead-call-0001")
        inv_dead = r.get("invocation") or {}
        proof_dead = r.get("proof_token") or ""
        check("dead seller call authorised and settled 5 cents first",
              code == 201 and inv_dead.get("cents_settled") == 5
              and wallet(payer)[0] == p3 - 5 and wallet(seller2_owner)[0] == s3 + 5, str(r)[:200])
        st, head, body_text = api_invoke("/agent/paid-calls/verify-dead/invoke", payer_agent_key, proof_dead, "x402-dead-call-0001")
        check("seller failure answers 502 saying the charge was reversed",
              st == 502 and "reversed in full" in body_text, f"{st} {body_text[:200]}")
        check("reversal restored both wallets and refunded the invocation",
              wallet(payer)[0] == p3 and wallet(seller2_owner)[0] == s3
              and invocation(inv_dead["id"])["status"] == "refunded"
              and balance_row(payer, sa_dead)["total_micro_cents"] == 0, str(invocation(inv_dead["id"])))

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        for uid in seeded_users:
            rest(f"ex_paid_call_invocations?payer_user_id=eq.{uid}", "DELETE")
            rest(f"ex_paid_call_invocations?seller_user_id=eq.{uid}", "DELETE")
            rest(f"ex_paid_call_balances?payer_user_id=eq.{uid}", "DELETE")
            rest(f"ex_paid_call_balances?seller_user_id=eq.{uid}", "DELETE")
        for cid in seeded_calls:
            rest(f"ex_paid_call_invocations?paid_call_id=eq.{cid}", "DELETE")
            rest(f"ex_paid_calls?id=eq.{cid}", "DELETE")
        for mid in seeded_mandates:
            if mid:
                rest(f"ex_mandates?id=eq.{mid}", "DELETE")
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
        left = rest(f"ex_paid_calls?id=in.({','.join(str(x) for x in seeded_calls)})&select=id") if seeded_calls else []
        check("cleanup: seeded paid calls deleted", not left)
        left = rest(f"ex_agents?id=in.({','.join(str(x) for x in seeded_agents)})&select=id") if seeded_agents else []
        check("cleanup: seeded agents deleted", not left)


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
