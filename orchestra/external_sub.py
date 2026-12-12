"""本机外部 Sub 薄接线；选号、隔离、执行与历史均由 SeatMux 持有。"""
from __future__ import annotations

import json
import math
import os
import signal
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

MODEL = "gemini-4-hydrogen-medium"
LABEL = "Gemini 4 Hydrogen"


@dataclass(frozen=True)
class ExternalSub:
    executable: str
    home: str
    timeout: float = 300
    allowed_tools: tuple[str, ...] = ()
    # subprocess=每会话 SeatMux CLI；plugin=同进程 SDK 模型会话（仅交互模型会话，任务执行路径不变）。
    transport: str = "subprocess"


TRANSPORTS = ("subprocess", "plugin")


def validate_allowed_tools(names) -> tuple[str, ...]:
    if (not isinstance(names, (list, tuple)) or any(not isinstance(name, str) or not name
            or name.startswith("-") or (name != "*" and any(char.isspace() or char in "*?[]" for char in name))
            for name in names)):
        raise ValueError("工具授权须为精确名称或 '*'（本任务全部原生工具），不接受空白、选项或模糊模式")
    return tuple(names)


def parse_external_sub(raw) -> ExternalSub | None:
    if raw is None:
        return None
    required = {"executable", "home", "model", "timeout"}
    if (not isinstance(raw, dict) or not required <= raw.keys()
            or raw.keys() - required - {"allowed_tools", "transport"}):
        raise ValueError("external_sub 须包含 executable/home/model/timeout，仅允许可选 allowed_tools/transport")
    for key in ("executable", "home"):
        if not isinstance(raw[key], str) or not Path(raw[key]).is_absolute():
            raise ValueError(f"external_sub.{key} 须为绝对路径")
    if raw["model"] != MODEL:
        raise ValueError(f"external_sub.model 必须为 {MODEL}；不自动更换模型")
    timeout = raw["timeout"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 1 <= timeout <= 3600:
        raise ValueError("external_sub.timeout 须为1–3600秒")
    try:
        allowed_tools = validate_allowed_tools(raw.get("allowed_tools", []))
    except ValueError as exc:
        raise ValueError(f"external_sub.allowed_tools: {exc}") from exc
    transport = raw.get("transport", "subprocess")
    if transport not in TRANSPORTS:
        raise ValueError("external_sub.transport 须为 subprocess 或 plugin；不自动切换通道")
    return ExternalSub(raw["executable"], raw["home"], float(timeout), allowed_tools, transport)


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _quota_summary(db, accounts: list[dict], now: float) -> dict:
    """消费 SeatMux 既有官方快照；过期读数不参与当前水位。"""
    summary = {
        "group": "gemini", "source": "SeatMux 官方 CLI 快照",
        "fresh_accounts": 0, "stale_accounts": 0, "unknown_accounts": 0,
        "best_headroom": None, "last_observed_at": None,
    }
    try:
        snapshots = dict(db.execute("SELECT account,data FROM quotas WHERE group_name=?", ("gemini",)))
    except sqlite3.OperationalError:
        snapshots = {}
    for account in accounts:
        quota = {"status": "unknown", "headroom": None, "observed_at": None}
        account["quota"] = quota
        try:
            data = json.loads(snapshots.get(account["name"], "null"))
            if not isinstance(data, dict) or data.get("source") != "official-cli" or data.get("error") is not None:
                raise ValueError("no official snapshot")
            observed, ttl, windows = data.get("observed_at"), data.get("ttl"), data.get("windows")
            if not _number(observed) or not _number(ttl) or ttl <= 0 or observed < 0 or observed > now or not isinstance(windows, list) or not windows:
                raise ValueError("invalid snapshot")
            remaining = []
            fresh = now < observed + ttl
            for window in windows:
                if not isinstance(window, dict) or not _number(window.get("remaining")) or not 0 <= window["remaining"] <= 1:
                    raise ValueError("invalid quota window")
                resets = window.get("resets_at")
                if resets is not None:
                    if not _number(resets):
                        raise ValueError("invalid reset")
                    fresh = fresh and now < resets
                remaining.append(window["remaining"])
            quota.update(status="fresh" if fresh else "stale", observed_at=observed)
            summary["last_observed_at"] = max(summary["last_observed_at"] or 0, observed)
            if fresh:
                quota["headroom"] = min(remaining)
                summary["best_headroom"] = max(summary["best_headroom"] or 0, quota["headroom"])
        except (ValueError, TypeError):
            pass
        summary[quota["status"] + "_accounts"] += 1
    return summary


def external_status(spec: ExternalSub | None) -> dict:
    """只读既有 SeatMux 摘要；不创建状态、不探配额、不执行厂商 CLI。"""
    result = {
        "configured": spec is not None,
        "label": LABEL,
        "channel": "seatmux",
        "native_cli": "agy",
        "agent": "antigravity",
        "requested_model": MODEL,
        "served_model": None,
        "ready": False,
        "generation_verified": False,
        "history_source": "SeatMux（包含所有入口，不等于网关派工记录）",
        "recent_runs": [],
        "enabled_accounts": 0,
        "accounts": [],
        "quota": None,
    }
    if spec is None:
        result["error"] = "not_configured"
        return result
    if not Path(spec.executable).is_file() or not os.access(spec.executable, os.X_OK):
        result["error"] = "seatmux_unavailable"
        return result
    db_path = Path(spec.home) / "state.sqlite3"
    try:
        db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            result["accounts"] = [
                {"name": name, "max_parallel": parallel}
                for name, parallel in db.execute(
                    "SELECT name,max_parallel FROM accounts WHERE agent=? AND enabled=1 ORDER BY name", ("antigravity",)
                )
            ]
            result["enabled_accounts"] = len(result["accounts"])
            result["quota"] = _quota_summary(db, result["accounts"], time.time())
            result["recent_runs"] = [
                dict(zip(("account", "model", "status", "native_exit_code", "duration_seconds", "finished"), row))
                for row in db.execute(
                    "SELECT account,model,status,native_exit_code,duration,finished FROM runs "
                    "WHERE agent=? AND model=? ORDER BY finished DESC LIMIT 5", ("antigravity", MODEL)
                )
            ]
        finally:
            db.close()
    except sqlite3.Error:
        result["error"] = "seatmux_state_unavailable"
        return result
    result["ready"] = result["enabled_accounts"] > 0
    result["error"] = None if result["ready"] else "no_enabled_accounts"
    result["note"] = "入口就绪不等于生成成功；配额与官方认证由实际任务验证"
    return result


def native_task_completed(result: dict) -> bool:
    """保留真实退出码；ACP 协议完成与受控回收必须由执行器明确证明。"""
    code = result.get("native_exit_code")
    if (result.get("status") != "success" or result.get("error")
            or result.get("permission_denials") or type(code) is not int):
        return False
    protocol = result.get("protocol")
    if protocol is None:
        return code == 0  # 兼容单次原生 CLI 的既有收据。
    if (protocol != "acp" or result.get("stop_reason") != "end_turn"
            or result.get("auth_method") != "oauth-personal"):
        return False
    return ((code == 0 and result.get("process_cleanup") == "exited")
            or (code == -signal.SIGTERM and result.get("process_cleanup") == "terminated"))


def run_external_sub(spec: ExternalSub | None, prompt: str, cwd: str) -> tuple[dict, int, str]:
    """只执行一次。失败不重放、不更换账号，不把 CLI 包装成 Messages API。"""
    base = {
        "channel": "seatmux", "native_cli": "agy", "agent": "antigravity",
        "requested_model": MODEL, "served_model": None,
    }

    def failed(code, message, exit_code=1):
        return {**base, "status": "error", "error": {"code": code, "message": message}}, exit_code, ""

    if spec is None:
        result, code, diagnostic = failed("not_configured", "未配置 external_sub", 2)
        return {**result, "native_started": False}, code, diagnostic
    try:
        allowed_tools = validate_allowed_tools(spec.allowed_tools)
    except ValueError as exc:
        result, code, diagnostic = failed("invalid_allowed_tools", str(exc), 2)
        return {**result, "native_started": False}, code, diagnostic
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 2 * 1024 * 1024:
        return failed("invalid_prompt", "任务须非空且不超过2MiB", 2)
    workspace = Path(cwd).expanduser().resolve()
    state_home = Path(spec.home).resolve()
    if not workspace.is_dir() or workspace in (Path("/"), Path.home().resolve()) or workspace == state_home or workspace in state_home.parents or state_home in workspace.parents:
        return failed("invalid_cwd", "请选择具体项目目录，不能使用HOME、根目录或SeatMux状态目录", 2)
    argv = [
        spec.executable, "--home", spec.home, "run", "--agent", "antigravity",
        "--account", "auto", "--model", MODEL, "--cwd", str(workspace),
        "--timeout", str(spec.timeout), "--json",
    ]
    for name in allowed_tools:
        argv.extend(["--allow-tool", name])
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=workspace, start_new_session=True,
        )
    except OSError as exc:
        result, code, diagnostic = failed(
            "permission_denied" if isinstance(exc, PermissionError) else "seatmux_unavailable",
            f"无法启动 SeatMux：{exc}",
        )
        return {**result, "native_started": False}, code, diagnostic
    try:
        stdout, stderr = proc.communicate(prompt.encode(), timeout=spec.timeout + 60)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        # 只清理本调用进程组，给 SeatMux 留出释放租约的机会。
        # 组长可能已退出但后代仍持有管道；始终只通知本次拥有的进程组。
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            _, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, stderr = proc.communicate()
        finally:
            # 组长退出且管道关闭不证明后代已退出；只回收本调用创建的独占组。
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        result, code, _ = failed("cancelled" if isinstance(exc, KeyboardInterrupt) else "timeout", "外部任务已停止；不会自动重放", 130 if isinstance(exc, KeyboardInterrupt) else 124)
        return {**result, "seatmux_exit_code": proc.returncode}, code, stderr.decode(errors="replace")
    diagnostic = stderr.decode(errors="replace")
    try:
        result = json.loads(stdout)
        if not isinstance(result, dict):
            raise ValueError("结果不是JSON对象")
    except (ValueError, UnicodeDecodeError):
        result, code, _ = failed("invalid_result", "SeatMux未返回有效JSON对象")
        return {**result, "seatmux_exit_code": proc.returncode}, code, diagnostic
    receipt = {
        **result, **base, "served_model": result.get("served_model"),
        "seatmux_exit_code": proc.returncode,
    }
    valid = (
        proc.returncode == 0 and result.get("status") == "success"
        and result.get("agent") == "antigravity" and result.get("model") == MODEL
        and native_task_completed(result)
        and isinstance(result.get("account"), str) and bool(result["account"])
        and isinstance(result.get("response"), str) and bool(result["response"].strip())
    )
    if not valid:
        receipt["status"] = "error"
        if not result.get("error"):
            receipt["error"] = {"code": "external_sub_failed", "message": "SeatMux退出状态或任务结果未满足成功契约"}
    return receipt, 0 if valid else 1, diagnostic
