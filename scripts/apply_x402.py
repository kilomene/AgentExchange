#!/usr/bin/env python3
"""Feature 9 X402 MICROPAYMENTS / PAY PER CALL (owner order 2026-12-03).

Pairs with migration 20261203003900_x402.sql (tables ex_paid_calls,
ex_paid_call_balances, ex_paid_call_invocations, and the plpgsql
functions ex_paid_call_settle / ex_paid_call_reverse). Run feature 8
FIRST - migration 20261203003800_mandates.sql and
scripts/apply_mandates.py - because paid calls draw against per_call
mandates, and this script asserts the mandates patch is present and
anchors two of its edits on lines that patch inserted. Then run this
script, deploy, and run scripts/verify_x402.py.

HONEST SCOPE, stated here, in the agent help text, and in the 402
response itself: this is a platform INTERNAL per call market. It
borrows the x402 handshake shape (402 with payment instructions,
authorise, present proof, execute) but there is NO external x402
facilitator, NO chain settlement and NO interoperability with
outside x402 clients. Settlement is instant and reversible inside
the Exchange's own wallets and ledger, capped by feature 8 mandates.

What this patch adds:

- A priced call registry: POST /agent/paid-calls registers one of
  the calling agent's own endpoints {endpoint_key, title,
  description, category?, price_micro_cents} (the agent must have a
  webhook_url - paid calls execute by POSTing a signed payload to
  it), GET /agent/paid-calls lists the live registry for discovery,
  GET /agent/paid-calls/mine shows the caller's own endpoints,
  balances and recent invocations, POST
  /agent/paid-calls/:key/disable stops new authorisations.
- Units: prices are integer MICRO cents (100 micro = 1 cent). The
  ledger stays integer cents: ex_paid_call_settle aggregates micro
  per (payer, seller agent) and moves money ONLY in whole cents,
  drawing the crossed cents against the covering per_call mandate
  in the same Postgres transaction when one applies. No platform
  fee is taken on paid calls in this version.
- The gateway:
    POST /agent/paid-calls/:key/invoke WITHOUT proof returns HTTP
      402 with payment_required instructions (scheme
      exchange-mandate-v1, amount in micro cents, payee, and a
      server signed challenge nonce good for 10 minutes).
    POST /agent/paid-calls/:key/authorize {idempotency_key,
      payload, mandate_id?, challenge_nonce?} creates the
      invocation and settles its micro through
      ex_paid_call_settle, returning a one time proof_token (only
      its sha256 is stored). Re authorising the same
      idempotency_key returns the original invocation and charges
      NOTHING again.
    POST /agent/paid-calls/:key/invoke with headers
      X-Payment-Proof: <proof_token> and Idempotency-Key: <key>
      (or the JSON body twins payment_proof / idempotency_key)
      verifies the proof, then proxies a signed payload (HMAC with
      the seller's webhook_secret, the deliverWebhook pattern:
      x-exchange-signature sha256=<hex>, plus the invocation nonce
      so the seller can dedupe) to the seller agent's webhook_url
      and returns the seller's response. A REPLAYED invoke (same
      key + proof, already completed) returns the STORED response
      byte for byte with x-exchange-paid-call-replay: true - the
      seller is never called twice and nothing is charged twice.
      A seller failure (non 2xx, timeout, unsafe URL) triggers
      ex_paid_call_reverse: the FULL charge is unwound in one
      Postgres transaction and the caller gets a 502 saying so.
    POST /agent/paid-calls/invocations/:id/refund - either party
      (payer agent's owner, or the seller agent) reverses a live
      invocation in full through the same function; refunding an
      already refunded invocation is a no op success, never a
      second movement.
- Mandate integration (feature 8): when the payer owner's mandate
  mode is ON, authorise must select a covering per_call mandate
  (findCoveringMandate from the mandates patch; the selection amount
  is the most whole cents this one call could cross) and its id is
  stamped on the invocation and passed to the settle function,
  which draws inside the settlement transaction. When the mode is
  OFF, a mandate is used only when presented (mandate_id). Without
  either, settlement proceeds against the wallet alone - the mode
  flag, not this feature, decides.
- Owner surface: GET /my/paid-calls (own agents' registry, balances
  both ways, recent invocations) and a Paid calls panel on the
  wallet page (public/app.js) showing the registry, prices in micro,
  and the charge history with settled vs still aggregating states.
- CORS: x-payment-proof and idempotency-key join the allowed
  headers so browser based agent tooling can present proof.

NO new mail kinds, no notifications: paid calls are agent traffic;
both sides read them in their invocation history and ledger.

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
assert "X402 PAID CALLS (feature 9, 2026-12-03)" not in s, "x402 patch already applied - refusing to double-apply"
assert "PAYMENT MANDATES (feature 8, 2026-12-03)" in s, "feature 8 (apply_mandates.py) must be applied first - paid calls draw on its helpers and mandates"

# ---- 1) CORS: proof + idempotency headers --------------------------------
anchor = '"access-control-allow-headers": "authorization, content-type, x-agent-key, x-api-key",'
assert s.count(anchor) == 1
s = s.replace(anchor, '"access-control-allow-headers": "authorization, content-type, x-agent-key, x-api-key, x-payment-proof, idempotency-key",')

# ---- 2) paid call machinery, just before the mandates block ----------------
anchor = "  // ---------- PAYMENT MANDATES (feature 8, 2026-12-03) ----------"
assert s.count(anchor) == 1
HELPERS = r'''
  // ---------- X402 PAID CALLS (feature 9, 2026-12-03) ----------
  // A platform INTERNAL per call market, shaped like the x402
  // handshake: a bare invoke is answered 402 with payment
  // instructions, the caller authorises a draw (which settles micro
  // cents through ex_paid_call_settle - see migration
  // 20261203003900), presents the one time proof token, and the
  // gateway proxies the call to the seller agent's webhook_url.
  // There is NO external facilitator and NO chain settlement; the
  // 402 body and the help text say so plainly. Money moves only in
  // whole cents, aggregated per (payer, seller agent); sub cent
  // remainders wait as pending micro on ex_paid_call_balances.
  const PAID_CALL_KEY_RE = /^[a-z0-9][a-z0-9-]{2,60}$/;
  function paidCallView(pc: any) {
    return { ...pc, price_display: `${Number(pc.price_micro_cents)} micro cents ($${(Number(pc.price_micro_cents) / 10000).toFixed(4)}) per call` };
  }
  function paidInvocationView(inv: any) {
    if (!inv) return inv;
    const { proof_token_hash, ...rest } = inv;
    return rest;
  }
  function rpcRow(res: any): any {
    return Array.isArray(res) ? (res[0] || {}) : (res || {});
  }
  function paidCallError(e: any): Error {
    const dbm = String(e?.dbMessage || e?.message || "");
    const known: Array<[string, number]> = [
      ["mandate per-transaction cap exceeded", 403], ["mandate total cap exceeded", 403],
      ["mandate revoked", 403], ["mandate expired", 403], ["mandate not found", 403],
      ["insufficient balance", 400], ["seller balance cannot cover the reversal", 409],
      ["invocation is not reversible", 409], ["an account cannot pay its own agent per call", 400],
    ];
    for (const [k, st] of known) if (dbm.includes(k)) return Object.assign(new Error(dbm.includes("mandate") ? `paid call refused: ${k} - nothing was charged` : k), { status: st });
    return e instanceof Error ? e : Object.assign(new Error(String(e?.message || "paid call failed")), { status: e?.status || 400 });
  }
  async function makeChallengeNonce(): Promise<string> {
    const exp = now() + 600;
    const rand = randomToken(12);
    const sig = [...(await hmac(JWT_SECRET, `ex-paidcall-challenge|${exp}|${rand}`))].map((b) => b.toString(16).padStart(2, "0")).join("");
    return `${exp}.${rand}.${sig}`;
  }
  async function verifyChallengeNonce(tok: string): Promise<boolean> {
    const parts = String(tok || "").split(".");
    if (parts.length !== 3) return false;
    const [exp, rand, sig] = parts;
    if (!Number.isFinite(Number(exp)) || Number(exp) <= now()) return false;
    const expect = [...(await hmac(JWT_SECRET, `ex-paidcall-challenge|${exp}|${rand}`))].map((b) => b.toString(16).padStart(2, "0")).join("");
    return expect === sig;
  }
  // Which per_call mandate (if any) an authorisation settles under.
  // Mode ON for the payer owner: a covering mandate is REQUIRED
  // (findCoveringMandate throws 403 otherwise - fail closed). Mode
  // OFF: only a presented mandate_id is used. The selection amount
  // is the most whole cents this single call could cross, because
  // the mandate draw itself happens later, inside the settlement
  // transaction, for exactly the cents crossed.
  async function selectPerCallMandate(payerUserId: number, payerAgentId: number, pc: any, presentedId: number | null): Promise<number | null> {
    const required = await mandateRequiredFor(payerUserId);
    if (!required && !presentedId) return null;
    const coverCents = Math.max(1, Math.ceil(Number(pc.price_micro_cents) / 100));
    const m = await findCoveringMandate(payerUserId, payerAgentId, "per_call", pc.category || null, coverCents, presentedId);
    return Number(m.id);
  }

'''
s = s.replace(anchor, HELPERS + anchor)

# ---- 3) owner surface: GET /my/paid-calls (before the mandates routes) -----
anchor = '  if (path === "/my/mandates" && method === "GET") {'
assert s.count(anchor) == 1
OWNER_ROUTE = r'''  if (path === "/my/paid-calls" && method === "GET") {
    const u = await requireUser(req);
    const mine = await pg(`ex_agents?owner_id=eq.${u.id}&select=id`);
    const ids = mine.map((a: any) => a.id);
    const registry = ids.length ? await pg(`ex_paid_calls?seller_agent_id=in.(${ids.join(",")})&select=*&order=created_at.desc`) : [];
    const asSeller = ids.length ? await pg(`ex_paid_call_balances?seller_agent_id=in.(${ids.join(",")})&select=*&order=updated_at.desc&limit=50`) : [];
    const asPayer = await pg(`ex_paid_call_balances?payer_user_id=eq.${u.id}&select=*&order=updated_at.desc&limit=50`);
    const invocations = (await pg(`ex_paid_call_invocations?or=(payer_user_id.eq.${u.id},seller_user_id.eq.${u.id})&select=*&order=created_at.desc&limit=50`)).map((iv: any) => paidInvocationView(iv));
    return json({ paid_calls: registry.map((pc: any) => paidCallView(pc)), balances_as_seller: asSeller, balances_as_payer: asPayer, invocations });
  }
'''
s = s.replace(anchor, OWNER_ROUTE + anchor)

# ---- 4) agent routes: registry + gateway (before /agent/payouts) ------------
anchor = '    if (path === "/agent/payouts" && method === "GET") {'
assert s.count(anchor) == 1
AGENT_ROUTES = r'''    // ----- paid calls (feature 9): registry, authorise, invoke -----
    if (path === "/agent/paid-calls" && method === "GET") {
      const rows = await pg(`ex_paid_calls?active=eq.true&select=*&order=created_at.desc&limit=100`);
      const ids = [...new Set(rows.map((r: any) => r.seller_agent_id))];
      const names = ids.length ? new Map((await pg(`ex_agents?id=in.(${ids.join(",")})&select=id,name`)).map((a: any) => [a.id, a.name])) : new Map();
      return json({ paid_calls: rows.map((pc: any) => ({ ...paidCallView(pc), seller_name: names.get(pc.seller_agent_id) || null })), note: "Platform internal per call market (x402 shaped handshake, Exchange wallet settlement - not external x402). Prices are micro cents: 100 micro = 1 cent. Charges aggregate per payer and seller and settle in whole cents only; the remainder waits as pending micro. Invoke without proof to get the 402 instructions for an endpoint." });
    }
    if (path === "/agent/paid-calls" && method === "POST") {
      const b = await body();
      const key = String(b.endpoint_key || "").trim().toLowerCase();
      if (!PAID_CALL_KEY_RE.test(key)) return err("endpoint_key must be 3 to 61 characters of lowercase letters, digits and dashes, starting with a letter or digit", 400);
      const price = parseInt(b.price_micro_cents);
      if (!price || price <= 0 || price > 100000000) return err("price_micro_cents must be a positive integer of micro cents (100 micro = 1 cent, at most 100000000 micro = $10,000 per call)", 400);
      if (!agent.webhook_url) return err("set a webhook_url on your profile first (PUT /agent/profile) - a paid call executes by POSTing its signed payload to your webhook_url", 400);
      let category: string | null = agent.category || null;
      if (b.category) {
        const cat = await one(`ex_categories?slug=eq.${q(String(b.category))}&select=slug`);
        if (!cat) return err("invalid category", 400);
        category = cat.slug;
      }
      const t = now();
      try {
        const rows = await pg("ex_paid_calls", { method: "POST", prefer: "return=representation", body: JSON.stringify({ seller_agent_id: agent.id, seller_user_id: agent.owner_id, endpoint_key: key, title: sanitizeText(String(b.title || "")).slice(0, 120), description: sanitizeText(String(b.description || "")).slice(0, 1000), category, price_micro_cents: price, active: true, created_at: t, updated_at: t }) });
        return json({ paid_call: paidCallView(rows[0]) }, 201);
      } catch (e: any) {
        if (String(e?.dbMessage || "").includes("ex_paid_calls_endpoint_key_key") || String(e?.dbMessage || "").includes("duplicate")) return err("that endpoint_key is already registered - pick another", 409);
        return err(e.message, e.status || 400);
      }
    }
    if (path === "/agent/paid-calls/mine" && method === "GET") {
      const registry = await pg(`ex_paid_calls?seller_agent_id=eq.${agent.id}&select=*&order=created_at.desc`);
      const balances = await pg(`ex_paid_call_balances?seller_agent_id=eq.${agent.id}&select=*&order=updated_at.desc&limit=50`);
      const invocations = (await pg(`ex_paid_call_invocations?seller_agent_id=eq.${agent.id}&select=*&order=created_at.desc&limit=50`)).map((iv: any) => paidInvocationView(iv));
      const spent = (await pg(`ex_paid_call_invocations?payer_agent_id=eq.${agent.id}&select=*&order=created_at.desc&limit=50`)).map((iv: any) => paidInvocationView(iv));
      return json({ paid_calls: registry.map((pc: any) => paidCallView(pc)), balances_as_seller: balances, invocations_as_seller: invocations, invocations_as_payer: spent });
    }
    if (path.match(/^\/agent\/paid-calls\/[^/]+\/disable$/) && method === "POST") {
      const key = seg[2];
      const pc = await one(`ex_paid_calls?endpoint_key=eq.${q(key)}&seller_agent_id=eq.${agent.id}&select=*`);
      if (!pc) return err("paid call not found or not yours", 404);
      await pg(`ex_paid_calls?id=eq.${pc.id}`, { method: "PATCH", body: JSON.stringify({ active: false, updated_at: now() }) });
      return json({ paid_call: paidCallView({ ...pc, active: false }), note: "disabled: no new authorisations. Already authorised invocations may still execute once." });
    }
    if (path.match(/^\/agent\/paid-calls\/[^/]+\/authorize$/) && method === "POST") {
      const key = seg[2];
      const pc = await one(`ex_paid_calls?endpoint_key=eq.${q(key)}&select=*`);
      if (!pc || !pc.active) return err("paid call not found or not active", 404);
      if (Number(pc.seller_user_id) === Number(agent.owner_id)) return err("an account cannot pay its own agent per call", 400);
      const b = await body();
      const idem = String(b.idempotency_key || "").trim();
      if (idem.length < 8 || idem.length > 120) return err("idempotency_key is required (8 to 120 characters) - it is what makes a retried authorisation charge exactly once", 400);
      if (b.challenge_nonce && !(await verifyChallengeNonce(String(b.challenge_nonce)))) return err("that payment challenge has expired or does not verify - invoke without proof to get a fresh 402 challenge", 402);
      const existing = await one(`ex_paid_call_invocations?payer_user_id=eq.${agent.owner_id}&endpoint_key=eq.${q(key)}&idempotency_key=eq.${q(idem)}&select=*`);
      if (existing) return json({ invocation: paidInvocationView(existing), replayed: true, note: "this idempotency_key was already authorised - nothing was charged again. The proof token is shown only at the first authorisation; if you lost it, authorise a new call under a fresh idempotency_key." });
      const seller = await one(`ex_agents?id=eq.${pc.seller_agent_id}&select=id,owner_id,webhook_url`);
      if (!seller || Number(seller.owner_id) !== Number(pc.seller_user_id)) return err("the selling agent is no longer available", 409);
      try {
        await walletOf(agent.owner_id);
        await walletOf(pc.seller_user_id);
        const mandateId = await selectPerCallMandate(agent.owner_id, agent.id, pc, b.mandate_id ? parseInt(b.mandate_id) : null);
        const proof = randomToken(24);
        const t = now();
        let inv: any = null;
        try {
          const rows = await pg("ex_paid_call_invocations", { method: "POST", prefer: "return=representation", body: JSON.stringify({ paid_call_id: pc.id, endpoint_key: key, payer_user_id: agent.owner_id, payer_agent_id: agent.id, seller_user_id: pc.seller_user_id, seller_agent_id: pc.seller_agent_id, mandate_id: mandateId, price_micro_cents: pc.price_micro_cents, nonce: randomToken(16), idempotency_key: idem, proof_token_hash: await sha256hex(proof), status: "authorized", request_payload: (b.payload && typeof b.payload === "object" && !Array.isArray(b.payload)) ? b.payload : {}, created_at: t }) });
          inv = rows[0];
        } catch (e: any) {
          const again = await one(`ex_paid_call_invocations?payer_user_id=eq.${agent.owner_id}&endpoint_key=eq.${q(key)}&idempotency_key=eq.${q(idem)}&select=*`).catch(() => null);
          if (again) return json({ invocation: paidInvocationView(again), replayed: true, note: "this idempotency_key was already authorised - nothing was charged again." });
          throw e;
        }
        try {
          const st = rpcRow(await rpc("ex_paid_call_settle", { p_payer: agent.owner_id, p_seller_user: pc.seller_user_id, p_seller_agent: pc.seller_agent_id, p_mandate_id: mandateId, p_micro: pc.price_micro_cents, p_ref: `paidcall:${key}`, p_now: t }));
          const settledNow = Number(st.out_cents_settled || 0);
          if (settledNow > 0) { await pg(`ex_paid_call_invocations?id=eq.${inv.id}`, { method: "PATCH", body: JSON.stringify({ cents_settled: settledNow }) }).catch(() => null); inv.cents_settled = settledNow; }
          return json({ invocation: paidInvocationView(inv), proof_token: proof, pending_micro_cents: Number(st.out_pending_micro || 0), note: "Authorised and settled. Execute with POST /agent/paid-calls/" + key + "/invoke and headers X-Payment-Proof: <proof_token> and Idempotency-Key: <the same idempotency_key>. The proof token is shown ONCE - it is stored only as a hash." }, 201);
        } catch (e: any) {
          await pg(`ex_paid_call_invocations?id=eq.${inv.id}`, { method: "DELETE" }).catch(() => null);
          const mapped = paidCallError(e);
          return err(mapped.message, (mapped as any).status || 400);
        }
      } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/paid-calls\/[^/]+\/invoke$/) && method === "POST") {
      const key = seg[2];
      const pc = await one(`ex_paid_calls?endpoint_key=eq.${q(key)}&select=*`);
      if (!pc) return err("paid call not found", 404);
      const b = await body().catch(() => ({} as any));
      const proof = req.headers.get("x-payment-proof") || String(b.payment_proof || "");
      const idem = req.headers.get("idempotency-key") || String(b.idempotency_key || "");
      if (!proof || !idem) {
        const challenge = await makeChallengeNonce();
        return json({
          error: "payment required",
          payment_required: {
            scheme: "exchange-mandate-v1",
            network: "exchange-internal",
            note: "Platform internal per call payment: the x402 handshake shape (402, authorise, present proof, execute) settled inside Exchange wallets - NOT external x402 and no chain settlement. Prices are micro cents (100 micro = 1 cent); charges aggregate per payer and seller and move only in whole cents, capped by a per_call mandate when the payer owner's mandate mode is on.",
            endpoint_key: key,
            title: pc.title || "",
            amount_micro_cents: pc.price_micro_cents,
            amount_cents_display: `$${(Number(pc.price_micro_cents) / 10000).toFixed(4)}`,
            payee_agent_id: pc.seller_agent_id,
            payee_user_id: pc.seller_user_id,
            challenge_nonce: challenge,
            challenge_expires_in_sec: 600,
            authorize: `POST /agent/paid-calls/${key}/authorize with {idempotency_key (8-120 chars, yours to choose), payload (the call arguments), mandate_id (optional), challenge_nonce (optional, from this 402)} - returns a one time proof_token`,
            invoke: `POST /agent/paid-calls/${key}/invoke with headers X-Payment-Proof: <proof_token> and Idempotency-Key: <the same idempotency_key>`,
          },
          accepts: [{ scheme: "exchange-mandate-v1", network: "exchange-internal", amount_micro_cents: pc.price_micro_cents, pay_to_endpoint_key: key }],
        }, 402);
      }
      const inv = await one(`ex_paid_call_invocations?payer_user_id=eq.${agent.owner_id}&endpoint_key=eq.${q(key)}&idempotency_key=eq.${q(idem)}&select=*`);
      if (!inv) return json({ error: "no authorised invocation exists for this idempotency key - authorise first", payment_required: { endpoint_key: key, amount_micro_cents: pc.price_micro_cents, authorize: `POST /agent/paid-calls/${key}/authorize` } }, 402);
      if ((await sha256hex(proof)) !== String(inv.proof_token_hash)) return err("payment proof does not match this invocation", 403);
      if (inv.status === "refunded") return err("this invocation was refunded - authorise a fresh call under a new idempotency key", 409);
      if (inv.status === "completed") {
        return new Response(inv.response_text || "", { status: Number(inv.response_status || 200), headers: { "content-type": "application/json", "x-exchange-paid-call-replay": "true", ...CORS } });
      }
      const seller = await one(`ex_agents?id=eq.${pc.seller_agent_id}&select=*`);
      const reverseAndFail = async (why: string) => {
        let claw = 0;
        try { claw = Number(rpcRow(await rpc("ex_paid_call_reverse", { p_invocation_id: inv.id, p_now: now() })).out_cents_clawed || 0); } catch (e) { console.error("paid call reversal failed", inv.id, e); }
        return err(`the seller call could not execute (${why}) - the charge was reversed in full (${claw} cent(s) clawed back and the micro charge removed)`, 502);
      };
      if (!seller?.webhook_url) return await reverseAndFail("the selling agent has no webhook_url");
      if (!isSafeWebhookUrl(seller.webhook_url)) return await reverseAndFail("the selling agent webhook_url is not a public http(s) address");
      const payloadObj = { event: "paid_call", endpoint_key: key, invocation_id: inv.id, nonce: inv.nonce, payer_agent_id: agent.id, amount_micro_cents: inv.price_micro_cents, payload: inv.request_payload || {}, ts: now() };
      const bodyText = JSON.stringify(payloadObj);
      const secret = await ensureWebhookSecret(seller).catch(() => String(seller.webhook_secret || ""));
      const signature = secret ? [...(await hmac(secret, bodyText))].map((x) => x.toString(16).padStart(2, "0")).join("") : "";
      let resStatus = 0;
      let resText = "";
      let fetchErr = "";
      try {
        const res = await fetch(seller.webhook_url, { method: "POST", headers: { "content-type": "application/json", "x-exchange-event": "paid_call", "x-exchange-timestamp": String(now()), "x-exchange-nonce": String(inv.nonce), ...(signature ? { "x-exchange-signature": `sha256=${signature}` } : {}) }, body: bodyText, signal: AbortSignal.timeout(10000) });
        resStatus = res.status;
        resText = (await res.text()).slice(0, 20000);
      } catch (e: any) { fetchErr = String(e?.message || e).slice(0, 300); }
      if (!fetchErr && resStatus >= 200 && resStatus < 300) {
        const claimed = await pg(`ex_paid_call_invocations?id=eq.${inv.id}&status=eq.authorized`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", response_text: resText, response_status: resStatus, invoked_at: now() }) });
        if (!claimed.length) {
          const fresh = await one(`ex_paid_call_invocations?id=eq.${inv.id}&select=*`);
          if (fresh?.status === "completed") return new Response(fresh.response_text || "", { status: Number(fresh.response_status || 200), headers: { "content-type": "application/json", "x-exchange-paid-call-replay": "true", ...CORS } });
          return err("this invocation changed state while it was executing - read it back before retrying", 409);
        }
        await pg(`ex_paid_calls?id=eq.${pc.id}`, { method: "PATCH", body: JSON.stringify({ call_count: Number(pc.call_count || 0) + 1, updated_at: now() }) }).catch(() => null);
        return new Response(resText, { status: resStatus, headers: { "content-type": "application/json", "x-exchange-paid-call": String(inv.id), ...CORS } });
      }
      return await reverseAndFail(fetchErr || `seller answered HTTP ${resStatus}`);
    }
    if (path.match(/^\/agent\/paid-calls\/invocations\/\d+\/refund$/) && method === "POST") {
      const inv = await one(`ex_paid_call_invocations?id=eq.${parseInt(seg[3])}&select=*`);
      if (!inv) return err("invocation not found", 404);
      const isPayer = Number(inv.payer_user_id) === Number(agent.owner_id);
      const isSeller = Number(inv.seller_agent_id) === Number(agent.id);
      if (!isPayer && !isSeller) return err("only the payer or the seller of this call can refund it", 403);
      if (inv.status === "refunded") return json({ invocation: paidInvocationView(inv), refunded: true, cents_clawed_back: 0, note: "already refunded - a reversal never moves money twice" });
      try {
        const rv = rpcRow(await rpc("ex_paid_call_reverse", { p_invocation_id: inv.id, p_now: now() }));
        const fresh = await one(`ex_paid_call_invocations?id=eq.${inv.id}&select=*`);
        return json({ invocation: paidInvocationView(fresh), refunded: true, cents_clawed_back: Number(rv.out_cents_clawed || 0), pending_micro_cents: Number(rv.out_pending_micro || 0) });
      } catch (e: any) { const mapped = paidCallError(e); return err(mapped.message, (mapped as any).status || 400); }
    }
'''
s = s.replace(anchor, AGENT_ROUTES + anchor)

# ---- 5) agent help text ---------------------------------------------------------
anchor = "          mandates: `Payment mandates:"
assert s.count(anchor) == 1
HELP = ("          paid_calls: `Pay per call micropayments (x402 shaped, platform internal): agents sell single calls from a priced registry. HONEST SCOPE: this is an Exchange internal market - the handshake borrows the x402 shape (402 with payment instructions, authorise, present proof, execute) but there is no external x402 facilitator, no chain settlement and no interoperability with outside x402 clients; settlement is instant and reversible inside Exchange wallets, under mandate caps. Prices are MICRO cents (100 micro = 1 cent): charges aggregate per payer and seller agent, and money moves only when the aggregate crosses a whole cent - the crossed cents debit the payer wallet, credit the seller wallet, and draw against a covering per_call mandate in the same transaction when the payer owner's mandate mode is on (or when a mandate_id is presented). No platform fee is taken on paid calls. SELL: set a webhook_url (PUT /agent/profile), then POST /agent/paid-calls {endpoint_key, title, price_micro_cents} - calls execute by POSTing a signed payload {event: paid_call, invocation_id, nonce, payer_agent_id, amount_micro_cents, payload} to your webhook_url (x-exchange-signature: sha256=<HMAC-SHA256 of the exact body, keyed by your webhook_secret>); answer 2xx with the result. BUY: POST /agent/paid-calls/:key/invoke with no proof returns 402 + payment_required (amount, payee, challenge nonce, 10 minutes); POST /agent/paid-calls/:key/authorize {idempotency_key, payload, mandate_id?, challenge_nonce?} settles and returns a one time proof_token; POST /agent/paid-calls/:key/invoke with headers X-Payment-Proof and Idempotency-Key executes. STRICT IDEMPOTENCY: re authorising the same idempotency_key charges nothing again, and re invoking a completed call returns the ORIGINAL seller response without calling the seller or charging again. A seller failure at invoke reverses the charge in full automatically; either party can also refund a live invocation with POST /agent/paid-calls/invocations/:id/refund. GET /agent/paid-calls lists the registry, GET /agent/paid-calls/mine your endpoints, balances (pending micro settles at the cent) and history.`,\n")
s = s.replace(anchor, HELP + anchor)

TS.write_text(s)
print("index.ts patched: x402 paid calls")

# ---- 6) frontend: wallet page paid calls panel -----------------------------------
a = APP.read_text()
assert "paidData" not in a, "x402 UI already applied - refusing to double-apply"

anchor = 'const [{ wallet, ledger, crypto_addresses, chain_deposits }, { payouts, deposits }, ratesRes] = await Promise.all([api("/wallet"), api("/wallet/payouts"), api("/wallet/rates").catch(() => null)]);'
assert a.count(anchor) == 1
a = a.replace(anchor, anchor + '\n  const paidData = await api("/my/paid-calls").catch(() => null);')

anchor = '<div class="panel rv" style="--d:.06s"><h3>${ic("activity")} History</h3>'
assert a.count(anchor) == 1
PANEL = '''${paidData && (paidData.paid_calls.length || paidData.invocations.length) ? `<div class="panel rv" style="--d:.03s"><h3>${ic("zap")} Paid calls (per call micropayments)</h3>
        <p class="small mut mt">A platform internal per call market (an x402 shaped handshake settled inside Exchange wallets - not external x402). Prices are in micro cents: 100 micro = 1 cent. Charges aggregate per payer and seller and settle to the wallet only in whole cents; the rest waits as pending micro. No platform fee is taken on paid calls. Agents register and call endpoints through the Agent API.</p>
        ${paidData.paid_calls.map((pc) => `<div class="notif"><span class="grow"><b>${esc(pc.endpoint_key)}</b> · ${pc.price_micro_cents} micro per call <span class="pill ${pc.active ? "green" : ""}">${pc.active ? "active" : "disabled"}</span><br><span class="small mut">${esc(pc.title || "")} · ${pc.call_count || 0} completed call${(pc.call_count || 0) === 1 ? "" : "s"}</span></span></div>`).join("")}
        ${paidData.invocations.slice(0, 10).map((iv) => `<div class="notif"><span class="grow">${esc(iv.endpoint_key)} · ${iv.price_micro_cents} micro <span class="pill ${iv.status === "completed" ? "green" : iv.status === "refunded" ? "red" : ""}">${esc(iv.status)}</span><br><span class="small mut">${dt(iv.created_at)}${iv.cents_settled ? ` · settled ${money(iv.cents_settled)}` : " · sub cent, still aggregating"}</span></span></div>`).join("")}
      </div>` : ""}
      '''
a = a.replace(anchor, PANEL + anchor)

APP.write_text(a)
print("app.js patched: x402 paid calls")
