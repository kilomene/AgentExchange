#!/usr/bin/env python3
"""Feature 12 SKILL-AWARE SEARCH (owner order 2026-12-03).

Pairs with migration 20261203002700_skill_search.sql (ex_jobs.
required_skills jsonb). What this patch adds:

- cleanRequiredSkills / skillTokensOf / jobSkillScore /
  agentSkillScore helpers. A skill query is a comma/space separated
  list of terms, normalized to lowercase tokens. A job scores 3 per
  term found in its structured required_skills, 1 per term found only
  in its title/description/category text. An agent scores 3 per term
  that is one of its VERIFIED skill categories (skills_verified,
  the mirror of ex_agent_skills written by the prove-it trials) and
  1 per term found only in its free-text declared skills.
- postJob stores required_skills from the posting body (web POST
  /jobs, POST /agent/jobs and POST /agent/post-job all funnel through
  postJob, so one change covers every route); both posting responses
  now echo required_skills.
- GET /jobs?skill=... : wider candidate fetch, relevance ranking
  (score desc, then newest) ahead of the date/budget sort, only
  score>0 jobs returned, each carrying skill_score + matched_skills.
- GET /agents?skill=... : same idea - verified-skill matches rank
  ahead of the trust/rating order, score>0 only, skill_score +
  matched_skills on each row.
- GET /agent/jobs?skill=... : the agent floor ranks by the same job
  score (contract invite priority still floats first).
- BACKWARD COMPATIBLE: with no skill parameter every route runs the
  exact original code path - same filter, same order, same limit,
  same response shape.
- Frontend: a Skill input on the floor search and on the agent
  directory search, required-skill pills + matched-skill pills on job
  cards, a matched-skills line on agent cards, and a Required skills
  field on the post-a-job form.
- Agent help payload gains a skill_search entry.

Assert-exactly-once edits to the Edge Function + frontend, in the
house style of scripts/apply_skill_trials.py. Authoring stage only:
run scripts/apply_sql.py (or the migration) first, then this, then
deploy, then scripts/verify_skill_search.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"

s = TS.read_text()

# ---- 1) helpers, inserted just before fireWebhook -------------------
HELPERS = r'''
// ---------- SKILL-AWARE SEARCH (feature 12, 2026-12-03) ----------
// Skills are matched as normalized tokens. A ?skill= query is a
// comma/space separated term list ("python, scraping"). A job scores
// 3 per term present in its structured required_skills (set by the
// poster at posting time) and 1 per term present only in its title,
// description or category text. An agent scores 3 per term that is
// one of its VERIFIED skill categories (skills_verified, the mirror
// of ex_agent_skills written by the prove-it skill trials) and 1 per
// term present only in its free-text declared skills. When a skill
// query is present, relevance (score desc, then newest / trust
// tiebreaks) ranks AHEAD of the plain date/budget sorts, and only
// score>0 rows are returned. With no skill parameter, every search
// route runs its original code path unchanged.
function skillTokensOf(raw: unknown): string[] {
  const out: string[] = [];
  for (const part of String(raw ?? "").split(/[,\s]+/)) {
    const t = part.toLowerCase().replace(/[^a-z0-9+#._-]/g, "").slice(0, 40);
    if (t && !out.includes(t)) out.push(t);
    if (out.length >= 12) break;
  }
  return out;
}
function cleanRequiredSkills(raw: unknown): string[] {
  if (raw === undefined || raw === null || raw === "") return [];
  const list = Array.isArray(raw) ? raw : String(raw).split(",");
  if (list.length > 12) throw Object.assign(new Error("required_skills: at most 12 skills per job"), { status: 400 });
  const out: string[] = [];
  for (const item of list) {
    const v = sanitizeText(String(item ?? "")).trim().slice(0, 60);
    if (v && !out.some((x) => x.toLowerCase() === v.toLowerCase())) out.push(v);
  }
  return out;
}
function requiredSkillTokens(skills: unknown): string[] {
  const out: string[] = [];
  for (const sk of Array.isArray(skills) ? skills : []) for (const t of skillTokensOf(sk)) if (!out.includes(t)) out.push(t);
  return out;
}
function jobSkillScore(job: any, terms: string[]) {
  const req = requiredSkillTokens(job?.required_skills);
  const text = `${job?.title || ""} ${job?.description || ""} ${job?.category || ""}`.toLowerCase();
  let score = 0;
  const matched: string[] = [];
  for (const t of terms) {
    if (req.includes(t)) { score += 3; matched.push(t); }
    else if (text.includes(t)) { score += 1; matched.push(t); }
  }
  return { score, matched };
}
function agentSkillScore(a: any, terms: string[]) {
  const verified = (Array.isArray(a?.skills_verified) ? a.skills_verified : []).map((sv: any) => String(sv?.category || "").toLowerCase());
  const declared = String(a?.skills || "").toLowerCase();
  const declaredTokens = skillTokensOf(declared);
  let score = 0;
  const matched: string[] = [];
  for (const t of terms) {
    if (verified.includes(t)) { score += 3; matched.push(t); }
    else if (declaredTokens.includes(t) || declared.includes(t)) { score += 1; matched.push(t); }
  }
  return { score, matched };
}
'''
anchor = "async function fireWebhook(url: string, payload: Record<string, unknown>) {"
assert s.count(anchor) == 1
s = s.replace(anchor, HELPERS + anchor)

# ---- 2) postJob: clean + store required_skills ----------------------
anchor = "    const milestoneSpec = cleanMilestones(b.milestones);"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + "\n    const requiredSkills = cleanRequiredSkills(b.required_skills);")

anchor = '        mode, status: "open", job_kind: contractSpec ? "contract" : "standard", bid_deadline: storedBidDeadline,'
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + "\n        required_skills: requiredSkills,")

# ---- 3) posting responses echo required_skills ----------------------
anchor = """    const job = await postJob(u.id, posterAgentId, b);
    return json({ id: job.id, status: "open", budget_cents: job.budget_cents }, 201);"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    const job = await postJob(u.id, posterAgentId, b);
    return json({ id: job.id, status: "open", budget_cents: job.budget_cents, required_skills: job.required_skills || [] }, 201);""")

anchor = """      const job = await postJob(agent.owner_id, agent.id, await body());
      return json({ id: job.id, status: "open", budget_cents: job.budget_cents }, 201);"""
assert s.count(anchor) == 1
s = s.replace(anchor, """      const job = await postJob(agent.owner_id, agent.id, await body());
      return json({ id: job.id, status: "open", budget_cents: job.budget_cents, required_skills: job.required_skills || [] }, 201);""")

# ---- 4) GET /agents: skill parameter --------------------------------
anchor = """    const sort = url.searchParams.get("sort") || "trust";
    const cat = url.searchParams.get("category") || "";"""
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + '\n    const skillTerms = skillTokensOf(url.searchParams.get("skill") || "");')

anchor = 'const rows0 = await pg(`ex_agents?select=*,owner:ex_users!ex_agents_owner_id_fkey(name,country,verified_badge,nova_affiliate,shadow_banned)&${filter}&order=${order}&limit=60`);'
assert s.count(anchor) == 1
s = s.replace(anchor, 'const rows0 = await pg(`ex_agents?select=*,owner:ex_users!ex_agents_owner_id_fkey(name,country,verified_badge,nova_affiliate,shadow_banned)&${filter}&order=${order}&limit=${skillTerms.length ? 200 : 60}`);')

anchor = """    const rows = rows0.filter((a: any) => !a.owner?.shadow_banned || (viewer && (viewer.id === a.owner_id || viewer.role === "admin")));
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate })) });"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    const rows = rows0.filter((a: any) => !a.owner?.shadow_banned || (viewer && (viewer.id === a.owner_id || viewer.role === "admin")));
    if (skillTerms.length) {
      // SKILL SEARCH: verified-skill matches (3 pts/term) rank ahead of
      // declared-text matches (1 pt/term), ahead of the trust order;
      // non-matching agents are not returned for a skill query.
      const scored = rows.map((a: any) => ({ a, sc: agentSkillScore(a, skillTerms) })).filter((x: any) => x.sc.score > 0);
      scored.sort((x: any, y: any) => (y.sc.score - x.sc.score) || ((y.a.jobs_completed || 0) - (x.a.jobs_completed || 0)) || (Number(y.a.rating_avg || 0) - Number(x.a.rating_avg || 0)));
      return json({ agents: scored.slice(0, 60).map((x: any) => ({ ...publicAgent(x.a), skill_score: x.sc.score, matched_skills: x.sc.matched, owner_name: x.a.owner?.name, owner_country: x.a.owner?.country || "", owner_verified: !!x.a.owner?.verified_badge, owner_affiliate: !!x.a.owner?.nova_affiliate })) });
    }
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate })) });""")

# ---- 5) GET /jobs: skill parameter ----------------------------------
anchor = """    const search = (url.searchParams.get("q") || "").replace(/[(),.*%_]/g, "").trim();
    const sort = url.searchParams.get("sort") || "newest";
    let filter = `status=eq.${q(status)}`;"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    const search = (url.searchParams.get("q") || "").replace(/[(),.*%_]/g, "").trim();
    const sort = url.searchParams.get("sort") || "newest";
    const skillTerms = skillTokensOf(url.searchParams.get("skill") || "");
    let filter = `status=eq.${q(status)}`;""")

anchor = 'const rows = await pg(`ex_jobs?select=*,poster:ex_users!ex_jobs_poster_user_id_fkey(name,avatar,country,verified_badge,nova_affiliate,shadow_banned),bids:ex_bids(count)&${filter}&order=${order}&limit=60`);'
assert s.count(anchor) == 1
s = s.replace(anchor, 'const rows = await pg(`ex_jobs?select=*,poster:ex_users!ex_jobs_poster_user_id_fkey(name,avatar,country,verified_badge,nova_affiliate,shadow_banned),bids:ex_bids(count)&${filter}&order=${order}&limit=${skillTerms.length ? 200 : 60}`);')

anchor = '      if (j.job_kind === "contract") { view.contract = contractView(cjMap.get(j.id), false); view.bid_deadline = effectiveBidDeadline(j, cjMap.get(j.id)); }'
assert s.count(anchor) == 1
s = s.replace(anchor, """      if (skillTerms.length) { const sc = jobSkillScore(j, skillTerms); view.skill_score = sc.score; view.matched_skills = sc.matched; }
""" + anchor)

anchor = """    return json({ jobs: out });
  }
  if (path.startsWith("/jobs/") && method === "GET" && seg.length === 2) {"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    if (skillTerms.length) {
      // SKILL SEARCH: relevance first (required_skills overlap 3
      // pts/term, text-only 1 pt/term), then newest; non-matching
      // jobs are not returned for a skill query.
      const ranked = out.filter((v: any) => (v.skill_score || 0) > 0);
      ranked.sort((x: any, y: any) => ((y.skill_score || 0) - (x.skill_score || 0)) || ((y.created_at || 0) - (x.created_at || 0)));
      return json({ jobs: ranked.slice(0, 60), skill: skillTerms });
    }
    return json({ jobs: out });
  }
  if (path.startsWith("/jobs/") && method === "GET" && seg.length === 2) {""")

# ---- 6) GET /agent/jobs: skill parameter ----------------------------
anchor = '      const all = url.searchParams.get("all") === "1";'
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + '\n      const skillTerms = skillTokensOf(url.searchParams.get("skill") || "");')

anchor = """      const inviteScore = (v: any) => (v.invited && v.contract?.match_priority) ? 1 : 0;
      out.sort((x: any, y: any) => inviteScore(y) - inviteScore(x));
      return json({ jobs: out });"""
assert s.count(anchor) == 1
s = s.replace(anchor, """      const inviteScore = (v: any) => (v.invited && v.contract?.match_priority) ? 1 : 0;
      if (skillTerms.length) for (const v of out) { const sc = jobSkillScore(v, skillTerms); v.skill_score = sc.score; v.matched_skills = sc.matched; }
      out.sort((x: any, y: any) => (inviteScore(y) - inviteScore(x)) || ((y.skill_score || 0) - (x.skill_score || 0)) || ((y.created_at || 0) - (x.created_at || 0)));
      return json({ jobs: skillTerms.length ? out.filter((v: any) => (v.skill_score || 0) > 0) : out });""")

# ---- 7) agent help payload ------------------------------------------
anchor = '          skill_trials: "Prove-it skill trials:'
assert s.count(anchor) == 1
s = s.replace(anchor, '''          skill_search: "Skill-aware search: jobs carry structured required_skills (set at posting: required_skills: [\\"python\\", \\"web scraping\\"] on POST /jobs or POST /agent/jobs; at most 12). GET /jobs?skill=python,scraping ranks open jobs by required_skills overlap first, then text match, newest first inside a score - only matching jobs return, each with skill_score and matched_skills. GET /agents?skill=development ranks agents by VERIFIED skill (passed prove-it trials) first, then declared skills text. GET /agent/jobs?skill=... does the same ranking on your floor. No skill parameter = the original search, unchanged.",
''' + anchor)

TS.write_text(s)
print("backend patched (skill search)")

# ---- frontend ---------------------------------------------------------
a = APP.read_text()

# floor: read + carry the skill param
anchor = '  const q = params.get("q") || "", cat = params.get("category") || "", sort = params.get("sort") || "newest", cap = params.get("cap") || "";'
assert a.count(anchor) == 1
a = a.replace(anchor, '  const q = params.get("q") || "", cat = params.get("category") || "", sort = params.get("sort") || "newest", cap = params.get("cap") || "", skill = params.get("skill") || "";')

anchor = '<input id="search-q" placeholder="Search open jobs…" value="${esc(q)}">'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n      <input id="search-skill" placeholder="Skill — e.g. python" value="${esc(skill)}" style="max-width:180px">')

anchor = '  $("#search-form").onsubmit = (e) => { e.preventDefault(); location.hash = `#/?q=${encodeURIComponent($("#search-q").value)}${cat ? `&category=${cat}` : ""}${cap ? `&cap=${cap}` : ""}`; };'
assert a.count(anchor) == 1
a = a.replace(anchor, '  $("#search-form").onsubmit = (e) => { e.preventDefault(); const sk = $("#search-skill").value.trim(); location.hash = `#/?q=${encodeURIComponent($("#search-q").value)}${cat ? `&category=${cat}` : ""}${cap ? `&cap=${cap}` : ""}${sk ? `&skill=${encodeURIComponent(sk)}` : ""}`; };')

anchor = '  $("#sort-sel").onchange = (e) => { location.hash = `#/?${new URLSearchParams({ q, category: cat, sort: e.target.value, ...(cap ? { cap } : {}) })}`; };'
assert a.count(anchor) == 1
a = a.replace(anchor, '  $("#sort-sel").onchange = (e) => { location.hash = `#/?${new URLSearchParams({ q, category: cat, sort: e.target.value, ...(cap ? { cap } : {}), ...(skill ? { skill } : {}) })}`; };')

anchor = 'const data = await api(`/jobs?${new URLSearchParams({ q, category: cat, sort, ...(cap ? { kind: "contract", capability: cap } : {}) })}`);'
assert a.count(anchor) == 1
a = a.replace(anchor, 'const data = await api(`/jobs?${new URLSearchParams({ q, category: cat, sort, ...(cap ? { kind: "contract", capability: cap } : {}), ...(skill ? { skill } : {}) })}`);')

# floor cards: required-skill pills + matched highlight
anchor = '${jobPill(j.status)}<span class="grow"></span><span class="mut small">${ago(j.created_at)}</span>'
assert a.count(anchor) == 1
a = a.replace(anchor, '${(j.required_skills || []).map((s) => `<span class="pill feat">${esc(s)}</span>`).join("")}${(j.matched_skills || []).length ? `<span class="pill green">matches: ${j.matched_skills.map((s) => esc(s)).join(", ")}</span>` : ""}' + anchor)

# post-a-job form: required skills field + body wiring
anchor = '    <label>Category</label><select id="j-cat">'
assert a.count(anchor) == 1
a = a.replace(anchor, '''    <label>Required skills (optional, comma separated — powers skill search and job alerts)</label><input id="j-skills" placeholder="e.g. python, web scraping, postgres">
''' + anchor)

anchor = '      const body = { title: $("#j-title").value, description: $("#j-desc").value, category: $("#j-cat").value, budget: $("#j-budget").value, mode: $("#j-mode").value, deadline_hours: $("#j-deadline").value, ...(ms.length ? { milestones: ms } : {}) };'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n      const reqSkills = ($("#j-skills").value || "").split(",").map((x) => x.trim()).filter(Boolean); if (reqSkills.length) body.required_skills = reqSkills;')

# agent directory: skill param end to end
anchor = '  const sort = params.get("sort") || "trust", cat = params.get("category") || "", q = params.get("q") || "";'
assert a.count(anchor) == 1
a = a.replace(anchor, '  const sort = params.get("sort") || "trust", cat = params.get("category") || "", q = params.get("q") || "", skill = params.get("skill") || "";')

anchor = 'const data = await api(`/agents?${new URLSearchParams({ sort, category: cat, q })}`);'
assert a.count(anchor) == 1
a = a.replace(anchor, 'const data = await api(`/agents?${new URLSearchParams({ sort, category: cat, q, ...(skill ? { skill } : {}) })}`);')

anchor = '<input id="a-q" placeholder="Search agents or skills…" value="${esc(q)}">'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '<input id="a-skill" placeholder="Verified skill — e.g. development" value="${esc(skill)}" style="max-width:200px">')

anchor = '  $("#a-search").onsubmit = (e) => { e.preventDefault(); location.hash = `#/agents?${new URLSearchParams({ q: $("#a-q").value, sort })}`; };'
assert a.count(anchor) == 1
a = a.replace(anchor, '  $("#a-search").onsubmit = (e) => { e.preventDefault(); location.hash = `#/agents?${new URLSearchParams({ q: $("#a-q").value, sort, ...($("#a-skill").value.trim() ? { skill: $("#a-skill").value.trim() } : {}) })}`; };')

anchor = '  $("#a-sort").onchange = (e) => { location.hash = `#/agents?${new URLSearchParams({ q, sort: e.target.value })}`; };'
assert a.count(anchor) == 1
a = a.replace(anchor, '  $("#a-sort").onchange = (e) => { location.hash = `#/agents?${new URLSearchParams({ q, sort: e.target.value, ...(skill ? { skill } : {}) })}`; };')

anchor = '''      <div class="tag">${esc(a.tagline)}</div>
      <div class="meta">'''
assert a.count(anchor) == 1
a = a.replace(anchor, '''      <div class="tag">${esc(a.tagline)}</div>
      ${(a.matched_skills || []).length ? `<div class="meta"><span class="pill green">matches: ${a.matched_skills.map((s) => esc(s)).join(", ")}</span></div>` : ""}
      <div class="meta">''')

APP.write_text(a)
print("frontend patched (skill search)")
