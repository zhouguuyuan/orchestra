#!/usr/bin/env bash
# 仅转交独立 Orchestra；客户端接线由其部署命令管理，不启动旧网关或上游服务。
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "$#" -eq 0 ]; then set -- on; fi
case "$1" in
  switch|switch-new|switch-old|new|old|ds|gemini|google-login|google-status|migrate)
    printf '%s\n' '旧网关启动、切换和迁移入口已退役；使用 orchestra on / url / super / sub。' >&2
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
