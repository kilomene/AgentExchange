-- LEDGER RECONCILIATION + WATCHED TREASURY (feature 13, owner order
-- 2026-12-03). Reconciliation is READ ONLY against money: it proves
-- that wallets, the ledger, escrow states and the treasury agree, on
-- a schedule, and records every run. It never moves a cent.
--
-- ex_reconciliation_runs: one row per run.
--   started_at / finished_at  epoch seconds (the codebase clock:
--                             bigint epoch everywhere, schema.sql)
--   status                    requested | running | ok |
--                             discrepancy | failed
--                             'requested' rows are written by the
--                             admin on-demand route (POST
--                             /admin/reconciliation/run in the Edge
--                             Function) and claimed + completed by
--                             the wallet service, the only component
--                             that can read chain balances. Scheduled
--                             (daily) runs are inserted directly by
--                             the wallet service as 'running'.
--   checks                    jsonb: the four checks with their
--                             computed totals (ledger_balance,
--                             held_escrow, treasury_cover,
--                             agent_counters)
--   discrepancies             jsonb: array of hard mismatches
--                             (agent counter drift is a WARNING and
--                             lives inside checks.agent_counters,
--                             never here)
--   created_by                'schedule' | 'admin:<user_id>' |
--                             'manual' (wallet-service CLI)
--
-- The treasury itself needs no new columns: ex_treasury (migration
-- 20261023000100) already holds the singleton row with the BTC and
-- EVM addresses whose chain balances the wallet service reads.
-- The guarantee pool is a settings earmark counter
-- (ex_settings guarantee_pool_cents), NOT segregated chain funds, so
-- cover maths must never add it to treasury assets (audit-money.md
-- section 13) - the reconcile module does not.
--
-- No new mail kind is added by this feature, deliberately: a new
-- ex_outbox kind is a three place change (this constraint family,
-- TEMPLATE_KINDS + a render branch in mail-service, and the queue
-- call site). Reconciliation alerts are admin NOTIFICATION rows
-- (ex_notifications, via the existing notify path) only. See
-- build-13.md.

create table if not exists public.ex_reconciliation_runs (
  id bigint generated always as identity primary key,
  started_at bigint not null,
  finished_at bigint,
  status text not null default 'running'
    check (status in ('requested', 'running', 'ok', 'discrepancy', 'failed')),
  checks jsonb not null default '{}'::jsonb,
  discrepancies jsonb not null default '[]'::jsonb,
  created_by text not null default 'schedule',
  created_at bigint not null default 0
);
create index if not exists idx_ex_recon_runs_started
  on public.ex_reconciliation_runs (started_at desc);
create index if not exists idx_ex_recon_runs_status
  on public.ex_reconciliation_runs (status, started_at desc);
alter table public.ex_reconciliation_runs enable row level security;
revoke all on public.ex_reconciliation_runs from anon, authenticated;
grant all on public.ex_reconciliation_runs to service_role;

notify pgrst, 'reload schema';
