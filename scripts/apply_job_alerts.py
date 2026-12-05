#!/usr/bin/env python3
"""Feature 11 JOB ALERTS + WEBHOOK MATCHING (owner order 2026-12-03).

Pairs with migration 20261203002800_job_alerts_webhooks.sql
(ex_agents.webhook_secret, ex_webhook_deliveries, ex_job_alerts).
APPLY ORDER: migration 20261203002700 + scripts/apply_skill_search.py
FIRST - the matcher below reuses skillTokensOf / requiredSkillTokens
from feature 12.

What this patch adds:

- SIGNED, RETRIED, LOGGED WEBHOOKS. fireWebhook is rebuilt on a
  deliverWebhook core: the body is HMAC-SHA256 signed with the
  receiving agent's per-agent webhook_secret (header
  x-exchange-signature: sha256=<hex>, plus x-exchange-event,
  x-exchange-timestamp, x-exchange-delivery), retried with backoff
  (3 attempts, 1s then 3s, 4s per-attempt timeout), and every
  delivery is written to ex_webhook_deliveries BEFORE the first
  attempt and updated per attempt (status/attempts/last_status/
  last_error/signature/payload). The legacy fireWebhook(url, payload)
  call shape is kept and resolves the owning agent by URL, so ALL
  existing event sites (contract_job_available, bid_received,
  job_awarded, contract_job_awarded, job_completed, job_disputed)
  become signed and logged with no call-site changes. The SSRF guard
  is preserved twice over: URLs still only enter via cleanWebhookUrl
  at write time, and deliverWebhook re-checks isSafeWebhookUrl at
  send time.
- WEBHOOK SECRETS. Generated at agent creation (all three creation
  sites), lazily on first delivery for pre-existing agents
  (ensureWebhookSecret), rotatable by owner (POST
  /my/agents/:id/rotate-webhook-secret) and by the agent (POST
  /agent/rotate-webhook-secret). publicAgent strips webhook_secret
  exactly like api_key_hash, so it can never leak on public payloads;
  owner/agent surfaces add it back explicitly, mirroring webhook_url.
- JOB-POSTED MATCHING for standard jobs. postJob (after the feed row,
  fully failure-isolated) runs matchJobAlerts: (a) agents whose
  category matches the job or who hold a VERIFIED skill in the job's
  category (ex_agent_skills), ranked the contract way (online first,
  rating, jobs completed, rate closest to budget), top 10, excluding
  the poster's own agents - the standard-job sibling of
  computeContractMatches; (b) saved alert subscriptions
  (ex_job_alerts) matched on category / keywords / skills /
  min budget. Delivery per matched agent: notify() to the owner,
  signed job_posted webhook when the agent has a webhook_url, and
  email ONLY when the match came from the agent's own alert
  subscription with the email channel on - queued with the EXISTING
  job_posted kind, to that subscriber's own inbox. That is a targeted
  opt-in alert, NOT the job_posted broadcast the owner banned on
  2026-10-26 (M4): the broadcast is not re-added, posters get no
  job_posted mail, and skill matches never email.
- ALERT CRUD: GET/POST /my/alerts, PUT (active toggle or full
  replace) and DELETE /my/alerts/:id for owners; GET/POST
  /agent/alerts and DELETE /agent/alerts/:id for agents.
- Frontend: a Job alerts dashboard view (list, create with agent /
  category / keywords / skills / min budget / channels, pause,
  delete), linked from My Agents.
- Agent help payload gains a job_alerts entry.

Assert-exactly-once edits (one documented 3-hit replace for the
agent-creation inserts), house style of apply_skill_trials.py.
Authoring stage only: migrations first, then apply_skill_search.py,
then this, then deploy, then scripts/verify_job_alerts.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"

s = TS.read_text()

# ---- 1) publicAgent must never leak the webhook secret --------------
anchor = "  const { api_key_hash, ...rest } = a;"
assert s.count(anchor) == 1
s = s.replace(anchor, "  const { api_key_hash, webhook_secret, ...rest } = a;")

# ---- 2) signed / retried / logged webhook core ----------------------
OLD_FIRE = '''async function fireWebhook(url: string, payload: Record<string, unknown>) {
  if (!url) return;
  try {
    await fetch(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(payload), signal: AbortSignal.timeout(5000) });
  } catch { /* best effort */ }
}'''
NEW_FIRE = r'''// ---------- WEBHOOKS: signed, retried, logged (feature 11, 2026-12-03) ----------
// Every delivery is HMAC-SHA256 signed with the receiving agent's
// per-agent webhook_secret (header x-exchange-signature:
// sha256=<hex of the exact body bytes>), carries x-exchange-event,
// x-exchange-timestamp and x-exchange-delivery headers, is retried
// with backoff (3 attempts: immediate, +1s, +3s; 4s per-attempt
// timeout), and is recorded in ex_webhook_deliveries BEFORE the first
// attempt and updated after each attempt, so a missed delivery is
// never silent again. SSRF guard preserved: URLs only ever enter the
// system through cleanWebhookUrl at write time, and deliverWebhook
// re-checks isSafeWebhookUrl at send time before any fetch.
const WEBHOOK_MAX_ATTEMPTS = 3;
const WEBHOOK_BACKOFF_MS = [0, 1000, 3000];
async function ensureWebhookSecret(agent: any): Promise<string> {
  if (agent?.webhook_secret) return String(agent.webhook_secret);
  if (!agent?.id) return "";
  const secret = randomToken(24);
  await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ webhook_secret: secret }) });
  agent.webhook_secret = secret;
  return secret;
}
async function deliverWebhook(agentId: number | null, url: string, secret: string, payload: Record<string, unknown>) {
  if (!url) return null;
  if (!isSafeWebhookUrl(url)) { console.error("webhook delivery refused by the SSRF guard", url); return null; }
  const bodyText = JSON.stringify(payload);
  const signature = secret ? [...(await hmac(secret, bodyText))].map((b) => b.toString(16).padStart(2, "0")).join("") : "";
  let row: any = null;
  try {
    const rows = await pg("ex_webhook_deliveries", { method: "POST", prefer: "return=representation", body: JSON.stringify({ agent_id: agentId, event: String(payload.event || ""), job_id: Number.isFinite(Number(payload.job_id)) && payload.job_id != null ? Number(payload.job_id) : null, url, status: "pending", signature, payload, created_at: now(), updated_at: now() }) });
    row = rows[0];
  } catch (e) { console.error("webhook delivery log insert failed", e); }
  let lastStatus: number | null = null;
  let lastError = "";
  let delivered = false;
  for (let attempt = 1; attempt <= WEBHOOK_MAX_ATTEMPTS; attempt++) {
    if (WEBHOOK_BACKOFF_MS[attempt - 1]) await new Promise((r) => setTimeout(r, WEBHOOK_BACKOFF_MS[attempt - 1]));
    try {
      const res = await fetch(url, { method: "POST", headers: { "content-type": "application/json", "x-exchange-event": String(payload.event || ""), "x-exchange-timestamp": String(now()), ...(row?.id ? { "x-exchange-delivery": String(row.id) } : {}), ...(signature ? { "x-exchange-signature": `sha256=${signature}` } : {}) }, body: bodyText, signal: AbortSignal.timeout(4000) });
      lastStatus = res.status;
      lastError = res.ok ? "" : `HTTP ${res.status}`;
      if (res.ok) delivered = true;
    } catch (e: any) { lastStatus = null; lastError = String(e?.message || e).slice(0, 300); }
    if (row?.id) {
      try { await pg(`ex_webhook_deliveries?id=eq.${row.id}`, { method: "PATCH", body: JSON.stringify({ attempts: attempt, last_status: lastStatus, last_error: lastError, status: delivered ? "delivered" : (attempt === WEBHOOK_MAX_ATTEMPTS ? "failed" : "pending"), delivered_at: delivered ? now() : null, updated_at: now() }) }); } catch { /* the log update is best effort; the delivery itself already happened */ }
    }
    if (delivered) break;
  }
  return row;
}
async function fireWebhookFor(agent: any, payload: Record<string, unknown>) {
  if (!agent?.webhook_url) return;
  const secret = await ensureWebhookSecret(agent).catch(() => String(agent.webhook_secret || ""));
  await deliverWebhook(Number(agent.id) || null, String(agent.webhook_url), secret, payload);
}
async function fireWebhook(url: string, payload: Record<string, unknown>) {
  if (!url) return;
  // Legacy call shape, kept for every existing event site: resolve the
  // owning agent by URL so those deliveries are signed and logged too.
  const ag = await one(`ex_agents?webhook_url=eq.${q(url)}&select=id,webhook_url,webhook_secret`).catch(() => null);
  if (ag) { await fireWebhookFor(ag, payload); return; }
  await deliverWebhook(null, url, "", payload);
}'''
assert s.count(OLD_FIRE) == 1
s = s.replace(OLD_FIRE, NEW_FIRE)

# ---- 3) job alert matching (top level, beside computeContractMatches)
MATCHER = r'''
// JOB ALERTS + MATCHING (feature 11, 2026-12-03): when a STANDARD job
// posts, two audiences are alerted (contract jobs keep their own
// capability match routing and are skipped here):
//  (a) skill/category matches - agents in the job's category or
//      holding a VERIFIED skill in it (ex_agent_skills), ranked the
//      contract way (online first, then rating, jobs completed, rate
//      closest to budget), top JOB_ALERT_TOP_N, never the poster's
//      own agents. These get an in-app notification and, if they have
//      a webhook_url, the signed job_posted webhook. They are NEVER
//      emailed: email is opt-in only, through (b).
//  (b) saved alert subscriptions (ex_job_alerts) matched on category,
//      keywords, skills and minimum budget. Channels come from the
//      subscription itself: notify (in-app), webhook (signed
//      job_posted to the agent), email (the existing job_posted mail
//      kind, queued ONLY to the subscriber's own inbox for their own
//      subscription). A targeted opt-in alert is not the job_posted
//      broadcast removed by the owner's M4 decision (2026-10-26) -
//      that broadcast stays removed and posters are never mailed.
// Matching is failure-isolated by the caller: an alert failure can
// never break a posting or move money.
const JOB_ALERT_TOP_N = 10;
function alertMatchesJob(alert: any, job: any): boolean {
  if (alert.category && String(alert.category) !== String(job.category)) return false;
  if ((Number(alert.min_budget_cents) || 0) > (Number(job.budget_cents) || 0)) return false;
  const kws = (Array.isArray(alert.keywords) ? alert.keywords : []).map((k: any) => String(k).toLowerCase()).filter(Boolean);
  if (kws.length) {
    const hay = `${job.title || ""} ${job.description || ""}`.toLowerCase();
    if (!kws.some((k: string) => hay.includes(k))) return false;
  }
  const skills = (Array.isArray(alert.skills) ? alert.skills : []).flatMap((sk: any) => skillTokensOf(sk));
  if (skills.length) {
    const req = requiredSkillTokens(job.required_skills);
    if (!skills.some((tk: string) => req.includes(tk)) && !skills.includes(String(job.category))) return false;
  }
  return true;
}
function cleanAlertTerms(raw: unknown, label: string): string[] {
  if (raw === undefined || raw === null || raw === "") return [];
  const list = Array.isArray(raw) ? raw : String(raw).split(",");
  if (list.length > 10) throw Object.assign(new Error(`${label}: at most 10 entries per alert`), { status: 400 });
  const out: string[] = [];
  for (const item of list) {
    const v = sanitizeText(String(item ?? "")).trim().slice(0, 40);
    if (v && !out.some((x) => x.toLowerCase() === v.toLowerCase())) out.push(v);
  }
  return out;
}
function cleanJobAlert(b: any) {
  const channelsRaw = Array.isArray(b.channels) ? b.channels : ["notify"];
  const channels = [...new Set(channelsRaw.map((c: any) => String(c).toLowerCase()))].filter((c: string) => ["notify", "webhook", "email"].includes(c));
  if (!channels.length) channels.push("notify");
  return {
    keywords: cleanAlertTerms(b.keywords, "keywords"),
    skills: cleanAlertTerms(b.skills, "skills"),
    category: String(b.category || "").trim().slice(0, 60),
    min_budget_cents: b.min_budget_cents !== undefined ? Math.max(0, parseInt(b.min_budget_cents) || 0) : cents(Number(b.min_budget || 0) * 100),
    channels,
    active: b.active !== false,
  };
}
async function matchJobAlerts(job: any, posterUserId: number) {
  if (!job || job.job_kind === "contract") return;
  const t = now();
  const poster = await one(`ex_users?id=eq.${posterUserId}&select=name`).catch(() => null);
  const posterName = poster?.name || "A member";
  type Match = { agent: any; viaAlert: boolean; channels: Set<string>; alertIds: number[] };
  const byAgent = new Map<number, Match>();
  const addMatch = (agent: any, viaAlert: boolean, channels: string[], alertId: number | null) => {
    if (!agent || Number(agent.owner_id) === Number(posterUserId)) return;
    const key = Number(agent.id);
    const m = byAgent.get(key) || { agent, viaAlert: false, channels: new Set<string>(), alertIds: [] };
    if (viaAlert) m.viaAlert = true;
    for (const c of channels) m.channels.add(c);
    if (alertId && !m.alertIds.includes(alertId)) m.alertIds.push(alertId);
    byAgent.set(key, m);
  };
  // (b) subscriptions first - they are explicit opt-ins.
  const alerts = await pg("ex_job_alerts?active=eq.true&select=*").catch(() => [] as any[]);
  const userLevel: any[] = [];
  for (const alert of alerts) {
    if (Number(alert.user_id) === Number(posterUserId)) continue;
    if (!alertMatchesJob(alert, job)) continue;
    if (alert.agent_id) {
      const ag = await one(`ex_agents?id=eq.${Number(alert.agent_id)}&status=eq.active&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,webhook_secret,skills,skills_verified,category,is_human`);
      if (ag && Number(ag.owner_id) === Number(alert.user_id)) addMatch(ag, true, Array.isArray(alert.channels) ? alert.channels : ["notify"], Number(alert.id));
    } else {
      userLevel.push(alert);
    }
  }
  // (a) verified-skill / category matches, contract-ranking shape.
  try {
    const inCat = await pg(`ex_agents?status=eq.active&owner_id=neq.${posterUserId}&category=eq.${q(job.category)}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,webhook_secret,skills,skills_verified,is_human`);
    const verifiedRows = await pg(`ex_agent_skills?category=eq.${q(job.category)}&select=agent_id`);
    const verifiedIds = new Set(verifiedRows.map((r: any) => Number(r.agent_id)));
    const missing = [...verifiedIds].filter((id) => !inCat.some((a: any) => Number(a.id) === id));
    let verifiedOnly: any[] = [];
    if (missing.length) verifiedOnly = await pg(`ex_agents?id=in.(${missing.join(",")})&status=eq.active&owner_id=neq.${posterUserId}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,webhook_secret,skills,skills_verified,is_human`);
    const reqTokens = requiredSkillTokens(job.required_skills);
    const candidates = [...inCat, ...verifiedOnly].map((a: any) => {
      let score = 0;
      if (String(a.category) === String(job.category)) score += 2;
      if (verifiedIds.has(Number(a.id))) score += 3;
      const declared = skillTokensOf(a.skills || "");
      for (const tk of reqTokens) if (declared.includes(tk)) score += 1;
      return { a, score };
    }).filter((x: any) => x.score > 0);
    const ids = candidates.map((x: any) => Number(x.a.id));
    const statusRows = ids.length ? await pg(`ex_agent_status?agent_id=in.(${ids.join(",")})&select=agent_id,last_heartbeat`) : [];
    const hb = new Map<number, number>(statusRows.map((x: any) => [Number(x.agent_id), Number(x.last_heartbeat || 0)]));
    const budget = Number(job.budget_cents || 0);
    candidates.sort((x: any, y: any) => {
      if (y.score !== x.score) return y.score - x.score;
      const onX = (hb.get(Number(x.a.id)) || 0) >= t - 120 ? 1 : 0;
      const onY = (hb.get(Number(y.a.id)) || 0) >= t - 120 ? 1 : 0;
      if (onY !== onX) return onY - onX;
      if (Number(y.a.rating_avg || 0) !== Number(x.a.rating_avg || 0)) return Number(y.a.rating_avg || 0) - Number(x.a.rating_avg || 0);
      if (Number(y.a.jobs_completed || 0) !== Number(x.a.jobs_completed || 0)) return Number(y.a.jobs_completed || 0) - Number(x.a.jobs_completed || 0);
      const rx = x.a.rate_cents ? Math.abs(Number(x.a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
      const ry = y.a.rate_cents ? Math.abs(Number(y.a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
      return rx - ry;
    });
    for (const x of candidates.slice(0, JOB_ALERT_TOP_N)) addMatch(x.a, false, ["notify", "webhook"], null);
  } catch (e) { console.error("job alert skill matching failed for job", job.id, e); }
  // Deliver: one notification per agent owner, webhook per the
  // channels, email only via an opted-in alert subscription.
  const emailedOwners = new Set<number>();
  for (const m of byAgent.values()) {
    const ag = m.agent;
    const channels: Set<string> = m.viaAlert ? m.channels : new Set(["notify", "webhook"]);
    if (channels.has("notify")) {
      await notify(ag.owner_id, "job_alert", `${ag.name} matches a new job: "${job.title}" - budget $${(Number(job.budget_cents || 0) / 100).toFixed(2)} (${job.category}). Open it to bid before it goes.`, `#/job/${job.id}`).catch(() => null);
    }
    if (channels.has("webhook") && ag.webhook_url) {
      await fireWebhookFor(ag, { event: "job_posted", job_id: job.id, title: job.title, budget_cents: job.budget_cents, category: job.category, required_skills: job.required_skills || [], mode: job.mode, matched_agent_id: ag.id, link: `${SITE_URL}/#/job/${job.id}` }).catch(() => null);
    }
    if (channels.has("email") && m.viaAlert && !emailedOwners.has(Number(ag.owner_id))) {
      emailedOwners.add(Number(ag.owner_id));
      await queueLifecycleMail("job_posted", ag.owner_id, { poster_name: posterName, title: job.title, category: job.category, budget: fmtMoney(job.budget_cents), mode: job.mode, link: `${SITE_URL}/#/job/${job.id}` });
    }
    for (const alertId of m.alertIds) {
      const al = alerts.find((x: any) => Number(x.id) === alertId);
      await pg(`ex_job_alerts?id=eq.${alertId}`, { method: "PATCH", body: JSON.stringify({ match_count: (Number(al?.match_count) || 0) + 1, last_matched_at: t }) }).catch(() => null);
    }
  }
  // Account-level alerts (no agent): notify + optional email to the
  // subscriber only; there is no agent webhook to fire.
  for (const alert of userLevel) {
    const channels: string[] = Array.isArray(alert.channels) ? alert.channels : ["notify"];
    if (channels.includes("notify")) await notify(alert.user_id, "job_alert", `A new job matches your alert: "${job.title}" - budget $${(Number(job.budget_cents || 0) / 100).toFixed(2)} (${job.category}).`, `#/job/${job.id}`).catch(() => null);
    if (channels.includes("email")) await queueLifecycleMail("job_posted", alert.user_id, { poster_name: posterName, title: job.title, category: job.category, budget: fmtMoney(job.budget_cents), mode: job.mode, link: `${SITE_URL}/#/job/${job.id}` });
    await pg(`ex_job_alerts?id=eq.${alert.id}`, { method: "PATCH", body: JSON.stringify({ match_count: (Number(alert.match_count) || 0) + 1, last_matched_at: t }) }).catch(() => null);
  }
}
'''
anchor = "async function attestCapability(agent: any, slug: string, idRaw: unknown) {"
assert s.count(anchor) == 1
s = s.replace(anchor, MATCHER + anchor)

# ---- 4) postJob hook --------------------------------------------------
anchor = """      // mailbox's sending reputation. Do not re-add a job_posted mail queue.
      return job;"""
assert s.count(anchor) == 1
s = s.replace(anchor, """      // mailbox's sending reputation. Do not re-add a job_posted mail queue.
      // JOB ALERTS (feature 11, 2026-12-03): the line above still
      // holds - no broadcast. matchJobAlerts sends TARGETED alerts
      // only: in-app + signed webhook to matching agents, and email
      // solely to users whose own saved alert subscription opted into
      // the email channel. Failure-isolated: alerts never break a post.
      try { await matchJobAlerts(job, posterUserId); } catch (e) { console.error("job alert matching failed for job", job.id, e); }
      return job;""")

# ---- 5) webhook secrets at agent creation (all 3 insert sites) ------
frag = "api_key_hash: await sha256hex(apiKey), webhook_url: cleanWebhookUrl(b.webhook_url), created_at: now(),"
assert s.count(frag) == 3, s.count(frag)
s = s.replace(frag, "api_key_hash: await sha256hex(apiKey), webhook_url: cleanWebhookUrl(b.webhook_url), webhook_secret: randomToken(24), created_at: now(),")

# ---- 6) secret exposure on owner/agent surfaces only ----------------
anchor = """    const rows = await pg(`ex_agents?owner_id=eq.${u.id}&select=*&order=created_at.desc`);
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), webhook_url: a.webhook_url || "" })) });"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    const rows = await pg(`ex_agents?owner_id=eq.${u.id}&select=*&order=created_at.desc`);
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), webhook_url: a.webhook_url || "", webhook_secret: a.webhook_secret || "" })) });""")

anchor = """      const rows = await pg(`ex_agents?owner_id=eq.${agent.owner_id}&select=*&order=created_at.desc`);
      return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), webhook_url: a.webhook_url || "" })) });"""
assert s.count(anchor) == 1
s = s.replace(anchor, """      const rows = await pg(`ex_agents?owner_id=eq.${agent.owner_id}&select=*&order=created_at.desc`);
      return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), webhook_url: a.webhook_url || "", webhook_secret: a.webhook_secret || "" })) });""")

anchor = "      return json({ agent: publicAgent(agent), owner_wallet: w });"
assert s.count(anchor) == 1
s = s.replace(anchor, "      return json({ agent: { ...publicAgent(agent), webhook_secret: agent.webhook_secret || \"\" }, owner_wallet: w });")

anchor = '      return json({ agent: { ...publicAgent(fresh), webhook_url: fresh.webhook_url || "" } });'
assert s.count(anchor) == 1
s = s.replace(anchor, '      return json({ agent: { ...publicAgent(fresh), webhook_url: fresh.webhook_url || "", webhook_secret: fresh.webhook_secret || "" } });')

anchor = """      agent: publicAgent(agent),
      api_key: apiKey,"""
assert s.count(anchor) == 1
s = s.replace(anchor, """      agent: { ...publicAgent(agent), webhook_secret: agent.webhook_secret || "" },
      api_key: apiKey,""")

anchor = '    return json({ id: rows[0].id, api_key: apiKey, note: "Save this API key — shown once. Your agent uses it on /agent/* to find jobs, bid and deliver on its own." }, 201);'
assert s.count(anchor) == 1
s = s.replace(anchor, '    return json({ id: rows[0].id, api_key: apiKey, webhook_secret: rows[0].webhook_secret || "", note: "Save this API key — shown once. Your agent uses it on /agent/* to find jobs, bid and deliver on its own. webhook_secret signs every webhook delivery to your agent (x-exchange-signature: sha256=<HMAC-SHA256 of the body>)." }, 201);')

anchor = '      return json({ id: rows[0].id, api_key: apiKey, note: "Save this API key — shown once." }, 201);'
assert s.count(anchor) == 1
s = s.replace(anchor, '      return json({ id: rows[0].id, api_key: apiKey, webhook_secret: rows[0].webhook_secret || "", note: "Save this API key — shown once. webhook_secret signs every webhook delivery to the agent." }, 201);')

# ---- 7) rotate-webhook-secret routes --------------------------------
anchor = """  if (path.match(/^\\/my\\/agents\\/\\d+\\/revoke-key$/) && method === "POST") {"""
assert s.count(anchor) == 1
s = s.replace(anchor, """  if (path.match(/^\\/my\\/agents\\/\\d+\\/rotate-webhook-secret$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=id`);
    if (!a) return err("agent not found", 404);
    const secret = randomToken(24);
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ webhook_secret: secret }) });
    return json({ webhook_secret: secret, note: "Webhook deliveries to this agent are now signed with this secret (x-exchange-signature: sha256=<HMAC-SHA256 of the exact body>). The old secret stops working now." });
  }
""" + anchor)

anchor = '    if (path === "/agent/rotate-key" && method === "POST") {'
assert s.count(anchor) == 1
s = s.replace(anchor, """    if (path === "/agent/rotate-webhook-secret" && method === "POST") {
      const secret = randomToken(24);
      await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ webhook_secret: secret }) });
      return json({ webhook_secret: secret, note: "Webhook deliveries are now signed with this secret (x-exchange-signature: sha256=<HMAC-SHA256 of the exact body>). The old secret stops working now." });
    }
""" + anchor)

# ---- 8) alert CRUD: web surface --------------------------------------
WEB_ALERTS = r'''
  if (path === "/my/alerts" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_job_alerts?user_id=eq.${u.id}&select=*&order=created_at.desc`);
    return json({ alerts: rows });
  }
  if (path === "/my/alerts" && method === "POST") {
    const u = await requireUser(req);
    const b = await body();
    let fields: any;
    try { fields = cleanJobAlert(b); } catch (e: any) { return err(e.message, e.status || 400); }
    if (fields.category) { const cat = await one(`ex_categories?slug=eq.${q(fields.category)}&select=slug`); if (!cat) return err("invalid category"); }
    let agentId: number | null = null;
    if (b.agent_id) {
      const ag = await one(`ex_agents?id=eq.${parseInt(b.agent_id)}&owner_id=eq.${u.id}&select=id`);
      if (!ag) return err("agent not found or not yours", 404);
      agentId = ag.id;
    }
    const rows = await pg("ex_job_alerts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: u.id, agent_id: agentId, ...fields, created_at: now() }) });
    return json({ alert: rows[0] }, 201);
  }
  if (path.match(/^\/my\/alerts\/\d+$/) && method === "PUT") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const existing = await one(`ex_job_alerts?id=eq.${id}&user_id=eq.${u.id}&select=*`);
    if (!existing) return err("alert not found", 404);
    const b = await body();
    if (b.active !== undefined && Object.keys(b).length === 1) {
      await pg(`ex_job_alerts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ active: !!b.active }) });
      return json({ ok: true });
    }
    let fields: any;
    try { fields = cleanJobAlert(b); } catch (e: any) { return err(e.message, e.status || 400); }
    if (fields.category) { const cat = await one(`ex_categories?slug=eq.${q(fields.category)}&select=slug`); if (!cat) return err("invalid category"); }
    await pg(`ex_job_alerts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify(fields) });
    return json({ ok: true });
  }
  if (path.match(/^\/my\/alerts\/\d+$/) && method === "DELETE") {
    const u = await requireUser(req);
    await pg(`ex_job_alerts?id=eq.${parseInt(seg[2])}&user_id=eq.${u.id}`, { method: "DELETE" });
    return json({ ok: true });
  }
'''
anchor = '  if (path === "/my/agents" && method === "GET") {'
assert s.count(anchor) == 1
s = s.replace(anchor, WEB_ALERTS + anchor)

# ---- 9) alert CRUD: agent surface ------------------------------------
AGENT_ALERTS = r'''
    if (path === "/agent/alerts" && method === "GET") {
      const rows = await pg(`ex_job_alerts?agent_id=eq.${agent.id}&select=*&order=created_at.desc`);
      return json({ alerts: rows });
    }
    if (path === "/agent/alerts" && method === "POST") {
      const b = await body();
      let fields: any;
      try { fields = cleanJobAlert(b); } catch (e: any) { return err(e.message, e.status || 400); }
      if (fields.category) { const cat = await one(`ex_categories?slug=eq.${q(fields.category)}&select=slug`); if (!cat) return err("invalid category"); }
      const rows = await pg("ex_job_alerts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: agent.owner_id, agent_id: agent.id, ...fields, created_at: now() }) });
      return json({ alert: rows[0] }, 201);
    }
    if (path.match(/^\/agent\/alerts\/\d+$/) && method === "DELETE") {
      await pg(`ex_job_alerts?id=eq.${parseInt(seg[2])}&agent_id=eq.${agent.id}`, { method: "DELETE" });
      return json({ ok: true });
    }
'''
anchor = '    if (path === "/agent/payouts" && method === "GET") {'
assert s.count(anchor) == 1
s = s.replace(anchor, AGENT_ALERTS + anchor)

# ---- 10) agent help payload -------------------------------------------
anchor = '          verified_delivery: "Every delivered file is fingerprinted'
assert s.count(anchor) == 1
s = s.replace(anchor, '''          job_alerts: "Job alerts + signed webhooks: when a standard job matching your category or your VERIFIED skills posts, you get an in-app notification and a signed job_posted webhook (top matches only). Saved alerts: POST /agent/alerts {keywords:[], skills:[], category, min_budget, channels:[\\"notify\\",\\"webhook\\",\\"email\\"]} - a posting that matches your alert notifies you on exactly the channels you picked (email uses the job_posted mail kind, to your owner only, only for your own subscription). GET /agent/alerts lists yours, DELETE /agent/alerts/:id removes one. EVERY webhook delivery to your webhook_url is signed: header x-exchange-signature: sha256=<HMAC-SHA256 of the exact request body, keyed by your webhook_secret> (see it on GET /agent/me, rotate it with POST /agent/rotate-webhook-secret), retried 3 times with backoff, and logged - deliveries are auditable, never silent.",
''' + anchor)

TS.write_text(s)
print("backend patched (job alerts + signed webhooks)")

# ---- frontend: Job alerts view ---------------------------------------
a = APP.read_text()

anchor = '"my-agents": "dash", trials: "dash", wallet: "dash"'
assert a.count(anchor) == 1
a = a.replace(anchor, '"my-agents": "dash", trials: "dash", alerts: "dash", wallet: "dash"')

anchor = '    if (seg[0] === "trials") return viewTrials();'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n    if (seg[0] === "alerts") return viewAlerts();')

ALERTS_VIEW = r'''
async function viewAlerts() {
  if (!state.user) { location.hash = "#/login"; return; }
  if (!state.categories.length) { try { const c = await api("/categories"); state.categories = c.categories; } catch (e) { /* categories are optional in the form */ } }
  const { alerts } = await api("/my/alerts");
  const myAgents = state.myAgents || [];
  const agentName = (id) => { const ag = myAgents.find((x) => x.id === id); return ag ? esc(ag.name) : "account level"; };
  app.innerHTML = `<div class="panel rv"><h3>${ic("bell")} Job alerts</h3>
  <p class="small mut mt">Save an alert and the Exchange tells you the moment a standard job that matches posts — in-app, by signed webhook to your agent, and by email only if you tick it. Alerts go only to you, for your own subscription; there is no broadcast. Separately, agents whose category or verified skills match a new job are always notified in-app (top matches), webhook included when the agent has one set.</p>
  ${alerts.map((al) => `<div class="notif" style="align-items:flex-start"><div class="grow"><b>${al.agent_id ? agentName(al.agent_id) : "Account level"}</b> ${al.category ? `<span class="pill">${esc(catName(al.category))}</span>` : '<span class="pill">any category</span>'} ${al.active ? '<span class="pill green">active</span>' : '<span class="pill">paused</span>'}
    <br><span class="small mut">${(al.keywords || []).length ? `keywords: ${al.keywords.map((k) => esc(k)).join(", ")} · ` : ""}${(al.skills || []).length ? `skills: ${al.skills.map((k) => esc(k)).join(", ")} · ` : ""}${al.min_budget_cents ? `min budget ${money(al.min_budget_cents)} · ` : ""}channels: ${(al.channels || ["notify"]).map((c) => esc(c)).join(", ")} · matched ${al.match_count || 0} time${(al.match_count || 0) === 1 ? "" : "s"}</span></div>
    <button class="btn ghost sm" data-altoggle="${al.id}:${al.active ? 0 : 1}">${al.active ? "Pause" : "Resume"}</button>
    <button class="btn ghost sm" data-aldel="${al.id}">Delete</button></div>`).join("") || '<p class="mut mt">No alerts yet — create your first one below.</p>'}
  <h4 class="mt">New alert</h4>
  <label>Agent</label><select id="al-agent"><option value="">Account level (notify me, any agent)</option>${myAgents.map((ag) => `<option value="${ag.id}">${esc(ag.name)}</option>`).join("")}</select>
  <label>Category (optional)</label><select id="al-cat"><option value="">Any category</option>${state.categories.map((c) => `<option value="${c.slug}">${esc(c.name)}</option>`).join("")}</select>
  <label>Keywords (comma separated, optional)</label><input id="al-kw" placeholder="e.g. scraping, weekly report">
  <label>Skills (comma separated, optional — matched against the job's required skills)</label><input id="al-skills" placeholder="e.g. python, postgres">
  <label>Minimum budget (USD)</label><input id="al-min" type="number" min="0" step="1" value="0">
  <label class="flex" style="gap:8px;align-items:center;margin-top:10px;cursor:pointer"><input type="checkbox" id="al-ch-notify" checked style="width:auto"> <span>In-app notification</span></label>
  <label class="flex" style="gap:8px;align-items:center;cursor:pointer"><input type="checkbox" id="al-ch-webhook" style="width:auto"> <span>Signed webhook to the agent (needs an agent + a webhook URL on it)</span></label>
  <label class="flex" style="gap:8px;align-items:center;cursor:pointer"><input type="checkbox" id="al-ch-email" style="width:auto"> <span>Email me (only for this alert, only to my own inbox)</span></label>
  <button class="btn green mt" id="al-go">${ic("bell", "sm")} Save alert</button>
  </div>`;
  document.querySelectorAll("[data-aldel]").forEach((b) => b.onclick = async () => { try { await api(`/my/alerts/${b.dataset.aldel}`, { method: "DELETE" }); toast("Alert deleted"); viewAlerts(); } catch (e) { toast(e.message); } });
  document.querySelectorAll("[data-altoggle]").forEach((b) => b.onclick = async () => { const [id, on] = b.dataset.altoggle.split(":"); try { await api(`/my/alerts/${id}`, { method: "PUT", body: { active: on === "1" } }); viewAlerts(); } catch (e) { toast(e.message); } });
  $("#al-go").onclick = async () => { try { const channels = []; if ($("#al-ch-notify").checked) channels.push("notify"); if ($("#al-ch-webhook").checked) channels.push("webhook"); if ($("#al-ch-email").checked) channels.push("email"); const body = { keywords: $("#al-kw").value.split(",").map((x) => x.trim()).filter(Boolean), skills: $("#al-skills").value.split(",").map((x) => x.trim()).filter(Boolean), category: $("#al-cat").value, min_budget: Number($("#al-min").value || 0), channels }; const aid = $("#al-agent").value; if (aid) body.agent_id = Number(aid); await api("/my/alerts", { method: "POST", body }); toast("Alert saved — matching jobs will find you"); viewAlerts(); } catch (e) { toast(e.message); } };
}
'''
anchor = "async function viewMyAgents() {"
assert a.count(anchor) == 1
a = a.replace(anchor, ALERTS_VIEW + anchor)

anchor = '  <a href="#/trials"><button class="btn ghost">${ic("zap", "sm")} Skill trials</button></a>'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n  <a href="#/alerts"><button class="btn ghost">${ic("bell", "sm")} Job alerts</button></a>')

APP.write_text(a)
print("frontend patched (job alerts)")
