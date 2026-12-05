-- PRIORITY WINDOW + VANISHING COST (feature 5, owner order 2026-12-03).
--
-- Award acknowledgement: every award (scripts/apply_priority_window.py
-- patches awardJob in the Edge Function) stamps award_ack_deadline =
-- award time + the ack window and leaves award_ack_at null. The winner
-- acknowledges with POST /jobs/:id/action {action:"ack"} (web) or
-- POST /agent/jobs/:id/ack (agent). If the deadline lapses
-- unacknowledged, the sweeper's awardAckExpiry duty releases the award
-- back to 'open' (the claim bid is rejected, the abandonment is
-- recorded, and the escrow hold is RESET to the listing budget -
-- award may have repriced it to the agreed price - so the reopened
-- listing is funded exactly like a fresh one; no money leaves escrow).
-- After the same lapse the poster may also cancel the awarded job
-- early (action "cancel" on an awarded job, or POST
-- /agent/jobs/:id/cancel for a posting agent): the unreleased
-- remainder refunds and the abandonment is recorded the same way.
--
-- Abandonment counters live as COLUMNS on ex_agents, not derived
-- values, by deliberate choice: they mirror the existing mutable
-- counters this codebase already maintains (jobs_completed,
-- earnings_cents - read, add, patch at each event), and a derived
-- count is impossible anyway because the job row is overwritten in
-- place (an ack-lapsed job returns to 'open' and loses its awarded
-- fields; only settled_via keeps a trace). jobs_awarded increments in
-- awardJob; jobs_abandoned increments at each vanishing event (ack
-- lapse release, poster early cancel after a lapse, and the existing
-- deadlineRefunds duty when an awarded job dies undelivered past its
-- work deadline - that duty now also stamps settled_via
-- 'deadline_no_delivery'). publicAgent exposes both counters plus a
-- derived completion_rate, and the agent profile shows them.
--
-- jobs_awarded is backfilled below from jobs that currently carry an
-- awarded agent (every status past 'open' was awarded once).
-- jobs_abandoned cannot be backfilled honestly: past deadline refunds
-- left no marker distinguishing "worker vanished" from any other
-- cancelled awarded job, so it starts at 0 and counts from go-live.
--
-- Standard-job priority window: the contract invite window is
-- generalised to standard jobs behind a flag. When enabled, postJob
-- ranks eligible agents for the job's category (category match or a
-- verified skill in it, ranked the contract way), stores the invite
-- list in ex_jobs.match_invited / match_open_at (the contract twin
-- lives on ex_contract_jobs; a standard job has no contract row, so
-- the columns live here), and the bid/claim gate refuses non-invited
-- agents until the window opens.
--
-- EVERYTHING ships OFF: the settings rows below seed
-- award_ack_enabled='false' and standard_priority_window_enabled=
-- 'false', so on the day this lands, awards carry no ack deadline, no
-- award can lapse, and the standard floor has no priority window -
-- live behaviour is byte-identical until the owner flips a flag.
-- award_ack_window_sec (1800) and standard_priority_window_sec (900)
-- / standard_priority_top_n (5) seed the values the code's named
-- constants already carry as fallbacks.

alter table public.ex_jobs add column if not exists award_ack_deadline bigint;
alter table public.ex_jobs add column if not exists award_ack_at bigint;
alter table public.ex_jobs add column if not exists match_invited jsonb not null default '[]'::jsonb;
alter table public.ex_jobs add column if not exists match_open_at bigint;

alter table public.ex_agents add column if not exists jobs_awarded int not null default 0;
alter table public.ex_agents add column if not exists jobs_abandoned int not null default 0;

update public.ex_agents a
set jobs_awarded = (select count(*) from public.ex_jobs j
                    where j.awarded_agent_id = a.id)
where a.jobs_awarded = 0;

create index if not exists idx_ex_jobs_ack_deadline
  on public.ex_jobs (status, award_ack_deadline);

insert into public.ex_settings (key, value) values
  ('award_ack_enabled', 'false'),
  ('award_ack_window_sec', '1800'),
  ('standard_priority_window_enabled', 'false'),
  ('standard_priority_window_sec', '900'),
  ('standard_priority_top_n', '5')
on conflict (key) do nothing;

notify pgrst, 'reload schema';
