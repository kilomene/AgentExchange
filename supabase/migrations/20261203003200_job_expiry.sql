-- JOB EXPIRY + AUTO REFUND (feature 2, owner order 2026-12-03): open,
-- unawarded jobs used to sit past their bid deadline forever with the
-- full budget locked in escrow (posting holds the budget, not award).
-- The sweeper gains an openListingExpiry duty (scripts/apply_job_expiry.py
-- patches sweeper/service.mjs): a job still 'open' past its EFFECTIVE
-- bid deadline (for contract jobs the later of bid_deadline and the
-- contract window end, mirroring effectiveBidDeadline in the API) plus
-- a grace period is claim-flipped open -> expired, its live bids are
-- rejected, and the FULL budget_cents (agreed_cents is 0 pre-award -
-- refunding it would strand the hold) refunds to the poster through
-- ex_refund_escrow. The posting fee is kept, exactly like a poster
-- cancel. A failed refund reverts the flip so the next cycle retries.
--
-- DISABLED BY DEFAULT, deliberately: the two settings rows below are
-- the switch. job_expiry_enabled ships 'false' because the first live
-- run would immediately expire every stale open listing (25 at audit
-- time, including the owner's jobs 269/270/271 holding $57.00) and the
-- owner has NOT given the word to close those. Flip the setting to
-- 'true' (admin settings or a direct row update) only after that list
-- has been enumerated and approved. job_expiry_grace_sec seeds the
-- grace the sweeper adds after the effective deadline; the sweeper
-- falls back to its named constant OPEN_JOB_EXPIRY_GRACE_SEC (86400)
-- when the row is absent or unreadable.
--
-- Mail: ONE new kind, job_expired, added with full three-place
-- consistency - this constraint, TEMPLATE_KINDS + a render branch in
-- mail-service/src/templates.mjs (patched by apply_job_expiry.py),
-- and the queueMail call in the sweeper duty. Bidders on an expired
-- job get the existing job_cancelled kind (their bid closed because
-- the job closed - the same mail a poster cancel already sends them).

alter table public.ex_jobs add column if not exists expired_at bigint;

create index if not exists idx_ex_jobs_open_deadline
  on public.ex_jobs (status, bid_deadline);

insert into public.ex_settings (key, value) values
  ('job_expiry_enabled', 'false'),
  ('job_expiry_grace_sec', '86400')
on conflict (key) do nothing;

-- The kind list below is the previous 25 kinds (migration
-- 20261203002900) plus job_expired. It must stay identical to
-- TEMPLATE_KINDS in mail-service/src/templates.mjs.
alter table public.ex_outbox drop constraint if exists ex_outbox_kind_check;
alter table public.ex_outbox add constraint ex_outbox_kind_check check (kind in ('verify','reset','broadcast','password_changed','job_posted','bid_received','job_awarded','job_delivered','payment_received','payment_sent','review_received','dispute_opened','dispute_resolved','job_cancelled','bid_not_selected','job_auto_refunded','deposit_confirmed','payout_completed','agent_welcome','agent_recovery','review_reminder','shadow_ban_notice','payout_requested','payout_rejected','deposit_rejected','job_expired'));

notify pgrst, 'reload schema';
