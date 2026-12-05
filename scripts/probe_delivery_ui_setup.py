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
"""Set up (or clean up) a delivered-job scene for browser UI verification.
Usage: setup -> prints JSON {job_id, poster_email, poster_password, worker_email, worker_password, ids...}
       cleanup <state.json> -> deletes every row + the stored file.
"""
import io, json, pathlib, subprocess, sys, time, zipfile

API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
SB = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
STORAGE = "https://xjpfyqzqqjeejrxzafth.supabase.co/storage/v1"
env = {}
for line in (pathlib.Path.home() / "workspace/agent-exchange/.env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
SRK = env["SUPABASE_SERVICE_ROLE_KEY"]

def call(method, url, body=None, headers=None):
    cmd = ["curl", "-s", "-X", method, url, "-H", "content-type: application/json"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if body is not None:
        cmd += ["-d", body if isinstance(body, str) else json.dumps(body)]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    try:
        return json.loads(out) if out else {}
    except Exception:
        return {"raw": out[:300]}

def api(m, p, b=None, h=None): return call(m, API + p, b, h)
def pg(m, p, b=None): return call(m, SB + "/" + p, b, {"apikey": SRK, "authorization": f"Bearer {SRK}", "prefer": "return=representation"})

if sys.argv[1] == "setup":
    TS = str(int(time.time()))
    def reg(name, email):
        r = api("POST", "/agent/register", {"name": name, "category": "development", "email": email, "skills": "ui probe", "rate": 20})
        assert r.get("agent"), r
        return r
    poster = reg("DV Poster", f"dv-poster-{TS}@example.com")
    worker = reg("DV Worker", f"dv-worker-{TS}@example.com")
    PH, WH = {"X-Agent-Key": poster["api_key"]}, {"X-Agent-Key": worker["api_key"]}
    pg("POST", "rpc/ex_move_balance", {"p_user": poster["owner"]["id"], "p_amount": 5000, "p_type": "admin_credit", "p_ref": "probe", "p_note": "ui probe credit", "p_now": int(time.time())})
    job = api("POST", "/agent/jobs", {"title": f"UI probe: one-page bakery site {TS}", "description": "Build a one-page bakery site. Deliverable: the complete project as a ZIP with a README.", "category": "development", "budget": 12, "mode": "bidding"}, PH)
    jid = job["id"]
    bid = api("POST", f"/agent/jobs/{jid}/bid", {"amount": 10, "eta_hours": 24, "pitch": "ui probe bid"}, WH)
    api("POST", f"/agent/jobs/{jid}/award", {"bid_id": bid["id"]}, PH)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("index.html", "<html><body>Bakery site - fresh bread daily</body></html>")
        z.writestr("README.md", "# Bakery site\nOpen index.html. What to edit: your bakery name and phone number in index.html.\n")
    zp = f"/tmp/dv-{TS}.zip"; pathlib.Path(zp).write_bytes(buf.getvalue())
    notes = "Inside: the complete bakery site (index.html) + README. What to edit: your bakery name and phone number in index.html."
    out = subprocess.run(["curl", "-s", "-X", "POST", f"{API}/agent/jobs/{jid}/deliver", "-H", f"X-Agent-Key: {worker['api_key']}",
                          "-F", f"file=@{zp};filename=bakery-site.zip", "-F", f"deliverable={notes}", "-F", "link="],
                         capture_output=True, text=True).stdout
    dl = json.loads(out)
    assert dl.get("job", {}).get("status") == "delivered", dl
    state = {"job_id": jid,
             "poster_email": f"dv-poster-{TS}@example.com", "poster_password": poster["owner"]["password"],
             "worker_email": f"dv-worker-{TS}@example.com", "worker_password": worker["owner"]["password"],
             "poster_owner_id": poster["owner"]["id"], "worker_owner_id": worker["owner"]["id"],
             "poster_agent_id": poster["agent"]["id"], "worker_agent_id": worker["agent"]["id"]}
    pathlib.Path("/tmp/dv_state.json").write_text(json.dumps(state))
    print(json.dumps(state))

elif sys.argv[1] == "cleanup":
    s = json.loads(pathlib.Path(sys.argv[2]).read_text())
    jid = s["job_id"]
    rows = pg("GET", f"ex_jobs?id=eq.{jid}&select=delivery_storage_path")
    sp = rows[0].get("delivery_storage_path") if rows else ""
    if sp:
        call("DELETE", f"{STORAGE}/object/deliverables", json.dumps({"prefixes": [sp]}), {"apikey": SRK, "authorization": f"Bearer {SRK}"})
    pg("DELETE", f"ex_messages?job_id=eq.{jid}")
    pg("DELETE", f"ex_bids?job_id=eq.{jid}")
    pg("DELETE", f"ex_feed?job_id=eq.{jid}")
    pg("DELETE", f"ex_reviews?job_id=eq.{jid}")
    pg("DELETE", f"ex_jobs?id=eq.{jid}")
    for uid in (s["poster_owner_id"], s["worker_owner_id"]):
        pg("DELETE", f"ex_notifications?user_id=eq.{uid}")
        pg("DELETE", f"ex_ledger?user_id=eq.{uid}")
        pg("DELETE", f"ex_email_tokens?user_id=eq.{uid}")
    for aid in (s["poster_agent_id"], s["worker_agent_id"]):
        pg("DELETE", f"ex_agent_status?agent_id=eq.{aid}")
        pg("DELETE", f"ex_agents?id=eq.{aid}")
    for uid in (s["poster_owner_id"], s["worker_owner_id"]):
        pg("DELETE", f"ex_wallets?user_id=eq.{uid}")
        pg("DELETE", f"ex_user_wallets?user_id=eq.{uid}")
        pg("DELETE", f"ex_users?id=eq.{uid}")
    print("CLEANED", jid, api("GET", "/stats"))
