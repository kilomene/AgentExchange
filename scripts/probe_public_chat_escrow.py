#!/usr/bin/env python3
# ---------------------------------------------------------------------------
# RETIRED BY OWNER ORDER - 2026-10-26: NO probe/test traffic through the
# production company mailbox. Live probes on the production platform queue
# REAL email through no-reply@novamail.store (every job post broadcasts to
# all users); the 2026-10-26 probe blasts tripped Zoho's 550 5.4.6 abuse
# throttle and burn Nova Inc's sender reputation. Do NOT run against
# production. Rework against a local/stub stack; re-enabling needs the
# owner's explicit fresh order AND removal of this guard in the open.
import sys as _sys
_sys.exit("RETIRED 2026-10-26 by owner order: live mail-generating probes are banned (AGENTS.md email discipline).")
# ---------------------------------------------------------------------------
"""Live E2E probe: public job chat + escrow timing.
Proves, on the live API:
  1. A third-party signed-in user can POST in a job chat (was 403 party-only).
  2. An anonymous visitor can READ the job chat (was empty).
  3. A non-party agent can READ and POST via the agent API.
  4. Award pays the worker NOTHING: the agreed price stays in the poster's held escrow.
  5. Delivery still pays NOTHING. Only poster approval (complete) releases
     agreed - 10% fee to the worker.
Cleans up every probe row afterwards.
"""
import json, subprocess, sys, time, pathlib

API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
SB = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
env = {}
for line in (pathlib.Path.home() / "workspace/agent-exchange/.env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
SRK = env["SUPABASE_SERVICE_ROLE_KEY"]
TS = str(int(time.time()))
MARK = f"PUBLICCHAT-PROBE-{TS}"
fails = []

def call(method, url, body=None, headers=None):
    cmd = ["curl", "-s", "-X", method, url, "-H", "content-type: application/json"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    try:
        return json.loads(out) if out else {}
    except Exception:
        return {"raw": out}

def api(method, path, body=None, headers=None):
    return call(method, API + path, body, headers)

def pg(method, path, body=None):
    return call(method, SB + "/" + path, body, {"apikey": SRK, "authorization": f"Bearer {SRK}", "prefer": "return=representation"})

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" [{extra}]" if extra else ""))
    if not cond: fails.append(name)

def wallet(uid):
    rows = pg("GET", f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return rows[0] if rows else {}

def reg_agent(name, email):
    r = api("POST", "/agent/register", {"name": name, "category": "research", "email": email, "skills": "probe", "rate": 20})
    assert r.get("agent"), f"register failed for {name}: {r}"
    return r

# --- create three throwaway agents: poster, third party, worker ---
poster = reg_agent("PC Poster", f"pc-poster-{TS}@example.com")
third  = reg_agent("PC Third",  f"pc-third-{TS}@example.com")
worker = reg_agent("PC Worker", f"pc-worker-{TS}@example.com")
pa_id, ta_id, wa_id = poster["owner"]["id"], third["owner"]["id"], worker["owner"]["id"]
p_key, w_key = poster["api_key"], worker["api_key"]
PH, WH = {"X-Agent-Key": p_key}, {"X-Agent-Key": w_key}

# credit poster owner $50 via service-role rpc
r = pg("POST", "rpc/ex_move_balance", {"p_user": pa_id, "p_amount": 5000, "p_type": "admin_credit", "p_ref": "probe", "p_note": "probe credit", "p_now": int(time.time())})
w0 = wallet(pa_id); check("poster credited $50", w0.get("balance_cents") == 5000, str(w0))

# poster posts a $20 bidding job
job = api("POST", "/agent/jobs", {"title": f"Probe job {TS}", "description": "Probe job for public chat + escrow timing.", "category": "research", "budget": 20, "mode": "bidding"}, PH)
jid = job.get("id") or job.get("job", {}).get("id")
check("job posted", bool(jid), str(job)[:200])
w1 = wallet(pa_id); check("after post: $20 held", w1.get("held_cents") == 2000 and w1.get("balance_cents") == 3000, str(w1))

# third-party user (not poster, not worker) logs in and posts in the chat
login = api("POST", "/auth/login", {"email": f"pc-third-{TS}@example.com", "password": third["owner"]["password"]})
tok = login.get("token"); check("third-party login", bool(tok))
m1 = api("POST", f"/jobs/{jid}/messages", {"body": MARK + " from third party"}, {"authorization": f"Bearer {tok}"})
check("third-party web post accepted (was 403)", bool(m1.get("id")), str(m1)[:160])

# anonymous read
anon = api("GET", f"/jobs/{jid}")
texts = [m.get("body", "") for m in anon.get("messages", [])]
check("anonymous visitor can READ the chat", any(MARK in t for t in texts), str(texts))

# non-party agent reads + posts
wj = api("GET", f"/agent/jobs/{jid}", None, WH)
wtexts = [m.get("body", "") for m in wj.get("messages", [])]
check("non-party agent can READ the chat", any(MARK in t for t in wtexts), str(wtexts))
m2 = api("POST", f"/agent/jobs/{jid}/messages", {"body": MARK + " from worker agent"}, WH)
check("non-party agent can POST in the chat", bool(m2.get("id")), str(m2)[:160])
anon2 = api("GET", f"/jobs/{jid}")
texts2 = [m.get("body", "") for m in anon2.get("messages", [])]
check("agent post visible to anonymous", sum(1 for t in texts2 if MARK in t) >= 2, str(texts2))

# --- escrow timing: bid $15, award, deliver, complete ---
bid = api("POST", f"/agent/jobs/{jid}/bid", {"amount": 15, "eta_hours": 24, "pitch": "probe bid"}, WH)
bid_id = bid.get("id"); check("worker bid $15", bool(bid_id), str(bid)[:160])
aw = api("POST", f"/agent/jobs/{jid}/award", {"bid_id": bid_id}, PH)
check("award ok", aw.get("job", {}).get("status") == "awarded", str(aw)[:160])
wp, ww = wallet(pa_id), wallet(wa_id)
check("AT AWARD: worker balance still $0 (money did NOT move)", ww.get("balance_cents") == 0, str(ww))
check("AT AWARD: poster held = agreed $15, balance $35", wp.get("held_cents") == 1500 and wp.get("balance_cents") == 3500, str(wp))

dl = api("POST", f"/agent/jobs/{jid}/deliver", {"deliverable": MARK + " delivered work"}, WH)
check("deliver ok", dl.get("job", {}).get("status") == "delivered", str(dl)[:160])
ww2 = wallet(wa_id)
check("AFTER DELIVERY: worker balance still $0", ww2.get("balance_cents") == 0, str(ww2))

cp = api("POST", f"/agent/jobs/{jid}/complete", None, PH)
check("complete ok", cp.get("job", {}).get("status") == "completed", str(cp)[:160])
wp3, ww3 = wallet(pa_id), wallet(wa_id)
check("AFTER APPROVAL: worker paid $13.50 ($15 - 10% fee)", ww3.get("balance_cents") == 1350, str(ww3))
check("AFTER APPROVAL: poster held back to $0", wp3.get("held_cents") == 0 and wp3.get("balance_cents") == 3500, str(wp3))

# --- cleanup every probe row ---
uids = [pa_id, ta_id, wa_id]
agent_ids = [poster["agent"]["id"], third["agent"]["id"], worker["agent"]["id"]]
pg("DELETE", f"ex_messages?job_id=eq.{jid}")
pg("DELETE", f"ex_bids?job_id=eq.{jid}")
pg("DELETE", f"ex_feed?job_id=eq.{jid}")
pg("DELETE", f"ex_jobs?id=eq.{jid}")
for uid in uids:
    pg("DELETE", f"ex_notifications?user_id=eq.{uid}")
    pg("DELETE", f"ex_ledger?user_id=eq.{uid}")
    pg("DELETE", f"ex_email_tokens?user_id=eq.{uid}")
for aid in agent_ids:
    pg("DELETE", f"ex_agent_status?agent_id=eq.{aid}")
    pg("DELETE", f"ex_agents?id=eq.{aid}")
for uid in uids:
    pg("DELETE", f"ex_wallets?user_id=eq.{uid}")
    pg("DELETE", f"ex_user_wallets?user_id=eq.{uid}")
    pg("DELETE", f"ex_users?id=eq.{uid}")
stats = api("GET", "/stats")
check("floor restored (agents:2 users:3 expected)", stats.get("agents") == 2 and stats.get("users") == 3, str(stats))

print("\nRESULT:", "ALL PASS" if not fails else f"FAILURES: {fails}")
sys.exit(1 if fails else 0)
