#!/usr/bin/env python3
"""Live E2E for feature 10 POLICY HOOKS (build order 2026-12-03).
Proves, against the deployed function + live database:
  1. every policy key is present in ex_settings (seed migration) and
     GET /admin/settings returns the full set, not just fee_pct;
  2. PUT /admin/settings now persists policy keys (posting_fee_cents
     is the probe) and still SILENTLY DROPS unknown keys;
  3. behaviour actually follows the setting: fee_pct is flipped
     10 -> 11 -> 10 and the public GET /stats fee_pct (which reads
     feePct(), now policy()) is polled until it follows, both ways.
     The policy cache is 30s per isolate, so each flip is allowed up
     to 120 seconds - the poll IS the cache behaviour proof;
  4. defaults hold: with the seed in place the visible fee is the
     historical 10 before and after the test.
No money moves in this test at all. The mailer is PAUSEd for the whole
run anyway (repo discipline), the settings table is snapshotted first
and restored EXACTLY in the finally block (values put back, rows the
test created deleted, rows the test deleted re-created), and the
outbox is proven untouched.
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
ADMIN_KEY = (ROOT / ".admin-api-key").read_text().strip()
PAUSE = Path.home() / ".exchange-mail" / "PAUSE"

POLICY_KEYS = [
    "fee_pct", "posting_fee_cents", "max_job_posts_per_day",
    "rate_limit_per_min", "max_agents_per_account", "max_delivery_bytes",
    "min_budget_cents", "min_title_length", "min_bid_cents",
    "max_new_bids_per_day", "chat_msgs_per_hour", "payout_min_cents",
    "payout_hold_hours", "payout_review_cents", "review_clock_sec",
    "dispute_evidence_sec", "dispute_admin_sec", "dispute_window_days",
    "trial_gate_cents", "new_agent_ramp_cents", "new_agent_ramp_jobs",
    "contract_match_window_sec", "contract_match_top_n",
]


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


def api(path, method="GET", body=None, admin=False):
    a = ["-X", method, f"{API}{path}"]
    if admin:
        a += ["-H", f"X-API-Key: {ADMIN_KEY}"]
    if body is not None:
        a += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    # Transport hardening (empty-body family fix 2026-12-07): retry the
    # whole call on an error envelope, an empty body, or an unparseable
    # body (the window_tz standard); after the final attempt, surface
    # the last parsed envelope or let the parse raise on the real body.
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


def settings_now():
    rows = json.loads(rest("ex_settings?select=key,value"))
    return {r["key"]: r["value"] for r in rows}


def stats_fee():
    return api("/stats").get("fee_pct")


def poll_fee(want, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        got = stats_fee()
        if got == want:
            return True
        time.sleep(5)
    return False


def outbox_state():
    rows = json.loads(rest("ex_outbox?select=id&order=id.desc&limit=1"))
    cnt = json.loads(rest("ex_outbox?select=id"))
    return (rows[0]["id"] if rows else 0), len(cnt)


def restore_key(k, v):
    # Dec 8 2026 fix (policy hooks attempt 1): the restore PATCH is a
    # silent write, same lesson as the phase C backdate. A PATCH that
    # does not land leaves the setting dirty and the final assert
    # fails on it, so read the row back after every write and retry
    # until it matches, raising loudly if it never lands.
    for attempt in range(5):
        now = settings_now()
        if k in now:
            rest(f"ex_settings?key=eq.{k}", method="PATCH",
                 body={"value": v})
        else:
            rest("ex_settings", method="POST",
                 body={"key": k, "value": v})
        if settings_now().get(k) == v:
            return
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"settings restore never landed for {k}: wanted {v!r}")


def main():
    pause_preexisting = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {pause_preexisting})")
    if not pause_preexisting:
        PAUSE.write_text("verify_policy_hooks\n")
    time.sleep(6)
    before = settings_now()
    ob0 = outbox_state()
    print(f"baseline settings rows: {len(before)} | outbox {ob0} | stats fee_pct {stats_fee()}")
    try:
        # 1) the seed landed and GET returns the full policy set
        missing = [k for k in POLICY_KEYS if k not in before]
        assert not missing, f"policy keys missing from ex_settings (seed migration not applied?): {missing}"
        got = api("/admin/settings", admin=True).get("settings", {})
        missing = [k for k in POLICY_KEYS if k not in got]
        assert not missing, f"GET /admin/settings missing keys: {missing}"
        print("seed + GET /admin/settings: all", len(POLICY_KEYS), "policy keys present")

        # 2) PUT persists a policy key and drops an unknown one
        probe = "251" if before.get("posting_fee_cents") != "251" else "252"
        api("/admin/settings", method="PUT", admin=True,
            body={"posting_fee_cents": probe, "bogus_policy_probe_key": "1"})
        after = settings_now()
        assert after.get("posting_fee_cents") == probe, after.get("posting_fee_cents")
        assert "bogus_policy_probe_key" not in after, "unknown key was persisted - whitelist broken"
        print(f"PUT whitelist OK: posting_fee_cents -> {probe} persisted, unknown key dropped")

        # 3) behaviour follows the setting (fee_pct via public /stats)
        assert poll_fee(10 if before.get("fee_pct") in (None, "10") else int(before["fee_pct"])), \
            "baseline fee never appeared on /stats"
        api("/admin/settings", method="PUT", admin=True, body={"fee_pct": "11"})
        assert poll_fee(11), "fee_pct=11 never reached /stats - policy() is not driving feePct()"
        print("behaviour OK: /stats fee_pct followed the setting 10 -> 11")
        api("/admin/settings", method="PUT", admin=True, body={"fee_pct": "10"})
        assert poll_fee(10), "fee_pct never returned to 10 on /stats"
        print("behaviour OK: /stats fee_pct followed the setting 11 -> 10")
        print("PASS: policy hooks E2E")
    finally:
        # restore the settings table EXACTLY as found
        # Root-cause fix 2026-12-08: the old POST upsert
        # (ex_settings?on_conflict=key with only Prefer:
        # return=representation) 409s on the existing row - PostgREST
        # needs resolution=merge-duplicates to update on conflict, so
        # the restore silently no-opped and posting_fee_cents stayed
        # at the probe value. PATCH existing rows in place; POST only
        # rows the test deleted (missing from the live table).
        now_map = settings_now()
        for k, v in before.items():
            if now_map.get(k) != v:
                restore_key(k, v)
        for k in now_map:
            if k not in before:
                rest(f"ex_settings?key=eq.{k}", method="DELETE")
        restored = settings_now()
        ob1 = outbox_state()
        print(f"restored settings rows: {len(restored)} | outbox {ob1}")
        assert restored == before, (before, restored)
        assert ob1 == ob0, (ob0, ob1)
        if not pause_preexisting:
            PAUSE.unlink()
            print("mailer unpaused; state fully restored")
        else:
            assert PAUSE.exists()
            print("PASS: gate-held PAUSE left in place")


if __name__ == "__main__":
    main()
