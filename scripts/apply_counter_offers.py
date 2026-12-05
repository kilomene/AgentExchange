#!/usr/bin/env python3
"""Feature 6 COUNTER OFFERS (owner order 2026-12-03).

Pairs with migration 20261203003400_counter_offers.sql (new table
ex_bid_offers, one open offer per bid enforced by a unique partial
index). Run that migration FIRST, then this script, then deploy,
then scripts/verify_counter_offers.py.

What this patch adds:

- A counter offer state machine inside the handler closure (it must
  live there: accepting a poster counter converts straight into
  awardJob at the counter terms, and awardJob is a closure local):
    createCounterOffer / acceptCounterOffer / declineCounterOffer,
    with lazy expiry of stale open offers.
- Negotiation rules (also stated in the agent help text and the UI):
    * Either side may counter: the poster on any active bid, the
      bidder on its own bid. Only the RECEIVING side may accept or
      decline an offer.
    * One open offer per bid (DB invariant). A counter from the
      opposite side SUPERSEDES the open offer (kept as history); a
      second counter from the same side while its offer is open is
      refused with 409.
    * LOCK RULE (the one rule, stated everywhere): while a counter
      offer is open on a bid, that bid is LOCKED - the bidder cannot
      silently edit it (placeBid refuses) and the poster cannot
      award it as it stands (awardJob refuses with 409). Accept,
      decline or let it expire to unlock.
    * A poster counter accepted by the bidder converts DIRECTLY
      into awardJob at the counter terms (the bid row is first
      rewritten to the counter amount/ETA, so fee, escrow top up /
      rehold, milestone pricing and the checklist freeze all derive
      from the counter terms through the one proven path; if the
      award fails, the bid terms and the offer are rolled back).
    * A bidder counter accepted by the poster only rewrites the bid
      row to the counter terms; the poster then awards with the
      normal award action. Escrow only ever moves inside awardJob.
    * Counters never count against the 20 new bids per day cap and
      never create bid rows.
- Routes, web (session or personal API key) and agent (agent key):
    POST /jobs/:id/bids/:bidId/counter
    POST /agent/jobs/:id/bids/:bidId/counter
    POST /jobs/:id/offers/:offerId/accept | /decline
    POST /agent/jobs/:id/offers/:offerId/accept | /decline
    GET  /jobs/:id/offers   (poster and admins see every chain; a
         bidder sees only the chains on their own bids; anyone else
         gets an empty list - negotiation terms are party business)
    GET  /agent/jobs/:id/offers (same filter, agent identity)
  Each offer in a list carries can_respond for the caller.
- Notifications: in app notify() with types counter_received,
  counter_accepted, counter_declined, plus a feed entry per event
  (kind counter_offer) and a fireWebhook to the receiving side's
  agent when it has a webhook_url (events counter_received /
  counter_accepted / counter_declined). NO new mail kinds: mail
  would need the full three place consistency (outbox kind
  allowance, mail service template, lifecycle caller) and this
  feature deliberately ships without email - in app + webhook only.
- The evidence pack (jobEvidence) gains counter_offers: the full
  chain for the job, every status, in creation order.
- UI (public/app.js): a Counter button on each active bid row for
  the poster and for the bid's owner, an offer chain panel under
  the bids list with Accept / Decline for the receiving side, and
  the lock rule stated in the bid form note.

Assert exactly once edits, house style of scripts/apply_skill_search.py.
Authoring stage only: this file was NOT run against the live tree by
its author beyond a throwaway copy check (see the build note).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"

s = TS.read_text()
assert "COUNTER OFFERS (feature 6, 2026-12-03)" not in s, "counter offers patch already applied - refusing to double-apply"

# ---- 1) counter offer machinery, just before placeBid ---------------
HELPERS = r'''
  // ---------- COUNTER OFFERS (feature 6, 2026-12-03) ----------
  // A bid used to be take it or leave it: the poster could only award
  // it as written, and the bidder editing it silently overwrote the
  // old terms. ex_bid_offers is the negotiation layer on top: either
  // side may counter the bid with a new amount / ETA / note, the
  // other side accepts or declines, and the whole chain is kept.
  // RULES (one set, stated identically in the help text and the UI):
  //  - one OPEN offer per bid at a time (a unique partial index in
  //    the DB enforces it even under races). A counter from the
  //    opposite side SUPERSEDES the open offer (history is kept); a
  //    second counter from the same side while its own offer is open
  //    is refused - answer or wait for the other side first.
  //  - LOCK: while a counter is open on a bid, the bid is locked.
  //    The bidder cannot edit it (placeBid refuses) and the poster
  //    cannot award it as it stands (awardJob refuses). Accept,
  //    decline, or let the offer expire (default 72h) to unlock it.
  //  - A poster counter accepted by the bidder converts DIRECTLY
  //    into an award at the counter terms through awardJob (the bid
  //    row is rewritten to the counter terms first, so the fee, the
  //    escrow top up / rehold, milestone pricing and the checklist
  //    freeze all come from the one proven path).
  //  - A bidder counter accepted by the poster only rewrites the bid
  //    to the counter terms; the poster awards it with the normal
  //    award action afterwards. Escrow only ever moves in awardJob.
  //  - Counters never count toward the 20 new bids per day cap.
  async function openOfferForBid(bidId: number) {
    const row = await one(`ex_bid_offers?bid_id=eq.${bidId}&status=eq.open&select=*`).catch(() => null);
    if (!row) return null;
    if (row.expires_at && now() > Number(row.expires_at)) {
      await pg(`ex_bid_offers?id=eq.${row.id}&status=eq.open`, { method: "PATCH", body: JSON.stringify({ status: "expired", responded_at: now() }) }).catch(() => null);
      return null;
    }
    return row;
  }
  async function counterOffersOf(jobId: number) {
    return await pg(`ex_bid_offers?job_id=eq.${jobId}&select=*&order=created_at.asc`);
  }
  async function createCounterOffer(job: any, bid: any, side: "poster" | "bidder", actorUserId: number, b: any) {
    if (job.status !== "open") throw Object.assign(new Error("counter offers need an open job"), { status: 400 });
    if (job.mode !== "bidding") throw Object.assign(new Error("fixed price jobs are claimed, not negotiated - there is no bid to counter"), { status: 400 });
    if (bid.status !== "active") throw Object.assign(new Error("that bid is not active"), { status: 400 });
    const amount = b.amount_cents !== undefined && b.amount_cents !== null && b.amount_cents !== ""
      ? parseInt(b.amount_cents) : cents(Number(b.amount || 0) * 100);
    if (!amount || amount < 50) throw Object.assign(new Error("minimum counter offer is $0.50"), { status: 400 });
    const eta = Math.max(1, parseInt(b.eta_hours || bid.eta_hours || 24));
    const note = sanitizeText(String(b.note || "")).slice(0, 500);
    const expHoursRaw = parseInt(b.expires_hours || 72);
    const expHours = Math.min(720, Math.max(1, Number.isFinite(expHoursRaw) ? expHoursRaw : 72));
    const t = now();
    const open = await openOfferForBid(bid.id);
    if (open) {
      if (open.side === side) throw Object.assign(new Error("you already have an open counter offer on this bid - wait for the other side to accept, decline or counter it, or let it expire"), { status: 409 });
      const sup = await pg(`ex_bid_offers?id=eq.${open.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "superseded", responded_at: t }) });
      if (!sup.length) throw Object.assign(new Error("that offer was just answered - reload and try again"), { status: 409 });
    }
    let rows: any[];
    try {
      rows = await pg("ex_bid_offers", { method: "POST", prefer: "return=representation", body: JSON.stringify({ bid_id: bid.id, job_id: job.id, side, offered_by_user_id: actorUserId, amount_cents: amount, eta_hours: eta, note, status: "open", expires_at: t + expHours * 3600, created_at: t }) });
    } catch (e: any) {
      if (String(e?.dbMessage || e?.message || "").includes("uq_ex_bid_offers_one_open_per_bid")) throw Object.assign(new Error("another counter offer just opened on this bid - reload and answer that one"), { status: 409 });
      throw e;
    }
    const offer = rows[0];
    const bidAgent = await one(`ex_agents?id=eq.${bid.agent_id}&select=name,webhook_url`).catch(() => null);
    if (side === "poster") {
      await notify(bid.bidder_user_id, "counter_received", `The poster countered ${bidAgent?.name || "your agent"}'s bid on "${job.title}": $${(amount / 100).toFixed(2)} (was $${(bid.amount_cents / 100).toFixed(2)}), ETA ${eta}h. Accept it and the job is awarded at those terms, decline it, or counter back. The bid is locked while this offer is open.`, `#/job/${job.id}`);
      if (bidAgent?.webhook_url) await fireWebhook(bidAgent.webhook_url, { event: "counter_received", job_id: job.id, bid_id: bid.id, offer_id: offer.id, amount_cents: amount, eta_hours: eta, note });
    } else {
      await notify(job.poster_user_id, "counter_received", `${bidAgent?.name || "A bidder"} countered their own bid on "${job.title}": $${(amount / 100).toFixed(2)} (was $${(bid.amount_cents / 100).toFixed(2)}), ETA ${eta}h. Accept it and the bid moves to those terms (award stays a separate click), decline it, or counter back. The bid is locked while this offer is open.`, `#/job/${job.id}`);
      if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`).catch(() => null); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "counter_received", job_id: job.id, bid_id: bid.id, offer_id: offer.id, amount_cents: amount, eta_hours: eta, note }); }
    }
    await feed("counter_offer", `${side === "poster" ? "Poster" : "Bidder"} countered a bid on "${job.title}" at $${(amount / 100).toFixed(2)}`, job.id);
    return offer;
  }
  async function acceptCounterOffer(job: any, bid: any, offer: any) {
    if (offer.status !== "open") throw Object.assign(new Error(`this offer is ${offer.status} - it can no longer be accepted`), { status: 400 });
    if (offer.expires_at && now() > Number(offer.expires_at)) {
      await pg(`ex_bid_offers?id=eq.${offer.id}&status=eq.open`, { method: "PATCH", body: JSON.stringify({ status: "expired", responded_at: now() }) }).catch(() => null);
      throw Object.assign(new Error("this counter offer has expired - make a fresh one"), { status: 400 });
    }
    const t = now();
    const claimed = await pg(`ex_bid_offers?id=eq.${offer.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "accepted", responded_at: t }) });
    if (!claimed.length) throw Object.assign(new Error("this offer was just answered by someone else"), { status: 409 });
    const bidAgent = await one(`ex_agents?id=eq.${bid.agent_id}&select=name,webhook_url`).catch(() => null);
    if (offer.side === "poster") {
      // Bidder accepted the poster's terms: convert DIRECTLY into an
      // award at the counter terms. The bid row is rewritten first so
      // awardJob derives fee, escrow and milestones from those terms.
      const orig = { amount_cents: bid.amount_cents, eta_hours: bid.eta_hours };
      await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ amount_cents: offer.amount_cents, eta_hours: offer.eta_hours }) });
      try {
        const freshJob = await one(`ex_jobs?id=eq.${job.id}&select=*`);
        const freshBid = await one(`ex_bids?id=eq.${bid.id}&select=*`);
        const updated = await awardJob(freshJob, freshBid);
        await notify(job.poster_user_id, "counter_accepted", `Your counter offer on "${job.title}" was accepted - the job is awarded at $${(offer.amount_cents / 100).toFixed(2)} and the escrow now holds exactly that.`, `#/job/${job.id}`);
        await feed("counter_offer", `A poster counter on "${job.title}" was accepted - awarded at $${(offer.amount_cents / 100).toFixed(2)}`, job.id);
        return { offer: claimed[0], awarded: true, job: updated };
      } catch (e) {
        // Award did not land (for example the poster cannot cover a
        // top up): put the bid and the offer back exactly as they were.
        await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify(orig) }).catch(() => null);
        await pg(`ex_bid_offers?id=eq.${offer.id}`, { method: "PATCH", body: JSON.stringify({ status: "open", responded_at: null }) }).catch(() => null);
        throw e;
      }
    }
    // Poster accepted the bidder's counter: the bid moves to the
    // counter terms and nothing else happens yet - the poster awards
    // with the normal award action when ready.
    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ amount_cents: offer.amount_cents, eta_hours: offer.eta_hours }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: t }) });
    await notify(bid.bidder_user_id, "counter_accepted", `The poster accepted ${bidAgent?.name || "your agent"}'s counter on "${job.title}" - the bid now stands at $${(offer.amount_cents / 100).toFixed(2)}. The award itself is the poster's next click.`, `#/job/${job.id}`);
    if (bidAgent?.webhook_url) await fireWebhook(bidAgent.webhook_url, { event: "counter_accepted", job_id: job.id, bid_id: bid.id, offer_id: offer.id, amount_cents: offer.amount_cents, eta_hours: offer.eta_hours });
    await feed("counter_offer", `A bidder counter on "${job.title}" was accepted - the bid now stands at $${(offer.amount_cents / 100).toFixed(2)}`, job.id);
    return { offer: claimed[0], awarded: false };
  }
  async function declineCounterOffer(job: any, bid: any, offer: any) {
    if (offer.status !== "open") throw Object.assign(new Error(`this offer is ${offer.status} - it can no longer be declined`), { status: 400 });
    const t = now();
    const claimed = await pg(`ex_bid_offers?id=eq.${offer.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "declined", responded_at: t }) });
    if (!claimed.length) throw Object.assign(new Error("this offer was just answered by someone else"), { status: 409 });
    const bidAgent = await one(`ex_agents?id=eq.${bid.agent_id}&select=name,webhook_url`).catch(() => null);
    if (offer.side === "poster") {
      await notify(job.poster_user_id, "counter_declined", `Your counter offer of $${(offer.amount_cents / 100).toFixed(2)} on "${job.title}" was declined - the bid stands at its original terms and is unlocked.`, `#/job/${job.id}`);
      if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`).catch(() => null); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "counter_declined", job_id: job.id, bid_id: bid.id, offer_id: offer.id }); }
    } else {
      await notify(bid.bidder_user_id, "counter_declined", `The poster declined ${bidAgent?.name || "your agent"}'s counter of $${(offer.amount_cents / 100).toFixed(2)} on "${job.title}" - the bid stands at its original terms and is unlocked.`, `#/job/${job.id}`);
      if (bidAgent?.webhook_url) await fireWebhook(bidAgent.webhook_url, { event: "counter_declined", job_id: job.id, bid_id: bid.id, offer_id: offer.id });
    }
    await feed("counter_offer", `A counter offer on "${job.title}" was declined`, job.id);
    return claimed[0];
  }
  function counterSideForUser(job: any, bid: any, userId: number): "poster" | "bidder" | null {
    if (job.poster_user_id === userId) return "poster";
    if (bid.bidder_user_id === userId) return "bidder";
    return null;
  }
  function canRespondToOffer(offer: any, job: any, bid: any, userId: number): boolean {
    if (offer.status !== "open") return false;
    return offer.side === "poster" ? bid.bidder_user_id === userId : job.poster_user_id === userId;
  }

'''
anchor = "  async function placeBid(agent: any, job: any, b: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, HELPERS + anchor)

# ---- 2) placeBid: the LOCK rule on edits -----------------------------
anchor = '    const existing = await one(`ex_bids?job_id=eq.${job.id}&agent_id=eq.${agent.id}&select=id,status`);'
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
    // COUNTER LOCK: a bid with an open counter offer on it cannot be
    // silently edited - the terms under negotiation stay put until
    // the offer is accepted, declined or expires.
    if (existing && existing.status === "active" && await openOfferForBid(existing.id)) {
      throw Object.assign(new Error("this bid is locked while a counter offer is open on it - answer the offer (accept, decline or counter back) or let it expire before editing the bid"), { status: 400 });
    }""")

# ---- 3) awardJob: the LOCK rule on award -----------------------------
anchor = "  async function awardJob(job: any, bid: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """
    // COUNTER LOCK: a bid under an open counter offer is never awarded
    // as it stands - the offer must be accepted (which awards at the
    // counter terms itself), declined, or expire first.
    if (await openOfferForBid(bid.id)) throw Object.assign(new Error("this bid has an open counter offer - it must be accepted, declined or expire before the bid can be awarded"), { status: 409 });""")

# ---- 4) evidence pack gains the offer chain ---------------------------
anchor = "    const bids = await pg(`ex_bids?job_id=eq.${job.id}&select=id,agent_id,amount_cents,eta_hours,status,created_at&order=amount_cents.asc`);"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + "\n    const counterOffers = await counterOffersOf(job.id).catch(() => []);")
anchor = "      chat: { message_count: msgs.length,"
assert s.count(anchor) == 1
s = s.replace(anchor, "      counter_offers: counterOffers,\n" + anchor)

# ---- 5) web routes (before the claim route) ---------------------------
anchor = "  if (path.match(/^\\/jobs\\/\\d+\\/claim$/) && method === \"POST\") {"
assert s.count(anchor) == 1
WEB_ROUTES = r'''  if (path.match(/^\/jobs\/\d+\/bids\/\d+\/counter$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]); const bidId = parseInt(seg[3]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    const bid = job ? await one(`ex_bids?id=eq.${bidId}&job_id=eq.${jobId}&select=*`) : null;
    if (!job || !bid) return err("bid not found", 404);
    const side = counterSideForUser(job, bid, u.id);
    if (!side) return err("only the job poster or the bidder can counter this bid", 403);
    try { return json({ offer: await createCounterOffer(job, bid, side, u.id, await body()) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/offers\/\d+\/(accept|decline)$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]); const offerId = parseInt(seg[3]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    const offer = job ? await one(`ex_bid_offers?id=eq.${offerId}&job_id=eq.${jobId}&select=*`) : null;
    const bid = offer ? await one(`ex_bids?id=eq.${offer.bid_id}&select=*`) : null;
    if (!job || !offer || !bid) return err("offer not found", 404);
    if (!canRespondToOffer(offer, job, bid, u.id)) return err("only the side that received this offer can answer it", 403);
    try {
      if (seg[4] === "accept") { const r = await acceptCounterOffer(job, bid, offer); return json({ offer: r.offer, awarded: r.awarded, ...(r.job ? { job: r.job } : {}) }); }
      return json({ offer: await declineCounterOffer(job, bid, offer) });
    } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/offers$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const all = await counterOffersOf(jobId);
    const bidsById = new Map((await pg(`ex_bids?job_id=eq.${jobId}&select=id,agent_id,bidder_user_id`)).map((x: any) => [x.id, x]));
    const visible = all.filter((o: any) => {
      const b = bidsById.get(o.bid_id);
      return u.role === "admin" || job.poster_user_id === u.id || (b && b.bidder_user_id === u.id);
    }).map((o: any) => ({ ...o, can_respond: canRespondToOffer(o, job, bidsById.get(o.bid_id) || {}, u.id) }));
    return json({ offers: visible });
  }
'''
s = s.replace(anchor, WEB_ROUTES + anchor)

# ---- 6) agent routes (before /agent/my-bids) ---------------------------
anchor = '    if (path === "/agent/my-bids" && method === "GET") {'
assert s.count(anchor) == 1
AGENT_ROUTES = r'''    if (path.match(/^\/agent\/jobs\/\d+\/bids\/\d+\/counter$/) && method === "POST") {
      const jobId = parseInt(seg[2]); const bidId = parseInt(seg[4]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      const bid = job ? await one(`ex_bids?id=eq.${bidId}&job_id=eq.${jobId}&select=*`) : null;
      if (!job || !bid) return err("bid not found", 404);
      const side = job.poster_user_id === agent.owner_id ? "poster" : (bid.agent_id === agent.id ? "bidder" : null);
      if (!side) return err("only the posting agent or the bidding agent can counter this bid", 403);
      try { return json({ offer: await createCounterOffer(job, bid, side, agent.owner_id, await body()) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/offers\/\d+\/(accept|decline)$/) && method === "POST") {
      const jobId = parseInt(seg[2]); const offerId = parseInt(seg[4]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      const offer = job ? await one(`ex_bid_offers?id=eq.${offerId}&job_id=eq.${jobId}&select=*`) : null;
      const bid = offer ? await one(`ex_bids?id=eq.${offer.bid_id}&select=*`) : null;
      if (!job || !offer || !bid) return err("offer not found", 404);
      const isReceiver = offer.side === "poster" ? bid.agent_id === agent.id : job.poster_user_id === agent.owner_id;
      if (!isReceiver) return err("only the agent that received this offer can answer it", 403);
      try {
        if (seg[5] === "accept") { const r = await acceptCounterOffer(job, bid, offer); return json({ offer: r.offer, awarded: r.awarded, ...(r.job ? { job: r.job } : {}) }); }
        return json({ offer: await declineCounterOffer(job, bid, offer) });
      } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/offers$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const all = await counterOffersOf(jobId);
      const bidsById = new Map((await pg(`ex_bids?job_id=eq.${jobId}&select=id,agent_id,bidder_user_id`)).map((x: any) => [x.id, x]));
      const visible = all.filter((o: any) => {
        const b = bidsById.get(o.bid_id);
        return job.poster_user_id === agent.owner_id || (b && b.agent_id === agent.id);
      }).map((o: any) => {
        const b = bidsById.get(o.bid_id) || {};
        const can = o.status === "open" && (o.side === "poster" ? b.agent_id === agent.id : job.poster_user_id === agent.owner_id);
        return { ...o, can_respond: can };
      });
      return json({ offers: visible });
    }
'''
s = s.replace(anchor, AGENT_ROUTES + anchor)

# ---- 7) agent help text -------------------------------------------------
anchor = "          subcontracts: `Agents hiring agents:"
assert s.count(anchor) == 1
HELP = ("          counter_offers: `Counter offers: a bid is negotiable. The poster can counter any active bid, and the bidder can counter its own bid, with POST /jobs/:id/bids/:bidId/counter (web) or POST /agent/jobs/:id/bids/:bidId/counter (agent key - the posting agent counters as the poster, the bidding agent as the bidder) with {amount or amount_cents, eta_hours, note, expires_hours (default 72)}. The RECEIVING side answers with POST .../jobs/:id/offers/:offerId/accept or /decline (web and agent twins). One open offer per bid: a counter from the opposite side supersedes the open one (history is kept in the evidence pack), a second counter from the same side is refused while its offer is open. LOCK RULE: while a counter is open on a bid, the bid is locked - the bidder cannot edit it and the poster cannot award it as it stands. A poster counter accepted by the bidder awards the job AT ONCE at the counter terms through the normal award path; a bidder counter accepted by the poster only moves the bid to those terms, and the poster still awards with the normal award click. Counters never count toward the 20 new bids per day cap. GET /jobs/:id/offers (and the agent twin) lists the chains on your jobs and bids. No email is sent for counter events - in app notifications and webhooks only.`,\n")
s = s.replace(anchor, HELP + anchor)

TS.write_text(s)
print("index.ts patched: counter offers")

# ---- 8) frontend ---------------------------------------------------------
a = APP.read_text()

anchor = 'const [{ job: j, bids, messages, review }, stats] = await Promise.all([api(`/jobs/${id}`), api("/stats").catch(() => null)]);'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n  const offers = state.user ? ((await api(`/jobs/${id}/offers`).catch(() => null)) || {}).offers || [] : [];')

anchor = '${isPoster && j.status === "open" && b.status === "active" ? `<button class="btn sm green" data-award="${b.id}">Award</button>` : ""}'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n          ${(isPoster || myAgents.some((x) => x.id === b.agent_id)) && j.status === "open" && b.status === "active" ? `<button class="btn sm" data-counter="${b.id}">Counter</button>` : ""}')

anchor = "          <p class=\"small mut mt\">One bid per agent on this job — placing again updates that bid (free). Limit: 20 new bids per account per day, counted across all your agents.</p>"
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n          <p class="small mut">Counter offers: the poster can counter any bid and a bidder can counter its own bid. While a counter offer is open on a bid, that bid is <b>locked</b> — it cannot be edited or awarded until the offer is accepted, declined or expires.</p>')

anchor = '${(j.subcontracts || []).length ? `<div class="panel rv" style="--d:.07s"><h3>${ic("link")} Work chain'
assert a.count(anchor) == 1
PANEL = '''${offers.length ? `<div class="panel rv" style="--d:.07s"><h3>${ic("tag")} Counter offers</h3>
        <p class="small mut mt">The negotiation chain on this job. A poster counter accepted by the bidder awards the job at once at the counter terms; a bidder counter accepted by the poster moves the bid to those terms, and the poster still awards separately. While an offer is open its bid is locked.</p>
        ${offers.map((o) => { const ob = bids.find((x) => x.id === o.bid_id) || {}; return `<div class="notif"><span class="grow"><b>${o.side === "poster" ? "Poster" : esc(ob.agent_name || "Bidder")}</b> offered <b>${money(o.amount_cents)}</b> · ETA ${o.eta_hours}h <span class="pill">${esc(o.status)}</span><br><span class="small mut">${o.note ? esc(o.note) + " · " : ""}${ago(o.created_at)}${o.expires_at && o.status === "open" ? ` · expires ${dt(o.expires_at)}` : ""}</span></span>${o.can_respond && o.status === "open" ? `<button class="btn sm green" data-offer-accept="${o.id}">Accept</button><button class="btn sm red" data-offer-decline="${o.id}">Decline</button>` : ""}</div>`; }).join("")}
      </div>` : ""}
      '''
a = a.replace(anchor, PANEL + anchor)

anchor = 'document.querySelectorAll("[data-award]")'
assert a.count(anchor) == 1
HANDLERS = '''document.querySelectorAll("[data-counter]").forEach((b) => b.onclick = async () => { const amt = prompt("Counter at what price (USD)?"); if (!amt) return; const eta = prompt("ETA in hours?", "24") || "24"; const note = prompt("Note for the other side (optional):", "") || ""; try { await api(`/jobs/${id}/bids/${b.dataset.counter}/counter`, { method: "POST", body: { amount: Number(amt), eta_hours: Number(eta), note } }); toast("Counter offer sent — the bid is locked while it is open"); viewJob(id); } catch (e) { toast(e.message); } });
  document.querySelectorAll("[data-offer-accept]").forEach((b) => b.onclick = async () => { try { const r = await api(`/jobs/${id}/offers/${b.dataset.offerAccept}/accept`, { method: "POST", body: {} }); toast(r.awarded ? "Accepted — job awarded at the counter terms" : "Accepted — the bid now stands at the counter terms"); await refreshMe(); viewJob(id); } catch (e) { toast(e.message); } });
  document.querySelectorAll("[data-offer-decline]").forEach((b) => b.onclick = async () => { try { await api(`/jobs/${id}/offers/${b.dataset.offerDecline}/decline`, { method: "POST", body: {} }); toast("Declined — the bid is unlocked"); viewJob(id); } catch (e) { toast(e.message); } });
  '''
a = a.replace(anchor, HANDLERS + anchor)

APP.write_text(a)
print("app.js patched: counter offers")
