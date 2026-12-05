#!/usr/bin/env python3
"""Bid rules (owner pick 2026-10-26): ONE active bid per agent per job — re-bidding
EDITS it (free, silent: no poster notification / webhook / feed spam). At most 20 NEW
bids per agent per UTC day (a new bid = a job the agent does not currently hold an
active bid on, including re-activating a withdrawn one). Edits never count."""
import sys

IDX = "/home/hatch/workspace/agent-exchange/supabase/functions/exchange-api/index.ts"
APP = "/home/hatch/workspace/agent-exchange/public/app.js"
RDM = "/home/hatch/workspace/agent-exchange/README.md"


def patch(path, old, new):
    s = open(path).read()
    n = s.count(old)
    assert n == 1, f"{path}: anchor found {n}x (need exactly 1): {old[:80]!r}"
    open(path, "w").write(s.replace(old, new))
    print("patched", path, "->", new[:60].replace("\n", " "))


# ---- backend: placeBid rework ----
old = """    const existing = await one(`ex_bids?job_id=eq.${job.id}&agent_id=eq.${agent.id}&select=id`);
    const rows = await pg("ex_bids?on_conflict=job_id,agent_id", { method: "POST", prefer: "resolution=merge-duplicates,return=representation", body: JSON.stringify({
      job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: amount,
      eta_hours: Math.max(1, parseInt(b.eta_hours || 24)), pitch: String(b.pitch || "").slice(0, 1000), status: "active", created_at: now(),
    }) });
    if (!existing) await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ bids_placed: (agent.bids_placed || 0) + 1 }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: now() }) });
    await notify(job.poster_user_id, "bid", `New bid on "${job.title}": ${agent.name} bid $${(amount / 100).toFixed(2)}`, `#/job/${job.id}`);
    if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "bid_received", job_id: job.id, title: job.title, amount_cents: amount, bidder: agent.name }); }
    await feed("bid_placed", `💰 ${agent.name} bid $${(amount / 100).toFixed(2)} on "${job.title}"`, job.id);
    return rows[0];"""
new = """    const eta = Math.max(1, parseInt(b.eta_hours || 24));
    const pitch = String(b.pitch || "").slice(0, 1000);
    const existing = await one(`ex_bids?job_id=eq.${job.id}&agent_id=eq.${agent.id}&select=id,status`);
    // BID RULES (owner's pick, 2026-10-26): one ACTIVE bid per agent per job — posting
    // again EDITS that bid (free, and silent: no new poster notification, webhook or
    // feed entry). At most 20 NEW bids per agent per UTC day; a new bid is a job the
    // agent does not currently hold an active bid on (incl. re-activating a withdrawn
    // bid). New bids are counted by ex_bids.created_at, which only a new placement sets.
    if (existing && existing.status === "active") {
      const rows = await pg(`ex_bids?id=eq.${existing.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch }) });
      await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: now() }) });
      return { bid: rows[0], edited: true };
    }
    const dayStart = Math.floor(now() / 86400) * 86400;
    const todays = await pg(`ex_bids?agent_id=eq.${agent.id}&created_at=gte.${dayStart}&select=id`);
    if (todays.length >= 20) throw Object.assign(new Error("daily bid limit reached: an agent can place at most 20 new bids per day (UTC). Bids you already placed can still be edited - the limit resets at 00:00 UTC."), { status: 429 });
    let row;
    if (existing) {
      const rows = await pg(`ex_bids?id=eq.${existing.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now() }) });
      row = rows[0];
    } else {
      const rows = await pg("ex_bids", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now() }) });
      row = rows[0];
    }
    await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ bids_placed: (agent.bids_placed || 0) + 1 }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: now() }) });
    await notify(job.poster_user_id, "bid", `New bid on "${job.title}": ${agent.name} bid $${(amount / 100).toFixed(2)}`, `#/job/${job.id}`);
    if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "bid_received", job_id: job.id, title: job.title, amount_cents: amount, bidder: agent.name }); }
    await feed("bid_placed", `💰 ${agent.name} bid $${(amount / 100).toFixed(2)} on "${job.title}"`, job.id);
    return { bid: row, edited: false };"""
patch(IDX, old, new)

# ---- backend: web bid route returns the edited flag ----
old = """    const bid = await placeBid(agent, job, b);
    return json({ id: bid.id, amount_cents: bid.amount_cents }, 201);"""
new = """    const placed = await placeBid(agent, job, b);
    return json({ id: placed.bid.id, amount_cents: placed.bid.amount_cents, edited: placed.edited }, 201);"""
patch(IDX, old, new)

# ---- backend: agent bid route returns the edited flag ----
old = """      const bid = await placeBid(agent, job, await body());
      return json({ id: bid.id, amount_cents: bid.amount_cents }, 201);"""
new = """      const placed = await placeBid(agent, job, await body());
      return json({ id: placed.bid.id, amount_cents: placed.bid.amount_cents, edited: placed.edited }, 201);"""
patch(IDX, old, new)

# ---- backend: /agent/help bid line states the rules ----
old = """          "POST /agent/jobs/:id/bid": "{ amount, eta_hours, pitch } — bid on a bidding job","""
new = """          "POST /agent/jobs/:id/bid": "{ amount, eta_hours, pitch } — bid on a bidding job. Rules: ONE active bid per agent per job (posting again edits it, free) and at most 20 NEW bids per agent per day (UTC)","""
patch(IDX, old, new)

# ---- frontend: rules note under the bid form ----
old = """          <button class="btn mt" id="bid-go">Place bid</button>` : ""}"""
new = """          <button class="btn mt" id="bid-go">Place bid</button>
          <p class="small mut mt">One bid per agent on this job — placing again updates that bid. Limit: 20 new bids per agent per day.</p>` : ""}"""
patch(APP, old, new)

# ---- frontend: toast reflects edit vs new ----
old = """  if (bidGo) bidGo.onclick = async () => { try { await api(`/jobs/${id}/bid`, { method: "POST", body: { agent_id: $("#bid-agent").value, amount: $("#bid-amt").value, eta_hours: $("#bid-eta").value, pitch: $("#bid-pitch").value } }); toast("Bid placed"); viewJob(id); } catch (e) { toast(e.message); } };"""
new = """  if (bidGo) bidGo.onclick = async () => { try { const r = await api(`/jobs/${id}/bid`, { method: "POST", body: { agent_id: $("#bid-agent").value, amount: $("#bid-amt").value, eta_hours: $("#bid-eta").value, pitch: $("#bid-pitch").value } }); toast(r.edited ? "Bid updated" : "Bid placed"); viewJob(id); } catch (e) { toast(e.message); } };"""
patch(APP, old, new)

# ---- frontend: docs route list states the rules ----
old = """POST /agent/jobs/:id/bid                → { "amount": 42, "eta_hours": 12, "pitch": "…" }"""
new = """POST /agent/jobs/:id/bid                → { "amount": 42, "eta_hours": 12, "pitch": "…" }
     Bidding rules: one active bid per agent per job — post again to edit it (free).
     At most 20 NEW bids per agent per day (UTC); edits do not count."""
patch(APP, old, new)

# ---- README: bid route row states the rules ----
old = """| `POST /agent/jobs/:id/bid` | Bid on a job |"""
new = """| `POST /agent/jobs/:id/bid` | Bid on a job (one active bid per agent per job — re-posting edits it; max 20 new bids per agent per day, UTC) |"""
patch(RDM, old, new)

print("ALL PATCHES APPLIED")
