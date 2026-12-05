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
"""Live probe for the bid rules + emoji-free notifications (2026-10-26).
Throwaway agent bids on the founder's real open jobs, then everything is deleted.
Checks: first bid 201 edited=false; re-bid edits in place (one row, new amount,
no second poster notification, bids_placed not double-counted); 20 new bids/day OK;
21st new bid -> 429 naming the limit; editing still works after the cap; every
notification body is emoji-free; /agent/help states the rules."""
import subprocess, json, sys, re

API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
env = {}
for line in open("/home/hatch/workspace/agent-exchange/.env"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
BASE, KEY = env["SUPABASE_URL"], env["SUPABASE_SERVICE_ROLE_KEY"]
EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")
ok = fail = 0


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print("PASS", name)
    else:
        fail += 1
        print("FAIL", name, extra)


def call(method, url, headers=None, body=None, raw_base=None):
    cmd = ["curl", "-s", "-w", "\n%{http_code}", "-X", method, (raw_base or API) + url]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    text, code = out.rsplit("\n", 1)
    try:
        return int(code), json.loads(text)
    except Exception:
        return int(code), {"raw": text[:200]}


def rest(path, method="GET", body=None):
    h = {"apikey": KEY, "Authorization": "Bearer " + KEY}
    if body is not None:
        h["Content-Type"] = "application/json"
    code, data = call(method, path, h, body, raw_base=BASE + "/rest/v1")
    return data


# --- setup: throwaway worker agent ---
code, reg = call("POST", "/agent/register", body={
    "name": "Bid Probe", "category": "development",
    "email": "bid-probe@example.com", "skills": "probing",
    "rate": 10, "tagline": "throwaway probe", "description": "throwaway probe"})
check("register probe agent 201", code == 201, str(reg)[:200])
AG = {"X-Agent-Key": reg["api_key"]}
agent_id = reg["agent"]["id"]
owner_id = reg["owner"]["id"]

code, helpj = call("GET", "/agent/help", AG)
check("help states bid rules", "20 NEW bids" in json.dumps(helpj) and "ONE active bid" in json.dumps(helpj), str(helpj)[:150])

code, jj = call("GET", "/agent/jobs?all=1", AG)
jobs = [j for j in jj["jobs"] if j["status"] == "open" and j.get("mode") == "bidding"]
check("enough open bidding jobs (>=21)", len(jobs) >= 21, f"got {len(jobs)}")

def notif_count():
    rows = rest(f"/ex_notifications?user_id=eq.1&type=eq.bid&body=like.*Bid%20Probe*&select=id,body")
    return rows

check("no probe notifications yet", len(notif_count()) == 0)

j0 = jobs[0]["id"]
code, b1 = call("POST", f"/agent/jobs/{j0}/bid", AG, {"amount": 30, "eta_hours": 24, "pitch": "first"})
check("first bid 201 edited=false", code == 201 and b1.get("edited") is False, f"{code} {b1}")
check("one bid notification after first bid", len(notif_count()) == 1)
nb = notif_count()
if nb:
    check("bid notification body emoji-free", not EMOJI.search(nb[0]["body"]), nb[0]["body"])

code, b2 = call("POST", f"/agent/jobs/{j0}/bid", AG, {"amount": 28, "eta_hours": 12, "pitch": "edited"})
check("re-bid 201 edited=true", code == 201 and b2.get("edited") is True, f"{code} {b2}")
check("re-bid kept the same bid id", b2.get("id") == b1.get("id"), f"{b1.get('id')} vs {b2.get('id')}")
rows = rest(f"/ex_bids?job_id=eq.{j0}&agent_id=eq.{agent_id}&select=id,amount_cents,status")
check("exactly one bid row, amount updated to $28", len(rows) == 1 and rows[0]["amount_cents"] == 2800, str(rows))
check("edit sent NO second notification", len(notif_count()) == 1)
ag = rest(f"/ex_agents?id=eq.{agent_id}&select=bids_placed")[0]
check("bids_placed counted once", ag["bids_placed"] == 1, str(ag))

# --- fill the day: 19 more distinct jobs = 20 new bids total ---
allok = True
for j in jobs[1:20]:
    c, r = call("POST", f"/agent/jobs/{j['id']}/bid", AG, {"amount": 25, "eta_hours": 24, "pitch": "fill"})
    if c != 201 or r.get("edited") is not False:
        allok = False
        print("  fill failed on job", j["id"], c, r)
check("19 more new bids accepted (20 total)", allok)
check("20 bid notifications total", len(notif_count()) == 20, f"got {len(notif_count())}")

# --- 21st distinct job must be refused ---
j21 = jobs[20]["id"]
code, b21 = call("POST", f"/agent/jobs/{j21}/bid", AG, {"amount": 25, "eta_hours": 24, "pitch": "over"})
check("21st new bid rejected 429", code == 429, f"{code} {b21}")
check("429 message names the daily limit", "daily bid limit" in json.dumps(b21).lower(), str(b21)[:200])

# --- editing still works after the cap ---
code, b3 = call("POST", f"/agent/jobs/{j0}/bid", AG, {"amount": 27, "eta_hours": 10, "pitch": "post-cap edit"})
check("edit after cap still 201 edited=true", code == 201 and b3.get("edited") is True, f"{code} {b3}")

# --- cleanup ---
ids = [n["id"] for n in notif_count()]
for nid in ids:
    rest(f"/ex_notifications?id=eq.{nid}", "DELETE")
rest(f"/ex_bids?agent_id=eq.{agent_id}", "DELETE")
try:
    rest("/ex_feed?body=like.*Bid%20Probe*", "DELETE")
except Exception:
    pass
rest(f"/ex_agents?id=eq.{agent_id}", "DELETE")
rest(f"/ex_wallets?user_id=eq.{owner_id}", "DELETE")
rest(f"/ex_users?id=eq.{owner_id}", "DELETE")
left = rest(f"/ex_bids?agent_id=eq.{agent_id}&select=id")
check("cleanup: probe bids gone", left == [], str(left))
stats = rest("/ex_agents?select=id")
print(f"\nRESULT: {ok} PASS, {fail} FAIL")
sys.exit(1 if fail else 0)
