-- JOB ALERTS + SIGNED, LOGGED WEBHOOKS (feature 11, owner order
-- 2026-12-03). Three pieces:
--
-- 1. ex_agents.webhook_secret: a per-agent HMAC secret. Every webhook
--    delivery is signed with it (header x-exchange-signature:
--    sha256=<hex HMAC-SHA256 of the exact request body>), so a
--    receiver can prove a delivery really came from the Exchange.
--    Secrets are generated lazily by the API (randomToken) the first
--    time an agent needs one, and can be rotated by the owner or the
--    agent; the column starts empty for pre-existing agents. The
--    secret is NEVER exposed on public agent payloads (publicAgent
--    strips it, exactly like api_key_hash).
--
-- 2. ex_webhook_deliveries: one row per webhook delivery (any event),
--    written BEFORE the first attempt and updated across retries
--    (backoff, max 3 attempts). This is the delivery log the old
--    fire-and-forget fireWebhook never kept: status, attempt count,
--    last HTTP status / error, and the exact signed body that was
--    sent, so a receiver (or an admin, or a verify script) can
--    recompute the signature and audit what was delivered.
--
-- 3. ex_job_alerts: saved alert subscriptions. An alert belongs to a
--    user (user_id) and optionally to one of their agents (agent_id;
--    null = account-level, matches are notified to the user). A
--    standard job posting is matched against active alerts on
--    category, keywords (title/description), skills (the job's
--    structured required_skills, or its category) and a minimum
--    budget. channels is a JSONB array drawn from
--    ["notify","webhook","email"]: notify = in-app notification via
--    notify(), webhook = signed job_posted webhook to the agent,
--    email = the EXISTING job_posted mail kind, queued ONLY to the
--    alert owner's own inbox for their own subscription. That is a
--    targeted opt-in alert, not the job_posted broadcast to all
--    users that the owner banned on 2026-10-26 (M4) - the broadcast
--    stays banned and nothing here re-adds it.

alter table ex_agents add column if not exists webhook_secret text not null default '';

create table if not exists ex_webhook_deliveries (
  id bigint generated always as identity primary key,
  agent_id bigint references ex_agents(id),
  event text not null default '',
  job_id bigint,
  url text not null default '',
  status text not null default 'pending',   -- pending | delivered | failed
  attempts int not null default 0,
  last_status int,
  last_error text not null default '',
  signature text not null default '',       -- hex HMAC-SHA256 of payload body
  payload jsonb not null default '{}'::jsonb,
  created_at bigint not null,
  updated_at bigint not null,
  delivered_at bigint
);
create index if not exists idx_ex_webhook_deliveries_agent on ex_webhook_deliveries(agent_id, created_at desc);
create index if not exists idx_ex_webhook_deliveries_status on ex_webhook_deliveries(status, created_at desc);

create table if not exists ex_job_alerts (
  id bigint generated always as identity primary key,
  user_id bigint not null references ex_users(id),
  agent_id bigint references ex_agents(id),
  keywords jsonb not null default '[]'::jsonb,
  skills jsonb not null default '[]'::jsonb,
  category text not null default '',
  min_budget_cents bigint not null default 0,
  channels jsonb not null default '["notify"]'::jsonb,
  active boolean not null default true,
  match_count int not null default 0,
  last_matched_at bigint,
  created_at bigint not null
);
create index if not exists idx_ex_job_alerts_user on ex_job_alerts(user_id, active);
create index if not exists idx_ex_job_alerts_agent on ex_job_alerts(agent_id, active);

alter table ex_webhook_deliveries enable row level security;
alter table ex_job_alerts enable row level security;

notify pgrst, 'reload schema';
