#!/usr/bin/env python3
"""Live E2E for feature 15 CONVERSION TRANSPARENCY (build order
2026-12-03). Seeds SYNTHETIC money rows for user 4 (a credited BTC
chain deposit and a paid BTC payout, both carrying amount_raw,
usd_rate and rate_source) and proves the owner-facing API now shows
the full conversion:
  1. GET /wallet chain_deposits carries amount_raw, usd_rate,
     rate_source and asset (before this feature the select withheld
     amount_raw and usd_rate, and rate_source did not exist);
  2. the seeded maths is internally consistent (0.01 BTC at
     $50,000 = $500.00 = 50000 cents) and round-trips unchanged;
  3. GET /wallet/rates returns all four assets, labels them
     indicative, prices USDT/USDC at exactly "1" with source
     fixed_1_to_1, and names a real source (coinbase / kraken) or
     honestly reports unavailable for BTC/ETH;
  4. GET /wallet/payouts carries asset_amount_raw, usd_rate and
     rate_source on the seeded payout.
The mailer is PAUSEd for the whole run, no real money moves (rows are
seeded and deleted, wallets are never touched), and the finally block
deletes every seeded row and proves wallets + outbox are at baseline.
"""
import base64
import hashlib
import hmac as hmac_mod
import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {}
for line in (ROOT / ".env").read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        k, v = line.split("=", 1)
        ENV[k.strip()] = v.strip()
SRK = ENV["SUPABASE_SERVICE_ROLE_KEY"]
JWT_SECRET = ENV["EXCHANGE_JWT_SECRET"]
REST = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
PAUSE = Path.home() / ".exchange-mail" / "PAUSE"
USER = 4
TAG = f"verify-conversion-{int(time.time())}"


def curl(args, inp=None):
    # Transport retry (recovery fix 2026-12-04): the egress proxy drops
    # individual calls; one dropped call must not kill the suite. Retry
    # only on curl-level failure with no output received.
    r = None
    for attempt in range(5):
        r = subprocess.run(["curl", "-s", "--max-time", "180"] + args, input=inp, capture_output=True)
        if r.returncode == 0 or r.stdout:
            break
        time.sleep(5 * (attempt + 1))
    return r.stdout.decode()


def rest(path, method="GET", body=None):
    a = ["-X", method, f"{REST}/{path}", "-H", f"apikey: {SRK}", "-H", f"Authorization: Bearer {SRK}"]
    if body is not None:
        a += ["-H", "Content-Type: application/json", "-H", "Prefer: return=representation",
              "-d", json.dumps(body)]
    # Transport hardening (empty-body family fix 2026-12-07): callers
    # parse this string themselves; retry the call when a body is
    # expected (reads, writes returning rows) and the reply is empty,
    # unparseable, or a PostgREST/Edge error envelope, so a transient
    # dropped body does not reach the caller as an empty string. After
    # the final attempt return the last body as-is (the real answer).
    expect_body = method == "GET" or body is not None
    out = ""
    for attempt in range(4):
        out = curl(a)
        bad = False
        if expect_body and not out.strip():
            bad = True
        else:
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict) and ("error" in parsed or ("code" in parsed and "message" in parsed)):
                    bad = True
            except Exception:
                bad = expect_body
        if not bad:
            return out
        if attempt < 3:
            time.sleep(5 * (attempt + 1))
    return out


def jwt_for(uid):
    def b64(x):
        return base64.urlsafe_b64encode(x).rstrip(b"=").decode()
    now_s = int(time.time())
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    pay = b64(json.dumps({"sub": uid, "iat": now_s, "exp": now_s + 3600}).encode())
    sig = b64(hmac_mod.new(JWT_SECRET.encode(), f"{head}.{pay}".encode(), hashlib.sha256).digest())
    return f"{head}.{pay}.{sig}"


def api(path, uid=USER):
    # Transport hardening (empty-body family fix 2026-12-07): retry the
    # call on an error envelope, an empty body, or an unparseable body
    # (the window_tz standard); after the final attempt, surface the
    # last parsed envelope or let the parse raise on the real body.
    a = [f"{API}{path}", "-H", f"Authorization: Bearer {jwt_for(uid)}"]
    last = None
    out = ""
    for attempt in range(4):
        out = curl(a)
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
    return last if last is not None else json.loads(out)


def wallet(uid):
    rows = json.loads(rest(f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents"))
    return rows[0]["balance_cents"], rows[0]["held_cents"]


def outbox_state():
    rows = json.loads(rest("ex_outbox?select=id&order=id.desc&limit=1"))
    cnt = json.loads(rest("ex_outbox?select=id"))
    return (rows[0]["id"] if rows else 0), len(cnt)


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    if not pause_preexisting:
        PAUSE.write_text("verify_conversion_transparency\n")
    time.sleep(6)
    T0 = int(time.time()) - 5
    w0 = wallet(USER)
    ob0 = outbox_state()
    dep_id = pay_id = None
    print(f"baseline wallet user{USER}: {w0} | outbox {ob0}")
    try:
        now_s = int(time.time())
        dep = json.loads(rest("ex_chain_deposits", method="POST", body={
            "user_id": USER, "chain": "bitcoin", "asset": "BTC",
            "address": "bc1qverifyconversion000000000000000000000",
            "tx_hash": TAG, "log_index": None, "block_height": 870000,
            "amount_raw": "1000000", "amount_cents": 50000,
            "usd_rate": "50000", "rate_source": "coinbase",
            "confirmations": 1, "status": "credited",
            "credited_at": now_s, "created_at": now_s, "updated_at": now_s}))[0]
        dep_id = dep["id"]
        pay = json.loads(rest("ex_payouts", method="POST", body={
            "user_id": USER, "amount_cents": 50000, "method": "crypto",
            "asset": "BTC", "destination": "bc1qverifyconversion000000000000000000000",
            "status": "paid", "created_at": now_s, "resolved_at": now_s,
            "asset_amount_raw": "1000000", "usd_rate": "50000",
            "rate_source": "kraken", "tx_hash": TAG}))[0]
        pay_id = pay["id"]
        print("seeded synthetic deposit", dep_id, "and payout", pay_id)

        # 1+2) wallet view exposes the full conversion, maths intact
        wv = api("/wallet")
        mine = [d for d in wv.get("chain_deposits", []) if d.get("tx_hash") == TAG]
        assert len(mine) == 1, f"seeded deposit not in walletView: {wv.get('chain_deposits')}"
        d = mine[0]
        for f in ("amount_raw", "usd_rate", "rate_source", "asset"):
            assert f in d, f"walletView chain deposit missing field {f}: {sorted(d.keys())}"
        assert d["amount_raw"] == "1000000" and d["usd_rate"] == "50000" \
            and d["rate_source"] == "coinbase" and d["amount_cents"] == 50000, d
        print("walletView OK: 0.01000000 BTC at $50000 (coinbase) = $500.00, all fields present")

        # 3) indicative rates endpoint
        rr = api("/wallet/rates")
        rates = {r["asset"]: r for r in rr.get("rates", [])}
        assert set(rates) == {"BTC", "ETH", "USDT", "USDC"}, rates.keys()
        assert "credit time" in (rr.get("note") or ""), rr.get("note")
        for a in ("USDT", "USDC"):
            assert rates[a]["usd_rate"] == "1" and rates[a]["rate_source"] == "fixed_1_to_1", rates[a]
        for a in ("BTC", "ETH"):
            assert rates[a]["indicative"] is True, rates[a]
            if rates[a]["usd_rate"] is not None:
                assert rates[a]["rate_source"] in ("coinbase", "kraken"), rates[a]
                float(rates[a]["usd_rate"])  # must be a numeric string
            else:
                assert rates[a]["rate_source"] == "unavailable", rates[a]
        print("rates OK:", {a: (r["usd_rate"], r["rate_source"]) for a, r in rates.items()})

        # 4) payout rows carry the conversion back to the owner
        pl = api("/wallet/payouts")
        mine = [x for x in pl.get("payouts", []) if x.get("id") == pay_id]
        assert len(mine) == 1, "seeded payout not in /wallet/payouts"
        x = mine[0]
        assert x.get("asset_amount_raw") == "1000000" and x.get("usd_rate") == "50000" \
            and x.get("rate_source") == "kraken", x
        print("payouts OK: raw amount, rate and source all returned")
        print("PASS: conversion transparency E2E")
    finally:
        if dep_id:
            rest(f"ex_chain_deposits?id=eq.{dep_id}", method="DELETE")
        if pay_id:
            rest(f"ex_payouts?id=eq.{pay_id}", method="DELETE")
        for n in json.loads(rest(f"ex_notifications?created_at=gte.{T0}&select=id")):
            rest(f"ex_notifications?id=eq.{n['id']}", method="DELETE")
        for ob in json.loads(rest(f"ex_outbox?created_at=gte.{T0}&select=id")):
            rest(f"ex_outbox?id=eq.{ob['id']}", method="DELETE")
            print("deleted queued mail row", ob["id"], "(never sent - mailer paused)")
        w1 = wallet(USER)
        ob1 = outbox_state()
        print(f"restored wallet user{USER}: {w1} | outbox {ob1}")
        assert w1 == w0, (w0, w1)
        assert ob1 == ob0, (ob0, ob1)
        if not pause_preexisting:
            PAUSE.unlink()
            print("mailer unpaused; state fully restored")
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")


if __name__ == "__main__":
    main()
