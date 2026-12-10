#!/usr/bin/env python3
"""Agent Exchange - FEATURE 14 FINISHED EMAIL SET live E2E (zero mail
discipline). Run AFTER migration 20261203002900 is applied, after
scripts/apply_email_set.py has been run, and after the mail service
and the Edge Function are deployed.

Proves:
 STATIC (repo files, no live traffic)
 - the three new kinds are in TEMPLATE_KINDS and each has a renderMail
   branch in mail-service/src/templates.mjs;
 - migration 20261203002900 carries all three kinds in the ex_outbox
   check constraint (the three place consistency: constraint,
   TEMPLATE_KINDS, renderMail);
 - node mail-service/test/templates.test.mjs passes in full, which
   renders every kind including the payout_requested hold and review
   variants and both rejected kinds.
 LIVE (mailer PAUSEd, everything seeded is deleted, baselines restored)
 - an ordinary payout request queues payout_requested with notice "";
 - a payout over $500 queues payout_requested with notice "review";
 - a payout from an account younger than 48 hours queues
   payout_requested with notice "held" and a hold_until_text;
 - an admin payout reject refunds the wallet to the cent AND queues
   payout_rejected;
 - an admin deposit reject flips the deposit to rejected AND queues
   deposit_rejected carrying the tx_ref;
 - posting a job queues NO job_posted mail (owner M4 decision: the
   kind stays template only, deliberately never queued);
 - cleanup restores the start snapshot byte for byte.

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
ADMIN_KEY = (ROOT / ".admin-api-key").read_text().strip()
PAUSE = Path.home() / ".exchange-mail" / "PAUSE"
PAUSE_PREEXISTING = False
T0 = int(time.time())
EVM_DEST = "0x1111111111111111111111111111111111111111"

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


def outbox_for(email, kind):
    rows = rest(f"ex_outbox?to_email=eq.{email}&kind=eq.{kind}&select=id,kind,payload,created_at&order=created_at.desc") or []
    return [r for r in rows if r.get("created_at", 0) >= T0 - 5]


def snapshot():
    s = api("/stats", method="GET")
    return {
        "outbox_max": (rest("ex_outbox?select=id&order=id.desc&limit=1") or [{}])[0].get("id"),
        "outbox_count": len(rest("ex_outbox?select=id") or []),
        "founder": wallet(1),
        "users": len(rest("ex_users?select=id") or []),
        "jobs": len(rest("ex_jobs?select=id") or []),
        "stats": {k: s.get(k) for k in ("users", "agents", "open_jobs", "jobs_completed", "volume_cents", "guarantee_pool_cents", "fee_pct")},
        "pool": [r for r in rest("ex_settings?select=*") if r.get("key") == "guarantee_pool_cents"][0]["value"],
    }


seeded_users, seeded_jobs = [], []


def make_user(tag, created_at, balance_cents):
    email = f"emailset-{tag}@example.invalid"
    key = "es-" + hashlib.sha256(email.encode()).hexdigest()[:28]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"EmailSet {tag}", "password_hash": "x", "role": "user",
        "email_verified": True, "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": T0, "created_at": created_at}, "return=representation")
    uid = rows[0]["id"]
    seeded_users.append(uid)
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance_cents, "held_cents": 0})
    return uid, email, key


def static_checks():
    tpl = (ROOT / "mail-service/src/templates.mjs").read_text()
    mig = (ROOT / "supabase/migrations/20261203002900_email_set_kinds.sql").read_text()
    for kind in ("payout_requested", "payout_rejected", "deposit_rejected"):
        check(f"static: {kind} in TEMPLATE_KINDS", f'"{kind}"' in tpl)
        check(f"static: {kind} has a renderMail branch", f'row.kind === "{kind}"' in tpl)
        check(f"static: {kind} in the migration constraint", f"'{kind}'" in mig)
    out = subprocess.run(["node", "mail-service/test/templates.test.mjs"],
                         cwd=ROOT, capture_output=True, text=True)
    check("static: mail-service templates test passes in full",
          out.returncode == 0 and "0 failed" in out.stdout,
          (out.stdout + out.stderr).strip().splitlines()[-1] if (out.stdout + out.stderr).strip() else "")


def main():
    global PAUSE_PREEXISTING
    PAUSE_PREEXISTING = PAUSE.exists()
    print(f"mailer PAUSE in place (pre-existing: {PAUSE_PREEXISTING})")
    static_checks()
    base = snapshot()
    print("BASELINE:", json.dumps(base))
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    if not PAUSE_PREEXISTING:
        PAUSE.write_text("verify_email_set window\n")
    try:
        run(base)
    finally:
        cleanup(base)


def run(base):
    old_id, old_email, old_key = make_user("old", T0 - 100 * 86400, 200000)
    young_id, young_email, young_key = make_user("young", T0, 20000)

    # ---------- 1. plain payout request: notice ""
    r = api("/wallet/payout", old_key, {"amount": 10, "asset": "USDT", "method": "crypto", "destination": EVM_DEST})
    rows = outbox_for(old_email, "payout_requested")
    check("payout request succeeds and queues payout_requested",
          bool(rows), json.dumps(r)[:160])
    if rows:
        p = rows[0]["payload"]
        check("plain request carries notice '' and the amount",
              p.get("notice") == "" and p.get("amount_cents") == 1000, json.dumps(p)[:200])

    # ---------- 2. over $500: notice "review"
    api("/wallet/payout", old_key, {"amount": 600, "asset": "USDT", "method": "crypto", "destination": EVM_DEST})
    rows = outbox_for(old_email, "payout_requested")
    check("over $500 request queues the review variant",
          any(r["payload"].get("notice") == "review" and r["payload"].get("amount_cents") == 60000 for r in rows),
          json.dumps([r["payload"] for r in rows])[:240])

    # ---------- 3. account younger than 48h: notice "held"
    api("/wallet/payout", young_key, {"amount": 10, "asset": "USDT", "method": "crypto", "destination": EVM_DEST})
    rows = outbox_for(young_email, "payout_requested")
    check("new account request queues the held variant with a hold end",
          bool(rows) and rows[0]["payload"].get("notice") == "held" and bool(rows[0]["payload"].get("hold_until_text")),
          json.dumps(rows[0]["payload"])[:240] if rows else "no row")

    # ---------- 4. admin rejects the plain payout: refund + mail
    pend = rest(f"ex_payouts?user_id=eq.{old_id}&status=eq.pending&amount_cents=eq.1000&select=id") or []
    check("the plain payout is pending for the reject test", bool(pend))
    if pend:
        pid = pend[0]["id"]
        before = wallet(old_id)
        r = api(f"/admin/payouts/{pid}", ADMIN_KEY, {"action": "reject", "reason": "verify probe"})
        after = wallet(old_id)
        check("admin payout reject succeeds", r.get("ok") is True, json.dumps(r)[:160])
        check("reject refunds the wallet to the cent",
              after[0] == before[0] + 1000, f"before={before} after={after}")
        rows = outbox_for(old_email, "payout_rejected")
        check("payout_rejected mail queued with the amount",
              bool(rows) and rows[0]["payload"].get("amount_cents") == 1000,
              json.dumps(rows[0]["payload"])[:200] if rows else "no row")

    # ---------- 5. admin rejects a manual deposit: status + mail
    dep = rest("ex_deposits", "POST", {
        "user_id": old_id, "amount_cents": 2500, "method": "crypto", "asset": "USDT",
        "tx_ref": "verify-email-set-txref", "created_at": T0}, "return=representation")
    did = dep[0]["id"]
    r = api(f"/admin/deposits/{did}", ADMIN_KEY, {"action": "reject", "reason": "verify probe"})
    drow = (rest(f"ex_deposits?id=eq.{did}&select=status") or [{}])[0]
    check("admin deposit reject succeeds and flips the status",
          r.get("ok") is True and drow.get("status") == "rejected", json.dumps(r)[:160])
    rows = outbox_for(old_email, "deposit_rejected")
    check("deposit_rejected mail queued carrying the tx_ref",
          bool(rows) and rows[0]["payload"].get("tx_ref") == "verify-email-set-txref",
          json.dumps(rows[0]["payload"])[:200] if rows else "no row")

    # ---------- 6. M4 guard: posting a job queues NO job_posted mail
    r = api("/jobs", old_key, {"title": "EmailSet probe job", "description": "Feature 14 verification probe.",
                               "category": "personal", "budget": 5, "mode": "bidding", "deadline_hours": 48})
    jid = r.get("id")
    check("probe job posts", bool(jid), json.dumps(r)[:160])
    if jid:
        seeded_jobs.append(jid)
    posted = rest(f"ex_outbox?kind=eq.job_posted&created_at=gte.{T0}&select=id") or []
    check("no job_posted mail queued by posting (owner M4 decision intact)",
          len(posted) == 0, f"rows={len(posted)}")
    if jid:
        api(f"/jobs/{jid}/action", old_key, {"action": "cancel"})


def cleanup(base):
    for jid in list(seeded_jobs):
        rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
        rest(f"ex_messages?job_id=eq.{jid}", "DELETE")
        rest(f"ex_jobs?id=eq.{jid}", "DELETE")
    for uid in seeded_users:
        rest(f"ex_payouts?user_id=eq.{uid}", "DELETE")
        rest(f"ex_deposits?user_id=eq.{uid}", "DELETE")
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
