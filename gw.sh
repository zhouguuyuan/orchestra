#!/usr/bin/env bash
# 源码便捷入口：日常命令转交已安装的 Orchestra，实例由 ORCHESTRA_HOME 选择。
# 下方未转交的命令仅供历史生产配置/账本的显式维护，不是本机默认入口。
#
#   ./gw.sh             orchestra on（不修改客户端 settings）
#   ./gw.sh on          启动自有 Orchestra 实例
#   ./gw.sh off         停止自有实例（不操作旧网关，不修改客户端 settings）
#   ./gw.sh sub --cwd 项目目录   stdin任务 → 按完整 Sub 池选择执行器；--model 目标ID仅固定单目标，--status只读
#   ./gw.sh super [--channel gateway|claude-official]   显式启动 Super；不改全局设置，不启动服务
#   ./gw.sh status      服务 / CC 现在指着哪 / 账本有没有待迁的旧键
#   ./gw.sh url         输出所选实例的实际地址，不猜测 8000
#   ./gw.sh switch      已退役；不会隐式恢复旧网关
#   ./gw.sh restart     重启网关
#   ./gw.sh ds          应急直连 DeepSeek 官方 Anthropic API（全角色）
#   ./gw.sh gemini      已退役：旧 Gemini 3.8 Flash HTTP profile 不再生成；Hydrogen 用 sub
#   ./gw.sh google-login 旧 CPA Google 登录路径（不再用于 Gemini；Hydrogen 走 SeatMux）
#   ./gw.sh google-status 已退役：Gemini 路由不在 CPA；读统一 Sub 状态用 sub --status
#   ./gw.sh migrate     账本置换：停服务 → 备份+迁移 → 起服务（--dry-run 只打印映射）
#   ./gw.sh log [-f]    看网关日志
#
# 为什么需要一个专门的入口（两个坑都是实测踩过的）
# ---------------------------------------------------------------------------
# ⭐ 坑一：**网关就是 Claude Code 自己的上游**。先切 CC、再去停/重启网关，等于拿自己
#    的通话线路施工（实测：为迁账本 stop 服务，会话当场没上游）。⇒ 顺序**只能是**migrate

#    「服务先通 → 再切 CC」，所以 `on` **等到 /healthz 200 才写 settings.json**；
#    服务起不来就一个字都不写 —— 切到一个连不上的端点，表现是「CC 直接不能用」，
#    不是「变慢」。
# ⭐ 坑二：`settings.json` 是**共享件**（本机 `scheme` 方案管理器也写它）⇒ 写前备份到
#    `~/.claude/backups/`，把「写了什么 / 原来是什么」记进 `~/.claude/.gw-launcher.json`；
#    `off` 还原前**逐键核对现值是不是仍是自己写的那个**，被别人改过就跳过并告警
#    （⛔ 不覆盖别人的改动）。`null` ＝ 该键**原本不存在** ⇒ `off` 要把它**删掉**，
#    不是留一个空串。
#
# ⛔ 本程序**不碰** `ANTHROPIC_API_KEY`：网关不校入站 key（全包无 `x-api-key`/
#    `Authorization` 处理，实测），碰它只会把一把真 key 无谓地搬来搬去。
#
# 依赖：bash / jq / curl / systemctl / python3（只用来读账本，无 sqlite3 CLI）
set -uo pipefail   # ⚠️ 刻意**不用** `-e`：任何一步失败都要走到「把服务起回来 + 说明原因」

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PY="$REPO/.venv/bin/python"
# 日常入口只管理独立 Orchestra 实例；历史生产运维逻辑仅供下方显式维护命令使用。
case "${1:-on}" in
  on|off|status|restart|url)
    action="${1:-on}"
    [ "$#" -eq 0 ] || shift
    if [ -n "${GW_PYTHON:-}" ]; then
      PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" exec "$GW_PYTHON" -m orchestra.command "$action" "$@"
    fi
    exec orchestra "$action" "$@"
    ;;
  switch|switch-new|switch-old|new|old)
    printf '%s\n' '新旧网关隐式切换已退役；使用 ORCHESTRA_HOME 选择实例，或显式指定 --gateway-url。' >&2
    exit 2
    ;;
  sub|targets|policy|backends)
    if [ -n "${GW_PYTHON:-}" ]; then
      PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" exec "$GW_PYTHON" -m orchestra.command "$@"
    fi
    exec orchestra "$@"
    ;;
esac
# Super 是会话级入口；必须早于 live 配置、jq、systemctl 和共享 settings 处理。
# 官方渠道不要求本机网关/CPA 服务或 providers.live.yaml 存在。
if [ "${1:-}" = super ]; then
  shift
  if [ -n "${GW_CONFIG:-}" ]; then
    set -- --config "$GW_CONFIG" "$@"
  fi
  if [ -n "${GW_PYTHON:-}" ]; then
    export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
    exec "$GW_PYTHON" -m orchestra.cli super "$@"
  fi
  exec orchestra super "$@"
fi
# GW_CONFIG 仅用于测试时注入假生产配置（fake systemctl/config）；默认仍是 live。
CONFIG="${GW_CONFIG:-$REPO/config/providers.live.yaml}"

CLAUDE_DIR="$HOME/.claude"
SETTINGS="$CLAUDE_DIR/settings.json"
BACKUP_DIR="$CLAUDE_DIR/backups"
STATE="$CLAUDE_DIR/.gw-launcher.json"

GW_URL="http://127.0.0.1:8000"
HEALTH_URL="$GW_URL/healthz"
# 单元选择只读**生产配置**：出现任一 `cliproxy:` 段 ⇒ 已部署新版 CPA runtime
# (cpa-v8)，否则仍是旧 CPA。⛔ 绝不根据 staging 候选选择；新模式不再重启旧 CPA。
# cpa 在前：网关里 Plus/Codex 那条腿的上游是它（单元里刻意不写 Requires —— 上游掉线时
# 网关自己会挑别的渠道兜底，不该跟着停；这里只是让先起的先就绪）。
if grep -Eq '^[[:space:]]*cliproxy:' "$CONFIG" 2>/dev/null; then
  CPA_V8_MODE=1
  UNITS=(cpa-v8 orchestra)
else
  CPA_V8_MODE=0
  UNITS=(cpa orchestra)
fi
HEALTH_TIMEOUT_S=40

# 受管键 ⇒ 切到网关时的值。**只碰这些**，settings.json 里其余一切原样不动。
# ⭐ 2026-10-08 用户纠正：兜底档只能兜底，不能让 haiku 常驻消费 PAYG。
#    旧默认为所有角色走 `smart-cc`。2026-11-10 改为既有 Super/Sub 别名：
#    主角色 agentos-superior，Haiku/fresh Sub agentos-subordinate，避免 on 抹掉角色隔离。
#    CC >= 2.1.257 需同时 FORCE=1，否则 OMC 的 model: sonnet 会越过 Sub 默认值。
#    fork / model: inherit 的分叉 skill 仍按原生规则使用主模型；不改变工具权限。
# ⛔ NO_PROXY 必须带**精确**的 `127.0.0.1`（`127.*` 这种通配对客户端不生效）。
#    实测 2026-10-24：Claude Code 会把自己的 base_url 请求交给 `HTTP_PROXY`
#    （Clash 127.0.0.1:7890），Clash 对 loopback 目标回 **502 空 body** ——
#    客户端看到的就是 `502 status code (no body)`，而网关日志里一条请求都没有。
#    把 shell 里已有的条目原样带上，只补 loopback，别把人家的 bypass 弄丢。
merged_no_proxy() {
  local out="127.0.0.1,localhost,::1" p
  local IFS=','
  for p in ${NO_PROXY:-}; do
    p="${p//[[:space:]]/}"
    [ -n "$p" ] || continue
    case ",$out," in *",$p,"*) ;; *) out="$out,$p" ;; esac
  done
  printf '%s' "$out"
}
CC_NO_PROXY="$(merged_no_proxy)"

MODS="$(jq -nc --arg url "$GW_URL" --arg np "$CC_NO_PROXY" '{
  "ANTHROPIC_BASE_URL": $url,
  "ANTHROPIC_DEFAULT_HAIKU_MODEL": "agentos-subordinate",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME": "agentos-subordinate（单点实现/单测）",
  "ANTHROPIC_DEFAULT_SONNET_MODEL": "agentos-superior",
  "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": "agentos-superior（架构/审验）",
  "ANTHROPIC_DEFAULT_OPUS_MODEL": "agentos-superior",
  "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": "agentos-superior（架构/审验）",
  "ANTHROPIC_DEFAULT_FABLE_MODEL": "agentos-superior",
  "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME": "agentos-superior（架构/审验）",
  "CLAUDE_CODE_SUBAGENT_MODEL": "agentos-subordinate",
  "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
  "NO_PROXY": $np,
  "no_proxy": $np
}')"
# 键表**从 MODS 现推**，⛔ 不另抄一份（两处各写一份，早晚会漂）
KEYS_JSON="$(jq -c 'keys' <<<"$MODS")"

# 旧 `gemini` 档已退役：不再生成 gemini-cc / Gemini 3.8 Flash 角色映射。
# Hydrogen 不在 CC 的四角色里，统一走 `gw.sh sub --model hydrogen4`。

# --------------------------------------------------------------------------- 小工具

unit_state() { local s; s="$(systemctl --user is-active "$1" 2>/dev/null)"; printf '%s' "${s:-unknown}"; }
# ⛔ 本机所有探活都必须 `--noproxy '*'`：环境里设了 http_proxy=127.0.0.1:7890，
#    而 Clash 收到指向它自己 loopback 的请求会回 502（实测 2026-10-24：真实推理在
#    代理侧 200、这条 curl 却读成 502 —— 一个**假阴性**，会把人赶去查上游）。
health_ok()  { curl --noproxy '*' -sf --max-time 3 -o /dev/null "$HEALTH_URL"; }
say()        { printf '%s\n' "$*"; }
warn()       { printf '%s\n' "$*" >&2; }

wait_healthy() {   # $1 = 秒
  local deadline=$(( SECONDS + $1 ))
  while [ "$SECONDS" -lt "$deadline" ]; do
    health_ok && return 0
    sleep 0.5
  done
  return 1
}

env_raw() { jq -c --arg k "$1" '.env[$k]' "$SETTINGS"; }   # 输出 JSON：值或 null

apply_env() {   # $1 = 要设的 {k:v}（可为 {}）；$2 = 要删的 [k,...]（可为 []）
  local set="$1" del="$2" tmp
  tmp="$(mktemp "$SETTINGS.XXXXXX")" || return 1
  if ! jq --argjson set "$set" --argjson del "$del" \
        '.env = ((reduce $del[] as $k ((.env // {}); del(.[$k]))) + $set)' \
        "$SETTINGS" > "$tmp"; then
    rm -f "$tmp"; return 1
  fi
  chmod --reference="$SETTINGS" "$tmp" 2>/dev/null || true
  mv "$tmp" "$SETTINGS"          # 同目录 ⇒ 原子替换
}

legacy_keys() {   # 账本里仍按 provider id 记的键（`<模板>__<账号>`）
  [ -f "$REPO/.orchestra/ledger.db" ] || return 0
  GW_LEDGER="$REPO/.orchestra/ledger.db" python3 - <<'PY'
import os, sqlite3
try:
    c = sqlite3.connect(f"file:{os.environ['GW_LEDGER']}?mode=ro", uri=True)
    rows = c.execute(
        "SELECT DISTINCT provider FROM charges WHERE instr(provider,'__')>0 "
        "UNION SELECT DISTINCT provider FROM reservations WHERE instr(provider,'__')>0"
    ).fetchall()
    c.close()
except Exception:
    raise SystemExit(0)
for name in sorted(r[0] for r in rows):
    print(name)
PY
}

migrate_hint() { say "   迁移（合并、不可逆；命令自己会先备份再合并、逐主体核对）："; say "      $0 migrate"; }

usage() {
  sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'
}

# --------------------------------------------------------------------------- 子命令

cmd_on() {
  local mods="${1:-$MODS}"    # 默认保留 Super/Sub 分工；`gemini` 档显式统一到 Gemini
  say "① 起服务"
  local u before
  for u in "${UNITS[@]}"; do
    before="$(unit_state "$u")"
    systemctl --user start "$u" 2>/dev/null
    say "   $(printf '%-12s' "$u") $before → $(unit_state "$u")"
  done

  say "② 等 $HEALTH_URL（最多 ${HEALTH_TIMEOUT_S}s）"
  if ! wait_healthy "$HEALTH_TIMEOUT_S"; then
    warn "⛔ 网关没起来（$HEALTH_URL 不通）——**没有改 settings.json**。"
    warn "   看日志：$0 log    （先通服务再切 CC 是硬顺序：切到连不上的端点 = CC 直接不能用）"
    return 3
  fi
  say "   ✅ /healthz 200"

  if jq -e --argjson mods "$mods" \
       '. as $r | all($mods | to_entries[]; $r.env[.key] == .value)' "$SETTINGS" >/dev/null; then
    say "③ Claude Code 已经指着网关（$(jq -r '."ANTHROPIC_DEFAULT_SONNET_MODEL"' <<<"$mods")）—— 没动 settings.json"
    return 0
  fi

  mkdir -p "$BACKUP_DIR"
  local backup="$BACKUP_DIR/settings.json.$(date +%s)"
  cp -p "$SETTINGS" "$backup"

  # ⭐ 档位切换（on ↔ gemini）不得把上一次**自己写的**值当成"原值"：只要
  #    ANTHROPIC_BASE_URL 仍是网关地址且上一次是 gw.sh 写的，就沿用旧 prev，
  #    否则连切两档之后 `off` 只会退回上一档，永远退不回用户原来的配置。
  local prev
  if [ -f "$STATE" ] && [ "$(jq -r '.env.ANTHROPIC_BASE_URL // ""' "$SETTINGS")" = "$GW_URL" ]; then
    # 旧记录可能没有后来新增的受管键；只为缺失键补采当前原值。
    prev="$(jq -c --argjson ks "$KEYS_JSON" --slurpfile current "$SETTINGS" '
      (.prev // {}) | reduce $ks[] as $k (.;
        if has($k) then . else .[$k] = $current[0].env[$k] end)' "$STATE")"
  else
    prev="$(jq -c --argjson ks "$KEYS_JSON" \
        '. as $r | reduce $ks[] as $k ({}; .[$k] = $r.env[$k])' "$SETTINGS")"
  fi

  apply_env "$mods" '[]' || { warn "⛔ 写 settings.json 失败（原文件未动，备份在 $backup）"; return 4; }
  jq -nc --argjson w "$mods" --argjson p "$prev" --arg b "$backup" \
     '{at: now, written: $w, prev: $p, backup: $b}' > "$STATE"

  say "③ 已写 $SETTINGS"
  jq -rn --argjson mods "$mods" --argjson prev "$prev" '
      $mods | to_entries[] | select($prev[.key] != .value)
      | "   \(.key): \($prev[.key] // "(无)") → \(.value)"'
  say "   备份 $backup"
  say "   ✅ 已实时写入；运行中的会话用 /model 重选角色即可立即生效，无需重启。"
  local legacy; legacy="$(legacy_keys)"
  if [ -n "$legacy" ]; then
    say "   ⚠️ 账本还有 $(printf '%s\n' "$legacy" | wc -l) 个**旧键**（旧账未迁）⇒ 每个账号少报用量：跑 $0 migrate"
  fi
  return 0
}

cmd_off() {
  if [ ! -f "$STATE" ]; then
    say "没有 \`$0 on\` 的记录 —— 什么都没改，也就没什么可还原的。"
    return 0
  fi
  local set='{}' del='[]' line k w cur pv total=0 skipped=0
  while IFS= read -r line; do
    k="$(jq -r '.key' <<<"$line")"
    w="$(jq -c '.value' <<<"$line")"
    total=$((total + 1))
    cur="$(env_raw "$k")"
    if [ "$cur" != "$w" ]; then
      # 别人（例如 `scheme use`）在我们之后改过这一键 ⇒ 让位，不覆盖别人的改动
      say "   ⚠️ $k = $cur（已不是 $0 on 写的那个，跳过）"
      skipped=$((skipped + 1)); continue
    fi
    pv="$(jq -c --arg k "$k" '.prev[$k]' "$STATE")"
    if [ "$pv" = "null" ]; then
      del="$(jq -c --arg k "$k" '. + [$k]' <<<"$del")"        # 原本不存在 ⇒ 删掉
    else
      set="$(jq -c --arg k "$k" --argjson v "$pv" '. + {($k): $v}' <<<"$set")"
    fi
  done < <(jq -c '.written | to_entries[]' "$STATE")

  apply_env "$set" "$del" || { warn "⛔ 写 settings.json 失败"; return 4; }
  say "已还原 $((total - skipped))/$total 个键 → $SETTINGS"
  if [ "$skipped" -gt 0 ]; then
    say "（\`$0 on\` 的记录保留，修好后可重跑）"
  else
    rm -f "$STATE"
    say "⛔ 服务**没动**（要停服务：systemctl --user stop orchestra）"
  fi
  say "   ✅ 已实时还原；运行中的会话用 /model 重选角色即可立即生效，无需重启。"
  return 0
}

cmd_restart() {
  local u
  local -a targets=("${UNITS[@]}")
  # 代码晋升只需重启网关，不能连带重启 CPA、丢失其观测或中断登录。
  if [ "${1:-}" = "--gateway-only" ]; then targets=(orchestra); fi
  for u in "${targets[@]}"; do systemctl --user restart "$u" 2>/dev/null; done
  if wait_healthy "$HEALTH_TIMEOUT_S"; then
    say "重启完成；/healthz 200 ✅"
    return 0
  fi
  warn "重启完成；/healthz 不通 ⛔（$0 log 看原因）"
  warn "   ⚠️ 此刻**不要**用 \`$0 off\` 去还原：那是把 CC 指回去，不是修好网关。"
  return 3
}

cmd_ds() {
  local scheme_dir="$HOME/.claude" schemes="$HOME/.claude/schemes.json"
  [ -f "$schemes" ] || { warn "⛔ 找不到应急方案库：$schemes"; return 2; }
  if ! jq -e '
      .schemes.cc
      | (.api_key | type == "string" and length > 0)
        and (.base_url == "https://api.deepseek.com/anthropic")
        and (.mapping | all(.[]; . == "deepseek-flash"))
    ' "$schemes" >/dev/null; then
    warn "⛔ cc 方案不符合 DeepSeek 官方直连配置；未修改 settings.json。"
    return 2
  fi
  PYTHONPATH="$scheme_dir${PYTHONPATH:+:$PYTHONPATH}" python3 -m scheme use cc || return $?
  # 方案只写四个角色；fresh Sub 的模型必须跟着同一个端点走，
  # 否则它仍拿 `agentos-subordinate` 打 DeepSeek 官方端点 ⇒ 400 unsupported model。
  local sub_model tmp
  sub_model="$(jq -r '
      .schemes.cc.mapping | [.[]] | unique
      | if length == 1 then .[0] else empty end' "$schemes")"
  if [ -z "$sub_model" ]; then
    warn "⛔ cc 方案四角色映射不一致，无法确定 Sub 模型；四角色已写入，请检查 settings.json。"
    return 2
  fi
  tmp="$(mktemp "$SETTINGS.XXXXXX")" || return 4
  if ! jq --arg m "$sub_model" \
        '.env = ((.env // {}) + {CLAUDE_CODE_SUBAGENT_MODEL: $m})' "$SETTINGS" > "$tmp"; then
    rm -f "$tmp"; warn "⛔ 写入 fresh Sub 模型失败；原 settings.json 未动"; return 4
  fi
  chmod --reference="$SETTINGS" "$tmp" 2>/dev/null || true
  mv "$tmp" "$SETTINGS"
  if [ "$(jq -r '.env.CLAUDE_CODE_SUBAGENT_MODEL // ""' "$SETTINGS")" != "$sub_model" ]; then
    warn "⛔ fresh Sub 模型写入后校验失败"; return 4
  fi
  say "已切到 DeepSeek 官方直连（https://api.deepseek.com/anthropic），四个模型角色与 fresh Sub 已统一为 $sub_model。"
  say "恢复网关聚合：$0 on；运行中的会话用 /model 即时重选，无需重启。"
}

cmd_gemini() {
  warn "⛔ 旧 Gemini 3.8 Flash HTTP profile 已退役；Hydrogen 请用 ./gw.sh sub --model hydrogen4（SeatMux/agy）。"
  return 2
}

cmd_google_login() {
  if [ "$CPA_V8_MODE" = 1 ]; then
    # 新模式不能再去重启旧 Node 代理（会串用旧 OAuth / 旧凭据）。
    warn "⛔ 已部署新 CPA runtime (cpa-v8)：本命令不再重启旧 Node 代理，也不在此做登录。"
    say "下一步：在受管 CPA runtime 的 CPA OAuth 入口完成授权（本轮工具未实现登录），"
    say "       然后重新 materialize + 受管 serve，再执行：$0 google-status"
    say "⛔ 不要 systemctl --user restart antigravity-claude-proxy（会串用旧 OAuth）。"
    return 2
  fi
  local svc=antigravity-claude-proxy.service
  local env_file="$REPO/../secret/antigravity/proxy.env"
  local accounts="$HOME/.config/antigravity-proxy/accounts.json"
  local cli="${ANTIGRAVITY_PROXY_CLI:-$(command -v antigravity-claude-proxy || printf '%s' "$HOME/.npm-global/bin/antigravity-claude-proxy")}"
  [ -x "$cli" ] || { warn "⛔ 找不到 Antigravity 代理命令：$cli"; return 2; }
  [ ! -e "$accounts" ] || {
    warn "⛔ 已有 OAuth 账号文件：$accounts；为避免覆盖，只在首次授权时使用此命令。"
    return 2
  }

  say "停止本地代理，执行一次 Google OAuth 登录（浏览器中由你确认账号授权）"
  systemctl --user stop "$svc" || { warn "⛔ 无法停止 $svc"; return 3; }
  local rc=0
  (
    umask 077
    set -a
    . "$env_file"
    set +a
    "$cli" accounts add
  ) || rc=$?
  if ! systemctl --user start "$svc"; then
    warn "⛔ OAuth 流程结束，但代理服务未能启动；查看：systemctl --user status $svc"
    return 4
  fi
  if [ "$rc" -ne 0 ]; then
    warn "Google OAuth 未完成（退出码 $rc）；代理已重新启动。"
    return "$rc"
  fi
  if ! jq -e '.accounts | length > 0' "$accounts" >/dev/null 2>&1; then
    warn "OAuth 命令未报错但没有保存账号（常见原因：登录超时或未完成授权）；代理已重新启动。"
    return 4
  fi
  say "Google 账号已写入旧本地凭据库；该路径不再用于 Gemini 路由。"
  say "Hydrogen 已改走统一 Sub：./gw.sh sub --model hydrogen4（SeatMux/agy）；本命令不改生产路由。"
}

cmd_google_status() {
  warn "⛔ Gemini 路由已从 CPA 退役；CPA 不再提供 Gemini 模型。"
  say "Hydrogen 状态（只读）：./gw.sh sub --status；真实任务：./gw.sh sub --model hydrogen4"
  return 2
}

cmd_status() {
  local u
  say "服务"
  for u in "${UNITS[@]}"; do say "   $(printf '%-12s' "$u") $(unit_state "$u")"; done
  if health_ok; then say "   $(printf '%-12s' /healthz) 200 ✅  ($GW_URL)"
  else               say "   $(printf '%-12s' /healthz) 不通 ⛔  ($GW_URL)"; fi

  say "Claude Code 现在指着"
  local base; base="$(jq -r '.env.ANTHROPIC_BASE_URL // "(无)"' "$SETTINGS")"
  local on_gw=0; [ "$base" = "$GW_URL" ] && on_gw=1
  if [ "$on_gw" = 1 ]; then say "   ANTHROPIC_BASE_URL = $base   ← 网关"
  else                     say "   ANTHROPIC_BASE_URL = $base   ← 不是网关"; fi
  local role
  for role in HAIKU SONNET OPUS FABLE; do
    say "   $(printf '%-7s' "$role") = $(jq -r --arg k "ANTHROPIC_DEFAULT_${role}_MODEL" '.env[$k] // "(无)"' "$SETTINGS")"
  done
  if [ "$on_gw" = 1 ] && ! health_ok; then
    say "⛔ **指着网关但网关不通** —— CC 会直接不能用。先 \`$0 restart\` 或 \`$0 off\`。"
  fi

  local legacy; legacy="$(legacy_keys)"
  if [ -n "$legacy" ]; then
    say "⚠️ 账本还有 $(printf '%s\n' "$legacy" | wc -l) 个**旧键**（按 provider id 记的），旧账未迁 ⇒ 每个账号少报用量："
    printf '%s\n' "$legacy" | head -6 | sed 's/^/      /'
    local n; n="$(printf '%s\n' "$legacy" | wc -l)"
    [ "$n" -gt 6 ] && say "      …另有 $((n - 6)) 个"
    migrate_hint
  fi
  return 0
}

cmd_migrate() {
  local dry="${1:-}"
  [ -x "$VENV_PY" ] || { warn "⛔ 找不到 $VENV_PY"; return 2; }
  [ -f "$CONFIG" ]  || { warn "⛔ 找不到 $CONFIG"; return 2; }

  # ⭐ 守卫（承重）：跑这条命令时，**CC 很可能正指着网关** —— 停网关 = 掐掉它自己的
  #    API 通路（实测栽过一次：为迁账本 stop 服务，会话当场没上游）。所以先把它落回
  #    直连，迁完再切回来。`off`/`on` 各自都已实测可往返。
  local cc_on_gw=0
  [ "$(jq -r '.env.ANTHROPIC_BASE_URL // ""' "$SETTINGS")" = "$GW_URL" ] && cc_on_gw=1

  if [ "$dry" = "--dry-run" ]; then
    say "--dry-run：只打印映射，不碰账本、不动服务"
    if [ "$cc_on_gw" = 1 ]; then
      say "(CC 现在指着网关 ⇒ 真跑时会先 \`$0 off\` 落回直连，迁完再切回来)"
    fi
    ( cd "$REPO" && "$VENV_PY" -m orchestra.cli migrate-ledger --config "${CONFIG#$REPO/}" --dry-run )
    return $?
  fi

  if [ "$cc_on_gw" = 1 ]; then
    say "⚠️ Claude Code 现在指着网关 —— 停网关会掐掉它自己的 API 通路。"
    say "   先落回直连，迁完再切回来。"
    cmd_off || { warn "⛔ off 没成功，放弃迁移（账本一个字都没动）"; return 4; }
  fi

  # 编排三步。第 3 步放 finally 语义：⛔ **迁移失败也必须把服务起回来** ——
  # 留一个停着的网关比留一本没迁的账更坏（前者「CC/claudex 全断」，后者只是
  # 「每个账号少报用量、上游 402 兜底」）。
  # ⛔ 顺序不能反：服务在跑时迁移，中间写进来的行会落在旧键上，迁完留下一本两半的账。
  local was_active=0
  [ "$(unit_state orchestra)" = active ] && was_active=1
  say "① 停 orchestra（迁移必须是账本唯一的写者）"
  systemctl --user stop orchestra 2>/dev/null

  say "② 迁移"
  local rc=1
  ( cd "$REPO" && "$VENV_PY" -m orchestra.cli migrate-ledger --config "${CONFIG#$REPO/}" ); rc=$?

  if [ "$was_active" = 1 ]; then
    say "③ 起 orchestra"
    systemctl --user start orchestra 2>/dev/null
    if wait_healthy "$HEALTH_TIMEOUT_S"; then say "   /healthz 200 ✅"
    else warn "   /healthz 不通 ⛔（$0 log）"; fi
  fi

  if [ "$rc" -ne 0 ]; then
    warn "⛔ 迁移没成功 —— 备份路径在上面输出里；别继续用这个账本，先看它。"
    [ "$cc_on_gw" = 1 ] && warn "   （CC 仍停在直连：网关这边没确认好之前，别急着切回来）"
    return "$rc"
  fi

  if [ "$cc_on_gw" = 1 ]; then
    say "④ 把 Claude Code 切回网关"
    cmd_on || warn "   ⚠️ 切回失败：手动跑 \`$0\`"
  fi
  return 0
}

cmd_log() {
  local follow="${1:-}"
  if [ "$follow" = "-f" ]; then exec journalctl --user -u orchestra -n 50 --no-pager -f
  else journalctl --user -u orchestra -n "${follow:-50}" --no-pager; fi
}

cmd_switch() {
  local target="${1:-status}"
  shift || true
  "$VENV_PY" -m orchestra.switcher "$target" "$@"
}

# --------------------------------------------------------------------------- main

cmd="${1:-on}"; shift || true
case "$cmd" in
  sub)            PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}" "$VENV_PY" -m orchestra.cli sub --config "$CONFIG" "$@" ;;
  on)             cmd_on "$@" ;;
  off)            cmd_off "$@" ;;
  status)         cmd_status "$@" ;;
  restart)        cmd_restart "$@" ;;
  switch)         cmd_switch "$@" ;;
  switch-new|new) cmd_switch new "$@" ;;
  switch-old|old) cmd_switch old "$@" ;;
  ds)             cmd_ds "$@" ;;
  gemini|gemmi)   cmd_gemini "$@" ;;
  google-login)   cmd_google_login "$@" ;;
  google-status) cmd_google_status "$@" ;;
  migrate)        cmd_migrate "$@" ;;
  log)            cmd_log "$@" ;;
  -h|--help|help) usage ;;
  *) warn "未知子命令：$cmd"; usage; exit 2 ;;
esac
