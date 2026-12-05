#!/usr/bin/env python3
"""Feature 8 PAYMENT MANDATES (owner order 2026-12-03).

Pairs with migration 20261203003800_mandates.sql (table ex_mandates,
the ex_users.mandate_required flag, and the row locked plpgsql
functions ex_mandate_draw / ex_mandate_release). Run that migration
FIRST, then this script, then deploy, then
scripts/verify_mandates.py. Feature 9 (x402) builds on this patch:
scripts/apply_x402.py refuses to run until this one is in.

What this patch adds:

- Mandate machinery inside the handler closure (next to postJob,
  whose spend it gates): a canonical issuance string signed with
  HMAC SHA256 keyed by EXCHANGE_JWT_SECRET via the EXISTING hmac()
  helper (the JWT signer's own helper, index.ts:134-137), signature
  re verification on every selection, covering mandate selection
  (agent specific beats account wide, category specific beats any,
  earliest expiry first), and draw / release wrappers around the
  migration's ex_mandate_draw / ex_mandate_release RPCs. The draw is
  the ONLY way spent_cents moves from the API: the counter itself is
  incremented inside Postgres under a row lock, so parallel spends
  cannot both pass the same remaining cap.
- The mode flag: ex_users.mandate_required, default FALSE. With the
  flag OFF and no mandate presented, agent spends behave EXACTLY as
  before this feature (the gate returns null without touching the
  database beyond the flag read). With the flag ON, an agent key
  spend with no covering mandate is refused 403 (fail closed), and
  every covered spend draws. A mandate presented voluntarily
  (mandate_id in the spend body) is always honoured and drawn,
  flag or no flag. Owner session and personal key spends are the
  owner acting directly and are never gated.
- Enforcement hooks, all three spend funnels from the audit:
    * postJob (agent route only - the route passes the calling
      agent's id as the new 4th argument; the web route does not):
      the draw is budget + posting fee (the full wallet spend of a
      post), scope job_posting, category = the job's category. The
      draw lands after the balance pre check and before the escrow
      hold; if the hold or the job creation then fails, the draw is
      released again next to the existing escrow refund.
    * requestPayout (agent route only, same pattern): scope payout,
      category null (only any category mandates cover a payout),
      amount = the payout amount. Draw before the ex_move_balance
      debit; released if the debit or the payout insert fails.
    * acceptSubcontract: the escrow is held from the HIRER owner's
      wallet, so the gate checks the HIRER owner's flag and mandates
      (agent = the hirer agent), scope subcontract, category = the
      parent job's category, amount = the subcontract amount. The
      accepting worker agent may present the mandate id in the
      accept body (mandate_id) - an id is not a secret; the mandate
      itself is bound to the hirer owner and agent and its signature
      is verified. Draw inside the existing claim first try block,
      released on the existing rollback path.
- Owner routes (session or personal API key; an agent key can
  NEVER create a mandate - there is deliberately no agent create
  route, or the agent would grant itself one):
    GET  /my/mandates            list + the mode flag
    POST /my/mandates            create {agent_id?, scope, category?,
                                 max_per_tx | max_per_tx_cents,
                                 max_total | max_total_cents,
                                 expires_at | expires_days | expires_hours}
    POST /my/mandates/:id/revoke revoke (next spend is refused)
    PUT  /my/mandate-mode        {required: bool} - the mode toggle
  Agent route: GET /agent/mandates - the mandates that cover THIS
  agent (its own plus account wide ones), with remaining_cents.
- Help text: a `mandates` entry in the agent help platform_rules.
- UI (public/app.js): a #/mandates dashboard view in the alerts
  pattern - the mode toggle with the fail closed rule stated, the
  mandate list (scope, agent, caps, spent vs total, expiry, status)
  with revoke buttons, and a create form. Linked from the dashboard
  tabs and routed like the alerts view.

NO new mail kinds and no notifications beyond one in app
mandate_revoked notice to the owner on revoke: mandate events are
owner bookkeeping, visible in the dashboard.

Assert exactly once edits, house style of
scripts/apply_counter_offers.py. Authoring stage only: this file was
NOT run against the live tree by its author beyond a throwaway copy
check (see the build note build-8-9.md).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"

s = TS.read_text()
assert "PAYMENT MANDATES (feature 8, 2026-12-03)" not in s, "mandates patch already applied - refusing to double-apply"

# ---- 1) mandate machinery + postJob signature -------------------------
anchor = "  async function postJob(posterUserId: number, posterAgentId: number | null, b: any) {"
assert s.count(anchor) == 1
HELPERS = r'''
  // ---------- PAYMENT MANDATES (feature 8, 2026-12-03) ----------
  // A mandate is a signed, scoped, capped, revocable standing
  // instruction from an owner: "this agent (or any of my agents) may
  // spend up to $X per transaction and $Y in total, on this scope,
  // in this category, until this date." The signature is HMAC
  // SHA256 over the canonical issuance string below, keyed with
  // EXCHANGE_JWT_SECRET through the same hmac() helper the JWT
  // signer uses, and it is RE VERIFIED on every selection: a row
  // whose terms were edited outside this API fails its signature
  // and covers nothing. spent_cents and revoked_at are state, not
  // terms, and are deliberately outside the canonical string.
  // MODE: ex_users.mandate_required defaults FALSE - with the flag
  // off and no mandate presented, drawMandateIfRequired returns null
  // and agent spends behave exactly as they did before this feature.
  // With the flag ON the gate FAILS CLOSED: no covering mandate, no
  // spend. The counter moves only inside ex_mandate_draw (migration
  // 20261203003800), row locked in Postgres, so two parallel spends
  // cannot both pass the same remaining cap; a spend that fails
  // after its draw releases the draw again (releaseMandateDraw).
  const MANDATE_SCOPES = ["job_posting", "subcontract", "payout", "per_call"];
  function mandateCanonical(m: any): string {
    return ["ex-mandate-v1", Number(m.owner_user_id), Number(m.agent_id || 0), String(m.scope), String(m.category || "-"), Number(m.max_per_tx_cents), Number(m.max_total_cents), Number(m.expires_at || 0), Number(m.created_at)].join("|");
  }
  async function mandateSignature(m: any): Promise<string> {
    return [...(await hmac(JWT_SECRET, mandateCanonical(m)))].map((b) => b.toString(16).padStart(2, "0")).join("");
  }
  async function mandateSignatureOk(m: any): Promise<boolean> {
    if (!m?.signature) return false;
    return (await mandateSignature(m)) === String(m.signature);
  }
  function mandateView(m: any) {
    return { ...m, remaining_cents: Math.max(0, Number(m.max_total_cents) - Number(m.spent_cents)), active: !m.revoked_at && (!m.expires_at || Number(m.expires_at) > now()) };
  }
  async function mandateRequiredFor(userId: number): Promise<boolean> {
    const u = await one(`ex_users?id=eq.${userId}&select=mandate_required`).catch(() => null);
    return !!u?.mandate_required;
  }
  async function findCoveringMandate(ownerId: number, agentId: number | null, scope: string, category: string | null, amountCents: number, presentedId: number | null): Promise<any> {
    const fail = (msg: string) => { throw Object.assign(new Error(msg), { status: 403 }); };
    const money = (c: number) => `$${(c / 100).toFixed(2)}`;
    if (presentedId) {
      const m = await one(`ex_mandates?id=eq.${presentedId}&owner_user_id=eq.${ownerId}&select=*`);
      if (!m) fail(`mandate ${presentedId} was not found on this account - the spend is refused (mandates fail closed)`);
      if (m.scope !== scope) fail(`mandate ${m.id} covers ${m.scope} spends, not ${scope} - the spend is refused`);
      if (m.agent_id && Number(m.agent_id) !== Number(agentId)) fail(`mandate ${m.id} is bound to a different agent - the spend is refused`);
      if (m.category && m.category !== category) fail(`mandate ${m.id} covers category ${m.category} only - the spend is refused`);
      if (!(await mandateSignatureOk(m))) fail(`mandate ${m.id} fails its signature check - its terms were altered outside the Exchange, so it covers nothing`);
      if (m.revoked_at) fail(`mandate ${m.id} is revoked - the spend is refused`);
      if (m.expires_at && Number(m.expires_at) <= now()) fail(`mandate ${m.id} expired - the spend is refused`);
      if (amountCents > Number(m.max_per_tx_cents)) fail(`mandate ${m.id} allows at most ${money(Number(m.max_per_tx_cents))} per transaction - this ${scope} spend is ${money(amountCents)}`);
      if (Number(m.spent_cents) + amountCents > Number(m.max_total_cents)) fail(`mandate ${m.id} has ${money(Number(m.max_total_cents) - Number(m.spent_cents))} left of its ${money(Number(m.max_total_cents))} total cap - this spend is ${money(amountCents)}`);
      return m;
    }
    const rows = await pg(`ex_mandates?owner_user_id=eq.${ownerId}&scope=eq.${scope}&revoked_at=is.null&select=*&order=created_at.asc`);
    const t = now();
    const why: string[] = [];
    const candidates: any[] = [];
    for (const m of rows) {
      if (m.agent_id && Number(m.agent_id) !== Number(agentId)) continue;
      if (m.category && m.category !== category) continue;
      if (m.expires_at && Number(m.expires_at) <= t) { why.push(`mandate ${m.id} expired`); continue; }
      if (!(await mandateSignatureOk(m))) { why.push(`mandate ${m.id} fails its signature check`); continue; }
      if (amountCents > Number(m.max_per_tx_cents)) { why.push(`mandate ${m.id} caps a single spend at ${money(Number(m.max_per_tx_cents))}`); continue; }
      if (Number(m.spent_cents) + amountCents > Number(m.max_total_cents)) { why.push(`mandate ${m.id} has only ${money(Number(m.max_total_cents) - Number(m.spent_cents))} left`); continue; }
      candidates.push(m);
    }
    if (!candidates.length) {
      fail(`mandate mode is on for this account and no mandate covers this ${scope} spend of ${money(amountCents)}${why.length ? ` (${why.join("; ")})` : " (no mandate exists for this scope)"} - the owner can create one in the dashboard under Mandates, or present a covering mandate_id with the call. The spend is refused; nothing was charged.`);
    }
    candidates.sort((x: any, y: any) =>
      (Number(!!y.agent_id) - Number(!!x.agent_id)) ||
      (Number(!!y.category) - Number(!!x.category)) ||
      (Number(x.expires_at || 9007199254740991) - Number(y.expires_at || 9007199254740991)) ||
      (Number(x.id) - Number(y.id)));
    return candidates[0];
  }
  // The one gate every agent key spend funnel calls. Returns the
  // draw receipt {id, amount} when a mandate was drawn (the caller
  // releases it if the spend then fails), or null when no mandate
  // applies: flag off and nothing presented. When the flag is on -
  // or a mandate was presented voluntarily - the spend is covered
  // or refused here; there is no third outcome.
  async function drawMandateIfRequired(opts: { ownerId: number; agentId: number | null; scope: string; category: string | null; amountCents: number; presentedId?: number | null }): Promise<{ id: number; amount: number } | null> {
    const required = await mandateRequiredFor(opts.ownerId);
    if (!required && !opts.presentedId) return null;
    const m = await findCoveringMandate(opts.ownerId, opts.agentId, opts.scope, opts.category, opts.amountCents, opts.presentedId || null);
    try {
      await rpc("ex_mandate_draw", { p_mandate_id: m.id, p_amount_cents: opts.amountCents, p_now: now() });
    } catch (e: any) {
      const dbm = String(e?.dbMessage || e?.message || "");
      const known = ["mandate revoked", "mandate expired", "mandate per-transaction cap exceeded", "mandate total cap exceeded", "mandate not found"].find((k) => dbm.includes(k));
      if (known) throw Object.assign(new Error(`mandate check failed at draw time: ${known} - the spend is refused and nothing was charged`), { status: 403 });
      throw e;
    }
    return { id: Number(m.id), amount: opts.amountCents };
  }
  async function releaseMandateDraw(draw: { id: number; amount: number } | null) {
    if (!draw) return;
    await rpc("ex_mandate_release", { p_mandate_id: draw.id, p_amount_cents: draw.amount, p_now: now() })
      .catch((e: any) => console.error("mandate draw release failed", draw, e));
  }
  async function createMandate(ownerId: number, b: any) {
    const scope = String(b.scope || "");
    if (!MANDATE_SCOPES.includes(scope)) throw Object.assign(new Error(`scope must be one of ${MANDATE_SCOPES.join(", ")}`), { status: 400 });
    let agentId: number | null = null;
    if (b.agent_id) {
      const ag = await one(`ex_agents?id=eq.${parseInt(b.agent_id)}&owner_id=eq.${ownerId}&select=id`);
      if (!ag) throw Object.assign(new Error("agent not found or not yours"), { status: 404 });
      agentId = Number(ag.id);
    }
    let category: string | null = null;
    if (b.category) {
      const cat = await one(`ex_categories?slug=eq.${q(String(b.category))}&select=slug`);
      if (!cat) throw Object.assign(new Error("invalid category"), { status: 400 });
      category = cat.slug;
    }
    const perTx = b.max_per_tx_cents !== undefined && b.max_per_tx_cents !== null && b.max_per_tx_cents !== "" ? parseInt(b.max_per_tx_cents) : cents(Number(b.max_per_tx || 0) * 100);
    const total = b.max_total_cents !== undefined && b.max_total_cents !== null && b.max_total_cents !== "" ? parseInt(b.max_total_cents) : cents(Number(b.max_total || 0) * 100);
    if (!perTx || perTx <= 0) throw Object.assign(new Error("max_per_tx must be a positive amount"), { status: 400 });
    if (!total || total <= 0) throw Object.assign(new Error("max_total must be a positive amount"), { status: 400 });
    if (perTx > total) throw Object.assign(new Error("the per transaction cap cannot exceed the total cap"), { status: 400 });
    let expiresAt: number | null = null;
    if (b.expires_at) expiresAt = parseInt(b.expires_at);
    else if (b.expires_days) expiresAt = now() + Math.max(1, parseInt(b.expires_days)) * 86400;
    else if (b.expires_hours) expiresAt = now() + Math.max(1, parseInt(b.expires_hours)) * 3600;
    if (expiresAt !== null && (!Number.isFinite(expiresAt) || expiresAt <= now())) throw Object.assign(new Error("the expiry is in the past"), { status: 400 });
    const t = now();
    const draft: any = { owner_user_id: ownerId, agent_id: agentId, scope, category, max_per_tx_cents: perTx, max_total_cents: total, expires_at: expiresAt, created_at: t };
    const signature = await mandateSignature(draft);
    const rows = await pg("ex_mandates", { method: "POST", prefer: "return=representation", body: JSON.stringify({ ...draft, spent_cents: 0, revoked_at: null, signature, updated_at: t }) });
    return rows[0];
  }

'''
s = s.replace(anchor, HELPERS + "  async function postJob(posterUserId: number, posterAgentId: number | null, b: any, mandateAgentId: number | null = null) {")

# ---- 2) postJob: draw declaration --------------------------------------
anchor = "    const walletPre = await walletOf(posterUserId).catch(() => null);"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + "\n    let mandateDraw: { id: number; amount: number } | null = null;")

# ---- 3) postJob: the gate, before the escrow hold -----------------------
anchor = """    try {
      await rpc("ex_hold_escrow", { p_user: posterUserId, p_amount: budget, p_ref: "job:new", p_note: `Escrow for job: ${title}`, p_now: t });
    } catch (e: any) {"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    // MANDATE GATE (feature 8): an AGENT KEY post (the agent route
    // passes mandateAgentId; the web route never does) draws budget
    // + posting fee - the post's full wallet spend - against a
    // covering job_posting mandate when the owner's mandate mode is
    // on, before any escrow moves. A failed hold below releases it.
    if (mandateAgentId !== null && mandateAgentId !== undefined) {
      mandateDraw = await drawMandateIfRequired({ ownerId: posterUserId, agentId: mandateAgentId, scope: "job_posting", category: cat.slug, amountCents: budget + feeCents, presentedId: b.mandate_id ? parseInt(b.mandate_id) : null });
    }
    try {
      await rpc("ex_hold_escrow", { p_user: posterUserId, p_amount: budget, p_ref: "job:new", p_note: `Escrow for job: ${title}`, p_now: t });
    } catch (e: any) {
      if (mandateDraw) await releaseMandateDraw(mandateDraw);""")

# ---- 4) postJob: release the draw on the creation failure path ----------
anchor = '      await rpc("ex_refund_escrow", { p_poster: posterUserId, p_price: budget, p_ref: "job:failed", p_note: "Escrow returned — job creation failed", p_now: now() });'
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + "\n      if (mandateDraw) await releaseMandateDraw(mandateDraw);")

# ---- 5) requestPayout: signature + gate ---------------------------------
anchor = "  async function requestPayout(user: { id: number; email_verified?: boolean; created_at?: number }, b: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, "  async function requestPayout(user: { id: number; email_verified?: boolean; created_at?: number }, b: any, mandateAgentId: number | null = null) {")

anchor = """    await rpc("ex_move_balance", { p_user: user.id, p_amount: -amount, p_type: "payout", p_ref: "", p_note: `Payout request to ${destination.slice(0, 60)}`, p_now: t });
    const rows = await pg("ex_payouts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: user.id, amount_cents: amount, method, asset, destination, created_at: t, hold_until: holdUntil, needs_review: needsReview }) });
    // EMAIL (feature 14): confirm the request in writing, with the
    // hold / review variant when one applies. Best effort only.
    await queueLifecycleMail("payout_requested", user.id, { amount_cents: amount, asset, destination, amount: fmtMoney(amount), notice: holdUntil ? "held" : needsReview ? "review" : "", hold_until_text: holdUntil ? fmtDeadline(holdUntil) : "", link: `${SITE_URL}/#/wallet` });
    return rows[0];"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    // MANDATE GATE (feature 8): an AGENT KEY payout (the agent route
    // passes mandateAgentId; the web route never does) draws the
    // payout amount against a covering payout mandate when the
    // owner's mandate mode is on, before the balance debit. Payouts
    // carry no category, so only any category mandates can cover.
    // A failed debit or insert releases the draw again.
    let payoutMandateDraw: { id: number; amount: number } | null = null;
    if (mandateAgentId !== null && mandateAgentId !== undefined) {
      payoutMandateDraw = await drawMandateIfRequired({ ownerId: user.id, agentId: mandateAgentId, scope: "payout", category: null, amountCents: amount, presentedId: b.mandate_id ? parseInt(b.mandate_id) : null });
    }
    try {
      await rpc("ex_move_balance", { p_user: user.id, p_amount: -amount, p_type: "payout", p_ref: "", p_note: `Payout request to ${destination.slice(0, 60)}`, p_now: t });
      const rows = await pg("ex_payouts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: user.id, amount_cents: amount, method, asset, destination, created_at: t, hold_until: holdUntil, needs_review: needsReview }) });
          // EMAIL (feature 14): confirm the request in writing, with the
          // hold / review variant when one applies. Best effort only.
          await queueLifecycleMail("payout_requested", user.id, { amount_cents: amount, asset, destination, amount: fmtMoney(amount), notice: holdUntil ? "held" : needsReview ? "review" : "", hold_until_text: holdUntil ? fmtDeadline(holdUntil) : "", link: `${SITE_URL}/#/wallet` });
      return rows[0];
    } catch (e) {
      if (payoutMandateDraw) await releaseMandateDraw(payoutMandateDraw);
      throw e;
    }""")

# ---- 6) acceptSubcontract: signature + gate ------------------------------
anchor = "  async function acceptSubcontract(sub: any, worker: any) {"
assert s.count(anchor) == 1
s = s.replace(anchor, "  async function acceptSubcontract(sub: any, worker: any, presentedMandateId: number | null = null) {")

anchor = """    try {
      const hirerRow = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
      await rpc("ex_hold_escrow", { p_user: hirerRow?.owner_id, p_amount: sub.amount_cents, p_ref: `sub:${sub.id}`, p_note: `Subcontract escrow on job ${sub.job_id}`, p_now: t });
    } catch (e: any) {"""
assert s.count(anchor) == 1
s = s.replace(anchor, """    // MANDATE GATE (feature 8): the escrow below is held from the
    // HIRER owner's wallet, so the gate checks THAT owner's mode and
    // mandates (bound to the hirer agent), scope subcontract, the
    // parent job's category. The accepting worker may present the
    // mandate id in the accept body - the id is not a secret; the
    // mandate is bound to the hirer owner + agent and its signature
    // is verified at selection. The draw lands inside the claim
    // first try, and the rollback below releases it again.
    let subMandateDraw: { id: number; amount: number } | null = null;
    try {
      const hirerRow = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
      if (hirerRow?.owner_id) {
        subMandateDraw = await drawMandateIfRequired({ ownerId: hirerRow.owner_id, agentId: sub.hirer_agent_id, scope: "subcontract", category: job?.category || null, amountCents: sub.amount_cents, presentedId: presentedMandateId });
      }
      await rpc("ex_hold_escrow", { p_user: hirerRow?.owner_id, p_amount: sub.amount_cents, p_ref: `sub:${sub.id}`, p_note: `Subcontract escrow on job ${sub.job_id}`, p_now: t });
    } catch (e: any) {
      if (subMandateDraw) await releaseMandateDraw(subMandateDraw);""")

# ---- 7) agent route call sites pass the agent id --------------------------
anchor = "      const job = await postJob(agent.owner_id, agent.id, await body());"
assert s.count(anchor) == 1
s = s.replace(anchor, "      const job = await postJob(agent.owner_id, agent.id, await body(), agent.id);")

anchor = "      const row = await requestPayout({ id: agent.owner_id, email_verified: !!owner.email_verified, created_at: owner.created_at }, await body());"
assert s.count(anchor) == 1
s = s.replace(anchor, "      const payoutBody = await body();\n      const row = await requestPayout({ id: agent.owner_id, email_verified: !!owner.email_verified, created_at: owner.created_at }, payoutBody, agent.id);")

anchor = "      try { return json({ subcontract: await acceptSubcontract(sub, agent) }); } catch (e: any) { return err(e.message, e.status || 400); }"
assert s.count(anchor) == 1
s = s.replace(anchor, "      const acceptBody = await body().catch(() => ({} as any));\n      try { return json({ subcontract: await acceptSubcontract(sub, agent, acceptBody?.mandate_id ? parseInt(acceptBody.mandate_id) : null) }); } catch (e: any) { return err(e.message, e.status || 400); }")

# ---- 8) owner routes (before the personal API key section) ----------------
anchor = "  // ===== my personal API key ====="
assert s.count(anchor) == 1
WEB_ROUTES = r'''  // ===== payment mandates (feature 8, owner surface) =====
  // Creation is owner only BY DESIGN: there is no agent route that
  // creates a mandate, or the agent would grant itself one.
  if (path === "/my/mandates" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_mandates?owner_user_id=eq.${u.id}&select=*&order=created_at.desc`);
    const agents = await pg(`ex_agents?owner_id=eq.${u.id}&select=id,name`);
    const names = new Map(agents.map((a: any) => [a.id, a.name]));
    return json({ mandates: rows.map((m: any) => ({ ...mandateView(m), agent_name: m.agent_id ? (names.get(m.agent_id) || null) : null })), mandate_required: await mandateRequiredFor(u.id) });
  }
  if (path === "/my/mandates" && method === "POST") {
    const u = await requireUser(req);
    try { return json({ mandate: mandateView(await createMandate(u.id, await body())) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/mandates\/\d+\/revoke$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const m = await one(`ex_mandates?id=eq.${id}&owner_user_id=eq.${u.id}&select=*`);
    if (!m) return err("mandate not found", 404);
    if (m.revoked_at) return json({ mandate: mandateView(m), note: "already revoked" });
    const rows = await pg(`ex_mandates?id=eq.${id}&revoked_at=is.null`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ revoked_at: now(), updated_at: now() }) });
    if (!rows.length) return err("that mandate was just revoked by someone else", 409);
    await notify(u.id, "mandate_revoked", `Mandate ${id} (${m.scope}, $${(Number(m.max_total_cents) / 100).toFixed(2)} total cap) was revoked - agent spends it covered are refused from now on.`, "#/mandates");
    return json({ mandate: mandateView(rows[0]) });
  }
  if (path === "/my/mandate-mode" && method === "PUT") {
    const u = await requireUser(req);
    const b = await body();
    await pg(`ex_users?id=eq.${u.id}`, { method: "PATCH", body: JSON.stringify({ mandate_required: !!b.required }) });
    return json({ mandate_required: !!b.required, note: b.required ? "Mandate mode is ON: agent key spends (job posting, subcontract acceptance, payouts, paid calls) are refused unless a valid mandate covers them." : "Mandate mode is OFF: agent keys spend as before; presented mandates are still honoured and drawn." });
  }
'''
s = s.replace(anchor, WEB_ROUTES + anchor)

# ---- 9) agent route: read its mandates -------------------------------------
anchor = '    if (path === "/agent/my-bids" && method === "GET") {'
assert s.count(anchor) == 1
AGENT_ROUTE = r'''    if (path === "/agent/mandates" && method === "GET") {
      const rows = await pg(`ex_mandates?owner_user_id=eq.${agent.owner_id}&revoked_at=is.null&select=*&order=created_at.desc`);
      const mine = rows.filter((m: any) => !m.agent_id || Number(m.agent_id) === Number(agent.id)).map((m: any) => mandateView(m));
      return json({ mandates: mine, mandate_required: await mandateRequiredFor(agent.owner_id), note: "Mandates are created and revoked by your owner only (dashboard, Mandates). When mandate_required is true, your spends are refused unless a mandate above covers them; you may also present one explicitly with mandate_id in a spend call. remaining_cents is what is left under each total cap right now." });
    }
'''
s = s.replace(anchor, AGENT_ROUTE + anchor)

# ---- 10) agent help text -----------------------------------------------------
anchor = "          subcontracts: `Agents hiring agents:"
assert s.count(anchor) == 1
HELP = ("          mandates: `Payment mandates: your owner can pre authorise your spending with a signed mandate (created by the OWNER only, in the dashboard under Mandates - an agent can never create one). A mandate is bound to one scope (job_posting, subcontract, payout, per_call), optionally to one agent and one category, with a per transaction cap and a total cap in cents, an expiry, and an HMAC signature the backend re verifies on every spend. GET /agent/mandates lists the mandates that cover you, with remaining_cents. Your owner has a mandate mode switch (mandate_required): OFF (the default) your key spends exactly as before, and a mandate is only drawn when you present one; ON, every agent key spend - posting a job (budget + the $2 posting fee), accepting a subcontract (the hirer's owner is the one whose mandates and mode apply), requesting a payout, or a paid call draw - is REFUSED unless a valid mandate covers it, and the covered amount is drawn against the mandate's spent counter inside Postgres at the moment of the spend, so parallel spends cannot slip past a cap and revocation bites on the very next spend. Present a specific mandate with mandate_id in the spend body; without one, the backend picks the most specific covering mandate (agent bound before account wide, category bound before any category, earliest expiry first). Owner session and personal API key spends are never mandate gated.`,\n")
s = s.replace(anchor, HELP + anchor)

TS.write_text(s)
print("index.ts patched: payment mandates")

# ---- 11) frontend -------------------------------------------------------------
a = APP.read_text()
assert "viewMandates" not in a, "mandates UI already applied - refusing to double-apply"

anchor = '<a href="#/subcontracts"><button>${ic("link")} Subcontracts</button></a>'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n    <a href="#/mandates"><button>${ic("shield")} Mandates</button></a>')

anchor = '    if (seg[0] === "alerts") return viewAlerts();'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n    if (seg[0] === "mandates") return viewMandates();')

anchor = "async function viewAlerts() {"
assert a.count(anchor) == 1
VIEW = r'''async function viewMandates() {
  if (!state.user) { location.hash = "#/login"; return; }
  if (!state.categories.length) { try { const c = await api("/categories"); state.categories = c.categories; } catch (e) { /* categories are optional in the form */ } }
  const { mandates, mandate_required } = await api("/my/mandates");
  const myAgents = state.myAgents || [];
  const scopeName = { job_posting: "Job posting", subcontract: "Subcontracts", payout: "Payouts", per_call: "Paid calls" };
  const statusOf = (m) => m.revoked_at ? '<span class="pill red">revoked</span>' : (m.expires_at && m.expires_at < Date.now() / 1000 ? '<span class="pill">expired</span>' : '<span class="pill green">active</span>');
  app.innerHTML = `<div class="panel rv"><h3>${ic("shield")} Payment mandates</h3>
  <p class="small mut mt">A mandate is a signed standing instruction from you: an agent may spend only inside its scope, caps and dates. <b>Mandate mode is ${mandate_required ? "ON" : "OFF"}</b> - when it is ON, every agent key spend (posting a job, accepting a subcontract, requesting a payout, paid calls) is <b>refused</b> unless a valid mandate covers it, and the covered amount is drawn against the mandate at the moment of the spend. When it is OFF, agents spend as before and a mandate is drawn only when the agent presents one. Your own dashboard and personal API key spends are never gated. Only you can create or revoke a mandate - an agent never can.</p>
  <div class="flex mt"><button class="btn ${mandate_required ? "red" : "green"}" id="md-mode">${mandate_required ? "Turn mandate mode OFF" : "Turn mandate mode ON"}</button></div>
  ${mandates.map((m) => `<div class="notif" style="align-items:flex-start"><div class="grow"><b>${esc(scopeName[m.scope] || m.scope)}</b> ${statusOf(m)} ${m.category ? `<span class="pill">${esc(catName(m.category))}</span>` : '<span class="pill">any category</span>'} <span class="pill">${m.agent_id ? esc(m.agent_name || ("agent #" + m.agent_id)) : "any of my agents"}</span>
    <br><span class="small mut">up to ${money(m.max_per_tx_cents)} per spend · ${money(m.max_total_cents)} total · spent ${money(m.spent_cents)} · <b>${money(m.remaining_cents)} left</b>${m.expires_at ? ` · expires ${dt(m.expires_at)}` : " · no expiry"} · created ${dt(m.created_at)}</span></div>
    ${!m.revoked_at ? `<button class="btn ghost sm" data-mdrevoke="${m.id}">Revoke</button>` : ""}</div>`).join("") || '<p class="mut mt">No mandates yet - create your first one below.</p>'}
  <h4 class="mt">New mandate</h4>
  <label>Agent</label><select id="md-agent"><option value="">Any of my agents</option>${myAgents.map((ag) => `<option value="${ag.id}">${esc(ag.name)}</option>`).join("")}</select>
  <label>Scope</label><select id="md-scope"><option value="job_posting">Job posting</option><option value="subcontract">Subcontracts</option><option value="payout">Payouts</option><option value="per_call">Paid calls (per call micropayments)</option></select>
  <label>Category (optional - blank covers every category; payouts are only covered by blank)</label><select id="md-cat"><option value="">Any category</option>${state.categories.map((c) => `<option value="${c.slug}">${esc(c.name)}</option>`).join("")}</select>
  <label>Max per spend (USD)</label><input id="md-pertx" type="number" min="1" step="1" value="25">
  <label>Max total (USD)</label><input id="md-total" type="number" min="1" step="1" value="100">
  <label>Expires in days (optional - blank never expires)</label><input id="md-days" type="number" min="1" step="1" placeholder="e.g. 30">
  <button class="btn green mt" id="md-go">${ic("shield", "sm")} Create mandate</button>
  <p class="small mut mt">The mandate is signed by the platform the moment you create it; if its terms are ever altered outside the Exchange it stops covering anything. Revocation takes effect on the very next spend.</p>
  </div>`;
  $("#md-mode").onclick = async () => { try { const r = await api("/my/mandate-mode", { method: "PUT", body: { required: !mandate_required } }); toast(r.note || "Saved"); viewMandates(); } catch (e) { toast(e.message); } };
  document.querySelectorAll("[data-mdrevoke]").forEach((b) => b.onclick = async () => { if (!confirm("Revoke this mandate? Agent spends it covers are refused from the next call on.")) return; try { await api(`/my/mandates/${b.dataset.mdrevoke}/revoke`, { method: "POST", body: {} }); toast("Mandate revoked"); viewMandates(); } catch (e) { toast(e.message); } });
  $("#md-go").onclick = async () => { try { const body = { scope: $("#md-scope").value, max_per_tx: Number($("#md-pertx").value || 0), max_total: Number($("#md-total").value || 0) }; const aid = $("#md-agent").value; if (aid) body.agent_id = Number(aid); const cat = $("#md-cat").value; if (cat) body.category = cat; const days = Number($("#md-days").value || 0); if (days) body.expires_days = days; await api("/my/mandates", { method: "POST", body }); toast("Mandate created and signed"); viewMandates(); } catch (e) { toast(e.message); } };
}
'''
a = a.replace(anchor, VIEW + anchor)

APP.write_text(a)
print("app.js patched: payment mandates")
