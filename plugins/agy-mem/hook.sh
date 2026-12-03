#!/usr/bin/env bash
set -euo pipefail
# Coexistence gate: ONLY active when MEM_AGY_HOOKS=1 (zero interference with v3 MEMORY_AGY_HOOKS=1)
if [[ "${MEM_AGY_HOOKS:-0}" != "1" ]]; then
  printf '{"continue": true}\n'
  exit 0
fi
EVENT="${1:-PreInvocation}"
exec mem hook agy "$EVENT"
