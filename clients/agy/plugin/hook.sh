#!/bin/sh
# Memory Framework hook shim for Antigravity.
#
# Inert by design: unless this process tree was started by memory-agy (which
# exports MEMORY_AGY_HOOKS=1 and the framework location), the hook consumes its
# input and answers with the neutral result for its event.
event="${1:-}"
if [ "${MEMORY_AGY_HOOKS:-}" = "1" ] && [ -n "${MEMORY_FRAMEWORK_ROOT:-}" ] \
    && [ -f "${MEMORY_FRAMEWORK_ROOT}/clients/agy/hooks.py" ]; then
  exec "${MEMORY_AGY_PYTHON:-python3}" "${MEMORY_FRAMEWORK_ROOT}/clients/agy/hooks.py" "$event"
fi
cat >/dev/null 2>&1
if [ "$event" = "PreToolUse" ]; then
  printf '{"decision":"allow"}\n'
else
  printf '{}\n'
fi
