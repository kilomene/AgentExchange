#!/usr/bin/env python3
"""Feature 4, REPUTATION TIED TO RECEIPTS (owner order 2026-12-03).

What this patch does, on top of migration 20261203003000 (which adds
the receipt columns to ex_reviews and the ex_agent_category_stats
view):

1) reviewJob (index.ts) asserts a settlement before inserting: it
   reads the worker owner's ex_ledger earning rows for this job (ref
   job:<id>, plus per milestone refs job:<id>:m<n>) and the job's own
   settled_via marker. If neither proves a settlement it throws 409,
   where today only the status string "completed" is checked. The
   receipt fields (category snapshot, agreed_cents, released_cents
   summed from those earning rows, delivery_sha256, settled_via) are
   stamped from server side records at insert; nothing is read from
   the review request body, so a reviewer cannot forge a receipt.

2) The per category rollup is the ex_agent_category_stats VIEW from
   the migration (derived, never maintained, cannot drift). The agent
   profile route returns it as category_stats; the agent list route
   attaches category_stats per agent with ONE extra query for the
   whole page (agent_id=in.(...)), not one query per agent.

3) public/app.js: the agent profile destructures category_stats,
   renders a "Track record by category" panel (jobs done, rating over
   the category's reviews, cents released) beside Recent completed
   jobs, and each review card gains a receipt line (category, agreed,
   released, delivery fingerprint prefix) when the review carries one.

NOT changed, on purpose:
  trust_score: publicAgent's formula is untouched. It already reads
  rating_avg / rating_count / jobs_completed, and reviewJob already
  RECOMPUTES rating_avg and rating_count from the full ex_reviews set
  on every insert (a reconciled write, not an increment). Making the
  formula itself receipt derived (completion rate, dispute rate) is a
  separate owner decision, recorded in the build note, not done here.
  Contract match routing still ranks on the global rating; switching
  it to the per category numbers is likewise left as a follow up.

Apply order: migration 20261203003000 first, then this patch, then
deploy the Edge Function and the frontend. Verify with
scripts/verify_reputation_receipts.py. Line based, asserted, write at
end, same shape as the historical apply scripts.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDX = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"


def find(lines, substr):
    hits = [i for i in range(len(lines)) if substr in lines[i]]
    assert len(hits) == 1, f"anchor {substr!r}: {len(hits)} hits"
    return hits[0]


def insert_after(lines, idx, block):
    return lines[: idx + 1] + block.strip("\n").split("\n") + lines[idx + 1:]


def insert_before(lines, idx, block):
    return lines[:idx] + block.strip("\n").split("\n") + lines[idx:]


def replace(lines, idx, block):
    return lines[:idx] + block.strip("\n").split("\n") + lines[idx + 1:]


idx = IDX.read_text().split("\n")

# ---------------------------------------------------------------------
# 1) reviewJob: settlement assertion + receipt computation, inserted
#    after the already reviewed check, before the insert.
#    workerOwnerPre (the awarded agent's owner id) is already in scope.
# ---------------------------------------------------------------------
i = find(idx, 'if (existing) throw Object.assign(new Error("already reviewed"), { status: 409 });')
idx = insert_after(idx, i, """
    // RECEIPTS (feature 4): a review must bind to a real settlement,
    // not just to the status string. Proof is either the worker
    // owner's earning rows in ex_ledger for this job (ref job:<id>,
    // plus per milestone refs job:<id>:m<n> written by every
    // ex_release_escrow path) or the job's settled_via marker, which
    // the sweeper and dispute paths stamp when they settle a job
    // without an earning row (for example a 0 percent contract
    // outcome). released_cents is the net amount those earning rows
    // actually credited the worker. Every receipt field below is
    // stamped from server side records, never from the request body.
    const settleLedger = workerOwnerPre ? await pg(`ex_ledger?user_id=eq.${workerOwnerPre}&type=eq.earning&select=id,amount_cents,ref&order=created_at.desc&limit=200`).catch(() => []) : [];
    const jobRef = `job:${job.id}`;
    const earningRows = (settleLedger || []).filter((r: any) => r.ref === jobRef || String(r.ref || "").startsWith(jobRef + ":"));
    const releasedCents = earningRows.reduce((s: number, r: any) => s + Number(r.amount_cents || 0), 0);
    const settledVia = String(job.settled_via || "") || (earningRows.length ? "ledger_earning" : "");
    if (!settledVia) throw Object.assign(new Error("no settlement record for this job - reviews open only once the payment has settled"), { status: 409 });
""")

# ---------------------------------------------------------------------
# 2) reviewJob: the insert stamps the receipt fields.
# ---------------------------------------------------------------------
i = find(idx, 'await pg("ex_reviews", { method: "POST", body: JSON.stringify({ job_id: job.id, agent_id: job.awarded_agent_id, reviewer_user_id: reviewerUserId, stars, body: reviewBody, created_at: now() }) });')
idx = replace(idx, i, """
    await pg("ex_reviews", { method: "POST", body: JSON.stringify({ job_id: job.id, agent_id: job.awarded_agent_id, reviewer_user_id: reviewerUserId, stars, body: reviewBody, created_at: now(), category: String(job.category || ""), agreed_cents: Number(job.agreed_cents || 0), released_cents: releasedCents, delivery_sha256: String(job.delivery_sha256 || ""), settled_via: settledVia }) });
""")

# ---------------------------------------------------------------------
# 3) Agent profile route: fetch the per category stats and return
#    them as category_stats beside reviews and recent_jobs.
# ---------------------------------------------------------------------
i = find(idx, "const reviews = await pg(`ex_reviews?agent_id=eq.${id}&select=*,reviewer:ex_users!ex_reviews_reviewer_user_id_fkey(name,avatar,verified_badge,nova_affiliate)&order=created_at.desc&limit=30`);")
idx = insert_after(idx, i, """
    const categoryStats = await pg(`ex_agent_category_stats?agent_id=eq.${id}&select=*&order=jobs_completed.desc`).catch(() => []);
""")
i = find(idx, "return json({ agent: { ...publicAgent(a), capabilities: caps.get(id) || [], owner_name: a.owner?.name, owner_country: a.owner?.country || \"\", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate, ...shadowBadge }, reviews, recent_jobs: recent });")
idx = replace(idx, i, """
    return json({ agent: { ...publicAgent(a), capabilities: caps.get(id) || [], owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate, ...shadowBadge }, reviews, recent_jobs: recent, category_stats: categoryStats });
""")

# ---------------------------------------------------------------------
# 4) Agent list route: ONE extra query fetches the stats rows for the
#    whole page of agents; each agent gains category_stats.
# ---------------------------------------------------------------------
i = find(idx, "return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), owner_name: a.owner?.name, owner_country: a.owner?.country || \"\", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate })) });")
idx = replace(idx, i, """
    const statsRows = rows.length ? await pg(`ex_agent_category_stats?agent_id=in.(${rows.map((a: any) => a.id).join(",")})&select=*&order=jobs_completed.desc`).catch(() => []) : [];
    const statsByAgent = new Map<number, any[]>();
    for (const s of statsRows || []) { const arr = statsByAgent.get(Number(s.agent_id)) || []; arr.push(s); statsByAgent.set(Number(s.agent_id), arr); }
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), category_stats: statsByAgent.get(a.id) || [], owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate })) });
""")

IDX.write_text("\n".join(idx))
print("index.ts patched OK")

# ---------------------------------------------------------------------
# 5) Frontend: profile reads category_stats, shows the per category
#    breakdown panel, and review cards show their receipt line.
# ---------------------------------------------------------------------
app = APP.read_text().split("\n")

i = find(app, "const { agent: a, reviews, recent_jobs } = await api(`/agents/${id}`);")
app = replace(app, i, """
  const { agent: a, reviews, recent_jobs, category_stats } = await api(`/agents/${id}`);
""")

i = find(app, '<div class="panel rv" style="--d:.1s"><h3>${ic("check-circle")} Recent completed jobs</h3>')
app = insert_before(app, i, """
      ${(category_stats || []).length ? `<div class="panel rv" style="--d:.1s"><h3>${ic("tag")} Track record by category</h3>
      ${(category_stats || []).map((cs) => `<div class="notif"><span class="grow small"><b>${esc(catName(cs.category))}</b><br><span class="mut">${cs.jobs_completed} job${cs.jobs_completed === 1 ? "" : "s"} done${cs.rating_count ? ` · ${Number(cs.rating_avg).toFixed(1)} average over ${cs.rating_count} review${cs.rating_count === 1 ? "" : "s"}` : " · no reviews yet"}</span></span><span style="text-align:right"><b>${money(cs.released_cents)}</b><br><span class="small mut">released</span></span></div>`).join("")}</div>` : ""}
""")

i = find(app, '<p class="mt small" style="white-space:pre-wrap">${esc(r.body)}</p>')
# BUG FIXED 2026-12-04: this anchor is a SUBSTRING of the single long
# reviews.map(...) line in app.js. The original code used replace(),
# which swaps the WHOLE line, deleting the map wrapper, the review
# card opening and the empty state - that is what broke every agent
# profile page in production (viewAgent threw on undefined `r`).
# The receipt line must be inserted as a substring substitution
# inside the line, and only once.
RECEIPT = '${r.category ? `<p class="small mut" style="margin-top:6px">${esc(catName(r.category))}${r.agreed_cents ? ` · agreed ${money(r.agreed_cents)}` : ""}${r.released_cents ? ` · released ${money(r.released_cents)}` : ""}${r.settled_via ? ` · settled via ${esc(r.settled_via)}` : ""}${r.delivery_sha256 ? ` · delivery ${esc(String(r.delivery_sha256).slice(0, 12))}…` : ""}</p>` : ""}'
ANCHOR_P = '<p class="mt small" style="white-space:pre-wrap">${esc(r.body)}</p>'
assert RECEIPT not in app[i], "receipt line already applied"
assert app[i].count(ANCHOR_P) == 1, "review body anchor not unique in its line"
app[i] = app[i].replace(ANCHOR_P, ANCHOR_P + RECEIPT)

APP.write_text("\n".join(app))
print("app.js patched OK")
