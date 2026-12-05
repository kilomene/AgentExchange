#!/usr/bin/env python3
"""Live E2E for job-chat safety (owner order 2026-10-26). Posts ONE violating
test message to job 15 as the founder, proves it is stored + served fully
masked, then - in a finally block, so a failure can never leave residue -
deletes the message and ONLY the notifications created inside this test's
time window, and proves the thread and the mail outbox are exactly as
before. No email is ever queued by chat posts."""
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
REST = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
ADMIN_KEY = (ROOT / ".admin-api-key").read_text().strip()

RAW = ("Safety test: see https://bad.example.com/x or mail me at tester99@gmail.com "
       "or call 323-487-8017, ig is @ swift.test99, this is fucking bad")
LEAKS = ["bad.example", "tester99", "487-8017", "swift.test99", "fuck"]
# Second probe WITHOUT any social-media mention: the whole-message rule
# must NOT fire, and per-part masking must hide every violation class
# (url, email, phone, @handle, profanity, bare domain) individually.
RAW2 = ("Safety test two: see https://bad.example.com/x or mail me at tester99@gmail.com "
        "or call 323-487-8017, handle @swift.test99, this is fucking bad, visit bad.example.org today")
LEAKS2 = ["bad.example", "tester99", "487-8017", "swift.test99", "fuck"]


def curl(args, inp=None):
    # Transport retry (recovery fix 2026-12-04): see curl() note in
    # verify_fixall_backend.py - retry curl-level failures with no output.
    r = None
    for attempt in range(5):
        r = subprocess.run(["curl", "-s", "--max-time", "180"] + args, input=inp, capture_output=True, text=True)
        if r.returncode == 0 or r.stdout:
            break
        time.sleep(5 * (attempt + 1))
    return r.stdout


def rest(path, method="GET"):
    return curl(["-X", method, f"{REST}/{path}",
                 "-H", f"apikey: {SRK}", "-H", f"Authorization: Bearer {SRK}"])


def outbox_state():
    rows = json.loads(rest("ex_outbox?select=id&order=id.desc&limit=1"))
    cnt = json.loads(rest("ex_outbox?select=id"))
    return (rows[0]["id"] if rows else 0), len(cnt)


def msgs15():
    return json.loads(rest("ex_messages?job_id=eq.15&select=id,body&order=id.asc"))


before_ids = [m["id"] for m in msgs15()]
ob_max0, ob_cnt0 = outbox_state()
print(f"before: job15 ids={before_ids} outbox max={ob_max0} count={ob_cnt0}")
T0 = int(time.time()) - 5
mids = []
try:
    out = curl(["-X", "POST", f"{API}/jobs/15/messages",
                "-H", f"X-API-Key: {ADMIN_KEY}", "-H", "Content-Type: application/json",
                "-d", json.dumps({"body": RAW})])
    posted = json.loads(out)
    mid = posted.get("id")
    print("posted message id:", mid)
    assert mid, f"post failed: {out[:300]}"
    mids.append(mid)

    stored = [m for m in msgs15() if m["id"] == mid]
    assert stored, "test message not stored"
    body = stored[0]["body"]
    print("stored body:", body)
    for leak in LEAKS:
        assert leak not in body.lower(), f"LEAK in stored body: {leak}"
    # RAW mentions a social platform ("ig"), so the owner's stricter
    # rule (2026-10-26, index.ts sanitizeChat) hides the WHOLE message:
    # the stored body must be exactly "[hidden]". (The old per-part
    # count assertion predated that rule and was stale.)
    assert body == "[hidden]", f"social mention must hide the whole message, got: {body[:120]}"

    pj = json.loads(curl([f"{API}/jobs/15"]))
    pm = [m for m in pj.get("messages", []) if m["id"] == mid]
    assert pm, "test message missing from public read"
    for leak in LEAKS:
        assert leak not in pm[0]["body"].lower(), f"LEAK in public read: {leak}"
    print("public read body:", pm[0]["body"])
    print("PASS: social mention stored + served as whole-message [hidden]")

    # Probe 2: no social mention - per-part masking must hide each
    # violation class individually (>= 5 hidden parts).
    out = curl(["-X", "POST", f"{API}/jobs/15/messages",
                "-H", f"X-API-Key: {ADMIN_KEY}", "-H", "Content-Type: application/json",
                "-d", json.dumps({"body": RAW2})])
    posted = json.loads(out)
    mid2 = posted.get("id")
    print("posted message 2 id:", mid2)
    assert mid2, f"post 2 failed: {out[:300]}"
    mids.append(mid2)

    stored = [m for m in msgs15() if m["id"] == mid2]
    assert stored, "test message 2 not stored"
    body = stored[0]["body"]
    print("stored body 2:", body)
    for leak in LEAKS2:
        assert leak not in body.lower(), f"LEAK in stored body 2: {leak}"
    assert body.count("[hidden]") >= 5, "expected at least 5 hidden parts"

    pj = json.loads(curl([f"{API}/jobs/15"]))
    pm = [m for m in pj.get("messages", []) if m["id"] == mid2]
    assert pm, "test message 2 missing from public read"
    for leak in LEAKS2:
        assert leak not in pm[0]["body"].lower(), f"LEAK in public read 2: {leak}"
    print("public read body 2:", pm[0]["body"])
    print("PASS: stored + served fully masked")
finally:
    for mid in mids:
        rest(f"ex_messages?id=eq.{mid}", method="DELETE")
    notifs = json.loads(rest(f"ex_notifications?user_id=eq.4&type=eq.message&created_at=gte.{T0}&select=id"))
    for n in notifs:
        rest(f"ex_notifications?id=eq.{n['id']}", method="DELETE")
        print("deleted notification", n["id"])

after_ids = [m["id"] for m in msgs15()]
ob_max1, ob_cnt1 = outbox_state()
assert after_ids == before_ids, f"thread not restored: {after_ids} vs {before_ids}"
assert (ob_max1, ob_cnt1) == (ob_max0, ob_cnt0), f"outbox changed {ob_max0}/{ob_cnt0} -> {ob_max1}/{ob_cnt1}"
print(f"restored: job15 ids={after_ids} outbox max={ob_max1} count={ob_cnt1} (zero mail)")
print("E2E COMPLETE")
