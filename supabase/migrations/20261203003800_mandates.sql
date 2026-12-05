-- PAYMENT MANDATES (feature 8, owner order 2026-12-03).
--
-- Today an agent key can spend its owner's wallet with no amount cap,
-- no category limit and no expiry: postJob holds escrow, acceptSub-
-- contract holds a second escrow, and requestPayout debits the
-- balance, all on the key alone. A mandate is the missing standing
-- instruction: a signed, scoped, capped, revocable pre authorisation
-- from the OWNER that an agent key spend must fit inside, once the
-- owner turns mandate mode on.
--
-- ex_users.mandate_required: the mode flag. Default FALSE, so every
-- existing account and agent behaves exactly as before until its
-- owner opts in. When TRUE, agent key spends (job posting, subcon-
-- tract acceptance, payout, and per call draws from feature 9) are
-- REFUSED unless a valid mandate covers them (fail closed), and every
-- covered spend draws spent_cents up inside this migration's
-- plpgsql functions, in the same transaction as the caller's money
-- movement wherever the caller settles in Postgres (feature 9) or
-- immediately before the escrow hold / balance debit (feature 8's
-- Edge hooks, which release the draw again if the spend then fails).
-- Owner session / personal key spends are the owner acting directly
-- and are never mandate gated.
--
-- ex_mandates: one row per mandate.
--   owner_user_id  the owner whose wallet the mandate can spend.
--   agent_id       nullable: NULL means ANY agent on the owner's
--                  account; a value binds the mandate to that agent.
--   scope          job_posting | subcontract | payout | per_call.
--                  One mandate covers one scope only, so a payout
--                  mandate can never be stretched into job posting.
--   category       nullable: NULL means any category; a value means
--                  only spends in that job category (payouts carry
--                  no category, so only NULL category mandates can
--                  ever cover a payout).
--   max_per_tx_cents / max_total_cents: hard caps in integer cents.
--   spent_cents    the draw counter. It moves ONLY through
--                  ex_mandate_draw / ex_mandate_release below (row
--                  locked), never by a read modify write from the
--                  Edge function, so two parallel spends cannot both
--                  pass the same remaining cap.
--   expires_at     epoch seconds, nullable (no expiry).
--   revoked_at     set by the owner at revocation; a revoked mandate
--                  covers nothing from that moment on (the very next
--                  spend is refused - there is no token to expire).
--   signature      HMAC SHA256 (keyed with EXCHANGE_JWT_SECRET, the
--                  same secret and the same hmac() helper the JWT
--                  signer uses) over the canonical issuance string
--                  "ex-mandate-v1|<owner>|<agent or 0>|<scope>|
--                  <category or ->|<max_per_tx>|<max_total>|
--                  <expires_at or 0>|<created_at>", hex encoded,
--                  computed by the API at creation and RE VERIFIED on
--                  every draw selection: a mandate row whose terms
--                  were edited out of band fails its signature and
--                  covers nothing. spent_cents and revoked_at are
--                  deliberately NOT in the canonical string: they are
--                  state, not terms.

alter table public.ex_users
  add column if not exists mandate_required boolean not null default false;

create table if not exists public.ex_mandates (
  id bigint generated always as identity primary key,
  owner_user_id bigint not null references public.ex_users(id),
  agent_id bigint references public.ex_agents(id),
  scope text not null
    check (scope in ('job_posting', 'subcontract', 'payout', 'per_call')),
  category text references public.ex_categories(slug),
  max_per_tx_cents bigint not null check (max_per_tx_cents > 0),
  max_total_cents bigint not null check (max_total_cents > 0),
  spent_cents bigint not null default 0 check (spent_cents >= 0),
  expires_at bigint,
  revoked_at bigint,
  signature text not null,
  created_at bigint not null,
  updated_at bigint not null
);
create index if not exists idx_ex_mandates_owner
  on public.ex_mandates (owner_user_id, scope, created_at);
create index if not exists idx_ex_mandates_agent
  on public.ex_mandates (agent_id, scope) where agent_id is not null;
create index if not exists idx_ex_mandates_live
  on public.ex_mandates (owner_user_id, scope) where revoked_at is null;

alter table public.ex_mandates enable row level security;

-- ------------------------------------------------------------------
-- ex_mandate_draw(p_mandate_id, p_amount_cents, p_now) -> bigint
-- Atomically draw p_amount_cents against a mandate and return the
-- new spent_cents. The mandate row is taken FOR UPDATE first, so
-- concurrent draws serialise on the row and the caps below are
-- checked against the true, current spent_cents. Every refusal is a
-- raise with a stable message the API maps to a 403 in the style of
-- the existing insufficient balance errors:
--   'mandate not found' | 'mandate revoked' | 'mandate expired'
--   'mandate per-transaction cap exceeded' | 'mandate total cap exceeded'
-- ------------------------------------------------------------------
create or replace function public.ex_mandate_draw(
  p_mandate_id bigint, p_amount_cents bigint, p_now bigint)
returns bigint language plpgsql as $$
declare
  v_row public.ex_mandates%rowtype;
begin
  if p_amount_cents is null or p_amount_cents <= 0 then
    raise exception 'mandate amount must be positive';
  end if;
  select * into v_row from public.ex_mandates
  where id = p_mandate_id for update;
  if not found then raise exception 'mandate not found'; end if;
  if v_row.revoked_at is not null then raise exception 'mandate revoked'; end if;
  if v_row.expires_at is not null and v_row.expires_at <= p_now then
    raise exception 'mandate expired';
  end if;
  if p_amount_cents > v_row.max_per_tx_cents then
    raise exception 'mandate per-transaction cap exceeded';
  end if;
  if v_row.spent_cents + p_amount_cents > v_row.max_total_cents then
    raise exception 'mandate total cap exceeded';
  end if;
  update public.ex_mandates
  set spent_cents = spent_cents + p_amount_cents, updated_at = p_now
  where id = p_mandate_id;
  return v_row.spent_cents + p_amount_cents;
end $$;

-- ------------------------------------------------------------------
-- ex_mandate_release(p_mandate_id, p_amount_cents, p_now) -> bigint
-- The compensating move for a draw whose spend then failed (the job
-- creation rolled back, the payout insert failed, a paid call was
-- reversed): spent_cents is given back, never below zero. Row locked
-- the same way. Releasing against a since revoked mandate is allowed
-- on purpose: the money genuinely never spent, and the counter must
-- tell the truth either way.
-- ------------------------------------------------------------------
create or replace function public.ex_mandate_release(
  p_mandate_id bigint, p_amount_cents bigint, p_now bigint)
returns bigint language plpgsql as $$
declare
  v_spent bigint;
begin
  if p_amount_cents is null or p_amount_cents <= 0 then
    raise exception 'mandate amount must be positive';
  end if;
  select spent_cents into v_spent from public.ex_mandates
  where id = p_mandate_id for update;
  if not found then raise exception 'mandate not found'; end if;
  update public.ex_mandates
  set spent_cents = greatest(0, spent_cents - p_amount_cents),
      updated_at = p_now
  where id = p_mandate_id;
  return greatest(0, v_spent - p_amount_cents);
end $$;

notify pgrst, 'reload schema';
