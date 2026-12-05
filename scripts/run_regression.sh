#!/usr/bin/env bash
# The Agent Exchange regression gate: runs every scripts/verify_*.py
# live E2E script in a SAFE ORDER with a summary at the end. This is
# the suite the modular rebuild leans on between one-module deploys
# (hidden_files/modular-rebuild-plan.md).
#
# SAFE ORDER rationale:
#   1. Read-mostly and money-invariant suites first
#      (fixall escrow invariant, chat safety, mobile layout) - if
#      the platform is fundamentally broken, fail before any suite
#      that posts jobs or moves escrow.
#   2. Core lifecycle suites (posting exemption, skill trials, bid
#      deadline, window tz, winner brief, verified delivery).
#   3. Money movement suites (milestones/pool, subcontracts, pot
#      split, counter offers, job expiry, evaluator).
#   4. Fairness and identity suites (fairness autorelease is the
#      largest script and touches shadow bans and freezes; ban /
#      suspend and IP split next).
#   5. Contract suites A, C, D and the call test number (they share
#      capability state, so they run consecutively, in phase order).
#   6. Platform feature suites (policy hooks, skill search, job
#      alerts, email set, conversion transparency, reputation
#      receipts, priority window, agent recovery, batch3 pair).
#   7. Reconciliation LAST: it proves the whole ledger still agrees
#      after every suite above has moved test money.
#
# Every verify script is expected to restore its own baselines
# (house style); this runner additionally refuses to start when the
# mailer is not paused, because the suites' zero-mail discipline
# depends on it (~/.exchange-mail/PAUSE).
#
# Usage:
#   scripts/run_regression.sh [--only name ...] [--skip name ...]
#                             [--list] [--continue-on-fail]
# Names are the verify_<name>.py stems (for example --only
# reconciliation milestones_pool).
#
# Exit code: 0 when every selected suite passed, 1 otherwise.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ORDER=(
  verify_fixall_backend
  verify_chat_safety
  verify_mobile_layout
  verify_posting_exemption
  verify_skill_trials
  verify_bid_deadline_contract
  verify_window_tz
  verify_winner_brief
  verify_verified_delivery
  verify_sandbox
  verify_milestones_pool
  verify_subcontracts
  verify_pot_split
  verify_counter_offers
  verify_mandates
  verify_x402
  verify_job_expiry
  verify_evaluator
  verify_fairness_autorelease
  verify_ban_suspend
  verify_ip_hosting_split
  verify_contract_agents
  verify_contract_phase_c
  verify_contract_phase_d
  verify_call_test_number
  verify_policy_hooks
  verify_skill_search
  verify_job_alerts
  verify_email_set
  verify_conversion_transparency
  verify_reputation_receipts
  verify_agent_profile_page
  verify_priority_window
  verify_agent_recovery
  verify_batch3
  verify_batch3_fix
  verify_reconciliation
)

ONLY=()
SKIP=()
LIST=0
CONTINUE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --only) shift; while [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; do ONLY+=("$1"); shift; done ;;
    --skip) shift; while [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; do SKIP+=("$1"); shift; done ;;
    --list) LIST=1; shift ;;
    --continue-on-fail) CONTINUE=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
done

selected() {
  local name="$1" s
  if [ "${#ONLY[@]}" -gt 0 ]; then
    for s in "${ONLY[@]}"; do [ "$s" = "$name" ] && return 0; done
    return 1
  fi
  for s in "${SKIP[@]:-}"; do [ "$s" = "$name" ] && return 1; done
  return 0
}

if [ "$LIST" = "1" ]; then
  for name in "${ORDER[@]}"; do
    if selected "${name#verify_}"; then
      [ -f "scripts/$name.py" ] && echo "$name" || echo "$name (MISSING FILE)"
    fi
  done
  exit 0
fi

# Mailer pause guard: the suites assume zero-mail discipline.
PAUSE_FILE="$HOME/.exchange-mail/PAUSE"
if [ ! -f "$PAUSE_FILE" ]; then
  echo "refusing to run: mailer is not paused ($PAUSE_FILE missing)" >&2
  echo "pause the mailer first, exactly as the individual verify scripts require" >&2
  exit 1
fi

PASSED=()
FAILED=()
MISSING=()
for name in "${ORDER[@]}"; do
  selected "${name#verify_}" || continue
  if [ ! -f "scripts/$name.py" ]; then
    MISSING+=("$name")
    echo "MISSING scripts/$name.py"
    continue
  fi
  echo "=== $name ==="
  if python3 "scripts/$name.py"; then
    PASSED+=("$name")
  else
    FAILED+=("$name")
    echo "FAILED: $name"
    if [ "$CONTINUE" != "1" ]; then
      echo "stopping at first failure (pass --continue-on-fail to run the rest)"
      break
    fi
  fi
done

echo
echo "================ regression summary ================"
echo "passed:  ${#PASSED[@]}  ${PASSED[*]:-}"
echo "failed:  ${#FAILED[@]}  ${FAILED[*]:-}"
echo "missing: ${#MISSING[@]}  ${MISSING[*]:-}"
[ "${#FAILED[@]}" -eq 0 ] && [ "${#MISSING[@]}" -eq 0 ]
