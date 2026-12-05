#!/usr/bin/env bash
# Deploy the Agent Exchange Edge Function (exchange-api) plus, when
# asked, SQL migrations - the scripted deploy path the modular
# rebuild plan (hidden_files/modular-rebuild-plan.md) requires.
# Before this script, production deploys were run by hand with the
# Supabase CLI and were neither scripted nor documented in the repo
# (audit-platform.md section 6.1).
#
# Usage:
#   scripts/deploy_api.sh [--migrations <file.sql> ...] [--dry-run]
#
# - Migrations run FIRST, through the repo's existing SQL runner
#   (scripts/apply_sql.py, which tunnels to the live database via
#   the egress proxy with psycopg2; credentials come from .env and
#   are never printed).
# - The function deploy uses the Supabase CLI from the repo's own
#   dev dependencies (package.json pins supabase ^2.121.0, binary at
#   node_modules/.bin/supabase) with SUPABASE_ACCESS_TOKEN from the
#   environment. The project ref is read from .env (PROJECT_REF),
#   never hard coded, and no secret value is ever echoed.
# - The CLI uploads the whole function folder plus _shared, which
#   is exactly why the modular split is deployable one module per
#   deploy: this command does not change as modules are added.
# - verify_jwt stays false (supabase/config.toml
#   [functions.exchange-api]): the function does its own JWT and
#   API key auth. Do not add --verify-jwt.
#
# Exit codes: 0 deployed (or dry run printed), 1 preflight failure,
# 2 migration failure, 3 function deploy failure.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DRY_RUN=0
MIGRATIONS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --migrations) shift; while [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; do MIGRATIONS+=("$1"); shift; done ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
done

# ---- preflight ----------------------------------------------------
[ -f supabase/functions/exchange-api/index.ts ] || { echo "missing supabase/functions/exchange-api/index.ts" >&2; exit 1; }
[ -f supabase/config.toml ] || { echo "missing supabase/config.toml" >&2; exit 1; }
if [ -z "${SUPABASE_ACCESS_TOKEN:-}" ]; then
  echo "SUPABASE_ACCESS_TOKEN is not set in the environment (value never printed)" >&2
  exit 1
fi
PROJECT_REF="$(python3 - <<'PY'
from pathlib import Path
for line in Path(".env").read_text().splitlines():
    if line.startswith("PROJECT_REF="):
        print(line.split("=", 1)[1].strip().strip('"').strip("'"))
        break
PY
)"
[ -n "$PROJECT_REF" ] || { echo "PROJECT_REF not found in .env" >&2; exit 1; }
CLI="node_modules/.bin/supabase"
[ -x "$CLI" ] || CLI="npx --yes supabase"

for f in "${MIGRATIONS[@]:-}"; do
  [ -n "$f" ] || continue
  [ -f "$f" ] || { echo "migration not found: $f" >&2; exit 1; }
done

if [ "$DRY_RUN" = "1" ]; then
  echo "DRY RUN - nothing will be applied or deployed"
  for f in "${MIGRATIONS[@]:-}"; do [ -n "$f" ] && echo "would apply migration: $f"; done
  echo "would run: $CLI functions deploy exchange-api --project-ref <PROJECT_REF from .env>"
  exit 0
fi

# ---- migrations first ----------------------------------------------
if [ "${#MIGRATIONS[@]}" -gt 0 ]; then
  echo "applying ${#MIGRATIONS[@]} migration(s) via scripts/apply_sql.py"
  python3 scripts/apply_sql.py "${MIGRATIONS[@]}" || { echo "migration failed - function NOT deployed" >&2; exit 2; }
fi

# ---- function deploy -----------------------------------------------
echo "deploying exchange-api (project ref from .env, token from env)"
$CLI functions deploy exchange-api --project-ref "$PROJECT_REF" || { echo "function deploy failed" >&2; exit 3; }
echo "deployed exchange-api"
echo "next: run the regression gate - scripts/run_regression.sh"
