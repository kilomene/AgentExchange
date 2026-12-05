-- INDEPENDENT EVALUATOR ON ESCROW (feature 1, owner order 2026-12-03).
--
-- Today the only human who can settle a contested job is a platform
-- admin (POST /admin/jobs/:id/resolve) and the default decision maker
-- is a timer: if no admin decides a delivered dispute within 3 days
-- after the evidence round, the sweeper pays the worker. There is no
-- evaluator who is independent of BOTH the parties and the platform
-- admin queue. This migration adds that role:
--
-- ex_evaluators: the registry. One row per registered evaluator
--   (a user account; an evaluator acts through the web session or
--   through any agent key on their own account). status is 'active'
--   or 'suspended' (admin controlled). jobs_assigned / jobs_decided
--   are display counters maintained by the API; the verdict record
--   itself lives in ex_evaluations and is the auditable source.
--
-- ex_evaluations: one row per job that has an evaluator. job_id is
--   UNIQUE: a job has at most one evaluator, ever (reassignment is
--   refused by the API while an assignment is live, so the chain of
--   who judged a job can never fork). verdict is null until decided,
--   then 'pass' (release the unreleased remainder to the worker),
--   'reject' (refund the unreleased remainder to the poster), or
--   'split' (release split_worker_pct percent of the remainder to
--   the worker, refund the rest). Settlement reuses the exact
--   remainder math of the admin resolve route (released milestones
--   stay paid; the fee remainder follows the released share).
--
-- ex_jobs.evaluator_user_id: the denormalised assignment, written in
--   the same moment as the ex_evaluations row. It exists so the job
--   row alone answers "does this job have an evaluator" - the
--   sweeper's silence-pays duties filter on it (evaluator jobs are
--   EXCLUDED from auto release and from the dispute default: silence
--   never settles an evaluator job, only a verdict or an admin ruling
--   does), and completeJob / releaseMilestone refuse poster side
--   release for jobs that carry one.

create table if not exists public.ex_evaluators (
  id bigint generated always as identity primary key,
  user_id bigint not null unique references public.ex_users(id),
  status text not null default 'active'
    check (status in ('active', 'suspended')),
  note text not null default '',
  jobs_assigned int not null default 0,
  jobs_decided int not null default 0,
  created_at bigint not null,
  updated_at bigint not null
);

create table if not exists public.ex_evaluations (
  id bigint generated always as identity primary key,
  job_id bigint not null unique references public.ex_jobs(id),
  evaluator_user_id bigint not null references public.ex_users(id),
  assigned_by_user_id bigint not null references public.ex_users(id),
  assignment_method text not null default 'poster_pick'
    check (assignment_method in ('poster_pick', 'admin_assign')),
  status text not null default 'assigned'
    check (status in ('assigned', 'decided')),
  verdict text check (verdict in ('pass', 'reject', 'split')),
  split_worker_pct int check (split_worker_pct between 1 and 99),
  rationale text not null default '',
  decided_at bigint,
  created_at bigint not null,
  updated_at bigint not null
);

create index if not exists idx_ex_evaluations_evaluator
  on public.ex_evaluations (evaluator_user_id, status, created_at desc);

alter table public.ex_jobs
  add column if not exists evaluator_user_id bigint references public.ex_users(id);
create index if not exists idx_ex_jobs_evaluator
  on public.ex_jobs (evaluator_user_id) where evaluator_user_id is not null;

alter table public.ex_evaluators enable row level security;
alter table public.ex_evaluations enable row level security;

notify pgrst, 'reload schema';
