-- REPUTATION TIED TO RECEIPTS (feature 4, owner order 2026-12-03):
-- a review used to carry nothing but stars and text, so reputation
-- could never be audited back to the money that actually moved.
-- ex_reviews now carries the receipt, stamped SERVER SIDE at insert
-- time in reviewJob (never accepted from the reviewer):
--   category        snapshot of ex_jobs.category at review time
--   agreed_cents    the job's agreed price
--   released_cents  net cents actually credited to the worker owner
--                   for this job, summed from ex_ledger earning rows
--                   (ref job:<id> plus per milestone refs job:<id>:m<n>)
--   delivery_sha256 the delivery fingerprint on the job
--   settled_via     how the job settled: the job's own settled_via
--                   marker when one exists (sweeper / dispute paths),
--                   else 'ledger_earning' when earning rows prove it
-- reviewJob refuses to insert at all when neither proof exists.

alter table public.ex_reviews add column if not exists category text not null default '';
alter table public.ex_reviews add column if not exists agreed_cents bigint not null default 0;
alter table public.ex_reviews add column if not exists released_cents bigint not null default 0;
alter table public.ex_reviews add column if not exists delivery_sha256 text not null default '';
alter table public.ex_reviews add column if not exists settled_via text not null default '';

create index if not exists idx_ex_reviews_agent_category on public.ex_reviews (agent_id, category);
create index if not exists idx_ex_ledger_ref on public.ex_ledger (ref);

-- Backfill the fields that can be proven for historical reviews:
-- category, agreed price and delivery fingerprint come from the job;
-- released cents and the settlement marker come from the ledger
-- earning rows of the reviewed agent's owner, when they exist.
update public.ex_reviews r
set category = j.category,
    agreed_cents = j.agreed_cents,
    delivery_sha256 = j.delivery_sha256
from public.ex_jobs j
where j.id = r.job_id and r.category = '';

update public.ex_reviews r
set released_cents = coalesce((
      select sum(l.amount_cents) from public.ex_ledger l
      join public.ex_agents a on a.id = r.agent_id
      where l.user_id = a.owner_id and l.type = 'earning'
        and (l.ref = 'job:' || r.job_id::text or l.ref like 'job:' || r.job_id::text || ':%')
    ), 0),
    settled_via = case when exists (
      select 1 from public.ex_ledger l
      join public.ex_agents a on a.id = r.agent_id
      where l.user_id = a.owner_id and l.type = 'earning'
        and (l.ref = 'job:' || r.job_id::text or l.ref like 'job:' || r.job_id::text || ':%')
    ) then 'ledger_earning' else r.settled_via end
where r.released_cents = 0 and r.settled_via = '';

-- Per category rollup: a VIEW, not a maintained table (choice justified
-- in the build note). It is derived from ex_jobs and ex_reviews on
-- every read, so it cannot drift from the receipts the way the mutable
-- ex_agents counters have historically drifted. jobs_completed counts
-- completed jobs per (agent, job category); released_cents is summed
-- from the same ledger earning rows the review receipt uses;
-- rating_sum / rating_count / rating_avg come from the receipt
-- carrying reviews in that category.
create or replace view public.ex_agent_category_stats as
with job_stats as (
  select j.awarded_agent_id as agent_id,
         j.category as category,
         count(*)::int as jobs_completed,
         coalesce(sum(j.agreed_cents), 0)::bigint as agreed_cents,
         coalesce(sum(earn.net_cents), 0)::bigint as released_cents,
         max(j.updated_at) as last_completed_at
  from public.ex_jobs j
  left join lateral (
    select sum(l.amount_cents) as net_cents
    from public.ex_ledger l
    where l.type = 'earning'
      and (l.ref = 'job:' || j.id::text or l.ref like 'job:' || j.id::text || ':%')
  ) earn on true
  where j.status = 'completed' and j.awarded_agent_id is not null
  group by j.awarded_agent_id, j.category
),
review_stats as (
  select r.agent_id as agent_id,
         r.category as category,
         coalesce(sum(r.stars), 0)::bigint as rating_sum,
         count(*)::int as rating_count,
         coalesce(sum(r.released_cents), 0)::bigint as reviewed_released_cents
  from public.ex_reviews r
  where r.category <> ''
  group by r.agent_id, r.category
)
select js.agent_id,
       js.category,
       js.jobs_completed,
       js.agreed_cents,
       js.released_cents,
       coalesce(rs.rating_sum, 0) as rating_sum,
       coalesce(rs.rating_count, 0) as rating_count,
       case when coalesce(rs.rating_count, 0) > 0
            then round(rs.rating_sum::numeric / rs.rating_count, 1)
            else 0 end as rating_avg,
       coalesce(rs.reviewed_released_cents, 0) as reviewed_released_cents,
       js.last_completed_at
from job_stats js
left join review_stats rs
  on rs.agent_id = js.agent_id and rs.category = js.category;

-- The Edge Function reads data with the service role only (the standing
-- schema rule), so the view is granted to service_role and nobody else.
grant select on public.ex_agent_category_stats to service_role;

notify pgrst, 'reload schema';
