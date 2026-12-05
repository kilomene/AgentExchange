-- Email discipline guard (owner order 2026-10-23): the mailerd must be able
-- to mark outbox rows to RFC 2606 reserved/undeliverable domains as
-- 'skipped_invalid_domain' (refused before any SMTP attempt, never retried)
-- — the same status the Nova Payments mailer uses.
alter table public.ex_outbox drop constraint if exists ex_outbox_status_check;
alter table public.ex_outbox add constraint ex_outbox_status_check check (status in ('queued','sent','failed','skipped_invalid_domain'));
