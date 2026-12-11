#!/usr/bin/env bash
# Manage a separate patched copy; the installed proxy package remains untouched.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source_dir="$HOME/.npm-global/lib/node_modules/antigravity-claude-proxy"
unit_dir="$HOME/.config/systemd/user/antigravity-claude-proxy.service.d"
override="$unit_dir/90-gateway-affinity.conf"
service=antigravity-claude-proxy.service
case "${1:-status}" in
  enable)
    if [[ -e "$override" ]]; then printf '已有粘滞覆盖配置；请先检查或执行 status。\n' >&2; exit 2; fi
    install -d -m 700 "$HOME/.local/share/gateway-affinity"
    root="$(mktemp -d "$HOME/.local/share/gateway-affinity/proxy.XXXXXXXX")"
    node "$repo/scripts/build_affinity_proxy.mjs" "$source_dir" "$root/proxy"
    install -d -m 700 "$unit_dir"
    tmp="$(mktemp "$unit_dir/.gateway-affinity.XXXXXXXX")"
    printf '[Service]\nWorkingDirectory=%s\nExecStart=\nExecStart=/usr/bin/node %s/src/index.js\n' "$root/proxy" "$root/proxy" > "$tmp"
    mv -n "$tmp" "$override"
    if [[ -e "$tmp" ]]; then rm "$tmp"; printf '覆盖文件已被其他进程创建，未安装。\n' >&2; exit 2; fi
    systemctl --user daemon-reload
    if ! systemctl --user restart "$service" || ! systemctl --user is-active --quiet "$service"; then
      printf '代理启动失败；恢复原服务。\n' >&2
      rm "$override"
      systemctl --user daemon-reload
      systemctl --user restart "$service" || true
      exit 1
    fi
    printf '账号粘滞代理已启用：%s\n' "$root/proxy"
    ;;
  update)
    if [[ ! -f "$override" ]]; then printf '账号粘滞覆盖配置未启用；先执行 enable。\n' >&2; exit 2; fi
    current="$(sed -n 's|^ExecStart=.*node \(.*\)/src/index.js$|\1|p' "$override" | head -1)"
    if [[ -z "$current" || ! -d "$current" ]]; then
      printf '无法从覆盖配置解析当前代理目录，拒绝覆盖。\n' >&2; exit 2
    fi
    root="$(mktemp -d "$HOME/.local/share/gateway-affinity/proxy.XXXXXXXX")"
    node "$repo/scripts/build_affinity_proxy.mjs" "$source_dir" "$root/proxy"
    install -d -m 700 "$unit_dir"
    cp -p "$override" "$override.bak-$(date +%Y%m%d-%H%M%S)"
    tmp="$(mktemp "$unit_dir/.gateway-affinity.XXXXXXXX")"
    printf '[Service]\nWorkingDirectory=%s\nExecStart=\nExecStart=/usr/bin/node %s/src/index.js\n' "$root/proxy" "$root/proxy" > "$tmp"
    mv -f "$tmp" "$override"
    systemctl --user daemon-reload
    if ! systemctl --user restart "$service" || ! systemctl --user is-active --quiet "$service"; then
      printf '新代理启动失败；回滚到 %s。\n' "$current" >&2
      rollback="$(mktemp "$unit_dir/.gateway-affinity.XXXXXXXX")"
      printf '[Service]\nWorkingDirectory=%s\nExecStart=\nExecStart=/usr/bin/node %s/src/index.js\n' "$current" "$current" > "$rollback"
      mv -f "$rollback" "$override"
      systemctl --user daemon-reload
      systemctl --user restart "$service" || true
      exit 1
    fi
    printf '账号粘滞代理已更新：%s\n旧版本保留在：%s\n' "$root/proxy" "$current"
    ;;
  disable)
    if [[ ! -f "$override" ]]; then printf '账号粘滞代理未启用。\n'; exit 0; fi
    if ! grep -Fq 'gateway-affinity/proxy.' "$override"; then printf '覆盖文件并非本脚本创建，拒绝移除。\n' >&2; exit 2; fi
    rm "$override"
    systemctl --user daemon-reload
    systemctl --user restart "$service"
    printf '已恢复原代理；会话绑定数据库保留。\n'
    ;;
  status)
    systemctl --user is-active "$service" || true
    if [[ -f "$override" ]]; then printf '账号粘滞覆盖配置已启用。\n'; else printf '未启用账号粘滞覆盖配置。\n'; fi
    ;;
  *) printf '用法：bash scripts/affinity-proxy.sh {enable|update|disable|status}\n' >&2; exit 2 ;;
esac
