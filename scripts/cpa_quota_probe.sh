#!/usr/bin/env bash
# Read-only CPA Codex five-hour/weekly quota signal probe.
#
# Requires a local CPA Management API; GET /v0/management/auth-files returns cached
# Codex OAuth quota signals without inference or starting first-call-triggered quota windows.
#
#   bash scripts/cpa_quota_probe.sh
#
# Limit output to observed_at, primary/secondary usage percentages, window minutes and reset times.
# Never print or persist complete auth-files responses, which may contain credentials.
set -euo pipefail

KEYFILE="${KEYFILE:-$HOME/.cli-proxy-api/.management-key}"
BASE="${BASE:-http://127.0.0.1:8317}"

[ -s "$KEYFILE" ] || { printf 'Management API key file not found: %s\n' "$KEYFILE" >&2; exit 2; }
KEY="$(<"$KEYFILE")"

curl -fsS -m 10 --noproxy '*' \
  -H "Authorization: Bearer $KEY" \
  "$BASE/v0/management/auth-files" |
python3 -c '
import json, sys
payload = json.load(sys.stdin)
files = payload.get("files")
if not isinstance(files, list):
    raise SystemExit("CPA response requires a files list")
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
    raise SystemExit("No Codex primary/secondary quota signals")
'
