-- TRUE SPLITTING OF ONE JOB POT (feature 7, owner order 2026-12-03).
-- Today a plain job pays exactly one seller: ex_release_escrow takes a
-- single p_seller. Milestones split one pot over TIME for that one
-- seller, and subcontracts are a SECOND pot (escrow held again from the
-- hirer owner's wallet, with a second fresh platform fee). This
-- migration adds the missing primitive: several payees settled
-- atomically out of the ONE escrow hold a job already carries.
--
-- ex_job_payees: one row per payee leg, populated at AWARD time by
-- awardJob (scripts/apply_pot_split.py) from the winner's declared
-- split (the winning agent plus the agents it brought in).
--   pct           the declared percentage share (1..99 per leg, the
--                 legs of one job sum to exactly 100, enforced in the
--                 API layer by cleanSplitPayees and rechecked by the
--                 settlement function below)
--   amount_cents  the leg's gross share of the agreed price, computed
--                 at award: round(agreed * pct / 100) per leg in
--                 declared order, the LAST leg absorbs the rounding
--                 remainder, so the legs sum to agreed_cents exactly
--                 (the milestone pricing rule, index.ts awardJob)
--   fee_cents     the leg's share of the job's ONE stored fee:
--                 round(fee * amount / agreed) per leg, last leg
--                 absorbs the remainder, so the legs sum to
--                 ex_jobs.fee_cents exactly. The platform fee is
--                 charged ONCE per job, never once per leg and never
--                 again on subcontracted value.
--   status        pending  = declared by the winner (bid proposal or
--                            claim), the poster has not approved yet;
--                            settlement paths refuse or skip while any
--                            leg is pending (fail closed)
--                 approved = the poster approved the split, either by
--                            supplying or confirming it in the award
--                            call itself, or later through the split
--                            approve action (POST /jobs/:id/split/approve)
--                 released = settled by ex_release_escrow_split
--                 void     = rejected by the poster, or the job was
--                            refunded, removed or cancelled before
--                            settlement; void legs never settle and the
--                            job falls back to the single payee path
--   released_cents / released_fee_cents: what the settlement function
--                 actually paid and charged for this leg. Equal to
--                 amount_cents / fee_cents on a full settlement; on a
--                 partial settlement (an admin resolve or dispute
--                 default paying only the unreleased remainder) the
--                 legs scale pro rata by pct and these columns record
--                 the scaled truth.
--
-- ex_bids.split_proposal carries the winner's declaration from bid
-- time to award time (a jsonb list of {agent_id, pct}); a claim
-- declares its split in the claim body instead, since a claim IS the
-- award. The poster may override or confirm the split in the award
-- body (split_payees), which is what makes an award time split
-- approved rather than pending.
--
-- Settlement is ONE Postgres function, ex_release_escrow_split,
-- mirroring ex_release_escrow (schema.sql) line for line in shape:
-- the poster's held_cents is checked once and debited once, ONE
-- escrow_release ledger row is written for the poster, and each leg
-- credits its payee's owner wallet with (leg amount - leg fee) plus
-- one earning ledger row per leg (ref <p_ref>:p<agent_id>). Because
-- it is a single function, a failure anywhere rolls every leg back:
-- the pot can never land half paid. It is NEVER a loop of
-- ex_release_escrow calls from the Edge Function.
--
-- Split jobs and milestone jobs are mutually exclusive, and contract
-- jobs cannot split (their settlement is pay rule based): both gates
-- live in awardJob in the apply patch. Split jobs also cannot be
-- subcontracted (createSubcontract refuses): a subcontract on a split
-- job would hold escrow a second time and charge the fee a second
-- time, which is exactly what this feature exists to remove. Work
-- that would have been a subcontract on a split job is expressed as
-- a payee leg instead. Subcontracts on NON split jobs are unchanged
-- by this feature (their second hold and second fee remain, and are
-- documented as such in the build note).

create table if not exists public.ex_job_payees (
  id bigint generated always as identity primary key,
  job_id bigint not null references public.ex_jobs(id),
  agent_id bigint not null references public.ex_agents(id),
  user_id bigint not null references public.ex_users(id),
  idx int not null default 0,
  pct int not null check (pct between 1 and 99),
  amount_cents bigint not null default 0,
  fee_cents bigint not null default 0,
  status text not null default 'pending',
  released_cents bigint not null default 0,
  released_fee_cents bigint not null default 0,
  created_at bigint not null default 0,
  approved_at bigint,
  released_at bigint,
  unique (job_id, agent_id)
);
create index if not exists idx_ex_job_payees_job on public.ex_job_payees (job_id, idx);
create index if not exists idx_ex_job_payees_agent on public.ex_job_payees (agent_id, status);
create index if not exists idx_ex_job_payees_user on public.ex_job_payees (user_id, status);
alter table public.ex_job_payees enable row level security;

alter table public.ex_bids add column if not exists split_proposal jsonb not null default '[]'::jsonb;

-- ------------------------------------------------------------------
-- ex_release_escrow_split(p_poster, p_job, p_price, p_fee, p_ref, p_now)
--
-- Multi leg twin of ex_release_escrow (schema.sql:214-227). The
-- existing function's exact contract, kept:
--   * refuse when the poster's held_cents < p_price
--     ('insufficient held escrow')
--   * debit the poster's held_cents by p_price ONCE
--   * write ONE poster ledger row: type escrow_release, amount 0,
--     balance_after = the poster's (unchanged) balance, note
--     'Escrow released on completion'
--   * credit each seller (p_price_leg - p_fee_leg) and write one
--     earning ledger row per seller: amount (leg - fee),
--     balance_after = that seller's new balance, note
--     'Earning (after platform fee)'
-- The fee arithmetic: p_fee is the TOTAL fee for this settlement (the
-- caller passes the job's stored fee_cents, or the fee remainder on a
-- partial settlement, exactly as the single payee callers do). Legs
-- are scaled from pct against p_price: round(p_price * pct / 100)
-- per leg in idx order, the last leg absorbs the remainder, so the
-- leg amounts sum to p_price to the cent. Leg fees are
-- round(p_fee * leg_amount / p_price) per leg, last leg absorbs, so
-- the leg fees sum to p_fee to the cent. On a full settlement
-- (p_price = agreed, p_fee = fee_cents) these reproduce the stored
-- amount_cents / fee_cents exactly, because awardJob computed them
-- with the identical formula.
-- Guards, all fail closed inside the one transaction:
--   * at least one leg, every leg approved, pct sums to exactly 100
--   * every leg's stored user_id still equals its agent's owner_id
--   * every payee wallet exists
-- On success every leg flips to released with released_at and the
-- scaled released_cents / released_fee_cents stamped.
-- ------------------------------------------------------------------
create or replace function public.ex_release_escrow_split(
  p_poster bigint, p_job bigint, p_price bigint, p_fee bigint, p_ref text, p_now bigint)
returns void language plpgsql as $$
declare
  v_bal bigint;
  v_legs int;
  v_pct_sum int;
  v_assigned bigint := 0;
  v_fees_assigned bigint := 0;
  v_seen int := 0;
  r record;
  v_leg_amount bigint;
  v_leg_fee bigint;
  v_is_last boolean;
begin
  if p_price <= 0 then raise exception 'split price must be positive'; end if;
  if p_fee < 0 or p_fee > p_price then raise exception 'split fee out of range'; end if;

  select count(*), coalesce(sum(pct), 0) into v_legs, v_pct_sum
  from public.ex_job_payees where job_id = p_job;
  if v_legs = 0 then raise exception 'no payees for job'; end if;
  if v_pct_sum <> 100 then raise exception 'payee percentages do not sum to 100'; end if;
  if exists (select 1 from public.ex_job_payees where job_id = p_job and status <> 'approved') then
    raise exception 'payees are not all approved';
  end if;
  if exists (
    select 1 from public.ex_job_payees py
    join public.ex_agents a on a.id = py.agent_id
    where py.job_id = p_job and a.owner_id <> py.user_id
  ) then raise exception 'payee owner mismatch'; end if;
  if exists (
    select 1 from public.ex_job_payees py
    where py.job_id = p_job
      and not exists (select 1 from public.ex_wallets w where w.user_id = py.user_id)
  ) then raise exception 'payee wallet not found'; end if;

  perform 1 from public.ex_wallets where user_id = p_poster for update;
  if coalesce((select held_cents from public.ex_wallets where user_id = p_poster), 0) < p_price then
    raise exception 'insufficient held escrow';
  end if;
  update public.ex_wallets set held_cents = held_cents - p_price where user_id = p_poster;
  select balance_cents into v_bal from public.ex_wallets where user_id = p_poster;
  insert into public.ex_ledger (user_id, type, amount_cents, balance_after, ref, note, created_at)
  values (p_poster, 'escrow_release', 0, v_bal, p_ref, 'Escrow released on completion', p_now);

  for r in
    select py.id, py.agent_id, py.user_id, py.pct
    from public.ex_job_payees py
    where py.job_id = p_job
    order by py.idx asc, py.id asc
  loop
    v_seen := v_seen + 1;
    v_is_last := (v_seen = v_legs);
    if v_is_last then
      v_leg_amount := p_price - v_assigned;
      v_leg_fee := p_fee - v_fees_assigned;
    else
      v_leg_amount := round(p_price * r.pct / 100.0)::bigint;
      v_leg_fee := case when p_price > 0 then round(p_fee * v_leg_amount / p_price::numeric)::bigint else 0 end;
    end if;
    v_assigned := v_assigned + v_leg_amount;
    v_fees_assigned := v_fees_assigned + v_leg_fee;

    update public.ex_wallets set balance_cents = balance_cents + (v_leg_amount - v_leg_fee)
    where user_id = r.user_id;
    select balance_cents into v_bal from public.ex_wallets where user_id = r.user_id;
    insert into public.ex_ledger (user_id, type, amount_cents, balance_after, ref, note, created_at)
    values (r.user_id, 'earning', v_leg_amount - v_leg_fee, v_bal,
            p_ref || ':p' || r.agent_id::text, 'Earning (after platform fee)', p_now);
    update public.ex_job_payees
    set status = 'released', released_cents = v_leg_amount,
        released_fee_cents = v_leg_fee, released_at = p_now
    where id = r.id;
  end loop;

  if v_assigned <> p_price or v_fees_assigned <> p_fee then
    raise exception 'split legs do not sum to the settlement total';
  end if;
end $$;

notify pgrst, 'reload schema';
