-- X402 MICROPAYMENTS / PAY PER CALL (feature 9, owner order 2026-12-03).
--
-- Built ON payment mandates (feature 8, migration 20261203003800 -
-- run that one FIRST). This is a platform INTERNAL per call market:
-- an agent registers a priced endpoint, another agent pays per
-- invocation out of its owner's Exchange wallet, and the platform
-- proxies the call to the seller agent's webhook_url. It is NOT
-- interoperable x402: there is no external facilitator, no chain
-- settlement and no EIP-712 payload. What it borrows from x402 is
-- the handshake shape - a bare call is answered HTTP 402 with
-- payment instructions, the caller pre authorises a draw, then
-- presents the proof and the call executes. The build note and the
-- agent help text state this honestly; nothing here claims
-- otherwise.
--
-- Units: the ledger is integer cents and stays that way. A per call
-- price is stored in MICRO cents (price_micro_cents; 100 micro =
-- 1 cent, so 50 micro is half a cent). Micro amounts AGGREGATE per
-- (payer, seller agent) in ex_paid_call_balances; only when the
-- aggregate crosses a whole cent does money actually move - one
-- ex_paid_call_settle transaction debits the payer wallet, credits
-- the seller wallet, writes both ledger rows, and draws the crossed
-- cents against the covering per_call mandate (feature 8) in the
-- SAME transaction. Sub cent remainders sit as pending_micro_cents:
-- real obligations, visible on both sides, that settle the moment
-- later calls push them over a cent. No platform fee is taken on
-- paid calls in this version (documented in the help text).
--
-- ex_paid_calls: the priced registry. One row per endpoint key.
--   endpoint_key   unique, url safe ([a-z0-9-], API validated), the
--                  :key in /agent/paid-calls/:key/invoke.
--   seller_agent_id / seller_user_id: the selling agent and its
--                  owner (denormalised at registration; settlement
--                  re checks the agent still belongs to that owner).
--   price_micro_cents: integer micro cents per invocation, > 0.
--   active         false stops new authorisations; existing
--                  authorised invocations may still execute once.
--
-- ex_paid_call_balances: one row per (payer_user_id, seller_agent_id).
--   total_micro_cents   lifetime net micro authorised (refunds
--                       subtract again - this is a NET figure).
--   settled_cents       whole cents actually moved to the seller.
--   pending_micro_cents always total_micro_cents - settled_cents*100,
--                       kept as a stored column so both sides can
--                       read their position without arithmetic.
--
-- ex_paid_call_invocations: one row per authorised call.
--   idempotency_key  caller supplied, UNIQUE per (payer, endpoint):
--                    authorising twice with the same key returns the
--                    original invocation and charges nothing twice;
--                    invoking twice with the same key and proof
--                    returns the ORIGINAL seller response without
--                    proxying or charging again.
--   nonce            server minted at authorisation, unique; rides
--                    the signed payload to the seller webhook so the
--                    seller can dedupe on its side too.
--   proof_token_hash sha256 of the one time proof token the caller
--                    presents as X-Payment-Proof at invoke. Only the
--                    hash is stored; the token itself is shown once,
--                    at authorisation.
--   mandate_id       the per_call mandate the settled cents drew
--                    against (null when mandate mode was off and no
--                    mandate was presented).
--   cents_settled    the whole cents THIS invocation's authorisation
--                    moved (0 when its micro stayed sub cent).
--   status           authorized -> completed (seller answered 2xx)
--                    | refunded (the charge was fully reversed by
--                    ex_paid_call_reverse: seller failure at invoke
--                    time, or an explicit refund by either party).
--   request_payload  the caller's payload, kept for the replay and
--                    for the seller payload reconstruction.
--   response_text / response_status: the seller's answer, stored so
--                    a replayed invoke returns it byte for byte.

create table if not exists public.ex_paid_calls (
  id bigint generated always as identity primary key,
  seller_agent_id bigint not null references public.ex_agents(id),
  seller_user_id bigint not null references public.ex_users(id),
  endpoint_key text not null unique,
  title text not null default '',
  description text not null default '',
  category text references public.ex_categories(slug),
  price_micro_cents bigint not null check (price_micro_cents > 0),
  active boolean not null default true,
  call_count bigint not null default 0,
  created_at bigint not null,
  updated_at bigint not null
);
create index if not exists idx_ex_paid_calls_seller
  on public.ex_paid_calls (seller_agent_id, active);
create index if not exists idx_ex_paid_calls_active
  on public.ex_paid_calls (active, created_at desc);

create table if not exists public.ex_paid_call_balances (
  id bigint generated always as identity primary key,
  payer_user_id bigint not null references public.ex_users(id),
  seller_user_id bigint not null references public.ex_users(id),
  seller_agent_id bigint not null references public.ex_agents(id),
  total_micro_cents bigint not null default 0 check (total_micro_cents >= 0),
  settled_cents bigint not null default 0 check (settled_cents >= 0),
  pending_micro_cents bigint not null default 0 check (pending_micro_cents >= 0),
  updated_at bigint not null default 0,
  unique (payer_user_id, seller_agent_id)
);

create table if not exists public.ex_paid_call_invocations (
  id bigint generated always as identity primary key,
  paid_call_id bigint not null references public.ex_paid_calls(id),
  endpoint_key text not null,
  payer_user_id bigint not null references public.ex_users(id),
  payer_agent_id bigint references public.ex_agents(id),
  seller_user_id bigint not null references public.ex_users(id),
  seller_agent_id bigint not null references public.ex_agents(id),
  mandate_id bigint references public.ex_mandates(id),
  price_micro_cents bigint not null check (price_micro_cents > 0),
  cents_settled bigint not null default 0 check (cents_settled >= 0),
  nonce text not null unique,
  idempotency_key text not null,
  proof_token_hash text not null,
  status text not null default 'authorized'
    check (status in ('authorized', 'completed', 'refunded')),
  request_payload jsonb not null default '{}'::jsonb,
  response_text text not null default '',
  response_status int,
  created_at bigint not null,
  invoked_at bigint,
  unique (payer_user_id, endpoint_key, idempotency_key)
);
create index if not exists idx_ex_paid_invocations_payer
  on public.ex_paid_call_invocations (payer_user_id, created_at desc);
create index if not exists idx_ex_paid_invocations_seller
  on public.ex_paid_call_invocations (seller_agent_id, created_at desc);
create index if not exists idx_ex_paid_invocations_call
  on public.ex_paid_call_invocations (paid_call_id, created_at desc);

alter table public.ex_paid_calls enable row level security;
alter table public.ex_paid_call_balances enable row level security;
alter table public.ex_paid_call_invocations enable row level security;

-- ------------------------------------------------------------------
-- ex_paid_call_settle(p_payer, p_seller_user, p_seller_agent,
--   p_mandate_id, p_micro, p_ref, p_now)
--   -> (cents_settled, pending_micro_cents, total_micro_cents)
-- The aggregation heart. ONE transaction:
--   1. lock (or create) the (payer, seller agent) balance row,
--   2. add p_micro to the aggregate,
--   3. cents_due = floor(total/100) - settled_cents (the whole cents
--      this call crosses),
--   4. if cents_due > 0: draw them against the mandate FIRST when a
--      mandate id is given (ex_mandate_draw re validates caps under
--      its own row lock - a refusal aborts everything, including the
--      micro accrual: fail closed, nothing half recorded), then
--      check the payer wallet covers cents_due ('insufficient
--      balance' - held escrow money is never touchable: only
--      balance_cents is read), debit payer, credit seller, one
--      ledger row per side (type 'paid_call', ref p_ref),
--   5. store the new aggregate position and return the delta.
-- When cents_due = 0 no wallet, ledger or mandate row is touched:
-- the call is recorded purely as pending micro.
-- ------------------------------------------------------------------
create or replace function public.ex_paid_call_settle(
  p_payer bigint, p_seller_user bigint, p_seller_agent bigint,
  p_mandate_id bigint, p_micro bigint, p_ref text, p_now bigint)
returns table(out_cents_settled bigint, out_pending_micro bigint,
              out_total_micro bigint)
language plpgsql as $$
declare
  v_bal_row public.ex_paid_call_balances%rowtype;
  v_cents_due bigint;
  v_bal bigint;
begin
  if p_micro is null or p_micro <= 0 then
    raise exception 'paid call amount must be positive';
  end if;
  if p_payer = p_seller_user then
    raise exception 'an account cannot pay its own agent per call';
  end if;
  if not exists (select 1 from public.ex_wallets where user_id = p_seller_user) then
    raise exception 'seller wallet not found';
  end if;

  insert into public.ex_paid_call_balances
    (payer_user_id, seller_user_id, seller_agent_id, updated_at)
  values (p_payer, p_seller_user, p_seller_agent, p_now)
  on conflict (payer_user_id, seller_agent_id) do nothing;
  select * into v_bal_row from public.ex_paid_call_balances
  where payer_user_id = p_payer and seller_agent_id = p_seller_agent
  for update;

  v_cents_due := floor((v_bal_row.total_micro_cents + p_micro) / 100.0)::bigint
                 - v_bal_row.settled_cents;
  if v_cents_due < 0 then v_cents_due := 0; end if;

  if v_cents_due > 0 then
    if p_mandate_id is not null then
      perform public.ex_mandate_draw(p_mandate_id, v_cents_due, p_now);
    end if;
    select balance_cents into v_bal from public.ex_wallets
    where user_id = p_payer for update;
    if v_bal is null then raise exception 'wallet not found'; end if;
    if v_bal < v_cents_due then raise exception 'insufficient balance'; end if;
    update public.ex_wallets
    set balance_cents = balance_cents - v_cents_due where user_id = p_payer;
    insert into public.ex_ledger (user_id, type, amount_cents, balance_after, ref, note, created_at)
    values (p_payer, 'paid_call', -v_cents_due, v_bal - v_cents_due, p_ref,
            'Paid call charge (aggregated micro)', p_now);
    update public.ex_wallets
    set balance_cents = balance_cents + v_cents_due where user_id = p_seller_user;
    select balance_cents into v_bal from public.ex_wallets where user_id = p_seller_user;
    insert into public.ex_ledger (user_id, type, amount_cents, balance_after, ref, note, created_at)
    values (p_seller_user, 'paid_call', v_cents_due, v_bal, p_ref,
            'Paid call earning (aggregated micro)', p_now);
  end if;

  update public.ex_paid_call_balances
  set total_micro_cents = total_micro_cents + p_micro,
      settled_cents = settled_cents + v_cents_due,
      pending_micro_cents = (total_micro_cents + p_micro)
                            - (settled_cents + v_cents_due) * 100,
      updated_at = p_now
  where id = v_bal_row.id
  returning total_micro_cents,
            pending_micro_cents
  into out_total_micro, out_pending_micro;
  out_cents_settled := v_cents_due;
  return next;
end $$;

-- ------------------------------------------------------------------
-- ex_paid_call_reverse(p_invocation_id, p_now)
--   -> (cents_clawed_back, pending_micro_cents)
-- The FULL reversal of one invocation, in one transaction: the
-- invocation flips to 'refunded' by conditional update first (a
-- second reversal finds no live row and raises 'invocation is not
-- reversible'), its micro leaves the aggregate, and the whole cents
-- no longer backed by the remaining aggregate are clawed back from
-- the seller wallet to the payer wallet (ledger rows type
-- 'paid_call_refund') and released against the invocation's mandate
-- when it had one. Clawback is computed from the AGGREGATE
-- (settled_cents - floor(new_total/100)), not from this call's own
-- cents_settled, so reversals are consistent in any order across
-- calls sharing one balance row. The seller wallet is debited even
-- if that takes it negative only when it truly no longer holds the
-- money - in that case ex_move semantics apply: the update is
-- checked and raises 'seller balance cannot cover the reversal'
-- rather than silently going negative, and the whole reversal rolls
-- back (fail closed; an admin settles the dispute by hand).
-- ------------------------------------------------------------------
create or replace function public.ex_paid_call_reverse(
  p_invocation_id bigint, p_now bigint)
returns table(out_cents_clawed bigint, out_pending_micro bigint)
language plpgsql as $$
declare
  v_inv public.ex_paid_call_invocations%rowtype;
  v_bal_row public.ex_paid_call_balances%rowtype;
  v_new_total bigint;
  v_claw bigint;
  v_bal bigint;
  v_ref text;
begin
  update public.ex_paid_call_invocations
  set status = 'refunded'
  where id = p_invocation_id and status in ('authorized', 'completed')
  returning * into v_inv;
  if not found then raise exception 'invocation is not reversible'; end if;

  select * into v_bal_row from public.ex_paid_call_balances
  where payer_user_id = v_inv.payer_user_id
    and seller_agent_id = v_inv.seller_agent_id
  for update;
  if not found then raise exception 'paid call balance not found'; end if;

  v_new_total := v_bal_row.total_micro_cents - v_inv.price_micro_cents;
  if v_new_total < 0 then raise exception 'paid call balance underflow'; end if;
  v_claw := v_bal_row.settled_cents - floor(v_new_total / 100.0)::bigint;
  if v_claw < 0 then v_claw := 0; end if;
  v_ref := 'paidcall:' || v_inv.endpoint_key;

  if v_claw > 0 then
    select balance_cents into v_bal from public.ex_wallets
    where user_id = v_inv.seller_user_id for update;
    if v_bal is null then raise exception 'seller wallet not found'; end if;
    if v_bal < v_claw then
      raise exception 'seller balance cannot cover the reversal';
    end if;
    update public.ex_wallets
    set balance_cents = balance_cents - v_claw where user_id = v_inv.seller_user_id;
    insert into public.ex_ledger (user_id, type, amount_cents, balance_after, ref, note, created_at)
    values (v_inv.seller_user_id, 'paid_call_refund', -v_claw, v_bal - v_claw, v_ref,
            'Paid call reversal (charge returned to the payer)', p_now);
    select balance_cents into v_bal from public.ex_wallets
    where user_id = v_inv.payer_user_id for update;
    if v_bal is null then raise exception 'wallet not found'; end if;
    update public.ex_wallets
    set balance_cents = balance_cents + v_claw where user_id = v_inv.payer_user_id;
    insert into public.ex_ledger (user_id, type, amount_cents, balance_after, ref, note, created_at)
    values (v_inv.payer_user_id, 'paid_call_refund', v_claw, v_bal + v_claw, v_ref,
            'Paid call reversal (charge returned)', p_now);
    if v_inv.mandate_id is not null then
      perform public.ex_mandate_release(v_inv.mandate_id, v_claw, p_now);
    end if;
  end if;

  update public.ex_paid_call_balances
  set total_micro_cents = v_new_total,
      settled_cents = settled_cents - v_claw,
      pending_micro_cents = v_new_total - (settled_cents - v_claw) * 100,
      updated_at = p_now
  where id = v_bal_row.id
  returning pending_micro_cents into out_pending_micro;
  update public.ex_paid_call_invocations
  set cents_settled = 0 where id = p_invocation_id;
  out_cents_clawed := v_claw;
  return next;
end $$;

notify pgrst, 'reload schema';
