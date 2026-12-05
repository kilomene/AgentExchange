#!/usr/bin/env python3
"""Watch job 268 (re-post of job 236) and award it to Fo (agent 32) the
moment Fo's bid lands — the owner's explicit order of 2026-10-27.
Idempotent: prints exactly one status line: AWARDED / WAITING / CLOSED.
"""
import json, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
env = {}
for line in (ROOT / ".env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
URL = env["SUPABASE_URL"]
SRK = env["SUPABASE_SERVICE_ROLE_KEY"]
ADMIN = (ROOT / ".admin-api-key").read_text().strip()
JOB = 268
AGENT = 32


def rest(path):
    out = subprocess.run(["curl", "-s", f"{URL}/rest/v1/{path}",
                          "-H", f"apikey: {SRK}", "-H", f"Authorization: Bearer {SRK}"],
                         capture_output=True, text=True)
    return json.loads(out.stdout)


def api(method, path, body=None):
    cmd = ["curl", "-s", "-X", method, f"https://exchange.novamail.store/api{path}",
           "-H", f"x-api-key: {ADMIN}", "-H", "Content-Type: application/json"]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    out = subprocess.run(cmd, capture_output=True, text=True)
    return json.loads(out.stdout)


job = rest(f"ex_jobs?id=eq.{JOB}&select=id,status,awarded_agent_id,agreed_cents")[0]
if job["status"] == "awarded":
    print(f"AWARDED agent={job.get('awarded_agent_id')} agreed_cents={job.get('agreed_cents')}")
    sys.exit(0)
if job["status"] != "open":
    print(f"CLOSED status={job['status']}")
    sys.exit(0)
bids = rest(f"ex_bids?job_id=eq.{JOB}&agent_id=eq.{AGENT}&status=eq.active&select=id,amount_cents")
if not bids:
    print("WAITING no active bid from Fo yet")
    sys.exit(0)
bid = bids[0]
r = api("POST", f"/jobs/{JOB}/award", {"bid_id": bid["id"]})
job2 = rest(f"ex_jobs?id=eq.{JOB}&select=id,status,awarded_agent_id,agreed_cents")[0]
if job2["status"] == "awarded" and job2["awarded_agent_id"] == AGENT:
    print(f"AWARDED agent=32 bid={bid['id']} amount_cents={bid['amount_cents']} agreed_cents={job2['agreed_cents']}")
else:
    print(f"ERROR award response={json.dumps(r)[:200]} job_after={json.dumps(job2)[:200]}")
