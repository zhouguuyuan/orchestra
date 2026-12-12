#!/usr/bin/env bash
# 测试区入口：候选配置 → 验收 → 晋升。生产只在 promote 这一步被写。
#
#   ./stage.sh status      候选 vs 生产的差异、最近一次验收、staging 实例
#   ./stage.sh reset       用生产配置覆盖候选（覆盖前备份候选）
#   ./stage.sh check       候选配置能否加载（不联网、不需要 key）
#   ./stage.sh accept      确定性验收：路由 / 额度 / E2E（mock 上游，零外网）
#   ./stage.sh verify --unified-sub-migration  严格一次性迁移：保留配置不变，真实CPA/Hydrogen文件任务
#   ./stage.sh promote --unified-sub-migration 匹配范围与任务证据通过后，仅重启网关
#   ./stage.sh verify --external-sub   仅SeatMux → agy → Hydrogen；不请求CPA
#   ./stage.sh promote --external-sub  独立通道证据通过且HTTP配置不变时晋升
#   ./stage.sh verify [--cpa-manifest PATH]
#                          隔离实例 127.0.0.1:8010 + 真实最小推理（每条别名 1 次）；
#                          给 --cpa-manifest 时追加 CPA 逐腿证据并绑定 manifest
#   ./stage.sh promote [--approved-degraded]  验收通过，或明确授权降级上线后，覆盖生产并网关重启
#   ./stage.sh rollback    恢复最近一次生产备份并网关重启
#
# 隔离边界（见 README.md）：候选配置独立、端口 8010、账本 staging/ledger.db。
# ⛔ 本脚本**不会**在 verify/accept 期间碰生产服务；只有 promote/rollback 会重启它。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CAND="$REPO/staging/providers.candidate.yaml"
LIVE="$REPO/config/providers.live.yaml"
STAGING_LEDGER="$REPO/staging/ledger.db"
CONTROL_LEDGER="$REPO/.orchestra/ledger.db"
RESDIR="$REPO/staging/results"
PY="$REPO/.venv/bin/python"
PORT=8010
BASE="http://127.0.0.1:$PORT"

# verify 从 canonical Sub 池派生单目标 HTTP 入口；旧配置默认 smart-cc。
# 付费兜底腿要显式 --with-paid；未知入口在发请求前硬失败。
# CLI-only 目标由完整任务验证消费，不放进 HTTP 探测列表。
ALIASES_WITH_PAID="cc fallback"
ALIASES_WITH_GPT="gpt"

say()  { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }
sha()  { sha256sum "$1" | cut -d' ' -f1; }
# 代码也要绑进证据：`promote` 只认「同一个候选配置 + 同一份代码」下测出来的结论。
# 只看配置哈希的话，改完代码再 promote 会带上**旧代码**的验收结果。
code_sha() {
  (
    set -o pipefail
    cd "$REPO" || exit 1
    export LC_ALL=C
    # 绑定实际执行的第一方入口；不递归 staging 的结果、runtime 或下载树。
    # NUL 分隔保留空白/换行文件名；文件链接按实际目标内容绑定。
    {
      find orchestra \( -name '*.py' -o -name '*.html' \) \( -type f -o -type l \) -print0 || exit 1
      find staging -maxdepth 1 \( -name '*.py' -o -name '*.sh' \) \
        \( -type f -o -type l \) -print0 || exit 1
      printf 'gw.sh\0'
    } | sort -z | xargs -0 -r sha256sum --zero -- | sha256sum | cut -d' ' -f1
  )
}
ts()   { date +%Y%m%d-%H%M%S; }
latest() { ls -1 "$RESDIR"/$1-*.txt 2>/dev/null | sort | tail -1; }

need_cand() {
  [ -f "$CAND" ] || { warn "⛔ 没有候选配置：$CAND（先跑 $0 reset）"; return 2; }
}

# 独立进程装载同一候选，包含 canonical 派生入口；不污染父进程环境、不联网。
cand_aliases() {
  "$PY" - "$CAND" "$REPO" "${1:-all}" <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
from orchestra.config import GatewayConfig
cfg = GatewayConfig.load(sys.argv[1])
if sys.argv[3] == "default" and cfg.model_pools:
    for target_id in cfg.model_pools.get("agentos-subordinate", ()):
        target = cfg.execution_targets[target_id]
        if target.alias:
            print(target.alias)
elif sys.argv[3] == "default":
    print("smart-cc")
else:
    print("\n".join(cfg.aliases))
PY
}

# --------------------------------------------------------------------------- 子命令

cmd_status() {
  say "生产：$LIVE"
  say "  sha=$(sha "$LIVE")"
  if [ -f "$CAND" ]; then
    say "候选：$CAND"
    say "  sha=$(sha "$CAND")"
    if cmp -s "$CAND" "$LIVE"; then say "  与生产**无差异**"
    else say "  与生产差异行数：$(diff -u "$LIVE" "$CAND" | grep -cE '^[+-][^+-]')"; fi
  else
    warn "候选：不存在（$0 reset 生成）"
  fi
  local a v p
  a="$(latest accept)"; v="$(latest verify)"; p="$(latest promotion)"
  say "最近验收：${a:-（无）}  ${a:+→ $(tail -1 "$a")}"
  say "最近验证：${v:-（无）}  ${v:+→ $(tail -1 "$v")}"
  if [ -n "$p" ]; then
    say "最近上线：$p  → $(tail -1 "$p")"
  fi
  if curl --noproxy '*' -sf --max-time 2 -o /dev/null "$BASE/healthz"; then
    say "staging 实例：在跑（$BASE）"
  else
    say "staging 实例：未运行"
  fi
}

cmd_reset() {
  mkdir -p "$RESDIR" || return 4
  local stamp backup=""; stamp="$(ts)"
  if [ -f "$CAND" ]; then
    backup="$CAND.bak-$stamp"
    if ! cp -p "$CAND" "$backup"; then
      warn "⛔ 候选备份失败；未覆盖候选，检查权限与磁盘后再操作"; return 4
    fi
    say "候选已备份：$backup"
  fi
  if ! cp -p "$LIVE" "$CAND"; then
    warn "⛔ 候选写入失败；不计为 reset 成功"
    if [ -n "$backup" ] && cp -p "$backup" "$CAND"; then
      warn "   已恢复原候选；备份保留于 $backup"
    else
      warn "   ⛔ 候选恢复失败或无旧备份，状态未知；检查候选与备份后再操作"
    fi
    return 4
  fi
  say "候选 = 生产（sha=$(sha "$CAND")）"
}

cmd_check() {
  need_cand || return 2
  ( cd "$REPO" && "$PY" -m orchestra.cli check --config "${CAND#$REPO/}" )
}

cmd_accept() {
  need_cand || return 2
  mkdir -p "$RESDIR"
  local out="$RESDIR/accept-$(ts).txt" fail=0 batch_log="$RESDIR/accept-$(ts).log"
  {
    echo "candidate=$CAND"
    echo "candidate_sha256=$(sha "$CAND")"
    echo "code_sha256=$(code_sha)"
    echo "at=$(date -Is)"
  } > "$out"

  # 每批 ≤3 个测试文件：本机是 14G 内存、常有并行会话，整仓一次跑会把机器拖死。
  run_batch() {
    local name=$1; shift
    if "$PY" -m pytest -q "$@" >"$batch_log.$name" 2>&1; then
      say "  批次 $name：PASS（$*）"; echo "batch $name=PASS" >> "$out"
    else
      say "  批次 $name：FAIL（$*）→ $batch_log.$name"; echo "batch $name=FAIL" >> "$out"; fail=1
    fi
  }
  say "① 确定性验收（mock 上游，不联网）"
  run_batch policy "$REPO/tests/test_policy.py" "$REPO/tests/test_router.py" "$REPO/tests/test_quota.py"
  run_batch gateway "$REPO/tests/test_gateway_e2e.py" "$REPO/tests/test_config.py" "$REPO/tests/test_thinking_echo.py"
  run_batch recovery "$REPO/tests/test_recovery_schedule.py" "$REPO/tests/test_dwell_review.py" "$REPO/tests/test_model_pools.py"
  run_batch quota_recovery "$REPO/tests/test_cpa_live_recovery.py" "$REPO/tests/test_official.py" "$REPO/tests/test_recovery_interval_config.py"
  run_batch promotion "$REPO/tests/test_staging_promote.py" "$REPO/tests/test_staging_cleanup.py" "$REPO/tests/test_gateway_only_restart.py"
  run_batch release_controls "$REPO/tests/test_release_disabled_controls.py" "$REPO/tests/test_cpa_verify.py" "$REPO/tests/test_cpa_release.py"
  run_batch unified_targets "$REPO/tests/test_execution_targets.py" "$REPO/tests/test_target_validation.py" "$REPO/tests/test_sub_executor.py"
  run_batch sub_pool "$REPO/tests/test_sub_pool.py" "$REPO/tests/test_native_messages.py" "$REPO/tests/test_external_sub.py"
  run_batch native_channels "$REPO/tests/test_official_channels.py" "$REPO/tests/test_official_auth.py" "$REPO/tests/test_super_session.py"
  run_batch native_execution "$REPO/tests/test_codex_native.py" "$REPO/tests/test_execution_policy.py" "$REPO/tests/test_backend_plugins.py"
  run_batch execution_catalog "$REPO/tests/test_execution_catalog.py" "$REPO/tests/test_native_task.py"
  run_batch gemini_native "$REPO/tests/test_gemini_native.py" "$REPO/tests/test_native_deployment.py"
  run_batch resource_admission "$REPO/tests/test_resource_admission.py"
  run_batch responses "$REPO/tests/test_responses_gateway.py" "$REPO/tests/test_codex_gateway.py"
  run_batch tool_regressions "$REPO/tests/test_sub_permissions.py" "$REPO/tests/test_codec_tool_search.py" "$REPO/tests/test_staging_tool_regressions.py"
  run_batch server_search "$REPO/tests/test_server_search_bridge.py" "$REPO/tests/test_server_search_capability.py"
  run_batch workbuddy_removal "$REPO/tests/test_workbuddy_removal.py" "$REPO/tests/test_native_release.py"
  run_batch unified_management "$REPO/tests/test_model_management.py" "$REPO/tests/test_unified_sub_verify.py" "$REPO/tests/test_unified_sub_release.py"
  if node --test "$REPO/tests/test_dashboard_pools.mjs" "$REPO/tests/test_dashboard_external_sub.mjs" "$REPO/tests/test_dashboard_models.mjs" >"$batch_log.dashboard" 2>&1; then
    echo "batch dashboard=PASS" >> "$out"
  else
    echo "batch dashboard=FAIL" >> "$out"; fail=1
  fi

  echo "RESULT=$([ "$fail" = 0 ] && echo PASS || echo FAIL)" >> "$out"
  say "结果：$out → $(tail -1 "$out")"
  return "$fail"
}

stop_verify_server() {
  local pid="$1" i
  kill "$pid" 2>/dev/null || return 0
  # 隔离实例可能仍在等待已取消的上游请求；清理不能因此无限阻塞验收回执。
  for i in {1..20}; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  if kill -0 "$pid" 2>/dev/null; then
    warn "隔离实例退出超时，终止本次验证子进程 pid=$pid（不影响生产）"
    kill -KILL "$pid" 2>/dev/null
  fi
  wait "$pid" 2>/dev/null || true
}

cmd_verify_external_sub() {
  mkdir -p "$RESDIR"
  local stamp out evidence log
  stamp="$(ts)"
  out="$RESDIR/verify-$stamp.txt"
  evidence="$RESDIR/external-sub-$stamp.json"
  log="$RESDIR/verify-$stamp.external-sub.log"
  {
    echo "candidate=$CAND"
    echo "candidate_sha256=$(sha "$CAND")"
    echo "code_sha256=$(code_sha)"
    echo "at=$(date -Is)"
    echo "scope=external-sub"
  } > "$out"
  say "① 外部Sub契约验收（fake SeatMux，不请求CPA）"
  if ! "$PY" -m pytest -c "$REPO/pyproject.toml" -q "$REPO/tests/test_external_sub.py" >"$log" 2>&1; then
    echo "external_sub_contract=FAIL" >> "$out"
    echo "RESULT=FAIL" >> "$out"
    warn "⛔ 外部Sub契约未通过：$log"; return 1
  fi
  echo "external_sub_contract=PASS" >> "$out"
  say "② SeatMux → agy → Hydrogen 实际连通验收（不经过CPA）"
  if ! "$PY" "$REPO/staging/external_sub_release.py" verify \
      --candidate "$CAND" --live "$LIVE" --evidence "$evidence" \
      --candidate-sha "$(sha "$CAND")" --code-sha "$(code_sha)" >>"$log" 2>&1; then
    echo "external_sub_verify=FAIL" >> "$out"
    echo "RESULT=FAIL" >> "$out"
    warn "⛔ 外部Sub实际验收未通过：$log；原始JSON：$evidence"; return 1
  fi
  {
    echo "external_sub_verify=PASS"
    echo "external_sub_evidence=$evidence"
    echo "external_sub_evidence_sha256=$(sha "$evidence")"
    echo "RESULT=PASS"
  } >> "$out"
  say "结果：$out → RESULT=PASS（仅外部Sub范围，不代表CPA健康）"
}

cmd_verify() {
  need_cand || return 2
  local with_paid=0 with_gpt=0 custom="" cpa_manifest="" cpa_flag=0 external_sub=0 unified_migration=0 workbuddy_removal=0 native_messages=0
  local -a binding_args=() task_args=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --external-sub) external_sub=1 ;;
      --unified-sub-migration) unified_migration=1 ;;
      --remove-workbuddy) workbuddy_removal=1 ;;
      --native-messages) native_messages=1 ;;
      --with-paid) with_paid=1 ;;
      --with-gpt)  with_gpt=1 ;;
      --aliases)   shift; custom="${1:-}" ;;
      --cpa-manifest) cpa_flag=1; shift; cpa_manifest="${1:-}" ;;
      *) warn "未知参数：$1"; return 2 ;;
    esac
    shift
  done
  if [ "$native_messages" = 1 ]; then
    if [ "$workbuddy_removal" = 1 ] || [ "$unified_migration" = 1 ] || [ "$external_sub" = 1 ] || [ "$with_paid" = 1 ] || [ "$with_gpt" = 1 ] || [ -n "$custom" ] || [ -z "$cpa_manifest" ]; then
      warn "⛔ 原生桥接范围仅接受 --cpa-manifest，不与其它范围/付费/自定义alias混用"; return 2
    fi
    "$PY" "$REPO/staging/unified_sub_release.py" scope --native-messages --candidate "$CAND" --live "$LIVE" || return 2
    binding_args=(--binding-scope codex)
    task_args=(--pool-first)
  fi
  if [ "$workbuddy_removal" = 1 ]; then
    if [ "$unified_migration" = 1 ] || [ "$external_sub" = 1 ] || [ "$with_paid" = 1 ] || [ "$with_gpt" = 1 ] || [ -n "$custom" ] || [ -z "$cpa_manifest" ]; then
      warn "⛔ WorkBuddy移除仅接受 --cpa-manifest，不与其它范围/付费/自定义alias混用"; return 2
    fi
    "$PY" "$REPO/staging/unified_sub_release.py" scope --remove-workbuddy --candidate "$CAND" --live "$LIVE" || return 2
    binding_args=(--binding-scope codex)
    task_args=(--pool-first)
  fi
  if [ "$unified_migration" = 1 ]; then
    if [ "$external_sub" = 1 ] || [ "$with_paid" = 1 ] || [ "$with_gpt" = 1 ] || [ "$cpa_flag" = 1 ] || [ -n "$custom" ]; then
      warn "⛔ 统一迁移范围不与其他验证范围混用"; return 2
    fi
    "$PY" "$REPO/staging/unified_sub_release.py" scope --candidate "$CAND" --live "$LIVE" || return 2
  fi
  if [ "$external_sub" = 1 ]; then
    if [ "$with_paid" = 1 ] || [ "$with_gpt" = 1 ] || [ "$cpa_flag" = 1 ] || [ -n "$custom" ]; then
      warn "⛔ --external-sub 不与HTTP/CPA验证参数混用"; return 2
    fi
    cmd_verify_external_sub
    return $?
  fi
  if [ "$cpa_flag" = 1 ] && [ -z "$cpa_manifest" ]; then
    warn "⛔ --cpa-manifest 需要一个 manifest 路径"; return 2
  fi
  if [ -n "$cpa_manifest" ]; then
    [ -f "$cpa_manifest" ] || { warn "⛔ --cpa-manifest 不存在：$cpa_manifest"; return 2; }
    cpa_manifest="$(realpath "$cpa_manifest")"
    [ -n "$cpa_manifest" ] || { warn "⛔ --cpa-manifest 无法解析为绝对路径"; return 2; }
  fi
  mkdir -p "$RESDIR"
  local stamp; stamp="$(ts)"
  local out="$RESDIR/verify-$stamp.txt" log="$RESDIR/verify-$stamp.serve.log" fail=0
  local evidence="$RESDIR/cpa-verify-$stamp.json" probe=""
  local aliases
  if [ "$workbuddy_removal" = 1 ]; then
    aliases="agentos-superior agentos-target-cpa-luna"
  elif [ "$unified_migration" = 1 ]; then
    aliases=""
  elif [ -n "$custom" ]; then
    aliases="$custom"
  elif ! aliases="$(cand_aliases default)" || [ -z "$aliases" ]; then
    warn "⛔ 无法从候选派生HTTP探测入口；未发出请求"; return 2
  fi
  [ "$with_paid" = 1 ] && aliases="$aliases $ALIASES_WITH_PAID"
  [ "$with_gpt" = 1 ]  && aliases="$aliases $ALIASES_WITH_GPT"

  {
    echo "candidate=$CAND"
    echo "candidate_sha256=$(sha "$CAND")"
    echo "code_sha256=$(code_sha)"
    echo "at=$(date -Is)"
    echo "aliases=$aliases"
    [ "$unified_migration" = 1 ] && echo "scope=unified-sub-migration"
    if [ "$workbuddy_removal" = 1 ]; then echo "scope=workbuddy-removal"; echo "binding_scope=codex"; fi
    if [ "$native_messages" = 1 ]; then
      echo "scope=native-messages"; echo "binding_scope=codex"
      echo "google_binding=NOT_CONSUMED_UNCHANGED_CONFIGURATION"
    fi
  } > "$out"

  # 前置检查（可失败）：待探测的别名必须**真实存在于候选 model_aliases**。
  # 别名集是 harness 的一部分；写错的别名（历史默认集里的 `go`）会让每条请求都
  # 必然失败，但那是 harness 陈旧，不是渠道故障 —— 所以这里在起隔离实例、发出
  # 任何真实请求之前就停下，并把原因写进证据文件。
  local known_aliases name
  local -a unknown=()
  if ! known_aliases="$(cand_aliases)"; then
    echo "reason=cannot_read_model_aliases" >> "$out"
    echo "RESULT=FAIL" >> "$out"
    warn "⛔ harness 无法从候选读取 model_aliases：$CAND（$PY + PyYAML）"
    warn "   harness 配置错误；不是渠道故障。未起隔离实例，未发出任何真实请求。"
    return 2
  fi
  for name in $aliases; do
    if ! grep -qxF -- "$name" <<< "$known_aliases"; then
      unknown+=("$name")
    fi
  done
  if [ "${#unknown[@]}" -gt 0 ]; then
    for name in "${unknown[@]}"; do
      echo "reason=unknown_alias $name" >> "$out"
      warn "⛔ harness 别名配置错误：$name 不在候选 model_aliases 中；不是渠道故障。"
    done
    echo "RESULT=FAIL" >> "$out"
    warn "   候选现有别名：$(printf '%s ' $known_aliases)"
    warn "   未起隔离实例，未发出任何真实请求；修正别名集后重跑 $0 verify"
    return 2
  fi

  # CPA 逐腿证据：用 cpa_verify 生成单腿 probe 配置（原候选只读）。
  # 无 --cpa-manifest 时完全走旧路径，行为不变。
  if [ -n "$cpa_manifest" ]; then
    probe="$RESDIR/.cpa-probe-$stamp.yaml"
    say "① CPA 逐腿：生成 probe 配置（原候选不改）"
    if ! "$PY" "$REPO/staging/cpa_verify.py" config \
        --candidate "$CAND" --output "$probe" >>"$log" 2>&1; then
      echo "reason=cpa_probe_config" >> "$out"
      echo "RESULT=FAIL" >> "$out"
      warn "⛔ CPA probe 配置生成失败（见 $log）"
      rm -f "$probe"
      return 2
    fi
  fi

  say "② 起隔离实例 $BASE（账本 $STAGING_LEDGER，与生产分开）"
  local serve_cfg="$CAND"
  [ -n "$probe" ] && serve_cfg="$probe"
  ( cd "$REPO" && "$PY" -m orchestra.cli serve \
      --config "${serve_cfg#$REPO/}" --host 127.0.0.1 --port "$PORT" \
      --ledger "$STAGING_LEDGER" --log-level warning ) >"$log" 2>&1 &
  local pid=$!
  # 任何出口（含提前 return）都要停掉隔离子进程并清理 owned probe 文件。
  trap "stop_verify_server $pid; rm -f '$probe'" EXIT

  local i
  for i in $(seq 1 40); do
    curl --noproxy '*' -sf --max-time 2 -o /dev/null "$BASE/healthz" && break
    sleep 0.5
  done
  if ! curl --noproxy '*' -sf --max-time 2 -o /dev/null "$BASE/healthz"; then
    echo "reason=staging 实例没起来（见 $log）" >> "$out"
    echo "RESULT=FAIL" >> "$out"
    warn "⛔ 隔离实例没起来：$log"; kill "$pid" 2>/dev/null; return 4
  fi

  if [ -n "$cpa_manifest" ] || [ "$unified_migration" = 1 ]; then
    if ! "$PY" "$REPO/staging/cpa_verify.py" sync-controls \
        --candidate "$CAND" --base-url "$BASE" --control-ledger "$CONTROL_LEDGER" >>"$log" 2>&1; then
      echo "reason=provider_controls_sync_failed" >> "$out"
      echo "RESULT=FAIL" >> "$out"
      warn "⛔ 生产启停状态同步失败；检查生产账本与隔离实例管理接口（见 $log）"
      return 4
    fi
  fi

  say "③ 真实最小推理（每别名 1 次，max_tokens=256；要求 200 + 可见 text）"
  # 协议由别名决定：`go`/`smart`/`fallback`/`gpt` 是 chat；带 `-cc` / `cc` 的是 anthropic。
  # ⛔ 拿 anthropic 请求打 chat 别名会得到「协议不匹配」—— 那是测试写错，不是渠道坏。
  is_chat_alias() {
    case "$1" in
      smart|gpt|go|fallback|luna|sol|gpt6) return 0 ;;
      *) return 1 ;;
    esac
  }
  local alias code prov reason has_text path body_kind
  for alias in $aliases; do
    if is_chat_alias "$alias"; then path="/v1/chat/completions"; body_kind=chat
    else                          path="/v1/messages";          body_kind=anthropic; fi
    code="$(curl --noproxy '*' -sS --max-time 90 -o /tmp/stage_body.$$ \
      -D /tmp/stage_hdr.$$ -w '%{http_code}' "$BASE$path" \
      -H 'content-type: application/json' \
      -d "{\"model\":\"$alias\",\"max_tokens\":256,\"messages\":[{\"role\":\"user\",\"content\":\"reply with exactly OK\"}]}" 2>/dev/null)"
    prov="$(grep -i '^x-gateway-provider:' /tmp/stage_hdr.$$ 2>/dev/null | cut -d' ' -f2- | tr -d '\r')"
    reason="$(grep -i '^x-gateway-reason:' /tmp/stage_hdr.$$ 2>/dev/null | cut -d' ' -f2- | tr -d '\r' | head -c 160)"
    if [ "$body_kind" = chat ]; then
      has_text="$(jq -r '((.choices[0].message.content // "") | length)' /tmp/stage_body.$$ 2>/dev/null || echo 0)"
    else
      has_text="$(jq -r '[.content[]? | select(.type=="text" and ((.text // "")|length>0))] | length' /tmp/stage_body.$$ 2>/dev/null || echo 0)"
    fi
    if [ "$code" = 200 ] && [ "${has_text:-0}" -gt 0 ]; then
      say "  ✅ $alias（$body_kind）→ $prov（$reason）"
      echo "alias $alias=PASS protocol=$body_kind provider=$prov reason=$reason" >> "$out"
    else
      local msg
      msg="$(jq -r '.error.message // .error.type // empty' /tmp/stage_body.$$ 2>/dev/null | head -c 200)"
      say "  ⛔ $alias → HTTP $code ${prov:+provider=$prov} ${msg:-}"
      echo "alias $alias=FAIL protocol=$body_kind http=$code provider=$prov msg=$msg" >> "$out"
      fail=1
    fi
  done
  rm -f /tmp/stage_body.$$ /tmp/stage_hdr.$$

  # CPA 逐腿证据：cpa_verify 已产出 required/cases/result，这里只复用它做绑定判据，
  # 不复制协议解析。旧聚合 alias PASS 不能替代这一节。
  if [ -n "$cpa_manifest" ]; then
    say "④ CPA 逐腿证据（实际启用的 plan 腿 × 非流式 + SSE；停用项保留排除记录）"
    local cpa_out
    if cpa_out="$("$PY" "$REPO/staging/cpa_verify.py" run \
        --candidate "$CAND" --base-url "$BASE" \
        --output "$evidence" --cpa-manifest "$cpa_manifest" \
        --control-ledger "$CONTROL_LEDGER" 2>&1)"; then
      printf '%s\n' "$cpa_out" >>"$log"
      case "$cpa_out" in
        *PASS_WITH_DEGRADED*)
          # 上游额度/容量耗尽的腿记为 degraded：失败读数原样保留，不伪装成 PASS。
          echo "cpa_verify=PASS_WITH_DEGRADED" >> "$out" ;;
        *) echo "cpa_verify=PASS" >> "$out" ;;
      esac
    else
      printf '%s\n' "$cpa_out" >>"$log"
      echo "cpa_verify=FAIL" >> "$out"; fail=1
    fi
    local bind_err="" bind_cat="" ev_sha=""
    if bind_err="$("$PY" "$REPO/staging/cpa_release.py" check \
        --candidate "$CAND" --manifest "$cpa_manifest" --evidence "$evidence" \
        --control-ledger "$CONTROL_LEDGER" "${binding_args[@]}" 2>&1)"; then
      echo "cpa_binding=PASS" >> "$out"
    else
      bind_cat="$(printf '%s' "$bind_err" | sed -n 's/.*category=\([A-Za-z0-9_]*\).*/\1/p' | head -1)"
      echo "cpa_binding=FAIL category=${bind_cat:-unknown}" >> "$out"
      fail=1
    fi
    [ -f "$evidence" ] && ev_sha="$(sha "$evidence")"
    {
      echo "cpa_manifest=$cpa_manifest"
      echo "cpa_manifest_sha256=$(sha "$cpa_manifest")"
      echo "cpa_evidence=$evidence"
      echo "cpa_evidence_sha256=$ev_sha"
    } >> "$out"
  fi

  if grep -qE '^execution_targets:' "$CAND"; then
    local unified_evidence="$RESDIR/unified-sub-$stamp.json"
    say "⑤ 统一入口完整文件任务（CPA/官方CLI 与 SeatMux/agy）"
    if "$PY" "$REPO/staging/unified_sub_verify.py" verify \
        --candidate "$CAND" --gateway-url "$BASE" --evidence "$unified_evidence" "${task_args[@]}" >>"$log" 2>&1; then
      echo "unified_sub_tasks=PASS" >> "$out"
    else
      echo "unified_sub_tasks=FAIL" >> "$out"; fail=1
    fi
    echo "unified_sub_evidence=$unified_evidence" >> "$out"
    [ -f "$unified_evidence" ] && echo "unified_sub_evidence_sha256=$(sha "$unified_evidence")" >> "$out"
  fi
  if [ "$native_messages" = 1 ]; then
    local native_evidence="$RESDIR/native-messages-$stamp.json"
    say "⑥ 原生客户端→完整池→SeatMux：Read/Write/Read 逐字文件闭环"
    if "$PY" "$REPO/staging/verify_native_messages.py" --config "$CAND" --gateway-url "$BASE" \
        --candidate-sha "$(sha "$CAND")" --code-sha "$(code_sha)" --output "$native_evidence" >>"$log" 2>&1; then
      echo "native_messages=PASS" >> "$out"
    else
      echo "native_messages=FAIL" >> "$out"; fail=1
    fi
    echo "native_messages_evidence=$native_evidence" >> "$out"
    [ -f "$native_evidence" ] && echo "native_messages_evidence_sha256=$(sha "$native_evidence")" >> "$out"
    local search_evidence="$RESDIR/native-search-$stamp.json"
    say "⑦ 真实客户端 WebSearch → SeatMux → 已注册 Exa MCP → 来源消费"
    if "$PY" "$REPO/staging/verify_native_messages.py" --search --config "$CAND" --gateway-url "$BASE" \
        --candidate-sha "$(sha "$CAND")" --code-sha "$(code_sha)" --output "$search_evidence" >>"$log" 2>&1; then
      echo "native_search=PASS" >> "$out"
    else
      echo "native_search=FAIL" >> "$out"; fail=1
    fi
    echo "native_search_evidence=$search_evidence" >> "$out"
    [ -f "$search_evidence" ] && echo "native_search_evidence_sha256=$(sha "$search_evidence")" >> "$out"
  fi
  stop_verify_server "$pid"
  trap - EXIT
  rm -f "$probe"
  echo "RESULT=$([ "$fail" = 0 ] && echo PASS || echo FAIL)" >> "$out"
  say "结果：$out → $(tail -1 "$out")"
  return "$fail"
}

# 门禁的 CPA 判定：**只读候选文本**，不调用外部命令。
# provider 级 `cliproxy:` 键（缩进块式、带引号或流式书写）都算需要 CPA 逐腿证据。
# 这样被裁剪的隔离夹具（只复制 stage.sh，没有 .venv / cpa_release.py）里普通候选
# 仍按旧门禁走，不会再把 `needs-cpa` 打成不可读的 127。
cand_needs_cpa() {
  grep -qE '^[[:space:]]+["'\'']?cliproxy["'\'']?:([[:space:]{]|$)' "$CAND"
}

# 门禁：结论必须**晚于**被验证的那一版（candidate_sha256 逐位相同）。
gate_ok() {
  local allow_degraded="${1:-0}" external_sub="${2:-0}" unified_migration="${3:-0}" workbuddy_removal="${4:-0}" native_messages="${5:-0}"
  local -a binding_args=() task_args=()
  need_cand || return 2
  # 候选与生产一致时仍允许晋升：那是**纯代码变更**，晋升动作 = 网关重启。
  # 仍然要求证据存在且与当前代码/配置同版本（下面的哈希检查）。
  local cur code
  if ! cur="$(sha "$CAND")" || ! code="$(code_sha)"; then
    warn "⛔ 配置或代码指纹计算失败；保留原配置，修复文件与哈希工具后重新验收"; return 3
  fi
  local kind f cand_sha res
  for kind in accept verify; do
    f="$(latest "$kind")"
    if [ -z "$f" ]; then warn "⛔ 没有 $kind 结果（先跑 $0 $kind）"; return 3; fi
    cand_sha="$(grep -m1 '^candidate_sha256=' "$f" | cut -d= -f2)"
    res="$(tail -1 "$f")"
    if [ "$cand_sha" != "$cur" ]; then
      warn "⛔ $kind 结果是**旧版配置**的（$f：$cand_sha ≠ 当前 $cur）—— 改完必须重跑"
      return 3
    fi
    if [ "$(grep -m1 '^code_sha256=' "$f" | cut -d= -f2)" != "$code" ]; then
      warn "⛔ $kind 结果是**旧版代码**的（$f）—— 代码改过，必须重跑"
      return 3
    fi
    if [ "$res" = "RESULT=FAIL" ] && [ "$kind" = verify ] && [ "$allow_degraded" = 1 ]; then
      warn "⚠️ verify 未通过，但已有明确的上线指令；保留失败证据，按降级批准继续。"
    elif [ "$res" != "RESULT=PASS" ]; then
      warn "⛔ $kind 未通过：$f（$res）"
      return 3
    fi
  done

  # 显式独立通道：验证范围与晋升范围必须一致，不能冒充HTTP/CPA发布。
  local verify_file verify_scope
  verify_file="$(latest verify)"
  verify_scope="$(grep -m1 '^scope=' "$verify_file" | cut -d= -f2-)"
  if [ "$external_sub" = 1 ]; then
    if [ "$verify_scope" != external-sub ] || ! grep -qx 'external_sub_contract=PASS' "$verify_file" || ! grep -qx 'external_sub_verify=PASS' "$verify_file"; then
      warn "⛔ 外部Sub晋升缺少匹配范围的契约/实际任务证据"; return 3
    fi
    local evidence evidence_sha
    evidence="$(grep -m1 '^external_sub_evidence=' "$verify_file" | cut -d= -f2-)"
    evidence_sha="$(grep -m1 '^external_sub_evidence_sha256=' "$verify_file" | cut -d= -f2-)"
    if [ -z "$evidence" ] || [ ! -f "$evidence" ] || [ -z "$evidence_sha" ] || [ "$(sha "$evidence")" != "$evidence_sha" ]; then
      warn "⛔ 外部Sub证据缺失或已变更"; return 3
    fi
    if ! "$PY" "$REPO/staging/external_sub_release.py" check \
        --candidate "$CAND" --live "$LIVE" --evidence "$evidence" \
        --candidate-sha "$cur" --code-sha "$code"; then
      warn "⛔ 外部Sub范围或实际任务证据不成立"; return 3
    fi
    return 0
  fi
  if [ "$workbuddy_removal" = 1 ]; then
    if [ "$verify_scope" != workbuddy-removal ] || [ "$allow_degraded" = 1 ] || [ "$external_sub" = 1 ] || [ "$unified_migration" = 1 ]; then
      warn "⛔ WorkBuddy移除证据范围不匹配或混用了豁免"; return 3
    fi
    "$PY" "$REPO/staging/unified_sub_release.py" scope --remove-workbuddy --candidate "$CAND" --live "$LIVE" || return 3
    binding_args=(--binding-scope codex)
    task_args=(--pool-first)
  fi
  if [ "$unified_migration" = 1 ]; then
    if [ "$verify_scope" != unified-sub-migration ] || [ "$allow_degraded" = 1 ]; then
      warn "⛔ 统一迁移范围必须匹配，且不接受降级批准"; return 3
    fi
  elif [ -n "$verify_scope" ] && [ "$workbuddy_removal" != 1 ] && [ "$native_messages" != 1 ]; then
    warn "⛔ 外部范围证据不能用于默认HTTP/CPA晋升"; return 3
  fi

  if [ "$native_messages" = 1 ]; then
    if [ "$verify_scope" != native-messages ] || [ "$allow_degraded" = 1 ] || [ "$external_sub" = 1 ] || [ "$unified_migration" = 1 ] || [ "$workbuddy_removal" = 1 ]; then
      warn "⛔ 原生桥接证据范围不匹配或混用了豁免"; return 3
    fi
    "$PY" "$REPO/staging/unified_sub_release.py" scope --native-messages --candidate "$CAND" --live "$LIVE" || return 3
    binding_args=(--binding-scope codex)
    task_args=(--pool-first)
    local native_evidence native_sha
    native_evidence="$(grep -m1 '^native_messages_evidence=' "$verify_file" | cut -d= -f2-)"
    native_sha="$(grep -m1 '^native_messages_evidence_sha256=' "$verify_file" | cut -d= -f2-)"
    if ! grep -qx 'native_messages=PASS' "$verify_file" || [ -z "$native_sha" ] || \
        [ ! -f "$native_evidence" ] || [ "$(sha "$native_evidence")" != "$native_sha" ]; then
      warn "⛔ 原生桥接工具闭环证据缺失或已变更"; return 3
    fi
    if ! "$PY" "$REPO/staging/verify_native_messages.py" --check --output "$native_evidence" \
        --candidate-sha "$cur" --code-sha "$code"; then
      warn "⛔ 原生桥接工具闭环未通过"; return 3
    fi
    local search_evidence search_sha
    search_evidence="$(grep -m1 '^native_search_evidence=' "$verify_file" | cut -d= -f2-)"
    search_sha="$(grep -m1 '^native_search_evidence_sha256=' "$verify_file" | cut -d= -f2-)"
    if ! grep -qx 'native_search=PASS' "$verify_file" || [ -z "$search_sha" ] || \
        [ ! -f "$search_evidence" ] || [ "$(sha "$search_evidence")" != "$search_sha" ]; then
      warn "⛔ 原生搜索证据缺失或已变更"; return 3
    fi
    if ! "$PY" "$REPO/staging/verify_native_messages.py" --search --check --output "$search_evidence" \
        --candidate-sha "$cur" --code-sha "$code"; then
      warn "⛔ 原生搜索来源消费验收未通过"; return 3
    fi
  fi

  if grep -qE '^execution_targets:' "$CAND"; then
    local unified_evidence unified_sha
    unified_evidence="$(grep -m1 '^unified_sub_evidence=' "$verify_file" | cut -d= -f2-)"
    unified_sha="$(grep -m1 '^unified_sub_evidence_sha256=' "$verify_file" | cut -d= -f2-)"
    if ! grep -qx 'unified_sub_tasks=PASS' "$verify_file" || [ -z "$unified_sha" ] || \
        [ ! -f "$unified_evidence" ] || [ "$(sha "$unified_evidence")" != "$unified_sha" ]; then
      warn "⛔ 统一池缺少完整任务证据，或证据已变更"; return 3
    fi
    if ! "$PY" "$REPO/staging/unified_sub_verify.py" check \
        --candidate "$CAND" --evidence "$unified_evidence" "${task_args[@]}"; then
      warn "⛔ 统一目标四属性或真实文件消费结果不匹配"; return 3
    fi
  fi

  if [ "$unified_migration" = 1 ]; then
    if ! "$PY" "$REPO/staging/unified_sub_release.py" check \
        --candidate "$CAND" --live "$LIVE" --evidence "$unified_evidence"; then
      warn "⛔ 统一迁移差异超出批准范围，或实际任务证据不成立"; return 3
    fi
    return 0
  fi

  # CPA 迁移候选：必须消费 verify 产出的**逐腿** JSON 证据。
  # 判定来自候选文本；普通候选（无 cliproxy）完全走旧路径，不触碰任何 CPA 文件。
  # ⛔ --approved-degraded 只豁免聚合 alias 的 FAIL，不能豁免这里的必需失败。
  if cand_needs_cpa; then
    # helper 缺失是硬失败：不能静默跳过，也不能让 python 报不可读的 127。
    if [ ! -x "$PY" ]; then
      warn "⛔ 候选含 cliproxy，但 Python 不可执行：$PY"
      warn "   下一步：修复 AgentOS/orchestra/.venv 后重跑 $0 promote"
      return 3
    fi
    if [ ! -f "$REPO/staging/cpa_release.py" ]; then
      warn "⛔ 候选含 cliproxy，但缺少 CPA 绑定 helper：$REPO/staging/cpa_release.py"
      warn "   下一步：恢复 staging/cpa_release.py（见 staging/cpa_release.md 第 5 节）后重跑 $0 promote；"
      warn "   被裁剪的隔离夹具不能晋升 cliproxy 候选"
      return 3
    fi
    local vf cpa_err
    vf="$(latest verify)"
    if [ -z "$vf" ]; then
      warn "⛔ 候选含 cliproxy，但没有 verify 结果（先跑 $0 verify --cpa-manifest PATH）"
      return 3
    fi
    if ! grep -q '^cpa_evidence=' "$vf"; then
      warn "⛔ 候选含 cliproxy，但最近 verify 是旧聚合 receipt（无 CPA 逐腿证据）：$vf"
      warn "   旧聚合 alias PASS 不能当作全迁移验证；先跑 $0 verify --cpa-manifest PATH"
      return 3
    fi
    if ! cpa_err="$("$PY" "$REPO/staging/cpa_release.py" check \
        --candidate "$CAND" --receipt "$vf" --control-ledger "$CONTROL_LEDGER" "${binding_args[@]}" 2>&1)"; then
      warn "⛔ CPA 逐腿证据不成立：$vf → $cpa_err"
      return 3
    fi
    say "CPA 逐腿证据已绑定：$vf"
  fi
  return 0
}

cmd_promote() {
  local approved_degraded=0 external_sub=0 unified_migration=0 workbuddy_removal=0 native_messages=0 arg receipt
  for arg in "$@"; do
    case "$arg" in
      --external-sub) external_sub=1 ;;
      --unified-sub-migration) unified_migration=1 ;;
      --remove-workbuddy) workbuddy_removal=1 ;;
      --native-messages) native_messages=1 ;;
      --approved-degraded) approved_degraded=1 ;;
      *) warn "未知参数：$arg"; return 2 ;;
    esac
  done
  if [ "$workbuddy_removal" = 1 ] && { [ "$external_sub" = 1 ] || [ "$unified_migration" = 1 ] || [ "$approved_degraded" = 1 ]; }; then
    warn "⛔ WorkBuddy移除不与其他范围或降级批准混用"; return 2
  fi
  if [ "$external_sub" = 1 ] && [ "$approved_degraded" = 1 ]; then
    warn "⛔ --external-sub 不接受 --approved-degraded"; return 2
  fi
  if [ "$unified_migration" = 1 ] && { [ "$external_sub" = 1 ] || [ "$approved_degraded" = 1 ]; }; then
    warn "⛔ 统一迁移不与外部范围或降级批准混用"; return 2
  fi
  if [ "$native_messages" = 1 ] && { [ "$external_sub" = 1 ] || [ "$unified_migration" = 1 ] || [ "$workbuddy_removal" = 1 ] || [ "$approved_degraded" = 1 ]; }; then
    warn "⛔ 原生桥接不与其它范围或降级批准混用"; return 2
  fi
  gate_ok "$approved_degraded" "$external_sub" "$unified_migration" "$workbuddy_removal" "$native_messages" || return $?

  if [ "$approved_degraded" = 1 ]; then
    receipt="$RESDIR/promotion-$(ts).txt"
    local accept_file verify_file
    accept_file="$(latest accept)"
    verify_file="$(latest verify)"
    {
      echo "mode=approved-degraded"
      echo "authorization=caller-attested via --approved-degraded"
      echo "candidate_sha256=$(sha "$CAND")"
      echo "code_sha256=$(code_sha)"
      echo "accept=$accept_file"
      echo "verify=$verify_file"
      echo "verify_result=$(tail -1 "$verify_file")"
      echo "at=$(date -Is)"
    } > "$receipt"
    warn "⚠️ 按 --approved-degraded 声明的授权上线；本次验证原始证据保留于 $verify_file"
  fi

  local backup
  if cmp -s "$CAND" "$LIVE"; then
    say "① 候选与生产一致 ⇒ 保留配置，只做网关重启"
  else
    backup="$LIVE.bak-$(ts)"
    if ! cp -p "$LIVE" "$backup"; then
      warn "⛔ 生产配置备份失败；未写生产、未请求重启，检查权限与磁盘后再操作"
      if [ -n "${receipt:-}" ]; then printf 'RESULT=BACKUP_FAILED\n' >> "$receipt"; fi
      return 4
    fi
    say "① 备份生产配置 → $backup"
    if ! cp "$CAND" "$LIVE"; then
      warn "⛔ 生产配置写入失败；尝试恢复当次备份，不请求重启"
      if cp -p "$backup" "$LIVE"; then
        warn "   已恢复原配置；本次发布失败，未请求重启"
        if [ -n "${receipt:-}" ]; then printf 'RESULT=CONFIG_RESTORED_NO_RESTART\n' >> "$receipt"; fi
      else
        warn "   ⛔ 生产配置恢复失败，状态未知；未请求重启，核对 $backup 与 $LIVE 后再操作"
        if [ -n "${receipt:-}" ]; then printf 'RESULT=ROLLBACK_FAILED\n' >> "$receipt"; fi
      fi
      return 4
    fi
    say "② 写入生产配置（sha=$(sha "$LIVE")）"
  fi
  if "$REPO/gw.sh" restart --gateway-only >/tmp/stage_promote.$$ 2>&1 && \
     curl --noproxy '*' -sf --max-time 3 -o /dev/null "http://127.0.0.1:8000/healthz"; then
    say "③ 网关重启命令成功；/healthz 200（不代表无损切换、代码版本或任务验收）"
    if [ -n "${receipt:-}" ]; then
      printf 'RESULT=DEPLOYED_APPROVED_DEGRADED\n' >> "$receipt"
      say "降级上线记录：$receipt"
    fi
    rm -f /tmp/stage_promote.$$
    return 0
  fi
  warn "⛔ 重启或健康检查失败 —— 自动回滚${backup:+到 $backup}"
  cat /tmp/stage_promote.$$ >&2; rm -f /tmp/stage_promote.$$
  if [ -n "${backup:-}" ] && ! cp -p "$backup" "$LIVE"; then
    warn "   ⛔ 生产配置恢复失败，状态未知；不再次重启，核对 $backup 与 $LIVE 后再操作"
    if [ -n "${receipt:-}" ]; then printf 'RESULT=ROLLBACK_FAILED\n' >> "$receipt"; fi
    return 4
  fi
  if "$REPO/gw.sh" restart --gateway-only >/dev/null 2>&1 && \
     curl --noproxy '*' -sf --max-time 3 -o /dev/null "http://127.0.0.1:8000/healthz"; then
    warn "   回滚重启命令成功且 /healthz 200；业务任务状态仍需独立确认"
    if [ -n "${receipt:-}" ]; then printf 'RESULT=ROLLED_BACK\n' >> "$receipt"; fi
  else
    warn "   ⛔ 回滚重启或健康检查失败，服务状态未知：看 ./gw.sh log"
    if [ -n "${receipt:-}" ]; then printf 'RESULT=ROLLBACK_FAILED\n' >> "$receipt"; fi
  fi
  return 4
}

cmd_rollback() {
  local backup
  backup="$(ls -1 "$LIVE".bak-* 2>/dev/null | sort | tail -1)"
  [ -n "$backup" ] || { warn "⛔ 没有生产配置备份"; return 2; }
  if ! cp -p "$backup" "$LIVE"; then
    warn "⛔ 生产配置恢复失败，状态未知；未请求重启，核对 $backup 与 $LIVE 后再操作"; return 4
  fi
  say "已恢复 $backup → $LIVE"
  if ! "$REPO/gw.sh" restart --gateway-only >/dev/null 2>&1; then
    warn "⛔ 回滚重启命令失败，服务状态未知：看 ./gw.sh log"; return 3
  fi
  curl --noproxy '*' -sf --max-time 3 -o /dev/null "http://127.0.0.1:8000/healthz" \
    && say "/healthz 200 ✅" || { warn "⛔ /healthz 不通"; return 3; }
}

case "${1:-status}" in
  status)   cmd_status ;;
  reset)    cmd_reset ;;
  check)    cmd_check ;;
  accept)   cmd_accept ;;
  verify)   shift; cmd_verify "$@" ;;
  promote)  shift; cmd_promote "$@" ;;
  rollback) cmd_rollback ;;
  -h|--help|help) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \?//' ;;
  *) warn "未知子命令：$1"; sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'; exit 2 ;;
esac
