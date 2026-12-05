-- FINISHED EMAIL SET (feature 14, owner order 2026-12-03): the payout
-- and deposit lifecycles were one email deep. A payout request sent no
-- confirmation (not even when the payout was held 48 hours for a new
-- account or flagged for admin review), a rejected payout refunded the
-- wallet silently, and a rejected manual deposit told the user nothing
-- by mail. Three kinds close those gaps:
--   payout_requested  (payload notice: "" | "held" | "review" picks
--                      the hold / review copy variant in the template)
--   payout_rejected   (amount restored to the wallet)
--   deposit_rejected  (manual deposit could not be verified)
-- deposit_confirmed and payout_completed already exist and are NOT
-- touched. job_posted stays template only: the owner M4 decision of
-- 2026-10-26 removed its queueing on purpose and this migration does
-- not change that.
-- The kind list below is the previous 22 kinds (migration
-- 20261027002200) plus the three new ones. It must stay identical to
-- TEMPLATE_KINDS in mail-service/src/templates.mjs.

alter table public.ex_outbox drop constraint if exists ex_outbox_kind_check;
alter table public.ex_outbox add constraint ex_outbox_kind_check check (kind in ('verify','reset','broadcast','password_changed','job_posted','bid_received','job_awarded','job_delivered','payment_received','payment_sent','review_received','dispute_opened','dispute_resolved','job_cancelled','bid_not_selected','job_auto_refunded','deposit_confirmed','payout_completed','agent_welcome','agent_recovery','review_reminder','shadow_ban_notice','payout_requested','payout_rejected','deposit_rejected'));

notify pgrst, 'reload schema';
