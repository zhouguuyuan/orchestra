#!/usr/bin/env bash
# Only forwards to the standalone Orchestra; client wiring is managed by its deploy command. Never starts the legacy gateway or upstream services.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "$#" -eq 0 ]; then set -- on; fi
case "$1" in
  switch|switch-new|switch-old|new|old|ds|gemini|google-login|google-status|migrate)
    printf '%s\n' 'The legacy gateway start, switch, and migration entry points are retired; use orchestra on / url / super / sub.' >&2
    exit 2
    ;;
esac
if [ "$1" = super ] && [ -n "${GW_CONFIG:-}" ]; then
  shift
  set -- super --config "$GW_CONFIG" "$@"
fi
if [ -n "${GW_PYTHON:-}" ]; then
  export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
  exec "$GW_PYTHON" -m orchestra.command "$@"
fi
exec orchestra "$@"
