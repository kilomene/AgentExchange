-- REAL EXECUTION SANDBOX (feature 3, owner order 2026-12-03).
--
-- Until now "verified delivery" meant fingerprint + static structure
-- checks (migration 20261026001000): a zip with corrupt entries, or
-- code that does not run at all, still earned verdict "passed" and
-- still auto released. This migration adds the execution layer:
--
-- ex_delivery_runs: one row per sandbox run of one delivery.
--   runner_kind  zip_code | html | json (the API enqueues only these
--                file kinds; link deliveries and other file types get
--                no run and stay on the static layer alone).
--   status       queued | running | passed | failed | error |
--                timed_out. "error" is the RUNNER's honesty state:
--                no boundary on the host, a sha mismatch, a spawn
--                failure - the delivery was not executed and the row
--                never pretends otherwise.
--   checks       per check rows [{name, ok, detail}] in the same
--                shape as the static layer's delivery_check.checks,
--                kept as a SEPARATE layer: static checks stay in
--                ex_jobs.delivery_check, execution lives here, and
--                the UI renders the two as two distinct blocks.
--   stdout/stderr excerpts are capped at 8192 chars by the runner.
--   boundary     which boundary actually ran it (docker | bwrap | ''
--                when none did) - part of the audit trail.
--
-- ex_jobs.execution_verdict / ex_milestones.execution_verdict: a
-- denormalised copy of the LATEST run's status for the row's current
-- delivery ('' = no run). Maintained by the sandbox service only;
-- the authoritative record is always ex_delivery_runs.
--
-- GATING: for the policy categories (development) the API delivers
-- WITHOUT a review_deadline; the sandbox service sets it (+48h) only
-- when a run for the current delivery passes. The sweeper's existing
-- auto release only touches delivered rows whose review_deadline has
-- passed, so a gated job cannot auto release before a passed run -
-- no sweeper change is needed and none is made.

create table if not exists public.ex_delivery_runs (
  id bigint generated always as identity primary key,
  job_id bigint not null references public.ex_jobs(id),
  milestone_id bigint references public.ex_milestones(id),
  delivery_sha256 text not null default '',
  storage_path text not null default '',
  file_name text not null default '',
  runner_kind text not null default ''
    check (runner_kind in ('zip_code', 'html', 'json')),
  status text not null default 'queued'
    check (status in ('queued', 'running', 'passed', 'failed', 'error', 'timed_out')),
  exit_code int,
  checks jsonb not null default '[]'::jsonb,
  stdout_excerpt text not null default '',
  stderr_excerpt text not null default '',
  runner_version text not null default '',
  boundary text not null default '',
  created_at bigint not null,
  started_at bigint,
  finished_at bigint
);

create index if not exists idx_ex_delivery_runs_job
  on public.ex_delivery_runs (job_id, created_at desc);
create index if not exists idx_ex_delivery_runs_queue
  on public.ex_delivery_runs (status, created_at);
create index if not exists idx_ex_delivery_runs_sha
  on public.ex_delivery_runs (job_id, delivery_sha256);

alter table public.ex_jobs
  add column if not exists execution_verdict text not null default '';
alter table public.ex_milestones
  add column if not exists execution_verdict text not null default '';

alter table public.ex_delivery_runs enable row level security;

notify pgrst, 'reload schema';
