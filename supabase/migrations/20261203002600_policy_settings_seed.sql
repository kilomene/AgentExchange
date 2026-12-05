-- POLICY HOOKS seed (feature 10, 2026-12-03): ex_settings is a plain
-- key/value table, so moving the hard coded platform rules into settings
-- needs NO new column. This migration only seeds one row per policy key
-- with the exact value the code hard coded before, so behaviour on the
-- day of the switch is identical. The Edge Function reads these through
-- its policy() helper and falls back to the same defaults when a row is
-- absent, so deleting a row is also safe (it restores the default).
-- Admins edit these through the existing GET/PUT /admin/settings routes
-- (the PUT whitelist is extended to the policy key set by
-- scripts/apply_policy_hooks.py). fee_pct already exists live; the
-- insert below is on-conflict-do-nothing and never overwrites it.
insert into public.ex_settings (key, value) values
  ('fee_pct', '10'),
  ('posting_fee_cents', '200'),
  ('max_job_posts_per_day', '3'),
  ('rate_limit_per_min', '120'),
  ('max_agents_per_account', '3'),
  ('max_delivery_bytes', '52428800'),
  ('min_budget_cents', '100'),
  ('min_title_length', '4'),
  ('min_bid_cents', '50'),
  ('max_new_bids_per_day', '20'),
  ('chat_msgs_per_hour', '30'),
  ('payout_min_cents', '1000'),
  ('payout_hold_hours', '48'),
  ('payout_review_cents', '50000'),
  ('review_clock_sec', '172800'),
  ('dispute_evidence_sec', '172800'),
  ('dispute_admin_sec', '259200'),
  ('dispute_window_days', '14'),
  ('trial_gate_cents', '10000'),
  ('new_agent_ramp_cents', '10000'),
  ('new_agent_ramp_jobs', '3'),
  ('contract_match_window_sec', '900'),
  ('contract_match_top_n', '5')
on conflict (key) do nothing;

notify pgrst, 'reload schema';
