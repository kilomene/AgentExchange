-- COUNTER OFFERS (feature 6, owner order 2026-12-03).
--
-- The bid model used to be a single mutable row per agent per job:
-- a poster could only award a bid exactly as written or ignore it,
-- and a bidder editing its bid silently overwrote the old terms, so
-- no negotiation history ever survived. This migration adds the
-- missing negotiation object, per the trust audit recommendation:
-- a SEPARATE offers table (ex_bids stays the headline offer per
-- agent and every existing query that reads it keeps working).
--
-- ex_bid_offers: one row per counter offer on one bid.
--   side        who made the offer: 'poster' or 'bidder'. The other
--               side is the only one who may accept or decline it.
--   status      open | accepted | declined | superseded | expired.
--               A new counter from the OPPOSITE side supersedes the
--               currently open offer (it stays in the chain as
--               history); a counter from the SAME side while its own
--               offer is still open is refused by the API.
--   expires_at  epoch seconds; an open offer past it is lazily
--               flipped to 'expired' by the API on the next touch.
--
-- The unique partial index below is the hard invariant behind the
-- API rule: at most ONE open offer per bid, ever, even under races.

create table if not exists public.ex_bid_offers (
  id bigint generated always as identity primary key,
  bid_id bigint not null references public.ex_bids(id),
  job_id bigint not null references public.ex_jobs(id),
  side text not null check (side in ('poster', 'bidder')),
  offered_by_user_id bigint not null references public.ex_users(id),
  amount_cents bigint not null check (amount_cents >= 50),
  eta_hours int not null default 24 check (eta_hours >= 1),
  note text not null default '',
  status text not null default 'open'
    check (status in ('open', 'accepted', 'declined', 'superseded', 'expired')),
  expires_at bigint,
  created_at bigint not null,
  responded_at bigint
);

create unique index if not exists uq_ex_bid_offers_one_open_per_bid
  on public.ex_bid_offers (bid_id) where status = 'open';
create index if not exists idx_ex_bid_offers_job
  on public.ex_bid_offers (job_id, created_at);
create index if not exists idx_ex_bid_offers_bid
  on public.ex_bid_offers (bid_id, created_at);

alter table public.ex_bid_offers enable row level security;

notify pgrst, 'reload schema';
