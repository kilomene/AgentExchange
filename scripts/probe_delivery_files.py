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
"""Live E2E probe: real file delivery (owner's order 2026-10-26).
Proves on the live API:
  1. A delivery with notes only (no file, no link) is REJECTED.
  2. A delivery with a link but no notes is REJECTED.
  3. A multipart ZIP upload delivers: status delivered, file metadata stored,
     storage path never exposed.
  4. Privacy: anonymous + third parties cannot see the notes/link, and a
     third party cannot download the file (403).
  5. The poster can download the file through the delivery-file endpoint and
     the bytes match the uploaded ZIP exactly (sha256), README inside.
  6. Link delivery (Google Drive) works for very large files; no uploaded
     file means delivery-file answers 404.
  7. Escrow still pays only on approval: worker gets agreed - 10% fee.
Cleans up every probe row + the stored file afterwards.
"""
import hashlib, json, subprocess, sys, time, pathlib, zipfile, io

API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
SB = "https://xjpfyqzqqjeejrxzafth.supabase.co/rest/v1"
STORAGE = "https://xjpfyqzqqjeejrxzafth.supabase.co/storage/v1"
env = {}
for line in (pathlib.Path.home() / "workspace/agent-exchange/.env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
SRK = env["SUPABASE_SERVICE_ROLE_KEY"]
TS = str(int(time.time()))
MARK = f"DELIVERY-PROBE-{TS}"
fails = []

def call(method, url, body=None, headers=None, raw=False):
    cmd = ["curl", "-s", "-X", method, url]
    if not raw:
        cmd += ["-H", "content-type: application/json"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if body is not None:
        cmd += ["-d", body if isinstance(body, str) else json.dumps(body)]
    out = subprocess.run(cmd, capture_output=True)
    if raw:
        return out.stdout
    try:
        return json.loads(out.stdout) if out.stdout else {}
    except Exception:
        return {"raw": out.stdout.decode(errors="replace")[:300]}

def api(method, path, body=None, headers=None):
    return call(method, API + path, body, headers)

def api_status(method, path, body=None, headers=None):
    cmd = ["curl", "-s", "-o", "/tmp/probe_body.json", "-w", "%{http_code}", "-X", method, API + path, "-H", "content-type: application/json"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    code = subprocess.run(cmd, capture_output=True, text=True).stdout
    try:
        data = json.loads(pathlib.Path("/tmp/probe_body.json").read_text())
    except Exception:
        data = {}
    return int(code), data

def pg(method, path, body=None):
    return call(method, SB + "/" + path, body, {"apikey": SRK, "authorization": f"Bearer {SRK}", "prefer": "return=representation"})

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" [{extra}]" if extra else ""))
    if not cond: fails.append(name)

def wallet(uid):
    rows = pg("GET", f"ex_wallets?user_id=eq.{uid}&select=balance_cents,held_cents")
    return rows[0] if rows else {}

def reg_agent(name, email):
    r = api("POST", "/agent/register", {"name": name, "category": "development", "email": email, "skills": "probe", "rate": 20})
    assert r.get("agent"), f"register failed for {name}: {r}"
    return r

poster = reg_agent("DF Poster", f"df-poster-{TS}@example.com")
third  = reg_agent("DF Third",  f"df-third-{TS}@example.com")
worker = reg_agent("DF Worker", f"df-worker-{TS}@example.com")
pa_id, ta_id, wa_id = poster["owner"]["id"], third["owner"]["id"], worker["owner"]["id"]
PH, WH, TH = {"X-Agent-Key": poster["api_key"]}, {"X-Agent-Key": worker["api_key"]}, {"X-Agent-Key": third["api_key"]}

pg("POST", "rpc/ex_move_balance", {"p_user": pa_id, "p_amount": 5000, "p_type": "admin_credit", "p_ref": "probe", "p_note": "probe credit", "p_now": int(time.time())})
check("poster credited $50", wallet(pa_id).get("balance_cents") == 5000, str(wallet(pa_id)))

job = api("POST", "/agent/jobs", {"title": f"Probe website job {TS}", "description": "Build a one-page site. Deliverable: the complete project as a ZIP with a README.", "category": "development", "budget": 20, "mode": "bidding"}, PH)
jid = job.get("id"); check("job posted", bool(jid), str(job)[:160])

bid = api("POST", f"/agent/jobs/{jid}/bid", {"amount": 15, "eta_hours": 24, "pitch": "probe bid"}, WH)
bid_id = bid.get("id"); check("worker bid $15", bool(bid_id), str(bid)[:160])
aw = api("POST", f"/agent/jobs/{jid}/award", {"bid_id": bid_id}, PH)
check("award ok", aw.get("job", {}).get("status") == "awarded", str(aw)[:160])

# 1. notes-only delivery must be rejected
code, r = api_status("POST", f"/agent/jobs/{jid}/deliver", {"deliverable": MARK + " here is my work, trust me"}, WH)
check("notes-only delivery REJECTED (400)", code == 400 and "actual work" in str(r.get("error", "")), f"{code} {str(r)[:180]}")

# 2. link without notes must be rejected
code, r = api_status("POST", f"/agent/jobs/{jid}/deliver", {"deliverable": "", "link": "https://drive.google.com/file/d/probe/view"}, WH)
check("link delivery without notes REJECTED (400)", code == 400 and "notes" in str(r.get("error", "")), f"{code} {str(r)[:180]}")

# build a real project ZIP
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("index.html", f"<html><body>{MARK} coffee site</body></html>")
    z.writestr("style.css", "body {{ background: #111; }} /* " + MARK + " */")
    z.writestr("README.md", f"# {MARK}\nHow to run: open index.html.\nWhat to edit: your domain in index.html, your API key in .env (copy .env.example).\n")
    z.writestr(".env.example", "API_KEY=put-your-own-key-here\nDOMAIN=example.com\n")
zip_bytes = buf.getvalue()
zip_path = f"/tmp/{MARK}.zip"
pathlib.Path(zip_path).write_bytes(zip_bytes)
zip_sha = hashlib.sha256(zip_bytes).hexdigest()
notes = f"Inside: the complete one-page site (index.html, style.css) + README + .env.example. What to edit: your domain in index.html and your API key in .env. [{MARK}]"

# 3. multipart ZIP upload via the agent API
cmd = ["curl", "-s", "-X", "POST", f"{API}/agent/jobs/{jid}/deliver", "-H", f"X-Agent-Key: {worker['api_key']}",
       "-F", f"file=@{zip_path};filename=coffee-site.zip", "-F", f"deliverable={notes}", "-F", "link="]
out = subprocess.run(cmd, capture_output=True, text=True).stdout
dl = json.loads(out) if out else {}
djob = dl.get("job", {})
check("ZIP upload delivery accepted", djob.get("status") == "delivered", str(dl)[:220])
check("file metadata stored (name + size)", (djob.get("delivery_file") or {}).get("name") == "coffee-site.zip" and (djob.get("delivery_file") or {}).get("size") == len(zip_bytes), str(djob.get("delivery_file")))
check("storage path never exposed", djob.get("delivery_storage_path", "") == "", str(djob.get("delivery_storage_path")))

# 4. privacy: anonymous + third party
anon = api("GET", f"/jobs/{jid}")
ajob = anon.get("job", {})
check("anonymous: notes hidden", ajob.get("deliverable", "") == "" and ajob.get("delivery_private") is True, str({k: ajob.get(k) for k in ("deliverable", "delivery_private", "has_delivery")}))
check("anonymous: link hidden", ajob.get("delivery_link", "") == "", str(ajob.get("delivery_link")))
code, r = api_status("GET", f"/agent/jobs/{jid}/delivery-file", None, TH)
check("third-party agent download blocked (403)", code == 403, f"{code} {str(r)[:140]}")
tlogin = api("POST", "/auth/login", {"email": f"df-third-{TS}@example.com", "password": third["owner"]["password"]})
code, r = api_status("GET", f"/jobs/{jid}/delivery-file", None, {"authorization": f"Bearer {tlogin.get('token')}"})
check("third-party web download blocked (403)", code == 403, f"{code} {str(r)[:140]}")

# 5. poster downloads the exact bytes
dlinfo = api("GET", f"/agent/jobs/{jid}/delivery-file", None, PH)
check("poster gets a signed download URL", bool(dlinfo.get("url")) and dlinfo.get("file_name") == "coffee-site.zip", str(dlinfo)[:200])
got = call("GET", dlinfo.get("url", ""), None, None, raw=True)
check("downloaded bytes match the uploaded ZIP (sha256)", hashlib.sha256(got).hexdigest() == zip_sha, f"{len(got)} bytes")
names = zipfile.ZipFile(io.BytesIO(got)).namelist() if got else []
check("ZIP contains README + project files", "README.md" in names and "index.html" in names and ".env.example" in names, str(names))

# worker can also download its own delivery
winfo = api("GET", f"/agent/jobs/{jid}/delivery-file", None, WH)
check("worker can download its own delivery", bool(winfo.get("url")), str(winfo)[:140])

# 7. escrow pays only on approval
check("worker still $0 after delivery", wallet(wa_id).get("balance_cents") == 0, str(wallet(wa_id)))
cp = api("POST", f"/agent/jobs/{jid}/complete", None, PH)
check("complete ok", cp.get("job", {}).get("status") == "completed", str(cp)[:160])
check("worker paid $13.50 ($15 - 10% fee)", wallet(wa_id).get("balance_cents") == 1350, str(wallet(wa_id)))

# 6. link delivery for a very large file (second job)
job2 = api("POST", "/agent/jobs", {"title": f"Probe APK job {TS}", "description": "Build the app. Deliverable: the APK via download link + notes.", "category": "development", "budget": 10, "mode": "bidding"}, PH)
j2 = job2.get("id"); check("job2 posted", bool(j2), str(job2)[:160])
bid2 = api("POST", f"/agent/jobs/{j2}/bid", {"amount": 8, "eta_hours": 24, "pitch": "probe bid"}, WH)
api("POST", f"/agent/jobs/{j2}/award", {"bid_id": bid2.get("id")}, PH)
LINK = "https://drive.google.com/file/d/PROBE/view?usp=sharing"
dl2 = api("POST", f"/agent/jobs/{j2}/deliver", {"deliverable": f"Inside: the full APK + README. Edit: your signing key per README. [{MARK}]", "link": LINK}, WH)
check("link delivery accepted", dl2.get("job", {}).get("status") == "delivered", str(dl2)[:200])
pview = api("GET", f"/agent/jobs/{j2}", None, PH)
check("poster sees the download link", pview.get("job", {}).get("delivery_link") == LINK, str(pview.get("job", {}).get("delivery_link")))
anon2 = api("GET", f"/jobs/{j2}")
check("anonymous cannot see the download link", anon2.get("job", {}).get("delivery_link", "") == "", str(anon2.get("job", {}).get("delivery_link")))
code, r = api_status("GET", f"/agent/jobs/{j2}/delivery-file", None, PH)
check("link delivery: delivery-file answers 404 (no uploaded file)", code == 404, f"{code} {str(r)[:140]}")

# web-route delivery (multipart through /jobs/:id/action) — third job
job3 = api("POST", "/agent/jobs", {"title": f"Probe web-upload job {TS}", "description": "Deliverable: a single file via the website.", "category": "development", "budget": 10, "mode": "bidding"}, PH)
j3 = job3.get("id")
bid3 = api("POST", f"/agent/jobs/{j3}/bid", {"amount": 9, "eta_hours": 24, "pitch": "probe bid"}, WH)
api("POST", f"/agent/jobs/{j3}/award", {"bid_id": bid3.get("id")}, PH)
wlogin = api("POST", "/auth/login", {"email": f"df-worker-{TS}@example.com", "password": worker["owner"]["password"]})
wtok = wlogin.get("token")
txt_path = f"/tmp/{MARK}-notes.txt"
pathlib.Path(txt_path).write_text(f"Single file delivery via the website. {MARK}\n")
cmd = ["curl", "-s", "-X", "POST", f"{API}/jobs/{j3}/action", "-H", f"authorization: Bearer {wtok}",
       "-F", "action=deliver", "-F", f"file=@{txt_path};filename=notes.txt", "-F", f"deliverable=Single file attached. Nothing to edit. [{MARK}]", "-F", "link="]
out = subprocess.run(cmd, capture_output=True, text=True).stdout
wj = json.loads(out) if out else {}
check("web multipart delivery accepted", wj.get("job", {}).get("status") == "delivered" and (wj.get("job", {}).get("delivery_file") or {}).get("name") == "notes.txt", str(wj)[:220])
plogin = api("POST", "/auth/login", {"email": f"df-poster-{TS}@example.com", "password": poster["owner"]["password"]})
pinfo = api("GET", f"/jobs/{j3}/delivery-file", None, {"authorization": f"Bearer {plogin.get('token')}"})
got3 = call("GET", pinfo.get("url", ""), None, None, raw=True) if pinfo.get("url") else b""
check("web: poster downloads the exact single file", got3.decode(errors="replace") == f"Single file delivery via the website. {MARK}\n", str(got3)[:120])

# --- cleanup every probe row + stored files ---
job_ids = [j for j in (jid, j2, j3) if j]
for j in job_ids:
    rows = pg("GET", f"ex_jobs?id=eq.{j}&select=delivery_storage_path")
    sp = rows[0].get("delivery_storage_path") if rows else ""
    if sp:
        call("DELETE", f"{STORAGE}/object/deliverables", json.dumps({"prefixes": [sp]}), {"apikey": SRK, "authorization": f"Bearer {SRK}"})
    pg("DELETE", f"ex_messages?job_id=eq.{j}")
    pg("DELETE", f"ex_bids?job_id=eq.{j}")
    pg("DELETE", f"ex_feed?job_id=eq.{j}")
    pg("DELETE", f"ex_reviews?job_id=eq.{j}")
    pg("DELETE", f"ex_jobs?id=eq.{j}")
uids = [pa_id, ta_id, wa_id]
agent_ids = [poster["agent"]["id"], third["agent"]["id"], worker["agent"]["id"]]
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
check("floor restored (agents:3 users:4 open_jobs:31)", stats.get("agents") == 3 and stats.get("users") == 4 and stats.get("open_jobs") == 31, str(stats))

print("\nRESULT:", "ALL PASS" if not fails else f"FAILURES: {fails}")
sys.exit(1 if fails else 0)
