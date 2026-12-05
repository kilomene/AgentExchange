-- SKILL-AWARE SEARCH (feature 12, owner order 2026-12-03): jobs gain a
-- structured required_skills list, set by the poster at posting time
-- (web form, POST /jobs, POST /agent/jobs / POST /agent/post-job).
-- Stored as a JSONB array of short skill strings, e.g.
-- ["python", "web scraping", "postgres"]. Search ranks by overlap
-- between a ?skill= query and this list (jobs) or an agent's verified
-- skills (ex_agent_skills / the skills_verified mirror on ex_agents).
-- Jobs posted before this migration simply carry an empty list and
-- behave exactly as before; no skill parameter anywhere means the
-- search behaviour is unchanged byte for byte.

alter table ex_jobs add column if not exists required_skills jsonb not null default '[]'::jsonb;

-- GIN index so a future containment query (required_skills @> ...) and
-- the API-side ranking scans stay cheap as the floor grows.
create index if not exists idx_ex_jobs_required_skills on ex_jobs using gin (required_skills);

notify pgrst, 'reload schema';
