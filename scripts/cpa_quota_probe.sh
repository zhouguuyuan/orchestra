#!/usr/bin/env bash
# 只读 CPA Codex 5h / 周 quota 信号探针。
#
# CPA Management API 已在本机启用；它的 GET /v0/management/auth-files 返回缓存的
# Codex OAuth quota signals。此 GET 不发推理请求，不会启动「首次调用才开始计时」的窗口。
#
#   bash scripts/cpa_quota_probe.sh
#
# 输出严格限制为 observed_at、primary/secondary 已用百分比、窗口分钟数与 reset 时刻；
# ⛔ 不打印或落盘完整 auth-files 响应（其中可能含凭据）。
set -euo pipefail

KEYFILE="${KEYFILE:-$HOME/.cli-proxy-api/.management-key}"
BASE="${BASE:-http://127.0.0.1:8317}"

[ -s "$KEYFILE" ] || { printf '找不到 Management API key 文件：%s\n' "$KEYFILE" >&2; exit 2; }
KEY="$(<"$KEYFILE")"

curl -fsS -m 10 --noproxy '*' \
  -H "Authorization: Bearer $KEY" \
  "$BASE/v0/management/auth-files" |
python3 -c '
import json, sys
payload = json.load(sys.stdin)
files = payload.get("files")
if not isinstance(files, list):
    raise SystemExit("CPA 响应缺少 files 列表")
found = 0
seen = set()
for file in files:
    if not isinstance(file, dict):
        continue
    blocks = []
    quota = file.get("quota")
    if isinstance(quota, dict):
        blocks.append(quota)
    model_quotas = file.get("model_quotas")
    if isinstance(model_quotas, dict):
        blocks.extend(v for v in model_quotas.values() if isinstance(v, dict))
    for block in blocks:
        signals = block.get("signals")
        if not isinstance(signals, dict):
            continue
        primary = signals.get("X-Codex-Primary-Used-Percent")
        secondary = signals.get("X-Codex-Secondary-Used-Percent")
        if primary is None and secondary is None:
            continue
        signature = (block.get("observed_at"), primary, secondary,
                     signals.get("X-Codex-Primary-Reset-At"),
                     signals.get("X-Codex-Secondary-Reset-At"))
        if signature in seen:
            continue
        seen.add(signature)
        print("observed_at:", block.get("observed_at", "unknown"))
        print("5h:", primary, "% used; window_min=", signals.get("X-Codex-Primary-Window-Minutes"),
              "reset_at=", signals.get("X-Codex-Primary-Reset-At"))
        print("weekly:", secondary, "% used; window_min=", signals.get("X-Codex-Secondary-Window-Minutes"),
              "reset_at=", signals.get("X-Codex-Secondary-Reset-At"))
        found += 1
if not found:
    raise SystemExit("没有 Codex primary/secondary quota signals")
'
