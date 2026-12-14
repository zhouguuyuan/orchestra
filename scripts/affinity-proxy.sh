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
    if [[ -e "$override" ]]; then printf 'Affinity override already exists; inspect it or run status first.\n' >&2; exit 2; fi
    install -d -m 700 "$HOME/.local/share/gateway-affinity"
    root="$(mktemp -d "$HOME/.local/share/gateway-affinity/proxy.XXXXXXXX")"
    node "$repo/scripts/build_affinity_proxy.mjs" "$source_dir" "$root/proxy"
    install -d -m 700 "$unit_dir"
    tmp="$(mktemp "$unit_dir/.gateway-affinity.XXXXXXXX")"
    printf '[Service]\nWorkingDirectory=%s\nExecStart=\nExecStart=/usr/bin/node %s/src/index.js\n' "$root/proxy" "$root/proxy" > "$tmp"
    mv -n "$tmp" "$override"
    if [[ -e "$tmp" ]]; then rm "$tmp"; printf 'Another process created the override; installation skipped.\n' >&2; exit 2; fi
    systemctl --user daemon-reload
    if ! systemctl --user restart "$service" || ! systemctl --user is-active --quiet "$service"; then
      printf 'Proxy startup failed; restoring the original service.\n' >&2
      rm "$override"
      systemctl --user daemon-reload
      systemctl --user restart "$service" || true
      exit 1
    fi
    printf 'Account-affinity proxy enabled: %s\n' "$root/proxy"
    ;;
  update)
    if [[ ! -f "$override" ]]; then printf 'Account-affinity override is disabled; run enable first.\n' >&2; exit 2; fi
    current="$(sed -n 's|^ExecStart=.*node \(.*\)/src/index.js$|\1|p' "$override" | head -1)"
    if [[ -z "$current" || ! -d "$current" ]]; then
      printf 'Cannot resolve the current proxy directory from the override; overwrite refused.\n' >&2; exit 2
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
      printf 'New proxy startup failed; rolling back to %s。\n' "$current" >&2
      rollback="$(mktemp "$unit_dir/.gateway-affinity.XXXXXXXX")"
      printf '[Service]\nWorkingDirectory=%s\nExecStart=\nExecStart=/usr/bin/node %s/src/index.js\n' "$current" "$current" > "$rollback"
      mv -f "$rollback" "$override"
      systemctl --user daemon-reload
      systemctl --user restart "$service" || true
      exit 1
    fi
    printf 'Account-affinity proxy updated: %s\nPrevious version retained at: %s\n' "$root/proxy" "$current"
    ;;
  disable)
    if [[ ! -f "$override" ]]; then printf 'Account-affinity proxy is disabled.\n'; exit 0; fi
    if ! grep -Fq 'gateway-affinity/proxy.' "$override"; then printf 'This script does not own the override; removal refused.\n' >&2; exit 2; fi
    rm "$override"
    systemctl --user daemon-reload
    systemctl --user restart "$service"
    printf 'Original proxy restored; session-binding database retained.\n'
    ;;
  status)
    systemctl --user is-active "$service" || true
    if [[ -f "$override" ]]; then printf 'Account-affinity override is enabled.\n'; else printf 'Account-affinity override is disabled.\n'; fi
    ;;
  *) printf 'Usage: bash scripts/affinity-proxy.sh {enable|update|disable|status}\n' >&2; exit 2 ;;
esac
