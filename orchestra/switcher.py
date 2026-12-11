"""显式网关切换与客户端模型偏好映射；不会在导入时操作运行实例。

new / old 改动部署实例，必须由获授权的调用方显式执行；status 读取状态。
预检复用目标实例的配置检查，账本通过 SQLite 一致性备份同步，失败不继续切换。
探活失败只尝试写回本次保存的服务单元并请求重启，不证明恢复健康、零 502 或
完整事务回退。模型标签是资源偏好，不授予或收回原生工具权限。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Dict, Optional, Tuple

# 网关作为独立组件随平台部署；开发仓不直接承担生产配置或账本。
_DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", "~/.local/share")).expanduser()
NEW_GATEWAY_DIR = str(Path(os.environ.get(
    "PRAXISMESH_GATEWAY_HOME", str(_DATA_HOME / "praxismesh" / "gateway"),
)).expanduser().absolute())
OLD_GATEWAY_DIR = os.path.expanduser(os.environ.get(
    "GW_LEGACY_HOME", "~/.local/share/orchestra-legacy"))

HOME = os.path.expanduser("~")
SYSTEMD_USER_DIR = os.path.join(HOME, ".config/systemd/user")
SERVICE_FILE = os.path.join(SYSTEMD_USER_DIR, "orchestra.service")
SERVICE_BACKUP = os.path.join(SYSTEMD_USER_DIR, "orchestra.service.bak-switch")

CLAUDE_DIR = os.path.join(HOME, ".claude")
SETTINGS_FILE = os.path.join(CLAUDE_DIR, "settings.json")
BACKUP_DIR = os.path.join(CLAUDE_DIR, "backups")
ACTIVE_GATEWAY_STATE = os.path.join(CLAUDE_DIR, ".gw-active-gateway.json")

GATEWAY_URL = "http://127.0.0.1:8000"
HEALTH_URL = f"{GATEWAY_URL}/healthz"


def _say(msg: str) -> None:
    print(msg)


def _warn(msg: str) -> None:
    print(msg, file=sys.stderr)


def get_active_gateway_mode() -> Tuple[str, str]:
    """读取当前生效的网关模式与工作目录。返回 ('new'|'old'|'unknown', working_dir)。"""
    if not os.path.exists(SERVICE_FILE):
        return "unknown", ""

    try:
        with open(SERVICE_FILE, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return "unknown", ""

    working_dir = ""
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("WorkingDirectory="):
            working_dir = line.split("=", 1)[1].strip()
            working_dir = working_dir.replace("%h", HOME)
            break

    # 判据必须是**路径相等**：`crypto-quant` 只是开发源仓，不在生产模式下也算
    # 「指向源码」，不能被误读成正在跑生产。
    real_dir = os.path.realpath(working_dir) if working_dir else ""
    if real_dir == os.path.realpath(NEW_GATEWAY_DIR):
        return "new", working_dir
    if real_dir == os.path.realpath(OLD_GATEWAY_DIR):
        return "old", working_dir
    if "crypto-quant" in working_dir and "AgentOS" in working_dir:
        return "source", working_dir
    return "unknown", working_dir


def health_check(timeout_s: float = 40.0) -> bool:
    """带无代理直连探活，确保不被本地代理污染。"""
    handler = urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handler)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            req = urllib.request.Request(HEALTH_URL, headers={"User-Agent": "GatewaySwitcher"})
            with opener.open(req, timeout=3.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def preflight_check(gateway_dir: str) -> Tuple[bool, str]:
    """预检目标网关目录合法性与配置可用性。"""
    if not os.path.isdir(gateway_dir):
        return False, f"网关目录不存在: {gateway_dir}"

    venv_py = os.path.join(gateway_dir, ".venv/bin/python")
    if not os.path.isfile(venv_py) or not os.access(venv_py, os.X_OK):
        return False, f"Python 虚拟环境不存在或不可执行: {venv_py}"

    cfg_file = os.path.join(gateway_dir, "config/providers.live.yaml")
    if not os.path.isfile(cfg_file):
        return False, f"生产配置文件不存在: {cfg_file}"

    # 运行配置自检
    res = subprocess.run(
        [venv_py, "-m", "orchestra.cli", "check", "--config", "config/providers.live.yaml"],
        cwd=gateway_dir,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False, f"配置语法检查失败 (rc={res.returncode}):\n{res.stderr or res.stdout}"

    return True, "预检通过"


def sync_ledger(src_dir: str, dst_dir: str) -> bool:
    """以 SQLite 一致性快照同步；失败抛出，未同步返回 False。"""
    src_db = os.path.join(src_dir, ".orchestra/ledger.db")
    dst_ledger_dir = os.path.join(dst_dir, ".orchestra")
    dst_db = os.path.join(dst_ledger_dir, "ledger.db")

    if not os.path.isfile(src_db):
        return False
    if os.path.exists(dst_db) and os.path.samefile(src_db, dst_db):
        return False

    deadline = time.monotonic() + 30.0

    def progress(status: int, remaining: int, total: int) -> None:
        # backup 的 BUSY 重试不受 connect(timeout) 限制，必须有本次操作的时限。
        if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
            raise TimeoutError("账本备份等待超过 30 秒，停止切换")

    source_uri = Path(src_db).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True)) as source:
        os.makedirs(dst_ledger_dir, mode=0o700, exist_ok=True)
        if os.path.isfile(dst_db):
            backup_db = Path(f"{dst_db}.bak-{time.time_ns()}")
            backup_db.touch(mode=0o600, exist_ok=False)
            try:
                target_uri = Path(dst_db).resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(target_uri, uri=True)) as previous:
                    with closing(sqlite3.connect(backup_db)) as backup:
                        previous.backup(backup, pages=256, progress=progress, sleep=0.05)
            except (OSError, sqlite3.Error):
                backup_db.unlink()
                raise
            _say(f"   目标账本备份: {backup_db}")

        # 不复制 WAL/SHM，不强制来源 checkpoint；SQLite 自行维护目标事务及日志。
        with closing(sqlite3.connect(dst_db)) as target:
            source.backup(target, pages=256, progress=progress, sleep=0.05)
    return True


def generate_service_unit(gateway_dir: str) -> str:
    """生成标准 systemd 服务单元文本。"""
    doc_rel = "AgentOS/orchestra" if "AgentOS" in gateway_dir else "orchestra"
    doc_path = f"%h/PycharmProjects/{'crypto-quant/' if 'AgentOS' in gateway_dir else 'toolbox/'}{doc_rel}/README.md"
    unit_content = f"""[Unit]
Description=orchestra —— 本地多上游聚合网关（127.0.0.1:8000/v1）
Documentation=file:{doc_path}
Requires=orchestra.socket
After=network-online.target orchestra.socket
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={gateway_dir}
ExecStart={gateway_dir}/.venv/bin/python -m orchestra.cli serve --config config/providers.live.yaml --fd 3
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=3
KillSignal=SIGINT
TimeoutStopSec=120

[Install]
WantedBy=default.target
"""
    return unit_content


def update_claude_settings(mode: str) -> bool:
    """更新 ~/.claude/settings.json 中的角色绑定。"""
    if not os.path.exists(SETTINGS_FILE):
        _warn(f"⚠️ settings 文件不存在: {SETTINGS_FILE}")
        return False

    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as exc:
        _warn(f"❌ 读取 settings.json 失败: {exc}")
        return False

    env_cfg = cfg.setdefault("env", {})
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = int(time.time())
    backup_path = os.path.join(BACKUP_DIR, f"settings.json.switch.{ts}")
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)

    no_proxy_str = "127.0.0.1,localhost,::1"

    if mode == "new":
        # 新网关的模型资源偏好映射；不改变任一角色的原生工具权限。
        mods = {
            "ANTHROPIC_BASE_URL": GATEWAY_URL,
            "ANTHROPIC_MODEL": "sonnet",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "agentos-superior",
            "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": "agentos-superior (AgentOS 2.0 顶层架构/Leader/审验)",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "agentos-superior",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": "agentos-superior (AgentOS 2.0 顶层架构/Leader/审验)",
            "ANTHROPIC_DEFAULT_FABLE_MODEL": "agentos-superior",
            "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME": "agentos-superior (AgentOS 2.0 顶层架构/Leader/审验)",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "agentos-subordinate",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME": "agentos-subordinate (AgentOS 2.0 单点实现/单测/自愈)",
            "CLAUDE_CODE_SUBAGENT_MODEL": "agentos-subordinate",
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
            "NO_PROXY": no_proxy_str,
            "no_proxy": no_proxy_str,
        }
    else:
        # 老网关：标准 smart-cc 聚合
        mods = {
            "ANTHROPIC_BASE_URL": GATEWAY_URL,
            "ANTHROPIC_MODEL": "sonnet",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "smart-cc",
            "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": "smart-cc（聚合）",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "smart-cc",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": "smart-cc（聚合）",
            "ANTHROPIC_DEFAULT_FABLE_MODEL": "smart-cc",
            "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME": "smart-cc（聚合）",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "smart-cc",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME": "smart-cc（聚合，兜底才用 DS flash）",
            "CLAUDE_CODE_SUBAGENT_MODEL": "smart-cc",
            "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1",
            "NO_PROXY": no_proxy_str,
            "no_proxy": no_proxy_str,
        }

    for k, v in mods.items():
        env_cfg[k] = v
    cfg["model"] = "sonnet"

    tmp_path = f"{SETTINGS_FILE}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, SETTINGS_FILE)
    return True


def switch_gateway(target_mode: str) -> int:
    """显式切换到 new／old；保留预检、账本同步及本次服务单元的回退尝试。"""
    target_mode = target_mode.lower()
    if target_mode not in ("new", "old"):
        _warn(f"未知目标网关模式: {target_mode} (必须是 'new' 或 'old')")
        return 2

    target_dir = NEW_GATEWAY_DIR if target_mode == "new" else OLD_GATEWAY_DIR
    current_mode, current_dir = get_active_gateway_mode()

    _say(f"\n=======================================================")
    _say(f"🔄 正在执行网关切换: [{current_mode.upper()}] ➔ [{target_mode.upper()}]")
    _say(f"   目标路径: {target_dir}")
    _say(f"=======================================================")

    # 1. 预检
    _say("\n[1/5] 执行目标网关预检...")
    ok, reason = preflight_check(target_dir)
    if not ok:
        _warn(f"⛔ 预检失败: {reason}")
        return 1
    _say(f"   ✅ 目标配置与环境预检通过 ({reason})")

    # 已在目标网关且服务健康时，只更新客户端绑定，不打断活跃会话的上游。
    if current_mode == target_mode and health_check(timeout_s=3.0):
        if not update_claude_settings(target_mode):
            _warn("❌ Claude Code 配置未写入；修复 settings.json 后重跑 switch。")
            return 4
        _say("✅ 目标网关已健康运行，已更新模型绑定；未重启服务。")
        _say("运行中的会话用 /model 重选角色即可热切换，无需重启。")
        return 0

    # 2. 账本同步
    # ⛔ 用户级宿主是**常驻生产**账本：从中转回 toolbox 再转回来时，不能拿一份
    #    更旧的副本把它覆盖掉（额度封禁与已用额度会凭空倒退）。判断只看 mtime，
    #    目标更新就跳过同步并明确告知，备份仍由 sync_ledger 自己保留。
    if current_dir and os.path.isdir(current_dir) and current_dir != target_dir:
        src_db = os.path.join(current_dir, ".orchestra/ledger.db")
        dst_db = os.path.join(target_dir, ".orchestra/ledger.db")
        target_is_production = os.path.realpath(target_dir) == os.path.realpath(NEW_GATEWAY_DIR)
        target_newer = (
            os.path.isfile(dst_db) and os.path.isfile(src_db)
            and os.path.getmtime(dst_db) > os.path.getmtime(src_db)
        )
        if target_is_production and target_newer:
            _say("\n[2/5] 目标账本比来源更新 ⇒ 跳过覆盖（保护生产额度记忆）")
        else:
            _say("\n[2/5] 同步最新账本与配额状态...")
            try:
                synced = sync_ledger(current_dir, target_dir)
            except (OSError, sqlite3.Error) as exc:
                _warn(f"⛔ 账本同步失败: {type(exc).__name__}: {exc}；未继续变更服务或客户端设置")
                return 5
            if synced:
                _say("   ✅ 账本状态对齐完成")
            else:
                _say("   来源无账本或源目标为同一本账，跳过同步")
    else:
        _say("\n[2/5] 无需跨目录账本对齐 (跳过)")

    # 3. 备份与更新 systemd 单元
    _say("\n[3/5] 更新 systemd 服务单元 (保持 Socket 激活状态)...")
    has_service_backup = False
    if os.path.exists(SERVICE_FILE):
        try:
            shutil.copy2(SERVICE_FILE, SERVICE_BACKUP)
        except OSError as exc:
            _warn(f"⛔ 备份当前服务单元失败，停止切换: {exc}")
            return 6
        has_service_backup = True

    new_unit_text = generate_service_unit(target_dir)
    tmp_unit = f"{SERVICE_FILE}.tmp.{os.getpid()}"
    with open(tmp_unit, "w", encoding="utf-8") as f:
        f.write(new_unit_text)
    os.replace(tmp_unit, SERVICE_FILE)

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "restart", "orchestra"], check=True)
    _say("   ✅ systemd 单元重载并重启生效")

    # 4. 健康检查与自动回滚
    _say("\n[4/5] 验证网关健康状态 (最多等待 40 秒)...")
    if not health_check(timeout_s=40.0):
        _warn("⛔ 网关探活超时，检查本次服务单元备份并尝试回退...")
        if has_service_backup:
            shutil.copy2(SERVICE_BACKUP, SERVICE_FILE)
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "--user", "restart", "orchestra"], check=True)
            _warn("   原服务单元已写回并请求重启；恢复健康未验证")
        else:
            _warn("   本次没有服务单元备份，未自动回退；不使用旧尝试的备份")
        _warn("❌ 网关切换失败，恢复状态未验证。查看日志: journalctl --user -u orchestra -n 30")
        return 3
    _say("   ✅ 网关探活通过 (HTTP 200 OK)")

    # 5. 更新 Claude Code 配置
    _say("\n[5/5] 更新 Claude Code 模型角色分配...")
    if not update_claude_settings(target_mode):
        _warn("❌ 网关已切换，但 Claude Code 配置未写入；修复 settings.json 后重跑 switch。")
        return 4

    # 记录状态
    with open(ACTIVE_GATEWAY_STATE, "w", encoding="utf-8") as f:
        json.dump({
            "active_mode": target_mode,
            "target_dir": target_dir,
            "switched_at": time.time(),
            "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, f, indent=2, ensure_ascii=False)

    _say("   ✅ Claude Code 配置写入完成")

    _say(f"\n🎉 成功切换至 {target_mode.upper()} 网关！")
    if target_mode == "new":
        _say("📌 当前模型偏好映射（不改变工具权限）:")
        _say("   • Super (主会话): 负责理解、协调与整合，也可在原生权限内直接编码")
        _say("   • Sub: 按已配置资源池承担独立任务；实际模型与执行结果需另行核实")
        _say(f"   • 可视化 Web 看板: {GATEWAY_URL}/dashboard")
    else:
        _say("📌 当前架构: 已回退至 Toolbox 老网关 (smart-cc 聚合)")

    _say("\n提示: 配置已实时写入；运行中的会话用 /model 重选角色即可立即生效，无需重启。\n")
    return 0


def print_status() -> int:
    """输出当前网关全量运行状态与角色拓扑。"""
    mode, working_dir = get_active_gateway_mode()

    print(f"\n=======================================================")
    print(f"📊 LLM Gateway 生效状态与拓扑核查")
    print(f"=======================================================")

    mode_label = {
        "new": f"🆕 PraxisMesh 配套网关 ({NEW_GATEWAY_DIR})",
        "old": "👴 老网关 (Toolbox 聚合网关)",
        "source": "🛠 源码仓运行中（不是生产模式）",
    }.get(mode, "❓ 未知网关")
    print(f"当前活跃网关: {mode_label}")
    print(f"工作目录:     {working_dir or '(未识别)'}")

    # 检查服务状态
    res = subprocess.run(["systemctl", "--user", "is-active", "orchestra"], capture_output=True, text=True)
    svc_status = res.stdout.strip() or "unknown"
    svc_icon = "✅" if svc_status == "active" else "❌"
    print(f"服务状态:     {svc_icon} orchestra.service [{svc_status}]")

    res_sock = subprocess.run(["systemctl", "--user", "is-active", "orchestra.socket"], capture_output=True, text=True)
    sock_status = res_sock.stdout.strip() or "unknown"
    sock_icon = "✅" if sock_status == "active" else "❌"
    print(f"Socket 状态:  {sock_icon} orchestra.socket [{sock_status}] (维持端口 8000 热就绪)")

    is_healthy = health_check(timeout_s=2.0)
    h_icon = "✅" if is_healthy else "❌"
    print(f"健康探活:     {h_icon} {HEALTH_URL} [{'200 OK' if is_healthy else '不可达'}]")
    print(f"Web 看板:     {GATEWAY_URL}/dashboard")

    # Claude Code 配置
    print(f"\n--- Claude Code 角色映射 (settings.json) ---")
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                c = json.load(f)
            env_c = c.get("env", {})
            sonnet_m = env_c.get("ANTHROPIC_DEFAULT_SONNET_MODEL", "(未设置)")
            haiku_m = env_c.get("ANTHROPIC_DEFAULT_HAIKU_MODEL", "(未设置)")
            base_url = env_c.get("ANTHROPIC_BASE_URL", "(未设置)")

            print(f"  • Base URL:       {base_url}")
            print(f"  • Sonnet (Super): {sonnet_m}")
            print(f"  • Haiku (Sub):    {haiku_m}")

            if sonnet_m == "agentos-superior" and haiku_m == "agentos-subordinate":
                print("  ℹ️ 模型角色偏好:   Super 协调/整合，Sub 独立任务；不构成权限隔离")
            elif sonnet_m == "smart-cc":
                print("  ℹ️ 模型映射:       老网关 smart-cc 统一模式")
            else:
                print(f"  ℹ️ 角色配置:       {sonnet_m}")
        except Exception as e:
            print(f"  ❌ 读取 settings.json 出错: {e}")
    else:
        print("  ⚠️ settings.json 文件未找到")

    print("  原生权限:       由客户端原生权限系统决定，配置标签不证明权限或实际执行模型")
    print(f"\n可用操作命令:")
    print(f"  • 切入新网关: ./gw.sh switch new  (或 python scripts/agentos_gw.py switch new)")
    print(f"  • 切回老网关: ./gw.sh switch old  (或 python scripts/agentos_gw.py switch old)")
    print(f"  • 查看状态:   ./gw.sh switch status\n")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LLM 网关一键切换与安全回滚控制器")
    parser.add_argument("action", nargs="?", default="status", choices=["new", "old", "status", "rollback"])

    args = parser.parse_args(argv)

    if args.action == "status":
        return print_status()
    elif args.action in ("new",):
        return switch_gateway("new")
    elif args.action in ("old", "rollback"):
        return switch_gateway("old")
    return 0


if __name__ == "__main__":
    sys.exit(main())
