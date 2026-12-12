"""完整任务池的启动前选择；不将异构 agent 压成 HTTP 模型，不重放已启动任务。"""
from __future__ import annotations

import shutil

import httpx

from .sub_executor import NativeAgentExecutor, run_target, validate_task

POOL = "agentos-subordinate"


def fetch_admission(gateway_url: str) -> dict:
    # 共用执行器的本机 URL 限制；不发送认证、任务正文或工作目录。
    base = NativeAgentExecutor(gateway_url).gateway_url.removesuffix("/v1")
    try:
        response = httpx.get(base + "/admin/sub-admission", timeout=5, trust_env=False)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError("读取运行网关的 Sub 准入失败；请确认已部署完整池派工版本") from exc
    if not isinstance(data, dict):
        raise ValueError("运行网关的 Sub 准入不是 JSON object")
    return data


def _http_eligible(cfg, target, gateway_url: str) -> tuple[bool, str]:
    data = fetch_admission(gateway_url)
    if data.get("pool") != list(cfg.model_pools[POOL]):
        raise ValueError("运行网关与派工配置的完整池顺序不一致；未启动任务")
    rows = data.get("targets")
    if not isinstance(rows, dict):
        raise ValueError("运行网关缺少 Sub 准入目标")
    row = rows.get(target.id)
    if (not isinstance(row, dict) or row.get("target") != target.to_dict()
            or type(row.get("eligible")) is not bool or not isinstance(row.get("reason"), str)):
        raise ValueError("运行网关的目标身份或准入读数不匹配；未启动任务")
    return row["eligible"], row["reason"]


def _prestart_unavailable(result: dict) -> bool:
    """任务未启动且目标不可用即可顺流；不把不可用伪称为额度耗尽。"""
    error = result.get("error")
    if (not isinstance(error, dict) or result.get("response") or result.get("permission_denials")
            or result.get("native_exit_code") is not None):
        return False
    code = error.get("code")
    if code not in {"no_eligible_account", "no_available_account", "seatmux_unavailable",
                    "not_configured", "agent_not_installed"}:
        return False
    started = result.get("native_started")
    if started is False:
        return True
    # legacy run 在原子选号失败时没有 native_started；仅此错误可证明未启动。
    return (started is None and code == "no_eligible_account"
            and type(result.get("seatmux_exit_code")) is int and result["seatmux_exit_code"] != 0
            and result.get("selected_account") is None)


def run_pool(cfg, prompt: str, cwd: str, timeout: float,
             gateway_url: str = "http://127.0.0.1:8000", *, order=None, policy=None) -> tuple[dict, int, str]:
    """按完整 canonical 顺序选择一次真实任务；显式目标仍由 run_target 持有。"""
    canonical = cfg.model_pools.get(POOL, ())
    order = canonical if order is None else tuple(order)
    if len(order) != len(canonical) or set(order) != set(canonical):
        return {"status": "error", "error": {"code": "invalid_order", "message": "派工顺序必须保留完整 canonical 池"}}, 2, ""
    selection = {"pool": POOL, "order": list(order), "skipped": [], "admission": "preflight_only"}
    diagnostics: list[str] = []

    def failed(code: str, message: str, exit_code: int = 1):
        return ({"status": "error", "error": {"code": code, "message": message},
                 "selection": selection}, exit_code, "\n".join(diagnostics))

    invalid = validate_task(prompt, cwd, timeout, cfg.external_sub)
    if invalid is not None:
        return failed(*invalid, 2)
    if not order:
        return failed("pool_missing", "缺少 model_pools.agentos-subordinate；未启动任务", 2)
    for target_id in order:
        target = cfg.execution_targets[target_id]
        from .backend_plugins import seatmux_enabled

        if target.agent == "agy" and not seatmux_enabled(cfg):
            selection["skipped"].append({"target_id": target_id, "reason": "backend_plugin_disabled"})
            continue
        if policy is not None:
            try:
                policy.check(target.channel, "seatmux_acp" if target.agent == "agy" else "headless_cli", timeout)
            except ValueError as exc:
                selection["skipped"].append({"target_id": target_id, "reason": "policy_denied", "message": str(exc)})
                continue
        if target.agent == "gemini_cli" and shutil.which("gemini") is None:
            selection["skipped"].append({"target_id": target_id, "reason": "cli_unavailable"})
            continue
        if target.provider is not None:
            try:
                eligible, reason = _http_eligible(cfg, target, gateway_url)
            except ValueError as exc:
                return failed("admission_unavailable", str(exc))
            if not eligible:
                selection["skipped"].append({"target_id": target_id, "reason": reason})
                continue
        # SeatMux 的 run --account auto 自行刷新过期官方快照并原子选号。
        # 此处不另刷快照/复制租约/提前把 stale 当作耗尽。
        result, code, diagnostic = run_target(
            target, cfg.external_sub, prompt, cwd, timeout, gateway_url,
        )
        if diagnostic:
            diagnostics.append(diagnostic)
        if target.agent == "agy" and code != 0 and _prestart_unavailable(result):
            selection["skipped"].append({"target_id": target_id, "reason": result["error"]["code"],
                                         "error": result["error"],
                                         "seatmux_exit_code": result.get("seatmux_exit_code")})
            continue
        # 包括不确定是否已启动的错误；保留原始失败，不继续执行后继。
        return {**result, "selection": selection}, code, "\n".join(diagnostics)
    return failed("no_target_available", "完整 Sub 池没有可准入目标；未启动任务")
