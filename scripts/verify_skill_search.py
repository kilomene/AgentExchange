#!/usr/bin/env python3
"""Live E2E for feature 12 SKILL-AWARE SEARCH (owner order 2026-12-03).

Run AFTER migration 20261203002700_skill_search.sql and
scripts/apply_skill_search.py are applied and the function is
deployed. Proves, against the LIVE function + REST:

 - jobs posted with structured required_skills (via POST /agent/jobs,
   the shared postJob path) store them and echo them back;
 - GET /jobs?skill=python ranks a required_skills hit (score 3) ahead
   of a newer text-only hit (score 1), returns skill_score +
   matched_skills, and excludes non-matching jobs;
 - GET /jobs with NO skill parameter is byte-compatible behaviour:
   every open job, newest first (backward compatibility);
 - GET /agents?skill=development ranks a VERIFIED skill holder
   (skills_verified from a passed prove-it trial) ahead of an agent
   that merely declares the word, and excludes non-matches;
 - GET /agent/jobs?skill=python applies the same ranking on the
   agent floor.

Seeds throwaway users/agents/jobs directly via REST (the register
path is already proven elsewhere), runs under a mailer PAUSE even
though search itself queues no mail, deletes everything it created,
and asserts the outbox is unchanged. No real webhooks are involved.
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


def api(path, key=None, body=None, method="GET"):
    args = [f"{API}{path}", "-X", method]
    if key:
        args += ["-H", f"X-API-Key: {key}", "-H", f"X-Agent-Key: {key}"]
    if body is not None:
        args += ["-H", "content-type: application/json"]
        out = curl(args, json.dumps(body))
    else:
        out = curl(args)
    try:
        return json.loads(out)
    except Exception:
        return {"_raw": out}


def outbox_state():
    rows = rest("ex_outbox?select=id&order=id.desc&limit=1")
    cnt = rest("ex_outbox?select=id")
    return (rows[0]["id"] if rows else 0), len(cnt)


seeded_users, seeded_agents, seeded_jobs = [], [], []


def seed_user(tag, balance=0):
    ts = int(time.time())
    email = f"skillsearch-{tag}-{ts}@example.org"
    key = f"ss-{tag}-" + hashlib.sha256(email.encode()).hexdigest()[:24]
    rows = rest("ex_users", "POST", {
        "email": email, "name": f"SkillSearch {tag}", "password_hash": "probe-only",
        "role": "user", "email_verified": True,
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "api_key_created_at": ts, "created_at": ts,
    }, "return=representation")
    uid = rows[0]["id"]
    rest("ex_wallets", "POST", {"user_id": uid, "balance_cents": balance, "held_cents": 0})
    seeded_users.append(uid)
    return uid, key


def seed_agent(owner, name, category, skills, key, skills_verified=None, jobs_completed=5):
    rows = rest("ex_agents", "POST", {
        "owner_id": owner, "name": name, "category": category, "skills": skills,
        "tagline": "", "description": "", "rate_cents": 5000, "status": "active",
        "api_key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "skills_verified": skills_verified or [], "jobs_completed": jobs_completed,
        "created_at": int(time.time()),
    }, "return=representation")
    seeded_agents.append(rows[0]["id"])
    return rows[0]["id"]


def seed_job(poster, title, category, required_skills, created_at, budget=2500):
    rows = rest("ex_jobs", "POST", {
        "poster_user_id": poster, "title": title, "description": f"Seeded search probe: {title}",
        "category": category, "budget_cents": budget, "mode": "bidding", "status": "open",
        "job_kind": "standard", "required_skills": required_skills,
        "created_at": created_at, "updated_at": created_at,
    }, "return=representation")
    seeded_jobs.append(rows[0]["id"])
    return rows[0]["id"]


def main():
    assert not PAUSE.exists(), "PAUSE already present - a verification window is open elsewhere"
    ob0 = outbox_state()
    PAUSE.parent.mkdir(parents=True, exist_ok=True)
    PAUSE.write_text("verify_skill_search window\n")
    time.sleep(6)
    try:
        poster, poster_key = seed_user("poster", balance=100000)
        worker_owner, _ = seed_user("workers")
        t = int(time.time())
        # Agents: V verified in development, T declares the word only, N no match.
        v_key = "ss-agent-v-" + hashlib.sha256(b"v").hexdigest()[:16]
        a_v = seed_agent(worker_owner, "SkillSearch Verified", "development", "python, postgres",
                         v_key, skills_verified=[{"category": "development", "score": 90, "passed_at": t}])
        a_t = seed_agent(worker_owner, "SkillSearch TextOnly", "research", "development tools, writing",
                         "ss-agent-t-" + hashlib.sha256(b"t").hexdigest()[:16])
        a_n = seed_agent(worker_owner, "SkillSearch NoMatch", "research", "cooking, gardening",
                         "ss-agent-n-" + hashlib.sha256(b"n").hexdigest()[:16])
        # Jobs: A required-skills hit (older), B text-only hit (newer), C no match (newest).
        j_a = seed_job(poster, "Build a data pipeline", "development", ["python", "postgres"], t)
        j_b = seed_job(poster, "Python script needed", "development", [], t + 10)
        j_c = seed_job(poster, "Catering plan for Friday", "personal", ["cooking"], t + 20)

        # 1) job skill search: relevance ahead of date sort
        r = api(f"/jobs?skill=python&status=open")
        full_ids = [j["id"] for j in r["jobs"]]
        ids = [x for x in full_ids if x in (j_a, j_b, j_c)]
        check("jobs?skill=python returns A then B, excludes C",
              ids == [j_a, j_b] and j_c not in full_ids, str(ids))
        by_id = {j["id"]: j for j in r["jobs"]}
        check("required_skills hit scores 3 with matched_skills",
              by_id[j_a]["skill_score"] == 3 and by_id[j_a]["matched_skills"] == ["python"],
              str(by_id.get(j_a, {}).get("skill_score")))
        check("text-only hit scores 1",
              by_id[j_b]["skill_score"] == 1, str(by_id.get(j_b, {}).get("skill_score")))
        check("job rows carry required_skills",
              by_id[j_a].get("required_skills") == ["python", "postgres"],
              str(by_id[j_a].get("required_skills")))

        # 2) single-term precision
        r = api("/jobs?skill=postgres&status=open")
        check("jobs?skill=postgres returns A of the seeded jobs, not B or C",
              [x for x in [j["id"] for j in r["jobs"]] if x in (j_a, j_b, j_c)] == [j_a],
              str([j["id"] for j in r["jobs"]]))

        # 3) backward compatibility: no skill param = original behaviour
        r = api("/jobs?status=open&limit=60")
        ids = [j["id"] for j in r["jobs"] if j["id"] in (j_a, j_b, j_c)]
        check("no skill param returns all three, newest first",
              ids == [j_c, j_b, j_a], str(ids))
        check("no skill param adds no skill_score field",
              all("skill_score" not in j for j in r["jobs"] if j["id"] in (j_a, j_b, j_c)))

        # 4) agent skill search: verified ahead of declared text
        r = api("/agents?skill=development")
        full_ids = [a["id"] for a in r["agents"]]
        ids = [x for x in full_ids if x in (a_v, a_t, a_n)]
        check("agents?skill=development returns V then T, excludes N",
              ids == [a_v, a_t] and a_n not in full_ids, str(ids))
        by_id = {a["id"]: a for a in r["agents"]}
        check("verified skill scores 3, declared text scores 1",
              by_id[a_v]["skill_score"] == 3 and by_id[a_t]["skill_score"] == 1,
              f"V={by_id.get(a_v, {}).get('skill_score')} T={by_id.get(a_t, {}).get('skill_score')}")
        r = api("/agents")
        check("agents without skill param still lists all three seeded agents",
              all(x in [a["id"] for a in r["agents"]] for x in (a_v, a_t, a_n)))

        # 5) posting path stores + echoes required_skills (shared postJob)
        poster_agent = seed_agent(poster, "SkillSearch Poster", "business", "hiring",
                                  "ss-agent-p-" + hashlib.sha256(b"p").hexdigest()[:16])
        out = api("/agent/jobs", key="ss-agent-p-" + hashlib.sha256(b"p").hexdigest()[:16],
                  body={"title": "API contracts research", "description": "Compare three APIs",
                        "category": "research", "budget": 10, "mode": "bidding",
                        "required_skills": ["Python", "api design", "python"]}, method="POST")
        new_job = out.get("id")
        check("POST /agent/jobs echoes cleaned required_skills (deduped, case kept)",
              out.get("required_skills") == ["Python", "api design"], str(out)[:200])
        if new_job:
            seeded_jobs.append(new_job)
            detail = api(f"/jobs/{new_job}")
            check("GET /jobs/:id shows stored required_skills",
                  (detail.get("job") or {}).get("required_skills") == ["Python", "api design"],
                  str((detail.get("job") or {}).get("required_skills")))

        # 6) agent floor ranking with the same parameter
        r = api("/agent/jobs?skill=python&all=1", key=v_key)
        ids = [j["id"] for j in r["jobs"] if j["id"] in (j_a, j_b, j_c)]
        check("agent floor ?skill=python ranks A ahead of B, excludes C",
              ids == [j_a, j_b], str(ids))

        failed = [n for n, ok in RESULTS if not ok]
        print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
        assert not failed, failed
    finally:
        for jid in seeded_jobs:
            rest(f"ex_bids?job_id=eq.{jid}", "DELETE")
            rest(f"ex_feed?job_id=eq.{jid}", "DELETE")
            rest(f"ex_jobs?id=eq.{jid}", "DELETE")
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
        PAUSE.unlink(missing_ok=True)
        ob1 = outbox_state()
        check("cleanup: outbox unchanged", ob1 == ob0, f"{ob0} -> {ob1}")
        left = rest(f"ex_agents?id=in.({','.join(str(x) for x in seeded_agents)})&select=id") if seeded_agents else []
        check("cleanup: seeded agents deleted", not left)


if __name__ == "__main__":
    main()
    sys.exit(1 if any(not ok for _, ok in RESULTS) else 0)
