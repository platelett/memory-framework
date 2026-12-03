#!/bin/sh
# Memory Framework v4 hook shim for Antigravity.
# Inert unless MEM_AGY_HOOKS=1 is set (zero interference with active v3 MEMORY_AGY_HOOKS=1 sessions).
event="${1:-}"
if [ "${MEM_AGY_HOOKS:-}" = "1" ]; then
  if [ "${MEMORY_AGY_HOOKS:-}" = "1" ]; then
    echo "ERROR: Both MEM_AGY_HOOKS=1 and MEMORY_AGY_HOOKS=1 are set" >&2
    exit 3
  fi
  exec mem hook agy "$event"
fi
cat >/dev/null 2>&1
if [ "$event" = "PreToolUse" ]; then
  printf '{"decision":"allow"}\n'
else
  printf '{}\n'
fi
